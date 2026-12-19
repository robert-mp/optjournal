"""The run ledger: what gets recorded, and what a green status is allowed to mean.

A scheduler that reads `ok` for a run that collected nothing looks healthy while
the journal stops growing. So the tests here are mostly about the DISTINCTIONS:
`ok` when work landed, `nothing` when a run was legitimately empty, `failed` when
it broke.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path

import pytest
from conftest import ROOT, add_run, connect_migrated, home_of, journal_path

from optjournal import jobs, ledger, runner, scheduler
from optjournal.config import FETCH_LOCK, FETCH_STATE, HOME_ENV, Home
from optjournal.ledger import RUN_HISTORY, prune_runs
from optjournal.outcome import Cause
from optjournal.sync import HistoryResult

#: A scheduler's start later than every instant these tests ask about, so none is
#: one it watched arrive and a job with no runs waits for its next natural slot.
_LATER = datetime(2100, 1, 1, tzinfo=UTC)
_LATER_S = int(_LATER.timestamp())


def _pass(conn, ctx, now: datetime, **given) -> list[str]:
    """The jobs one pass of the scheduler at `now` starts, as its loop makes one:
    from a start later than any instant asked about (`_LATER`), after no sleep,
    with nothing requested, unless `given` says otherwise."""
    return scheduler.reconcile(conn, ctx=ctx, now=now, **{
        "since": _LATER, "slept": False, "requested": frozenset(), **given}).started


@pytest.fixture()
def conn(tmp_path) -> sqlite3.Connection:
    return connect_migrated(tmp_path / "j.db")


def _failures(conn, job: str) -> int:
    from optjournal.ledger import NEVER_RAN, fold

    return fold(conn).get(job, NEVER_RAN).failures


def _failing(conn, job: str, n: int) -> None:
    """`n` failed runs of `job` ending at 11:00, as a job backing off leaves them."""
    at = "2026-08-11T11:00:00+00:00"
    conn.executemany(
        "INSERT INTO job_runs (job, started_at, finished_at, status, detail)"
        " VALUES (?, ?, ?, 'failed', 'boom')", [(job, at, at)] * n)
    conn.commit()


def test_only_the_ledger_reads_or_writes_its_tables():
    """`ledger` is the run ledger's one reader and writer, so a column or a stamp
    format is read in one module; `db` only creates and migrates the tables."""
    import re

    touching = {path.name for path in (ROOT / "src" / "optjournal").glob("*.py")
                if re.search(r"\b(FROM|INTO|UPDATE)\s+job_(runs|heartbeat|faults)\b",
                             path.read_text(encoding="utf-8"))}
    assert touching == {"db.py", "ledger.py"}, touching


def test_a_run_stamped_without_an_offset_is_read_as_utc_and_a_bad_stamp_is_skipped(conn):
    """Every stamp `jobs` writes carries its offset, but a row a migration or a test
    hand-inserts may not, and a stamp that does not parse must not kill the tick."""
    from optjournal.ledger import fold

    conn.executemany("INSERT INTO job_runs (job, started_at, finished_at, status)"
                     " VALUES ('market', ?, ?, 'ok')",
                     [("2026-10-21T17:00:00", "2026-10-21T17:00:30"), ("x", "not a stamp")])
    conn.commit()
    assert fold(conn)["market"].last_run == int(
        datetime(2026, 10, 21, 17, 0, 30, tzinfo=UTC).timestamp())


def test_consecutive_failures_counts_consecutively(conn):
    """"Consecutive" has to mean consecutive, or a backoff never recovers.

    The count is what stops a job retrying against a rate-limited endpoint. If a
    success did not reset it, a job that failed twice in March would still be
    backing off in August.
    """
    add_run(conn, "sync", status="failed", detail="boom")
    add_run(conn, "sync", status="failed", detail="boom again")
    assert _failures(conn, "sync") == 2

    add_run(conn, "sync", status="ok", detail="2 new trades")
    assert _failures(conn, "sync") == 0, (
        "a success must reset the count, or a transient failure backs off forever"
    )


def test_a_nothing_run_also_resets_the_failure_count(conn):
    """`nothing` is a healthy outcome, so it clears a backoff too.

    A calendar fetch that was rate limited records `nothing`. The feed pushed
    back, nothing was lost, and the same week is served later. Treating that as a
    continuing failure would accumulate a backoff for a working system.
    """
    add_run(conn, "market", status="failed")
    add_run(conn, "market", status="nothing", detail="rate limited")
    assert _failures(conn, "market") == 0


def test_a_run_still_in_flight_and_an_interrupted_one_are_counted_as_the_fold_says(conn):
    """A run still `running` is neither a failure nor a recovery, so a backed-off
    job stays backed off while it retries; an `interrupted` one resets the count,
    as any outcome that is not a failure does."""
    for _ in range(3):
        add_run(conn, "sync", status="failed", detail="boom")
    conn.execute("INSERT INTO job_runs (job, started_at, status)"
                 " VALUES ('sync', '2026-10-01T12:00:00+00:00', 'running')")
    assert _failures(conn, "sync") == 3
    conn.execute("UPDATE job_runs SET status = 'interrupted' WHERE status = 'running'")
    assert _failures(conn, "sync") == 0


@pytest.mark.parametrize("status", ["running", "interrupted"])
def test_an_outcome_is_only_a_way_a_run_ends(status):
    """`running` and `interrupted` are the ledger's own: a job returning one would
    leave its row reading as still in flight, or as cut off by a dead process."""
    from optjournal.jobs import Outcome
    from optjournal.outcome import RunStatus

    with pytest.raises(ValueError, match="unknown status"):
        Outcome(RunStatus(status))


def test_a_ledger_failure_does_not_fail_the_work(conn, ctx, monkeypatch):
    """Bookkeeping must not break the thing it describes, nor wedge the database.

    A ledger write that raised would turn a successful `optjournal bars` into a
    non-zero exit, and a scheduled caller would then report a failure that did not
    happen, observability breaking the observed. So a database error finishing
    the run is logged and swallowed, and rolled back, because sqlite3 does NOT roll
    back on error, and a connection left in a transaction holds the write lock for the
    whole BUSY_TIMEOUT_MS.

    Simulated by dropping the table out from under the run, the bluntest possible
    version of "the write failed".
    """
    from optjournal.jobs import Outcome
    from optjournal.runner import run_job

    def work(_ctx):
        conn.execute("DROP TABLE job_runs")
        conn.commit()
        return Outcome("ok", "did the thing")

    _stub(monkeypatch, "market", work)
    outcome = run_job(jobs.job_by_name("market"), ctx=ctx)
    assert outcome.status == "ok", "a failed ledger write failed the work"
    probe = sqlite3.connect(ctx.home.journal, timeout=0)
    probe.execute("BEGIN IMMEDIATE")      # raises at once while a write lock is held
    probe.rollback()
    probe.close()


def test_a_finish_into_a_journal_a_newer_optjournal_stamped_meanwhile_is_logged(
        conn, ctx, monkeypatch, caplog):
    """A finish that cannot be written must not fail the work it describes, and a
    journal a newer optjournal stamped while the run worked is one it cannot
    write: refused, the refusal logged, the work's outcome returned, and the
    claim left `running`."""
    import logging

    from optjournal.db import SCHEMA_VERSION
    from optjournal.jobs import Outcome
    from optjournal.runner import run_job

    def work(_ctx):
        conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (?, 'later')",
                     (SCHEMA_VERSION + 1,))
        conn.commit()
        return Outcome("ok", "did the thing")

    _stub(monkeypatch, "market", work)
    with caplog.at_level(logging.WARNING, logger="optjournal.ledger"):
        outcome = run_job(jobs.job_by_name("market"), ctx=ctx)
    assert (outcome.status, outcome.detail) == ("ok", "did the thing")
    (run_id,) = conn.execute("SELECT id FROM job_runs WHERE job = 'market'").fetchone()
    assert (f"could not finish run {run_id}: this journal is at schema version "
            f"{SCHEMA_VERSION + 1}, newer than this optjournal") in caplog.text
    row = conn.execute("SELECT status, finished_at FROM job_runs WHERE id = ?",
                       (run_id,)).fetchone()
    assert (row["status"], row["finished_at"]) == ("running", None)


def _refusing(conn, table: str, verb: str, message: str) -> None:
    """The journal itself refuses every `verb` on `table`, as a full disk would."""
    conn.execute(f"CREATE TRIGGER refusing BEFORE {verb} ON {table}"
                 f" BEGIN SELECT RAISE(ABORT, '{message}'); END")
    conn.commit()


def _collection(conn) -> dict:
    from datetime import date

    from optjournal import clock
    from optjournal.collection import collection_status, jobs_data

    return collection_status(jobs_data(conn, home=home_of(conn), now=clock.now(), scheduled=True),
                             configured=True, demo=False, newest=date.today(),
                             today=date.today(), requested=False, remedy="Restart it.",
                             token_saved=None)


def test_a_finish_the_ledger_cannot_write_shows_in_the_collection_status(
        conn, ctx, monkeypatch):
    """A lost finish leaves its run `running`, so the page says so until a finish
    lands again."""
    from optjournal.jobs import Outcome
    from optjournal.runner import run_job

    _stub(monkeypatch, "market", lambda _x: Outcome("ok"))
    _refusing(conn, "job_runs", "UPDATE", "the disk is full")
    run_job(jobs.job_by_name("market"), ctx=ctx)
    got = _collection(conn)
    assert (got["state"], got["message"]) == (
        "attention", "Bitácora could not record how a run ended: the disk is full."), got

    conn.execute("DROP TRIGGER refusing")
    conn.commit()
    run_job(jobs.job_by_name("market"), ctx=ctx)
    assert _collection(conn)["state"] != "attention"


def test_a_pulse_with_no_scheduler_reads_a_held_end_as_the_run_ended(conn, ctx, monkeypatch):
    """With no scheduler, nothing records an end the journal refused until the next
    run or poll of a run. Until then the pulse reads the run as the end this process
    holds, so Sync is not held back for a run that is not running."""
    from optjournal.jobs import Outcome
    from optjournal.runner import run_job
    from optjournal.state import ServeConfig, pulse_state

    _stub(monkeypatch, "sync", lambda _x: Outcome("ok", "Synced: 1 new trade, 0 new cash rows."))
    _refusing(conn, "job_runs", "UPDATE", "database is locked")
    run_job(jobs.job_by_name("sync"), ctx=ctx)
    conn.execute("DROP TRIGGER refusing")
    conn.commit()
    try:
        got = pulse_state(ServeConfig(ctx.home, ctx.query_id, collector=None))["collection"]
        assert tuple(conn.execute("SELECT status FROM job_runs").fetchone()) == ("running",)
    finally:
        ledger.land(ctx.home.journal)
    assert (got["state"], got["message"], got["sync_held"]) == (
        "attention", "Bitácora could not record how a run ended: database is locked.",
        None), got


@pytest.mark.parametrize("then", ["tick", "claim"])
def test_a_run_whose_finish_met_a_lock_is_recorded_as_it_ended_while_its_process_lives(
        conn, ctx, monkeypatch, then):
    """A finish that cannot be written leaves the run's end with the process that
    ran it, which lives, so the next resolve of the journal's runs records it as
    the work ended: the next tick's, or the next claim of the job. Never as a
    process that died, which nothing did."""
    from optjournal.jobs import Outcome
    from optjournal.runner import run_job

    _stub(monkeypatch, "market", lambda _x: Outcome("ok", "Calendar refreshed."))
    _refusing(conn, "job_runs", "UPDATE", "database is locked")
    run_job(jobs.job_by_name("market"), ctx=ctx)
    conn.execute("DROP TRIGGER refusing")
    conn.commit()
    if then == "tick":
        ledger.interrupted_runs(ctx.home)
    else:
        run_job(jobs.job_by_name("market"), ctx=ctx)
    first = conn.execute("SELECT status, finished_at IS NOT NULL, detail FROM job_runs"
                         " ORDER BY id").fetchone()
    assert tuple(first) == ("ok", 1, "Calendar refreshed."), tuple(first)
    assert _collection(conn)["state"] != "attention"


def test_a_run_that_ends_well_records_the_ends_still_held_before_it_clears_the_fault(
        conn, ctx, monkeypatch):
    """A run that finishes while another's end is held writes that end too, so the
    fault clears only once no end is held, and the held run never reads as died."""
    from optjournal.jobs import Outcome
    from optjournal.runner import run_job

    def prices(_ctx):
        _refusing(conn, "job_runs", "UPDATE", "database is locked")
        run_job(jobs.job_by_name("market"), ctx=ctx)
        conn.execute("DROP TRIGGER refusing")
        conn.commit()
        return Outcome("ok", "Prices refreshed.")

    _stub(monkeypatch, "market", lambda _x: Outcome("ok", "Calendar refreshed."))
    _stub(monkeypatch, "bars_daily", prices)
    run_job(jobs.job_by_name("bars_daily"), ctx=ctx)
    assert [tuple(r) for r in conn.execute(
        "SELECT job, status, finished_at IS NOT NULL, detail FROM job_runs ORDER BY id")] == [
        ("bars_daily", "ok", 1, "Prices refreshed."), ("market", "ok", 1, "Calendar refreshed.")]
    assert _collection(conn)["state"] != "attention"


def test_an_end_the_journal_still_refuses_is_kept_and_its_run_never_read_as_died(
        conn, ctx, monkeypatch):
    """A tick whose landing of a lost end fails resolves no run of it as died, and
    the end is still there for the tick after, once the journal takes it."""
    from optjournal.jobs import Outcome
    from optjournal.runner import run_job

    def row() -> tuple:
        return tuple(conn.execute(
            "SELECT status, finished_at IS NOT NULL, detail FROM job_runs").fetchone())

    _stub(monkeypatch, "market", lambda _x: Outcome("ok", "Calendar refreshed."))
    _refusing(conn, "job_runs", "UPDATE", "database is locked")
    run_job(jobs.job_by_name("market"), ctx=ctx)
    conn.execute("DROP TRIGGER refusing")
    _refusing(conn, "job_faults", "DELETE", "database is locked")
    ledger.interrupted_runs(ctx.home)
    assert row() == ("running", 0, None)
    conn.execute("DROP TRIGGER refusing")
    conn.commit()
    ledger.interrupted_runs(ctx.home)
    assert row() == ("ok", 1, "Calendar refreshed.")


def test_a_tick_clears_the_finish_fault_once_no_end_is_held(conn, ctx, monkeypatch):
    """A land that fails while another lands every held end records its fault
    after theirs cleared it, so the fault outlives every end it was about. A tick
    that finds none held clears it, as it clears the fault of a run it could not
    resolve; while one is held, the fault stands."""
    from optjournal.jobs import Outcome
    from optjournal.runner import run_job

    def faults() -> list[str]:
        return [d.fact for d in ledger.degraded(conn)]

    _stub(monkeypatch, "market", lambda _x: Outcome("ok", "Calendar refreshed."))
    _refusing(conn, "job_runs", "UPDATE", "database is locked")
    run_job(jobs.job_by_name("market"), ctx=ctx)
    ledger.interrupted_runs(ctx.home)
    assert faults() == [ledger.Fault.FINISH]
    conn.execute("DROP TRIGGER refusing")
    conn.commit()
    ledger.interrupted_runs(ctx.home)
    ledger.fault(ctx.home.journal, ledger.Fault.FINISH, "database is locked")
    ledger.interrupted_runs(ctx.home)
    assert faults() == []


def test_a_lost_end_holds_its_jobs_lock_so_another_process_never_reads_its_run_as_died(
        conn, ctx, monkeypatch):
    """A free job lock is the kernel's word that a run is gone, so a run whose end
    is still held keeps its lock: another process's tick leaves its row to the
    process holding the end, which records it as the run ended."""
    import subprocess
    import sys

    from optjournal.jobs import Outcome
    from optjournal.runner import run_job

    def row() -> tuple:
        return tuple(conn.execute(
            "SELECT status, finished_at IS NOT NULL, detail FROM job_runs").fetchone())

    _stub(monkeypatch, "market", lambda _x: Outcome("ok", "Calendar refreshed."))
    _refusing(conn, "job_runs", "UPDATE", "database is locked")
    run_job(jobs.job_by_name("market"), ctx=ctx)
    conn.execute("DROP TRIGGER refusing")
    conn.commit()
    other = subprocess.run(
        [sys.executable, "-c", "import sys; from pathlib import Path;"
         " from optjournal import ledger; from optjournal.config import Home;"
         " ledger.interrupted_runs(Home(Path(sys.argv[1]), Path(sys.argv[2])))",
         str(ctx.home.journal), str(ctx.home.archive)],
        capture_output=True, text=True, encoding="utf-8", cwd=str(ROOT), timeout=60, check=False)
    assert other.returncode == 0, other.stderr
    assert row() == ("running", 0, None)
    ledger.interrupted_runs(ctx.home)
    assert row() == ("ok", 1, "Calendar refreshed.")


def test_a_run_that_has_ended_is_never_ended_again(conn):
    """A run leaves `running` once: a finish over a run already resolved as
    interrupted, or already finished, changes nothing."""
    from contextlib import ExitStack

    from optjournal.outcome import RunStatus

    db = journal_path(conn)
    gone = ledger.claim(db, "sync", fired_for=None, slept=False)
    ledger.interrupted_runs(home_of(conn))
    done = ledger.claim(db, "market", fired_for=None, slept=False)
    ledger.finish(db, done, status=RunStatus.OK, detail="first", cause=None, release=False,
                  lock=ExitStack())
    for run_id in (gone, done):
        ledger.finish(db, run_id, status=RunStatus.FAILED, detail="later", cause=None,
                      release=False, lock=ExitStack())
    assert [tuple(r) for r in conn.execute(
        "SELECT status, detail FROM job_runs ORDER BY id")] == [
        ("interrupted", "the process died before finishing"), ("ok", "first")]


def test_a_heartbeat_or_a_resolution_the_ledger_cannot_write_is_recorded_until_it_lands(
        conn, ctx):
    from optjournal import clock
    from optjournal.collection import jobs_data

    def facts() -> list[str]:
        return [d["fact"] for d in jobs_data(conn, home=home_of(conn), now=clock.now(),
                                             scheduled=True)["degraded"]]

    _refusing(conn, "job_heartbeat", "INSERT", "no space left")
    ledger.heartbeat(ctx.home.journal, now=datetime.now(UTC))
    assert facts() == ["heartbeat"]
    conn.execute("DROP TRIGGER refusing")
    ledger.heartbeat(ctx.home.journal, now=datetime.now(UTC))
    assert facts() == []

    _dead_run(conn, "bars_daily")
    _refusing(conn, "job_runs", "UPDATE", "no space left")
    ledger.interrupted_runs(ctx.home)
    assert facts() == ["abandoned"]
    conn.execute("DROP TRIGGER refusing")
    ledger.interrupted_runs(ctx.home)
    assert facts() == []


def test_every_ledger_fault_has_its_sentence():
    from optjournal.collection import DEGRADED_SAYS
    from optjournal.ledger import Fault

    assert set(DEGRADED_SAYS) == set(Fault)


def test_a_history_summary_carrying_ibkr_text_is_stored_capped(conn, ctx, monkeypatch):
    """The history import's summary ends with IBKR's own refusal, which no job
    body trims. The ledger caps every run's detail, so it is capped too."""
    from optjournal.flex import FlexError
    from optjournal.ledger import DETAIL_CAP

    said = "Flex API Error 1003: " + "Statement is not available. " * 40
    monkeypatch.setattr(jobs, "import_history", lambda **_k: HistoryResult(
        fetched=True, stop=FlexError(said), warnings=[],
        summary=f"1 year imported; stopped at 2023-08-04 to 2024-08-02 refused: {said}"))
    runner.run_job(jobs.job_by_name("history"), ctx=ctx)
    detail = conn.execute("SELECT detail FROM job_runs WHERE job = 'history'").fetchone()[0]
    assert len(detail) == DETAIL_CAP
    assert detail.startswith("1 year imported; stopped at 2023-08-04")


def test_history_is_pruned_but_the_newest_scheduled_run_survives(conn):
    """Pruning must not delete the row a reconciler reads to decide due-ness.

    The newest scheduled run is what says an instant was claimed. Without it, a
    busy job's history could roll over the only record that a scheduled instant
    was claimed, and the reconciler would either replay it or lose the schedule.
    """
    # One scheduled run, then enough manual runs to push it out of the window.
    add_run(conn, "confirm", status="ok", fired_for=1786310000)
    for _ in range(RUN_HISTORY + 20):
        add_run(conn, "confirm", status="nothing")
    prune_runs(conn, "confirm")

    total = conn.execute(
        "SELECT COUNT(*) FROM job_runs WHERE job = 'confirm'").fetchone()[0]
    assert total <= RUN_HISTORY + 1, f"history grew unbounded: {total} rows"

    survived = conn.execute(
        "SELECT COUNT(*) FROM job_runs WHERE job = 'confirm'"
        " AND fired_for = 1786310000").fetchone()[0]
    assert survived == 1, "pruning deleted the newest scheduled run"


def test_pruning_one_job_leaves_another_alone(conn):
    """The prune is per job, so a chatty job cannot evict a quiet one's history."""
    add_run(conn, "sync", status="ok")
    for _ in range(RUN_HISTORY + 5):
        add_run(conn, "confirm", status="nothing")
    prune_runs(conn, "confirm")
    assert conn.execute(
        "SELECT COUNT(*) FROM job_runs WHERE job = 'sync'").fetchone()[0] == 1


def test_prune_is_safe_on_a_job_with_no_runs(conn):
    add_run(conn, "confirm", status="ok")
    prune_runs(conn, "sync")
    assert [r["job"] for r in conn.execute("SELECT job FROM job_runs")] == ["confirm"]


# ---------------------------------------------------------------------------
# The registry.
#
# THE REGISTRY BEING CODE IS THE POINT. Every job is declared, versioned and
# tested here, so none can live only in a hand-typed side channel. Every test
# below is one such a channel could not have.
# ---------------------------------------------------------------------------


def test_the_history_import_is_due_once_a_statement_exists_until_it_completes(
    monkeypatch,
):
    """Every new journal wants the years before its first statement, so the
    import runs by itself, once. Not before a statement exists (it would ask
    again for the first sync's year), not again once done, a day between failed
    attempts, a busy run retried soon, and nothing once backed off."""
    from optjournal.ledger import FAILURE_BACKOFF, History
    from optjournal.runner import ONCE_RETRY_S, RETRY_BROKER_AFTER_S, due_jobs

    monkeypatch.setattr(jobs, "JOBS", (jobs.job_by_name("history"),))
    now = datetime(2026, 10, 4, 15, 0, tzinfo=UTC)          # a Sunday
    epoch = int(now.timestamp())

    def due(history: History | None = None, *, has_statements: bool = True):
        ledger = {} if history is None else {"history": history}
        return [d.job.name for d in due_jobs(now, ledger, since=_LATER_S,
                                             has_statements=has_statements)]

    def asked(at: int, *, completed: bool = False) -> History:
        return History(completed=at if completed else None, last_run=at, attempts=(at,))

    assert due(has_statements=False) == [], "imported before any statement"
    assert due() == ["history"], "a journal with a statement never imported"
    assert due(asked(epoch - 10 * ONCE_RETRY_S, completed=True)) == [], "ran twice"
    assert due(asked(epoch - ONCE_RETRY_S + 60)) == []
    assert due(asked(epoch - ONCE_RETRY_S - 60)) == ["history"]
    busy = epoch - RETRY_BROKER_AFTER_S - 60                # asked nothing
    assert due(History(last_run=busy)) == ["history"], "a busy run cost a day"
    # But not on the next tick: a held lock or a sleeping keychain is still there
    # a minute later, and every tick would start another run against it.
    just_busy = epoch - RETRY_BROKER_AFTER_S + 60
    assert due(History(last_run=just_busy)) == [], "a busy run retried every tick"
    assert due(History(failures=FAILURE_BACKOFF)) == [], "retried while backed off"


def test_the_scheduler_runs_the_history_import_once_and_then_never_again(
    conn, ctx, monkeypatch
):
    """Through the real reconciler: one run, then nothing on the next tick."""
    from conftest import add_statement

    from optjournal.jobs import Outcome

    _stub(monkeypatch, "history", lambda _x: Outcome("ok", "imported 2 year(s)"))
    sunday = datetime(2026, 10, 4, 15, 0, tzinfo=UTC)
    # A same-day confirmation is no anchor: the import walks back from the oldest
    # ACTIVITY statement, and with none it would ask for the first sync's year.
    add_statement(conn, source_file="confirm-20261002.xml", sha256="c", kind="confirm")
    conn.commit()
    assert _pass(conn, ctx, sunday) == []
    add_statement(conn, source_file="activity-20261002.xml")
    conn.commit()
    assert _pass(conn, ctx, sunday) == ["history"]
    assert _pass(conn, ctx, sunday + timedelta(days=6)) == []


@pytest.mark.parametrize(("stop", "recorded", "again"), [
    ("busy", ("failed", "transient"), "next day"),
    ("unreachable", ("failed", "transient"), "next day"),
    ("lockout", ("failed", "throttled"), "next day"),
    ("lock", ("nothing", "busy"), "same day"),
    ("refused", ("ok", "refused"), "never"),
])
def test_a_history_import_stopped_by_a_passing_error_is_tried_again_and_a_refusal_is_not(
    conn, ctx, clock, monkeypatch, stop, recorded, again
):
    """A chunk's stop is read by its cause, as every job's is. One that clears by
    itself, such as IBKR's 1019 ("try again shortly"), is a failed run the
    schedule tries again a day later, so a year still owed is asked for. A held
    fetch lock asked nothing and is tried again soon without counting, and a
    refusal is final once years have landed."""
    from conftest import RAW_DIR, add_statement, as_real

    from optjournal import sync
    from optjournal.archive import newest_statement
    from optjournal.flex import (
        FetchLockTimeout,
        FetchResult,
        FlexBusy,
        FlexError,
        FlexLockout,
        FlexUnreachable,
    )

    raised = {
        "busy": FlexBusy("IBKR could not answer just now (error 1019)"),
        "unreachable": FlexUnreachable("URL Error: nodename nor servname provided"),
        "lockout": FlexLockout("Flex API Error 1025: too many requests, locked out"),
        "lock": FetchLockTimeout(),
        "refused": FlexError("Flex API Error 1003: Statement is not available."),
    }[stop]
    fetched = FetchResult(raw_path=as_real(newest_statement(RAW_DIR), ctx.home.root), raw_bytes=0)

    asked: list[str] = []

    def fetch(*_a, from_date, **_k):
        asked.append(from_date)
        if len(asked) % 2 == 0:
            raise raised
        return fetched

    monkeypatch.setattr(sync, "history_plan", lambda *_a, **_k: [
        ("20240802", "20250801"), ("20230804", "20240802")])
    monkeypatch.setattr(sync, "fetch", fetch)
    monkeypatch.setattr(sync, "PAUSE_S", 0)
    monkeypatch.setattr(jobs, "JOBS", (jobs.job_by_name("history"),))
    add_statement(conn, source_file="activity-20261002.xml")
    conn.commit()

    sunday = datetime(2026, 10, 4, 15, 0, tzinfo=UTC)
    clock["t"] = sunday
    assert _pass(conn, ctx, sunday) == ["history"]
    run = conn.execute("SELECT status, cause FROM job_runs").fetchone()
    assert (run["status"], run["cause"]) == recorded

    later = sunday + timedelta(seconds=runner.ONCE_RETRY_S - 60)
    assert _pass(conn, ctx, later) == (
        ["history"] if again == "same day" else []), "retried inside a day"
    next_day = sunday + timedelta(seconds=runner.ONCE_RETRY_S + 60)
    assert _pass(conn, ctx, next_day) == (
        [] if again == "never" else ["history"]), (
        "a refusal was asked again" if again == "never"
        else "a year IBKR only asked us to wait for was never asked again")


def test_a_catchup_window_is_bounded_and_only_ever_offers_the_latest_instant():
    """A week, so a laptop shut for days collects on its first tick, and never a
    backlog: only the most recent instant is ever offered.

    A daily schedule offers the MOST RECENT missed instant only (`last_instant`), and
    replay is prevented by the partial unique index on `(job, fired_for)`, so a
    wide window cannot spend two IBKR requests on one statement. The window only
    says how long a missed latest instant is still worth running.
    """
    from zoneinfo import ZoneInfo

    from optjournal.runner import CATCH_UP_S

    # Shut from Tuesday noon to the next Monday: only Saturday's slot is due.
    monday = datetime(2026, 8, 17, 9, 0, tzinfo=ZoneInfo("Europe/Dublin"))
    (found,) = [d for d in _due(monday) if d.job.name == "sync"]
    saturday = datetime(2026, 8, 15, 12, 0, tzinfo=ZoneInfo("Europe/Dublin"))
    assert found.fired_for == int(saturday.timestamp())
    assert monday - saturday < timedelta(seconds=CATCH_UP_S)


def _only_sync_and_bars(monkeypatch, runs, *, reverse=False) -> None:
    """The registry cut to the sync and the prices job, each running `runs`' stand-in."""
    import dataclasses

    registry = [job for job in jobs.JOBS if job.name in runs]
    monkeypatch.setattr(jobs, "JOBS", tuple(
        dataclasses.replace(job, run=runs[job.name])
        for job in (reversed(registry) if reverse else registry)))


def test_a_pass_runs_the_sync_before_the_prices_whatever_order_the_registry_declares(
        conn, ctx, monkeypatch):
    """A Monday's pass finds Saturday's instants of both open, and the hold is for
    the day's own sync, so the order inside the pass is what puts the sync first."""
    from zoneinfo import ZoneInfo

    ran: list[str] = []
    _only_sync_and_bars(monkeypatch, {
        name: (lambda _x, name=name: (ran.append(name), jobs.Outcome("ok", "done"))[1])
        for name in ("sync", "bars_daily")}, reverse=True)
    for job in ("sync", "bars_daily"):
        add_run(conn, job, status="ok", started_at="2026-08-11T12:00:00+00:00")
    monday = datetime(2026, 8, 17, 9, 0, tzinfo=ZoneInfo("Europe/Dublin"))
    assert _pass(conn, ctx, monday) == ["sync", "bars_daily"]
    assert ran == ["sync", "bars_daily"]


@pytest.mark.parametrize("stop", ["unconfigured", "no token"])
def test_a_sync_that_cannot_land_does_not_hold_the_prices_job(conn, ctx, monkeypatch, stop):
    """A journal with no query id, or no token, gets its prices: the sync keeps its
    claim, so the prices job runs on the pass after it."""
    from zoneinfo import ZoneInfo

    from optjournal import keychain

    ran: list[str] = []

    def sync(_ctx):
        ran.append("sync")
        raise (jobs.NotConfigured("no query id") if stop == "unconfigured"
               else keychain.TokenMissing("no token"))

    def bars(_ctx):
        ran.append("bars_daily")
        return jobs.Outcome("ok", "prices")

    _only_sync_and_bars(monkeypatch, {"sync": sync, "bars_daily": bars})
    for job in ("sync", "bars_daily"):
        add_run(conn, job, status="ok", started_at="2026-08-11T12:00:00+00:00")
    wake = datetime(2026, 8, 12, 14, 0, tzinfo=ZoneInfo("Europe/Dublin"))
    passes = [_pass(conn, ctx, wake + timedelta(minutes=m)) for m in (0, 1, 2)]
    assert (passes, ran) == ([["sync"], ["bars_daily"], []], ["sync", "bars_daily"])


def test_bars_daily_waits_for_a_sync_in_flight_elsewhere(conn):
    """A sync someone started by hand is still landing positions, so the prices
    job is not due until it has finished, and is due the tick after."""
    from zoneinfo import ZoneInfo

    for job in ("sync", "bars_daily"):
        add_run(conn, job, status="ok", started_at="2026-08-11T12:00:00+00:00")
    now = datetime(2026, 8, 12, 14, 0, tzinfo=ZoneInfo("Europe/Dublin"))
    instant = int(datetime(2026, 8, 12, 12, 0, tzinfo=ZoneInfo("Europe/Dublin")).timestamp())
    conn.execute("INSERT INTO job_runs (job, fired_for, started_at, status) VALUES"
                 " ('sync', ?, '2026-08-12T12:59:00+00:00', 'running')", (instant,))
    conn.commit()

    def due() -> list[str]:
        return [d.job.name for d in runner.due_jobs(now, ledger.fold(conn), since=_LATER_S,
                                                    has_statements=False)]

    assert "bars_daily" not in due()
    conn.execute("UPDATE job_runs SET status = 'ok',"
                 " finished_at = '2026-08-12T13:00:00+00:00' WHERE status = 'running'")
    conn.commit()
    assert "bars_daily" in due()


def test_bars_daily_waits_for_the_days_sync_to_land_not_only_to_end(
        conn, ctx, clock, monkeypatch):
    """A late wake's first pass finds noon's sync and 12:30's prices both open,
    and the network not up yet: the sync gives its instant back. Run then, the
    prices job would fetch yesterday's book and keep its claim, and nothing would
    fetch the bars of what the sync's retry lands until the next day. So it waits
    while the day's sync still owes a run, and runs on the pass after the retry
    lands."""
    import dataclasses
    from zoneinfo import ZoneInfo

    from optjournal import flex

    stops = [flex.FlexUnreachable("IBKR could not be reached")]
    ran: list[str] = []

    def sync(_ctx):
        ran.append("sync")
        if stops:
            raise stops.pop()
        return jobs.Outcome("ok", "synced")

    def bars(_ctx):
        ran.append("bars_daily")
        return jobs.Outcome("ok", "prices")

    monkeypatch.setattr(jobs, "JOBS", tuple(
        dataclasses.replace(job, run={"sync": sync, "bars_daily": bars}[job.name])
        for job in jobs.JOBS if job.name in ("sync", "bars_daily")))
    clock["t"] = datetime(2026, 8, 11, 12, 0, tzinfo=UTC)
    for job in ("sync", "bars_daily"):
        add_run(conn, job, status="ok")
    wake = datetime(2026, 8, 12, 14, 0, tzinfo=ZoneInfo("Europe/Dublin"))   # a Wednesday
    retry = wake + timedelta(seconds=runner.RETRY_BROKER_AFTER_S)
    passes = []
    for at in (wake, wake + timedelta(minutes=1), retry, retry + timedelta(minutes=1)):
        clock["t"] = at
        passes.append(_pass(conn, ctx, at))
    assert (passes, ran) == ([["sync"], [], ["sync"], ["bars_daily"]],
                             ["sync", "sync", "bars_daily"])


def test_a_requested_prices_job_waits_for_the_days_sync_to_land_as_a_due_one_does(
        conn, ctx, clock, monkeypatch):
    """A new journal's server started on a late wake asks for its first
    collection, and the network is not up yet: the sync gives the day's instant
    back. Run in the same pass, the prices job would fetch a book the sync did
    not bring and take 12:30's instant, so the year's positions would wait for
    their closes until the next sync day. So the request waits, as the schedule's
    run does, and runs on the pass after the sync's retry lands."""
    import time
    from zoneinfo import ZoneInfo

    from optjournal import flex

    stops = [flex.FlexUnreachable("IBKR could not be reached")]
    ran: list[str] = []

    def sync(_ctx):
        ran.append("sync")
        if stops:
            raise stops.pop()
        return jobs.Outcome("ok", "synced")

    def bars(_ctx):
        ran.append("bars_daily")
        return jobs.Outcome("ok", "prices")

    _only_sync_and_bars(monkeypatch, {"sync": sync, "bars_daily": bars})
    wake = datetime(2026, 8, 12, 14, 0, tzinfo=ZoneInfo("Europe/Dublin"))   # a Wednesday
    clock["t"] = wake
    assert runner.first_collection_wanted(ctx), "premise: the start asks for it"
    loop = scheduler.Scheduler(ctx=ctx, tick_s=0.05)
    loop.start()
    try:
        deadline = time.monotonic() + 10
        while loop.ticks < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        first = list(ran)
        clock["t"] = wake + timedelta(seconds=runner.RETRY_BROKER_AFTER_S)
        while len(ran) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        loop.stop()
    assert (first, ran) == (["sync"], ["sync", "sync", "bars_daily"])


def test_the_prices_job_waits_for_the_days_sync_only_while_a_run_of_it_is_owed():
    """Once the day's sync owes no retry (backed off, its one attempt made) or the
    day is over, the prices job runs on the book there is rather than lose its
    own instant."""
    from zoneinfo import ZoneInfo

    dublin = ZoneInfo("Europe/Dublin")
    noon = int(datetime(2026, 8, 12, 12, 0, tzinfo=dublin).timestamp())    # a Wednesday
    owed = {"given_back": {"sync": {noon}}, "last_try": {"sync": noon + 3600}}
    late = datetime(2026, 8, 12, 16, 0, tzinfo=dublin)
    assert "bars_daily" not in _names(_due(late, **owed)), "premise: a retry is owed"
    assert "bars_daily" in _names(_due(late, failures={"sync": ledger.FAILURE_BACKOFF},
                                       **owed))
    assert "bars_daily" in _names(_due(datetime(2026, 8, 13, 0, 30, tzinfo=dublin), **owed))


def test_each_job_says_when_it_runs_from_its_own_schedule():
    """The sentence the Settings list and every empty state print beside a job's
    label is read from its schedule, so a job rescheduled says so everywhere."""
    import dataclasses

    from optjournal.jobs import JOBS, Daily, schedule_says

    assert {job.label: schedule_says(job) for job in JOBS} == {
        "statement sync": "Tuesday to Saturday at 12:00 Dublin time",
        "trade confirmations": "every 25 minutes in the US session, and once after it",
        "daily prices": "Tuesday to Saturday at 12:30 Dublin time, after the statement sync",
        "economic calendar": "Monday to Friday at 11:00 Dublin time",
        "history import": "once, after the first statement lands",
    }
    sync = jobs.job_for(jobs.Role.SYNC)
    for weekdays, days in (((5, 1, 3), "Monday, Wednesday and Friday"),
                           ((6, 7), "Saturday and Sunday"), ((2,), "Tuesday")):
        moved = dataclasses.replace(sync, schedule=Daily(9, 5, weekdays, "Europe/Madrid"))
        assert schedule_says(moved) == f"{days} at 09:05 Madrid time"


# ---------------------------------------------------------------------------
# The runner, and the two hazards it guards, (a) and (b) below.
# ---------------------------------------------------------------------------


@pytest.fixture()
def ctx(tmp_path):
    """A Context whose archive is a scratch directory, never the real `raw/`."""
    from optjournal.jobs import Context

    return Context(Home(tmp_path / "j.db", tmp_path / "raw"), query_id="7000001")


def _stub(monkeypatch, name, outcome):
    """Point one registry entry's `run` at a stub, leaving the rest alone.

    Replaces the Job, frozen, with a copy (`dataclasses.replace`) in a
    replacement tuple, so the real registry is restored by monkeypatch and a test
    cannot leak a stub into another.
    """
    import dataclasses

    replaced = tuple(
        dataclasses.replace(job, run=outcome) if job.name == name else job
        for job in jobs.JOBS
    )
    monkeypatch.setattr(jobs, "JOBS", replaced)


def _only(monkeypatch, home, *names):
    """The registry cut to `names`, each stubbed to succeed, with a settings file
    of the test's own (the session's is shared, so a saved id would leak in)."""

    home.mkdir(exist_ok=True)
    monkeypatch.setenv(HOME_ENV, str(home))
    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    for name in names:
        _stub(monkeypatch, name, lambda _x: jobs.Outcome("ok", "done"))
    monkeypatch.setattr(jobs, "JOBS", tuple(j for j in jobs.JOBS if j.name in names))


def _wait_for_rows(conn, n, seconds=5.0):
    """Until `n` runs have FINISHED. A run's row is committed as 'running' before
    its work starts, so returning on the row alone would race the job on a slow
    runner."""
    import time

    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        rows = conn.execute("SELECT job, status FROM job_runs ORDER BY id").fetchall()
        if len(rows) >= n and all(r["status"] != "running" for r in rows):
            return rows
        time.sleep(0.05)
    return conn.execute("SELECT job, status FROM job_runs ORDER BY id").fetchall()


def test_a_request_runs_on_the_next_pass_not_at_the_end_of_the_tick(
    conn, tmp_path, monkeypatch, quiet_clock
):
    """A saved token must not wait out a 60 s tick to start collecting.

    The request lands AFTER the first tick, with the loop already waiting out its
    hour. One made before it would be taken by that tick whether or not anything
    wakes the loop, and the test would pass without the wake. The clock stands
    where the job is not due (`quiet_clock`), so the first tick is empty."""
    import time

    _only(monkeypatch, tmp_path / "home", "market")
    clock = scheduler.Scheduler(ctx=jobs.Context(Home(tmp_path / "j.db", tmp_path / "raw")),
                                tick_s=3600)
    clock.start()
    try:
        deadline = time.monotonic() + 5
        while clock.ticks < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        time.sleep(0.5)                  # an empty tick, finished and waiting
        assert _wait_for_rows(conn, 0) == [] and clock.ticks == 1
        clock.request(jobs.Role.CALENDAR)
        rows = _wait_for_rows(conn, 1)
    finally:
        clock.stop()
    assert [(r["job"], r["status"]) for r in rows] == [("market", "ok")]


def test_a_request_is_pending_from_the_ask_until_its_run_has_ended(tmp_path, monkeypatch,
                                                                  quiet_clock):
    """A save that asks for collection answers before the loop wakes, so the
    request reads as pending from the ask until the pass that took it has run
    it: a page that reads the collection status in between still follows it.
    The clock stands where the job is not due (`quiet_clock`), so it runs once."""
    import threading
    import time

    held, ran, seen = threading.Event(), threading.Event(), []

    def market(_ctx):
        seen.append(loop.requested)
        ran.set()
        held.wait()
        return jobs.Outcome("ok", "done")

    _only(monkeypatch, tmp_path / "home", "market")
    _stub(monkeypatch, "market", market)
    loop = scheduler.Scheduler(ctx=jobs.Context(Home(tmp_path / "j.db", tmp_path / "raw")),
                               tick_s=3600)
    asked = loop.requested
    loop.request(jobs.Role.CALENDAR)
    queued = loop.requested
    loop.start()
    try:
        ran.wait()
        held.set()
        # Until the pass that took it has run it: a request left pending after
        # that holds this wait to the suite's hang bound.
        while loop.requested:
            time.sleep(0.01)
    finally:
        held.set()
        loop.stop()
    assert (asked, queued, seen) == (False, True, [True])


def test_the_heartbeat_beats_while_a_job_runs(conn, tmp_path, monkeypatch, quiet_clock):
    """"The loop is alive" is stamped once a tick by a thread that runs no job, so
    a run that holds the loop for minutes (a year's statement, a history import)
    does not read as a dead scheduler while it works. The clock stands where the
    job is not due (`quiet_clock`) and moves only as the run holds the loop."""
    import time

    from optjournal import clock

    seen: dict[str, int | None] = {}

    def market(_ctx):
        journal = connect_migrated(tmp_path / "j.db")
        seen["started"] = int(clock.now().timestamp())
        quiet_clock["t"] += timedelta(seconds=3)
        deadline = time.monotonic() + 5
        while ((ledger.heartbeat_at(journal) or 0) < seen["started"] + 2
               and time.monotonic() < deadline):
            time.sleep(0.05)
        seen["beat"] = ledger.heartbeat_at(journal)
        journal.close()
        return jobs.Outcome("ok", "done")

    _only(monkeypatch, tmp_path / "home", "market")
    _stub(monkeypatch, "market", market)
    loop = scheduler.Scheduler(ctx=jobs.Context(Home(tmp_path / "j.db", tmp_path / "raw")),
                               tick_s=0.2)
    loop.start()
    try:
        loop.request(jobs.Role.CALENDAR)
        _wait_for_rows(conn, 1)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and "beat" not in seen:
            time.sleep(0.05)
    finally:
        loop.stop()
    assert (seen["beat"] or 0) >= (seen["started"] or 0) + 2, seen


@pytest.mark.parametrize("jump_s", [600, -3600], ids=["wake", "clock-set-back"])
def test_the_first_heartbeat_after_the_wall_clock_jumps_comes_at_once(
        conn, tmp_path, monkeypatch, jump_s):
    """The page judges the heartbeat on the wall clock, which runs on while the
    laptop sleeps and a wait does not (monotonic time excludes sleep here), so
    the loop beats once the wall clock is a tick past its last beat, not a
    waited tick later, and a scheduler woken after ten minutes reads alive at
    once rather than stalled for up to a minute. A wall clock set back an hour
    is a beat due at once as well, not an hour with none, and the scheduler
    reads alive throughout."""
    import time

    from optjournal import clock
    from optjournal.collection import jobs_data

    real_now, jumped = clock.now, [timedelta()]
    monkeypatch.setattr(clock, "now", lambda: real_now() + jumped[0])
    _only(monkeypatch, tmp_path / "home")
    loop = scheduler.Scheduler(ctx=jobs.Context(Home(tmp_path / "j.db", tmp_path / "raw")))
    loop.start()
    try:
        deadline = time.monotonic() + 5
        while ledger.heartbeat_at(conn) is None and time.monotonic() < deadline:
            time.sleep(0.05)
        jumped[0] = timedelta(seconds=jump_s)
        seen = [jobs_data(conn, home=home_of(conn), now=clock.now(), scheduled=True)]
        deadline = time.monotonic() + 5
        while not (seen[-1]["running"] and seen[-1]["heartbeat_age_s"] >= 0) \
                and time.monotonic() < deadline:
            time.sleep(0.05)
            seen.append(jobs_data(conn, home=home_of(conn), now=clock.now(), scheduled=True))
    finally:
        loop.stop()
    age = seen[-1]["heartbeat_age_s"]
    assert seen[-1]["running"] and 0 <= age <= 2, f"no beat since the jump: it is {age}s old"
    if jump_s < 0:
        assert all(s["running"] for s in seen), "stalled after the clock was set back"


def test_a_stop_outwaits_a_confirm_poll_whose_every_wait_runs_to_its_bound(
        tmp_path, monkeypatch):
    """A stopping server waits for its runs in flight (`scheduler.STOP_WAIT_S`),
    and the longest step a run takes between two checkpoints is a Flex fetch's.
    A stop arrives here as a confirm poll waits for the fetch lock, and the poll
    runs on a clock its waits move, each to its bound: the fetch lock, the fetch,
    and its claim, its unit and its finish waiting for the journal's write lock.
    It asks no live rate once the stop is set, however many currencies its fills
    are in, and stores every fill unconverted. A stop that waits less gives up on
    a run that still works."""
    import re
    from contextlib import contextmanager

    from conftest import FLEX_ACCEPTED, flex_error
    from test_confirms import CONFIRM_XML, _journal

    from optjournal import archive, db, flex, keychain, locks, net
    from optjournal.feeds import Feeds

    waited = [0.0]
    rated: list[str] = []
    asks = {"SendRequest": 0, "GetStatement": 0}
    runs = jobs.Runs()

    def wait(seconds: float) -> None:
        waited[0] += seconds

    def token() -> str:
        wait(keychain.KEYRING_TIMEOUT_S)
        return "tok"

    [fill] = re.findall(r"<TradeConfirm .*?/>", CONFIRM_XML, re.S)
    currencies = ("USD", "GBP", "CHF", "JPY", "SEK")
    reply = CONFIRM_XML.replace(fill, "".join(
        fill.replace('currency="USD"', f'currency="{ccy}"').replace("840", f"84{n}")
        .replace(".01.01", f".01.0{n}") for n, ccy in enumerate(currencies))).encode()

    def get(url: str, *, timeout_s: float, within_s: float | None = None, **_) -> bytes:
        wait(timeout_s if within_s is None else within_s)
        stage = url.split("?")[0].rsplit("/", 1)[-1]
        asks[stage] += 1
        if asks[stage] < flex.MAX_RETRIES:
            return flex_error("1019")
        return FLEX_ACCEPTED if stage == "SendRequest" else reply

    @contextmanager
    def locked(path: Path, *, timeout_s: float = locks.DEFAULT_TIMEOUT_S):
        if path.name == FETCH_LOCK:
            runs.stop.set()
        wait(timeout_s)
        yield

    def rate(currency: str, _base: str):
        rated.append(currency)
        wait(net.TIMEOUT_S)
        raise net.FetchError("timed out")

    monkeypatch.setattr(flex, "read_token", token)
    monkeypatch.setattr(flex, "get", get)
    monkeypatch.setattr(flex, "sleep", wait)
    monkeypatch.setattr(flex, "locked", locked)
    monkeypatch.setattr(archive, "locked", locked)
    journal = tmp_path / "j.db"
    _journal(journal).close()
    outcome = runner.run_job(jobs.job_for(jobs.Role.CONFIRMS), ctx=jobs.Context(
        Home(journal, tmp_path / "raw"), confirm_query_id="777", feeds=Feeds(fx=rate),
        runs=runs))
    assert rated == [], "a live rate was asked after the stop"
    assert (outcome.status, outcome.cause, outcome.value["new_trades"]) == (
        "ok", Cause.WARNINGS, len(currencies)), outcome
    writes = 3 * db.BUSY_TIMEOUT_MS / 1000
    step = waited[0] + writes + runner.STEP_MARGIN_S
    assert step <= scheduler.STOP_WAIT_S < step + 1, (waited[0], scheduler.STOP_WAIT_S)


def test_a_stop_ends_a_bars_run_before_its_next_window(conn, ctx):
    """Each window of the prices job is a request of its own, and a book can hold
    dozens, so the stop is read before each: once it is set the run asks for no
    more and ends stopped, and the window it stored stands."""
    import dataclasses

    from optjournal.barplan import bars_manifest
    from optjournal.feeds import Feeds
    from optjournal.marketdata import Bar

    now = datetime.now(UTC)
    assert len(bars_manifest(conn, now=now)) > 1, "premise: the run plans windows to stop between"
    asked: list[str] = []

    def bars(symbol: str, **_) -> list[Bar]:
        asked.append(symbol)
        ctx.runs.stop.set()
        return [Bar(ts=int(now.timestamp()) - 86400, open=1.0, close=2.0)]

    outcome = runner.run_job(jobs.job_for(jobs.Role.PRICES),
                             ctx=dataclasses.replace(ctx, feeds=Feeds(bars=bars)))
    assert len(asked) == 1, asked
    assert (outcome.status, outcome.cause) == ("nothing", Cause.STOPPED), outcome
    assert conn.execute("SELECT count(*) FROM price_bars").fetchone()[0] == 1


def test_a_stop_ends_a_history_import_at_its_next_checkpoint_and_waits_for_it(
    conn, ctx, monkeypatch,
):
    """Stopping the scheduler mid-import ends the run at the pause between two
    chunks, recorded, and `stop` returns once it has, so `serve` exits with no
    row left `running` for the next start to call interrupted."""
    import threading
    import time

    from conftest import RAW_DIR

    from optjournal import sync
    from optjournal.archive import newest_statement

    fetched = threading.Event()

    from optjournal.flex import FetchResult

    reply = FetchResult(raw_path=newest_statement(RAW_DIR), raw_bytes=0)

    def fetch(*_a, **_k):
        fetched.set()
        return reply

    monkeypatch.setattr(sync, "history_plan", lambda *_a, **_k: [
        ("20240802", "20250801"), ("20230804", "20240802")])
    monkeypatch.setattr(sync, "fetch", fetch)
    monkeypatch.setattr(jobs, "JOBS", tuple(
        job for job in jobs.JOBS if job.role is jobs.Role.HISTORY))
    loop = scheduler.Scheduler(ctx=ctx, tick_s=3600)
    loop.start()
    try:
        loop.request(jobs.Role.HISTORY)
        assert fetched.wait(10), "the import never asked for its first year"
        time.sleep(0.5)
    finally:
        started = time.monotonic()
        loop.stop()
    waited = time.monotonic() - started
    row = conn.execute("SELECT status, cause, detail FROM job_runs").fetchone()
    assert (row["status"], row["cause"]) == ("nothing", "stopped"), dict(row)
    assert "1 of 2 years fetched" in row["detail"], row["detail"]
    assert waited < 5, f"stop took {waited:.1f}s"


@pytest.mark.parametrize("asked", [True, False], ids=["requested", "due"])
def test_a_stop_during_a_pass_lets_its_job_finish_and_starts_no_other(
    conn, ctx, monkeypatch, asked,
):
    """A stop that arrives while one job of a pass runs is a checkpoint before the
    next: the job in flight finishes, and none after it starts, whether the pass
    was asked for or due."""
    import dataclasses
    from zoneinfo import ZoneInfo

    ran: list[str] = []

    def run(c: jobs.Context, name: str) -> jobs.Outcome:
        ran.append(name)
        c.runs.stop.set()
        return jobs.Outcome("ok", "done")

    monkeypatch.setattr(jobs, "JOBS", tuple(
        dataclasses.replace(job, run=lambda c, name=job.name: run(c, name))
        for job in jobs.JOBS if job.role in (jobs.Role.SYNC, jobs.Role.PRICES)))
    for job in ("sync", "bars_daily"):
        add_run(conn, job, status="ok", started_at="2026-08-11T12:00:00+00:00")
    now = datetime(2026, 8, 12, 14, 0, tzinfo=ZoneInfo("Europe/Dublin"))
    requested = frozenset({jobs.Role.SYNC, jobs.Role.PRICES}) if asked else frozenset()
    assert _pass(conn, ctx, now, requested=requested) == ["sync"]
    assert ran == ["sync"]


def test_a_job_the_demo_refuses_is_logged_as_its_refusal_and_not_run(conn, ctx, caplog):
    """The demo journal's IBKR jobs are refused before anything is claimed: the
    scheduler says so in one line, the refusal's own words, with no traceback,
    and starts nothing, as it does for a job already running."""
    import logging

    from conftest import add_statement

    from optjournal.synthetic import DEMO_ACCOUNT, DEMO_REFUSAL

    add_statement(conn, account_id=DEMO_ACCOUNT)
    conn.commit()
    with caplog.at_level(logging.INFO, logger="optjournal.scheduler"):
        started = _pass(conn, ctx, datetime.now(UTC), requested=frozenset({jobs.Role.SYNC}))
    said = [(r.levelname, r.getMessage(), r.exc_info) for r in caplog.records
            if r.getMessage().startswith("sync")]
    assert (started, said) == ([], [("INFO", "sync was requested", None),
                                    ("INFO", f"sync: {DEMO_REFUSAL}", None)])
    assert conn.execute("SELECT COUNT(*) FROM job_runs").fetchone()[0] == 0


@pytest.mark.parametrize("statement", [None, "activity-20261002.xml",
                                       "confirm-20261002.xml"])
def test_a_configured_journal_with_no_statement_collects_as_soon_as_it_starts(
    conn, ctx, tmp_path, monkeypatch, statement, quiet_clock
):
    """Set up from the CLI or the environment, or quit before the first sync
    finished: the first collection runs at start, in order. A journal that has
    an activity statement waits for its schedule; a same-day confirmation alone
    is one day of fills, not coverage, so that journal still collects. The clock
    stands where no job's instant is near (`quiet_clock`), so nothing else runs."""
    import time

    from conftest import add_statement


    has_statement = bool(statement and statement.startswith("activity-"))
    if statement:
        add_statement(conn, source_file=statement,
                      kind="activity" if has_statement else "confirm")
        conn.commit()
    first = [jobs.job_for(role).name for role in jobs.FIRST_COLLECTION]
    _only(monkeypatch, tmp_path / "home", *first)
    clock = scheduler.Scheduler(ctx=ctx, tick_s=3600)
    clock.start()
    try:
        rows = _wait_for_rows(conn, 3, seconds=1.0 if has_statement else 5.0)
        time.sleep(0.2)
    finally:
        clock.stop()
    expected = [] if has_statement else first
    assert [r["job"] for r in rows] == expected


def test_a_failing_first_sync_is_not_asked_again_on_every_start(
    conn, ctx, tmp_path, monkeypatch
):
    """The start-up collection runs on every start, so a mistyped query id
    (IBKR's 1014) would spend one request per restart: a crash respawn, an
    update, a reader restarting to fix it. A failing sync waits out
    `RETRY_BROKER_AFTER_S` between starts and stops at the backoff; a clean or
    interrupted one still collects at once."""

    _only(monkeypatch, tmp_path / "home", "sync")
    monkeypatch.setenv("OPTJOURNAL_QUERY_ID", "7000001")
    assert runner.first_collection_wanted(ctx), "a new journal waits for noon"

    def fail_then_age(minutes: int) -> bool:
        runner.run_job(jobs.job_by_name("sync"), ctx=ctx, fired_for=None)
        conn.execute("UPDATE job_runs SET started_at = datetime(started_at, ?),"
                     " finished_at = datetime(finished_at, ?)",
                     (f"-{minutes} minutes", f"-{minutes} minutes"))
        conn.commit()
        return runner.first_collection_wanted(ctx)

    # A run a minute ago that did not fail (a cooldown, a quit mid-fetch) is no
    # reason to wait: the journal still has no statement.
    _stub(monkeypatch, "sync", lambda _x: jobs.Outcome("nothing", "cooldown: 900s"))
    assert fail_then_age(1), "a sync that did not fail held the first collection back"
    _stub(monkeypatch, "sync", lambda _x: jobs.Outcome(
        "failed", "FlexError: Flex API Error 1014: Query is invalid."))
    assert not fail_then_age(1), "a failing sync asked again a minute later"
    wait = runner.RETRY_BROKER_AFTER_S // 60 + 1
    assert fail_then_age(wait), "a failing sync never asked again on a start"
    for _ in range(ledger.FAILURE_BACKOFF):
        fail_then_age(wait)
    assert not fail_then_age(wait), "a backed-off sync asked again on a start"


def test_a_token_refused_after_its_save_holds_the_first_collection_back(
        ctx, tmp_path, monkeypatch, clock):
    """A token saved after a first sync failed for want of one is the reader's
    answer, so its save starts the first collection again. Once a sync has
    refused that token, it is a failing sync like any other: the next start or
    save waits out `RETRY_BROKER_AFTER_S` rather than spending a request on it."""
    from optjournal import settings
    from optjournal.keychain import TokenRejected

    _only(monkeypatch, tmp_path / "home", "sync")
    clock["t"] = datetime(2026, 10, 21, 18, tzinfo=UTC)
    settings.token_stored(ctx.home)
    clock["t"] += timedelta(minutes=1)

    def refused(_ctx):
        raise TokenRejected("IBKR says your Flex token is expired")

    _stub(monkeypatch, "sync", refused)
    assert runner.run_job(jobs.job_by_name("sync"), ctx=ctx).cause is Cause.TOKEN_REJECTED
    assert not runner.first_collection_wanted(ctx), "a refused token asked IBKR again"


def test_a_requested_run_fills_the_latest_slot_so_it_does_not_run_twice(
    conn, ctx, tmp_path, monkeypatch, clock
):
    """Saved at 13:00 on a Tuesday: the request stands for today's noon, so the
    schedule does not fetch the same statement again a minute later."""
    from zoneinfo import ZoneInfo


    _only(monkeypatch, tmp_path / "home", "sync")
    dublin = ZoneInfo("Europe/Dublin")
    saved = datetime(2026, 9, 29, 13, 0, tzinfo=dublin)
    clock["t"] = saved
    assert _pass(conn, ctx, saved, requested=frozenset({"sync"})) == [
        "sync"]
    noon = datetime(2026, 9, 29, 12, 0, tzinfo=dublin)
    assert conn.execute("SELECT fired_for FROM job_runs").fetchone()[0] == int(
        noon.timestamp())
    assert _pass(conn, ctx, saved + timedelta(minutes=1)) == []
    # Saved AGAIN after that: the slot is taken, so this run claims nothing, like
    # a press of Sync, rather than claim noon twice and be refused by the index.
    again = saved + timedelta(minutes=30)
    clock["t"] = again
    assert _pass(conn, ctx, again, requested=frozenset({"sync"})) == [
        "sync"]
    assert [r[0] for r in conn.execute("SELECT fired_for FROM job_runs ORDER BY id")] == [
        int(noon.timestamp()), None]


def test_the_claim_row_is_committed_before_the_work_starts(conn, ctx, monkeypatch):
    """THE ordering decision in the runner.

    If the row were written on a terminal state instead, the window between "is
    this slot claimed?" and "this slot is claimed" would span the whole job. A
    SIGKILL mid-fetch would then leave no row AND no stamp, because `flex._record_fetch`
    runs only after a successful download, so the next reconcile would find the
    slot unclaimed and spend a SECOND IBKR request. Deterministically, with no
    concurrency involved.

    Asserted from INSIDE the work: the job's own `run` reads the database through a
    SEPARATE connection, which can only see a committed row. That is what makes
    this a test of the commit rather than of the insert.
    """
    from optjournal.db import connect
    from optjournal.jobs import Outcome
    from optjournal.runner import run_job

    seen = {}

    def work(_ctx):
        other = connect(ctx.home.journal)
        row = other.execute(
            "SELECT status, finished_at FROM job_runs WHERE job = 'market'"
        ).fetchone()
        seen["row"] = None if row is None else dict(row)
        other.close()
        return Outcome("ok", "did the thing")

    _stub(monkeypatch, "market", work)
    run_job(jobs.job_by_name("market"), ctx=ctx)

    assert seen["row"] is not None, (
        "another connection could not see the claim, so it was not committed "
        "before the work began -- a killed run would leave the slot unclaimed"
    )
    assert seen["row"]["status"] == "running"
    assert seen["row"]["finished_at"] is None, (
        "the claim was stamped finished before the work ran"
    )
    final = conn.execute(
        "SELECT status, detail, finished_at FROM job_runs WHERE job = 'market'"
    ).fetchone()
    assert (final["status"], final["detail"]) == ("ok", "did the thing")
    assert final["finished_at"], "the terminal state was never stamped"


def test_a_second_runner_is_refused_rather_than_queued(conn, ctx, monkeypatch):
    """`JobBusy`, not a wait. Two concurrent syncs would each spend a request.

    The lock is taken with `timeout_s=0` deliberately: every job here is idempotent
    and cheap to retry on the next tick, so refusing is better than queueing behind
    something that spends IBKR requests. The 409 names the run to watch.

    THE ELAPSED TIME IS PART OF THE ASSERTION, because `timeout_s=1` instead of 0
    still raises `JobBusy`, one second later. A refusal that takes a second is not
    a refusal, it is a queue with a short patience: the browser holds a
    connection, and a `sync` can take minutes (`flex.POLL_WORST_CASE_S`). Timed
    from the job lock's ask to its refusal, so the reads of the journal around
    it, which a busy runner slows, are not counted as a wait.
    """
    import contextlib
    import time

    from optjournal.jobs import Outcome
    from optjournal.locks import LockTimeout
    from optjournal.runner import JobBusy, run_job

    real_locked, refused_after = runner.locked, []

    @contextlib.contextmanager
    def timed(path, **kwargs):
        asked = time.monotonic()
        try:
            with real_locked(path, **kwargs):
                yield
        except LockTimeout:
            refused_after.append(time.monotonic() - asked)
            raise

    def reentrant(_ctx):
        # A second runner, in this process, as when the page presses Run twice.
        with pytest.raises(JobBusy) as caught:
            run_job(jobs.job_by_name("market"), ctx=ctx)
        assert caught.value.run_id is not None, (
            "a 409 must name the run already in flight, or the page has "
            "nothing to poll"
        )
        return Outcome("ok")

    monkeypatch.setattr(runner, "locked", timed)
    _stub(monkeypatch, "market", reentrant)
    run_job(jobs.job_by_name("market"), ctx=ctx)
    # 100ms is two `locks._POLL_S` intervals: generous enough not to be
    # flaky under load, tight enough that any real wait fails it.
    assert len(refused_after) == 1, refused_after
    assert refused_after[0] < 0.1, (
        f"the second runner WAITED {refused_after[0]:.2f}s before being refused, so "
        "the lock blocks and callers queue behind a job that can take "
        "minutes instead of getting an immediate 409"
    )
    assert conn.execute("SELECT COUNT(*) FROM job_runs").fetchone()[0] == 1, (
        "the refused runner still wrote a row"
    )


@pytest.mark.parametrize("interactive", [True, False])
def test_a_person_waits_behind_a_job_that_asks_ibkr_and_the_app_does_not(
    conn, ctx, monkeypatch, interactive,
):
    """Who asked decides the job lock's wait: a person at a terminal waits for
    the `sync` in flight to finish, as long as it can hold the lock, and the app is
    told busy at once. Both read `Context.interactive`, which the command line
    sets, so no caller passes a wait of its own."""
    import dataclasses
    import threading

    from optjournal import locks
    from optjournal.jobs import Outcome
    from optjournal.runner import JobBusy, run_job

    monkeypatch.setattr(runner, "STEP_S", 5)
    _stub(monkeypatch, "sync", lambda _ctx: Outcome("nothing", "cooldown"))
    held, release = threading.Event(), threading.Event()

    def other_run() -> None:
        with locks.locked(ctx.home.job_lock("sync"), timeout_s=0):
            held.set()
            release.wait(5)

    holder = threading.Thread(target=other_run)
    holder.start()
    held.wait(5)
    threading.Timer(0.3, release.set).start()
    asked = dataclasses.replace(ctx, interactive=interactive)
    try:
        if interactive:
            run_job(jobs.job_for(jobs.Role.SYNC), ctx=asked)
        else:
            with pytest.raises(JobBusy):
                run_job(jobs.job_for(jobs.Role.SYNC), ctx=asked)
    finally:
        release.set()
        holder.join()
    assert [r[0] for r in conn.execute("SELECT status FROM job_runs")] == (
        ["nothing"] if interactive else [])


@pytest.mark.parametrize("role", [jobs.Role.SYNC, jobs.Role.CONFIRMS])
def test_a_person_waits_for_the_job_lock_as_long_as_a_server_run_can_hold_it(
    ctx, monkeypatch, role,
):
    """A person's `optjournal sync` or `confirms` behind the server's run of the
    job waits for its lock at least as long as that run can hold it: the longest
    step a run takes, which a stopping server waits for too
    (`scheduler.STOP_WAIT_S`, measured against a run whose every wait runs to its
    bound above). Shorter, it gives up on a run that still works and says busy."""
    import dataclasses

    from optjournal.locks import LockTimeout

    waits: list[float] = []

    def locked(_path, *, timeout_s):
        waits.append(timeout_s)
        raise LockTimeout("held by the server's run")

    monkeypatch.setattr(runner, "locked", locked)
    with pytest.raises(runner.JobBusy):
        runner.run_job(jobs.job_for(role), ctx=dataclasses.replace(ctx, interactive=True))
    assert waits[0] >= scheduler.STOP_WAIT_S, (waits, scheduler.STOP_WAIT_S)


def test_a_refused_claim_is_rolled_back_and_does_not_wedge_the_database(conn, ctx):
    """(a) sqlite3 does NOT roll back on IntegrityError.

    Losing the race for a `fired_for` is a DESIGNED outcome (the partial unique
    index is what makes catch-up idempotent), so the loser must not leave the
    connection in a transaction holding the write lock. If it does, the scheduler
    wedges its own database by losing a race it exists to lose, and every other
    writer, the heartbeat included, waits the full BUSY_TIMEOUT_MS and fails with
    "database is locked".
    """
    from optjournal.runner import JobBusy, run_job

    instant = 1786310000
    conn.execute(
        "INSERT INTO job_runs (job, fired_for, started_at, status)"
        " VALUES ('market', ?, '2026-08-09T11:00:00+00:00', 'running')", (instant,))
    conn.commit()

    with pytest.raises(JobBusy):
        run_job(jobs.job_by_name("market"), ctx=ctx, fired_for=instant)
    # A real second writer proves the refused claim kept no write lock.
    from optjournal.db import connect
    other = connect(ctx.home.journal)
    other.execute("INSERT OR IGNORE INTO watchlist (symbol, note, added_at)"
                  " VALUES ('ZZZ', NULL, '2026-08-09')")
    other.commit()
    other.close()


def test_a_job_that_raises_is_recorded_failed_and_the_error_still_travels(
    conn, ctx, monkeypatch
):
    """Both halves. The ledger records the cause, and the error still reaches the
    caller, which words its own exit or reply from it. A runner that swallowed it
    would leave the caller believing the run merely returned nothing.
    """
    from optjournal.runner import run_job

    def boom(_ctx):
        raise RuntimeError("the keychain is locked")

    _stub(monkeypatch, "market", boom)
    with pytest.raises(RuntimeError, match="keychain"):
        run_job(jobs.job_by_name("market"), ctx=ctx)

    row = conn.execute("SELECT status, detail FROM job_runs").fetchone()
    assert row["status"] == "failed"
    assert "RuntimeError" in row["detail"] and "keychain" in row["detail"], (
        "the ledger must record the CAUSE, not just that something failed"
    )
    assert _failures(conn, "market") == 1


def test_a_lock_the_work_gave_up_on_is_a_failure_and_not_the_job_running(
    conn, ctx, monkeypatch
):
    """Only the job's own lock means another run has it. A lock its work waited
    out is the work failing, and the caller hears that, as the ledger does."""
    from optjournal.locks import LockTimeout
    from optjournal.runner import run_job

    wedged = LockTimeout("another process held settings.lock for more than 120s.")

    def waits(_ctx):
        raise wedged

    _stub(monkeypatch, "market", waits)
    with pytest.raises(LockTimeout) as raised:
        run_job(jobs.job_by_name("market"), ctx=ctx)

    assert raised.value is wedged
    row = conn.execute("SELECT status, cause FROM job_runs").fetchone()
    assert (row["status"], row["cause"]) == ("failed", None)


def test_a_sync_that_raises_mid_ingest_leaves_nothing_half_written(
    ctx, monkeypatch
):
    """The bookkeeping for a failed run must not commit the run's half-work.

    The failure is recorded on the ledger's own connection, and the statement's
    unit rolls back whole. Half a statement committed, `statements` row included,
    would make every sync of the same bytes short-circuit as "byte-identical,
    nothing to do", and the statement would stay half-ingested for good.

    Real ingest of the fixture statement, refused by the journal itself once the
    trades have landed: a trigger aborts the first cash row. Only the IBKR fetch
    is replaced, by the archived file.
    """
    import shutil

    from conftest import DEMO_STATEMENT

    from optjournal import sync
    from optjournal.db import connect
    from optjournal.flex import FetchResult
    from optjournal.runner import run_job

    raw = ctx.home.archive
    raw.mkdir(parents=True)
    statement = raw / DEMO_STATEMENT.name
    shutil.copy(DEMO_STATEMENT, statement)
    monkeypatch.setattr(sync, "fetch", lambda *_a, **_k: FetchResult(
        raw_path=statement, raw_bytes=statement.stat().st_size))

    def counts() -> dict[str, int]:
        other = connect(ctx.home.journal)
        try:
            return {table: other.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    for table in ("statements", "trades")}
        finally:
            other.close()

    conn = connect_migrated(ctx.home.journal)
    conn.execute("CREATE TRIGGER refused BEFORE INSERT ON cash_transactions"
                 " BEGIN SELECT RAISE(ABORT, 'a fault once the trades landed'); END")
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError):
        run_job(jobs.job_by_name("sync"), ctx=ctx)
    assert counts() == {"statements": 0, "trades": 0}, (
        "the failed run's bookkeeping committed a half-written ingest, so every "
        "retry will skip this statement as already ingested"
    )
    row = conn.execute("SELECT status, detail FROM job_runs").fetchone()
    assert row["status"] == "failed" and "IntegrityError" in row["detail"]

    # The retry, with the fault gone, ingests the whole statement.
    conn.execute("DROP TRIGGER refused")
    conn.commit()
    run_job(jobs.job_by_name("sync"), ctx=ctx)
    after = counts()
    assert after["statements"] == 1 and after["trades"] > 0
    conn.close()


def test_an_interrupted_run_is_resolved_by_the_kernel_not_by_a_timeout(conn, ctx):
    """(b) A `running` row whose file lock is free had its process killed.

    OS locks release on process death, including a forced kill, so this needs no
    PID, no heartbeat and no staleness threshold. It is correct across laptop sleep
    too, where every wall-clock rule is wrong, because `monotonic` excludes sleep
    on macOS.
    """
    from optjournal.ledger import interrupted_runs

    conn.execute(
        "INSERT INTO job_runs (job, started_at, status)"
        " VALUES ('bars_daily', '2026-08-09T14:00:00+00:00', 'running')")
    conn.commit()

    interrupted_runs(ctx.home)
    row = conn.execute("SELECT status, finished_at, detail FROM job_runs").fetchone()
    assert row["status"] == "interrupted"
    assert row["finished_at"] is None, "nothing saw an interrupted run end"
    assert row["detail"], "and must say why, or it reads as a mystery"


def _dead_run(conn, job: str) -> None:
    """A `running` row whose process is gone: nothing holds `job`'s lock."""
    conn.execute("INSERT INTO job_runs (job, started_at, status)"
                 " VALUES (?, '2026-08-09T14:00:00+00:00', 'running')", (job,))
    conn.commit()


def _statuses(conn) -> list[str]:
    return [r[0] for r in conn.execute("SELECT status FROM job_runs ORDER BY id")]


def test_a_dead_run_is_resolved_when_its_job_is_next_claimed(conn, ctx, monkeypatch):
    """Whoever claims the job next holds its lock, so every `running` row of it
    is dead, and a server with no scheduler resolves it there rather than on a
    page load."""
    from optjournal.jobs import Outcome
    from optjournal.runner import run_job

    _dead_run(conn, "market")
    _stub(monkeypatch, "market", lambda _x: Outcome("ok"))
    run_job(jobs.job_by_name("market"), ctx=ctx)
    assert _statuses(conn) == ["interrupted", "ok"]


def test_a_dead_run_is_resolved_at_the_next_tick_whatever_is_due(conn, ctx, monkeypatch):
    """The tick probes every job's lock, so a run whose process died reads as
    such before the tick decides what is due, and with no page open."""
    _dead_run(conn, "bars_daily")
    _registry(monkeypatch, "market")              # so no claim of bars_daily resolves it
    _pass(conn, ctx, datetime(2026, 8, 9, 20, 0, tzinfo=UTC))
    assert _statuses(conn)[0] == "interrupted"


def test_building_the_page_writes_nothing_to_the_ledger(populated, tmp_path):
    """The payload reads the ledger, so two tabs and the pulse cannot race a write."""
    from optjournal.jobs import Context
    from optjournal.state import ServeConfig, build_state, pulse_state

    home = Home(populated, tmp_path / "raw")
    conn = connect_migrated(populated)
    _dead_run(conn, "bars_daily")
    build_state(ServeConfig(home, query_id=None))
    pulse_state(ServeConfig(home, query_id=None,
                            collector=scheduler.Scheduler(ctx=Context(home), tick_s=3600)))
    assert _statuses(conn)[-1] == "running"


def test_a_run_that_is_genuinely_in_flight_keeps_its_row(conn, ctx, monkeypatch):
    """The other direction, or every live run would be declared dead at a tick.

    Probed from inside the work, while the runner holds the lock, which is
    exactly when a tick from another process happens.
    """
    from optjournal.jobs import Outcome
    from optjournal.ledger import interrupted_runs
    from optjournal.runner import run_job

    seen = {}

    def work(_ctx):
        interrupted_runs(ctx.home)
        seen["status"] = conn.execute(
            "SELECT status FROM job_runs").fetchone()["status"]
        return Outcome("ok")

    _stub(monkeypatch, "market", work)
    run_job(jobs.job_by_name("market"), ctx=ctx)
    assert seen["status"] == "running", (
        "a running job's row was resolved as interrupted while it was still "
        "holding its lock"
    )


def test_a_runner_that_takes_the_job_once_its_lock_is_probed_keeps_its_row(
        conn, ctx, monkeypatch):
    """A dead run is resolved while the probe still holds the job's lock, so a
    runner that takes the job the moment the probe lets go claims a row nothing
    then marks interrupted while it holds the lock."""
    from contextlib import ExitStack, contextmanager

    from optjournal import locks

    _dead_run(conn, "sync")
    probe, live = ledger.locked, {}

    @contextmanager
    def then_a_runner_takes_it(path, **kwargs):
        with probe(path, **kwargs):
            yield
        # As `runner.run_job` does: the job's lock, then its claim.
        held.enter_context(locks.locked(path, timeout_s=0))
        live["id"] = ledger.claim(ctx.home.journal, "sync", fired_for=None, slept=False)

    monkeypatch.setattr(ledger, "locked", then_a_runner_takes_it)
    with ExitStack() as held:
        ledger.interrupted_runs(ctx.home)
        seen = conn.execute("SELECT status FROM job_runs WHERE id = ?",
                            (live["id"],)).fetchone()["status"]
    assert seen == "running", "a run was marked interrupted while its runner held the lock"
    assert _statuses(conn) == ["interrupted", "running"]


def test_a_dead_run_in_a_journal_a_newer_optjournal_stamps_meanwhile_is_logged_and_left(
        conn, ctx, monkeypatch, caplog):
    """Resolving dead runs logs a write it cannot make and goes on, and a journal
    a newer optjournal stamps while a run's lock is probed is one it cannot
    write: refused, the refusal logged, and the run left `running`."""
    import logging

    from optjournal.db import SCHEMA_VERSION

    conn.execute(
        "INSERT INTO job_runs (job, started_at, status)"
        " VALUES ('bars_daily', '2026-08-09T14:00:00+00:00', 'running')")
    conn.commit()
    probe = ledger.locked

    def probed_as_a_newer_copy_opens_it(path, **kwargs):
        conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (?, 'later')",
                     (SCHEMA_VERSION + 1,))
        conn.commit()
        return probe(path, **kwargs)

    monkeypatch.setattr(ledger, "locked", probed_as_a_newer_copy_opens_it)
    with caplog.at_level(logging.WARNING, logger="optjournal.ledger"):
        ledger.interrupted_runs(ctx.home)
    assert ("could not resolve bars_daily's interrupted run: this journal is at schema "
            f"version {SCHEMA_VERSION + 1}, newer than this optjournal") in caplog.text
    assert conn.execute("SELECT status FROM job_runs").fetchone()["status"] == "running"


@pytest.mark.parametrize(("changed", "archived", "new", "summary", "status", "said"), [
    (True, 0, 3, "Synced: 3 new trades, 0 new cash rows.", "ok",
     "Synced: 3 new trades, 0 new cash rows."),
    (False, 0, 0, "Synced. Nothing new.", "nothing", "Synced. Nothing new."),
    (False, 1, 0, "Not fetched: the cooldown.", "ok",
     "Ingested 1 archived statement first. Not fetched: the cooldown."),
], ids=["changed", "unchanged", "archived"])
def test_the_sync_job_reads_the_result_it_was_handed(conn, ctx, monkeypatch, changed,
                                                     archived, new, summary, status, said):
    """The sync job runs the shared path, `sync_journal`, which owns the cooldown,
    the fetch lock and the stamp, and words its run from the reply: a change, or
    an archived statement its fold read though it brought nothing new, is `ok`,
    and anything else `nothing`, which is the distinction this ledger exists for
    (an empty run is not a success), and its note says what the fold read, then
    the fetch's sentence. Stubbed, because a real sync spends an IBKR request
    against a lockout budget."""

    folded = {"db": "journal.db", "unreadable": [], "totals": {}, "files": [
        {"source_file": "activity-x.xml", "already_ingested": False, "warnings": []},
    ]} if archived else None
    reply = {
        "changed": changed,
        "summary": summary,
        "new_trades": new,
        "new_cash": 0,
        "settled": 0,
        "folded": folded, "archived": archived, "reused_archive": False,
        # Present because the real reply carries them, and unread here.
        "new_trade_rows": [{"symbol": "SPY"}] * new,
        "warnings": [],
    }
    monkeypatch.setattr(jobs, "sync_journal", lambda **_: reply)

    runner.run_job(jobs.job_by_name("sync"), ctx=ctx)
    row = conn.execute("SELECT status, detail FROM job_runs").fetchone()
    assert row["status"] == status, (
        f"changed={changed}, archived={archived} must record {status!r}: an empty sync is not a "
        "success and a productive one is not silence"
    )
    assert row["detail"] == said, (
        "the ledger keeps what the page says of the run, the fold's clause and then the "
        "fetch's sentence, so a reply and a poll of its row say one thing"
    )


@pytest.fixture()
def no_stored_query_id(tmp_path, monkeypatch):
    """A settings home with no query id in it, and no id in the environment.

    The jobs resolve the id per run, so without this a developer who exported
    `$OPTJOURNAL_QUERY_ID` would turn the "nothing configured" tests into a real
    sync against the keyring and IBKR.
    """

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    monkeypatch.setenv(HOME_ENV, str(home))


def test_a_sync_with_no_credentials_reports_rather_than_raising(
    conn, tmp_path, no_stored_query_id
):
    """A journal serving an ingested archive with no query id is a supported state.

    It must record `failed` with a cause the page can show, not raise past the
    ledger. Otherwise the one job that spends an IBKR request is also the one
    whose misconfiguration leaves no trace.
    """
    from optjournal.jobs import Context
    from optjournal.runner import run_job

    bare = Context(Home(tmp_path / "j.db", tmp_path / "raw"))
    assert bare.query_id is None
    run_job(jobs.job_by_name("sync"), ctx=bare)
    row = conn.execute("SELECT status, detail FROM job_runs").fetchone()
    assert row["status"] == "failed"
    assert "query id" in row["detail"]


def test_a_sync_before_setup_does_not_back_off_the_first_collection(
    conn, tmp_path, no_stored_query_id, monkeypatch
):
    """A server started before onboarding records a failed `sync` for every
    scheduled weekday. Not configured is a failure with its own cause, which does
    not count toward backoff, so a reader who then sets the id from the command
    line or the environment and restarts gets the first collection rather than
    waiting for the next scheduled noon."""
    from optjournal.jobs import Context
    from optjournal.ledger import FAILURE_BACKOFF
    from optjournal.runner import run_job

    ctx = Context(Home(tmp_path / "j.db", tmp_path / "raw"))
    for _ in range(FAILURE_BACKOFF):
        run_job(jobs.job_by_name("sync"), ctx=ctx)
    rows = conn.execute("SELECT status, cause FROM job_runs").fetchall()
    assert {tuple(r) for r in rows} == {("failed", "not_configured")}

    monkeypatch.setenv("OPTJOURNAL_QUERY_ID", "7000001")
    assert runner.first_collection_wanted(ctx), (
        "the runs made before setup backed off the first collection")


@pytest.mark.parametrize("job", ["sync", "history"])
def test_a_query_id_saved_while_serving_reaches_the_next_run(
    tmp_path, no_stored_query_id, monkeypatch, job
):
    """The id is resolved per RUN, so saving it in Settings takes effect.

    A launcher install that onboards through Settings starts with no id, and every
    scheduled sync and Run press after the save uses the saved one, with no
    restart.
    """
    from optjournal import settings

    handed: list[str] = []

    def shared_path(*, query_id, **_kwargs):
        handed.append(query_id)
        if job == "sync":
            return {"changed": False, "summary": "stub", "new_trades": 0, "new_cash": 0,
                    "folded": None, "archived": 0, "reused_archive": False, "settled": 0,
                    "warnings": []}
        return HistoryResult(fetched=False, stop=None, warnings=[], summary="stub")

    monkeypatch.setattr(jobs, "sync_journal", shared_path)
    monkeypatch.setattr(jobs, "import_history", shared_path)
    ctx = jobs.Context(Home(tmp_path / "j.db", tmp_path / "raw"))

    runner.run_job(jobs.job_by_name(job), ctx=ctx)
    assert handed == [], "premise: nothing is configured yet, so nothing is fetched"

    settings.update(ctx.home, query_id="7000001")          # what POST /api/settings does
    runner.run_job(jobs.job_by_name(job), ctx=ctx)
    settings.update(ctx.home, query_id="1600000")
    runner.run_job(jobs.job_by_name(job), ctx=ctx)
    assert handed == ["7000001", "1600000"], (
        "the job used the id it was started with rather than the one saved since"
    )

    # An explicit override (`serve --query-id`) still wins over the stored one.
    explicit = jobs.Context(Home(tmp_path / "j.db", tmp_path / "raw"), query_id="1234567")
    runner.run_job(jobs.job_by_name(job), ctx=explicit)
    assert handed[-1] == "1234567"


def test_every_registered_job_is_in_the_payload_even_if_it_never_ran(conn):
    """The registry says what EXISTS, and the table only says what has HAPPENED.

    Read from the table alone, a job with no row would have no row on the page,
    no button and no way to start it.
    """
    from optjournal.collection import jobs_data
    from optjournal.jobs import JOBS

    # A journal with no runs.
    data = jobs_data(conn, home=home_of(conn), now=datetime.now(UTC), scheduled=True)
    assert conn.execute("SELECT COUNT(*) FROM job_runs").fetchone()[0] == 0, (
        "premise: nothing has ever run in this journal"
    )
    assert [row["job"] for row in data["jobs"]] == [job.name for job in JOBS], (
        "the payload omits registered jobs that have never run, so the page cannot "
        "offer a button for them"
    )
    for row in data["jobs"]:
        assert row["last_status"] is None, "a job that never ran has no status"
        assert row["consecutive_failures"] == 0
        assert row["last_run"] is None


def test_the_payload_says_which_jobs_spend_a_broker_request(conn):
    """So the page's confirm() reads the registry rather than holding a copy.

    A page-side list of which jobs touch IBKR is a second copy of a fact, and a
    second copy drifts, the same reason "USD high-impact" is decided server-side
    for the calendar. Get this wrong in the permissive direction and a dialogue
    stops appearing on the one run that spends a rate-limited request.
    """
    from optjournal.collection import jobs_data

    spends = {row["job"]: row["spends_request"]
              for row in jobs_data(conn, home=home_of(conn), now=datetime.now(UTC),
                                   scheduled=True)["jobs"]}
    assert spends["sync"] is True
    assert spends["confirm"] is True, (
        "the Trade Confirmation poll spends a request too, and the page has to say "
        "so -- it is the one that fires every half hour"
    )
    assert spends["history"] is True, "a history import spends up to five"
    spenders = ("sync", "confirm", "history")
    assert not any(v for k, v in spends.items() if k not in spenders), (
        f"a job other than sync, confirm and history claims to spend a broker "
        f"request: {spends}"
    )


def test_a_job_that_left_the_registry_keeps_its_history_and_is_marked(conn):
    """A journal can hold rows of a job no longer registered, such as `bars_audit`.

    Dropping them from the payload would make the panel that reports on collection
    health silently forget that the job ever ran, and a row that vanishes reads as
    "this never happened". So the history is kept, flagged `retired`, and offered
    no button, because pressing one would post a name the registry no longer
    knows, which the endpoint answers 400 to.
    """
    from optjournal.collection import jobs_data

    add_run(conn, "bars_audit", status="ok")

    rows = {row["job"]: row
            for row in jobs_data(conn, home=home_of(conn), now=datetime.now(UTC),
                                 scheduled=True)["jobs"]}
    assert "bars_audit" in rows, "a retired job's history vanished from the payload"
    assert rows["bars_audit"]["retired"] is True
    assert rows["bars_audit"]["spends_request"] is False
    # And a registered job never carries the flag, or every row would render as
    # unrunnable.
    assert "retired" not in rows["sync"]


def test_a_ledger_holding_bars_live_rows_still_reads_and_schedules(conn, ctx, monkeypatch):
    """A journal that ran the hourly option poll keeps its rows: runs, one still
    `running` from a process long gone, and failures. Every reader of the ledger
    has to get past them without running the job, reviving its backoff or letting
    it speak for the journal's collection state.
    """
    from datetime import date

    from optjournal.collection import collection_status, jobs_data

    conn.executemany(
        "INSERT INTO job_runs (job, started_at, finished_at, status, detail)"
        " VALUES ('bars_live', ?, ?, ?, ?)",
        [*[("2026-10-15T14:05:00+00:00", "2026-10-15T14:05:09+00:00", "failed",
            "URLError")] * 7,
         ("2026-10-15T15:05:00+00:00", None, "running", None)])
    conn.commit()

    ledger.interrupted_runs(ctx.home)
    assert [r[0] for r in conn.execute("SELECT DISTINCT status FROM job_runs")] == [
        "failed", "interrupted"]
    _registry(monkeypatch, *(job.name for job in jobs.JOBS))
    now = datetime(2026, 10, 21, 17, 0, tzinfo=UTC)               # 13:00 ET
    started = _pass(conn, ctx, now)
    assert started == ["confirm"], started
    ledger.heartbeat(ctx.home.journal, now=now)

    payload = jobs_data(conn, home=home_of(conn), now=now, scheduled=True)
    row = {r["job"]: r for r in payload["jobs"]}["bars_live"]
    assert (row["retired"], row["backed_off"], row["spends_request"]) == (
        True, False, False), row
    state = collection_status(payload, configured=True, demo=False,
                              newest=date(2026, 10, 20), today=date(2026, 10, 21),
                              requested=False, remedy="Restart it.", token_saved=None)
    assert state["state"] == "ok", state


# ---------------------------------------------------------------------------
# Due-ness.
#
# `due_jobs` is pure, so the whole catch-up and sleep policy is tested by passing a
# clock rather than by waiting for one. That is the point of the shape: a scheduler
# whose rules can only be observed by living through them is a scheduler nobody can
# change safely.
#
# THE STAKES, both directions. Too permissive spends real IBKR requests against a
# hard lockout budget. Too strict silently skips work nobody sees missing. So the
# boundary tests here are not optional garnish.
# ---------------------------------------------------------------------------

_ET = "America/New_York"


def _due(now, *, claimed=None, last_poll=None, last_try=None, failures=None,
         ever_ran=None, given_back=None, **kw):
    """`due_jobs` over a ledger described by job name: the instants `claimed`
    and `given_back`, the newest completed run (`last_poll`), the newest attempt
    (`last_try`) and the failure count, built into the `History` a ledger of
    such runs folds to.

    `ever_ran` defaults to EVERY job, because on an empty ledger only an instant
    after `since` may run, and `since` defaults to after every instant here: a
    test forgetting it would pass vacuously, asserting "not due" against a
    function that returns nothing for any input. The tests that want the rule ask
    for it explicitly.
    """
    from optjournal.jobs import JOBS
    from optjournal.ledger import History
    from optjournal.runner import due_jobs

    claimed, polls = claimed or {}, last_poll or {}
    tries, failures = last_try or {}, failures or {}
    ran = {job.name for job in JOBS} if ever_ran is None else set(ever_ran)
    ledger = {}
    for name in ran | set(claimed) | set(polls) | set(tries) | set(failures):
        attempts = tuple(sorted(
            {t for t in (polls.get(name), tries.get(name)) if t is not None}))
        ledger[name] = History(
            claimed=frozenset(claimed.get(name, ())),
            given_back=frozenset((given_back or {}).get(name, ())), completed=polls.get(name),
            last_run=max(attempts, default=None), attempts=attempts,
            failures=failures.get(name, 0))
    return due_jobs(now, ledger, **{"since": _LATER_S, "has_statements": False, **kw})


def _due_alone(monkeypatch, job, now):
    """`due_jobs` with `job` as the whole registry, a job that has run before."""
    monkeypatch.setattr(jobs, "JOBS", (job,))
    return runner.due_jobs(now, {job.name: ledger.History()},
                            since=_LATER_S, has_statements=False)


def _names(dues):
    return sorted(d.job.name for d in dues)


def test_an_empty_ledger_means_unknown_not_overdue():
    """THE SHARPEST FOOT-GUN IN DUE-NESS, and it is about recovery.

    `job_runs` lives in `journal.db`, which a `raw/` restore rebuilds from nothing,
    so a rebuilt journal has no recorded runs at all. Read as "everything is
    overdue", the first reconcile after a restore spends an IBKR request and a
    round of bar requests, unprompted, on a machine whose owner was already
    recovering from something.

    So a job with no history waits for its next natural slot. Asserted with the
    clock sitting AFTER every job's daily instant, which is exactly when the naive
    rule would fire all of them.
    """
    from zoneinfo import ZoneInfo

    # A Wednesday, 22:00 Dublin = 17:00 ET: past sync (12:00), bars_daily (12:30)
    # and market (11:00), and AFTER the US close so `confirm` is out of the
    # picture. At 18:00 Dublin (13:00 ET, mid-session) the live poll is correctly
    # due, as `test_the_live_poll_ignores_the_empty_ledger_rule_and_that_is_correct`
    # says.
    now = datetime(2026, 8, 12, 22, 0, tzinfo=ZoneInfo("Europe/Dublin"))
    assert _names(_due(now, ever_ran=set())) == [], (
        "a journal with no recorded runs treated every job as overdue -- a restore "
        "would spend an IBKR request and 24 bar requests unprompted"
    )
    # Started after every one of today's instants: still nothing to catch up on.
    started = int(now.replace(hour=21).timestamp())
    assert _names(_due(now, ever_ran=set(), since=started)) == []
    # And the control: with history, the same clock IS due. Without this the test
    # above passes against a function that returns nothing for every input.
    assert "sync" in _names(_due(now)), (
        "the fixture cannot distinguish the empty-ledger rule from a dead function"
    )


def test_a_fresh_journal_runs_each_job_at_its_first_instant_after_start():
    """"Waits for its next natural slot" has to END, at that slot, or a job with no
    history waits for a run only the reconciler could start, and never runs.

    The reference is when the process started watching: an instant after that is
    a slot it saw arrive, and one before it is a catch-up, which a restore must
    not do.
    """
    from zoneinfo import ZoneInfo

    dublin = ZoneInfo("Europe/Dublin")
    # Started Wednesday 10:00 Dublin, before market (11:00), sync (12:00) and
    # bars_daily (12:30); asked at 13:00, after all three.
    started = int(datetime(2026, 8, 12, 10, 0, tzinfo=dublin).timestamp())
    now = datetime(2026, 8, 12, 13, 0, tzinfo=dublin)
    assert _names(_due(now, ever_ran=set(), since=started)) == ["market", "sync"], (
        "a fresh journal did not run the slots it watched arrive"
    )
    # bars_daily's, once the sync it runs after has claimed today's.
    sync = int(now.replace(hour=12).timestamp())
    assert "bars_daily" in _names(_due(now, ever_ran={"sync"}, claimed={"sync": {sync}},
                                       since=started))
    # Started at 12:15: market and sync were before it, bars_daily after it.
    started = int(datetime(2026, 8, 12, 12, 15, tzinfo=dublin).timestamp())
    assert _names(_due(now, ever_ran=set(), since=started)) == ["bars_daily"]


def test_a_fresh_journal_gets_its_schedule_over_two_weeks(conn, ctx, clock, monkeypatch):
    """The same, end to end: a fresh journal ticked every half hour for two weeks,
    which lands a tick on each of the three jobs' instants, through `reconcile`
    and the ledger."""

    _registry(monkeypatch, "sync", "bars_daily", "market")
    start = datetime(2026, 10, 5, tzinfo=UTC)                  # Monday 00:00 UTC
    for minute in range(0, 14 * 24 * 60, 30):
        clock["t"] = start + timedelta(minutes=minute)
        _pass(conn, ctx, clock["t"], since=start)

    fires = dict(conn.execute(
        "SELECT job, COUNT(*) FROM job_runs WHERE fired_for IS NOT NULL GROUP BY job"))
    # Tuesday to Saturday for sync and bars_daily, Monday to Friday for market.
    assert fires == {"sync": 10, "bars_daily": 10, "market": 10}, fires


def test_a_job_with_no_history_runs_at_the_first_instant_after_the_loop_started(
        conn, clock, tmp_path, monkeypatch):
    """The loop's start is its one reference for a job that never ran: an
    instant after it is a slot the loop watched arrive, and one before it, here
    yesterday's 11:00, is a catch-up a restore must not do."""
    import time
    from zoneinfo import ZoneInfo

    _only(monkeypatch, tmp_path / "home", "market")         # 11:00 Dublin, weekdays
    started = datetime(2026, 8, 12, 10, 59, 30, tzinfo=ZoneInfo("Europe/Dublin"))
    clock["t"] = started
    loop = scheduler.Scheduler(ctx=jobs.Context(Home(tmp_path / "j.db", tmp_path / "raw")),
                               tick_s=0.05)
    loop.start()
    try:
        deadline = time.monotonic() + 10
        while loop.ticks < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert loop.ticks >= 3 and _wait_for_rows(conn, 0) == [], (
            "a slot from before the loop started ran as a catch-up")
        clock["t"] = started + timedelta(minutes=1)
        rows = _wait_for_rows(conn, 1)
    finally:
        loop.stop()
    assert [r["job"] for r in rows] == ["market"], "the slot the loop watched arrive never ran"
    assert conn.execute("SELECT fired_for FROM job_runs").fetchone()[0] == int(
        started.replace(hour=11, minute=0, second=0).timestamp())


def test_a_claimed_instant_is_not_due_again():
    """Idempotency is a database constraint, and this is the cheap check before it.

    The partial unique index on `(job, fired_for)` is the real guard (two
    reconcilers racing cannot both claim an instant), but re-deriving due-ness on
    every tick means a job already run would otherwise be attempted 60 times an
    hour, each attempt losing the race. `sync` losing that race 60 times is 60
    refused claims; winning it once too often is a spent IBKR request.
    """
    from zoneinfo import ZoneInfo

    # After the US close, so only instant-claiming jobs are in play: a WINDOW job
    # claims no instant at all and is braked by `last_poll` instead.
    now = datetime(2026, 8, 12, 22, 0, tzinfo=ZoneInfo("Europe/Dublin"))
    assert _due(now), "premise: something is due at this clock"
    claimed = {job.name: {runner.open_instant(job, now, frozenset())} for job in jobs.JOBS
               if isinstance(job.schedule, jobs.Daily)}
    assert _names(_due(now, claimed=claimed)) == [], (
        "an instant already recorded came back as due, so every tick would "
        "re-attempt work that has already happened"
    )


def test_due_ness_keys_on_recorded_not_on_succeeded(conn):
    """A FAILED run must not make the job due again on the next tick.

    Overruling the tempting rule ("no row with status ok"). A sync that fails for a
    real reason, such as a locked keychain, would then be due again 60 seconds
    later and stay due for its whole catch-up window, leaving the 900 s fetch
    cooldown as the only brake: four real IBKR requests an hour against a budget
    whose penalty is a lockout. The ledger folds a failed run's instant into the
    claimed ones as it folds a successful run's.

    `consecutive_failures` is what a human reads instead, and the page renders it.
    """
    from zoneinfo import ZoneInfo

    now = datetime(2026, 8, 12, 22, 0, tzinfo=ZoneInfo("Europe/Dublin"))
    instant = next(d.fired_for for d in _due(now) if d.job.name == "sync")
    add_run(conn, "sync", status="failed", detail="the keychain is locked", fired_for=instant)
    due = runner.due_jobs(now, ledger.fold(conn), since=_LATER_S, has_statements=False)
    assert "sync" not in _names(due), (
        "a failed run left the job due again, which turns one failure into a "
        "retry loop against a rate-limited endpoint"
    )


def test_a_job_too_far_behind_is_not_caught_up(monkeypatch):
    """The catch-up window is a bound, not a suggestion.

    Every daily job here fires more often than its window, so the bound is
    exercised on a weekly job under a narrower window: one instant older than
    the window is not run.
    """
    import dataclasses
    from zoneinfo import ZoneInfo

    from optjournal.jobs import Daily, job_by_name

    monkeypatch.setattr(runner, "CATCH_UP_S", 12 * 3600)
    weekly = dataclasses.replace(job_by_name("market"), schedule=Daily(
        11, 0, (3,), "Europe/Dublin"))
    noon = datetime(2026, 8, 12, 11, 0, tzinfo=ZoneInfo("Europe/Dublin"))   # a Wed

    def due(at):
        return _due_alone(monkeypatch, weekly, at)

    window = timedelta(hours=12)
    assert due(noon + window - timedelta(seconds=60)), (
        "a job inside its window is not due")
    assert due(noon + window + timedelta(seconds=60)) == [], (
        "a job past its catch-up window was still caught up")


@pytest.mark.parametrize("day", [(2026, 1, 14), (2026, 8, 12)], ids=["EST", "EDT"])
def test_the_live_poll_opens_at_the_open_and_closes_ten_minutes_past_the_close(day):
    from zoneinfo import ZoneInfo

    et = ZoneInfo(_ET)
    tick = timedelta(seconds=1)
    opens = datetime(*day, 9, 30, tzinfo=et)
    closes = datetime(*day, 16, 10, tzinfo=et)
    assert [("confirm" in _names(_due(when))) for when in
            (opens - tick, opens, closes, closes + tick)] == [False, True, True, False]


def test_the_live_poll_waits_out_its_window_after_a_success():
    """Cumulative within a session, so one poll a window is enough.

    A 13:00 poll holds every fill since the open, which is what lets one predicate
    stand in for a row of slots, and what makes polling again four minutes later
    pure waste.
    """
    from zoneinfo import ZoneInfo

    from optjournal.jobs import job_by_name

    et = ZoneInfo(_ET)
    now = datetime(2026, 8, 12, 13, 0, tzinfo=et)
    window = job_by_name("confirm").schedule.every_s
    fresh = int(now.timestamp()) - (window - 60)
    stale = int(now.timestamp()) - (window + 60)
    assert "confirm" not in _names(_due(now, last_poll={"confirm": fresh})), (
        "the live poll fired again inside its own window"
    )
    assert "confirm" in _names(_due(now, last_poll={"confirm": stale})), (
        "the live poll stopped firing once its window had elapsed"
    )


def test_a_healthy_poll_is_logged_as_due_not_as_retrying(conn, ctx, monkeypatch, caplog,
                                                          clock):
    """A pass logs each due job by what is true of it, so a working `confirm` is
    logged as due, and not as retrying after failures because it spends an IBKR
    request."""
    import logging
    from zoneinfo import ZoneInfo

    from optjournal.jobs import Outcome, job_by_name

    now = datetime(2026, 8, 12, 13, 0, tzinfo=ZoneInfo(_ET))
    clock["t"] = now - timedelta(seconds=job_by_name("confirm").schedule.every_s + 100)
    add_run(conn, "confirm", status="ok", detail="1 new, 0 already known")
    _stub(monkeypatch, "confirm", lambda _ctx: Outcome("nothing", "polled"))
    with caplog.at_level(logging.INFO, logger="optjournal.scheduler"):
        assert _pass(conn, ctx, now) == ["confirm"]
    assert "confirm is due (in session, last attempt" in caplog.text, caplog.text
    assert "retrying" not in caplog.text, caplog.text


def test_a_sessions_last_confirm_attempt_ends_at_or_after_the_poll_windows_end():
    """A Trade Confirmation holds a fill 5 to 10 minutes after it is made, so a
    session's last confirm attempt must end at or after the poll window's end, ten
    minutes past the close, or its last fills, the 0DTE closes among them, wait for
    the next day's statement. On the scheduler's own spacing (its wait starts after
    the pass, so a tick that ran a poll comes `TICK_S` after the poll ends), from
    any first tick and with polls of 1 s to a minute, the last attempt ends at or
    after the window's end, no poll comes inside the confirm's cooldown after the
    one before, and at most one comes after the window. That one may come on a
    wake hours later, but never inside the cooldown after a hand run, on another
    day, or after a session nothing polled."""
    from zoneinfo import ZoneInfo

    from optjournal.clock import POLL_END_H, POLL_END_M
    from optjournal.ibkr import CONFIRM

    et = ZoneInfo(_ET)
    day = datetime(2026, 10, 21, tzinfo=et)                        # a Wednesday
    end = day.replace(hour=POLL_END_H, minute=POLL_END_M)

    def due(now, asked):
        return "confirm" in _names(_due(now, last_try={"confirm": asked}))

    short, cooled, twice = {}, [], []
    for first_s in range(0, CONFIRM.cadence_s + 120, 30):
        for run_s in (1, 5, 60):
            tick = day.replace(hour=9, minute=30) + timedelta(seconds=first_s)
            polls: list[tuple[datetime, int]] = []
            while tick.hour < 17:
                if due(tick, polls[-1][1] if polls else None):
                    polls.append((tick, int(tick.timestamp()) + run_s))
                    tick += timedelta(seconds=run_s)
                tick += timedelta(seconds=scheduler.TICK_S)
            if polls[-1][1] < end.timestamp():
                short[(first_s, run_s)] = f"{datetime.fromtimestamp(polls[-1][1], et):%H:%M:%S}"
            if any(b[0].timestamp() - a[1] < CONFIRM.cooldown_s for a, b in pairwise(polls)):
                cooled.append((first_s, run_s))
            if sum(t >= end for t, _ in polls) > 1:
                twice.append((first_s, run_s))
    assert short == {}, f"the session's last attempt ended before the window's end: {short}"
    assert (cooled, twice) == ([], [])

    def at(hour, minute, second=0, days=0):
        return day.replace(hour=hour, minute=minute, second=second) + timedelta(days=days)

    def ended(hour, minute, second=0, days=0):
        return int(at(hour, minute, second, days).timestamp())

    hand = ended(16, 5, 5)                                         # a hand run in the window
    assert not due(at(16, 15, 4), hand) and due(at(16, 45), hand)
    assert due(at(20, 0), ended(14, 0))                            # a wake hours later
    assert not due(at(16, 30), None)
    assert not due(at(16, 30), ended(15, 0, days=-1))              # an attempt yesterday
    assert not due(at(0, 30, days=1), ended(14, 0))                # past midnight
    assert not due(at(16, 30, days=3), ended(15, 0, days=3))       # a Saturday

    # A tail that failed is an attempt like any other: the fills wait for the statement.
    failed = {"last_poll": {"confirm": ended(15, 50)}, "last_try": {"confirm": ended(16, 15, 5)}}
    for later in (at(16, 45), at(20, 0)):
        assert "confirm" not in _names(_due(later, **failed))

    # The trading day is the Eastern one: a Friday 20:30 wake is already Saturday in UTC.
    friday = at(20, 30, days=2)
    assert friday.weekday() == 4
    assert due(friday.astimezone(UTC), ended(14, 0, days=2))


def test_the_live_poll_claims_no_instant():
    """`fired_for` is None for an in-session job, and that is load-bearing.

    The run stands for "this session, at whatever moment we woke", not for a
    scheduled minute. The partial unique index accepts repeated NULLs, which is
    exactly what lets one session be polled several times, while a daily job's
    instant is constrained to once.
    """
    from zoneinfo import ZoneInfo

    now = datetime(2026, 8, 12, 13, 0, tzinfo=ZoneInfo(_ET))
    from optjournal.jobs import job_by_name

    stale = int(now.timestamp()) - (job_by_name("confirm").schedule.every_s + 60)
    # BOTH branches of `_window_due`, no attempt recorded yet and one old enough
    # to have expired, because a defect in one is invisible to the other.
    for label, polls in (("no success yet", {}),
                         ("an expired success", {"confirm": stale})):
        live = next(d for d in _due(now, last_poll=polls)
                    if d.job.name == "confirm")
        assert live.fired_for is None, (
            f"with {label} the live poll claims a scheduled instant, so the unique "
            "index would let it run once per session instead of once per window"
        )


def test_the_repeated_hour_at_the_dst_fall_back_cannot_fire_twice(monkeypatch):
    """01:30 happens twice on the fall-back day, and it must claim ONE instant.

    Not hypothetical arithmetic: if the two occurrences produced different
    `fired_for` values, a job scheduled in that hour would run twice, and for
    `sync` that is two IBKR requests fetching the same statement.

    Ireland falls back at 02:00 on the last Sunday of October, so 2026-10-25.
    Checked on a job placed INSIDE the repeated hour rather than on the real
    registry, because no job here is scheduled at 01:30 today and the guard has to
    survive one being added.
    """
    import dataclasses
    from zoneinfo import ZoneInfo

    from optjournal.jobs import Daily, job_by_name

    dublin = ZoneInfo("Europe/Dublin")
    nightly = dataclasses.replace(job_by_name("market"), schedule=Daily(
        1, 30, (1, 2, 3, 4, 5, 6, 7), "Europe/Dublin"))
    # The same wall-clock time, before and after the fold.
    early = datetime(2026, 10, 25, 1, 30, tzinfo=dublin, fold=0)
    late = datetime(2026, 10, 25, 1, 30, tzinfo=dublin, fold=1)
    assert int(early.timestamp()) != int(late.timestamp()), (
        "premise: this really is a repeated hour on this platform"
    )

    stamps = set()
    for probe in (early, late, datetime(2026, 10, 25, 3, 0, tzinfo=dublin)):
        found = _due_alone(monkeypatch, nightly, probe)
        stamps |= {d.fired_for for d in found}
    assert len(stamps) == 1, (
        f"the repeated 01:30 produced {len(stamps)} distinct instants ({stamps}), "
        "so a job scheduled in it would fire twice -- two IBKR requests for one "
        "statement"
    )


def test_a_schedule_in_the_missing_spring_forward_hour_still_runs(monkeypatch):
    """01:30 does not exist on the spring-forward day. It must not be SKIPPED.

    Ireland springs forward at 01:00 on the last Sunday of March, so 2026-03-29 has
    no 01:30. `ZoneInfo` normalises a nonexistent local time rather than raising, so
    the job fires late that once, which is the right trade: running an hour late
    one day a year beats silently missing a day, and a missed session cannot be
    recollected at any price.
    """
    import dataclasses
    from zoneinfo import ZoneInfo

    from optjournal.jobs import Daily, job_by_name

    dublin = ZoneInfo("Europe/Dublin")
    nightly = dataclasses.replace(job_by_name("market"), schedule=Daily(
        1, 30, (1, 2, 3, 4, 5, 6, 7), "Europe/Dublin"))
    # Mid-morning on the spring-forward day: the 01:30 slot is behind us.
    found = _due_alone(monkeypatch, nightly, datetime(2026, 3, 29, 9, 0, tzinfo=dublin))
    assert found, (
        "a schedule inside the missing hour produced no due instant, so that day "
        "is silently skipped"
    )
    fired = datetime.fromtimestamp(found[0].fired_for, UTC).astimezone(dublin)
    assert fired.date().isoformat() == "2026-03-29", (
        f"the instant landed on {fired.date()}, not the day it was scheduled for"
    )


def test_the_market_hours_poll_follows_us_dst_not_the_readers_clock():
    """Which is why the session window is read in Eastern.

    In March the US springs forward two weeks before Europe does, so for a fortnight
    the offset between them is one hour smaller. A poll scheduled in the reader's
    zone would sit an hour off the session for those two weeks.

    Asserted at 09:45 ET on a day inside that fortnight: in-session in market time,
    while the same wall-clock hour in Dublin is before the open.
    """
    from zoneinfo import ZoneInfo

    # 2026-03-16 is a Monday between the US (Mar 8) and EU (Mar 29) transitions.
    inside = datetime(2026, 3, 16, 9, 45, tzinfo=ZoneInfo(_ET))
    assert "confirm" in _names(_due(inside)), (
        "the live poll is not due at 09:45 ET during the US/EU DST gap, so it "
        "would miss the first hour of the session for two weeks a year"
    )
    assert inside.utcoffset().total_seconds() == -4 * 3600, (
        "premise: the US has already sprung forward on this date"
    )

    # THE DISCRIMINATOR. Session hours read in Europe/Dublin instead of
    # America/New_York pass the assertion above, because 09:45 ET is 13:45 Dublin
    # and both land inside a 09:30-16:10 window. 15:45 ET is 20:45 Dublin,
    # in-session in market time and far outside it in the reader's, so only this
    # instant can tell the two apart.
    late = datetime(2026, 8, 12, 15, 45, tzinfo=ZoneInfo(_ET))
    assert late.astimezone(ZoneInfo("Europe/Dublin")).hour == 20, (
        "premise: this instant is inside the US session and outside a same-clock "
        "window in the reader's zone"
    )
    assert "confirm" in _names(_due(late)), (
        "the live poll is not due at 15:45 ET, so the session window is being read "
        "in the wrong zone -- the last half hour of every session would be lost"
    )


def test_every_due_job_says_why():
    """A run says which instant it stood for and why it fired, because the reason
    string goes into the log beside the claim. A status alone can look healthy
    while nothing is collected."""
    from zoneinfo import ZoneInfo

    for now in (datetime(2026, 8, 12, 18, 0, tzinfo=ZoneInfo("Europe/Dublin")),
                datetime(2026, 8, 12, 13, 0, tzinfo=ZoneInfo(_ET))):
        for found in _due(now):
            assert found.reason and len(found.reason) > 10, (
                f"{found.job.name} is due with no explanation: {found.reason!r}"
            )


def test_the_live_poll_ignores_the_empty_ledger_rule_and_that_is_correct():
    """A WINDOW job is exempt from "empty ledger means unknown", deliberately.

    The rule protects a RESTORE from catch-up: a rebuilt journal must not replay a
    scheduled instant and spend an IBKR request unprompted. `confirm` catches up
    on nothing. It asks "is the market open right now, and is my last poll
    stale?", so there is no missed instant to replay, and a rebuilt journal in
    market hours should collect today's fills rather than wait. The statement
    supersedes whatever it collects.

    Worth its own test because it looks like a hole in the rule, and an exemption
    should be written down rather than left as behaviour someone rediscovers.
    """
    from zoneinfo import ZoneInfo

    mid = datetime(2026, 8, 12, 13, 0, tzinfo=ZoneInfo(_ET))
    # And the instant-claiming jobs at the SAME clock are still held back.
    assert _names(_due(mid, ever_ran=set())) == ["confirm"], (
        "the live poll waits for history on a rebuilt journal, or a job that "
        "catches up fired on an empty ledger"
    )


def test_a_claimed_instant_does_not_brake_the_live_poll():
    """The other half of the same exemption, and the reason it is safe.

    `claimed` cannot hold an in-session job's instants because it has none, so if
    the poll were braked by `claimed` it would be braked by nothing at all, one
    poll per session instead of one per window. Its brake is its last attempt plus
    `every_s`, which `test_the_live_poll_waits_out_its_window_after_a_success`
    pins from the other side.
    """
    from zoneinfo import ZoneInfo

    mid = datetime(2026, 8, 12, 13, 0, tzinfo=ZoneInfo(_ET))
    # A claim that could not have come from this job, plus a NULL-ish key: neither
    # may hide the poll.
    assert "confirm" in _names(_due(mid, claimed={"confirm": {0}})), (
        "the live poll is gated on claimed instants, which it never has -- it "
        "would poll once per session instead of once per window"
    )


# ---------------------------------------------------------------------------
# The reconciler thread.
#
# Every test here drives a SCRATCH journal and a stubbed registry. Nothing in this
# file may reach a network: the tick's whole job is to start work, and the work is
# what spends IBKR requests.
# ---------------------------------------------------------------------------


def _registry(monkeypatch, *names, outcome="ok"):
    """Replace JOBS with stubs of the named jobs, keeping their schedules.

    The SCHEDULES are real, because the point is to exercise due-ness against the
    actual zones and hours, while the work is a stub, so a tick cannot reach a feed.
    """
    import dataclasses

    def stub(_x, n=""):
        return jobs.Outcome(outcome, f"stubbed {n}")

    kept = tuple(
        dataclasses.replace(job, run=lambda x, n=job.name: stub(x, n))
        for job in jobs.JOBS if job.name in names
    )
    monkeypatch.setattr(jobs, "JOBS", kept)


def test_a_second_tick_does_not_rerun_the_same_instant(conn, ctx, monkeypatch):
    """Idempotency end to end, not just in the pure function.

    A 60-second tick asks 60 times an hour. If the claim did not hold, `sync` would
    spend 60 IBKR requests fetching one statement.
    """
    from zoneinfo import ZoneInfo


    _registry(monkeypatch, "market")
    conn.execute("INSERT INTO job_runs (job, started_at, status) VALUES"
                 " ('market', '2026-08-11T11:00:00+00:00', 'ok')")
    conn.commit()
    now = datetime(2026, 8, 12, 12, 0, tzinfo=ZoneInfo("Europe/Dublin"))

    assert _pass(conn, ctx, now) == ["market"]
    assert _pass(conn, ctx, now) == [], (
        "the same instant ran twice, so a tick every 60s means 60 runs an hour"
    )


def test_one_jobs_failure_does_not_stop_the_others(conn, ctx, monkeypatch):
    """CONTAINMENT. A daemon thread that raises leaves the HTTP server perfectly
    healthy and the schedule dead, so a job that raises is recorded and the tick
    carries on."""
    import dataclasses
    from zoneinfo import ZoneInfo

    def boom(_x):
        raise RuntimeError("the keychain is locked")

    def fine(_x):
        return jobs.Outcome("ok", "still ran")

    # `sync` fires at 12:00 Dublin and `market` at 11:00, and a pass runs the
    # sync first: the registry's order.
    monkeypatch.setattr(jobs, "JOBS", tuple(
        dataclasses.replace(job, run=boom if job.name == "sync" else fine)
        for job in jobs.JOBS if job.name in ("sync", "market")
    ))
    for job in ("sync", "market"):
        conn.execute("INSERT INTO job_runs (job, started_at, status) VALUES"
                     " (?, '2026-08-11T12:00:00+00:00', 'ok')", (job,))
    conn.commit()
    now = datetime(2026, 8, 12, 13, 0, tzinfo=ZoneInfo("Europe/Dublin"))

    started = _pass(conn, ctx, now)
    assert started == ["market"], (
        f"expected the failing sync to be contained and market to run; got "
        f"{started}"
    )
    rows = {r["job"]: r["status"] for r in conn.execute(
        "SELECT job, status FROM job_runs WHERE fired_for IS NOT NULL")}
    assert rows == {"sync": "failed", "market": "ok"}, (
        "the failure was not recorded, or it stopped the tick"
    )


def test_a_backed_off_daily_job_keeps_its_schedule_but_loses_its_retries(
    conn, ctx, clock, monkeypatch
):
    """A brake, never a black hole.

    A backed-off daily job keeps one attempt per scheduled instant (the cadence it
    has when healthy), plus, because `market` spends no IBKR request, ONE delayed
    retry of it. The attempt is often the first tick after a wake, which fails
    while the network comes up, and without the retry a backed-off job would lose
    every such day. The rest of the quick retries stay lost. It stays runnable by
    hand, and a success clears the backoff.
    """
    from zoneinfo import ZoneInfo


    _registry(monkeypatch, "market", outcome="failed")
    conn.execute("INSERT INTO job_runs (job, started_at, status) VALUES"
                 " ('market', '2026-08-11T11:00:00+00:00', 'ok')")
    _failing(conn, "market", ledger.FAILURE_BACKOFF)

    def tick(at: datetime) -> list[str]:
        clock["t"] = at.astimezone(UTC)
        return _pass(conn, ctx, clock["t"])

    noon = datetime(2026, 8, 12, 12, 0, tzinfo=ZoneInfo("Europe/Dublin"))
    assert tick(noon) == ["market"], (
        "a backed-off job was not attempted at its scheduled instant, so the "
        "backoff is still terminal"
    )
    # The attempt failed and gave its instant back: one delayed retry, no more.
    assert tick(noon + timedelta(minutes=1)) == [], "retried on the very next tick"
    assert tick(noon + timedelta(minutes=5)) == ["market"], (
        "a backed-off job that spends nothing lost its one retry of the instant")
    for minutes in (10, 30, 120, 600):
        assert tick(noon + timedelta(minutes=minutes)) == [], (
            f"a backed-off job was retried again {minutes} min after its instant"
        )
    # The next scheduled instant is its next attempt.
    assert tick(noon + timedelta(days=1)) == ["market"]

    # By hand it runs too, and a success clears the backoff.
    _registry(monkeypatch, "market", outcome="ok")
    runner.run_job(jobs.job_by_name("market"), ctx=ctx)
    assert _failures(conn, "market") == 0, "a successful manual run did not clear the backoff"


def test_a_backed_off_window_job_is_retried_once_per_window_not_never():
    """The same for `confirm`: one attempt per window while backed off.

    Backed off, a failed attempt brakes like a poll, once per `every_s`, which is
    also the cadence a healthy poll keeps. `confirm` brakes so from its first
    failure, because each attempt spends an IBKR request, and quick retries would
    answer a "too many requests" (1018) with more requests.
    """
    from zoneinfo import ZoneInfo

    from optjournal.jobs import job_by_name
    from optjournal.ledger import FAILURE_BACKOFF

    now = datetime(2026, 9, 24, 13, 0, tzinfo=ZoneInfo(_ET))       # in session
    epoch = int(now.timestamp())
    name = "confirm"
    backed = {name: FAILURE_BACKOFF}
    window = job_by_name(name).schedule.every_s
    just = _due(now, last_try={name: epoch - 60}, failures=backed)
    assert name not in _names(just), f"a backed-off {name} retried after a tick"
    late = _due(now, last_try={name: epoch - window}, failures=backed)
    assert name in _names(late), f"a backed-off {name} is never retried"
    fresh = _due(now, last_try={name: epoch - 60}, failures={name: 1})
    assert name not in _names(fresh), f"{name} asked IBKR again after a tick"


def test_the_payload_says_when_a_job_is_backed_off(conn):
    """The page has to be able to say it; the heartbeat stays green meanwhile."""
    from optjournal.collection import jobs_data
    from optjournal.ledger import FAILURE_BACKOFF

    for job, count in (("confirm", FAILURE_BACKOFF), ("market", FAILURE_BACKOFF - 1)):
        _failing(conn, job, count)
    rows = {r["job"]: r for r in jobs_data(conn, home=home_of(conn), now=datetime.now(UTC),
                                           scheduled=True)["jobs"]}
    assert rows["confirm"]["backed_off"] is True
    assert rows["market"]["backed_off"] is False
    assert rows["sync"]["backed_off"] is False, "a job that never ran is not backed off"


def _bars_row(conn) -> dict:
    from optjournal.collection import jobs_data

    return next(r for r in jobs_data(conn, home=home_of(conn), now=datetime.now(UTC),
                                     scheduled=True)["jobs"]
                if r["job"] == "bars_daily")


def test_a_dead_run_is_read_as_found_as_its_resolution_will_leave_it(conn, clock):
    """A run whose process died ends its job's run of failures once a tick or a
    claim resolves it `interrupted`, with no end, since nothing saw it end: its
    start is all anyone knows. The payload, which reads it before anything
    resolves it, reads it the same, so neither the pill nor the run's row changes
    when the ledger catches up, however late either reads it."""
    _failing(conn, "bars_daily", ledger.FAILURE_BACKOFF)
    started = int(clock["t"].timestamp())
    ledger.claim(journal_path(conn), "bars_daily", fired_for=None, slept=False)
    clock["t"] += timedelta(hours=3)
    found = _bars_row(conn)
    clock["t"] += timedelta(hours=1)
    ledger.interrupted_runs(home_of(conn))
    assert found == _bars_row(conn)
    assert (found["last_status"], found["consecutive_failures"], found["backed_off"],
            found["last_run"]["started"], found["last_run"]["ended"]) == (
        "interrupted", 0, False, started, None)



@pytest.mark.parametrize(("job", "started", "found", "now", "due"), [
    pytest.param("history", datetime(2026, 10, 4, 15, 0, tzinfo=UTC), timedelta(hours=20),
                 timedelta(seconds=runner.ONCE_RETRY_S + 60), ["history"], id="once"),
    pytest.param("confirm", datetime(2026, 8, 12, 17, 0, tzinfo=UTC),
                 timedelta(seconds=jobs.job_by_name("confirm").schedule.every_s + 60),
                 timedelta(seconds=jobs.job_by_name("confirm").schedule.every_s + 60),
                 ["confirm"], id="in-session"),
    pytest.param("sync", datetime(2026, 9, 29, 11, 0, tzinfo=UTC), timedelta(hours=3),
                 timedelta(hours=3, seconds=runner.RETRY_BROKER_AFTER_S + 60), [],
                 id="daily"),
])
def test_a_dead_run_is_spaced_from_its_start_the_one_stamp_it_has(
        conn, clock, monkeypatch, job, started, found, now, due):
    """The rules that space a job's next run from its last attempt read a dead
    run's start, since nothing saw it end, not the moment a tick found it dead,
    which after a sleep or a reboot is the wake. The history import tries again a
    day after the dead run began; the live poll's window runs from it, so the wake
    that finds a poll dead mid-session polls at once. A daily job's dead run keeps
    the instant it claimed, so it is not run again however late it is found."""
    monkeypatch.setattr(jobs, "JOBS", (jobs.job_by_name(job),))
    clock["t"] = started
    fired_for = (runner.open_instant(jobs.job_by_name(job), started, frozenset())
                 if job == "sync" else None)
    ledger.claim(journal_path(conn), job, fired_for=fired_for, slept=False)
    clock["t"] = started + found
    ledger.interrupted_runs(home_of(conn))
    assert [d.job.name for d in runner.due_jobs(started + now, ledger.fold(conn), since=_LATER_S,
                                                has_statements=True)] == due


def test_a_run_that_ends_while_the_payload_reads_it_reads_as_it_ended(conn, monkeypatch):
    """The payload reads the ledger, then asks the job's lock whether a `running`
    row is alive. A run that records its end and lets go of its lock between the
    two reads as it ended, not as a process that died."""
    from contextlib import ExitStack

    from optjournal import collection, locks
    from optjournal.outcome import RunStatus

    db, home = journal_path(conn), home_of(conn)
    runner_holds = ExitStack()
    runner_holds.enter_context(locks.locked(home.job_lock("sync"), timeout_s=0))
    run_id = ledger.claim(db, "sync", fired_for=None, slept=False)
    probe = collection.as_found

    def ending_first(*args):
        ledger.finish(db, run_id, status=RunStatus.OK, detail="synced 3 rows", cause=None,
                      release=False, lock=runner_holds)
        return probe(*args)

    monkeypatch.setattr(collection, "as_found", ending_first)
    row = next(r for r in collection.jobs_data(conn, home=home, now=datetime.now(UTC),
                                                scheduled=True)["jobs"]
               if r["job"] == "sync")
    assert (row["last_status"], row["last_run"]["detail"]) == ("ok", "synced 3 rows"), row


def test_the_heartbeat_is_written_by_the_loop_not_by_a_job(conn, ctx, monkeypatch):
    """The two signals must stay separate.

    "Did the last run succeed" can read `ok` while "is anything driving the
    schedule" is false. A heartbeat written by a job would make a manual run look
    like a live scheduler; a heartbeat written by the loop cannot, because the loop
    is the only thing that ticks.
    """
    from optjournal.collection import jobs_data
    from optjournal.jobs import Outcome
    from optjournal.ledger import heartbeat
    from optjournal.runner import run_job

    now = datetime(2026, 8, 12, 12, 0, tzinfo=UTC)
    _stub(monkeypatch, "market", lambda _ctx: Outcome("ok", "a manual run"))
    run_job(jobs.job_by_name("market"), ctx=ctx)
    assert jobs_data(conn, home=home_of(conn), now=now, scheduled=True)["ever_ran"] is False, (
        "a job outcome wrote a heartbeat, so a hand-run job would read as a "
        "running scheduler"
    )

    heartbeat(journal_path(conn), now=now)
    data = jobs_data(conn, home=home_of(conn), now=now, scheduled=True)
    assert (data["ever_ran"], data["running"], data["heartbeat_age_s"]) == (
        True, True, 0), "`jobs_data` cannot see the loop's heartbeat"


def test_the_loop_reads_stalled_after_five_missed_ticks(conn):
    """Five ticks, so one slow tick is not a stall and a laptop waking writes a
    heartbeat well inside it."""
    from optjournal.collection import jobs_data
    from optjournal.ledger import heartbeat

    now = datetime(2026, 8, 12, 12, 0, tzinfo=UTC)
    heartbeat(journal_path(conn), now=now - timedelta(seconds=5 * scheduler.TICK_S))
    assert jobs_data(conn, home=home_of(conn), now=now, scheduled=True)["running"] is True
    assert jobs_data(conn, home=home_of(conn), now=now + timedelta(seconds=1),
                     scheduled=True)["running"] is False
    assert jobs_data(conn, home=home_of(conn), now=now, scheduled=True)["stale_after_s"] == 300


def test_a_heartbeat_into_a_journal_a_newer_optjournal_stamped_is_logged(tmp_path, caplog):
    """A heartbeat that cannot be written must not end the tick that writes it,
    and a journal a newer optjournal stamped is one it cannot write: refused, the
    refusal logged and the tick left to go on."""
    import logging

    from optjournal.db import SCHEMA_VERSION

    db = tmp_path / "j.db"
    conn = connect_migrated(db)
    conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (?, 'later')",
                 (SCHEMA_VERSION + 1,))
    conn.commit()
    conn.close()
    with caplog.at_level(logging.WARNING, logger="optjournal.ledger"):
        ledger.heartbeat(db, now=datetime.now(UTC))
    assert "newer than this optjournal" in caplog.text


def test_a_run_that_raised_after_a_suspend_is_stamped_slept_too(conn, ctx, monkeypatch):
    """The flag matters most on the runs that FAILED after a wake.

    The keychain refuses with -25320 on the first tick after a sleep, and those
    runs raise, so `slept` is stamped whether `run_job` returned or raised.
    """
    from zoneinfo import ZoneInfo

    def dark_wake(_x):
        raise RuntimeError("Can't get password from keychain: (-25320, 'Unknown Error')")

    _stub(monkeypatch, "market", dark_wake)
    monkeypatch.setattr(jobs, "JOBS", tuple(j for j in jobs.JOBS if j.name == "market"))
    conn.execute("INSERT INTO job_runs (job, started_at, status) VALUES"
                 " ('market', '2026-08-11T11:00:00+00:00', 'ok')")
    conn.commit()
    now = datetime(2026, 8, 12, 12, 0, tzinfo=ZoneInfo("Europe/Dublin"))

    assert _pass(conn, ctx, now, slept=True) == []
    row = conn.execute(
        "SELECT status, slept FROM job_runs ORDER BY id DESC LIMIT 1").fetchone()
    assert row["status"] == "failed"
    assert row["slept"] == 1, "a run that raised after a suspend is not marked slept"


def test_the_loop_survives_a_tick_that_raises(tmp_path, monkeypatch):
    """The containment that matters most, at the loop level rather than the job's.

    A tick that raises must not end the schedule. Provoked by a journal with no
    run ledger, which every tick reads before any per-job guard.
    """
    import time

    db = tmp_path / "s.db"
    journal = connect_migrated(db)
    journal.execute("DROP TABLE job_runs")
    journal.commit()
    journal.close()
    _only(monkeypatch, tmp_path / "home", "market")
    clock = scheduler.Scheduler(ctx=jobs.Context(Home(db, tmp_path / "raw")), tick_s=0.05)
    clock.start()
    try:
        deadline = time.monotonic() + 5
        while clock.tick_failures < 3 and time.monotonic() < deadline:
            time.sleep(0.05)
    finally:
        clock.stop()
    assert clock.ticks >= 3, (
        f"the loop stopped after {clock.ticks} ticks -- a thread that dies leaves "
        "the server healthy and the schedule dead"
    )
    # `ticks` counts ATTEMPTS, so a loop that is alive and failing is visible as
    # exactly that. Counting only successes would make this loop read as dead.
    assert clock.tick_failures >= 3, (
        "the failures were not counted, so an alive-but-broken loop is "
        "indistinguishable from a healthy one"
    )


def test_the_scheduler_stops_when_asked_and_does_not_wait_out_its_tick(tmp_path,
                                                                     monkeypatch,
                                                                     quiet_clock):
    """Shutdown must not wait out a tick, and the thread must actually be joined.

    A loop that ignores its stop signal for a tick is indistinguishable from a
    hung one, and `serve` stops it on SIGTERM. `threading.Event.wait` is what
    makes the wait interruptible; a `time.sleep` would not be.

    So the stop is sent while the loop waits for its next tick, an hour off, and
    the loop must end long before it. The minute the stop is given covers the
    loop's first migration of the new journal on a busy runner: what fails is a
    loop still asleep after it, not a slow one. The clock stands where no job is
    due (`quiet_clock`), so the tick runs none of the real ones.
    """
    import threading
    import time

    from optjournal.jobs import Context
    from optjournal.scheduler import Scheduler

    ticked = threading.Event()
    real = scheduler.reconcile

    def reconcile(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        finally:
            ticked.set()

    monkeypatch.setattr(scheduler, "reconcile", reconcile)
    clock = Scheduler(ctx=Context(Home(tmp_path / "s.db", tmp_path / "raw")), tick_s=3600)
    before = set(threading.enumerate())
    clock.start()
    (thread,) = [t for t in threading.enumerate()
                 if t.name == "optjournal-scheduler" and t not in before]
    assert ticked.wait(60), "premise: the loop's first tick ends"
    time.sleep(0.2)                      # from the tick's end into its wait
    clock.stop(timeout=60)
    # JOINED, not merely forgotten. Asserted on the THREAD rather than on the
    # attribute, because clearing `self._thread` without the `join` passes a
    # `_thread is None` check while leaving the loop running against a database
    # the next test is about to delete.
    assert not thread.is_alive(), (
        "stop() returned while the loop thread was still running: it waited out "
        "the tick rather than interrupting it, so SIGTERM would appear to hang, or "
        "it was abandoned rather than joined, so a tick can write to a journal the "
        "caller believes it has finished with"
    )


def test_starting_a_running_scheduler_is_refused(tmp_path, quiet_clock):
    """Two loops on one journal would double every claim attempt.

    Not fatal (the file lock and the unique index would refuse the duplicates), but
    it is a bug that presents as mysterious 409s, so it fails at the call. The
    clock stands where no job is due (`quiet_clock`), so the tick runs none of the
    real ones.
    """
    from optjournal.jobs import Context
    from optjournal.scheduler import Scheduler

    clock = Scheduler(
        ctx=Context(Home(tmp_path / "s.db", tmp_path / "raw")),
        tick_s=30)
    clock.start()
    try:
        with pytest.raises(RuntimeError, match="already running"):
            clock.start()
    finally:
        clock.stop()


def test_a_scheduler_whose_journal_will_not_open_says_why_and_lets_go_of_it(
        tmp_path, caplog):
    """A journal the loop cannot open (here, one a newer optjournal stamped) ends
    the schedule with the reason in the log, and the loop lets go of the journal."""
    import logging

    from optjournal.db import SCHEMA_VERSION
    from optjournal.jobs import Context
    from optjournal.scheduler import Scheduler

    db = tmp_path / "s.db"
    conn = connect_migrated(db)
    conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (?, 'later')",
                 (SCHEMA_VERSION + 1,))
    conn.commit()
    conn.close()
    clock = Scheduler(ctx=Context(Home(db, tmp_path / "raw")), tick_s=3600)
    with caplog.at_level(logging.ERROR, logger="optjournal.scheduler"):
        clock.start()
        clock.stop()

    assert "newer than this optjournal" in caplog.text, "the schedule ended unexplained"
    probe = sqlite3.connect(db, timeout=0)
    try:
        assert probe.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete", (
            "the loop still holds the journal open")
    finally:
        probe.close()


def test_a_stop_sent_while_the_loop_is_starting_is_not_lost(tmp_path, quiet_clock):
    """The tick clears its wake event before taking requests, so a `stop()` landing
    just before that clear must still stop the loop rather than leave it asleep for
    a whole tick, here an hour. Stopped at once, many times, each loop with a
    context of its own, so no loop starts already stopped.

    The minute each stop is given covers a busy runner's first migration of the
    new journal: what fails is a loop still asleep after it, not a slow one. The
    clock stands where no job is due (`quiet_clock`), so a tick that gets ahead of
    its stop runs none of the real ones."""
    import threading

    from optjournal.jobs import Context
    from optjournal.scheduler import Scheduler

    home = Home(tmp_path / "s.db", tmp_path / "raw")
    for _ in range(20):
        clock = Scheduler(ctx=Context(home), tick_s=3600)
        before = set(threading.enumerate())
        clock.start()
        (thread,) = [t for t in threading.enumerate()
                     if t.name == "optjournal-scheduler" and t not in before]
        clock.stop(timeout=60)
        assert not thread.is_alive(), "the stop was lost: the loop sleeps out its tick"


def test_the_loop_really_drives_a_job_once_and_then_stops(tmp_path, monkeypatch):
    """The whole loop, exercised by the REAL Scheduler rather than by reconcile().

    Everything above tests `reconcile` with an injected clock, which is the right
    way to test the policy and cannot see the loop's own wiring. So this one starts
    the thread, lets it tick several
    times, and asserts the shape that matters: it fires ONCE and the claim holds for
    every subsequent tick.
    """
    import dataclasses
    import time
    from zoneinfo import ZoneInfo

    from optjournal.db import connect, migrate

    db = tmp_path / "loop.db"
    conn = connect(db)
    migrate(conn)

    ran: list[str] = []
    now = datetime.now(UTC).astimezone(ZoneInfo("Europe/Dublin"))
    # Due at this very minute, every day, so a fast tick reaches it.
    monkeypatch.setattr(jobs, "JOBS", (dataclasses.replace(
        jobs.job_by_name("market"), name="market",
        run=lambda _x: (ran.append("market"), jobs.Outcome("ok", "stub"))[1],
        schedule=jobs.Daily(now.hour, now.minute, (1, 2, 3, 4, 5, 6, 7), "Europe/Dublin"),
    ),))
    conn.execute("INSERT INTO job_runs (job, started_at, status) VALUES"
                 " ('market', ?, 'ok')",
                 ((now - timedelta(days=2)).isoformat(timespec="seconds"),))
    conn.commit()
    conn.close()

    clock = scheduler.Scheduler(
        ctx=jobs.Context(Home(db, tmp_path / "raw")), tick_s=0.2)
    clock.start()
    try:
        deadline = time.monotonic() + 15
        while clock.ticks < 5 and time.monotonic() < deadline:
            time.sleep(0.1)
    finally:
        clock.stop()

    assert clock.ticks >= 5 and clock.tick_failures == 0, (
        f"ticks={clock.ticks} failures={clock.tick_failures}"
    )
    assert ran == ["market"], (
        f"the job ran {len(ran)} times across {clock.ticks} ticks; it must fire "
        "once and then be held by its claim"
    )
    check = connect(db)
    claimed = check.execute(
        "SELECT COUNT(*) FROM job_runs WHERE fired_for IS NOT NULL").fetchone()[0]
    beat = check.execute("SELECT at FROM job_heartbeat").fetchone()[0]
    check.close()
    assert claimed == 1, f"{claimed} claimed instants, expected exactly 1"
    assert beat, "the loop never wrote a heartbeat, so the page reads it as dead"


# --------------------------------------------------------------------------
# A sync nobody scheduled still belongs in the ledger.
#
# The page's Sync and `optjournal sync` run the `sync` job through `run_job`,
# which claims the job's open instant, so a hand-run sync that fixes the journal
# resets `consecutive_failures` and the reconciler starts the job again.
# --------------------------------------------------------------------------

def _hand_sync(ctx, monkeypatch, answer):
    """One run of the `sync` job as the page's Sync button starts it, with
    `sync_journal` answering `answer`: a reply, or an exception it raises."""
    def sync_journal(**_kw):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(jobs, "sync_journal", sync_journal)
    return runner.run_job(jobs.job_by_name("sync"), ctx=ctx)


def test_a_manual_sync_clears_the_backoff_the_scheduler_is_holding(conn, ctx, monkeypatch):
    """The whole point, asserted end to end over the ledger.

    A journal sitting at the failure threshold gets out by a recorded manual sync,
    and without a restart, which matters because the person fixing it is looking
    at a page, not at a process.
    """
    from optjournal.ledger import FAILURE_BACKOFF

    _failing(conn, "sync", FAILURE_BACKOFF)

    reply = {"changed": True, "summary": "Synced: 2 new trades, 0 new cash rows.",
             "new_trades": 2, "new_cash": 0, "folded": None, "archived": 0,
             "reused_archive": False, "settled": 0, "warnings": []}
    outcome = _hand_sync(ctx, monkeypatch, reply)
    assert outcome.value is reply, "the caller lost the reply it prints"

    assert _failures(conn, "sync") == 0, (
        "a successful manual sync left the scheduler's backoff in place"
    )
    row = conn.execute(
        "SELECT job, fired_for, status, detail FROM job_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert (row["job"], row["status"]) == ("sync", "ok")
    from optjournal import clock
    assert row["fired_for"] == runner.open_instant(
        jobs.job_for(jobs.Role.SYNC), clock.now(), frozenset()), (
        "a manual run left its slot open, so the schedule fetches it again")
    assert "2 new trades" in row["detail"]


def test_a_manual_sync_that_failed_on_credentials_counts_as_a_failure(
    conn, ctx, monkeypatch,
):
    """Recording must not be a way to launder a failure into a reset.

    A token IBKR rejects is the case that matters: it arrives at the same call
    site as a success, and reporting it as anything but `failed` would clear the
    backoff on a sync that fetched nothing, turning the brake off precisely when
    it is right.
    """
    from optjournal.keychain import TokenRejected

    rejected = TokenRejected("IBKR says your Flex token is expired")
    outcome = _hand_sync(ctx, monkeypatch, rejected)
    assert (outcome.stop, outcome.value) == (rejected, None), (
        "the caller lost the stop it reports, or was handed it as the work's value")

    row = conn.execute(
        "SELECT status, cause FROM job_runs ORDER BY id DESC LIMIT 1").fetchone()
    assert (row["status"], row["cause"]) == ("failed", Cause.TOKEN_REJECTED)
    assert _failures(conn, "sync") == 1


def test_a_cooldown_is_nothing_rather_than_a_failure(conn, ctx, monkeypatch):
    """`nothing`, and it DOES clear a backoff, both deliberately.

    The counter means consecutive FAILURES, and being told to wait is not one. The
    cooldown is this journal's own guard working, so counting it would let the
    guard eventually disable the job it is protecting.
    """
    from optjournal.flex import FetchCooldown

    cooldown = FetchCooldown("7000001", datetime(2026, 9, 24, tzinfo=UTC), 480)
    _hand_sync(ctx, monkeypatch, cooldown)
    row = conn.execute(
        "SELECT status, cause FROM job_runs ORDER BY id DESC LIMIT 1").fetchone()
    assert (row["status"], row["cause"]) == ("nothing", Cause.COOLDOWN)


def test_the_backoff_warning_names_the_reason_not_just_the_count(conn, ctx,
                                                                monkeypatch, caplog):
    """The reason is in `job_runs.detail`, which takes a SQL client to read, so the
    log says it. A warning a human cannot act on is the same as no warning. It is
    written once per backed-off attempt, since the job is retried at its healthy
    cadence rather than parked.
    """
    from zoneinfo import ZoneInfo

    from optjournal.ledger import FAILURE_BACKOFF

    _registry(monkeypatch, "market")
    _failing(conn, "market", FAILURE_BACKOFF - 1)
    conn.execute("INSERT INTO job_runs (job, started_at, status, detail) VALUES"
                 " ('market', '2026-08-11T11:00:00+00:00', 'failed',"
                 " 'FlexAuthError: Token has expired.')")
    conn.commit()
    now = datetime(2026, 8, 12, 12, 0, tzinfo=ZoneInfo("Europe/Dublin"))

    with caplog.at_level("WARNING"):
        assert _pass(conn, ctx, now) == ["market"]
    assert "Token has expired" in caplog.text, (
        "the backoff warning still does not say why the job is backed off"
    )


_SPX = ("SPX 1d: HTTPError: HTTP Error 404: Not Found",
        "SPX 1h: HTTPError: HTTP Error 404: Not Found")
_TSLA = ("TSLA 1d: URLError: nodename nor servname provided",)


@pytest.mark.parametrize(("written", "skipped", "failures", "status", "said"), [
    (8889, 20, _SPX, "ok", f"8889 bars, 20 empty; 2 windows failed: {'; '.join(_SPX)}"),
    (0, 0, _TSLA, "failed", _TSLA[0]),
], ids=["most of the book", "nothing at all"])
def test_a_prices_run_fails_only_when_its_failures_collected_nothing(
        conn, ctx, monkeypatch, written, skipped, failures, status, said):
    """One bad symbol must not disable bar collection.

    An index root the price source spells differently fails two windows out of
    twenty-two while the run writes 8,889 bars. Recorded `failed`, five such runs
    would back the whole daily job off, and the book would stop being collected
    over a symbol that was never going to work.

    `ok`, therefore, when anything landed. NOT silently green: the count and the
    failures are in the detail, which is what the page shows and what the backoff
    warning reads back. And nothing written with something broken is the state
    the ledger exists to catch, which is why `ok` may never mean "we tried".
    """
    from optjournal.barplan import BackfillOutcome

    monkeypatch.setattr(jobs, "backfill_bars", lambda _db, fetch, now: BackfillOutcome(
        requested=22, written=written, skipped=skipped, failures=failures))
    runner.run_job(jobs.job_for(jobs.Role.PRICES), ctx=ctx)
    row = conn.execute("SELECT status, cause, detail FROM job_runs").fetchone()
    assert tuple(row) == (status, Cause.FEED, said)


# --------------------------------------------------------------------------
# The Trade Confirmation poll. Same-session fills, every 25 minutes in session.
# --------------------------------------------------------------------------

def test_no_confirm_query_configured_is_nothing_not_a_failure(conn, ctx, monkeypatch):
    """The common case, and it must not accumulate failures.

    Only the Activity Statement is required for this journal to work, so a reader
    who never creates a confirm query has an idle job, not a red Collection card
    and not a job backed off after five ticks of a feature nobody enabled.
    """
    monkeypatch.delenv("OPTJOURNAL_CONFIRM_QUERY_ID", raising=False)
    runner.run_job(jobs.job_for(jobs.Role.CONFIRMS), ctx=ctx)
    row = conn.execute("SELECT status, detail FROM job_runs").fetchone()
    assert tuple(row) == ("nothing", "no Trade Confirmation query configured")


def test_a_journal_with_no_statement_yet_waits_rather_than_failing(conn, ctx, monkeypatch):
    """A confirm carries no base currency, so the journal has to supply it.

    `nothing`, because the precondition is unmet rather than broken and the daily
    sync resolves it on its own. Counting it would back the poll off five ticks into
    a fresh clone's first market session, exactly when it should be waiting.
    """
    monkeypatch.setenv("OPTJOURNAL_CONFIRM_QUERY_ID", "7000002")
    runner.run_job(jobs.job_for(jobs.Role.CONFIRMS), ctx=ctx)
    row = conn.execute("SELECT status, detail FROM job_runs").fetchone()
    assert tuple(row) == ("nothing", "no ingested statement to read the base currency from;"
                                     " a sync has to land first")


def test_the_confirm_poll_has_its_own_cooldown_well_under_the_statements():
    """Two query types, two cadences, and the budgets do not share.

    A statement is regenerated once a day, so its 15-minute cooldown costs nothing;
    a confirm payload grows with every fill, so the same window would make an
    intraday feed pointless. `flex._check_cooldown` is keyed by query id, which is
    what lets these differ without the shorter one loosening the longer.
    """
    from optjournal.ibkr import ACTIVITY, CONFIRM
    from optjournal.jobs import job_by_name

    assert CONFIRM.cooldown_s < ACTIVITY.cooldown_s
    job = job_by_name("confirm")
    assert job.schedule.every_s <= 30 * 60, (
        "the poll window is wider than half an hour, which is not an hourly feed"
    )
    assert job.schedule.every_s >= CONFIRM.cooldown_s, (
        "the cooldown is longer than the poll window, so every scheduled run would "
        "be refused before it sent anything"
    )


def test_a_window_job_that_found_nothing_is_still_braked(conn):
    """A poll that fetched cleanly and found nothing new records `nothing`, the
    honest status, because an empty run is not a success. The WINDOW brake still
    counts it as a poll. Keyed on `ok` alone, it would leave the job due on EVERY
    60-second tick for the rest of the session, spending an IBKR request each time
    the 10-minute cooldown lapses rather than once per 25-minute window.

    The instant-claiming brake keys the same way, as `due_jobs`' docstring says:
    RECORDED, not succeeded.
    """
    from zoneinfo import ZoneInfo

    from optjournal.ledger import fold
    from optjournal.runner import due_jobs

    # A poll that asked and found nothing, three minutes ago.
    now = datetime(2026, 9, 24, 13, 0, tzinfo=ZoneInfo("America/New_York"))
    stamp = (now.astimezone(UTC) - timedelta(minutes=3)).isoformat(timespec="seconds")
    add_run(conn, "confirm", status="nothing", detail="cooldown",
               started_at=stamp)
    conn.execute("UPDATE job_runs SET finished_at = ? WHERE job = 'confirm'", (stamp,))
    conn.commit()

    due = due_jobs(now, fold(conn), since=_LATER_S, has_statements=False)
    assert "confirm" not in [d.job.name for d in due], (
        "a window job polled three minutes ago is due again, so it fires every tick"
    )


def test_a_history_import_that_found_nothing_owed_has_run_its_once(conn):
    """An import with nothing left to fetch ends `nothing`, the honest status,
    and that is its one run done: the schedule owes it no more than one that
    brought years (`runner.once_owed`)."""
    add_run(conn, "history", status="nothing",
            detail="history already complete back to what IBKR keeps")
    assert runner.once_owed(ledger.fold(conn)["history"]) is False


def test_a_window_job_that_spends_a_request_brakes_from_its_first_failure(conn):
    """A failed `confirm` poll sits out its window, as a poll that asked does.

    Each attempt spends an IBKR request, and quick retries would answer a "too many
    requests" (1018) with more. A busy run is the one that retries on the next
    tick, because it asked nothing.
    """
    from zoneinfo import ZoneInfo

    from optjournal.ledger import fold
    from optjournal.runner import due_jobs

    now = datetime(2026, 9, 24, 13, 0, tzinfo=ZoneInfo("America/New_York"))
    stamp = (now.astimezone(UTC) - timedelta(minutes=3)).isoformat(timespec="seconds")
    add_run(conn, "confirm", status="failed", detail="URLError", started_at=stamp)
    conn.execute("UPDATE job_runs SET finished_at = ? WHERE job = 'confirm'", (stamp,))
    conn.commit()

    ledger = fold(conn)
    assert "confirm" not in [d.job.name for d in due_jobs(
        now, ledger, since=_LATER_S, has_statements=False)], (
        "a failed confirm asked IBKR again three minutes later"
    )


def _refused() -> Exception:
    from optjournal.flex import FlexError

    return FlexError("Flex API Error 1003: Statement is not available.")


@pytest.mark.parametrize(("reply", "status", "cause"), [
    ({"fetched": True, "stop": None}, "ok", None),
    ({"fetched": True, "stop": None, "warnings": ["1 Trade row without trade_id"]}, "ok",
     Cause.WARNINGS),
    ({"fetched": False, "stop": _refused()}, "failed", Cause.REFUSED),
    ({"fetched": False, "stop": None}, "nothing", None),
])
def test_the_history_outcome_names_what_happened(conn, ctx, reply, status, cause, monkeypatch):
    """A refusal after years landed, and a stop that clears by itself, are the
    passing-error test's cases above; these are the rest."""
    monkeypatch.setattr(jobs, "import_history",
                        lambda **_k: HistoryResult(**{"warnings": [], **reply}, summary="s"))
    runner.run_job(jobs.job_for(jobs.Role.HISTORY), ctx=ctx)
    assert tuple(conn.execute("SELECT status, cause FROM job_runs").fetchone()) == (status, cause)


def test_the_history_import_without_a_query_id_fails_with_the_cause(
    tmp_path, no_stored_query_id
):
    ctx = jobs.Context(Home(tmp_path / "j.db", tmp_path))
    outcome = runner.run_job(jobs.job_by_name("history"), ctx=ctx)
    assert (outcome.status, outcome.cause) == ("failed", Cause.NOT_CONFIGURED)
    assert "query id" in outcome.detail


# --------------------------------------------------------------------------
# A run that did not do its work gives its instant back.
#
# The claim-before-work rule exists so a broker request is never spent twice for
# one instant. A `market` run that fails on the first tick after a wake (DNS not
# up yet) spends no IBKR request and costs nothing to retry, so it gives the day
# back. So does a sync that only waited out the shared fetch lock, because it
# never asked IBKR anything.
# --------------------------------------------------------------------------


def test_a_failed_sync_keeps_its_instant_because_it_may_have_spent_a_request(
    conn, ctx, monkeypatch
):
    """The other side: `sync` may not be made due again by a mere failure."""
    from optjournal.runner import JobBusy, run_job

    def keychain(_x):
        raise RuntimeError("Can't get password from keychain")

    instant = 1786310000
    _stub(monkeypatch, "sync", keychain)
    with pytest.raises(RuntimeError):
        run_job(jobs.job_by_name("sync"), ctx=ctx, fired_for=instant)
    assert conn.execute("SELECT fired_for FROM job_runs").fetchone()[0] == instant
    with pytest.raises(JobBusy):
        run_job(jobs.job_by_name("sync"), ctx=ctx, fired_for=instant)


@pytest.mark.parametrize(("raised", "gives_back"), [
    ("unreachable", True), ("ibkr busy", True), ("token rejected", False)])
def test_a_sync_retries_the_same_day_only_after_a_failure_that_clears_by_itself(
    conn, ctx, monkeypatch, raised, gives_back
):
    """A failed `sync` keeps its instant, except after a failure that clears by
    itself: no network after a wake, or IBKR's "try again shortly". A rejected
    token, which only the reader can fix, keeps it."""
    from optjournal.flex import FlexBusy, FlexUnreachable
    from optjournal.keychain import TokenRejected

    error = {"unreachable": FlexUnreachable("URL Error: nodename nor servname"),
             "ibkr busy": FlexBusy("Please try again shortly."),
             "token rejected": TokenRejected("IBKR says your Flex token is expired")}

    def fails(**_kw):
        raise error[raised]

    monkeypatch.setattr(jobs, "sync_journal", fails)
    instant = 1786310000
    runner.run_job(jobs.job_by_name("sync"), ctx=ctx, fired_for=instant)
    row = conn.execute("SELECT status, fired_for, gave_back FROM job_runs").fetchone()
    assert row["status"] == "failed"
    assert (row["fired_for"], row["gave_back"]) == (
        (None, instant) if gives_back else (instant, None)), (
        f"{raised}: the instant was {'kept' if gives_back else 'given back'}")
    assert _failures(conn, "sync") == 1, "a failure that counts toward the backoff"


def test_a_maintenance_page_from_ibkr_is_a_sync_retried_the_same_day(conn, ctx, ibkr):
    """IBKR down for maintenance answers with an HTML page. That clears by itself,
    so the sync gives its instant back, the same as no network after a wake."""

    ibkr.answer = lambda _stage, _query: (
        b"<!DOCTYPE html><html><head><meta charset=utf-8></head></html>")
    runner.run_job(jobs.job_by_name("sync"), ctx=ctx, fired_for=1786310000)
    row = conn.execute("SELECT status, cause, fired_for, detail FROM job_runs").fetchone()
    assert (row["status"], row["cause"], row["fired_for"]) == ("failed", "transient", None)
    assert row["detail"].startswith("IBKR's reply is not a whole Flex document")


def test_a_sync_in_a_dark_wake_asked_nothing_and_counts_no_failure(conn, ctx, monkeypatch):
    """The keychain refuses every read while the Mac is in a dark wake, before any
    request. So each refusal is a busy run, which gives the instant back and leaves
    the count alone."""
    from optjournal.keychain import KeychainAsleep

    def asleep(**_kw):
        raise KeychainAsleep("the keychain is unavailable while the Mac sleeps (-25320)")

    monkeypatch.setattr(jobs, "sync_journal", asleep)
    for _ in range(ledger.FAILURE_BACKOFF + 1):
        runner.run_job(jobs.job_by_name("sync"), ctx=ctx, fired_for=1786310000)
    rows = conn.execute("SELECT status, fired_for, cause FROM job_runs").fetchall()
    assert {tuple(r) for r in rows} == {("nothing", None, Cause.BUSY)}
    assert _failures(conn, "sync") == 0


def _stops() -> list[tuple[Exception, Cause | None]]:
    """One of every exception a run can stop on, with the cause it is."""
    from optjournal.flex import (
        FetchCooldown,
        FetchLockTimeout,
        FlexBusy,
        FlexError,
        FlexLockout,
        FlexUnreachable,
    )
    from optjournal.keychain import KeychainAsleep, TokenMissing, TokenRejected, TokenUnreadable
    from optjournal.locks import LockTimeout
    from optjournal.runner import JobBusy
    from optjournal.statement import StatementUnreadable

    return [
        (FetchCooldown("7000001", datetime(2026, 10, 5, 12), 600), Cause.COOLDOWN),
        (FetchLockTimeout(), Cause.BUSY),
        (KeychainAsleep("-25320"), Cause.BUSY),
        (JobBusy("sync"), Cause.BUSY),
        (TokenUnreadable("the keyring did not answer"), Cause.TOKEN_UNREADABLE),
        (TokenMissing("no token for 'me'"), Cause.TOKEN_MISSING),
        (TokenRejected("IBKR error 1012"), Cause.TOKEN_REJECTED),
        (FlexBusy("generating"), Cause.TRANSIENT),
        (FlexUnreachable("timed out"), Cause.TRANSIENT),
        (FlexLockout("locked out"), Cause.THROTTLED),
        (FlexError("Flex API Error 1014: Query is invalid"), Cause.REFUSED),
        (StatementUnreadable("not a statement"), Cause.REFUSED),
        # A lock other than the fetch's is wedged, and a ValueError is a bug.
        (LockTimeout("journal.db.lock"), None),
        (ValueError("a bug"), None),
    ]


@pytest.mark.parametrize(("raised", "cause"), _stops(), ids=lambda x: type(x).__name__)
def test_every_stop_is_read_as_the_cause_it_is(raised, cause):
    from optjournal.jobs import cause_of

    assert cause_of(raised) is cause


def test_only_a_credentials_failure_asks_the_reader_for_anything():
    """`Cause.needs_reader` is what turns a failed sync into the header's
    "attention": a plain sentence naming the fix, for the three failures only the
    reader can clear. Everything that clears by itself (IBKR down, busy, a
    cooldown, the keychain asleep) asks nothing, because the schedule retries it."""
    from optjournal.collection import READER_FIXES

    asks = {type(exc).__name__ for exc, cause in _stops()
            if cause is not None and cause.needs_reader}
    assert asks == {"TokenUnreadable", "TokenMissing", "TokenRejected"}
    assert "Settings" in READER_FIXES[Cause.TOKEN_MISSING]
    assert "expired" in READER_FIXES[Cause.TOKEN_REJECTED]
    assert "Unlock" in READER_FIXES[Cause.TOKEN_UNREADABLE]


def test_a_stopped_runs_detail_is_its_message_with_no_class_name_or_callers_words(
    conn, ctx, monkeypatch,
):
    """The jobs strip and the first-sync banner show a run's detail to every
    reader, so a stop's detail is its message alone: no Python class name, and no
    remedy in one caller's words, as the cause has its own column and each
    surface words its own remedy."""
    from optjournal.flex import FetchCooldown

    def cooled(**_kwargs):
        raise FetchCooldown("7000001", datetime(2026, 10, 22, 18, tzinfo=UTC), 900)

    monkeypatch.setattr(jobs, "sync_journal", cooled)
    runner.run_job(jobs.job_by_name("sync"), ctx=ctx)
    detail = conn.execute("SELECT detail FROM job_runs").fetchone()[0]
    assert detail == "query 7000001 was fetched at 2026-10-22T18:00:00+00:00; retry in 900s"


@pytest.mark.parametrize("way", ["ibkr", "stored"])
def test_a_token_that_cannot_be_used_is_worded_for_both_ways_in(conn, ctx, monkeypatch,
                                                                ibkr, way):
    """IBKR refusing the token and a stored value that cannot be one are one
    cause, so the header's words cover both ways in, and the run's own detail
    says whether anything was sent."""
    from datetime import date

    from conftest import flex_error

    from optjournal import flex, keychain
    from optjournal.collection import collection_status, jobs_data

    monkeypatch.setattr(keychain.keyring, "get_password", lambda service, account: (
        "a-good-token" if way == "ibkr" else "two words"))
    monkeypatch.setattr(flex, "read_token", keychain.read_token)
    ibkr.answer = lambda _stage, _query: flex_error("1012", "Token has expired.")

    runner.run_job(jobs.job_by_name("sync"), ctx=jobs.Context(ctx.home, query_id="7000001"))
    run = conn.execute("SELECT cause, detail FROM job_runs").fetchone()
    assert run["cause"] == "token_rejected"
    assert ("it was sent" if way == "ibkr" else "Nothing was sent") in run["detail"], run
    header = collection_status(jobs_data(conn, home=home_of(conn), scheduled=True,
                                         now=datetime(2026, 10, 21, tzinfo=UTC)),
                               configured=True, demo=False, newest=None,
                               today=date(2026, 10, 21), requested=False,
                               remedy="Restart it.", token_saved=None)
    assert "cannot be" in header["message"] and "IBKR rejected" in header["message"], header


def test_a_run_that_fails_before_its_claim_is_recorded_where_the_status_reads(
    conn, ctx, tmp_path, monkeypatch,
):
    """A job lock that cannot be opened (its folder unwritable, here a file in
    its place) stops a run before any row of it exists. It is a fault beside the
    heartbeat, which the collection status reads, so the page does not go on
    showing the last run while no job can start, and it clears once a claim
    lands."""
    from optjournal.collection import jobs_data

    _only(monkeypatch, tmp_path / "home", "market")
    blocked = ctx.home.job_lock("market").parent
    blocked.parent.mkdir(parents=True, exist_ok=True)
    blocked.write_text("not a folder", encoding="utf-8")
    with pytest.raises(OSError):
        runner.run_job(jobs.job_for(jobs.Role.CALENDAR), ctx=ctx)
    data = jobs_data(conn, home=home_of(conn), now=datetime.now(UTC), scheduled=True)
    assert [d["fact"] for d in data["degraded"]] == ["claim"]
    blocked.unlink()
    runner.run_job(jobs.job_for(jobs.Role.CALENDAR), ctx=ctx)
    assert jobs_data(conn, home=home_of(conn), now=datetime.now(UTC),
                     scheduled=True)["degraded"] == []


def test_a_fetch_log_flex_cannot_read_is_said_where_the_status_reads(conn, ctx):
    """A damaged fetch log reads as empty, which turns IBKR's request cooldown
    off: every fetch proceeds as if none had run. That fails open on purpose, so
    a bad sidecar never stops collection, and the collection status reads the
    damage from the archive, for as long as it lasts."""
    from optjournal.collection import jobs_data

    def faults() -> list:
        return jobs_data(conn, home=home_of(conn), now=datetime.now(UTC),
                         scheduled=True)["degraded"]

    ctx.home.archive.mkdir(parents=True, exist_ok=True)
    log = ctx.home.archive / FETCH_STATE
    log.write_text("{not json", encoding="utf-8")
    [fault] = faults()
    assert fault["fact"] == "fetch_log" and FETCH_STATE in fault["detail"], fault
    log.write_text("{}", encoding="utf-8")
    assert faults() == []


def test_the_fetch_that_rewrites_a_damaged_fetch_log_clears_its_fault(
    conn, ctx, tmp_path, monkeypatch, ibkr,
):
    """A damaged fetch log is damaged until a fetch writes it again, so the run
    whose fetch wrote it clears the fault. Left for the next run that asks IBKR,
    days off for the history import or a weekend's sync, the page would go on
    saying the cooldown is off while it is on."""
    from conftest import DEMO_STATEMENT, FLEX_ACCEPTED, as_real

    from optjournal import flex
    from optjournal.collection import jobs_data

    monkeypatch.setenv(HOME_ENV, str(tmp_path / "home"))
    reply = as_real(DEMO_STATEMENT, tmp_path).read_bytes()
    ibkr.answer = lambda stage, _q: FLEX_ACCEPTED if stage == "SendRequest" else reply
    ctx.home.archive.mkdir(parents=True, exist_ok=True)
    (ctx.home.archive / FETCH_STATE).write_text("{not json", encoding="utf-8")
    outcome = runner.run_job(jobs.job_for(jobs.Role.SYNC), ctx=ctx)
    assert outcome.status == "ok" and flex.fetch_log_damage(ctx.home.archive) is None, (
        "premise: the sync's fetch wrote the log again")
    assert jobs_data(conn, home=home_of(conn), now=datetime.now(UTC),
                     scheduled=True)["degraded"] == []


def test_a_fetch_from_the_command_line_that_rewrites_the_fetch_log_clears_its_fault(
    conn, ctx, tmp_path, monkeypatch, ibkr,
):
    """`optjournal fetch` spends a request on flex's budget and records no run,
    and the fetch log it writes again is mended all the same, so the status stops
    saying the cooldown is off."""
    from conftest import DEMO_STATEMENT, FLEX_ACCEPTED, as_real

    from optjournal import flex
    from optjournal.cli import main
    from optjournal.collection import jobs_data

    _only(monkeypatch, tmp_path / "home", "sync")
    ctx.home.archive.mkdir(parents=True, exist_ok=True)
    (ctx.home.archive / FETCH_STATE).write_text("{not json", encoding="utf-8")
    runner.run_job(jobs.job_for(jobs.Role.SYNC), ctx=ctx)
    [fault] = jobs_data(conn, home=home_of(conn), now=datetime.now(UTC), scheduled=True)["degraded"]
    assert fault["fact"] == "fetch_log", "premise: the damage is said"
    reply = as_real(DEMO_STATEMENT, tmp_path).read_bytes()
    ibkr.answer = lambda stage, _q: FLEX_ACCEPTED if stage == "SendRequest" else reply
    assert main(["fetch", "7000001", "--archive", str(ctx.home.archive)]) == 0
    assert flex.fetch_log_damage(ctx.home.archive) is None, "premise: the fetch wrote it again"
    assert jobs_data(conn, home=home_of(conn), now=datetime.now(UTC),
                     scheduled=True)["degraded"] == []


@pytest.mark.parametrize("cause", sorted(set(Cause) - {Cause.DECLINED, Cause.STOPPED,
                                                       Cause.WARNINGS}))
def test_every_cause_has_words_on_every_surface(tmp_path, monkeypatch, capsys, cause):
    """One classification, read by a table per surface, and a cause a surface has
    no words for fails the first time its stop reaches that surface. So a sync
    stopped for each cause is worded by the page, in the cause's tone, and by the
    command line, with no traceback. A declined run is a refusal, which each
    surface words by its kind, a stopped one is the scheduler's alone, and
    warnings stop nothing."""
    import json
    import urllib.request

    from optjournal import web
    from optjournal.cli import main

    class Stop(Exception):
        pass

    Stop.cause = cause
    monkeypatch.setattr(jobs, "sync_journal", lambda **_kw: (_ for _ in ()).throw(Stop("x")))
    db, raw = tmp_path / "j.db", tmp_path / "raw"
    with web.serve_ephemeral(db_path=db, archive_dir=raw, query_id="7000001") as base:
        request = urllib.request.Request(
            f"{base}/api/jobs/run", data=json.dumps({"job": "sync"}).encode(),
            headers={"Content-Type": "application/json", "Origin": base}, method="POST")
        with urllib.request.urlopen(request, timeout=30) as reply:
            said = json.loads(reply.read())
    assert said["message"] and said["tone"] in ("ok", "warn", "bad"), said

    code = main(["sync", "7000001", "--db", str(db), "--archive", str(raw)])
    err = capsys.readouterr().err
    assert code != 0 and err.strip() and "Traceback" not in err, err


def test_a_given_back_instant_is_retried_after_a_delay_not_on_the_next_tick():
    """Due again, but only once `RETRY_AFTER_S` has passed since the attempt."""
    from zoneinfo import ZoneInfo

    from optjournal.runner import RETRY_AFTER_S

    # Wednesday 13:00 Dublin: a run after `market`'s 11:00 instant gave it back.
    now = datetime(2026, 8, 12, 13, 0, tzinfo=ZoneInfo("Europe/Dublin"))
    epoch = int(now.timestamp())
    back = {"market": [epoch - 2 * 3600]}
    soon = _due(now, last_try={"market": epoch - 60}, given_back=back)
    assert "market" not in _names(soon), "a given-back instant retried on the next tick"
    later = _due(now, last_try={"market": epoch - RETRY_AFTER_S}, given_back=back)
    assert "market" in _names(later), "a given-back instant was never retried"
    reason = next(d.reason for d in later if d.job.name == "market")
    assert "retry" in reason


def test_the_first_tick_after_a_wake_failing_does_not_cost_the_day(
    conn, ctx, clock, monkeypatch
):
    """End to end. The laptop wakes at 13:00 Dublin, the tick runs while DNS is
    still down and `market` fails, and the network is up a minute later. The
    retry `RETRY_AFTER_S` later serves the 11:00 instant the same day.
    """
    from zoneinfo import ZoneInfo

    wake = datetime(2026, 8, 12, 13, 0, tzinfo=ZoneInfo("Europe/Dublin"))

    def market(_x):
        if clock["t"] < wake + timedelta(seconds=30):
            return jobs.Outcome("failed", "URLError: nodename nor servname provided")
        return jobs.Outcome("ok", "5 fetched, 5 stored")

    _stub(monkeypatch, "market", market)
    monkeypatch.setattr(jobs, "JOBS", tuple(j for j in jobs.JOBS if j.name == "market"))
    add_run(conn, "market", status="ok", started_at="2026-08-11T10:00:00+00:00")

    for minute in range(60):
        clock["t"] = (wake + timedelta(minutes=minute)).astimezone(UTC)
        _pass(conn, ctx, clock["t"])

    instant = int(wake.replace(hour=11).timestamp())
    runs = [tuple(r) for r in conn.execute(
        "SELECT status, fired_for FROM job_runs WHERE started_at > '2026-08-12'"
        " ORDER BY id")]
    assert runs == [("failed", None), ("ok", instant)], (
        f"expected one failure and one retry that serves the 11:00 instant; got {runs}"
    )
    retry = conn.execute(
        "SELECT started_at FROM job_runs WHERE fired_for = ?", (instant,)).fetchone()[0]
    assert retry == (wake + timedelta(seconds=runner.RETRY_AFTER_S)).astimezone(
        UTC).isoformat(timespec="seconds")


def _hold_fetch_lock_briefly(monkeypatch):
    """The real fetch path, with the lock wait cut to none at all.

    Everything past the lock is blocked outright, so a test that got the lock by
    mistake fails loudly instead of reaching the keyring or IBKR.
    """
    from optjournal import flex, locks

    def blocked(*_a, **_k):
        raise AssertionError("got past the fetch lock: keyring/IBKR must not be reached")

    monkeypatch.setattr(flex, "read_token", blocked)
    monkeypatch.setattr(flex, "_download", blocked)
    monkeypatch.setattr(flex, "locked",
                        lambda path, **_: locks.locked(path, timeout_s=0))


def test_waiting_out_the_fetch_lock_is_busy_and_gives_the_sync_its_slot_back(
    conn, ctx, monkeypatch
):
    """A sync that never asked IBKR is not a failure and keeps no slot.

    Another holder (the page's Sync button, or a history chunk mid-generation) has
    `raw/.fetch.lock`, and the noon sync must not be lost to that contention.
    """
    from optjournal import locks
    from optjournal.runner import run_job

    _hold_fetch_lock_briefly(monkeypatch)
    instant = 1786310000
    with locks.locked(ctx.home.archive / FETCH_LOCK):
        run_job(jobs.job_by_name("sync"), ctx=ctx, fired_for=instant)
    row = conn.execute("SELECT status, cause, fired_for FROM job_runs").fetchone()
    assert row["status"] == "nothing", f"a lock wait was recorded {row['status']!r}"
    assert row["cause"] == Cause.BUSY
    assert row["fired_for"] is None, "a sync that never asked IBKR kept the day's slot"
    assert _failures(conn, "sync") == 0, "a lock wait counted toward the backoff"


def test_waiting_out_the_fetch_lock_is_busy_for_the_confirm_poll_too(
    conn, ctx, monkeypatch
):
    from conftest import add_statement

    from optjournal import locks

    _hold_fetch_lock_briefly(monkeypatch)
    monkeypatch.setenv("OPTJOURNAL_CONFIRM_QUERY_ID", "7000002")
    add_statement(conn)
    _failing(conn, "confirm", ledger.FAILURE_BACKOFF)
    with locks.locked(ctx.home.archive / FETCH_LOCK):
        runner.run_job(jobs.job_by_name("confirm"), ctx=ctx)
    row = conn.execute("SELECT status, cause FROM job_runs ORDER BY id DESC").fetchone()
    assert (row["status"], row["cause"]) == ("nothing", Cause.BUSY)
    assert _failures(conn, "confirm") == ledger.FAILURE_BACKOFF, (
        "the runner's busy run lifted the backoff")


def test_a_confirm_poll_converts_at_one_live_rate_per_currency(
    conn, ctx, monkeypatch, tmp_path
):
    """The job's own path, with no rate injected: a confirm carries no FX rate,
    so the confirm's estimate fetches one per currency, every base figure is
    converted at it, and the row is marked estimated."""
    from test_confirms import CONFIRM_XML

    from optjournal.marketdata import Quote

    quoted: list[str] = []

    def fetch_quote(symbol, **_k):
        quoted.append(symbol)
        return Quote(price=0.8795, at=1790244000, previous_close=None)

    _poll(conn, ctx, monkeypatch, tmp_path, CONFIRM_XML, fetch_quote)
    assert conn.execute("SELECT status FROM job_runs").fetchone()["status"] == "ok"
    assert quoted == ["USDEUR=X"], "not one live rate per currency"
    fill = conn.execute(
        "SELECT fx_rate_to_base, proceeds_base, ib_commission_base,"
        " fx_rate_estimated FROM trades WHERE trade_id = '1000000840'").fetchone()
    assert tuple(fill) == pytest.approx((0.8795, 980 * 0.8795, -1.393368 * 0.8795, 1))


def _poll(conn, ctx, monkeypatch, tmp_path, xml: str, fetch_quote) -> None:
    """Run the `confirm` job once on an EUR journal, IBKR answering `xml` and the
    FX source answering through `fetch_quote`."""
    from conftest import add_statement

    from optjournal import marketdata
    from optjournal.flex import FetchResult

    confirm = tmp_path / "confirm-20260924.xml"
    confirm.write_text(xml, encoding="utf-8")
    monkeypatch.setenv("OPTJOURNAL_CONFIRM_QUERY_ID", "7000002")
    monkeypatch.setattr(jobs, "fetch_confirms", lambda *_a, **_k: FetchResult(
        raw_path=confirm, raw_bytes=confirm.stat().st_size))
    monkeypatch.setattr(marketdata, "fetch_quote", fetch_quote)
    add_statement(conn)
    conn.commit()
    runner.run_job(jobs.job_by_name("confirm"), ctx=ctx)


def _unquoted(symbol, **_k):
    from optjournal.net import FetchError

    raise FetchError(f"{symbol} quote: HTTP Error 502")


def test_a_fill_the_poll_could_not_convert_is_named_in_its_detail(
    conn, ctx, monkeypatch, tmp_path
):
    """The run's detail is what the page's collection status and the log show of
    a poll, so a fill stored with no rate into the base is said there rather than
    only in a log line nobody reads."""
    from test_confirms import CONFIRM_XML

    _poll(conn, ctx, monkeypatch, tmp_path, CONFIRM_XML, _unquoted)
    run = conn.execute("SELECT status, detail FROM job_runs").fetchone()
    assert tuple(run) == ("ok", "1 new, 0 already known. 1 USD fill without"
                          " a rate into EUR: stored unconverted until the statement lands")


def test_a_confirm_row_without_a_trade_id_is_named_in_the_polls_detail(
    conn, ctx, monkeypatch, tmp_path
):
    from test_confirms import CONFIRM_XML

    xml = CONFIRM_XML.replace(' tradeID="1000000840"', "")
    _poll(conn, ctx, monkeypatch, tmp_path, xml, _unquoted)
    run = conn.execute("SELECT status, detail FROM job_runs").fetchone()
    assert tuple(run) == ("nothing", "0 new, 0 already known."
                          " 1 TradeConfirm row without trade_id: not stored")


def test_a_polls_warnings_are_cut_only_at_the_ledgers_cap(conn, ctx, monkeypatch, tmp_path):
    """Three fills the poll could not convert are each named in its row, whole,
    as a sync's warnings are: the ledger keeps a detail up to its one cap
    (`ledger.DETAIL_CAP`), and no job cuts its own shorter."""
    import re

    from test_confirms import CONFIRM_XML

    [fill] = re.findall(r"<TradeConfirm .*?/>", CONFIRM_XML, re.S)
    xml = CONFIRM_XML.replace(fill, "".join(
        fill.replace('"USD"', f'"{ccy}"').replace("840", f"84{n}")
        .replace(".01.01", f".01.0{n}") for n, ccy in enumerate(("USD", "GBP", "CHF"))))
    _poll(conn, ctx, monkeypatch, tmp_path, xml, _unquoted)
    detail = conn.execute("SELECT detail FROM job_runs").fetchone()["detail"]
    assert len(detail) < ledger.DETAIL_CAP and detail.endswith(
        " · 1 CHF fill without a rate into EUR: stored unconverted until the statement lands"
    ), detail


def test_a_prices_runs_failures_are_cut_only_at_the_ledgers_cap(conn, ctx, monkeypatch):
    """Every window that failed is named in the run's row, whole, up to the
    ledger's one cap (`ledger.DETAIL_CAP`)."""
    from optjournal.barplan import BackfillOutcome

    failures = tuple(f"SPX{n} 1d: HTTPError: HTTP Error 404: Not Found for that window"
                     for n in range(5))
    monkeypatch.setattr(jobs, "backfill_bars", lambda _db, fetch, now: BackfillOutcome(
        requested=9, written=5, failures=failures))
    runner.run_job(jobs.job_for(jobs.Role.PRICES), ctx=ctx)
    detail = conn.execute("SELECT detail FROM job_runs").fetchone()["detail"]
    assert len(detail) < ledger.DETAIL_CAP and detail.endswith(failures[-1]), detail


def test_a_confirm_date_the_reader_cannot_read_is_the_polls_refusal(
    conn, ctx, monkeypatch, tmp_path
):
    """Never stored as the text IBKR sent: the reply is refused, and the run's
    detail names the date."""
    from test_confirms import CONFIRM_XML

    xml = CONFIRM_XML.replace('expiry="20261030"', 'expiry="2026-10"')
    _poll(conn, ctx, monkeypatch, tmp_path, xml, _unquoted)
    run = conn.execute("SELECT status, cause, detail FROM job_runs").fetchone()
    assert tuple(run) == ("failed", "refused", "confirm-20260924.xml could not"
                          " be parsed: expiry='2026-10' is not a date")
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0


@pytest.mark.parametrize("error", ["busy", "unreachable"])
def test_a_confirm_poll_ibkr_could_not_answer_is_a_passing_failure_not_a_crash(
    conn, ctx, monkeypatch, error
):
    """A 1018 or a dropped connection is the schedule's to retry, recorded the way
    the sync records it, rather than a traceback in the log."""
    from conftest import add_statement

    from optjournal.flex import FlexBusy, FlexUnreachable

    raised = (FlexBusy("IBKR could not answer just now (error 1018)")
              if error == "busy" else FlexUnreachable("URL Error: timed out"))

    def fetch_confirms(*_a, **_k):
        raise raised

    monkeypatch.setenv("OPTJOURNAL_CONFIRM_QUERY_ID", "7000002")
    monkeypatch.setattr(jobs, "fetch_confirms", fetch_confirms)
    add_statement(conn)
    conn.commit()
    runner.run_job(jobs.job_by_name("confirm"), ctx=ctx)
    row = conn.execute("SELECT status, cause FROM job_runs").fetchone()
    assert (row["status"], row["cause"]) == ("failed", Cause.TRANSIENT)


def _confirm_due(conn, now) -> bool:
    """Whether `confirm` is due at `now`, read from the ledger as `reconcile` does."""

    return "confirm" in _names(runner.due_jobs(now, ledger.fold(conn), since=_LATER_S,
                                                has_statements=False))


_BUSY = "FetchLockTimeout: another process held .fetch.lock for more than 30s."


def test_a_busy_poll_is_retried_on_the_next_tick(conn, clock):
    """A busy run asked nothing, so it is not a poll. Counted as one, a confirm
    poll that met the fetch lock (a page Sync overlapping it) would push the next
    poll a whole 25-minute window out, and same-day fills would arrive that late.

    So the next tick tries again, at 15:31 for a busy run at 15:30. That costs no
    request, only another wait of at most `flex.FETCH_LOCK_WAIT_S` while the other
    fetch finishes. A run that did ask, and found nothing, brakes for the window.
    """
    clock["t"] = datetime(2026, 9, 30, 15, 0, tzinfo=UTC)        # 11:00 ET, a Wednesday
    add_run(conn, "confirm", status="nothing", detail="no new fills")
    clock["t"] += timedelta(minutes=30)
    add_run(conn, "confirm", status="nothing", detail=_BUSY,
               cause=Cause.BUSY)
    next_tick = clock["t"] + timedelta(minutes=1)
    assert _confirm_due(conn, next_tick), "a busy poll postponed the next one"

    add_run(conn, "confirm", status="nothing", detail="no new fills")
    assert not _confirm_due(conn, next_tick), (
        "a poll that asked and found nothing IS a poll, and brakes for the window")


def test_meeting_the_fetch_lock_does_not_lift_a_backoff(conn, clock):
    """A busy run is neither a failure nor a success, so it leaves the count alone.

    Reset by a busy run, a backed-off confirm that met the fetch lock once would
    be healthy again and poll on every tick. Nor does the busy run cost it the
    window: it asked nothing, so the attempt it stood for is made on the next
    tick.
    """

    def failures() -> int:
        return _failures(conn, "confirm")

    window = timedelta(seconds=jobs.job_by_name("confirm").schedule.every_s)
    start = datetime(2026, 9, 30, 15, 0, tzinfo=UTC)             # 11:00 ET
    asked: list[datetime] = []
    busy_at = None
    # A failing confirm asks once a window, so five failures take five windows.
    span = ledger.FAILURE_BACKOFF * window + timedelta(minutes=15)
    for minute in range(int(span.total_seconds()) // 60):
        clock["t"] = start + timedelta(minutes=minute)
        if not _confirm_due(conn, clock["t"]):
            continue
        if ledger.is_backed_off(failures()) and busy_at is None:
            busy_at = clock["t"]
            before = failures()
            add_run(conn, "confirm", status="nothing", detail=_BUSY,
               cause=Cause.BUSY)
            assert failures() == before, "a busy run changed the failure count"
            continue
        asked.append(clock["t"])
        add_run(conn, "confirm", status="failed", detail="StatementUnreadable")

    assert busy_at is not None, "the job never backed off, so nothing was tested"
    quick = ledger.FAILURE_BACKOFF
    assert len(asked) == quick + 1, f"{len(asked)} requests in {span}: {asked}"
    assert asked[quick] == busy_at + timedelta(minutes=1), (
        "the attempt a busy run stood for waited a window instead of the next tick")
    assert all(b - a >= window for a, b in zip(asked[quick - 1:], asked[quick:],
                                               strict=False)), (
        "a backed-off confirm asked IBKR more often than a healthy one")


def test_a_backed_off_sync_that_met_the_fetch_lock_keeps_its_day(conn, clock):
    """Keeping the backoff must not cost a broker job its instant. A backed-off
    `sync` has no retry of a claimed instant (a failed fetch may have reached
    IBKR), but a busy run asked nothing and gave the instant back, so it is still
    that instant's one attempt to make, `RETRY_BROKER_AFTER_S` later."""
    from zoneinfo import ZoneInfo

    sync = jobs.job_by_name("sync")
    noon = datetime(2026, 9, 30, 12, 0, tzinfo=ZoneInfo("Europe/Dublin"))
    for day in range(ledger.FAILURE_BACKOFF, 0, -1):
        clock["t"] = (noon - timedelta(days=day)).astimezone(UTC)
        add_run(conn, "sync", status="failed", detail="URLError",
                   fired_for=int(clock["t"].timestamp()))
    clock["t"] = (noon + timedelta(seconds=30)).astimezone(UTC)
    add_run(conn, "sync", status="nothing", detail=_BUSY,
            cause=Cause.BUSY, gave_back=int(noon.timestamp()))

    def due(at):
        folded = ledger.fold(conn)
        assert ledger.is_backed_off(folded["sync"].failures), "the busy run lifted the backoff"
        return [d for d in runner.due_jobs(at, folded, since=_LATER_S, has_statements=False)
                if d.job is sync]

    assert due(clock["t"] + timedelta(minutes=1)) == [], "retried on the next tick"
    assert due(clock["t"] + timedelta(seconds=runner.RETRY_AFTER_S)) == [], (
        "a sync retried inside the statement cooldown, which closes its day")
    later = due(clock["t"] + timedelta(seconds=runner.RETRY_BROKER_AFTER_S))
    assert [d.fired_for for d in later] == [int(noon.timestamp())], (
        "a backed-off sync lost its day to another fetch holding the lock")


def test_a_backed_off_sync_that_met_a_mistyped_period_keeps_its_count_and_its_day(
    conn, ctx, clock,
):
    """A period declined before anything is asked of IBKR is neither a failure
    nor a recovery, and no attempt. So a typo leaves a backed-off `sync` its
    count, neither deepening the backoff nor lifting it, and leaves its instant
    the one attempt it still has, made `RETRY_BROKER_AFTER_S` after the typo."""
    from dataclasses import replace
    from zoneinfo import ZoneInfo

    sync = jobs.job_by_name("sync")
    noon = datetime(2026, 9, 30, 12, 0, tzinfo=ZoneInfo("Europe/Dublin"))
    for day in range(ledger.FAILURE_BACKOFF, 0, -1):
        clock["t"] = (noon - timedelta(days=day)).astimezone(UTC)
        add_run(conn, "sync", status="failed", detail="URLError",
                fired_for=int(clock["t"].timestamp()))
    clock["t"] = (noon + timedelta(seconds=30)).astimezone(UTC)
    outcome = runner.run_job(jobs.job_by_name("sync"), ctx=replace(ctx, from_date="20260105"))
    assert (outcome.status, outcome.cause) == ("nothing", Cause.DECLINED), outcome

    folded = ledger.fold(conn)
    assert folded["sync"].failures == ledger.FAILURE_BACKOFF, (
        "a declined run counted toward the backoff, or lifted it")
    later = clock["t"] + timedelta(seconds=runner.RETRY_BROKER_AFTER_S)
    assert [d.fired_for for d in runner.due_jobs(later, folded, since=_LATER_S,
                                                 has_statements=False)
            if d.job is sync] == [
        int(noon.timestamp())], "a declined run spent a backed-off sync's one attempt"


# --------------------------------------------------------------------------
# The IBKR budget, over a week with the network down.
# --------------------------------------------------------------------------


def test_a_week_offline_never_asks_ibkr_faster_than_a_healthy_week(
    conn, ctx, clock, tmp_path, monkeypatch
):
    """A backoff that is not terminal must still not hammer IBKR.

    The real `sync` and `confirm` jobs, the real reconciler ticking every 60 s from
    Monday 00:00 to the next Monday, and the real Flex client. Only the socket is
    replaced: every request fails the way it does with no network, and is counted.

    What the numbers mean. Backed off, `sync` makes one attempt per scheduled noon,
    and `confirm` asks once per 25-minute window from its first failure, the
    cadence a WORKING poll keeps. So an outage costs at most what a healthy week
    spends, and no two confirm requests are closer than a window.
    """
    from urllib.parse import parse_qs, urlsplit
    from zoneinfo import ZoneInfo

    from conftest import add_statement

    from optjournal import flex, settings
    from optjournal.clock import OPEN_H, OPEN_M, POLL_END_H, POLL_END_M, in_poll_window, poll_end
    from optjournal.net import FetchError

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv(HOME_ENV, str(home))
    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    monkeypatch.delenv("OPTJOURNAL_CONFIRM_QUERY_ID", raising=False)
    settings.update(ctx.home, confirm_query_id="7000002")
    add_statement(conn)                      # the confirm poll needs a base currency
    add_run(conn, "sync", status="ok", started_at="2026-10-02T11:00:00+00:00")
    monkeypatch.setattr(jobs, "JOBS", tuple(
        j for j in jobs.JOBS if j.name in ("sync", "confirm")))
    monkeypatch.setattr(flex, "read_token", lambda: "not-a-real-token")

    asked: list[tuple[datetime, str]] = []

    def offline(url, **_kw):
        query = parse_qs(urlsplit(url).query).get("q", ["?"])[0]
        asked.append((clock["t"], query))
        raise FetchError("IBKR: URLError: <urlopen error [Errno 8] nodename nor "
                         "servname provided, or not known>")

    monkeypatch.setattr(flex, "get", offline)

    start = datetime(2026, 10, 5, tzinfo=UTC)                      # a Monday
    for minute in range(7 * 24 * 60):
        clock["t"] = start + timedelta(minutes=minute)
        _pass(conn, ctx, clock["t"])

    sync = [t for t, q in asked if q == ctx.query_id]
    confirm = [t for t, q in asked if q == "7000002"]
    assert len(sync) + len(confirm) == len(asked), "a request for an unknown query"

    # `sync`: the Saturday it missed is caught up on the first tick, and retried
    # every `RETRY_BROKER_AFTER_S` while the failure is transient until it backs
    # off; then one request per scheduled noon (Tuesday to Saturday). So at most a
    # healthy week plus the backoff's retries.
    dublin = ZoneInfo("Europe/Dublin")
    assert runner.RETRY_BROKER_AFTER_S == 20 * 60
    assert [t.astimezone(dublin).strftime("%a %H:%M") for t in sync] == [
        "Mon 01:00", "Mon 01:20", "Mon 01:40", "Mon 02:00", "Mon 02:20",
        "Tue 12:00", "Wed 12:00", "Thu 12:00", "Fri 12:00", "Sat 12:00"]
    assert len(sync) <= 5 + ledger.FAILURE_BACKOFF

    # `confirm`: at most a healthy week's polls, each session's in its window and
    # the one after it that collects the session's last fills (`runner._window_due`),
    # which comes within a cadence and a tick of the window's end.
    every_s = jobs.job_by_name("confirm").schedule.every_s
    session_s = ((POLL_END_H * 60 + POLL_END_M) - (OPEN_H * 60 + OPEN_M)) * 60
    healthy_week = 5 * (session_s // every_s + 2)
    assert len(confirm) <= healthy_week, (
        f"{len(confirm)} confirm requests in a week offline, against "
        f"{healthy_week} for a healthy week"
    )
    gaps = [(b - a).total_seconds() for a, b in zip(confirm, confirm[1:], strict=False)]
    assert min(gaps) >= every_s, (
        "a failing confirm poll asked IBKR more often than a healthy one"
    )
    after = [t for t in confirm if not in_poll_window(t)]
    assert all(0 < t.timestamp() - poll_end(int(t.timestamp())) <= every_s + 60
               for t in after), "a confirm request out of session"
    sessions = {t.astimezone(ZoneInfo(_ET)).date() for t in after}
    assert len(sessions) == len(after), "two confirm requests after one session's window"
    # And it is not parked: every session of the week was tried.
    assert len({t.astimezone(ZoneInfo(_ET)).date() for t in confirm}) == 5


def test_confirm_poll_queues_new_option_entries_once_when_prompts_are_enabled(
    conn, ctx, monkeypatch, tmp_path
):
    from test_confirms import CONFIRM_XML

    from optjournal import settings
    from optjournal.marketdata import Quote

    settings.update(ctx.home, journal_prompts=True)
    quote = Quote(price=0.88, at=1790244000, previous_close=None)
    for _ in range(2):
        _poll(conn, ctx, monkeypatch, tmp_path, CONFIRM_XML.replace("U0000000", "U1"),
              lambda *_a, **_kw: quote)
        assert [row[0] for row in conn.execute("SELECT trade_id FROM journal_prompt_fills")] == [
            "1000000840"]
