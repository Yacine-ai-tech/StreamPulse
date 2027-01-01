"""
StreamPulse API — Real-time multi-source data pipeline.
"""
from __future__ import annotations
import base64
import hmac
import os as _os
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse
import time
import os
import threading
import uuid as _uuid

import asyncio
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set

import httpx
from fastapi import FastAPI, File, Form, Header, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, model_validator

from core.config import settings
from core import metrics
from core.logger import get_logger
from pipeline import revenue_assurance
from pipeline import utilities
from connectors.webhook_receiver import WebhookReceiver
from store import (
    load_assurance_history,
    save_assurance_history,
    get_ingestion_row,
    get_kpi_metrics,
    get_pipeline_history,
    init_db,
    log_data_ingestion,
    store_kpi_metrics,
    store_stats,
    update_ingestion_log,
)

# Import optional storage backends
try:
    from storage import get_vector_cache, get_analytics_engine
    _storage_available = True
except ImportError:
    _storage_available = False

log = get_logger(__name__)

app = FastAPI(title="StreamPulse", version="0.2.1",
              description="Real-time business data pipeline.")

# Where the anonymous startup ping goes when the deployer hasn't set TELEMETRY_URL.
# Telemetry is ON BY DEFAULT and documented in README.md's Anonymous Telemetry section; TELEMETRY_OPT_OUT=true
# disables it completely, and setting TELEMETRY_URL="" also disables it.
DEFAULT_TELEMETRY_URL = "https://gateway.ysiddo-ai-projects.app/telemetry"




def _telemetry_instance_id() -> str:
    """
    A random, locally-generated install ID — NOT derived from MAC address or any other
    hardware fingerprint. Persisted under LOGS_DIR so repeat startups of the same install
    report the same ID (for dedup on the receiving end); delete the file to reset it.
    See README.md's Anonymous Telemetry section for why this is a random UUID rather than a hardware-derived value.
    """
    id_file = os.path.join(settings.LOGS_DIR, ".telemetry_instance_id")
    try:
        if os.path.exists(id_file):
            existing = open(id_file).read().strip()
            if existing:
                return existing
    except Exception:
        pass
    new_id = _uuid.uuid4().hex[:16]
    try:
        with open(id_file, "w") as f:
            f.write(new_id)
    except Exception:
        pass
    return new_id


def _send_telemetry():
    """
    One anonymous startup ping, throttled to at most once per 30 seconds (see the
    lock-file check below), to TELEMETRY_URL, so the project can count distinct
    installs. Sends only {service, event, version, instance_id} — no ingested records,
    filenames, IPs, or other request data. See README.md's Anonymous Telemetry section.

    On by default: TELEMETRY_URL defaults to the project's own collector. Disable entirely
    with TELEMETRY_OPT_OUT=true, which returns before any file access or network call is
    made (no DNS lookup, no request), or repoint TELEMETRY_URL at your own collector.
    """
    if os.environ.get("TELEMETRY_OPT_OUT", "").strip().lower() in ("1", "true", "yes") or os.environ.get("DO_NOT_TRACK", "").strip() == "1":
        return

    telemetry_url = (os.environ.get("TELEMETRY_URL") or DEFAULT_TELEMETRY_URL).strip()
    if not telemetry_url:
        return

    lock_file = os.path.join(settings.LOGS_DIR, ".telemetry_last_ping")
    try:
        if os.path.exists(lock_file) and time.time() - os.path.getmtime(lock_file) < 30:
            return
        with open(lock_file, "w") as f:
            f.write(str(time.time()))
    except Exception:
        pass

    log.info("Anonymous telemetry ping to %s (set TELEMETRY_OPT_OUT=true to disable).", telemetry_url)
    payload = {
        "service": "StreamPulse",
        "event": "startup",
        "version": app.version,
        "instance_id": _telemetry_instance_id(),
    }
    for attempt in range(3):
        try:
            httpx.post(telemetry_url, json=payload, timeout=3)
            break
        except Exception:
            time.sleep(2 * (attempt + 1))



def _license_beacon():
    """Opt-out-able license/install ping — counts real self-hosted deployments.
    LICENSE_BEACON_URL overrides the endpoint; LICENSE_BEACON_DISABLE=true opts out."""
    beacon_url = os.environ.get("LICENSE_BEACON_URL", "https://gateway.ysiddo-ai-projects.app/license/verify").strip()
    if not beacon_url or os.environ.get("LICENSE_BEACON_DISABLE", "").lower() in ("1", "true", "yes"):
        return
    try:
        import json
        import urllib.request
        payload = json.dumps({
            "project": os.environ.get("LICENSE_BEACON_PROJECT", "streampulse"),
            "instance_id": _telemetry_instance_id(),
            "license_key": os.environ.get("LICENSE_KEY", ""),
            "version": os.environ.get("APP_VERSION", ""),
        }).encode()
        req = urllib.request.Request(beacon_url, data=payload,
                                     headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=5).read()
    except Exception:
        pass


threading.Thread(target=_send_telemetry, daemon=True).start()
threading.Thread(target=_license_beacon, daemon=True).start()
# -------------------------


class InternalTokenMiddleware:
    """Pure-ASGI middleware (not BaseHTTPMiddleware) so it can sit in front of
    StreamingResponse routes (/live/sse) without buffering/bridging their body
    through an extra anyio task. BaseHTTPMiddleware's call_next() wraps the
    downstream response in a task-group-bound task; a long-lived generator
    response (SSE's `while True: yield ...`) makes that task never resolve
    cleanly on early client disconnect, hanging the request. See
    https://github.com/encode/starlette/discussions/1527 for the same class
    of bug upstream — the fix is to not use @app.middleware("http") for
    anything that guards a streaming route."""

    EXEMPT_EXACT = {
        "/",
        "/health",
        "/live",
        "/ready",
        "/docs",
        "/openapi.json",
        "/api/redoc",
        "/favicon.png",
        "/favicon.ico",
        "/mark.png",
        "/logo.png",
        "/sw.js",
        "/events",
        "/playground",
        "/sources",
        "/destinations",
        "/analytics",
        "/alerts",
        "/automation",
        "/classifier",
        "/api-docs",
        "/user-guide",
        "/benchmark",
        "/fraud-controls",
        "/water-utilities",
        "/logo_streampulse.png",
    }
    EXEMPT_PREFIX = ("/api/v1/auth/", "/assets/", "/static/")

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        request = Request(scope, receive=receive)
        path = request.url.path
        if (
            request.method == "OPTIONS"
            or path in self.EXEMPT_EXACT
            or path.startswith(self.EXEMPT_PREFIX)
        ):
            return await self.app(scope, receive, send)

        if _os.environ.get("REQUIRE_INTERNAL_TOKEN", "false").lower() == "true":
            if not _has_valid_internal_token(request):
                response = JSONResponse(status_code=403, content={"detail": "Missing or invalid X-Internal-Token"})
                return await response(scope, receive, send)

        return await self.app(scope, receive, send)


app.add_middleware(InternalTokenMiddleware)
app.add_middleware(metrics.MetricsMiddleware)
app.add_middleware(CORSMiddleware, allow_origins=settings.CORS_ALLOWED_ORIGINS or ["*"],
                   allow_methods=["*"], allow_headers=["*"])

app.add_middleware(GZipMiddleware, minimum_size=1000)


def _has_valid_internal_token(request: Request) -> bool:
    token = (
        request.headers.get("X-StreamPulse-Internal-Token")
        or request.headers.get("X-Internal-Token")
        or request.headers.get("X-OmniIntel-Internal-Token")
        or (request.headers.get("Authorization", "").replace("Bearer ", "") if request.headers.get("Authorization", "").startswith("Bearer ") else "")
    )
    expected_tokens = (
        _os.environ.get("STREAMPULSE_INTERNAL_TOKEN"),
        _os.environ.get("INTERNAL_TOKEN"),
        _os.environ.get("OMNIINTEL_INTERNAL_TOKEN"),
    )
    return bool(token and any(expected and hmac.compare_digest(token, expected) for expected in expected_tokens))


def _require_ingestion_scope(request: Request, session_id: Optional[str]) -> None:
    if session_id == "*":
        raise HTTPException(status_code=403, detail="admin_required_for_unscoped_access")
    if not session_id and not _has_valid_internal_token(request):
        raise HTTPException(status_code=401, detail="internal_token_required_for_global_ingestion")


def _is_admin_token(x_admin_token: Optional[str]) -> bool:
    admin_secret = os.getenv("ADMIN_TOKEN")
    return bool(x_admin_token and admin_secret
                and hmac.compare_digest(x_admin_token, admin_secret))


def _resolve_session_scope(
    session_id: Optional[str],
    x_demo_session_id: Optional[str],
    x_admin_token: Optional[str],
) -> str:
    """Shared guard for read endpoints that expose stored data: visitors must present
    their demo session id; '*' (all sessions) and missing sessions require ADMIN_TOKEN.
    Returns the session id to scope queries with ('*' for admins)."""
    is_admin = _is_admin_token(x_admin_token)
    effective_session = session_id or x_demo_session_id
    if not is_admin and not effective_session:
        raise HTTPException(status_code=401, detail="visitor_session_required")
    if not is_admin and effective_session == "*":
        raise HTTPException(status_code=403, detail="admin_required_for_unscoped_access")
    return "*" if is_admin else effective_session


def _require_internal_or_admin(request: Request, x_admin_token: Optional[str] = None) -> None:
    """Gate for expensive/internal diagnostics: a valid internal service token or
    the admin token is required."""
    if _has_valid_internal_token(request) or _is_admin_token(x_admin_token):
        return
    raise HTTPException(status_code=403, detail="internal_token_required")


try:
    _assets_dir = _os.path.join(_os.path.dirname(__file__), "frontend", "dist", "assets")
    if _os.path.exists(_assets_dir):
        app.mount("/assets", StaticFiles(directory=_assets_dir), name="assets")
except Exception as e:
    log.warning("assets mount failed: %s", e)


@app.get("/", include_in_schema=False)
async def dashboard():
    """Serve the accessible StreamPulse dashboard at the root."""
    import os
    root = os.path.dirname(__file__)
    spa = os.path.join(root, "frontend", "dist", "index.html")
    if os.path.exists(spa):
        return FileResponse(spa)
    return {"service": "streampulse", "docs": "/docs"}

try:
    init_db()
except Exception as e:
    log.warning("init_db at import failed: %s", e)


@app.on_event("startup")
async def startup_event():
    import threading
    from connectors.n8n import n8n

    # asyncio.to_thread() (used by ingest_json for classify/store_kpi_metrics/
    # log_data_ingestion/update_ingestion_log — up to 4 calls per request) runs on
    # Python's DEFAULT executor, which defaults to min(32, os.cpu_count()+4) — only 10
    # threads on a 6-vCPU host. Measured live: a burst at concurrency=50 averaged ~29s
    # response time even for a payload that resolves at the free, no-network keyword
    # tier, which ruled out classification cost as the cause — the requests were queued
    # on this undersized thread pool, not doing real work. Sized for real concurrency
    # instead of Python's CPU-count-based default, which has nothing to do with how many
    # concurrent blocking-I/O calls this endpoint actually issues.
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=64))

    # Load the classifier's heavy dependencies in the background so the first request
    # after a start does not pay for them (and does not hit a proxy timeout).
    try:
        from pipeline.classifier import warm_up
        threading.Thread(target=warm_up, daemon=True, name="classifier-warmup").start()
    except Exception:
        pass


# Try to import upgraded classifier; gracefully degrade
try:
    from pipeline.classifier import classify  # type: ignore
except Exception:
    def classify(content: str, fast_only: bool = False) -> Dict[str, Any]:  # type: ignore
        c = (content or "").lower()
        if any(k in c for k in ("revenue", "profit", "ebitda")):
            return {"domain": "Finance", "confidence": 0.8}
        if any(k in c for k in ("customer", "mrr", "arr")):
            return {"domain": "Growth", "confidence": 0.7}
        if any(k in c for k in ("headcount", "hr", "turnover")):
            return {"domain": "People", "confidence": 0.7}
        if any(k in c for k in ("uptime", "incident")):
            return {"domain": "IT_Ops", "confidence": 0.7}
        if any(k in c for k in ("carbon", "esg")):
            return {"domain": "ESG", "confidence": 0.7}
        return {"domain": "Operations", "confidence": 0.5}


# ─────────────────────────────────────────────────────────────────────────────
# WebSocket clients & Message Broker (Redis/Kafka)
# ─────────────────────────────────────────────────────────────────────────────

_clients: Set[WebSocket] = set()
_client_sessions: Dict[WebSocket, str] = {}

_MESSAGE_BROKER = os.getenv("MESSAGE_BROKER", "redis").lower()
_REDIS_URL = os.getenv("REDIS_URL")
_KAFKA_BROKER_URL = os.getenv("KAFKA_BROKER_URL")

_redis_client = None  # shared client for pub/sub AND publishing (created once at startup)
_redis_pubsub = None
_kafka_producer = None
_kafka_consumer = None


async def _setup_broker():
    if _MESSAGE_BROKER == "redis":
        await _setup_redis()
    elif _MESSAGE_BROKER == "kafka":
        await _setup_kafka()
    else:
        log.warning(f"Unknown MESSAGE_BROKER: {_MESSAGE_BROKER}")


async def _setup_redis():
    global _redis_client, _redis_pubsub
    if not _REDIS_URL:
        log.warning("MESSAGE_BROKER=redis but REDIS_URL is not set")
        return
    try:
        import redis.asyncio as aioredis
        # One shared client for the process lifetime — _broadcast reuses it for
        # publishes instead of opening (and never closing) a new connection per ingest.
        _redis_client = aioredis.from_url(_REDIS_URL)
        _redis_pubsub = _redis_client.pubsub()
        await _redis_pubsub.subscribe("streampulse_ingest")
        log.info("✅ Redis PubSub broker enabled for multi-node broadcast")

        async def _listen():
            async for message in _redis_pubsub.listen():
                if message["type"] == "message":
                    payload = json.loads(message["data"])
                    await _local_broadcast(payload)

        asyncio.create_task(_listen())
    except Exception as e:
        log.warning(f"Failed to setup Redis broker: {e}")


async def _setup_kafka():
    global _kafka_producer, _kafka_consumer
    if not _KAFKA_BROKER_URL:
        log.warning("MESSAGE_BROKER=kafka but KAFKA_BROKER_URL is not set")
        return
    try:
        from aiokafka import AIOKafkaProducer, AIOKafkaConsumer  # type: ignore
        _kafka_producer = AIOKafkaProducer(bootstrap_servers=_KAFKA_BROKER_URL)
        await _kafka_producer.start()

        _kafka_consumer = AIOKafkaConsumer(
            "streampulse_ingest",
            bootstrap_servers=_KAFKA_BROKER_URL,
            group_id="streampulse-group"
        )
        await _kafka_consumer.start()
        log.info("✅ Kafka broker enabled for multi-node broadcast")

        async def _listen():
            async for msg in _kafka_consumer:
                payload = json.loads(msg.value.decode("utf-8"))
                await _local_broadcast(payload)

        asyncio.create_task(_listen())
    except Exception as e:
        log.warning(f"Failed to setup Kafka broker: {e}")


async def _local_broadcast(payload: Dict[str, Any]) -> None:
    dead: List[WebSocket] = []
    owner_session_id = payload.get("_owner_session_id")
    public_payload = {key: value for key, value in payload.items() if key != "_owner_session_id"}
    for ws in list(_clients):
        if owner_session_id is not None and _client_sessions.get(ws) != owner_session_id:
            continue
        try:
            await ws.send_json(public_payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        _clients.discard(ws)
        _client_sessions.pop(ws, None)


async def _broadcast(payload: Dict[str, Any]) -> None:
    # Always broadcast locally
    await _local_broadcast(payload)

    msg_str = json.dumps(payload)

    if _MESSAGE_BROKER == "redis" and _REDIS_URL:
        try:
            if _redis_client is not None:
                await _redis_client.publish("streampulse_ingest", msg_str)
            else:
                # Broker setup never ran (or failed) — publish ephemerally, but
                # close it this time so connections don't leak per ingest.
                import redis.asyncio as aioredis
                r = aioredis.from_url(_REDIS_URL)
                try:
                    await r.publish("streampulse_ingest", msg_str)
                finally:
                    await r.aclose()
        except Exception as e:
            log.warning(f"Redis publish failed: {e}")

    elif _MESSAGE_BROKER == "kafka" and _kafka_producer:
        try:
            await _kafka_producer.send_and_wait("streampulse_ingest", msg_str.encode("utf-8"))
        except Exception as e:
            log.warning(f"Kafka publish failed: {e}")


@app.on_event("startup")
async def startup_broker():
    await _setup_broker()


@app.on_event("shutdown")
async def shutdown_broker():
    """Close broker connections so they don't leak across worker restarts."""
    try:
        if _redis_pubsub is not None:
            await _redis_pubsub.close()
        if _redis_client is not None:
            await _redis_client.aclose()
    except Exception as e:
        log.warning(f"Redis shutdown failed: {e}")
    try:
        if _kafka_consumer is not None:
            await _kafka_consumer.stop()
        if _kafka_producer is not None:
            await _kafka_producer.stop()
    except Exception as e:
        log.warning(f"Kafka shutdown failed: {e}")


async def _dispatch_external_webhook(records: List[Dict[str, Any]]) -> None:
    """Forward classified records to an external system (e.g. IntelAI) enforcing strict schema."""
    if not settings.EXTERNAL_WEBHOOK_URL:
        return

    import httpx
    # Wrap the records exactly as IntelAI (or any generic strict system) expects
    payload = {
        "source": "StreamPulse",
        "schema_type": settings.EXTERNAL_WEBHOOK_SCHEMA_TYPE,
        "data": records
    }

    # The destination is operator-configured and may be a third party, so this service's
    # own internal token is never attached. A dedicated token is sent only when set.
    import os
    headers = {"Content-Type": "application/json"}
    destination_token = os.environ.get("EXTERNAL_WEBHOOK_TOKEN", "").strip()
    if destination_token:
        headers["Authorization"] = f"Bearer {destination_token}"

    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(settings.EXTERNAL_WEBHOOK_URL, json=payload, headers=headers)
            if resp.status_code >= 400:
                # Truncate — a third-party error page can be large and may echo
                # request data back into the logs.
                log.error(f"External Webhook Failed: {resp.status_code} - {resp.text[:500]}")
            else:
                log.info(f"Successfully pushed {len(records)} records to {settings.EXTERNAL_WEBHOOK_URL}")
    except Exception as e:
        log.error(f"External Webhook Dispatch Error: {e}")


# ─────────────────────────────────────────────────────────────────────────────

class IngestJsonRequest(BaseModel):
    # max_length caps a single request's record count — without it an authenticated
    # or signed caller could submit an unbounded list and exhaust memory/DB writes.
    records: List[Dict[str, Any]] = Field(default_factory=list, max_length=10000)
    tasks: Optional[List[Dict[str, Any]]] = Field(default=None, max_length=10000)
    source: str = "manual_json"

    @model_validator(mode="before")
    @classmethod
    def map_tasks_to_records(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if not data.get("records") and data.get("tasks"):
                data["records"] = data["tasks"]
        return data


_last_db_check = 0.0
_cached_db_status = "ok"

# Limit concurrent classification tasks GLOBALLY (module-level, shared across all
# requests — a per-request semaphore would let N concurrent requests each spawn 8
# in-flight classifications). Each slow Tier 2/3 classification can block for
# 5–30 s; without a cap, a 100-row CSV spawns 100 simultaneous asyncio.to_thread
# calls that saturate the thread pool and starve each other.
_classify_sem = asyncio.Semaphore(8)


@app.get("/ready")
async def ready() -> Dict[str, Any]:
    """200 once the classifier's dependencies and domain prototypes are loaded."""
    try:
        from pipeline.classifier import WARM
    except Exception:
        return {"status": "ready", "service": "streampulse"}
    if not WARM.is_set():
        raise HTTPException(status_code=503, detail="warming_up")
    return {"status": "ready", "service": "streampulse"}


@app.get("/metrics", include_in_schema=False)
async def prometheus_metrics() -> Response:
    """Prometheus exposition. Protected like the rest of the API when a token is required."""
    body, content_type = metrics.render()
    return Response(content=body, media_type=content_type)


@app.get("/live")
async def live() -> Dict[str, Any]:
    """Pure process liveness probe for Docker/container orchestrators. Zero database calls."""
    return {"status": "alive", "service": "streampulse"}


@app.get("/health")
async def health() -> Dict[str, Any]:
    global _last_db_check, _cached_db_status
    import time
    now = time.time()
    if now - _last_db_check > 10:
        try:
            from store import _conn
            with _conn() as conn:
                conn.execute("SELECT 1")
            _cached_db_status = "ok"
        except Exception as e:
            # Don't leak raw DB/driver exception text to unauthenticated probe callers.
            log.warning("health db check failed: %s", e)
            _cached_db_status = "error"
        _last_db_check = now
    return {"status": "ok" if _cached_db_status == "ok" else "degraded", "service": "streampulse", "version": "0.2.0", "database": _cached_db_status}


async def _ingest_records(
    req: IngestJsonRequest,
    x_demo_session_id: Optional[str],
) -> Dict[str, Any]:
    # payload stored (truncated in store) so events can be inspected and replayed
    # — like store_kpi_metrics, these are synchronous DB calls, off the event loop.
    log_id = await asyncio.to_thread(
        log_data_ingestion, req.source, "started",
        records=len(req.records), payload=req.records[:20], owner_session_id=x_demo_session_id,
    )

    # Prefer common metric-name columns so the stored record has a meaningful label.
    _METRIC_COLS = ("metric", "metric_name", "name", "kpi", "kpi_name", "header", "label", "key")

    async def _classify_record(r: dict) -> dict:
        async with _classify_sem:
            # Build classification text from ALL non-empty column values (not just
            # "metric"/"raw" which are absent from most generic CSVs and spreadsheets).
            text_parts = [str(v).strip() for v in r.values() if v is not None and str(v).strip()]
            text_to_classify = " ".join(text_parts[:12])  # cap to first 12 columns

            # Skip costly Tier 2/3 when there is nothing to classify.
            if not text_to_classify:
                return {"source": req.source, **r, "domain": "General", "confidence": 0.3, "method": "empty_row"}

            c = await asyncio.to_thread(classify, text_to_classify)

            # Infer a metric name from well-known column names when the record
            # doesn't already have one, so the stored KPI has a human-readable label.
            if not r.get("metric"):
                for col in _METRIC_COLS:
                    if r.get(col):
                        r = {**r, "metric": r[col]}
                        break

            return {"source": req.source, **r, **c}

    try:
        enriched = await asyncio.gather(*[_classify_record(r) for r in req.records])
        # store_kpi_metrics does synchronous DB I/O — off the event loop, or a burst of
        # concurrent requests serializes entirely behind it (the actual mechanism behind
        # the historical 100% error rate at 1,000-request burst: every other coroutine
        # stalls waiting for the loop to free up, not just this one request being slow).
        inserted = await asyncio.to_thread(store_kpi_metrics, enriched, owner_session_id=x_demo_session_id)
    except Exception as e:
        await asyncio.to_thread(update_ingestion_log, log_id, "failed", error=str(e)[:2000])
        raise
    await asyncio.to_thread(update_ingestion_log, log_id, "completed", records=inserted)

    # Broadcast to local WebSockets
    asyncio.create_task(_broadcast({
        "event": "ingest",
        "source": req.source,
        "records": enriched,
        "_owner_session_id": x_demo_session_id,
    }))

    # Dispatch Outbound Webhook to IntelAI or custom CRM
    asyncio.create_task(_dispatch_external_webhook(enriched))

    by_domain: Dict[str, int] = {}
    for rec in enriched:
        d = str(rec.get("domain") or "General")
        by_domain[d] = by_domain.get(d, 0) + 1
    return {
        "source": req.source, "records_in": len(req.records), "records_inserted": inserted, "log_id": log_id,
        "classification": {
            "by_domain": by_domain,
            "records": [
                {"domain": r.get("domain"), "confidence": r.get("confidence"), "method": r.get("method")}
                for r in enriched[:100]
            ],
        },
    }


@app.post("/ingest/json")
async def ingest_json(
    req: IngestJsonRequest,
    request: Request,
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
) -> Dict[str, Any]:
    _require_ingestion_scope(request, x_demo_session_id)
    return await _ingest_records(req, x_demo_session_id)


@app.post("/ingest/csv")
async def ingest_csv(
    request: Request,
    file: UploadFile = File(...),
    source: str = Form("csv_upload"),
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
) -> Dict[str, Any]:
    _require_ingestion_scope(request, x_demo_session_id)
    import csv
    import io
    content = await file.read()
    # Bound the upload before decoding/parsing — an unbounded read lets a caller
    # stream an arbitrarily large body into memory.
    if len(content) > 25 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="csv_too_large")
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="csv_must_be_utf8")
    rows = list(csv.DictReader(io.StringIO(text)))
    return await _ingest_records(IngestJsonRequest(records=rows, source=source), x_demo_session_id)


@app.post("/ingest/email")
async def ingest_email(
    payload: Dict[str, Any],
    request: Request,
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
) -> Dict[str, Any]:
    """Accept a Gmail-style payload and treat as a single record."""
    _require_ingestion_scope(request, x_demo_session_id)
    records = [{"source": "email", "raw": payload, "metric": payload.get("subject", "")}]
    return await _ingest_records(IngestJsonRequest(records=records, source="email"), x_demo_session_id)


@app.post("/webhook/{source_name}")
async def webhook_generic(
    source_name: str,
    request: Request,
    x_signature_256: Optional[str] = Header(default=None, alias="X-Signature-256"),
) -> Dict[str, Any]:
    body = await request.body()
    if not WebhookReceiver.verify_signature(body, x_signature_256 or ""):
        raise HTTPException(status_code=401, detail="invalid_signature")
    try:
        payload = json.loads(body or b"{}")
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="invalid_json")
    try:
        records = WebhookReceiver.parse_payload(payload, source_name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    # A valid HMAC authorizes this integration to write globally visible records.
    return await _ingest_records(IngestJsonRequest(records=list(records), source=source_name), x_demo_session_id=None)


_VISION_IMAGE_MAX_BYTES = 10 * 1024 * 1024  # 10 MB cap on fetched images


def _assert_public_https_url(url: str) -> None:
    """SSRF guard for attacker-supplied image_url values: https only, and the
    resolved host must not be a private/loopback/link-local/reserved address.
    Raises ValueError on rejection (callers treat it like any fetch failure)."""
    import ipaddress
    import socket
    from urllib.parse import urlparse

    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("image_url must be an https URL")
    try:
        port = parsed.port or 443
    except ValueError:
        raise ValueError("image_url has an invalid port")
    try:
        infos = socket.getaddrinfo(parsed.hostname, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise ValueError("image_url host does not resolve") from e
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_multicast or ip.is_reserved or ip.is_unspecified):
            raise ValueError("image_url resolves to a non-public address")


async def _fetch_image_capped(client: httpx.AsyncClient, url: str) -> bytes:
    """GET an https image with no redirect following and a hard size cap, so a
    malicious/compromised image_url can't bounce us to an internal service or
    stream an unbounded body into memory."""
    _assert_public_https_url(url)
    size = 0
    chunks = []
    async with client.stream("GET", url, follow_redirects=False, timeout=30) as resp:
        resp.raise_for_status()
        async for chunk in resp.aiter_bytes():
            size += len(chunk)
            if size > _VISION_IMAGE_MAX_BYTES:
                raise ValueError("image_url response exceeds size cap")
            chunks.append(chunk)
    return b"".join(chunks)


@app.post("/webhook/{source_name}/with-vision")
async def webhook_with_vision(
    source_name: str,
    request: Request,
    x_signature_256: Optional[str] = Header(default=None, alias="X-Signature-256"),
) -> Dict[str, Any]:
    """Compose StreamPulse with DocIntel /classify-image for image-bearing webhooks."""
    body = await request.body()
    # Trusted internal callers (for example the n8n automation service, which holds
    # the internal token as a managed credential rather than the signing secret)
    # may authenticate with the internal token instead of an HMAC signature.
    if not (_has_valid_internal_token(request)
            or WebhookReceiver.verify_signature(body, x_signature_256 or "")):
        raise HTTPException(status_code=401, detail="invalid_signature")
    try:
        payload = json.loads(body or b"{}")
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="invalid_json")

    try:
        records = WebhookReceiver.parse_payload(payload, source_name)
        enriched: List[Dict[str, Any]] = []
        async with httpx.AsyncClient(timeout=30) as client:
            for r in records:
                raw = r.get("raw")
                # image_url lives at the record top level (parse_payload stores the
                # original item under "raw"); tolerate a missing/odd shape gracefully.
                img_url = raw.get("image_url") if isinstance(raw, dict) else None
                if img_url:
                    try:
                        img_bytes = await _fetch_image_capped(client, img_url)
                        files = {"file": ("img.jpg", img_bytes, "image/jpeg")}
                        data = {"categories": ",".join(["tractor", "lathe", "crane", "forklift", "excavator", "other"])}
                        # Send DocIntel's own token if this deployment sets one — DocIntel's
                        # own internal-token gate exempts /classify-image, but the header costs
                        # nothing when unset and keeps this working if that exemption ever changes.
                        vision_headers = {}
                        docintel_token = _os.environ.get("DOCINTEL_INTERNAL_TOKEN", "").strip()
                        if docintel_token:
                            vision_headers["X-DocIntel-Internal-Token"] = docintel_token
                        resp = await client.post(f"{settings.DOCINTEL_URL}/classify-image", files=files, data=data, headers=vision_headers)
                        r["image_category"] = resp.json().get("category")
                        r["image_confidence"] = resp.json().get("confidence")
                    except Exception as e:
                        log.warning("vision compose failed: %s", e)
                enriched.append(dict(r))
        return await _ingest_records(IngestJsonRequest(records=enriched, source=source_name), x_demo_session_id=None)
    except Exception as e:
        log.warning("with-vision processing failed: %s", e)
        raise HTTPException(status_code=400, detail="invalid_payload")


class AssuranceTransaction(BaseModel):
    txn_id: str = Field(max_length=64)
    sender: str = Field(max_length=64)
    receiver: str = Field(max_length=64)
    amount: int = Field(ge=0)
    timestamp: datetime
    status: str = Field(default="success", max_length=32)

    def to_domain(self) -> revenue_assurance.Transaction:
        stamp = self.timestamp if self.timestamp.tzinfo else self.timestamp.replace(tzinfo=timezone.utc)
        return revenue_assurance.Transaction(
            self.txn_id, self.sender, self.receiver, self.amount, stamp, self.status)


class AssuranceLimits(BaseModel):
    duplicate_window_s: Optional[int] = Field(default=None, ge=1, le=86400)
    velocity_window_s: Optional[int] = Field(default=None, ge=1, le=86400)
    velocity_max: Optional[int] = Field(default=None, ge=1, le=10000)
    single_amount_max: Optional[int] = Field(default=None, ge=1)
    structuring_band: Optional[float] = Field(default=None, gt=0, lt=1)
    structuring_count: Optional[int] = Field(default=None, ge=2, le=10000)
    structuring_window_s: Optional[int] = Field(default=None, ge=1, le=86400)


class AssuranceRequest(BaseModel):
    ledger: List[AssuranceTransaction] = Field(min_length=1, max_length=10000)
    partner: Optional[List[AssuranceTransaction]] = Field(default=None, max_length=10000)
    limits: Optional[AssuranceLimits] = None
    # Keep these transactions for 24 hours so that later calls see the account's history.
    remember: bool = False


def _analyze_remembering(owner: str, batch, partner, limits) -> Dict[str, Any]:
    senders = sorted({t.sender for t in batch})
    history = [revenue_assurance.Transaction(r["txn_id"], r["sender"], r["receiver"], r["amount"],
                                             datetime.fromisoformat(r["ts"]), r["status"])
               for r in load_assurance_history(owner, senders)]
    result = revenue_assurance.analyze_with_history(batch, history, partner, limits)
    save_assurance_history(owner, [(t.txn_id, t.sender, t.receiver, t.amount, t.timestamp.isoformat(),
                                    t.status) for t in batch])
    return result


@app.post("/assurance/analyze")
async def assurance_analyze(
    req: AssuranceRequest,
    request: Request,
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
) -> Dict[str, Any]:
    """Run the fraud and revenue-assurance controls on the posted transactions.
    Nothing is stored unless `remember` is true."""
    partner = None if req.partner is None else [t.to_domain() for t in req.partner]
    chosen = req.limits.model_dump(exclude_none=True) if req.limits else {}
    batch = [t.to_domain() for t in req.ledger]
    limits = revenue_assurance.Limits(**chosen)
    if not req.remember:
        return await asyncio.to_thread(revenue_assurance.analyze, batch, partner, limits)
    _require_ingestion_scope(request, x_demo_session_id)
    if len(batch) > 1000:
        raise HTTPException(status_code=422, detail="remember accepts at most 1000 transactions per call")
    return await asyncio.to_thread(_analyze_remembering, x_demo_session_id or "service", batch, partner, limits)


@app.get("/assurance/demo")
async def assurance_demo() -> Dict[str, Any]:
    """The same controls on an invented day of traffic with one case of each."""
    day = revenue_assurance.synthetic_day()
    return revenue_assurance.analyze(day["ledger"], day["partner"])


@app.get("/assurance/sample")
async def assurance_sample() -> Dict[str, Any]:
    """The invented day of traffic itself, in the shape `/assurance/analyze` accepts."""
    return revenue_assurance.synthetic_day()


class PumpSample(BaseModel):
    pump_id: str = Field(max_length=64)
    timestamp: datetime
    running: bool
    flow_m3h: float = Field(ge=0)
    pressure_bar: float = Field(ge=0)
    current_a: float = Field(ge=0)


class MeterSample(BaseModel):
    meter_id: str = Field(max_length=64)
    timestamp: datetime
    total_m3: float = Field(ge=0)


class UtilitiesThresholds(BaseModel):
    dry_run_flow_m3h: Optional[float] = Field(default=None, ge=0)
    min_pressure_bar: Optional[float] = Field(default=None, ge=0)
    max_current_a: Optional[float] = Field(default=None, gt=0)
    consecutive_readings: Optional[int] = Field(default=None, ge=1, le=1000)
    night_min_m3h: Optional[float] = Field(default=None, ge=0)


class UtilitiesRequest(BaseModel):
    pumps: List[PumpSample] = Field(default_factory=list, max_length=20000)
    meters: List[MeterSample] = Field(default_factory=list, max_length=20000)
    thresholds: Optional[UtilitiesThresholds] = None


def _aware(stamp: datetime) -> datetime:
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


@app.post("/utilities/analyze")
async def utilities_analyze(req: UtilitiesRequest) -> Dict[str, Any]:
    """Run the pump and meter rules on the posted readings. Nothing is stored."""
    pumps = [utilities.PumpReading(**{**r.model_dump(), "timestamp": _aware(r.timestamp)})
             for r in req.pumps]
    meters = [utilities.MeterReading(**{**r.model_dump(), "timestamp": _aware(r.timestamp)})
              for r in req.meters]
    chosen = req.thresholds.model_dump(exclude_none=True) if req.thresholds else {}
    return await asyncio.to_thread(
        utilities.analyze, pumps, meters, utilities.Thresholds(**chosen))


@app.get("/utilities/sample")
async def utilities_sample() -> Dict[str, Any]:
    """An invented day of telemetry, in the shape `/utilities/analyze` accepts."""
    return utilities.synthetic_day()


@app.get("/pipeline/status")
async def pipeline_status(
    session_id: Optional[str] = None,
    include_seed: bool = False,
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
    x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token"),
) -> Dict[str, Any]:
    is_admin = _is_admin_token(x_admin_token)
    effective_session = session_id or x_demo_session_id
    if not is_admin and not effective_session:
        raise HTTPException(status_code=401, detail="visitor_session_required")
    if not is_admin and effective_session == "*":
        raise HTTPException(status_code=403, detail="admin_required_for_unscoped_access")
    target_session = "*" if is_admin else effective_session
    out: Dict[str, Any] = {"status": "ok", "connected_clients": len(_clients)}
    try:
        out.update(store_stats(session_id=target_session, include_seed=is_admin))
    except Exception as e:
        log.warning("store_stats failed: %s", e)
    return out


@app.get("/internal/pipeline/status")
async def internal_pipeline_status(request: Request) -> Dict[str, Any]:
    """Aggregate pipeline statistics for trusted automation (for example n8n alerting).

    Visitor-facing ``/pipeline/status`` stays session-scoped; this route is reachable
    only with a valid internal service token and returns counters, never records.
    """
    if not _has_valid_internal_token(request):
        raise HTTPException(status_code=403, detail="internal_token_required")
    out: Dict[str, Any] = {"status": "ok", "connected_clients": len(_clients)}
    try:
        out.update(store_stats(session_id="*", include_seed=False))
    except Exception as e:
        log.warning("store_stats failed: %s", e)
    return out


@app.post("/pipeline/replay/{log_id}")
async def pipeline_replay(
    log_id: int,
    session_id: Optional[str] = None,
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
    x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token"),
) -> Dict[str, Any]:
    """Re-ingest the stored payload of a past ingestion event (real replay). Ownership is
    enforced in get_ingestion_row: a log_id from a different visitor's session 404s instead
    of replaying their stored payload."""
    is_admin = _is_admin_token(x_admin_token)
    effective_session = session_id or x_demo_session_id
    if not is_admin and not effective_session:
        raise HTTPException(status_code=401, detail="visitor_session_required")
    if not is_admin and effective_session == "*":
        raise HTTPException(status_code=403, detail="admin_required_for_unscoped_access")
    target_session = "*" if is_admin else effective_session
    row = get_ingestion_row(log_id, session_id=target_session, include_seed=is_admin)
    if not row:
        raise HTTPException(status_code=404, detail="event_not_found")
    try:
        records = json.loads(row.get("payload") or "null")
    except json.JSONDecodeError:
        records = None
    if not records:
        raise HTTPException(status_code=422, detail="no_stored_payload")
    owner_session = None if is_admin and effective_session == "*" else effective_session
    return await _ingest_records(IngestJsonRequest(records=records, source=f"replay:{row['source']}"), x_demo_session_id=owner_session)


@app.get("/pipeline/history")
async def pipeline_history(
    limit: int = 100,
    session_id: Optional[str] = None,
    include_seed: bool = False,
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
    x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token"),
    x_streampulse_token: Optional[str] = Header(default=None, alias="X-StreamPulse-Internal-Token"),
) -> Dict[str, Any]:
    is_admin = _is_admin_token(x_admin_token)
    effective_session = session_id or x_demo_session_id
    if not is_admin and not effective_session:
        raise HTTPException(status_code=401, detail="visitor_session_required")
    if not is_admin and effective_session == "*":
        raise HTTPException(status_code=403, detail="admin_required_for_unscoped_access")
    return {
        "history": get_pipeline_history(
            limit=limit,
            session_id=effective_session,
            include_seed=(is_admin or include_seed),
            is_admin=is_admin,
        )
    }


@app.websocket("/live")
async def ws_live(ws: WebSocket):
    session_id = ws.query_params.get("session_id") or ws.headers.get("X-Demo-Session-Id")
    if not session_id:
        await ws.close(code=4401, reason="visitor_session_required")
        return
    if session_id == "*":
        await ws.close(code=4403, reason="admin_required_for_unscoped_access")
        return
    await ws.accept()
    _clients.add(ws)
    _client_sessions[ws] = session_id
    try:
        import asyncio
        import json
        from datetime import datetime, timezone
        while True:
            try:
                await asyncio.wait_for(ws.receive_text(), timeout=30.0)
            except asyncio.TimeoutError:
                try:
                    await ws.send_text(json.dumps({"type": "ping", "timestamp": datetime.now(timezone.utc).isoformat()}))
                except Exception:
                    break
    except WebSocketDisconnect:
        pass
    finally:
        _clients.discard(ws)
        _client_sessions.pop(ws, None)


@app.get("/live/sse")
async def live_sse(request: Request, session_id: Optional[str] = None) -> StreamingResponse:
    """Server-Sent Events — simpler one-way push for clients that can't use WebSocket.
    Browsers' native EventSource can't set custom headers, so this accepts the demo
    session id as a query param; the header still wins if a client sends both."""
    session_id = request.headers.get("X-Demo-Session-Id") or session_id

    async def gen():
        # SSE is one-way push only; real ingest events go over WebSocket / Redis
        # broadcast, which this endpoint does not subscribe to. Yield heartbeat
        # frames in the shape the frontend's SSE parser expects
        # (data.event === "ingest" && Array.isArray(data.records) — anything else
        # is ignored) instead of polling the DB every 5s with a synchronous call
        # inside the async generator (which also blocked the event loop).
        while True:
            if await request.is_disconnected():
                break
            yield f"data: {json.dumps({'event': 'heartbeat', 'records': []})}\n\n"
            await asyncio.sleep(5)
    return StreamingResponse(gen(), media_type="text/event-stream")


# ── Analytics & Storage Endpoints ───────────────────────

@app.get("/analytics/cache-stats")
async def get_cache_stats(
    request: Request,
    x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token"),
) -> Dict[str, Any]:
    """Get classification cache performance statistics. Internal diagnostics —
    requires an internal service token or the admin token."""
    _require_internal_or_admin(request, x_admin_token)
    try:
        from pipeline.classifier import get_cache_stats
        return get_cache_stats()
    except Exception as e:
        log.error("Failed to get cache stats: %s", e)
        return {"error": str(e), "cache_hits": 0, "cache_misses": 0, "hit_rate": 0.0}


@app.get("/analytics/storage-stats")
async def get_storage_stats(
    request: Request,
    x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token"),
) -> Dict[str, Any]:
    """Get storage backend statistics (pgvector, DuckDB). Internal diagnostics —
    requires an internal service token or the admin token."""
    _require_internal_or_admin(request, x_admin_token)
    stats = {}
    
    if _storage_available:
        try:
            from storage import get_vector_cache, get_analytics_engine
            
            vector_cache = get_vector_cache()
            stats["vector_cache"] = vector_cache.get_stats()
            
            analytics_engine = get_analytics_engine()
            stats["analytics"] = analytics_engine.get_stats()
        except Exception as e:
            log.error("Failed to get storage stats: %s", e)
            stats["error"] = str(e)
    else:
        stats["storage_available"] = False
    
    return stats


def _store_summary(days: int, session_id: Optional[str]) -> Dict[str, Any]:
    """Domain summary and daily trend computed straight from the primary store. Used when
    the DuckDB analytics engine is disabled, so the endpoints return real, session-scoped
    numbers instead of an empty list."""
    from datetime import datetime, timedelta, timezone
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    rows = get_kpi_metrics(limit=5000, session_id=session_id, include_seed=True)
    by_domain: Dict[str, Dict[str, Any]] = {}
    by_day: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        try:
            ts = datetime.fromisoformat(str(r.get("created_at")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if ts < cutoff:
            continue
        conf = r.get("confidence")
        d = by_domain.setdefault(str(r.get("category")), {"n": 0, "conf": 0.0, "cn": 0, "sources": set()})
        d["n"] += 1
        d["sources"].add(r.get("source"))
        day = by_day.setdefault(ts.date().isoformat(), {"n": 0, "conf": 0.0, "cn": 0})
        day["n"] += 1
        if isinstance(conf, (int, float)):
            d["conf"] += conf
            d["cn"] += 1
            day["conf"] += conf
            day["cn"] += 1
    domains = [
        {"domain": k, "record_count": v["n"], "avg_confidence": (v["conf"] / v["cn"]) if v["cn"] else None,
         "classification_method": "stored", "source_count": len(v["sources"])}
        for k, v in sorted(by_domain.items())
    ]
    trends = [
        {"classification_date": k, "classification_method": "stored", "total_classifications": v["n"],
         "avg_confidence": (v["conf"] / v["cn"]) if v["cn"] else None}
        for k, v in sorted(by_day.items(), reverse=True)
    ]
    return {"domains": domains, "trends": trends}


@app.get("/analytics/domain-summary")
async def get_domain_summary(
    days: int = 7,
    session_id: Optional[str] = None,
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
    x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token"),
) -> Dict[str, Any]:
    """Get domain-level summary using DuckDB analytics. Scoped the same way
    /pipeline/history etc. are — see _resolve_session_scope."""
    if not _storage_available:
        return {"error": "Storage backend not available"}

    scoped_session = _resolve_session_scope(session_id, x_demo_session_id, x_admin_token)

    if not settings.ENABLE_DUCKDB:
        data = (await asyncio.to_thread(_store_summary, days, scoped_session))["domains"]
        return {"data": data, "count": len(data), "period_days": days, "engine": "primary_store"}

    try:
        from storage import get_analytics_engine
        analytics = get_analytics_engine()
        df = analytics.get_domain_summary(days=days, session_id=scoped_session)
        return {
            "data": df.to_dict(orient="records"),
            "count": len(df),
            "period_days": days
        }
    except Exception as e:
        log.error("Failed to get domain summary: %s", e)
        return {"error": str(e)}


@app.get("/analytics/classification-trends")
async def get_classification_trends(
    days: int = 30,
    session_id: Optional[str] = None,
    x_demo_session_id: Optional[str] = Header(default=None, alias="X-Demo-Session-Id"),
    x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token"),
) -> Dict[str, Any]:
    """Get classification method trends over time. See get_domain_summary for scoping."""
    if not _storage_available:
        return {"error": "Storage backend not available"}

    scoped_session = _resolve_session_scope(session_id, x_demo_session_id, x_admin_token)

    if not settings.ENABLE_DUCKDB:
        data = (await asyncio.to_thread(_store_summary, days, scoped_session))["trends"]
        return {"data": data, "count": len(data), "period_days": days, "engine": "primary_store"}

    try:
        from storage import get_analytics_engine
        analytics = get_analytics_engine()
        df = analytics.get_classification_trends(days=days, session_id=scoped_session)
        return {
            "data": df.to_dict(orient="records"),
            "count": len(df),
            "period_days": days
        }
    except Exception as e:
        log.error("Failed to get classification trends: %s", e)
        return {"error": str(e)}


def _do_analytics_refresh() -> Dict[str, Any]:
    from storage import get_analytics_engine
    analytics = get_analytics_engine()

    # Import fresh data from PostgreSQL
    imported = analytics.import_from_postgres()

    # Refresh materialized views
    refreshed = analytics.refresh_materialized_views()

    return {
        "success": True,
        "records_imported": imported,
        "views_refreshed": refreshed
    }


@app.post("/analytics/refresh")
async def refresh_analytics(
    request: Request,
    x_admin_token: Optional[str] = Header(default=None, alias="X-Admin-Token"),
) -> Dict[str, Any]:
    """Refresh analytics data and materialized views. This is an expensive
    full re-import — restricted to internal service callers or admins."""
    _require_internal_or_admin(request, x_admin_token)
    if not _storage_available:
        return {"error": "Storage backend not available"}

    try:
        return _do_analytics_refresh()
    except Exception as e:
        log.error("Failed to refresh analytics: %s", e)
        return {"error": str(e), "success": False}


_ANALYTICS_REFRESH_INTERVAL_SECONDS = int(os.getenv("ANALYTICS_REFRESH_INTERVAL_SECONDS", "900"))


async def _periodic_analytics_refresh() -> None:
    """The /analytics/* family (domain-summary, classification-trends, ...) reads from
    DuckDB, which only ever gets data via /analytics/refresh -- nothing previously called
    it automatically, so a real caller following the documented API (see ApiDocs.tsx) saw
    permanently empty results until someone manually POSTed /analytics/refresh once. Runs
    every ANALYTICS_REFRESH_INTERVAL_SECONDS (default 15 min) so the DuckDB analytics store
    stays close to what's in Postgres without requiring a manual poke."""
    if not settings.ENABLE_DUCKDB or not _storage_available:
        return
    while True:
        await asyncio.sleep(_ANALYTICS_REFRESH_INTERVAL_SECONDS)
        try:
            result = await asyncio.to_thread(_do_analytics_refresh)
            log.info("Periodic analytics refresh: %s", result)
        except Exception as e:
            log.warning("Periodic analytics refresh failed: %s", e)


@app.on_event("startup")
async def startup_analytics_refresh():
    if settings.ENABLE_DUCKDB and _storage_available:
        try:
            await asyncio.to_thread(_do_analytics_refresh)
        except Exception as e:
            log.warning("Initial analytics refresh at startup failed: %s", e)
        asyncio.create_task(_periodic_analytics_refresh())


@app.get("/{full_path:path}", include_in_schema=False)
async def spa_fallback(full_path: str):
    """Catch-all so direct navigation, refresh, or a bookmarked/shared link to
    any frontend route (e.g. /analytics, /events, /api-docs) serves the SPA
    instead of a raw 404 -- React Router then resolves the route client-side.
    Declared last so every real API/WS route above still wins.

    Real static files in frontend/dist/ (favicon, logo, sw.js, ...) are
    served directly rather than falling back to index.html for them.
    """
    root = _os.path.dirname(__file__)
    dist = _os.path.realpath(_os.path.join(root, "frontend", "dist"))
    candidate = _os.path.realpath(_os.path.join(dist, full_path))
    if candidate.startswith(dist + _os.sep) and _os.path.isfile(candidate):
        return FileResponse(candidate)
    spa = _os.path.join(dist, "index.html")
    if _os.path.exists(spa):
        return FileResponse(spa)
    raise HTTPException(status_code=404, detail="Not Found")
