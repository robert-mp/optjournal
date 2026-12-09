"""Fold archived Flex statements into the journal database.

Ingest is idempotent by construction. Statements overlap, as a 30-day and a
365-day query hold the same recent fills, so trades and cash transactions are
keyed on IBKR's own identifiers, and a row already held is left alone. THE WRITE
POLICY FOR TRADES IS RANKED, which every other module that describes it points
at: a fill already held is rewritten whole only by a source of higher rank
(`SOURCE_RANK`), so the next day's settled Activity Statement supersedes a
same-session Trade Confirmation and never the reverse, and a confirm row a
statement does not restate for its own days is deleted
(`_drop_confirms_not_restated`). `first_seen_at` records when the
journal first saw a row rather than when it was last re-presented, and a
supersede does not touch it.

Every asset category is stored. Category scoping is a query-time concern --
every consumer already filters on `asset_category` -- and storage is not: a row
dropped here costs a re-ingest to recover, a row stored costs nothing.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, TypedDict

from optjournal import clock, ibkr
from optjournal.bars import fold_watch_bars
from optjournal.db import DEFAULT_BROKER, upsert, write
from optjournal.fills import IN_ORDER_SQL, NormalisedFill
from optjournal.statement import (
    Block,
    StatementMeta,
    StatementUnreadable,
    read_archived,
    read_reply,
)
from optjournal.stored import UNPRICED_CLOSE, FxRate, original

#: How much to trust each Flex query, when both describe the same fill: the
#: kinds' own ranks, by the `source_kind` their rows store. An unknown value ranks
#: 0 so a source added later cannot silently outrank either of these by accident --
#: it has to be given a rank, deliberately.
SOURCE_RANK: dict[str, int] = {kind.source_kind: kind.rank
                               for kind in (ibkr.ACTIVITY, ibkr.CONFIRM)}

def _restate(conn: sqlite3.Connection, table: str, row: dict[str, Any], *,
             key: tuple[str, ...]) -> None:
    """Write `row`, or restate the row its `key` names: the one rule every
    statement writer restates a row by.

    Everything but the key and `first_seen_at` is rewritten, including fields
    that cannot really change, so the row becomes the restating statement's
    ENTIRE rather than a blend of two. Taking `proceeds_base` while keeping the
    confirm's `fx_rate_to_base` (the rate it was derived from) would store a row
    whose own figures disagree.

    `first_seen_at` records when the JOURNAL first saw the row, which is a fact
    about the journal rather than about the row: a supersede is not a new
    sighting, and re-dating it would make every trade confirmed yesterday read as
    new the morning its Activity Statement lands -- precisely the day a reader
    stops needing to be told.
    """
    upsert(conn, table, row, key=key,
           update=[c for c in row if c not in key and c != "first_seen_at"])


@dataclass(slots=True)
class IngestResult:
    """What one ingest wrote: the one answer every report of it reads, and the
    trigger of a sync's snapshot."""

    source_file: str
    already_ingested: bool = False
    #: Set when this file was skipped because another already-ingested file
    #: holds byte-identical content. Distinct from `already_ingested` alone,
    #: which also covers re-ingesting the same filename.
    duplicate_of: str | None = None
    trades_inserted: int = 0
    #: The trade ids of those fills, in the order the statement lists them.
    new_trade_ids: list[str] = field(default_factory=list)
    #: Fills the journal already held, rewritten from a source that knows more
    #: about them: an Activity Statement over a same-session Trade Confirmation.
    #: Counted apart from `trades_inserted` so a morning sync reports three
    #: fills SETTLED (`sync.SyncResult.settled`) rather than three fills NEW,
    #: which they would not be.
    trades_superseded: int = 0
    #: Confirm rows deleted because this statement, the record of their days,
    #: does not hold them under their trade id (`_drop_confirms_not_restated`).
    confirms_dropped: int = 0
    trades_skipped_existing: int = 0
    cash_inserted: int = 0
    cash_skipped_existing: int = 0
    positions_written: int = 0
    securities_written: int = 0
    equity_summaries_written: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def new_activity(self) -> bool:
        """A new fill or cash row: what a sync reports as a change, and what
        calls for a snapshot."""
        return bool(self.trades_inserted or self.cash_inserted)


def _columns(shape: Any) -> dict[str, Any]:
    """A seam shape as the row it names: each field under its column, and `raw` as
    the JSON its column holds."""
    row = {f.name: getattr(shape, f.name) for f in fields(shape)}
    row["raw"] = json.dumps(shape.raw, default=str, sort_keys=True)
    return row


def _record_statement(conn: sqlite3.Connection, blocks: Iterable[Block],
                      source_file: str, digest: str, base_currency: str | None) -> None:
    """The provenance of `source_file`: its `source_files` row, and a `statements`
    row per block, its account, period and opening day beside the file's kind,
    base currency and digest.

    Written first: every table holding the file's rows cites `source_files`, so
    its row has to exist before theirs. The rows follow the file they describe: a
    confirm's poll rewrites the day's file with a later payload, so a row kept
    from an earlier read would claim the wrong period and stamp, or an account
    the file no longer holds.
    """
    upsert(conn, "source_files", {"source_file": source_file}, key=("source_file",))
    conn.execute("DELETE FROM statements WHERE source_file = ?", (source_file,))
    stamp = clock.stamp()
    for block in blocks:
        meta = block.meta
        _restate(conn, "statements", {
            "broker": DEFAULT_BROKER,
            "source_file": source_file,
            "account_id": meta.account_id,
            "kind": meta.kind.source_kind,
            "from_date": meta.from_date,
            "to_date": meta.to_date,
            "when_generated": meta.when_generated,
            "date_opened": meta.date_opened,
            "base_currency": base_currency,
            "sha256": digest,
            "asset_filter": "ALL",
            "ingested_at": stamp,
        }, key=("source_file", "account_id"))


def ingest_files(
    db_path: Path, paths: Iterable[Path], *, reingest: bool,
) -> tuple[list[IngestResult], list[tuple[Path, StatementUnreadable]]]:
    """Ingest each of `paths` into the journal at `db_path`, each in a unit of its
    own (`db.write`): what each wrote, and each that could not be read, and why.

    SKIPPED, not fatal: stopping at one unreadable file would leave everything
    archived after it un-ingested. Returned beside the rest, so a skip never reads
    as a clean run.
    """
    results: list[IngestResult] = []
    unreadable: list[tuple[Path, StatementUnreadable]] = []
    for path in paths:
        try:
            with write(db_path) as conn:
                results.append(ingest_file(conn, path, reingest=reingest))
        except StatementUnreadable as exc:
            unreadable.append((path, exc))
    return results, unreadable


def ingest_file(
    conn: sqlite3.Connection,
    path: Path,
    *,
    reingest: bool = False,
) -> IngestResult:
    """Ingest one archived Activity Statement. Safe to call repeatedly.

    In the caller's unit (`db.write`), one per statement: a statement row with
    half its sections is worse than none, because the digest check then skips the
    file as already ingested on every retry.
    """
    raw_bytes = read_archived(path)
    digest = hashlib.sha256(raw_bytes).hexdigest()
    result = IngestResult(source_file=path.name)

    if not reingest:
        existing = conn.execute(
            "SELECT sha256 FROM statements WHERE source_file = ?", (path.name,)
        ).fetchone()
        if existing and existing["sha256"] == digest:
            result.already_ingested = True
            return result

        # Same bytes under a different name. `archive.store` dedupes at write
        # time, so `fetch` cannot produce this -- but a direct `ingest`, a
        # copied file, or a restore from backup can, and each one would
        # otherwise add a redundant provenance row claiming to be a distinct
        # statement. The row data itself is protected by the primary keys;
        # this protects `statements` as an audit trail.
        twin = original(conn, digest)
        if twin is not None:
            result.already_ingested = True
            result.duplicate_of = twin
            return result

    stmt = read_reply(raw_bytes, expect=ibkr.ACTIVITY, source=path.name)
    result.warnings.extend(stmt.warnings)
    _record_statement(conn, stmt.blocks, path.name, digest, stmt.base_currency)
    for block in stmt.blocks:
        result.confirms_dropped += _drop_confirms_not_restated(
            conn, block.meta, block.fills)
        _ingest_trades(conn, block.fills, path.name, result,
                       base_currency=stmt.base_currency)
        _ingest_cash(conn, block.cash, path.name, result)
        _ingest_positions(conn, block.positions, path.name, result)
        _ingest_securities(conn, block.securities, result)
        _ingest_equity_summaries(conn, block.navs, path.name, result)
    fold_watch_bars(conn)
    return result


def store_confirms(
    conn: sqlite3.Connection,
    path: Path,
    base_currency: str,
    rates: Mapping[str, float | None],
) -> IngestResult:
    """Store one archived Trade Confirmation payload, each fill converted into
    `base_currency` at the rate `rates` holds for its currency, or at none. Safe to call
    repeatedly, in a unit of its own, as `ingest_file` is. A confirm states no
    rate, so the one a fill is stored at is the journal's estimate, the live rate
    `estimate.live_rates` asks before the unit opens; every caller goes through
    `estimate.ingest_confirms`.

    A confirm is FILLS ONLY. It carries no cash transactions, no position
    snapshot, no securities and no NAV, so this writes the provenance row and the
    trades and nothing else -- rather than calling `ingest_file`, which writes five
    sections a confirm does not have. It carries no realised
    P&L either, so each same-session close then gets an estimate, which
    `estimate.ingest_confirms` prices once this has stored the fills.

    IDEMPOTENT BY RANK, not by digest. `ingest_file` short-circuits on unchanged
    bytes; that is wrong here, because the useful case is the SAME query polled
    again through the session, where the payload grows by a fill and re-reading the
    earlier ones must be free. `_ingest_trades` already does that: a fill whose
    stored row came from an equal-or-better source is skipped, so re-ingesting
    costs a few primary-key lookups and leaves every trade row as it was.
    """
    result = IngestResult(source_file=path.name)
    raw_bytes = path.read_bytes()
    stmt = read_reply(raw_bytes, expect=ibkr.CONFIRM, source=path.name)
    result.warnings.extend(stmt.warnings)
    fills = [replace(fill, fx_rate_to_base=1.0 if fill.currency == base_currency
                     else rates.get(fill.currency))
             for block in stmt.blocks for fill in block.fills]

    # A confirm IS a source file, and recording it keeps every trade row's
    # provenance answerable.
    _record_statement(conn, stmt.blocks, path.name,
                      hashlib.sha256(raw_bytes).hexdigest(), base_currency)
    _ingest_trades(conn, fills, path.name, result, base_currency=base_currency,
                   source_kind=ibkr.CONFIRM.source_kind)
    fold_watch_bars(conn)
    return result


def _drop_confirms_not_restated(
    conn: sqlite3.Connection, meta: StatementMeta, fills: Iterable[NormalisedFill],
) -> int:
    """Delete the confirm rows of `meta`'s account dated inside its period that
    `fills`, its block's, do not hold. Returns how many.

    The statement is the record of its own days. A confirm it does not restate
    under the same trade id is one it records under another id or not at all,
    and left standing it counts a fill twice: the contract nets double what the
    account holds, and an execution id the statement brings back trips
    `trades_exec`, refusing the whole statement.
    """
    held = {fill.trade_id for fill in fills}
    stale = [
        (DEFAULT_BROKER, row["trade_id"]) for row in conn.execute(
            "SELECT trade_id FROM trades WHERE broker = ? AND account_id = ?"
            " AND source_kind = ? AND trade_date BETWEEN ? AND ?",
            (DEFAULT_BROKER, meta.account_id, ibkr.CONFIRM.source_kind, meta.from_date,
             meta.to_date),
        )
        if row["trade_id"] not in held
    ]
    conn.executemany("DELETE FROM trades WHERE broker = ? AND trade_id = ?", stale)
    return len(stale)


def unpriced_closes(conn: sqlite3.Connection) -> dict[str, list[LedgerFill]]:
    """Every same-session close IBKR has not priced, by trade id, with every
    stored fill of its contract in its account (`_contract_ledger`).

    Over the whole journal rather than one payload, so a close written before the
    fills it closes were on record is priced by the next poll that has them. A
    close already priced is not one, which keeps a re-poll free.
    """
    pending = conn.execute(
        f"SELECT account_id, conid, trade_id FROM trades WHERE broker = ? AND {UNPRICED_CLOSE}",
        (DEFAULT_BROKER,),
    ).fetchall()
    return {row["trade_id"]: _contract_ledger(conn, row["account_id"], row["conid"])
            for row in pending}


def store_realized(conn: sqlite3.Connection, realized: Mapping[str, float]) -> None:
    """Write the journal's estimate of each close's native P&L, by trade id.

    Written where IBKR's figure goes, `fifo_pnl_realized` and its base at the
    row's own rate, so every reader sums it unchanged, and `pnl_estimated` marks
    it. The Activity Statement's supersede replaces all three with IBKR's figures.
    """
    conn.executemany(
        "UPDATE trades SET fifo_pnl_realized = ?, fifo_pnl_realized_base = ? * fx_rate_to_base,"
        " pnl_estimated = 1 WHERE broker = ? AND trade_id = ?",
        [(native, native, DEFAULT_BROKER, trade_id) for trade_id, native in realized.items()],
    )


@dataclass(frozen=True, slots=True)
class LedgerFill:
    """One fill as FIFO sees it (`estimate.fifo_realized`).

    `cash` is what the fill moved in the contract's currency, proceeds plus
    commission, so a sell is positive and a buy negative.
    """

    trade_id: str
    quantity: float
    cash: float
    open_close: str | None


def _contract_ledger(conn: sqlite3.Connection, account_id: str,
                     conid: str) -> list[LedgerFill]:
    """Every stored fill of one contract in one account, in the order they
    happened (`fills.IN_ORDER_SQL`), which the episode walk folds them in too."""
    return [
        LedgerFill(row["trade_id"], row["quantity"], row["cash"], row["open_close"])
        for row in conn.execute(
            "SELECT trade_id, quantity, open_close,"
            " COALESCE(proceeds, 0) + COALESCE(ib_commission, 0) AS cash"
            " FROM trades WHERE broker = ? AND account_id = ? AND conid = ?"
            f" ORDER BY {IN_ORDER_SQL}",
            (DEFAULT_BROKER, account_id, conid),
        )
    ]


def _commission_base(
    commission: float | None,
    commission_ccy: str | None,
    instrument_ccy: str | None,
    rate: float,
    base_ccy: str | None,
) -> tuple[float | None, str | None]:
    """The commission in base currency, converted at a rate that applies to it,
    and what was done with it when it is billed in another currency than the
    instrument's, for the warning, else None.

    `fxRateToBase` belongs to the INSTRUMENT's currency, so using it on the
    commission is right only while the two currencies agree. On this account
    they disagree on FX conversions: IBKR bills the commission on an EUR.SEK
    conversion in EUR while the row's currency is SEK, and multiplying a EUR
    amount by the SEK->EUR rate stored a figure 11x too small.

    Three cases, in order of what the data can actually support:

    * commission already in base -- no conversion applies, rate is 1.
    * commission in the instrument's currency -- fxRateToBase is its rate.
    * neither -- the statement carries no rate for that currency, so None is
      the honest answer. The native amount is stored regardless, and the
      caller warns; inventing a rate would be worse than admitting the gap.
    """
    if commission is None:
        return None, None
    if commission_ccy and commission_ccy == base_ccy:
        return commission, (None if commission_ccy == instrument_ccy
                            else f"treated as already-base {base_ccy}")
    if not commission_ccy or commission_ccy == instrument_ccy:
        return commission * rate, None
    return None, "left unconverted: the statement carries no rate for it"


def _stored_rank(conn, trade_id: Any) -> int | None:
    """The rank of the fill already stored under this key, or None if new.

    Read BEFORE the write, and it is what decides the write -- rather than a
    `WHERE` on the upsert, as `bars.upsert_bars` has. Here `trades_inserted` has
    to keep meaning "fills the journal had not seen": the sync's detail and the
    Sync button print it, and `DO UPDATE` reports a supersede and an insert
    identically, so superseding yesterday's confirms would announce them as new
    fills every morning. Knowing whether the row existed is the only way to tell
    those apart, so the rank comparison lives here too, once, in Python.
    """
    row = conn.execute(
        "SELECT source_kind FROM trades WHERE broker = ? AND trade_id = ?",
        (DEFAULT_BROKER, trade_id),
    ).fetchone()
    if row is None:
        return None
    return SOURCE_RANK.get(row["source_kind"], 0)


def _ingest_trades(conn, fills, source_file: str, result: IngestResult,
                   base_currency: str | None,
                   source_kind: str = ibkr.ACTIVITY.source_kind) -> None:
    """Write broker-neutral fills into the trades table.

    Reads `NormalisedFill`s, never a broker's own model.

    `source_kind` says WHICH Flex query these fills came from, and ranks them
    (`SOURCE_RANK`): a same-session Trade Confirmation may be superseded by the
    next day's Activity Statement, never the other way round.

    `fx_rate_estimated` records where `fill.fx_rate_to_base` came from (`FxRate`).
    A confirm carries no rate, so one on a confirm's fill is the journal's
    live estimate, and every `*_base` figure written from it is an estimate until
    the statement supersedes it. Its own column rather than read off
    `source_kind`, because a confirm already quoted in the base currency has a
    rate of exactly 1.0 and nothing about it is estimated. A fill with no rate at
    all (`FxRate.MISSING`) is stored at 1.0.
    """
    incoming_rank = SOURCE_RANK.get(source_kind, 0)
    unconverted: Counter[str] = Counter()
    for fill in fills:
        stored_rank = _stored_rank(conn, fill.trade_id)
        if stored_rank is not None and incoming_rank <= stored_rank:
            # Already known, and this query knows no more about it than the row
            # does. Covers both the overlapping statements this journal has
            # always re-read and a confirm query re-run after the Activity
            # Statement has landed -- which must not walk the settled figures
            # back to what the fill looked like mid-session.
            result.trades_skipped_existing += 1
            continue

        rate = 1.0 if fill.fx_rate_to_base is None else fill.fx_rate_to_base
        proceeds = fill.proceeds
        commission = fill.ib_commission
        realized = fill.fifo_pnl_realized
        # `ib_commission_base` is commission x fxRateToBase, and that rate is
        # the INSTRUMENT's. So the conversion is only right while the commission
        # is billed in the instrument's currency, which the commission currency
        # IBKR sends lets this check rather than assume (`_commission_base`). A
        # warning, not a raise: a real broker quirk should surface, not abort an
        # ingest -- the native figure is stored correctly either way, only the
        # base conversion is suspect.
        commission_ccy = fill.ib_commission_currency
        commission_base, handled = _commission_base(
            commission, commission_ccy, fill.currency, rate, base_currency
        )

        row = {
            "broker": DEFAULT_BROKER,
            **_columns(fill),
            "fx_rate_to_base": rate,
            "proceeds_base": None if proceeds is None else proceeds * rate,
            "ib_commission_base": commission_base,
            "fifo_pnl_realized_base": None if realized is None else realized * rate,
            "source_file": source_file,
            "first_seen_at": clock.stamp(),
            "source_kind": source_kind,
            "fx_rate_estimated": (
                FxRate.MISSING if fill.fx_rate_to_base is None
                else FxRate.ESTIMATED if (source_kind == ibkr.CONFIRM.source_kind
                                          and fill.currency != base_currency)
                else FxRate.STATED),
            # What the broker sent, so a supersede clears the journal's estimate.
            "pnl_estimated": 0,
        }
        # Ranked, not first-write-wins: a confirm landing first must not block
        # the Activity Statement's settled row. Reaching this line is what decides
        # a supersede (`_stored_rank`), so the update is unconditional.
        _restate(conn, "trades", row, key=("broker", "trade_id"))
        if stored_rank is None:
            result.trades_inserted += 1
            result.new_trade_ids.append(fill.trade_id)
        else:
            result.trades_superseded += 1

        # Warned only for a row this ingest actually wrote, because a warning is
        # a report of a decision TAKEN -- and an already-known fill took no
        # decision, having `continue`d above. Warned for every fill read, each
        # sync would repeat it for every overlapping statement's row, and a
        # warning that fires daily on correctly-handled data is one nobody reads
        # when it finally means something.
        if commission and handled:
            result.warnings.append(
                f"trade {fill.trade_id}: commission billed in {commission_ccy}"
                f" but the instrument trades in {fill.currency}; {handled}"
            )
        if fill.fx_rate_to_base is None:
            unconverted[fill.currency] += 1
    result.warnings.extend(
        f"{n} {currency} fill{'s' * (n > 1)} without a rate into {base_currency}:"
        " stored unconverted until the statement lands"
        for currency, n in unconverted.items())


def _ingest_cash(conn, cash, source_file: str, result: IngestResult) -> None:
    """Write broker-neutral cash transactions. `amount_base` is ours to derive."""
    for c in cash:
        inserted = upsert(conn, "cash_transactions", {
            "broker": DEFAULT_BROKER,
            **_columns(c),
            "amount_base": c.amount * c.fx_rate_to_base,
            "source_file": source_file,
            "first_seen_at": clock.stamp(),
        }, key=("broker", "transaction_id")).rowcount
        if inserted:
            result.cash_inserted += 1
        else:
            result.cash_skipped_existing += 1


def _ingest_positions(conn, positions, source_file: str, result) -> None:
    """Write broker-neutral position snapshots, replacing the same day's row.

    One row per (broker, account, day, contract): the same contract held in two
    accounts of one file is two positions.
    """
    for p in positions:
        value = p.position_value
        _restate(conn, "position_snapshots", {
            "broker": DEFAULT_BROKER,
            **_columns(p),
            "position_value_base": None if value is None else value * p.fx_rate_to_base,
            "source_file": source_file,
            "ingested_at": clock.stamp(),
        }, key=("broker", "account_id", "report_date", "conid"))
        result.positions_written += 1


def _ingest_securities(conn, securities, result) -> None:
    """Write broker-neutral contract definitions, upserting on (broker, conid)."""
    for s in securities:
        _restate(conn, "securities", {
            "broker": DEFAULT_BROKER,
            **_columns(s),
            "updated_at": clock.stamp(),
        }, key=("broker", "conid"))
        result.securities_written += 1


def _ingest_equity_summaries(conn, navs, source_file: str, result) -> None:
    """Daily Net Asset Value rows.

    NAV is the one figure the trade ledger cannot reconstruct -- deriving cash
    needs a starting balance no Activity statement carries -- so this is reported
    data, not derived.

    IBKR's two shapes (`cash` versus `cashLong`/`cashShort`) are read in
    `statement._combined`, where the vocabulary belongs, and a row missing its
    total never reaches this writer.
    """
    for nav in navs:
        _restate(conn, "equity_summaries", {
            "broker": DEFAULT_BROKER,
            **_columns(nav),
            "source_file": source_file,
            "ingested_at": clock.stamp(),
        }, key=("broker", "account_id", "report_date"))
        result.equity_summaries_written += 1


#: The tables `optjournal ingest` reports the size of, in its order.
_TOTALS = ("trades", "cash_transactions", "position_snapshots", "securities")


class IngestedFile(TypedDict):
    """One statement folded in (`IngestResult`), as `optjournal ingest` reports it."""

    source_file: str
    already_ingested: bool
    duplicate_of: str | None
    trades_inserted: int
    new_trade_ids: list[str]
    trades_superseded: int
    confirms_dropped: int
    trades_skipped_existing: int
    cash_inserted: int
    cash_skipped_existing: int
    positions_written: int
    securities_written: int
    equity_summaries_written: int
    warnings: list[str]


class UnreadableFile(TypedDict):
    file: str
    reason: str


class IngestData(TypedDict):
    """What `optjournal ingest` reports (`ingest_data`)."""

    db: str
    files: list[IngestedFile]
    unreadable: list[UnreadableFile]
    totals: dict[str, int]


def _file_data(r: IngestResult) -> IngestedFile:
    return {"source_file": r.source_file, "already_ingested": r.already_ingested,
            "duplicate_of": r.duplicate_of, "trades_inserted": r.trades_inserted,
            "new_trade_ids": r.new_trade_ids, "trades_superseded": r.trades_superseded,
            "confirms_dropped": r.confirms_dropped,
            "trades_skipped_existing": r.trades_skipped_existing,
            "cash_inserted": r.cash_inserted, "cash_skipped_existing": r.cash_skipped_existing,
            "positions_written": r.positions_written,
            "securities_written": r.securities_written,
            "equity_summaries_written": r.equity_summaries_written, "warnings": r.warnings}


def ingest_data(conn: sqlite3.Connection, db: Path, results: Sequence[IngestResult],
                unreadable: Sequence[tuple[Path, StatementUnreadable]]) -> IngestData:
    """What `optjournal ingest` reports: each statement folded into the journal at
    `db`, each it could not read and why, and how many rows the tables it fills
    hold now, read on `conn`."""
    return {
        "db": str(db),
        "files": [_file_data(r) for r in results],
        "unreadable": [{"file": path.name, "reason": str(exc)} for path, exc in unreadable],
        "totals": {table: conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
                   for table in _TOTALS},
    }
