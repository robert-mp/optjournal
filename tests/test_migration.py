"""Journals written by released versions, opened by this code.

Every journal in the field was written by a release, so the migration is tested
against what releases wrote. `fixtures/journals/<release>.db` is that release's
demo journal with a reader's writing added through its own server; `build.py`
beside them makes them from the release's commit.
"""

from __future__ import annotations

import difflib
import json
import re
import shutil
import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.request import urlopen

import pytest
from conftest import DEMO_STATEMENT, as_released

from optjournal import clock, db, ibkr, locks, marketdata
from optjournal.db import SCHEMA_VERSION, open_journal
from optjournal.fills import fill_of
from optjournal.ingest import ingest_file
from optjournal.web import serve_ephemeral

JOURNALS = Path(__file__).resolve().parent / "fixtures" / "journals"
RELEASES = sorted(path.stem for path in JOURNALS.glob("*.db"))

#: Write-ups no card showed in the release that wrote them, by the order they were
#: filed under. v0.2.0's demo filed its second under the order that closed its
#: first card, and a card showed only the row filed under its anchor.
UNSHOWN = {"v0.2.0": ["1100000274"]}


@pytest.fixture(params=RELEASES)
def release(request) -> str:
    return request.param


def copied(release: str, tmp_path: Path) -> Path:
    """A copy, because opening a journal migrates it."""
    path = tmp_path / "journal.db"
    shutil.copyfile(JOURNALS / f"{release}.db", path)
    return path


def opened(path: Path) -> Path:
    with open_journal(path):
        pass
    return path


def _sql(text: str | None) -> str:
    """SQL as it means. A table keeps the comments of the release that created it,
    and one rebuilt through RENAME is stored with its name quoted."""
    return " ".join(re.sub(r"--[^\n]*", "", text or "").replace('"', "").split())


def schema(path: Path) -> dict[str, tuple[Any, ...]]:
    """Every object in `sqlite_master` by name: its type, its table, its SQL and
    its columns."""
    with closing(sqlite3.connect(path)) as conn:
        return {name: (kind, table, _sql(sql),
                       conn.execute(f"PRAGMA table_info({name})").fetchall())
                for kind, name, table, sql in conn.execute(
                    "SELECT type, name, tbl_name, sql FROM sqlite_master")}


def stamp(path: Path) -> int:
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]


def test_a_released_journal_opens_to_a_fresh_journals_schema(release, tmp_path):
    fresh = opened(tmp_path / "fresh.db")
    migrated = opened(copied(release, tmp_path))
    assert stamp(migrated) == stamp(fresh) == SCHEMA_VERSION
    fresh, migrated = schema(fresh), schema(migrated)
    runs, fresh_runs = migrated.pop("job_runs")[3], fresh.pop("job_runs")[3]
    assert migrated == fresh
    # `job_runs.cause` arrives by ALTER, so it follows the columns a fresh journal
    # declares after it, and `gave_back`, an ALTER in both, follows it.
    assert sorted(c[1:] for c in runs) == sorted(c[1:] for c in fresh_runs)
    names = [c[1] for c in fresh_runs if c[1] not in ("cause", "gave_back")]
    assert [c[1] for c in runs] == [*names, "cause", "gave_back"]


def test_a_released_journal_keeps_its_earnings_dates_and_gains_their_feed(release, tmp_path):
    """Version 27 adds `watchlist.earnings_feed`. A date fetched before it stays,
    with no feed named, which the tab reads as Nasdaq's, the only feed there was.
    A journal that already holds the column, as one a development copy opened
    does, is left as it is."""
    path = copied(release, tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("INSERT OR REPLACE INTO watchlist (symbol, added_at, earnings_next,"
                     " earnings_confirmed) VALUES ('ZZZ', '2026-01-01', '2026-10-28', 1)")
        conn.commit()
    opened(path)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT earnings_next, earnings_confirmed, earnings_feed"
                            " FROM watchlist WHERE symbol = 'ZZZ'").fetchone() == (
            "2026-10-28", 1, None)
        conn.execute("UPDATE watchlist SET earnings_feed = 'tastytrade' WHERE symbol = 'ZZZ'")
        conn.execute("DELETE FROM schema_version WHERE version = ?", (SCHEMA_VERSION,))
        conn.commit()
    opened(path)
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT earnings_feed FROM watchlist WHERE symbol = 'ZZZ'"
                            ).fetchone() == ("tastytrade",)
    assert stamp(path) == SCHEMA_VERSION


def test_a_first_open_that_stopped_before_its_stamp_opens_to_a_fresh_journals_schema(
        tmp_path):
    """The schema script commits as it runs, so a first open that stops before its
    first stamp leaves this code's tables and no stamp, and the next open finishes
    it rather than refusing it as a journal from before v0.2.0."""
    stopped = tmp_path / "stopped" / "journal.db"
    with closing(db.connect(stopped)) as conn:
        conn.executescript(db._SCHEMA)
    fresh = opened(tmp_path / "fresh.db")
    assert stamp(opened(stopped)) == stamp(fresh) == SCHEMA_VERSION
    assert schema(stopped) == schema(fresh)


def orders(conn: sqlite3.Connection) -> Callable[[str], str]:
    """The order a write-up's or link's key names: an order id itself, or the
    order of the fill a fill key names."""
    order = dict(conn.execute("SELECT trade_id, ib_order_id FROM trades").fetchall())

    def named(key: str) -> str:
        trade = fill_of(key)
        return key if trade is None else order.get(trade, key)
    return named


def written(path: Path) -> list[list[tuple[Any, ...]]]:
    """What a reader wrote, each key read as the order it names: the watchlist's
    typed columns, the write-ups and the hand links.

    By order, because the pre-v0.3.0 code filed under order ids and an open files
    each such row under a fill of its order. A link is its pair, whichever end is
    stored first."""
    with closing(sqlite3.connect(path)) as conn:
        named = orders(conn)
        watched = conn.execute("SELECT symbol, note, earnings_on, alert_above,"
                               " alert_below FROM watchlist").fetchall()
        cursor = conn.execute("SELECT * FROM journal_entries")
        at = [column[0] for column in cursor.description].index("anchor_order_id")
        entries = [tuple(named(v) if i == at else v for i, v in enumerate(row))
                   for row in cursor]
        links = [(broker, *sorted(map(named, ends)), created) for broker, *ends, created
                 in conn.execute("SELECT broker, order_id, joins_order_id, created_at"
                                 " FROM campaign_links")]
    return [sorted(rows, key=repr) for rows in (watched, entries, links)]


def filed(path: Path) -> set[str]:
    """Every key a write-up or link is stored under."""
    with closing(sqlite3.connect(path)) as conn:
        return {key for (key,) in conn.execute(
            "SELECT anchor_order_id FROM journal_entries UNION SELECT order_id"
            " FROM campaign_links UNION SELECT joins_order_id FROM campaign_links")}


def test_what_a_reader_wrote_is_all_still_there_after_the_open(release, tmp_path):
    path = copied(release, tmp_path)
    before, keys = written(path), filed(path)
    assert all(before), "the fixture holds a watched symbol, a write-up and a link"
    assert written(opened(path)) == before
    # Each row is filed under a fill now, and one that already was keeps its key.
    assert {key for key in filed(path) if fill_of(key) is None} == set()
    assert {key for key in keys if fill_of(key)} <= filed(path)


def test_every_write_up_and_link_is_on_a_card_after_the_open(release, tmp_path):
    path = copied(release, tmp_path)
    with serve_ephemeral(db_path=path, archive_dir=tmp_path / "raw") as base, \
            urlopen(f"{base}/api/state") as reply:
        state = json.load(reply)
    with closing(sqlite3.connect(path)) as conn:
        named = orders(conn)
        entries = conn.execute(
            "SELECT account_id, anchor_order_id FROM journal_entries").fetchall()
        links = conn.execute("SELECT order_id, joins_order_id FROM campaign_links").fetchall()
    journal = state["journal"]
    assert sorted(named(e["key"][1]) for e in journal["orphans"]) == UNSHOWN.get(release, [])
    assert sorted(tuple(e["key"]) for e in
                  [*journal["entries"].values(), *journal["orphans"]]) == sorted(entries)
    assert sorted(tuple(pair) for card in state["lifecycles"]
                  for pair in card["links"]) == sorted(links)


def dump(path: Path) -> tuple[Any, ...]:
    """The schema and every row."""
    with closing(sqlite3.connect(path)) as conn:
        return schema(path), {name: conn.execute(f"SELECT * FROM {name}").fetchall()
                              for (name,) in conn.execute(
                                  "SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_a_second_open_changes_nothing_and_takes_no_lock(release, tmp_path, monkeypatch):
    """Not the migration's lock, which a process migrating the journal holds, nor
    the write lock: a second open is one read."""
    path = copied(release, tmp_path)
    first = dump(opened(path))
    monkeypatch.setattr(db, "locked", lambda target, **_: locks.locked(target, timeout_s=0))
    writer = sqlite3.connect(path)
    with locks.locked(Path(f"{path}.migrate.lock")):
        writer.execute("BEGIN IMMEDIATE")
        try:
            assert dump(opened(path)) == first
        finally:
            writer.rollback()
            writer.close()


def test_the_migration_changes_nothing_a_build_between_releases_healed(release, tmp_path):
    """A journal opened by a build between releases holds today's repairs under
    stamp 18, so the migration meets journals already at version 19 in all but
    the stamp, and leaves each as it is, but for the stamp."""
    path = opened(copied(release, tmp_path))
    first = dump(path)
    with closing(sqlite3.connect(path)) as conn:
        as_released(conn)
    again = dump(opened(path))
    assert again[0] == first[0]
    assert {k: v for k, v in again[1].items() if k != "schema_version"} == {
        k: v for k, v in first[1].items() if k != "schema_version"}


def test_a_released_journal_is_copied_once_before_its_first_step(release, tmp_path):
    """Into the folder a sync's snapshots go to, named as they are and then by
    the version the copy holds, so a migration gone wrong still leaves the
    journal it started from. A new journal has nothing to copy."""
    path = copied(release, tmp_path)
    before, version = dump(path), stamp(path)
    opened(opened(path))
    opened(tmp_path / "new" / "journal.db")
    (taken,) = (tmp_path / "snapshots").iterdir()
    assert re.fullmatch(rf"journal-\d{{8}}T\d{{6}}Z-v{version}\.db", taken.name), taken.name
    assert dump(taken) == before
    assert not (tmp_path / "new" / "snapshots").exists()


def test_the_copy_a_migration_took_outlives_ten_syncs(tmp_path, clock):
    """A journal is not rebuilt from its copy the way its statement rows are from
    `raw/`, so the copy a migration takes before its first step is not one of the
    syncs' snapshots: ten syncs prune their own to `SNAPSHOTS_KEPT` and leave it,
    and migration copies go only once two later ones stand."""
    path = copied("v0.5.4", tmp_path)
    opened(path)
    snapshots = tmp_path / "snapshots"
    (copy,) = (p.name for p in snapshots.iterdir())
    for _ in range(10):
        clock["t"] += timedelta(hours=1)
        assert db.backup(path)[0] is not None
    held = sorted(p.name for p in snapshots.iterdir())
    assert copy in held, f"ten syncs pruned the copy a migration took: {held}"
    assert len(held) == db.SNAPSHOTS_KEPT + 1, held

    for version in (19, 20):
        clock["t"] += timedelta(hours=1)
        with closing(db.connect(path)) as conn:
            db.snapshot(conn, version=version)
    copies = sorted(p.name for p in snapshots.glob("*-v*.db"))
    assert [name[-7:] for name in copies] == ["-v19.db", "-v20.db"], copies
    assert len(list(snapshots.iterdir())) == db.SNAPSHOTS_KEPT + 2


def test_a_journal_that_cannot_be_copied_is_left_unmigrated(tmp_path):
    """A migration rebuilds tables, so it does not run without its copy."""
    path = copied("v0.5.4", tmp_path)
    (tmp_path / "snapshots").write_text("a file where the folder goes", encoding="utf-8")
    before = dump(path)
    with pytest.raises(sqlite3.OperationalError, match="left at schema version 18"):
        opened(path)
    assert dump(path) == before


def test_every_block_of_a_file_in_raw_gets_a_provenance_row_on_open(tmp_path):
    """A released journal holds one `statements` row per file, naming its first
    block. The open gives each row its file's kind, and each block of a file
    still in `raw/` the row the ingest of that file stores, past the first a row
    of its own; a file the archive no longer holds keeps the row it had. Every
    table holding a file's rows then cites `source_files`."""
    from conftest import connect_migrated, two_accounts
    from test_confirms import CONFIRM_XML

    from optjournal.estimate import ingest_confirms

    path = copied("v0.5.4", tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        (name,) = conn.execute("SELECT source_file FROM statements").fetchone()
        conn.executemany(
            "INSERT INTO statements (source_file, sha256, account_id, from_date, to_date,"
            " when_generated, base_currency, asset_filter, ingested_at) VALUES"
            " (?, 'c', 'U0000000', ?, ?, ?, 'EUR', 'ALL', 'then')",
            [("confirm-20260923.xml", "2026-09-23", "2026-09-23", None),
             ("confirm-20260924.xml", "2026-09-24", "2026-09-24", "2026-09-24 11:12:00")])
        conn.commit()
    raw = tmp_path / "raw"
    raw.mkdir()
    two_accounts(raw).rename(raw / name)
    (raw / "confirm-20260924.xml").write_text(CONFIRM_XML, encoding="utf-8")

    provenance = ("SELECT source_file, account_id, kind, from_date, to_date, when_generated,"
                  " date_opened FROM statements ORDER BY source_file, account_id")
    with closing(sqlite3.connect(opened(path))) as conn:
        rows = conn.execute(provenance).fetchall()
        cited = {table for (table,) in conn.execute(
            "SELECT m.name FROM sqlite_master m, pragma_foreign_key_list(m.name) f"
            " WHERE m.type = 'table' AND f.\"table\" = 'source_files'")}
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    with closing(connect_migrated(tmp_path / "ingested.db")) as fresh:
        ingest_file(fresh, raw / name)
        ingest_confirms(fresh, raw / "confirm-20260924.xml", base="EUR", rates={"USD": 1.0})
        ingested = [tuple(row) for row in fresh.execute(provenance)]
    assert rows == [*ingested[:2], ("confirm-20260923.xml", "U0000000",
                    ibkr.CONFIRM.source_kind, "2026-09-23", "2026-09-23", None, None),
                    ingested[2]]
    assert cited == {"trades", "cash_transactions", "position_snapshots",
                     "equity_summaries", "statements"}


@pytest.mark.parametrize("damaged", [
    pytest.param(lambda real: b"<FlexQueryResponse", id="not XML"),
    pytest.param(lambda real: real.replace(b"'utf-8'", b"'utf-9'", 1),
                 id="an encoding no codec reads"),
    pytest.param(lambda real: real.replace(b"'utf-8'", b"'shift_jis'", 1),
                 id="a multi-byte encoding"),
])
def test_a_file_in_raw_that_does_not_read_keeps_the_provenance_row_it_had(tmp_path, damaged):
    """A file the open cannot read, here the one the journal's row names, is read
    as the statement reader reads it, as unreadable, and its row is kept as it was:
    the journal opens migrated."""
    from conftest import DEMO_STATEMENT

    path = copied("v0.5.4", tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        (name,) = conn.execute("SELECT source_file FROM statements").fetchone()
        before = conn.execute("SELECT account_id, from_date, to_date FROM statements"
                              ).fetchall()
    (tmp_path / "raw").mkdir()
    (tmp_path / "raw" / name).write_bytes(damaged(DEMO_STATEMENT.read_bytes()))
    with closing(sqlite3.connect(opened(path))) as conn:
        assert conn.execute("SELECT account_id, from_date, to_date, date_opened"
                            " FROM statements").fetchall() == [(*before[0], None)]


def test_a_window_a_release_marked_asked_is_one_of_the_asked_windows_after_the_open(tmp_path):
    """A release marked a window asked of the price source with an all-null
    `asked` bar in `price_bars`. The open records the window in `asked_windows`,
    where the fetch reads it, and no marker is left among the bars."""
    from optjournal.bars import first_stored
    from optjournal.marketdata import BarSize

    path = copied("v0.5.4", tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("INSERT INTO price_bars (conid, symbol, bar_size, ts, source, fetched_at)"
                     " VALUES ('C1', 'AAA  260109P00100000', '1d', 1767330000, 'asked',"
                     " '2026-02-01T00:00:00+00:00')")
        conn.commit()
    with closing(db.connect(opened(path))) as conn:
        assert [tuple(r) for r in conn.execute("SELECT * FROM asked_windows")] == [
            ("C1", "1d", 1767330000)]
        assert conn.execute("SELECT COUNT(*) FROM price_bars").fetchone()[0] == 0
        assert first_stored(conn, "C1", bar_size=BarSize.DAILY, start=1767330000,
                            end=1767330000 + 86400) == 1767330000


def test_an_index_a_release_kept_under_two_keys_is_one_series_after_the_open(tmp_path):
    """A release kept an SPX option's underlying under the conid IBKR gave the
    index, and the 0DTE tab's S&P under `^GSPC`: one series twice. The open keeps
    it once, under `^GSPC`, where a stamp both held keeps the later fetch."""
    first, second, third = (int(datetime(2026, 9, day, 9, 30, tzinfo=clock.MARKET_TZ)
                                .timestamp()) for day in (28, 29, 30))
    path = copied("v0.5.4", tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("INSERT INTO securities (conid, symbol, underlying_symbol,"
                     " underlying_conid, raw, updated_at) VALUES ('C9',"
                     " 'SPX   261120C07000000', 'SPX', '416904', '{}', 'then')")
        conn.executemany(
            "INSERT INTO price_bars (conid, symbol, bar_size, ts, close, source, fetched_at)"
            " VALUES (?, ?, '1d', ?, ?, 'yahoo', ?)",
            [("416904", "SPX", first, 1.0, "2026-10-01T00:00:00+00:00"),
             ("416904", "SPX", second, 2.0, "2026-10-02T00:00:00+00:00"),
             ("^GSPC", "^GSPC", second, 2.5, "2026-10-01T00:00:00+00:00"),
             ("^GSPC", "^GSPC", third, 3.0, "2026-10-01T00:00:00+00:00")])
        conn.commit()
    with closing(sqlite3.connect(opened(path))) as conn:
        spx = marketdata.INDEX_SYMBOLS["SPX"]
        assert conn.execute("SELECT conid, ts, close FROM price_bars ORDER BY ts").fetchall() == [
            (spx, first, 1.0), (spx, second, 2.0), (spx, third, 3.0)]


def test_every_daily_bar_a_release_stored_is_at_its_sessions_open_after_the_open(tmp_path):
    """A release stored a daily bar where the source stamped it: an option's at ET
    midnight, an underlying's at the open, the VIX's before dawn. The open moves
    each to its session's open, where a fetch stamps one now, and where two of one
    series stand for one session it keeps the one the upsert would: the better
    source, then the later fetch. Hourly bars stay where they are."""
    def at(hour: int, minute: int = 0) -> int:
        return int(datetime(2026, 9, 29, hour, minute, tzinfo=clock.MARKET_TZ).timestamp())

    path = copied("v0.5.4", tmp_path)
    with closing(sqlite3.connect(path)) as conn:
        conn.executemany(
            "INSERT INTO price_bars (conid, symbol, bar_size, ts, close, source, fetched_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            [("C1", "AAA  261016P00100000", "1d", at(0), 1.0, "yahoo", "2026-09-30T00:00:00+00:00"),
             ("^VIX", "^VIX", "1d", at(3), 16.0, "yahoo", "2026-09-30T00:00:00+00:00"),
             ("U1", "AAA", "1d", at(9, 30), 100.0, "yahoo", "2026-09-30T00:00:00+00:00"),
             ("U1", "AAA", "1d", at(0), 101.0, "yahoo", "2026-09-30T01:00:00+00:00"),
             ("U1", "AAA", "1h", at(10, 30), 100.5, "yahoo", "2026-09-30T00:00:00+00:00"),
             ("U2", "BBB", "1d", at(9, 30), 50.0, "yahoo", "2026-09-30T00:00:00+00:00"),
             ("U2", "BBB", "1d", at(0), 51.0, "synthetic", "2026-09-30T01:00:00+00:00")])
        conn.commit()
    session = clock.session_open(at(0))
    with closing(sqlite3.connect(opened(path))) as conn:
        assert conn.execute("SELECT conid, bar_size, ts, close FROM price_bars"
                            " ORDER BY conid, bar_size").fetchall() == [
            ("C1", "1d", session, 1.0), ("U1", "1d", session, 101.0),
            ("U1", "1h", at(10, 30), 100.5), ("U2", "1d", session, 50.0),
            ("^VIX", "1d", session, 16.0)]


#: What the baseline leaves of a new journal's tables and of every release's, which
#: it brings to one schema (`_baseline_tables`): by table, each column as (type,
#: notnull, default, pk) and each index as (unique, columns).
BASELINE_V19 = {
    "campaign_links": (
        {"broker": ("TEXT", 1, "'ibkr'", 1), "order_id": ("TEXT", 1, None, 2),
         "joins_order_id": ("TEXT", 1, None, 3), "created_at": ("TEXT", 1, None, 0)},
        {"sqlite_autoindex_campaign_links_1": (1, ("broker", "order_id", "joins_order_id"))}),
    "cash_transactions": (
        {"broker": ("TEXT", 1, "'ibkr'", 1), "transaction_id": ("TEXT", 1, None, 2),
         "account_id": ("TEXT", 1, None, 0), "date_time": ("TEXT", 1, None, 0),
         "settle_date": ("TEXT", 0, None, 0), "type": ("TEXT", 1, None, 0),
         "description": ("TEXT", 0, None, 0), "symbol": ("TEXT", 0, None, 0),
         "conid": ("TEXT", 0, None, 0), "amount": ("REAL", 1, None, 0),
         "currency": ("TEXT", 1, None, 0), "fx_rate_to_base": ("REAL", 1, None, 0),
         "amount_base": ("REAL", 1, None, 0), "raw": ("TEXT", 1, None, 0),
         "source_file": ("TEXT", 1, None, 0), "first_seen_at": ("TEXT", 1, None, 0)},
        {"cash_type_date": (0, ("type", "date_time")),
         "sqlite_autoindex_cash_transactions_1": (1, ("broker", "transaction_id"))}),
    "equity_summaries": (
        {"broker": ("TEXT", 1, "'ibkr'", 1), "report_date": ("TEXT", 1, None, 3),
         "account_id": ("TEXT", 1, None, 2), "currency": ("TEXT", 1, None, 0),
         "cash_base": ("REAL", 0, None, 0), "stock_base": ("REAL", 0, None, 0),
         "options_base": ("REAL", 0, None, 0), "total_base": ("REAL", 1, None, 0),
         "raw": ("TEXT", 1, None, 0), "source_file": ("TEXT", 1, None, 0),
         "ingested_at": ("TEXT", 1, None, 0)},
        {"sqlite_autoindex_equity_summaries_1": (1, ("broker", "account_id", "report_date"))}),
    "job_heartbeat": (
        {"id": ("INTEGER", 0, None, 1), "at": ("INTEGER", 1, None, 0)},
        {}),
    "job_runs": (
        {"id": ("INTEGER", 0, None, 1), "job": ("TEXT", 1, None, 0),
         "fired_for": ("INTEGER", 0, None, 0), "started_at": ("TEXT", 1, None, 0),
         "finished_at": ("TEXT", 0, None, 0), "status": ("TEXT", 1, None, 0),
         "detail": ("TEXT", 0, None, 0), "done": ("INTEGER", 1, "0", 0),
         "total": ("INTEGER", 1, "0", 0), "note": ("TEXT", 0, None, 0),
         "cause": ("TEXT", 0, None, 0), "slept": ("INTEGER", 1, "0", 0)},
        {"job_runs_fired": (1, ("job", "fired_for")), "job_runs_recent": (0, ("job", "id"))}),
    "journal_entries": (
        {"broker": ("TEXT", 1, "'ibkr'", 1), "account_id": ("TEXT", 1, None, 2),
         "anchor_order_id": ("TEXT", 1, None, 3), "underlying_symbol": ("TEXT", 0, None, 0),
         "opened_on": ("TEXT", 0, None, 0), "plan_target": ("TEXT", 0, None, 0),
         "plan_invalidation": ("TEXT", 0, None, 0), "entry_note": ("TEXT", 0, None, 0),
         "followed_target": ("TEXT", 0, None, 0), "followed_invalidation": ("TEXT", 0, None, 0),
         "why_not_target": ("TEXT", 0, None, 0), "why_not_invalidation": ("TEXT", 0, None, 0),
         "exit_trigger": ("TEXT", 0, None, 0), "exit_trigger_other": ("TEXT", 0, None, 0),
         "lessons": ("TEXT", 0, None, 0), "close_note": ("TEXT", 0, None, 0),
         "created_at": ("TEXT", 1, None, 0), "updated_at": ("TEXT", 1, None, 0)},
        {"sqlite_autoindex_journal_entries_1": (1, ("broker", "account_id", "anchor_order_id"))}),
    "market_events": (
        {"source": ("TEXT", 1, None, 1), "event_id": ("TEXT", 1, None, 2),
         "starts_at": ("INTEGER", 1, None, 0), "country": ("TEXT", 1, None, 0),
         "title": ("TEXT", 1, None, 0), "impact": ("TEXT", 1, None, 0),
         "forecast": ("TEXT", 0, None, 0), "previous": ("TEXT", 0, None, 0),
         "raw": ("TEXT", 1, None, 0), "fetched_at": ("TEXT", 1, None, 0)},
        {"market_events_when": (0, ("starts_at",)),
         "sqlite_autoindex_market_events_1": (1, ("source", "event_id"))}),
    "position_snapshots": (
        {"broker": ("TEXT", 1, "'ibkr'", 1), "report_date": ("TEXT", 1, None, 3),
         "conid": ("TEXT", 1, None, 4), "account_id": ("TEXT", 1, None, 2),
         "symbol": ("TEXT", 1, None, 0), "asset_category": ("TEXT", 1, None, 0),
         "underlying_symbol": ("TEXT", 0, None, 0), "put_call": ("TEXT", 0, None, 0),
         "strike": ("REAL", 0, None, 0), "expiry": ("TEXT", 0, None, 0),
         "multiplier": ("REAL", 0, None, 0), "position": ("INTEGER", 1, None, 0),
         "mark_price": ("REAL", 0, None, 0), "position_value": ("REAL", 0, None, 0),
         "position_value_base": ("REAL", 0, None, 0), "cost_basis_money": ("REAL", 0, None, 0),
         "cost_basis_price": ("REAL", 0, None, 0), "fifo_pnl_unrealized": ("REAL", 0, None, 0),
         "side": ("TEXT", 0, None, 0), "open_date_time": ("TEXT", 0, None, 0),
         "currency": ("TEXT", 1, None, 0), "fx_rate_to_base": ("REAL", 1, None, 0),
         "raw": ("TEXT", 1, None, 0), "source_file": ("TEXT", 1, None, 0),
         "ingested_at": ("TEXT", 1, None, 0)},
        {"sqlite_autoindex_position_snapshots_1": (
            1, ("broker", "account_id", "report_date", "conid"))}),
    "price_bars": (
        {"conid": ("TEXT", 1, None, 1), "symbol": ("TEXT", 1, None, 0),
         "bar_size": ("TEXT", 1, None, 2), "ts": ("INTEGER", 1, None, 3),
         "open": ("REAL", 0, None, 0), "high": ("REAL", 0, None, 0), "low": ("REAL", 0, None, 0),
         "close": ("REAL", 0, None, 0), "volume": ("INTEGER", 0, None, 0),
         "source": ("TEXT", 1, None, 0), "fetched_at": ("TEXT", 1, None, 0)},
        {"sqlite_autoindex_price_bars_1": (1, ("conid", "bar_size", "ts"))}),
    "schema_version": (
        {"version": ("INTEGER", 1, None, 0), "applied_at": ("TEXT", 1, None, 0)},
        {}),
    "securities": (
        {"broker": ("TEXT", 1, "'ibkr'", 1), "conid": ("TEXT", 1, None, 2),
         "symbol": ("TEXT", 1, None, 0), "description": ("TEXT", 0, None, 0),
         "asset_category": ("TEXT", 0, None, 0), "sub_category": ("TEXT", 0, None, 0),
         "currency": ("TEXT", 0, None, 0), "multiplier": ("REAL", 0, None, 0),
         "strike": ("REAL", 0, None, 0), "expiry": ("TEXT", 0, None, 0),
         "put_call": ("TEXT", 0, None, 0), "underlying_conid": ("TEXT", 0, None, 0),
         "underlying_symbol": ("TEXT", 0, None, 0), "isin": ("TEXT", 0, None, 0),
         "listing_exchange": ("TEXT", 0, None, 0), "raw": ("TEXT", 1, None, 0),
         "updated_at": ("TEXT", 1, None, 0)},
        {"sqlite_autoindex_securities_1": (1, ("broker", "conid"))}),
    "sqlite_sequence": (
        {"name": ("", 0, None, 0), "seq": ("", 0, None, 0)},
        {}),
    "statements": (
        {"source_file": ("TEXT", 0, None, 1), "sha256": ("TEXT", 1, None, 0),
         "account_id": ("TEXT", 1, None, 0), "from_date": ("TEXT", 1, None, 0),
         "to_date": ("TEXT", 1, None, 0), "when_generated": ("TEXT", 0, None, 0),
         "base_currency": ("TEXT", 1, None, 0), "asset_filter": ("TEXT", 1, None, 0),
         "ingested_at": ("TEXT", 1, None, 0), "broker": ("TEXT", 1, "'ibkr'", 0)},
        {"sqlite_autoindex_statements_1": (1, ("source_file",))}),
    "trades": (
        {"broker": ("TEXT", 1, "'ibkr'", 1), "trade_id": ("TEXT", 1, None, 2),
         "ib_exec_id": ("TEXT", 0, None, 0), "transaction_id": ("TEXT", 0, None, 0),
         "ib_order_id": ("TEXT", 0, None, 0), "account_id": ("TEXT", 1, None, 0),
         "trade_date": ("TEXT", 1, None, 0), "date_time": ("TEXT", 0, None, 0),
         "asset_category": ("TEXT", 1, None, 0), "symbol": ("TEXT", 1, None, 0),
         "conid": ("TEXT", 0, None, 0), "underlying_symbol": ("TEXT", 0, None, 0),
         "underlying_conid": ("TEXT", 0, None, 0), "put_call": ("TEXT", 0, None, 0),
         "strike": ("REAL", 0, None, 0), "expiry": ("TEXT", 0, None, 0),
         "multiplier": ("REAL", 0, None, 0), "buy_sell": ("TEXT", 0, None, 0),
         "open_close": ("TEXT", 0, None, 0), "notes": ("TEXT", 0, None, 0),
         "level_of_detail": ("TEXT", 0, None, 0), "quantity": ("INTEGER", 1, None, 0),
         "trade_price": ("REAL", 0, None, 0), "currency": ("TEXT", 1, None, 0),
         "fx_rate_to_base": ("REAL", 1, None, 0), "proceeds": ("REAL", 0, None, 0),
         "proceeds_base": ("REAL", 0, None, 0), "ib_commission": ("REAL", 0, None, 0),
         "ib_commission_base": ("REAL", 0, None, 0), "ib_commission_currency": ("TEXT", 0, None, 0),
         "taxes": ("REAL", 0, None, 0), "fifo_pnl_realized": ("REAL", 0, None, 0),
         "fifo_pnl_realized_base": ("REAL", 0, None, 0), "mtm_pnl": ("REAL", 0, None, 0),
         "raw": ("TEXT", 1, None, 0), "source_file": ("TEXT", 1, None, 0),
         "first_seen_at": ("TEXT", 1, None, 0), "source_kind": ("TEXT", 1, "'activity'", 0),
         "fx_rate_estimated": ("INTEGER", 1, "0", 0), "pnl_estimated": ("INTEGER", 1, "0", 0)},
        {"sqlite_autoindex_trades_1": (1, ("broker", "trade_id")),
         "trades_asset": (0, ("asset_category", "trade_date")), "trades_date": (0, ("trade_date",)),
         "trades_exec": (1, ("broker", "ib_exec_id")), "trades_order": (0, ("ib_order_id",)),
         "trades_underlying": (0, ("underlying_symbol", "trade_date"))}),
    "watchlist": (
        {"symbol": ("TEXT", 0, None, 1), "note": ("TEXT", 0, None, 0),
         "earnings_on": ("TEXT", 0, None, 0), "alert_above": ("REAL", 0, None, 0),
         "alert_below": ("REAL", 0, None, 0), "earnings_next": ("TEXT", 0, None, 0),
         "earnings_confirmed": ("INTEGER", 0, None, 0), "earnings_timing": ("TEXT", 0, None, 0),
         "earnings_checked_at": ("TEXT", 0, None, 0), "added_at": ("TEXT", 1, None, 0)},
        {"sqlite_autoindex_watchlist_1": (1, ("symbol",))}),
}


def _baseline_tables(path: Path) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    """Every table in the journal at `path` once the baseline alone has run on it,
    as SQLite's pragmas state it, since another SQLite build may store its SQL
    differently."""
    with closing(db.connect(path)) as conn:
        db._baseline(conn)
        conn.commit()
        tables = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        return {table: (
            {c["name"]: (c["type"], c["notnull"], c["dflt_value"], c["pk"])
             for c in conn.execute(f"PRAGMA table_xinfo({table})")},
            {i["name"]: (i["unique"], tuple(c["name"] for c in conn.execute(
                f"PRAGMA index_xinfo({i['name']})") if c["key"]))
             for i in conn.execute(f"PRAGMA index_list({table})")})
            for (table,) in tables}


def test_the_baseline_leaves_version_19s_tables_whatever_the_schema_becomes(tmp_path):
    """The baseline is a released step, so what it makes of a journal's tables is
    version 19's for good: a table, a column or an index added to its literals
    would reach an old journal through it, and one a later step guards on (as
    version 20 guards on `source_files`) would skip that step's move of the rows.
    A change to the schema is a step of its own (`db._STEPS`)."""
    made = {"new": _baseline_tables(tmp_path / "new.db")}
    for release in RELEASES:
        (tmp_path / release).mkdir()
        made[release] = _baseline_tables(copied(release, tmp_path / release))
    for journal, tables in made.items():
        assert set(tables) == set(BASELINE_V19), journal
        for table, (columns, indexes) in tables.items():
            assert columns == BASELINE_V19[table][0], (journal, table)
            assert indexes == BASELINE_V19[table][1], (journal, table)


#: Each schema version's views, as the code compares them (exactly; `db._stale_views`).
VIEWS_BY_VERSION = {
    25: {
        "trade_legs": (
            'SELECT\n'
            '  broker,\n'
            '  ib_order_id,\n'
            '  conid,\n'
            '  account_id,\n'
            '  asset_category,\n'
            '  symbol,\n'
            '  underlying_symbol,\n'
            '  put_call,\n'
            '  strike,\n'
            '  expiry,\n'
            '  multiplier,\n'
            '  buy_sell,\n'
            '  open_close,\n'
            '  currency,\n'
            '  COUNT(*)                                            AS fills,\n'
            '  MIN(date_time)                                      AS first_fill_at,\n'
            '  MAX(date_time)                                      AS last_fill_at,\n'
            "  -- IBKR's trade dates, which a day's P&L is booked on. Not the date of\n"
            '  -- `first_fill_at`: an evening fill is booked on the next session, and an\n'
            '  -- order can fill over more than one day.\n'
            '  MIN(trade_date)                                     AS trade_date,\n'
            '  MAX(trade_date)                                     AS last_trade_date,\n'
            '  SUM(quantity)                                       AS quantity,\n'
            '  SUM(ABS(quantity) * trade_price) / SUM(ABS(quantity)) AS avg_price,\n'
            '  SUM(proceeds)                                       AS proceeds,\n'
            '  SUM(proceeds_base)                                  AS proceeds_base,\n'
            '  SUM(ib_commission)                                  AS commission,\n'
            '  SUM(ib_commission_base)                             AS commission_base,\n'
            '  SUM(fifo_pnl_realized)                              AS realized_pnl,\n'
            '  SUM(fifo_pnl_realized_base)                          AS realized_pnl_base,\n'
            '  -- PROVISIONAL, and the page has to be able to say so. MAX over the group\n'
            "  -- because one estimated fill makes the leg's base figures an estimate: these\n"
            '  -- columns are SUMs, so a single unconverted row taints the total it lands '
            'in.\n'
            '  MAX(fx_rate_estimated)                              AS fx_rate_estimated,\n'
            "  -- Same rule for the P&L: one fill the journal priced itself makes the leg's\n"
            '  -- realised figure an estimate until the statement replaces it.\n'
            '  MAX(pnl_estimated)                                  AS pnl_estimated,\n'
            '  -- A leg whose fills came only from a Trade Confirmation has no realised P&L\n'
            "  -- from IBKR yet, at most the journal's estimate (`pnl_estimated`), so a zero\n"
            '  -- here means "not IBKR\'s yet" rather than "broke even". MIN, so a leg '
            'holding\n'
            '  -- one settled fill and one same-session fill reads as settled=0: the mix is\n'
            '  -- not settled.\n'
            "  MIN(CASE WHEN source_kind = 'activity' THEN 1 ELSE 0 END) AS settled\n"
            'FROM trades\n'
            'GROUP BY broker, account_id, ib_order_id, conid'
        ),
        "trade_orders": (
            'SELECT\n'
            '  broker,\n'
            '  ib_order_id,\n'
            '  account_id,\n'
            '  -- An order never mixes categories (verified: IBKR order ids are per\n'
            '  -- instrument), so MIN is selection, not aggregation.\n'
            '  MIN(asset_category)            AS asset_category,\n'
            '  COUNT(*)                       AS leg_count,\n'
            '  SUM(fills)                     AS fills,\n'
            '  MIN(first_fill_at)             AS first_fill_at,\n'
            '  MAX(last_fill_at)              AS last_fill_at,\n'
            '  GROUP_CONCAT(DISTINCT underlying_symbol) AS underlyings,\n'
            '  GROUP_CONCAT(DISTINCT expiry)  AS expiries,\n'
            '  SUM(proceeds)                  AS proceeds,\n'
            '  SUM(proceeds_base)             AS proceeds_base,\n'
            '  SUM(commission)                AS commission,\n'
            '  SUM(commission_base)           AS commission_base,\n'
            '  SUM(realized_pnl)              AS realized_pnl,\n'
            '  SUM(realized_pnl_base)         AS realized_pnl_base,\n'
            "  -- Carried up from the legs, same rule: one estimated leg makes the order's\n"
            '  -- totals estimated, and one unsettled leg makes the order unsettled.\n'
            '  MAX(fx_rate_estimated)         AS fx_rate_estimated,\n'
            '  MAX(pnl_estimated)             AS pnl_estimated,\n'
            '  MIN(settled)                   AS settled\n'
            'FROM trade_legs\n'
            'GROUP BY broker, account_id, ib_order_id'
        ),
        "current_option_positions": (
            'SELECT p.*\n'
            'FROM position_snapshots p\n'
            'JOIN (SELECT broker, account_id, MAX(d) AS book_date FROM ( SELECT broker, '
            'account_id, report_date AS d FROM position_snapshots UNION ALL SELECT broker, '
            'account_id, report_date FROM equity_summaries  WHERE options_base = 0) GROUP BY '
            'broker, account_id) b ON b.broker = p.broker AND b.account_id = p.account_id '
            'AND b.book_date = p.report_date\n'
            "WHERE p.asset_category = 'OPT'"
        ),
    },
}

VIEWS_BY_VERSION[26] = {name: sql for name, sql in VIEWS_BY_VERSION[25].items()
                        if name != "current_option_positions"}
# Version 27 adds a watchlist column and changes no view.
VIEWS_BY_VERSION[27] = VIEWS_BY_VERSION[26]
VIEWS_BY_VERSION[28] = VIEWS_BY_VERSION[27]  # Trader annotations add tables only.


def test_the_live_views_are_the_views_of_the_current_schema_version():
    """A journal already at the head recreates no view when it opens: the live views
    replace the stored ones only inside the last step. So a view change without a
    recorded step leaves every such journal on the old view."""
    held = VIEWS_BY_VERSION[SCHEMA_VERSION]
    changes = [
        line
        for name in sorted(held.keys() | db._VIEW_SQL.keys())
        for line in difflib.unified_diff(
            held.get(name, "").splitlines(), db._VIEW_SQL.get(name, "").splitlines(),
            f"held {name}", f"live {name}", lineterm="", n=0)]
    assert not changes, (
        "a view changed: add a recorded step in db._STEPS that migrates it, then add that"
        " step's version to VIEWS_BY_VERSION with the new SQL, keeping this entry\n"
        + "\n".join(changes))


def test_a_released_journal_loses_the_option_positions_view_and_no_row(release, tmp_path):
    path = copied(release, tmp_path)
    tables = ("position_snapshots", "trades")
    with closing(sqlite3.connect(path)) as conn:
        before = [conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables]
    opened(path)
    with closing(sqlite3.connect(path)) as conn:
        after = [conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables]
    assert "current_option_positions" not in schema(path)
    assert after == before


def test_a_statement_read_again_after_the_open_adds_no_fill(release, tmp_path):
    """The fills a release stored are the ones today's ingest reads from the
    statement they came from, so the first sync after an update stores none twice."""
    path = opened(copied(release, tmp_path))
    again = tmp_path / "activity-again-20260301T000000Z.xml"
    again.write_text(DEMO_STATEMENT.read_text(encoding="utf-8") + "<!-- read again -->\n",
                     encoding="utf-8")
    with closing(db.connect(path)) as conn:
        (held,) = conn.execute("SELECT COUNT(*) FROM trades").fetchone()
        result = ingest_file(conn, again)
    assert (result.trades_inserted, result.trades_skipped_existing) == (0, held)
