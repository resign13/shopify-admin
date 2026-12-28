-- Archived product attributes have no live FK: subsequent edits/deletions must not affect a close.
CREATE TABLE IF NOT EXISTS inventory_monthly_snapshots (
    month_end date PRIMARY KEY,
    captured_at timestamptz,
    source text NOT NULL DEFAULT 'automatic',
    recorded_at timestamptz NOT NULL DEFAULT statement_timestamp(),
    items jsonb NOT NULL CHECK (jsonb_typeof(items) = 'array'),
    CHECK (EXTRACT(DAY FROM (month_end + 1)) = 1),
    CHECK (
        (source = 'automatic' AND captured_at IS NOT NULL AND
         month_end = (captured_at AT TIME ZONE 'Asia/Shanghai')::date - 1 AND
         (captured_at AT TIME ZONE 'Asia/Shanghai')::time < TIME '00:05')
        OR (source = 'reconstructed-from-audit' AND captured_at IS NULL)
    )
);
