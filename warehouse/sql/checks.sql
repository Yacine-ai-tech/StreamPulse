-- Data-quality checks. Each query returns the offending rows, so an empty result is a pass.

-- name: every_valid_transaction_is_in_the_fact_table
SELECT DISTINCT r.payload->>'txn_id'
FROM wh.raw_event r
CROSS JOIN wh.load_watermark w
WHERE r.raw_id <= w.last_raw_id
  AND NOT EXISTS (SELECT 1 FROM wh.rejected_event x WHERE x.raw_id = r.raw_id)
  AND NOT EXISTS (SELECT 1 FROM wh.fact_transaction f WHERE f.txn_id = r.payload->>'txn_id');

-- name: facts_match_their_latest_source_row
SELECT f.txn_id
FROM wh.fact_transaction f
JOIN wh.raw_event r USING (raw_id)
WHERE f.amount <> (r.payload->>'amount')::bigint;

-- name: date_key_matches_timestamp
SELECT txn_id FROM wh.fact_transaction
WHERE date_key <> to_char(occurred_at AT TIME ZONE 'UTC', 'YYYYMMDD')::int;

-- name: statuses_are_known
SELECT txn_id FROM wh.fact_transaction WHERE status NOT IN ('success', 'failed', 'pending');

-- name: no_unprocessed_rows
SELECT r.raw_id FROM wh.raw_event r, wh.load_watermark w WHERE r.raw_id > w.last_raw_id;
