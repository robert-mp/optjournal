"""Where the application's log goes, and why it rotates itself.

MACOS ROTATES NOTHING for a launchd agent's `StandardOutPath`. `newsyslog` only
touches files listed in `/etc/newsyslog.conf` (plus `/etc/newsyslog.d/`), and
nothing there matches a user's home directory -- so a supervised long-running
process appends to one file forever. That is fine for a startup banner and fatal
for a scheduler logging every tick.

TWO OUTPUTS, TWO QUESTIONS, and they are deliberately not merged:

* stdout and stderr, which the terminal or the Start file's window shows.
  Answers "did the process start, and did it die saying anything?". Small, and
  written by `print` before any logging is configured.
* `optjournal.log` -- this module's rotating handler. Answers "what did the jobs
  do?". Every `log.info` from the reconciler and every recorded failure.

A LEAF: imports only `config`'s layout, so any layer may configure it.
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import sys
from pathlib import Path

from optjournal.config import Home

#: 2 MB per file. A tick logs nothing when nothing is due, so the realistic rate
#: is a handful of lines a day plus a burst per run; this is weeks of history.
MAX_BYTES = 2 * 1024 * 1024

#: Five backups beside the live file, so about 12 MB: enough to cover the days
#: before someone notices a job stopped working.
BACKUPS = 5


def log_path(home: Home) -> Path:
    """In the journal's folder rather than `~/Library/Logs`, so each journal, a
    scratch copy included, keeps its own log beside it."""
    return home.logs / "optjournal.log"


class _RotatingHandler(logging.handlers.RotatingFileHandler):
    """A `RotatingFileHandler` that keeps writing when the rename is refused.

    WINDOWS WILL NOT RENAME A FILE ANOTHER PROCESS HAS OPEN, and the stdlib
    handler does not survive that. Its `doRollover` closes the stream, shifts the
    backups, then fails on the last rename: the record is dropped, and so is every
    later record past `MAX_BYTES`, each attempt shifting the backups once more.

    So the live file is moved aside FIRST, before any backup is touched. If that
    is refused because the file is held, nothing has moved, the same file is
    reopened, the record is written, and the next record past the cap tries
    again. The file runs over its cap while it is held, which is the right trade
    for a log that exists to be read after something went wrong, and the first
    refusal of a hold says so. Any other failure is the handler's own error.
    """

    #: Whether this hold's refusal has been reported, so it is said once, not on
    #: every record past the cap.
    held = False

    def doRollover(self) -> None:
        if self.stream:
            self.stream.close()
            self.stream = None
        live = self.baseFilename
        aside = f"{live}.rotating"
        try:
            os.replace(live, aside)
        except PermissionError:
            self.stream = self._open()
            if not self.held:
                self.held = True
                self.handleError(logging.makeLogRecord({
                    "msg": "could not rotate %s, held elsewhere: writing past its cap",
                    "args": (live,)}))
            return
        self.held = False
        for n in range(self.backupCount - 1, 0, -1):
            if os.path.exists(f"{live}.{n}"):
                os.replace(f"{live}.{n}", f"{live}.{n + 1}")
        os.replace(aside, f"{live}.1")
        self.stream = self._open()


def configure(level: int, home: Home | None = None) -> None:
    """The process's logging: stderr at `level`, the CLI's -v and -q, and given
    `home`, a rotating file in its log folder at INFO (`log_path`).

    EACH HANDLER CARRIES ITS OWN LEVEL, and the root passes the lower of the two.
    A root level alone gates both, so the file's INFO would reach stderr too.

    The stderr handler is added only to a process with no handler yet, as
    `basicConfig` would, so `serve` asking for its file after the CLI's own setup
    keeps the console as the flags left it.

    Logs a warning rather than raising if the directory cannot be made: a journal
    that cannot write its log must still serve.

    Idempotent: called twice, it does not stack handlers. `serve` is callable more
    than once in a process (the test suite does it routinely), and duplicated
    handlers mean every line written N times.
    """
    top = logging.getLogger()
    if not top.handlers:
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(logging.Formatter("%(message)s"))
        console.setLevel(level)
        top.addHandler(console)
        top.setLevel(level)
    if home is None:
        return
    target = log_path(home)
    existing = [
        h for h in top.handlers
        if isinstance(h, logging.handlers.RotatingFileHandler)
        and Path(h.baseFilename) == target
    ]
    if existing:
        return
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        handler = _RotatingHandler(
            target, maxBytes=MAX_BYTES, backupCount=BACKUPS, encoding="utf-8",
        )
    except OSError as exc:
        logging.getLogger(__name__).warning(
            "could not open %s, continuing without a log file: %s", target, exc)
        return
    # A timestamp and a level, unlike the CLI's bare "%(message)s": this file is
    # read days later, when "when did it stop" is the actual question.
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    handler.setLevel(logging.INFO)
    top.addHandler(handler)
    # The root logger gates before handlers see anything, so a WARNING-level root
    # would drop the reconciler's INFO lines however this handler is set.
    if top.level > logging.INFO:
        top.setLevel(logging.INFO)
