"""Moving a journal into its home, and finding one a previous download left.

WHY THIS EXISTS: a journal beside the code leaves every download unzipped into
a new folder empty, so `config.data_home()` puts it in the per-user application
folder, and this module gets existing journals there.

Two ways a journal arrives, and they are treated differently on purpose:

* BESIDE THIS CODE. The reader unzipped the new version over the old one, or is
  running an old install. Moved by `prepare()` without asking: it is this
  install's own journal, and the launcher runs `prepare()` before the server
  starts, so nothing has it open.
* IN ANOTHER DOWNLOAD. Found by `previous_journals()` in Downloads, Desktop,
  Documents and the home folder itself (where a `git clone` typed into a new
  terminal lands), and moved only after the reader confirms it in the page.
  Someone may keep two journals on purpose, and guessing which one is theirs is
  not this module's decision.

NEVER OVERWRITES A JOURNAL WITH DATA. A home that already has statements is left
alone and the move is refused. A home with an empty journal (what the server
creates on its first start) is set aside, not deleted.

Stdlib, `clock`, `config`, `db`, `envelope`, `ibkr` and `locks` only: `optjournal prepare`
runs before the server, and the fewer imports it needs the fewer ways a broken update
can stop it.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
import sqlite3
import stat
import tempfile
from pathlib import Path
from typing import NotRequired, TypedDict

from optjournal import clock, config, ibkr, locks
from optjournal.config import (
    DATA_NAMES,
    JOURNAL_FILES,
    Home,
    Refused,
    Swap,
    holds_journal,
    swap_state,
)
from optjournal.db import check_opens, probe_accounts
from optjournal.envelope import UPDATE_FAILED_ENV

log = logging.getLogger(__name__)

#: Where a previous download is looked for, and how deep. Two levels covers
#: `Downloads/optjournal-main` and `Downloads/old/optjournal-main`; a deeper walk
#: of a Documents folder would slow a page load for a case nobody has.
SEARCH_DIRS = ("Downloads", "Desktop", "Documents")
SEARCH_DEPTH = 2
#: The home folder is searched one level only: `~/optjournal` is where a clone
#: typed into a new terminal lands, and walking deeper would reach `~/Library`.
HOME_DEPTH = 1

#: The folder in the home a move copies into before anything is renamed.
STAGING_PREFIX = ".incoming-"


class _Unreadable(Refused):
    """A `journal.db` SQLite cannot read at all, which `relocate` sets aside in
    the home and refuses to move from the source."""


def _release(directory: Path) -> None:
    """Fold the WAL into the database file, or raise if anything has it open.

    SQLite only leaves WAL mode when it holds the database alone, so the switch
    IS the in-use test, and asking the database beats guessing from files: a
    WAL file also appears when anyone merely reads the journal. On success the
    `-wal` and `-shm` files are gone and the move carries one file. The app puts
    the journal back into WAL mode when it next opens it.

    A file SQLite cannot read at all is refused too, and left where it is: it
    may still be someone's only copy of something worth recovering.
    """
    db = Home.at(directory).journal
    if not db.exists():
        return
    try:
        conn = sqlite3.connect(db, timeout=0)
        try:
            conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        raise Refused(
            "relocate", f"{directory} is in use: close optjournal and try again ({exc})"
        ) from exc
    except sqlite3.DatabaseError as exc:
        raise _Unreadable("relocate", f"{db} is not a readable journal ({exc})") from exc


def _copy(src: Path, dst: Path) -> None:
    if src.is_dir():
        shutil.copytree(src, dst)
    else:
        shutil.copy2(src, dst)


def _remove(folder: Path) -> None:
    """Delete a folder the move made, read-only entries included.

    `copy2` keeps a file's mode, and neither a read-only file on Windows nor
    the contents of a read-only folder can be deleted as they are. Best effort:
    what another program holds stays, in a folder no journal lookup reads.
    """
    def writable(func, path, _exc):
        parent = Path(path).parent
        if parent.is_relative_to(folder):
            os.chmod(parent, stat.S_IRWXU)
        os.chmod(path, stat.S_IRWXU)
        func(path)

    with contextlib.suppress(OSError):
        shutil.rmtree(folder, onexc=writable)


def _holds_statements(home: Home, *, immutable: bool = False) -> bool:
    """Whether `home` holds the reader's statements: its journal names an account,
    or its archive holds a file named as an Activity Statement. By the name, read
    or not: a file that does not read may still be the reader's only copy.
    `immutable` as `probe_accounts` takes it."""
    return bool(probe_accounts(home.journal, immutable=immutable)) or any(
        home.archive.glob(f"{ibkr.ACTIVITY.prefix}*.xml"))


def _opens(home: Home) -> bool:
    """Whether this release opens the journal in `home`, someone else's folder
    (`check_opens`, immutable), or there is none to open."""
    if not home.journal.exists():
        return True
    try:
        check_opens(home.journal, immutable=True)
    except (Refused, sqlite3.Error):
        return False
    return True


def relocate(source: Path, home: Path) -> list[str]:
    """Move a journal's data from `source` into `home`. Returns what moved.

    Refuses (`Refused`) when `home` already holds statements, when either
    journal is in use, when the source journal is unreadable or one this release
    cannot open (`check_opens`), or when the move fails partway. An empty or
    unreadable journal in `home` is moved aside to `home/replaced-<stamp>/`, with
    its `-wal` and `-shm`: left beside the new database, SQLite would apply that
    WAL to it and report the import as malformed.

    ALL OR NOTHING, because half a move splits the journal: `journal.db` in the
    new home and `raw/` still beside the code, which is where the data home then
    resolves. So the source is COPIED into a staging folder first, the staged
    files are renamed into place, and only then are the originals renamed away
    into a folder that is deleted last. Every step up to that deletion is
    undone if any of them fails (a file held by an antivirus scan, a full disk),
    leaving both folders as they were.
    """
    if _holds_statements(Home.at(home)):
        raise Refused("relocate", f"{home} already holds a journal with statements")
    # A move whose own undo also failed can leave an ORIGINAL in `.moved-*`.
    # Moving what is still beside the code would then finish a split journal,
    # with the real `journal.db` (or `raw/`) hidden where nothing reads it.
    for hidden in sorted(source.glob(".moved-*")):
        if any((hidden / name).exists() for name in DATA_NAMES):
            raise Refused(
                "relocate", f"an earlier move left part of the journal in {hidden}: move "
                            f"what it holds back into {source}, then start again")
    _release(source)
    if Home.at(source).journal.exists():
        check_opens(Home.at(source).journal)
    # An unreadable journal in the home has no statements to protect, and is set
    # aside as it is, with its `-wal` and `-shm`. One in use is refused.
    with contextlib.suppress(_Unreadable):
        _release(home)
    home.mkdir(parents=True, exist_ok=True)
    # What an earlier attempt could not delete. A staging folder only ever
    # holds copies, so nothing in it is anyone's only copy.
    for leftover in home.glob(f"{STAGING_PREFIX}*"):
        _remove(leftover)

    present = [name for name in DATA_NAMES if (source / name).exists()]
    replaced = {*present, *(JOURNAL_FILES if JOURNAL_FILES[0] in present else ())}
    clashes = [name for name in DATA_NAMES if name in replaced and (home / name).exists()]
    stamp = clock.file_stamp()
    aside, moved_away = home / f"replaced-{stamp}", source / f".moved-{stamp}"
    staging = Path(tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=home))
    undo: list[tuple[Path, Path]] = []      # renames done, as (from, to)

    def rename(src: Path, dst: Path) -> None:
        os.rename(src, dst)
        undo.append((src, dst))

    try:
        for name in present:
            _copy(source / name, staging / name)
        if clashes:
            aside.mkdir()
        for name in clashes:
            rename(home / name, aside / name)
        for name in present:
            rename(staging / name, home / name)
        moved_away.mkdir()
        for name in present:
            rename(source / name, moved_away / name)
    except OSError as exc:
        stuck = []
        for src, dst in reversed(undo):
            try:
                os.rename(dst, src)
            except OSError as again:
                stuck.append(f"{dst} ({again})")
        for folder in (aside, moved_away):
            with contextlib.suppress(OSError):
                folder.rmdir()                  # only if empty, as it should be
        if not stuck:
            _remove(staging)
        detail = f"; could not put back {', '.join(stuck)}" if stuck else ""
        raise Refused(
            "relocate", f"could not move the journal from {source} to {home}, so it was "
                        f"left in {source} ({exc}){detail}") from exc
    _remove(staging)
    _remove(moved_away)
    if clashes:
        log.info("moved an empty journal's files aside to %s", aside)
    log.info("moved %s from %s to %s", ", ".join(present), source, home)
    return present


def _is_optjournal(directory: Path) -> bool:
    try:
        meta = config.project((directory / "pyproject.toml").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return meta.get("name") == "optjournal"


def previous_journals(home: Home, *, search_root: Path | None = None) -> list[Path]:
    """Other optjournal downloads holding the reader's statements (`_holds_statements`,
    the rule `relocate` keeps a home by), newest first. Never one whose journal this
    release would not open (`_opens`), which moved home would leave it unopenable.

    Empty unless `home` holds no statements (`_holds_statements`): a reader with
    data of their own is not offered someone else's. Never lists this install's own folder, which
    `prepare()` handles, or `home` itself. Walked when asked, which the page does
    once per load rather than on the payload it polls: on macOS Downloads, Desktop
    and Documents are privacy-protected, and each walk of them can ask the reader
    for access.
    """
    if _holds_statements(home):
        return []
    base = search_root or Path.home()
    found: list[Path] = []
    frontier = [(base / name, SEARCH_DEPTH) for name in SEARCH_DIRS]
    frontier.append((base, HOME_DEPTH))
    while frontier:
        directory, depth = frontier.pop()
        try:
            children = [c for c in directory.iterdir() if c.is_dir()]
        except OSError:
            continue
        for child in children:
            if child.resolve() in (config.ROOT.resolve(), home.root.resolve()):
                continue
            # Immutable: a read-only open of a WAL journal still creates its
            # `-wal` and `-shm`, and a scan leaves someone else's folder as it was.
            if (_is_optjournal(child) and _holds_statements(Home.at(child), immutable=True)
                    and _opens(Home.at(child))):
                found.append(child)
            elif depth > 1:
                frontier.append((child, depth - 1))
    return sorted(found, key=_dated, reverse=True)


def _dated(download: Path) -> float:
    """When a download was last used: its journal's last write, or for one holding
    only `raw/`, its folder's time, which moves when a file in it is made or removed
    and not when rows are written."""
    journal = Home.at(download).journal
    return (journal if journal.exists() else download).stat().st_mtime


class LastStart(TypedDict, total=False):
    """What the last start could not do (`last_start`)."""

    update_failed: str
    import_failed: str


def last_start(home: Home) -> LastStart:
    """What the last start could not do (`Home.last_start`): {} when it did it all."""
    try:
        record = json.loads(home.last_start.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(record, dict):
        return {}
    said: LastStart = {}
    if "update_failed" in record:
        said["update_failed"] = str(record["update_failed"])
    if "import_failed" in record:
        said["import_failed"] = str(record["import_failed"])
    return said


def choose_import(source: Path, home: Home) -> None:
    """Record the reader's choice in `home`, the journal the page is served from;
    `prepare()` moves it when the server is down.

    `source` must be one `previous_journals(home)` returns. Checked here rather
    than trusted from the request, so the page cannot be used to move an
    arbitrary folder into the journal's home.
    """
    if source not in previous_journals(home):
        raise Refused("relocate", f"{source} is not a journal this install found")
    home.root.mkdir(parents=True, exist_ok=True)
    home.pending_import.write_text(json.dumps({"source": str(source)}), encoding="utf-8")


def prepare(home: Home, *, code_dir: Path | None = None) -> list[str]:
    """Bring a journal home before the server starts. Returns what happened.

    `home` is the journal the server serves (`config.default_home`), where its
    page recorded the reader's choice. First a confirmed import from another
    download into it, then this install's own journal if it still sits beside
    the code (a download's, never a clone's), into `home`, or into the folder a
    journal belongs in (`config.home`) when `home` is the code's own. Each
    import or move that fails is reported as one line and left for the reader
    rather than raised: a journal that could not be moved must still open, from
    wherever it is. A confirmed import is attempted once, whatever happens, so a
    journal that cannot be imported cannot stop every later start too.

    What the page asked for and this start could not do, the import and the
    update the launcher could not swap in, goes in `Home.last_start` of the home
    the next server serves, for it to say.
    """
    code_dir = code_dir or config.ROOT
    # One at a time: two Start files opened at once run two of these, and the
    # one that loses a race to move the same journal undoes its half, taking
    # away the journal the other just put in the home.
    with locks.locked(home.prepare_lock):
        done: list[str] = []
        failed: dict[str, str] = {}
        update = os.environ.get(UPDATE_FAILED_ENV, "")
        if not update and swap_state(code_dir) in (Swap.STAGED, Swap.HALF):
            # A launcher older than the variable leaves only the release, still
            # staged, to say its swap did not go in.
            update = "The last try did not go in, and the next start tries again."
        if update:
            failed["update_failed"] = update
        pending = home.pending_import
        if pending.exists():
            try:
                source = Path(json.loads(pending.read_text(encoding="utf-8"))["source"])
                moved = relocate(source, home.root)
                done.append(f"imported {', '.join(moved)} from {source}")
            except (Refused, OSError, ValueError, KeyError, TypeError) as exc:
                done.append(f"import not done: {exc}")
                failed["import_failed"] = done[-1]
            finally:
                pending.unlink(missing_ok=True)
        # A git clone is a developer's checkout, not a download: its journal stays
        # where they put it, beside the tests that read it.
        target = config.home() if code_dir.resolve() == home.root.resolve() else home.root
        if (not config.is_clone(code_dir) and holds_journal(code_dir)
                and target.resolve() != code_dir.resolve()):
            try:
                moved = relocate(code_dir, target)
                done.append(f"moved {', '.join(moved)} from {code_dir} to {target}")
                home = Home.at(target)
            except (Refused, OSError) as exc:
                done.append(f"journal left beside the code: {exc}")
        if failed:
            home.last_start.write_text(json.dumps(failed), encoding="utf-8")
        else:
            home.last_start.unlink(missing_ok=True)
        return done


class InstallData(TypedDict):
    """What the page knows of the install serving it (`install_data`)."""

    home: str
    supervised: bool
    restartable: bool
    remedy: str
    update_failed: NotRequired[str]
    import_failed: NotRequired[str]


def remedy() -> str:
    """How the reader restarts this server, which every sentence that tells them
    to says: the launcher started it, or `serve` did."""
    return ("Close its window and open Start optjournal again." if config.supervised()
            else "Stop optjournal serve and start it again.")


def install_data(home: Home) -> InstallData:
    """What the launcher and the updater need the page to know about the journal
    served from `home`."""
    supervised = config.supervised()
    return {
        "home": str(home.root),
        "supervised": supervised,
        # Whether `/api/restart` restarts rather than refuses, under a key only a
        # server with that route sends, so a page in front of an older one shows
        # the restart banner's text alone.
        "restartable": config.cannot_restart() is None,
        "remedy": remedy(),
        # What the last start could not do, so the banner that asked for it can
        # say why the click did not take.
        **last_start(home),
    }
