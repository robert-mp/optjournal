"""Tests for the statement archive: its write, and its maintenance.

`prune_archive` is the only operation in the project that deletes archived
source data, so the properties pinned here are safety properties: a dry run
must change nothing, provenance must never dangle, and only byte-identical
files may be removed.
"""

from __future__ import annotations

import sqlite3

import pytest
from conftest import add_statement, journal_path, unreadable

from optjournal.archive import (
    duplicate_groups,
    prune_archive,
    subsumed_candidates,
)


def write_statement(archive_dir, stamp: str, body: str) -> None:
    archive_dir.mkdir(parents=True, exist_ok=True)
    (archive_dir / f"activity-{stamp}.xml").write_text(body, encoding="utf-8")


@pytest.fixture
def archive(tmp_path):
    return tmp_path / "raw"


def add_statement_row(conn, name: str, frm: str, to: str) -> None:
    """A statement row identified by file and period, which is what pruning
    matches on. The rest of the columns are the shared default."""
    add_statement(conn, source_file=name, from_date=frm, to_date=to)


def add_trade_row(conn, tid: str, source_file: str) -> None:
    conn.execute(
        "INSERT INTO trades (trade_id, ib_exec_id, transaction_id, account_id,"
        " trade_date, asset_category, symbol, quantity, currency,"
        " fx_rate_to_base, raw, source_file, first_seen_at)"
        " VALUES (?,?,?, 'U1', '2026-03-01', 'OPT', 'X', 1, 'USD', 1.0, '{}',"
        " ?, 'now')",
        (tid, f"e{tid}", f"t{tid}", source_file),
    )


def add_cash_row(conn, tid: str, source_file: str) -> None:
    conn.execute(
        "INSERT INTO cash_transactions (transaction_id, account_id, date_time, type,"
        " amount, currency, fx_rate_to_base, amount_base, raw, source_file, first_seen_at)"
        " VALUES (?, 'U1', '2026-03-01', 'Other Fees', -1, 'USD', 1.0, -1, '{}', ?, 'now')",
        (tid, source_file),
    )


def add_snapshot_row(conn, conid: str, source_file: str) -> None:
    conn.execute(
        "INSERT INTO position_snapshots (report_date, conid, account_id, symbol,"
        " asset_category, position, currency, fx_rate_to_base, raw, source_file,"
        " ingested_at)"
        " VALUES ('2026-03-31', ?, 'U1', 'X', 'OPT', 1, 'USD', 1.0, '{}', ?,"
        " 'now')",
        (conid, source_file),
    )


# ----------------------------------------------------------------- grouping


def test_oldest_is_kept(archive):
    """With no journal saying which copy it ingested, the oldest is kept, so the
    choice is deterministic."""
    for stamp in ("20260305T000000Z", "20260301T000000Z", "20260303T000000Z"):
        write_statement(archive, stamp, "<x>same</x>")
    assert duplicate_groups(archive, None)[0].keep.name.endswith("20260301T000000Z.xml")


def test_same_size_different_content_is_not_grouped(archive):
    """Size is only a prefilter; content must decide."""
    write_statement(archive, "20260301T000000Z", "<x>aaa</x>")
    write_statement(archive, "20260302T000000Z", "<x>bbb</x>")
    assert duplicate_groups(archive, None) == []


def test_missing_archive_dir_is_safe(tmp_path):
    assert duplicate_groups(tmp_path / "nope", None) == []


def test_bytes_reclaimed_survives_deletion(archive, conn):
    write_statement(archive, "20260301T000000Z", "<x>same</x>")
    write_statement(archive, "20260302T000000Z", "<x>same</x>")
    size = (archive / "activity-20260302T000000Z.xml").stat().st_size
    result = prune_archive(archive, journal_path(conn), apply=True)
    assert result.bytes_reclaimed == size, "sizes must be captured before unlink"


# -------------------------------------------------------------- dry run safety


def test_dry_run_deletes_nothing(archive, conn):
    write_statement(archive, "20260301T000000Z", "<x>same</x>")
    write_statement(archive, "20260302T000000Z", "<x>same</x>")
    add_statement_row(conn, "activity-20260302T000000Z.xml", "2026-03-01", "2026-03-31")
    conn.commit()

    result = prune_archive(archive, journal_path(conn), apply=False)
    assert result.applied is False
    assert result.files_removed == 1, "should still report what it would remove"
    assert len(list(archive.glob("*.xml"))) == 2, "dry run must not delete"
    remaining = conn.execute("SELECT COUNT(*) AS n FROM statements").fetchone()["n"]
    assert remaining == 1, "dry run must not touch the database"


# --------------------------------------------------------------- apply safety


def test_apply_removes_only_redundant_copies(archive, conn):
    for stamp in ("20260301T000000Z", "20260302T000000Z", "20260303T000000Z"):
        write_statement(archive, stamp, "<x>same</x>")
    result = prune_archive(archive, journal_path(conn), apply=True)
    assert result.files_removed == 2
    survivors = [p.name for p in archive.glob("*.xml")]
    assert survivors == ["activity-20260301T000000Z.xml"]


def test_a_file_the_reader_cannot_open_is_never_removed_and_is_named(archive, caplog):
    """Its bytes cannot be read, so nothing proves it a copy, even of another of
    its size that cannot be read either: it is named as an ingest names it."""
    for stamp in ("20260301T000000Z", "20260302T000000Z", "20260303T000000Z"):
        write_statement(archive, stamp, "<x>same</x>")
    locked = sorted(archive.glob("*.xml"))[1:]
    for path in locked:
        unreadable(path)
    with caplog.at_level("WARNING", logger="optjournal"):
        result = prune_archive(archive, None, apply=True)
    assert (result.files_removed, len(list(archive.glob("*.xml")))) == (0, 3)
    assert [r.getMessage() for r in caplog.records] == [
        f"{p.name} cannot be read: [Errno 13] Permission denied: {str(p)!r}" for p in locked]


def test_provenance_is_repointed_not_orphaned(archive, conn):
    """Rows must never reference a deleted file: a row of every section a
    statement fills is re-pointed at the copy kept, the removed copy's provenance
    goes, and the kept file's cannot go while a row cites it."""
    keep = "activity-20260301T000000Z.xml"
    drop = "activity-20260302T000000Z.xml"
    write_statement(archive, "20260301T000000Z", "<x>same</x>")
    write_statement(archive, "20260302T000000Z", "<x>same</x>")
    add_statement_row(conn, keep, "2026-03-01", "2026-03-31")
    add_statement_row(conn, drop, "2026-03-01", "2026-03-31")
    add_trade_row(conn, "1", drop)
    add_cash_row(conn, "c1", drop)
    add_snapshot_row(conn, "C1", drop)
    add_nav_row(conn, "20260331", drop)
    conn.commit()

    result = prune_archive(archive, journal_path(conn), apply=True)

    cited = ("trades", "cash_transactions", "position_snapshots", "equity_summaries")
    assert (result.rows_repointed, result.statement_rows_removed) == (
        dict.fromkeys(cited, 1), 1)
    assert {table: conn.execute(f"SELECT source_file FROM {table}").fetchone()[0]
            for table in cited} == dict.fromkeys(cited, keep)
    assert [r[0] for r in conn.execute("SELECT source_file FROM source_files")] == [keep]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        conn.execute("DELETE FROM source_files WHERE source_file = ?", (keep,))


def test_a_copy_holding_two_accounts_is_one_statement_removed(archive, conn):
    """The statements removed are counted by file, as the files removed are, not
    by the account blocks each one holds."""
    keep = "activity-20260301T000000Z.xml"
    drop = "activity-20260302T000000Z.xml"
    write_statement(archive, "20260301T000000Z", "<x>same</x>")
    write_statement(archive, "20260302T000000Z", "<x>same</x>")
    for name in (keep, drop):
        for account in ("U1", "U2"):
            add_statement(conn, source_file=name, account_id=account)
    conn.commit()

    result = prune_archive(archive, journal_path(conn), apply=True)

    assert (result.files_removed, result.statement_rows_removed) == (1, 1)
    assert [tuple(r) for r in conn.execute(
        "SELECT source_file, account_id FROM statements ORDER BY account_id")] == [
        (keep, "U1"), (keep, "U2")]


def test_apply_without_a_database_still_prunes_files(archive):
    write_statement(archive, "20260301T000000Z", "<x>same</x>")
    write_statement(archive, "20260302T000000Z", "<x>same</x>")
    result = prune_archive(archive, None, apply=True)
    assert result.files_removed == 1
    assert result.rows_repointed == {}


# ------------------------------------------------------------------- subsumed


def test_subsumed_detects_contained_period(conn):
    add_statement_row(conn, "narrow.xml", "2026-07-02", "2026-07-31")
    add_statement_row(conn, "wide.xml", "2025-08-01", "2026-07-31")
    conn.commit()
    assert subsumed_candidates(conn) == [("narrow.xml", "wide.xml")]


def test_a_confirmation_inside_a_statements_period_is_not_subsumed(conn):
    """A Trade Confirmation is one session's fills, not a statement of the days it
    falls in, so prune lists only Activity Statements, as coverage reads them."""
    add_statement(conn, source_file="confirm-20260924.xml", kind="confirm",
                  from_date="2026-09-24", to_date="2026-09-24")
    add_statement_row(conn, "activity-20260930.xml", "2025-10-01", "2026-09-30")
    conn.commit()
    assert subsumed_candidates(conn) == []


def test_identical_periods_are_not_subsumed(conn):
    """Equal ranges are not evidence of redundancy in either direction."""
    add_statement_row(conn, "a.xml", "2026-07-02", "2026-07-31")
    add_statement_row(conn, "b.xml", "2026-07-02", "2026-07-31")
    conn.commit()
    assert subsumed_candidates(conn) == []


def test_subsumed_files_are_reported_not_deleted(archive, conn):
    write_statement(archive, "20260301T000000Z", "<x>narrow</x>")
    write_statement(archive, "20260302T000000Z", "<x>wide-and-longer</x>")
    add_statement_row(
        conn, "activity-20260301T000000Z.xml", "2026-07-02", "2026-07-31"
    )
    add_statement_row(
        conn, "activity-20260302T000000Z.xml", "2025-08-01", "2026-07-31"
    )
    conn.commit()

    result = prune_archive(archive, journal_path(conn), apply=True)
    assert result.files_removed == 0, "subsumption alone must never delete"
    assert len(result.subsumed) == 1
    assert len(list(archive.glob("*.xml"))) == 2


def _statement_file(directory, stamp: str, from_date: str, to_date: str):
    path = directory / f"activity-{stamp}.xml"
    path.write_text(
        '<FlexQueryResponse queryName="q" type="AF">\n<FlexStatements count="1">\n'
        f'<FlexStatement accountId="U1" fromDate="{from_date}" toDate="{to_date}">'
        "</FlexStatement></FlexStatements></FlexQueryResponse>", encoding="utf-8"
    )
    return path


def test_newest_statement_is_the_latest_period_not_the_latest_download(tmp_path):
    """A history import downloads 2022 today, and `optjournal show` must not read
    it as the newest."""
    from optjournal.archive import newest_statement

    current = _statement_file(tmp_path, "20260929T110034Z", "20260831", "20260928")
    _statement_file(tmp_path, "20260929T120000Z", "20220519", "20230518")

    assert newest_statement(tmp_path) == current


def test_newest_statement_breaks_a_period_tie_by_download(tmp_path):
    from optjournal.archive import newest_statement

    _statement_file(tmp_path, "20260803T090622Z", "20260702", "20260731")
    full_year = _statement_file(tmp_path, "20260803T091918Z", "20250801", "20260731")

    assert newest_statement(tmp_path) == full_year


# ----------------------------------------------- the keeper is the ingested copy


def add_nav_row(conn, day: str, source_file: str) -> None:
    conn.execute(
        "INSERT INTO equity_summaries (report_date, account_id, currency,"
        " total_base, raw, source_file, ingested_at)"
        " VALUES (?, 'U1', 'EUR', 100.0, '{}', ?, 'now')",
        (day, source_file),
    )


def test_the_copy_the_journal_ingested_is_the_one_kept(archive, conn):
    """The copy kept is the one ingested, even when its twin has the older name.

    A copy restored under an older stamp is skipped by the ingest as
    byte-identical, so it has no `statements` row. Re-pointing every row at it and
    deleting the ingested copy's row would fail the foreign key.
    """
    ingested = "activity-20260929T110034Z.xml"
    restored = "activity-20260929T090000Z.xml"
    write_statement(archive, "20260929T110034Z", "<x>same</x>")
    write_statement(archive, "20260929T090000Z", "<x>same</x>")
    add_statement_row(conn, ingested, "2026-08-31", "2026-09-28")
    add_trade_row(conn, "1", ingested)
    add_nav_row(conn, "20260928", ingested)
    conn.commit()

    dry = prune_archive(archive, journal_path(conn), apply=False)
    applied = prune_archive(archive, journal_path(conn), apply=True)

    for result in (dry, applied):
        assert result.groups[0].keep.name == ingested
        assert [p.name for p in result.groups[0].redundant] == [restored]
    assert [p.name for p in archive.glob("*.xml")] == [ingested]
    assert [r[0] for r in conn.execute("SELECT source_file FROM statements")] == [
        ingested]
    assert conn.execute("SELECT source_file FROM trades").fetchone()[0] == ingested
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


# --- a write cut short leaves no torn file -------------------------------------


@pytest.mark.parametrize("entry", ["fetch", "fetch_confirms"])
def test_a_write_cut_short_leaves_no_torn_file_and_keeps_the_last_whole_one(
    tmp_path, monkeypatch, disk_full, entry,
):
    """A disk filling or a process killed mid-write. A torn `activity-*.xml` is
    listed as unreadable by every ingest and matched by no dedupe, and a torn
    confirm overwrite loses the day's last complete poll."""
    from conftest import DEMO_STATEMENT
    from test_confirms import CONFIRM_XML

    from optjournal import flex

    body = (DEMO_STATEMENT.read_bytes() if entry == "fetch"
            else CONFIRM_XML.encode())
    before = body.replace(b'whenGenerated="', b'whenGenerated="1', 1)
    if entry == "fetch_confirms":
        tmp_path.joinpath("confirm-20260924.xml").write_bytes(before)
    monkeypatch.setattr(flex, "read_token", lambda: "tok")
    monkeypatch.setattr(flex, "_download", lambda *_a: body)
    with pytest.raises(OSError, match="No space"):
        getattr(flex, entry)("7000001", archive_dir=tmp_path, from_date=None, to_date=None,
                             force=True, interactive=False)

    assert [p.name for p in tmp_path.glob("activity-*.xml")] == []
    assert [p.read_bytes() for p in tmp_path.glob("confirm-*.xml")] == (
        [before] if entry == "fetch_confirms" else [])
    assert not list(tmp_path.glob("*.tmp")), "a staging file was left behind"


def test_a_confirm_is_filed_under_its_own_day_whatever_the_statements_hold(tmp_path,
                                                                           monkeypatch):
    """A confirm has no twin among the statements. A Trade Confirmation filed under
    a statement's name is not the day's confirm, so the poll files the day it
    fetched rather than returning that file as its own."""
    from test_confirms import CONFIRM_XML

    from optjournal import flex

    misfiled = tmp_path / "activity-20260924T111200Z.xml"
    misfiled.write_bytes(CONFIRM_XML.encode())
    monkeypatch.setattr(flex, "read_token", lambda: "tok")
    monkeypatch.setattr(flex, "_download", lambda *_a: CONFIRM_XML.encode())
    result = flex.fetch_confirms("7000002", archive_dir=tmp_path,
                                 from_date=None, to_date=None, force=True, interactive=False)
    assert (result.raw_path.name, result.duplicate_of) == ("confirm-20260924.xml", None)


def test_a_confirm_whose_header_names_no_day_is_refused_not_filed_under_a_guess(
    tmp_path, monkeypatch,
):
    """A confirm is filed under the day its own header names. Filing one that
    names none under the poll's day is a guess that puts an evening poll's session
    under the next day's name, where that day's first poll overwrites it."""
    from test_confirms import CONFIRM_XML

    from optjournal import flex
    from optjournal.statement import StatementUnreadable

    undated = CONFIRM_XML.replace(' toDate="20260924"', "").encode()
    monkeypatch.setattr(flex, "read_token", lambda: "tok")
    monkeypatch.setattr(flex, "_download", lambda *_a: undated)
    with pytest.raises(StatementUnreadable, match="without to_date"):
        flex.fetch_confirms("7000002", archive_dir=tmp_path,
                            from_date=None, to_date=None, force=True, interactive=False)
    assert not list(tmp_path.glob("*.xml"))


# --- the archive's own lock ---------------------------------------------------


@pytest.mark.parametrize("writer", ["store", "prune"])
def test_an_archive_write_waits_for_the_archive_lock(tmp_path, writer):
    """Every write and delete in the archive holds its own lock, `.archive.lock`,
    whoever calls it, so a prune cannot delete a duplicate while a fetch's store
    is matching against it."""
    import threading
    import time

    from conftest import DEMO_STATEMENT

    from optjournal.archive import store
    from optjournal.locks import locked
    from optjournal.statement import read_header

    raw = DEMO_STATEMENT.read_bytes()
    for name in ("activity-20260101T000000Z.xml", "activity-20260102T000000Z.xml"):
        (tmp_path / name).write_bytes(raw)
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with locked(tmp_path / ".archive.lock"):
            held.set()
            release.wait(5)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    held.wait(5)
    started = time.monotonic()
    threading.Timer(0.2, release.set).start()
    if writer == "prune":
        assert prune_archive(tmp_path, None, apply=True).files_removed == 1
    else:
        store(raw, read_header(DEMO_STATEMENT), tmp_path)
    waited = time.monotonic() - started
    holder.join()
    assert waited >= 0.15, f"{writer} went ahead while another writer held the archive"
