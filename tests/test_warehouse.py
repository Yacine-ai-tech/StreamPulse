"""Warehouse load against a real PostgreSQL. Set TEST_POSTGRES_URL to run."""
import os

import pytest

psycopg = pytest.importorskip("psycopg")
URL = os.environ.get("TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(not URL, reason="TEST_POSTGRES_URL is not set")


@pytest.fixture()
def conn():
    from warehouse.load import create_schema

    with psycopg.connect(URL) as connection:
        with connection.transaction():
            connection.execute("DROP SCHEMA IF EXISTS wh CASCADE")
        create_schema(connection)
        yield connection
        # Leave nothing behind: one test damages a fact on purpose.
        connection.rollback()
        with connection.transaction():
            connection.execute("DROP SCHEMA wh CASCADE")


def event(txn_id="1", amount=1000, **extra):
    return {"txn_id": txn_id, "sender": "ACC-1", "receiver": "MER-1", "amount": amount,
            "timestamp": "2027-01-04T08:00:00+00:00", **extra}


def facts(conn):
    rows = conn.execute("SELECT txn_id, amount, status FROM wh.fact_transaction ORDER BY 1")
    return rows.fetchall()


def test_reloading_the_same_events_does_not_duplicate_facts(conn):
    from warehouse.load import check, load

    load(conn, [event("1"), event("2")])
    load(conn, [event("1"), event("2")])
    load(conn)
    assert facts(conn) == [("1", 1000, "success"), ("2", 1000, "success")]
    assert not any(check(conn).values())


def test_a_later_correction_replaces_the_fact(conn):
    from warehouse.load import check, load

    load(conn, [event("1", 1000)])
    load(conn, [event("1", 1200, status="failed")])
    assert facts(conn) == [("1", 1200, "failed")]
    assert not any(check(conn).values())


def test_bad_rows_are_kept_aside_with_a_reason(conn):
    from warehouse.load import check, load

    load(conn, [event("1"), event("2", amount="12,5"), {**event("3"), "sender": ""},
                {**event("4"), "timestamp": "yesterday-ish"}])
    reasons = [r for (r,) in conn.execute("SELECT reason FROM wh.rejected_event ORDER BY raw_id")]
    assert reasons == ["amount is not a whole number", "missing sender", "invalid timestamp"]
    assert [row[0] for row in facts(conn)] == ["1"]
    assert not any(check(conn).values())


def test_a_check_reports_a_damaged_fact(conn):
    from warehouse.load import check, load

    load(conn, [event("1")])
    with conn.transaction():
        conn.execute("UPDATE wh.fact_transaction SET amount = 1")
    assert check(conn)["facts_match_their_latest_source_row"] == 1
