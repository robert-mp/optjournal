"""The jobs: what exists (`JOBS`), and the work each one does.

How a job runs and when one is due are `runner`'s, which reads this registry.
"""

from __future__ import annotations

import enum
import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, TypedDict

from optjournal import clock, ibkr, journal
from optjournal import settings as prefs
from optjournal.barplan import backfill_bars
from optjournal.config import Home, Refused
from optjournal.db import read, write
from optjournal.estimate import ingest_confirms, live_rates
from optjournal.events import Refreshed, refresh_calendar
from optjournal.feeds import Feeds
from optjournal.flex import fetch_confirms
from optjournal.marketdata import Bar, Quote
from optjournal.net import FetchError
from optjournal.outcome import Cause, RunStatus, plural, sentence, warned
from optjournal.stored import Provisional, journal_base_currency, provisional
from optjournal.sync import (
    Stopped,
    SyncResult,
    fold_unread,
    fold_warnings,
    folded_says,
    import_history,
    sync_journal,
)

log = logging.getLogger(__name__)

#: What a run's work may report. The runner writes the other two statuses:
#: `running` before the work starts, so a killed process leaves evidence rather
#: than an unclaimed slot, and `interrupted` once the kernel says it is gone.
_OUTCOMES = frozenset({RunStatus.OK, RunStatus.NOTHING, RunStatus.FAILED})


# ---------------------------------------------------------------------------
# The registry: what jobs exist, and when they should run.
#
# THE REGISTRY IS CODE: "exists" and "registered" are one fact, which
# `tests/test_jobs.py` can read, rather than a hand-typed side channel that no
# test sees.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Daily:
    """Once at HH:MM on these weekdays, in `zone`, and the most recent missed
    instant once, if it is inside `runner.CATCH_UP_S`. Never a backlog: two noon syncs in
    a row would spend two IBKR requests to fetch the same statement twice.

    Two integers rather than a cron expression: every daily schedule here is "once
    at HH:MM on these weekdays", and a parser would be code accepting expressions
    nothing writes.
    """

    hour: int
    minute: int
    #: ISO weekdays (Monday=1).
    weekdays: tuple[int, ...]
    zone: str


@dataclass(frozen=True)
class InSession:
    """Not a wall-clock fire: due inside the US session once the last attempt is
    `every_s` old, and once after it when the session's last attempt ended
    before the poll window's end (`runner._window_due`)."""

    every_s: int


@dataclass(frozen=True)
class Once:
    """Not a schedule: due until one run completes, once the journal holds a
    statement, with `runner.ONCE_RETRY_S` between attempts (`runner._once_due`)."""


class Role(enum.StrEnum):
    """What a job is for, which every caller asks the registry for (`job_for`)
    rather than spelling a job's name: the name is what `job_runs` stores, and a
    caller holding a copy of it reads nothing after a rename."""

    SYNC = "sync"
    CONFIRMS = "confirms"
    PRICES = "prices"
    CALENDAR = "calendar"
    HISTORY = "history"


#: What a journal collects first, in order: the statement, then the
#: prices for the positions it brought, then the week's calendar. The history
#: import follows by itself once the statement is in (`Once`).
FIRST_COLLECTION = (Role.SYNC, Role.PRICES, Role.CALENDAR)


class Runs:
    """The runs one stop ends: every run a server starts, its scheduler's and
    the page's, shares one (`Context.runs`), so stopping the server ends each
    at its next checkpoint and waits for them all.
    """

    def __init__(self) -> None:
        #: Set when the server stops: a run ends at its next checkpoint
        #: (`runner.STEP_S` names them), and a pass of the scheduler starts no
        #: further job (`scheduler.reconcile`).
        self.stop = threading.Event()
        self._in_flight = 0
        self._ended = threading.Condition()

    @contextmanager
    def running(self) -> Iterator[None]:
        """One run in flight until the block ends (`runner.run_job`), or none
        once the stop is set: the server's wait may already have ended, so the
        run would outlive it."""
        with self._ended:
            if self.stop.is_set():
                raise Refused("stopping", "the server is stopping, so this run did not start.")
            self._in_flight += 1
        try:
            yield
        finally:
            with self._ended:
                self._in_flight -= 1
                self._ended.notify_all()

    def stop_all(self, timeout_s: float) -> None:
        """Set the stop, and wait up to `timeout_s` for every run in flight to
        end."""
        with self._ended:
            self.stop.set()
            self._ended.wait_for(lambda: self._in_flight == 0, timeout_s)


@dataclass(frozen=True)
class Context:
    """Everything a job's work needs: the journal it runs for, and what the
    caller asked of it.

    A frozen object rather than a widening argument list, for the reason
    `state.ServeConfig` exists: the alternative is module-level state that two
    servers in one process silently share, which the test suite creates routinely.

    `query_id` is an EXPLICIT OVERRIDE only (`serve --query-id`), or None. The id a
    run actually uses is resolved per run by `settings.read`, so one saved in
    Settings while the server runs reaches the next scheduled sync and the next Run
    press: a launcher install onboards through Settings, so the server starts with
    no id. With nothing configured anywhere, `sync` stops on
    `NotConfigured`, recorded `failed` with its cause rather than raised past the
    ledger.
    """

    #: The journal a run claims its row in and the archive it holds its lock in,
    #: one value, so the two cannot come from two journals.
    home: Home
    query_id: str | None = None
    #: The Trade Confirmation query's override (`optjournal confirms ID`), which
    #: the `confirm` job resolves the same way.
    confirm_query_id: str | None = None
    #: The command line's period override and cooldown bypass, for the `sync`
    #: and `confirm` jobs.
    from_date: str | None = None
    to_date: str | None = None
    force: bool = False
    #: Who asked: a person at a terminal, who waits its turn behind another run
    #: of the job and another fetch, or the app (the schedule, the page), which is
    #: told busy at once and retries or polls. Both waits follow from it
    #: (`runner.run_job`, `flex.fetch`).
    interactive: bool = False
    #: The runs it is one of, whose stop it reads.
    runs: Runs = field(default_factory=Runs)
    #: A Flex token the caller has just read from the keychain (`optjournal
    #: setup`), which the `sync` job's fetch uses rather than read it again. Out
    #: of the repr, so a logged context never carries it.
    token: str | None = field(default=None, repr=False)
    #: The public feeds the prices, calendar and confirm jobs fetch through: the
    #: server's own when a server runs the job, so an offline one reaches none.
    feeds: Feeds = field(default_factory=Feeds)


@dataclass(frozen=True)
class Job:
    """One schedulable unit of work.

    Frozen because a registry entry that could be mutated at runtime is a
    schedule nothing can be held to.

    `run` takes a `Context` and returns an `Outcome`, opening what it reads from
    the context's Home. It calls FUNCTIONS, never the CLI: shelling out would
    flatten every cause into an exit code, and a cause the mapping missed would
    arrive as a generic failure that reaches nobody. A typed exception cannot be
    flattened that way.
    """

    name: str
    run: Callable[[Context], Outcome]
    schedule: Daily | InSession | Once
    role: Role
    #: What a reader calls it: the Settings jobs list and every empty state that
    #: waits for this job print it, with when it runs (`schedule_says`).
    label: str
    #: The jobs whose run this one waits for (`runner.in_order`): it runs after
    #: them in a pass, and not while one of them is in flight or still owes the
    #: day a run (`runner.held`).
    after: tuple[Role, ...] = ()
    #: Whether a run consumes one of IBKR's rate-limited Flex requests. Read by
    #: the runner when a run fails: a job that spends none gives its instant back
    #: and is retried after `runner.RETRY_AFTER_S`, while one that does keeps the claim,
    #: which is the reason `sync` may not be made due again by a mere failure,
    #: since a failed fetch may already have reached IBKR. The one
    #: exception is a `transient` failure (IBKR unreachable or busy), retried after
    #: `runner.RETRY_BROKER_AFTER_S` and at most `FAILURE_BACKOFF` times
    #: (`runner._gives_back`).
    spends_broker_request: bool = False


@dataclass(frozen=True)
class Outcome:
    """What one run did, in the ledger's own vocabulary.

    `status` is one of `_OUTCOMES`, checked here so a job cannot invent one: a
    typo would write rows nothing reads. The distinction that matters is `ok`
    versus `nothing`: an empty run is not a success and not a failure, and
    collapsing the two would let a job report health while collecting nothing.
    """

    status: RunStatus
    detail: str = ""
    #: Why the run stopped short, when it met a stop rather than a bug.
    cause: Cause | None = None
    #: What the work returned, for the caller that asked for the run to print:
    #: the job's own value, never a stop. Never stored.
    value: Any = None
    #: The exception that stopped the run, for a caller to word: what it means
    #: is `cause`. Never stored.
    stop: Exception | None = None

    def __post_init__(self) -> None:
        if self.status not in _OUTCOMES:
            raise ValueError(f"unknown status {self.status!r}; expected one of "
                             f"{sorted(_OUTCOMES)}")


class UnknownJob(KeyError):
    """No job by that name. Its own type so the endpoint can answer 400."""


class NotConfigured(RuntimeError):
    """A job that fetches the Activity Statement ran with no Flex query id.

    Resolved per run (see `Context`), so the id may have been cleared since the
    caller checked for one.
    """

    cause = Cause.NOT_CONFIGURED


def cause_of(exc: BaseException) -> Cause | None:
    """The stop `exc` is, or None for anything else, which is a bug.

    Its own `cause`, which every stop this package raises names as a class
    attribute, so a subclass that is a different stop says so where it is
    declared.
    """
    own = getattr(exc, "cause", None)
    return own if isinstance(own, Cause) else None


# ---------------------------------------------------------------------------
# The work each job does.
#
# Thin on purpose: the policy lives in `sync`, `flex`, `barplan` and `events`, and these
# turn a result into an `Outcome`; what they raise, the runner classifies
# (`cause_of`). A branch here that did real work would be a second
# implementation of something already tested.
# ---------------------------------------------------------------------------


def _bars(ctx: Context) -> Outcome:
    """Fetch the manifest's windows.

    Per-window failures are collected by `backfill_bars` rather than raised (one
    unreachable contract must not abandon the book), so the status is derived from
    the outcome rather than from an exception. A stop is raised: each window is
    the run's checkpoint, so a stopping server ends the run before its next
    request, the windows it stored standing.
    """
    def fetch(symbol: str, **window: Any) -> list[Bar]:
        if ctx.runs.stop.is_set():
            raise Stopped("the server is stopping")
        return ctx.feeds.bars(symbol, **window)

    outcome = backfill_bars(ctx.home.journal, fetch=fetch, now=clock.now())
    if outcome.failures and not outcome.written:
        return Outcome(Cause.FEED.status, "; ".join(outcome.failures), cause=Cause.FEED,
                       value=outcome)
    got = f"{plural(outcome.written, 'bar')}, {outcome.skipped} empty"
    if outcome.failures:
        # A PARTIAL RUN IS NOT A FAILED RUN: one window the price source cannot
        # serve must not back off the job that collects the rest of the book.
        #
        # Still not silently green: the failures are named in the detail the page
        # shows and the backoff warning reads, and the run carries the cause.
        return Outcome(
            RunStatus.OK,
            f"{got}; {plural(len(outcome.failures), 'window')} failed: "
            + "; ".join(outcome.failures),
            cause=Cause.FEED, value=outcome,
        )
    return Outcome(RunStatus.OK if outcome.written else RunStatus.NOTHING, got, value=outcome)


def _market(ctx: Context) -> Outcome:
    """Refresh the economic calendar, and the days ahead of it.

    Judged on ForexFactory's week alone: it is the history, and the days ahead are
    rewritten on every run, so counting them would call almost every run `ok`, a
    rate-limited one included. Its failure is the run's cause, recorded as that
    cause says; the days ahead not refreshed are only its warning. The detail is
    what the page says of the run (`_refreshed`), and how the days ahead were
    placed goes to the log.
    """
    done = refresh_calendar(ctx.home.journal, now=clock.now(), feeds=ctx.feeds)
    log.info("calendar refresh: %s", done.detail)
    stopped = None if done.error is None else cause_of(done.error)
    status = (stopped.status if stopped is not None
              else RunStatus.OK if done.stored else RunStatus.NOTHING)
    return Outcome(status, _refreshed(done, stopped), value=done, stop=done.error,
                   cause=stopped or (Cause.WARNINGS if done.ahead_error else None))


def _refreshed(done: Refreshed, stopped: Cause | None) -> str:
    """What the page says of a calendar refresh that ForexFactory's failure
    `stopped`, or none. Its days ahead are refreshed whatever the feed answered,
    so every answer reports them."""
    ahead = (f" The days ahead were not refreshed, so the earlier listing stands: "
             f"{sentence(done.ahead_error)}" if done.ahead_error
             else f" {plural(done.ahead_stored, 'event')} listed ahead.")
    if stopped is Cause.RATE_LIMITED:
        return (f"Calendar: {done.said}. Nothing is lost, the same week is served "
                f"later.{ahead}")
    if stopped is not None:
        return f"Calendar refresh failed: {sentence(done.said or '')}{ahead}"
    return f"Calendar refreshed: {plural(done.stored, 'event')} stored.{ahead}"


def _query_id(ctx: Context) -> str:
    """The statement query's id, resolved per run (see `Context`).

    None configured is a supported state, not a crash: `NotConfigured` records
    the run `failed` with its cause, which is what a reader can act on.
    """
    query_id = prefs.read(ctx.home, query_id=ctx.query_id).query_id.value
    if not query_id:
        raise NotConfigured("no Flex query id configured")
    return query_id


def _sync(ctx: Context) -> Outcome:
    """Fetch the newest statement and fold it in.

    THE COOLDOWN IS NOT REIMPLEMENTED HERE. `flex.fetch` owns it, holds the fetch
    OS file lock, and stamps `.fetch-state.json`; a second copy of that sequence would be
    a second thing to keep in step with the lockout budget.
    """
    result = sync_journal(
        db_path=ctx.home.journal, archive_dir=ctx.home.archive,
        query_id=_query_id(ctx),
        from_date=ctx.from_date, to_date=ctx.to_date,
        force=ctx.force, interactive=ctx.interactive, token=ctx.token,
    )
    return Outcome(RunStatus.OK if result["changed"] or result["settled"] or result["archived"]
                   else RunStatus.NOTHING,
                   _synced(result),
                   cause=Cause.WARNINGS if _warnings(result) or fold_unread(result["folded"])
                   else None,
                   value=result)


def _warnings(got: SyncResult) -> list[str]:
    """Every warning a sync met: each archived statement's it folded in, then the
    fetched statement's and its snapshot's."""
    return [*fold_warnings(got["folded"]), *got["warnings"]]


def _synced(got: SyncResult) -> str:
    """What the page says of a sync that ran: what its fold did, what its fetch
    did (`summary`), then any warnings."""
    return warned(" ".join([*folded_says(got["folded"]), got["summary"]]), _warnings(got))


def _history(ctx: Context) -> Outcome:
    """Import the years before the journal's oldest statement. Once by itself
    after the first sync (`Once`), or by hand from Settings.

    A chunk's stop is the run's, read by its cause like every job's: one that
    clears by itself (IBKR's "try again shortly", a lockout) is a failed run, so
    the years still owed are asked again `runner.ONCE_RETRY_S` later rather than never,
    and a held fetch lock asked nothing. But `ok` when IBKR refused a chunk after
    earlier years landed: those years are real, an older one would be refused the
    same way, and the refusal is named in the detail. One that met no stop
    carries what its chunks and its snapshot warned of, as a sync's run does.
    """
    result = import_history(db_path=ctx.home.journal, archive_dir=ctx.home.archive,
                            query_id=_query_id(ctx), pause=ctx.runs.stop.wait)
    fetched, stop = result.fetched, result.stop
    if stop is None:
        return Outcome(RunStatus.OK if fetched else RunStatus.NOTHING, result.summary,
                       cause=Cause.WARNINGS if result.warnings else None)
    cause = cause_of(stop)
    if cause is None:
        raise stop                                  # a bug: the runner records it
    status = RunStatus.OK if fetched and cause is Cause.REFUSED else cause.status
    return Outcome(status, result.summary, cause=cause, stop=stop)


class ConfirmsResult(TypedDict):
    """What a confirm run brought (`_confirm`), as `optjournal confirms --json`
    publishes it."""

    query_id: str
    archive: str
    raw_bytes: int
    new_trades: int
    already_known: int
    warnings: list[str]
    #: What the journal holds that is not settled, these fills among it.
    provisional: Provisional


def _confirm(ctx: Context) -> Outcome:
    """Fetch same-session fills from the Trade Confirmation query and ingest them.

    NOT CONFIGURED IS `nothing`, NOT `failed`. A journal with no confirm query is
    the normal case -- only the Activity Statement is required for this app to
    work -- so an absent id must not accumulate failures and back a job off, and
    must not colour the page's collection status red for a feature nobody enabled.

    The id is read from the journal's settings HERE, behind the context's
    override (`optjournal confirms ID`), so saving it in the page takes effect on
    the next tick instead of on the next restart -- the same reason `_sync`
    resolves the statement's id per run.

    The base currency comes from the journal, because a confirm payload has no
    AccountInformation section to state it. With no statement ingested yet there is
    nothing to convert against, and that is reported rather than guessed at.
    """
    query_id = prefs.read(ctx.home, confirm_query_id=ctx.confirm_query_id).confirm_query_id.value
    if not query_id:
        return Outcome(RunStatus.NOTHING, "no Trade Confirmation query configured")

    with read(ctx.home.journal) as conn:
        base = journal_base_currency(conn)
    if not base:
        # `nothing`, not `failed`, for the same reason an absent query id is: the
        # precondition is unmet rather than broken, and the daily sync resolves it
        # on its own. Counting it would back this job off five ticks into a fresh
        # clone's first market session -- exactly when it should be waiting.
        return Outcome(
            RunStatus.NOTHING,
            "no ingested statement to read the base currency from; a sync has to "
            "land first",
        )
    result = fetch_confirms(
        query_id, archive_dir=ctx.home.archive, from_date=ctx.from_date,
        to_date=ctx.to_date, force=ctx.force, interactive=ctx.interactive,
    )

    def quote(currency: str, into: str) -> Quote:
        # Each rate is a request, so the run's checkpoint: once the server is
        # stopping, the fill is stored unconverted, as when the feed fails.
        if ctx.runs.stop.is_set():
            raise FetchError("the server is stopping")
        return ctx.feeds.fx(currency, into)

    rates = live_rates(result.raw_path, base, quote)
    with write(ctx.home.journal) as unit:
        ingested = ingest_confirms(unit, result.raw_path, base=base, rates=rates)
        if (ctx.from_date is None and ctx.to_date is None and ingested.new_trade_ids
                and prefs.read(ctx.home).journal_prompts):
            journal.queue_prompts(unit, ingested.new_trade_ids)
        pending = provisional(unit, today=clock.today())
    detail = warned(f"{ingested.trades_inserted} new, "
                    f"{ingested.trades_skipped_existing} already known", ingested.warnings)
    value: ConfirmsResult = {
        "query_id": query_id, "archive": result.raw_path.name,
        "raw_bytes": result.raw_bytes, "new_trades": ingested.trades_inserted,
        "already_known": ingested.trades_skipped_existing,
        "warnings": ingested.warnings, "provisional": pending,
    }
    return Outcome(RunStatus.OK if ingested.trades_inserted else RunStatus.NOTHING, detail,
                   cause=Cause.WARNINGS if ingested.warnings else None, value=value)


#: The zone every daily job's time is in, on every install: the owner's, which
#: each time below is reasoned in (a US Friday settling into a statement on a
#: Saturday morning, noon at the laptop). A reader elsewhere runs them at the
#: same instants, in their own clock's terms.
ZONE = "Europe/Dublin"

#: The sync's ISO weekdays, Tuesday to Saturday, which the daily prices share: a
#: US Friday session settles into a statement on Saturday morning European time.
SYNC_DAYS = (2, 3, 4, 5, 6)

#: Every job. The order a pass runs them in is the runner's (`runner.in_order`),
#: from what each one runs after, not this tuple's.
JOBS: tuple[Job, ...] = (
    Job(
        name="sync",
        run=_sync,
        role=Role.SYNC,
        label="statement sync",
        # A missed noon is worth running whenever the app is next open.
        schedule=Daily(12, 0, SYNC_DAYS, ZONE),
        spends_broker_request=True,
    ),
    Job(
        name="confirm",
        run=_confirm,
        role=Role.CONFIRMS,
        label="trade confirmations",
        # Due inside the session once the last attempt is a cadence old, so a
        # laptop that slept through two hours collects on its first tick awake
        # rather than waiting for a slot, and once after it when the session's
        # last attempt came too early to hold its last fills.
        #
        # US market hours, because that is when a fill can happen on this account.
        # After that last poll the payload cannot change, and polling it would spend
        # requests to re-read the morning.
        schedule=InSession(every_s=ibkr.CONFIRM.cadence_s),
        spends_broker_request=True,
    ),
    Job(
        name="bars_daily",
        run=_bars,
        role=Role.PRICES,
        label="daily prices",
        # After the sync, on the sync's days: a position opened yesterday is only
        # in the database once that sync has ingested it, and the manifest is
        # derived from positions. Re-fetchable by definition.
        schedule=Daily(12, 30, SYNC_DAYS, ZONE),
        after=(Role.SYNC,),
    ),
    Job(
        name="market",
        run=_market,
        role=Role.CALENDAR,
        label="economic calendar",
        # 11:00, an hour before the sync: the calendar feed is independent of
        # IBKR, so there is no reason for the two to contend, and the week's
        # releases are on screen before the fills are.
        schedule=Daily(11, 0, (1, 2, 3, 4, 5), ZONE),
    ),
    Job(
        name="history",
        run=_history,
        role=Role.HISTORY,
        label="history import",
        # ONCE, by itself, after the first sync: every new journal wants the
        # years before its first statement, and asking the reader to press a
        # button for that was friction with no decision in it. One request per
        # chunk of `flex.history_chunks`, `flex.PAUSE_S` apart, stopping at IBKR's
        # first refusal (see `sync.import_history`); a journal already imported
        # plans nothing and asks nothing.
        schedule=Once(),
        spends_broker_request=True,
    ),
)


_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def schedule_says(job: Job) -> str:
    """When `job` runs, as a reader is told it beside its label: read from its
    schedule, so a job rescheduled says so everywhere."""
    match job.schedule:
        case Daily(hour=hour, minute=minute, weekdays=weekdays, zone=zone):
            ordered = sorted(weekdays)
            days = [_DAYS[day - 1] for day in ordered]
            if len(days) > 2 and ordered == list(range(ordered[0], ordered[-1] + 1)):
                run = f"{days[0]} to {days[-1]}"
            else:
                run = " and ".join(filter(None, (", ".join(days[:-1]), days[-1])))
            labels = {other.role: other.label for other in JOBS}
            return ", ".join([f"{run} at {hour:02d}:{minute:02d} {zone.split('/')[-1]} time",
                              *(f"after the {labels[role]}" for role in job.after)])
        case InSession(every_s=every_s):
            return f"every {every_s // 60} minutes in the US session, and once after it"
        case Once():
            return "once, after the first statement lands"


def job_by_name(name: str) -> Job:
    """The registry entry, or `UnknownJob`.

    A linear scan rather than a dict built beside the tuple: two containers
    holding the same registry is one more thing that can disagree, and a handful
    of comparisons is not a cost.
    """
    for job in JOBS:
        if job.name == name:
            return job
    raise UnknownJob(name)


def job_for(role: Role) -> Job:
    """The registered job with `role`, read from `JOBS` where it is used, so a
    replaced registry is the one asked."""
    for job in JOBS:
        if job.role is role:
            return job
    raise UnknownJob(role)
