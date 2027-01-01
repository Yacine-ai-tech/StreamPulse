# Warehouse model

A small star schema over Mobile Money style transactions, loaded incrementally into
PostgreSQL 16. All data is invented.

```text
wh.raw_event  ->  wh.rejected_event          (bad rows, with the reason)
      |
      v
wh.fact_transaction  ->  wh.dim_date, wh.dim_account (sender and receiver)
```

The grain of the fact table is one row per transaction id.

## Run it

```bash
export WAREHOUSE_URL=postgresql://user:password@localhost:5432/streampulse
python -m warehouse.load --sample 100000   # load, transform, run the checks
python -m warehouse.explain                # query plans with timings
python -m warehouse.flow events.json       # the same load as a Prefect flow
```

## How the load behaves

- Records are stored as received in `wh.raw_event`, then transformed from a watermark onwards.
- The load and the watermark move in one transaction, so a failed run leaves nothing half done.
- Reloading the same events adds no facts. A corrected transaction replaces the earlier one.
- A row that cannot be parsed goes to `wh.rejected_event` and does not stop the batch.
- `warehouse/sql/checks.sql` holds the quality checks. Each returns offending rows; the load
  exits with an error if any does.

## Reading the query plans

Measured with 100,000 sample rows on a laptop. Timings vary by machine; run
`python -m warehouse.explain` for yours. The queries are in `warehouse/sql/queries.sql`.

| Query | Time | What the plan shows |
|---|---|---|
| Daily merchant volume for a week | 153 ms | Sequential scan of the facts. The week holds almost every row, so an index would not help. |
| One sender's history with a running total | 0.3 ms | `fact_transaction_sender` finds 18 rows directly, then a window sum. |
| Top three senders per day | 458 ms | All 100,000 rows are aggregated before ranking. A daily summary table would be the next step if this ran often. |

## Limits

One machine, no partitioning and no slowly changing dimensions. Partitioning `fact_transaction`
by `date_key` becomes worthwhile when date filters exclude most of the table.
