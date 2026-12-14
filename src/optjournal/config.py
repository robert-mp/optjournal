"""Filesystem defaults, in one place.

Path policy is configuration, not command-line handling: the web server, the
demo generator, the tests and a caller embedding the library (a notebook)
learn where the journal lives without importing the CLI.

Layout policy, and why it is not obvious:

* ``raw/`` is the provenance root. Every report is ultimately derived from
  the statements in it, they are deduplicated by content hash, and
  replacing one costs an IBKR request against a lockout budget -- which
  makes them the least replaceable artefact in the tree.
* ``demo/`` holds synthetic data and is gitignored. It sits *beside* the
  real archive, never inside it: a generated statement landing in ``raw/``
  would be indistinguishable from a real one afterwards.
  ``optjournal.demo.assert_not_real`` enforces the separation.
"""

from __future__ import annotations

import enum
import os
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from optjournal.envelope import OLD, READY, STAGING, SUPERVISED_ENV
from optjournal.outcome import Cause

#: The code directory (the parent of ``src/``). What an update replaces, and
#: where a clone's journal, or an older download's, sits.
ROOT = Path(__file__).resolve().parent.parent.parent

#: Every variable of the journal's own, each named here once but the launcher's,
#: which are `envelope`'s because the previous release's launcher reads them too.
#:
#: Points the whole journal somewhere else: the database, the archive, the
#: settings file and the logs. Tests use it to keep off the developer's data.
HOME_ENV = "OPTJOURNAL_HOME"
#: The two Flex query ids, the step of their precedence after the command line
#: (`settings.read`).
QUERY_ID_ENV = "OPTJOURNAL_QUERY_ID"
CONFIRM_QUERY_ID_ENV = "OPTJOURNAL_CONFIRM_QUERY_ID"
#: Turns developer-only surfaces on for one session without touching the
#: settings file: `OPTJOURNAL_DEV=1 optjournal serve`.
DEV_ENV = "OPTJOURNAL_DEV"

#: The names a journal's files have in its home, each spelled here once. Every
#: release keeps them (`tests/fixtures/protocol.json`), because the previous
#: release's server and this code meet in the same files at an update.
JOURNAL = "journal.db"
ARCHIVE = "raw"
SETTINGS = ".optjournal.json"
SNAPSHOTS = "snapshots"
LOGS = "logs"
DEMO = "demo"
#: The database in the files SQLite keeps it in: `db.connect` opens it in WAL
#: mode, which keeps the two sidecars beside it.
JOURNAL_FILES = (JOURNAL, f"{JOURNAL}-wal", f"{JOURNAL}-shm")
#: Inside the archive: the fetch's lock and the stamps it keeps (`flex`), and
#: the folder of one lock per job (`runner`).
FETCH_LOCK = ".fetch.lock"
FETCH_STATE = ".fetch-state.json"
JOB_LOCKS = "jobs"

#: What a journal is made of, beside the code or in its home: what a move
#: carries (`install.relocate`), and what no release may name (`updates.stage`).
DATA_NAMES = (*JOURNAL_FILES, ARCHIVE, SETTINGS, SNAPSHOTS, LOGS, DEMO)


@dataclass(frozen=True)
class Home:
    """A journal's root, and every file in its layout.

    The database and the archive are the journal's root's `journal.db` and
    `raw/`, unless `--db` or `--archive` names another place. Every other file
    sits beside the database, so a journal served from a scratch folder keeps its
    settings, logs and records in that folder.
    """

    journal: Path
    archive: Path

    @classmethod
    def at(cls, root: Path) -> Home:
        """The journal kept in `root` the way every release keeps one."""
        return cls(root / JOURNAL, root / ARCHIVE)

    @property
    def root(self) -> Path:
        return self.journal.parent

    @property
    def settings(self) -> Path:
        """The reader's preferences (`settings`)."""
        return self.root / SETTINGS

    @property
    def settings_lock(self) -> Path:
        """What a save of the preferences holds across processes."""
        return self.root / ".optjournal.lock"

    @property
    def logs(self) -> Path:
        return self.root / LOGS

    @property
    def demo(self) -> Home:
        """The demo journal `optjournal demo` builds beside this one, whose
        statements sit in its folder itself rather than in a `raw/`."""
        folder = self.root / DEMO
        return Home(folder / JOURNAL, folder)

    def job_lock(self, name: str) -> Path:
        """The lock a run of job `name` holds (`runner.run_job`)."""
        return self.archive / JOB_LOCKS / f"{name}.lock"

    @property
    def last_start(self) -> Path:
        """What the last start could not do that the page asked for (`install`)."""
        return self.root / ".last-start.json"

    @property
    def serving(self) -> Path:
        """The port the newest server of this journal bound (`updates`)."""
        return self.root / ".serving.json"

    @property
    def pending_import(self) -> Path:
        """The reader's choice of a previous journal, for the next `prepare`."""
        return self.root / ".pending-import.json"

    @property
    def prepare_lock(self) -> Path:
        """What `prepare` holds for the whole of its run."""
        return self.root / ".prepare.lock"


def platform_home() -> Path:
    """Where a journal lives when nothing says otherwise: the OS's per-user
    application data folder, which no download, unzip or update touches."""
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "optjournal"


def is_clone(root: Path) -> bool:
    """Whether the code at `root` is a git clone: a developer's checkout, which
    updates by `optjournal update` rather than from a release and keeps its
    journal where it is."""
    return (root / ".git").exists()


class Swap(enum.StrEnum):
    """Where an update from a release stands in an install folder, as its files
    say (`swap_state`). The server stages a release beside the code; the launcher
    swaps it in between two runs of the server, entry by entry, the code it
    replaces waiting in `OLD-<version>` until the swap is whole."""

    #: Nothing staged.
    NONE = "none"
    #: A staging folder that holds no release yet: one being unpacked, or cut off.
    UNPACKING = "unpacking"
    #: A release staged whole, waiting for the launcher.
    STAGED = "staged"
    #: A swap that did not finish, its old code still waiting to go back: part of
    #: the install is one version and part the other.
    HALF = "half"


def swap_state(root: Path) -> Swap:
    """What the files at `root` say of an update from a release. `launcher/app.py`
    cannot import this and keeps the twin, which also says the version: the one
    staged, or the one a half swap was putting in. `tests/test_updates.py` holds
    the two to one answer."""
    staging = root / STAGING
    if not staging.exists():
        return Swap.NONE
    ready = staging / READY
    version = ready.read_text(encoding="utf-8").strip() if ready.exists() else ""
    # `stage` writes a version it checked against the release's tag, which is a
    # plain name. Anything else is no release, and must not become a path.
    staged = re.fullmatch(r"[\w.]+", version)
    if staged:
        old = root / f"{OLD}-{version}"
        if old.is_dir() and any(old.iterdir()):
            return Swap.HALF
    if _hidden_half(root):
        return Swap.HALF
    return Swap.STAGED if staged else Swap.UNPACKING


def _hidden_half(root: Path) -> bool:
    """A half swap that no `READY` names: a released server stages over one
    without refusing, clearing the staging first, so its marker is gone or
    names the release it staged, and the undo folder is the only word. That
    folder holds the launcher the swap replaced, because the launcher runs from
    the install and its own `launcher/` went in only after the one before it
    moved there, and it names a version newer than the code on disk, because
    only a newer release is ever staged; old code a finished swap could not
    delete names the version the disk already is, or an earlier one.
    `launcher/app.py` keeps the twin."""
    try:
        disk = version_key(current_version(root))
    except (OSError, ValueError, KeyError):
        disk = None
    for old in sorted(root.glob(f"{OLD}-*")):
        key = version_key(old.name[len(OLD) + 1:])
        if key and (not disk or key > disk) and (old / "launcher" / "app.py").is_file():
            return True
    return False


def version_key(version: str) -> tuple[int, ...] | None:
    """A plain version as something comparable, or None where it is not one.
    `updates` reads a release tag with it after shedding the `v`, and
    `launcher/app.py` keeps the twin of this one."""
    try:
        return tuple(int(part) for part in version.split("."))
    except ValueError:
        return None


def project(pyproject: str) -> dict[str, Any]:
    """The `[project]` table of a pyproject.toml's text: its `name` says whether
    the code is optjournal, its `version` which one."""
    return dict(tomllib.loads(pyproject).get("project", {}))


def version_of(pyproject: str) -> str:
    """The version a pyproject.toml's text holds, for this install and for
    `scripts/release`."""
    return str(project(pyproject)["version"])


def current_version(root: Path = ROOT) -> str:
    """The version of the code on disk, from `pyproject.toml`.

    Read from the file rather than from package metadata, because the metadata
    is written when `uv` installs the project and lags a swap until the next
    start; the file is what the swap replaced.
    """
    return version_of((root / "pyproject.toml").read_text(encoding="utf-8"))


def holds_journal(directory: Path) -> bool:
    """Whether `directory` holds a journal's data, as opposed to just code."""
    home = Home.at(directory)
    return any(p.exists() for p in (home.journal, home.archive, home.settings))


def home() -> Path:
    """Where a journal belongs: `$OPTJOURNAL_HOME`, else the per-user folder.

    What `install` moves a journal INTO. `data_home()` differs only while a
    journal sits beside the code.
    """
    override = os.environ.get(HOME_ENV)
    return Path(override) if override else platform_home()


def data_home() -> Path:
    """The directory the journal's data lives in, resolved at call time.

    `$OPTJOURNAL_HOME` first. Then the code directory IF it already holds a
    journal (a developer's clone, or an older download), so nothing moves under
    a running launchd agent or a test suite; `optjournal prepare`, which the
    launcher runs before the server starts, moves a download's journal home.
    Otherwise the per-user folder, so a download unzipped anywhere finds the
    same journal.
    """
    if not os.environ.get(HOME_ENV) and holds_journal(ROOT):
        return ROOT
    return home()


def default_home() -> Home:
    """The journal in `data_home()`, resolved per call like `data_home` itself,
    so it follows `$OPTJOURNAL_HOME`."""
    return Home.at(data_home())


def supervised() -> bool:
    """Whether the launcher started this process (`SUPERVISED_ENV`)."""
    return bool(os.environ.get(SUPERVISED_ENV))


def cannot_relaunch() -> str | None:
    """Why the launcher will not start this process again, or None when it will
    (`supervised`). What an update and a journal import need, since only the
    launcher puts files in place between two runs, and the sentence they are
    refused with."""
    if supervised():
        return None
    return ("this optjournal was not opened with its Start file, and only the Start file "
            "starts it again with an update or another journal in place.")


#: Whether a process here can replace itself with another and stay the same
#: process to whatever waits on it. Not on Windows, where `exec` starts a second
#: process that the console no longer holds.
REPLACES_ITSELF = os.name == "posix"


def restarts_itself() -> bool:
    """Whether a `serve` asked to restart starts itself again: one the launcher
    did not start, where it can replace itself with the command it was started as
    (`cli.cmd_serve`, `REPLACES_ITSELF`), so a shell or launchd keeps waiting on
    the same process."""
    return not supervised() and REPLACES_ITSELF


def cannot_restart() -> str | None:
    """Why this process cannot be restarted onto the code on disk, or None when
    it can: the launcher starts it again, or it starts itself (`restarts_itself`).
    The one check, and the one sentence, that the page's Restart now answers
    with."""
    return None if restarts_itself() else cannot_relaunch()


#: Which refusal a `Refused` is: what the page tells refusals apart by, and what
#: the server answers with one HTTP status each (`web._STATUS`).
RefusalKind = Literal[
    "alert",             # a watchlist alert level that is no price, or a pair always crossed
    "confirm_query_id",  # a Trade Confirmation query id that is no query id
    "current",           # a release that is not newer than this code
    "date",              # a watchlist earnings day that is no day
    "demo",              # what the demo journal never does, or demo data where real data is
    "host",              # a host this server neither binds nor answers
    "journal",           # a write-up the journal cannot store as sent
    "keyring",           # a token the OS keyring did not store
    "link",              # a link between two positions that cannot be one
    "newer",             # a journal a newer optjournal has stamped
    "older",             # a journal from before v0.2.0, which no step brings forward
    "period",            # a Flex period IBKR would refuse
    "query_id",          # an Activity Statement query id that is no query id
    "refused",           # an update, an import or a restart this install will not make
    "relocate",          # a journal move that would overwrite or split a journal
    "settings",          # a save over a settings file that does not parse
    "stale",             # a card or a write-up the statements since the page loaded changed
    "stopping",          # a run or a restart asked for once the server has begun to stop
    "symbol",            # a watchlist symbol that is no symbol
    "tastytrade",        # credentials that cannot be tastytrade's, or that it refused
    "tiles",             # a dashboard arrangement the grid cannot show
    "token",             # a value that cannot be a Flex token
    "written",           # a link that would leave a write-up showing on no card
]


class Refused(ValueError):
    """A request this journal declines by policy, with a reason for the reader:
    the one type every deliberate refusal raises, told apart by its `kind`.

    The command line exits for it without a traceback (`cli._worded`), and for
    no other ValueError, which is a bug and keeps its traceback. Here, in a leaf, so the
    modules that refuse can raise it without importing a surface. Raised before
    anything is asked of IBKR, so a run that meets one records it as asking
    nothing.
    """

    cause = Cause.DECLINED

    def __init__(self, kind: RefusalKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind
