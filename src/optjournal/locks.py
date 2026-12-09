"""Cross-process locks, and the one atomic write for the files more than one
process writes.

A `threading.Lock` serialises two requests in one server process. It does
nothing about two processes, and two are the ordinary case: the server's
scheduler and its page run jobs while a command at a terminal fetches, syncs or
migrates the same journal and archive.

WHY AN OS FILE LOCK RATHER THAN A LOCK TABLE OR A PID FILE. Both supported
backends -- POSIX `flock` and Windows `msvcrt.locking` -- are released by the
kernel when the holder dies, so a crashed process cannot leave the journal
wedged. A lock row in SQLite or a pid file both can, and both then need a
staleness heuristic that is itself a source of bugs. The locks are advisory,
which is fine: every writer here is this project's own code.
"""

from __future__ import annotations

import contextlib
import errno
import importlib
import logging
import os
import tempfile
import time
from collections.abc import Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import Any, BinaryIO

# Dynamic because mypy validates this module on both platforms and does not
# read an `os.name` test: a conditional import would make Windows mypy inspect
# POSIX-only `fcntl` (and POSIX mypy Windows-only `msvcrt`) against the wrong
# platform stubs.
_locker: Any = importlib.import_module("msvcrt" if os.name == "nt" else "fcntl")

log = logging.getLogger(__name__)

#: Long enough for anything a lock covers by default (a migration, an archive
#: write, a save of the settings, a journal moved home by `prepare`), short enough
#: that a wedged process surfaces as an error rather than a hang. A lock whose
#: holder takes longer passes its own.
DEFAULT_TIMEOUT_S = 120

#: Fast enough that contention is invisible to a person, slow enough not to spin
#: a core while the holder works.
_POLL_S = 0.05


class LockTimeout(RuntimeError):
    """Another holder, in this process or another, held the lock for longer than
    the timeout allowed.

    Raised rather than proceeding, because every caller of this module is
    protecting something that must not happen twice -- a spent IBKR request, a
    schema migration. Continuing anyway would defeat the point of asking.
    """


def _try_lock(handle: BinaryIO) -> bool:
    """Acquire the first byte without waiting; False means another holder.

    `msvcrt.locking` locks bytes from the current file position, while `flock`
    locks the file as a whole. The sidecar is created with one byte below so the
    Windows range always exists.
    """
    if os.name == "nt":
        handle.seek(0)
        try:
            _locker.locking(handle.fileno(), _locker.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                return False
            raise
        return True

    try:
        _locker.flock(handle.fileno(), _locker.LOCK_EX | _locker.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _unlock(handle: BinaryIO) -> None:
    if os.name == "nt":
        handle.seek(0)
        _locker.locking(handle.fileno(), _locker.LK_UNLCK, 1)
    else:
        _locker.flock(handle.fileno(), _locker.LOCK_UN)


@contextlib.contextmanager
def locked(path: Path, *, timeout_s: float = DEFAULT_TIMEOUT_S) -> Iterator[None]:
    """Hold an exclusive cross-process lock on `path` for the block.

    `path` is a lock FILE, not the resource: locking the database or the state
    file itself would mean opening it for write just to coordinate, and an empty
    sidecar cannot be corrupted by the locking.

    Waits up to `timeout_s` for another holder, because most callers would rather
    wait than refuse; `timeout_s=0` refuses at once. Implemented with signal-free
    polling: neither backend provides a timeout, and an alarm would not be safe on
    a non-main thread, which the web server's handlers are. The wait is measured
    on the monotonic clock rather than by counting sleeps, each of which
    overshoots.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # Append mode never truncates, so two processes racing to create the file
    # cannot blank each other's. Windows locks a byte range rather than an inode,
    # so ensure byte zero exists; its value is otherwise irrelevant.
    with open(path, "a+b") as handle:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"\0")
            handle.flush()
        deadline = time.monotonic() + timeout_s
        first = True
        while True:
            if _try_lock(handle):
                break
            if time.monotonic() >= deadline:
                raise LockTimeout(f"{path.name} was held for more than {timeout_s:g}s")
            if first:
                log.debug("waiting for %s", path.name)
                first = False
            time.sleep(_POLL_S)
        try:
            yield
        finally:
            _unlock(handle)


#: What the code running now holds that no request may be made under (`holding`).
HELD: ContextVar[str | None] = ContextVar("held", default=None)


@contextlib.contextmanager
def holding(what: str) -> Iterator[None]:
    """No request (`net.get`) while this block runs, since one would hold `what`
    for as long as it takes: `db.write`'s unit holds the journal's write lock.
    Per thread: a worker thread started inside the block is not refused."""
    token = HELD.set(what)
    try:
        yield
    finally:
        HELD.reset(token)


def write_atomic(path: Path, data: bytes) -> None:
    """Write `data` to `path` whole or not at all.

    Into a file of a unique name beside `path`, then renamed onto it, so a process
    killed or a disk filling mid-write leaves the old file rather than a torn one,
    and a writer that takes no lock (an older version still running) cannot rename
    this one's file away. The staging file is removed when anything fails.
    """
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
