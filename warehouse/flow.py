"""The same load as a Prefect flow, for scheduling and retries.

    WAREHOUSE_URL=postgresql://... python -m warehouse.flow events.json
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

import psycopg
from prefect import flow, task

from warehouse.load import check, create_schema, load


@task(retries=3, retry_delay_seconds=30)
def load_batch(events: List[Dict[str, Any]]) -> int:
    # Safe to retry: the load is one transaction and facts are keyed on txn_id.
    with psycopg.connect(os.environ["WAREHOUSE_URL"]) as conn:
        create_schema(conn)
        return load(conn, events)


@task
def check_quality() -> None:
    with psycopg.connect(os.environ["WAREHOUSE_URL"]) as conn:
        failed = {name: count for name, count in check(conn).items() if count}
    if failed:
        raise ValueError(f"data-quality checks failed: {failed}")


@flow(name="streampulse-warehouse-load")
def warehouse_load(path: str) -> int:
    stored = load_batch(json.loads(Path(path).read_text()))
    check_quality()
    return stored


if __name__ == "__main__":
    warehouse_load(sys.argv[1])
