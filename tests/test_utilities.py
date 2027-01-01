from dataclasses import replace

from pipeline.utilities import Thresholds, analyze, synthetic_day


def found(result):
    return sorted((a["rule"], a["asset"]) for a in result["alerts"])


def test_each_planted_fault_is_reported_once():
    day = synthetic_day()
    assert found(analyze(day["pumps"], day["meters"])) == [
        ("dry_running", "PUMP-2"),
        ("index_went_backwards", "METER-C"),
        ("low_pressure", "PUMP-2"),
        ("night_flow", "METER-B"),
        ("overcurrent", "PUMP-3"),
    ]


def test_a_short_glitch_is_ignored():
    day = synthetic_day()
    glitch = [replace(r, current_a=30.0) if r.pump_id == "PUMP-1" and r is day["pumps"][0] else r
              for r in day["pumps"]]
    assert ("overcurrent", "PUMP-1") not in found(analyze(glitch, []))


def test_thresholds_change_the_result():
    day = synthetic_day()
    assert analyze(day["pumps"], [], Thresholds(max_current_a=30))["by_rule"].get("overcurrent") is None


def test_the_sample_can_be_posted_back():
    from fastapi.testclient import TestClient

    from api import app

    client = TestClient(app)
    sample = client.get("/utilities/sample").json()
    result = client.post("/utilities/analyze", json=sample).json()
    assert result["alert_count"] == 5
