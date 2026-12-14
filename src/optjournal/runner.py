"""The runner: how one job runs (`run_job`), and when one is due (`due_jobs`).

Every run of a job goes through `run_job` -- the scheduler inside `serve`
(`scheduler.reconcile`), the page's buttons and the CLI's commands -- so one lock
per job and one ledger (`ledger`, which claims, finishes and folds `job_runs`)
see every run. `optjournal fetch` is the one exception: it spends a request on
`flex`'s budget (its lock and cooldown) and records no run, because it archives a
reply without ingesting it and so is not a job.
The ledger records what the WORK did rather than whether a scheduler fired.

What jobs exist, and the work each does, is `jobs`' registry; this module reads
it as `jobs.JOBS` where it is used, so a replaced registry is the one it runs.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Collection, Iterable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from optjournal import clock, flex, ibkr, jobs, ledger
from optjournal import settings as prefs
from optjournal.archive import Holding, holding
from optjournal.config import Refused
from optjournal.db import BUSY_TIMEOUT_MS, accounts, read
from optjournal.jobs import Context, Daily, InSession, Job, Once, Outcome, Role, cause_of
from optjournal.ledger import NEVER_RAN, Fault, History, is_backed_off
from optjournal.locks import LockTimeout, locked
from optjournal.outcome import Cause, RunStatus
from optjournal.synthetic import DEMO_REFUSAL, is_demo

log = logging.getLogger(__name__)

#: How late a daily job's missed instant is still caught up, once. A week, so a
#: laptop opened on Sunday, or after a few days shut, collects on its first tick
#: rather than waiting for the next weekday slot it happens to be open for. Still
#: never a backlog (`Daily`): one statement covers the last 30 days, so one sync
#: on waking covers every day missed.
CATCH_UP_S = 7 * 24 * 3600

#: What a step does between its waits, the ingest and the snapshot among it.
STEP_MARGIN_S = 60

#: The longest step a run takes between two checkpoints, a Flex fetch's, with
#: every wait in it run to its bound: the app's wait for the fetch lock, the
#: fetch, and the journal's write lock for its claim, its unit and its finish. A
#: run reads the stop before every other request it makes (a live rate, a window
#: of bars) and between a history import's chunks. How long a person's run waits
#: for its job's lock (`run_job`), and a stopping server for its runs
#: (`scheduler.STOP_WAIT_S`).
STEP_S = int(flex.FETCH_LOCK_WAIT_S + flex.FETCH_WORST_CASE_S
             + 3 * BUSY_TIMEOUT_MS / 1000 + STEP_MARGIN_S)


class JobBusy(RuntimeError):
    """This job is already running, in this process or another one.

    Raised rather than queued: every job here is idempotent and cheap to retry
    on the next tick, and a queue behind a job that spends IBKR requests is a way
    to spend several at once.
    """

    cause = Cause.BUSY

    def __init__(self, job: str, run_id: int | None = None) -> None:
        super().__init__(f"{job} is already running")
        self.run_id = run_id


def outcome_of(exc: Exception) -> Outcome:
    """The ledger's reading of a run that raised `exc`, which travels on as the
    outcome's `stop`: recorded as its cause says (`Cause.status`)."""
    cause = cause_of(exc)
    if cause is None:
        # A bug, which no cause names: its type is what the detail can say of it.
        return Outcome(RunStatus.FAILED, f"{type(exc).__name__}: {exc}", stop=exc)
    # A stop's message alone, which the page shows: the cause is its own column.
    return Outcome(cause.status, str(exc), cause=cause, stop=exc)


def declined(job: Job, named: Collection[str]) -> bool:
    """Whether `job` is declined (`DEMO_REFUSAL`) in the journal whose statements
    name the accounts `named`: the demo journal runs no job that spends an IBKR
    request."""
    return job.spends_broker_request and is_demo(named)


def run_job(
    job: Job,
    *,
    ctx: Context,
    fired_for: int | None = None,
    slept: bool = False,
) -> Outcome:
    """Run one job under its own lock, recording before and after.

    The only way any job runs: the scheduler, the page's Sync and Run buttons and
    the command line all come here, so one lock and one ledger see every run.
    Returns its `Outcome`, ONE SHAPE whatever happened: its `cause` says which
    stop ended it, if any, its `value` is what the work returned and its `stop`
    the exception a caller words.

    THE CLAIM IS WRITTEN AND COMMITTED BEFORE THE WORK STARTS, the one ordering
    decision in the module worth arguing with. Held in memory and written on a
    terminal state, the window between "is this slot claimed?" and "this slot is
    claimed" would span the entire job: a process killed mid-fetch (a closed
    window, a crash) would leave no row and no stamp, because
    `flex._record_fetch` runs only after a successful download, and the next
    reconcile would find the slot unclaimed and spend a SECOND IBKR request,
    deterministically, with no concurrency involved. So: claim, commit, then
    work.

    THE LOCK IS AN OS FILE LOCK, NOT A THREADING LOCK OR A TABLE, for one reason: the
    kernel releases it when the process dies, and it is held until the run's end
    is recorded (`ledger.finish`). That is what makes an interrupted run
    detectable without a PID, a heartbeat or a staleness guess -- see
    `ledger.interrupted_runs`. Non-blocking for the app: every job here is
    idempotent and cheap to retry on the next tick, so `JobBusy` is a better answer
    than a queue behind something that spends IBKR requests. A person at a
    terminal (`Context.interactive`) waits its turn behind a job that asks IBKR,
    for up to `STEP_S`, the longest one step between two checkpoints takes, not
    the whole run ahead: they asked and have nothing else to do. A job
    that asks IBKR nothing answers them busy as well, since waiting would redo
    its work behind the run that just did it.

    The claim and the finish are written on the ledger's own connection
    (`ledger.claim`, `ledger.finish`), and the work writes in units of its own, so a run that
    raises leaves its finish no half of its work to commit.

    THE DEMO JOURNAL NEVER REACHES IBKR, whoever runs its jobs: a job that spends
    a request is refused (`Refused`, kind `demo`) before anything is claimed or
    asked, because its statements are synthetic and the Flex token is the OS
    user's one entry, the real journal's (`keychain`).

    It opens what it reads from the context's Home, so the journal it checks, the
    lock it holds and the ledger it writes are one journal's. It is in flight in
    the context's `Runs` until its finish, so a server that stops waits for it
    whoever asked, and once the server has begun to stop it is refused
    (`Refused`, kind `stopping`) before anything is claimed. An end its finish
    could not record keeps the job's lock past that, until a later write records
    it (`ledger.finish`), the server's stop's included.

    Raises `JobBusy` (already running). Whatever
    the work raises is recorded through `outcome_of`. A stop (`cause_of`) returns
    in the outcome; anything else is a bug and is re-raised, because a caller
    that asked for a run is entitled to the traceback, which swallowed here
    would be a message that reaches nobody.
    """
    with read(ctx.home.journal) as conn:
        if declined(job, accounts(conn)):
            raise Refused("demo", DEMO_REFUSAL)
    # A run of this job whose end this process holds keeps the job's lock until
    # the end is recorded, so it is recorded first.
    ledger.land(ctx.home.journal)
    with ExitStack() as lock:
        try:
            lock.enter_context(locked(ctx.home.job_lock(job.name), timeout_s=(
                STEP_S if ctx.interactive and job.spends_broker_request else 0)))
        except LockTimeout:
            # Held by another runner. The row it committed before starting is what
            # tells the caller which run to watch.
            raise _busy(job, ctx) from None
        except OSError as exc:
            # No row of this run exists to say it, so the fault does.
            ledger.fault(ctx.home.journal, Fault.CLAIM, f"{job.name}: {exc}")
            raise
        with ctx.runs.running():
            return _run_locked(job, ctx=ctx, fired_for=fired_for, slept=slept, lock=lock)


def _busy(job: Job, ctx: Context) -> JobBusy:
    with read(ctx.home.journal) as conn:
        return JobBusy(job.name, ledger.running_id(conn, job.name))


def _run_locked(
    job: Job, *, ctx: Context, fired_for: int | None, slept: bool, lock: ExitStack,
) -> Outcome:
    """The body of `run_job`, with the `lock` held, which its finish takes. See
    its docstring for the why.

    `fired_for` is the instant the schedule runs it for. Any other run of a
    `Daily` job claims the job's open instant (`open_instant`), so a sync pressed
    after noon is noon's sync.

    `slept` goes into the claim row itself, so a run that raises carries it too:
    the first tick after a sleep is where the keychain's dark-wake refusal
    raises.
    """
    if fired_for is None and isinstance(job.schedule, Daily):
        # Asked for outside the schedule, so it fills the slot the schedule
        # would have run it for, and that slot does not run again.
        with read(ctx.home.journal) as conn:
            claimed = ledger.fold(conn).get(job.name, NEVER_RAN).claimed
        fired_for = open_instant(job, clock.now(), claimed)
    try:
        # COMMITTED before the work: see run_job's docstring.
        run_id = ledger.claim(ctx.home.journal, job.name, fired_for=fired_for, slept=slept)
    except sqlite3.IntegrityError:
        # The partial unique index refused a duplicate `fired_for` -- another
        # runner claimed this instant first.
        raise _busy(job, ctx) from None
    except sqlite3.Error as exc:
        ledger.fault(ctx.home.journal, Fault.CLAIM, f"{job.name}: {exc}")
        raise
    try:
        outcome = job.run(ctx)
    except Exception as exc:                      # recorded; a bug is re-raised
        outcome = outcome_of(exc)
        _finish(ctx.home.journal, run_id, outcome, release=_gives_back(job, outcome),
                lock=lock)
        if outcome.cause is None:
            raise
        return outcome
    _finish(ctx.home.journal, run_id, outcome, release=_gives_back(job, outcome), lock=lock)
    return outcome


def _gives_back(job: Job, outcome: Outcome) -> bool:
    """Whether this run releases the instant it claimed, so it can be retried.

    Its cause may say so whatever the job (`Cause.gives_back`): a busy run asked
    nothing, and a `transient` failure means IBKR was not reachable or answered
    "try again shortly", retried after `RETRY_BROKER_AFTER_S` and at most
    `FAILURE_BACKOFF` times a day. Otherwise a failed run of a job that spends no
    IBKR request (`market`, `bars_daily`) is retried at no cost to the lockout
    budget, where keeping the claim would let a DNS failure on the first tick
    after a wake use up the day. A failed run of a job that DOES spend one keeps its
    claim, because the request may have reached IBKR.
    """
    if outcome.cause is not None and outcome.cause.gives_back:
        return True
    return outcome.status == RunStatus.FAILED and not job.spends_broker_request


def _finish(db_path: Path, run_id: int, outcome: Outcome, *, release: bool,
            lock: ExitStack) -> None:
    ledger.finish(db_path, run_id, status=outcome.status, detail=outcome.detail,
                  cause=outcome.cause, release=release, lock=lock)


# ---------------------------------------------------------------------------
# Due-ness.
#
# A PURE FUNCTION over a clock and a ledger snapshot, which is the only reason the
# whole catch-up policy is testable: every rule below is exercised by passing a
# `datetime` rather than by waiting for one. Both DST boundaries, a rebuilt
# journal, a laptop that slept through noon -- all of them are arguments here.
#
# THE STAKES. Getting this wrong in the permissive direction spends real IBKR
# requests against a hard lockout budget; getting it wrong in the other direction
# silently skips work nobody sees missing. So the rules are stated as separate
# named predicates rather than folded into one condition.
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Due:
    """One job that should run now, and the instant it stands for.

    `fired_for` is what makes catch-up idempotent: it goes into `job_runs` under a
    partial unique index, so two reconcilers racing the same instant cannot both
    claim it. `None` for an `InSession` or `Once` job, which claims no instant.
    """

    job: Job
    fired_for: int | None
    #: Why it is due, for the log.
    reason: str


def last_instant(daily: Daily, now: datetime) -> datetime | None:
    """The most recent scheduled instant at or before `now`, in the schedule's zone.

    Walks back a bounded number of days rather than computing, because the weekday
    set makes closed-form arithmetic fiddly.

    DST IS HANDLED BY `ZoneInfo`, not by us, and both edges matter:

    * FALL BACK. 01:30 happens twice; `fold` defaults to 0, so this returns the
      FIRST occurrence and `fired_for` is the same epoch either way -- which is why
      the repeated hour cannot fire twice. The unique index is the actual guard.
    * SPRING FORWARD. A 02:30 schedule does not exist on that day. `ZoneInfo`
      normalises it to 03:30, so the job fires an hour late that once rather than
      being skipped. No job here is scheduled in the missing hour, but a future one
      might be, and silently skipping a day is worse than running late.
    """
    zone = ZoneInfo(daily.zone)
    local = now.astimezone(zone)
    # 8 days back covers any weekday set: a Monday-only job asked on a Sunday is
    # six days behind its last fire.
    for back in range(9):
        day = (local - timedelta(days=back)).date()
        if day.isoweekday() not in daily.weekdays:
            continue
        instant = datetime(day.year, day.month, day.day, daily.hour, daily.minute,
                           tzinfo=zone)
        if instant <= now:
            return instant
    return None


def open_instant(job: Job, now: datetime, claimed: frozenset[int]) -> int | None:
    """The instant a run of `job` at `now` stands for: a `Daily` job's latest one
    (`last_instant`), unless it is claimed or older than `CATCH_UP_S`. None for
    any other schedule, which claims no instant.

    One rule for both of its readers: due-ness offers this instant
    (`_daily_due`), and a run asked for outside the schedule claims it, so the
    slot that run fills does not run again.
    """
    if not isinstance(job.schedule, Daily):
        return None
    instant = last_instant(job.schedule, now)
    if instant is None:
        return None
    stamp = int(instant.timestamp())
    if stamp in claimed or int(now.timestamp()) - stamp > CATCH_UP_S:
        return None
    return stamp


def _window_due(
    job: Job, every_s: int, now: datetime, asked: int | None,
) -> Due | None:
    """`InSession`: once the last attempt that could have asked IBKR is `every_s`
    old, inside the poll window (`clock.in_poll_window`), and after it on a
    trading day whose last attempt ended inside that day's window. IBKR reports a
    fill minutes late, so only an attempt that ends at or after the window's end
    (`clock.poll_end`) holds the session's last fills; a session whose last
    attempt ended before it is polled once more after the window, `every_s` after
    that attempt, which is over the confirm's cooldown (`ibkr.PolledKind`). That
    poll ends after the window, so it is the session's last.

    ONE PREDICATE RATHER THAN A ROW OF SLOTS, and it is sound only because what a
    poll fetches is CUMULATIVE within a session: a Trade Confirmation grows with
    every fill, so one wake at 14:30 after sleeping since 10:00 collects the whole
    session.

    Outside the window it is due only for that poll: a 20:00 wake after a session
    whose last attempt ended after the window must not fetch nothing and record
    `ok`.

    A failed attempt brakes like a poll that found something, because each one
    spends an IBKR request: quick retries would answer a 1018 ("too many
    requests") with more, and a backed-off `confirm` must never ask more often
    than a working one. A busy run is not an attempt, so it is retried on the next tick.

    Claims NO `fired_for`, because there is no instant: the run is "this session, at
    whatever moment we woke". The partial unique index accepts repeats of NULL,
    which is what lets a session be polled several times.
    """
    epoch = int(now.timestamp())
    if clock.in_poll_window(now):
        where = "in session"
    elif (asked is not None and clock.is_trading_day(now.astimezone(clock.MARKET_TZ))
          and clock.session_open(epoch) <= asked < clock.poll_end(epoch)):
        # Tried once: if it fails (often a wake's first tick), the fills wait for the statement.
        where = "after the window"
    else:
        return None
    if asked is not None and epoch - asked < every_s:
        return None
    return Due(job, None, f"{where}, never attempted" if asked is None
               else f"{where}, last attempt {epoch - asked}s ago")


#: How long a given-back instant waits before it is tried again. A run gives its
#: instant back when it asked IBKR nothing (busy on the fetch lock), when its job
#: spends no IBKR request and it failed, or when the failure was `transient` (see
#: `_gives_back`; a job that spends one waits `RETRY_BROKER_AFTER_S`). The case it is sized
#: for is the first tick after a wake, which runs before DNS is up: five minutes
#: lets the network come back and still lands inside a typical wake (`scheduler`
#: has the measurement). `FAILURE_BACKOFF` bounds how many.
RETRY_AFTER_S = 5 * 60

#: The same, for a job that spends an IBKR request (`sync`): its instant comes
#: back when the keychain was asleep, the fetch lock was held, or the failure was
#: `transient`. Past the statement cooldown, so the retry is a real request and
#: not a cooldown that would close the day as `nothing`.
RETRY_BROKER_AFTER_S = ibkr.ACTIVITY.cooldown_s + RETRY_AFTER_S

#: How long a `Once` job waits after an attempt that did not complete
#: (refused, interrupted, failed) before it tries again. A day, because the job
#: spends several IBKR requests, and a refusal today is likely tomorrow too.
ONCE_RETRY_S = 24 * 3600


def once_owed(history: History) -> bool:
    """Whether the schedule still runs a `Once` job by itself: until a run of it
    completes (`ok` or `nothing`), by the schedule or by hand, and not once it is
    backed off, since five failed attempts, a day apart, are for the reader."""
    return history.completed is None and not is_backed_off(history.failures)


def once_says(job: Job, history: History, *, scheduled: bool) -> str:
    """Whether a `Once` job runs by itself on a server that runs a scheduler
    (`scheduled`) or not, as the page says it beside the button that runs it."""
    if not scheduled:
        return "This server runs no scheduler, so it runs only when you press this."
    if once_owed(history):
        return ("It runs by itself once, after the first sync, so there is no need to"
                " press this.")
    if is_backed_off(history.failures):
        return backoff_says(job)
    return "It has run once already, so it runs again only when you press this."


def _once_due(
    job: Job, now: datetime, *, owed: bool, asked: int | None, ran: int | None,
    ready: bool,
) -> Due | None:
    """`Once`: due while the schedule still owes it (`once_owed`), once the
    journal is `ready`.

    `ready` is a statement in the journal: the import walks back from the oldest
    one, and with none it would ask again for the year the first sync fetched.
    `asked` is the last attempt that could have reached IBKR, which waits
    `ONCE_RETRY_S`; `ran` is the last run of any kind, so a busy one (a held fetch
    lock, the keychain asleep) waits only `RETRY_BROKER_AFTER_S`.
    """
    if not owed or not ready:
        return None
    epoch = int(now.timestamp())
    if asked is not None and epoch - asked < ONCE_RETRY_S:
        return None
    if ran is not None and epoch - ran < RETRY_BROKER_AFTER_S:
        return None
    if ran is None:
        return Due(job, None, "never run, and the journal holds a statement")
    return Due(job, None, f"not completed yet, last run {epoch - ran}s ago")


def first_collection_wanted(ctx: Context) -> bool:
    """Whether the journal's first collection (`jobs.FIRST_COLLECTION`) should
    start now: a statement query is configured, the journal holds no Activity
    Statement (`archive.holding`: a same-day confirmation is one day of fills, not
    coverage, and its sync folds in what the archive holds before it asks IBKR),
    and its sync is not failing. One rule for the three that start it: a server's
    start, a saved token and a saved query id.

    NOT FAILING, because a refused request stamps no cooldown: a mistyped query
    id would otherwise spend one IBKR request per restart (a crash respawn, an
    update, a reader restarting to fix it) and per save. Backed off, or failed
    within `RETRY_BROKER_AFTER_S`, it is left to the schedule's own retries. A
    sync that failed for what only the reader can clear (`Cause.needs_reader`)
    and ended before a token was stored is not failing: that token is the
    reader's answer, as the header reads it (`collection._reader_cause`).

    Never raises: a start reads it before the loop's first tick, where an
    exception would end the schedule it was meant to start.
    """
    try:
        with read(ctx.home.journal) as conn:
            stored = prefs.read(ctx.home, query_id=ctx.query_id)
            if (not stored.collection_configured
                    or holding(conn, ctx.home.archive) is Holding.JOURNAL):
                return False
            sync = ledger.fold(conn).get(jobs.job_for(Role.SYNC).name, NEVER_RAN)
    except Exception:                             # see the docstring
        log.exception("could not check whether this journal needs its first sync")
        return False
    newest, saved = sync.newest, stored.token_saved
    answered = (newest is not None and newest.cause is not None and newest.cause.needs_reader
                and saved is not None and (newest.ended or 0) <= saved)
    return not sync.failures or answered or (
        not is_backed_off(sync.failures)
        and clock.now().timestamp() - (sync.last_run or 0) >= RETRY_BROKER_AFTER_S)


def in_order(registry: Iterable[Job]) -> list[Job]:
    """`registry` with every job after the jobs it runs after (`Job.after`), and
    otherwise in its own order, so a pass holds the dependency whatever order
    the registry declares."""
    pending, ordered = list(registry), []
    while pending:
        waiting = {job.role for job in pending}
        job = next(j for j in pending if waiting.isdisjoint(j.after))
        pending.remove(job)
        ordered.append(job)
    return ordered


def due_jobs(
    now: datetime,
    ledger: Mapping[str, History],
    *,
    since: int,
    has_statements: bool,
) -> list[Due]:
    """Which jobs should run at `now`. Pure: no clock, no database, no I/O.

    `ledger` is `fold`'s reading of `job_runs`, made once per tick. A job with no
    entry has never run. What it decides from:

    * `History.claimed` -- `fired_for` instants already recorded. RECORDED, not
      succeeded, and that distinction is the brake. Keying on `status='ok'` would
      make a job that failed for a real reason (a locked keychain) due again on
      the very next tick, and on every tick after, against a lockout budget. A run
      that asked IBKR nothing, failed without being able to spend anything, or
      failed transiently (IBKR unreachable or busy, retried a bounded number of
      times) gave its instant back (`_gives_back`), so it is not in here.
    * `History.completed` -- the newest `ok` or `nothing` run that asked, which
      ends a `Once` job.
    * `History.given_back` -- instants a run claimed and gave back, which wait
      `RETRY_AFTER_S` from `History.last_run`, the newest run of any kind.
    * `History.failures` -- at `FAILURE_BACKOFF` a job is backed off, as
      `backoff_says` words it for each schedule type: a daily job keeps one
      attempt per scheduled instant, plus the one retry `History.attempts`
      allows below, a window job its window, and a `Once` job stops.
    * `History.attempts` -- every run that could have asked, busy ones left out.
      An `InSession` job's window runs from the last one, and a backed-off daily
      job that spends no IBKR request keeps ONE delayed retry per instant: its
      attempt is often the first tick after a wake, which fails while the network
      comes up, and with no retry that failure would take every day from a
      backed-off job.
    * `has_statements`: the journal holds a statement, which a `Once` job waits
      for (`_once_due`).

    EMPTY LEDGER MEANS UNKNOWN, NOT OVERDUE. `job_runs` lives in `journal.db`,
    which a `raw/` restore rebuilds from scratch, so a rebuilt journal has no runs
    at all. Treating that as "everything is overdue" would make the first reconcile
    after a restore spend an IBKR request and a round of bar requests, unprompted.
    So a job with no recorded run waits
    for its next natural slot: it is scheduled, never caught up.

    "Next natural slot" needs a reference, and that is `since`: the epoch at which
    the caller started watching (the `Scheduler`'s start). An instant at or after
    it is a slot this process saw arrive, so it runs like any other; an instant
    before it is one a restore would be catching up on, so it is skipped. Without
    the reference the rule reads "wait for a run that never comes", and a fresh
    journal would never run its daily jobs. Both arguments are required, so no
    caller gets that rule, or a journal with no statement, by leaving one out.

    Returned in the order to run them in (`in_order`), which the caller must
    preserve: `sync` before `bars_daily`, because the latter derives its manifest
    from the positions the former ingests. A job is also held while a job it runs
    after is in flight elsewhere, a person's `optjournal sync` say, or still owes
    today's instant a run (`held`), so it is due on the tick after that run has
    landed, not in the pass where it gave its instant back.
    """
    out: list[Due] = []
    for job in in_order(jobs.JOBS):
        if held(job, ledger, now, since=since):
            continue
        history = ledger.get(job.name, NEVER_RAN)
        asked = max(history.attempts, default=None)
        match job.schedule:
            case InSession(every_s=every_s):
                found = _window_due(job, every_s, now, asked)
            case Once():
                found = _once_due(job, now, owed=once_owed(history), asked=asked,
                                  ran=history.last_run, ready=has_statements)
            case Daily() as daily:
                found = _daily_due(job, daily, now, history, since=since,
                                   ever_ran=job.name in ledger,
                                   backed_off=is_backed_off(history.failures))
        if found is not None:
            out.append(found)
    return out


def held(job: Job, ledger: Mapping[str, History], now: datetime, *, since: int) -> bool:
    """Whether `job` waits at `now` for a job it runs after (`Job.after`), which
    holds it (`_holds`). The schedule's run waits (`due_jobs`) and a run asked
    for waits too (`scheduler.reconcile`), so either reads what that job lands."""
    return any(_holds(jobs.job_for(role), ledger, now, since=since) for role in job.after)


def _holds(job: Job, ledger: Mapping[str, History], now: datetime, *, since: int) -> bool:
    """Whether `job` holds a job that runs after it at `now`: while a run of it is
    in flight, and while it still owes today's instant a run (`_owed`), not tried
    yet or given back with a retry to come, so the job after it reads what that
    run lands. Not past that instant's day, so a run that keeps giving it back
    without counting a failure (another fetch holding the lock) costs the job
    after it no more than the day."""
    history = ledger.get(job.name, NEVER_RAN)
    if history.newest is not None and history.newest.in_flight:
        return True
    if not isinstance(job.schedule, Daily):
        return False
    owed = _owed(job, now, history, since=since, ever_ran=job.name in ledger,
                 backed_off=is_backed_off(history.failures))
    zone = ZoneInfo(job.schedule.zone)
    return owed is not None and (
        datetime.fromtimestamp(owed, zone).date() == now.astimezone(zone).date())


def _owed(
    job: Job, now: datetime, history: History, *, since: int, ever_ran: bool,
    backed_off: bool,
) -> int | None:
    """The instant a `Daily` job still owes a run at `now`, due now or once its
    retry's wait is over (`_daily_due`): its open instant (`open_instant`), unless
    a journal with no history skips it or it was given back with no retry left.
    See `due_jobs`."""
    stamp = open_instant(job, now, history.claimed)
    if stamp is None:
        return None                    # claimed by anyone, or too old to catch up
    if not ever_ran and stamp < since:
        # See `due_jobs`: a journal with no history is UNKNOWN, not behind, so
        # only an instant this process watched arrive may run.
        return None
    # Given back while backed off: retried only once, and only for a job that
    # can spend nothing: a broker job's next instant is its retry. Busy runs are
    # not attempts, so an instant only ever met with the fetch lock held still
    # has its one attempt to make, broker job or not.
    if stamp in history.given_back and backed_off and sum(
            t >= stamp for t in history.attempts) >= (1 if job.spends_broker_request else 2):
        return None
    return stamp


def _daily_due(
    job: Job, daily: Daily, now: datetime, history: History, *, since: int,
    ever_ran: bool, backed_off: bool,
) -> Due | None:
    """`Daily`: the instant it owes (`_owed`), unless it is given back too
    recently. See `due_jobs`."""
    stamp = _owed(job, now, history, since=since, ever_ran=ever_ran, backed_off=backed_off)
    if stamp is None:
        return None
    behind = int(now.timestamp()) - stamp
    instant = datetime.fromtimestamp(stamp, ZoneInfo(daily.zone))
    if stamp not in history.given_back:
        return Due(job, stamp, f"scheduled {instant.isoformat()}, {behind}s late")
    # Given back: retried, but not on the very next tick.
    waited = int(now.timestamp()) - (history.last_run or stamp)
    if waited < (RETRY_BROKER_AFTER_S if job.spends_broker_request else RETRY_AFTER_S):
        return None
    return Due(job, stamp, f"retrying {instant.isoformat()}, last attempt {waited}s ago")


def backoff_says(job: Job) -> str:
    """What being backed off (`ledger.is_backed_off`) means for `job`, as the page
    says it: the policy each due rule above follows, one per schedule type."""
    match job.schedule:
        case InSession(every_s=every_s):
            return (f"Backed off, it is still asked once every {every_s // 60} minutes "
                    "in the US session and once after it, as often as when it is healthy, "
                    "and comes back on its own when a run succeeds.")
        case Once():
            return (f"Backed off after {ledger.FAILURE_BACKOFF} failed attempts, it stops "
                    "trying by itself: fix what the last run says, then run it by hand.")
        case Daily():
            retry = ("no retry" if job.spends_broker_request
                     else f"one retry {RETRY_AFTER_S // 60} minutes later")
            return ("Backed off, its quick retries have stopped: it still runs at each "
                    f"scheduled time, with {retry}, and comes back on its own when a run "
                    "succeeds.")
