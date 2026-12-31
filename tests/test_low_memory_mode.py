"""INFERENCE_MODE=api must never load a local embedding model (512 MB hosts)."""
from pipeline import classifier


def _fail_if_loaded(model):
    raise AssertionError("local embedding model loaded in api mode")


def test_api_mode_skips_embedding_tier(monkeypatch):
    monkeypatch.setattr(classifier.settings, "INFERENCE_MODE", "api")
    monkeypatch.setattr(classifier, "_local_embedder", _fail_if_loaded)
    monkeypatch.setattr(classifier, "_cached_proto_embeddings", None)

    assert classifier.embedding_domain_match("pump pressure dropped") is None
    classifier.warm_up()
    assert classifier.WARM.is_set()
