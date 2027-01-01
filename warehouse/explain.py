"""Print the plan of each query in sql/queries.sql, with real timings."""
from __future__ import annotations

import os

import psycopg

from warehouse.load import statements

with psycopg.connect(os.environ["WAREHOUSE_URL"], autocommit=True) as conn:
    conn.execute("ANALYZE")
    for name, query in statements("queries.sql").items():
        print(f"== {name}")
        for (line,) in conn.execute("EXPLAIN (ANALYZE, COSTS OFF) " + query.rstrip(";")):
            print(line)
