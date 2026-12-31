from fastapi.testclient import TestClient

from api import app


def test_metrics_counts_requests_by_route_template():
    client = TestClient(app)
    client.get("/live")
    client.post("/pipeline/replay/abc123")
    body = client.get("/metrics").text
    assert 'path="/live"' in body
    assert "abc123" not in body
