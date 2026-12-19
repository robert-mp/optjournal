"""One sync path: fetch the newest statement, fold it in, snapshot.

ITS OWN MODULE BECAUSE OF THE IMPORT GRAPH: it is no web concern, and it needs
`flex`, `ingest` and `db`, all of which sit below `jobs`, so `jobs` imports it
downhill.

ONE IMPLEMENTATION, run by the `sync` job, which the page's Sync, the commands
and the scheduler all start.

IT RAISES rather than returning an error dict. Each caller needs a different
shape for a stop (an HTTP body, a CLI exit code, a ledger status), and each
reads it by the exception's cause (`jobs.cause_of`) rather than from a string.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import TypedDict

from optjournal import clock, journal
from optjournal import settings as prefs
from optjournal.archive import statement_files
from optjournal.config import Home, Refused
from optjournal.db import accounts, backup, open_journal, write
from optjournal.flex import (
    GAP_DAYS,
    PAUSE_S,
    FetchCooldown,
    FetchResult,
    fetch,
    first_sync_window,
    gap_window,
    history_chunks,
    history_floor,
)
from optjournal.ingest import IngestData, IngestResult, ingest_data, ingest_file, ingest_files
from optjournal.outcome import Cause, plural, sentence, warned
from optjournal.stored import coverage, fills
from optjournal.synthetic import DEMO_REFUSAL, is_demo

log = logging.getLogger(__name__)


class Stopped(RuntimeError):
    """The server stopped at a run's checkpoint, a history import's pause between
    two chunks or a prices run's next window: what it fetched stands, and the rest
    is asked for on the next start."""

    cause = Cause.STOPPED


#: Why the history import is not offered, and asks IBKR nothing, while the
#: journal holds no Activity Statement: the scheduler's import waits on the same.
HISTORY_WAITS = ("The history import comes after the first sync. It reaches back from the "
                 "journal's oldest statement, and the journal holds none yet.")


class NoStatement(RuntimeError):
    """The history import met a journal holding no Activity Statement to reach
    back from (`HISTORY_WAITS`). It asked IBKR nothing, so the run is no attempt
    and the import after the first sync is still owed."""

    cause = Cause.DECLINED


class NewFill(TypedDict):
    """A fill a sync brought, as it reports one (`_reported`)."""

    trade_date: str
    symbol: str
    buy_sell: str | None
    open_close: str | None
    quantity: int | float
    trade_price: float | None
    commission: float | None
    currency: str


class SyncResult(TypedDict):
    """What a sync did (`sync_journal`), as `optjournal sync --json` publishes it."""

    started_at: str
    query_id: str
    #: The statement it fetched, None when it fetched none: the cooldown met a
    #: fold that read statements or named one it could not, which is then the
    #: run's whole work.
    archive: str | None
    raw_path: str | None
    raw_bytes: int
    reused_archive: bool
    already_ingested: bool
    duplicate_of: str | None
    #: The archive this sync folded in before the fetch, as `optjournal ingest`
    #: reports one, when the journal held no statement of its own and the archive
    #: held a file named as one, else None.
    folded: IngestData | None
    #: How many statements the fold read, of those it met.
    archived: int
    #: A COUNT. `new_trade_rows` is the list, under a name that says so.
    new_trades: int
    new_trade_rows: list[NewFill]
    new_cash: int
    #: Same-session fills the statement settled: confirm rows it restated, and
    #: those it dropped for recording their days without them.
    settled: int
    positions_written: int
    #: The fetched statement's warnings, and its snapshot's; the fold's are its
    #: files' own (`folded`).
    warnings: list[str]
    changed: bool
    snapshot: str | None
    #: What the fetch did, which `optjournal sync` prints under the fold's own
    #: lines: the period it chose, what it brought and settled, or why it did not
    #: fetch. The page and the ledger say the fold's clause (`folded_says`) first.
    summary: str


def sync_journal(
    *,
    db_path: Path,
    archive_dir: Path,
    query_id: str,
    from_date: str | None,
    to_date: str | None,
    force: bool,
    interactive: bool,
    token: str | None,
) -> SyncResult:
    """Fetch the newest statement, fold it in, snapshot. THE one sync path: see
    the module docstring for why it is one, and why it raises.

    The statement is folded in as one unit of work (`db.write`), opened once it
    has arrived, so the fetch waits with no write lock held.

    It ends with one snapshot when it brought a new fill or cash row
    (`IngestResult.new_activity`): the write unit takes it
    (`unit.snapshot_due`), a statement fetched or not, or, when a stop came after
    the fold, `backup` takes it for the fold's rows.

    Statements the archive held that the journal had not read are folded in
    first (`_fold_archive`), and what the fold did is reported whatever comes
    after it: the cooldown after a fold that read statements or named one it
    could not returns the fold as the run's result, and any other stop, in the
    fetch or in the fetched statement's unit, says the fold's clause first and
    what the fold's statements and its snapshot warned of last. A bug is raised
    as it was.
    """
    started = clock.stamp()
    day = clock.today()
    latest = from_date is None and to_date is None
    # Folded in first, which asks IBKR nothing, so the request below and the
    # history import after it ask only for what the archive does not hold. The
    # fold's rows are this run's writes, so they call for its snapshot.
    folded, fold_changed = _fold_archive(db_path, archive_dir)
    try:
        with open_journal(db_path) as conn:
            # No statement, rather than no trades: a quiet year has statements and no
            # trades, and keying on trades would re-request the year on every sync.
            first_sync = from_date is None and to_date is None and coverage(conn).last is None
            #: The period this sync chose to ask for, rather than the query's own.
            asked: tuple[str, str] | None = None
            if first_sync:
                # Still ONE request under the same lock and cooldown, so the lockout
                # guard is untouched; it only asks that request for a longer period.
                asked = first_sync_window(day)
                log.info("new journal: requesting %s to %s", *asked)
            elif from_date is None and to_date is None:
                # The same single request, asked for the days since the newest
                # statement when they are more than the query's 30 (`gap_window`).
                asked = gap_window(coverage(conn).last, day)
                if asked is not None:
                    log.info("newest statement is over %s days old: requesting %s to %s",
                             GAP_DAYS, *asked)
            if asked is not None:
                from_date, to_date = asked
        try:
            result: FetchResult | None = fetch(
                query_id, archive_dir=archive_dir,
                from_date=from_date, to_date=to_date, force=force, interactive=interactive,
                token=token,
            )
        except FetchCooldown as exc:
            # A fold that read statements and then met the cooldown is the run's
            # whole work: the statement the cooldown guards is likely the one it read.
            # So is one that named a file it could not read, which fails the run as
            # it fails `optjournal ingest`.
            if not (_read(folded) or fold_unread(folded)):
                raise
            result, not_fetched = None, exc
        unit = write(db_path)
        ingested, new_trade_rows = IngestResult(source_file=""), []
        # A cooldown after a fold that changed nothing has nothing to write or to
        # snapshot, so it waits on no other writer.
        if result is not None or fold_changed:
            with unit as conn:
                if result is not None:
                    ingested = ingest_file(conn, result.raw_path)
                    new_trade_rows = _reported(conn, ingested.new_trade_ids)
                    if (latest and not first_sync and folded is None and ingested.new_trade_ids
                            and prefs.read(Home(db_path, archive_dir)).journal_prompts):
                        journal.queue_prompts(conn, ingested.new_trade_ids)
                # Only when something changed: a snapshot per no-op sync would fill
                # the retention with identical copies and evict the one taken before
                # the change that mattered.
                unit.snapshot_due = fold_changed or ingested.new_activity
        snapshot, warnings = unit.snapshot, [*unit.warnings, *ingested.warnings]
    except Exception as exc:
        missed = backup(db_path)[1] if fold_changed else None
        if fold_unread(folded):
            setattr(exc, _LEFT_UNREAD, True)
        if (said := folded_says(folded)) and isinstance(getattr(exc, "cause", None), Cause):
            # The run keeps a stop's message (`runner.outcome_of`), so it says
            # what the fold did before the stop, and what it warned of after, as
            # a sync that lands does: the next sync folds nothing to say it again.
            exc.args = (warned(" ".join([*said, str(exc)]),
                               [*fold_warnings(folded), *([missed] if missed else [])]),)
        raise
    summary = (f"Not fetched: {sentence(str(not_fetched))}" if result is None else
               _synced_says(asked, first_sync, ingested, len(new_trade_rows), result.is_duplicate))
    return {
        "started_at": started,
        "query_id": query_id,
        "archive": None if result is None else result.raw_path.name,
        "raw_path": None if result is None else str(result.raw_path),
        "raw_bytes": 0 if result is None else result.raw_bytes,
        "reused_archive": result is not None and result.is_duplicate,
        "already_ingested": ingested.already_ingested,
        "duplicate_of": ingested.duplicate_of,
        "folded": folded,
        "archived": _read(folded),
        "new_trades": len(new_trade_rows),
        "new_trade_rows": new_trade_rows,
        "new_cash": ingested.cash_inserted,
        "settled": ingested.trades_superseded + ingested.confirms_dropped,
        "positions_written": ingested.positions_written,
        "warnings": warnings,
        "changed": fold_changed or ingested.new_activity,
        "snapshot": None if snapshot is None else snapshot.name,
        "summary": summary,
    }


def _synced_says(asked: tuple[str, str] | None, first_sync: bool, ingested: IngestResult,
                 new_trades: int, reused: bool) -> str:
    """What a run's sentence says of the statement it fetched and read: the period
    it chose to ask for, when it chose one (`asked`), what the statement brought,
    and the same-session fills it settled."""
    head = "Synced" if asked is None else (
        f"{'First sync' if first_sync else 'Caught up a gap'}, fetched "
        + " to ".join(date.fromisoformat(end).isoformat() for end in asked))
    said = (
        f"{head}: {plural(new_trades, 'new trade')}, "
        f"{plural(ingested.cash_inserted, 'new cash row')}."
        if ingested.new_activity else f"{head}. Nothing new" + (
            " — payload identical to the last statement, so no duplicate was archived."
            if reused else "."))
    settled = ingested.trades_superseded + ingested.confirms_dropped
    return f"{said} {plural(settled, 'same-session fill')} settled." if settled else said


def _fold_archive(db_path: Path, archive_dir: Path) -> tuple[IngestData | None, bool]:
    """Ingest every file the archive at `archive_dir` names as a statement when
    the journal at `db_path` holds none of its own, as `optjournal ingest` does,
    which asks IBKR nothing: what it did, else None, and whether it brought new
    activity (`IngestResult.new_activity`).

    By the name, read or not: a file that does not read may be the reader's only
    copy, so the fold names it, as `optjournal ingest` of the archive does.

    When they are the demo's, the journal is now the demo journal, and it is
    refused (`Refused`, kind `demo`) as the runner refuses the demo journal's
    runs, whose check ran before the fold and could not see this.
    """
    files = statement_files(archive_dir)
    with open_journal(db_path) as conn:
        if not files or coverage(conn).last is not None:
            return None, False
    results, unreadable = ingest_files(db_path, files, reingest=False)
    # INFO: the log file keeps it, and a terminal reads the file's name in the
    # run's own lines (`folded_says`, the ingest's report), not twice.
    for _path, exc in unreadable:
        log.info("%s", _unreadable(str(exc)))
    with open_journal(db_path) as conn:
        if is_demo(accounts(conn)):
            raise Refused("demo", DEMO_REFUSAL)
        return (ingest_data(conn, db_path, results, unreadable),
                any(r.new_activity for r in results))


def fold_unread(folded: IngestData | None) -> bool:
    """Whether a fold met a file it could not read, which fails `optjournal
    ingest` of the same archive."""
    return folded is not None and bool(folded["unreadable"])


#: What a stop after the fold carries when the fold named a file it could not
#: read (`left_unread`).
_LEFT_UNREAD = "fold_left_unread"


def left_unread(stop: BaseException) -> bool:
    """Whether the fold before `stop` named a file it could not read
    (`fold_unread`), which fails `optjournal sync` whatever stopped it after, as
    it fails `optjournal ingest` of the archive: no retry reads that file, and once
    the fold has read a statement the next sync folds nothing and never names the
    file again."""
    return getattr(stop, _LEFT_UNREAD, False) is True


def fold_warnings(folded: IngestData | None) -> list[str]:
    """What each statement a fold read warned of."""
    return [] if folded is None else [w for f in folded["files"] for w in f["warnings"]]


def _read(folded: IngestData | None) -> int:
    """How many statements a fold read: a twin of one it read, or one the journal
    already held, holds nothing new."""
    return 0 if folded is None else sum(not f["already_ingested"] for f in folded["files"])


def folded_says(folded: IngestData | None) -> list[str]:
    """What a run's sentence says first of the archive it folded in: how many
    statements it read, then each it could not, and why."""
    if folded is None:
        return []
    read = _read(folded)
    return [*([f"Ingested {plural(read, 'archived statement')} first."] if read else []),
            *(sentence(_unreadable(u["reason"])) for u in folded["unreadable"])]


def _unreadable(reason: str) -> str:
    """What a run says of an archived file its fold could not read: why, which
    names the file (`statement.read_reply`)."""
    return f"Not ingested: {reason}"


def history_plan(conn: sqlite3.Connection) -> list[tuple[str, str]] | None:
    """`history_chunks` for this journal: what an import would ask for now, or
    None while it holds no Activity Statement to reach back from
    (`HISTORY_WAITS`)."""
    covered = coverage(conn)
    if covered.first is None:
        return None
    return history_chunks(covered.first, covered.opened, clock.today())


@dataclass(frozen=True, slots=True)
class HistoryResult:
    """What a history import did (`import_history`)."""

    #: Whether any chunk landed.
    fetched: bool
    #: What stopped it short, the chunk's own exception, or None.
    stop: Exception | None
    #: What its reader should see though it did its work, as a sync's
    #: (`SyncResult.warnings`): each chunk's, and a snapshot it could not take.
    warnings: list[str]
    summary: str


def import_history(
    *,
    db_path: Path,
    archive_dir: Path,
    query_id: str,
    pause: Callable[[float], bool],
) -> HistoryResult:
    """Fetch and ingest everything IBKR still holds that the journal does not.

    One chunk per `history_plan` entry, newest first, so the most useful year
    lands first and a run that stops early has still done the best part.

    `force=True` on every fetch, and only here. The cooldown exists because a
    second Activity Statement inside fifteen minutes cannot hold anything new;
    a chunk for a different period can, and the reader confirmed the request
    count before starting. The lock is still taken per fetch.

    STOPS AT THE FIRST CHUNK THAT FAILS rather than skipping it. Older chunks
    would meet the same refusal (retention, an account younger than its statement
    claims) and each would spend a request to learn it. Whatever stopped it is
    returned as `stop`, the chunk's own exception, for the job to read by its
    cause as every job's stop is read: the years already fetched are ingested
    whatever it was.

    With no statement in the journal it asks nothing, and its stop
    (`NoStatement`) is no attempt.
    """
    with open_journal(db_path) as conn:
        plan = history_plan(conn)
    if plan is None:
        return HistoryResult(fetched=False, stop=NoStatement(HISTORY_WAITS), warnings=[],
                             summary=HISTORY_WAITS)
    fetched: list[str] = []
    warnings: list[str] = []
    changed = False
    new_trades = new_cash = 0
    stop: Exception | None = None
    stopped: str | None = None
    for i, (fd, td) in enumerate(plan):
        # The run's checkpoint: `pause` is the run's stop flag's wait, True once
        # the server is stopping (`jobs.Runs.stop`).
        if i and pause(PAUSE_S):
            stop, stopped = Stopped("the server is stopping"), f"{fd} to {td}"
            log.info("history import stopped before %s: the server is stopping",
                     stopped)
            break
        log.info("history import: requesting %s to %s", fd, td)
        try:
            result = fetch(query_id, archive_dir=archive_dir,
                           from_date=fd, to_date=td, force=True)
        except Exception as exc:  # the chunk's stop: the job reads what it is
            stop, stopped = exc, f"{fd} to {td}"
            log.warning("history import stopped at %s: %s", stopped, exc)
            break
        with write(db_path) as conn:
            ingested = ingest_file(conn, result.raw_path)
        fetched.append(f"{fd}-{td}")
        new_trades += ingested.trades_inserted
        new_cash += ingested.cash_inserted
        warnings += ingested.warnings
        changed = changed or ingested.new_activity

    # One snapshot for the import, after its last statement, as a sync takes one.
    if changed and (missed := backup(db_path)[1]):
        warnings.append(missed)

    if not plan:
        summary = "History already complete back to what IBKR keeps"
    else:
        summary = (f"{len(fetched)} of {plural(len(plan), 'year')} fetched: "
                   f"{plural(new_trades, 'new trade')}, {plural(new_cash, 'new cash row')}")
        if stop is not None:
            summary += f"; stopped at {stopped}: {stop}"
        summary = warned(summary, warnings)
    return HistoryResult(fetched=bool(fetched), stop=stop, warnings=warnings, summary=summary)


def _reported(conn: sqlite3.Connection, trade_ids: list[str]) -> list[NewFill]:
    """The fills `trade_ids` names, as a sync reports a new one, in the order they
    happened."""
    return [{
        "trade_date": fill.trade_date,
        "symbol": fill.symbol,
        "buy_sell": fill.buy_sell,
        "open_close": fill.open_close,
        "quantity": fill.quantity,
        "trade_price": fill.trade_price,
        "commission": None if fill.commission is None else fill.commission.native,
        "currency": fill.currency,
    } for fill in fills(conn, ids=trade_ids, by="happened")]


#: One request a history import would make, by the day it reaches back to.
#: Spelled in the functional form because `from` is a keyword.
HistoryChunk = TypedDict("HistoryChunk", {"from": str})


class HistoryPlan(TypedDict):
    """The history import's block (`history_plan_data`)."""

    chunks: list[HistoryChunk]
    pause_s: float
    floor: str
    runs: str
    #: Why no import is offered, while the journal holds no Activity Statement to
    #: reach back from (`HISTORY_WAITS`), else None.
    waits: str | None


def history_plan_data(conn: sqlite3.Connection, *, when: str,
                      declined: str | None) -> HistoryPlan:
    """The history import's block: the requests an import would make now, newest
    first (`history_plan`), as ISO days, the pause between two (`PAUSE_S`) and
    the day it reaches back to (`flex.history_floor`), so the page can say what
    it costs before anyone presses it, and when it runs, which `when` says
    (`runner.once_says`), and never in a journal that declines it, which
    `declined` says instead. No chunks while the journal holds no Activity
    Statement, which `waits` says."""
    plan = history_plan(conn)
    return {
        "chunks": [{"from": date.fromisoformat(fd).isoformat()} for fd, _td in plan or []],
        "pause_s": PAUSE_S,
        "floor": history_floor(coverage(conn).opened, clock.today()).isoformat(),
        "runs": declined or f"{when} It runs on the server, so closing this page does not"
                            " stop it; Collection details below show how it ended.",
        "waits": HISTORY_WAITS if plan is None else None,
    }
