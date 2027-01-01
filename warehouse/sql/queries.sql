-- name: daily_merchant_volume
SELECT d.day, a.account_id AS merchant, count(*) AS payments, sum(f.amount) AS volume
FROM wh.fact_transaction f
JOIN wh.dim_date d USING (date_key)
JOIN wh.dim_account a ON a.account_key = f.receiver_key
WHERE a.account_type = 'merchant' AND f.status = 'success'
  AND f.date_key BETWEEN 20270101 AND 20270107
GROUP BY d.day, a.account_id
ORDER BY d.day, volume DESC;

-- name: one_sender_history_with_running_total
SELECT f.occurred_at, f.amount,
       sum(f.amount) OVER (ORDER BY f.occurred_at, f.txn_id) AS running_total
FROM wh.fact_transaction f
JOIN wh.dim_account a ON a.account_key = f.sender_key
WHERE a.account_id = 'ACC-00042'
ORDER BY f.occurred_at, f.txn_id;

-- name: top_senders_per_day
SELECT day, account_id, volume
FROM (
    SELECT d.day, a.account_id, sum(f.amount) AS volume,
           rank() OVER (PARTITION BY d.day ORDER BY sum(f.amount) DESC) AS position
    FROM wh.fact_transaction f
    JOIN wh.dim_date d USING (date_key)
    JOIN wh.dim_account a ON a.account_key = f.sender_key
    GROUP BY d.day, a.account_id
) ranked
WHERE position <= 3
ORDER BY day, position;
