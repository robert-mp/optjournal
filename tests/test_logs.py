"""`logs`: the rotating log a supervised `serve` writes, on every platform."""

from __future__ import annotations

from pathlib import Path

import pytest

from optjournal import scheduler
from optjournal.config import LOGS, Home


def test_the_log_rotates_because_macos_will_not(tmp_path):
    """`newsyslog` only touches files in `/etc/newsyslog.conf`, so nothing in a
    user's home directory is ever rotated. A scheduler logging every tick would
    otherwise append to one file forever.

    Read off the handler rather than by writing 2 MB: the question is whether
    rotation is CONFIGURED, not whether Python's handler works.
    """
    import logging

    from optjournal import logs

    logs.configure(logging.WARNING, Home.at(tmp_path))
    target = logs.log_path(Home.at(tmp_path))
    assert target.parent.is_dir()

    handler = next(
        h for h in logging.getLogger().handlers
        if isinstance(h, logging.handlers.RotatingFileHandler)
        and Path(h.baseFilename) == target
    )
    assert handler.maxBytes > 0, (
        "the handler has no size cap, so it never rotates -- which is the "
        "same as not having one on macOS"
    )
    assert handler.backupCount > 0, "rotation keeps no history"
    logging.getLogger("optjournal.test").info("a line for the log")
    handler.flush()
    assert "a line for the log" in target.read_text(encoding="utf-8")


def test_a_log_another_process_holds_keeps_every_record(tmp_path, monkeypatch):
    """Windows refuses to rename a file another process has open.

    The stdlib handler closes its stream, shifts the backups, and then fails on
    the rename, so the record is dropped; every later record past the cap does the
    same, and each attempt shifts the backups again. Simulated with the error
    Windows raises (`PermissionError`, WinError 32) on the one rename that moves
    the live file, with a tiny cap so a few records cross it.
    """
    import logging

    with pytest.MonkeyPatch.context() as holding:
        target, handler = _rotating(tmp_path, monkeypatch, PermissionError(
            13, "The process cannot access the file because it is being used by "
            "another process"), holding)
        log = logging.getLogger("optjournal.test.rotation")
        for n in range(20):
            log.warning("record %02d, long enough that a handful cross the cap", n)
        handler.flush()
        written = target.read_text(encoding="utf-8")
        missing = [n for n in range(20) if f"record {n:02d}" not in written]
        assert not missing, (
            f"records {missing} were dropped while another process held the log"
        )

    # Released: the next record past the cap rotates as normal.
    log.warning("after the other process let go")
    handler.flush()
    rotated = target.with_name(target.name + ".1")
    assert rotated.exists(), "rotation was never retried once the file was free"
    assert "record 19" in rotated.read_text(encoding="utf-8")
    assert "after the other process let go" in target.read_text(encoding="utf-8")


def _rotating(tmp_path, monkeypatch, refusal, renaming=None):
    """The journal's log with a tiny cap and its live file's rename failing with
    `refusal` (patched through `renaming`, `monkeypatch` by default), and the
    handler."""
    import logging
    import os

    from optjournal import logs

    monkeypatch.setattr(logs, "MAX_BYTES", 300)
    logs.configure(logging.WARNING, Home.at(tmp_path))
    target = logs.log_path(Home.at(tmp_path))
    handler = next(
        h for h in logging.getLogger().handlers
        if isinstance(h, logging.handlers.RotatingFileHandler)
        and Path(h.baseFilename) == target
    )

    def refusing(real):
        def rename(src, dst, *args, **kwargs):
            if Path(src) == target:
                raise refusal
            return real(src, dst, *args, **kwargs)
        return rename

    renaming = renaming or monkeypatch
    renaming.setattr(os, "rename", refusing(os.rename))
    renaming.setattr(os, "replace", refusing(os.replace))
    return target, handler


def test_a_held_log_says_once_that_it_runs_past_its_cap(tmp_path, monkeypatch, capsys):
    """The held file is written past its cap, which is the right trade, but not
    silently: the first refused rotation is reported, and only the first."""
    import logging

    target, handler = _rotating(tmp_path, monkeypatch, PermissionError(
        13, "The process cannot access the file because it is being used by "
        "another process"))
    log = logging.getLogger("optjournal.test.held")
    for n in range(20):
        log.warning("record %02d, long enough that a handful cross the cap", n)
    handler.flush()
    written = target.read_text(encoding="utf-8")
    assert all(f"record {n:02d}" in written for n in range(20))
    said = capsys.readouterr().err
    assert said.count("could not rotate") == 1, said


def test_a_rotation_that_fails_for_another_reason_is_reported(tmp_path, monkeypatch,
                                                              capsys):
    """Only a held file is written past the cap. A full disk or a missing folder
    is the logging failure it is, through the handler's own error report."""
    import errno
    import logging

    target, handler = _rotating(tmp_path, monkeypatch, OSError(
        errno.ENOSPC, "No space left on device"))
    log = logging.getLogger("optjournal.test.full")
    for n in range(20):
        log.warning("record %02d, long enough that a handful cross the cap", n)
    handler.flush()
    assert target.stat().st_size <= handler.maxBytes, "written past its cap"
    said = capsys.readouterr().err
    assert "No space left on device" in said, said
    assert "held elsewhere" not in said, said


def test_configuring_the_log_twice_does_not_duplicate_every_line(tmp_path):
    """`serve` is callable more than once in a process (the suite does it
    routinely), and stacked handlers write every line N times, which corrupts
    the one artefact a reader trusts when something has gone wrong.
    """
    import logging

    from optjournal import logs

    logs.configure(logging.WARNING, Home.at(tmp_path))
    logs.configure(logging.WARNING, Home.at(tmp_path))
    target = logs.log_path(Home.at(tmp_path))
    handlers = [
        h for h in logging.getLogger().handlers
        if isinstance(h, logging.handlers.RotatingFileHandler)
        and Path(h.baseFilename) == target
    ]
    assert len(handlers) == 1, f"{len(handlers)} handlers on one file"


def test_a_log_that_cannot_be_opened_does_not_stop_the_journal(tmp_path):
    """Observability must not break the thing it observes.

    A journal whose log directory is unwritable must still serve. Provoked with a
    FILE where the directory should be, which is the bluntest available version of
    "mkdir failed".
    """
    import logging

    from optjournal import logs

    (tmp_path / LOGS).write_text("not a directory", encoding="utf-8")
    logs.configure(logging.WARNING, Home.at(tmp_path))
    assert not [h for h in logging.getLogger().handlers
                if isinstance(h, logging.handlers.RotatingFileHandler)
                and Path(h.baseFilename) == logs.log_path(Home.at(tmp_path))]


def test_a_running_scheduler_leaves_evidence_in_the_log(tmp_path):
    """A live scheduler says in the log that it started and that it stopped.

    `reconcile` logs only when something is DUE, and on a quiet tick nothing is,
    so without these lines a supervised `serve` working perfectly writes a log of
    exactly 0 bytes. A log that is empty because all is well is indistinguishable
    from a log that is empty because the loop is dead.

    The heartbeat in `job_heartbeat` is the machine-readable answer to "is the loop
    alive"; these two lines are the human-readable one.
    """
    import logging

    from optjournal import jobs, logs

    logs.configure(logging.WARNING, Home.at(tmp_path))
    target = logs.log_path(Home.at(tmp_path))
    handler = next(
        h for h in logging.getLogger().handlers
        if isinstance(h, logging.handlers.RotatingFileHandler)
        and Path(h.baseFilename) == target
    )
    clock = scheduler.Scheduler(
        ctx=jobs.Context(Home(tmp_path / "q.db", tmp_path / "raw")),
        tick_s=30,                       # so no tick fires during the test
    )
    clock.start()
    clock.stop()
    handler.flush()
    written = target.read_text(encoding="utf-8")

    assert "scheduler starting" in written, (
        "a scheduler that starts leaves no trace in the log, so an empty log "
        "cannot be told from a dead loop"
    )
    assert "scheduler stopping" in written, (
        "a scheduler that stops leaves no trace, so a log ending mid-stream cannot "
        "be told from a crash"
    )
    from optjournal.jobs import JOBS

    assert f"{len(JOBS)} job(s)" in written, (
        "the startup line does not say which jobs are registered"
    )
