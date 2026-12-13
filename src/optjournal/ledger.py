"""The run ledger, read back: what each job's runs did, as one `History` per job.

The only module that touches `job_runs`, `job_heartbeat` and `job_faults`.
`runner.run_job` claims and finishes runs through it, and the scheduler's due-ness
and backoff and the page (`collection.jobs_data`) read it as typed fields, so what
a run means is decided in one place. Every ledger write goes through its own
short connection (`recording`), never the one a run's work reads on. It holds
nothing of this package but the run vocabulary (`outcome`), the clock, the
journal's layout (`config`), the locks and the journal's open (`db`), so every
layer above can hold this one.

A green last status is no evidence that a job collected anything, so the ledger
records the WORK: what ran, when, and what it found.
"""

from __future__ import annotations

import enum
import logging
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from optjournal import clock
from optjournal.config import Home, Refused
from optjournal.db import open_journal, read, upsert
from optjournal.locks import LockTimeout, locked
from optjournal.outcome import Cause, RunStatus, stored_cause

log = logging.getLogger(__name__)

#: The most of a run's detail the ledger keeps, and of a fault's.
DETAIL_CAP = 400


def kept(detail: str) -> str | None:
    """A run's detail as its row keeps it (`finish`): capped, and None for none."""
    return detail[:DETAIL_CAP] or None


#: Runs kept per job. Enough to see a week of the job that runs most often
#: (`confirm`, once a `ibkr.CONFIRM.cadence_s` through each session) without the
#: table growing forever. The newest row for a given `fired_for` is never pruned
#: -- see `prune_runs`.
RUN_HISTORY = 200


def prune_runs(conn: sqlite3.Connection, job: str) -> None:
    """Trim `job`'s history to the newest `RUN_HISTORY` rows.

    NEVER deletes the newest row carrying a `fired_for`, because that row is what a
    catch-up reconciler reads to decide whether a scheduled instant has been
    claimed (`History.claimed`). Losing it would make the latest instant due
    again, and a job that spends an IBKR request would spend another on it.
    """
    keep_ids = [
        r["id"] for r in conn.execute(
            "SELECT id FROM job_runs WHERE job = ? ORDER BY id DESC LIMIT ?",
            (job, RUN_HISTORY))
    ]
    newest_scheduled = conn.execute(
        "SELECT id FROM job_runs WHERE job = ? AND fired_for IS NOT NULL"
        " ORDER BY id DESC LIMIT 1", (job,)).fetchone()
    if newest_scheduled is not None:
        keep_ids.append(newest_scheduled["id"])
    if not keep_ids:
        return
    placeholders = ",".join("?" * len(keep_ids))
    conn.execute(f"DELETE FROM job_runs WHERE job = ? AND id NOT IN ({placeholders})",
                 (job, *keep_ids))


#: At this many consecutive failures a job is BACKED OFF, which each schedule
#: type reads its own way (`runner.backoff_says`, beside the rules that follow
#: it): a daily job keeps its scheduled instants and loses its quick retries but
#: one, the one a job that spends no IBKR request keeps, since its attempt is
#: often the first tick after a wake, while the network comes up; a window job
#: already asks once per window, healthy or not; a `Once` job stops until it is
#: run by hand. So a job failing for a real reason stops hammering the endpoint
#: that is failing, and a backed-off job never asks IBKR more often than a healthy
#: one does. Any healthy outcome resets the count, which is how a scheduled job
#: comes back on its own. A run whose cause does not count (`Cause.counts`:
#: another fetch held the lock) is neither, and leaves the count alone.
FAILURE_BACKOFF = 5


def is_backed_off(consecutive_failures: int) -> bool:
    """Whether a job with this many consecutive failures is backed off.

    One definition, for `due_jobs` and for the page's payload
    (`collection.jobs_data`), so the pill cannot disagree with the schedule.
    """
    return consecutive_failures >= FAILURE_BACKOFF


@dataclass(frozen=True)
class History:
    """One job's runs, folded in one pass over `job_runs` (`fold`).

    The ledger's ONE reading: the scheduler's due-ness and backoff and the page's
    job rows all take it, so what a run means is decided in one place. Epochs are
    a run's end, or its start where it has none: while it runs, and once its
    process has died, which nothing saw end.
    """

    #: The instants claimed by runs that kept their claim (see `due_jobs`).
    claimed: frozenset[int] = frozenset()
    #: The instants runs claimed and gave back (`finish`), which due-ness
    #: retries after a delay rather than at once.
    given_back: frozenset[int] = frozenset()
    #: The newest `ok` or `nothing` run that asked anything, which ends a `Once`
    #: job (`runner.once_owed`).
    #:
    #: `ok` OR `nothing`: a history import with nothing left to fetch reports
    #: `nothing`, which is the honest status, and has still run its once. A run
    #: that is no attempt (`Cause.attempt`: a busy one asked nothing) is not one:
    #: counted, an import that met another fetch's lock would end without
    #: fetching a year.
    completed: int | None = None
    #: The newest run of any kind.
    last_run: int | None = None
    #: Every run that counts as an attempt (`Cause.attempt`). A busy run waited
    #: out another fetch's lock and asked nothing, and counted here it would cost
    #: a backed-off `confirm` its window and a backed-off `sync` its day.
    attempts: tuple[int, ...] = ()
    #: Failed runs since the last that was not one. Running ones are skipped, and
    #: so is a run whose cause does not count (`Cause.counts`): a busy run is
    #: neither a failure nor a recovery, and resetting on it would make a
    #: backed-off `confirm` that met the lock once healthy again, polling IBKR
    #: every tick until it failed five more times. Anything else resets it, an interrupted
    #: run included, or "consecutive" means "ever" and a transient failure backs
    #: off forever.
    failures: int = 0
    #: The newest failed run's detail, for the backoff warning.
    last_failure: str | None = None
    #: The newest run, which the page shows.
    newest: Run | None = None


@dataclass(frozen=True)
class Run:
    """One run as its readers take it: the stored words typed, the stamps epochs."""

    id: int
    job: str
    status: RunStatus
    detail: str | None
    cause: Cause | None
    started: int | None
    #: None while the run is in flight, and for one whose process died, which
    #: nothing saw end.
    ended: int | None

    @property
    def in_flight(self) -> bool:
        return self.status == RunStatus.RUNNING


class Fault(enum.StrEnum):
    """Something the runner could not do, kept in `job_faults` beside the
    heartbeat until it next succeeds, so the collection status can say so
    rather than only the log: a ledger write that failed, a run that failed
    before its claim row existed. And a fetch log `flex` cannot read, which the
    status reads from the archive itself rather than from here."""

    FINISH = "finish"
    HEARTBEAT = "heartbeat"
    ABANDONED = "abandoned"
    CLAIM = "claim"
    FETCH_LOG = "fetch_log"


@dataclass(frozen=True)
class Degraded:
    """One recorded `Fault`, and the error the write met."""

    fact: Fault
    detail: str


#: A job with no recorded run.
NEVER_RAN = History()

_RUN_COLUMNS = ("job", "id", "fired_for", "gave_back", "started_at", "finished_at", "status",
                "detail", "cause")
_SELECTED = ", ".join(_RUN_COLUMNS)


def _run(row: sqlite3.Row) -> Run:
    return Run(int(row["id"]), str(row["job"]), RunStatus(row["status"]),
               None if row["detail"] is None else str(row["detail"]),
               stored_cause(row["cause"]), _epoch_of(str(row["started_at"])),
               None if row["finished_at"] is None else _epoch_of(str(row["finished_at"])))


def fold(conn: sqlite3.Connection) -> dict[str, History]:
    """Every job's `History`, from ONE pass over `job_runs`. A job with no runs
    has no entry, so `name in fold(conn)` is "has it ever run".

    Cheap enough to run every tick: the ledger is pruned per job (`prune_runs`).
    """
    runs: dict[str, list[sqlite3.Row]] = {}
    for row in conn.execute(f"SELECT {_SELECTED} FROM job_runs ORDER BY id"):
        runs.setdefault(str(row["job"]), []).append(row)
    return {job: _folded(rows) for job, rows in runs.items()}


def _folded(rows: list[sqlite3.Row]) -> History:
    claimed: set[int] = set()
    given_back: set[int] = set()
    completed: list[int] = []
    ended: list[int] = []
    attempts: list[int] = []
    failures, last_failure = 0, None
    for row in rows:
        cause = stored_cause(row["cause"])
        if row["fired_for"] is not None:
            claimed.add(int(row["fired_for"]))
        if row["gave_back"] is not None:
            given_back.add(int(row["gave_back"]))
        stamp = _epoch_of(str(row["finished_at"] or row["started_at"]))
        if stamp is not None:
            ended.append(stamp)
            if cause is None or cause.attempt:
                attempts.append(stamp)
                if row["status"] in (RunStatus.OK, RunStatus.NOTHING):
                    completed.append(stamp)
        if row["status"] == RunStatus.RUNNING or not (cause is None or cause.counts):
            continue
        if row["status"] == RunStatus.FAILED:
            failures += 1
            last_failure = str(row["detail"]) if row["detail"] else None
        else:
            failures = 0
    return History(frozenset(claimed), frozenset(given_back), max(completed, default=None),
                   max(ended, default=None), tuple(attempts), failures,
                   last_failure, _run(rows[-1]))


def _epoch_of(stamp: str) -> int | None:
    """Epoch seconds from a stored stamp, or None for one that does not parse.

    `clock.parse_stamp`, which reads a missing offset as UTC: every stamp this
    module writes carries one, but a row hand-inserted by a migration or a test may not,
    and a `ValueError` here would kill the tick over a formatting detail.
    """
    parsed = clock.parse_stamp(stamp)
    return None if parsed is None else int(parsed.timestamp())


def run_by_id(conn: sqlite3.Connection, run_id: int) -> Run | None:
    """One run, for the page's poll of a run in flight."""
    row = conn.execute(f"SELECT {_SELECTED} FROM job_runs WHERE id = ?",
                       (run_id,)).fetchone()
    return None if row is None else _run(row)


def running_id(conn: sqlite3.Connection, job: str) -> int | None:
    """The newest `running` row for `job`, so a 409 can name what to watch."""
    row = conn.execute(
        "SELECT id FROM job_runs WHERE job = ? AND status = ?"
        " ORDER BY id DESC LIMIT 1", (job, RunStatus.RUNNING)).fetchone()
    return None if row is None else int(row["id"])


def heartbeat_at(conn: sqlite3.Connection) -> int | None:
    """The epoch of the tick loop's newest heartbeat, or None when no scheduler
    has ever written one here."""
    row = conn.execute("SELECT at FROM job_heartbeat").fetchone()
    return None if row is None else int(row["at"])


def degraded(conn: sqlite3.Connection) -> list[Degraded]:
    """The faults (`Fault`) that have not cleared since, newest first. A kind
    this code does not know is left out."""
    return [Degraded(Fault(row["fact"]), str(row["detail"]))
            for row in conn.execute("SELECT fact, detail FROM job_faults"
                                    " ORDER BY at DESC, fact")
            if row["fact"] in Fault.__members__.values()]


def fault(db_path: Path, fact: Fault, said: object) -> None:
    """Record that `fact` failed, as `said` says. A journal no write reaches keeps
    nothing, and the warning the caller logged is all there is."""
    try:
        with recording(db_path) as conn:
            upsert(conn, "job_faults", {"fact": fact, "at": int(clock.now().timestamp()),
                                        "detail": str(said)[:DETAIL_CAP]},
                   key=("fact",), update=("at", "detail"))
    except (sqlite3.Error, Refused) as again:
        log.warning("could not record that either: %s", again)


def _landed(conn: sqlite3.Connection, fact: Fault) -> None:
    conn.execute("DELETE FROM job_faults WHERE fact = ?", (fact,))


@contextmanager
def recording(db_path: Path) -> Iterator[sqlite3.Connection]:
    """The ledger's own short connection, committed on exit and rolled back when
    the write raises: a run's bookkeeping shares no connection, and so no
    transaction, with the work it records."""
    with open_journal(db_path) as conn:
        yield conn
        conn.commit()


def heartbeat(db_path: Path, *, now: datetime) -> None:
    """Stamp the scheduler's own liveness (`job_heartbeat`).

    WRITTEN BY THE SCHEDULER'S PULSE, a thread that runs no job, once a tick while
    the loop lives (`scheduler.Scheduler`), and that separation is the whole point of
    having two signals. "Did the last run succeed" and "is anything driving the
    schedule" are different questions, and a heartbeat written by a job would
    collapse them.
    """
    stamp = int(now.timestamp())
    try:
        with recording(db_path) as conn:
            upsert(conn, "job_heartbeat", {"id": 1, "at": stamp}, key=("id",),
                   update=("at",))
            _landed(conn, Fault.HEARTBEAT)
    except (sqlite3.Error, Refused) as exc:
        # A heartbeat that cannot be written must not kill the loop that writes it.
        log.warning("could not write the heartbeat: %s", exc)
        fault(db_path, Fault.HEARTBEAT, exc)


def claim(db_path: Path, job: str, *, fired_for: int | None, slept: bool) -> int:
    """Write and commit a `running` row for `job`, and return its id. The caller
    holds `job`'s lock, which every run of it holds until its end is recorded
    (`finish`), so any other `running` row of it has no live runner and is
    resolved `interrupted` in the same commit.

    Raises `sqlite3.IntegrityError` when another runner claimed `fired_for` first.
    """
    with recording(db_path) as conn:
        _interrupt(conn, job)
        _landed(conn, Fault.CLAIM)
        return int(upsert(conn, "job_runs", {
            "job": job, "fired_for": fired_for, "started_at": clock.stamp(),
            "status": RunStatus.RUNNING, "detail": None, "slept": int(slept),
        }).lastrowid or 0)


def _end(conn: sqlite3.Connection, where: str, params: Mapping[str, object],
         columns: Mapping[str, str]) -> None:
    """The one move a run's row makes out of `running`, which it makes once:
    `columns` set on the `running` rows `where` picks. A row that has ended keeps
    its end."""
    assigned = ", ".join(f"{column} = {value}" for column, value in columns.items())
    conn.execute(f"UPDATE job_runs SET {assigned} WHERE {where} AND status = :running",
                 {**params, "running": RunStatus.RUNNING})


#: A run's end as `finish` writes it, column by column. `release` gives the
#: instant back: the row keeps it as `gave_back`, and clears its `fired_for`.
_FINISHED = {"finished_at": ":at", "status": ":status", "detail": ":detail", "cause": ":cause",
             "gave_back": "CASE WHEN :release THEN fired_for END",
             "fired_for": "CASE WHEN :release THEN NULL ELSE fired_for END"}

#: The ends this process has not recorded yet (`finish`), by journal and run id,
#: each with its job's lock, which it keeps until the end is recorded (`land`): a
#: free job lock is a run that ended or died, in any process. So an end is lost
#: only when its process exits before one write of it succeeds: its own finish,
#: the next run of any job in the process, a tick, the page's poll of a run, the
#: server's stop.
_UNRECORDED: dict[Path, dict[int, tuple[dict[str, object], ExitStack]]] = {}


def finish(
    db_path: Path, run_id: int, *, status: RunStatus, detail: str,
    cause: Cause | None, release: bool, lock: ExitStack,
) -> None:
    """Stamp the terminal state onto the claim row, its detail capped at
    `DETAIL_CAP`, in one write with every other end this process holds (`land`),
    so the fault a lost end recorded clears only once none is held. Takes the
    job's `lock` from the caller and lets go of it once the end is recorded.

    `release` gives the instant back, so the partial unique index lets a retry
    claim the same instant. See `runner._gives_back`.
    """
    _UNRECORDED.setdefault(db_path, {})[run_id] = ({
        "at": clock.stamp(), "status": status, "detail": kept(detail), "cause": cause,
        "release": int(release)}, lock.pop_all())
    land(db_path)


def land(db_path: Path) -> None:
    """Record each end this process holds (`_UNRECORDED`) in the journal at
    `db_path`, as its run ended, prune each one's job and let go of its lock.
    Ends the write cannot record stay held, their locks with them, and the error
    is the `Fault.FINISH`."""
    held = _UNRECORDED.get(db_path)
    if not held:
        return
    landing = dict(held)
    try:
        with recording(db_path) as conn:
            for run_id, (end, _) in landing.items():
                _end(conn, "id = :id", {"id": run_id, **end}, _FINISHED)
                row = conn.execute("SELECT job FROM job_runs WHERE id = ?",
                                   (run_id,)).fetchone()
                if row is not None:
                    prune_runs(conn, str(row["job"]))
            _landed(conn, Fault.FINISH)
    except (sqlite3.Error, Refused) as exc:
        # RECORDED, NOT RAISED. Bookkeeping must not fail the work it describes:
        # that would make the observability break the thing it observes.
        log.warning("could not finish run %s: %s", ", ".join(map(str, landing)), exc)
        fault(db_path, Fault.FINISH, exc)
        return
    for run_id in landing:
        if (entry := held.pop(run_id, None)) is not None:
            entry[1].close()


#: What a run whose process died says, where it said nothing itself.
_DIED = "the process died before finishing"

#: A `running` row of a process that died, as it is resolved, column by column:
#: what `_interrupt` writes, and what `as_found` reads before anything has. No
#: `finished_at`, since nothing saw it end: the moment it is found is a tick's,
#: or after a sleep the wake's.
_INTERRUPTED = {"status": ":interrupted", "detail": "COALESCE(detail, :died)"}


def _interrupting(job: str) -> dict[str, str]:
    return {"job": job, "running": RunStatus.RUNNING, "interrupted": RunStatus.INTERRUPTED,
            "died": _DIED}


def _interrupt(conn: sqlite3.Connection, job: str) -> None:
    _end(conn, "job = :job", _interrupting(job), _INTERRUPTED)


def as_found(home: Home, history: History) -> History:
    """`history` as the ledger will record it, whether or not a tick, a claim or a
    land has yet: a read, so a server with no scheduler reads its runs right while
    writing nothing. A run whose end this process holds reads as that end
    (`finish`). Any other `running` row is as read while its job's lock is held, as
    it is while the run is in flight, and otherwise read again under that lock as
    `_interrupt` leaves it (`interrupted_runs`). Again, because a run may have
    ended and let go of the lock since `history` was read. So the only run it reads
    as died is one whose process exited before it recorded the run's end."""
    run = history.newest
    if run is None or not run.in_flight:
        return history
    if (held := _UNRECORDED.get(home.journal, {}).get(run.id)) is not None:
        return _read_as(home, run.job, "id = :id", {"id": run.id, **held[0]}, _FINISHED)
    try:
        with locked(home.job_lock(run.job), timeout_s=0):
            return _read_as(home, run.job, "job = :job", {}, _INTERRUPTED)
    except (LockTimeout, OSError):
        return history


def _read_as(home: Home, job: str, where: str, params: Mapping[str, object],
             columns: Mapping[str, str]) -> History:
    """`job`'s `History`, its runs read as `_end(where, columns)` would leave them."""
    found = ", ".join(
        f"CASE WHEN {where} AND status = :running THEN {columns[column]} ELSE {column} END"
        f" AS {column}" if column in columns else column for column in _RUN_COLUMNS)
    with read(home.journal) as conn:
        rows = conn.execute(f"SELECT {found} FROM job_runs WHERE job = :job ORDER BY id",
                            {**_interrupting(job), **params}).fetchall()
    return _folded(rows) if rows else NEVER_RAN


def interrupted_runs(home: Home) -> None:
    """Resolve `running` rows whose process is gone.

    THE KERNEL ANSWERS THIS, NOT A HEURISTIC. A `running` row whose per-job
    file lock can be acquired has no live holder: OS locks release on process death,
    including `SIGKILL`, so there is no PID to check, no timeout to tune, and the
    answer is correct across laptop sleep, where every staleness rule is wrong
    because `monotonic` excludes the time asleep (`scheduler` has the
    measurement).

    Run at every scheduler tick and at the page's poll of a run it follows
    (`web._job_status`), not by the payload, which reads a dead run as ended
    without writing (`as_found`); a server with no scheduler records it at the
    job's next claim (`claim`).

    One sub-millisecond lock attempt per job with a `running` row. `LOCK_NB`
    never waits, so a job that IS running costs one failed syscall and keeps its
    row.

    The ends this process has not recorded are recorded first (`land`). One that
    still cannot be keeps its job's lock, so its run is left running, not dead.
    With none held, their fault (`Fault.FINISH`) is cleared here too, since a land
    that failed while another recorded every end writes it after theirs cleared it.
    """
    land(home.journal)
    with open_journal(home.journal) as conn:
        stale = [
            str(row["job"]) for row in conn.execute(
                "SELECT DISTINCT job FROM job_runs WHERE status = ?",
                (RunStatus.RUNNING,))
        ]
        recorded = {d.fact for d in degraded(conn)}
    clean = True
    for name in stale:
        try:
            # Acquired, so nothing holds it: the runner is gone. Resolved while
            # held, so a runner taking the job next cannot claim in between.
            with locked(home.job_lock(name), timeout_s=0), \
                    recording(home.journal) as conn:
                _interrupt(conn, name)
        except LockTimeout:
            continue          # genuinely running
        except OSError as exc:
            # An unreadable lock directory must not stop the tick.
            log.warning("could not probe %s's lock: %s", name, exc)
        except (sqlite3.Error, Refused) as exc:
            log.warning("could not resolve %s's interrupted run: %s", name, exc)
            fault(home.journal, Fault.ABANDONED, exc)
            clean = False
    cleared = [fact for fact, over in ((Fault.ABANDONED, clean),
                                       (Fault.FINISH, not _UNRECORDED.get(home.journal)))
               if over and fact in recorded]
    if cleared:
        try:
            with recording(home.journal) as conn:
                for fact in cleared:
                    _landed(conn, fact)
        except (sqlite3.Error, Refused) as exc:
            log.warning("could not clear the %s fault: %s", " and ".join(cleared), exc)
