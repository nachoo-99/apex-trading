-- =============================================================================
-- APEX TRADING — Phase 1 schema
-- =============================================================================
-- This file is mounted into the TimescaleDB container's
-- /docker-entrypoint-initdb.d/ directory by docker-compose, so it runs on
-- first boot of an empty volume. Idempotent via IF NOT EXISTS.
--
-- Design notes
-- ------------
-- * High-frequency time-series (market_data, fills, regime_history) are
--   TimescaleDB hypertables partitioned by time.
-- * Every monetary column is NUMERIC(20, 8) — enough for satoshi-scale
--   precision on crypto plus headroom for total-portfolio notional.
-- * client_order_id is the idempotency key (fault-tolerance rule 3) with
--   a UNIQUE constraint so duplicate submits hit a constraint violation,
--   not a double-send.
-- * Enums mirror the Python StrEnums in models.py. If you rename one there,
--   update it here in the same PR.
-- =============================================================================

CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS timescaledb;

-- -----------------------------------------------------------------------------
-- Enums
-- -----------------------------------------------------------------------------

DO $$ BEGIN
    CREATE TYPE order_side       AS ENUM ('buy', 'sell');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE order_type       AS ENUM ('market', 'limit', 'stop', 'stop_limit');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE time_in_force    AS ENUM ('day', 'gtc', 'ioc', 'fok');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE order_status     AS ENUM (
        'pending', 'submitted', 'partially_filled',
        'filled', 'cancelled', 'rejected', 'expired'
    );
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE signal_action    AS ENUM (
        'enter_long', 'enter_short', 'exit_long', 'exit_short'
    );
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE trade_status     AS ENUM ('open', 'closed');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    CREATE TYPE market_regime    AS ENUM ('trending', 'ranging', 'volatile', 'unknown');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;


-- -----------------------------------------------------------------------------
-- market_data (hypertable)
-- -----------------------------------------------------------------------------
-- One row per tick or OHLCV bar. Partitioned by timestamp, chunked weekly.
-- (symbol, ts) must be the PK so upserts are idempotent if we backfill.

CREATE TABLE IF NOT EXISTS market_data (
    symbol          TEXT        NOT NULL,
    ts              TIMESTAMPTZ NOT NULL,
    open            NUMERIC(20, 8),
    high            NUMERIC(20, 8),
    low             NUMERIC(20, 8),
    close           NUMERIC(20, 8),
    volume          NUMERIC(20, 8),
    source          TEXT        NOT NULL DEFAULT 'broker',
    PRIMARY KEY (symbol, ts)
);

SELECT create_hypertable(
    'market_data', 'ts',
    chunk_time_interval => INTERVAL '7 days',
    if_not_exists       => TRUE
);

CREATE INDEX IF NOT EXISTS idx_market_data_symbol_ts
    ON market_data (symbol, ts DESC);


-- -----------------------------------------------------------------------------
-- signals
-- -----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS signals (
    id              UUID        PRIMARY KEY,
    strategy_id     TEXT        NOT NULL,
    symbol          TEXT        NOT NULL,
    action          signal_action NOT NULL,
    confidence      REAL        NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    target_price    NUMERIC(20, 8),
    stop_loss       NUMERIC(20, 8),
    take_profit     NUMERIC(20, 8),
    quantity_hint   NUMERIC(20, 8),
    features        JSONB       NOT NULL DEFAULT '{}'::jsonb,
    regime          market_regime NOT NULL DEFAULT 'unknown',
    metadata        JSONB       NOT NULL DEFAULT '{}'::jsonb,
    generated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_signals_strategy_time
    ON signals (strategy_id, generated_at DESC);
CREATE INDEX IF NOT EXISTS idx_signals_symbol_time
    ON signals (symbol, generated_at DESC);


-- -----------------------------------------------------------------------------
-- orders
-- -----------------------------------------------------------------------------
-- client_order_id is UNIQUE — duplicate submits raise a constraint error.

CREATE TABLE IF NOT EXISTS orders (
    id                  UUID        PRIMARY KEY,
    client_order_id     UUID        NOT NULL UNIQUE,
    broker_order_id     TEXT,
    signal_id           UUID        REFERENCES signals(id),

    symbol              TEXT        NOT NULL,
    side                order_side  NOT NULL,
    order_type          order_type  NOT NULL,
    quantity            NUMERIC(20, 8) NOT NULL CHECK (quantity > 0),
    limit_price         NUMERIC(20, 8),
    stop_price          NUMERIC(20, 8),
    time_in_force       time_in_force NOT NULL DEFAULT 'day',

    status              order_status NOT NULL DEFAULT 'pending',
    filled_quantity     NUMERIC(20, 8) NOT NULL DEFAULT 0,
    average_fill_price  NUMERIC(20, 8),

    submitted_at        TIMESTAMPTZ,
    filled_at           TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_orders_status     ON orders (status);
CREATE INDEX IF NOT EXISTS idx_orders_symbol     ON orders (symbol);
CREATE INDEX IF NOT EXISTS idx_orders_broker_id  ON orders (broker_order_id)
    WHERE broker_order_id IS NOT NULL;


-- -----------------------------------------------------------------------------
-- fills (hypertable — many fills per day in prod)
-- -----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS fills (
    id                  UUID        NOT NULL,
    order_id            UUID        NOT NULL REFERENCES orders(id),
    client_order_id     UUID        NOT NULL,
    broker_fill_id      TEXT        NOT NULL,
    symbol              TEXT        NOT NULL,
    side                order_side  NOT NULL,
    quantity            NUMERIC(20, 8) NOT NULL CHECK (quantity > 0),
    price               NUMERIC(20, 8) NOT NULL CHECK (price > 0),
    commission          NUMERIC(20, 8) NOT NULL DEFAULT 0,
    filled_at           TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (id, filled_at),
    UNIQUE (broker_fill_id, filled_at)
);

SELECT create_hypertable(
    'fills', 'filled_at',
    chunk_time_interval => INTERVAL '30 days',
    if_not_exists       => TRUE
);

CREATE INDEX IF NOT EXISTS idx_fills_order ON fills (order_id, filled_at DESC);


-- -----------------------------------------------------------------------------
-- positions
-- -----------------------------------------------------------------------------
-- One row per symbol. Updated in-place by the reconciler + fill handler.
-- We keep a history table (positions_history) for audit — Phase 2.

CREATE TABLE IF NOT EXISTS positions (
    symbol              TEXT        PRIMARY KEY,
    quantity            NUMERIC(20, 8) NOT NULL,
    average_entry_price NUMERIC(20, 8) NOT NULL CHECK (average_entry_price > 0),
    current_price       NUMERIC(20, 8) NOT NULL CHECK (current_price > 0),
    unrealized_pnl      NUMERIC(20, 8) NOT NULL DEFAULT 0,
    realized_pnl        NUMERIC(20, 8) NOT NULL DEFAULT 0,
    opened_at           TIMESTAMPTZ NOT NULL,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);


-- -----------------------------------------------------------------------------
-- trades (round-trips — the "labelled data" the learning module consumes)
-- -----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS trades (
    id                  UUID        PRIMARY KEY,
    signal_id           UUID        REFERENCES signals(id),
    strategy_id         TEXT        NOT NULL,
    symbol              TEXT        NOT NULL,
    side                order_side  NOT NULL,

    entry_price         NUMERIC(20, 8) NOT NULL CHECK (entry_price > 0),
    entry_quantity      NUMERIC(20, 8) NOT NULL CHECK (entry_quantity > 0),
    entry_order_id      UUID        NOT NULL REFERENCES orders(id),
    entry_time          TIMESTAMPTZ NOT NULL,

    exit_price          NUMERIC(20, 8),
    exit_order_id       UUID        REFERENCES orders(id),
    exit_time           TIMESTAMPTZ,

    realized_pnl        NUMERIC(20, 8),
    commission          NUMERIC(20, 8) NOT NULL DEFAULT 0,
    status              trade_status NOT NULL DEFAULT 'open',
    features            JSONB       NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_trades_strategy_status ON trades (strategy_id, status);
CREATE INDEX IF NOT EXISTS idx_trades_closed_at
    ON trades (exit_time DESC) WHERE status = 'closed';


-- -----------------------------------------------------------------------------
-- model_versions — every retrain writes a row
-- -----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS model_versions (
    id                  SERIAL      PRIMARY KEY,
    strategy_id         TEXT        NOT NULL,
    version             TEXT        NOT NULL,
    trained_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    oos_accuracy        REAL,
    sample_count        INTEGER     NOT NULL,
    hyperparameters     JSONB       NOT NULL DEFAULT '{}'::jsonb,
    feature_importance  JSONB       NOT NULL DEFAULT '{}'::jsonb,
    artifact_path       TEXT,
    is_active           BOOLEAN     NOT NULL DEFAULT FALSE,
    UNIQUE (strategy_id, version)
);

CREATE INDEX IF NOT EXISTS idx_model_versions_active
    ON model_versions (strategy_id) WHERE is_active;


-- -----------------------------------------------------------------------------
-- regime_history (hypertable — one row per regime classification)
-- -----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS regime_history (
    symbol              TEXT        NOT NULL,
    ts                  TIMESTAMPTZ NOT NULL,
    regime              market_regime NOT NULL,
    confidence          REAL        NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    features            JSONB       NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (symbol, ts)
);

SELECT create_hypertable(
    'regime_history', 'ts',
    chunk_time_interval => INTERVAL '30 days',
    if_not_exists       => TRUE
);


-- -----------------------------------------------------------------------------
-- risk_events (audit trail for every breaker trip & rejection)
-- -----------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS risk_events (
    id              BIGSERIAL   PRIMARY KEY,
    occurred_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    kind            TEXT        NOT NULL,  -- 'rejection' | 'trip' | 'reset'
    rule            TEXT,
    reason          TEXT,
    message         TEXT        NOT NULL,
    context         JSONB       NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_risk_events_recent
    ON risk_events (occurred_at DESC);
