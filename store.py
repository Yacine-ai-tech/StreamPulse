"""
StreamPulse slim store — KPI metrics + ingestion logs only.

Dual backend, selected at import time:
  - PostgreSQL when POSTGRES_URL is set (production — durable across restarts/deploys).
    StreamPulse has its own dedicated database (not shared with sibling services).
    Tables keep the ``sp_`` prefix from when this database was multi-tenant; harmless
    to keep, no longer required for isolation.
  - SQLite fallback otherwise (zero-infrastructure local runs).

Chat, OCR, voice, OAuth, user functions are intentionally out of scope.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from core.config import settings
from core.logger import get_logger

log = get_logger(__name__)

_PG_URL = (getattr(settings, "POSTGRES_URL", "") or "").strip()
_PG = False
if _PG_URL:
    try:
        import psycopg
        from psycopg.rows import dict_row
        _PG = True
    except ImportError:
        log.warning("POSTGRES_URL set but psycopg not installed — falling back to SQLite")

_T_KPI = "sp_kpi_metrics"
_T_LOG = "sp_ingestion_log"

_SCHEMA_SQLITE = """
CREATE TABLE IF NOT EXISTS sp_assurance_txn (
    owner TEXT NOT NULL,
    txn_id TEXT NOT NULL,
    sender TEXT NOT NULL,
    receiver TEXT NOT NULL,
    amount BIGINT NOT NULL,
    ts TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sp_assurance ON sp_assurance_txn(owner, sender);

CREATE TABLE IF NOT EXISTS sp_kpi_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    period TEXT NOT NULL,
    category TEXT NOT NULL,
    metric TEXT NOT NULL,
    value REAL NOT NULL,
    unit TEXT,
    source TEXT,
    confidence REAL,
    owner_session_id TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sp_kpi_cat ON sp_kpi_metrics(category);
CREATE INDEX IF NOT EXISTS idx_sp_kpi_period ON sp_kpi_metrics(period);

CREATE TABLE IF NOT EXISTS sp_ingestion_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    records INTEGER DEFAULT 0,
    error TEXT,
    payload TEXT,
    owner_session_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_SCHEMA_PG = """
CREATE TABLE IF NOT EXISTS sp_assurance_txn (
    owner TEXT NOT NULL,
    txn_id TEXT NOT NULL,
    sender TEXT NOT NULL,
    receiver TEXT NOT NULL,
    amount BIGINT NOT NULL,
    ts TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sp_assurance ON sp_assurance_txn(owner, sender);

CREATE TABLE IF NOT EXISTS sp_kpi_metrics (
    id BIGSERIAL PRIMARY KEY,
    period TEXT NOT NULL,
    category TEXT NOT NULL,
    metric TEXT NOT NULL,
    value DOUBLE PRECISION NOT NULL,
    unit TEXT,
    source TEXT,
    confidence DOUBLE PRECISION,
    owner_session_id TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sp_kpi_cat ON sp_kpi_metrics(category);
CREATE INDEX IF NOT EXISTS idx_sp_kpi_period ON sp_kpi_metrics(period);

CREATE TABLE IF NOT EXISTS sp_ingestion_log (
    id BIGSERIAL PRIMARY KEY,
    source TEXT NOT NULL,
    status TEXT NOT NULL,
    records INTEGER DEFAULT 0,
    error TEXT,
    payload TEXT,
    owner_session_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

from contextlib import contextmanager
import threading

_DB_PATH = Path("streampulse.db")
_initialized = False

# A fresh psycopg.connect() per call (the old behavior) means every request pays a real
# TCP+TLS handshake to a remote Postgres for each of the up to 3 DB touches
# ingest_json makes — measured live as the dominant cost behind a ~6s average response
# time even for a request whose classification resolves free, in-process, at the
# keyword tier. A process-lifetime pool amortizes that handshake across requests instead.
_pool = None
_pool_lock = threading.Lock()


def _get_pool():
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:  # re-check inside the lock — another thread may have won the race
                from psycopg_pool import ConnectionPool
                pool_url = _PG_URL
                _pool = ConnectionPool(
                    pool_url,
                    min_size=0,
                    max_size=int(os.environ.get("PG_POOL_MAX_SIZE", "50")),
                    timeout=10.0,
                    max_idle=300,
                    reconnect_timeout=30,
                    reconnect_failed=None,
                    check=ConnectionPool.check_connection,
                    kwargs={"row_factory": dict_row, "connect_timeout": 5},
                    # open=True: with min_size=0 the pool is "ready" immediately and
                    # connections are still created lazily per checkout — open=False
                    # left the pool permanently closed, so every pool.connection()
                    # raised PoolClosed and PG was silently unused (all traffic fell
                    # back to SQLite — split-brain).
                    open=True,
                )
                log.info("✅ StreamPulse Postgres connection pool initialized (min=0, pooler enabled, scale-to-zero optimized)")
    return _pool


@contextmanager
def _conn():
    if _PG:
        # Only connection ACQUISITION may fall back to SQLite. The previous version
        # wrapped the `yield` in the same try/except, so any exception raised by the
        # caller inside `with _conn() as c:` was caught here and the generator
        # re-entered the SQLite branch — raising RuntimeError("generator didn't stop
        # after throw()") that masked the real error (split-brain: the failed PG call
        # was then retried against SQLite, writing to a different database).
        cm = None
        try:
            cm = _get_pool().connection(timeout=3.0)
            conn = cm.__enter__()
        except Exception as e:
            # Loud, deliberate fallback — PG is unreachable, serve this call from
            # SQLite rather than failing the request, but never silently.
            log.error("Postgres connection failed (%s) — falling back to SQLite for this call", e)
            c = sqlite3.connect(_DB_PATH)
            c.row_factory = sqlite3.Row
            c.executescript(_SCHEMA_SQLITE)
            try:
                with c:
                    yield c
            finally:
                c.close()
            return
        try:
            yield conn
        except BaseException:
            cm.__exit__(*sys.exc_info())
            raise
        else:
            cm.__exit__(None, None, None)
    else:
        c = sqlite3.connect(_DB_PATH)
        c.row_factory = sqlite3.Row
        c.executescript(_SCHEMA_SQLITE)
        try:
            with c:
                yield c
        finally:
            c.close()


def _clean_row(r: Any) -> Dict[str, Any]:
    if not r:
        return {}
    d = dict(r)
    for k, v in d.items():
        if isinstance(v, datetime):
            d[k] = v.isoformat()
    return d


def _q(sql: str, conn: Optional[Any] = None) -> str:
    """Translate sqlite-style placeholders for the active backend."""
    if conn is not None:
        return sql if isinstance(conn, sqlite3.Connection) else sql.replace("?", "%s")
    return sql.replace("?", "%s") if _PG else sql


def init_db() -> None:
    """Initialize tables (idempotent)."""
    global _initialized
    if _initialized:
        return
    with _conn() as c:
        if isinstance(c, sqlite3.Connection):
            c.executescript(_SCHEMA_SQLITE)
            for table in (_T_KPI, _T_LOG):
                try:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN owner_session_id TEXT")
                except sqlite3.OperationalError:
                    pass  # column already exists
        else:
            with c.cursor() as cur:
                # Multi-worker deployments (WEB_CONCURRENCY>1) start every worker process
                # concurrently, and each calls init_db() on its own first request — without
                # serializing, N processes running the same CREATE/ALTER TABLE DDL at once
                # deadlock on Postgres's AccessExclusiveLock for the relation (measured:
                # psycopg.errors.DeadlockDetected under real concurrent worker startup).
                # An advisory lock (arbitrary fixed key) makes the other workers simply wait
                # their turn instead of colliding; the DDL itself is already idempotent.
                cur.execute("SELECT pg_advisory_lock(727384910)")
                try:
                    cur.execute(_SCHEMA_PG)
                    # Idempotent migration for tables created before owner_session_id existed.
                    cur.execute(f"ALTER TABLE {_T_KPI} ADD COLUMN IF NOT EXISTS owner_session_id TEXT")
                    cur.execute(f"ALTER TABLE {_T_LOG} ADD COLUMN IF NOT EXISTS owner_session_id TEXT")
                finally:
                    cur.execute("SELECT pg_advisory_unlock(727384910)")
    _initialized = True
    log.info("store ready (backend=%s)", "postgres" if _PG else "sqlite")


def _demo_session_scoping_enabled() -> bool:
    return (os.environ.get("DEMO_SESSION_SCOPING") or "true").strip().lower() not in ("false", "0", "no", "off")


def store_kpi_metrics(records: List[Dict[str, Any]], owner_session_id: Optional[str] = None) -> int:
    """Insert classified metrics into persistent store. Returns count inserted.

    owner_session_id=None writes rows visible to every visitor. API ingestion only
    permits this for authenticated service callers or successfully signed webhooks.
    A visitor testing ingestion through the frontend UI gets their browser's
    X-Demo-Session-Id here instead, so their test data isn't shown to other visitors.
    Anonymous demo isolation, not production auth — see DEMO_SESSION_SCOPING.

    Batched as ONE multi-row INSERT instead of a per-record execute() loop — under a
    concurrent burst, N separate round-trip statements per request (each on a caller
    already blocking the event loop, see ingest_json's asyncio.to_thread wrapper) was
    the actual mechanism behind the historical 100% error rate at 1,000-request burst,
    not just "the event loop was blocked" in the abstract."""
    init_db()
    now = datetime.now(timezone.utc).isoformat()

    rows = []
    for r in records:
        try:
            val = r.get("value")
            try:
                num_val = float(val) if val is not None else 0.0
            except (ValueError, TypeError):
                num_val = 0.0

            conf = r.get("confidence")
            try:
                num_conf = float(conf) if conf is not None else 1.0
            except (ValueError, TypeError):
                num_conf = 1.0

            rows.append((
                str(r.get("period") or "N/A"),
                str(r.get("category") or "General"),
                str(r.get("metric") or "metric"),
                num_val,
                str(r.get("unit")) if r.get("unit") is not None else None,
                str(r.get("source")) if r.get("source") is not None else None,
                num_conf,
                owner_session_id,
                now,
            ))
        except Exception as e:
            log.warning("skip record %s: %s", r.get("metric"), e)

    if not rows:
        return 0

    cols = "(period, category, metric, value, unit, source, confidence, owner_session_id, created_at)"
    placeholders = ",".join(["(?,?,?,?,?,?,?,?,?)"] * len(rows))
    flat_params = [v for row in rows for v in row]
    sql = f"INSERT INTO {_T_KPI} {cols} VALUES {placeholders}"

    with _conn() as c:
        c.execute(_q(sql, c), flat_params)
    return len(rows)


def get_kpi_metrics(
    category: Optional[str] = None,
    metric_filter: Optional[str] = None,
    limit: int = 200,
    session_id: Optional[str] = None,
    include_seed: bool = False,
) -> List[Dict[str, Any]]:
    """Fetch KPI records, optionally filtered."""
    init_db()
    sql = f"SELECT * FROM {_T_KPI}"
    where: List[str] = []
    params: List[Any] = []
    if category:
        where.append("category = ?"); params.append(category)
    if metric_filter:
        where.append("metric LIKE ?"); params.append(f"%{metric_filter}%")
    if _demo_session_scoping_enabled() and session_id and session_id != "*":
        if include_seed:
            where.append("(owner_session_id IS NULL OR owner_session_id = ?)")
        else:
            where.append("owner_session_id = ?")
        params.append(session_id)
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id DESC LIMIT ?"; params.append(limit)
    with _conn() as c:
        rows = c.execute(_q(sql, c), params).fetchall()
    return [_clean_row(r) for r in rows]


def log_data_ingestion(source: str, status: str, records: int = 0,
                       error: Optional[str] = None, payload: Optional[Any] = None,
                       owner_session_id: Optional[str] = None) -> int:
    """Log an ingestion event. Returns the ID. See store_kpi_metrics for owner_session_id."""
    init_db()
    now = datetime.now(timezone.utc).isoformat()
    args = (source, status, records, error,
            json.dumps(payload)[:5000] if payload else None, owner_session_id, now, now)
    with _conn() as c:
        if not isinstance(c, sqlite3.Connection):
            row = c.execute(
                _q(f"INSERT INTO {_T_LOG} (source, status, records, error, payload, owner_session_id, created_at, updated_at) "
                   "VALUES (?,?,?,?,?,?,?,?) RETURNING id", c), args).fetchone()
            return int(row["id"])
        cur = c.execute(
            f"INSERT INTO {_T_LOG} (source, status, records, error, payload, owner_session_id, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)", args)
        return cur.lastrowid or 0


def update_ingestion_log(log_id: int, status: str, records: int = 0,
                         error: Optional[str] = None) -> None:
    init_db()
    now = datetime.now(timezone.utc).isoformat()
    with _conn() as c:
        c.execute(
            _q(f"UPDATE {_T_LOG} SET status=?, records=?, error=?, updated_at=? WHERE id=?", c),
            (status, records, error, now, log_id),
        )


def get_pipeline_history(
    limit: int = 100,
    session_id: Optional[str] = None,
    include_seed: bool = False,
    is_admin: bool = False,
) -> List[Dict[str, Any]]:
    if not is_admin:
        if not session_id or session_id == "*":
            return []
    init_db()
    sql = f"SELECT * FROM {_T_LOG}"
    params: List[Any] = []
    if not is_admin:
        if include_seed:
            sql += " WHERE (owner_session_id IS NULL OR owner_session_id = ?)"
        else:
            sql += " WHERE owner_session_id = ?"
        params.append(session_id)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    with _conn() as c:
        rows = c.execute(_q(sql, c), params).fetchall()
    return [_clean_row(r) for r in rows]


def get_ingestion_row(
    log_id: int,
    session_id: Optional[str] = None,
    include_seed: bool = False,
) -> Optional[Dict[str, Any]]:
    """session_id enforces ownership for /pipeline/replay: a log_id belonging to a
    different visitor's session returns None instead of that visitor's stored payload."""
    init_db()
    sql = f"SELECT * FROM {_T_LOG} WHERE id = ?"
    params: List[Any] = [log_id]
    if _demo_session_scoping_enabled() and session_id and session_id != "*":
        if include_seed:
            sql += " AND (owner_session_id IS NULL OR owner_session_id = ?)"
        else:
            sql += " AND owner_session_id = ?"
        params.append(session_id)
    with _conn() as c:
        row = c.execute(_q(sql, c), params).fetchone()
    return _clean_row(row) if row else None


def store_stats(session_id: Optional[str] = None, include_seed: bool = False) -> Dict[str, Any]:
    """Aggregate counters for /pipeline/status (real, from the persistent store).

    When session_id is provided without include_seed, returns strictly the stats
    belonging to this visitor's session so the UI reflects the user's activity.
    When session_id is None, '*', or include_seed is True, returns global platform totals."""
    init_db()
    recent_since = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()
    scoped = bool(session_id and session_id != "*" and _demo_session_scoping_enabled() and not include_seed)
    with _conn() as c:
        if scoped:
            events = c.execute(_q(f"SELECT COUNT(*) AS n FROM {_T_LOG} WHERE owner_session_id = ?", c), (session_id,)).fetchone()
            fails = c.execute(_q(f"SELECT COUNT(*) AS n FROM {_T_LOG} WHERE owner_session_id = ? AND (status != ? OR error IS NOT NULL)", c), (session_id, "completed")).fetchone()
            kpis = c.execute(_q(f"SELECT COUNT(*) AS n FROM {_T_KPI} WHERE owner_session_id = ?", c), (session_id,)).fetchone()
            srcs = c.execute(_q(f"SELECT COUNT(DISTINCT source) AS n FROM {_T_LOG} WHERE owner_session_id = ?", c), (session_id,)).fetchone()
            recent_events = c.execute(_q(f"SELECT COUNT(*) AS n FROM {_T_LOG} WHERE owner_session_id = ? AND updated_at >= ?", c), (session_id, recent_since)).fetchone()
            recent_fails = c.execute(_q(f"SELECT COUNT(*) AS n FROM {_T_LOG} WHERE owner_session_id = ? AND updated_at >= ? AND (status != ? OR error IS NOT NULL)", c), (session_id, recent_since, "completed")).fetchone()
        else:
            events = c.execute(_q(f"SELECT COUNT(*) AS n FROM {_T_LOG}", c)).fetchone()
            fails = c.execute(_q(f"SELECT COUNT(*) AS n FROM {_T_LOG} WHERE status != ? OR error IS NOT NULL", c), ("completed",)).fetchone()
            kpis = c.execute(_q(f"SELECT COUNT(*) AS n FROM {_T_KPI}", c)).fetchone()
            srcs = c.execute(_q(f"SELECT COUNT(DISTINCT source) AS n FROM {_T_LOG}", c)).fetchone()
            recent_events = c.execute(_q(f"SELECT COUNT(*) AS n FROM {_T_LOG} WHERE updated_at >= ?", c), (recent_since,)).fetchone()
            recent_fails = c.execute(_q(f"SELECT COUNT(*) AS n FROM {_T_LOG} WHERE updated_at >= ? AND (status != ? OR error IS NOT NULL)", c), (recent_since, "completed")).fetchone()
    g = lambda r: (r["n"] if isinstance(r, dict) else r[0]) or 0
    return {
        "ingestion_events": g(events),
        "failed_events": g(fails),
        "records_stored": g(kpis),
        "distinct_sources": g(srcs),
        "recent_ingestion_events": g(recent_events),
        "recent_failed_events": g(recent_fails),
        "recent_window_hours": 6,
        "backend": "postgres" if _PG else "sqlite",
        "session_scoped": scoped,
    }


def load_assurance_history(owner: str, senders: List[str]) -> List[Dict[str, Any]]:
    """Transactions this caller asked to have remembered, for the given accounts."""
    init_db()
    marks = ",".join("?" * len(senders))
    sql = ("SELECT txn_id, sender, receiver, amount, ts, status FROM sp_assurance_txn "
           f"WHERE owner = ? AND sender IN ({marks}) ORDER BY ts DESC LIMIT 5000")
    with _conn() as c:
        rows = c.execute(_q(sql, c), [owner, *senders]).fetchall()
    return [dict(r) for r in rows]


def save_assurance_history(owner: str, rows: List[tuple]) -> None:
    """Keep (txn_id, sender, receiver, amount, ts, status) rows for 24 hours."""
    init_db()
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(hours=24)).isoformat()
    values = ",".join(["(?,?,?,?,?,?,?,?)"] * len(rows))
    params = [v for row in rows for v in (owner, *row, now.isoformat())]
    with _conn() as c:
        c.execute(_q("DELETE FROM sp_assurance_txn WHERE created_at < ?", c), [cutoff])
        c.execute(_q("INSERT INTO sp_assurance_txn (owner, txn_id, sender, receiver, amount, ts, status, "
                     f"created_at) VALUES {values}", c), params)
