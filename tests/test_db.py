"""Tests for persistence, ingest idempotency and the grouping views.

Ingest runs against the demo's tracked statement (`conftest.DEMO_STATEMENT`).
Tests that need a second statement create a content-distinct copy with the same
fills, reproducing the overlap that rolling Flex windows produce without
depending on private data.
View maths is tested with hand-built rows so expectations are computable by hand.
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import itertools
import sqlite3
import threading
import time
from datetime import timedelta
from pathlib import Path

import pytest
from conftest import (
    DEMO_STATEMENT,
    add_statement,
    as_released,
    journal_path,
    two_accounts,
)

from optjournal import db as db_module
from optjournal import ibkr
from optjournal.config import Refused
from optjournal.db import SCHEMA_VERSION, connect, migrate, read, write
from optjournal.ingest import ingest_file
from optjournal.stored import fills, option_book

# `conn` comes from conftest. The explicit connect()/migrate() pairs further
# down are NOT replaced with the shared helper on purpose, because this module
# tests migration, so a test asserting that migrate() is idempotent, or that a
# schema bump heals an existing journal, has to call it itself. Hiding those
# calls behind a fixture would leave the subject under test invisible.


def test_a_new_journal_opened_by_several_threads_at_once_opens_for_each(tmp_path):
    """Every opener of a new journal waits its turn: the scheduler's loop and its
    heartbeat open one together. Turning a new journal to WAL reads its header
    and then writes it, and SQLite refuses that write at once, without the busy
    timeout's wait, while another connection holds the lock. Held here as the
    first opener holds it while it turns the journal to WAL, so every opener
    meets it."""
    path = tmp_path / "j.db"
    first = sqlite3.connect(path)
    first.execute("BEGIN IMMEDIATE")
    failed: list[str] = []

    def open_it() -> None:
        try:
            with db_module.open_journal(path):
                pass
        except sqlite3.Error as exc:
            failed.append(str(exc))

    openers = [threading.Thread(target=open_it) for _ in range(4)]
    for opener in openers:
        opener.start()
    time.sleep(0.2)
    first.rollback()
    for opener in openers:
        opener.join()
    first.close()
    assert failed == []


def test_an_open_meeting_a_new_journal_being_made_reads_it_as_new_or_waits_never_broken(
        tmp_path, monkeypatch):
    """Two opens of one new journal at once are ordinary: the scheduler's loop
    and its heartbeat open it together, and a command or the launcher may open
    it beside the server. Each may look at it at any moment of the other making
    it, and reads it as new, as made, or as being made, when it waits for the
    migrate lock: never as broken, which would cost the heartbeat its first
    beat or the loop its schedule.

    Held at every point: the first open stops before each statement it runs
    outside a transaction, in turn (inside one, another connection sees what it
    saw at the transaction's start), while a second runs to its end, or to the
    lock's wait when the first holds the lock. Two threads, each with its own
    connection, are two processes to SQLite."""
    real_connect, real_locked = db_module.connect, db_module.locked
    here = threading.local()

    def connect(path):
        conn = real_connect(path)
        if getattr(here, "pause", None) is not None:
            conn.set_trace_callback(lambda _sql: conn.in_transaction or here.pause())
        return conn

    @contextlib.contextmanager
    def locked(path, **kwargs):
        getattr(here, "waiting", lambda: None)()
        with real_locked(path, **kwargs):
            here.holds = True
            try:
                yield
            finally:
                here.holds = False

    monkeypatch.setattr(db_module, "connect", connect)
    monkeypatch.setattr(db_module, "locked", locked)

    def open_it(path, opened: dict) -> None:
        """The version the open leaves the journal at, or what it raised."""
        try:
            with db_module.open_journal(path) as conn:
                opened["at"] = conn.execute("SELECT MAX(version) FROM schema_version"
                                            ).fetchone()[0]
        except Exception as exc:
            opened["at"] = repr(exc)

    seen: dict[int, tuple[dict, dict]] = {}
    met: set[bool] = set()
    seconds: list[threading.Thread] = []
    for stop_at in itertools.count():
        path = tmp_path / str(stop_at) / "j.db"
        first: dict = {}
        second: dict = {}
        statements = 0
        reached = threading.Event()

        def run_second(path=path, second=second, reached=reached) -> None:
            here.waiting = reached.set
            open_it(path, second)
            reached.set()

        def pause(stop_at=stop_at, reached=reached, run_second=run_second) -> None:
            nonlocal statements
            if statements == stop_at:
                holds = getattr(here, "holds", False)
                met.add(holds)
                thread = threading.Thread(target=run_second)
                thread.start()
                seconds.append(thread)
                if holds:
                    reached.wait()          # the second waits for this one's lock
                else:
                    thread.join()
            statements += 1

        here.pause = pause
        open_it(path, first)
        here.pause = None
        if statements <= stop_at:
            break
        seen[stop_at] = (first, second)
    for thread in seconds:
        thread.join()
    broken = {at: (first["at"], second["at"]) for at, (first, second) in seen.items()
              if (first["at"], second["at"]) != (SCHEMA_VERSION, SCHEMA_VERSION)}
    assert (broken, met) == ({}, {False, True})


def test_a_read_sees_one_commit_and_cannot_write(conn):
    """`db.read` is one read transaction: a write committed while it is open is
    not seen, so a payload built from many reads agrees with itself. And a read
    is no place to write, so a write inside one is refused rather than rolled
    back unseen."""
    db = journal_path(conn)
    add_statement(conn, source_file="first.xml")
    conn.commit()
    with read(db) as unit:
        before = unit.execute("SELECT COUNT(*) FROM statements").fetchone()[0]
        with write(db) as other:
            add_statement(other, source_file="second.xml")
        assert unit.execute("SELECT COUNT(*) FROM statements").fetchone()[0] == before
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            add_statement(unit, source_file="third.xml")
    assert conn.execute("SELECT COUNT(*) FROM statements").fetchone()[0] == before + 1


def test_two_units_that_read_then_write_run_one_after_the_other(tmp_path):
    """Two writers that each read a value and write it back changed, as a save and
    a job may: the second unit reads only once the first has committed, so both
    writes land. Each waits after its read for the other to read as well, which
    two units side by side would do, and goes on alone once `both_read` times out."""
    db = tmp_path / "j.db"
    with write(db) as unit:
        unit.execute("CREATE TABLE counter (n INTEGER)")
        unit.execute("INSERT INTO counter VALUES (0)")
    both_read = threading.Barrier(2, timeout=0.5)
    failed: list[str] = []

    def bump() -> None:
        try:
            with write(db) as unit:
                (n,) = unit.execute("SELECT n FROM counter").fetchone()
                with contextlib.suppress(threading.BrokenBarrierError):
                    both_read.wait()
                unit.execute("UPDATE counter SET n = ?", (n + 1,))
        except sqlite3.Error as exc:
            failed.append(str(exc))

    writers = [threading.Thread(target=bump) for _ in range(2)]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join()
    with read(db) as unit:
        assert (failed, unit.execute("SELECT n FROM counter").fetchone()[0]) == ([], 2)


def test_only_the_unit_of_work_and_the_ledger_end_a_transaction():
    """A write is a `db.write` unit, committed once by whoever opened it, and the
    ledger records on its own short connection (`ledger.recording`). A writer
    that committed or rolled back would end its caller's unit part way, and a
    failure after that would leave half of what was meant to land together."""
    package = Path(__file__).resolve().parent.parent / "src" / "optjournal"
    ending = sorted(
        f"{path.stem}:{node.lineno}" for path in package.glob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute) and node.attr in ("commit", "rollback")
        and path.stem not in ("db", "ledger"))
    assert not ending, f"a transaction ended outside db and ledger: {ending}"


def test_no_request_is_made_inside_a_unit_of_work(tmp_path):
    """A unit holds the journal's write lock, so a request made inside one holds
    every other writer out for as long as the request takes, and a write-up or a
    watchlist save waits out the busy timeout and fails. Refused in every unit,
    as a bug rather than a feed's failure a caller would read as offline, and
    asked as usual once the unit has closed."""
    from optjournal import net

    nothing_listens = "http://127.0.0.1:9/"
    with write(tmp_path / "j.db"), pytest.raises(RuntimeError,
                                                 match="the journal's write lock") as caught:
        net.get(nothing_listens, what="feed")
    assert not isinstance(caught.value, net.FetchError)
    with pytest.raises(net.FetchError, match="^feed: URLError"):
        net.get(nothing_listens, what="feed")


def test_ingest_stores_every_category_and_says_so(conn):
    """Storage is unfiltered; category scoping happens at query time. The
    statement's provenance row records the scope it was stored with, ALL."""
    ingest_file(conn, DEMO_STATEMENT)
    for table in ("trades", "position_snapshots", "securities"):
        cats = {row["asset_category"] for row in conn.execute(
            f"SELECT DISTINCT asset_category FROM {table}")}
        assert len(cats) > 1, f"{table}: the fixture holds stock besides options"
    assert {row["asset_filter"] for row in conn.execute(
        "SELECT asset_filter FROM statements")} == {"ALL"}


def test_reingesting_same_file_is_a_noop(conn):
    first = ingest_file(conn, DEMO_STATEMENT)
    again = ingest_file(conn, DEMO_STATEMENT)
    assert again.already_ingested
    assert again.trades_inserted == 0
    total = conn.execute("SELECT COUNT(*) AS n FROM trades").fetchone()["n"]
    assert total == first.trades_inserted


def _overlapping_statement(tmp_path: Path) -> Path:
    """A second statement file carrying the same fills under a new digest."""
    source = DEMO_STATEMENT
    text = source.read_text(encoding="utf-8")
    old = 'whenGenerated="20260227;060000"'
    assert old in text, "fixture generation stamp changed; update this seam"
    path = tmp_path / "activity-overlap.xml"
    path.write_text(text.replace(old, 'whenGenerated="20260228;060000"', 1), encoding="utf-8")
    return path


def test_overlapping_statements_do_not_duplicate(conn, tmp_path):
    ingest_file(conn, DEMO_STATEMENT)
    before = conn.execute("SELECT COUNT(*) AS n FROM trades").fetchone()["n"]
    second = ingest_file(conn, _overlapping_statement(tmp_path))
    after = conn.execute("SELECT COUNT(*) AS n FROM trades").fetchone()["n"]
    assert second.trades_skipped_existing > 0, "overlap should be detected"
    assert after == before


def test_base_currency_conversion_is_applied(conn):
    ingest_file(conn, DEMO_STATEMENT)
    for r in conn.execute(
        "SELECT proceeds, proceeds_base, fx_rate_to_base FROM trades"
        " WHERE proceeds IS NOT NULL"
    ):
        assert r["proceeds_base"] == pytest.approx(
            r["proceeds"] * r["fx_rate_to_base"]
        )


# --- view maths, on synthetic rows ------------------------------------------

def _insert_trade(conn, **kw):
    defaults = dict(
        trade_id="T1", ib_exec_id="E1", transaction_id="X1", ib_order_id="O1",
        account_id="U1", trade_date="2026-07-24", date_time="2026-07-24 10:00:00",
        asset_category="OPT", symbol="TSLA 260904P00270000", conid="C1",
        underlying_symbol="TSLA", underlying_conid="U", put_call="P", strike=270.0,
        expiry="20260904", multiplier=100.0, buy_sell="SELL", open_close="O",
        notes="P", level_of_detail="EXECUTION", quantity=-1, trade_price=5.0,
        currency="USD", fx_rate_to_base=0.9, proceeds=500.0, proceeds_base=450.0,
        ib_commission=-0.5, ib_commission_base=-0.45, taxes=0.0,
        fifo_pnl_realized=0.0, fifo_pnl_realized_base=0.0, mtm_pnl=0.0,
        raw="{}", source_file="s.xml", first_seen_at="2026-08-03T00:00:00+00:00",
    )
    defaults.update(kw)
    cols = ",".join(defaults)
    marks = ",".join("?" * len(defaults))
    conn.execute(f"INSERT INTO trades ({cols}) VALUES ({marks})", tuple(defaults.values()))


def _statement_row(conn):
    add_statement(
        conn, source_file="s.xml", from_date="2026-07-01", to_date="2026-07-31"
    )


def test_legs_collapse_partial_fills_with_weighted_price(conn):
    _statement_row(conn)
    _insert_trade(conn, trade_id="T1", ib_exec_id="E1", quantity=-2, trade_price=6.0)
    _insert_trade(conn, trade_id="T2", ib_exec_id="E2", quantity=-1, trade_price=3.0)
    leg = conn.execute("SELECT * FROM trade_legs").fetchone()
    assert leg["fills"] == 2
    assert leg["quantity"] == -3
    # weighted by absolute quantity: (2*6 + 1*3) / 3 == 5.0
    assert leg["avg_price"] == pytest.approx(5.0)


def test_multi_leg_order_is_one_order_two_legs(conn):
    _statement_row(conn)
    _insert_trade(conn, trade_id="T1", ib_exec_id="E1", conid="C1", strike=270.0)
    _insert_trade(conn, trade_id="T2", ib_exec_id="E2", conid="C2", strike=280.0)
    assert conn.execute("SELECT COUNT(*) AS n FROM trade_legs").fetchone()["n"] == 2
    order = conn.execute("SELECT * FROM trade_orders").fetchone()
    assert order["leg_count"] == 2
    assert order["fills"] == 2


def test_current_positions_uses_latest_report_date(conn):
    _statement_row(conn)
    for report_date, mark in (("20260630", 1.0), ("20260731", 2.0)):
        conn.execute(
            "INSERT INTO position_snapshots (report_date, conid, account_id, symbol,"
            " asset_category, position, mark_price, currency, fx_rate_to_base, raw,"
            " source_file, ingested_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (report_date, "C1", "U1", "TSLA P", "OPT", -3, mark, "USD", 0.9,
             "{}", "s.xml", "now"),
        )
    rows = option_book(conn)
    assert len(rows) == 1
    assert rows[0].report_date == "20260731"
    assert rows[0].mark_price == pytest.approx(2.0)


def test_a_restated_row_takes_every_figure_from_the_statement_that_restates_it(
    conn, tmp_path,
):
    """A later statement restating a position or a contract rewrites the row
    whole, its key and first sighting aside, so the row's figures agree with each
    other: a base value converted at the new rate beside the old rate does not."""
    import re

    text = DEMO_STATEMENT.read_text(encoding="utf-8")
    position = re.search(r'<OpenPosition [^>]*conid="985393011"[^>]*>', text).group(0)
    contract = re.search(r'<SecurityInfo [^>]*conid="904476811"[^>]*>', text).group(0)
    later = tmp_path / "activity-later.xml"
    later.write_text(
        text.replace(position, position.replace('fxRateToBase="0.879"', 'fxRateToBase="0.9"')
                     .replace('costBasisMoney="-2521.75"', 'costBasisMoney="-2500"'))
        .replace(contract, contract.replace('listingExchange="CBOE"',
                                            'listingExchange="AMEX"'))
        .replace('whenGenerated="20260227;060000"', 'whenGenerated="20260228;060000"'),
        encoding="utf-8")
    ingest_file(conn, DEMO_STATEMENT)
    ingest_file(conn, later)

    row = conn.execute("SELECT * FROM position_snapshots WHERE conid = '985393011'").fetchone()
    assert (row["fx_rate_to_base"], row["cost_basis_money"]) == (0.9, -2500.0)
    assert row["position_value_base"] == pytest.approx(row["position_value"] * 0.9)
    assert conn.execute("SELECT listing_exchange FROM securities WHERE conid = '904476811'"
                        ).fetchone()[0] == "AMEX"


# --- digest dedupe across filenames -----------------------------------------
#
# `archive.store` dedupes at write time, so `fetch` cannot produce two names
# for identical bytes. A direct `ingest`, a copied file or a restored backup
# can, and each would otherwise add a provenance row claiming to be a distinct
# statement. Row data is protected by the primary keys; `statements` is not,
# and it is the audit trail.


def test_identical_bytes_under_a_new_name_are_skipped(conn, tmp_path):
    original = DEMO_STATEMENT
    first = ingest_file(conn, original)
    assert not first.already_ingested

    copy = tmp_path / "activity-COPY.xml"
    copy.write_bytes(original.read_bytes())
    second = ingest_file(conn, copy)

    assert second.already_ingested
    assert second.duplicate_of == original.name
    rows = conn.execute("SELECT COUNT(*) AS n FROM statements").fetchone()["n"]
    assert rows == 1, "a byte-identical copy must not add a provenance row"


def test_a_twin_is_a_skip_naming_its_original_and_no_warning(conn, tmp_path):
    """A copy under another name holds nothing new: it is skipped for the file it
    copies (`duplicate_of`), which each report words, and warns of nothing, so a
    run that met one reads as clean."""
    original = DEMO_STATEMENT
    ingest_file(conn, original)
    copy = tmp_path / "activity-COPY.xml"
    copy.write_bytes(original.read_bytes())
    result = ingest_file(conn, copy)

    assert (result.duplicate_of, result.warnings) == (original.name, [])


def test_reingest_overrides_digest_dedupe(conn, tmp_path):
    """`--reingest` is an explicit override and must bypass the digest check."""
    original = DEMO_STATEMENT
    ingest_file(conn, original)
    copy = tmp_path / "activity-COPY.xml"
    copy.write_bytes(original.read_bytes())

    result = ingest_file(conn, copy, reingest=True)
    assert not result.already_ingested
    assert result.duplicate_of is None


def test_a_twin_of_two_copies_that_both_hold_rows_names_the_one_read_first(
        conn, tmp_path, clock):
    """Two copies can both hold rows, the second read with `--reingest`. A third
    copy is then skipped for the file the journal read first, whatever the names'
    order: the original `optjournal ingest` and `optjournal statements` both name."""
    first, second, third = (tmp_path / f"activity-{name}.xml" for name in ("z", "a", "m"))
    for copy in (first, second, third):
        copy.write_bytes(DEMO_STATEMENT.read_bytes())
    ingest_file(conn, first)
    clock["t"] += timedelta(minutes=1)
    ingest_file(conn, second, reingest=True)
    assert ingest_file(conn, third).duplicate_of == first.name


def test_distinct_statements_are_not_treated_as_duplicates(conn, tmp_path):
    """Guard against the dedupe being too eager and swallowing real data.

    The second is the same period generated an hour later, which is what a
    second fetch is: different bytes, so a different statement.
    """
    original = DEMO_STATEMENT
    later = tmp_path / "activity-demo-20260227T070000Z.xml"
    later.write_bytes(original.read_bytes().replace(
        b'whenGenerated="20260227;060000"', b'whenGenerated="20260227;070000"'))
    assert later.read_bytes() != original.read_bytes()
    for path in (original, later):
        result = ingest_file(conn, path)
        assert result.duplicate_of is None
    rows = conn.execute("SELECT COUNT(*) AS n FROM statements").fetchone()["n"]
    assert rows == 2


def test_fractional_stock_quantities_survive_ingest(conn, tmp_path):
    """413.22 shares must not become 413.

    Option quantities are always integral, stock lots are not: a dividend
    reinvestment buys 1.79 shares and the real SIVE sale was 413.22. SQLite's
    INTEGER affinity keeps the fraction losslessly, and truncating it changes the
    position size.
    """
    import re

    # One rule for every row the reader takes a count from.
    from optjournal.statement import exact_quantity

    assert exact_quantity(3.0) == 3 and isinstance(exact_quantity(3.0), int)
    assert exact_quantity(-2.0) == -2 and isinstance(exact_quantity(-2.0), int)
    assert exact_quantity(413.22) == 413.22
    assert exact_quantity(1.79) == 1.79
    assert exact_quantity(None) is None

    # The demo's NVDA round trip, bought and sold as 413.22 shares.
    fractional = tmp_path / "activity-fractional.xml"
    fractional.write_text(re.sub(r'(<Trade [^>]*conid="915991044"[^>]* quantity="-?)20"',
                                 r'\g<1>413.22"', DEMO_STATEMENT.read_text(encoding="utf-8")),
                          encoding="utf-8")
    ingest_file(conn, fractional)
    assert [r[0] for r in conn.execute(
        "SELECT quantity FROM trades WHERE conid = '915991044' ORDER BY quantity")
    ] == [-413.22, 413.22], "INTEGER affinity must keep the fraction"

    # And the episode over the pair is flat, closed rather than stuck open on dust.
    from optjournal.history import build_history

    [episode] = [e for e in build_history(conn, asset_category="STK").episodes
                 if e.conid == "915991044"]
    assert episode.is_closed


@pytest.mark.parametrize(("billed", "handled"), [
    ("GBP", "left unconverted: the statement carries no rate for it"),
    ("EUR", "treated as already-base EUR"),
])
def test_the_commission_warning_says_what_the_conversion_did(tmp_path, conn, billed,
                                                              handled):
    """The warning names the case the base conversion took: a currency the
    statement gives no rate for is stored unconverted, and the base currency
    needs none."""
    from optjournal.demo import write_demo_statement

    src = write_demo_statement(tmp_path / "demo", tmp_path / "demo.db")
    doctored = tmp_path / "doctored.xml"
    raw = src.read_text(encoding="utf-8")
    doctored.write_text(raw.replace('ibCommissionCurrency="USD"',
                                    f'ibCommissionCurrency="{billed}"', 1), encoding="utf-8")
    warned = [w for w in ingest_file(conn, doctored).warnings if "commission billed in" in w]
    assert len(warned) == 1 and warned[0].endswith(
        f"commission billed in {billed} but the instrument trades in USD; {handled}"), warned
    conn.close()


def test_the_commission_warning_does_not_repeat_on_every_re_ingest(tmp_path, conn):
    """A warning reports a decision TAKEN, so a duplicate row must not warn.

    A warning appended before the INSERT fires whether or not the `ON CONFLICT DO
    UPDATE` behind its rank check changed anything, so a run reporting "0 new
    trade(s)" would describe a conversion choice made once as though it had just
    been made again.

    That matters beyond tidiness. IBKR's Flex window rolls about 365 days, so
    the row stays in every statement for a year, and the warning would fire
    daily. A warning that cries every day over correctly-handled data is one
    nobody reads on the day it means something.

    `test_demo`'s `test_ingests_cleanly` asserts the same property
    (`again.warnings == []`), but every demo trade is a USD instrument billed in
    USD, so it has no divergent row to notice. Hence a statement doctored to
    carry one.
    """
    from optjournal.demo import write_demo_statement

    src = write_demo_statement(tmp_path / "demo", tmp_path / "demo.db")
    doctored = tmp_path / "doctored.xml"
    raw = src.read_text(encoding="utf-8")
    assert 'ibCommissionCurrency="USD"' in raw
    doctored.write_text(raw.replace('ibCommissionCurrency="USD"',
                                    'ibCommissionCurrency="GBP"', 1), encoding="utf-8")

    first = ingest_file(conn, doctored)
    warned = [w for w in first.warnings if "commission billed in GBP" in w]
    assert len(warned) == 1, f"expected exactly one warning, got {first.warnings}"
    assert first.trades_inserted, "nothing was inserted, so nothing was decided"

    # Same statement again. Every row is a no-op, so the run has decided
    # nothing and has nothing to report.
    again = ingest_file(conn, doctored, reingest=True)
    assert again.trades_inserted == 0, "re-ingest stopped being idempotent"
    assert again.trades_skipped_existing > 0
    assert not [w for w in again.warnings if "commission billed in" in w], (
        "the commission warning repeated on a row that was skipped as existing"
        f"; got {again.warnings}"
    )

    # The fill reads its commission in the currency it was billed in, not its own.
    assert [(fill.currency, fill.commission.currency) for fill in fills(conn)
            if fill.commission and fill.commission.currency != fill.currency] == [("USD", "GBP")]
    conn.close()


@pytest.mark.parametrize(("billed", "base_of"), [
    ("USD", lambda commission, rate: commission * rate),
    ("", lambda commission, rate: commission * rate),
    ("EUR", lambda commission, rate: commission),
    ("GBP", lambda commission, rate: None),
], ids=["the instrument's", "unstated", "the base", "a third"])
def test_a_commissions_base_figure_uses_a_rate_that_applies_to_it(tmp_path, billed, base_of, conn):
    """`fxRateToBase` is the instrument's rate, so it converts the commission only
    while the two currencies agree: a commission billed in the base needs none
    (multiplied by an EUR.SEK row's SEK rate, it would read 11x too small), and
    one in a currency the statement gives no rate for is stored unconverted."""
    import re

    raw = DEMO_STATEMENT.read_text(encoding="utf-8")
    one = re.search(r'<Trade [^>]*ibCommissionCurrency="USD"[^>]*>', raw)[0]
    trade_id = re.search(r'tradeID="(\d+)"', one)[1]
    doctored = tmp_path / "doctored.xml"
    doctored.write_text(raw.replace(one, one.replace(
        'ibCommissionCurrency="USD"', f'ibCommissionCurrency="{billed}"')), encoding="utf-8")
    ingest_file(conn, doctored)

    row = conn.execute("SELECT ib_commission, fx_rate_to_base, ib_commission_base FROM trades"
                       " WHERE trade_id = ?", (trade_id,)).fetchone()
    want = base_of(row["ib_commission"], row["fx_rate_to_base"])
    assert row["ib_commission_base"] == (None if want is None else pytest.approx(want))


# --- broker identity ---------------------------------------------------------
#
# IBKR's identifiers are unique only within IBKR. Keyed on `trade_id` alone, or
# with a UNIQUE index on `ib_exec_id` alone, a second broker numbering a fill `1`
# would either raise or, worse, be taken by the ingest for the fill it already
# holds and skipped as one.


def test_the_same_broker_still_cannot_insert_a_trade_twice(conn):
    """The dedupe that makes ingest idempotent must keep working WITHIN a broker.

    This is the half that would break silently if the conflict target were simply
    widened without thought: overlapping statements re-present the same fills, and
    one row per fill is what the ingest skips or restates (`ingest._restate`, which
    keeps its `first_seen_at`).
    """
    _statement_row(conn)
    _insert_trade(conn, trade_id="1", ib_exec_id="E1", broker="ibkr")
    with pytest.raises(sqlite3.IntegrityError):
        _insert_trade(conn, trade_id="1", ib_exec_id="E9", broker="ibkr")


def test_execution_ids_are_also_scoped_to_their_broker(conn):
    """`trades_exec` is UNIQUE on `(broker, ib_exec_id)`, not on `ib_exec_id`
    alone. It is the identity easy to miss, because it is an index rather than a
    key.
    """
    _statement_row(conn)
    _insert_trade(conn, trade_id="A", ib_exec_id="E1", broker="ibkr")
    _insert_trade(conn, trade_id="B", ib_exec_id="E1", broker="schwab")
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 2
    # Still unique within one broker.
    with pytest.raises(sqlite3.IntegrityError):
        _insert_trade(conn, trade_id="C", ib_exec_id="E1", broker="ibkr")


# ---------------------------------------------------------------------------
# The job ledger (v8).
# ---------------------------------------------------------------------------


def test_a_job_cannot_fire_twice_for_the_same_instant(conn):
    """Idempotency is a CONSTRAINT here, not a convention in the reconciler.

    The reconciler decides due-ness by asking whether a row exists for a
    scheduled instant. If two ticks could both claim the same slot, `sync` would
    spend two IBKR requests against a lockout budget, so the database refuses
    rather than the code remembering to check.

    This is also the DST fall-back guard, for free: the repeated 01:30 is the same
    instant, so the second one cannot be claimed.
    """
    row = ("sync", 1786310000, "2026-08-09T12:00:00Z", "running")
    conn.execute(
        "INSERT INTO job_runs (job, fired_for, started_at, status) VALUES (?,?,?,?)",
        row)
    conn.commit()
    with pytest.raises(sqlite3.IntegrityError, match="job_runs.job"):
        conn.execute(
            "INSERT INTO job_runs (job, fired_for, started_at, status)"
            " VALUES (?,?,?,?)", row)
    conn.rollback()

    # Per job, not global: two jobs share a scheduled minute all the time.
    conn.execute(
        "INSERT INTO job_runs (job, fired_for, started_at, status)"
        " VALUES ('bars_daily', 1786310000, '2026-08-09T12:00:00Z', 'running')")
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM job_runs").fetchone()[0] == 2


def test_a_journal_with_a_job_state_table_keeps_its_heartbeat_and_loses_the_table(
    tmp_path,
):
    """Every value `job_state` held but one derives from `job_runs`, so opening an
    older journal drops it and keeps that one: the tick loop's heartbeat, the
    freshest across its rows. Run twice to show it settles, and with no table at
    all to show it is a no-op."""
    conn = connect(tmp_path / "j.db")
    migrate(conn)
    conn.execute("CREATE TABLE job_state (job TEXT PRIMARY KEY, last_fired_for INTEGER,"
                 " last_status TEXT, consecutive_failures INTEGER NOT NULL DEFAULT 0,"
                 " heartbeat_at INTEGER)")
    conn.executemany("INSERT INTO job_state (job, last_status, heartbeat_at)"
                     " VALUES (?, 'ok', ?)", [("sync", 1786310100), ("market", 1786310160),
                                              ("history", None)])
    conn.commit()

    migrate(as_released(conn))
    migrate(as_released(conn))

    assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'job_state'"
                        ).fetchone() is None
    assert tuple(conn.execute("SELECT id, at FROM job_heartbeat").fetchone()) == (1, 1786310160)
    conn.close()


# --- a statement that fails part-way leaves nothing behind ---------------------


def _fills_break_ingest(tmp_path: Path) -> Path:
    """The fixture with its last fill restating its first fill's execution id.

    `trades_exec` refuses a second fill of one execution, so the ingest raises
    part-way through the file, after the provenance row and every fill before
    the last have been written.
    """
    import re

    text = DEMO_STATEMENT.read_text(encoding="utf-8")
    ids = re.findall(r'ibExecID="([^"]+)"', text)
    assert len(ids) == len(set(ids)) > 2, "fixture fills changed; update this seam"
    head, last, tail = text.rpartition(f'ibExecID="{ids[-1]}"')
    path = tmp_path / "activity-broken.xml"
    path.write_text(f'{head}ibExecID="{ids[0]}"{tail}', encoding="utf-8")
    return path


def test_a_statement_that_fails_part_way_leaves_nothing_behind(conn, tmp_path):
    """A statement is folded in as one unit of work, and a unit that fails part way
    commits none of it.

    A half-written statement that survived the job runner's commit would be
    skipped by every later run as "byte-identical, nothing to do", and its
    position snapshots would never land.
    """
    db = journal_path(conn)
    broken = _fills_break_ingest(tmp_path)
    with pytest.raises(sqlite3.IntegrityError), write(db) as unit:
        ingest_file(unit, broken)

    for table in ("statements", "trades", "cash_transactions",
                  "position_snapshots", "equity_summaries"):
        n = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
        assert n == 0, f"{table} kept {n} row(s) from the failed statement"

    # The same bytes are not "already ingested": the retry tries again.
    with pytest.raises(sqlite3.IntegrityError), write(db) as unit:
        ingest_file(unit, broken)

    # And once the file reads cleanly, it is ingested in full.
    broken.write_bytes(DEMO_STATEMENT.read_bytes())
    with write(db) as unit:
        result = ingest_file(unit, broken)
    assert not result.already_ingested
    assert result.trades_inserted > 0
    assert result.positions_written > 0
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM position_snapshots").fetchone()["n"] == \
        result.positions_written


# --- opening a journal ---------------------------------------------------------


def test_a_journal_a_newer_optjournal_migrated_is_left_as_it_is(tmp_path):
    """An old server still running after an update would see a newer schema's
    keys as wrong and rebuild the tables back to its own while the new code
    rebuilds them forward, back and forth on every request, dropping the views
    under readers. So a schema newer than the code is refused, untouched."""
    db = tmp_path / "j.db"
    conn = connect(db)
    migrate(conn)
    conn.execute("INSERT INTO schema_version (version, applied_at)"
                 " VALUES (?, datetime('now'))", (SCHEMA_VERSION + 1,))
    conn.execute("DROP VIEW trade_legs")       # a newer code's own definitions
    conn.commit()
    before = conn.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()

    with pytest.raises(Refused, match="newer than this optjournal") as refused:
        migrate(conn)
    assert refused.value.kind == "newer"

    after = conn.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()
    assert [tuple(r) for r in after] == [tuple(r) for r in before], "the schema was rebuilt"


def test_a_stamp_that_cannot_be_read_is_raised_not_read_as_a_new_journal(tmp_path):
    """Only a journal without `schema_version` is new. Any other failure to read
    the stamp is raised before anything is written, since a journal whose stamp
    cannot be read may be one a newer optjournal stamped."""
    conn = connect(tmp_path / "j.db")
    conn.execute("CREATE TABLE schema_version (applied_at TEXT NOT NULL)")
    conn.commit()

    with pytest.raises(sqlite3.OperationalError, match="no such column: version"):
        migrate(conn)

    assert [r[0] for r in conn.execute("SELECT name FROM sqlite_master")] == [
        "schema_version"], "the migration wrote into a journal whose stamp it could not read"
    conn.close()


def test_compact_confirm_dates_already_stored_are_rewritten_on_open(tmp_path):
    """A journal can hold confirm rows written as IBKR's compact text.

    Opening the journal rewrites them into the forms an Activity Statement row
    has, and leaves everything else alone: an activity row, and a confirm row
    whose date is already ISO. Run twice to show it settles.
    """
    conn = connect(tmp_path / "j.db")
    migrate(conn)
    add_statement(conn, source_file="confirm-20260924.xml", kind="confirm",
                  from_date="20260924", to_date="20260924", when_generated="20260924;114524")
    _statement_row(conn)
    _insert_trade(conn, trade_id="C1", ib_exec_id="EC1",
                  source_kind=ibkr.CONFIRM.source_kind,
                  source_file="confirm-20260924.xml", trade_date="20260924",
                  date_time="20260924;101659", expiry="20261016")
    _insert_trade(conn, trade_id="A1", ib_exec_id="EA1", expiry="2026-09-04")
    conn.execute(
        "INSERT INTO journal_entries (account_id, anchor_order_id, opened_on,"
        " created_at, updated_at) VALUES ('U1', 'O1', '20260924', 'now', 'now')")
    conn.commit()

    migrate(as_released(conn))
    migrate(as_released(conn))

    confirm = conn.execute(
        "SELECT trade_date, date_time, expiry FROM trades WHERE trade_id = 'C1'"
    ).fetchone()
    assert tuple(confirm) == ("2026-09-24", "2026-09-24 10:16:59", "2026-10-16")
    activity = conn.execute(
        "SELECT trade_date, date_time, expiry FROM trades WHERE trade_id = 'A1'"
    ).fetchone()
    assert tuple(activity) == ("2026-07-24", "2026-07-24 10:00:00", "2026-09-04")
    stmt = conn.execute(
        "SELECT from_date, to_date, when_generated FROM statements"
        " WHERE source_file = 'confirm-20260924.xml'").fetchone()
    assert tuple(stmt) == ("2026-09-24", "2026-09-24", "2026-09-24 11:45:24")
    assert conn.execute(
        "SELECT opened_on FROM journal_entries").fetchone()[0] == "2026-09-24"
    conn.close()


def test_write_ups_and_links_filed_under_order_ids_are_filed_under_their_fills_on_open(
        tmp_path):
    """Before v0.3.0 a write-up was filed under its card's lowest order id with the
    trade date it recorded, and a hand link under two order ids. Opening the
    journal files each under `t:` and the fill that order id named: in the row's
    account, the order's earliest fill on that trade date, else its first there;
    for a link end, the order's first fill. GTC 5040 filled t1 for U1 on Sep 1,
    t3 for U1 in the evening of Sep 8 (trade date Sep 9) and t5 for U2. A row
    whose fill is already written on, or whose order has no fill, keeps its id
    and so its text. Opened again by a build that still stamps 18, it settles."""
    conn = connect(tmp_path / "j.db")
    migrate(conn)
    _statement_row(conn)
    for tid, account, order, day, at in (
            ("t1", "U1", "5040", "2026-09-01", "2026-09-01 10:34:11"),
            ("t3", "U1", "5040", "2026-09-09", "2026-09-08 20:03:00"),
            ("t5", "U2", "5040", "2026-09-01", "2026-09-01 11:00:00"),
            ("t6", "U1", "6000", "2026-09-10", "2026-09-10 10:00:00")):
        _insert_trade(conn, trade_id=tid, ib_exec_id=f"E{tid}", transaction_id=tid,
                      ib_order_id=order, account_id=account, trade_date=day,
                      date_time=at)
    for account, anchor, opened_on, note in (
            ("U1", "5040", "2026-09-09", "B"), ("U2", "5040", "2026-09-05", "U2's"),
            ("U1", "6000", "2026-09-10", "released on a written card"),
            ("U1", "t:t6", "2026-09-10", "written since"),
            ("U1", "9999", "2026-09-10", "no fill")):
        conn.execute(
            "INSERT INTO journal_entries (account_id, anchor_order_id, opened_on,"
            " entry_note, created_at, updated_at) VALUES (?, ?, ?, ?, 'then', 'then')",
            (account, anchor, opened_on, note))
    conn.executemany(
        "INSERT INTO campaign_links (order_id, joins_order_id, created_at)"
        " VALUES (?, ?, 'then')", [("5040", "6000"), ("6000", "9999")])
    conn.commit()

    def stored():
        return (sorted(tuple(r) for r in conn.execute(
                    "SELECT account_id, anchor_order_id, entry_note FROM journal_entries")),
                sorted(tuple(r) for r in conn.execute(
                    "SELECT order_id, joins_order_id FROM campaign_links")))

    migrate(as_released(conn))
    filed = stored()
    assert filed == (
        [("U1", "6000", "released on a written card"), ("U1", "9999", "no fill"),
         ("U1", "t:t3", "B"), ("U1", "t:t6", "written since"), ("U2", "t:t5", "U2's")],
        [("6000", "9999"), ("t:t1", "t:t6")])
    migrate(as_released(conn))
    assert stored() == filed
    conn.close()


# --- a statement file holding two accounts -------------------------------------


def test_every_account_in_a_file_is_read_not_only_the_first(tmp_path):
    """Read from the first FlexStatement only, a second account's positions,
    contracts and NAV would never be seen."""
    from optjournal.statement import read_statement

    single = read_statement(DEMO_STATEMENT)
    both = read_statement(two_accounts(tmp_path))
    assert [block.meta.account_id for block in both.blocks] == ["U0000000", "U9999999"]
    for name in ("fills", "positions", "navs"):
        (once,) = (getattr(block, name) for block in single.blocks)
        for block in both.blocks:
            assert len(getattr(block, name)) == len(once), name
            assert {r.account_id for r in getattr(block, name)} == {block.meta.account_id}, name


def test_the_same_contract_held_in_two_accounts_is_two_snapshot_rows(conn,
                                                                     tmp_path):
    """Keyed without the account, the second account's snapshot would overwrite
    the first's row for every contract both hold."""
    single = ingest_file(conn, DEMO_STATEMENT)
    conn.execute("DELETE FROM position_snapshots")
    conn.execute("DELETE FROM equity_summaries")
    conn.execute("DELETE FROM trades")
    conn.execute("DELETE FROM cash_transactions")
    conn.execute("DELETE FROM statements")
    conn.commit()

    both = ingest_file(conn, two_accounts(tmp_path))

    assert both.trades_inserted == 2 * single.trades_inserted
    per_account = dict(conn.execute(
        "SELECT account_id, COUNT(*) FROM position_snapshots GROUP BY account_id"))
    assert per_account == {"U0000000": single.positions_written,
                           "U9999999": single.positions_written}
    navs = dict(conn.execute(
        "SELECT account_id, COUNT(*) FROM equity_summaries GROUP BY account_id"))
    assert navs == {"U0000000": single.equity_summaries_written,
                    "U9999999": single.equity_summaries_written}
    assert {p.account_id for p in option_book(conn)} == {"U0000000", "U9999999"}


def test_a_two_account_file_has_a_provenance_row_per_block_through_a_reingest(
    conn, tmp_path,
):
    """Each block of a file has its own `statements` row: its account, period and
    opening day beside the file's kind, base currency and digest. Reingesting the
    file once it has changed restates them all, and an account it no longer holds
    keeps no row."""
    def block(account: str, to: str) -> str:
        return (f'<FlexStatement accountId="{account}" fromDate="20250102"'
                f' toDate="{to}" period="" whenGenerated="{to};060000">')

    def stored() -> list[tuple]:
        return [tuple(row) for row in conn.execute(
            "SELECT account_id, kind, base_currency, from_date, to_date, when_generated,"
            " date_opened, sha256 FROM statements ORDER BY account_id")]

    path = two_accounts(tmp_path)
    text = path.read_text(encoding="utf-8")
    assert block("U9999999", "20260227") in text
    path.write_text(text.replace(block("U9999999", "20260227"),
                                 block("U9999999", "20260131")), encoding="utf-8")
    ingest_file(conn, path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert stored() == [
        ("U0000000", "activity", "EUR", "2025-01-02", "2026-02-27", "2026-02-27 06:00:00",
         "2025-01-02", digest),
        ("U9999999", "activity", "EUR", "2025-01-02", "2026-01-31", "2026-01-31 06:00:00",
         "2025-01-02", digest)]

    first_info = '<AccountInformation accountId="U0000000" acctAlias="" currency="EUR"'
    text = path.read_text(encoding="utf-8")
    assert block("U0000000", "20260227") in text and first_info in text
    text = text.replace(first_info, first_info.replace('"EUR"', '"USD"'), 1)
    path.write_text(text.replace(block("U0000000", "20260227"),
                                 block("U0000000", "20260228"))
                        .replace('accountId="U0000000"', 'accountId="U1111111"'),
                    encoding="utf-8")
    ingest_file(conn, path, reingest=True)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert stored() == [
        ("U1111111", "activity", "USD", "2025-01-02", "2026-02-28", "2026-02-28 06:00:00",
         "2025-01-02", digest),
        ("U9999999", "activity", "USD", "2025-01-02", "2026-01-31", "2026-01-31 06:00:00",
         "2025-01-02", digest)]


def test_coverage_is_every_activity_block_and_the_opening_the_newest_states(conn):
    """What the Activity Statements cover, from the first day of any block to the
    last, and the opening the newest statement by period states, not the newest
    download, of two ending on one day the later name, the earliest of its
    blocks. A confirmation covers nothing, and a newest statement stating no
    opening states none."""
    from datetime import date

    from optjournal.stored import Coverage, coverage

    assert coverage(conn) == Coverage(None, None, None)
    add_statement(conn, source_file="activity-20260929T110034Z.xml", from_date="2026-08-01",
                  to_date="2026-09-28", date_opened="2022-05-19")
    add_statement(conn, source_file="activity-20260929T120000Z.xml", from_date="2022-05-19",
                  to_date="2023-05-18", date_opened="2020-01-01")
    add_statement(conn, source_file="confirm-20261001.xml", kind="confirm",
                  from_date="2026-10-01", to_date="2026-10-01")
    assert coverage(conn) == Coverage(date(2022, 5, 19), date(2026, 9, 28), date(2022, 5, 19))

    add_statement(conn, source_file="activity-20260930T110000Z.xml", from_date="2026-09-01",
                  to_date="2026-09-30", date_opened="2022-05-19")
    add_statement(conn, source_file="activity-20261001T110000Z.xml", from_date="2026-09-01",
                  to_date="2026-09-30")
    assert coverage(conn).opened is None
    add_statement(conn, source_file="activity-20261001T110000Z.xml", account_id="U2",
                  from_date="2021-03-01", to_date="2026-09-30", date_opened="2021-03-01")
    add_statement(conn, source_file="activity-20261001T110000Z.xml", account_id="U3",
                  from_date="2024-02-01", to_date="2026-09-30", date_opened="2024-02-01")
    assert coverage(conn) == Coverage(date(2021, 3, 1), date(2026, 9, 30), date(2021, 3, 1))


def test_the_base_currency_is_the_newest_activity_statements_by_period(conn):
    """The base a history import's older year states is not the account's base
    now, and a confirmation states none of its own, so the base is the newest
    Activity Statement's by period, as coverage reads it, not the last ingested."""
    from optjournal.stored import journal_base_currency

    assert journal_base_currency(conn) is None
    add_statement(conn, source_file="activity-20260929T110034Z.xml", from_date="2026-08-01",
                  to_date="2026-09-28", base_currency="EUR", ingested_at="2026-09-29")
    add_statement(conn, source_file="activity-20260929T120000Z.xml", from_date="2022-05-19",
                  to_date="2023-05-18", base_currency="USD", ingested_at="2026-09-30")
    add_statement(conn, source_file="confirm-20261001.xml", kind="confirm",
                  from_date="2026-10-01", to_date="2026-10-01", base_currency="SEK",
                  ingested_at="2026-10-01")
    assert journal_base_currency(conn) == "EUR"


def test_the_base_currency_is_the_newest_statement_that_states_one(conn):
    """A newer statement that states no base does not hide an older one's."""
    from optjournal.stored import journal_base_currency

    add_statement(conn, source_file="activity-20260929T110034Z.xml", from_date="2026-08-01",
                  to_date="2026-09-28", base_currency="EUR")
    add_statement(conn, source_file="activity-20261029T110034Z.xml", from_date="2026-09-29",
                  to_date="2026-10-28", base_currency="")
    assert journal_base_currency(conn) == "EUR"


def test_existing_snapshots_and_nav_are_rekeyed_by_account_losslessly(tmp_path):
    """The v17 rebuild, run on tables with the v16 keys and real-shaped rows."""
    conn = connect(tmp_path / "j.db")
    migrate(conn)
    _statement_row(conn)
    for table, old_key in (
        ("position_snapshots", "PRIMARY KEY (broker, report_date, conid)"),
        ("equity_summaries", "PRIMARY KEY (broker, report_date)"),
    ):
        ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?",
                           (table,)).fetchone()[0]
        new_key = ddl[ddl.index("PRIMARY KEY"):ddl.rindex(")")]
        conn.execute(f"DROP TABLE {table}")
        conn.execute(ddl.replace(new_key, old_key))
    conn.execute(
        "INSERT INTO position_snapshots (report_date, conid, account_id, symbol,"
        " asset_category, position, mark_price, currency, fx_rate_to_base, raw,"
        " source_file, ingested_at) VALUES ('20260929', 'C1', 'U1', 'TSLA C',"
        " 'OPT', -2, 4.5, 'USD', 0.86, '{}', 's.xml', 'then')")
    conn.execute(
        "INSERT INTO equity_summaries (report_date, account_id, currency,"
        " total_base, raw, source_file, ingested_at)"
        " VALUES ('20260929', 'U1', 'EUR', 25000.5, '{}', 's.xml', 'then')")
    conn.commit()

    migrate(as_released(conn))
    migrate(as_released(conn))

    def key(table: str) -> list[str]:
        info = sorted((r["pk"], r["name"]) for r in conn.execute(
            f"PRAGMA table_info({table})") if r["pk"])
        return [name for _rank, name in info]

    assert key("position_snapshots") == ["broker", "account_id", "report_date",
                                         "conid"]
    assert key("equity_summaries") == ["broker", "account_id", "report_date"]
    snap = dict(conn.execute("SELECT * FROM position_snapshots").fetchone())
    assert (snap["conid"], snap["account_id"], snap["position"],
            snap["mark_price"], snap["ingested_at"]) == ("C1", "U1", -2, 4.5, "then")
    nav = dict(conn.execute("SELECT * FROM equity_summaries").fetchone())
    assert (nav["account_id"], nav["total_base"]) == ("U1", 25000.5)
    assert len(option_book(conn)) == 1
    conn.close()


def test_runs_written_before_the_cause_column_read_as_they_did(tmp_path):
    """An older journal keeps a run's cause in its detail, as a marker the ledger
    parsed back. Opening it gives each such row the cause its marker said,
    once, so a busy run is still no attempt, an old token failure still asks the
    reader for the right fix, and IBKR's refusal of a first sync still sends them
    to Settings. Run twice to show it settles, and that a row the code wrote
    after the column existed is left alone: its cause, or its lack of one, whatever
    its detail says."""
    from optjournal.collection import READER_FIXES

    path = tmp_path / "j.db"
    conn = connect(path)
    migrate(conn)
    conn.execute("ALTER TABLE job_runs DROP COLUMN cause")
    legacy = [
        ("confirm", "nothing", "busy: another process held .fetch.lock for 30s."),
        ("sync", "failed", "credentials: TokenMissing: No keyring entry 'optjournal'"),
        ("sync", "failed", "credentials: TokenUnreadable: the keychain did not answer"),
        ("sync", "failed", "credentials: IBKR says your Flex token is expired."),
        ("sync", "failed", "FlexUnreachable (retried by itself): URL Error: timed out"),
        ("sync", "failed", "FlexError: Flex API Error 1014: Query is invalid."),
        ("sync", "failed", "KeyError: 'FlexStatements'"),
        ("sync", "nothing", "no new activity (positions refreshed: 3)"),
    ]
    conn.executemany(
        "INSERT INTO job_runs (job, started_at, finished_at, status, detail)"
        " VALUES (?, '2026-10-01T12:00:00+00:00', '2026-10-01T12:01:00+00:00', ?, ?)",
        legacy)
    conn.commit()

    migrate(as_released(conn))
    conn.executemany(
        "INSERT INTO job_runs (job, started_at, status, detail, cause)"
        " VALUES ('sync', '2026-10-02T12:00:00+00:00', 'failed', ?, ?)",
        [("FlexError: Flex API Error 1020: locked out", "throttled"),
         # A bug's exception, which the refusal's old marker would match.
         ("ValueError: a reply quoting Flex API Error 1019 in no shape known", None)])
    conn.commit()
    migrate(as_released(conn))

    causes = [r[0] for r in conn.execute("SELECT cause FROM job_runs ORDER BY id")]
    assert causes == ["busy", "token_missing", "token_unreadable", "token_rejected",
                      "transient", "refused", None, None, "throttled", None]
    advice = READER_FIXES.get(causes[3])
    assert advice and "Settings" in advice and "stored" not in advice, advice
    conn.close()


# --- snapshot, NAV and contract dates are ISO, like every other date ----------


def _snapshot(conn, conid, symbol, under, expiry):
    """A position snapshot row as v0.5.4 stored it: IBKR's compact dates."""
    conn.execute(
        "INSERT INTO position_snapshots (report_date, conid, account_id, symbol,"
        " asset_category, underlying_symbol, put_call, strike, expiry, multiplier,"
        " position, open_date_time, currency, fx_rate_to_base, raw, source_file,"
        " ingested_at) VALUES (?, ?, 'U1', ?, 'OPT', ?, 'P', 100, ?, 100, -1,"
        " '20250114;143005', 'USD', 0.9, '{}', 's.xml', 'now')",
        ("20260731", conid, symbol, under, expiry))


def test_compact_snapshot_nav_and_contract_dates_are_rewritten_on_open(tmp_path):
    """Every reader expects ISO, the form trades and statements hold, and a
    snapshot row's compact `20260904` would leak into the episodes built from it.
    Opening the journal rewrites them, and a second open finds nothing."""
    conn = connect(tmp_path / "j.db")
    migrate(conn)
    _statement_row(conn)
    _snapshot(conn, "C2", "NVDA 260904P00100000", "NVDA", "20260904")
    conn.execute(
        "INSERT INTO equity_summaries (report_date, account_id, currency, total_base,"
        " raw, source_file, ingested_at) VALUES ('20260731', 'U1', 'EUR', 1, '{}',"
        " 's.xml', 'now')")
    conn.execute(
        "INSERT INTO securities (conid, symbol, expiry, raw, updated_at)"
        " VALUES ('C2', 'NVDA 260904P00100000', '20260904', '{}', 'now')")
    conn.commit()

    migrate(as_released(conn))
    migrate(as_released(conn))

    assert tuple(conn.execute(
        "SELECT report_date, expiry, open_date_time FROM position_snapshots").fetchone()
    ) == ("2026-07-31", "2026-09-04", "2025-01-14 14:30:05")
    assert conn.execute("SELECT report_date FROM equity_summaries").fetchone()[0] == (
        "2026-07-31")
    assert conn.execute("SELECT expiry FROM securities").fetchone()[0] == "2026-09-04"
    conn.close()


def test_a_retired_view_is_dropped_on_open_and_a_users_own_view_is_kept(tmp_path):
    """`option_legs` and `option_orders` wrapped the order views at OPT, and no
    reader used them, so a journal holding them loses them on open, as it does
    `current_option_positions`, which spelled the option book a second time. A
    view this code never shipped is the user's own, and it stays. A second open
    changes nothing."""
    conn = connect(tmp_path / "v.db")
    migrate(conn)
    for name, view in (("option_legs", "trade_legs"), ("option_orders", "trade_orders"),
                       ("my_legs", "trade_legs")):
        conn.execute(f"CREATE VIEW {name} AS SELECT * FROM {view}")
    conn.commit()
    migrate(as_released(conn))
    views = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'view'")}
    assert views == {"trade_legs", "trade_orders", "my_legs"}

    def schema() -> list[tuple[str, str, str]]:
        return [tuple(r) for r in conn.execute("SELECT type, name, sql FROM sqlite_master")]
    once = schema()
    migrate(as_released(conn))
    assert schema() == once
    conn.close()


def test_a_journal_in_a_folder_whose_name_holds_a_quote_is_snapshotted(tmp_path):
    """The copy's path goes to `VACUUM INTO` as a bound parameter, so a quote in the
    folder the reader keeps the journal in is part of the path, not of the SQL."""
    home = tmp_path / "Bob's journal"
    home.mkdir()
    conn = connect(home / "journal.db")
    migrate(conn)
    copy = db_module.snapshot(conn)
    conn.close()
    assert copy.parent.parent == home and copy.is_file()
    restored = sqlite3.connect(copy)
    assert restored.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] \
        == SCHEMA_VERSION
    restored.close()
