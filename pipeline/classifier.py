"""
Real-Time Data Pipeline — Live ingestion from email, sheets, webhooks, APIs.

Domain- and data-agnostic: the pipeline has no built-in notion of "Finance" or
"HR". Records are routed against whichever domain taxonomy is configured via a
domain pack (see domain_packs/, STREAMPULSE_DOMAIN_PACK). The bundled demo pack
(Finance, Operations, Growth, People, ESG, IT_Ops) is one example configuration,
not a fixed schema -- swap in a pack for any other set of domains.

FEATURES:
- Multi-source data ingestion (Gmail, Sheets, N8N, Webhooks, APIs)
- Auto-classification to a configurable domain taxonomy
- Real-time validation & transformation
- Duplicate detection & merging
- Anomaly detection & alerts
- Audit trail & change tracking
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

import pandas as pd

import os

from core.config import settings
from core.logger import get_logger
from store import (
    log_data_ingestion,
    update_ingestion_log,
    store_kpi_metrics,
)

# Optional: the full-platform connector dispatcher (Gmail/Sheets). StreamPulse runs standalone
# without it — the pipeline guards on `self.dispatcher` being None, so this stays importable.
try:
    from integrations import IntegrationTypeEnum, get_dispatcher  # type: ignore
except ImportError:
    IntegrationTypeEnum = None  # type: ignore
    get_dispatcher = None  # type: ignore

log = get_logger(__name__)

# ════════════════════════════════════════════════════════════════════════════
# TIER 2 EMBEDDER (lazy-loaded sentence-transformers model, cached by name)
# ════════════════════════════════════════════════════════════════════════════

_embedder_cache: Dict[str, Any] = {}

# Multiple, diversely-phrased prototypes per domain instead of one -- a single short
# prototype sentence is a noisy target for cosine similarity against real (often
# keyword-poor, paraphrased) input text. Matching against several phrasings per domain
# and taking the best (max-pooled) similarity is the standard fix for prototype-based
# zero-shot classification. Shared by classify() and eval/calibrate_embedding_threshold.py
# so the benchmark measures the exact same matching logic production uses.
#
# The actual domain taxonomy is NOT hardcoded here -- it's loaded from a domain pack
# (see domain_packs/README.md, STREAMPULSE_DOMAIN_PACK), so a deployment can classify
# against any set of domains, not just the bundled business-function demo pack. The
# demo pack's own "General" catch-all has two jobs worth keeping in mind when writing
# a custom pack: catch genuine content that doesn't fit any other domain, AND catch
# content that isn't relevant to the taxonomy at all. A catch-all scoped only to
# on-topic-but-uncategorized phrasing loses that second job -- cosine similarity
# between short embeddings and unrelated text sits in a nontrivial baseline band
# regardless of true relevance, so a narrowly-scoped catch-all can be out-competed by
# another domain's vaguest prototype on totally off-topic input. Mixing in genuinely
# unrelated, everyday phrasing gives the catch-all a fighting chance at winning that
# contest too.
_DOMAIN_PACKS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "domain_packs")
_DEFAULT_DOMAIN_PACK_PATH = os.path.join(_DOMAIN_PACKS_DIR, "demo_business.json")


def _load_domain_prototypes() -> Dict[str, List[str]]:
    pack_path = os.getenv("STREAMPULSE_DOMAIN_PACK", "") or _DEFAULT_DOMAIN_PACK_PATH
    try:
        import json
        with open(pack_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        valid = (
            isinstance(data, dict) and data and all(
                isinstance(domain, str) and isinstance(prototypes, list) and prototypes
                and all(isinstance(p, str) for p in prototypes)
                for domain, prototypes in data.items()
            )
        )
        if valid:
            return data
        log.warning("Domain pack at %s is malformed (expected {domain: [phrases]}), "
                    "falling back to bundled demo pack", pack_path)
    except Exception as e:
        log.warning("Failed to load domain pack from %s (%s), falling back to bundled demo pack",
                    pack_path, e)

    if pack_path != _DEFAULT_DOMAIN_PACK_PATH:
        with open(_DEFAULT_DOMAIN_PACK_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    raise RuntimeError(f"Bundled default domain pack is missing or unreadable: {_DEFAULT_DOMAIN_PACK_PATH}")


DOMAIN_PROTOTYPES: Dict[str, List[str]] = _load_domain_prototypes()

_PROTO_DOMAINS = list(DOMAIN_PROTOTYPES.keys())
_FLAT_PROTOTYPES: List[str] = []
_PROTO_DOMAIN_IDX: List[int] = []
for _d_idx, _d in enumerate(_PROTO_DOMAINS):
    for _p in DOMAIN_PROTOTYPES[_d]:
        _FLAT_PROTOTYPES.append(_p)
        _PROTO_DOMAIN_IDX.append(_d_idx)


def _dot_product(v1, v2):
    return sum(x * y for x, y in zip(v1, v2))


def _magnitude(v):
    return sum(x * x for x in v) ** 0.5


_cached_proto_embeddings: Optional[List[List[float]]] = None


def _get_proto_embeddings() -> Optional[List[List[float]]]:
    global _cached_proto_embeddings
    if _cached_proto_embeddings is None:
        embs = _embed(_FLAT_PROTOTYPES, model=settings.STREAMPULSE_EMBED_MODEL)
        if embs and len(embs) == len(_FLAT_PROTOTYPES):
            _cached_proto_embeddings = embs
    return _cached_proto_embeddings


def embedding_domain_match(content: str) -> Optional[Tuple[str, float, List[float]]]:
    """Embed `content` and score it against every domain's prototypes, returning
    (best_domain, best_similarity, content_embedding) -- max-pooled per domain across
    that domain's prototype phrasings. The raw content embedding is returned too so
    callers can persist it (e.g. the pgvector cache) without a second embed call.
    Returns None if the remote embedding call didn't succeed. Does NOT apply
    CLASSIFIER_EMBEDDING_THRESHOLD -- callers decide what to do with the raw score
    (classify() thresholds it; the calibration script sweeps it)."""
    proto_embs = _get_proto_embeddings()
    if not proto_embs or len(proto_embs) != len(_FLAT_PROTOTYPES):
        return None

    content_embs = _embed([content[:500]], model=settings.STREAMPULSE_EMBED_MODEL)
    if not content_embs:
        return None

    content_emb = content_embs[0]
    c_mag = _magnitude(content_emb)

    best_per_domain = [-1.0] * len(_PROTO_DOMAINS)
    for p_emb, d_idx in zip(proto_embs, _PROTO_DOMAIN_IDX):
        p_mag = _magnitude(p_emb)
        if c_mag > 0 and p_mag > 0:
            score = _dot_product(content_emb, p_emb) / (c_mag * p_mag)
            if score > best_per_domain[d_idx]:
                best_per_domain[d_idx] = score

    best_score = -1.0
    best_domain = "General"
    for d_idx, score in enumerate(best_per_domain):
        if score > best_score:
            best_score = score
            best_domain = _PROTO_DOMAINS[d_idx]
    return best_domain, best_score, content_emb

# Remote embedding host is a shared, on-demand GPU box (see sibling projects'
# clients -- IntelAI's hybrid_retrieval.py, DocIntel's services/route_b.py -- which
# already solved this exact problem the same way): it does NOT hold a request open
# while it boots. A stopped host answers an early request quickly with an error body
# signalling a wake was triggered (a `_woke` flag, or -- since this endpoint's HTTP
# wrapper collapses the structured error to a plain string -- the substring "_woke",
# "530", "waking", or "cold" inside it) rather than blocking for the ~2-5 minutes a
# real cold boot takes. So a short per-attempt timeout is the wrong axis to tune --
# what matters is a long TOTAL budget, polled periodically, that distinguishes "still
# waking, keep waiting" from "genuinely broken, stop and report it".
_EMBED_WAKE_BUDGET_SECONDS = float(os.getenv("INFERENCE_WAKE_TIMEOUT", "420"))
_EMBED_POLL_DELAY_SECONDS = float(os.getenv("INFERENCE_RETRY_DELAY", "15"))
_EMBED_PER_ATTEMPT_TIMEOUT = 30.0
_WAKING_HINTS = ("_woke", "530", "waking", "cold")


def _looks_like_still_waking(text: str) -> bool:
    t = (text or "").lower()
    return any(hint in t for hint in _WAKING_HINTS)


def _is_valid_embedding(vec: Any) -> bool:
    """Reject degenerate responses (wrong dimensionality, all-zero/near-constant
    vectors) that would otherwise look like a successful call but aren't a genuine
    BGE-M3 encoding — e.g. a misconfigured host silently returning a placeholder."""
    if not isinstance(vec, (list, tuple)) or len(vec) != 1024:
        return False
    try:
        floats = [float(x) for x in vec]
    except (TypeError, ValueError):
        return False
    mean = sum(floats) / len(floats)
    variance = sum((x - mean) ** 2 for x in floats) / len(floats)
    return variance > 1e-8


def _embed(inputs: List[str], model: str) -> List[List[float]]:
    """Encode `inputs` with a local sentence-transformers model (BGE by default).
    The model is loaded once per name and reused across calls.
    If INFERENCE_MODE is remote, calls the configured remote embedding host instead,
    polling while the host starts (see _EMBED_WAKE_BUDGET_SECONDS above) rather than
    giving up on the first one or two quick attempts."""

    # "api" is for small hosts: no local model is ever loaded, so the embedding tier is
    # skipped and low-confidence events go straight to the LLM tier.
    if settings.INFERENCE_MODE == "api":
        return []

    if os.getenv("PYTEST_CURRENT_TEST") and settings.INFERENCE_MODE != "remote":
        import hashlib

        def _mock_vec(text: str) -> List[float]:
            h = int(hashlib.md5(text.encode("utf-8")).hexdigest(), 16)
            return [float((h + i) % 100) / 100.0 for i in range(1024)]
        return [_mock_vec(s) for s in inputs]

    if settings.INFERENCE_MODE == "remote":
        url = settings.EMBEDDING_ENDPOINT
        if url:
            import httpx
            import numpy as np
            h = {"Content-Type": "application/json", "User-Agent": "StreamPulse/1.0"}
            if settings.EMBED_TOKEN:
                h["Authorization"] = "Bearer " + settings.EMBED_TOKEN

            deadline = time.monotonic() + _EMBED_WAKE_BUDGET_SECONDS
            attempt = 0
            last_desc = "unknown"
            while True:
                attempt += 1
                resp = None
                try:
                    with httpx.Client(timeout=_EMBED_PER_ATTEMPT_TIMEOUT) as client:
                        if "huggingface.co" in url:
                            resp = client.post(url, json={"inputs": inputs}, headers=h)
                            body_text = resp.text
                            resp.raise_for_status()

                            data = resp.json()
                            # Simple feature extraction might return 3D arrays
                            arr = np.asarray(data, dtype=float)
                            if arr.ndim == 3:
                                arr = arr.mean(axis=1)
                            result = arr.tolist()
                        else:
                            payload = {"texts": inputs, "model": model}
                            resp = client.post(url.rstrip("/") + "/embed", json=payload, headers=h)
                            body_text = resp.text
                            resp.raise_for_status()
                            result = resp.json()["embeddings"]

                    if result and all(_is_valid_embedding(v) for v in result):
                        if attempt > 1:
                            log.info("Remote embedding ready after %d attempt(s)", attempt)
                        return result
                    last_desc = "response had wrong shape or near-zero variance"
                except Exception as e:
                    status_code = getattr(resp, "status_code", None) if resp is not None else None
                    body_text = (getattr(resp, "text", "") or "") if resp is not None else ""
                    last_desc = f"{type(e).__name__}: {e}"
                    # This endpoint's HTTP wrapper (app.py's /embed route) always answers
                    # 503 for every internal failure mode of the wake protocol -- a
                    # genuinely-still-waking backend, "no_backend_available", an origin
                    # error from a backend mid-boot -- not just the ones whose error text
                    # happens to contain a recognizable substring. So a 503 from THIS
                    # host is always worth continuing to poll for; only a different
                    # status code (auth, bad request, etc.) or a body that doesn't even
                    # look wake-shaped on a non-503 response should fail fast.
                    is_503 = status_code == 503
                    if not is_503 and body_text and not _looks_like_still_waking(body_text) and not _looks_like_still_waking(last_desc):
                        # A real, specific error (bad request, auth failure, etc.) --
                        # not the shared host waking up. No point burning the wake
                        # budget retrying something a retry can't fix.
                        log.warning("Remote embedding failed with a non-wake error, not retrying further: %s", last_desc)
                        return []

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    log.warning(
                        "Remote embedding: host still not ready after %.0fs (%d attempts). Last: %s",
                        _EMBED_WAKE_BUDGET_SECONDS, attempt, last_desc,
                    )
                    # Do not fall back to local when the remote host never came up: loading
                    # the local model is memory-heavy. Let the caller degrade instead.
                    return []
                log.info(
                    "Remote embedding: host still waking (attempt %d, %s) -- retrying in %.0fs "
                    "(%.0fs of budget left)", attempt, last_desc, min(_EMBED_POLL_DELAY_SECONDS, remaining), remaining,
                )
                time.sleep(min(_EMBED_POLL_DELAY_SECONDS, max(remaining, 0)))

    embedder = _local_embedder(model)
    return embedder.encode(inputs).tolist()


_import_lock = threading.Lock()

# Imported once, here, on the thread that loads this module (the application's main
# thread). litellm's own logging hooks import submodules from other threads, so a first
# import from a worker thread can deadlock in the interpreter's import machinery.
try:
    from litellm import completion as _LITELLM_COMPLETION
except Exception:  # pragma: no cover - litellm is optional for the keyword tier
    _LITELLM_COMPLETION = None


def _local_embedder(model: str):
    """Load (once) and return the local sentence-transformers model. Guarded by a lock so
    concurrent first requests do not each import the library and load the weights."""
    embedder = _embedder_cache.get(model)
    if embedder is None:
        with _import_lock:
            embedder = _embedder_cache.get(model)
            if embedder is None:
                from sentence_transformers import SentenceTransformer
                embedder = SentenceTransformer(model)
                _embedder_cache[model] = embedder
    return embedder


def _get_completion():
    """litellm's `completion`, imported under a lock: a first import from several worker
    threads at once deadlocks inside the interpreter's import machinery."""
    if _LITELLM_COMPLETION is not None:
        return _LITELLM_COMPLETION
    with _import_lock:
        from litellm import completion
    return completion


WARM = threading.Event()


def warm_up() -> None:
    """Pre-load the heavy dependencies so the first real request does not pay for them."""
    try:
        _get_completion()
        if getattr(settings, "INFERENCE_MODE", "local") not in ("remote", "api"):
            _local_embedder(settings.STREAMPULSE_EMBED_MODEL)
        # Embed the domain prototypes now (it is computed lazily and reused afterwards), so
        # the first real classification does not pay for it.
        _get_proto_embeddings()
        log.info("classifier warm-up complete")
    except Exception as exc:  # warm-up is best effort
        log.warning("classifier warm-up skipped: %s", exc)
    finally:
        WARM.set()

# ════════════════════════════════════════════════════════════════════════════
# CLASSIFICATION CACHE (Content Hash Caching)
# ════════════════════════════════════════════════════════════════════════════

_classification_cache: Dict[str, Dict[str, Any]] = {}
_cache_hits = 0
_cache_misses = 0

def _content_hash(content: str) -> str:
    """Generate SHA-256 hash of content for caching."""
    return hashlib.sha256(content.encode('utf-8')).hexdigest()

def _get_cached_classification(content: str) -> Optional[Dict[str, Any]]:
    """Retrieve cached classification if available."""
    if not settings.CLASSIFIER_ENABLE_CACHE:
        return None
    
    content_hash = _content_hash(content)
    if content_hash in _classification_cache:
        global _cache_hits
        _cache_hits += 1
        return _classification_cache[content_hash]
    return None

def _cache_classification(content: str, result: Dict[str, Any]) -> None:
    """Cache classification result."""
    if not settings.CLASSIFIER_ENABLE_CACHE:
        return
    
    content_hash = _content_hash(content)
    _classification_cache[content_hash] = result
    global _cache_misses
    _cache_misses += 1

def get_cache_stats() -> Dict[str, Any]:
    """Get cache performance statistics."""
    total = _cache_hits + _cache_misses
    hit_rate = _cache_hits / total if total > 0 else 0.0
    return {
        "cache_hits": _cache_hits,
        "cache_misses": _cache_misses,
        "hit_rate": round(hit_rate, 3),
        "cache_size": len(_classification_cache)
    }

# ════════════════════════════════════════════════════════════════════════════
# DOMAIN ROUTING & CLASSIFICATION
# ════════════════════════════════════════════════════════════════════════════

DOMAIN_PATTERNS = {
    "Finance": {
        "keywords": [
            "revenue", "expense", "profit", "margin", "cash", "ebitda",
            "balance sheet", "p&l", "financial", "accounting", "budget",
            "forecast", "financial statement", "invoice", "receipt"
        ],
        "metrics": ["revenue", "gross_profit", "ebitda", "cash_flow", "debt_to_equity"],
    },
    "Operations": {
        "keywords": [
            "efficiency", "cycle", "throughput", "capacity", "downtime",
            "production", "process", "quality", "defect", "waste",
            "supply chain", "logistics", "procurement"
        ],
        "metrics": ["efficiency", "capacity_utilization", "quality_rate", "cycle_time"],
    },
    "Growth": {
        "keywords": [
            "revenue", "mrr", "arr", "churn", "nps", "cac", "ltv",
            "customer", "acquisition", "retention", "growth", "market"
        ],
        "metrics": ["mrr", "arr", "churn_rate", "nps", "cac", "ltv"],
    },
    "People": {
        "keywords": [
            "headcount", "turnover", "engagement", "salary", "training",
            "recruitment", "retention", "diversity", "hr", "employee",
            "workforce", "talent"
        ],
        "metrics": ["headcount", "turnover_rate", "engagement_score", "retention"],
    },
    "ESG": {
        "keywords": [
            "carbon", "emissions", "sustainability", "diversity", "safety",
            "esg", "environmental", "social", "governance", "green",
            "renewable", "safety incidents", "board diversity"
        ],
        "metrics": ["carbon_intensity", "diversity_index", "safety_incidents"],
    },
    "IT_Ops": {
        "keywords": [
            "uptime", "availability", "incident", "ticket", "infrastructure",
            "server", "deployment", "security", "vulnerability", "sla",
            "devops", "cloud", "ci/cd"
        ],
        "metrics": ["uptime", "ticket_resolution_time", "incident_count"],
    },
}


@dataclass
class DataRecord:
    """Standardized data record for ingestion pipeline."""
    source: str  # gmail, sheets, webhook, api, etc.
    domain: str  # Finance, HR, Operations, etc.
    metric_name: str  # revenue, headcount, etc.
    metric_value: float
    timestamp: str
    metadata: Dict[str, Any]
    user_id: Optional[str] = None
    confidence: float = 0.95

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "domain": self.domain,
            "metric": self.metric_name,
            "value": self.metric_value,
            "timestamp": self.timestamp,
            "metadata": self.metadata,
            "confidence": self.confidence,
        }


class DomainClassifier:
    """Classify data to appropriate domain based on content analysis."""

    @staticmethod
    def classify(text: str, hints: Optional[Dict[str, Any]] = None) -> Tuple[str, float]:
        """
        Classify text to domain with confidence score.

        Returns: (domain, confidence)
        """
        text_lower = text.lower()
        scores = {}

        for domain, patterns in DOMAIN_PATTERNS.items():
            score = 0
            keywords = patterns["keywords"]

            # Count keyword matches
            for keyword in keywords:
                if keyword in text_lower:
                    score += 1

            # Boost score if hints match
            if hints and hints.get("domain") == domain:
                score += 5

            if hints and hints.get("metrics"):
                for metric in hints["metrics"]:
                    if metric in text_lower:
                        score += 2

            scores[domain] = score

        if not scores or max(scores.values()) == 0:
            return "General", 0.3

        best_domain = max(scores, key=scores.__getitem__)
        confidence = min(0.99, 0.4 + (scores[best_domain] * 0.2)) if scores[best_domain] > 0 else 0.3

        return best_domain, confidence

    @staticmethod
    def infer_metric(text: str, domain: str) -> Optional[str]:
        """Infer metric name from text."""
        text_lower = text.lower()
        domain_metrics = DOMAIN_PATTERNS.get(domain, {}).get("metrics", [])

        for metric in domain_metrics:
            if metric.replace("_", " ") in text_lower or metric in text_lower:
                return metric

        return None


# ════════════════════════════════════════════════════════════════════════════
# DATA VALIDATION & TRANSFORMATION
# ════════════════════════════════════════════════════════════════════════════

class DataValidator:
    """Validate and transform ingested data."""

    @staticmethod
    def validate_numeric(value: Any) -> Tuple[bool, Optional[float]]:
        """Validate and convert to numeric value."""
        try:
            if isinstance(value, (int, float)):
                return True, float(value)
            elif isinstance(value, str):
                # Remove currency symbols, commas, percentages
                cleaned = value.replace("$", "").replace(",", "").replace("%", "").strip()
                num = float(cleaned)
                return True, num
            else:
                return False, None
        except (ValueError, TypeError):
            return False, None

    @staticmethod
    def validate_timestamp(value: Any) -> Tuple[bool, Optional[str]]:
        """Validate and standardize timestamp."""
        try:
            if isinstance(value, str):
                # Try common formats
                for fmt in ["%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y", "%m/%d/%Y"]:
                    try:
                        dt = datetime.strptime(value, fmt)
                        return True, dt.isoformat()
                    except ValueError:
                        continue
            elif isinstance(value, datetime):
                return True, value.isoformat()

            return False, None
        except Exception:
            return False, None

    @staticmethod
    def deduplicate(records: List[DataRecord]) -> List[DataRecord]:
        """Remove duplicate records (same domain + metric + timestamp)."""
        seen = set()
        unique = []

        for record in records:
            key = (record.domain, record.metric_name, record.timestamp)
            if key not in seen:
                seen.add(key)
                unique.append(record)

        return unique

    @staticmethod
    def detect_anomalies(records: List[DataRecord]) -> List[Tuple[DataRecord, float]]:
        """Detect potential anomalies using statistical methods."""
        if len(records) < 3:
            return []

        anomalies = []
        df = pd.DataFrame([r.to_dict() for r in records])

        for domain in df["domain"].unique():
            domain_data = df[df["domain"] == domain]
            for metric in domain_data["metric"].unique():
                metric_data = domain_data[domain_data["metric"] == metric]
                if len(metric_data) < 3:
                    continue

                values = metric_data["value"].values
                mean = values.mean()
                std = values.std() or 0.1
                last_value = values[-1]

                z_score = abs((last_value - mean) / std)
                if z_score > 3:  # 3-sigma rule
                    anomaly_score = min(1.0, z_score / 5)
                    anomalies.append((records[-1], anomaly_score))

        return anomalies


# ════════════════════════════════════════════════════════════════════════════
# REAL-TIME PIPELINE
# ════════════════════════════════════════════════════════════════════════════

class RealtimePipeline:
    """Main real-time data ingestion pipeline."""

    def __init__(self):
        self.classifier = DomainClassifier()
        self.validator = DataValidator()
        self.dispatcher = None
        self.event_handlers: List[Callable] = []
        self.queue: asyncio.Queue = asyncio.Queue()
        self.processing = False
        self.processed_count = 0
        self.error_count = 0

    async def initialize(self) -> None:
        """Initialize pipeline and integrations."""
        try:
            self.dispatcher = await get_dispatcher()
            log.info("RealtimePipeline initialized with dispatcher")
        except Exception as e:
            log.error("Failed to initialize pipeline: %s", e)

    async def ingest_from_email(self, user_email: str) -> int:
        """Ingest data from Gmail."""
        if not self.dispatcher:
            return 0

        gmail = self.dispatcher.get_integration(IntegrationTypeEnum.GMAIL)
        if not gmail or not gmail.active:
            return 0

        try:
            emails = await gmail.fetch_emails(user_email, max_results=10)
            records_processed = 0

            for email in emails:
                # Extract data from email body
                text = email.get("body", "")
                domain, confidence = self.classifier.classify(text)
                metric_name = self.classifier.infer_metric(text, domain)

                if metric_name and confidence > 0.5:
                    record = DataRecord(
                        source="gmail",
                        domain=domain,
                        metric_name=metric_name,
                        metric_value=0.0,  # Would extract from email
                        timestamp=datetime.utcnow().isoformat(),
                        metadata={"email_subject": email.get("subject")},
                        user_id=user_email,
                        confidence=confidence,
                    )
                    await self.process_record(record)
                    records_processed += 1

            return records_processed
        except Exception as e:
            log.error("Gmail ingestion error: %s", e)
            return 0

    async def ingest_from_sheets(self, sheet_id: str, range_name: str = "Sheet1!A1:Z1000") -> int:
        """Ingest data from Google Sheets."""
        if not self.dispatcher:
            return 0

        sheets = self.dispatcher.get_integration(IntegrationTypeEnum.SHEETS)
        if not sheets or not sheets.active:
            return 0

        try:
            data = await sheets.read_sheet(sheet_id, range_name)
            records_processed = 0

            if data:
                df = pd.DataFrame(data[1:], columns=data[0])

                for _, row in df.iterrows():
                    # Assume columns: metric, value, domain (or infer)
                    metric_name = row.get("metric", row.get("name"))
                    is_valid, metric_value = self.validator.validate_numeric(row.get("value"))

                    if not is_valid or metric_value is None or not metric_name:
                        continue

                    domain = row.get("domain") or self.classifier.classify(str(metric_name))[0]

                    record = DataRecord(
                        source="sheets",
                        domain=domain,
                        metric_name=str(metric_name),
                        metric_value=metric_value,
                        timestamp=self.validator.validate_timestamp(row.get("date", datetime.utcnow()))[1] or datetime.utcnow().isoformat(),
                        metadata={"sheet_id": sheet_id},
                        confidence=0.9,
                    )
                    await self.process_record(record)
                    records_processed += 1

            return records_processed
        except Exception as e:
            log.error("Sheets ingestion error: %s", e)
            return 0

    async def ingest_from_webhook(self, payload: Dict[str, Any]) -> int:
        """Ingest data from webhook (N8N, custom)."""
        try:
            # Expect payload with: metric, value, domain, timestamp
            metric_name = payload.get("metric") or payload.get("name")
            is_valid, metric_value = self.validator.validate_numeric(payload.get("value"))

            if not is_valid or metric_value is None or not metric_name:
                return 0

            domain = payload.get("domain") or self.classifier.classify(str(metric_name))[0]
            is_valid, timestamp = self.validator.validate_timestamp(payload.get("timestamp", datetime.utcnow()))

            if not is_valid or timestamp is None:
                timestamp = datetime.utcnow().isoformat()

            record = DataRecord(
                source="webhook",
                domain=domain,
                metric_name=str(metric_name),
                metric_value=metric_value,
                timestamp=timestamp,
                metadata=payload.get("metadata", {}),
                user_id=payload.get("user_id"),
                confidence=payload.get("confidence", 0.95),
            )
            await self.process_record(record)
            return 1
        except Exception as e:
            log.error("Webhook ingestion error: %s", e)
            self.error_count += 1
            return 0

    async def process_record(self, record: DataRecord) -> None:
        """Process a single data record."""
        try:
            # Validate numeric value
            if not isinstance(record.metric_value, (int, float)):
                return

            # Log ingestion — store.py signatures: log_data_ingestion(source, status,
            # records, error, payload, owner_session_id). These are synchronous DB
            # calls, so run them off the event loop.
            ingestion_id = await asyncio.to_thread(
                log_data_ingestion,
                source=record.source,
                status="started",
                records=1,
                payload={"metric": record.metric_name, "domain": record.domain,
                         "user_id": record.user_id},
            )

            # Store KPI metric — store_kpi_metrics takes a list of record dicts,
            # not a DataFrame.
            await asyncio.to_thread(store_kpi_metrics, [{
                "source": record.source,
                "period": str(record.timestamp),
                "category": record.domain,
                "metric": record.metric_name,
                "value": record.metric_value,
                "confidence": record.confidence,
            }])

            # Update ingestion log — update_ingestion_log(log_id, status, records, error)
            await asyncio.to_thread(
                update_ingestion_log, ingestion_id, "completed", records=1,
            )

            self.processed_count += 1

            # Call event handlers
            for handler in self.event_handlers:
                try:
                    if asyncio.iscoroutinefunction(handler):
                        await handler(record)
                    else:
                        handler(record)
                except Exception as e:
                    log.error("Event handler error: %s", e)

        except Exception as e:
            log.error("Record processing error: %s", e)
            self.error_count += 1

    def register_handler(self, handler: Callable) -> None:
        """Register a handler to be called when data is ingested."""
        self.event_handlers.append(handler)

    async def process_queue(self) -> None:
        """Background task to process queued records."""
        self.processing = True
        while self.processing:
            try:
                record = await asyncio.wait_for(self.queue.get(), timeout=1.0)
                await self.process_record(record)
            except asyncio.TimeoutError:
                pass
            except Exception as e:
                log.error("Queue processing error: %s", e)

    async def shutdown(self) -> None:
        """Shutdown pipeline."""
        self.processing = False
        log.info("RealtimePipeline shut down (processed=%d, errors=%d)", self.processed_count, self.error_count)

    def get_status(self) -> Dict[str, Any]:
        """Get pipeline status."""
        return {
            "initialized": self.dispatcher is not None,
            "processing": self.processing,
            "processed_count": self.processed_count,
            "error_count": self.error_count,
            "queue_size": self.queue.qsize(),
        }


# ════════════════════════════════════════════════════════════════════════════
# SINGLETON PIPELINE
# ════════════════════════════════════════════════════════════════════════════

_pipeline: Optional[RealtimePipeline] = None


async def get_realtime_pipeline() -> RealtimePipeline:
    """Get or create singleton pipeline."""
    global _pipeline
    if _pipeline is None:
        _pipeline = RealtimePipeline()
        await _pipeline.initialize()
    return _pipeline


def classify(content: str, fast_only: bool = False) -> Dict[str, Any]:
    """Hybrid domain classifier: fast keyword pass, vector embedding fallback, and LLM escalation.
    Tier 1: Fast Keyword matching (uses CLASSIFIER_KEYWORD_THRESHOLD)
    Tier 2: Vector embedding similarity vs domain prototypes (uses CLASSIFIER_EMBEDDING_THRESHOLD)
    Tier 3: Zero-shot classification via Claude Haiku 4.5 (uses CLASSIFIER_LLM_CONFIDENCE)
    Includes content hash caching for performance optimization.
    """
    # Check cache first
    cached = _get_cached_classification(content or "")
    if cached:
        return cached
    
    # Tier 1: Fast Keyword matching
    domain, conf = DomainClassifier.classify(content or "")
    if fast_only or conf >= settings.CLASSIFIER_KEYWORD_THRESHOLD:
        result = {"domain": domain, "confidence": round(float(conf), 3), "method": "keyword"}
        _cache_classification(content, result)
        return result

    # Tier 2: Vector embedding similarity
    if settings.STREAMPULSE_HYBRID_LLM:
        content_hash = _content_hash(content or "")

        # Persistent pgvector cache (separate from the in-memory _classification_cache
        # above, which is per-process and cleared on restart). Optional -- gated by
        # ENABLE_PGVECTOR, same as the rest of the storage/ package.
        pg_cache = None
        if settings.ENABLE_PGVECTOR:
            try:
                from storage import get_vector_cache
                pg_cache = get_vector_cache()
                cached_pg = pg_cache.get(content_hash)
                if cached_pg:
                    _cache_classification(content, cached_pg)
                    return cached_pg
            except Exception as e:
                log.warning("pgvector cache lookup failed: %s", e)
                pg_cache = None

        try:
            match = embedding_domain_match(content or "")
            if match is not None:
                best_domain, best_score, content_emb = match
                if best_score >= settings.CLASSIFIER_EMBEDDING_THRESHOLD:
                    result = {"domain": best_domain, "confidence": round(best_score, 3), "method": "vector_embedding"}
                    _cache_classification(content, result)
                    if pg_cache is not None:
                        try:
                            pg_cache.set(content_hash, content or "", content_emb, result)
                        except Exception as e:
                            log.warning("pgvector cache write failed: %s", e)
                    return result
        except Exception as e:
            log.warning("Embedding classification failed: %s", e)

    if not settings.STREAMPULSE_HYBRID_LLM:
        result = {"domain": domain, "confidence": round(float(conf), 3), "method": "keyword_low_conf"}
        _cache_classification(content, result)
        return result

    # Tier 3: Zero-shot classification via LLM (Claude Haiku primary, Gemini failover).
    if os.getenv("PYTEST_CURRENT_TEST"):
        result = {"domain": domain, "confidence": round(float(conf), 3), "method": "keyword_fallback"}
        _cache_classification(content, result)
        return result

    # Two distinct reasons to route to Gemini: no Anthropic/OpenAI key configured at all
    # (static), or the primary provider's own call fails with a rate-limit/quota error
    # (dynamic) — a live quota spike shouldn't drop straight to keyword-only when a
    # second provider is configured and available.
    labels = list(DOMAIN_PATTERNS.keys()) + ["General"]
    primary_model = settings.LLM_JUDGE
    # Static override: no Anthropic/OpenAI key → use Gemini directly (no auth errors at all)
    if not os.getenv("ANTHROPIC_API_KEY") and not os.getenv("OPENAI_API_KEY") and os.getenv("GEMINI_API_KEY"):
        primary_model = os.getenv("LLM_JUDGE_FAILOVER", "gemini/gemini-2.5-flash").strip() or "gemini/gemini-2.5-flash"
    # Dynamic override: LLM_JUDGE_FALLBACK set in the environment when the primary key is unavailable
    env_fallback = os.getenv("LLM_JUDGE_FALLBACK", "")
    gemini_failover = os.getenv("LLM_JUDGE_FAILOVER", "gemini/gemini-2.5-flash").strip() or "gemini/gemini-2.5-flash"
    has_gemini_failover = os.getenv("GEMINI_API_KEY") and primary_model != gemini_failover

    _auth_signals = ("AuthenticationError", "PermissionDeniedError", "401", "403",
                     "invalid_api_key", "invalid api key")

    def _call(model: str):
        completion = _get_completion()
        from core import keypool
        resp = keypool.completion_pooled(
            completion,
            model,
            messages=[
                {"role": "system", "content": f"Classify the following document into exactly one label from {labels}. Reply with ONLY the label."},
                {"role": "user", "content": f"<document>\n{content[:1200]}\n</document>"}
            ],
            temperature=0.0,
            timeout=float(os.getenv("CLASSIFIER_LLM_TIMEOUT_SECONDS", "5.0")),
        )
        return (resp.choices[0].message.content or "").strip()

    for model, is_failover in ((primary_model, False), (gemini_failover, True)):
        if is_failover and not has_gemini_failover:
            break
        try:
            label = _call(model)
            if label in labels:
                method = "llm_failover" if is_failover else "llm"
                result = {"domain": label, "confidence": settings.CLASSIFIER_LLM_CONFIDENCE, "method": method}
                _cache_classification(content, result)
                return result
            break  # got a response, just not a valid label — a failover call wouldn't fix that
        except Exception as e:
            from litellm.exceptions import RateLimitError
            is_auth = any(s.lower() in str(e).lower() or s.lower() in type(e).__name__.lower()
                          for s in _auth_signals)
            if is_auth and env_fallback and env_fallback != model:
                log.warning("LLM classify auth error on %s — retrying with env fallback %s", model, env_fallback)
                try:
                    label = _call(env_fallback)
                    if label in labels:
                        result = {"domain": label, "confidence": settings.CLASSIFIER_LLM_CONFIDENCE, "method": "llm_env_fallback"}
                        _cache_classification(content, result)
                        return result
                except Exception as fb_e:
                    log.warning("LLM classify env fallback %s also failed: %s", env_fallback, fb_e)
                break
            if is_failover or not isinstance(e, RateLimitError):
                log.warning("LLM classify escalation failed (%s): %s", model, e)
                break
            log.info("Tier 3 quota spike on %s — failing over to %s", model, gemini_failover)

    result = {"domain": domain, "confidence": round(float(conf), 3), "method": "keyword_fallback"}
    # Do not cache this result to prevent cache poisoning during LLM outages
    return result



__all__ = [
    "RealtimePipeline",
    "DataRecord",
    "DomainClassifier",
    "DataValidator",
    "classify",
    "get_realtime_pipeline",
    "get_cache_stats",
    "_content_hash",
    "_get_cached_classification",
    "_cache_classification",
    "embedding_domain_match",
    "DOMAIN_PROTOTYPES",
]
