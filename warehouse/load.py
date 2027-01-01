"""Incremental load into the `wh` schema.

    WAREHOUSE_URL=postgresql://... python -m warehouse.load --sample 100000
    WAREHOUSE_URL=postgresql://... python -m warehouse.load --file events.json
"""
from __future__ import annotations

import argparse
import json
import os
import random
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List

import psycopg
from psycopg.types.json import Jsonb

SQL = Path(__file__).parent / "sql"


def statements(name: str) -> Dict[str, str]:
    """The `-- name:` blocks of a SQL file, in file order."""
    parts = re.split(r"^-- name: (\w+)\n", (SQL / name).read_text(), flags=re.M)
    return dict(zip(parts[1::2], (p.strip() for p in parts[2::2])))


def create_schema(conn: psycopg.Connection) -> None:
    with conn.transaction():
        conn.execute((SQL / "schema.sql").read_text())


def load(conn: psycopg.Connection, events: Iterable[Dict[str, Any]] = ()) -> int:
    """Store the events and transform everything not yet processed, in one transaction.
    The lock keeps two loaders from moving the watermark past each other's rows."""
    with conn.transaction(), conn.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('wh.load'))")
        stored = 0
        with cur.copy("COPY wh.raw_event (payload) FROM STDIN") as copy:
            for event in events:
                copy.write_row([Jsonb(event)])
                stored += 1
        for statement in statements("transform.sql").values():
            cur.execute(statement)
    return stored


def check(conn: psycopg.Connection) -> Dict[str, int]:
    """Number of offending rows per data-quality check."""
    with conn.transaction():
        return {name: len(conn.execute(query).fetchall())
                for name, query in statements("checks.sql").items()}


def sample(count: int, seed: int = 7) -> Iterator[Dict[str, Any]]:
    """Invented transactions spread over one week."""
    rng = random.Random(seed)
    start = datetime(2027, 1, 1, tzinfo=timezone.utc)
    for i in range(count):
        merchant = rng.random() < 0.6
        yield {
            "txn_id": f"T{i:08d}",
            "sender": f"ACC-{rng.randrange(5000):05d}",
            "receiver": f"MER-{rng.randrange(200):03d}" if merchant
                        else f"ACC-{rng.randrange(5000):05d}",
            "amount": rng.randrange(500, 200_000, 500),
            "timestamp": (start + timedelta(seconds=rng.randrange(7 * 86400))).isoformat(),
            "status": "success" if rng.random() < 0.97 else "failed",
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--file", type=Path, help="JSON array of transactions")
    source.add_argument("--sample", type=int, help="generate this many invented transactions")
    args = parser.parse_args()
    url = os.environ.get("WAREHOUSE_URL")
    if not url:
        parser.error("set WAREHOUSE_URL to a PostgreSQL 16 database")
    events: Iterable[Dict[str, Any]] = ()
    if args.file:
        events = json.loads(args.file.read_text())
    elif args.sample:
        events = sample(args.sample)
    with psycopg.connect(url) as conn:
        create_schema(conn)
        print(f"stored {load(conn, events)} raw rows")
        failed: List[str] = []
        for name, count in check(conn).items():
            print(f"{'ok  ' if not count else 'FAIL'} {name}: {count}")
            if count:
                failed.append(name)
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
