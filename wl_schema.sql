-- White-Label Nifty 50 Intraday Signal Bot — Neon PostgreSQL Schema
-- All tables are idempotent and safe to run on first boot.

CREATE TABLE IF NOT EXISTS bot_users (
    chat_id      TEXT PRIMARY KEY,
    username     TEXT DEFAULT '',
    first_name   TEXT DEFAULT '',
    status       TEXT DEFAULT 'pending',          -- pending | trial | approved | expired | banned
    paid_until   DOUBLE PRECISION DEFAULT 0,      -- Unix epoch UTC
    free_used    INTEGER DEFAULT 0,               -- 0 = eligible for 1 free elite signal, 1 = used
    first_seen   DOUBLE PRECISION DEFAULT 0,
    last_seen    DOUBLE PRECISION DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_bot_users_status ON bot_users(status);
CREATE INDEX IF NOT EXISTS idx_bot_users_paid_until ON bot_users(paid_until);

-- Signal log generated per session day (IST)
CREATE TABLE IF NOT EXISTS orb_signals (
    day          TEXT NOT NULL,                   -- YYYY-MM-DD (IST)
    bar_ts       BIGINT NOT NULL,                 -- Unix epoch of 5m candle
    strike       INTEGER NOT NULL,
    cp           TEXT NOT NULL,                   -- CE | PE
    entry_spot   DOUBLE PRECISION NOT NULL,
    sl_level     DOUBLE PRECISION NOT NULL,
    score        INTEGER NOT NULL,                -- 0..100
    text         TEXT NOT NULL,
    PRIMARY KEY (day, bar_ts)
);

-- Deduplication table so alerts are never sent twice on restart
CREATE TABLE IF NOT EXISTS orb_notified (
    day          TEXT NOT NULL,
    bar_ts       BIGINT NOT NULL,
    sent_at      DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (day, bar_ts)
);

-- Tracks Telegram message IDs so "Buy This" buttons auto-expire after 1 hour
CREATE TABLE IF NOT EXISTS orb_messages (
    day          TEXT NOT NULL,
    bar_ts       BIGINT NOT NULL,
    chat_id      TEXT NOT NULL,
    message_id   BIGINT NOT NULL,
    sent_at      DOUBLE PRECISION NOT NULL,
    expired      INTEGER DEFAULT 0,
    PRIMARY KEY (day, bar_ts, chat_id)
);

-- Active positions when a subscriber taps "Buy This (Track Exit)"
CREATE TABLE IF NOT EXISTS tracked_trades (
    id           TEXT PRIMARY KEY,                -- "<day>:<bar_ts>:<chat_id>"
    day          TEXT NOT NULL,
    bar_ts       BIGINT NOT NULL,
    chat_id      TEXT NOT NULL,
    strike       INTEGER NOT NULL,
    cp           TEXT NOT NULL,
    sl_level     DOUBLE PRECISION DEFAULT 0,
    entry_spot   DOUBLE PRECISION DEFAULT 0,
    status       TEXT DEFAULT 'active',           -- active | alerted | closed
    created_at   DOUBLE PRECISION NOT NULL,
    trail_stage  INTEGER DEFAULT 0                -- 0=none, 1=cost_sl, 2=profit_lock
);

CREATE INDEX IF NOT EXISTS idx_tracked_active ON tracked_trades(status, chat_id);

-- Payment ledger (Telegram Stars / UPI / Gateway)
CREATE TABLE IF NOT EXISTS payments (
    id              BIGSERIAL PRIMARY KEY,
    chat_id         TEXT NOT NULL REFERENCES bot_users(chat_id) ON DELETE CASCADE,
    provider        TEXT NOT NULL,                -- stars | upi_manual | razorpay
    plan_days       INTEGER NOT NULL,             -- 7 | 30
    currency        TEXT NOT NULL,                -- XTR | INR
    amount          NUMERIC(12, 2) NOT NULL,
    provider_ref    TEXT DEFAULT '',              -- telegram_payment_charge_id / UPI ref / rzp_payment_id
    created_at      DOUBLE PRECISION NOT NULL
);

-- Operational throttle / dedupe tables
CREATE TABLE IF NOT EXISTS orb_scan (
    day          TEXT PRIMARY KEY,
    attempted    DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS news_scan (
    id           INTEGER PRIMARY KEY,
    attempted    DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS news_notified (
    key_hash     TEXT PRIMARY KEY,
    sent_at      DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS morning_sent (
    day          TEXT PRIMARY KEY,
    sent_at      DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS eod_sent (
    day          TEXT PRIMARY KEY,
    sent_at      DOUBLE PRECISION NOT NULL
);

-- ── SignalSutra channel + payment-proof tables ─────────────────────────────

-- Channel post dedupe: one row per (day, channel, kind) so cron re-runs
-- never double-post to the free / VIP Telegram channels.
CREATE TABLE IF NOT EXISTS channel_posts (
    day          TEXT NOT NULL,                   -- YYYY-MM-DD (IST)
    channel      TEXT NOT NULL,                   -- FREE | VIP
    kind         TEXT NOT NULL,                   -- morning | signal | eod | news
    ref          TEXT DEFAULT '',                 -- bar_ts / card id for signals
    sent_at      DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (day, channel, kind, ref)
);

-- Payment proofs forwarded from the bot to the admin DM (screenshot / UTR).
CREATE TABLE IF NOT EXISTS payment_requests (
    id           BIGSERIAL PRIMARY KEY,
    chat_id      TEXT NOT NULL,
    kind         TEXT NOT NULL,                   -- photo | text
    file_id      TEXT DEFAULT '',
    text         TEXT DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'pending', -- pending | approved | rejected
    created_at   DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_payment_requests_status ON payment_requests(status);