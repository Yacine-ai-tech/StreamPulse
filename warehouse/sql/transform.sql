-- Processes raw rows after the watermark. Running it again with no new rows changes nothing.

-- name: reject
INSERT INTO wh.rejected_event (raw_id, reason)
SELECT raw_id,
       CASE
           WHEN coalesce(payload->>'txn_id', '') = '' THEN 'missing txn_id'
           WHEN coalesce(payload->>'sender', '') = '' THEN 'missing sender'
           WHEN coalesce(payload->>'receiver', '') = '' THEN 'missing receiver'
           WHEN coalesce(payload->>'amount', '') !~ '^[0-9]{1,15}$' THEN 'amount is not a whole number'
           ELSE 'invalid timestamp'
       END
FROM wh.raw_event, wh.load_watermark w
WHERE raw_id > w.last_raw_id
  AND (coalesce(payload->>'txn_id', '') = ''
       OR coalesce(payload->>'sender', '') = ''
       OR coalesce(payload->>'receiver', '') = ''
       OR coalesce(payload->>'amount', '') !~ '^[0-9]{1,15}$'
       OR NOT pg_input_is_valid(coalesce(payload->>'timestamp', ''), 'timestamptz'))
ON CONFLICT DO NOTHING;

-- name: batch
CREATE TEMPORARY TABLE batch ON COMMIT DROP AS
SELECT DISTINCT ON (payload->>'txn_id')
       payload->>'txn_id'                        AS txn_id,
       payload->>'sender'                        AS sender,
       payload->>'receiver'                      AS receiver,
       (payload->>'amount')::bigint              AS amount,
       (payload->>'timestamp')::timestamptz      AS occurred_at,
       coalesce(payload->>'status', 'success')   AS status,
       r.raw_id
FROM wh.raw_event r
CROSS JOIN wh.load_watermark w
WHERE r.raw_id > w.last_raw_id
  AND NOT EXISTS (SELECT 1 FROM wh.rejected_event x WHERE x.raw_id = r.raw_id)
ORDER BY payload->>'txn_id', r.raw_id DESC;      -- the latest version of a transaction wins

-- name: accounts
INSERT INTO wh.dim_account (account_id, account_type)
SELECT id, CASE WHEN id LIKE 'MER-%' THEN 'merchant' ELSE 'customer' END
FROM (SELECT sender AS id FROM batch UNION SELECT receiver FROM batch) ids
ON CONFLICT (account_id) DO NOTHING;

-- name: dates
INSERT INTO wh.dim_date (date_key, day, month, iso_weekday)
SELECT DISTINCT to_char(d, 'YYYYMMDD')::int, d, date_trunc('month', d)::date, extract(isodow FROM d)
FROM (SELECT (occurred_at AT TIME ZONE 'UTC')::date AS d FROM batch) days
ON CONFLICT DO NOTHING;

-- name: facts
INSERT INTO wh.fact_transaction
    (txn_id, date_key, sender_key, receiver_key, occurred_at, amount, status, raw_id)
SELECT b.txn_id, to_char(b.occurred_at AT TIME ZONE 'UTC', 'YYYYMMDD')::int,
       s.account_key, r.account_key, b.occurred_at, b.amount, b.status, b.raw_id
FROM batch b
JOIN wh.dim_account s ON s.account_id = b.sender
JOIN wh.dim_account r ON r.account_id = b.receiver
ON CONFLICT (txn_id) DO UPDATE SET
    date_key = excluded.date_key, sender_key = excluded.sender_key,
    receiver_key = excluded.receiver_key, occurred_at = excluded.occurred_at,
    amount = excluded.amount, status = excluded.status, raw_id = excluded.raw_id;

-- name: watermark
UPDATE wh.load_watermark
SET last_raw_id = greatest(last_raw_id, (SELECT coalesce(max(raw_id), 0) FROM wh.raw_event));
