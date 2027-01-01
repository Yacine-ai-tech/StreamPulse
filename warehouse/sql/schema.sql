-- A small star schema for Mobile Money style transactions.
CREATE SCHEMA IF NOT EXISTS wh;

-- Every record exactly as received. Append only: corrections arrive as new rows.
CREATE TABLE IF NOT EXISTS wh.raw_event (
    raw_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    payload     jsonb NOT NULL,
    received_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS wh.rejected_event (
    raw_id bigint PRIMARY KEY REFERENCES wh.raw_event,
    reason text NOT NULL
);

-- The last raw row the transform has processed.
CREATE TABLE IF NOT EXISTS wh.load_watermark (
    only_row    boolean PRIMARY KEY DEFAULT true CHECK (only_row),
    last_raw_id bigint NOT NULL
);
INSERT INTO wh.load_watermark (last_raw_id) VALUES (0) ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS wh.dim_account (
    account_key  integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    account_id   text NOT NULL UNIQUE,
    account_type text NOT NULL CHECK (account_type IN ('customer', 'merchant'))
);

CREATE TABLE IF NOT EXISTS wh.dim_date (
    date_key    integer PRIMARY KEY,          -- YYYYMMDD
    day         date NOT NULL UNIQUE,
    month       date NOT NULL,
    iso_weekday smallint NOT NULL
);

CREATE TABLE IF NOT EXISTS wh.fact_transaction (
    txn_id       text PRIMARY KEY,
    date_key     integer NOT NULL REFERENCES wh.dim_date,
    sender_key   integer NOT NULL REFERENCES wh.dim_account,
    receiver_key integer NOT NULL REFERENCES wh.dim_account,
    occurred_at  timestamptz NOT NULL,
    amount       bigint NOT NULL CHECK (amount >= 0),
    status       text NOT NULL,
    raw_id       bigint NOT NULL REFERENCES wh.raw_event
);
CREATE INDEX IF NOT EXISTS fact_transaction_date ON wh.fact_transaction (date_key);
CREATE INDEX IF NOT EXISTS fact_transaction_sender
    ON wh.fact_transaction (sender_key, occurred_at);
