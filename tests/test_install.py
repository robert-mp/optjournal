"""Moving a journal home, and finding the one a previous download left.

The property every test here protects: NO JOURNAL WITH DATA IS EVER OVERWRITTEN
OR DELETED. A friend who unzips a new version must find their trades, and a
friend who clicks the wrong thing must still find them.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from optjournal import config, install
from optjournal.config import Home, Refused
from optjournal.db import SCHEMA_VERSION, connect, probe_accounts


def _journal(directory: Path, statements: int = 1) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(directory / "journal.db")
    conn.execute("CREATE TABLE statements (source_file TEXT, account_id TEXT)")
    conn.executemany("INSERT INTO statements VALUES (?, ?)",
                     [(f"s{i}", f"U{i}") for i in range(statements)])
    conn.commit()
    conn.close()
    (directory / "raw").mkdir(exist_ok=True)
    if statements:
        (directory / "raw" / "activity-x.xml").write_text("<x/>", encoding="utf-8")
    return directory


def _download(directory: Path, statements: int = 1) -> Path:
    """A folder that looks like an unzipped optjournal release with a journal."""
    _journal(directory, statements)
    (directory / "pyproject.toml").write_text('[project]\nname = "optjournal"\n', encoding="utf-8")
    return directory


def test_relocate_moves_every_data_file_and_leaves_the_code(tmp_path):
    source = _journal(tmp_path / "old")
    (source / ".optjournal.json").write_text("{}", encoding="utf-8")
    (source / "src").mkdir()
    home = tmp_path / "home"

    moved = install.relocate(source, home)

    assert set(moved) == {"journal.db", "raw", ".optjournal.json"}
    assert (home / "raw" / "activity-x.xml").exists()
    assert not (source / "journal.db").exists()
    assert (source / "src").exists(), "the move reached the code"


def test_relocate_refuses_to_overwrite_a_journal_with_statements(tmp_path):
    source = _journal(tmp_path / "old")
    home = _journal(tmp_path / "home", statements=3)

    with pytest.raises(Refused):
        install.relocate(source, home)
    assert (source / "journal.db").exists(), "the refused move still moved"


@pytest.mark.parametrize("journal", [False, True], ids=["no-journal", "empty-journal"])
def test_a_home_whose_archive_holds_a_statement_is_offered_nothing_and_never_replaced(
        tmp_path, journal):
    """`raw/` alone rebuilds a journal (`optjournal ingest`), so a home whose
    archive holds an Activity Statement holds the reader's data, whether or not a
    journal has read it: no other download's journal is offered to it, and a move
    into it is refused, its archive left where it is."""
    source = _download(tmp_path / "Downloads" / "optjournal-old")
    home = tmp_path / "home"
    if journal:
        _journal(home, statements=0)
    (home / "raw").mkdir(parents=True, exist_ok=True)
    (home / "raw" / "activity-mine.xml").write_text("<x/>", encoding="utf-8")

    assert install.previous_journals(config.Home.at(home), search_root=tmp_path) == []
    with pytest.raises(Refused, match="already holds"):
        install.relocate(source, home)
    assert (home / "raw" / "activity-mine.xml").exists() and not list(home.glob("replaced-*"))
    assert (source / "journal.db").exists(), "the refused move still moved"


def test_relocate_sets_an_empty_journal_aside_instead_of_deleting_it(tmp_path):
    source = _journal(tmp_path / "old")
    home = _journal(tmp_path / "home", statements=0)

    install.relocate(source, home)

    (aside,) = home.glob("replaced-*")
    assert (aside / "journal.db").exists()


def test_relocate_refuses_a_journal_that_is_open(tmp_path):
    """A journal the app has open and has read is in use, idle or not."""
    source = _journal(tmp_path / "old")
    holder = connect(source / "journal.db")
    holder.execute("SELECT COUNT(*) FROM statements").fetchone()
    try:
        with pytest.raises(Refused, match="in use"):
            install.relocate(source, tmp_path / "home")
    finally:
        holder.close()
    assert (source / "journal.db").exists()


def test_a_journal_merely_read_in_wal_mode_still_moves_whole(tmp_path):
    """Discovery's own read leaves `-wal`/`-shm` behind, which is no sign of a
    running server, so the journal still moves, whole."""
    source = _journal(tmp_path / "old")
    conn = sqlite3.connect(source / "journal.db")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("INSERT INTO statements VALUES ('only-in-wal', 'U9')")
    conn.commit()
    conn.close()
    (source / "journal.db-shm").write_bytes(b"")     # what a read leaves behind

    install.relocate(source, tmp_path / "home")

    moved = sqlite3.connect(tmp_path / "home" / "journal.db")
    assert moved.execute("SELECT COUNT(*) FROM statements").fetchone()[0] == 2


def test_scanning_another_download_creates_no_files_in_it(tmp_path):
    old = _download(tmp_path / "Downloads" / "optjournal-main")
    conn = sqlite3.connect(old / "journal.db")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.close()
    before = sorted(p.name for p in old.iterdir())
    offered = install.previous_journals(config.Home.at(tmp_path / "home"), search_root=tmp_path)
    assert offered == [old]
    assert sorted(p.name for p in old.iterdir()) == before


def test_previous_journals_finds_other_downloads_but_not_empty_ones(tmp_path):
    found = _download(tmp_path / "Downloads" / "optjournal-main")
    _download(tmp_path / "Desktop" / "optjournal-empty", statements=0)
    _journal(tmp_path / "Documents" / "not-optjournal")

    offered = install.previous_journals(config.Home.at(tmp_path / "home"), search_root=tmp_path)
    assert offered == [found]


@pytest.mark.parametrize("journal", [False, True], ids=["no-journal", "empty-journal"])
def test_a_download_holding_statements_only_in_its_archive_is_offered_and_imported(
        tmp_path, monkeypatch, journal):
    """A download is offered by the rule a home is kept by: `raw/` alone rebuilds
    a journal, so one whose journal was deleted to rebuild from `raw/`, or never
    built, still holds the reader's statements. Newest first. Chosen, it moves
    into the home on the next start like any other."""
    old = tmp_path / "Downloads" / "optjournal-old"
    (old / "raw").mkdir(parents=True)
    (old / "raw" / "activity-x.xml").write_text("<x/>", encoding="utf-8")
    (old / "pyproject.toml").write_text('[project]\nname = "optjournal"\n', encoding="utf-8")
    if journal:
        _journal(old, statements=0)
    newer = _download(tmp_path / "Desktop" / "optjournal-new")
    for download, when in ((old, 1e9), (newer, 2e9)):
        for path in (download, download / "journal.db"):
            if path.exists():
                os.utime(path, (when, when))
    home = config.Home.at(tmp_path / "home")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))

    assert install.previous_journals(home) == [newer, old]
    install.choose_import(old, home)
    done = install.prepare(home, code_dir=tmp_path / "code")
    assert done == [f"imported {'journal.db, ' * journal}raw from {old}"]
    assert (home.archive / "activity-x.xml").exists()


def test_downloads_holding_a_journal_are_offered_newest_journal_first(tmp_path):
    """A download with a journal is dated by the journal's last write. Its folder's
    time moves when a file in it is made or removed, a `-wal` or an unzip, and not
    when rows are written."""
    a = _download(tmp_path / "Downloads" / "optjournal-a")
    b = _download(tmp_path / "Desktop" / "optjournal-b")
    for path, when in ((a / "journal.db", 2e9), (a, 1e9), (b / "journal.db", 1.5e9),
                       (b, 1.9e9)):
        os.utime(path, (when, when))

    assert install.previous_journals(
        config.Home.at(tmp_path / "home"), search_root=tmp_path) == [a, b]


def test_a_download_left_while_the_server_runs_is_offered_the_next_time_it_asks(tmp_path):
    """Each ask walks the folders again, so a download unzipped after the server
    started is offered the next time the page asks, and an import of it is one
    this install found."""
    home = config.Home.at(tmp_path / "home")
    assert install.previous_journals(home, search_root=tmp_path) == []
    found = _download(tmp_path / "Downloads" / "optjournal-main")
    assert install.previous_journals(home, search_root=tmp_path) == [found]


def test_previous_journals_finds_a_clone_in_the_home_folder_but_goes_no_deeper(tmp_path):
    """A friend who cloned from a new terminal has `~/optjournal`; walking the
    whole home folder would reach `~/Library` on every page load."""
    clone = _download(tmp_path / "optjournal")
    _download(tmp_path / "code" / "optjournal")

    offered = install.previous_journals(config.Home.at(tmp_path / "home"), search_root=tmp_path)
    assert offered == [clone]


def test_previous_journals_offers_nothing_to_a_journal_with_data(tmp_path):
    _download(tmp_path / "Downloads" / "optjournal-main")
    home = _journal(tmp_path / "home")
    assert install.previous_journals(config.Home.at(home), search_root=tmp_path) == []


def test_a_journal_served_from_its_own_file_name_is_offered_nothing(tmp_path):
    """The offer asks whether the served file holds statements, whatever its name,
    so a journal served from another file name is not read as empty and offered
    another download's."""
    _download(tmp_path / "Downloads" / "optjournal-old")
    served = _journal(tmp_path / "served")
    (served / "journal.db").rename(served / "mine.db")
    home = config.Home(served / "mine.db", served / "raw")
    assert install.previous_journals(home, search_root=tmp_path) == []


def test_choose_import_accepts_only_a_journal_it_found(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(install, "previous_journals", lambda _h: [tmp_path / "a"])

    with pytest.raises(Refused):
        install.choose_import(tmp_path / "anything-else", config.Home.at(home))
    install.choose_import(tmp_path / "a", config.Home.at(home))
    assert json.loads(config.Home.at(home).pending_import.read_text(encoding="utf-8")) == {
        "source": str(tmp_path / "a")}


def test_prepare_carries_out_a_confirmed_import_once(tmp_path):
    source = _download(tmp_path / "Downloads" / "optjournal-main")
    home = tmp_path / "home"
    home.mkdir()
    config.Home.at(home).pending_import.write_text(json.dumps({"source": str(source)}),
                                                   encoding="utf-8")

    done = install.prepare(config.Home.at(home), code_dir=tmp_path / "code")

    assert (home / "journal.db").exists() and done[0].startswith("imported")
    assert not config.Home.at(home).pending_import.exists(), "the choice would replay"


@pytest.mark.parametrize("journal", [True, False], ids=["journal", "archive-only"])
def test_prepare_moves_a_downloads_own_journal_home(tmp_path, journal):
    """Its journal, or its archive alone, which rebuilds one."""
    code = _journal(tmp_path / "code")
    if not journal:
        (code / "journal.db").unlink()
    home = tmp_path / "home"
    done = install.prepare(config.Home.at(home), code_dir=code)
    assert done == [f"moved {'journal.db, ' * journal}raw from {code} to {home}"]
    assert _names(home) == ["journal.db", "raw"][not journal:] and _names(code) == []


def test_prepare_leaves_a_git_clones_journal_where_it_is(tmp_path):
    """And the updater sends that same clone to `optjournal update`. The channel
    is one fact, so a clone is both left in place and never updated from a
    release, or neither."""
    from optjournal import updates

    code = _journal(tmp_path / "code")
    (code / ".git").mkdir()
    install.prepare(config.Home.at(tmp_path / "home"), code_dir=code)
    assert (code / "journal.db").exists(), "a developer's journal was moved"
    assert "optjournal update" in (updates.cannot_apply(code) or "")


#: One `prepare` in its own process, started when `go` appears, as a second
#: launcher's is when a Start file is opened twice during the first start.
_PREPARE = """
import sys, time
from pathlib import Path
from optjournal import config, install
go, ready, home, code = map(Path, sys.argv[1:])
ready.touch()
while not go.exists():
    time.sleep(0.001)
print(install.prepare(config.Home.at(home), code_dir=code))
"""


def test_two_starts_at_once_move_the_journal_once_and_lose_none_of_it(tmp_path):
    """Two `prepare`s on one download, at the same moment. Were they not one at a
    time, the one that lost the race would undo its half of the move, and the
    undo would take away the `journal.db` the other had just put in the home."""
    code = _journal(tmp_path / "code")
    home = tmp_path / "home"
    go = tmp_path / "go"
    ready = [tmp_path / f"ready-{n}" for n in range(2)]
    procs = [subprocess.Popen([sys.executable, "-c", _PREPARE, str(go), str(r),
                               str(home), str(code)],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              encoding="utf-8")
             for r in ready]
    while not all(r.exists() for r in ready) and all(p.poll() is None for p in procs):
        time.sleep(0.01)
    go.touch()
    outputs = [p.communicate(timeout=60)[0] for p in procs]

    assert probe_accounts(home / "journal.db") == {"U0"}, outputs
    assert (home / "raw" / "activity-x.xml").exists(), outputs
    assert not config.holds_journal(code), outputs


# --- a move that fails partway --------------------------------------------------
#
# The failure a friend meets is an antivirus scan or a OneDrive sync holding one
# file of the journal. Simulated by making every copy, move and rename of `raw`
# fail, whichever of them the move uses. The property is that the journal ends
# up whole in exactly one place, not how it got there.


def _lock(monkeypatch, blocked: Path, *, copies: bool = True) -> None:
    """Make moving `blocked` fail with PermissionError, as a held file does.

    `copies=False` still lets it be copied, so only taking it out of its folder
    fails, which is the case where the new home already holds a full copy.
    """
    def guard(real):
        def wrapper(src, dst, *args, **kwargs):
            if Path(src) == blocked:
                raise PermissionError(13, "held by another program", str(src))
            return real(src, dst, *args, **kwargs)
        return wrapper

    for module, name in ((os, "rename"), (os, "replace"), (shutil, "move")):
        monkeypatch.setattr(module, name, guard(getattr(module, name)))
    if copies:
        monkeypatch.setattr(shutil, "copytree", guard(shutil.copytree))


#: What `prepare` leaves in a home.
_PREPARE_LOCK = config.Home.at(Path()).prepare_lock.name


def _tree(directory: Path) -> dict[str, bytes]:
    return {p.relative_to(directory).as_posix(): p.read_bytes()
            for p in sorted(directory.rglob("*"))
            if p.is_file() and p.name != _PREPARE_LOCK}


def _names(directory: Path) -> list[str]:
    """What `directory` holds, but for the lock `prepare` leaves in a home."""
    return sorted(p.name for p in directory.iterdir() if p.name != _PREPARE_LOCK)


@pytest.mark.parametrize("copies", [True, False], ids=["copying-fails", "removing-fails"])
def test_a_move_that_fails_partway_leaves_the_whole_journal_where_it_was(
        tmp_path, monkeypatch, copies):
    """A move that takes `journal.db` and then fails on `raw` would split the journal.

    The data home would then resolve back to the code folder, without its
    database, and every later `prepare` would refuse. So the source is left
    untouched, the home exactly as it was (its empty journal included), and
    `prepare` reports one line instead of a traceback.
    """
    code = _journal(tmp_path / "code")
    (code / ".optjournal.json").write_text('{"query_id": "1"}', encoding="utf-8")
    home = _journal(tmp_path / "home", statements=0)
    code_before, home_before = _tree(code), _tree(home)
    _lock(monkeypatch, code / "raw", copies=copies)

    done = install.prepare(config.Home.at(home), code_dir=code)

    assert len(done) == 1 and done[0].startswith("journal left beside the code"), done
    assert "held by another program" in done[0] and "\n" not in done[0]
    assert _tree(code) == code_before, "the source lost part of the journal"
    assert _tree(home) == home_before, "the home kept part of a move that was undone"
    assert sorted(p.name for p in code.iterdir()) == [".optjournal.json", "journal.db", "raw"]
    assert _names(home) == ["journal.db", "raw"]
    monkeypatch.delenv(config.HOME_ENV, raising=False)
    monkeypatch.setattr(config, "ROOT", code)
    assert config.data_home() == code


@pytest.mark.skipif(sys.platform == "win32" or os.geteuid() == 0,
                    reason="a read-only folder is a POSIX permission, and root ignores it")
def test_a_failed_move_leaves_no_copy_behind_and_the_next_start_finishes_it(tmp_path):
    """A real failure, not a simulated one: a read-only `raw` copies fine but
    its copy cannot be renamed into place. The copy must not stay in the home
    (a failure that repeats at every start would leave a journal's worth each
    time), and the next start, even within the same second, must move it all."""
    code = _journal(tmp_path / "code")
    home = tmp_path / "home"
    (code / "raw").chmod(0o555)
    try:
        done = install.prepare(config.Home.at(home), code_dir=code)
        assert done[0].startswith("journal left beside the code"), done
        assert _names(home) == [], "the failed move left files"
        assert sorted(p.name for p in code.iterdir()) == ["journal.db", "raw"]
    finally:
        (code / "raw").chmod(0o755)

    done = install.prepare(config.Home.at(home), code_dir=code)

    assert done[0].startswith("moved journal.db, raw"), done
    assert _names(home) == ["journal.db", "raw"]
    assert sorted(p.name for p in code.iterdir()) == []


def test_an_original_an_earlier_rollback_could_not_put_back_blocks_the_move(tmp_path):
    """Two failures in a row (the move, then its own undo) can leave an ORIGINAL
    inside `.moved-<stamp>`. Moving what is still beside the code would then
    complete a split journal, with the only real `journal.db` hidden where
    nothing reads it. So the move is refused and the folder is named."""
    code = _journal(tmp_path / "code", statements=3)
    hidden = code / ".moved-20260930T000000Z"
    hidden.mkdir()
    (code / "journal.db").rename(hidden / "journal.db")
    before = _tree(code)
    home = tmp_path / "home"

    with pytest.raises(Refused, match=r"\.moved-20260930T000000Z"):
        install.relocate(code, home)

    assert _tree(code) == before, "the move touched the code folder"
    assert not home.exists() or not any(home.iterdir()), "the move wrote into the home"


def test_a_staging_folder_an_earlier_attempt_left_is_cleared(tmp_path):
    """It only ever holds copies, so it is nobody's only copy of anything."""
    home = tmp_path / "home"
    leftover = home / f"{install.STAGING_PREFIX}old" / "raw"
    leftover.mkdir(parents=True)
    (leftover / "activity-x.xml").write_text("<x/>", encoding="utf-8")
    install.relocate(_journal(tmp_path / "old"), home)
    assert sorted(p.name for p in home.iterdir()) == ["journal.db", "raw"]


def test_a_move_that_succeeds_leaves_nothing_behind_in_either_folder(tmp_path):
    code = _journal(tmp_path / "code")
    (code / "src").mkdir()
    (code / "src" / "app.py").write_text("code", encoding="utf-8")
    before = _tree(code)
    home = tmp_path / "home"

    assert install.relocate(code, home) == ["journal.db", "raw"]

    assert sorted(p.name for p in code.iterdir()) == ["src"], "a staging folder was left"
    assert sorted(p.name for p in home.iterdir()) == ["journal.db", "raw"]
    assert _tree(home) == {k: v for k, v in before.items() if not k.startswith("src/")}


def test_an_import_sets_aside_the_replaced_journals_wal_with_it(tmp_path):
    """The replaced journal's `-wal`/`-shm` go with it.

    Left beside the imported journal, SQLite would apply that WAL to a database
    it does not belong to, and the import would open as "database disk image is
    malformed". Built here the way a killed server leaves it: a WAL still
    holding frames, and no connection open.
    """
    source = _journal(tmp_path / "old", statements=3)
    home = tmp_path / "home"
    home.mkdir()
    conn = sqlite3.connect(home / "journal.db")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE statements (source_file TEXT, account_id TEXT)")
    conn.execute("CREATE TABLE server_only (x)")
    conn.commit()
    left = {name: (home / name).read_bytes() for name in ("journal.db-wal", "journal.db-shm")}
    conn.close()
    for name, body in left.items():                   # what a SIGKILL leaves
        (home / name).write_bytes(body)

    install.relocate(source, home)

    moved = sqlite3.connect(home / "journal.db")
    try:
        assert moved.execute("SELECT COUNT(*) FROM statements").fetchone()[0] == 3
        assert moved.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        moved.close()
    (aside,) = home.glob("replaced-*")
    replaced = sqlite3.connect(aside / "journal.db")
    try:
        assert replaced.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name = 'server_only'"
        ).fetchone()[0] == 1, "the set-aside journal lost what was only in its WAL"
    finally:
        replaced.close()


def test_an_import_refuses_while_the_replaced_journal_is_open(tmp_path):
    """The journal being set aside is released first, like the one being moved."""
    source = _journal(tmp_path / "old")
    home = _journal(tmp_path / "home", statements=0)
    holder = connect(home / "journal.db")
    holder.execute("SELECT COUNT(*) FROM statements").fetchone()
    try:
        with pytest.raises(Refused, match="in use"):
            install.relocate(source, home)
    finally:
        holder.close()
    assert (source / "journal.db").exists() and not list(home.glob("replaced-*"))


def test_an_unreadable_journal_in_the_home_is_set_aside_not_refused(tmp_path):
    """It has no statements anyone could lose, and it is kept, not deleted."""
    source = _journal(tmp_path / "old")
    home = tmp_path / "home"
    home.mkdir()
    (home / "journal.db").write_bytes(b"garbage" * 1000)
    (home / "journal.db-wal").write_bytes(b"stale")

    install.relocate(source, home)

    (aside,) = home.glob("replaced-*")
    assert (aside / "journal.db").read_bytes() == b"garbage" * 1000
    assert not (home / "journal.db-wal").exists() and not (home / "journal.db-shm").exists()
    assert probe_accounts(home / "journal.db") == {"U0"}


def test_a_corrupt_journal_to_import_is_reported_once_not_on_every_start(tmp_path):
    """A corrupt source is reported once. Its `.pending-import.json` is removed,
    so the import does not fail again on every start."""
    source = _download(tmp_path / "Downloads" / "optjournal-main")
    (source / "journal.db").write_bytes(b"garbage" * 1000)
    home = tmp_path / "home"
    home.mkdir()
    config.Home.at(home).pending_import.write_text(json.dumps({"source": str(source)}),
                                                   encoding="utf-8")

    done = install.prepare(config.Home.at(home), code_dir=tmp_path / "code")

    assert done[0].startswith("import not done") and "not a readable journal" in done[0]
    assert not config.Home.at(home).pending_import.exists()
    assert (source / "journal.db").exists(), "an unreadable journal must not be moved"


@pytest.mark.parametrize("stamp", [15, SCHEMA_VERSION + 1], ids=["older", "newer"])
def test_a_download_whose_journal_this_release_refuses_is_neither_offered_nor_moved(
        tmp_path, stamp):
    """Offered and moved only if this release opens it: moved, a journal it refuses
    would leave the home unopenable and the download, where a release that opens
    it would look, empty."""
    source = _download(tmp_path / "Downloads" / "optjournal-old")
    conn = sqlite3.connect(source / "journal.db")
    conn.execute("CREATE TABLE schema_version (version INTEGER, applied_at TEXT)")
    conn.execute("INSERT INTO schema_version VALUES (?, '')", (stamp,))
    conn.commit()
    conn.close()
    home = config.Home.at(tmp_path / "home")

    assert install.previous_journals(home, search_root=tmp_path) == []
    home.root.mkdir()
    home.pending_import.write_text(json.dumps({"source": str(source)}), encoding="utf-8")
    done = install.prepare(home, code_dir=tmp_path / "code")

    assert done[0].startswith("import not done"), done
    assert (source / "journal.db").exists() and not home.journal.exists()


@pytest.mark.parametrize("body", ["{not json", '["/somewhere"]', '{"source": 5}', "{}"],
                         ids=["not json", "a list", "a number", "no source"])
def test_a_pending_import_that_does_not_read_is_reported_not_raised(tmp_path, body):
    """A choice file damaged into any shape is the import not done, said once by
    this start and recorded for the next server, like a source that cannot be
    imported."""
    home = config.Home.at(tmp_path / "home")
    home.root.mkdir()
    home.pending_import.write_text(body, encoding="utf-8")

    done = install.prepare(home, code_dir=tmp_path / "code")

    assert done[0].startswith("import not done"), done
    assert install.last_start(home).get("import_failed") == done[0]
    assert not home.pending_import.exists()


def test_a_download_whose_journal_does_not_read_is_not_offered(tmp_path):
    """`relocate` refuses to move a journal SQLite cannot read, so the offer leaves
    it out, whatever its `raw/` holds."""
    source = _download(tmp_path / "Downloads" / "optjournal-old")
    (source / "journal.db").write_bytes(b"garbage" * 1000)

    assert install.previous_journals(
        config.Home.at(tmp_path / "home"), search_root=tmp_path) == []


def test_an_import_prepare_could_not_do_is_explained_by_the_next_server(tmp_path):
    """A failed import is recorded for the next server, not only printed in the
    launcher's window, so the page that asked for the import learns why it did
    not happen. The next start that does it all says nothing."""
    from optjournal.state import ServeConfig, build_state

    source = _download(tmp_path / "Downloads" / "optjournal-main")
    (source / "journal.db").write_bytes(b"garbage" * 1000)
    home = tmp_path / "home"
    home.mkdir()
    config.Home.at(home).pending_import.write_text(json.dumps({"source": str(source)}),
                                                   encoding="utf-8")

    def shown() -> dict:
        return build_state(ServeConfig(Home.at(home), query_id=None))["install"]

    install.prepare(config.Home.at(home), code_dir=tmp_path / "code")
    assert "not a readable journal" in shown().get("import_failed", "")
    install.prepare(config.Home.at(home), code_dir=tmp_path / "code")
    assert "import_failed" not in shown()


@pytest.mark.parametrize("left", ["staged", "half swapped"])
def test_a_release_still_staged_after_the_swap_is_recorded_as_not_gone_in(
        tmp_path, monkeypatch, left):
    """The launcher hands `prepare` what its swap said, and a launcher older than
    that leaves only the staged release to say so, whether its swap put nothing
    in or stopped half done, which such a launcher still serves. Either way the
    next server knows; a start whose swap went in, or had none, records nothing."""
    from optjournal import envelope

    home, code = tmp_path / "home", tmp_path / "code"
    (code / envelope.STAGING).mkdir(parents=True)
    (code / envelope.STAGING / envelope.READY).write_text("0.2.0", encoding="utf-8")
    if left == "half swapped":
        (code / f"{envelope.OLD}-0.2.0" / "src").mkdir(parents=True)
    assert config.swap_state(code) == left.split()[0]
    monkeypatch.delenv(envelope.UPDATE_FAILED_ENV, raising=False)
    install.prepare(config.Home.at(home), code_dir=code)
    assert "did not go in" in install.last_start(config.Home.at(home))["update_failed"]

    monkeypatch.setenv(envelope.UPDATE_FAILED_ENV, "Update to 0.2.0 failed and was undone: x")
    install.prepare(config.Home.at(home), code_dir=code)
    assert install.last_start(config.Home.at(home)) == {
        "update_failed": "Update to 0.2.0 failed and was undone: x"}

    monkeypatch.setenv(envelope.UPDATE_FAILED_ENV, "")
    (code / envelope.STAGING / envelope.READY).unlink()
    install.prepare(config.Home.at(home), code_dir=code)
    assert install.last_start(config.Home.at(home)) == {}


def test_the_start_a_clone_serves_beside_its_code_explains_what_it_could_not_do(
        tmp_path, monkeypatch):
    """The launcher runs `prepare` and then `serve`, which serves a clone's journal
    beside its code. `prepare` records what the start could not do in that home,
    not the per-user folder, so the banner that asked for an update says why it
    did not go in."""
    from optjournal import cli, envelope
    from optjournal.db import open_journal
    from optjournal.state import ServeConfig, build_state

    monkeypatch.delenv(config.HOME_ENV, raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path / "me"))
    for variable in ("APPDATA", "XDG_DATA_HOME"):
        monkeypatch.delenv(variable, raising=False)
    code = tmp_path / "code"
    (code / ".git").mkdir(parents=True)
    with open_journal(code / "journal.db"):
        pass
    monkeypatch.setattr(config, "ROOT", code)
    monkeypatch.setenv(envelope.UPDATE_FAILED_ENV, "Update to 0.2.0 failed and was undone: x")

    assert cli.main(["prepare"]) == cli.EXIT_OK

    served = config.default_home()
    assert served.root == code
    shown = build_state(ServeConfig(Home(served.journal, served.archive), query_id=None))["install"]
    assert shown.get("update_failed") == "Update to 0.2.0 failed and was undone: x"


def test_a_corrupt_journal_beside_the_code_is_reported_and_left(tmp_path):
    code = _journal(tmp_path / "code")
    (code / "journal.db").write_bytes(b"this is not a database" * 100)

    done = install.prepare(config.Home.at(tmp_path / "home"), code_dir=code)

    assert done[0].startswith("journal left beside the code") and "not a readable" in done[0]
    assert (code / "journal.db").exists() and (code / "raw").exists()


_ODD = ["hash #1", "pct 100%", "pct%41", "with space", "ünïcode"]
if sys.platform != "win32":                  # `?` is not allowed in a Windows name
    _ODD.append("q?mark")


@pytest.mark.parametrize("folder", _ODD)
def test_a_journal_in_a_folder_with_uri_characters_is_read_and_left_untouched(
        tmp_path, folder):
    """The path is escaped into its `file:` URI. Unescaped, `#` or `?` would cut
    it short and drop `mode=ro`, so the read would open (and create) a different
    file, read no statements, and write into someone else's folder."""
    old = _download(tmp_path / "Downloads" / folder, statements=2)
    before = sorted(p.name for p in old.parent.rglob("*"))

    assert probe_accounts(old / "journal.db", immutable=True) == {"U0", "U1"}
    assert probe_accounts(old / "journal.db") == {"U0", "U1"}
    assert sorted(p.name for p in old.parent.rglob("*")) == before


def test_git_ignores_every_file_a_journal_beside_its_code_is_made_of():
    """A clone keeps its journal beside the code, and every file of it holds the
    account: `git add -A` must not reach any, lock and half-written file included."""
    from optjournal import clock

    home = Home.at(config.ROOT)
    folders = {config.ARCHIVE, config.SNAPSHOTS, config.LOGS, config.DEMO}
    made = [
        *(config.ROOT / name for name in config.DATA_NAMES if name not in folders),
        home.settings_lock, home.archive / config.FETCH_LOCK,
        home.archive / config.FETCH_STATE, home.job_lock("sync"),
        home.last_start, home.serving, home.pending_import, home.prepare_lock,
        home.root / config.SNAPSHOTS / f"journal-{clock.file_stamp()}-v19.db",
        home.demo.journal,
        Path(f"{home.journal}.migrate.lock"), home.root / f"{config.SETTINGS}.k3j9.tmp",
    ]
    # The archive's bare name too: `raw/` matches a directory, not a symlink named raw.
    names = [*(path.relative_to(config.ROOT).as_posix() for path in made),
             *(f"{name}/" for name in folders), config.ARCHIVE]
    # Names ended by NUL, not a newline: a text pipe on Windows ends each line in
    # CRLF, and git reads the CR as part of the name.
    ignored = subprocess.run(["git", "check-ignore", "--no-index", "--stdin", "-z"],
                             cwd=config.ROOT, input="\0".join(names), capture_output=True,
                             text=True, encoding="utf-8", check=False).stdout.split("\0")
    assert sorted(set(names) - set(ignored)) == []
