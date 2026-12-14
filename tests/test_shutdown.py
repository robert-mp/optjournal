"""`optjournal serve` under a real signal, in a real subprocess.

WHY A SUBPROCESS AND A REAL SIGNAL. The defect these tests catch lives in the
interaction between CPython's signal delivery, which is always on the main thread,
and `socketserver.shutdown`, which waits on an event only `serve_forever` can set.
Nothing short of sending the signal to a running server can see it.

THE DEFECT, shown with the bare stdlib, so the result is about `socketserver` and
not about this package:

    serve_forever on the MAIN thread:  HANDLER ENTERED, still alive 3s later
                                       (shutdown() never returned)
    serve_forever on a THREAD:         SHUTDOWN RETURNED, exited in 1.0s

`socketserver`'s own docstring states it: "This must be called while serve_forever()
is running in another thread, or it will deadlock."

WHY IT MATTERS. `serve` holds a scheduler. On the deadlocking shape `clock.stop()`
never runs, so the heartbeat keeps advancing while the listener is dead, which
inverts the one honesty signal the scheduler provides. Then launchd's `ExitTimeOut`
SIGKILLs, orphaning the in-flight run's `running` row on every NORMAL stop.
"""

from __future__ import annotations

import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import ROOT, as_real, connect_migrated

from optjournal.cli import EXIT_ERROR, EXIT_RESTART
from optjournal.config import Home
from optjournal.demo import write_demo_statement
from optjournal.ingest import ingest_file
from optjournal.logs import log_path

#: The installed console script, which is what the launcher's `uv run` runs. The entry
#: point rather than `python -c "serve(...)"`, because the signal handling is
#: installed by `serve`, but whether the MAIN thread reaches it is a property of
#: how the process was started.
CLI = (
    ROOT / ".venv" / "Scripts" / "optjournal.exe"
    if os.name == "nt"
    else ROOT / ".venv" / "bin" / "optjournal"
)

#: Generous. A correct `serve` exits in about 0.5s and the deadlocking shape never
#: exits at all, so anything in between is a clear verdict rather than a flake.
EXIT_BUDGET_S = 15


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture()
def journal(tmp_path) -> Path:
    """A demo journal and its archive in a scratch directory, never the real
    archive. `serve` starts no scheduler for a demo journal, so a server over it
    is idle when signalled.
    """
    statement = write_demo_statement(tmp_path / "demo", tmp_path / "demo.db")
    conn = connect_migrated(tmp_path / "demo.db")
    ingest_file(conn, statement)
    conn.commit()
    conn.close()
    return tmp_path / "demo.db"


def _serve(journal: Path, port: int, *, unbuffered: bool = True) -> subprocess.Popen[str]:
    if os.name != "nt" and not CLI.exists():
        pytest.skip(f"{CLI} is not installed; run `uv sync`")
    # Windows console scripts are small .exe launchers which start Python as a
    # child. GenerateConsoleCtrlEvent targets a process group, and targeting the
    # launcher does not guarantee its child receives Ctrl+Break. Exercise the
    # application process directly there; on POSIX retain the installed script
    # because that is what the launcher runs.
    command = (
        [sys.executable, "-m", "optjournal.cli"]
        if os.name == "nt"
        else [str(CLI)]
    )
    env = {name: value for name, value in os.environ.items() if name != "PYTHONUNBUFFERED"}
    return subprocess.Popen(
        [*command, "serve", "--port", str(port), "--db", str(journal),
         "--archive", str(journal.parent / "raw")],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
        # Unbuffered, or `print()` to a pipe is block-buffered and the startup
        # banner never arrives. The launcher sets PYTHONUNBUFFERED for the same
        # reason; a shell or launchd that sends the output to a file does not.
        env={**env, "PYTHONUNBUFFERED": "1"} if unbuffered else env,
        creationflags=(
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            if os.name == "nt" else 0
        ),
    )


def _wait_until_bound(proc: subprocess.Popen[str], port: int) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            pytest.fail(f"serve exited before binding:\n{proc.communicate()[0]}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.1)
    proc.kill()
    pytest.fail("serve never bound its port")


if os.name == "nt":
    _STOP_CASES = [
        pytest.param(signal.SIGBREAK, signal.CTRL_BREAK_EVENT, id="CTRL_BREAK")
    ]
else:
    _STOP_CASES = [
        pytest.param(signal.SIGTERM, signal.SIGTERM, id="SIGTERM"),
        pytest.param(signal.SIGINT, signal.SIGINT, id="SIGINT"),
        pytest.param(signal.SIGHUP, signal.SIGHUP, id="SIGHUP"),
    ]


def _stop(proc: subprocess.Popen[str]) -> None:
    if os.name == "nt":
        proc.send_signal(signal.CTRL_BREAK_EVENT)
    else:
        proc.send_signal(signal.SIGTERM)


@pytest.mark.parametrize(("handled", "sent"), _STOP_CASES)
def test_serve_exits_promptly_on_a_signal(journal, handled, sent):
    """Every stop signal, because they arrive from different places.

    `SIGINT` is Ctrl-C at a terminal. `SIGTERM` is what launchd sends to stop the
    service. `SIGHUP` is the Terminal window closing, which is how the Start file
    says to stop optjournal. On Windows the stop is Ctrl+Break, the console event a
    parent can send to a new process group.
    """
    port = _free_port()
    proc = _serve(journal, port)
    _wait_until_bound(proc, port)

    started = time.monotonic()
    proc.send_signal(sent)
    try:
        output = proc.communicate(timeout=EXIT_BUDGET_S)[0]
    except subprocess.TimeoutExpired:
        proc.kill()
        pytest.fail(
            f"serve was still alive {EXIT_BUDGET_S}s after {handled.name}. That is the "
            "socketserver deadlock: shutdown() called from a signal handler waits "
            "on an event only serve_forever can set, and serve_forever is on the "
            "main thread. Run it on a thread and block the main thread on an Event."
        )
    elapsed = time.monotonic() - started

    assert proc.returncode == 0, (
        f"serve exited {proc.returncode} on {handled.name}, not 0 -- its supervisor "
        f"reads a non-zero exit as a crash and respawns:\n{output}"
    )
    assert elapsed < EXIT_BUDGET_S, f"took {elapsed:.1f}s"


@pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="no SIGHUP on Windows")
def test_a_serve_started_ignoring_hangups_keeps_serving_through_one(journal):
    """Started as `nohup` starts it, SIGHUP ignored from its parent, which asks
    it to outlive the terminal: a hangup leaves it serving, and SIGTERM still
    stops it."""
    port = _free_port()
    inherited = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        proc = _serve(journal, port)
    finally:
        signal.signal(signal.SIGHUP, inherited)
    try:
        _wait_until_bound(proc, port)
        proc.send_signal(signal.SIGHUP)
        # Past the stop poll that would have seen it.
        time.sleep(1.5)
        serving = proc.poll() is None
    finally:
        _stop(proc)
        output = proc.communicate(timeout=EXIT_BUDGET_S)[0]
    assert (serving, proc.returncode) == (True, 0), output


def _post_restart(port: int) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("POST", "/api/restart")
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


def test_restart_now_exits_with_the_code_the_launcher_starts_again_on(journal,
                                                                     monkeypatch):
    """The page's Restart now through a real `serve`: answered first, then the
    exit `launcher/app.py` reads as "start me again", and the start again binds
    the port the last run answered on, which on Windows it does without
    SO_REUSEADDR (see `web._Server`)."""
    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    port = _free_port()
    proc = _serve(journal, port)
    try:
        _wait_until_bound(proc, port)
        status, reply = _post_restart(port)
        assert (status, reply["ok"]) == (202, True), reply
        output = proc.communicate(timeout=EXIT_BUDGET_S)[0]
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == EXIT_RESTART, output
    again = _serve(journal, port)
    try:
        _wait_until_bound(again, port)
    finally:
        _stop(again)
        again.communicate(timeout=EXIT_BUDGET_S)


def test_a_second_serve_cannot_take_the_port_the_first_is_serving_on(journal):
    """On Windows the SO_REUSEADDR that `http.server` sets lets a second socket
    bind a port another is listening on, so two launches at once (a double-click
    while the first start installs) would run two servers and two schedulers on
    one journal. The second must fail to bind and exit, and the first serve on."""
    port = _free_port()
    first = _serve(journal, port)
    try:
        _wait_until_bound(first, port)
        second = _serve(journal, port)
        try:
            output = second.communicate(timeout=EXIT_BUDGET_S)[0]
        except subprocess.TimeoutExpired:
            second.kill()
            pytest.fail(f"a second serve shared port {port} with the first, and was "
                        f"still serving {EXIT_BUDGET_S}s later")
        assert (second.returncode, "Could not bind" in output) == (EXIT_ERROR, True), output
        assert first.poll() is None, "the first serve stopped"
    finally:
        _stop(first)
        first.communicate(timeout=EXIT_BUDGET_S)


@pytest.mark.skipif(os.name == "nt", reason="a serve run by hand on Windows refuses")
def test_restart_now_restarts_a_serve_the_launcher_does_not_run(journal, monkeypatch):
    """From a shell or under launchd nothing reads the restart exit code, so
    there `serve` starts itself again: the same process, so whatever waits on it
    keeps waiting, a second startup, and the port it left. The reply names the
    boot the page waits to see replaced, and the new process answers another.
    Its output goes to a pipe without the launcher's unbuffered streams, as a
    redirected shell's or launchd's log does, and keeps both startups and the
    line between them."""
    monkeypatch.delenv("OPTJOURNAL_SUPERVISED", raising=False)
    port = _free_port()
    proc = _serve(journal, port, unbuffered=False)

    def boot() -> str | None:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            conn.request("GET", "/api/ping")
            return json.loads(conn.getresponse().read()).get("boot")
        except (OSError, http.client.HTTPException, ValueError):
            return None
        finally:
            conn.close()

    try:
        _wait_until_bound(proc, port)
        status, reply = _post_restart(port)
        assert (status, reply["ok"]) == (202, True), reply
        deadline = time.monotonic() + EXIT_BUDGET_S
        again = None
        while time.monotonic() < deadline and again in (None, reply["boot"]):
            time.sleep(0.1)
            again = boot()
        assert proc.poll() is None, "serve exited rather than starting again"
    finally:
        _stop(proc)
        output = proc.communicate(timeout=EXIT_BUDGET_S)[0]
    assert again not in (None, reply["boot"]), (
        f"no new server answered on the port within {EXIT_BUDGET_S}s:\n{output}")
    assert ("Restarting optjournal" in output, output.count("loopback only")) == (True, 2), output
    assert proc.returncode == 0, output


@pytest.mark.skipif(os.name != "nt", reason="a serve run by hand restarts itself here")
def test_restart_now_is_refused_where_nothing_would_start_serve_again(journal,
                                                                     monkeypatch):
    """Run by hand on Windows rather than by the launcher, a restart would only
    stop it."""
    monkeypatch.delenv("OPTJOURNAL_SUPERVISED", raising=False)
    port = _free_port()
    proc = _serve(journal, port)
    try:
        _wait_until_bound(proc, port)
        status, reply = _post_restart(port)
        # Past the stop poll that would have seen a restart.
        time.sleep(1.5)
        serving = proc.poll() is None
    finally:
        _stop(proc)
        proc.communicate(timeout=EXIT_BUDGET_S)
    assert (status, reply["kind"], serving) == (409, "refused", True)
    assert proc.returncode == 0


#: A serve whose scheduler, as it is stopped, asks the listener for a reply. It
#: runs no job, so nothing it holds reaches the network.
_ORDER_SERVE = """
import urllib.request
from pathlib import Path

from optjournal import jobs, scheduler, web

jobs.JOBS = ()
stop = scheduler.Scheduler.stop


def asking_first(self, *args, **kwargs):
    try:
        urllib.request.urlopen("http://127.0.0.1:{port}/api/ping", timeout=2).close()
        print("ANSWERED", flush=True)
    except OSError as exc:
        print(f"GONE {{exc!r}}", flush=True)
    return stop(self, *args, **kwargs)


scheduler.Scheduler.stop = asking_first
web.serve(db_path=Path({db!r}), archive_dir=Path({archive!r}), query_id=None, port={port},
          scheduler=True)
"""


def test_the_scheduler_is_stopped_before_the_listener_goes_away(tmp_path):
    """ORDER, and it is the reason the heartbeat can be trusted.

    If the listener died first and the scheduler kept ticking, the heartbeat would
    keep advancing while the journal served nothing, saying the app is alive when
    it is not. So the listener still answers at the moment the scheduler stops.
    """
    journal = _real_journal(tmp_path)
    port = _free_port()
    proc = _python(_ORDER_SERVE.format(
        db=str(journal), archive=str(tmp_path / "raw"), port=port))
    try:
        _wait_until_bound(proc, port)
        _stop(proc)
        output = proc.communicate(timeout=EXIT_BUDGET_S)[0]
    finally:
        proc.kill()
    assert "scheduler on" in output and "ANSWERED" in output, output


def test_the_stop_wait_is_interruptible_rather_than_bare():
    """A bare `Event.wait()` on the main thread is not interruptible on Windows.

    CPython runs signal and console-control handlers on the main thread only, so a
    main thread parked in an uninterruptible lock acquire cannot run the handler,
    and nothing but the handler would set the event it waits on. Whether that
    deadlocks depends on whether the signal arrives before or after the wait is
    entered, so on Windows it shows as flakiness.

    Pinned as SOURCE because the race cannot be reproduced on POSIX, where the
    wait is interruptible and every one of these tests passes either way. A hazard
    that only one platform can demonstrate needs the guard on both.
    """
    import io
    import re
    import tokenize

    source = (ROOT / "src" / "optjournal" / "web.py").read_text(encoding="utf-8")
    body = tokenize.untokenize(
        token for token in tokenize.generate_tokens(io.StringIO(source).readline)
        if token.type != tokenize.COMMENT)
    assert re.search(
        r"while stopping\.reason is None:\s*time\.sleep\(0?\.\d+\)",
        body,
    ), (
        "serve() no longer polls for the stop on a short sleep. A blocking wait on "
        "Windows parks the main thread where the console-control handler cannot "
        "run, so Ctrl+Break never stops the process"
    )


def test_the_signal_handler_takes_no_lock():
    """A handler that takes a lock can deadlock the thread it interrupted.

    CPython runs a signal handler on the main thread BETWEEN TWO BYTECODES,
    which can be inside `Event.wait` just as it re-acquires that event's lock.
    A handler calling `Event.set` then waits for a lock its own thread holds and
    never gets it, so `serve` stays alive after SIGTERM, and every later signal
    runs into the same wait. `print` has the same shape (the stdout buffer's
    lock is not reentrant). So the handler only records the signal, and the main
    loop, which polls, does everything else.

    Pinned as SOURCE, like the Windows wait above, because the window is a few
    bytecodes every 200 ms and cannot be hit on demand. Checked with `ast`, over
    the calls the handler makes.
    """
    import ast
    import inspect
    import textwrap

    from optjournal import web

    tree = ast.parse(textwrap.dedent(inspect.getsource(web.serve)))
    handler = next(node for node in ast.walk(tree)
                   if isinstance(node, ast.FunctionDef) and node.name == "_bye")
    called = {
        call.func.attr if isinstance(call.func, ast.Attribute) else getattr(call.func, "id", "?")
        for call in ast.walk(handler) if isinstance(call, ast.Call)
    }
    assert called <= {"append"}, (
        f"the signal handler calls {sorted(called - {'append'})}, which can wait on a "
        "lock the interrupted main thread already holds"
    )


def _real_journal(tmp_path: Path) -> Path:
    """A journal of a real account's statement, because the demo journal gets no
    scheduler and its IBKR jobs are refused."""
    statement = write_demo_statement(tmp_path / "demo", tmp_path / "scratch.db")
    journal = tmp_path / "journal.db"
    conn = connect_migrated(journal)
    ingest_file(conn, as_real(statement, tmp_path))
    conn.commit()
    conn.close()
    return journal


def _python(script: str) -> subprocess.Popen[str]:
    """`script` in a Python of its own, in its own process group on Windows, so
    `_stop` reaches it alone."""
    return subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
        creationflags=(
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            if os.name == "nt" else 0
        ),
    )


#: How long the injected job waits on its stop flag. Past `EXIT_BUDGET_S`, so a
#: `serve` whose stop did not reach the run in flight cannot pass by being quick.
_SLOW_JOB_S = 40

#: Bootstraps a `serve` whose scheduler has exactly one job, which touches
#: `{started}` and waits on its run's stop flag, the checkpoint a history import's
#: pause is.
#:
#: A SUBPROCESS WITH THE REGISTRY SWAPPED, rather than an in-process call, for the
#: reason the rest of this file is subprocesses: CPython delivers signals to the
#: main thread, and whether the main thread is reachable is a property of how the
#: process was started. Only the job's WORK is faked. The scheduler, the tick, the
#: signal handler, the join and the listener are all the real ones.
#:
#: The poll window is forced open so due-ness does not depend on the wall clock.
#: Otherwise a run outside US market hours never has a job in flight to signal.
_SLOW_SERVE = """
from pathlib import Path

from optjournal import clock, jobs, web

clock.in_poll_window = lambda now: True
jobs.JOBS = (
    jobs.Job(
        name="market",
        run=lambda ctx: (Path({started!r}).touch(), ctx.runs.stop.wait({sleep}),
                         jobs.Outcome("nothing", "stopped"))[2],
        schedule=jobs.InSession(every_s=60),
        role=jobs.Role.CALENDAR,
        label="economic calendar",
    ),
)
web.serve(db_path=Path({db!r}), archive_dir=Path({archive!r}), query_id=None,
          port={port}, scheduler=True)
"""


@pytest.mark.parametrize("sent", [pytest.param(case.values[1], id=case.id)
                                  for case in _STOP_CASES if case.id != "SIGINT"])
def test_serve_exits_promptly_with_a_job_still_running(tmp_path, sent):
    """A BUSY SCHEDULER MUST NOT WEDGE THE STOP.

    The case that matters happens during a trading session, when a tick is
    mid-fetch as the signal arrives.

    The stop reaches the run in flight at its checkpoint, and `serve` waits for
    it rather than abandoning it, so the run is recorded and its row is not left
    `running` for the next start to call interrupted. The job waits on its stop
    flag for longer than the budget, so a stop that did not reach it fails.
    """
    journal = _real_journal(tmp_path)
    running = tmp_path / "running"
    port = _free_port()
    proc = _python(_SLOW_SERVE.format(
        started=str(running), sleep=_SLOW_JOB_S, db=str(journal),
        archive=str(journal.parent / "raw"), port=port,
    ))
    _wait_until_bound(proc, port)
    # Once the tick has claimed the job and entered its wait, so the signal
    # genuinely arrives mid-work rather than before the scheduler started anything.
    _wait_for(running, "the scheduler's run never started")

    started = time.monotonic()
    proc.send_signal(sent)
    try:
        output = proc.communicate(timeout=EXIT_BUDGET_S)[0]
    except subprocess.TimeoutExpired:
        proc.kill()
        output = (proc.communicate()[0] or "").strip()
        pytest.fail(
            f"serve did not exit {EXIT_BUDGET_S}s after the stop signal while a job "
            f"was running. A busy tick must not hold the process open: the "
            f"scheduler's join is bounded and its thread is a daemon. Output:\n"
            f"{output}"
        )
    elapsed = time.monotonic() - started
    assert elapsed < EXIT_BUDGET_S, f"took {elapsed:.1f}s with a job in flight"
    # The scheduler's own stop line is a LOG record, which `serve` routes to
    # logs/, so stdout cannot carry it. The banner can, and it is what proves this
    # ran with a live scheduler rather than passing as an idle server would.
    assert "scheduler on" in output, (
        "this serve had no scheduler, so a job was never in flight and the test "
        f"proves nothing:\n{output}"
    )
    assert proc.returncode == 0, (
        f"serve exited {proc.returncode} with a job in flight, not 0 -- a supervisor "
        f"reads that as a crash and respawns:\n{output}"
    )
    conn = connect_migrated(journal)
    assert [tuple(r) for r in conn.execute("SELECT job, status FROM job_runs")] == [
        ("market", "nothing")], "the run in flight was abandoned, not finished"
    conn.close()


def _wait_for(path: Path, never: str) -> None:
    deadline = time.monotonic() + EXIT_BUDGET_S
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert path.exists(), never


#: How long the stop waits for a run that never reaches a checkpoint, in
#: `_HUNG_SERVE`: short, so the test is.
_HUNG_BOUND_S = 2

#: Bootstraps a `serve` whose scheduler's one job never reaches a checkpoint: it
#: sleeps past every bound, as a fetch hung past its own timeouts would.
_HUNG_SERVE = """
import time
from pathlib import Path

from optjournal import clock, jobs, web

def _hang(ctx):
    Path({started!r}).touch()
    time.sleep({sleep})
    return jobs.Outcome("nothing", "woke")

clock.in_poll_window = lambda now: True
web.STOP_WAIT_S = {bound}
jobs.JOBS = (
    jobs.Job(name="market", run=_hang, schedule=jobs.InSession(every_s=60),
             role=jobs.Role.CALENDAR, label="economic calendar"),
)
web.serve(db_path=Path({db!r}), archive_dir=Path({archive!r}), query_id=None,
          port={port}, scheduler=True)
"""


def test_a_hung_run_holds_the_stop_for_one_bound_not_two(tmp_path):
    """A run that never reaches a checkpoint is waited for once, for the stop's
    one bound, which the scheduler's own join shares: the bound the page's
    restart wait is sized by (`web.RESTART_WAIT_S`). Then the server exits and
    leaves the run for the next start to call interrupted."""
    journal = _real_journal(tmp_path)
    started = tmp_path / "started"
    port = _free_port()
    proc = _python(_HUNG_SERVE.format(
        started=str(started), sleep=_SLOW_JOB_S, bound=_HUNG_BOUND_S, db=str(journal),
        archive=str(journal.parent / "raw"), port=port))
    try:
        _wait_until_bound(proc, port)
        _wait_for(started, "the scheduler's run never started")
        stopped = time.monotonic()
        _stop(proc)
        try:
            output = proc.communicate(timeout=2 * _HUNG_BOUND_S)[0]
        except subprocess.TimeoutExpired:
            proc.kill()
            pytest.fail(f"serve's stop outlived twice its bound of {_HUNG_BOUND_S}s "
                        f"with a run hung:\n{proc.communicate()[0]}")
        elapsed = time.monotonic() - stopped
    finally:
        if proc.poll() is None:
            proc.kill()
    assert (proc.returncode, elapsed >= _HUNG_BOUND_S) == (0, True), (elapsed, output)


#: Bootstraps a supervised `optjournal serve` whose one job, run from the page,
#: holds a write open until `{until}` is true, and returns what the calendar job
#: it stands in for returns, which the page's reply to it reads, worded
#: `{reply_s}` seconds late, as a loaded machine may. No schedule makes it due
#: (the poll window is forced shut), so the page's request is the only run.
_PAGE_RUN_SERVE = """
import time
from pathlib import Path

from optjournal import cli, clock, db, events, jobs, web

_says = web._says

def _late(*args):
    time.sleep({reply_s})
    return _says(*args)

web._says = _late

def _write(ctx):
    with db.write(ctx.home.journal) as conn:
        conn.execute("INSERT INTO watchlist (symbol, added_at) VALUES (?, ?)",
                     ("ZZZZ", "2026-12-01T00:00:00+00:00"))
        Path({started!r}).touch()
        while not ({until}):
            time.sleep(0.05)
    done = events.Refreshed(stored=1, error=None,
                            ahead=events.Ahead(stored=0, days=1, placing=events.MEASURED))
    return jobs.Outcome(jobs.RunStatus.OK, jobs._refreshed(done, None))

clock.in_poll_window = lambda now: False
jobs.JOBS = (
    jobs.Job(name="market", run=_write, schedule=jobs.InSession(every_s=60),
             role=jobs.Role.CALENDAR, label="economic calendar"),
)
raise SystemExit(cli.main(["serve", "--port", "{port}", "--db", {db!r},
                           "--archive", {archive!r}]))
"""


def _post_run(port: int, job: str) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=_SLOW_JOB_S)
    try:
        conn.request("POST", "/api/jobs/run", json.dumps({"job": job}))
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


@pytest.mark.parametrize(("until", "waits", "reply_s"), [
    # A sync's ingest, say: no checkpoint inside the write, so the restart waits.
    pytest.param("Path({release!r}).exists()", True, 0, id="a-write-with-no-checkpoint"),
    # A history import's pause: the server's stop ends it there.
    pytest.param("ctx.runs.stop.is_set()", False, 0, id="a-run-at-its-checkpoint"),
    # The run has ended, and its handler thread, a daemon, is still writing the reply.
    pytest.param("ctx.runs.stop.is_set()", False, 1.5, id="a-reply-written-late"),
])
def test_a_restart_waits_for_a_run_the_page_started(tmp_path, monkeypatch, until, waits,
                                                    reply_s):
    """A restart (an update's, an import's, Restart now) asked while a run the
    page started is inside its write: the run ends at its next checkpoint, or
    is waited for when it has none, and only then does the server exit for the
    launcher, so the write lands, the run is recorded and the page gets its
    reply.

    Ended at its checkpoint, the server exits before the write is released,
    however long a busy runner takes: one whose stop did not reach the run
    never exits, and the suite's hang bound fails it."""
    import contextlib
    import threading

    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    journal = _real_journal(tmp_path)
    started, release = tmp_path / "started", tmp_path / "release"
    port = _free_port()
    proc = _python(_PAGE_RUN_SERVE.format(
        started=str(started), until=until.format(release=str(release)),
        reply_s=reply_s, db=str(journal), archive=str(journal.parent / "raw"), port=port))
    replies: list[tuple[int, dict]] = []

    def press_run() -> None:
        with contextlib.suppress(OSError):
            replies.append(_post_run(port, "market"))

    try:
        _wait_until_bound(proc, port)
        page = threading.Thread(target=press_run)
        page.start()
        _wait_for(started, "the page's run never entered its write")
        status, reply = _post_restart(port)
        assert (status, reply["ok"]) == (202, True), reply
        if waits:
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)
        else:
            proc.wait()
        serving = proc.poll() is None
        release.touch()
        output = proc.communicate()[0]
        page.join()
    finally:
        if proc.poll() is None:
            proc.kill()
    conn = connect_migrated(journal)
    runs = [tuple(r) for r in conn.execute("SELECT job, status FROM job_runs")]
    watched = [r[0] for r in conn.execute("SELECT symbol FROM watchlist")]
    conn.close()
    logged = log_path(Home(journal, journal.parent / "raw")).read_text(encoding="utf-8")
    assert (serving, proc.returncode, runs, watched) == (
        waits, EXIT_RESTART, [("market", "ok")], ["ZZZZ"]), output
    assert replies == [(200, {
        "ok": True, "tone": "ok",
        "message": "Calendar refreshed: 1 event stored. 0 events listed ahead."})]
    assert "Traceback" not in logged, logged


#: Bootstraps `optjournal serve` checking the `Host` of a request that names
#: `localhost` `{slow_s}` seconds late, as a loaded machine may, touching
#: `{checking}` as the check starts.
_SLOW_CHECK_SERVE = """
import time
from pathlib import Path

from optjournal import cli, web

_is_self = web._host_is_self

def _late(header, **bound):
    if header and header.startswith("localhost"):
        Path({checking!r}).touch()
        time.sleep({slow_s})
    return _is_self(header, **bound)

web._host_is_self = _late
raise SystemExit(cli.main(["serve", "--port", "{port}", "--db", {db!r},
                           "--archive", {archive!r}]))
"""


def test_a_restart_waits_for_a_request_it_is_still_checking(journal, monkeypatch):
    """A request the server took and is still checking when a restart comes is
    answered before the server exits: the stop waits for a request from where its
    handler starts, its Host and Origin checks included."""
    import contextlib
    import threading

    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    checking = journal.parent / "checking"
    port = _free_port()
    proc = _python(_SLOW_CHECK_SERVE.format(
        checking=str(checking), slow_s=1, port=port, db=str(journal),
        archive=str(journal.parent / "raw")))
    replies: list[int] = []

    def ping() -> None:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=EXIT_BUDGET_S)
        with contextlib.suppress(OSError, http.client.HTTPException):
            conn.request("GET", "/api/ping", headers={"Host": f"localhost:{port}"})
            replies.append(conn.getresponse().status)
        conn.close()

    try:
        _wait_until_bound(proc, port)
        page = threading.Thread(target=ping)
        page.start()
        _wait_for(checking, "the request never reached its Host check")
        status, reply = _post_restart(port)
        assert (status, reply["ok"]) == (202, True), reply
        output = proc.communicate(timeout=EXIT_BUDGET_S)[0]
        page.join(EXIT_BUDGET_S)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert (proc.returncode, replies) == (EXIT_RESTART, [200]), output


#: Bootstraps a supervised `optjournal serve` whose jobs run from the page: one
#: holds its run open until `{release}` exists, touching `{stopping}` once the
#: server's stop is set, and one does nothing. No schedule makes either due.
_STOPPING_SERVE = """
import time
from pathlib import Path

from optjournal import cli, clock, jobs

def _hold(ctx):
    Path({started!r}).touch()
    deadline = time.monotonic() + {sleep}
    while not Path({release!r}).exists() and time.monotonic() < deadline:
        if ctx.runs.stop.is_set():
            Path({stopping!r}).touch()
        time.sleep(0.05)
    return jobs.Outcome(jobs.RunStatus.OK, "held")

clock.in_poll_window = lambda now: False
jobs.JOBS = (
    jobs.Job(name="hold", run=_hold, schedule=jobs.InSession(every_s=60),
             role=jobs.Role.HISTORY, label="history import"),
    jobs.Job(name="prices", run=lambda ctx: jobs.Outcome(jobs.RunStatus.OK, "priced"),
             schedule=jobs.InSession(every_s=60), role=jobs.Role.PRICES, label="prices"),
)
raise SystemExit(cli.main(["serve", "--port", "{port}", "--db", {db!r},
                           "--archive", {archive!r}]))
"""


def test_a_run_asked_for_once_the_server_is_stopping_starts_nothing(tmp_path,
                                                                    monkeypatch):
    """The listener answers until the stop has waited for the runs in flight, so
    a run asked for meanwhile would start after the wait was counted, and nothing
    would wait for it. It is refused instead: nothing is claimed, and the reply
    says which stop it is."""
    import threading

    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    journal = _real_journal(tmp_path)
    started, stopping, release = (tmp_path / "started", tmp_path / "stopping",
                                  tmp_path / "release")
    port = _free_port()
    proc = _python(_STOPPING_SERVE.format(
        started=str(started), stopping=str(stopping), release=str(release),
        sleep=_SLOW_JOB_S, db=str(journal), archive=str(journal.parent / "raw"),
        port=port))
    try:
        _wait_until_bound(proc, port)
        page = threading.Thread(target=_post_run, args=(port, "hold"), daemon=True)
        page.start()
        _wait_for(started, "the page's first run never started")
        assert _post_restart(port)[0] == 202
        _wait_for(stopping, "the server never began to stop")
        status, reply = _post_run(port, "prices")
        release.touch()
        output = proc.communicate(timeout=EXIT_BUDGET_S)[0]
    finally:
        if proc.poll() is None:
            proc.kill()
    conn = connect_migrated(journal)
    runs = [tuple(r) for r in conn.execute("SELECT job, status FROM job_runs")]
    conn.close()
    assert (status, reply["kind"], reply["message"], runs, proc.returncode) == (
        503, "stopping", "the server is restarting, so nothing more starts until it is back.",
        [("hold", "ok")], EXIT_RESTART), output


@pytest.mark.parametrize("first", ["signal", "restart"])
def test_a_stop_the_reader_asked_for_is_never_a_restart(tmp_path, monkeypatch, first):
    """A signal (Ctrl+C, the window closed, launchd's stop) is the reader's stop,
    so the server exits 0 and the launcher does not start it again, whether a
    restart the page asked for came before it or comes while it waits for a run.
    One asked for once the server is stopping is refused and restarts nothing."""
    import threading

    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    journal = _real_journal(tmp_path)
    started, stopping, release = (tmp_path / "started", tmp_path / "stopping",
                                  tmp_path / "release")
    port = _free_port()
    proc = _python(_STOPPING_SERVE.format(
        started=str(started), stopping=str(stopping), release=str(release),
        sleep=_SLOW_JOB_S, db=str(journal), archive=str(journal.parent / "raw"),
        port=port))
    try:
        _wait_until_bound(proc, port)
        threading.Thread(target=_post_run, args=(port, "hold"), daemon=True).start()
        _wait_for(started, "the page's run never started")
        if first == "signal":
            _stop(proc)
            _wait_for(stopping, "the server never began to stop")
            status, reply = _post_restart(port)
        else:
            status, reply = _post_restart(port)
            _wait_for(stopping, "the server never began to stop")
            _stop(proc)
        release.touch()
        output = proc.communicate(timeout=EXIT_BUDGET_S)[0]
    finally:
        if proc.poll() is None:
            proc.kill()
    asked = (503, "stopping") if first == "signal" else (202, None)
    assert ((status, reply.get("kind")), proc.returncode) == (asked, 0), output


#: Bootstraps `optjournal serve` whose one job's finish the journal refuses while
#: `{refused}` exists, as a write lock held past the wait would. No schedule makes
#: it due (the poll window is forced shut), so the page's request is the only run.
_LOST_END_SERVE = """
import sqlite3
from pathlib import Path

from optjournal import cli, clock, jobs, ledger

_prune = ledger.prune_runs

def _refusing(conn, job):
    if Path({refused!r}).exists():
        raise sqlite3.OperationalError("database is locked")
    _prune(conn, job)

ledger.prune_runs = _refusing
clock.in_poll_window = lambda now: False
jobs.JOBS = (
    jobs.Job(name="market", run=lambda ctx: jobs.Outcome(jobs.RunStatus.OK, "Calendar refreshed."),
             schedule=jobs.InSession(every_s=60), role=jobs.Role.CALENDAR,
             label="economic calendar"),
)
raise SystemExit(cli.main(["serve", "--port", "{port}", "--db", {db!r},
                           "--archive", {archive!r}]))
"""


def test_a_stop_records_the_end_of_a_run_whose_finish_met_a_lock(tmp_path):
    """A run whose finish the journal refused keeps its end in the server, and a
    stop records it once more before the process goes, so a journal free by then
    reads the run as it ended rather than as a process that died."""
    journal = _real_journal(tmp_path)
    refused = tmp_path / "refused"
    refused.touch()
    port = _free_port()
    proc = _python(_LOST_END_SERVE.format(refused=str(refused), db=str(journal),
                                          archive=str(journal.parent / "raw"), port=port))
    try:
        _wait_until_bound(proc, port)
        status, reply = _post_run(port, "market")
        refused.unlink()
        _stop(proc)
        output = proc.communicate(timeout=EXIT_BUDGET_S)[0]
    finally:
        if proc.poll() is None:
            proc.kill()
    conn = connect_migrated(journal)
    runs = [tuple(r) for r in conn.execute("SELECT job, status, detail FROM job_runs")]
    conn.close()
    assert (status, reply["tone"], runs, proc.returncode) == (
        200, "ok", [("market", "ok", "Calendar refreshed.")], 0), output
