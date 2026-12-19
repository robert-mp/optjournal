"""SQLite persistence for the options journal.

Design notes, and the reasoning behind the non-obvious choices:

* Money and prices are REAL. Float64 carries 15-17 significant digits and the
  most precise figure IBKR states is a 7-decimal commission, so representation
  error is far below a cent at any size an account reaches. Exactness costs
  more in query ergonomics than it buys.

* Contract quantities are declared INTEGER for the common case: option
  quantities are always integral, and integers make the episode flat-test
  exact. Stock lots are legitimately fractional (dividend reinvestment buys
  1.79 shares), and SQLite's INTEGER *affinity* stores those losslessly as
  REAL in the same column -- so nothing is truncated; history applies a dust
  epsilon to fractional quantities instead (see history._flat).

* Each table a statement fills keeps a `raw` JSON column holding the source
  row as a dict, and `market_events` its feed row. It is provenance beside the
  row and nothing reads it: a field promoted to a real column later is read
  from the statements archived in `raw/`, which hold the same attributes.

* Three write semantics, `ingest`'s. A trade is ranked (a settled statement
  supersedes a same-session confirm; see `ingest`) and a cash row is kept as
  first written, so `first_seen_at` stays truthful and "new since yesterday" is
  answerable. position_snapshots replaces on (account, report_date, conid) so
  re-fetching a day corrects rather than duplicates. securities upserts.

* position_snapshots is not optional. A position opened before the earliest
  statement has no opening trade on record, so the snapshot is the only
  source of its cost basis.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import xml.etree.ElementTree as ET
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from datetime import date, datetime, time
from pathlib import Path
from time import monotonic, sleep
from typing import Any
from zoneinfo import ZoneInfo

from optjournal import clock
from optjournal.config import SNAPSHOTS, Refused
from optjournal.locks import holding, locked

log = logging.getLogger(__name__)

#: The broker a row came from. Defaulted rather than nullable, because every row
#: already in a journal came from IBKR -- the only source this project has ever
#: had -- so the default states a fact rather than guessing one.
DEFAULT_BROKER = "ibkr"

#: Columns added to existing tables after their CREATE statement shipped.
#: `executescript(_SCHEMA)` uses CREATE TABLE IF NOT EXISTS, which is a no-op on
#: a table that already exists -- so a new column in _SCHEMA reaches new
#: databases only. Existing ones need the ALTER, and every journal on disk is an
#: existing one. Idempotent: the column list is read first, so re-running is
#: free and an interrupted migration resumes.
_ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    # Identity is per broker, not global.
    ("statements", "broker", "TEXT NOT NULL DEFAULT 'ibkr'"),
    # WHETHER `fifo_pnl_realized` ON THIS ROW CAME FROM THE BROKER OR FROM US.
    #
    # A Trade Confirmation carries no realised P&L, so a same-session close has
    # none until the Activity Statement lands. `estimate.ingest_confirms` estimates
    # it by replaying the contract's fills FIFO, the way IBKR books it, and marks
    # the row here. The statement's supersede writes IBKR's figure and a 0.
    # Defaulted to 0, which is true of every row that existed before this column.
    ("trades", "pnl_estimated", "INTEGER NOT NULL DEFAULT 0"),
)

#: Hoisted out of _TABLES_V19 because `_rekey_by_broker` rebuilds these tables
#: from the SHIPPED definition rather than from the live one, so a journal migrated
#: today and a journal created today are identical.
_POSITIONS_V19 = """
CREATE TABLE IF NOT EXISTS position_snapshots (
  broker               TEXT    NOT NULL DEFAULT 'ibkr',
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
  -- A conid is IBKR's numbering; another broker may reuse the integer. Two
  -- brokers holding "contract 12345" on the same date are two positions, and so
  -- are two ACCOUNTS: one Flex file can hold several, and without the account
  -- in the key the second account's row would replace the first's.
  PRIMARY KEY (broker, account_id, report_date, conid)
);
"""

_NAV_V19 = """
CREATE TABLE IF NOT EXISTS equity_summaries (
  broker        TEXT NOT NULL DEFAULT 'ibkr',
  report_date   TEXT NOT NULL,
  account_id    TEXT NOT NULL,
  currency      TEXT NOT NULL,
  cash_base     REAL,
  stock_base    REAL,
  options_base  REAL,
  total_base    REAL NOT NULL,
  raw           TEXT NOT NULL,
  source_file   TEXT NOT NULL REFERENCES statements(source_file),
  ingested_at   TEXT NOT NULL,
  -- Per broker AND account: each row is the value of ONE account. Keyed on the
  -- date alone, the second broker's (or the second account's) NAV for a day
  -- overwrites the first's, so the "gain as % of net liquidation" denominator
  -- silently becomes one account's value measured against both accounts' P&L.
  PRIMARY KEY (broker, account_id, report_date)
);
"""

#: Version 19's tables, as the baseline creates them, frozen with it like every
#: step's literals: a table, column or index added later is a step of its own, or
#: it would reach an old journal through the baseline (tests/test_migration.py).
_TABLES_V19 = f"""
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
  broker                  TEXT    NOT NULL DEFAULT 'ibkr',
  trade_id                TEXT    NOT NULL,
  ib_exec_id              TEXT,
  transaction_id          TEXT,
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
  -- The currency IBKR billed the commission in. Stored rather than assumed:
  -- ib_commission_base is ib_commission x fx_rate_to_base, and that rate
  -- belongs to the INSTRUMENT's currency, which an FX conversion's commission
  -- is not billed in, so the two are checked at ingest.
  ib_commission_currency  TEXT,
  taxes                   REAL,
  fifo_pnl_realized       REAL,
  fifo_pnl_realized_base  REAL,
  mtm_pnl                 REAL,
  raw                     TEXT    NOT NULL,
  source_file             TEXT    NOT NULL REFERENCES statements(source_file),
  first_seen_at           TEXT    NOT NULL,
  -- WHICH FLEX QUERY delivered this fill. IBKR serves the same fill through two
  -- of them under one tradeID, and only the Activity Statement is authoritative,
  -- so the writer RANKS them rather than taking whichever arrived first. See
  -- `ingest.SOURCE_RANK`.
  source_kind             TEXT    NOT NULL DEFAULT 'activity',
  -- Whether `fx_rate_to_base` came from the broker or from this journal. A Trade
  -- Confirmation carries no rate, so a same-session fill in a non-base currency
  -- is converted at a live rate and every `*_base` figure on the row is an
  -- estimate until the Activity Statement supersedes it.
  fx_rate_estimated       INTEGER NOT NULL DEFAULT 0,
  -- Whether the row's realised P&L is this journal's FIFO estimate of a
  -- same-session close rather than IBKR's figure.
  pnl_estimated           INTEGER NOT NULL DEFAULT 0,
  -- Identity is per broker: two brokers may both number a fill 1.
  PRIMARY KEY (broker, trade_id)
);

CREATE INDEX        IF NOT EXISTS trades_date       ON trades(trade_date);
CREATE INDEX        IF NOT EXISTS trades_order      ON trades(ib_order_id);
CREATE INDEX        IF NOT EXISTS trades_underlying ON trades(underlying_symbol, trade_date);
CREATE INDEX        IF NOT EXISTS trades_asset      ON trades(asset_category, trade_date);
-- Per broker, like the primary key: an execution id is unique within the broker
-- that issued it, not across brokers. Missing execution ids stay NULL. SQLite
-- permits multiple NULLs in a unique index, and the predicate documents that
-- they are absences rather than one shared empty identifier.
CREATE UNIQUE INDEX IF NOT EXISTS trades_exec ON trades(broker, ib_exec_id)
  WHERE ib_exec_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS cash_transactions (
  broker           TEXT NOT NULL DEFAULT 'ibkr',
  transaction_id   TEXT NOT NULL,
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
  first_seen_at    TEXT NOT NULL,
  -- A transaction id is the issuing broker's, not a global handle.
  PRIMARY KEY (broker, transaction_id)
);

CREATE INDEX IF NOT EXISTS cash_type_date ON cash_transactions(type, date_time);

{_POSITIONS_V19}

-- Daily Net Asset Value, from the EquitySummaryInBase statement section.
-- The one figure a trade ledger cannot reconstruct: cash balances need a
-- starting balance no Activity statement carries, so NAV must be reported,
-- not derived. Replace-on-date like position_snapshots: re-fetching a day
-- corrects rather than duplicates.
{_NAV_V19}

CREATE TABLE IF NOT EXISTS securities (
  broker             TEXT NOT NULL DEFAULT 'ibkr',
  conid              TEXT NOT NULL,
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
  updated_at         TEXT NOT NULL,
  -- `conid` is the BROKER's numbering, not the exchange's, and this table
  -- upserts. Keyed on conid alone, a second broker's contract 12345 overwrites
  -- the first's -- so one broker's TSLA option becomes another's unrelated
  -- contract, with no error anywhere. `bars.underlying_conids` reads this table to
  -- resolve a symbol that has no trade row, so a wrong row here misattributes
  -- price history.
  PRIMARY KEY (broker, conid)
);

-- Historical OHLCV, for underlyings and option contracts alike. One table
-- rather than two because the shape is identical and every reader wants both
-- series on one time axis; which is which is already answerable by joining
-- `conid` against trades/securities, so a discriminator column would only
-- duplicate what the journal knows.
--
-- Bars are immutable once a session closes: `ts` is the bar's OPEN in epoch
-- seconds UTC, and the primary key makes a re-fetch idempotent. `source`
-- records provenance so a later, better-trusted fetch can upgrade a row in place
-- (see marketdata.SOURCE_RANK) without a migration and without re-fetching what
-- is already good.
--
-- Prices are nullable on purpose. A quiet option strike has no print on
-- roughly one session in five, and writing 0.0 there would render the
-- position's value collapsing to nothing.
CREATE TABLE IF NOT EXISTS price_bars (
  conid       TEXT    NOT NULL,
  symbol      TEXT    NOT NULL,
  bar_size    TEXT    NOT NULL,
  ts          INTEGER NOT NULL,
  open        REAL,
  high        REAL,
  low         REAL,
  close       REAL,
  volume      INTEGER,
  source      TEXT    NOT NULL,
  fetched_at  TEXT    NOT NULL,
  PRIMARY KEY (conid, bar_size, ts)
);

-- Economic and geopolitical events, for the Market tab.
--
-- Keyed (source, event_id) for the reason `trades` is keyed (broker, trade_id):
-- an id belongs to the feed that issued it, and a second feed numbering an event
-- the same way would silently overwrite the first's row.
--
-- `event_id` is OURS, not the feed's -- ForexFactory supplies no id, so it is a
-- hash of (starts_at, country, title). Verified unique across all 99 rows of a
-- real week. A re-fetch therefore CORRECTS a revised forecast in place rather
-- than adding a second copy of the same event.
--
-- Rows persist rather than being replaced per fetch, and that is what makes this
-- table more than a cache: the feed serves one week only (verified -- nextweek,
-- thismonth and lastweek all 404), so weekly fetches accumulate a past calendar
-- the source itself will not serve.
CREATE TABLE IF NOT EXISTS market_events (
  source       TEXT    NOT NULL,
  event_id     TEXT    NOT NULL,
  -- Epoch seconds UTC. The feed sends ISO with an offset; storing the instant
  -- keeps one timeline, and the page renders it in clock.MARKET_TZ like every
  -- other stamp in this journal.
  starts_at    INTEGER NOT NULL,
  country      TEXT    NOT NULL,
  title        TEXT    NOT NULL,
  -- The FEED's judgement of importance, not the journal's. Stored verbatim so
  -- the page can attribute it rather than presenting it as our own assessment.
  -- The one exception is source 'nasdaq' (`events.NASDAQ`): that feed grades nothing,
  -- so its rows carry this journal's grade and the page labels them so.
  impact       TEXT    NOT NULL,
  forecast     TEXT,
  previous     TEXT,
  raw          TEXT    NOT NULL,
  fetched_at   TEXT    NOT NULL,
  PRIMARY KEY (source, event_id)
);
CREATE INDEX IF NOT EXISTS market_events_when ON market_events(starts_at);

-- Symbols being watched. The first table here that is USER INPUT rather than
-- ingested fact, which is why it has no `broker` column and should not gain one:
-- a symbol you are watching is not a broker's record of anything. Nothing joins
-- it to `trades`; the watchlist view looks up prices and positions by symbol.
--
-- Being the user-input table is also what decides which watchlist columns may
-- live here at all. A note, an earnings date and two alert levels are TYPED, so
-- they have nowhere else to be stored. A figure derived from stored bars
-- (realised vol, its rank, both B-Xtrender arms) gains no column, since a cached
-- one could disagree with the closes it was computed from, and neither does a
-- price or a company name, fetched on every view. The one fetched figure kept
-- here is the next earnings date, with its own age (`earnings_checked_at`), so a
-- refresh asks the feed once a day per symbol.
CREATE TABLE IF NOT EXISTS watchlist (
  symbol     TEXT PRIMARY KEY,
  note       TEXT,
  -- The next earnings date, YYYY-MM-DD, as YOU recorded it. A typed date wins
  -- over the one fetched from Nasdaq or Zacks (`earnings_next`), so this column
  -- only ever holds the reader's own date.
  --
  -- The COUNTDOWN is deliberately not stored beside it: a stored "14 days" is
  -- wrong tomorrow, so `watchlist.watchlist_data` derives it against
  -- `clock.today` on every read and it cannot drift from the date it counts to.
  earnings_on TEXT,
  -- Price alerts the reader typed, a level above or below and nothing else.
  -- Whether one is crossed is derived from the price on every load, never stored.
  alert_above REAL,
  alert_below REAL,
  -- The next earnings date as fetched, with the feed's confirmed flag and timing.
  earnings_next TEXT,
  earnings_confirmed INTEGER,
  earnings_timing TEXT,
  earnings_checked_at TEXT,
  added_at   TEXT NOT NULL
);

-- IRREPLACEABLE, like the watchlist's typed columns and `campaign_links`.
--
-- A statement's rows re-derive: delete the journal, re-ingest `raw/`, and the
-- trades, positions, episodes, campaigns and every statistic come back
-- identical. What a trader INTENDED cannot be recovered from a statement, so a
-- lost file loses these rows. That asymmetry is why the table is deliberately
-- dull -- text and small enums, nothing derived, no cached figure that could
-- disagree with what it was computed from.
--
-- KEYED ON A FILL, not on a campaign. A campaign is recomputed on every ingest
-- by a 90-second heuristic (`campaigns.link`), and its episodes are regrouped
-- each time, so keying on any of that would
-- lose a reader's notes the first time a roll changed the grouping.
-- `anchor_order_id` holds `t:` and the card's first fill (`Campaign.key`), since
-- a fill is in exactly one card. See `campaigns`' docstring.
--
-- `underlying_symbol` and `opened_on` are RECORDED but not part of the key. They
-- are what makes an orphan legible: if the clustering ever changes such that no
-- campaign claims this anchor, the row still reads "the META decision opened on
-- 2026-08-03" and can be surfaced for re-attaching, instead of being a number
-- nothing points at. Silently losing a reader's own writing is the one failure
-- this table may not have.
CREATE TABLE IF NOT EXISTS journal_entries (
  broker           TEXT NOT NULL DEFAULT 'ibkr',
  account_id       TEXT NOT NULL,
  anchor_order_id  TEXT NOT NULL,

  underlying_symbol TEXT,
  opened_on        TEXT,

  -- ENTRY: what the plan was, in the reader's own words. Two fields because a
  -- plan has two halves and conflating them is what makes a journal unreadable
  -- later: `plan_target` is where the trade is meant to be taken off in profit,
  -- `plan_invalidation` is what would say the idea was wrong.
  plan_target       TEXT,
  plan_invalidation TEXT,
  entry_note        TEXT,

  -- CLOSE: the review. `followed_*` are 'yes' / 'no' / 'na' (see
  -- journal.ADHERENCE) rather than a boolean, because "there was no loss exit to
  -- follow" is a third answer and storing it as false would silently count a
  -- winner as a plan not followed.
  followed_target       TEXT,
  followed_invalidation TEXT,
  why_not_target        TEXT,
  why_not_invalidation  TEXT,
  -- Why the trade actually came off, from a fixed list (`journal.TRIGGERS`). An
  -- enum and not free text purely so it can be COUNTED: "how often do I close on
  -- a time stop rather than at target" is the question a journal exists to
  -- answer, and free text cannot be grouped.
  exit_trigger          TEXT,
  exit_trigger_other    TEXT,
  lessons               TEXT,
  close_note            TEXT,

  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL,
  PRIMARY KEY (broker, account_id, anchor_order_id)
);

-- ROLLS THE WINDOW MISSED, joined by hand. `campaigns.cluster_orders` links
-- orders placed within 90 seconds; a roll closed on Monday and reopened on
-- Tuesday is two decisions to it, and only the reader knows it was one. Each row
-- says two cards were one decision, and `campaigns.link` unions the episodes
-- holding the fills it names. Keyed on FILLS (`t:` and each card's first fill),
-- not campaigns, for the reason `journal_entries` is: every ingest rebuilds
-- campaigns. Stored with the lower key first (`link_pair`), so one pair has one
-- spelling.
CREATE TABLE IF NOT EXISTS campaign_links (
  broker           TEXT NOT NULL DEFAULT 'ibkr',
  order_id         TEXT NOT NULL,
  joins_order_id   TEXT NOT NULL,
  created_at       TEXT NOT NULL,
  PRIMARY KEY (broker, order_id, joins_order_id)
);

-- The scheduler's own liveness: one row, the epoch of its newest tick. Written
-- by the TICK LOOP itself, not by any job. That is what makes it answer "is the
-- scheduler alive" rather than "did something run recently": job outcomes cannot
-- distinguish "nothing was due" from "the thread died". Everything else about a
-- job is read from `job_runs` (`ledger.fold`).
CREATE TABLE IF NOT EXISTS job_heartbeat (
  id  INTEGER PRIMARY KEY CHECK (id = 1),
  at  INTEGER NOT NULL
);

-- Bounded, disposable run history. Pruned per job (`ledger.RUN_HISTORY`).
-- `status` is one of `outcome.RunStatus`'s words.
CREATE TABLE IF NOT EXISTS job_runs (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  job          TEXT    NOT NULL,
  -- The scheduled instant this run claims, or NULL for a manual run from the
  -- page. NULL is what keeps a Run-now press unconstrained by the schedule --
  -- see the partial index below.
  fired_for    INTEGER,
  started_at   TEXT    NOT NULL,
  finished_at  TEXT,
  status       TEXT    NOT NULL,
  detail       TEXT,
  done         INTEGER NOT NULL DEFAULT 0,
  total        INTEGER NOT NULL DEFAULT 0,
  note         TEXT,
  -- Why the run stopped short, when a stop rather than a bug stopped it: one of
  -- `outcome.Cause`'s values, so `detail` stays free text for a person.
  cause        TEXT,
  -- Set when the tick that claimed this run found the wall clock had moved far
  -- more than the monotonic clock, i.e. the machine had been asleep: monotonic
  -- excludes sleep (`scheduler`). Turns "why did the noon job fire at 09:14" into
  -- a field rather than a mystery.
  slept        INTEGER NOT NULL DEFAULT 0
);
-- Idempotency as a CONSTRAINT, not a convention: one row per (job, instant), so
-- a job cannot fire twice for the same slot and spend two IBKR requests. This is
-- also the DST fall-back guard -- the repeated 01:30 is the same instant.
--
-- PARTIAL only so the index holds scheduled rows and nothing else. It is NOT what
-- keeps manual runs unconstrained: SQLite treats NULLs as DISTINCT in a unique
-- index, so repeated `fired_for IS NULL` rows are accepted with or without the
-- WHERE.
CREATE UNIQUE INDEX IF NOT EXISTS job_runs_fired
  ON job_runs(job, fired_for) WHERE fired_for IS NOT NULL;
CREATE INDEX IF NOT EXISTS job_runs_recent ON job_runs(job, id DESC);
"""

#: Version 19's views, by name, as the baseline creates them, frozen with its
#: tables: on an old journal, a view reading a column a later step adds would stop
#: every RENAME and DROP COLUMN until that step, as each checks every view.
_VIEWS_V19: dict[str, str] = {
    # One row per (order, leg). Collapses partial fills, which IBKR marks with
    # note code 'P' and which share an ib_order_id. Covers every asset category:
    # the consumer scopes by asset_category, the view does not pre-decide.
    #
    # GROUPed by broker as well as (ib_order_id, conid), because an order id is the
    # issuing broker's: without it two brokers' fills for one order number SUM
    # into one leg, merged on read from rows stored correctly. And by account,
    # because one order allocated to two accounts fills two positions: summed
    # together, the leg would name one account and hold both accounts' fills.
    "trade_legs": """SELECT
  broker,
  ib_order_id,
  conid,
  account_id,
  asset_category,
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
  -- IBKR's trade dates, which a day's P&L is booked on. Not the date of
  -- `first_fill_at`: an evening fill is booked on the next session, and an
  -- order can fill over more than one day.
  MIN(trade_date)                                     AS trade_date,
  MAX(trade_date)                                     AS last_trade_date,
  SUM(quantity)                                       AS quantity,
  SUM(ABS(quantity) * trade_price) / SUM(ABS(quantity)) AS avg_price,
  SUM(proceeds)                                       AS proceeds,
  SUM(proceeds_base)                                  AS proceeds_base,
  SUM(ib_commission)                                  AS commission,
  SUM(ib_commission_base)                             AS commission_base,
  SUM(fifo_pnl_realized)                              AS realized_pnl,
  SUM(fifo_pnl_realized_base)                          AS realized_pnl_base,
  -- PROVISIONAL, and the page has to be able to say so. MAX over the group
  -- because one estimated fill makes the leg's base figures an estimate: these
  -- columns are SUMs, so a single unconverted row taints the total it lands in.
  MAX(fx_rate_estimated)                              AS fx_rate_estimated,
  -- Same rule for the P&L: one fill the journal priced itself makes the leg's
  -- realised figure an estimate until the statement replaces it.
  MAX(pnl_estimated)                                  AS pnl_estimated,
  -- A leg whose fills came only from a Trade Confirmation has no realised P&L
  -- from IBKR yet, at most the journal's estimate (`pnl_estimated`), so a zero
  -- here means "not IBKR's yet" rather than "broke even". MIN, so a leg holding
  -- one settled fill and one same-session fill reads as settled=0: the mix is
  -- not settled.
  MIN(CASE WHEN source_kind = 'activity' THEN 1 ELSE 0 END) AS settled
FROM trades
GROUP BY broker, account_id, ib_order_id, conid""",
    # One row per order. A multi-leg order is a strategy: leg_count > 1 means
    # a spread, straddle, condor and so on, submitted as a single order. Per
    # account, like its legs: one order allocated to two accounts is each account's
    # order, a leg per contract it filled there.
    "trade_orders": """SELECT
  broker,
  ib_order_id,
  account_id,
  -- An order never mixes categories (verified: IBKR order ids are per
  -- instrument), so MIN is selection, not aggregation.
  MIN(asset_category)            AS asset_category,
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
  SUM(realized_pnl_base)         AS realized_pnl_base,
  -- Carried up from the legs, same rule: one estimated leg makes the order's
  -- totals estimated, and one unsettled leg makes the order unsettled.
  MAX(fx_rate_estimated)         AS fx_rate_estimated,
  MAX(pnl_estimated)             AS pnl_estimated,
  MIN(settled)                   AS settled
FROM trade_legs
GROUP BY broker, account_id, ib_order_id""",
    # Current option book: the option rows of each account's current book, the
    # one `stored.book_join_sql('OPT')` joins, so the Positions tab and the
    # episode walk read one book. Joined to the books GROUPED once, not one
    # subquery per row: correlated, the UNION would run for every snapshot row and
    # the view go quadratic in their count.
    "current_option_positions": (
        "SELECT p.*\nFROM position_snapshots p\n"
        "JOIN (SELECT broker, account_id, MAX(d) AS book_date FROM ("
        " SELECT broker, account_id, report_date AS d FROM position_snapshots"
        " UNION ALL SELECT broker, account_id, report_date FROM equity_summaries"
        "  WHERE options_base = 0) GROUP BY broker, account_id) b ON b.broker = p.broker"
        " AND b.account_id = p.account_id AND b.book_date = p.report_date\n"
        "WHERE p.asset_category = 'OPT'"),
}

_SCHEMA = _TABLES_V19 + "".join(
    f"\nCREATE VIEW IF NOT EXISTS {name} AS\n{sql};\n" for name, sql in _VIEWS_V19.items())

#: Every view, by name, as this code reads it. Views are code, not data: their
#: definitions belong to this file, not to whichever version of it first created
#: the database, so once the last step has run a migration replaces each stored
#: view whose SQL differs (`_stale_views`). A changed view takes its new SQL here,
#: never in `_VIEWS_V19`, and comes with a step, since only a step migrates a
#: journal already at the head; a view this code no longer reads leaves with a
#: step that drops it.
_VIEW_SQL: dict[str, str] = {
    name: sql for name, sql in _VIEWS_V19.items() if name != "current_option_positions"}


#: How long a writer waits for another writer before giving up.
#:
#: Set EXPLICITLY rather than left at sqlite3's default (5000ms), a number nothing
#: in this project chose, tested, or would notice changing. WAL lets readers run
#: during a write but still allows only one writer, so any second writer needs a
#: wait or it raises "database is locked" immediately.
#:
#: Sized from measurement rather than taste: 5,000 price-bar upserts commit in
#: under 20ms on this journal, so ordinary writes are nearly three orders of
#: magnitude inside this.
#: The one write that could plausibly approach it is a migration's table rebuild,
#: which is exactly when a second process must wait rather than fail.
BUSY_TIMEOUT_MS = 15_000


def is_busy(exc: BaseException) -> bool:
    """Whether SQLite raised because another connection holds the journal, which
    clears by itself: the one reading the command line and the server share.

    By the primary result code (the low byte of the extended one), because the
    wording is SQLite's to change, and BUSY and LOCKED are its only two
    "someone else has it" answers.
    """
    code = getattr(exc, "sqlite_errorcode", None)
    return (isinstance(exc, sqlite3.OperationalError) and code is not None
            and (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))


def connect(path: Path) -> sqlite3.Connection:
    """Open the journal database with sane pragmas applied."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Two writers at once is the normal case here, not an edge: a scheduled sync
    # in the server while a command at a terminal writes. The second one waits for
    # the first up to the busy timeout, where sqlite3's default gives up after five
    # seconds.
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000)
    conn.row_factory = sqlite3.Row
    # Turning a new journal to WAL reads its header and then writes it, and SQLite
    # refuses that write at once, without the wait above, while another opener
    # holds the lock: this one waits its turn here instead.
    deadline = monotonic() + BUSY_TIMEOUT_MS / 1000
    while True:
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            break
        except sqlite3.OperationalError as exc:
            if not is_busy(exc) or monotonic() > deadline:
                raise
            sleep(0.01)
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


#: IBKR's compact forms, as SQLite GLOB patterns: `20260924` and `20260924;101659`.
_COMPACT_DAY = "[0-9]" * 8
_COMPACT_STAMP = _COMPACT_DAY + ";" + "[0-9]" * 6


def _iso_day_sql(column: str) -> str:
    return (f"substr({column}, 1, 4) || '-' || substr({column}, 5, 2) || '-' ||"
            f" substr({column}, 7, 2)")


def _iso_stamp_sql(column: str) -> str:
    return (f"{_iso_day_sql(column)} || ' ' || substr({column}, 10, 2) || ':' ||"
            f" substr({column}, 12, 2) || ':' || substr({column}, 14, 2)")


#: Every column once written in IBKR's compact form, by a Trade Confirmation and
#: by a statement's snapshot, NAV and contract rows, before the reader parsed
#: their dates.
#: (table, column, pattern, rewrite, scope).
_COMPACT_DATE_COLUMNS: tuple[tuple[str, str, str, str, str], ...] = (
    ("trades", "trade_date", _COMPACT_DAY, _iso_day_sql("trade_date"),
     "source_kind = 'confirm'"),
    ("trades", "date_time", _COMPACT_STAMP, _iso_stamp_sql("date_time"),
     "source_kind = 'confirm'"),
    ("trades", "expiry", _COMPACT_DAY, _iso_day_sql("expiry"),
     "source_kind = 'confirm'"),
    ("statements", "from_date", _COMPACT_DAY, _iso_day_sql("from_date"), "1"),
    ("statements", "to_date", _COMPACT_DAY, _iso_day_sql("to_date"), "1"),
    ("statements", "when_generated", _COMPACT_STAMP,
     _iso_stamp_sql("when_generated"), "1"),
    ("journal_entries", "opened_on", _COMPACT_DAY, _iso_day_sql("opened_on"), "1"),
    ("position_snapshots", "report_date", _COMPACT_DAY, _iso_day_sql("report_date"),
     "1"),
    ("position_snapshots", "expiry", _COMPACT_DAY, _iso_day_sql("expiry"), "1"),
    ("position_snapshots", "open_date_time", _COMPACT_STAMP,
     _iso_stamp_sql("open_date_time"), "1"),
    ("equity_summaries", "report_date", _COMPACT_DAY, _iso_day_sql("report_date"), "1"),
    ("securities", "expiry", _COMPACT_DAY, _iso_day_sql("expiry"), "1"),
)


def _normalise_compact_dates(conn: sqlite3.Connection) -> int:
    """Rewrite dates stored as `20260924` into the trades' `2026-09-24`.

    Every reader was written against the ISO form, so a compact confirm row was
    dropped by replay, missed by a month filter and printed raw, and a compact
    snapshot expiry sorted after every ISO one. The reader (`statement`) writes
    new rows ISO; this rewrites the ones already stored, including the statements
    rows the confirms opened and the journal entries that took their `opened_on`
    from a confirm.

    Self-terminating: it touches only values still in the compact form, which
    no parsed row is. Trades are scoped to confirm rows so a hand-built activity
    row is never rewritten. Returns rows changed.
    """
    changed = 0
    for table, column, pattern, rewrite, scope in _COMPACT_DATE_COLUMNS:
        where = f"{column} GLOB '{pattern}' AND {scope}"
        if conn.execute(f"SELECT 1 FROM {table} WHERE {where} LIMIT 1").fetchone():
            changed += conn.execute(
                f"UPDATE {table} SET {column} = {rewrite} WHERE {where}").rowcount
    return changed


#: What a write-up or hand link is filed under: `t:` and the fill's trade id
#: (`fills.fill_key`).
_FILLED = "t:"


def _rekey_released(conn: sqlite3.Connection) -> int:
    """File every write-up and hand link stored under an order id under the fill
    that order id named (`fills.fill_key`), the only key a reader looks a row
    up by.

    The pre-v0.3.0 code filed a write-up under its card's lowest order id, with
    the order's first trade date on record then (`opened_on`). That names, in
    the row's account, the card holding the order's earliest fill on that trade
    date, else its first fill there. A link has no account or date, so each end
    names the card holding the order's first fill. Earliest by `date_time`, an
    undated fill last, then by account and trade id. A fill through zero is split, and its
    opening half, which keeps the bare key, is the half taken first.

    A row whose fill already has one, or whose order has no fill on record,
    keeps its order id: no card shows it, and it is listed among the orphans
    with its text. Returns rows changed.
    """
    first = ("SELECT trade_id FROM trades WHERE broker = ? AND ib_order_id = ?{}"
             " ORDER BY date_time IS NULL, date_time, account_id, trade_id LIMIT 1")

    def fill(broker: str, filed: str, account: str | None = None,
             day: str | None = None) -> str | None:
        if filed.startswith(_FILLED):
            return filed
        where, params = "", [broker, filed]
        if account is not None:
            where, params = " AND account_id = ?", [*params, account]
        if day:
            where += " AND COALESCE(NULLIF(trade_date, ''), substr(date_time, 1, 10)) = ?"
            params.append(day[:10])
        row = conn.execute(first.format(where), params).fetchone()
        return f"{_FILLED}{row[0]}" if row else None

    changed = 0
    for broker, account, filed, opened_on in conn.execute(
            "SELECT broker, account_id, anchor_order_id, opened_on FROM journal_entries"
    ).fetchall():
        key = fill(broker, filed, account, opened_on) or fill(broker, filed, account)
        if key in (None, filed) or conn.execute(
                "SELECT 1 FROM journal_entries WHERE broker = ? AND account_id = ?"
                " AND anchor_order_id = ?", (broker, account, key)).fetchone():
            continue
        changed += conn.execute(
            "UPDATE journal_entries SET anchor_order_id = ? WHERE broker = ?"
            " AND account_id = ? AND anchor_order_id = ?",
            (key, broker, account, filed)).rowcount
    for broker, a, b, created_at in conn.execute(
            "SELECT broker, order_id, joins_order_id, created_at FROM campaign_links"
    ).fetchall():
        to_a, to_b = fill(broker, a), fill(broker, b)
        if to_a is None or to_b is None or (to_a, to_b) == (a, b):
            continue
        conn.execute(
            "INSERT OR IGNORE INTO campaign_links (broker, order_id, joins_order_id,"
            " created_at) VALUES (?, ?, ?, ?)",
            # The lower key first (`journal.link_pair`).
            (broker, *sorted((to_a, to_b), key=lambda key: (len(key), key)), created_at))
        changed += conn.execute(
            "DELETE FROM campaign_links WHERE broker = ? AND order_id = ?"
            " AND joins_order_id = ?", (broker, a, b)).rowcount
    return changed


#: The bar sources' precedence, as `bars.upsert_bars` ranks them
#: (`marketdata.SOURCE_RANK`).
_BAR_RANK = {"synthetic": 0, "yahoo": 10}


def _fold_watch_bars(conn: sqlite3.Connection) -> int:
    """Move a watched symbol's `watch:SYMBOL` bars onto its conid once a trade or
    a security row names one.

    `bars_manifest` keys a watched name `watch:SYMBOL` until the journal knows its
    conid, and by the conid from then on, so without this the old rows stay
    frozen beside the live ones and a read by symbol meets every session twice.
    A stamp both keys hold keeps the conid's row, unless the watch row's close
    differs and the upsert would have let it win: a better source, or the same
    source fetched later. A name two conids claim is left alone.

    Self-terminating: once folded, no `watch:` row's name resolves. Returns rows
    moved or dropped.
    """
    # Between ':' and ';', so the primary key's index finds them without a scan.
    watched = [row[0] for row in conn.execute(
        "SELECT DISTINCT conid FROM price_bars WHERE conid >= 'watch:' AND conid < 'watch;'")]
    if not watched:
        return 0
    names = [conid.removeprefix("watch:") for conid in watched]
    marks = ",".join("?" * len(names))
    resolved = conn.execute(
        "SELECT sym, MIN(cid) AS cid FROM ("
        " SELECT underlying_symbol AS sym, underlying_conid AS cid FROM trades"
        " UNION SELECT underlying_symbol, underlying_conid FROM securities)"
        f" WHERE sym IN ({marks}) AND cid IS NOT NULL"
        " GROUP BY sym HAVING COUNT(DISTINCT cid) = 1",
        names,
    ).fetchall()
    changed = 0
    for name, cid in resolved:
        watch, real = f"watch:{name}", str(cid)
        rows = conn.execute(
            "SELECT w.bar_size, w.ts, w.source AS ws, w.fetched_at AS wf,"
            " p.source AS ps, p.fetched_at AS pf FROM price_bars w"
            " JOIN price_bars p ON p.conid = ? AND p.bar_size = w.bar_size AND p.ts = w.ts"
            " WHERE w.conid = ? AND w.close IS NOT p.close",
            (real, watch),
        ).fetchall()
        for row in rows:
            if (_BAR_RANK.get(row["ws"], 0), row["wf"]) > (
                    _BAR_RANK.get(row["ps"], 0), row["pf"]):
                conn.execute(
                    "UPDATE price_bars SET (open, high, low, close, volume, source,"
                    " fetched_at) = (SELECT open, high, low, close, volume, source,"
                    " fetched_at FROM price_bars WHERE conid = ? AND bar_size = ?"
                    " AND ts = ?) WHERE conid = ? AND bar_size = ? AND ts = ?",
                    (watch, row["bar_size"], row["ts"], real, row["bar_size"], row["ts"]),
                )
        changed += conn.execute(
            "UPDATE OR IGNORE price_bars SET conid = ? WHERE conid = ?", (real, watch)
        ).rowcount
        changed += conn.execute(
            "DELETE FROM price_bars WHERE conid = ?", (watch,)).rowcount
    return changed


#: How a run's cause was written into its detail before `job_runs.cause` held
#: it, as the ledger read it back then. Most specific first: an older row named
#: no exception class after `credentials: `, and reads as a rejected token.
_LEGACY_RUN_CAUSES: tuple[tuple[str, str], ...] = (
    ("busy", "status = 'nothing' AND detail LIKE 'busy: %'"),
    ("token_missing", "detail LIKE 'credentials: TokenMissing:%'"),
    ("token_unreadable", "detail LIKE 'credentials: TokenUnreadable:%'"),
    ("token_rejected", "detail LIKE 'credentials: %'"),
    ("transient", "detail LIKE '%(retried by itself): %'"),
    ("refused", "status = 'failed' AND detail LIKE '%Flex API Error%'"),
)


def _add_run_cause(conn: sqlite3.Connection) -> None:
    """Add `job_runs.cause` to a journal without it, giving each run already
    written the cause its detail carried.

    Only while the column is absent: a run written since has its cause from the
    runner, and its detail is free text that is never read for one. The column
    and the causes land in one transaction, so an open that dies between them
    leaves the column absent and the next open derives them.
    """
    if "cause" in {r["name"] for r in conn.execute("PRAGMA table_info(job_runs)")}:
        return
    conn.execute("SAVEPOINT run_cause")
    conn.execute("ALTER TABLE job_runs ADD COLUMN cause TEXT")
    for cause, where in _LEGACY_RUN_CAUSES:
        conn.execute(f"UPDATE job_runs SET cause = ? WHERE cause IS NULL AND {where}",
                     (cause,))
    conn.execute("RELEASE run_cause")


def _retire_job_state(conn: sqlite3.Connection) -> None:
    """Drop `job_state`, keeping its heartbeat: the one value in it no run records.

    Its other columns copied `job_runs` and were kept in step by hand: the last
    status, the failure count (`ledger.History.failures` folds it from the runs) and
    the last claimed instant, which nothing read. Guarded by the table's
    existence, which a journal still stamped 18 may have lost already.
    """
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                    " AND name = 'job_state'").fetchone() is None:
        return
    conn.execute(
        "INSERT INTO job_heartbeat (id, at)"
        " SELECT 1, MAX(heartbeat_at) FROM job_state WHERE heartbeat_at IS NOT NULL"
        " HAVING MAX(heartbeat_at) IS NOT NULL"
        " ON CONFLICT(id) DO UPDATE SET at = MAX(at, excluded.at)")
    conn.execute("DROP TABLE IF EXISTS job_state")


#: The tables v0.2.0 keyed without the account, and the key each needs: one Flex
#: file can hold several accounts, and each holds its own positions and has its
#: own NAV.
_REKEYED_TABLES: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("position_snapshots", ("broker", "account_id", "report_date", "conid"),
     _POSITIONS_V19),
    ("equity_summaries", ("broker", "account_id", "report_date"), _NAV_V19),
)


def _rekey_by_broker(conn: sqlite3.Connection, table: str,
                     want_pk: tuple[str, ...], ddl: str) -> bool:
    """Bring a table that needs a rebuild to its shipped definition.

    Returns True when a rebuild happened. Idempotent: the current key is read
    first, so re-running is free.

    Why a rebuild at all: SQLite cannot alter a PRIMARY KEY, and v0.2.0 keyed the
    snapshot and NAV tables without the account (`_REKEYED_TABLES`).

    Done as the standard twelve-step table rebuild, with two safety properties
    that matter because this runs against a journal whose statements cost IBKR
    requests to refetch:

    * It counts rows before and after and raises rather than committing a partial
      copy, so a failure leaves the original table in place.
    * `INSERT INTO ... SELECT` names its columns explicitly rather than using
      `SELECT *`, so a column added later cannot silently shift into the wrong
      position.
    """
    info = list(conn.execute(f"PRAGMA table_info({table})"))
    if not info:
        return False  # table does not exist yet; _SCHEMA will create it keyed
    # `pk` is 1-based rank in the key, not a boolean, so a composite key must be
    # ordered by it -- sorting by name would compare ("broker","trade_id")
    # against a key that is really (trade_id, broker) and call them equal.
    keyed = sorted((r["pk"], r["name"]) for r in info if r["pk"])
    if tuple(name for _rank, name in keyed) == want_pk:
        return False

    before = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
    scratch = f"{table}_rekeyed"
    # Rebuilt from the shipped DDL rather than from the live table, so the new
    # table is exactly what a fresh journal gets -- otherwise a journal migrated
    # today and one created today would differ.
    new_ddl = ddl.replace(
        f"CREATE TABLE IF NOT EXISTS {table}", f"CREATE TABLE {scratch}"
    )
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        # The views must go first: SQLite validates them on RENAME, so the rename
        # fails with "error in view ...: no such table" while any view still
        # selects from the table being replaced (`current_option_positions` reads
        # both). Every view goes, a reader's own included, and the `_SCHEMA` run
        # below recreates the shipped ones.
        stored = conn.execute("SELECT name FROM sqlite_master WHERE type = 'view'")
        for (view,) in stored.fetchall():
            conn.execute(f"DROP VIEW IF EXISTS {view}")
        conn.execute(f"DROP TABLE IF EXISTS {scratch}")
        conn.executescript(new_ddl)
        columns = ", ".join(r["name"] for r in info)
        conn.execute(f"INSERT INTO {scratch} ({columns}) SELECT {columns} FROM {table}")
        after = conn.execute(f"SELECT COUNT(*) AS n FROM {scratch}").fetchone()["n"]
        if after != before:
            raise RuntimeError(
                f"refusing to swap in a partial copy of {table}: {before} rows in, "
                f"{after} out. The original table is untouched."
            )
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {scratch} RENAME TO {table}")
        conn.commit()
    finally:
        conn.execute("PRAGMA foreign_keys=ON")
    # Recreates the views and the indexes the dropped table took with it.
    conn.executescript(_SCHEMA)
    conn.commit()
    log.info("rekeyed %d %s rows on %s", before, table, want_pk)
    return True


def _lock_path(conn: sqlite3.Connection) -> Path:
    """The migration lock file beside this connection's database.

    Derived from the connection rather than passed in, so `migrate(conn)` keeps
    the signature a released updater calls it by, and no caller can name another
    lock than the journal's.
    """
    # The first row of `database_list` is always `main`: (seq, name, file).
    return Path(f"{conn.execute('PRAGMA database_list').fetchone()[2]}.migrate.lock")


#: Views version 19 retired, which `_stale_views` drops wherever it finds them.
#: Only these are dropped for not shipping, so a view a reader made outlives
#: `_stale_views` (though not a rebuild in `_rekey_by_broker`); a view retired
#: since leaves through its own step.
_RETIRED_VIEWS = frozenset({"option_legs", "option_orders"})


def _stale_views(conn: sqlite3.Connection, views: dict[str, str]) -> list[str]:
    """The views of `views` that are missing or out of date, and the retired ones held.

    This is what makes a migration safe to run beside a reader: dropping and
    recreating every view would let a migration delete the view a reader is
    querying. In the steady state this returns an empty list and no view is
    touched at all.

    Comparing SQL rather than checking existence, because a view can exist and
    still be WRONG: `CREATE VIEW IF NOT EXISTS` never updates, which is how the
    OPT-only order views would have survived into a journal storing every category.
    SQLite stores a view's SQL as it was created, less `IF NOT EXISTS` (verified),
    so a stored definition and a shipped one compare directly.
    """
    stored = {
        r["name"]: (r["sql"] or "").strip()
        for r in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'view'")
    }
    return sorted({name for name, sql in views.items()
                   if stored.get(name) != f"CREATE VIEW {name} AS\n{sql}"}
                  | (_RETIRED_VIEWS & stored.keys()))


def _baseline(conn: sqlite3.Connection) -> None:
    """Version 19: every schema change up to it, for a new journal or one stamped
    16 to 18.

    Every repair here guards itself rather than trusting the stamp, because
    builds between releases applied some of them while still stamping 18.
    """
    # ONLY the views whose definition has actually changed, and retired ones, so a
    # reader mid-query keeps its view (`_stale_views`). `executescript` below
    # recreates anything dropped here, since every view is CREATE VIEW IF NOT
    # EXISTS.
    for view in _stale_views(conn, _VIEWS_V19):
        conn.execute(f"DROP VIEW IF EXISTS {view}")
    conn.executescript(_SCHEMA)
    # After the script, because a table the script just created already has the
    # column and the existence check below then makes this a no-op.
    for table, column, decl in _ADDED_COLUMNS:
        existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    # Before the row repair, so anything it writes lands in the rebuilt table
    # rather than in one about to be dropped.
    for table, want_pk, ddl in _REKEYED_TABLES:
        _rekey_by_broker(conn, table, want_pk, ddl)
    _normalise_compact_dates(conn)
    # After the date repair, since a released row is found by the trade date it
    # records.
    _rekey_released(conn)
    _fold_watch_bars(conn)
    _add_run_cause(conn)
    _retire_job_state(conn)


#: `statements` from version 20: one row per (file, account block), saying which
#: reply the file is (`kind`, `trades.source_kind`'s spelling), the block's account,
#: period and opening day, and the file's base currency and digest.
_STATEMENTS_V20 = """CREATE TABLE statements (
  broker          TEXT NOT NULL DEFAULT 'ibkr',
  source_file     TEXT NOT NULL REFERENCES source_files(source_file),
  account_id      TEXT NOT NULL,
  kind            TEXT NOT NULL,
  from_date       TEXT NOT NULL,
  to_date         TEXT NOT NULL,
  when_generated  TEXT,
  date_opened     TEXT,
  base_currency   TEXT NOT NULL,
  sha256          TEXT NOT NULL,
  asset_filter    TEXT NOT NULL,
  ingested_at     TEXT NOT NULL,
  PRIMARY KEY (source_file, account_id)
)"""

#: The columns version 19's per-file `statements` held besides its key.
_V19_STATEMENT_COLUMNS = ("broker", "sha256", "account_id", "from_date", "to_date",
                          "when_generated", "base_currency", "asset_filter", "ingested_at")


def _v20_day(text: str | None) -> str | None:
    """A Flex day, `20260924` or `2026-09-24`, as version 20 stores it."""
    text = (text or "").strip()
    return None if text in ("", "0", "N/A") else date.fromisoformat(text).isoformat()


def _v20_stamp(text: str | None) -> str | None:
    """A Flex instant, `20260924;101659` or `2026-09-24, 10:16:59`, as version 20
    stores it: `2026-09-24 10:16:59`, a day alone at its midnight."""
    text = (text or "").strip()
    if text in ("", "0", "N/A"):
        return None
    day, _, at = text.replace(",", ";").partition(";")
    return str(datetime.combine(date.fromisoformat(day),
                                time.fromisoformat(at.strip()) if at.strip() else time.min))


def _v20_blocks(path: Path) -> list[dict[str, str | None]]:
    """Each FlexStatement header of the reply at `path`: its account, period and
    stamp, and the opening day its AccountInformation states."""
    blocks: list[dict[str, str | None]] = []
    with path.open("rb") as fh:
        for _event, element in ET.iterparse(fh, events=("start",)):
            if element.tag == "FlexStatement":
                blocks.append({"account_id": element.get("accountId"),
                               "from_date": _v20_day(element.get("fromDate")),
                               "to_date": _v20_day(element.get("toDate")),
                               "when_generated": _v20_stamp(element.get("whenGenerated")),
                               "date_opened": None})
            elif element.tag == "AccountInformation" and blocks:
                blocks[-1]["date_opened"] = _v20_day(element.get("dateOpened"))
    return blocks


def _provenance(conn: sqlite3.Connection) -> None:
    """Version 20: `statements` is one row per (file, account block), and
    `source_files`, one row per file, is what every table holding a file's rows
    cites.

    A foreign key's parent has to be unique, so the per-file table is the one
    renamed, which carries every citing table's key with it, and the per-block
    one is created. Each row's kind is its file's prefix. A file still in `raw/`
    beside the journal, or in the journal's own folder, where the demo keeps its
    statement, gives each block's opening day and a row for every block after the
    first. Guarded by `source_files`, so a journal that has run it and is stamped
    lower again, by a build between releases, keeps what it holds.
    """
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                    " AND name = 'source_files'").fetchone():
        return
    conn.execute("SAVEPOINT provenance")
    conn.execute("ALTER TABLE statements RENAME TO source_files")
    conn.execute(_STATEMENTS_V20)
    conn.execute(
        "INSERT INTO statements (kind, source_file, "
        f"{', '.join(_V19_STATEMENT_COLUMNS)}) SELECT CASE WHEN source_file LIKE"
        " 'confirm-%' THEN 'confirm' ELSE 'activity' END, source_file, "
        f"{', '.join(_V19_STATEMENT_COLUMNS)} FROM source_files")
    for column in _V19_STATEMENT_COLUMNS:
        conn.execute(f"ALTER TABLE source_files DROP COLUMN {column}")
    home = Path(conn.execute("PRAGMA database_list").fetchone()[2]).parent
    for (name,) in conn.execute("SELECT source_file FROM source_files").fetchall():
        path = next((p for p in (home / "raw" / name, home / name) if p.is_file()), None)
        try:
            blocks = _v20_blocks(path) if path else []
        except (OSError, ET.ParseError, LookupError, ValueError):
            continue
        for block in blocks:
            values = {**block, "source_file": name}
            conn.execute(
                "INSERT OR IGNORE INTO statements (broker, source_file, account_id, kind,"
                " from_date, to_date, when_generated, base_currency, sha256,"
                " asset_filter, ingested_at) SELECT broker, source_file, :account_id,"
                " kind, :from_date, :to_date, :when_generated, base_currency, sha256,"
                " asset_filter, ingested_at FROM statements WHERE source_file ="
                " :source_file LIMIT 1", values)
            conn.execute("UPDATE statements SET date_opened = :date_opened"
                         " WHERE source_file = :source_file AND account_id = :account_id",
                         values)
    conn.execute("RELEASE provenance")


#: `asked_windows` from version 21: each finished window the source had nothing for
#: at its start, by the series it was asked for and the start it was asked from.
_ASKED_WINDOWS_V21 = """CREATE TABLE IF NOT EXISTS asked_windows (
  conid     TEXT    NOT NULL,
  bar_size  TEXT    NOT NULL,
  start     INTEGER NOT NULL,
  PRIMARY KEY (conid, bar_size, start)
)"""


def _asked_windows(conn: sqlite3.Connection) -> None:
    """Version 21: a window asked of the price source with nothing at its start is
    a row of `asked_windows`, not an all-null `asked` bar in `price_bars`, which
    every reader of the bars had to filter by hand.

    Each marker held moves. Run again on a journal that has run it, it finds the
    table and no marker, so it changes nothing.
    """
    conn.execute(_ASKED_WINDOWS_V21)
    conn.execute("INSERT OR IGNORE INTO asked_windows (conid, bar_size, start)"
                 " SELECT conid, bar_size, ts FROM price_bars WHERE source = 'asked'")
    conn.execute("DELETE FROM price_bars WHERE source = 'asked'")


#: Version 22's index roots, each as IBKR names it and as the price source spells
#: it.
_V22_INDICES = {"SPX": "^GSPC", "VIX": "^VIX", "NDX": "^NDX", "RUT": "^RUT", "XSP": "^XSP"}


def _index_series(conn: sqlite3.Connection) -> None:
    """Version 22: an index's bars are kept under the price source's symbol for it,
    where the 0DTE tab keeps the S&P and the VIX, so each index is one series.

    They move from the conids the journal names for its root, an option's
    underlying, and from a watched root's `watch:` key. A stamp both keys hold
    keeps the row the upsert would keep: the better source, then the later fetch.
    The windows asked under those keys move with them. Run again, it finds no bar
    under any of them.
    """
    for root, index in _V22_INDICES.items():
        olds = [row[0] for row in conn.execute(
            "SELECT TRIM(underlying_conid) FROM trades WHERE TRIM(underlying_symbol) = ?"
            " UNION SELECT TRIM(underlying_conid) FROM securities"
            " WHERE TRIM(underlying_symbol) = ?", (root, root))
            if row[0]]
        for old in [*olds, f"watch:{root}"]:
            for row in conn.execute(
                "SELECT o.bar_size, o.ts, o.source AS os, o.fetched_at AS of,"
                " n.source AS ns, n.fetched_at AS nf FROM price_bars o"
                " JOIN price_bars n ON n.conid = ? AND n.bar_size = o.bar_size AND n.ts = o.ts"
                " WHERE o.conid = ? AND o.close IS NOT n.close", (index, old)).fetchall():
                if (_BAR_RANK.get(row["os"], 0), row["of"]) > (
                        _BAR_RANK.get(row["ns"], 0), row["nf"]):
                    conn.execute(
                        "UPDATE price_bars SET (open, high, low, close, volume, source,"
                        " fetched_at) = (SELECT open, high, low, close, volume, source,"
                        " fetched_at FROM price_bars WHERE conid = ? AND bar_size = ?"
                        " AND ts = ?) WHERE conid = ? AND bar_size = ? AND ts = ?",
                        (old, row["bar_size"], row["ts"], index, row["bar_size"], row["ts"]))
            for table in ("price_bars", "asked_windows"):
                conn.execute(f"UPDATE OR IGNORE {table} SET conid = ? WHERE conid = ?",
                             (index, old))
                conn.execute(f"DELETE FROM {table} WHERE conid = ?", (old,))


#: The zone version 23 reads a daily bar's session in.
_V23_ZONE = ZoneInfo("America/New_York")


def _v23_open(ts: int) -> int:
    """The 09:30 open of the New York day `ts` falls in, as version 23 stamps a
    daily bar."""
    day = datetime.fromtimestamp(ts, _V23_ZONE)
    return int(day.replace(hour=9, minute=30, second=0, microsecond=0).timestamp())


def _daily_stamps(conn: sqlite3.Connection) -> None:
    """Version 23: every daily bar is stamped at the 09:30 open of its New York
    session, whatever the source stamped it, so a session has one stamp in every
    daily series.

    Where two bars of one series stand for one session, the one the upsert would
    keep stays: the better source, then the later fetch. Run again, it finds every
    daily bar at its open.
    """
    sessions: dict[tuple[str, int], list[tuple[tuple[int, str, bool], int]]] = {}
    for row in conn.execute(
            "SELECT conid, ts, source, fetched_at FROM price_bars WHERE bar_size = '1d'"
    ).fetchall():
        opened = _v23_open(row["ts"])
        sessions.setdefault((row["conid"], opened), []).append((
            (_BAR_RANK.get(row["source"], 0), row["fetched_at"], row["ts"] == opened),
            row["ts"]))
    for (conid, opened), held in sessions.items():
        *dropped, (_trust, kept) = sorted(held)
        for _trust, ts in dropped:
            conn.execute("DELETE FROM price_bars WHERE conid = ? AND bar_size = '1d'"
                         " AND ts = ?", (conid, ts))
        if kept != opened:
            conn.execute("UPDATE price_bars SET ts = ? WHERE conid = ? AND bar_size = '1d'"
                         " AND ts = ?", (opened, conid, kept))


#: `job_faults` from version 24: the ledger writes that failed, one row per kind
#: (`ledger.Fault`), the newest kept and cleared when that write next lands.
_JOB_FAULTS_V24 = """CREATE TABLE IF NOT EXISTS job_faults (
  fact    TEXT PRIMARY KEY,
  at      INTEGER NOT NULL,
  detail  TEXT NOT NULL
)"""


def _run_ledger(conn: sqlite3.Connection) -> None:
    """Version 24: the ledger records a write it could not make beside the
    heartbeat, where the collection status reads it, and `job_runs` loses
    `done` and `total`, which nothing read."""
    conn.execute(_JOB_FAULTS_V24)
    held = {r["name"] for r in conn.execute("PRAGMA table_info(job_runs)")}
    for column in ("done", "total"):
        if column in held:
            conn.execute(f"ALTER TABLE job_runs DROP COLUMN {column}")


def _given_back(conn: sqlite3.Connection) -> None:
    """Version 25: a run that gives its instant back keeps it in
    `job_runs.gave_back`, so due-ness reads a give-back rather than inferring one
    from an unclaimed instant with a run after it. Run again, it finds the column."""
    held = {r["name"] for r in conn.execute("PRAGMA table_info(job_runs)")}
    if "gave_back" not in held:
        conn.execute("ALTER TABLE job_runs ADD COLUMN gave_back INTEGER")


def _one_option_book(conn: sqlite3.Connection) -> None:
    """Version 26: the `current_option_positions` view goes. It spelled the option
    book a second time, which `stored.book` reads for every category through one
    join. Run again, it finds no view."""
    conn.execute("DROP VIEW IF EXISTS current_option_positions")


def _earnings_feed(conn: sqlite3.Connection) -> None:
    """Version 27: a fetched earnings date keeps which feed it came from in
    `watchlist.earnings_feed`, "nasdaq" or "tastytrade", so the tab names it. Null
    on a date fetched before, which was Nasdaq's. Run again, it finds the column."""
    held = {r["name"] for r in conn.execute("PRAGMA table_info(watchlist)")}
    if "earnings_feed" not in held:
        conn.execute("ALTER TABLE watchlist ADD COLUMN earnings_feed TEXT")


def _trade_review(conn: sqlite3.Connection) -> None:
    """Version 28: trader corrections and observations follow their original fills."""
    conn.execute("""CREATE TABLE IF NOT EXISTS journal_prompt_fills (
        broker TEXT NOT NULL DEFAULT 'ibkr', trade_id TEXT NOT NULL, PRIMARY KEY (broker, trade_id),
        FOREIGN KEY (broker, trade_id) REFERENCES trades(broker, trade_id) ON DELETE CASCADE
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS campaign_splits (
        broker TEXT NOT NULL DEFAULT 'ibkr', closed_fill TEXT NOT NULL,
        opened_fill TEXT NOT NULL, PRIMARY KEY (broker, closed_fill, opened_fill)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS journal_roll_reasons (
        broker TEXT NOT NULL DEFAULT 'ibkr', account_id TEXT NOT NULL, trade_id TEXT NOT NULL,
        reason TEXT NOT NULL, PRIMARY KEY (broker, account_id, trade_id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS journal_leg_deltas (
        broker TEXT NOT NULL DEFAULT 'ibkr', account_id TEXT NOT NULL, trade_id TEXT NOT NULL,
        delta REAL NOT NULL CHECK(delta BETWEEN -1 AND 1), observed_at TEXT NOT NULL,
        PRIMARY KEY (broker, account_id, trade_id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS trade_collateral (
        broker TEXT NOT NULL DEFAULT 'ibkr', account_id TEXT NOT NULL, anchor_fill TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('covered_call','cash_secured_put')), share_conid TEXT,
        CHECK((kind='covered_call' AND share_conid IS NOT NULL) OR
              (kind='cash_secured_put' AND share_conid IS NULL)),
        PRIMARY KEY (broker, account_id, anchor_fill)
    )""")


#: Every schema change, in order: the version a journal is stamped once the step
#: has run, and the step. A released step is never edited, and reads and writes
#: only what it spells itself, the baseline in the DDL constants above, which are
#: frozen with it: a later change to the schema or to a format a step spells is a
#: step of its own.
_STEPS: tuple[tuple[int, Callable[[sqlite3.Connection], None]], ...] = (
    (19, _baseline),
    (20, _provenance),
    (21, _asked_windows),
    (22, _index_series),
    (23, _daily_stamps),
    (24, _run_ledger),
    (25, _given_back),
    (26, _one_option_book),
    (27, _earnings_feed),
    (28, _trade_review),
)
SCHEMA_VERSION = _STEPS[-1][0]

_V0_2_0_STAMP = 16

#: A first open that stops between its schema script, which commits as it runs,
#: and its first stamp leaves its build's tables and no stamp. Every build before
#: v0.2.0 made trades without the first column (added in version 13) or watchlist
#: without the second (added in v0.2.0's version 16). Every build since makes both.
_V0_2_0_COLUMNS = (("trades", "fx_rate_estimated"), ("watchlist", "earnings_checked_at"))


def _stamp(conn: sqlite3.Connection) -> int:
    """The version this journal is stamped at, 0 for a new one.

    A journal a NEWER optjournal has migrated is refused and left exactly as it
    is. Every step brings a table to THIS code's definition, which for a newer
    schema is a rebuild backwards: an old server still running after an update
    would roll the keys back on its next request, and the new code forward again,
    dropping the views under readers each time.

    A journal from before v0.2.0 is refused the same way, because the steps that
    brought one up to v0.2.0's schema are gone and the ones left would fail partway
    through it. One with no stamp is told by its tables (`_V0_2_0_COLUMNS`).

    Whether `schema_version` exists is read first: another open may be making
    this journal now, so a table missing at one read can exist at the next.
    """
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                    " AND name = 'schema_version'").fetchone():
        stamped = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
    else:
        stamped = None                      # no schema_version yet: a new journal
    if stamped is not None and stamped > SCHEMA_VERSION:
        raise Refused(
            "newer", f"this journal is at schema version {stamped}, newer than this "
                     f"optjournal's {SCHEMA_VERSION}: a newer copy has opened it. Restart "
                     f"optjournal so the updated code serves it, or update this copy.")
    if stamped is not None and stamped < _V0_2_0_STAMP:
        raise Refused(
            "older", f"this journal is at schema version {stamped}, from before v0.2.0, "
                     f"and this release of optjournal cannot open it.")
    if stamped is None:
        for table, column in _V0_2_0_COLUMNS:
            made = {r[0] for r in conn.execute("SELECT name FROM pragma_table_info(?)", (table,))}
            if made and column not in made:
                raise Refused("older", "this journal is from before v0.2.0, and this release "
                                       "of optjournal cannot open it.")
    return stamped or 0


def migrate(conn: sqlite3.Connection) -> None:
    """Run every step above the journal's stamp, in order.

    A journal at the head costs two reads and takes no lock, so every request
    can open the journal. Only one behind takes the cross-process lock (`locks`),
    because two migrations must not interleave and a `threading.Lock` cannot say
    that across processes. A reader takes no lock at all, which is why a step
    drops only what it replaces (`_stale_views`).
    """
    if _stamp(conn) < SCHEMA_VERSION:
        with locked(_lock_path(conn)):
            _migrate_unlocked(conn)


def _migrate_unlocked(conn: sqlite3.Connection) -> None:
    """The steps above the stamp, each stamped as it lands, after a snapshot of
    the journal they start from, and the live views with the last stamp. Call
    `migrate`, which holds the lock."""
    # Read again: another process may have run them while this one waited.
    stamped = _stamp(conn)
    if stamped < SCHEMA_VERSION and conn.execute("SELECT 1 FROM sqlite_master").fetchone():
        try:
            snapshot(conn, version=stamped)
        except (sqlite3.Error, OSError) as exc:
            raise sqlite3.OperationalError(
                f"this journal was left at schema version {stamped}: the copy taken"
                f" before migrating it to {SCHEMA_VERSION} could not be written: {exc}"
            ) from exc
    for version, step in _STEPS:
        if version > stamped:
            step(conn)
            conn.execute(
                "INSERT INTO schema_version (version, applied_at) "
                "VALUES (?, datetime('now'))",
                (version,),
            )
            if version == SCHEMA_VERSION:
                # The live views, once every step has made the columns they read,
                # in the last stamp's transaction so no open reaches the head
                # without them.
                for view in _stale_views(conn, _VIEW_SQL):
                    conn.execute(f"DROP VIEW IF EXISTS {view}")
                    if view in _VIEW_SQL:
                        conn.execute(f"CREATE VIEW {view} AS\n{_VIEW_SQL[view]}")
            conn.commit()


#: Snapshots kept beside the journal: enough to reach back past a bad sync
#: without unbounded growth.
SNAPSHOTS_KEPT = 8

#: Copies a migration took, kept apart from the syncs' snapshots and counted on
#: their own: the journal a migration started from is not one `raw/` rebuilds.
MIGRATION_COPIES_KEPT = 2

#: How a migration's copy is told from a sync's snapshot: by the version it holds.
_MIGRATION_COPY = re.compile(r"-v\d+\.db$")

def snapshot(conn: sqlite3.Connection, *, version: int | None = None) -> Path:
    """`VACUUM INTO` a timestamped copy beside the journal, keeping the newest
    `SNAPSHOTS_KEPT`. Returns its path; raises `sqlite3.Error` or `OSError`.

    One stdlib call: no git, no configurable repo root that could point at the
    wrong repository, and unlike a file copy it is consistent without stopping
    writers -- `VACUUM INTO` reads through one transaction. `version` names the
    copy a migration takes of a journal at that version: `-v<version>` follows
    the stamp, so it sorts before, and never collides with, one taken in the same
    second once it has run, and it counts only against the other migration
    copies, the newest `MIGRATION_COPIES_KEPT` of which are kept.

    Beside the database rather than inside `raw/`, because `raw/` is the
    provenance root for BROKER-SUPPLIED files and a snapshot is derived data.
    """
    live = Path(conn.execute("PRAGMA database_list").fetchone()["file"])
    out = live.parent / SNAPSHOTS
    tag = "" if version is None else f"-v{version}"
    target = out / f"{live.stem}-{clock.file_stamp()}{tag}.db"
    out.mkdir(parents=True, exist_ok=True)
    conn.execute("VACUUM INTO ?", (str(target),))
    _prune_snapshots(out, live.stem, migration=version is not None)
    return target


def _prune_snapshots(directory: Path, stem: str, *, migration: bool) -> None:
    """Keep the newest `SNAPSHOTS_KEPT` of the syncs' snapshots, or with
    `migration` the newest `MIGRATION_COPIES_KEPT` of the copies a migration
    took, so neither kind prunes the other.

    Sorted by NAME, not mtime: the stamp is in the filename in a format that
    sorts chronologically, and a name cannot be changed by a file copy the way an
    mtime can.
    """
    try:
        existing = sorted(p for p in directory.glob(f"{stem}-*.db")
                          if bool(_MIGRATION_COPY.search(p.name)) == migration)
    except OSError:
        return
    kept = MIGRATION_COPIES_KEPT if migration else SNAPSHOTS_KEPT
    for stale in existing[:-kept]:
        try:
            stale.unlink()
        except OSError as exc:
            log.warning("could not remove old snapshot %s: %s", stale.name, exc)


def upsert(conn: sqlite3.Connection, table: str, row: Mapping[str, Any], *,
           key: Iterable[str] = (), update: Iterable[str] = (),
           where: str = "") -> sqlite3.Cursor:
    """INSERT `row`; on a conflict over `key`, update `update` where `where`
    holds, or do nothing. With no `key`, a plain INSERT, which a constraint
    refuses.

    The one way a writer names its columns: the row is a mapping, bound by name,
    so a column and its value are spelled once, side by side. Hand-counted `?`
    strings beside a column list can bind a value to its neighbour's column
    without raising.
    """
    columns = list(row)
    action = ("DO UPDATE SET " + ", ".join(f"{c}=excluded.{c}" for c in update)
              + (f" WHERE {where}" if where else "")) if update else "DO NOTHING"
    conflict = f" ON CONFLICT({', '.join(key)}) {action}" if key else ""
    return conn.execute(
        f"INSERT INTO {table} ({', '.join(columns)})"
        f" VALUES ({', '.join(':' + c for c in columns)}){conflict}", row)


def statement_tables(conn: sqlite3.Connection) -> list[str]:
    """Every table whose rows cite the file they were read from: `statements`, and
    each table a statement fills. Read from the schema's foreign keys, so a table
    added later is one of them without being named anywhere."""
    return [name for (name,) in conn.execute(
        "SELECT m.name FROM sqlite_master m, pragma_foreign_key_list(m.name) f"
        " WHERE m.type = 'table' AND f.\"table\" = 'source_files' ORDER BY m.name")]


def repoint(conn: sqlite3.Connection, keep: str,
            copies: list[str]) -> tuple[dict[str, int], int]:
    """Re-point every row citing one of `copies`, byte-identical copies of `keep`,
    at `keep`, and drop the copies' provenance, whose `statements` rows describe
    the same blocks as `keep`'s. Returns how many rows each other statement table
    re-pointed, and how many of the copies had provenance to drop."""
    marks = ",".join("?" * len(copies))
    repointed = {}
    for table in statement_tables(conn):
        if table == "statements":
            conn.execute(f"DELETE FROM statements WHERE source_file IN ({marks})", copies)
        else:
            repointed[table] = conn.execute(f"UPDATE {table} SET source_file = ?"
                                            f" WHERE source_file IN ({marks})",
                                            (keep, *copies)).rowcount
    dropped = conn.execute(f"DELETE FROM source_files WHERE source_file IN ({marks})",
                           copies).rowcount
    return repointed, dropped


def delete_account(conn: sqlite3.Connection, account_id: str) -> None:
    """Delete every row a statement brought for `account_id`, from each of the
    `statement_tables`, and the files no `statements` row describes any longer.
    What a reader wrote is not a statement's, so it stays."""
    for table in statement_tables(conn):
        conn.execute(f"DELETE FROM {table} WHERE account_id = ?", (account_id,))
    conn.execute("DELETE FROM source_files WHERE source_file NOT IN"
                 " (SELECT source_file FROM statements)")


def accounts(conn: sqlite3.Connection) -> set[str]:
    """The accounts the journal holds a statement for."""
    return {str(account) for (account,) in conn.execute(
        "SELECT DISTINCT account_id FROM statements")}


def probe_accounts(path: Path, *, immutable: bool = False) -> set[str]:
    """The `accounts` of the journal at `path`, read without migrating it, so a
    journal any release wrote answers (`read_only`). No account where there is no
    journal or SQLite cannot read one: a probe fails open."""
    try:
        with read_only(path, immutable=immutable) as conn:
            return accounts(conn)
    except sqlite3.Error:
        return set()


def check_opens(path: Path, *, immutable: bool = False) -> None:
    """Raise `Refused` as an open of the journal at `path` would (`_stamp`), read
    without migrating it (`read_only`), so a move or an offer can ask before it
    hands this release a journal it cannot open. `sqlite3.Error` where SQLite
    cannot read one."""
    with read_only(path, immutable=immutable) as conn:
        _stamp(conn)


@contextmanager
def read_only(path: Path, *, immutable: bool):
    """A connection that cannot change the journal at `path`, closed on exit,
    for a probe that must not migrate what it reads. `immutable` also keeps
    away the `-wal` and `-shm` files a read of a WAL journal creates, for a
    journal in someone else's folder.

    The URI comes from `as_uri()`, which escapes the path: interpolated as text,
    a `#` or `?` in a folder name cut the path short and dropped `mode=ro`, so
    SQLite opened, and created, some other file.
    """
    mode = "ro&immutable=1" if immutable else "ro"
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def open_journal(path: Path):
    """A migrated connection, closed on exit.

    The pattern is policy (a journal connection is always migrated before use),
    so it lives here rather than being re-derived at each call site.

    Yields a connection rather than caching one: sqlite3 objects cannot
    cross threads, and the web server is threaded, so per-use connections
    are the correctness requirement, not an inefficiency.

    Raises SQLite's errors, and refuses (`Refused`, kind `newer` or `older`) a
    journal a newer optjournal has stamped or one from before v0.2.0 (`_stamp`).
    """
    conn = connect(path)
    try:
        migrate(conn)
        yield conn
    finally:
        # Roll back before closing, explicitly rather than through close(). A
        # statement that raises leaves the connection IN A TRANSACTION holding the
        # write lock (a refused INSERT leaves `in_transaction` True), and the next
        # writer then blocks for the whole BUSY_TIMEOUT_MS before failing with
        # "database is locked". `close()` releases it too, today; this makes the
        # guarantee this function's rather than sqlite3's cleanup's.
        if conn.in_transaction:
            conn.rollback()
        conn.close()


@contextmanager
def read(path: Path) -> Iterator[sqlite3.Connection]:
    """One read transaction on the journal at `path`, closed on exit: every
    statement sees the journal as one commit left it, whatever is written
    meanwhile, so a payload built from many reads agrees with itself. It cannot
    write (`query_only`): a write belongs in a unit (`write`).
    """
    with open_journal(path) as conn:
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        yield conn


class write:
    """One unit of work on the journal at `path`: a migrated connection in one
    transaction, committed when the work returns and rolled back, all of it, when
    the work raises. Closed on exit.

    The one place a write commits. Writers take the unit's connection and never
    commit or begin, so whoever opens the unit decides what lands together: one
    statement ingested, one write a reader made. A run that fetches between its
    writes opens one per write, so it holds the write lock across no fetch and no
    pause, and a request made inside a unit is refused (`locks.holding`). IMMEDIATE,
    so the lock is taken, or waited for (`BUSY_TIMEOUT_MS`),
    before the work reads: a deferred transaction that read first fails at its
    first write, without waiting, once another writer has committed meanwhile.

    A unit that changed a row moves the data version (`data_version`) in the same
    commit, so whoever reads it learns that something was written, whoever wrote
    it.

    The work sets `snapshot_due` when what it wrote calls for a snapshot, and the
    unit takes one after its commit (`backup`), since `VACUUM INTO` cannot run in
    a transaction: then `snapshot` is the copy, or `warnings` says why there is
    none.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.snapshot_due = False
        self.snapshot: Path | None = None
        self.warnings: list[str] = []

    def __enter__(self) -> sqlite3.Connection:
        with ExitStack() as opening:
            opening.enter_context(holding("the journal's write lock"))
            self._conn = opening.enter_context(open_journal(self.path))
            self._conn.execute("BEGIN IMMEDIATE")
            self._changes = self._conn.total_changes
            self._close = opening.pop_all()
        return self._conn

    def __exit__(self, kind: type[BaseException] | None, *_: object) -> None:
        # Whatever the work raised is the caller's, re-raised after the close,
        # which rolls back what the work left uncommitted.
        with self._close:
            if kind is not None:
                return
            if self._conn.total_changes > self._changes:
                self._conn.execute(f"PRAGMA user_version = {data_version(self._conn) + 1}")
            self._conn.commit()
        if self.snapshot_due:
            self.snapshot, warning = backup(self.path)
            self.warnings.extend(filter(None, [warning]))


def data_version(conn: sqlite3.Connection) -> int:
    """What every unit of work that changed a row moves by one: SQLite's
    `user_version`, a number in the file's header that nothing else here sets. In
    the header rather than a table, so it needs no step of the migration, and it
    is rolled back with the unit it is moved in."""
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def backup(path: Path) -> tuple[Path | None, str | None]:
    """A snapshot of the journal at `path`, or None and the reason there is none.

    Returned rather than raised: a backup that fails must not fail the write it
    protects, and a caller reports it apart from a write that called for none.
    """
    try:
        with open_journal(path) as conn:
            return snapshot(conn), None
    except (sqlite3.Error, OSError, Refused) as exc:
        log.warning("could not snapshot the journal: %s", exc)
        return None, f"the journal could not be snapshotted: {exc}"
