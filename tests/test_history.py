"""Tests for closed-position history.

Episode boundaries and note-code parsing are the two places this module can be
subtly wrong, so both are pinned with hand-built rows where the expected answer
is computable by hand. The live archive, when `OPTJOURNAL_LIVE=1` asks for it,
is the end-to-end oracle. SIVE is a genuine round trip whose realised P&L IBKR
states independently, followed by a re-entry three days later, exactly the case
naive per-contract grouping gets wrong.
"""

from __future__ import annotations

import datetime
import json
import sqlite3

import pytest
from conftest import (
    DEMO_STATEMENT,
    LIVE_STATEMENTS,
    add_statement,
    connect_migrated,
    journal_path,
    needs_live,
)

from optjournal.cli import EXIT_CONFIG, main
from optjournal.estimate import fifo_realized
from optjournal.history import (
    RECORD_MEANS,
    Episode,
    Verdict,
    build_history,
    episode_data,
)
from optjournal.ingest import LedgerFill, ingest_file
from optjournal.money import Money
from optjournal.render import render_history
from optjournal.stats import history_data
from optjournal.stored import book, option_book


@pytest.fixture
def conn(tmp_path) -> sqlite3.Connection:
    """A journal holding only the statement row the trade builders hang off."""
    c = connect_migrated(tmp_path / "history.db")
    add_statement(c, from_date="2026-01-01")
    return c


_TRADE_SQL = (
    "INSERT INTO trades (trade_id, ib_exec_id, transaction_id, ib_order_id,"
    " account_id, trade_date, date_time, asset_category, symbol, conid,"
    " open_close, notes, quantity, trade_price, currency, fx_rate_to_base,"
    " proceeds, proceeds_base, ib_commission, ib_commission_base,"
    " fifo_pnl_realized, fifo_pnl_realized_base, raw, source_file, first_seen_at)"
    " VALUES (?,?,?,?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'USD', 1.0,"
    " ?, ?, ?, ?, ?, ?, '{}', ?, 'now')"
)


def add_trade(
    conn,
    tid: str,
    *,
    conid: str = "C1",
    symbol: str = "OPT1",
    date: str = "2026-03-01",
    open_close: str = "O",
    qty: int = 1,
    price: float = 1.0,
    notes: str | None = None,
    commission: float = -1.0,
    realized: float = 0.0,
    asset: str = "OPT",
    account_id: str = "U1",
    source_file: str = "t.xml",
) -> None:
    proceeds = -qty * price * 100
    conn.execute(
        _TRADE_SQL,
        (tid, f"e{tid}", f"x{tid}", f"o{tid}", account_id, date,
         f"{date} 10:00:00", asset, symbol, conid, open_close, notes, qty, price,
         proceeds, proceeds, commission, commission, realized, realized,
         source_file),
    )


def _closed_pnl(report) -> float:
    """What the closed episodes realised, in base."""
    return sum(e.realized_pnl.base for e in report.closed)


def add_snapshot(conn, conid: str, *, position: int, symbol: str = "OPT1",
                 date: str = "2026-12-31", asset: str = "OPT",
                 cost_basis: float | None = None, account_id: str = "U1",
                 source_file: str = "t.xml") -> None:
    conn.execute(
        "INSERT INTO position_snapshots (report_date, conid, account_id, symbol,"
        " asset_category, position, cost_basis_money, currency, fx_rate_to_base,"
        " raw, source_file, ingested_at)"
        " VALUES (?,?, ?, ?, ?, ?, ?, 'USD', 1.0, '{}', ?, 'now')",
        (date, conid, account_id, symbol, asset, position, cost_basis, source_file),
    )


def add_nav(conn, date: str, *, stock: float, options: float,
            account_id: str = "U1") -> None:
    """One day of IBKR's NAV breakdown (EquitySummaryByReportDateInBase)."""
    conn.execute(
        "INSERT INTO equity_summaries (report_date, account_id, currency,"
        " cash_base, stock_base, options_base, total_base, raw, source_file,"
        " ingested_at) VALUES (?, ?, 'EUR', 1000, ?, ?, ?, '{}', 't.xml', 'now')",
        (date, account_id, stock, options, 1000 + stock + options),
    )


# ------------------------------------------------------------ episode boundaries


def test_round_trip_closes(conn):
    add_trade(conn, "1", open_close="O", qty=3, price=5.0)
    add_trade(conn, "2", open_close="C", qty=-3, price=2.0,
              date="2026-03-11", realized=900.0)
    report = build_history(conn, asset_category="OPT")
    assert len(report.episodes) == 1
    ep = report.episodes[0]
    assert ep.status == "CLOSED"
    assert ep.net_qty == 0
    assert ep.realized_pnl.native == 900.0
    assert ep.holding_days == 10
    assert ep.contracts == 3


def test_a_fill_happened_at_its_stamp_and_is_booked_on_its_trade_date(conn):
    """An evening close executes on 8 Sep and IBKR books it on the 9th, the
    session it belongs to; an open with no stamp happened on its trade date. The
    episode is dated by when its fills happened, the Calendar by the booking day."""
    from optjournal.stats import month_stats

    add_trade(conn, "1", date="2026-09-07")
    conn.execute("UPDATE trades SET date_time = NULL WHERE trade_id = '1'")
    add_trade(conn, "2", open_close="C", qty=-1, date="2026-09-09", realized=50.0)
    conn.execute("UPDATE trades SET date_time = '2026-09-08 20:03:00' WHERE trade_id = '2'")
    (ep,) = build_history(conn, asset_category="OPT").episodes
    assert (ep.opened_at, ep.closed_at) == ("2026-09-07", "2026-09-08 20:03:00")
    days = month_stats(conn, "2026-09").days
    assert [(d.day, d.trades) for d in days] == [("2026-09-07", 1), ("2026-09-09", 1)]


def test_fills_in_one_second_are_walked_in_the_order_ibkr_numbered_them(conn):
    """Bought and sold in one second, IBKR's executions 999999999 and then
    1000000000. Ordered by trade id as text, the sale comes first: a close with
    nothing open, then an open position that was never held, where the
    estimate's FIFO (`ingest._contract_ledger`) takes them in number order."""
    add_trade(conn, "999999999", date="2026-03-02")
    add_trade(conn, "1000000000", open_close="C", qty=-1, date="2026-03-02", realized=50.0)
    report = build_history(conn, asset_category="OPT")
    assert [(e.status, e.open_fills, e.close_fills) for e in report.episodes] == [
        ("CLOSED", 1, 1)]


def test_an_id_sorts_alike_in_python_and_in_sql(conn):
    """The walk's SQL and every Python reader of an id order one id alike, leading
    zeros and non-digits included."""
    from optjournal.fills import ID_ORDER_SQL, id_order

    ids = ["1000", "999", "007", "7", "A17", "t:5", "1e3", ""]
    rows = conn.execute(
        f"WITH ids(v) AS (VALUES {', '.join('(?)' for _ in ids)})"
        f" SELECT v FROM ids ORDER BY {ID_ORDER_SQL.format('v')}", ids)
    assert [row[0] for row in rows] == sorted(ids, key=id_order) == [
        "", "7", "007", "999", "1000", "1e3", "A17", "t:5"]


def test_contracts_is_the_largest_position_held_not_the_opens_summed(conn):
    """Short 2, buy 1 back, sell 1 again, buy 2 back: never more than 2 held.

    Summing the opening fills (2 + 1) reports 3, so a trader who scaled out and
    back in reads as having carried a bigger position than they ever did, and the
    0DTE cohort's contract count inherits it.
    """
    add_trade(conn, "1", open_close="O", qty=-2, date="2026-03-01")
    add_trade(conn, "2", open_close="C", qty=1, date="2026-03-02", realized=99.0)
    add_trade(conn, "3", open_close="O", qty=-1, date="2026-03-03")
    add_trade(conn, "4", open_close="C", qty=2, date="2026-03-04", realized=198.0)
    (ep,) = build_history(conn, asset_category="OPT").episodes
    assert ep.status == "CLOSED"
    assert ep.contracts == 2


def test_contracts_of_a_position_still_open_is_what_it_reached(conn):
    """Bought 1, then 4 more, sold 2: at its largest the position was 5."""
    add_trade(conn, "1", open_close="O", qty=1, date="2026-03-01")
    add_trade(conn, "2", open_close="O", qty=4, date="2026-03-02")
    add_trade(conn, "3", open_close="C", qty=-2, date="2026-03-03", realized=10.0)
    (ep,) = build_history(conn, asset_category="OPT").episodes
    assert ep.net_qty == 3
    assert ep.contracts == 5


def test_a_fill_through_zero_closes_the_position_and_opens_the_opposite(conn):
    """Long 2, then SELL 3 in one fill: IBKR marks it `C;O` and realises the long.

    Read as an opening sale, the long never goes flat, the +198 IBKR realised in
    September waits inside one open episode, and the whole outcome lands in October
    as a single +347. The fill is split at zero: its closing 2 finish the long,
    which takes all of the realised P&L, and its leftover 1 opens the short.
    Commission and proceeds divide by quantity.
    """
    add_trade(conn, "1", open_close="O", qty=2, date="2026-09-01")
    add_trade(conn, "2", open_close="C;O", qty=-3, price=2.0, date="2026-09-10",
              realized=198.0, commission=-3.0)
    report = build_history(conn, asset_category="OPT")
    (long_leg,), (short,) = report.closed, report.open
    assert long_leg.status == "CLOSED"
    assert long_leg.realized_pnl.native == pytest.approx(198.0)
    assert long_leg.closed_at == "2026-09-10 10:00:00"
    assert long_leg.contracts == 2
    assert long_leg.commission.native == pytest.approx(1.0 + 2.0)
    assert long_leg.proceeds.native == pytest.approx(-200.0 + 400.0)
    assert short.net_qty == -1
    assert short.opened_at == "2026-09-10 10:00:00"
    assert short.realized_pnl.native == 0.0
    assert short.commission.native == pytest.approx(1.0)
    assert short.proceeds.native == pytest.approx(200.0)
    assert short.open_fills == 1

    add_trade(conn, "3", open_close="C", qty=1, price=0.5, date="2026-10-05",
              realized=149.0)
    closed = sorted(build_history(conn, asset_category="OPT").closed, key=lambda e: e.closed_at)
    assert [(e.closed_at[:10], e.realized_pnl.native, e.contracts) for e in closed] == [
        ("2026-09-10", 198.0, 2), ("2026-10-05", 149.0, 1)]


def test_a_fill_marked_close_and_open_that_stops_at_zero_is_not_split(conn):
    """The split needs the fill to go THROUGH zero. One that only reaches it
    closes the position and opens nothing, whatever the marker says."""
    add_trade(conn, "1", open_close="O", qty=2, date="2026-09-01")
    add_trade(conn, "2", open_close="C;O", qty=-2, date="2026-09-10", realized=50.0)
    (ep,) = build_history(conn, asset_category="OPT").episodes
    assert ep.status == "CLOSED" and ep.net_qty == 0


def test_reentry_after_close_is_a_separate_episode(conn):
    """The SIVE shape: open, fully close, then re-open the same contract."""
    add_trade(conn, "1", open_close="O", qty=2, date="2026-03-01")
    add_trade(conn, "2", open_close="C", qty=-2, date="2026-03-05", realized=100.0)
    add_trade(conn, "3", open_close="O", qty=5, date="2026-03-09")
    add_snapshot(conn, "C1", position=5)

    report = build_history(conn, asset_category="OPT")
    assert len(report.episodes) == 2, "re-entry must not fuse with the closed trip"
    closed, still_open = report.closed, report.open
    assert len(closed) == 1 and len(still_open) == 1
    assert closed[0].realized_pnl.native == 100.0
    assert still_open[0].net_qty == 5
    assert still_open[0].realized_pnl.native == 0.0


def test_the_same_contract_in_two_accounts_is_two_episodes(conn):
    """A position exists within an account, so the same conid in two accounts is
    two positions, not one fused round trip.

    Grouped by conid alone, two accounts trading the same contract merge into a
    single episode whose quantities cancel and whose P&L sums. A +200 round trip
    in one account and a -150 in another become one CLOSED episode reporting +50,
    an outcome neither account had. A journal holding one account never shows it,
    which is exactly why the merge is silent.
    """
    add_statement(conn, source_file="b.xml", account_id="U2")
    # U1: a winning round trip in contract C1.
    add_trade(conn, "1", conid="C1", open_close="O", qty=-3, price=3.0,
              account_id="U1")
    add_trade(conn, "2", conid="C1", open_close="C", qty=3, price=1.0,
              date="2026-03-05", realized=200.0, account_id="U1")
    # U2: a losing round trip in the SAME contract.
    add_trade(conn, "3", conid="C1", open_close="O", qty=-2, price=2.0,
              date="2026-03-02", account_id="U2", source_file="b.xml")
    add_trade(conn, "4", conid="C1", open_close="C", qty=2, price=3.5,
              date="2026-03-06", realized=-150.0, account_id="U2",
              source_file="b.xml")

    report = build_history(conn, asset_category="OPT")
    assert len(report.episodes) == 2, "the two accounts' trades were fused"
    by_account = {e.account_id: e for e in report.episodes}
    assert by_account["U1"].realized_pnl.native == 200.0
    assert by_account["U2"].realized_pnl.native == -150.0
    assert all(e.status == "CLOSED" for e in report.episodes)


def test_a_snapshot_is_matched_to_its_own_account(conn):
    """The book that decides an unsized close is its own account's.

    U1 closes a C1 short sold before the archive, so its fills cannot say whether
    it is flat, and U1's book, which holds no C1, says it is. U2 still holds C1,
    and a lookup keyed on the conid alone would read U2's holding as U1's: the
    close would stay OPEN, its realised P&L would leave the totals, and U1's book
    would gain a position it does not hold.
    """
    add_statement(conn, source_file="b.xml", account_id="U2")
    add_snapshot(conn, "S1", position=10, symbol="AAPL", asset="STK", date="2026-03-01")
    add_trade(conn, "2", conid="C1", open_close="C", qty=2, date="2026-03-05",
              realized=50.0, account_id="U1")
    add_trade(conn, "3", conid="C1", open_close="O", qty=-4, date="2026-03-02",
              account_id="U2", source_file="b.xml")
    add_snapshot(conn, "C1", position=-4, account_id="U2", source_file="b.xml")
    report = build_history(conn, asset_category="OPT")
    u1 = next(e for e in report.episodes if e.account_id == "U1")
    assert (u1.status, report.snapshot_decided) == ("CLOSED", 1), (
        "U1's close must not be held open by U2's position")


def test_partial_close_stays_open(conn):
    add_trade(conn, "1", open_close="O", qty=5)
    add_trade(conn, "2", open_close="C", qty=-2, date="2026-03-05", realized=40.0)
    add_snapshot(conn, "C1", position=3)
    report = build_history(conn, asset_category="OPT")
    assert len(report.episodes) == 1
    assert report.episodes[0].status == "OPEN"
    assert report.episodes[0].net_qty == 3


def test_expiry_is_recognised_as_disposition(conn):
    add_trade(conn, "1", open_close="O", qty=1)
    add_trade(conn, "2", open_close="C", qty=-1, date="2026-03-20",
              notes="Ep", realized=-250.0)
    report = build_history(conn, asset_category="OPT")
    assert report.episodes[0].status == "EXPIRED"


def test_assignment_is_recognised_as_disposition(conn):
    add_trade(conn, "1", open_close="O", qty=-1)
    add_trade(conn, "2", open_close="C", qty=1, date="2026-03-20",
              notes="A;P", realized=-80.0)
    assert build_history(conn, asset_category="OPT").episodes[0].status == "ASSIGNED"


def test_an_exercise_from_offsetting_positions_is_recognised_as_disposition(conn):
    """IBKR's `GEA` is an exercise to the grouping, which keeps the fill out of
    every placement window as one IBKR made, so the episode it closes is
    exercised too rather than a plain close."""
    add_trade(conn, "1", open_close="O", qty=1)
    add_trade(conn, "2", open_close="C", qty=-1, date="2026-03-20", notes="GEA")
    assert build_history(conn, asset_category="OPT").episodes[0].status == "EXERCISED"


# -------------------------------------------------- entry outside the archive


def test_close_only_episode_closed_when_snapshot_is_silent(conn):
    """Entry predates the archive; absence from the snapshot proves it is flat."""
    add_trade(conn, "1", open_close="C", qty=-1, date="2026-03-02", realized=500.0)
    add_snapshot(conn, "OTHER", position=1, symbol="OTHER")
    ep = build_history(conn, asset_category="OPT").episodes[0]
    assert episode_data(ep)["record"] == "entry missing"
    assert ep.status == "CLOSED"
    assert ep.realized_pnl.native == 500.0
    assert ep.holding_days is None, "no entry date means no holding period"


def test_close_only_episode_open_when_snapshot_still_holds_it(conn):
    add_trade(conn, "1", open_close="C", qty=-1, date="2026-03-02", realized=500.0)
    add_snapshot(conn, "C1", position=4)
    ep = build_history(conn, asset_category="OPT").episodes[0]
    assert episode_data(ep)["record"] == "entry missing"
    assert ep.status == "OPEN", "snapshot still lists it, so it is not flat"


def test_snapshot_only_position_is_reported(conn):
    """A held contract with no fills at all must still appear in the open book."""
    add_snapshot(conn, "C9", position=1, symbol="LONGCALL", cost_basis=3000.81)
    report = build_history(conn, asset_category="OPT")
    assert len(report.episodes) == 1
    ep = report.episodes[0]
    assert episode_data(ep)["snapshot_only"]
    assert (ep.conid, ep.symbol, ep.account_id, ep.asset_category, ep.currency) == (
        "C9", "LONGCALL", "U1", "OPT", "USD")
    assert ep.status == "OPEN"
    assert ep.net_qty == 1
    assert ep.cost_basis is not None and ep.cost_basis.native == pytest.approx(3000.81)
    assert ep.open_fills == 0


def test_a_snapshot_only_positions_cost_basis_ships_with_its_currency(conn):
    """The open book's cost basis is an amount in the contract's currency, so it
    travels as Money, as every figure beside it does, and not as a bare number."""
    add_snapshot(conn, "C9", position=1, symbol="LONGCALL", cost_basis=3000.81)
    (shipped,) = history_data(conn, [build_history(conn, asset_category="OPT")],
                               today=datetime.date(2026, 10, 21))["open"]
    assert (shipped["cost_basis"]["native"], shipped["cost_basis"]["ccy"]) == (
        pytest.approx(3000.81), "USD")


def test_snapshot_only_not_duplicated_when_trades_exist(conn):
    add_trade(conn, "1", open_close="O", qty=1)
    add_snapshot(conn, "C1", position=1)
    assert len(build_history(conn, asset_category="OPT").episodes) == 1


# ------------------------------------------------------------ the book's date
#
# IBKR's OpenPositions lists only what is held, and every row of one statement
# carries the same reportDate (true across the live archive, STK and OPT
# alike). So the day the option book goes flat there is simply no OPT row, and
# reading "the newest date that had an option" falls back to a stale book.


def _current_option_conids(conn) -> set[str]:
    return {p.conid for p in option_book(conn)}


def test_an_option_missing_from_the_newest_book_is_flat(conn):
    """A LEAP held from before the archive is sold, and the next statement lists
    only the stock. Read at the last book that had an option, the LEAP stays OPEN
    with its +1500 missing, and stays on the Positions tab."""
    add_snapshot(conn, "LEAP", position=1, date="2026-09-01")
    add_snapshot(conn, "STK1", position=10, date="2026-09-01", asset="STK",
                 symbol="STK1")
    add_trade(conn, "1", conid="LEAP", open_close="C", qty=-1, date="2026-09-15",
              realized=1500.0)
    add_snapshot(conn, "STK1", position=10, date="2026-09-16", asset="STK",
                 symbol="STK1")
    report = build_history(conn, asset_category="OPT")
    (leap,) = report.episodes
    assert leap.status == "CLOSED"
    assert _closed_pnl(report) == 1500.0
    assert report.snapshot_date == "2026-09-16"
    assert _current_option_conids(conn) == set()


def test_an_empty_book_is_flat_when_the_nav_says_nothing_is_held(conn):
    """Everything sold: the statement's OpenPositions section is present but
    empty, so no position row exists for that day in ANY category. IBKR's NAV
    breakdown for the day (no stock, no options) is what says the book is empty
    rather than unreported."""
    add_snapshot(conn, "LEAP", position=1, date="2026-09-01")
    add_nav(conn, "2026-09-01", stock=0, options=4500)
    add_trade(conn, "1", conid="LEAP", open_close="C", qty=-1, date="2026-09-15",
              realized=1500.0)
    add_nav(conn, "2026-09-16", stock=0, options=0)
    report = build_history(conn, asset_category="OPT")
    assert [e.status for e in report.episodes] == ["CLOSED"]
    assert report.snapshot_date == "2026-09-16"
    assert _current_option_conids(conn) == set()


def test_a_statement_that_reports_no_positions_is_silent_not_flat(conn):
    """A query without the OpenPositions section leaves no row either, but the
    account still holds things, and its NAV says so. Reading that silence as an
    empty book would close every position held from before the archive."""
    add_snapshot(conn, "C1", position=-1, date="2026-09-01")
    add_nav(conn, "2026-09-01", stock=0, options=-300)
    add_trade(conn, "1", open_close="C", qty=1, date="2026-08-25", realized=20.0)
    add_nav(conn, "2026-09-16", stock=0, options=-280)
    report = build_history(conn, asset_category="OPT")
    assert [e.status for e in report.episodes] == ["OPEN"]
    assert report.snapshot_date == "2026-09-01"
    assert _current_option_conids(conn) == {"C1"}


def test_an_options_only_journal_reads_its_option_book_flat_from_the_nav(conn):
    """A journal ingested with `--assets OPT` stores no stock position row, so
    the day its options go flat has no position row in any category and the NAV
    still prices the stock this journal does not track. Read together, the two
    columns would leave the option book on its last option date forever, with a
    LEAP sold that day still OPEN, on the Positions tab and in the allocation.
    Each column speaks for its own category, so `options_base = 0` is a flat
    option book whatever the stock figure."""
    add_snapshot(conn, "LEAP", position=1, date="2026-09-01")
    add_nav(conn, "2026-09-01", stock=83000, options=4500)
    add_nav(conn, "2026-09-16", stock=83000, options=0)
    report = build_history(conn, asset_category="OPT")
    assert report.episodes == [], "nothing held, and no fill to make an episode"
    assert report.snapshot_date == "2026-09-16"


def test_a_stock_book_is_flat_when_the_nav_prices_no_stock(conn):
    """The same rule for the other column, which is the equities Dashboard's."""
    add_snapshot(conn, "S1", position=5, symbol="S1", asset="STK",
                 date="2026-09-01")
    add_nav(conn, "2026-09-01", stock=900, options=4500)
    add_nav(conn, "2026-09-16", stock=0, options=4500)
    report = build_history(conn, asset_category="STK")
    assert report.episodes == []
    assert report.snapshot_date == "2026-09-16"


def test_the_book_is_read_in_one_pass_not_once_per_snapshot_row(conn):
    """As a correlated scalar subquery the book's UNION runs once for every
    snapshot row it filters, which is quadratic in the rows years of daily
    statements bring. Asserted with SQLite's own plan, because the cost is
    invisible in a small fixture. The books are scanned once, into a materialised
    subquery the outer rows join against."""
    from optjournal.stored import book_join_sql

    add_snapshot(conn, "A1", position=1, date="2026-09-01")
    joined = f"SELECT p.* FROM position_snapshots p{book_join_sql('OPT')}"
    plan = [str(r[3]) for r in conn.execute(f"EXPLAIN QUERY PLAN {joined}")]
    assert not any("CORRELATED" in step.upper() for step in plan), plan
    assert any("SCAN" in step.upper() and "position_snapshots" in step for step in plan), plan


def test_each_category_is_read_at_its_own_book(conn):
    """A category the NAV prices at nothing on a day whose statement lists no
    position of it is gone (U1's and U2's options, U5's stock), one it prices is
    kept (U3), and a category the NAV does not price (U6's fund) no NAV row may
    empty."""
    for account in ("U2", "U3", "U5", "U6"):
        add_statement(conn, source_file=f"{account}.xml", account_id=account)

    def snap(conid, account, date, asset):
        add_snapshot(conn, conid, position=1, date=date, asset=asset, symbol=conid,
                     account_id=account,
                     source_file="t.xml" if account == "U1" else f"{account}.xml")

    # U1: options sold on 0916, the stock still listed.
    snap("U1OPT", "U1", "2026-09-01", "OPT")
    snap("U1STK", "U1", "2026-09-01", "STK")
    snap("U1STK", "U1", "2026-09-16", "STK")
    add_nav(conn, "2026-09-16", stock=900, options=0)
    # U2: an --assets OPT journal, whose options go flat by NAV alone.
    snap("U2OPT", "U2", "2026-09-01", "OPT")
    add_nav(conn, "2026-09-16", stock=5000, options=0, account_id="U2")
    # U3: a 0916 statement without OpenPositions, the NAV pricing both.
    snap("U3OPT", "U3", "2026-09-01", "OPT")
    snap("U3STK", "U3", "2026-09-01", "STK")
    add_nav(conn, "2026-09-16", stock=900, options=100, account_id="U3")
    # U5: the stock sold on 0916, no OpenPositions that day.
    snap("U5OPT", "U5", "2026-09-01", "OPT")
    snap("U5STK", "U5", "2026-09-01", "STK")
    add_nav(conn, "2026-09-16", stock=0, options=100, account_id="U5")
    # U6: a fund, which the NAV has no column for, beside nothing else held.
    snap("U6FUND", "U6", "2026-09-01", "FUND")
    add_nav(conn, "2026-09-16", stock=0, options=0, account_id="U6")

    def held(scope):
        return {snapshot.conid for snapshot in book(conn, scope, held=True)}

    parts = {scope: held(scope) for scope in ("OPT", "STK", "FUND")}
    assert parts == {"OPT": {"U3OPT", "U5OPT"}, "STK": {"U1STK", "U3STK"},
                     "FUND": {"U6FUND"}}


def test_each_account_is_read_at_its_own_newest_date(conn):
    """U2's statements lag U1's. Measured against U1's newer date, U2's held
    position would vanish from the book, and its pre-archive episode read CLOSED."""
    add_statement(conn, source_file="b.xml", account_id="U2")
    add_snapshot(conn, "C1", position=-1, date="2026-09-16")
    add_snapshot(conn, "C2", position=-1, date="2026-09-01", account_id="U2",
                 source_file="b.xml")
    add_trade(conn, "1", conid="C2", open_close="C", qty=1, date="2026-08-25",
              realized=20.0, account_id="U2", source_file="b.xml")
    report = build_history(conn, asset_category="OPT")
    u2 = next(e for e in report.episodes if e.account_id == "U2" and e.close_fills)
    assert u2.status == "OPEN"
    assert _current_option_conids(conn) == {"C1", "C2"}


# ----------------------------------------------------------------- exclusions


@pytest.mark.parametrize(("lots", "status"), [
    # Dust from float arithmetic on fractional lots is not a position.
    ((0.1, 0.2, -0.3), "CLOSED"),
    ((-0.1, -0.2, 0.3), "CLOSED"),
    ((3, -3), "CLOSED"),
    # A real residual IS a position, however small a share fraction it is.
    ((10, -9.6), "OPEN"),
    ((-10, 9.6), "OPEN"),
    ((10, -9.99), "OPEN"),
    # Far below any quantity a broker can report is still above the epsilon.
    ((10, -9.9999), "OPEN"),
])
def test_a_residual_position_is_not_flat(conn, lots, status):
    """Whether a round trip is CLOSED: flat, by the quantity its fills leave.

    An epsilon as wide as `abs(qty) < 0.5` counts 0.4 shares still held as flat.
    That books a partially-closed lot as a completed round trip, which scores as a
    win or a loss while shares are still held, and the remaining position
    disappears from the open book. Both halves of "no outcome until the position
    is flat" break at once, silently.

    The epsilon exists for float dust on FRACTIONAL lots (a dividend
    reinvestment buys 1.79 shares), so the test pins both sides: dust is flat, a
    real fraction of a share is not.
    """
    for n, qty in enumerate(lots):
        add_trade(conn, str(n), conid="S1", symbol="SIVE", asset="STK",
                  open_close="O" if n == 0 else "C", qty=qty, price=100.0,
                  date=f"2026-03-{n + 1:02d}")
    (episode,) = build_history(conn, asset_category="STK").episodes
    assert episode.status == status


def test_every_category_s_history_leaves_conversions_out_of_its_totals(conn, capsys):
    """`history --assets ALL` is each position category's history, summed, so a
    conversion's commission stays out of its totals as the conversion stays out
    of its episodes."""
    add_trade(conn, "1", open_close="O", qty=1, commission=-2.0)
    add_trade(conn, "2", open_close="C", qty=-1, date="2026-03-05", commission=-2.0,
              realized=96.0)
    add_trade(conn, "3", conid="S1", symbol="AAPL", asset="STK", qty=10, commission=-1.0)
    add_trade(conn, "4", conid="FX1", symbol="EUR.USD", asset="CASH", open_close=None,
              qty=1000, commission=-5.0)
    conn.commit()
    db = str(journal_path(conn))
    assert main(["history", "--assets", "ALL", "--json", "--db", db]) == 0
    every = json.loads(capsys.readouterr().out)
    parts = []
    for category in ("OPT", "STK"):
        main(["history", "--assets", category, "--json", "--db", db])
        parts.append(json.loads(capsys.readouterr().out))
    assert every["totals"]["commissions"] == {"base": 5.0, "native": 5.0, "ccy": "USD"}
    assert every["totals"]["net_pnl"]["base"] == 96.0
    assert every["totals"]["closes"] == sum(p["totals"]["closes"] for p in parts) == 1
    assert [e["conid"] for e in every["closed"] + every["open"]] == ["C1", "S1"]
    assert every["asset_category"] == "ALL"


def test_history_reports_only_the_categories_all_sums(conn, capsys):
    """`history --assets FUT` reported a future's round trip that `--assets ALL`,
    which said it was every category's, left out. History reports the position
    categories, one at a time or all of them summed, and refuses any other at the
    parser, so ALL holds every category history reports and says which."""
    add_trade(conn, "1", open_close="O", qty=1)
    add_trade(conn, "2", open_close="C", qty=-1, date="2026-03-05", realized=96.0)
    add_trade(conn, "3", conid="F1", symbol="ESM6", asset="FUT", qty=1)
    add_trade(conn, "4", conid="F1", symbol="ESM6", asset="FUT", open_close="C", qty=-1,
              date="2026-03-06", realized=250.0)
    conn.commit()
    db = str(journal_path(conn))
    with pytest.raises(SystemExit) as refused:
        main(["history", "--assets", "FUT", "--db", db])
    assert refused.value.code == EXIT_CONFIG
    assert "history reports OPT or STK, one at a time, or ALL, not 'FUT'" in (
        capsys.readouterr().err)
    assert main(["history", "--assets", "ALL", "--db", db]) == 0
    assert "All time, OPT and STK, by the Dashboard's rule" in capsys.readouterr().out
    assert main(["history", "--assets", "ALL", "--json", "--db", db]) == 0
    every = json.loads(capsys.readouterr().out)
    assert [e["conid"] for e in every["closed"]] == ["C1"]
    assert every["totals"]["closes"] == 1
    assert every["totals"]["net_pnl"]["base"] == 96.0


def test_asset_scope_filters(conn):
    add_trade(conn, "1", conid="S1", symbol="AAPL", asset="STK", qty=10)
    add_trade(conn, "2", conid="C1", symbol="OPT1", asset="OPT", qty=1)
    assert len(build_history(conn, asset_category="OPT").episodes) == 1
    assert len(build_history(conn, asset_category="STK").episodes) == 1


# ------------------------------------------------------------------- totals


def test_realized_is_not_double_counted_with_commission(conn):
    """IBKR's realized P&L already nets commission; the report must not re-net."""
    add_trade(conn, "1", open_close="O", qty=1, commission=-2.0)
    add_trade(conn, "2", open_close="C", qty=-1, date="2026-03-05",
              commission=-2.0, realized=96.0)
    report = build_history(conn, asset_category="OPT")
    ep = report.episodes[0]
    assert ep.realized_pnl.native == 96.0
    assert ep.commission.base == pytest.approx(4.0)


def test_empty_database_yields_empty_report(conn):
    report = build_history(conn, asset_category="OPT")
    assert report.episodes == []
    assert report.snapshot_date is None


# ------------------------------------------------- end to end, through ingest


@needs_live
def test_real_sive_round_trip(tmp_path):
    """SIVE: bought twice, fully sold, re-entered. IBKR states the P&L itself.

    Basis 62,592.00 + 50.46 opening commission = 62,642.46; proceeds 131,400
    less 73.86 closing commission = 131,326.14; difference 68,683.68, which is
    exactly IBKR's fifoPnlRealized. That makes this an independent oracle.
    """
    conn = connect_migrated(tmp_path / "all.db")
    for path in LIVE_STATEMENTS:
        ingest_file(conn, path)

    report = build_history(conn, asset_category="STK")
    sive_closed = [e for e in report.closed if e.symbol == "SIVE"]
    assert len(sive_closed) == 1, "expected exactly one closed SIVE round trip"
    ep = sive_closed[0]
    assert ep.realized_pnl.native == pytest.approx(68683.68, abs=0.01)
    assert ep.opened_at.startswith("2026-04-23")
    assert ep.closed_at.startswith("2026-05-22")
    assert ep.holding_days == 29
    assert ep.contracts == 1800

    sive_open = [e for e in report.open if e.symbol == "SIVE"]
    assert len(sive_open) == 1, "the re-entry must be a separate open episode"
    assert sive_open[0].opened_at.startswith("2026-05-25")


def test_real_option_book_matches_snapshot(tmp_path):
    """History's open book must agree with the position snapshot, including the
    long call that has no opening trade anywhere in the archive."""
    conn = connect_migrated(tmp_path / "opt.db")
    ingest_file(conn, DEMO_STATEMENT)

    report = build_history(conn, asset_category="OPT")
    held = {p.conid: p for p in option_book(conn)}
    assert {e.conid for e in report.open} == held.keys()
    snapshot_only = [e for e in report.open if episode_data(e)["snapshot_only"]]
    assert len(snapshot_only) == 1
    snapshot_basis = held[snapshot_only[0].conid].cost_basis
    basis = snapshot_only[0].cost_basis
    assert basis is not None and snapshot_basis is not None
    assert basis.native == pytest.approx(abs(snapshot_basis.native), abs=0.01)


# --- re-entry after a pre-archive close ---------------------------------------
#
# The snapshot is keyed by contract, not by episode. A contract opened before the
# archive, closed inside it, then re-entered appears held, because of the
# re-entry. Deciding the *closed* episode from that signal marks a completed
# round trip OPEN, drops its realised P&L from the totals, and counts the
# contract twice in the open book. The re-entry is itself proof the earlier
# position went flat, so it must override the snapshot.


def _earlier_book(conn) -> None:
    """A book before the fills that holds another contract and not this one, so the
    close-only run starts from flat, and only the re-entry ends it."""
    add_snapshot(conn, "OTHER", position=1, symbol="OTHER", date="2026-02-15")


def test_reentry_closes_the_prewindow_episode(conn):
    """Pre-archive entry, closed, then re-entered and still held."""
    _earlier_book(conn)
    add_trade(conn, "1", open_close="C", qty=3, realized=500.0, date="2026-03-01")
    add_trade(conn, "2", open_close="O", qty=-3, date="2026-03-05")
    add_snapshot(conn, "C1", position=-3)

    report = build_history(conn, asset_category="OPT")
    assert len(report.episodes) == 2

    closed = [e for e in report.episodes if e.is_closed]
    open_eps = [e for e in report.episodes if not e.is_closed]
    assert len(closed) == 1, "the pre-archive round trip must be CLOSED"
    assert len(open_eps) == 1, "the re-entry must be the only OPEN episode"

    assert (episode_data(closed[0])["record"], closed[0].close_fills) == ("entry missing", 1)
    assert (episode_data(open_eps[0])["record"], open_eps[0].open_fills) == ("complete", 1)


def test_reentry_keeps_realized_pnl_in_the_total(conn):
    """What deciding by the snapshot costs: realised P&L silently vanishing from
    the total."""
    _earlier_book(conn)
    add_trade(conn, "1", open_close="C", qty=3, realized=500.0, date="2026-03-01")
    add_trade(conn, "2", open_close="O", qty=-3, date="2026-03-05")
    add_snapshot(conn, "C1", position=-3)

    report = build_history(conn, asset_category="OPT")
    assert _closed_pnl(report) == 500.0


def test_prewindow_close_absent_from_snapshot_is_closed(conn):
    """No snapshot sizes it, and gone, so its close took all it held: a short of 1.
    With no book at all, nothing holds it, and its entry is as missing as one a
    book decided."""
    add_trade(conn, "1", open_close="C", qty=1, realized=50.0, date="2026-03-01")

    report = build_history(conn, asset_category="OPT")
    (ep,) = report.episodes
    assert ep.is_closed
    assert _closed_pnl(report) == 50.0
    (shipped,) = history_data(conn, [report], today=datetime.date(2026, 10, 21))["closed"]
    assert (shipped["record"], shipped["entry_outside_window"]) == ("entry missing", True)


# --- the pre-archive quantity, from the snapshot --------------------------------
#
# A contract whose FIRST fill in the archive is a close shows its pre-archive
# holding, but scaling in or out first hides it, and an episode walked from zero
# goes flat too early, or never. The snapshot says how much is held, so
# the difference between it and the fills up to the snapshot's date is what was
# held before the archive began, and the walk starts there.


def _book_elsewhere(conn, date: str = "2026-09-30") -> None:
    """A snapshot row on another contract, so the book has a date and the
    contract under test is known to be absent from it."""
    add_snapshot(conn, "OTHER", position=1, symbol="OTHER", date=date)


def test_a_pre_archive_position_scaled_out_and_back_in_closes_once(conn):
    """Long 2 from before the archive, then sell 1, buy 1 back, sell 2. Read as a
    re-entry, the buy-back would close a +99 episode and leave a -1 phantom short
    OPEN holding the final +248."""
    add_trade(conn, "1", open_close="C", qty=-1, price=3.0, date="2026-09-02",
              realized=99.0)
    add_trade(conn, "2", open_close="O", qty=1, price=2.5, date="2026-09-03")
    add_trade(conn, "3", open_close="C", qty=-2, price=4.0, date="2026-09-20",
              realized=248.0)
    _book_elsewhere(conn)
    report = build_history(conn, asset_category="OPT")
    (ep,) = [e for e in report.episodes if e.conid == "C1"]
    assert ep.status == "CLOSED"
    assert ep.realized_pnl.native == pytest.approx(347.0)
    assert (episode_data(ep)["record"], ep.opened_at) == ("entry missing", None)
    assert ep.contracts == 2
    from optjournal.cards import Books
    from optjournal.scope import EVERYTHING
    from optjournal.stats import month_stats, open_book
    september = month_stats(conn, "2026-09")
    held = open_book(Books(conn)["OPT"], EVERYTHING).episodes
    assert (september.net_pnl.base, held) == (347.0, 1), (
        "the one open episode is OTHER, the snapshot-only row")
    assert (september.closes, september.wins) == (2, 2), "two sales, two closes"


def test_a_pre_archive_position_added_to_then_closed_is_one_round_trip(conn):
    """Long 1 from before the archive, buy 1, sell 2. Walked from zero it never
    goes flat, leaving a phantom -1 short and +398 missing."""
    add_trade(conn, "1", open_close="O", qty=1, price=2.0, date="2026-09-02")
    add_trade(conn, "2", open_close="C", qty=-2, price=4.0, date="2026-09-20",
              realized=398.0)
    _book_elsewhere(conn)
    (ep,) = [e for e in build_history(conn, asset_category="OPT").episodes if e.conid == "C1"]
    assert (ep.status, ep.net_qty, ep.realized_pnl.native) == ("CLOSED", 0, 398.0)


def test_a_pre_archive_holding_still_held_matches_the_snapshot(conn):
    """The TSLA shape: 110 shares from before the archive and 96 bought since.
    Walked from zero the episode reads 96 open where the account holds 206."""
    add_trade(conn, "1", conid="T", symbol="TSLA", asset="STK", open_close="O",
              qty=40, date="2025-08-28")
    add_trade(conn, "2", conid="T", symbol="TSLA", asset="STK", open_close="O",
              qty=56, date="2026-09-04")
    add_snapshot(conn, "T", position=206, symbol="TSLA", asset="STK",
                 date="2026-09-29")
    (ep,) = build_history(conn, asset_category="STK").episodes
    assert (ep.status, ep.net_qty, ep.contracts) == ("OPEN", 206, 206)
    assert ep.opened_at is None, "the position was opened before the archive"


def test_selling_a_pre_archive_holding_leaves_no_phantom(conn):
    """Sell all 206 and the next statement lists no TSLA. Walked from 96, the sale
    would leave a -110 short OPEN."""
    add_trade(conn, "1", conid="T", symbol="TSLA", asset="STK", open_close="O",
              qty=96, date="2025-08-28")
    add_trade(conn, "2", conid="T", symbol="TSLA", asset="STK", open_close="C",
              qty=-206, date="2026-09-29", realized=5000.0)
    add_snapshot(conn, "S", position=5, symbol="S", asset="STK", date="2026-09-29")
    report = build_history(conn, asset_category="STK")
    (ep,) = [e for e in report.episodes if e.conid == "T"]
    assert (ep.status, ep.net_qty, ep.realized_pnl.native) == ("CLOSED", 0, 5000.0)


def test_fills_after_the_snapshot_are_not_read_as_a_pre_archive_holding(conn):
    """Today's Trade Confirmation fills postdate the newest statement, so the
    snapshot cannot know them. Only fills up to its date are reconciled."""
    add_trade(conn, "1", open_close="O", qty=-2, date="2026-09-30")
    _book_elsewhere(conn, date="2026-09-29")
    (ep,) = [e for e in build_history(conn, asset_category="OPT").episodes if e.conid == "C1"]
    assert (ep.status, ep.net_qty, episode_data(ep)["record"]) == ("OPEN", -2, "complete")


def test_a_pre_archive_long_sold_through_zero_opens_the_short(conn):
    """A pre-archive holding sold through zero: long 3 from before the archive,
    one SELL 5 (`C;O`)."""
    add_trade(conn, "1", open_close="C;O", qty=-5, date="2026-09-10", realized=90.0)
    add_snapshot(conn, "C1", position=-2, date="2026-09-29")
    closed, still_open = (lambda r: (r.closed, r.open))(build_history(conn, asset_category="OPT"))
    assert [(e.realized_pnl.native, episode_data(e)["record"]) for e in closed] == [
        (90.0, "entry missing")]
    assert [(e.net_qty, episode_data(e)["record"]) for e in still_open] == [(-2, "complete")]


def _sive(conn) -> None:
    """The real SIVE shape, in one account with two snapshot dates: bought and
    fully sold in the spring, re-entered afterwards and still held."""
    for tid, date, qty, close, realized in (
        ("1", "2026-04-20", 100, "O", 0.0),
        ("2", "2026-05-22", -100, "C", 600.0),
        ("3", "2026-05-26", 200, "O", 0.0),
    ):
        add_trade(conn, tid, conid="S", symbol="SIVE", asset="STK", date=date,
                  qty=qty, open_close=close, realized=realized)
    add_snapshot(conn, "S", position=200, symbol="SIVE", asset="STK",
                 date="2026-09-01")


def test_a_share_split_after_a_closed_round_trip_keeps_it_closed(conn):
    """A 3:1 split is a corporate action, never a trade row, so only the snapshot
    sees the tripled quantity. Read as a holding from before the archive, it
    would seed the walk with 400 shares nothing had bought, fusing the closed
    April-May round trip with the re-entry into one OPEN episode and dropping its
    realised P&L from the closed totals."""
    _sive(conn)
    add_snapshot(conn, "S", position=600, symbol="SIVE", asset="STK",
                 date="2026-09-29")
    report = build_history(conn, asset_category="STK")
    assert [(e.status, e.net_qty, e.realized_pnl.native) for e in report.episodes] == [
        ("CLOSED", 0, 600.0), ("OPEN", 200, 0.0)]
    assert _closed_pnl(report) == 600.0


def test_shares_transferred_in_after_a_closed_round_trip_keep_it_closed(conn):
    """The same gap the other way round: 500 shares arrive from another broker,
    which no trade row records either."""
    _sive(conn)
    add_snapshot(conn, "S", position=700, symbol="SIVE", asset="STK",
                 date="2026-09-29")
    report = build_history(conn, asset_category="STK")
    assert [(e.status, e.realized_pnl.native) for e in report.episodes] == [
        ("CLOSED", 600.0), ("OPEN", 0.0)]


def test_shares_transferred_out_after_a_closed_round_trip_keep_it_closed(conn):
    """And out, which would seed a negative quantity: a -500 short opened on the
    day the real round trip closed, with that round trip marked entry-missing."""
    _sive(conn)
    add_snapshot(conn, "S", position=-300, symbol="SIVE", asset="STK",
                 date="2026-09-29")
    report = build_history(conn, asset_category="STK")
    assert [(e.status, e.net_qty, episode_data(e)["record"]) for e in report.episodes] == [
        ("CLOSED", 0, "complete"), ("OPEN", 200, "complete")]
    assert _closed_pnl(report) == 600.0


def test_a_gap_present_on_every_snapshot_date_is_still_a_pre_archive_holding(conn):
    """The TSLA 110 across two dates rather than one. A holding from before the
    archive shows the SAME gap on every date, because every later change to it is
    a trade, including the sale of the pre-archive shares themselves.
    That is what separates it from a split or a transfer, which starts mid-way."""
    add_trade(conn, "1", conid="T", symbol="TSLA", asset="STK", open_close="O",
              qty=40, date="2026-08-28")
    add_trade(conn, "2", conid="T", symbol="TSLA", asset="STK", open_close="O",
              qty=56, date="2026-09-04")
    add_snapshot(conn, "T", position=150, symbol="TSLA", asset="STK",
                 date="2026-09-01")
    add_snapshot(conn, "T", position=206, symbol="TSLA", asset="STK",
                 date="2026-09-29")
    (ep,) = build_history(conn, asset_category="STK").episodes
    assert (ep.status, ep.net_qty, ep.opened_at) == ("OPEN", 206, None)


def _history_note(conn) -> str:
    """The note under `optjournal history --assets STK`."""
    data = history_data(conn, [build_history(conn, asset_category="STK")],
                        today=datetime.date(2026, 10, 3))
    said = render_history(data, remedy=None, again="optjournal history")
    return " ".join(said.split("note:")[1].split())


def test_the_history_note_credits_the_snapshot_only_with_what_it_decided(conn):
    """Two positions opened before the archive. The snapshots sized the TSLA
    holding, so its sale decided it closed; nothing sized the U close, so the
    newest snapshot, which no longer holds it, decided that one."""
    add_trade(conn, "1", conid="T", symbol="TSLA", asset="STK", open_close="O",
              qty=40, date="2026-08-28")
    for day in ("2026-09-01", "2026-09-29"):
        add_snapshot(conn, "T", position=150, symbol="TSLA", asset="STK", date=day)
    add_trade(conn, "2", conid="T", symbol="TSLA", asset="STK", open_close="C",
              qty=-150, date="2026-10-02", realized=50.0)
    assert _history_note(conn) == (
        "1 closed episode(s) opened before the earliest archived statement, so entry "
        "price and holding period are unknown.")

    add_trade(conn, "3", conid="U", symbol="U", asset="STK", open_close="C",
              qty=-5, date="2026-10-02", realized=5.0)
    assert _history_note(conn) == (
        "2 closed episode(s) opened before the earliest archived statement, so entry "
        "price and holding period are unknown. Open/closed for 1 of those was decided "
        "from the 2026-09-29 snapshot.")


def test_the_history_note_credits_the_re_entry_with_the_close_it_proves(conn):
    """A close with nothing on record before it, then a fresh entry: the re-entry
    proves the earlier position went flat, so no snapshot decided that close, and
    the holding the snapshot alone records is open, which its record explains."""
    add_snapshot(conn, "OTHER", position=10, symbol="OTHER", asset="STK", date="2026-09-29")
    add_trade(conn, "1", conid="U", symbol="U", asset="STK", open_close="C",
              qty=-5, date="2026-09-02", realized=5.0)
    add_trade(conn, "2", conid="U", symbol="U", asset="STK", open_close="O",
              qty=5, date="2026-09-10")
    assert _history_note(conn) == (
        "1 closed episode(s) opened before the earliest archived statement, so entry "
        "price and holding period are unknown.")


def test_the_history_explains_each_record_short_of_complete_its_open_table_shows(conn):
    """A holding the snapshots sized and a sale has since cut is "entry missing",
    and one no fill names at all is "snapshot only": each word gets its sentence
    once, under the table that prints it."""
    for day in ("2026-09-01", "2026-09-29"):
        add_snapshot(conn, "T", position=150, symbol="TSLA", asset="STK", date=day)
    add_trade(conn, "1", conid="T", symbol="TSLA", asset="STK", open_close="C",
              qty=-40, date="2026-10-02", realized=50.0)
    said = " ".join(render_history(history_data(
        conn, [build_history(conn, asset_category="STK")],
        today=datetime.date(2026, 10, 3)), remedy=None, again="optjournal history").split())
    entry = f'A position marked "entry missing" {RECORD_MEANS["entry missing"]}'
    snapshot = f'A position marked "snapshot only" {RECORD_MEANS["snapshot only"]}'
    assert (said.count(entry), said.count(snapshot)) == (1, 0)

    add_snapshot(conn, "OTHER", position=10, symbol="OTHER", asset="STK", date="2026-09-29")
    add_snapshot(conn, "MORE", position=5, symbol="MORE", asset="STK", date="2026-09-29")
    said = " ".join(render_history(history_data(
        conn, [build_history(conn, asset_category="STK")],
        today=datetime.date(2026, 10, 3)), remedy=None, again="optjournal history").split())
    assert (said.count(entry), said.count(snapshot)) == (1, 1)


@pytest.mark.parametrize("case", ["entry-missing", "snapshot-only", "unsized"])
def test_an_open_position_opened_before_the_archive_is_explained_once(conn, case):
    """An open position the archive holds no opening fill for is explained by its
    record's sentence under the open table, so the note, which is about closed
    episodes, neither counts it nor says it again. That holds when no snapshot
    sized it before its close-only fill, which a later snapshot still holds."""
    if case == "unsized":
        # The account's first date does not hold T, so the gap between its book and
        # its fills moves and seeds nothing: T's close is a close-only fill.
        add_snapshot(conn, "OTHER", position=10, symbol="OTHER", asset="STK",
                     date="2026-09-01")
        add_snapshot(conn, "T", position=150, symbol="TSLA", asset="STK", date="2026-10-05")
    else:
        for day in ("2026-09-01", "2026-09-29"):
            add_snapshot(conn, "T", position=150, symbol="TSLA", asset="STK", date=day)
    if case != "snapshot-only":
        add_trade(conn, "1", conid="T", symbol="TSLA", asset="STK", open_close="C",
                  qty=-40, date="2026-10-02", realized=50.0)
    data = history_data(conn, [build_history(conn, asset_category="STK")],
                        today=datetime.date(2026, 10, 3))
    said = " ".join(render_history(data, remedy=None, again="optjournal history").split())
    assert said.count("opened before the earliest archived statement") == 1, said
    assert (data["partial_record"], data["snapshot_decided"]) == (0, 0)


def test_the_history_note_credits_no_snapshot_where_the_journal_holds_none(conn):
    """A close with nothing on record before it, in a journal with no position
    snapshot at all: no snapshot decided it, so the note names none."""
    add_trade(conn, "1", conid="U", symbol="U", asset="STK", open_close="C",
              qty=-5, date="2026-10-02", realized=5.0)
    data = history_data(conn, [build_history(conn, asset_category="STK")],
                        today=datetime.date(2026, 10, 3))
    assert (data["snapshot_date"], data["snapshot_decided"]) == (None, 0)
    assert _history_note(conn) == (
        "1 closed episode(s) opened before the earliest archived statement, so entry "
        "price and holding period are unknown.")


def test_only_its_own_accounts_book_decides_an_episode(conn):
    """The same close in an account with no snapshot, while another account's book
    is on record: that book holds only its own account's positions, so no book
    decided this close, and the note credits none with it."""
    add_snapshot(conn, "X9", position=10, symbol="X9", asset="STK", account_id="U2")
    add_trade(conn, "1", conid="U", symbol="U", asset="STK", open_close="C",
              qty=-5, date="2026-10-02", realized=5.0)
    report = build_history(conn, asset_category="STK")
    assert [e.status for e in report.closed] == ["CLOSED"]
    assert report.snapshot_decided == 0
    assert _history_note(conn) == (
        "1 closed episode(s) opened before the earliest archived statement, so entry "
        "price and holding period are unknown.")


def _history_lines(tmp_path, n: int) -> int:
    """Lines `history` runs to build the history of `n` traded contracts in an
    account with `n` snapshot dates, every one of them decided on the first date
    by the pre-archive walk (`_pre_archive`)."""
    import sys

    from optjournal import history

    conn = connect_migrated(tmp_path / f"walk{n}.db")
    add_statement(conn, from_date="2026-01-01")
    for day in range(1, n + 1):
        add_snapshot(conn, "HELD", position=1, date=f"2026-07-{day:02d}")
    for c in range(n):
        add_trade(conn, str(c), conid=f"C{c}", date="2026-09-30")
    count = 0

    def local(frame, event, arg):
        nonlocal count
        count += event == "line"
        return local

    sys.settrace(lambda frame, event, arg:
                 local if frame.f_code.co_filename == history.__file__ else None)
    try:
        assert not any(ep.verdict is Verdict.SEEDED
                       for ep in build_history(conn, asset_category="OPT").episodes)
    finally:
        sys.settrace(None)
    return count


def test_the_pre_archive_walk_stops_once_its_answer_is_settled(tmp_path):
    """The first snapshot date already decides almost every contract (a flat gap
    seeds nothing), so a walk of every date of its account for every contract
    with fills grows as contracts times dates, twice per `/api/state`. Counted in
    lines run rather than timed, which a loaded machine cannot make flaky.
    Tripling both contracts and dates must grow the work less than fourfold,
    where walking every date grows it with their product."""
    small, large = _history_lines(tmp_path, 20), _history_lines(tmp_path, 60)
    assert large < 4 * small, (small, large)


# --- a bare close past flat -----------------------------------------------------


def test_a_plain_close_past_flat_takes_the_position_flat(conn):
    """Held 1 before the archive, buy 1, sell 2 marked `C`, and no snapshot at all.

    Only IBKR's `C;O` opens anything. A bare `C` closes only, so a quantity past
    flat says the position was larger than the archive saw (one more share held
    before it, or transferred in), and the position is flat. Split at zero like a
    reversal, it would leave a phantom -1 short OPEN carrying 400 of premium
    nothing sold."""
    add_trade(conn, "1", open_close="O", qty=1, price=2.0, date="2026-09-02")
    add_trade(conn, "2", open_close="C", qty=-2, price=4.0, date="2026-09-20",
              realized=398.0)
    (ep,) = build_history(conn, asset_category="OPT").episodes
    assert (ep.status, ep.net_qty, ep.realized_pnl.native) == ("CLOSED", 0, 398.0)
    assert episode_data(ep)["record"] == "entry missing"
    assert ep.contracts == 2, "it closed 2, so it held 2"
    assert ep.proceeds.native == pytest.approx(-200.0 + 800.0), (
        "the whole sale, not the half a split at zero would have left here")


def test_a_bare_close_past_flat_held_everything_it_found_the_whole_time(conn):
    """Held 2 before the archive (nothing says so), buy 5, sell 3, then sell 4
    marked `C`. The walk sees 5, then 2, and the overshoot shows the 2 it never saw
    were held all along, so the position was 7, then 4. Its entry predates the
    archive, so it has no opening date. Dated by the add-on, a 0DTE add-on to an
    older holding would read as a 0DTE trade."""
    add_trade(conn, "1", open_close="O", qty=5, date="2026-09-02")
    add_trade(conn, "2", open_close="C", qty=-3, date="2026-09-05", realized=30.0)
    add_trade(conn, "3", open_close="C", qty=-4, date="2026-09-09", realized=40.0)
    (ep,) = build_history(conn, asset_category="OPT").episodes
    assert (ep.status, ep.net_qty, ep.contracts) == ("CLOSED", 0, 7)
    assert (ep.opened_at, ep.holding_days) == (None, None)


def test_a_bare_close_past_flat_counts_the_unseen_holding_once(conn):
    """The overshoot is larger than anything the walk saw: held 3 before the
    archive, buy 1, sell 4. The walk's own reading after the sale, 3 the wrong
    side of flat, is the unseen holding and not a second one: 4 held at most."""
    add_trade(conn, "1", open_close="O", qty=1, date="2026-09-02")
    add_trade(conn, "2", open_close="C", qty=-4, date="2026-09-09", realized=40.0)
    (ep,) = build_history(conn, asset_category="OPT").episodes
    assert ep.contracts == 4


def test_a_bare_close_past_a_seeded_holding_adds_what_the_snapshot_missed(conn):
    """The snapshot said 2 were held before the first fill, and a sale of 5 marked
    `C` says 3 more were: 5 held, sold in one go."""
    add_trade(conn, "1", open_close="C", qty=-5, date="2026-09-10", realized=90.0)
    add_snapshot(conn, "C1", position=2, date="2026-09-01")
    (ep,) = build_history(conn, asset_category="OPT").episodes
    assert (ep.status, ep.contracts) == ("CLOSED", 5)


def test_a_bare_close_past_flat_does_not_absorb_a_later_re_entry(conn):
    """The episode the overshoot flattened is finished, so a later opening fill
    on the same contract starts a new one."""
    add_trade(conn, "1", open_close="O", qty=1, date="2026-09-02")
    add_trade(conn, "2", open_close="C", qty=-2, date="2026-09-20",
              realized=398.0)
    add_trade(conn, "3", open_close="O", qty=4, date="2026-09-25")
    report = build_history(conn, asset_category="OPT")
    assert [(e.status, e.net_qty) for e in report.episodes] == [
        ("CLOSED", 0), ("OPEN", 4)]


# ------------------------------------------------------------------------ 0DTE


def _ep(*, opened, closed=None, expiry) -> Episode:
    """A bare episode carrying only the dates `is_odte` reads."""
    nothing = Money(base=0.0, native=0.0, currency="USD")
    return Episode(
        conid="1", symbol="X", asset_category="OPT", currency="USD", account_id="U1",
        opened_at=opened, closed_at=closed, expiry=expiry,
        realized_pnl=nothing, commission=nothing, proceeds=nothing,
    )


def test_odte_is_not_the_same_question_as_a_zero_day_holding_period():
    """The distinction the demo data cannot make, so it is pinned here.

    Every closed episode in the synthetic statement agrees under either
    definition, since its one same-day round trip is also its one same-day expiry,
    so a `holding_days == 0` implementation would agree on it while being wrong
    about what 0DTE means.
    """
    # Opened and closed within one session, but the contract had 45 days left.
    day_trade = _ep(opened="2026-01-16 10:02:00", closed="2026-01-16 15:44:00",
                    expiry="2026-03-02")
    assert day_trade.holding_days == 0, "precondition: this is a same-day trade"
    assert day_trade.is_odte is False, "a 45-DTE day trade is not a 0DTE trade"

    # Opened on expiry day and held to the bell: 0DTE, same holding period.
    odte = _ep(opened="2026-01-16 10:02:00", closed="2026-01-16 15:44:00",
               expiry="2026-01-16")
    assert odte.holding_days == 0
    assert odte.is_odte is True

    # Opened on expiry day is enough on its own. The close date is irrelevant,
    # since a contract cannot outlive its expiry.
    assert _ep(opened="2026-01-16 10:02:00", expiry="2026-01-16").is_odte is True


def test_odte_survives_the_forms_the_two_dates_actually_arrive_in():
    """A string comparison would be False on every genuine 0DTE trade.

    `opened_at` carries a time of day and `expiry` does not, so
    `opened_at == expiry` is not merely fragile, it never matches.
    """
    odte = _ep(opened="2026-01-16 10:02:00", expiry="2026-01-16")
    assert odte.opened_at != odte.expiry, "precondition: raw forms differ"
    assert odte.is_odte is True

    assert _ep(opened="2026-01-16", expiry="2026-01-17").is_odte is False


def test_a_round_trip_with_no_expiry_or_no_known_open_is_not_0dte():
    """A stock has no DTE, and an open the archive does not date cannot be on
    its expiry day, so the 0DTE scope claims neither."""
    assert _ep(opened="2026-01-16 10:02:00", expiry=None).is_odte is False
    assert _ep(opened=None, expiry="2026-01-16").is_odte is False
    assert _ep(opened="not a date", expiry="2026-01-16").is_odte is False


# --------------------------------------------- the computed-P&L oracle
#
# `Episode.realized_pnl` comes from IBKR's `fifoPnlRealized`, which `history.py`'s
# docstring documents as already net of both legs' commission. A broker that does
# not supply a per-fill figure would force this journal to compute one, which it
# does not.
#
# What IS built is the measurement that computing one needs. The walk below is
# the journal's own lot-matching rule, `estimate.fifo_realized`, which prices a
# same-session close until IBKR's figure lands. Here it reconstructs realised
# P&L from the fills alone and compares it against the broker's own number
# wherever both exist. It gains a data point per closed position, so it
# accumulates the evidence.
#
# Two things it would catch, neither visible any other way:
#
# * The first PARTIAL close. A FULL liquidation (SIVE sold 1,800 against lots of
#   400 + 1,400) consumes every lot, and then FIFO, LIFO and specific-lot all
#   agree, so the arithmetic is verified and the lot-matching POLICY is not. The
#   SIVE sale carries IBKR's `SL` (specific-lot) note and FIFO still matches,
#   because on a full close the method is unobservable. A partial close is where
#   they diverge.
# * A change in the commission convention. The walk charges BOTH legs, per the
#   docstring's verified arithmetic, so a disagreement would appear as a fixed
#   offset rather than noise.
#
# If this fails, the failure IS the design input that computing P&L needs.


def _fifo_realized(rows: list[dict]) -> dict[str, float]:
    """Realised P&L per contract, from fills alone: each closing fill priced by
    the journal's lot-matching rule (`estimate.fifo_realized`), and summed.

    The model, verified against IBKR on SIVE to the cent:
    P&L = (exit - entry) x qty x multiplier, plus BOTH legs' commission share.
    IBKR states commission negative for a charge, so it ADDS. No open/close
    marker is passed, so a close is read from the position, and a fill that
    closes more than was held opens the rest.
    """
    from collections import defaultdict

    ledgers: dict[str, list[LedgerFill]] = defaultdict(list)
    for n, row in enumerate(rows):
        qty = float(row["quantity"])
        cash = (-qty * float(row["trade_price"]) * float(row["multiplier"] or 1.0)
                + float(row["ib_commission"] or 0.0))
        ledgers[str(row["conid"])].append(LedgerFill(str(n), qty, cash, None))
    return {key: sum(native for fill in ledger
                     if (native := fifo_realized(ledger, fill.trade_id)) is not None)
            for key, ledger in ledgers.items()}


#: The statements the oracles below read: the demo's, whose figures are derived
#: from its own fills, and the live archive's when `OPTJOURNAL_LIVE=1` asks.
CORPORA = [pytest.param([DEMO_STATEMENT], id="demo"),
           pytest.param(LIVE_STATEMENTS, id="live", marks=needs_live)]


@pytest.mark.parametrize("statements", CORPORA)
def test_computed_fifo_pnl_agrees_with_the_brokers_own_figure(tmp_path, statements):
    """Can this journal derive what IBKR reports? On the live archive the figure
    is IBKR's; on the demo it is `synthetic`'s own FIFO walk, so the journal's
    walk is held to one written apart from it.

    Asserted per contract AND in total, because a compensating pair of errors
    would pass a total-only check. Tolerance is a cent, because both sides are
    floats over six-figure notionals, and IBKR itself rounds its published figure
    (68683.68 against a computed 68683.68001).

    Only a PARTIAL close of a position held in two or more lots says anything
    about the METHOD, so with none on record the test ends in a skip rather than
    a pass. A full liquidation consumes every lot, and a partial close of one lot
    has one lot to take from, so FIFO, LIFO and specific-lot all produce the same
    basis. A sale closed
    by SPECIFIC-LOT selection (`notes="SL"`) that is a full liquidation still
    matches a FIFO walk to the cent, exactly the false reassurance this guards
    against.
    """
    conn = connect_migrated(tmp_path / "fifo.db")
    for path in statements:
        ingest_file(conn, path)

    rows = [dict(r) for r in conn.execute(
        "SELECT conid, symbol, quantity, trade_price, multiplier, ib_commission,"
        " fifo_pnl_realized, notes FROM trades WHERE asset_category IN ('OPT','STK')"
        " ORDER BY COALESCE(date_time, trade_date), trade_id"
    )]
    assert rows, "the archive should hold option and stock fills"

    computed = _fifo_realized(rows)
    reported: dict[str, float] = {}
    for row in rows:
        key = str(row["conid"])
        reported[key] = reported.get(key, 0.0) + float(row["fifo_pnl_realized"] or 0.0)

    closed = {k: v for k, v in reported.items() if abs(v) > 1e-9}
    assert closed, (
        "no contract in the archive reports a realised P&L, so this proves "
        "nothing -- the oracle needs at least one closed position"
    )

    for key, broker_pnl in sorted(closed.items()):
        ours = computed.get(key, 0.0)
        symbol = next(r["symbol"] for r in rows if str(r["conid"]) == key)
        assert ours == pytest.approx(broker_pnl, abs=0.01), (
            f"{symbol}: computed {ours:.4f} against IBKR's {broker_pnl:.4f}. "
            f"Either the FIFO walk is wrong, or IBKR used a different "
            f"lot-matching method (a PARTIAL close would do it) or a different "
            f"commission convention, which a computed P&L standing in for IBKR's "
            f"would have to follow."
        )

    assert sum(computed.values()) == pytest.approx(sum(reported.values()), abs=0.01)

    # And the part that stops a green run from reading as more than it is.
    if not _lots_chosen(rows):
        pytest.skip(
            "no close in the archive took part of a position held in two or more "
            "lots, so this agreement says nothing about lot-matching METHOD -- "
            "FIFO, LIFO and specific-lot all give the same basis when every lot "
            "is consumed or there is only one. Skipped rather than passed on "
            "purpose: a green tick here would read as 'specific-lot handled'. The "
            "first such close makes this test meaningful, and it is the case "
            "that decides whether a computed P&L could replace IBKR's for a "
            "broker that states none."
        )


def _lots_chosen(rows: list[dict]) -> set[str]:
    """Contracts with a close that took part of a position held in two or more
    lots, without reaching flat.

    The only case where lot-matching method is OBSERVABLE: which lots it takes
    is the method. Computed from the running position rather than from
    `open_close`, so a mislabelled fill cannot hide one. Until the first such
    close every lot it holds is known whatever the method, since a full close
    takes them all and a partial one of a single lot takes from that lot.
    """
    lots: dict[str, list[float]] = {}
    chosen: set[str] = set()
    for row in rows:
        key, qty = str(row["conid"]), float(row["quantity"])
        held = lots.setdefault(key, [])
        if not held or (held[0] > 0) == (qty > 0):
            held.append(qty)                       # an open, or one more lot
        elif abs(qty) < abs(sum(held)) - 1e-9:     # part of the position
            if len(held) > 1:
                chosen.add(key)
            held[0] += qty
        else:                                      # flat, or flipped into one new lot
            rest = sum(held) + qty
            lots[key] = [rest] if abs(rest) > 1e-9 else []
    return chosen


def test_the_option_book_lists_by_expiry_then_strike(conn):
    """Two expiries and two strikes, and a put and a call on one expiry and strike."""
    for conid, expiry, strike, put_call in (
        ("C2-110", "20261218", 110.0, "C"), ("P1-110", "20261120", 110.0, "P"),
        ("C1-110", "20261120", 110.0, "C"), ("C1-90", "20261120", 90.0, "C"),
        ("C2-90", "20261218", 90.0, "C"),
    ):
        add_snapshot(conn, conid, position=1)
        conn.execute("UPDATE position_snapshots SET expiry = ?, strike = ?, put_call = ?"
                     " WHERE conid = ?", (expiry, strike, put_call, conid))
    book = option_book(conn)
    assert [(p.expiry, p.strike) for p in book] == [
        ("20261120", 90.0), ("20261120", 110.0), ("20261120", 110.0),
        ("20261218", 90.0), ("20261218", 110.0)]
    assert {p.conid for p in book[1:3]} == {"P1-110", "C1-110"}


def test_the_held_options_are_read_across_accounts_at_each_ones_own_book(conn):
    """Four accounts at once: U1 sold its options and holds stock, U2's statements
    lag and it still holds its option, U3 sold everything and its NAV says so, and
    U4 sold its options with the stock untracked, so only its NAV says the option
    book is flat, while it still prices the stock."""
    for account in ("U2", "U3", "U4"):
        add_statement(conn, source_file=f"{account}.xml", account_id=account)
    add_snapshot(conn, "A1", position=1, date="2026-09-01")
    add_snapshot(conn, "S1", position=5, date="2026-09-16", asset="STK", symbol="S1")
    add_snapshot(conn, "B1", position=-1, date="2026-09-01", account_id="U2",
                 source_file="U2.xml")
    add_snapshot(conn, "C1", position=2, date="2026-09-01", account_id="U3",
                 source_file="U3.xml")
    add_nav(conn, "2026-09-16", stock=0, options=0, account_id="U3")
    add_snapshot(conn, "D1", position=1, date="2026-09-01", account_id="U4",
                 source_file="U4.xml")
    add_nav(conn, "2026-09-16", stock=5000, options=0, account_id="U4")
    assert {snapshot.conid for snapshot in book(conn, "OPT", held=True)} == {"B1"}
