"""The P&L figures and what they are read beside, for the rules the payload does
not pin: the scoreboard, the cohorts and the ranking (`stats`), the FX quotes
(`stored.fx_quotes`), and the cards, events and calendar days a reversal or a split
order is drawn in (`strategies`), each at its own interface or through
`build_state`.

The cases are mostly a `None` against a zero or a filter boundary: the shapes that
survive a refactor because a payload still parses and a page still renders, while
the number quietly stops meaning what it says.
"""

from __future__ import annotations

import sqlite3
from datetime import date

import pytest
from conftest import add_statement, connect_migrated, journal_of, journal_path

from optjournal.cards import Books
from optjournal.cli import main
from optjournal.costs import build_costs
from optjournal.history import build_history
from optjournal.money import Money
from optjournal.scope import EVERYTHING, FillScope
from optjournal.scope import costs as costs_scope
from optjournal.stats import month_stats, odte_cohorts, open_book, stats_data
from optjournal.stored import fx_quotes


@pytest.fixture()
def conn(tmp_path) -> sqlite3.Connection:
    """An empty migrated journal with the statement row other rows hang off."""
    c = connect_migrated(tmp_path / "stats.db")
    add_statement(c)
    return c


def _trade(
    conn: sqlite3.Connection,
    *,
    trade_id: str,
    currency: str,
    rate: float,
    day: str = "2026-03-02",
    category: str = "OPT",
    estimated: int = 0,
) -> None:
    """One fill. An OPT one puts its currency in the offerable set, and any one
    carries IBKR's rate for its trade date unless `estimated` marks it ours."""
    conn.execute(
        "INSERT INTO trades (broker, trade_id, ib_exec_id, transaction_id,"
        " account_id, trade_date, asset_category, symbol, quantity, currency,"
        " fx_rate_to_base, fx_rate_estimated, raw, source_file, first_seen_at)"
        " VALUES ('IBKR',?,?,?,'U1',?,?,'SPY',1,?,?,?,'{}',"
        "'t.xml','2026-03-02T00:00:00Z')",
        (trade_id, trade_id, trade_id, day, category, currency, rate, estimated),
    )
    conn.commit()


def _snapshot(
    conn: sqlite3.Connection, *, currency: str, rate: float, day: str
) -> None:
    """One position-snapshot row on `day`."""
    conn.execute(
        "INSERT INTO position_snapshots (account_id, conid, symbol,"
        " asset_category, currency, fx_rate_to_base, report_date, position,"
        " raw, source_file, ingested_at)"
        " VALUES ('U1',?,?,'OPT',?,?,?,1,'{}','t.xml','2026-03-02T00:00:00Z')",
        (f"c{currency}{day}", f"S{currency}", currency, rate, day),
    )
    conn.commit()


def _quoted(conn: sqlite3.Connection) -> list[tuple[str, float, str, str]]:
    return [(q["code"], q["per_base"], q["as_of"], q["source"])
            for q in fx_quotes(conn, "EUR")]


def test_a_rate_of_zero_is_refused_rather_than_dividing(conn):
    """The arithmetic trap in `fx_quotes`.

    The stored rate is native -> base and the quote is its RECIPROCAL, so a rate
    of zero is not merely a bad datum. It is a ZeroDivisionError on a page load.
    The query filters `> 0` for that reason, and no payload test sees the filter
    because no real row carries a zero rate.

    A negative rate is refused on the same clause. It would not raise; it would
    quote a currency at a negative rate and render every restated total with the
    sign flipped, which is the worse outcome of the two because it looks like a
    number.
    """
    _trade(conn, trade_id="t1", currency="USD", rate=0.0)
    _snapshot(conn, currency="USD", rate=0.0, day="2026-03-02")

    assert fx_quotes(conn, "EUR") == [], (
        "a zero rate reached the reciprocal; the > 0 clause is what stops a "
        "page load dividing by it"
    )

    _snapshot(conn, currency="USD", rate=-0.88, day="2026-03-03")
    assert fx_quotes(conn, "EUR") == [], "a negative rate would flip every total"

    # And the same currency quotes normally once a real rate arrives, so the
    # filter is rejecting the ROW rather than blocking the currency.
    _snapshot(conn, currency="USD", rate=0.88, day="2026-03-04")
    assert [q["code"] for q in fx_quotes(conn, "EUR")] == ["USD"]


def test_the_base_currency_is_never_offered_as_an_alternative(conn):
    """A quote converts base into something ELSE; base into base is 1.0.

    Offering it puts a no-op entry in the page's currency toggle, which reads as
    a restatement the reader can choose and produces the identical figures. The
    guard is one clause in a loop, and no payload test covers it because the real
    journal's base currency has no snapshot row of its own.
    """
    _trade(conn, trade_id="t1", currency="EUR", rate=1.0)
    _trade(conn, trade_id="t2", currency="USD", rate=0.88)
    _snapshot(conn, currency="EUR", rate=1.0, day="2026-03-02")
    _snapshot(conn, currency="USD", rate=0.88, day="2026-03-02")

    codes = [q["code"] for q in fx_quotes(conn, "EUR")]
    assert codes == ["USD"], "the base currency offered to convert into itself"


def test_without_a_snapshot_the_newest_fill_states_the_rate(conn):
    """A EUR account trading USD options may have no snapshot row with a USD rate.

    Its Flex query may have no Open Positions section, or it held nothing in USD
    on a statement date. Every fill still carries the rate IBKR converted it at,
    and the newest one is as much IBKR's own as a snapshot's. Inserted newest
    first, so "the last row read wins" fails here.
    """
    _trade(conn, trade_id="t2", currency="USD", rate=0.88, day="2026-03-05")
    _trade(conn, trade_id="t1", currency="USD", rate=0.86, day="2026-03-02")

    assert _quoted(conn) == [("USD", 1.0 / 0.88, "2026-03-05", "trade")]


def test_the_newest_rate_wins_whichever_source_states_it(conn):
    """A snapshot and a fill compare by day, the newest winning. On the same day
    the snapshot wins, because it is the rate IBKR valued the positions at.
    """
    _trade(conn, trade_id="t1", currency="USD", rate=0.86, day="2026-03-02")
    _snapshot(conn, currency="USD", rate=0.87, day="2026-03-04")
    assert _quoted(conn) == [
        ("USD", 1.0 / 0.87, "2026-03-04", "position snapshot")
    ], "a newer snapshot lost to an older fill"

    _trade(conn, trade_id="t2", currency="USD", rate=0.88, day="2026-03-05")
    assert _quoted(conn) == [
        ("USD", 1.0 / 0.88, "2026-03-05", "trade")
    ], "an older snapshot outranked a newer fill"

    _snapshot(conn, currency="USD", rate=0.89, day="2026-03-05")
    assert _quoted(conn) == [
        ("USD", 1.0 / 0.89, "2026-03-05", "position snapshot")
    ], "on the same day the snapshot did not win"


def test_a_same_session_confirm_rate_is_not_ibkrs_and_is_skipped(conn):
    """A Trade Confirmation carries no FX rate, so its fill is converted at a live
    quote this journal fetched and marked `fx_rate_estimated`. Offering that as
    the display rate would label our number as IBKR's."""
    _trade(conn, trade_id="t1", currency="USD", rate=0.86, day="2026-03-02")
    _trade(conn, trade_id="c1", currency="USD", rate=0.95, day="2026-03-03",
           estimated=1)
    assert _quoted(conn) == [("USD", 1.0 / 0.86, "2026-03-02", "trade")]

    conn.execute("DELETE FROM trades WHERE trade_id = 't1'")
    assert fx_quotes(conn, "EUR") == [], "an estimate alone is not IBKR's rate"


def test_a_currency_only_stocks_trade_in_is_still_not_offered(conn):
    """Any fill may state the rate, but option fills still define the set. SEK
    has a rate from a stock fill and is still noise in an options journal."""
    _trade(conn, trade_id="t1", currency="USD", rate=0.88)
    _trade(conn, trade_id="s1", currency="SEK", rate=0.085, category="STK")
    assert [q["code"] for q in fx_quotes(conn, "EUR")] == ["USD"]


def _fill(conn: sqlite3.Connection, trade_id: str, *, conid: str, day: str,
          expiry: str, qty: int, open_close: str, realized: float = 0.0) -> None:
    """One option fill, its own order, at a 1.0 rate."""
    conn.execute(
        "INSERT INTO trades (trade_id, ib_exec_id, transaction_id, ib_order_id,"
        " account_id, trade_date, date_time, asset_category, symbol, conid,"
        " underlying_symbol, put_call, strike, expiry, open_close, quantity,"
        " trade_price, currency, fx_rate_to_base, proceeds, proceeds_base,"
        " ib_commission, ib_commission_base, fifo_pnl_realized,"
        " fifo_pnl_realized_base, raw, source_file, first_seen_at)"
        " VALUES (?,?,?,?,'U1',?,?,'OPT',?,?,'SPY','P',500,?,?,?,1.0,'USD',1.0,"
        " ?,?,-1.0,-1.0,?,?,'{}','t.xml','now')",
        (trade_id, trade_id, trade_id, f"o{trade_id}", day, f"{day} 10:00:00",
         f"SPY {conid}", conid, expiry, open_close, qty, -qty * 100.0, -qty * 100.0,
         realized, realized),
    )


@pytest.fixture()
def book(conn) -> sqlite3.Connection:
    """A 0DTE round trip that won, a put closed for a profit, and a put sold two
    and bought back one at a loss, so its position is still open."""
    _fill(conn, "z1", conid="Z", day="2026-03-02", expiry="2026-03-02", qty=-1,
          open_close="O")
    _fill(conn, "z2", conid="Z", day="2026-03-02", expiry="2026-03-02", qty=1,
          open_close="C", realized=50.0)
    _fill(conn, "q1", conid="Q", day="2026-03-02", expiry="2026-04-17", qty=-1,
          open_close="O")
    _fill(conn, "q2", conid="Q", day="2026-03-04", expiry="2026-04-17", qty=1,
          open_close="C", realized=30.0)
    _fill(conn, "p1", conid="P", day="2026-03-02", expiry="2026-04-17", qty=-2,
          open_close="O")
    _fill(conn, "p2", conid="P", day="2026-03-05", expiry="2026-04-17", qty=1,
          open_close="C", realized=-100.0)
    conn.commit()
    return conn


def test_the_0dte_cohorts_add_up_to_the_dashboard_and_keep_a_partial_close(book):
    """Both sides count closes by the Dashboard's rule. Summing closed round trips
    would leave out a buyback on a position still open, which the Dashboard
    counts."""
    odte, rest = odte_cohorts(book, build_history(book, asset_category="OPT"))
    everything = month_stats(book, None)
    assert (odte.closes, odte.wins, odte.losses, odte.net_pnl.base) == (1, 1, 0, 50.0)
    assert (rest.closes, rest.wins, rest.losses, rest.net_pnl.base) == (2, 1, 1, -70.0)
    for figure in ("closes", "wins", "losses", "total_trades"):
        assert getattr(odte, figure) + getattr(rest, figure) == getattr(everything, figure)
    assert odte.net_pnl.base + rest.net_pnl.base == pytest.approx(everything.net_pnl.base)


def test_the_history_scoreboard_is_the_dashboards(book, tmp_path, capsys):
    """`optjournal history` totals closes, not closed rows, so the open put's
    buyback is in its total and its loss in the count."""
    assert main(["history", "--db", str(tmp_path / "stats.db")]) == 0
    out = capsys.readouterr().out
    assert "All time, as on the Dashboard" in out
    assert "closes 3, won 2, lost 1" in out
    assert "-20.00" in out, out


def test_a_period_with_no_wins_reports_no_average_win_not_a_zero(conn):
    """`avg_win` and `avg_loss` are None until a period has a win or a loss to
    average, and a month with no closed round trip is ordinary in this journal.
    A zero payload there reads as "the average win was $0.00", which invites the
    conclusion that trades closed flat rather than that none closed at all.
    """
    _fill(conn, "p1", conid="P", day="2026-03-02", expiry="2026-04-17", qty=-1,
          open_close="O")
    _fill(conn, "p2", conid="P", day="2026-03-05", expiry="2026-04-17", qty=1,
          open_close="C", realized=-100.0)
    conn.commit()

    lost = stats_data(month_stats(conn, "2026-03"))
    assert lost["avg_win"] is None and lost["largest_win"] is None, (
        "a zero payload claims an average over trades that do not exist"
    )
    assert lost["avg_loss"] == {"base": -100.0, "native": -100.0, "ccy": "USD"}

    # The two figures derived from the same populations follow the same rule:
    # nothing closed, no average outcome; nothing lost, no profit factor, whose
    # ratio would be infinite, and a big finite number would read as a
    # measurement. The keys are PRESENT and null rather than absent: the page
    # tests for a null value, never for a missing property.
    empty = stats_data(month_stats(conn, "2026-04"))
    for key in ("avg_win", "avg_loss", "avg_pnl", "profit_factor"):
        assert key in empty and empty[key] is None, key


def test_the_curve_and_each_months_grid_are_totalled_from_the_fills(conn):
    """The page prints the running total and each month's tally it is sent: the
    as-charged amount where one currency holds all, and a day green or red by
    the scoreboard's rule."""
    for trade_id, day, realized in (("a", "2026-03-02", 100.0), ("b", "2026-03-03", -30.0),
                                    ("c", "2026-04-01", 50.0)):
        _fill(conn, trade_id, conid=trade_id, day=day, expiry="2026-06-19", qty=1,
              open_close="C", realized=realized)
    sent = stats_data(month_stats(conn, None))
    def usd(amount: float) -> dict:
        return {"base": amount, "native": amount, "ccy": "USD"}

    assert [(d["cumulative"], d["green"], d["red"]) for d in sent["days"]] == [
        (usd(100.0), True, False), (usd(70.0), False, True), (usd(120.0), True, False)]
    assert sent["months"] == {
        "2026-03": {"realized": usd(70.0), "green_days": 1, "red_days": 1},
        "2026-04": {"realized": usd(50.0), "green_days": 1, "red_days": 0}}


def _leg(
    conn: sqlite3.Connection,
    *,
    conid: str,
    order_id: str,
    at: str,
    qty: int,
    proceeds: float,
    pnl: float | None,
    put_call: str = "P",
    open_close: str | None = None,
    notes: str | None = None,
    expiry: str = "2026-04-17",
) -> None:
    """One OPT fill on `conid`, enough for `build_history` to fold into episodes.

    `fifo_pnl_realized` is IBKR's own figure and only the closing fill carries
    one, which is the shape the real statement has: an opening sale realises
    nothing.
    """
    trade_id = f"{conid}-{at}-{qty}"
    conn.execute(
        "INSERT INTO trades (broker, trade_id, ib_exec_id, transaction_id,"
        " ib_order_id, account_id, trade_date, date_time, asset_category,"
        " symbol, conid, underlying_symbol, put_call, strike, expiry,"
        " multiplier, buy_sell, open_close, notes, quantity, trade_price, currency,"
        " fx_rate_to_base, proceeds, proceeds_base, ib_commission,"
        " ib_commission_base, fifo_pnl_realized, fifo_pnl_realized_base,"
        " raw, source_file, first_seen_at)"
        " VALUES ('IBKR',?,?,?,?,'U1',?,?,'OPT',?,?,'SPY',?,500,?,"
        "100,?,?,?,?,?,'USD',1.0,?,?,-1.0,-1.0,?,?,'{}','t.xml',"
        "'2026-03-02T00:00:00Z')",
        (trade_id, trade_id, trade_id, order_id, at[:10], at,
         f"SPY  {put_call}{conid}", conid, put_call, expiry,
         "SELL" if qty < 0 else "BUY",
         open_close or ("O" if pnl is None else "C"), notes,
         qty, abs(proceeds) / (abs(qty) * 100),
         proceeds, proceeds, pnl, pnl),
    )
    conn.commit()


def _strangle(conn: sqlite3.Connection) -> None:
    """A strangle sold and bought back: one position, two contracts, split
    outcomes.

    Two conids on separate order ids filled in the SAME SECOND, which is how
    every real multi-leg event in this journal arrives (see `campaigns.py`). The
    put wins 400 and the call loses 100, so the position nets +300 while its legs
    disagree.
    """
    _leg(conn, conid="1", order_id="10", at="2026-03-02 15:00:00",
         qty=-1, proceeds=500.0, pnl=None, put_call="P")
    _leg(conn, conid="2", order_id="11", at="2026-03-02 15:00:00",
         qty=-1, proceeds=300.0, pnl=None, put_call="C")
    _leg(conn, conid="1", order_id="12", at="2026-03-09 15:00:00",
         qty=1, proceeds=-100.0, pnl=400.0, put_call="P")
    _leg(conn, conid="2", order_id="13", at="2026-03-09 15:00:00",
         qty=1, proceeds=-400.0, pnl=-100.0, put_call="C")


def test_a_strangle_scores_each_leg_as_its_own_outcome(conn):
    """The scoreboard counts closes, the money's own unit.

    A strangle is one position made of two contracts whose outcomes disagree, so
    it scores a win and a loss, which is what a broker trade log shows. The
    count and the money read the same two closes.
    """
    _strangle(conn)
    s = month_stats(conn, "2026-03")

    assert (s.wins, s.losses) == (1, 1), "the call leg is its own loss"
    assert s.closes == 2
    assert s.net_pnl.base == 300.0
    assert s.commissions.base == 4.0
    assert s.total_trades == 4


def test_a_closed_leg_is_decided_while_its_partner_is_still_open(conn):
    """A close is an outcome the day it fills, whatever its position does.

    The put is bought back and the call stays open, so the put's +400 is both in
    Net P&L and a win, and nothing about the open call holds either back.
    """
    _leg(conn, conid="1", order_id="10", at="2026-03-02 15:00:00",
         qty=-1, proceeds=500.0, pnl=None, put_call="P")
    _leg(conn, conid="2", order_id="11", at="2026-03-02 15:00:00",
         qty=-1, proceeds=300.0, pnl=None, put_call="C")
    _leg(conn, conid="1", order_id="12", at="2026-03-09 15:00:00",
         qty=1, proceeds=-100.0, pnl=400.0, put_call="P")

    s = month_stats(conn, "2026-03")
    assert s.net_pnl.base == 400.0
    assert (s.wins, s.losses, s.closes) == (1, 0, 1), (
        "the close is a finished outcome on its own terms"
    )
    assert open_book(Books(conn)["OPT"], EVERYTHING).episodes == 1


def test_buying_back_part_of_a_contract_is_one_loss_on_its_day(conn):
    """Four puts sold, then 2 bought back at a loss in one order that fills as two
    executions, the real QCOM buyback of 2026-10-08. IBKR books the loss that day,
    in October's P&L, while the contract stays open. One order on one contract is
    one close, so it is one loss, on its day, and the other 2 puts stay open."""
    _leg(conn, conid="1", order_id="10", at="2026-09-14 12:51:29", qty=-4,
         proceeds=2000.0, pnl=None)
    _leg(conn, conid="1", order_id="11", at="2026-10-08 11:56:10", qty=1,
         proceeds=-1030.0, pnl=-530.60)
    _leg(conn, conid="1", order_id="11", at="2026-10-08 11:56:11", qty=1,
         proceeds=-1030.0, pnl=-530.14)

    s = month_stats(conn, "2026-10")
    assert (s.closes, s.wins, s.losses) == (1, 0, 1), "two fills of one order"
    assert s.largest_loss.base == pytest.approx(-1060.74)
    assert s.avg_pnl.base * s.closes == pytest.approx(s.net_pnl.base)
    assert open_book(Books(conn)["OPT"], EVERYTHING).episodes == 1, (
        "the other 2 puts are still held")
    assert [(d.day, d.trades) for d in s.days] == [("2026-10-08", 2)]


def test_a_contract_closed_by_two_orders_is_two_closes(conn):
    """Two decisions on one contract on one day, each its own win or loss."""
    _leg(conn, conid="1", order_id="10", at="2026-03-02 10:00:00", qty=-2,
         proceeds=600.0, pnl=None)
    _leg(conn, conid="1", order_id="11", at="2026-03-09 10:00:00", qty=1,
         proceeds=-100.0, pnl=200.0)
    _leg(conn, conid="1", order_id="12", at="2026-03-09 15:00:00", qty=1,
         proceeds=-400.0, pnl=-100.0)

    s = month_stats(conn, "2026-03")
    assert (s.closes, s.wins, s.losses) == (2, 1, 1)
    assert (s.largest_win.base, s.largest_loss.base) == (200.0, -100.0)


def test_two_closes_the_statement_gave_no_order_id_are_two_closes(conn):
    """A fill with no order id is an order of its own (`fills.order_of`), so two of
    them closing one contract on one day are two decisions, scored and ranked as
    two, as the orders count them."""
    _leg(conn, conid="1", order_id="10", at="2026-03-02 10:00:00", qty=-2,
         proceeds=600.0, pnl=None)
    _leg(conn, conid="1", order_id="11", at="2026-03-09 10:00:00", qty=1,
         proceeds=-100.0, pnl=200.0)
    _leg(conn, conid="1", order_id="12", at="2026-03-09 15:00:00", qty=1,
         proceeds=-400.0, pnl=-100.0)
    conn.execute("UPDATE trades SET ib_order_id = NULL WHERE ib_order_id != '10'")

    s = month_stats(conn, "2026-03")
    assert (s.orders, s.closes, s.wins, s.losses) == (3, 2, 1, 1)
    assert _ranking(conn, None)["best"]["decided"] == 2


def test_an_order_working_overnight_closes_once_on_each_day(conn):
    """A close is dated by the day IBKR books it, so one order filling across a
    month end scores in each month the money lands in, and every month's closes
    still sum to its Net P&L."""
    _leg(conn, conid="1", order_id="10", at="2026-09-02 10:00:00", qty=-2,
         proceeds=600.0, pnl=None)
    _leg(conn, conid="1", order_id="11", at="2026-09-30 15:59:00", qty=1,
         proceeds=-100.0, pnl=200.0)
    _leg(conn, conid="1", order_id="11", at="2026-10-01 09:31:00", qty=1,
         proceeds=-350.0, pnl=-50.0)

    for month, expected in (("2026-09", (1, 1, 0)), ("2026-10", (1, 0, 1))):
        s = month_stats(conn, month)
        assert (s.closes, s.wins, s.losses) == expected, month
        assert s.avg_pnl.base * s.closes == pytest.approx(s.net_pnl.base), month


def test_a_same_session_close_counts_once_ibkr_books_it(conn):
    """The CRM and META buybacks of 2026-10-12. A Trade Confirmation carries no
    realised P&L, so a put bought back this session has none until the next
    statement settles it. Until then it is undecided rather than a scratch, so
    the month's closes and the average over them leave it out. Net P&L, which it
    added nothing to, is unchanged. Once IBKR books it, it counts."""
    _leg(conn, conid="1", order_id="10", at="2026-10-01 10:00:00", qty=-1,
         proceeds=500.0, pnl=None)
    _leg(conn, conid="1", order_id="11", at="2026-10-05 10:00:00", qty=1,
         proceeds=-300.0, pnl=200.0)
    _leg(conn, conid="2", order_id="12", at="2026-10-02 10:00:00", qty=-1,
         proceeds=400.0, pnl=None)
    _leg(conn, conid="2", order_id="13", at="2026-10-12 09:37:01", qty=1,
         proceeds=-450.0, pnl=None, open_close="C")
    conn.execute("UPDATE trades SET source_kind = 'confirm' WHERE ib_order_id = '13'")

    s = month_stats(conn, "2026-10")
    assert (s.closes, s.wins, s.losses) == (1, 1, 0), "an unbooked close is not a scratch"
    assert (s.net_pnl.base, s.avg_pnl.base) == (200.0, 200.0)

    conn.execute("UPDATE trades SET source_kind = 'activity', fifo_pnl_realized = -52.0,"
                 " fifo_pnl_realized_base = -52.0 WHERE ib_order_id = '13'")
    s = month_stats(conn, "2026-10")
    assert (s.closes, s.wins, s.losses) == (2, 1, 1), "the settled buyback is a loss"
    assert (s.net_pnl.base, s.avg_pnl.base) == (148.0, 74.0)


def _drawn(conn: sqlite3.Connection) -> tuple[list[dict], list[dict], list[dict]]:
    """The orders, the Trades cards and the Calendar's events of `conn`'s options,
    as `/api/state` sends them."""
    from optjournal.stored import orders, orders_data
    from optjournal.strategies import calendar_events, event_data, lifecycle_data, position_groups

    book, placed = Books(conn)["OPT"], orders(conn, "OPT")
    return (orders_data(placed),
            [lifecycle_data(card, {}, today=date(2026, 10, 15))
             for card in position_groups(book.campaigns, placed, marks={})],
            [event_data(event) for event in calendar_events(book.campaigns, placed, book.fills)])


def _ranking(conn: sqlite3.Connection, period: str | None) -> dict:
    """`strategy_ranking` over the cards the Trades tab would draw for `conn`."""
    from optjournal.stats import strategy_ranking
    from optjournal.stored import orders
    from optjournal.strategies import fill_shapes, position_groups

    cards = position_groups(Books(conn)["OPT"].campaigns, orders(conn, "OPT"), marks={})
    return strategy_ranking(conn, period, shapes=fill_shapes(cards), asset_category="OPT",
                            scope=EVERYTHING)


def _september_put_and_october_call(conn: sqlite3.Connection) -> None:
    """A short put half bought back in September and the rest in October (the
    real GOOG shape), a second put sold in October and half bought
    back, still open, and a short call opened and closed in October."""
    _leg(conn, conid="1", order_id="10", at="2026-09-02 10:00:00", qty=-2,
         proceeds=1000.0, pnl=None, expiry="2026-11-20")
    _leg(conn, conid="1", order_id="11", at="2026-09-20 10:00:00", qty=1,
         proceeds=-200.0, pnl=300.0, expiry="2026-11-20")
    _leg(conn, conid="1", order_id="12", at="2026-10-05 10:00:00", qty=1,
         proceeds=-400.0, pnl=100.0, expiry="2026-11-20")
    _leg(conn, conid="3", order_id="30", at="2026-10-01 11:00:00", qty=-2,
         proceeds=600.0, pnl=None, expiry="2026-12-18")
    _leg(conn, conid="3", order_id="31", at="2026-10-09 10:00:00", qty=1,
         proceeds=-280.0, pnl=20.0, expiry="2026-12-18")
    _leg(conn, conid="2", order_id="20", at="2026-10-01 10:00:00", qty=-1,
         proceeds=300.0, pnl=None, put_call="C", expiry="2026-11-20")
    _leg(conn, conid="2", order_id="21", at="2026-10-08 10:00:00", qty=1,
         proceeds=-350.0, pnl=-50.0, put_call="C", expiry="2026-11-20")


def test_a_strategy_is_ranked_by_what_ibkr_booked_in_the_period(conn):
    """October ranks the puts by October's buybacks alone, as Net P&L counts them.

    Ranking each position by the month it closed would put September's +300 in
    October's Best Strategy tile, beside an October Net P&L that does not hold
    it, and leave out the put still open. Each strategy is the sum of its closes
    in the period, so the tiles sum to Net P&L.
    """
    _september_put_and_october_call(conn)

    october = _ranking(conn, "2026-10")
    assert (october["best"]["label"], october["best"]["pnl"]["base"],
            october["best"]["decided"]) == ("Short put", 120.0, 2)
    assert (october["worst"]["label"], october["worst"]["pnl"]["base"]) == \
        ("Short call", -50.0)
    assert october["best"]["pnl"]["base"] + october["worst"]["pnl"]["base"] == \
        month_stats(conn, "2026-10").net_pnl.base

    september = _ranking(conn, "2026-09")
    assert (september["best"]["label"], september["best"]["pnl"]["base"]) == \
        ("Short put", 300.0), "a close counts while its position is still open"
    assert september["worst"] is None, "one strategy is not also the worst"

    whole = _ranking(conn, None)
    assert (whole["best"]["pnl"]["base"], whole["best"]["decided"]) == (420.0, 3)


def test_a_fill_through_zero_ranks_under_the_position_it_closed(conn):
    """A buy of 2 against a short 1 (IBKR's `C;O`) closes the short put and opens
    a long one, still held. Its +200 is the closing half's, so it is the short
    put's, not the shape of the position it opened."""
    _leg(conn, conid="1", order_id="10", at="2026-09-02 10:00:00", qty=-1,
         proceeds=500.0, pnl=None)
    _leg(conn, conid="1", order_id="11", at="2026-09-10 10:00:00", qty=2,
         proceeds=-600.0, pnl=200.0, open_close="C;O")

    ranked = _ranking(conn, None)
    assert (ranked["best"]["label"], ranked["best"]["pnl"]["base"]) == ("Short put", 200.0)
    assert ranked["worst"] is None


def test_0dte_counts_the_half_of_a_reversal_its_position_holds(conn, tmp_path):
    """A long put opened on Monday is sold through zero on expiry day (`C;O`): the
    sale closes it for +300 and opens a short put, bought back that afternoon for
    -50. Only the short is 0DTE, so every block 0DTE narrows reads the sale's
    opening half, as the 0DTE card does, and none of the long put's +300."""
    from optjournal.config import Home
    from optjournal.state import ServeConfig, build_state

    _leg(conn, conid="1", order_id="10", at="2026-09-14 10:00:00", qty=1, proceeds=-200.0,
         pnl=None, expiry="2026-09-18")
    _leg(conn, conid="1", order_id="11", at="2026-09-18 10:00:00", qty=-2, proceeds=1000.0,
         pnl=300.0, open_close="C;O", expiry="2026-09-18")
    _leg(conn, conid="1", order_id="12", at="2026-09-18 15:00:00", qty=1, proceeds=-550.0,
         pnl=-50.0, expiry="2026-09-18")
    state = build_state(ServeConfig(Home(journal_path(conn), tmp_path / "raw"), query_id=None),
                        trade_type="odte", cost_scope=["0DTE"])

    stats, odte = state["stats"], state["odte"]
    assert [(c["label"], c["realized_pnl"]["base"]) for c in state["lifecycles"]] == [
        ("Short put", -50.0)]
    assert (stats["net_pnl"]["base"], stats["closes"], stats["best_strategy"]["pnl"]["base"],
            stats["worst_strategy"]) == (-50.0, 1, -50.0, None)
    assert [(e["label"], e["order_ids"]) for e in state["strategies"]] == [
        ("Short put close", ["12"]), ("Short put", ["11"])]
    assert state["broker_costs"]["totals"]["attributable"]["base"] == 1.5
    assert (odte["cohort"]["net_pnl"]["base"], odte["cohort"]["closes"],
            odte["rest"]["net_pnl"]["base"], odte["rest"]["closes"]) == (-50.0, 1, 300.0, 1)


def test_a_reversal_s_half_carries_its_share_of_the_taxes_as_of_the_commission(conn):
    """A sale through zero like the one above, of 3 against a long 1 and taxed
    3.00: the half 0DTE keeps is 2 of its 3 contracts, so it carries two thirds of
    the sale's taxes, as it carries two thirds of its commission."""
    _leg(conn, conid="1", order_id="10", at="2026-09-14 10:00:00", qty=1, proceeds=-200.0,
         pnl=None, expiry="2026-09-18")
    _leg(conn, conid="1", order_id="11", at="2026-09-18 10:00:00", qty=-3, proceeds=1500.0,
         pnl=300.0, open_close="C;O", expiry="2026-09-18")
    _leg(conn, conid="1", order_id="12", at="2026-09-18 15:00:00", qty=2, proceeds=-1100.0,
         pnl=-100.0, expiry="2026-09-18")
    conn.execute("UPDATE trades SET taxes = -3.0 WHERE ib_order_id = '11'")
    conn.commit()

    [options] = build_costs(conn, scope=costs_scope(["0DTE"], Books(conn).report)).by_category
    assert (options.fills, options.commission.base, options.taxes.base) == (
        2, pytest.approx(1 + 2 / 3), pytest.approx(2.0))


def test_0dte_keeps_the_whole_of_a_reversal_both_of_whose_positions_it_holds(conn, tmp_path):
    """A short put sold on expiry day is bought through zero that morning (`C;O`)
    for +300, and the long it opens is sold that afternoon for -50. Both positions
    opened on expiry day, so 0DTE reads the whole reversal, as everything does."""
    from optjournal.config import Home
    from optjournal.state import ServeConfig, build_state

    _leg(conn, conid="1", order_id="10", at="2026-09-18 10:00:00", qty=-1, proceeds=500.0,
         pnl=None, expiry="2026-09-18")
    _leg(conn, conid="1", order_id="11", at="2026-09-18 11:00:00", qty=2, proceeds=-400.0,
         pnl=300.0, open_close="C;O", expiry="2026-09-18")
    _leg(conn, conid="1", order_id="12", at="2026-09-18 15:00:00", qty=-1, proceeds=150.0,
         pnl=-50.0, expiry="2026-09-18")
    state = build_state(ServeConfig(Home(journal_path(conn), tmp_path / "raw"), query_id=None),
                        trade_type="odte", cost_scope=["0DTE"])

    stats, odte = state["stats"], state["odte"]
    assert (stats["net_pnl"]["base"], stats["closes"],
            state["broker_costs"]["totals"]["attributable"]["base"]) == (250.0, 2, 3.0)
    assert (odte["cohort"]["net_pnl"]["base"], odte["cohort"]["closes"],
            odte["rest"]["net_pnl"]["base"], odte["rest"]["closes"]) == (250.0, 2, 0.0, 0)


def test_0dte_says_a_same_session_reversal_it_keeps_half_of_whole(conn, tmp_path):
    """A long put held from before the archive, the first statement sizing it, is
    sold through zero on expiry day by a Trade Confirmation's fill (`C;O`) the
    journal could not price, opening a short put; a put on another expiry is sold
    the same session. 0DTE keeps the short alone. Its provisional sentence counts
    executions, as the statement settles them: the reversal it keeps half of, whose
    close has no P&L yet, and not the other put."""
    from test_history import add_snapshot

    from optjournal.config import Home
    from optjournal.state import ServeConfig, build_state

    add_snapshot(conn, "1", position=1, date="2026-09-17")
    _leg(conn, conid="1", order_id="11", at="2026-09-18 10:00:00", qty=-2, proceeds=1000.0,
         pnl=None, open_close="C;O", expiry="2026-09-18")
    _leg(conn, conid="2", order_id="20", at="2026-09-18 11:00:00", qty=-1, proceeds=300.0,
         pnl=None, expiry="2026-10-16")
    conn.execute("UPDATE trades SET source_kind = 'confirm' WHERE ib_order_id IN ('11', '20')")
    conn.commit()
    state = build_state(ServeConfig(Home(journal_path(conn), tmp_path / "raw"), query_id=None),
                        trade_type="odte")

    says = state["stats"]["same_session"]
    assert says["count"].startswith("1 same-session fill "), says
    assert "No realised P&L yet for 1 close," in says["means"], says


def test_nothing_closed_ranks_nothing(conn):
    _leg(conn, conid="1", order_id="10", at="2026-09-02 10:00:00", qty=-1,
         proceeds=500.0, pnl=None)
    assert _ranking(conn, None) == {"best": None, "worst": None}


def test_a_reversal_through_zero_scores_the_long_and_the_short_apart(conn):
    """Long 2 calls, one SELL 3 (`C;O`) realising +198 in September, the leftover
    short bought back in October for +149.

    Read as one opening sale, September would show no P&L and no outcome, and
    October one +347 win. The long finished in September, so September has its
    money and its win; the short is its own decision, decided in October.
    """
    _leg(conn, conid="1", order_id="10", at="2026-09-01 10:00:00",
         qty=2, proceeds=-200.0, pnl=None, put_call="C")
    _leg(conn, conid="1", order_id="11", at="2026-09-10 10:00:00",
         qty=-3, proceeds=600.0, pnl=198.0, put_call="C", open_close="C;O")
    _leg(conn, conid="1", order_id="12", at="2026-10-05 10:00:00",
         qty=1, proceeds=-50.0, pnl=149.0, put_call="C")
    september, october = (month_stats(conn, m) for m in ("2026-09", "2026-10"))
    assert (september.net_pnl.base, september.wins, september.closes) == (
        198.0, 1, 1)
    assert (october.net_pnl.base, october.wins, october.closes) == (
        149.0, 1, 1)


def test_a_spreads_legs_expiring_together_stay_one_event(conn):
    """A vertical opened as one decision expires as two IBKR orders at 16:20:00,
    and those ARE one event (one campaign), so the day detail still names the
    spread rather than two single legs."""
    _leg(conn, conid="1", order_id="1001", at="2026-09-01 10:00:00", qty=-1,
         proceeds=200.0, pnl=None, put_call="P")
    _leg(conn, conid="2", order_id="1002", at="2026-09-01 10:00:01", qty=1,
         proceeds=-80.0, pnl=None, put_call="P")
    _leg(conn, conid="1", order_id="9001", at="2026-10-16 16:20:00", qty=1,
         proceeds=0.0, pnl=199.0, put_call="P", notes="Ep")
    _leg(conn, conid="2", order_id="9002", at="2026-10-16 16:20:00", qty=-1,
         proceeds=0.0, pnl=-81.0, put_call="P", notes="Ep")
    _orders, _cards, events = _drawn(conn)
    assert sorted(e["order_ids"] for e in events) == [
        ["1001", "1002"], ["9001", "9002"]]


def test_a_reversal_order_is_drawn_in_both_positions_it_filled(conn):
    """Long 2, SELL 3 in one `C;O` fill, buy 1 back: the fill closes the long and
    opens a short, so its order belongs to BOTH campaigns.

    Drawn in a single card, the order would leave the short's card opening on the
    day it closed, labelling its opening event a close, and reading -100 of
    proceeds where the position took 150 in and paid 100 back, while the long's
    card would take the whole 450 of a sale only two thirds of which is its own. Each
    card carries its own half of the leg: the quantity it took, that half's own
    open/close marker, and the money divided the way `history._through_zero`
    divides it, since IBKR reports all the realised P&L on the closing half."""
    _leg(conn, conid="1", order_id="1001", at="2026-09-10 10:00:00", qty=2,
         proceeds=-200.0, pnl=None, open_close="O")
    _leg(conn, conid="1", order_id="1002", at="2026-09-15 10:00:00", qty=-3,
         proceeds=450.0, pnl=95.0, open_close="C;O")
    _leg(conn, conid="1", order_id="1003", at="2026-09-20 10:00:00", qty=1,
         proceeds=-100.0, pnl=40.0, open_close="C")
    _orders, cards, _events = _drawn(conn)
    got = {
        card["opened_at"]: (
            card["label"],
            [event["order_ids"] for event in card["events"]],
            round(_card_proceeds(card), 6),
            card["realized_pnl"]["base"],
        )
        for card in cards
    }
    assert got == {
        "2026-09-10 10:00:00": ("Long put", [["1001"], ["1002"]], 100.0, 95.0),
        "2026-09-15 10:00:00": ("Short put", [["1002"], ["1003"]], 50.0, 40.0),
    }
    # The shared leg, as each card shows it: 2 of the 3 closing the long and the
    # remaining 1 opening the short, each with two thirds and one third of the
    # money it moved.
    shared = {
        card["opened_at"]: [
            (leg["quantity"], leg["open_close"], round(leg["money"]["proceeds"]["base"], 6),
             round(leg["money"]["commission"]["base"], 6),
             leg["money"]["realized_pnl"]["base"])
            for event in card["events"] if event["order_ids"] == ["1002"]
            for order in event["orders"] for leg in order["legs"]
        ]
        for card in cards
    }
    assert shared == {
        "2026-09-10 10:00:00": [(-2, "C", 300.0, round(2 / 3, 6), 95.0)],
        "2026-09-15 10:00:00": [(-1, "O", 150.0, round(1 / 3, 6), 0.0)],
    }


def _returns(conn: sqlite3.Connection) -> dict[str | None, float | None]:
    """Each Trades card's return, by its opening, rounded to two places."""
    return {card["opened_at"]: None if card["return_pct"] is None
            else round(card["return_pct"], 2) for card in _drawn(conn)[1]}


def _on_the_page(conn: sqlite3.Connection, tmp_path) -> dict[str | None, tuple]:
    """Each Trades card's return as `/api/state` sends it and as the Trades tab
    prints it, by its opening: ``(return_pct, the row's Return cell, each step's
    return chip)``, with every card open. No command line prints a card's return."""
    import json

    from conftest import ROOT
    from test_web import _node_run, _static

    from optjournal.config import Home
    from optjournal.state import ServeConfig, build_state

    state = build_state(ServeConfig(Home(journal_path(conn), tmp_path / "raw"), query_id=None))
    printed = _node_run([
        f"import {{render}} from '{(ROOT / 'tests' / 'frontend' / 'dom.mjs').as_uri()}';",
        f"import {{setClock}} from '{_static('format.js')}';",
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{R}} from '{_static('replay-view.js')}';",
        f"import {{T, trades}} from '{_static('trades-view.js')}';",
        "globalThis.addEventListener = () => {}; globalThis.removeEventListener = () => {};",
        f"const state = {json.dumps(state)};",
        "setClock(state.clock);",
        "Object.assign(S, {tab: 'trades', type: null, ccy: null, state});",
        "Object.assign(T, {tshow: 'all', tsearch: '', jrnl: null, lnk: null, jdraft: {},",
        "  jfrom: {}, jstray: [], topen: new Set(state.lifecycles.map((lc) => lc.anchor))});",
        "R.replay = null;",
        "const doc = render(trades());",
        "const text = (el) => el.textContent.replace(/\\s+/g, ' ').trim();",
        "const col = doc.querySelectorAll('thead th').findIndex((th) => text(th) === 'Return');",
        "const cards = doc.querySelectorAll('tr.ldrawer');",
        "console.log(JSON.stringify(doc.querySelectorAll('tr[data-topen]').map((tr, n) =>",
        "  [tr.dataset.topen, text(tr.querySelectorAll('td')[col]),",
        "   cards[n].querySelectorAll('.gret').map(text)])));",
    ])
    sent = {lc["anchor"]: lc for lc in state["lifecycles"]}
    return {sent[anchor]["opened_at"]: (
        None if sent[anchor]["return_pct"] is None else round(sent[anchor]["return_pct"], 2),
        row, chips) for anchor, row, chips in printed}


def _at_rate(conn: sqlite3.Connection, order_id: str, rate: float) -> None:
    """Each fill of an order converted to the base at `rate`, as IBKR's statement
    converts a USD fill on its own day."""
    conn.execute("UPDATE trades SET fx_rate_to_base = ?, proceeds_base = proceeds * ?,"
                 " fifo_pnl_realized_base = fifo_pnl_realized * ?,"
                 " ib_commission_base = ib_commission * ? WHERE ib_order_id = ?",
                 (rate, rate, rate, rate, order_id))
    conn.commit()


@pytest.mark.parametrize(("sold", "rate", "returned", "printed"), [
    # 109 - 231 + 122, each fill less its 1 of commission: the roll netted the
    # credit to nothing, though at 0.95 and 0.90 its euros leave 5.45.
    (123.0, 0.90, None, ""),
    # 109 - 231 + 129 leaves 7 dollars of credit, though at 0.95 and 1.10 its
    # euros net 8.65 below nothing.
    (130.0, 1.10, -200.0, "−200%"),
], ids=["no credit left", "credit left"])
def test_a_usd_trades_return_reads_its_credit_in_dollars_whatever_the_rates(
        conn, tmp_path, sold, rate, returned, printed):
    """A put sold for 110 dollars when the euro base took them at 0.95, rolled at
    another rate by a buyback of 230 and a new sale, then bought back for 20.
    Whether any credit is left to measure a return on is a question about the
    dollars, as the return is."""
    _leg(conn, conid="1", order_id="1", at="2026-09-02 10:00:00", qty=-1,
         proceeds=110.0, pnl=None, expiry="2026-09-19")
    _leg(conn, conid="1", order_id="2", at="2026-09-15 10:00:00", qty=1,
         proceeds=-230.0, pnl=-122.0, expiry="2026-09-19")
    _leg(conn, conid="2", order_id="2", at="2026-09-15 10:00:00", qty=-1,
         proceeds=sold, pnl=None, expiry="2026-10-17")
    _leg(conn, conid="2", order_id="3", at="2026-10-01 10:00:00", qty=1,
         proceeds=-20.0, pnl=sold - 22.0, expiry="2026-10-17")
    _at_rate(conn, "1", 0.95)
    for order in ("2", "3"):
        _at_rate(conn, order, rate)
    [(got, row, _steps)] = _on_the_page(conn, tmp_path).values()
    assert (got, row) == (returned, printed)


def test_a_credit_the_rolls_netted_to_nothing_by_cents_has_no_return(conn, tmp_path):
    """173.86 taken in, 207.32 paid to buy it back and 33.46 for the new sale, at no
    commission: the credit left is nothing, though the three figures do not add to
    0.0 as floats. Nothing is left to measure the close's 13.46 against."""
    _leg(conn, conid="1", order_id="1", at="2026-09-02 10:00:00", qty=-1,
         proceeds=173.86, pnl=None, expiry="2026-09-19")
    _leg(conn, conid="1", order_id="2", at="2026-09-15 10:00:00", qty=1,
         proceeds=-207.32, pnl=-33.46, expiry="2026-09-19")
    _leg(conn, conid="2", order_id="2", at="2026-09-15 10:00:00", qty=-1,
         proceeds=33.46, pnl=None, expiry="2026-10-17")
    _leg(conn, conid="2", order_id="3", at="2026-10-01 10:00:00", qty=1,
         proceeds=-20.0, pnl=13.46, expiry="2026-10-17")
    conn.execute("UPDATE trades SET ib_commission = 0, ib_commission_base = 0")
    conn.commit()
    [(got, row, _steps)] = _on_the_page(conn, tmp_path).values()
    assert (got, row) == (None, "")


def test_a_position_opened_and_closed_once_returns_one_figure_on_its_row_and_its_close(
        conn, tmp_path):
    """A 0DTE put sold for 20 and bought back for 5, at 1.05 of commission each way,
    which IBKR books as 12.90: what the sale brought in net of its own commission
    was 18.95. The row and its Closed step are one trade, so they return one
    figure, on the credit the P&L is net of."""
    _leg(conn, conid="1", order_id="1", at="2026-09-02 10:00:00", qty=-1,
         proceeds=20.0, pnl=None)
    _leg(conn, conid="1", order_id="2", at="2026-09-02 15:00:00", qty=1,
         proceeds=-5.0, pnl=12.9)
    conn.execute("UPDATE trades SET ib_commission = -1.05, ib_commission_base = -1.05")
    conn.commit()
    assert _on_the_page(conn, tmp_path) == {
        "2026-09-02 10:00:00": (round(1290 / 18.95, 2), "+68%", ["+68%"])}


def test_a_closed_card_returns_its_pnl_over_the_premium_it_opened_with(conn):
    """A short put sold for 400, 399 after its commission, and bought back
    keeping 300 returned 300 of its 399 of credit; a long call bought for 200, 201
    with its commission, and sold 100 up returned 100 of its 201 of debit, the sign
    of the premium aside. An open card has not finished earning one."""
    _leg(conn, conid="1", order_id="1", at="2026-09-02 10:00:00", qty=-1,
         proceeds=400.0, pnl=None)
    _leg(conn, conid="1", order_id="2", at="2026-09-09 10:00:00", qty=1,
         proceeds=-100.0, pnl=300.0)
    _leg(conn, conid="2", order_id="3", at="2026-09-16 10:00:00", qty=1,
         proceeds=-200.0, pnl=None, put_call="C")
    _leg(conn, conid="2", order_id="4", at="2026-09-23 10:00:00", qty=-1,
         proceeds=300.0, pnl=100.0, put_call="C")
    _leg(conn, conid="3", order_id="5", at="2026-10-01 10:00:00", qty=-1,
         proceeds=250.0, pnl=None)
    assert _returns(conn) == {"2026-09-02 10:00:00": round(30000 / 399, 2),
                              "2026-09-16 10:00:00": round(10000 / 201, 2),
                              "2026-10-01 10:00:00": None}


def test_a_rolled_card_returns_its_pnl_over_the_net_credit_it_took_in(conn):
    """Sold for 400, rolled out for a 500 credit in one order that paid 300 to
    close the first (booking 98 after 1 of commission each way), so the roll
    netted 198 after its two commissions, then bought back for 100 (booking
    398): 496 over the 597 of credit it took in net of commission, not over the
    898 its two sales brought, which would count the credit that paid for the
    buyback as premium too."""
    _leg(conn, conid="1", order_id="1", at="2026-09-02 10:00:00", qty=-1,
         proceeds=400.0, pnl=None, expiry="2026-09-19")
    _leg(conn, conid="1", order_id="2", at="2026-09-15 10:00:00", qty=1,
         proceeds=-300.0, pnl=98.0, expiry="2026-09-19")
    _leg(conn, conid="2", order_id="2", at="2026-09-15 10:00:00", qty=-1,
         proceeds=500.0, pnl=None, expiry="2026-10-17")
    _leg(conn, conid="2", order_id="3", at="2026-10-01 10:00:00", qty=1,
         proceeds=-100.0, pnl=398.0, expiry="2026-10-17")
    assert _returns(conn) == {"2026-09-02 10:00:00": round(49600 / 597, 2)}


def test_a_card_rolled_past_its_credit_has_no_return(conn):
    """Sold for 400, rolled for a 600 debit: no credit is left to measure a
    return on, so none is shown rather than a percentage of a debit."""
    _leg(conn, conid="1", order_id="1", at="2026-09-02 10:00:00", qty=-1,
         proceeds=400.0, pnl=None, expiry="2026-09-19")
    _leg(conn, conid="1", order_id="2", at="2026-09-15 10:00:00", qty=1,
         proceeds=-1500.0, pnl=-1100.0, expiry="2026-09-19")
    _leg(conn, conid="2", order_id="2", at="2026-09-15 10:00:00", qty=-1,
         proceeds=900.0, pnl=None, expiry="2026-10-17")
    _leg(conn, conid="2", order_id="3", at="2026-10-01 10:00:00", qty=1,
         proceeds=-100.0, pnl=800.0, expiry="2026-10-17")
    assert _returns(conn) == {"2026-09-02 10:00:00": None}


def test_a_card_through_zero_returns_on_its_own_half_of_the_fill(conn):
    """The `C;O` fill's opening half, 150 of its 450 less a third of its
    commission, is the short's premium; the long's is the 201 it paid with its
    commission. A close with no opening on record has no premium to measure
    against."""
    _leg(conn, conid="1", order_id="1001", at="2026-09-10 10:00:00", qty=2,
         proceeds=-200.0, pnl=None, open_close="O")
    _leg(conn, conid="1", order_id="1002", at="2026-09-15 10:00:00", qty=-3,
         proceeds=450.0, pnl=95.0, open_close="C;O")
    _leg(conn, conid="1", order_id="1003", at="2026-09-20 10:00:00", qty=1,
         proceeds=-100.0, pnl=40.0, open_close="C")
    _leg(conn, conid="9", order_id="1004", at="2026-09-03 10:00:00", qty=1,
         proceeds=-50.0, pnl=20.0, open_close="C")
    assert _returns(conn) == {"2026-09-10 10:00:00": round(9500 / 201, 2),
                              "2026-09-15 10:00:00": round(100 * 40 / (150 - 1 / 3), 2),
                              None: None}


def test_an_open_rolled_card_returns_what_it_made_so_far_over_its_net_credit(conn):
    """Sold for 818, rolled for a 389 net credit after commission (booking 425),
    still short the new put, which the statement of 9 Dec marks 139 down: 286 so
    far over the 1206 of credit it took in. Read apart, the 425 booked would say
    the roll made money the open contract has since given back. With no mark
    there is no return."""
    from types import SimpleNamespace

    from optjournal.fills import Position
    from optjournal.stored import orders
    from optjournal.strategies import lifecycle_data, position_groups

    _leg(conn, conid="1", order_id="1", at="2026-11-20 10:00:00", qty=-1,
         proceeds=818.0, pnl=None, expiry="2027-01-15")
    _leg(conn, conid="1", order_id="2", at="2026-11-27 10:00:00", qty=1,
         proceeds=-391.0, pnl=425.0, expiry="2027-01-15")
    _leg(conn, conid="2", order_id="2", at="2026-11-27 10:00:00", qty=-1,
         proceeds=782.0, pnl=None, expiry="2027-01-15")

    def card(marks: dict) -> dict:
        book, placed = Books(conn)["OPT"], orders(conn, "OPT")
        [lc] = [lifecycle_data(c, {}, today=date(2026, 12, 10))
                for c in position_groups(book.campaigns, placed, marks=marks)]
        return lc

    mark = SimpleNamespace(report_date="2026-12-09",
                           unrealized=Money(base=-139.0, native=-139.0, currency="USD"))
    held = card({Position("U1", "2"): mark})
    assert (held["status"], held["marked_on"]) == ("open", "2026-12-09")
    assert round(held["return_pct"], 2) == round(100 * (425 - 139) / 1206, 2)
    unmarked = card({})
    assert (unmarked["return_pct"], unmarked["marked_on"]) == (None, None)


def _marked(conn: sqlite3.Connection, *, day: str, position: int, unrealized: float) -> None:
    """The statement of `day`'s row for the SPY 500 put on contract 1: `position`
    held, `unrealized` up."""
    conn.execute(
        "INSERT INTO position_snapshots (report_date, conid, account_id, symbol,"
        " underlying_symbol, asset_category, put_call, strike, expiry, position,"
        " fifo_pnl_unrealized, currency, fx_rate_to_base, raw, source_file, ingested_at)"
        " VALUES (?, '1', 'U1', 'SPY  P1', 'SPY', 'OPT', 'P', 500, '2026-04-17', ?, ?,"
        " 'USD', 1.0, '{}', 't.xml', 'now')", (day, position, unrealized))
    conn.commit()


def test_an_open_position_traded_since_its_mark_has_no_return_until_the_next(conn, tmp_path):
    """Two puts sold for 400, which the statement of 9 March marks 199 up, then one
    bought back on the 10th at the price that statement marked it at, booking
    98.50: a fill no statement holds yet, as a confirm's is. The mark still holds
    both puts, so the 98.50 realised and it count the one bought back twice, and
    nothing that moved would read as 25 points of return. Until a statement marks
    what is left the row's return is blank, as it is while a contract since the
    statement has no mark at all."""
    _leg(conn, conid="1", order_id="1", at="2026-03-02 10:00:00", qty=-2,
         proceeds=400.0, pnl=None)
    _marked(conn, day="2026-03-09", position=-2, unrealized=199.0)
    assert _on_the_page(conn, tmp_path) == {
        "2026-03-02 10:00:00": (round(19900 / 399, 2), "+50%", [])}

    _leg(conn, conid="1", order_id="2", at="2026-03-10 10:00:00", qty=1,
         proceeds=-100.0, pnl=98.5)
    assert _on_the_page(conn, tmp_path) == {"2026-03-02 10:00:00": (None, "", ["+49%"])}

    _marked(conn, day="2026-03-10", position=-1, unrealized=99.5)
    assert _on_the_page(conn, tmp_path) == {
        "2026-03-02 10:00:00": (round(100 * (98.5 + 99.5) / 399, 2), "+50%", ["+49%"])}


def test_a_usd_trades_return_is_its_dollars_over_its_dollars_whatever_the_rates(conn, tmp_path):
    """A put sold for 400 dollars when the euro base took them at 0.90 and bought
    back for 100 at 0.85, keeping 298: 298 of its 399 dollars of credit. In euros
    it kept 253.30 of 359.10, a return the rate moved and the trade did not."""
    _leg(conn, conid="1", order_id="1", at="2026-09-02 10:00:00", qty=-1,
         proceeds=400.0, pnl=None)
    _leg(conn, conid="1", order_id="2", at="2026-09-09 10:00:00", qty=1,
         proceeds=-100.0, pnl=298.0)
    _at_rate(conn, "1", 0.90)
    _at_rate(conn, "2", 0.85)
    assert _on_the_page(conn, tmp_path) == {
        "2026-09-02 10:00:00": (round(29800 / 399, 2), "+75%", ["+75%"])}


def test_a_position_opened_before_the_archive_has_no_return_though_it_rolled_inside_it(
        conn, tmp_path):
    """A put sold before the archive began, rolled inside it (booking 150) and then
    bought back (booking 400). What it was first sold for is not on record, so no
    premium is: the roll's net credit is not its premium, and over it alone the
    row would read 277%."""
    _leg(conn, conid="1", order_id="2", at="2026-09-15 10:00:00", qty=1,
         proceeds=-300.0, pnl=150.0, expiry="2026-09-19")
    _leg(conn, conid="2", order_id="2", at="2026-09-15 10:00:00", qty=-1,
         proceeds=500.0, pnl=None, expiry="2026-10-17")
    _leg(conn, conid="2", order_id="3", at="2026-10-01 10:00:00", qty=1,
         proceeds=-100.0, pnl=398.0, expiry="2026-10-17")
    [(got, row, _steps)] = _on_the_page(conn, tmp_path).values()
    assert (got, row) == (None, "")


def test_a_long_contracts_close_returns_its_gain_as_a_gain(conn, tmp_path):
    """A call bought for 200, 201 with its commission, and sold for 300, booking
    98: the close kept 98 of the 201 it was opened for, a gain on a debit."""
    _leg(conn, conid="1", order_id="1", at="2026-09-02 10:00:00", qty=1,
         proceeds=-200.0, pnl=None, put_call="C")
    _leg(conn, conid="1", order_id="2", at="2026-09-09 10:00:00", qty=-1,
         proceeds=300.0, pnl=98.0, put_call="C")
    assert _on_the_page(conn, tmp_path) == {
        "2026-09-02 10:00:00": (round(9800 / 201, 2), "+49%", ["+49%"])}


def test_each_roll_and_close_returns_on_what_the_contracts_it_closed_were_sold_for(conn):
    """Sold for 400; a roll buys it back for 500 (booking -102 after 1 of
    commission each way) and sells the next for 600; the close buys that one
    for 150 (booking 448). The roll lost a quarter of its contract's 399, the
    close kept 448 of the next's 599, and the opening books nothing."""
    from optjournal.stored import orders
    from optjournal.strategies import event_data, position_groups

    _leg(conn, conid="1", order_id="1", at="2026-09-02 10:00:00", qty=-1,
         proceeds=400.0, pnl=None, expiry="2026-09-19")
    _leg(conn, conid="1", order_id="2", at="2026-09-15 10:00:00", qty=1,
         proceeds=-500.0, pnl=-102.0, expiry="2026-09-19")
    _leg(conn, conid="2", order_id="2", at="2026-09-15 10:00:00", qty=-1,
         proceeds=600.0, pnl=None, expiry="2026-10-17")
    _leg(conn, conid="2", order_id="3", at="2026-10-01 10:00:00", qty=1,
         proceeds=-150.0, pnl=448.0, expiry="2026-10-17")
    [card] = position_groups(Books(conn)["OPT"].campaigns, orders(conn, "OPT"), marks={})
    got = [(e["kind"], None if e["return_pct"] is None else round(e["return_pct"], 2))
           for e in map(event_data, card.events)]
    assert got == [("open", None), ("roll", round(-10200 / 399, 2)),
                   ("close", round(44800 / 599, 2))]


def test_an_estimated_reversal_marks_only_the_position_it_closed(conn):
    """Long 2, SELL 3 in one `C;O` fill whose close the journal priced from the
    fills. The estimate is the closing half's, all of whose P&L it is, so the
    short the opening half began holds none. Drawn with the whole leg's mark, its
    card and its event would read "≈" over a figure that is not an estimate."""
    _leg(conn, conid="1", order_id="1001", at="2026-09-10 10:00:00", qty=2,
         proceeds=-200.0, pnl=None, open_close="O")
    _leg(conn, conid="1", order_id="1002", at="2026-09-15 10:00:00", qty=-3,
         proceeds=450.0, pnl=95.0, open_close="C;O")
    conn.execute("UPDATE trades SET pnl_estimated = 1 WHERE ib_order_id = '1002'")
    _orders, cards, _events = _drawn(conn)
    assert {card["label"]: (card["pnl_estimated"],
                            [event["pnl_estimated"] for event in card["events"]])
            for card in cards} == {
        "Long put": (True, [False, True]), "Short put": (False, [False])}


#: Two positions meeting inside one order, or inside one 90-second window, each
#: as `(conid, order, at, qty, proceeds, pnl, open_close[, put_call])` fills.
#: A, D and E divide `C;O` fills. B, C and F divide one order's fills
#: between two positions without a single split fill; G and H are two ORDERS on
#: one contract inside the window, one per position.
_MEETINGS = {
    "A: one C;O fill": [
        ("1", "1001", "2026-09-10 10:00:00", 2, -200.0, None, "O"),
        ("1", "1002", "2026-09-15 10:00:00", -3, 450.0, 95.0, "C;O"),
        ("1", "1003", "2026-09-20 10:00:00", 1, -100.0, 40.0, "C"),
    ],
    "D: one leg of a two-leg order reverses": [
        ("1", "1001", "2026-09-10 10:00:00", 2, -200.0, None, "O"),
        ("1", "1002", "2026-09-15 10:00:00", -3, 450.0, 95.0, "C;O"),
        ("2", "1002", "2026-09-15 10:00:00", 1, -80.0, None, "O", "C"),
        ("1", "1003", "2026-09-20 10:00:00", 1, -100.0, 40.0, "C"),
    ],
    "E: flipped twice": [
        ("1", "1001", "2026-09-10 10:00:00", 2, -200.0, None, "O"),
        ("1", "1002", "2026-09-15 10:00:00", -3, 450.0, 95.0, "C;O"),
        ("1", "1003", "2026-09-20 10:00:00", 3, -300.0, 40.0, "C;O"),
        ("1", "1004", "2026-09-25 10:00:00", -2, 260.0, 50.0, "C"),
    ],
    "B: one order filled C, then C;O": [
        ("1", "1001", "2026-09-10 10:00:00", 2, -200.0, None, "O"),
        ("1", "1002", "2026-09-15 10:00:00", -1, 150.0, 48.0, "C"),
        ("1", "1002", "2026-09-15 10:00:01", -2, 300.0, 47.0, "C;O"),
        ("1", "1003", "2026-09-20 10:00:00", 1, -100.0, 40.0, "C"),
    ],
    "C: one order filled C, C, O": [
        ("1", "1001", "2026-09-10 10:00:00", 2, -200.0, None, "O"),
        ("1", "1002", "2026-09-15 10:00:00", -1, 150.0, 48.0, "C"),
        ("1", "1002", "2026-09-15 10:00:01", -1, 150.0, 47.0, "C"),
        ("1", "1002", "2026-09-15 10:00:02", -1, 150.0, None, "O"),
        ("1", "1003", "2026-09-20 10:00:00", 1, -100.0, 40.0, "C"),
    ],
    "F: a close-only run, then the same order opens": [
        ("1", "1002", "2026-09-15 10:00:00", 2, -150.0, 48.0, "C"),
        ("1", "1002", "2026-09-15 10:00:01", 1, -75.0, None, "O"),
        ("1", "1003", "2026-09-20 10:00:00", -1, 100.0, 25.0, "C"),
    ],
    "G: closed, then re-opened by a second order 30s later": [
        ("1", "1001", "2026-09-10 10:00:00", 1, -200.0, None, "O"),
        ("1", "1002", "2026-09-15 10:00:00", -1, 250.0, 48.0, "C"),
        ("1", "1003", "2026-09-15 10:00:30", 1, -255.0, None, "O"),
        ("1", "1004", "2026-09-20 10:00:00", -1, 300.0, 43.0, "C"),
    ],
    "H: flipped through two orders 20s apart": [
        ("1", "1001", "2026-09-10 10:00:00", 1, -200.0, None, "O"),
        ("1", "1002", "2026-09-15 10:00:00", -1, 250.0, 48.0, "C"),
        ("1", "1003", "2026-09-15 10:00:20", -1, 250.0, None, "O"),
        ("1", "1004", "2026-09-20 10:00:00", 1, -100.0, 148.0, "C"),
    ],
}

#: What a leg carries that the page adds up, native and base.
_LEG_SUMS = ("quantity", "proceeds", "proceeds_base", "commission",
             "commission_base", "realized_pnl", "realized_pnl_base")


def _meet(conn, name: str):
    """Ingest one `_MEETINGS` case and read it the way `/api/state` does."""
    return _ingest(conn, _MEETINGS[name])


def _ingest(conn, fills):
    """Ingest fills shaped as `_MEETINGS` and read them the way `/api/state` does."""
    for conid, order_id, at, qty, proceeds, pnl, open_close, *right in fills:
        _leg(conn, conid=conid, order_id=order_id, at=at, qty=qty,
             proceeds=proceeds, pnl=pnl, open_close=open_close,
             put_call=right[0] if right else "P")
    return (Books(conn)["OPT"].campaigns, *_drawn(conn))


def _sums(pairs) -> dict[tuple[str, str], tuple[float, ...]]:
    """`_LEG_SUMS` per (order, contract), over `(order, leg)` pairs."""
    out: dict[tuple[str, str], list[float]] = {}
    for order, leg in pairs:
        got = out.setdefault((order["ib_order_id"], leg["conid"]), [0.0] * len(_LEG_SUMS))
        for i, name in enumerate(_LEG_SUMS):
            got[i] += leg[name] or 0.0
    return {k: tuple(round(v, 6) for v in vals) for k, vals in out.items()}


@pytest.mark.parametrize("name", list(_MEETINGS))
def test_every_fill_is_drawn_once_across_the_cards_and_once_on_the_calendar(conn, name):
    """Where two positions meet inside one order, or inside one 90-second window,
    the cards between them draw each fill exactly once, and the Calendar does too.

    An order joined to every campaign that lists it would draw two orders on one
    contract 30 seconds apart whole in BOTH cards (G, H), since a campaign lists
    every order of the window's group. Dividing only a single `C;O` fill would
    draw an order filled C, C, O whole in both (C), and give the long only the
    split fill's half of one filled C then C;O (B)."""
    camps, orders, cards, events = _meet(conn, name)
    whole = _sums((o, lg) for o in orders for lg in o["legs"])
    drawn = [(o, lg) for card in cards for ev in card["events"]
             for o in ev["orders"] for lg in o["legs"]]
    assert _sums(drawn) == whole, "a fill drawn twice across the cards, or not at all"
    assert _sums((o, lg) for ev in events for o in ev["orders"]
                 for lg in o["legs"]) == whole
    # Once on the Calendar means one row per leg, not a row per half.
    assert sorted((o["ib_order_id"], lg["conid"]) for ev in events
                  for o in ev["orders"] for lg in o["legs"]) == sorted(whole)
    # Each drawn part reads its own money, not the whole leg's.
    for _order, leg in drawn:
        for field in ("proceeds", "commission", "realized_pnl"):
            assert leg["money"][field]["base"] == pytest.approx(leg[f"{field}_base"] or 0.0)
            assert (leg["money"][field]["native"] or 0.0) == pytest.approx(leg[field] or 0.0)
    # A card counts every execution it draws, a split one in each card drawing a
    # half. The totals across cards count each once: the Dashboard's fills, and
    # the Calendar's, which lists an execution whole.
    took = [len({t for e in c.episodes for t in e.fill_parts})
            for c in camps]
    assert sorted(_card_fills(card) for card in cards) == sorted(took)
    executions = conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
    assert sum(o["fills"] for ev in events for o in ev["orders"]) == executions
    stats = month_stats(conn, None)
    assert stats.total_trades == executions
    # The Dashboard scores closes, recounted here straight from the fills.
    closes = [base for (base,) in conn.execute(
        "SELECT SUM(COALESCE(fifo_pnl_realized_base, 0)) FROM trades"
        " WHERE open_close LIKE '%C%'"
        " GROUP BY broker, account_id, conid, ib_order_id, trade_date")]
    assert (stats.closes, stats.wins, stats.losses) == (
        len(closes), sum(c > 0 for c in closes), sum(c < 0 for c in closes))
    # And the money is what the cards show: each card carries what IBKR booked
    # on its fills, whether or not the position is still running.
    shown = [card["realized_pnl"]["base"] for card in cards if card["realized_pnl"]]
    assert stats.net_pnl.base == pytest.approx(sum(shown))


def _card_fills(card) -> int:
    """The executions a card draws, each order part counting its own."""
    return sum(o["fills"] for ev in card["events"] for o in ev["orders"])


def _card_proceeds(card) -> float:
    """What a card's events moved, in base: their orders' proceeds."""
    return sum(o["proceeds"]["base"] for ev in card["events"] for o in ev["orders"])


def _cards_read(cards) -> dict[str | None, tuple]:
    """Each card as a reader sees its header: shape, events, proceeds, outcome, fills."""
    return {
        card["opened_at"]: (
            card["label"],
            [event["order_ids"] for event in card["events"]],
            round(_card_proceeds(card), 6),
            card["realized_pnl"] and card["realized_pnl"]["base"],
            _card_fills(card),
        )
        for card in cards
    }


def test_a_re_entry_order_inside_the_window_is_drawn_in_its_own_card_only(conn):
    """G: sell the long, buy it back 30 seconds later under a second order. The
    two orders are one window group, and a card drawing both would label the
    re-entry "Roll" and read 295 of proceeds for a position that paid 255 and
    took 300 back."""
    *_, cards, _events = _meet(conn, "G: closed, then re-opened by a second order 30s later")
    assert _cards_read(cards) == {
        "2026-09-10 10:00:00": ("Long put", [["1001"], ["1002"]], 50.0, 48.0, 2),
        "2026-09-15 10:00:30": ("Long put", [["1003"], ["1004"]], 45.0, 43.0, 2),
    }


def test_a_flip_through_two_orders_draws_each_order_in_the_card_it_filled(conn):
    """H: close the long, open a short 20 seconds later under another order."""
    *_, cards, _events = _meet(conn, "H: flipped through two orders 20s apart")
    assert _cards_read(cards) == {
        "2026-09-10 10:00:00": ("Long put", [["1001"], ["1002"]], 50.0, 48.0, 2),
        "2026-09-15 10:00:20": ("Short put", [["1003"], ["1004"]], 150.0, 148.0, 2),
    }


def test_one_order_filled_c_c_o_divides_along_its_fills(conn):
    """C: no fill is `C;O`, and the order still divides along its fills rather
    than drawing the whole -3 for 450 in both cards. The long took the two
    closing fills and the short the opening one, each card with the money of its
    own fills and its own fill count, and the short's realising nothing, as an
    opening leg's does."""
    *_, cards, _events = _meet(conn, "C: one order filled C, C, O")
    assert _cards_read(cards) == {
        "2026-09-10 10:00:00": ("Long put", [["1001"], ["1002"]], 100.0, 95.0, 3),
        "2026-09-15 10:00:02": ("Short put", [["1002"], ["1003"]], 50.0, 40.0, 2),
    }
    parts = {card["opened_at"]: [
        (leg["quantity"], leg["open_close"], leg["proceeds"], leg["realized_pnl"],
         leg["fills"])
        for event in card["events"] if event["order_ids"] == ["1002"]
        for order in event["orders"] for leg in order["legs"]] for card in cards}
    assert parts == {
        "2026-09-10 10:00:00": [(-2, "C", 300.0, 95.0, 2)],
        "2026-09-15 10:00:02": [(-1, "O", 150.0, None, 1)],
    }


def test_one_order_filled_c_then_c_o_gives_the_long_both_its_closes(conn):
    """B: the closing card takes the bare C fill (-1, 150, +48 realised) as well
    as the split fill's half, rather than dropping it from every card."""
    *_, cards, _events = _meet(conn, "B: one order filled C, then C;O")
    assert _cards_read(cards) == {
        "2026-09-10 10:00:00": ("Long put", [["1001"], ["1002"]], 100.0, 95.0, 3),
        "2026-09-15 10:00:01": ("Short put", [["1002"], ["1003"]], 50.0, 40.0, 2),
    }


def test_a_close_only_run_and_the_opening_fill_after_it_divide_their_order(conn):
    """F: a short from before the archive bought back (+2, C) and a long opened
    (+1, O) in the same order. Each card draws its own fills, not the whole +3
    for -225. The short's entry predates the archive, so its card has no open date."""
    *_, cards, _events = _meet(conn, "F: a close-only run, then the same order opens")
    assert _cards_read(cards) == {
        None: ("Short put", [["1002"]], -150.0, 48.0, 1),
        "2026-09-15 10:00:01": ("Long put", [["1002"], ["1003"]], 25.0, 25.0, 2),
    }


def test_a_split_execution_is_one_row_on_the_calendar_and_counted_in_each_card(conn):
    """A: one `C;O` execution divided between the long and the short. The
    Calendar's day detail lists the day's executions, so it shows it whole, as one
    row rather than two halves. Each card counts it, since each draws a half of
    it."""
    *_, cards, events = _meet(conn, "A: one C;O fill")
    assert {card["opened_at"]: _card_fills(card) for card in cards} == {
        "2026-09-10 10:00:00": 2, "2026-09-15 10:00:00": 2}
    day = [(o["ib_order_id"], lg["quantity"], lg["proceeds"]) for ev in events
           for o in ev["orders"] for lg in o["legs"]
           if lg["first_fill_at"].startswith("2026-09-15")]
    assert day == [("1002", -3, 450.0)]


#: A short put rolled out and then partly bought back, as `_MEETINGS` fills. The
#: near contract closes in two fills three seconds apart, the real GOOG roll's
#: shape, and one of the two far puts the roll sold is bought back two days on.
_ROLLED = [
    ("1", "1001", "2026-09-24 10:00:00", -2, 600.0, None, "O"),
    ("1", "1002", "2026-09-28 14:16:20", 1, -100.0, 100.0, "C"),
    ("2", "1002", "2026-09-28 14:16:21", -2, 500.0, None, "O"),
    ("1", "1002", "2026-09-28 14:16:23", 1, -100.0, 95.0, "C"),
    ("2", "1003", "2026-09-30 11:00:00", 1, -150.0, 90.0, "C"),
]


def _realised(money) -> float | None:
    return None if money is None else round(money["base"], 6)


def _shown(event) -> float | None:
    """An event's realised figure as its card header shows it: only where the
    event holds a closing leg."""
    closes = any("C" in str(leg["open_close"] or "").upper()
                 for order in event["orders"] for leg in order["legs"])
    return _realised(event["realized_pnl"]) if closes else None


def test_a_partial_close_counts_on_its_card_its_event_and_its_day(conn):
    """IBKR booked +90 on buying back one of the two far puts, and the open card,
    the event holding that fill and its Calendar day all carry it beside the
    roll's +195. So does the scoreboard. The roll's two fills closing the near
    contract are one close, the buyback of one far put is another, and both won."""
    _camps, _orders, (card,), _events = _ingest(conn, _ROLLED)
    assert card["status"] == "open"
    assert _realised(card["realized_pnl"]) == 285.0
    assert [(e["label"], _shown(e)) for e in card["events"]] == [
        ("Short put", None), ("Roll", 195.0), ("Short put close", 90.0)]
    assert "commission" not in card
    september = month_stats(conn, "2026-09")
    assert {d.day: _realised(d.realized.payload()) for d in september.days} == {
        "2026-09-24": 0.0, "2026-09-28": 195.0, "2026-09-30": 90.0}
    assert _realised(september.net_pnl.payload()) == 285.0
    assert (september.closes, september.wins, september.losses) == (2, 2, 0)
    assert _realised(open_book(Books(conn)["OPT"], EVERYTHING).premium.payload()) == 258.0, (
        "the far contract's 350 of premium less its 2 of commission and the 90 "
        "already in net P&L")


def test_open_premium_is_the_open_put_net_of_its_own_commission(conn):
    """Sell 2 puts at 2.50 and buy 1 back at 1.50, a dollar of commission a fill:
    IBKR realises 98.50, which already holds the closing dollar and half the
    opening one. The put still open was sold for 250, 249.50 after its half."""
    _leg(conn, conid="1", order_id="1001", at="2026-09-02 10:00:00", qty=-2,
         proceeds=500.0, pnl=None)
    _leg(conn, conid="1", order_id="1002", at="2026-09-03 10:00:00", qty=1,
         proceeds=-150.0, pnl=98.5)
    s = month_stats(conn, "2026-09")
    assert _realised(s.net_pnl.payload()) == 98.5, "the control"
    assert open_book(Books(conn)["OPT"], EVERYTHING).premium.payload() == {
        "base": 249.5, "native": 249.5, "ccy": "USD"}


def _held_put(conn, conid: str, position: int, cost: float | None) -> None:
    """A META put the statement of 2026-03-31 lists as held at `cost`."""
    conn.execute(
        "INSERT INTO position_snapshots (report_date, conid, account_id, symbol,"
        " underlying_symbol, asset_category, put_call, strike, expiry, position,"
        " position_value, position_value_base, cost_basis_money, currency, fx_rate_to_base,"
        " raw, source_file, ingested_at) VALUES ('2026-03-31', ?, 'U1', ?, 'META', 'OPT',"
        " 'P', 520, '2026-06-19', ?, -90, -90, ?, 'USD', 1.0, '{}', 't.xml', 'now')",
        (conid, f"META {conid}", position, cost))


def _open_premium(conn) -> tuple[dict, int]:
    from optjournal.stats import dashboard_data

    block = dashboard_data(conn, None, Books(conn)["OPT"], scope=EVERYTHING, shapes={},
                           today=date(2026, 4, 1))
    return block["open_premium"], block["open_premium_unknown"]


def test_open_premium_counts_what_a_holding_from_before_the_archive_was_sold_for(conn):
    """Three puts sold before the archive, one bought back inside it, two still
    held at the 230 the snapshot's cost basis says they were sold for. The credit
    at stake is those 230, as it would be had the sale been on record: the fills
    alone, a buyback and no sale, read as premium paid."""
    from test_strategies import _fill

    _fill(conn, "t1", "2", "2026-03-20 10:00:00", conid="P1", qty=1, open_close="C",
          proceeds=-60.0, pnl=54.0, expiry="2026-06-19")
    _held_put(conn, "P1", -2, -230.0)
    assert _open_premium(conn) == (
        {"base": pytest.approx(230.0), "native": pytest.approx(230.0), "ccy": "USD"}, 0)


def test_open_premium_counts_a_snapshot_only_holding_and_says_one_of_unknown_cost(conn):
    """Two puts with no fill on record, one held at a stated cost and one whose
    snapshot states none. The first counts what it was sold for; the second's cost
    is unknown, so it is left out and said, rather than counted as nothing."""
    _held_put(conn, "P1", -2, -230.0)
    _held_put(conn, "P2", -1, None)
    assert _open_premium(conn) == ({"base": 230.0, "native": 230.0, "ccy": "USD"}, 1)


def test_open_premium_leaves_out_a_holding_from_before_the_archive_sized_at_no_cost(conn):
    """Three puts sold before the archive, one bought back inside it, two still
    held by a snapshot that states no cost. The walk sizes the three it held, but
    what they were sold for is unknown, so they are left out and said, rather than
    the buyback read as premium paid."""
    from test_strategies import _fill

    _fill(conn, "t1", "2", "2026-03-20 10:00:00", conid="P1", qty=1, open_close="C",
          proceeds=-60.0, pnl=54.0, expiry="2026-06-19")
    _held_put(conn, "P1", -2, None)
    (episode,) = Books(conn)["OPT"].report.open
    assert (episode.verdict.sized, episode.pre_archive_qty) == (True, -3), (
        "precondition: the walk sizes what it held from before the archive")
    assert _open_premium(conn) == ({"base": 0.0, "native": None, "ccy": None}, 1)


def test_open_premium_leaves_out_a_holding_from_before_the_archive_nothing_sized(conn):
    """Short 3 on 1 March and short 1 on 31 March, with one bought back between:
    the snapshots and the fills disagree, so nothing sizes what was sold before
    the archive, and the book holds it open. Its cost is unknown, so it is left
    out and said, rather than its buyback read as premium paid."""
    from test_history import add_snapshot, add_trade

    add_snapshot(conn, "C1", position=-3, date="2026-03-01", cost_basis=-900.0)
    add_trade(conn, "1", conid="C1", open_close="C", qty=1, price=1.0, date="2026-03-05",
              realized=200.0)
    add_snapshot(conn, "C1", position=-1, date="2026-03-31", cost_basis=-300.0)
    (episode,) = Books(conn)["OPT"].report.open
    assert episode.verdict.name == "BOOK", "precondition: the book holds it, unsized"
    assert _open_premium(conn) == ({"base": 0.0, "native": None, "ccy": None}, 1)


def test_a_close_that_nets_zero_is_neither_a_win_nor_a_loss(conn):
    _ingest(conn, [
        ("1", "1001", "2026-09-24 10:00:00", -1, 300.0, None, "O"),
        ("1", "1002", "2026-09-25 10:00:00", 1, -300.0, 0.0, "C"),
    ])
    s = month_stats(conn, "2026-09")
    assert (s.closes, s.wins, s.losses) == (1, 0, 0)


def test_a_decided_cards_realised_is_its_episodes(conn):
    """Once every contract is closed the card's figure, summed from its legs, is
    its episodes' realised P&L summed, to the last key. The scoreboard scores the
    far contract's last buyback, +80, as October's one close. The card is a
    position, and a close is what IBKR booked on one order's fills."""
    (camp,), _orders, (card,), _events = _ingest(conn, _ROLLED + [
        ("2", "1004", "2026-10-02 11:00:00", 1, -150.0, 80.0, "C")])
    eps = list(camp.episodes)
    assert card["status"] == "closed"
    assert card["realized_pnl"] == Money.charged(e.realized_pnl for e in eps).payload()
    october = month_stats(conn, "2026-10")
    assert _realised(october.net_pnl.payload()) == 80.0
    assert (october.closes, october.wins, october.losses) == (1, 1, 0)
    assert _realised(october.largest_win.payload()) == 80.0


#: Order 5000 allocated to U1 and X9, each account's position closed by its own
#: order.
_ALLOCATED = [("a1", "U1", "5000", "2026-09-01 10:00:00", 1, "O", None),
              ("a2", "U1", "5001", "2026-09-03 10:00:00", -1, "C", 10.0),
              ("b1", "X9", "5000", "2026-09-02 10:00:00", 2, "O", None),
              ("b2", "X9", "6001", "2026-09-04 10:00:00", -2, "C", 20.0)]


def _drawn_by_account(conn):
    """The cards and the Calendar, each leg as `(account, order, quantity)`."""
    orders, cards, events = _drawn(conn)

    def legs(events):
        return sorted((o["account_id"], o["ib_order_id"], lg["account_id"], lg["quantity"])
                      for ev in events for o in ev["orders"] for lg in o["legs"])

    return (orders, sorted((legs(c["events"]), _card_fills(c), c["anchor"]) for c in cards),
            legs(events))


def test_the_same_order_id_in_two_accounts_is_two_orders(conn):
    """One order allocated to two accounts is an order in each, so each account's
    5000 is drawn with its own legs, 1 and 2 contracts, and only in its own
    position. The later one's card answers to its own first fill, since the page
    posts an anchor alone and the two would otherwise be one journal entry."""
    journal_of(conn, _ALLOCATED, statement=False)
    orders, cards, calendar = _drawn_by_account(conn)
    assert sorted((o["account_id"], o["ib_order_id"], [lg["account_id"] for lg in o["legs"]],
                   o["fills"]) for o in orders) == [
        ("U1", "5000", ["U1"], 1), ("U1", "5001", ["U1"], 1),
        ("X9", "5000", ["X9"], 1), ("X9", "6001", ["X9"], 1)]
    assert cards == [
        ([("U1", "5000", "U1", 1), ("U1", "5001", "U1", -1)], 2, "5000"),
        ([("X9", "5000", "X9", 2), ("X9", "6001", "X9", -2)], 2, "t:b1")]
    assert calendar == [("U1", "5000", "U1", 1), ("U1", "5001", "U1", -1),
                        ("X9", "5000", "X9", 2), ("X9", "6001", "X9", -2)]


def test_the_same_order_id_in_two_accounts_joins_no_positions(conn):
    """The window groups orders by id, and 5000 in both accounts reads as one order
    touching two contracts, which is what a spread looks like. A decision is placed
    in one account, so a group joins only one account's positions."""
    journal_of(conn, _ALLOCATED, statement=False)
    conn.execute("UPDATE trades SET conid = '2' WHERE account_id = 'X9'")
    conn.commit()
    camps = Books(conn)["OPT"].campaigns
    assert sorted(sorted(order for group in c.events for order in group) for c in camps) == [
        [("U1", "5000"), ("U1", "5001")], [("X9", "5000"), ("X9", "6001")]]
    assert sorted(sum(e.realized_pnl.base for e in c.episodes)
                  for c in camps) == [10.0, 20.0]


def test_a_split_execution_is_listed_under_the_position_it_closed(conn):
    """Long 2 (order 1000), then order 1001 sells 3 as `C;O` and 1 more 20 seconds
    later, which adds to the short. The Calendar lists 1001 whole, under the
    position that took its first execution; the split one is taken by both, and
    the tie goes to the long it closed. Read off the fill count of the whole
    share, the short's later fill would tie that count with the long's and send
    1001 to the short, splitting one placement into two unrelated events."""
    _leg(conn, conid="1", order_id="1000", at="2026-09-15 09:59:40", qty=2,
         proceeds=-200.0, pnl=None, open_close="O")
    _leg(conn, conid="1", order_id="1001", at="2026-09-15 10:00:00", qty=-3,
         proceeds=300.0, pnl=95.0, open_close="C;O")
    _leg(conn, conid="1", order_id="1001", at="2026-09-15 10:00:20", qty=-1,
         proceeds=100.0, pnl=None, open_close="O")
    _leg(conn, conid="1", order_id="1002", at="2026-09-20 10:00:00", qty=2,
         proceeds=-100.0, pnl=40.0, open_close="C")
    _orders, _cards, events = _drawn(conn)
    assert sorted(e["order_ids"] for e in events) == [["1000", "1001"], ["1002"]]


def test_under_the_0dte_scope_a_rolled_leg_is_decided_the_day_it_closes(conn):
    """A 0DTE short put rolled at 15:55 into the next day's put, which is still
    open.

    The 0DTE leg is a closed round trip, so its -302 is a decided loss on the day
    it lands in Net P&L. The far leg is not 0DTE, so closing it moves nothing
    under the scope.
    """
    from optjournal.scope import is_odte, keeping

    def odte_scope(conn):
        return keeping(build_history(conn, asset_category="OPT"), is_odte)

    _leg(conn, conid="1", order_id="1", at="2026-09-10 10:00:00", qty=-1,
         proceeds=200.0, pnl=None, expiry="2026-09-10")
    _leg(conn, conid="1", order_id="2", at="2026-09-10 15:55:00", qty=1,
         proceeds=-500.0, pnl=-302.0, expiry="2026-09-10")
    _leg(conn, conid="2", order_id="3", at="2026-09-10 15:55:00", qty=-1,
         proceeds=600.0, pnl=None, expiry="2026-09-11")
    scope = odte_scope(conn)
    s = month_stats(conn, "2026-09", scope=scope)
    assert s.net_pnl.base == -302.0
    assert (s.closes, s.losses) == (1, 1)
    assert s.avg_pnl.base == -302.0

    _leg(conn, conid="2", order_id="4", at="2026-09-11 15:00:00", qty=1,
         proceeds=-100.0, pnl=498.0, expiry="2026-09-11")
    s = month_stats(conn, "2026-09", scope=odte_scope(conn))
    assert s.net_pnl.base == -302.0
    assert (s.closes, s.losses) == (1, 1)
    assert s.avg_pnl.base == -302.0


def test_a_trade_type_keeps_one_answer_per_episode_for_cards_and_counts(conn, tmp_path):
    """The 0DTE put rolled into the next day's put, which is still open: one card.

    Under 0DTE the open count and the open premium leave the far leg out, since
    its episode is not 0DTE. A card reading its status and its positions from the
    whole campaign would show an open 0DTE position on Trades that the Dashboard
    says does not exist. Every block narrows by what the trade type keeps of each episode.
    """
    from optjournal.config import Home
    from optjournal.state import ServeConfig, build_state

    _leg(conn, conid="1", order_id="1", at="2026-09-10 10:00:00", qty=-1,
         proceeds=200.0, pnl=None, expiry="2026-09-10")
    _leg(conn, conid="1", order_id="2", at="2026-09-10 15:55:00", qty=1,
         proceeds=-500.0, pnl=-302.0, expiry="2026-09-10")
    _leg(conn, conid="2", order_id="3", at="2026-09-10 15:55:00", qty=-1,
         proceeds=600.0, pnl=None, expiry="2026-09-11")
    state = build_state(ServeConfig(Home(journal_path(conn), tmp_path), query_id=None),
                        trade_type="odte")
    (card,) = state["lifecycles"]
    assert state["stats"]["open_positions"] == state["stats"]["open_episodes"] == 0
    assert (card["status"], card["unrealized"]) == ("closed", None)
    assert card["closed_at"] == "2026-09-10 15:55:00"


def test_the_dashboard_counts_a_held_strangle_as_one_open_position(conn, tmp_path):
    """A put and a call sold in the same second are two contracts and one position,
    and the Dashboard's open book says both."""
    from optjournal.config import Home
    from optjournal.state import ServeConfig, build_state

    _leg(conn, conid="1", order_id="10", at="2026-03-02 15:00:00",
         qty=-1, proceeds=500.0, pnl=None, put_call="P")
    _leg(conn, conid="2", order_id="11", at="2026-03-02 15:00:00",
         qty=-1, proceeds=300.0, pnl=None, put_call="C")
    state = build_state(ServeConfig(Home(journal_path(conn), tmp_path), query_id=None))
    assert (state["stats"]["open_episodes"], state["stats"]["open_positions"]) == (2, 1)


def test_a_stock_outcome_lands_in_the_month_its_pnl_does(conn):
    """A Korean stock sold at 20:03 ET on 31 August, which is 1 September in Seoul,
    so IBKR's trade date is the 1st.

    Stock P&L follows IBKR's per-fill realisation on the trade date, the month
    the statement books it in. An outcome on the fill's ET stamp would land the
    win in August with no P&L and the P&L in September with no win, so the
    outcome takes the closing fill's trade date, the same clock as its money.
    """
    for tid, at, day, oc, qty, pnl in (
        ("k1", "2026-08-10 21:00:00", "2026-08-11", "O", 10, 0.0),
        ("k2", "2026-08-31 20:03:00", "2026-09-01", "C", -10, 11.88),
    ):
        conn.execute(
            "INSERT INTO trades (trade_id, ib_exec_id, transaction_id, ib_order_id,"
            " account_id, trade_date, date_time, asset_category, symbol, conid,"
            " underlying_symbol, open_close, quantity, trade_price, currency,"
            " fx_rate_to_base, fifo_pnl_realized, fifo_pnl_realized_base, raw,"
            " source_file, first_seen_at) VALUES (?,?,?,?,'U1',?,?,'STK',"
            " '322310.KQ','K1','322310.KQ',?,?,10000,'KRW',0.0006,?,?,'{}','t.xml','now')",
            (tid, tid, tid, tid, day, at, oc, qty, pnl / 0.0006, pnl),
        )
    august, september = (month_stats(conn, m, asset_category="STK")
                         for m in ("2026-08", "2026-09"))
    assert (august.net_pnl.base, august.closes, august.wins) == (0.0, 0, 0)
    assert (september.net_pnl.base, september.closes,
            september.wins) == (11.88, 1, 1)


def test_net_liquidation_is_every_accounts_newest_summary_summed(conn):
    """Two accounts' NAV, one a day behind. Reading one row would measure the gain
    as a share of net liquidation against one account's value."""
    for day, account, total in (("2026-09-23", "U2", 220.0), ("2026-09-24", "U1", 510.0),
                                ("2026-09-22", "U1", 400.0)):
        conn.execute(
            "INSERT INTO equity_summaries (report_date, account_id, currency,"
            " cash_base, total_base, raw, source_file, ingested_at)"
            " VALUES (?, ?, 'EUR', 0, ?, '{}', 't.xml', 'now')", (day, account, total))
    s = month_stats(conn, None)
    assert (s.net_liq_base, s.net_liq_date) == (730.0, "2026-09-24")
    # A period ending before every summary has none, rather than a zero.
    assert month_stats(conn, "2026-08").net_liq_base is None


def _billed(conn: sqlite3.Connection, trade_id: str, *, symbol: str, commission: float,
            base: float) -> None:
    """One USD option fill whose commission IBKR billed in USD, `base` in the base."""
    conn.execute(
        "INSERT INTO trades (trade_id, ib_exec_id, transaction_id, ib_order_id,"
        " account_id, trade_date, date_time, asset_category, symbol, conid, quantity,"
        " trade_price, currency, fx_rate_to_base, proceeds, proceeds_base,"
        " ib_commission, ib_commission_base, ib_commission_currency, raw, source_file,"
        " first_seen_at) VALUES (?,?,?,?,'U1','2026-03-02','2026-03-02 10:00:00','OPT',?,?,"
        " 1,1.0,'USD',1.0,-100.0,-100.0,?,?,'USD','{}','t.xml','now')",
        (trade_id, trade_id, trade_id, f"o{trade_id}", symbol, f"c{trade_id}", commission,
         base),
    )


def test_commission_is_a_cost_with_one_sign_wherever_it_is_reported(conn):
    """A charge is a positive cost and a credit a negative one, on the scoreboard,
    on an episode and on an order's leg as on the Costs tab. IBKR states a charge
    negative and a credit, its adjustment of a per-order minimum, positive."""
    _billed(conn, "charge", symbol="SPY P500", commission=-1.0, base=-0.9)
    _billed(conn, "credit", symbol="SPY P510", commission=0.25, base=0.225)
    assert build_costs(conn, scope=FillScope()).by_category[0].commission.base == pytest.approx(
        0.675)
    assert month_stats(conn, None).commissions == Money(
        base=pytest.approx(0.675), native=pytest.approx(0.75), currency="USD")
    assert sorted(e.commission.native
                  for e in build_history(conn, asset_category="OPT").episodes) == [-0.25, 1.0]
    assert sorted(leg["money"]["commission"]["native"] for order in _drawn(conn)[0]
                  for leg in order["legs"]) == [-0.25, 1.0]
