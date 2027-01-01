from datetime import datetime, timedelta, timezone

from pipeline.revenue_assurance import Limits, Transaction, analyze, synthetic_day

T0 = datetime(2027, 1, 4, 8, 0, tzinfo=timezone.utc)


def txn(txn_id, amount=1000, seconds=0, sender="A", receiver="B", status="success"):
    return Transaction(txn_id, sender, receiver, amount, T0 + timedelta(seconds=seconds), status)


def controls(result):
    return sorted(a["control"] for a in result["alerts"])


def test_ordinary_traffic_raises_nothing():
    ledger = [txn("1"), txn("2", amount=2000, seconds=900)]
    assert analyze(ledger, list(ledger))["alert_count"] == 0


def test_repeated_id_and_repeated_payment_are_different_controls():
    assert controls(analyze([txn("1"), txn("1", seconds=5)])) == ["duplicate_id"]
    assert controls(analyze([txn("1"), txn("2", seconds=60)])) == ["duplicate_payment"]
    assert controls(analyze([txn("1"), txn("2", seconds=61)])) == []


def test_velocity_triggers_only_above_the_limit():
    five = [txn(str(i), amount=1000 + i, seconds=i) for i in range(5)]
    assert controls(analyze(five)) == []
    six = five + [txn("5", amount=1005, seconds=5)]
    assert controls(analyze(six)) == ["velocity"]


def test_structuring_needs_several_amounts_under_the_limit():
    limits = Limits(single_amount_max=1000)
    two = [txn("1", 950, 0), txn("2", 960, 600)]
    assert controls(analyze(two, limits=limits)) == []
    assert controls(analyze(two + [txn("3", 970, 1200)], limits=limits)) == ["structuring"]


def test_reconciliation_reports_each_kind_of_gap():
    ledger = [txn("1", 100), txn("2", 200, 100), txn("3", 300, 200),
              txn("4", 400, 300, status="failed")]
    partner = [txn("2", 250, 100), txn("3", 300, 200, status="failed"), txn("9", 900, 400)]
    assert controls(analyze(ledger, partner)) == [
        "amount_mismatch", "missing_at_partner", "missing_in_ledger", "status_mismatch"]


def test_synthetic_day_contains_one_case_of_each_control():
    day = synthetic_day()
    assert analyze(day["ledger"], day["partner"])["by_control"] == {
        "duplicate_payment": 1, "velocity": 1, "amount_limit": 1, "structuring": 1,
        "missing_at_partner": 1, "amount_mismatch": 1, "missing_in_ledger": 1}


def test_endpoints():
    from fastapi.testclient import TestClient

    from api import app

    client = TestClient(app)
    demo = client.get("/assurance/demo")
    assert demo.status_code == 200 and demo.json()["alert_count"] == 7

    body = {"ledger": [{"txn_id": "1", "sender": "A", "receiver": "B", "amount": 2_000_000,
                        "timestamp": "2027-01-04T08:00:00Z"}]}
    response = client.post("/assurance/analyze", json=body)
    assert response.status_code == 200
    assert response.json()["by_control"] == {"amount_limit": 1}


def test_the_sample_can_be_posted_back_with_stricter_limits():
    from fastapi.testclient import TestClient

    from api import app

    client = TestClient(app)
    sample = client.get("/assurance/sample").json()
    usual = client.post("/assurance/analyze", json=sample).json()
    strict = client.post("/assurance/analyze",
                         json={**sample, "limits": {"single_amount_max": 10_000}}).json()
    assert usual == client.get("/assurance/demo").json()
    assert strict["by_control"]["amount_limit"] > usual["by_control"]["amount_limit"]


def test_remember_carries_history_between_calls():
    import uuid

    from fastapi.testclient import TestClient

    from api import app

    client = TestClient(app)
    account = f"ACC-{uuid.uuid4().hex[:8]}"
    session = {"X-Demo-Session-Id": uuid.uuid4().hex}

    def call(first, headers, remember=True):
        ledger = [{"txn_id": f"{account}-{i}", "sender": account, "receiver": f"R{i}", "amount": 1000,
                   "timestamp": f"2027-01-04T08:0{i}:00Z"} for i in range(first, first + 3)]
        response = client.post("/assurance/analyze", json={"ledger": ledger, "remember": remember},
                               headers=headers)
        assert response.status_code == 200, response.text
        return response.json()

    assert call(0, session)["alert_count"] == 0
    second = call(3, session)
    assert second["history_used"] == 3
    assert second["by_control"] == {"velocity": 1}
    # Another visitor, and a call that does not opt in, see no history.
    assert call(3, {"X-Demo-Session-Id": uuid.uuid4().hex})["alert_count"] == 0
    assert call(3, session, remember=False)["alert_count"] == 0
