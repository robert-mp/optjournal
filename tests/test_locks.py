"""Cross-process locking: the primitive, and the two races it closes.

The exclusion tests use real SUBPROCESSES rather than threads, because the racing
parties are separate processes (a command at a terminal and the server). A
`threading.Lock` cannot exclude them, and a thread-based test can pass against
code that does not either.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import DEMO_STATEMENT, ROOT, as_released

from optjournal.locks import LockTimeout, locked, write_atomic


def _run(body: str, *args: str, timeout: int = 60):
    """Run `body` in a child process with the project importable."""
    script = textwrap.dedent(body)
    return subprocess.run(
        [sys.executable, "-c", script, *args],
        capture_output=True, text=True, encoding="utf-8", cwd=str(ROOT), timeout=timeout,
        check=False,
    )


def test_the_lock_excludes_a_second_process(tmp_path):
    """The base guarantee, across a process boundary rather than a thread one."""
    lock = tmp_path / "x.lock"
    with locked(lock):
        proc = _run(
            """
            import sys
            from pathlib import Path
            from optjournal.locks import LockTimeout, locked
            try:
                with locked(Path(sys.argv[1]), timeout_s=0):
                    print("ACQUIRED")
            except LockTimeout:
                print("BLOCKED")
            """,
            str(lock),
        )
    assert proc.stdout.strip() == "BLOCKED", proc.stderr


def test_the_lock_is_released_for_the_next_process(tmp_path):
    lock = tmp_path / "x.lock"
    with locked(lock):
        pass
    proc = _run(
        """
        import sys
        from pathlib import Path
        from optjournal.locks import locked
        with locked(Path(sys.argv[1]), timeout_s=2):
            print("ACQUIRED")
        """,
        str(lock),
    )
    assert proc.stdout.strip() == "ACQUIRED", proc.stderr


def test_a_crashed_holder_does_not_wedge_the_journal():
    """The reason this is an OS lock and not a lock table or a pid file.

    A row in SQLite or a pid file survives the process that wrote it, so a crash
    leaves the journal locked until someone works out how to clear it, and the
    staleness heuristic that avoids that is itself a source of bugs. The KERNEL
    releases the file lock when the process exits abruptly.
    """
    import tempfile

    d = Path(tempfile.mkdtemp())
    lock = d / "x.lock"
    child = _run(
        """
        import os, sys
        from pathlib import Path
        from optjournal.locks import locked
        with locked(Path(sys.argv[1])):
            print("HOLDING", flush=True)
            os._exit(9)  # no finally blocks or graceful cleanup
        """,
        str(lock),
        timeout=30,
    )
    assert child.returncode != 0, "the child was supposed to be killed"

    # The lock must be free now, with no cleanup step in between.
    with locked(lock, timeout_s=2):
        pass


def test_a_timeout_raises_rather_than_proceeding(tmp_path):
    """Proceeding anyway would defeat the point of asking.

    Nothing behind this lock may happen twice: a spent IBKR request, a schema
    migration. Returning "could not lock, carrying on" would turn a
    correctness guard into a log line.
    """
    lock = tmp_path / "x.lock"
    with locked(lock), pytest.raises(LockTimeout) as caught:
        with locked(lock, timeout_s=0):
            pass
    assert str(caught.value) == "x.lock was held for more than 0s", (
        "a lock's timeout says what happened, and the holder may be this process")


def test_the_wait_is_measured_on_the_clock_not_by_counting_sleeps(tmp_path,
                                                                   monkeypatch):
    """Each 50ms sleep overshoots, so a count of sleeps runs behind the clock.

    Exaggerated here, where every sleep takes 0.2s. Counted in ticks, a 0.2s
    timeout would wait four sleeps, 0.8 seconds. On the clock it gives up after
    0.2s.
    """
    from optjournal import locks

    real_sleep = time.sleep
    monkeypatch.setattr(locks.time, "sleep", lambda s: real_sleep(0.2))
    lock = tmp_path / "x.lock"
    started = time.monotonic()
    with locked(lock), pytest.raises(LockTimeout):
        with locked(lock, timeout_s=0.2):
            pass
    assert time.monotonic() - started < 0.6


# --- the two races ----------------------------------------------------------


def test_two_processes_cannot_both_clear_the_fetch_cooldown(tmp_path):
    """THE REQUEST-BUDGET RACE, across real processes.

    `flex.fetch` checks the cooldown, downloads, and records the stamp only on
    success, so without the lock the window between "cleared" and "recorded"
    spans the whole request. Any two fetching processes can enter it, such as
    `optjournal sync` at a terminal while the server's scheduler syncs.

    Drives the REAL `flex.fetch`, with only the network stubbed. A test that
    reimplemented the check-download-record sequence with its own `locked()` call
    would pass against an unguarded `fetch`, testing its own scaffolding. So the
    child monkeypatches `read_token` and `_download` and then calls the real
    function, and the lock under test is the one the application takes.
    """
    from optjournal.ibkr import ACTIVITY

    stale = (datetime.now(UTC) - timedelta(seconds=ACTIVITY.cooldown_s + 60)).isoformat()
    (tmp_path / ".fetch-state.json").write_text(json.dumps({"Q": {"last_fetch": stale}}),
                                                encoding="utf-8")

    body = """
        import sys, time
        from pathlib import Path
        from optjournal import flex

        # Stub the network, keep everything else: no request is spent, and the
        # download takes long enough for a second process to collide with it.
        def _download(*_a):
            time.sleep(1.5)
            # The smallest body `fetch` accepts as a statement: one block,
            # stating its type, its account, its period and the base
            # currency ingest needs.
            return (b"<FlexQueryResponse type='AF'><FlexStatements count='1'>"
                    b"<FlexStatement accountId='U1' fromDate='20260105'"
                    b" toDate='20260109'><AccountInformation currency='USD'/>"
                    b"</FlexStatement></FlexStatements></FlexQueryResponse>")

        flex.read_token = lambda: "token"
        # `_download`, the module's one seam to IBKR, so neither subprocess can
        # reach the real endpoint.
        flex._download = _download

        try:
            flex.fetch("Q", archive_dir=Path(sys.argv[1]))
            print("FETCHED")
        except flex.FetchCooldown:
            print("REFUSED")
    """
    script = textwrap.dedent(body)
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(tmp_path)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
            cwd=str(ROOT),
        )
        for _ in range(2)
    ]
    outs = [p.communicate(timeout=60)[0].strip() for p in procs]

    assert outs.count("FETCHED") == 1, (
        f"both processes spent an IBKR request against a lockout budget: {outs}"
    )
    assert outs.count("REFUSED") == 1, outs


@pytest.mark.parametrize("entry", ["fetch", "fetch_confirms"])
def test_the_fetch_lock_is_held_from_the_cooldown_check_to_the_stamp(
        tmp_path, monkeypatch, entry):
    """A lock taken after the cooldown check, or released before the stamp is
    written, leaves the window the race above closes, for either query type, but
    one too narrow for two processes to hit reliably. So another holder is asked
    for the lock at the moment of each step, and must be refused at both."""
    from test_confirms import CONFIRM_XML

    from optjournal import flex
    from optjournal.config import FETCH_LOCK

    refused: dict[str, bool] = {}

    def asking_for_the_lock(step):
        def run(*args, **kwargs):
            try:
                with locked(tmp_path / FETCH_LOCK, timeout_s=0):
                    refused[step.__name__] = False
            except LockTimeout:
                refused[step.__name__] = True
            return step(*args, **kwargs)
        return run

    for step in (flex._check_cooldown, flex._record_fetch):
        monkeypatch.setattr(flex, step.__name__, asking_for_the_lock(step))
    body = DEMO_STATEMENT.read_bytes() if entry == "fetch" else CONFIRM_XML.encode()
    monkeypatch.setattr(flex, "read_token", lambda: "token")
    monkeypatch.setattr(flex, "_download", lambda *_a: body)

    getattr(flex, entry)("Q", archive_dir=tmp_path, from_date=None, to_date=None,
                         force=False, interactive=False)

    assert refused == {"_check_cooldown": True, "_record_fetch": True}


def test_a_migration_does_not_drop_a_view_from_under_a_reader(tmp_path):
    """THE HTTP 500 RACE.

    A migration that drops every view lets an overlapping request query a view
    another has just dropped, which reaches the browser as `HTTP 500: no such
    table: current_option_positions`. The migrator here migrates, again and
    again, a journal stamped as v0.5.4 left it, so every step since runs each time.

    A REAL reader holds no lock while it reads. `/api/state` migrates first and
    only then runs its SELECTs. A worker that ran `migrate` then `SELECT` would
    hold the lock while reading, and pass against a migration that drops every
    view. So readers and migrators are DELIBERATELY separate threads here, and
    must stay that way.

    The lock is still necessary, because two interleaved migrations are their own
    problem, but the load-bearing guard is `db._stale_views`. A migration drops
    only a view whose definition changed, so in the steady state it drops none.
    """
    import sqlite3
    import threading

    from optjournal.db import connect, migrate

    path = tmp_path / "j.db"
    conn = connect(path)
    migrate(conn)
    conn.close()

    errors: list[str] = []
    stop = threading.Event()
    guard = threading.Lock()

    def reader() -> None:
        # ONE long-lived connection, taking no lock, as a real request reads.
        c = connect(path)
        while not stop.is_set():
            try:
                c.execute("SELECT COUNT(*) FROM trade_orders").fetchone()
                c.execute("SELECT COUNT(*) FROM trade_legs").fetchone()
            except sqlite3.Error as exc:
                with guard:
                    errors.append(f"{type(exc).__name__}: {exc}")
        c.close()

    def migrator() -> None:
        while not stop.is_set():
            c = connect(path)
            migrate(as_released(c))
            c.close()

    threads = [threading.Thread(target=reader) for _ in range(3)]
    threads.append(threading.Thread(target=migrator))
    for t in threads:
        t.start()
    time.sleep(0.75)
    stop.set()
    for t in threads:
        t.join(timeout=30)

    assert not errors, (
        f"a migration dropped a view from under a reader: {sorted(set(errors))}"
    )


def test_busy_timeout_is_set_explicitly(tmp_path):
    """A number this journal chose, not sqlite3's inherited default.

    WAL allows one writer, so a second writer waits for the first, and gives up with
    "database is locked" once the timeout runs out. Two processes writing is the
    normal case here, such as the server's scheduled sync while a command writes at a
    terminal.
    """
    from optjournal.db import BUSY_TIMEOUT_MS, connect

    conn = connect(tmp_path / "j.db")
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == BUSY_TIMEOUT_MS
    conn.close()


def test_a_second_writer_waits_instead_of_failing(tmp_path):
    """The behaviour the pragma buys, asserted rather than assumed."""
    import sqlite3
    import threading

    from optjournal.db import connect, migrate

    path = tmp_path / "j.db"
    conn = connect(path)
    migrate(conn)
    conn.close()

    first = connect(path)
    first.execute("BEGIN IMMEDIATE")
    first.execute("INSERT OR IGNORE INTO watchlist (symbol, added_at) VALUES ('AAA','x')")

    outcome: dict[str, object] = {}

    def second() -> None:
        # Opened in this thread: sqlite3 connections have thread affinity.
        other = connect(path)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute(
                "INSERT OR IGNORE INTO watchlist (symbol, added_at) VALUES ('BBB','y')")
            other.commit()
            outcome["ok"] = True
        except sqlite3.OperationalError as exc:
            outcome["error"] = str(exc)
        finally:
            other.close()

    thread = threading.Thread(target=second)
    thread.start()
    time.sleep(0.1)          # hold the write lock, then let go
    first.commit()
    first.close()
    thread.join(timeout=30)

    assert outcome.get("ok"), (
        f"the second writer failed instead of waiting: {outcome.get('error')}"
    )
    conn = connect(path)
    rows = [r["symbol"] for r in conn.execute(
        "SELECT symbol FROM watchlist ORDER BY symbol")]
    conn.close()
    assert rows == ["AAA", "BBB"], "a write was lost"


def test_a_write_that_fails_keeps_the_old_file_and_leaves_no_staging_file(tmp_path,
                                                                          monkeypatch):
    """The settings file, the fetch state and every archive file are written
    through one helper. A failure before the rename keeps the old file whole and
    removes the staging file, and two writers never stage under one name."""
    import os

    target = tmp_path / "file.json"
    write_atomic(target, b"old")

    def rename_fails(*_a):
        raise OSError(28, "No space left on device")

    staged: list[str] = []
    made = os.replace
    monkeypatch.setattr(os, "replace", rename_fails)
    with pytest.raises(OSError, match="No space"):
        write_atomic(target, b"new")
    monkeypatch.setattr(os, "replace", lambda tmp, path: (staged.append(tmp), made(tmp, path)))
    write_atomic(target, b"one")
    write_atomic(target, b"two")
    assert target.read_bytes() == b"two"
    assert len(set(staged)) == 2, staged
    assert [p.name for p in tmp_path.iterdir()] == ["file.json"]
