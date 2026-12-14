"""The scheduler: a tick that runs whatever is due, inside `serve`.

A WALL-CLOCK CATCH-UP RECONCILER, NEVER A SLEEPING TIMER, and that is forced by
measurement rather than chosen for elegance. On this machine:

    monotonic impl: mach_absolute_time()
    monotonic        = 138522
    CLOCK_UPTIME_RAW = 138522     <-- identical: monotonic EXCLUDES sleep
    CLOCK_MONOTONIC  = 298925
    sleep excluded from monotonic: 44.6 hours

So `event.wait(seconds_until_next_fire)` is not approximately right here, it is
55% slow: 44.3 h asleep out of 80.7 h wall, across 292 sleep/wake cycles averaging
7.5 minutes awake. A fixed 60 s tick is never accumulated into a deadline, so
oversleeping costs one tick of latency and nothing else -- a noon job on a laptop
asleep at noon runs within a minute of the lid opening.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime

from optjournal import clock, jobs
from optjournal.config import Refused
from optjournal.db import open_journal
from optjournal.jobs import FIRST_COLLECTION, Context, Job, Role, job_for
from optjournal.ledger import (
    NEVER_RAN,
    fold,
    heartbeat,
    interrupted_runs,
    is_backed_off,
)
from optjournal.runner import (
    STEP_S,
    JobBusy,
    due_jobs,
    first_collection_wanted,
    held,
    in_order,
    run_job,
)
from optjournal.stored import coverage

log = logging.getLogger(__name__)

#: How often the loop wakes. Not a schedule: due-ness is recomputed from the wall
#: clock every tick, so this only bounds LATENCY. 60 s costs one pass over
#: `job_runs` per minute, which the per-job prune keeps small.
TICK_S = 60

#: Ticks the loop may miss before the page calls it stalled. Five, so a single
#: slow tick is not one, and a laptop waking from sleep writes a heartbeat within
#: one tick.
STALLED_TICKS = 5
STALLED_AFTER_S = STALLED_TICKS * TICK_S

#: How long a server's stop waits for its runs in flight (`jobs.Runs.stop_all`),
#: and `Scheduler.stop` for its loop's: the longest step a run takes between two
#: checkpoints (`runner.STEP_S`).
STOP_WAIT_S = STEP_S

#: How often the heartbeat's thread reads the wall clock (`Scheduler._pulse`).
PULSE_SLICE_S = 1

#: How far the wall clock must run ahead of `monotonic` within one tick before the
#: run is stamped `slept`. Generous: a normal 60 s tick shows sub-millisecond drift,
#: so anything at this scale is a genuine suspend.
SLEPT_THRESHOLD_S = 90


@dataclass(frozen=True)
class Pass:
    """What one pass did (`reconcile`)."""

    #: The jobs it started, by name.
    started: list[str]
    #: The requested jobs it left for the next pass, each waiting for a job it
    #: runs after (`runner.held`).
    waiting: frozenset[Role]


def reconcile(
    conn: sqlite3.Connection,
    *,
    ctx: Context,
    since: datetime,
    now: datetime,
    slept: bool,
    requested: frozenset[Role],
) -> Pass:
    """Run whatever is due, once.

    `requested` jobs run first, in order (`runner.in_order`), whether due or not: what
    `Scheduler.request` collected since the last pass (a saved token, a first
    start). One waits as a due one does, while a job it runs after still owes
    the day a run (`runner.held`), and is left for the next pass, which its
    `Scheduler` asks for again. The due ones are then read from the ledger those
    runs wrote.

    ONE PASS, SEQUENTIAL, each job after the jobs it runs after, and none due
    while a job it runs after still owes the day a run (`runner.due_jobs`), which
    is what turns "sync before bars_daily" into a real happens-before edge rather
    than two wall-clock guesses.

    EACH JOB IS CONTAINED. A due-check or a run that raises must not stop the tick,
    because a daemon thread that dies leaves the HTTP server healthy and the
    schedule dead. So every job is wrapped, and the failure is RECORDED rather than
    logged and forgotten.

    `now` is the caller's for the same reason `due_jobs` is pure: the tick's
    behaviour at a DST boundary is testable without waiting for October. `since` is when the
    caller started ticking, which is what lets a job with no history run at its
    first instant after that (see `due_jobs`).
    """
    started: list[str] = []
    waiting: set[Role] = set()
    watched = int(since.timestamp())
    # Before anything reads the ledger, so a run whose process died is neither
    # in flight nor holding its instant.
    interrupted_runs(ctx.home)
    for job in in_order(jobs.JOBS):
        if ctx.runs.stop.is_set():
            # A checkpoint: no job starts after a stop.
            return Pass(started, frozenset(waiting))
        if job.role in requested:
            if held(job, fold(conn), now, since=watched):
                # Asked again on every pass until it runs, which logs it then.
                log.debug("%s was requested, and waits for the jobs it runs after",
                          job.name)
                waiting.add(job.role)
                continue
            log.info("%s was requested", job.name)
            # No instant of the schedule's: like any run asked for, it claims
            # the job's open one (`runner.run_job`).
            if _contained(job, ctx=ctx, fired_for=None, slept=slept):
                started.append(job.name)
    ledger = fold(conn)
    has_statements = coverage(conn).last is not None
    for due in due_jobs(now, ledger, since=watched, has_statements=has_statements):
        if ctx.runs.stop.is_set():
            return Pass(started, frozenset(waiting))
        history = ledger.get(due.job.name, NEVER_RAN)
        if is_backed_off(history.failures):
            # Backed off, so `due_jobs` only offers it at its healthy cadence, and
            # this is one of those attempts.
            #
            # THE REASON IS LOGGED WITH IT: the count alone names no cause, and
            # otherwise the cause sits in `job_runs.detail`, which takes a SQL
            # client to read.
            log.warning("%s: retrying after %d consecutive failures (%s); last: %s",
                        due.job.name, history.failures, due.reason,
                        history.last_failure or "reason not recorded")
        else:
            log.info("%s is due (%s)", due.job.name, due.reason)
        if _contained(due.job, ctx=ctx, fired_for=due.fired_for, slept=slept):
            started.append(due.job.name)
    return Pass(started, frozenset(waiting))


def _contained(job: Job, *, ctx: Context, fired_for: int | None, slept: bool) -> bool:
    """`run_job` for the reconciler: True when it returned, and nothing escapes."""
    try:
        # `slept`: why a noon job fired at 09:14 becomes a field rather than a
        # mystery. Both clocks are already read, so it is free.
        run_job(job, ctx=ctx, fired_for=fired_for, slept=slept)
    except JobBusy:
        # Another runner has it -- the page, or a previous tick still working.
        # Not an error: the file lock and the unique index are doing their job.
        log.info("%s is already running", job.name)
        return False
    except Refused as exc:
        # Declined before anything was claimed or asked (the demo's IBKR jobs):
        # why nothing ran, which is no failure (`Cause.DECLINED`).
        log.info("%s: %s", job.name, exc)
        return False
    except Exception:                         # see `reconcile`
        # A bug, recorded `failed`, or a run that could not claim, recorded as a
        # fault: swallowed HERE so one job cannot stop the others or kill the tick.
        log.exception("%s failed", job.name)
        return False
    return True


class Scheduler:
    """The tick loop, as an object so `serve` can stop it deterministically.

    A `threading.Event` for the stop signal rather than a flag, so shutdown does
    not wait out a 60-second sleep -- which matters more than it sounds: `serve`
    stops it on SIGTERM, and a loop that ignores its stop signal for a minute is
    indistinguishable from a hung one.

    Its threads are joined: `stop()` waits, so a test cannot leave a scheduler
    running against a database the next test is about to delete.
    """

    def __init__(self, *, ctx: Context, tick_s: int = TICK_S) -> None:
        #: The context its runs get, the caller's, whose stop ends this loop too.
        self.ctx = ctx
        self._stop = ctx.runs.stop
        self.tick_s = tick_s
        self._thread: threading.Thread | None = None
        self._pulse_thread: threading.Thread | None = None
        #: Ticks ATTEMPTED, not completed: a loop counting only successes reads as
        #: dead while it is alive and failing every tick. "Is the loop alive" and
        #: "are its ticks working" are two questions, so they are two counters.
        self.ticks = 0
        #: Ticks that raised. Nonzero with `ticks` climbing means alive but broken,
        #: which is a different repair from either alone.
        self.tick_failures = 0
        #: Jobs asked for by `request`, run on the next pass, and the event that
        #: makes that pass happen now rather than at the end of the tick.
        self._requested: set[Role] = set()
        #: The requests the pass in progress took, until it has run them.
        self._serving: frozenset[Role] = frozenset()
        self._requested_lock = threading.Lock()
        self._wake = threading.Event()

    def request(self, *roles: Role) -> None:
        """Run these jobs on the loop's next pass, now rather than at their slot.

        How setup finishes itself: saving the token or the query id asks for
        `FIRST_COLLECTION`, so the journal fills while the reader watches instead
        of at the next scheduled noon. Run by this loop, one after another, so a
        request can never overlap a scheduled run of the same job.
        """
        for role in roles:
            job_for(role)                          # a role no job has fails here
        with self._requested_lock:
            self._requested.update(roles)
        self._wake.set()

    @property
    def requested(self) -> bool:
        """Whether a run asked for by `request` has not ended yet: queued, or in
        the pass that took it. The collection status says so, so a page that
        saved its token follows the run from the moment it asked."""
        with self._requested_lock:
            return bool(self._requested or self._serving)

    def _take_requested(self) -> frozenset[Role]:
        with self._requested_lock:
            taken = frozenset(self._requested)
            self._requested.clear()
            self._serving = taken
        return taken

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("this scheduler is already running")
        # ONE LINE AT STARTUP, so the log proves the loop exists: `reconcile` logs
        # only when something is due, and a log empty because all is well reads
        # like one empty because the loop is dead. The heartbeat is the
        # machine-readable answer; this is the human-readable one.
        log.info("scheduler starting, %ss tick, %d job(s): %s",
                 self.tick_s, len(jobs.JOBS), ", ".join(j.name for j in jobs.JOBS))
        self._thread = threading.Thread(
            target=self._run, name="optjournal-scheduler", daemon=True)
        self._pulse_thread = threading.Thread(
            target=self._pulse, args=(self._thread,), name="optjournal-heartbeat",
            daemon=True)
        self._thread.start()
        self._pulse_thread.start()

    def stop(self, timeout: float = STOP_WAIT_S) -> None:
        """Signal the loop and its context's runs, and wait up to `timeout` in all
        for the loop's run in flight to reach its next checkpoint and the loop to
        end. Idempotent."""
        deadline = time.monotonic() + timeout
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            log.info("scheduler stopping after %d tick(s), %d failed",
                     self.ticks, self.tick_failures)
            self._thread.join(timeout)
            self._thread = None
        if self._pulse_thread is not None:
            self._pulse_thread.join(max(0.0, deadline - time.monotonic()))
            self._pulse_thread = None

    def _pulse(self, loop: threading.Thread) -> None:
        """The heartbeat, once a tick, on a thread of its own that runs no job, so
        a run that holds the loop for minutes leaves the scheduler reading alive
        while it works, and a job in flight is the ledger's to say (`running`
        rows). It beats while the loop's thread lives: a loop that died stops it,
        which is what "stalled" means.

        A tick of WALL time, read every `PULSE_SLICE_S`: the beat's age is judged
        on the wall clock, and a wait stands still while the machine sleeps (see
        the module's docstring), so the first beat after a wake comes within a
        slice of it rather than a waited tick later."""
        last: datetime | None = None
        while loop.is_alive():
            now = clock.now()
            if last is None or not 0 <= (now - last).total_seconds() < self.tick_s:
                heartbeat(self.ctx.home.journal, now=now)
                last = now
            if self._stop.wait(min(PULSE_SLICE_S, self.tick_s)):
                return

    def _run(self) -> None:
        """The thread: the loop, and why it stopped in the log, since a thread
        that raises says nothing there. Only opening the journal can raise, as
        one a newer optjournal stamped does: every tick is contained."""
        try:
            self._loop()
        except Exception:
            log.exception("scheduler stopped")

    def _loop(self) -> None:
        """One connection for the loop's lifetime, and every tick contained.

        Its OWN connection, not the handlers': `sqlite3` objects are not safe to
        share across threads, and the server is threaded. Opened inside the thread
        so the object is created where it is used.
        """
        # Wall AND monotonic, so a suspend is detectable: monotonic excludes sleep
        # on this platform (see the module's docstring), so the two diverging by
        # more than a tick means the machine was asleep.
        wall = clock.now()
        mono = time.monotonic()
        # The reference for "next natural slot" on a job with no history: an
        # instant after this moment is one the loop watched arrive.
        since = wall
        with open_journal(self.ctx.home.journal) as conn:
            if first_collection_wanted(self.ctx):
                # Configured, but no statement yet: the reader set it up from the
                # CLI or the environment, or quit before the first sync finished.
                # Queued directly: the first tick follows, and nothing here may
                # raise before the loop starts.
                with self._requested_lock:
                    self._requested.update(FIRST_COLLECTION)
            while True:
                self.ticks += 1               # ATTEMPTED: see the attribute's note
                # Cleared BEFORE the requests are taken, so a request arriving
                # during this tick wakes the next one instead of waiting it out.
                self._wake.clear()
                waiting: frozenset[Role] = frozenset()
                try:
                    now = clock.now()
                    elapsed_wall = (now - wall).total_seconds()
                    elapsed_mono = time.monotonic() - mono
                    slept = elapsed_wall - elapsed_mono > SLEPT_THRESHOLD_S
                    wall, mono = now, time.monotonic()
                    waiting = reconcile(conn, ctx=self.ctx, now=now, slept=slept, since=since,
                                        requested=self._take_requested()).waiting
                except Exception:             # the point of the loop
                    self.tick_failures += 1
                    # A tick that raises must not end the schedule: a daemon
                    # thread that dies leaves the HTTP server perfectly healthy
                    # and the schedule dead.
                    log.exception("scheduler tick failed")
                with self._requested_lock:
                    # Asked for again without a wake: the pass after the run it
                    # waits for lands is soon enough.
                    self._requested.update(waiting)
                    self._serving = frozenset()
                # Checked BEFORE the wait: the clear above can swallow the wake a
                # `stop()` sent during this tick, and `stop()` sets the flag first.
                if self._stop.is_set() or (self._wake.wait(self.tick_s)
                                           and self._stop.is_set()):
                    return
