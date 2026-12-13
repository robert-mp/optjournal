"""The one sync path, and the snapshot that rides on it.

`sync.py` sits below `jobs`, beside `flex` and `ingest`, which it calls, so `jobs`
imports it without a cycle through `web`.

What the tests here are about:

* THREE CALLERS, ONE IMPLEMENTATION. The page's Sync (`POST /api/jobs/run`),
  `optjournal sync` and the scheduler all run the `sync` job, so `new_trades` is
  the same count on each.
* THE SNAPSHOT CAPTURES WHAT CANNOT BE REFETCHED. A statement's rows can be asked
  of IBKR again, within its retention. What cannot come back is not in `raw/` at
  all: the bars, `market_events` and `watchlist`. So the snapshot copies the
  journal, and a copy of `raw/` would protect none of them.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from conftest import RAW_DIR, journal_path, unreadable

from optjournal import flex, jobs, runner
from optjournal.clock import MARKET_TZ
from optjournal.config import SNAPSHOTS, Home
from optjournal.db import write

#: What the `sync` job passes a scheduled run: no period, no force, the app's
#: short wait for the fetch lock, and no token handed over.
_SCHEDULED = {"from_date": None, "to_date": None, "force": False, "interactive": False,
              "token": None}

# --------------------------------------------------------------------------
# The snapshot.
# --------------------------------------------------------------------------


def test_the_snapshot_is_a_complete_readable_journal_not_just_a_file(populated):
    """`VACUUM INTO` must produce something a reader could restore from: the file
    exists, `PRAGMA integrity_check` passes, and every row count matches the live
    journal. A backup that exists and cannot be opened is worse than none, because
    it is believed."""
    from optjournal.db import backup, connect

    conn = connect(populated)
    tables = ("trades", "cash_transactions", "position_snapshots", "statements")
    before = {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in tables
    }
    snapshot, _ = backup(populated)
    conn.close()

    assert snapshot is not None and snapshot.is_file(), "no snapshot was written"
    restored = connect(snapshot)
    assert restored.execute("PRAGMA integrity_check").fetchone()[0] == "ok", (
        "the snapshot is corrupt, which is worse than absent because it is trusted"
    )
    after = {
        table: restored.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in tables
    }
    restored.close()
    assert after == before, f"the snapshot lost rows: {before} -> {after}"


def test_the_snapshot_captures_what_cannot_be_refetched(populated):
    """The bars and the watchlist are in no statement, so the snapshot is their
    only backup. The source refuses hourly bars older than 730 days and drops an
    expired option's chart, so neither can be fetched again."""
    from optjournal.db import backup, connect

    conn = connect(populated)
    conn.execute(
        "INSERT OR REPLACE INTO price_bars (conid, symbol, bar_size, ts, close,"
        " source, fetched_at) VALUES ('1','X','1h',1786100000,1.0,'yahoo','2026-08-09')")
    conn.execute("INSERT OR IGNORE INTO watchlist (symbol, note, added_at)"
                 " VALUES ('SNAP', 'perishable', '2026-08-09')")
    conn.commit()
    snapshot, _ = backup(populated)
    conn.close()
    assert snapshot is not None

    restored = connect(snapshot)
    assert restored.execute(
        "SELECT COUNT(*) FROM price_bars WHERE bar_size = '1h'").fetchone()[0] >= 1, (
        "the snapshot holds no hourly bars, which are the rows that cannot be "
        "recollected at any price"
    )
    assert restored.execute(
        "SELECT COUNT(*) FROM watchlist WHERE symbol = 'SNAP'").fetchone()[0] == 1
    restored.close()


def test_snapshot_retention_keeps_the_newest_and_deletes_the_oldest(populated):
    """Bounded, or the backup fills the disk it is protecting. By NAME rather than
    mtime, because the stamp in the name sorts chronologically and survives a copy
    that resets an mtime. A file of another journal's name is not this one's."""
    import os

    from optjournal.db import SNAPSHOTS_KEPT, backup

    out = populated.parent / SNAPSHOTS
    out.mkdir(exist_ok=True)
    old = [out / f"journal-202001{day:02d}T000000Z.db" for day in range(1, SNAPSHOTS_KEPT + 4)]
    for age, path in enumerate(old):
        path.write_bytes(b"x")
        os.utime(path, (2e9 - age, 2e9 - age))  # the oldest name has the newest mtime
    (out / "other-20200101T000000Z.db").write_bytes(b"x")

    written, _ = backup(populated)

    kept = sorted(p.name for p in out.glob("journal-*.db"))
    assert kept == sorted([*(p.name for p in old[-(SNAPSHOTS_KEPT - 1):]), written.name]), (
        "pruning removed the newest snapshots rather than the oldest")
    assert (out / "other-20200101T000000Z.db").is_file(), (
        "pruning reached a file belonging to a different journal")


def test_a_snapshot_of_a_journal_a_newer_optjournal_stamped_is_refused_with_its_reason(
        tmp_path):
    """A journal a newer optjournal has stamped is one the backup does not open. It
    takes no copy, and the guard's sentence is the reason the sync warns with."""
    from optjournal.db import SCHEMA_VERSION, backup, open_journal

    db = tmp_path / "journal.db"
    with open_journal(db) as conn:
        conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (?, 'later')",
                     (SCHEMA_VERSION + 1,))
        conn.commit()
    said = (f"this journal is at schema version {SCHEMA_VERSION + 1}, newer than this "
            f"optjournal's {SCHEMA_VERSION}: a newer copy has opened it. Restart optjournal "
            f"so the updated code serves it, or update this copy.")
    assert backup(db) == (None, f"the journal could not be snapshotted: {said}")
    assert not (tmp_path / SNAPSHOTS).exists(), "a copy was taken of a journal it refused"


def test_a_snapshot_that_fails_is_a_warning_where_the_sync_reports(tmp_path, monkeypatch):
    """`snapshot: null` alone reads as a sync with nothing to snapshot. The sync
    still succeeds, and the failure is a warning in its reply, which the page's
    Sync note and `optjournal sync` print, and in its run's detail."""
    from optjournal import sync as mod
    from optjournal.archive import newest_statement
    from optjournal.db import open_journal

    archive = newest_statement(RAW_DIR)

    fetched = flex.FetchResult(raw_path=archive, raw_bytes=archive.stat().st_size)

    monkeypatch.setattr(mod, "fetch", lambda *_a, **_k: fetched)
    db = tmp_path / "journal.db"
    (tmp_path / SNAPSHOTS).write_text("a file where the snapshot folder goes", encoding="utf-8")
    ctx = jobs.Context(Home(db, tmp_path / "raw"), query_id="7000001", **_SCHEDULED)
    with open_journal(db) as conn:
        outcome = runner.run_job(jobs.job_by_name("sync"), ctx=ctx)
        detail = conn.execute("SELECT detail FROM job_runs WHERE job = 'sync'").fetchone()[0]

    reply = outcome.value
    assert (outcome.status, reply["changed"], reply["snapshot"]) == ("ok", True, None)
    assert [w for w in reply["warnings"] if "snapshot" in w], reply["warnings"]
    assert "snapshot" in detail, detail


def test_a_sync_that_changed_nothing_writes_no_snapshot(populated, monkeypatch):
    """Seven identical copies a week would evict the one worth keeping.

    Retention is 8, so an unconditional snapshot on a quiet week rolls the window
    past the change that mattered. Asserted through the real `sync_journal` with
    the fetch stubbed, because the CONDITION is the interesting part.
    """
    from optjournal import sync as mod
    from optjournal.archive import newest_statement
    from optjournal.keychain import TokenMissing

    archive = newest_statement(RAW_DIR)
    assert archive is not None, "the archive holds no statement to re-ingest"

    fetched = flex.FetchResult(raw_path=archive, raw_bytes=archive.stat().st_size,
                                duplicate_of=archive)

    monkeypatch.setattr(mod, "fetch", lambda *_a, **_k: fetched)

    # Re-ingesting an already-ingested statement changes nothing by construction.
    result = mod.sync_journal(db_path=populated, archive_dir=RAW_DIR, query_id="7000001",
                              **_SCHEDULED)
    assert result["changed"] is False, "premise: this sync changed nothing"
    assert not (populated.parent / SNAPSHOTS).exists(), (
        "a no-op sync took a snapshot, so a quiet week evicts the snapshot from "
        "the day something actually happened"
    )
    assert (result["snapshot"], result["warnings"]) == (None, [])

    # A sync that stops with nothing folded changed nothing either: a missing token
    # on every scheduled run must not push a real snapshot out.
    def refused(*_a, **_k):
        raise TokenMissing("No keyring entry 'ibkr-flex-token' for account 'x'.")

    monkeypatch.setattr(mod, "fetch", refused)
    with pytest.raises(TokenMissing):
        mod.sync_journal(db_path=populated, archive_dir=RAW_DIR, query_id="7000001",
                         **_SCHEDULED)
    assert not (populated.parent / SNAPSHOTS).exists(), (
        "a sync that failed with nothing folded snapshotted an unchanged journal")


def test_a_sync_that_changed_something_writes_one_snapshot(tmp_path, monkeypatch):
    """The twin of the test above: a statement that brings trades leaves a
    readable copy of the journal beside it, named in the reply."""
    import sqlite3

    from optjournal import sync as mod
    from optjournal.archive import newest_statement
    from optjournal.db import open_journal

    archive = newest_statement(RAW_DIR)

    fetched = flex.FetchResult(raw_path=archive, raw_bytes=archive.stat().st_size)

    monkeypatch.setattr(mod, "fetch", lambda *_a, **_k: fetched)
    with open_journal(tmp_path / "journal.db") as conn:
        result = mod.sync_journal(db_path=journal_path(conn), archive_dir=tmp_path / "raw",
                                  query_id="7000001", **_SCHEDULED)
        trades = conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]

    assert result["changed"] is True and result["new_trades"] == trades > 0
    taken = sorted((tmp_path / SNAPSHOTS).glob("*.db"))
    assert [p.name for p in taken] == [result["snapshot"]], "the sync took no snapshot"
    copy = sqlite3.connect(taken[0])
    assert copy.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == trades
    copy.close()


def test_a_sync_reports_each_fill_it_brought_once_in_the_order_they_happened(
        tmp_path, monkeypatch):
    """`new_trade_rows` is what `optjournal sync` prints and `--json` emits: every
    fill the statement added, once, oldest first, as stored, beside the counts,
    its commission the cost it is, as every other surface states it."""
    from optjournal import sync as mod
    from optjournal.archive import newest_statement
    from optjournal.db import open_journal

    archive = newest_statement(RAW_DIR)

    fetched = flex.FetchResult(raw_path=archive, raw_bytes=archive.stat().st_size)

    monkeypatch.setattr(mod, "fetch", lambda *_a, **_k: fetched)
    db = tmp_path / "journal.db"
    result = mod.sync_journal(db_path=db, archive_dir=tmp_path / "raw", query_id="7000001",
                              **_SCHEDULED)

    shown = ("trade_date", "symbol", "buy_sell", "open_close", "quantity", "trade_price",
             "0.0 - ib_commission AS commission", "currency")
    with open_journal(db) as conn:
        stored = [dict(r) for r in conn.execute(
            f"SELECT date_time, {', '.join(shown)} FROM trades ORDER BY rowid")]
        cash = conn.execute("SELECT COUNT(*) FROM cash_transactions").fetchone()[0]
    shown = tuple(column.split(" AS ")[-1] for column in shown)
    oldest_first = sorted(stored, key=lambda r: r["date_time"] or r["trade_date"])
    assert stored and result["new_trade_rows"] == [
        {k: row[k] for k in shown} for row in oldest_first]
    assert (result["new_trades"], result["new_cash"]) == (len(stored), cash)


def test_a_confirm_landing_during_a_sync_is_not_the_syncs_new_trade(
    populated, monkeypatch, tmp_path,
):
    """The confirm poll runs on the scheduler's thread while the page's Sync runs
    on its own, so a confirm can land while a sync waits on its fetch. Its fill is
    the confirm's, so a byte-identical statement reports no new trade and takes no
    snapshot of nothing it brought."""
    from test_confirms import CONFIRM_XML, _ingest, _quoted

    from optjournal import sync as mod
    from optjournal.archive import newest_statement
    from optjournal.db import connect

    archive = newest_statement(RAW_DIR)
    confirm = tmp_path / "confirm-20260924.xml"
    confirm.write_text(CONFIRM_XML, encoding="utf-8")
    conn = connect(populated)

    fetched = flex.FetchResult(raw_path=archive, raw_bytes=archive.stat().st_size,
                                duplicate_of=archive)

    def fetch(*_a, **_k):
        with write(populated) as unit:
            _ingest(unit, confirm, _quoted(0.87))
        return fetched

    monkeypatch.setattr(mod, "fetch", fetch)
    result = mod.sync_journal(db_path=populated, archive_dir=RAW_DIR, query_id="7000001",
                              **_SCHEDULED)
    landed = conn.execute(
        "SELECT COUNT(*) FROM trades WHERE source_file = ?", (confirm.name,),
    ).fetchone()[0]
    conn.close()
    assert landed == 1, "premise: the confirm landed while the sync ran"
    assert (result["new_trades"], result["changed"], result["snapshot"]) == (0, False, None)
    assert not (populated.parent / SNAPSHOTS).exists()


@pytest.mark.parametrize(("restated", "new", "said"), [
    ({}, 0, "Synced. Nothing new. 1 same-session fill settled."),
    ({"tradeID": "1000000999"}, 1,
     "Synced: 1 new trade, 0 new cash rows. 1 same-session fill settled."),
], ids=["superseded", "dropped"])
def test_a_sync_that_settles_a_confirmed_fill_says_so_and_records_ok(
        tmp_path, monkeypatch, restated, new, said):
    """The confirm poll announced the fill the day it happened. The statement that
    settles it rewrites its row, or records the day under another trade id and
    drops the confirm, so the sync does not announce the fill as new, and says
    what it settled: the run is `ok`, its note and `optjournal sync` say it, and
    no snapshot is taken for a row that was already there."""
    from conftest import add_statement
    from test_confirms import ACTIVITY_XML, CONFIRM_XML, _ingest, _quoted, _with

    from optjournal import sync as mod
    from optjournal.db import read
    from optjournal.render import render_sync

    db = tmp_path / "journal.db"
    confirm = tmp_path / "confirm-20260924.xml"
    # A real account: the runner runs no IBKR job for the demo's.
    confirm.write_text(CONFIRM_XML.replace("U0000000", "U1"), encoding="utf-8")
    with write(db) as conn:
        add_statement(conn)                 # the base currency a confirm converts to
        _ingest(conn, confirm, _quoted(0.87))
    statement = tmp_path / "activity-20260925T050000Z.xml"
    statement.write_text(_with(ACTIVITY_XML.replace("U0000000", "U1"), **restated),
                         encoding="utf-8")

    fetched = flex.FetchResult(raw_path=statement, raw_bytes=statement.stat().st_size)

    monkeypatch.setattr(mod, "fetch", lambda *_a, **_k: fetched)
    outcome = runner.run_job(jobs.job_for(jobs.Role.SYNC), ctx=jobs.Context(
        Home(db, tmp_path), query_id="7000001"))
    result = outcome.value
    with read(db) as conn:
        kinds = [row[0] for row in conn.execute("SELECT source_kind FROM trades")]
        run = tuple(conn.execute("SELECT status, detail FROM job_runs").fetchone())
    assert kinds == ["activity"], "premise: the statement settled the confirmed fill"
    assert run == ("ok", said)
    assert (result["new_trades"], result["settled"]) == (new, 1)
    assert f"  {said}" in render_sync(result).splitlines(), "the command line said otherwise"
    assert (result["snapshot"] is None) is (new == 0), "a settle alone took a snapshot"


# --------------------------------------------------------------------------
# The first sync reaches back a year.
#
# The saved query is `Last30CalendarDays`, so when no statement has been ingested
# `sync_journal` asks its one request for the last year.
# --------------------------------------------------------------------------


def _stub_fetch(monkeypatch, calls: list[dict]):
    """Record what `sync_journal` asked for, and answer with the demo statement."""
    from optjournal import sync as mod
    from optjournal.archive import newest_statement

    archive = newest_statement(RAW_DIR)
    assert archive is not None, "the archive holds no statement to ingest"

    fetched = flex.FetchResult(raw_path=archive, raw_bytes=archive.stat().st_size,
                                duplicate_of=archive)

    def fetch(*_a, **kwargs):
        calls.append(kwargs)
        return fetched

    monkeypatch.setattr(mod, "fetch", fetch)
    return mod


def test_a_new_journal_asks_for_the_last_year(tmp_path, monkeypatch):

    calls: list[dict] = []
    mod = _stub_fetch(monkeypatch, calls)
    result = mod.sync_journal(db_path=tmp_path / "journal.db", archive_dir=tmp_path,
                              query_id="1", **_SCHEDULED)

    (asked,) = calls
    assert asked["from_date"] is not None and asked["to_date"] is not None, (
        "a new journal got the template's 30 days instead of a year"
    )
    assert result["summary"].startswith("First sync, fetched {} to {}".format(
        *(date.fromisoformat(asked[end]).isoformat() for end in ("from_date", "to_date"))))


def _noon(day: date) -> datetime:
    """Midday in New York on `day`, which is `day` as the market clock reads it."""
    return datetime(day.year, day.month, day.day, 12, tzinfo=MARKET_TZ)


def _newest_statement_end(conn) -> date:
    (last,) = conn.execute("SELECT MAX(to_date) FROM statements"
                           " WHERE source_file LIKE 'activity-%'").fetchone()
    return date.fromisoformat(last)


def test_a_journal_with_statements_keeps_the_template_period(populated, monkeypatch,
                                                              clock):
    from optjournal.db import connect

    calls: list[dict] = []
    mod = _stub_fetch(monkeypatch, calls)
    conn = connect(populated)
    clock["t"] = _noon(_newest_statement_end(conn) + timedelta(days=3))
    result = mod.sync_journal(db_path=populated, archive_dir=RAW_DIR, query_id="1", **_SCHEDULED)
    conn.close()

    (asked,) = calls
    assert asked["from_date"] is None and asked["to_date"] is None, (
        "a daily sync re-requested a year, spending a longer generation for nothing"
    )
    assert result["summary"] == ("Synced. Nothing new — payload identical to the last "
                                 "statement, so no duplicate was archived.")


def test_a_journal_behind_by_more_than_the_query_asks_for_the_whole_gap(
    populated, monkeypatch, clock
):
    """Five weeks shut, the query's 30 days would leave the days before them in no
    request. One request still, for every day since the newest statement."""
    from optjournal.db import connect

    calls: list[dict] = []
    mod = _stub_fetch(monkeypatch, calls)
    conn = connect(populated)
    last = _newest_statement_end(conn)
    clock["t"] = _noon(last + timedelta(days=40))
    result = mod.sync_journal(db_path=journal_path(conn), archive_dir=RAW_DIR, query_id="1",
                              **_SCHEDULED)
    conn.close()

    (asked,) = calls
    start, end = (datetime.strptime(asked[k], "%Y%m%d").date()
                  for k in ("from_date", "to_date"))
    assert start <= last + timedelta(days=2) and start.weekday() < 5
    assert end >= last + timedelta(days=36) and end.weekday() < 5
    assert result["summary"].startswith("Caught up a gap, fetched ")


def test_the_gap_counts_activity_statements_only_and_is_capped_at_a_year(conn):
    from conftest import add_statement

    from optjournal.flex import GAP_DAYS, SPAN_DAYS, gap_window
    from optjournal.stored import coverage

    add_statement(conn, source_file="activity-1.xml", sha256="a",
                  from_date="2025-01-01", to_date="2025-03-31")
    # A confirmation is one day of fills, not coverage of the days before it.
    add_statement(conn, source_file="confirm-20260601.xml", sha256="c", kind="confirm",
                  from_date="20260601", to_date="20260601")
    conn.commit()
    today = date(2026, 6, 3)
    window = gap_window(coverage(conn).last, today)
    start, end = (datetime.strptime(d, "%Y%m%d").date() for d in window)
    assert end == date(2026, 6, 2)
    assert (end - start).days + 1 <= SPAN_DAYS
    assert start.weekday() < 5
    assert gap_window(coverage(conn).last, date(2025, 3, 31) + timedelta(days=GAP_DAYS)) is None


def test_the_gap_and_the_history_plan_read_every_block_of_a_file(tmp_path, clock, conn):
    """A file holds one block per account, each with its own period. The second
    account's later end closes the gap, and its earlier start is where a history
    import resumes from. On a stopped clock, so IBKR's retention never reaches
    past the start the plan is read for."""
    from conftest import two_accounts

    from optjournal.flex import GAP_DAYS, gap_window
    from optjournal.ingest import ingest_file
    from optjournal.stored import coverage
    from optjournal.sync import history_plan

    path = two_accounts(tmp_path)
    text = path.read_text(encoding="utf-8")
    second = 'accountId="U9999999" fromDate="20250102" toDate="20260227"'
    assert second in text and 'dateOpened="20250102"' in text
    path.write_text(text.replace(second, 'accountId="U9999999" fromDate="20241202"'
                                         ' toDate="20260313"')
                    .replace('dateOpened="20250102"', 'dateOpened="20220519"'),
                    encoding="utf-8")
    ingest_file(conn, path)
    assert gap_window(coverage(conn).last, date(2026, 3, 13) + timedelta(days=GAP_DAYS)) is None
    assert history_plan(conn)[0][1] == "20241202"


def test_dates_passed_explicitly_win_on_a_new_journal(tmp_path, monkeypatch):

    calls: list[dict] = []
    mod = _stub_fetch(monkeypatch, calls)
    mod.sync_journal(db_path=tmp_path / "journal.db", archive_dir=tmp_path, query_id="1",
                     **{**_SCHEDULED, "from_date": "20260105", "to_date": "20260109"})

    (asked,) = calls
    assert (asked["from_date"], asked["to_date"]) == ("20260105", "20260109")


def test_a_first_collection_folds_in_the_archive_and_asks_ibkr_only_for_the_rest(
        tmp_path, monkeypatch, clock):
    """A journal holding no statement whose archive holds some (`raw/` restored
    beside a lost journal, or after `optjournal fetch`) is archived but not
    ingested, as `optjournal orders` reads it: the first collection folds them in,
    which asks IBKR nothing, then asks only for what they do not cover, the sync
    and the history import alike."""
    from conftest import DEMO_STATEMENT, as_real, connect_migrated

    from optjournal import sync as mod
    from optjournal.jobs import Context, Role, job_for

    home = Home(tmp_path / "journal.db", tmp_path / "raw")
    home.archive.mkdir()
    archived = as_real(DEMO_STATEMENT, home.archive)
    assert 'fromDate="20250102" toDate="20260227"' in archived.read_text(encoding="utf-8")
    clock["t"] = _noon(date(2026, 3, 2))
    asked: list[tuple[str | None, str | None]] = []

    def fetch(*_a, from_date=None, to_date=None, **_k):
        """IBKR's statement of the period asked, or of the query's 30 days."""
        asked.append((from_date, to_date))
        served = home.archive / "activity-U1234567-20260302T170000Z.xml"
        served.write_text(archived.read_text(encoding="utf-8").replace(
            'fromDate="20250102"', f'fromDate="{from_date or "20260130"}"'), encoding="utf-8")
        return flex.FetchResult(raw_path=served, raw_bytes=served.stat().st_size)

    monkeypatch.setattr(mod, "fetch", fetch)
    ctx = Context(home, query_id="7000001")
    assert runner.first_collection_wanted(ctx)
    for role in (Role.SYNC, Role.HISTORY):
        runner.run_job(job_for(role), ctx=ctx)
    assert asked == [(None, None)]
    conn = connect_migrated(home.journal)
    said = [tuple(r) for r in conn.execute("SELECT job, status, detail FROM job_runs")]
    conn.close()
    assert said[0] == ("sync", "ok", "Ingested 1 archived statement first. Synced. Nothing new.")


def test_a_first_sync_counts_the_archived_statements_it_read_and_names_one_it_could_not(
        tmp_path, monkeypatch, clock):
    """Of what the fold met, only a statement it read counts: a twin of it holds
    nothing new, and a file it could not read is named in the run's sentence, so
    the skip never reads as a clean run."""
    from conftest import DEMO_STATEMENT, as_real

    from optjournal import sync as mod

    archive = tmp_path / "raw"
    archive.mkdir()
    original = as_real(DEMO_STATEMENT, archive)
    (archive / "activity-demo-20260228T000000Z.xml").write_bytes(original.read_bytes())
    broken = archive / "activity-demo-20260301T000000Z.xml"
    broken.write_text("not a statement", encoding="utf-8")
    clock["t"] = _noon(date(2026, 3, 2))
    monkeypatch.setattr(mod, "fetch", lambda *_a, **_k: flex.FetchResult(
        raw_path=original, raw_bytes=original.stat().st_size, duplicate_of=original))
    outcome = runner.run_job(jobs.job_for(jobs.Role.SYNC),
                             ctx=jobs.Context(Home(tmp_path / "journal.db", archive),
                                              query_id="1"))
    assert outcome.value["archived"] == 1
    assert outcome.detail == (
        f"Ingested 1 archived statement first. Not ingested: {broken.name} is not readable "
        "XML: syntax error: line 1, column 0. Synced. Nothing new — payload identical to the "
        "last statement, so no duplicate was archived.")


def _archive_with_a_twin_and_a_broken_file(root: Path) -> tuple[Home, Path]:
    """A fresh journal whose archive holds a real account's statement, a copy of
    it under another name and a file that is no statement."""
    from conftest import DEMO_STATEMENT, as_real

    home = Home(root / "journal.db", root / "raw")
    home.archive.mkdir(parents=True)
    original = as_real(DEMO_STATEMENT, home.archive)
    (home.archive / "activity-demo-20260228T000000Z.xml").write_bytes(original.read_bytes())
    (home.archive / "activity-demo-20260301T000000Z.xml").write_text("not a statement",
                                                                     encoding="utf-8")
    return home, original


def test_a_first_sync_reports_its_fold_as_optjournal_ingest_reports_the_same_archive(
        tmp_path, monkeypatch, clock, capsys):
    """The fold is an ingest of the archive, so `optjournal sync` prints each file
    it met in the lines `optjournal ingest` prints for that archive, then the
    fetch's sentence alone, which those lines have already said the fold's part
    of, and exits as it does when one could not be read: a scheduled sync then
    signals a statement it could not fold in."""
    from optjournal import cli
    from optjournal import sync as mod

    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    clock["t"] = _noon(date(2026, 3, 2))
    ingested, _ = _archive_with_a_twin_and_a_broken_file(tmp_path / "ingest")
    code = cli.main(["ingest", "--db", str(ingested.journal), "--archive", str(ingested.archive)])
    by_ingest = (code, capsys.readouterr().out.splitlines()[1:])

    synced, original = _archive_with_a_twin_and_a_broken_file(tmp_path / "sync")
    monkeypatch.setattr(mod, "fetch", lambda *_a, **_k: flex.FetchResult(
        raw_path=original, raw_bytes=original.stat().st_size, duplicate_of=original))
    code = cli.main(["sync", "7000001", "--db", str(synced.journal),
                     "--archive", str(synced.archive)])
    printed = capsys.readouterr().out.splitlines()
    assert (code, printed[1:len(by_ingest[1]) + 1]) == by_ingest, printed
    assert printed[len(by_ingest[1]) + 2:len(by_ingest[1]) + 3] == [
        "  Synced. Nothing new — payload identical to the last statement, so no duplicate "
        "was archived."], printed


def test_a_twin_the_first_sync_folds_past_is_a_skip_not_a_warning(tmp_path, monkeypatch, clock):
    """A copy of a statement under another name holds nothing the journal lacks,
    so the run that skips it records no warning: the twin is no reason to read
    the run as needing a look."""
    from conftest import connect_migrated

    from optjournal import sync as mod
    from optjournal.jobs import Context, Role, job_for

    home, original = _archive_with_a_twin_and_a_broken_file(tmp_path)
    (home.archive / "activity-demo-20260301T000000Z.xml").unlink()
    clock["t"] = _noon(date(2026, 3, 2))
    monkeypatch.setattr(mod, "fetch", lambda *_a, **_k: flex.FetchResult(
        raw_path=original, raw_bytes=original.stat().st_size, duplicate_of=original))
    runner.run_job(job_for(Role.SYNC), ctx=Context(home, query_id="7000001"))
    with connect_migrated(home.journal) as conn:
        row = tuple(conn.execute("SELECT status, cause, detail FROM job_runs").fetchone())
    assert row == ("ok", None, "Ingested 1 archived statement first. Synced. Nothing new — "
                               "payload identical to the last statement, so no duplicate was "
                               "archived.")


def test_a_fold_the_cooldown_then_stops_is_the_runs_result(tmp_path, ibkr, clock, capsys):
    """`optjournal fetch` archives a statement without reading it and stamps the
    cooldown. A sync inside it still folds that statement in, and the fold is what
    the run did: `ok`, its sentence naming what it read and what it could not and
    why it did not fetch, the files as `optjournal ingest` prints them, a
    snapshot of the rows it wrote, and the exit an unreadable file earns."""
    from conftest import DEMO_STATEMENT, as_real, connect_migrated

    from optjournal import cli

    raw, db = tmp_path / "raw", tmp_path / "journal.db"
    clock["t"] = _noon(date(2026, 3, 2))
    real = as_real(DEMO_STATEMENT, tmp_path).read_bytes()
    ibkr.answer = lambda stage, _q: (
        b"<FlexStatementResponse><Status>Success</Status><ReferenceCode>1</ReferenceCode>"
        b"<Url>x</Url></FlexStatementResponse>" if stage == "SendRequest" else real)
    assert cli.main(["fetch", "7000001", "--archive", str(raw)]) == cli.EXIT_OK
    broken = raw / "activity-zz-broken.xml"
    broken.write_text("not a statement", encoding="utf-8")
    capsys.readouterr()

    code = cli.main(["sync", "7000001", "--db", str(db), "--archive", str(raw)])
    printed = capsys.readouterr().out
    with connect_migrated(db) as conn:
        row = tuple(conn.execute("SELECT status, cause, detail FROM job_runs").fetchone())
    assert row == ("ok", "warnings", (
        f"Ingested 1 archived statement first. Not ingested: {broken.name} is not readable "
        "XML: syntax error: line 1, column 0. Not fetched: query 7000001 was fetched at "
        "2026-03-02T17:00:00+00:00; retry in 900s."))
    assert (code, f"  {broken.name}: UNREADABLE, skipped" in printed.splitlines()) == (
        cli.EXIT_ERROR, True), printed
    assert list((tmp_path / SNAPSHOTS).glob("*.db")), "the fold's rows were left unsnapshotted"


def test_a_fold_the_cooldown_then_stops_warns_of_a_snapshot_it_could_not_take(
        tmp_path, monkeypatch, clock):
    """The fold's rows call for a snapshot whether the fetch after it lands or
    meets the cooldown, and one that cannot be taken is the run's warning either
    way, so no reader believes a copy exists."""
    from conftest import DEMO_STATEMENT, as_real

    from optjournal import sync as mod

    home = Home(tmp_path / "journal.db", tmp_path / "raw")
    home.archive.mkdir()
    as_real(DEMO_STATEMENT, home.archive)
    (tmp_path / SNAPSHOTS).write_text("a file where the snapshot folder goes", encoding="utf-8")
    clock["t"] = _noon(date(2026, 3, 2))

    def fetch(*_a, **_k):
        raise flex.FetchCooldown("1", clock["t"], 60)

    monkeypatch.setattr(mod, "fetch", fetch)
    result = mod.sync_journal(db_path=home.journal, archive_dir=home.archive,
                              query_id="1", **_SCHEDULED)
    assert (result["archive"], result["changed"], result["snapshot"]) == (None, True, None)
    assert [w for w in result["warnings"] if "snapshotted" in w], result["warnings"]


def test_a_cooldown_after_a_fold_that_changed_nothing_waits_on_no_other_writer(
        tmp_path, monkeypatch, clock):
    """A fold that changed nothing leaves the cooldown after it nothing to write
    and nothing to snapshot, so the run returns its result while another writer
    holds the journal, rather than waiting on that writer and failing busy."""
    from optjournal import sync as mod

    home = Home(tmp_path / "journal.db", tmp_path / "raw")
    home.archive.mkdir()
    (home.archive / "activity-zz-broken.xml").write_text("not a statement", encoding="utf-8")
    clock["t"] = _noon(date(2026, 3, 2))
    monkeypatch.setattr("optjournal.db.BUSY_TIMEOUT_MS", 100)
    writer = sqlite3.connect(home.journal)

    def fetch(*_a, **_k):
        writer.execute("BEGIN IMMEDIATE")
        raise flex.FetchCooldown("1", clock["t"], 60)

    monkeypatch.setattr(mod, "fetch", fetch)
    try:
        result = mod.sync_journal(db_path=home.journal, archive_dir=home.archive,
                                  query_id="1", **_SCHEDULED)
    finally:
        writer.close()
    assert (result["archive"], result["changed"], result["snapshot"]) == (None, False, None)
    assert result["folded"] and result["folded"]["unreadable"]


@pytest.mark.parametrize("fetch", ["lands", "cooldown"])
def test_a_first_sync_whose_archive_reads_nothing_names_each_file_as_ingest_does(
        tmp_path, ibkr, clock, capsys, fetch):
    """A file named as a statement is the reader's to see even when none reads:
    the archive may hold their only copy. So the first sync folds the archive in
    whenever it holds one, names each file it could not read in the lines and the
    exit `optjournal ingest` gives the same archive, and records the run as
    warnings, whether its own fetch then lands or meets the cooldown."""
    from conftest import DEMO_STATEMENT, as_real, connect_migrated

    from optjournal import cli
    from optjournal.archive import statement_files

    raw, db = tmp_path / "raw", tmp_path / "journal.db"
    clock["t"] = _noon(date(2026, 3, 2))
    real = as_real(DEMO_STATEMENT, tmp_path).read_bytes()
    ibkr.answer = lambda stage, _q: (
        b"<FlexStatementResponse><Status>Success</Status><ReferenceCode>1</ReferenceCode>"
        b"<Url>x</Url></FlexStatementResponse>" if stage == "SendRequest" else real)
    if fetch == "cooldown":
        assert cli.main(["fetch", "7000001", "--archive", str(raw)]) == cli.EXIT_OK
        (damaged,) = statement_files(raw)
    else:
        raw.mkdir()
        damaged = raw / "activity-cut.xml"
    damaged.write_bytes(real[:real.index(b">", real.index(b"<AccountInformation")) + 1])
    (raw / "activity-zz-broken.xml").write_text("not a statement", encoding="utf-8")
    capsys.readouterr()
    code = cli.main(["ingest", "--db", str(tmp_path / "ingest.db"), "--archive", str(raw)])
    by_ingest = (code, capsys.readouterr().out.splitlines()[1:])

    code = cli.main(["sync", "7000001", "--db", str(db), "--archive", str(raw)])
    printed = capsys.readouterr().out.splitlines()
    with connect_migrated(db) as conn:
        row = tuple(conn.execute("SELECT status, cause, detail FROM job_runs").fetchone())
    assert (code, printed[1:len(by_ingest[1]) + 1]) == by_ingest, printed
    assert (code, [line for line in printed if "UNREADABLE" in line]) == (cli.EXIT_ERROR, [
        f"  {damaged.name}: UNREADABLE, skipped", "  activity-zz-broken.xml: UNREADABLE, skipped"])
    unread = (f"Not ingested: {damaged.name} is not readable XML: no element found: line 5, "
              "column 157. Not ingested: activity-zz-broken.xml is not readable XML: syntax "
              "error: line 1, column 0.")
    assert row == {
        "lands": ("ok", "warnings", f"{unread} First sync, fetched 2025-02-28 to 2026-02-27: "
                                    "30 new trades, 17 new cash rows."),
        "cooldown": ("nothing", "warnings", f"{unread} Not fetched: query 7000001 was fetched "
                                            "at 2026-03-02T17:00:00+00:00; retry in 900s."),
    }[fetch]


def test_an_archived_statement_the_reader_cannot_read_is_named_never_a_crash(
        tmp_path, ibkr, clock, capsys):
    """A statement file whose permissions were lost in a copy or a restore is one
    the ingest cannot open, not a crash: `optjournal ingest` names it and exits as
    for any unreadable file, and the first sync names it in the same lines, still
    lands its own fetch, and records the run as warnings."""
    from conftest import DEMO_STATEMENT, as_real, connect_migrated

    from optjournal import cli

    raw, db = tmp_path / "raw", tmp_path / "journal.db"
    raw.mkdir()
    clock["t"] = _noon(date(2026, 3, 2))
    real = as_real(DEMO_STATEMENT, tmp_path).read_bytes()
    ibkr.answer = lambda stage, _q: (
        b"<FlexStatementResponse><Status>Success</Status><ReferenceCode>1</ReferenceCode>"
        b"<Url>x</Url></FlexStatementResponse>" if stage == "SendRequest" else real)
    locked = raw / "activity-locked.xml"
    locked.write_bytes(real)
    unreadable(locked)
    capsys.readouterr()

    code = cli.main(["ingest", "--db", str(tmp_path / "ingest.db"), "--archive", str(raw)])
    by_ingest = (code, capsys.readouterr().out.splitlines()[1:])
    denied = f"{locked.name} cannot be read: [Errno 13] Permission denied: {str(locked)!r}"
    assert by_ingest == (cli.EXIT_ERROR, [
        f"  {locked.name}: UNREADABLE, skipped", f"    ! {denied}",
        "  totals: trades=0, cash_transactions=0, position_snapshots=0, securities=0",
        "  1 file(s) could not be read; see above"])

    code = cli.main(["sync", "7000001", "--db", str(db), "--archive", str(raw)])
    printed = capsys.readouterr().out.splitlines()
    with connect_migrated(db) as conn:
        row = tuple(conn.execute("SELECT status, cause, detail FROM job_runs").fetchone())
    assert (code, printed[1:len(by_ingest[1]) + 1]) == by_ingest, printed
    assert row == ("ok", "warnings", f"Not ingested: {denied}. First sync, fetched "
                                     "2025-02-28 to 2026-02-27: 30 new trades, 17 new cash rows.")


def test_a_fetch_archives_its_reply_beside_a_copy_it_cannot_read_and_names_that_copy(
        tmp_path, ibkr, clock, caplog):
    """The fetch's dedupe reads every archived file of the reply's size for a copy
    of it. One the reader cannot open is no copy to file the reply as, so
    `optjournal fetch` archives the reply it spent a request on beside it, and
    names it in the sentence `optjournal ingest` prints for it."""
    from conftest import DEMO_STATEMENT, as_real

    from optjournal import cli
    from optjournal.archive import statement_files

    raw = tmp_path / "raw"
    raw.mkdir()
    clock["t"] = _noon(date(2026, 3, 2))
    real = as_real(DEMO_STATEMENT, tmp_path).read_bytes()
    ibkr.answer = lambda stage, _q: (
        b"<FlexStatementResponse><Status>Success</Status><ReferenceCode>1</ReferenceCode>"
        b"<Url>x</Url></FlexStatementResponse>" if stage == "SendRequest" else real)
    locked = raw / "activity-locked.xml"
    locked.write_bytes(real)
    unreadable(locked)

    with caplog.at_level("WARNING", logger="optjournal"):
        code = cli.main(["fetch", "7000001", "--archive", str(raw)])
    (fetched,) = set(statement_files(raw)) - {locked}
    assert (code, fetched.read_bytes() == real) == (cli.EXIT_OK, True)
    assert [r.getMessage() for r in caplog.records] == [
        f"{locked.name} cannot be read: [Errno 13] Permission denied: {str(locked)!r}"]


def test_a_fetched_statement_the_reader_cannot_read_stops_the_unit_with_its_name(
        tmp_path, monkeypatch, clock):
    """The sync's own unit reads the statement the fetch just archived. One the
    reader cannot open stops the run with the sentence every caller prints,
    naming the file, rather than a bare PermissionError."""
    from conftest import DEMO_STATEMENT, as_real

    from optjournal import sync as mod
    from optjournal.statement import StatementUnreadable

    archive = tmp_path / "raw"
    archive.mkdir()
    clock["t"] = _noon(date(2026, 3, 2))
    fetched = as_real(DEMO_STATEMENT, tmp_path)
    size = fetched.stat().st_size
    unreadable(fetched)
    monkeypatch.setattr(mod, "fetch", lambda *_a, **_k: flex.FetchResult(
        raw_path=fetched, raw_bytes=size))
    with pytest.raises(StatementUnreadable) as raised:
        mod.sync_journal(db_path=tmp_path / "journal.db", archive_dir=archive,
                         query_id="1", **_SCHEDULED)
    assert str(raised.value) == (
        f"{fetched.name} cannot be read: [Errno 13] Permission denied: {str(fetched)!r}")


@pytest.mark.parametrize("archived", ["nothing", "a directory"])
def test_a_first_sync_whose_archive_holds_no_file_named_as_a_statement_folds_nothing(
        tmp_path, ibkr, clock, capsys, archived):
    """With no file named as a statement there is nothing to fold in, so the sync
    reports no fold, only what it fetched, and exits as a clean fetch does. A
    directory named as a statement is no file, and never stops the sync."""
    import json

    from conftest import DEMO_STATEMENT, as_real

    from optjournal import cli

    raw = tmp_path / "raw"
    raw.mkdir()
    if archived == "a directory":
        (raw / "activity-dir.xml").mkdir()
    clock["t"] = _noon(date(2026, 3, 2))
    real = as_real(DEMO_STATEMENT, tmp_path).read_bytes()
    ibkr.answer = lambda stage, _q: (
        b"<FlexStatementResponse><Status>Success</Status><ReferenceCode>1</ReferenceCode>"
        b"<Url>x</Url></FlexStatementResponse>" if stage == "SendRequest" else real)
    code = cli.main(["sync", "7000001", "--db", str(tmp_path / "journal.db"),
                     "--archive", str(raw), "--json"])
    synced = json.loads(capsys.readouterr().out)
    assert (code, synced["folded"], synced["summary"]) == (
        cli.EXIT_OK, None, "First sync, fetched 2025-02-28 to 2026-02-27: 30 new trades, "
                           "17 new cash rows.")


def test_a_stop_after_the_fold_names_what_the_fold_did(tmp_path, monkeypatch, clock):
    """A restored home on a new machine: the archive is here, the token is not.
    The fold lands, then the fetch stops on the missing token. The stop keeps its
    cause, and its message, which the run keeps, says first what the fold read and
    what it could not; each file it could not read is one line in the server's
    log, which a scheduled run has nothing else of; and the rows it wrote are
    snapshotted."""
    import logging

    from conftest import connect_migrated

    from optjournal import logs
    from optjournal import sync as mod
    from optjournal.jobs import Context, Role, job_for
    from optjournal.keychain import TokenMissing

    home, _ = _archive_with_a_twin_and_a_broken_file(tmp_path)
    clock["t"] = _noon(date(2026, 3, 2))

    def fetch(*_a, **_k):
        raise TokenMissing("No keyring entry 'ibkr-flex-token' for account 'x'.")

    monkeypatch.setattr(mod, "fetch", fetch)
    logs.configure(logging.WARNING, home)
    runner.run_job(job_for(Role.SYNC), ctx=Context(home, query_id="7000001"))
    for handler in logging.getLogger().handlers:
        handler.flush()
    with connect_migrated(home.journal) as conn:
        row = tuple(conn.execute("SELECT status, cause, detail FROM job_runs").fetchone())
    broken = "activity-demo-20260301T000000Z.xml"
    unread = f"Not ingested: {broken} is not readable XML: syntax error: line 1, column 0"
    assert row == ("failed", "token_missing", (
        f"Ingested 1 archived statement first. {unread}. No keyring entry 'ibkr-flex-token' "
        "for account 'x'."))
    assert [line.partition("optjournal.sync: ")[2] for line in logs.log_path(home).read_text(
        encoding="utf-8").splitlines() if broken in line] == [unread]
    assert list((tmp_path / SNAPSHOTS).glob("*.db")), "the fold's rows were left unsnapshotted"


@pytest.mark.parametrize("fetch", ["cooldown", "stop"])
def test_optjournal_sync_at_a_terminal_names_each_file_it_could_not_fold_in_once(
        tmp_path, fetch):
    """A person at a terminal reads one account of a file the fold could not
    read: the lines `optjournal ingest` prints, when the cooldown makes the fold
    the run's result, or the stop's message, which says the fold's clause first.
    A subprocess, because only a process with no handler of its own logs to its
    stderr (`logs.configure`). The stop is the keyring this suite refuses."""
    import json
    import os
    import subprocess
    import sys
    from datetime import UTC

    home, _ = _archive_with_a_twin_and_a_broken_file(tmp_path)
    if fetch == "cooldown":
        (home.archive / ".fetch-state.json").write_text(json.dumps(
            {"7000001": {"last_fetch": datetime.now(UTC).isoformat(timespec="seconds")}}),
            encoding="utf-8")
    script = (
        "import sys\n"
        "from optjournal import cli\n"
        f"sys.exit(cli.main(['sync', '7000001', '--db', {str(home.journal)!r},"
        f" '--archive', {str(home.archive)!r}]))\n"
    )
    run = subprocess.run([sys.executable, "-c", script], capture_output=True,
                         encoding="utf-8", check=False, timeout=60,
                         env={**os.environ, "OPTJOURNAL_HOME": str(tmp_path / "home")})
    said = run.stdout + run.stderr
    assert said.count("activity-demo-20260301T000000Z.xml is not") == 1, said


@pytest.mark.parametrize("left", ["a row out", "no snapshot"])
def test_a_stop_after_the_fold_says_what_the_fold_warned_of(tmp_path, monkeypatch, clock, left):
    """A fold's warnings are said once only: the next sync folds nothing. So a
    stop after the fold says them as a sync that lands does, after the stop: a
    row the folded statement left out, and a snapshot of the fold's rows that
    could not be taken."""
    import re

    from conftest import DEMO_STATEMENT, as_real

    from optjournal import sync as mod
    from optjournal.jobs import Context, Role, job_for
    from optjournal.outcome import Cause

    home = Home(tmp_path / "journal.db", tmp_path / "raw")
    home.archive.mkdir()
    archived = as_real(DEMO_STATEMENT, home.archive)
    if left == "a row out":
        damaged, n = re.subn(r'(<Trade [^>]*?)\stradeID="[^"]*"', r"\1",
                             archived.read_text(encoding="utf-8"), count=1)
        assert n == 1, "premise: a Trade row to leave its id out of"
        archived.write_text(damaged, encoding="utf-8")
        warning = "1 Trade row without trade_id: not stored"
    else:
        (tmp_path / SNAPSHOTS).write_text("a file where the snapshot folder goes",
                                          encoding="utf-8")
        warning = "the journal could not be snapshotted: "
    clock["t"] = _noon(date(2026, 3, 2))

    def fetch(*_a, **_k):
        raise flex.FlexUnreachable("IBKR did not answer")

    monkeypatch.setattr(mod, "fetch", fetch)
    outcome = runner.run_job(job_for(Role.SYNC), ctx=Context(home, query_id="7000001"))
    assert outcome.cause is Cause.TRANSIENT
    assert outcome.detail.startswith(
        f"Ingested 1 archived statement first. IBKR did not answer. {warning}"), outcome.detail


def test_a_fold_that_left_a_file_unread_fails_the_sync_whatever_stopped_it_after(
        tmp_path, monkeypatch, clock, capsys):
    """IBKR unreachable after a fold that could not read a file is still the
    failed sync `optjournal ingest` of that archive is, not a quiet "try later":
    the next sync finds a statement in the journal, folds nothing and never names
    the file again."""
    from optjournal import cli
    from optjournal import sync as mod

    home, _ = _archive_with_a_twin_and_a_broken_file(tmp_path)
    clock["t"] = _noon(date(2026, 3, 2))

    def fetch(*_a, **_k):
        raise flex.FlexUnreachable("IBKR could not be reached")

    monkeypatch.setattr(mod, "fetch", fetch)
    code = cli.main(["sync", "7000001", "--db", str(home.journal),
                     "--archive", str(home.archive)])
    assert code == cli.EXIT_ERROR, capsys.readouterr().err


@pytest.mark.parametrize("stop", ["unreadable", "busy"])
def test_a_stop_in_the_fetched_statements_unit_keeps_what_the_fold_did(
        tmp_path, monkeypatch, clock, stop):
    """The fold lands and the fetch brings a statement, then that statement's own
    unit stops: it cannot be read, or another writer holds the journal. The rows
    the fold wrote are still the run's, so they are snapshotted. A stop says first
    what the fold did, and a bug, which a busy journal is to the run, is raised
    as it was."""
    import sqlite3

    from conftest import DEMO_STATEMENT, as_real

    from optjournal import sync as mod
    from optjournal.statement import StatementUnreadable

    archive = tmp_path / "raw"
    archive.mkdir()
    as_real(DEMO_STATEMENT, archive)
    clock["t"] = _noon(date(2026, 3, 2))
    fetched = tmp_path / "activity-U1234567-20260302T170000Z.xml"
    fetched.write_text("not a statement", encoding="utf-8")
    monkeypatch.setattr(mod, "fetch", lambda *_a, **_k: flex.FetchResult(
        raw_path=fetched, raw_bytes=fetched.stat().st_size))
    if stop == "busy":
        def busy(_path):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(mod, "write", busy)
    with pytest.raises((StatementUnreadable, sqlite3.OperationalError)) as raised:
        mod.sync_journal(db_path=tmp_path / "journal.db", archive_dir=archive,
                         query_id="1", **_SCHEDULED)
    assert str(raised.value) == {
        "unreadable": f"Ingested 1 archived statement first. {fetched.name} is not readable "
                      "XML: syntax error: line 1, column 0",
        "busy": "database is locked"}[stop]
    assert list((tmp_path / SNAPSHOTS).glob("*.db")), "the fold's rows were left unsnapshotted"


def test_a_row_the_fold_left_out_is_the_runs_warning(tmp_path, monkeypatch, clock):
    """The fold reads the archive as `optjournal ingest` does, which leaves out a
    row missing a field its table requires and says so. The run says so too: its
    note names the rows, and its cause is warnings, so the page tints it."""
    import re

    from conftest import DEMO_STATEMENT, as_real

    from optjournal import sync as mod
    from optjournal.jobs import Context, Role, job_for
    from optjournal.outcome import Cause

    home = Home(tmp_path / "journal.db", tmp_path / "raw")
    home.archive.mkdir()
    archived = as_real(DEMO_STATEMENT, home.archive)
    damaged, n = re.subn(r'(<Trade [^>]*?)\stradeID="[^"]*"', r"\1",
                         archived.read_text(encoding="utf-8"), count=1)
    assert n == 1, "premise: a Trade row to leave its id out of"
    archived.write_text(damaged, encoding="utf-8")
    clock["t"] = _noon(date(2026, 3, 2))
    monkeypatch.setattr(mod, "fetch", lambda *_a, **_k: flex.FetchResult(
        raw_path=archived, raw_bytes=archived.stat().st_size, duplicate_of=archived))
    outcome = runner.run_job(job_for(Role.SYNC), ctx=Context(home, query_id="7000001"))
    assert (outcome.cause, outcome.detail) == (Cause.WARNINGS, (
        "Ingested 1 archived statement first. Synced. Nothing new — payload identical to "
        "the last statement, so no duplicate was archived. 1 Trade row without trade_id: "
        "not stored"))


def test_a_fold_whose_fetched_statement_brings_nothing_new_is_snapshotted(
        tmp_path, monkeypatch, clock):
    """The rows a fold wrote are the run's writes, so a sync whose fetched
    statement adds nothing still takes the snapshot they call for (R4)."""
    from optjournal import sync as mod

    home, original = _archive_with_a_twin_and_a_broken_file(tmp_path)
    clock["t"] = _noon(date(2026, 3, 2))
    monkeypatch.setattr(mod, "fetch", lambda *_a, **_k: flex.FetchResult(
        raw_path=original, raw_bytes=original.stat().st_size, duplicate_of=original))
    result = mod.sync_journal(db_path=home.journal, archive_dir=home.archive,
                              query_id="1", **_SCHEDULED)
    assert (result["changed"], result["snapshot"] is not None) == (True, True), result


def test_a_first_collection_that_folds_in_the_demos_statement_asks_ibkr_nothing(
        tmp_path, monkeypatch, clock):
    """The demo's own statement in `raw/` makes the journal the demo's once it is
    folded in, and the demo journal never reaches IBKR: the sync is refused before
    it fetches, as a sync after `optjournal ingest` of that statement is, and the
    journal holds the demo's account alone."""
    from conftest import DEMO_STATEMENT, as_real, connect_migrated

    from optjournal import sync as mod
    from optjournal.config import Refused
    from optjournal.db import accounts
    from optjournal.jobs import Context, Role, job_for
    from optjournal.synthetic import DEMO_ACCOUNT, DEMO_REFUSAL

    home = Home(tmp_path / "journal.db", tmp_path / "raw")
    home.archive.mkdir()
    (home.archive / DEMO_STATEMENT.name).write_bytes(DEMO_STATEMENT.read_bytes())
    clock["t"] = _noon(date(2026, 12, 4))
    real = as_real(DEMO_STATEMENT, tmp_path)
    asked: list[str | None] = []

    def fetch(*_a, token=None, **_k):
        """A real account's statement, as IBKR answers the real token."""
        asked.append(token)
        served = home.archive / "activity-U1234567-20261204T170000Z.xml"
        served.write_bytes(real.read_bytes())
        return flex.FetchResult(raw_path=served, raw_bytes=served.stat().st_size)

    monkeypatch.setattr(mod, "fetch", fetch)
    outcome = runner.run_job(job_for(Role.SYNC),
                             ctx=Context(home, query_id="7000001", token="the real token"))
    conn = connect_migrated(home.journal)
    held = sorted(accounts(conn))
    conn.close()
    assert (asked, held) == ([], [DEMO_ACCOUNT])
    assert isinstance(outcome.stop, Refused)
    assert (outcome.stop.kind, str(outcome.stop)) == ("demo", DEMO_REFUSAL)


@pytest.mark.parametrize(("today", "expected"), [
    # Tuesday: yesterday is Monday, a year back is a Tuesday.
    (date(2026, 9, 29), ("20250929", "20260928")),
    # Monday: yesterday is Sunday, so the end rolls back to Friday.
    (date(2026, 9, 28), ("20250926", "20260925")),
    # Sunday: the end rolls back to Friday, and the start lands 52 weeks
    # earlier on a Friday too.
    (date(2026, 8, 9), ("20250808", "20260807")),
])
def test_first_sync_window_edges(today, expected):
    from optjournal.flex import first_sync_window

    assert first_sync_window(today) == expected


def test_first_sync_window_holds_ibkrs_rules_for_every_day_of_a_year():
    """Each of IBKR's rules: a period that runs forward, ends before today, starts
    and ends on weekdays, and is a year inclusive at the longest."""
    from optjournal.flex import SPAN_DAYS, first_sync_window

    start_of_year = date(2026, 1, 1)
    for offset in range(366):
        today = start_of_year + timedelta(days=offset)
        window = first_sync_window(today)
        start, end = (datetime.strptime(d, "%Y%m%d").date() for d in window)
        assert start <= end < today, f"{today}: {start} to {end}"
        assert end.weekday() < 5 and start.weekday() < 5, f"{today}: weekend date"
        assert (end - start).days + 1 <= SPAN_DAYS, f"{today}: too long"


# --------------------------------------------------------------------------
# The history import: everything IBKR still holds before the oldest statement.
# --------------------------------------------------------------------------


def _days(chunks):
    return [(datetime.strptime(a, "%Y%m%d").date(), datetime.strptime(b, "%Y%m%d").date())
            for a, b in chunks]


def test_history_walks_back_to_the_account_opening_newest_first():
    from optjournal.flex import history_chunks

    chunks = history_chunks(date(2025, 8, 1), date(2022, 5, 19), date(2026, 9, 29))
    assert chunks[0][1] == "20250801", "the newest chunk must meet the oldest statement"
    assert chunks[-1][0] == "20220519", "the import stops at the account's opening"
    assert chunks == sorted(chunks, reverse=True), "newest year first"


def test_history_stops_at_ibkrs_retention_for_an_older_account():
    from optjournal.flex import history_chunks

    chunks = history_chunks(date(2025, 8, 1), date(2015, 1, 5), date(2026, 9, 29))
    # 1 January 2022 is a Saturday, so the floor rolls forward to Monday.
    assert chunks[-1][0] == "20220103"


def test_history_that_already_reaches_the_floor_asks_for_nothing():
    from optjournal.flex import history_chunks

    assert history_chunks(date(2022, 5, 19), date(2022, 5, 19), date(2026, 9, 29)) == []
    assert history_chunks(date(2021, 3, 1), None, date(2026, 9, 29)) == []


@pytest.mark.parametrize("covered_from", [
    date(2025, 8, 11),   # a Monday, so the newest chunk must reach the Friday before
    date(2025, 8, 1),
    date(2025, 8, 3),    # a Sunday
])
def test_history_chunks_hold_ibkrs_rules_and_leave_no_gap(covered_from):
    from optjournal.flex import SPAN_DAYS, history_chunks

    today = date(2026, 9, 29)
    chunks = _days(history_chunks(covered_from, date(2022, 5, 19), today))
    assert chunks
    for start, end in chunks:
        assert start.weekday() < 5 and end.weekday() < 5, f"weekend in {start}-{end}"
        assert start <= end < today
        assert (end - start).days + 1 <= SPAN_DAYS, f"{start}-{end} too long"
    # Each older chunk must reach the newer one's start, or the days between them
    # are in no request at all.
    for (newer_start, _), (_, older_end) in zip(chunks, chunks[1:], strict=False):
        assert older_end >= newer_start - timedelta(days=1), (
            f"gap between {older_end} and {newer_start}")
    assert chunks[0][1] >= covered_from - timedelta(days=3), "gap before the oldest statement"


def _stub_history(monkeypatch, *, plan, refuse_after=None, busy_after=None):
    """`import_history` with the plan fixed and the network replaced."""
    from optjournal import sync as mod
    from optjournal.archive import newest_statement
    from optjournal.flex import FlexError
    from optjournal.locks import LockTimeout

    archive = newest_statement(RAW_DIR)
    calls: list[dict] = []

    fetched = flex.FetchResult(raw_path=archive, raw_bytes=0)

    def fetch(*_a, **kwargs):
        if refuse_after is not None and len(calls) >= refuse_after:
            calls.append(kwargs)
            raise FlexError("1003: Statement is not available.")
        if busy_after is not None and len(calls) >= busy_after:
            calls.append(kwargs)
            raise LockTimeout("raw/.fetch.lock held by another fetch")
        calls.append(kwargs)
        return fetched

    monkeypatch.setattr(mod, "history_plan", lambda *_a, **_k: plan)
    monkeypatch.setattr(mod, "fetch", fetch)
    return mod, calls


def test_import_history_fetches_every_chunk_forced_and_paced(tmp_path, monkeypatch):

    plan = [("20240802", "20250801"), ("20230804", "20240802")]
    mod, calls = _stub_history(monkeypatch, plan=plan)
    slept: list[float] = []
    result = mod.import_history(db_path=tmp_path / "journal.db", archive_dir=tmp_path,
                                query_id="1", pause=slept.append)

    assert [(c["from_date"], c["to_date"]) for c in calls] == plan
    assert all(c["force"] for c in calls), (
        "a chunk hit the 15-minute cooldown meant for re-fetching one statement")
    assert slept == [flex.PAUSE_S], "one pause between two chunks, none before"
    assert (result.fetched, result.stop) == (True, None)
    assert result.summary.startswith("2 of 2 years fetched"), result.summary


def test_import_history_counts_only_what_its_own_statements_brought(
        populated, tmp_path, monkeypatch):
    """A confirm poll that lands a fill while a chunk is being fetched is the
    confirm job's, not the import's, so the import counts no "1 new trade" and
    takes no snapshot for it."""
    from test_confirms import CONFIRM_XML, _ingest, _quoted

    from optjournal.db import connect

    mod, _calls = _stub_history(monkeypatch, plan=[("20240802", "20250801")])
    confirm = tmp_path / "confirm-20260924.xml"
    confirm.write_text(CONFIRM_XML, encoding="utf-8")
    conn = connect(populated)
    stub = mod.fetch

    def fetch(*args, **kwargs):
        with write(populated) as unit:
            _ingest(unit, confirm, _quoted(0.87))
        return stub(*args, **kwargs)

    monkeypatch.setattr(mod, "fetch", fetch)
    result = mod.import_history(db_path=populated, archive_dir=RAW_DIR, query_id="1",
                                pause=lambda _s: False)
    landed = conn.execute(
        "SELECT COUNT(*) FROM trades WHERE source_file = ?", (confirm.name,),
    ).fetchone()[0]
    conn.close()
    assert landed == 1, "premise: the confirm landed while the import ran"
    assert "0 new trade" in result.summary, result.summary
    assert not (populated.parent / SNAPSHOTS).exists(), (
        "the confirm's fill took the import's snapshot")


def test_a_history_import_warns_of_what_a_sync_warns_of(tmp_path, monkeypatch):
    """A row a chunk's reader left out, and a snapshot the import could not take,
    are what a sync warns of, so the import's run carries them as its cause and
    tints warn as a sync's does, its detail naming each."""
    import re

    from optjournal.archive import newest_statement
    from optjournal.outcome import Cause, tone_of

    text = newest_statement(RAW_DIR).read_text(encoding="utf-8")
    damaged, n = re.subn(r'(<Trade [^>]*?)\stradeID="[^"]*"', r"\1", text, count=1)
    assert n == 1, "premise: a Trade row to leave its id out of"
    for case in ("row", "snapshot"):
        root = tmp_path / case
        (root / "raw").mkdir(parents=True)
        reply = root / "activity-chunk.xml"
        reply.write_text(damaged if case == "row" else text, encoding="utf-8")
        if case == "snapshot":
            (root / SNAPSHOTS).write_text("a file where the snapshot folder goes", encoding="utf-8")
        mod, _calls = _stub_history(monkeypatch, plan=[("20240802", "20250801")])
        monkeypatch.setattr(mod, "fetch", lambda *_a, _r=reply, **_k: flex.FetchResult(
            raw_path=_r, raw_bytes=_r.stat().st_size))
        ctx = jobs.Context(Home(root / "journal.db", root / "raw"), query_id="1")
        outcome = runner.run_job(jobs.job_by_name("history"), ctx=ctx)
        said = "without trade_id" if case == "row" else "could not be snapshotted"
        assert (outcome.status, outcome.cause, tone_of(outcome.status, outcome.cause)) == (
            "ok", Cause.WARNINGS, "warn"), (case, outcome)
        assert said in outcome.detail, (case, outcome.detail)


def test_import_history_stops_at_the_first_refusal(tmp_path, monkeypatch):

    plan = [("20240802", "20250801"), ("20230804", "20240802"), ("20220805", "20230804")]
    mod, calls = _stub_history(monkeypatch, plan=plan, refuse_after=1)
    result = mod.import_history(db_path=tmp_path / "journal.db", archive_dir=tmp_path,
                                query_id="1", pause=lambda _s: False)

    from optjournal.flex import FlexError

    assert len(calls) == 2, "an older chunk was asked for after a refusal"
    assert result.fetched and result.summary.startswith("1 of 3 years"), result.summary
    assert isinstance(result.stop, FlexError), result.stop
    assert "stopped at 20230804 to 20240802: " in result.summary, result.summary


def test_import_history_behind_another_fetch_says_what_it_had_already_done(
    tmp_path, monkeypatch,
):
    """A lock wait is a stop, like a refusal, whether or not a chunk came first.
    The chunks already fetched are ingested and counted, and what the wait means
    is the job's to read from its cause."""
    from optjournal.locks import LockTimeout

    plan = [("20240802", "20250801"), ("20230804", "20240802"), ("20220805", "20230804")]
    for after in (1, 0):
        mod, calls = _stub_history(monkeypatch, plan=plan, busy_after=after)
        result = mod.import_history(db_path=tmp_path / f"journal-{after}.db",
                                    archive_dir=tmp_path, query_id="1",
                                    pause=lambda _s: False)
        assert len(calls) == after + 1
        assert result.fetched is bool(after)
        assert result.summary.startswith(f"{after} of 3 years"), result.summary
        assert isinstance(result.stop, LockTimeout), result.stop


def test_the_apps_fetches_give_up_on_the_lock_before_a_fetch_would_end():
    """The scheduler's jobs and the page's Sync read a lock timeout as busy, try
    later, and the scheduler runs its jobs on one thread, which a long wait would
    hold behind a statement generating elsewhere. So the app's default wait is
    shorter than a fetch; only the command line, which has nothing else to do,
    waits out a whole one."""
    assert flex.FETCH_LOCK_WAIT_S < flex.FETCH_WORST_CASE_S < flex.FETCH_LOCK_TIMEOUT_S


def test_import_history_with_nothing_owed_spends_nothing(tmp_path, monkeypatch):

    mod, calls = _stub_history(monkeypatch, plan=[])
    result = mod.import_history(db_path=tmp_path / "journal.db", archive_dir=tmp_path,
                                query_id="1", pause=lambda _s: False)
    assert calls == []
    assert not result.fetched and "already complete" in result.summary


def test_the_history_block_lists_the_requests_the_import_makes(tmp_path, monkeypatch, clock):
    """The page says what an import costs before anyone presses it, so the chunks
    it lists are the ones the import then asks IBKR for, in that order."""
    from conftest import add_statement, connect_migrated

    from optjournal import sync as mod
    from optjournal.archive import newest_statement
    from optjournal.db import read

    clock["t"] = _noon(date(2026, 11, 25))
    db = tmp_path / "journal.db"
    with connect_migrated(db) as conn:
        add_statement(conn, from_date="2025-06-02", to_date="2026-11-20")
    with read(db) as conn:
        plan = mod.history_plan_data(conn, when="", declined=None)
        listed = [chunk["from"] for chunk in plan["chunks"]]
    asked: list[str] = []

    statement = newest_statement(RAW_DIR)

    def fetch(*_a, from_date, **_k):
        asked.append(date.fromisoformat(from_date).isoformat())
        return flex.FetchResult(raw_path=statement, raw_bytes=statement.stat().st_size)

    monkeypatch.setattr(mod, "fetch", fetch)
    mod.import_history(db_path=db, archive_dir=tmp_path, query_id="1",
                       pause=lambda _s: False)
    assert listed, "premise: a journal reaching back to 2025 is owed the years before"
    assert asked == listed


def test_a_history_import_waits_for_a_statement_and_spends_nothing(tmp_path, monkeypatch, clock):
    """With no Activity Statement in the journal, the import has no oldest
    statement to reach back from, the one rule the scheduler's import waits on
    too: the page offers no import and says why, and a run asks IBKR nothing and
    is no attempt, so the import after the first sync is still owed."""
    from conftest import connect_migrated

    from optjournal import ledger
    from optjournal import sync as mod
    from optjournal.jobs import Context, Role, job_for

    home = Home(tmp_path / "journal.db", tmp_path / "raw")
    clock["t"] = _noon(date(2026, 3, 2))
    asked: list[str] = []

    def fetch(*_a, from_date, **_k):
        asked.append(from_date)
        raise flex.FlexError("1003: Statement is not available.")

    monkeypatch.setattr(mod, "fetch", fetch)
    history = job_for(Role.HISTORY)
    with connect_migrated(home.journal) as conn:
        plan = mod.history_plan_data(conn, when="", declined=None)
    runner.run_job(history, ctx=Context(home, query_id="7000001"))
    with connect_migrated(home.journal) as conn:
        row = tuple(conn.execute("SELECT status, cause, detail FROM job_runs").fetchone())
        owed = runner.once_owed(ledger.fold(conn).get(history.name, ledger.NEVER_RAN))
    waits = ("The history import comes after the first sync. It reaches back from the "
             "journal's oldest statement, and the journal holds none yet.")
    assert (asked, row, owed) == ([], ("nothing", "declined", waits), True)
    assert (plan["chunks"], plan.get("waits")) == ([], waits)
