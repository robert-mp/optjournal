-- e9066c40's schema script (`db._SCHEMA`), verbatim: optjournal's first build,
-- the oldest before v0.2.0. Its first open ran this, then stamped version 1.
CREATE TABLE IF NOT EXISTS schema_version (
  version     INTEGER NOT NULL,
  applied_at  TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS statements (
  source_file     TEXT PRIMARY KEY,
  sha256          TEXT NOT NULL,
  account_id      TEXT NOT NULL,
  from_date       TEXT NOT NULL,
  to_date         TEXT NOT NULL,
  when_generated  TEXT,
  base_currency   TEXT NOT NULL,
  asset_filter    TEXT NOT NULL,
  ingested_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trades (
  trade_id                TEXT    PRIMARY KEY,
  ib_exec_id              TEXT    NOT NULL,
  transaction_id          TEXT    NOT NULL,
  ib_order_id             TEXT,
  account_id              TEXT    NOT NULL,
  trade_date              TEXT    NOT NULL,
  date_time               TEXT,
  asset_category          TEXT    NOT NULL,
  symbol                  TEXT    NOT NULL,
  conid                   TEXT,
  underlying_symbol       TEXT,
  underlying_conid        TEXT,
  put_call                TEXT,
  strike                  REAL,
  expiry                  TEXT,
  multiplier              REAL,
  buy_sell                TEXT,
  open_close              TEXT,
  notes                   TEXT,
  level_of_detail         TEXT,
  quantity                INTEGER NOT NULL,
  trade_price             REAL,
  currency                TEXT    NOT NULL,
  fx_rate_to_base         REAL    NOT NULL,
  proceeds                REAL,
  proceeds_base           REAL,
  ib_commission           REAL,
  ib_commission_base      REAL,
  taxes                   REAL,
  fifo_pnl_realized       REAL,
  fifo_pnl_realized_base  REAL,
  mtm_pnl                 REAL,
  raw                     TEXT    NOT NULL,
  source_file             TEXT    NOT NULL REFERENCES statements(source_file),
  first_seen_at           TEXT    NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS trades_exec       ON trades(ib_exec_id);
CREATE INDEX        IF NOT EXISTS trades_date       ON trades(trade_date);
CREATE INDEX        IF NOT EXISTS trades_order      ON trades(ib_order_id);
CREATE INDEX        IF NOT EXISTS trades_underlying ON trades(underlying_symbol, trade_date);
CREATE INDEX        IF NOT EXISTS trades_asset      ON trades(asset_category, trade_date);

CREATE TABLE IF NOT EXISTS cash_transactions (
  transaction_id   TEXT PRIMARY KEY,
  account_id       TEXT NOT NULL,
  date_time        TEXT NOT NULL,
  settle_date      TEXT,
  type             TEXT NOT NULL,
  description      TEXT,
  symbol           TEXT,
  conid            TEXT,
  amount           REAL NOT NULL,
  currency         TEXT NOT NULL,
  fx_rate_to_base  REAL NOT NULL,
  amount_base      REAL NOT NULL,
  raw              TEXT NOT NULL,
  source_file      TEXT NOT NULL REFERENCES statements(source_file),
  first_seen_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS cash_type_date ON cash_transactions(type, date_time);

CREATE TABLE IF NOT EXISTS position_snapshots (
  report_date          TEXT    NOT NULL,
  conid                TEXT    NOT NULL,
  account_id           TEXT    NOT NULL,
  symbol               TEXT    NOT NULL,
  asset_category       TEXT    NOT NULL,
  underlying_symbol    TEXT,
  put_call             TEXT,
  strike               REAL,
  expiry               TEXT,
  multiplier           REAL,
  position             INTEGER NOT NULL,
  mark_price           REAL,
  position_value       REAL,
  position_value_base  REAL,
  cost_basis_money     REAL,
  cost_basis_price     REAL,
  fifo_pnl_unrealized  REAL,
  side                 TEXT,
  open_date_time       TEXT,
  currency             TEXT    NOT NULL,
  fx_rate_to_base      REAL    NOT NULL,
  raw                  TEXT    NOT NULL,
  source_file          TEXT    NOT NULL REFERENCES statements(source_file),
  ingested_at          TEXT    NOT NULL,
  PRIMARY KEY (report_date, conid)
);

CREATE TABLE IF NOT EXISTS securities (
  conid              TEXT PRIMARY KEY,
  symbol             TEXT NOT NULL,
  description        TEXT,
  asset_category     TEXT,
  sub_category       TEXT,
  currency           TEXT,
  multiplier         REAL,
  strike             REAL,
  expiry             TEXT,
  put_call           TEXT,
  underlying_conid   TEXT,
  underlying_symbol  TEXT,
  isin               TEXT,
  listing_exchange   TEXT,
  raw                TEXT NOT NULL,
  updated_at         TEXT NOT NULL
);

-- One row per (order, leg). Collapses partial fills, which IBKR marks with
-- note code 'P' and which share an ib_order_id.
CREATE VIEW IF NOT EXISTS option_legs AS
SELECT
  ib_order_id,
  conid,
  account_id,
  symbol,
  underlying_symbol,
  put_call,
  strike,
  expiry,
  multiplier,
  buy_sell,
  open_close,
  currency,
  COUNT(*)                                            AS fills,
  MIN(date_time)                                      AS first_fill_at,
  MAX(date_time)                                      AS last_fill_at,
  SUM(quantity)                                       AS quantity,
  SUM(ABS(quantity) * trade_price) / SUM(ABS(quantity)) AS avg_price,
  SUM(proceeds)                                       AS proceeds,
  SUM(proceeds_base)                                  AS proceeds_base,
  SUM(ib_commission)                                  AS commission,
  SUM(ib_commission_base)                             AS commission_base,
  SUM(fifo_pnl_realized)                              AS realized_pnl,
  SUM(fifo_pnl_realized_base)                          AS realized_pnl_base
FROM trades
WHERE asset_category = 'OPT'
GROUP BY ib_order_id, conid;

-- One row per order. A multi-leg order is a strategy: leg_count > 1 means
-- a spread, straddle, condor and so on, submitted as a single order.
CREATE VIEW IF NOT EXISTS option_orders AS
SELECT
  ib_order_id,
  account_id,
  COUNT(*)                       AS leg_count,
  SUM(fills)                     AS fills,
  MIN(first_fill_at)             AS first_fill_at,
  MAX(last_fill_at)              AS last_fill_at,
  GROUP_CONCAT(DISTINCT underlying_symbol) AS underlyings,
  GROUP_CONCAT(DISTINCT expiry)  AS expiries,
  SUM(proceeds)                  AS proceeds,
  SUM(proceeds_base)             AS proceeds_base,
  SUM(commission)                AS commission,
  SUM(commission_base)           AS commission_base,
  SUM(realized_pnl)              AS realized_pnl,
  SUM(realized_pnl_base)         AS realized_pnl_base
FROM option_legs
GROUP BY ib_order_id;

-- Current option book, from the most recent snapshot only.
CREATE VIEW IF NOT EXISTS current_option_positions AS
SELECT *
FROM position_snapshots
WHERE asset_category = 'OPT'
  AND report_date = (
    SELECT MAX(report_date) FROM position_snapshots WHERE asset_category = 'OPT'
  );
