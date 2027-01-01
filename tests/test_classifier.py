"""DomainClassifier + hybrid classify + DataValidator tests (pure, offline)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from pipeline.classifier import DataValidator, DomainClassifier, classify  # noqa: E402


def test_keyword_classification_finance():
    domain, conf = DomainClassifier.classify("Q2 revenue and ebitda vs budget forecast")
    assert domain == "Finance" and conf > 0


def test_classify_module_returns_dict():
    # Dense enough in People keywords (7 matches / confidence=0.7) to clear
    # CLASSIFIER_KEYWORD_THRESHOLD on Tier 1 alone, keeping this test offline
    # (no embedding model load, no LLM call) per the module docstring.
    out = classify("headcount turnover engagement salary training recruitment retention")
    assert out["domain"] == "People"
    assert 0 <= out["confidence"] <= 1
    assert out["method"] == "keyword"


def test_classify_unknown_is_general():
    out = classify("the weather is nice today", fast_only=True)
    assert out["domain"] == "General"


def test_validate_numeric_strips_symbols():
    ok, val = DataValidator.validate_numeric("$1,234.50")
    assert ok and val == 1234.50
    ok2, _ = DataValidator.validate_numeric("not-a-number")
    assert not ok2


def test_deduplicate():
    from pipeline.classifier import DataRecord
    r = lambda: DataRecord("webhook", "Finance", "revenue", 1.0, "2026-01-01", {})
    out = DataValidator.deduplicate([r(), r()])
    assert len(out) == 1


def test_completion_import_is_lock_guarded_and_concurrent_safe():
    import concurrent.futures as cf
    from pipeline import classifier

    with cf.ThreadPoolExecutor(8) as ex:
        results = list(ex.map(lambda _: classifier._get_completion(), range(16)))
    assert all(callable(r) for r in results)
    assert len({id(r) for r in results}) == 1


def test_webhook_ingestion_keeps_the_value_and_timestamp(monkeypatch):
    import asyncio

    from pipeline.classifier import RealtimePipeline

    pipeline = RealtimePipeline()

    async def skip_storage(record):
        return None

    monkeypatch.setattr(pipeline, "process_record", skip_storage)
    captured = []
    monkeypatch.setattr("pipeline.classifier.DataRecord",
                        lambda **kw: captured.append(kw) or type("R", (), kw)())
    payload = {"metric": "revenue", "value": "1,250", "domain": "Finance",
               "timestamp": "2027-01-04"}
    asyncio.run(pipeline.ingest_from_webhook(payload))
    assert captured[0]["metric_value"] == 1250.0
    assert captured[0]["timestamp"] == "2027-01-04T00:00:00"
