"""Tests for naming the shape orders form and drawing each position's card.

The account's first strangle was sold as two orders (call and put) filled within
the same second, each with its own ib_order_id, so a card per order would show
one strategy as two unrelated positions.

The cards are drawn from fills as stored, through the episodes, the campaigns
and the orders the page reads them through (`cards.Books`, `stored.orders`).
"""

from __future__ import annotations

import sqlite3

import pytest
from conftest import add_statement, connect_migrated

from optjournal.campaigns import position_count
from optjournal.cards import Books
from optjournal.costs import build_costs
from optjournal.db import connect
from optjournal.fills import Position
from optjournal.money import Money
from optjournal.scope import EVERYTHING, FillScope, is_odte
from optjournal.stats import month_stats
from optjournal.stored import OrderLeg, Snapshot, fills, order_legs, orders
from optjournal.strategies import (
    Event,
    calendar_events,
    classify,
    event_data,
    kind,
    position_groups,
)


@pytest.fixture
def conn(tmp_path) -> sqlite3.Connection:
    """An empty migrated journal with the statement row fills hang off."""
    c = connect_migrated(tmp_path / "cards.db")
    add_statement(c)
    return c


def _fill(conn, trade_id, order, at, *, conid="P1", qty=-1, open_close="O",
          put_call="P", strike=520.0, expiry="2026-09-18", underlying="META",
          proceeds=115.0, base=None, pnl=None, currency="USD", notes=None) -> None:
    """One OPT fill as a statement stores it: SELL for a negative quantity."""
    conn.execute(
        "INSERT INTO trades (broker, trade_id, ib_exec_id, transaction_id,"
        " ib_order_id, account_id, trade_date, date_time, asset_category,"
        " symbol, conid, underlying_symbol, put_call, strike, expiry,"
        " multiplier, buy_sell, open_close, notes, quantity, trade_price, currency,"
        " fx_rate_to_base, proceeds, proceeds_base, ib_commission,"
        " ib_commission_base, fifo_pnl_realized, fifo_pnl_realized_base,"
        " raw, source_file, first_seen_at)"
        " VALUES ('ibkr',?,?,?,?,'U1',?,?,'OPT',?,?,?,?,?,?,100,?,?,?,?,?,?,1.0,?,?,"
        " 0.71,0.62,?,?,'{}','t.xml','2026-03-02T00:00:00Z')",
        (trade_id, trade_id, trade_id, order, at[:10], at, f"{underlying} {conid}",
         conid, underlying, put_call, strike, expiry, "SELL" if qty < 0 else "BUY",
         open_close, notes, qty, abs(proceeds) / (abs(qty) * 100), currency,
         proceeds, proceeds if base is None else base, pnl, pnl))


def _cards(conn, **kw):
    """The Trades tab's cards over the journal, as `/api/state` draws them."""
    return position_groups(Books(conn)["OPT"].campaigns, orders(conn, "OPT"),
                           **{"marks": {}, **kw})


def _ids(card) -> list[list[str]]:
    """Each of a card's events as the order ids it lists."""
    return [[str(order.ib_order_id) for order in event.orders] for event in card.events]


def _usd(amount: float) -> Money:
    return Money(base=amount, native=amount, currency="USD")


# ---------------------------------------------------------------- the shape


def _leg(**kw) -> OrderLeg:
    """A leg the shape is named from: a sold META put unless `kw` says more, on the
    contract its right, strike and expiry name."""
    leg = {"put_call": "P", "strike": 520.0, "expiry": "20260918", **kw}
    return OrderLeg(**{
        "broker": "ibkr", "ib_order_id": "1",
        "conid": f"{leg['put_call']}{leg['strike']}{leg['expiry']}", "account_id": "U1",
        "asset_category": "OPT", "symbol": "META P", "underlying_symbol": "META",
        "multiplier": 100.0, "buy_sell": "SELL", "open_close": "O", "currency": "USD",
        "fills": 1, "first_fill_at": None, "last_fill_at": None, "trade_date": "",
        "last_trade_date": "", "quantity": -1, "avg_price": None, "proceeds": None,
        "commission": None, "realized_pnl": None, "fx_rate_estimated": 0, "settled": 1,
        **leg})


def _label(legs) -> str:
    """What a reader is told an event of `legs` was (`strategies.Event.label`)."""
    return Event(classify(legs), kind(legs), ()).label


def test_classification_is_derived_from_the_combined_legs():
    same = dict(buy_sell="SELL", open_close="O", expiry="20260918")
    cases = [
        ([_leg(**same), _leg(**same, put_call="C", strike=675.0)], "Strangle"),
        ([_leg(**same), _leg(**same, put_call="C")], "Straddle"),
        ([_leg(**same), _leg(**same, strike=500.0)], "Put vertical"),
        ([_leg(**same), _leg(put_call="P", strike=520.0, expiry="20261016",
                             buy_sell="SELL", open_close="O")], "Put calendar"),
        ([_leg(**same), _leg(put_call="P", strike=480.0, expiry="20261016",
                             buy_sell="SELL", open_close="O")], "Put diagonal"),
        ([_leg(open_close="O"), _leg(put_call="C", strike=675.0, open_close="C")],
         "Roll"),
        ([_leg(strike=s, put_call=pc, **{"buy_sell": bs, "open_close": "O",
                                         "expiry": "20260918"})
          for s, pc, bs in [(480, "P", "BUY"), (520, "P", "SELL"),
                            (600, "C", "SELL"), (640, "C", "BUY")]],
         "Iron condor"),
    ]
    for legs, expected in cases:
        assert _label(legs) == expected, expected


def test_what_an_event_did_is_read_from_its_markers_not_its_name():
    """A roll closes one contract and opens another in one act, so neither marker
    alone describes it. A contract opened and closed in one event is its close, not
    a roll: a strangle sold with its put bought back moved no position into another
    contract. A roll with an unrelated round trip beside it is still a roll, and a close
    with one beside it is still a close. Decided here once and sent, so
    no reader parses it out of the prose."""
    assert [kind(legs) for legs in (
        [_leg(open_close="O")],
        [_leg(buy_sell="BUY", open_close="C")],
        [_leg(buy_sell="BUY", open_close="C"), _leg(open_close="O", expiry="20261016")],
        [_leg(open_close="O"), _leg(buy_sell="BUY", open_close="C")],
        [_leg(open_close="O"), _leg(put_call="C", strike=600.0, open_close="O"),
         _leg(buy_sell="BUY", open_close="C")],
        [_leg(buy_sell="BUY", open_close="C"), _leg(open_close="O", expiry="20261016"),
         _leg(put_call="C", strike=600.0, open_close="O"),
         _leg(put_call="C", strike=600.0, buy_sell="BUY", open_close="C")],
        [_leg(buy_sell="BUY", open_close="C"), _leg(put_call="C", strike=600.0, open_close="O"),
         _leg(put_call="C", strike=600.0, buy_sell="BUY", open_close="C")],
        [],
    )] == ["open", "close", "roll", "close", "close", "roll", "close", "open"]


def test_closing_shapes_are_named_as_closes():
    same = dict(buy_sell="BUY", open_close="C", expiry="20260918")
    legs = [_leg(**same), _leg(**same, put_call="C", strike=675.0)]
    assert (classify(legs), kind(legs), _label(legs)) == (
        "Strangle", "close", "Strangle close")


def test_single_legs_are_named_by_right_and_position_direction():
    """A sold put is a "Short put", not a generic "Single leg", and the
    direction is the POSITION'S. Buying back a put CLOSES a short, so the
    buyback reads "Short put close", never "Long put". A leg the naming
    cannot be honest about (a stock leg with no right, or a missing
    open/close marker) keeps the generic label rather than guessing.
    """
    cases = [
        (dict(buy_sell="SELL", open_close="O", put_call="P"), "Short put"),
        (dict(buy_sell="BUY", open_close="O", put_call="C"), "Long call"),
        (dict(buy_sell="BUY", open_close="O", put_call="P"), "Long put"),
        (dict(buy_sell="SELL", open_close="O", put_call="C"), "Short call"),
        # closes: the fill's side inverts to name the position it closes
        (dict(buy_sell="BUY", open_close="C", put_call="P"), "Short put close"),
        (dict(buy_sell="SELL", open_close="C", put_call="C"), "Long call close"),
        # honest fallbacks
        (dict(buy_sell="SELL", open_close="O", put_call=None), "Single leg"),
        (dict(buy_sell="SELL", open_close="", put_call="P"), "Single leg"),
    ]
    for kw, expected in cases:
        assert _label([_leg(**kw)]) == expected, expected


def test_a_right_less_closing_leg_is_still_named_a_close():
    """A stock leg has no put/call, so its direction is unknowable, but whether its
    order closed is known from open_close alone, so its kind is a close.

    The Trades tab captions an event "Opened" when its label is the card's. A
    share SALE that closes the position, labelled like its opening, would read
    "Opened" while its own chip reads STC.
    """
    opening = [_leg(put_call=None, buy_sell="BUY", open_close="O", symbol="SIVE")]
    closing = [_leg(put_call=None, buy_sell="SELL", open_close="C", symbol="SIVE")]
    assert (classify(opening), kind(opening)) == ("Single leg", "open")
    assert (classify(closing), kind(closing)) == ("Single leg", "close")
    assert _label(closing) == "Single leg close"
    # Options keep their direction naming.
    assert _label([_leg(buy_sell="SELL", open_close="O")]) == "Short put"
    assert _label([_leg(buy_sell="BUY", open_close="C")]) == "Short put close"


def test_a_leg_through_zero_is_named_as_the_close_history_reads():
    """IBKR's `C;O` closed one side and opened the other, and its realised P&L is
    the close's, so history reads it as a close. A leg drawn whole (the
    Calendar's, or one card holding both halves) is named the same way: the close
    of the position its side ended, a close beside another closing leg, and a
    roll only beside a leg that opened."""
    assert _label([_leg(buy_sell="BUY", open_close="C;O")]) == "Short put close"
    assert kind([_leg(buy_sell="BUY", open_close="C;O")]) == "close"
    assert _label([_leg(open_close="C"),
                   _leg(open_close="C;O", strike=500.0)]) == "Put vertical close"
    assert _label([_leg(open_close="O"), _leg(open_close="C;O", strike=500.0)]) == "Roll"


# ---------------------------------------------------------------- the legs


def test_each_fill_the_statement_gave_no_order_id_is_a_leg_of_its_own(conn):
    """A fill with no order id is an order of its own (`fills.order_of`), so two
    on one contract are two legs, read as the orders read them, not one leg
    summing both."""
    _fill(conn, "t1", None, "2026-08-03 11:11:00")
    _fill(conn, "t2", None, "2026-08-04 11:11:00", qty=1, open_close="C", pnl=50.0)
    ordered = [leg for order in orders(conn, "OPT") for leg in order.legs]
    assert sorted((leg.quantity, leg.fills) for leg in order_legs(conn, "OPT")) == [
        (-1, 1), (1, 1)]
    assert sorted(order_legs(conn, "OPT"), key=lambda leg: leg.quantity) == sorted(
        ordered, key=lambda leg: leg.quantity)


def test_a_leg_over_every_one_of_its_fills_is_the_leg_the_view_sums(populated):
    """A card draws each leg as the fills of it its position took
    (`stored.OrderLeg.over`), which is `trade_legs`' sums written in Python. Over
    all of a leg's fills it is the view's leg, figure for figure, on every leg of
    a real ingest, so the two cannot drift apart."""
    conn = connect(populated)
    try:
        for category in ("OPT", "STK"):
            of_leg: dict[tuple, list] = {}
            for fill in fills(conn, categories=[category], by="position"):
                of_leg.setdefault((fill.account_id, fill.ib_order_id, fill.conid), []).append(fill)
            legs = order_legs(conn, category)
            assert legs, category
            for leg in legs:
                assert leg.over(of_leg[leg.account_id, leg.ib_order_id, leg.conid]) == leg
    finally:
        conn.close()


def test_fills_that_happened_together_are_read_in_the_order_ibkr_numbered_them(conn):
    """One instant, two executions, stored newer number first: read by when they
    happened, IBKR's numbering breaks the tie (`fills.id_order`), as the episode
    walk folds them, not the order the rows were written in."""
    _fill(conn, "20", "10", "2026-08-03 11:11:00")
    _fill(conn, "3", "10", "2026-08-03 11:11:00", conid="C1", put_call="C")
    assert [fill.trade_id for fill in fills(conn, by="happened")] == ["3", "20"]


# ---------------------------------------------------------------- the events


def test_same_second_orders_on_one_underlying_are_one_strangle(conn):
    """The real META case: two orders, same second, put + call, same expiry,
    same side, different strikes. One event, both orders kept beneath it."""
    _fill(conn, "t1", "1", "2026-08-03 11:11:19")
    _fill(conn, "t2", "2", "2026-08-03 11:11:19", conid="C1", put_call="C", strike=675.0)
    (card,) = _cards(conn)
    (event,) = card.events
    assert event.label == "Strangle"
    assert _ids(card) == [["1", "2"]]
    assert event.money.proceeds == _usd(230.0), "the legs' figures, summed"


def test_orders_outside_the_window_are_two_positions(conn):
    _fill(conn, "t1", "1", "2026-08-03 11:11:19")
    _fill(conn, "t2", "2", "2026-08-03 11:14:00", conid="C1", put_call="C",
          strike=675.0)  # 161s later
    assert sorted(_ids(card) for card in _cards(conn)) == [[["1"]], [["2"]]]


def test_same_time_different_underlyings_are_two_positions(conn):
    _fill(conn, "t1", "1", "2026-08-03 11:11:19")
    _fill(conn, "t2", "2", "2026-08-03 11:11:19", conid="T1", underlying="TSLA")
    assert len(_cards(conn)) == 2


def test_an_event_of_one_order_is_that_order_as_stored(conn):
    _fill(conn, "t1", "1", "2026-08-03 11:11:19", proceeds=115.0, base=100.0)
    (card,) = _cards(conn)
    (event,) = card.events
    (whole,) = orders(conn, "OPT")
    assert event.label == "Short put"
    assert event.orders == (whole,)
    assert event.money.proceeds == Money(base=100.0, native=115.0, currency="USD")
    assert event.money.commission == Money(base=-0.62, native=-0.71, currency="USD")


def test_every_level_charges_the_leaf_rows_not_the_level_below(conn):
    """Leg, order, event and card all derive from the same fill rows, and each
    asks the gate against the union of THOSE legs' currencies.

    Summing the level below would give an identical base, since sums are
    associative, but it cannot gate correctly. An order spanning currencies
    has `native: null`, and an event summing that order could not tell a native
    withheld for being mixed from one that was never there, so it would gate as
    though that order had contributed nothing.
    """
    _fill(conn, "t1", "1", "2026-08-03 11:11:19", proceeds=100.0, base=90.0)
    _fill(conn, "t2", "1", "2026-08-03 11:11:19", conid="C1", put_call="C", strike=675.0,
          proceeds=1000.0, base=95.0, currency="SEK")
    _fill(conn, "t3", "2", "2026-08-04 11:11:19", conid="P2", underlying="QQQ",
          proceeds=100.0, base=90.0)
    _fill(conn, "t4", "2", "2026-08-04 11:11:19", conid="C2", underlying="QQQ",
          put_call="C", strike=675.0, proceeds=40.0, base=36.0)
    mixed, uniform = (card.opening.money.proceeds for card in sorted(
        _cards(conn), key=lambda card: card.opening.first_fill_at))
    # The base is complete regardless, being the addable reading, and the
    # exact figure is withheld, because no single currency accounts for it.
    assert mixed == Money(base=185.0)
    # A single-currency event answers, through the very same code path.
    assert uniform == Money(base=126.0, native=140.0, currency="USD")


def test_the_calendar_lists_each_leg_on_each_day_it_filled(conn):
    """The day detail lists the fills booked on its day, as the day's cell counts
    them, so a leg filled over two sessions is a row on each, each with its own
    fills, quantity and money; the event is still named from its whole legs."""
    _fill(conn, "t1", "1", "2026-08-03 15:59:00", qty=-2, proceeds=230.0)
    _fill(conn, "t2", "1", "2026-08-04 09:31:00", proceeds=110.0)
    _fill(conn, "t3", "1", "2026-08-04 09:31:00", conid="C1", put_call="C", strike=675.0,
          qty=-3, proceeds=300.0)
    book = Books(conn)["OPT"]
    (event,) = calendar_events(book.campaigns, orders(conn, "OPT"), book.fills)
    assert event.label == "Strangle"
    (order,) = event.orders
    assert order.fills == 3, "the order is listed whole"
    assert [(leg.conid, leg.trade_date, leg.last_trade_date, leg.fills, leg.quantity,
             leg.proceeds) for leg in order.legs] == [
        ("P1", "2026-08-03", "2026-08-03", 1, -2, _usd(230.0)),
        ("P1", "2026-08-04", "2026-08-04", 1, -1, _usd(110.0)),
        ("C1", "2026-08-04", "2026-08-04", 1, -3, _usd(300.0)),
    ]


def test_a_scoped_calendar_day_lists_the_fills_its_cell_counts(tmp_path):
    """Under 0DTE, a 0DTE put rolled the same afternoon to the next day's expiry:
    the day's cell counts the 0DTE position's two fills, and its drill-down lists
    those two, the roll order without the leg it opened, which is not 0DTE, and so
    named for the close it lists, and not the put sold that morning to the next
    month, an order holding none."""
    from optjournal.config import Home
    from optjournal.state import ServeConfig, build_state

    conn = connect_migrated(tmp_path / "j.db")
    add_statement(conn)
    _fill(conn, "t1", "1", "2026-03-05 10:00:00", conid="P0", expiry="2026-03-05",
          strike=5000.0, underlying="SPX", proceeds=300.0)
    _fill(conn, "t2", "2", "2026-03-05 14:00:00", conid="P0", expiry="2026-03-05",
          strike=5000.0, underlying="SPX", qty=1, open_close="C", proceeds=-100.0, pnl=199.0)
    _fill(conn, "t3", "2", "2026-03-05 14:00:00", conid="P1", expiry="2026-03-06",
          strike=4990.0, underlying="SPX", proceeds=400.0)
    _fill(conn, "t4", "3", "2026-03-05 11:00:00", conid="M1", expiry="2026-04-17")
    conn.commit()
    conn.close()
    state = build_state(ServeConfig(Home(tmp_path / "j.db", tmp_path / "raw"), query_id=None),
                        trade_type="odte")
    assert [(day["day"], day["trades"]) for day in state["stats"]["days"]] == [("2026-03-05", 2)]
    listed = [(event["label"], [[(leg["conid"], leg["fills"]) for leg in order["legs"]]
                                for order in event["orders"]]) for event in state["strategies"]]
    assert listed == [("Short put close", [[("P0", 1)]]), ("Short put", [[("P0", 1)]])]


# ---------------------------------------------------------------- the cards


def test_open_and_close_events_link_into_one_closed_card(conn):
    """The naked-put case: sold in July, bought back in August. One
    position across its lifecycle, linked by the shared episode, with what IBKR
    booked on the buyback (already net of commission) on the card."""
    _fill(conn, "t1", "10", "2026-07-24 10:35:01", underlying="TSLA", strike=270.0)
    _fill(conn, "t2", "11", "2026-08-03 09:55:23", underlying="TSLA", strike=270.0,
          qty=1, open_close="C", proceeds=-50.0, pnl=778.40)
    (card,) = _cards(conn)
    assert card.is_decided
    assert card.opening.label == "Short put", "named by the shape it was OPENED as"
    assert (card.opening.first_fill_at, card.closed_at) == (
        "2026-07-24 10:35:01", "2026-08-03 09:55:23")
    assert card.realized_pnl == _usd(778.40), "the closing fill's own figure"
    assert [event.label for event in card.events] == ["Short put", "Short put close"]


def test_a_card_whose_first_event_did_not_open_is_named_by_its_shape(conn):
    """The archive begins after a position opened: a put bought back, and a roll
    whose bought-back leg was sold before it. Each card is named by the shape of
    its first event, as every card is, never "Short put close" or "Roll", on its
    row, its Holdings row and the strategy ranking alike."""
    from datetime import date

    from optjournal.strategies import fill_shapes, holdings_data, lifecycle_data

    _fill(conn, "10", "100", "2026-03-05 10:00:00", conid="P1", qty=1, open_close="C",
          pnl=40.0)
    _fill(conn, "20", "200", "2026-03-10 10:00:00", conid="P2", qty=1, open_close="C",
          pnl=10.0, underlying="GOOG")
    _fill(conn, "21", "201", "2026-03-10 10:00:00", conid="P3", expiry="2026-10-16",
          underlying="GOOG")
    roll, closed = _cards(conn)
    rows = {card.opening.underlying: lifecycle_data(card, {}, today=date(2026, 12, 1))
            for card in (roll, closed)}
    assert {under: row["label"] for under, row in rows.items()} == {
        "META": "Short put", "GOOG": "Put calendar"}
    assert [e["label"] for e in rows["GOOG"]["events"]] == ["Roll"]
    assert [row["label"] for row in holdings_data([roll], {}, [])] == ["Put calendar"]
    assert fill_shapes([roll, closed]) == {"10": "Short put", "20": "Put calendar"}


def test_a_contract_filled_through_several_orders_is_one_leg_of_its_shape(conn):
    """A scale-in, or an order resubmitted after a partial fill, fills one contract
    through two orders inside the window. The shape is named over the contracts the
    event holds, so it is the one a single order of them would be: a put sold
    twice is a Short put, a strangle sold twice a Strangle, and the strategy
    ranking files their closes under that name."""
    from optjournal.strategies import fill_shapes

    _fill(conn, "t1", "1", "2026-09-01 10:00:00")
    _fill(conn, "t2", "2", "2026-09-01 10:00:30")
    _fill(conn, "t3", "3", "2026-09-05 10:00:00", qty=2, open_close="C", proceeds=-100.0,
          pnl=120.0)
    for trade, order, at in (("s1", "11", "10:00:00"), ("s3", "13", "10:00:40")):
        _fill(conn, trade, order, f"2026-09-02 {at}", conid="Q1", underlying="AAPL",
              strike=200.0)
        _fill(conn, f"{trade}c", f"{order}0", f"2026-09-02 {at}", conid="Q2",
              underlying="AAPL", put_call="C", strike=260.0)
    drawn = {card.opening.underlying: card for card in _cards(conn)}
    assert {under: card.opening.label for under, card in drawn.items()} == {
        "META": "Short put", "AAPL": "Strangle"}
    assert fill_shapes(list(drawn.values())) == {"t3": "Short put"}


def test_a_contract_sold_and_bought_back_inside_the_window_is_its_close(conn):
    """A roll closes one contract and opens another. One put sold and bought back
    45 seconds later closed the contract it opened, so the event is that put's
    close, and it books what the buyback realised."""
    _fill(conn, "s1", "31", "2026-09-01 10:00:00")
    _fill(conn, "s2", "32", "2026-09-01 10:00:45", qty=1, open_close="C", proceeds=-100.0,
          pnl=14.0)
    (card,) = _cards(conn)
    assert card.is_decided, "premise: the put is flat"
    assert [(event.shape, event.kind, event.label) for event in card.events] == [
        ("Short put", "close", "Short put close")]
    assert card.events[0].realized_pnl == _usd(14.0)


def test_an_open_card_with_nothing_closed_reports_no_realised_pnl(conn):
    """No leg has closed anything, so there is nothing realised: None, not a
    zero that would read as a scratch."""
    _fill(conn, "t1", "10", "2026-08-03 11:11:19")
    (card,) = _cards(conn)
    assert not card.is_decided
    assert card.realized_pnl is None


def test_a_rolled_loser_scratched_at_the_end_is_a_loss_on_its_card(conn):
    """A card's outcome is the SUM of its fills, not its final leg. Sell a put, go
    down 1200, roll out, scratch the last leg at +50: one decided card reading
    -1150, where the last leg alone reads +50 and would let any loser be rolled
    into a win."""
    _fill(conn, "t1", "10", "2026-07-24 10:00:00")
    _fill(conn, "t2", "11", "2026-08-20 10:00:00", qty=1, open_close="C", pnl=-1200.0)
    _fill(conn, "t3", "11", "2026-08-20 10:00:00", conid="P2", expiry="2026-10-16")
    _fill(conn, "t4", "12", "2026-09-18 10:00:00", conid="P2", expiry="2026-10-16",
          qty=1, open_close="C", pnl=50.0)
    (card,) = _cards(conn)
    assert card.is_decided
    assert card.closed_at == "2026-09-18 10:00:00", (
        "closed where the decision finished, with the last contract, so the card "
        "claims no outcome in a month the position was still open")
    assert card.realized_pnl == _usd(-1150.0)


def test_unrelated_contracts_never_share_a_card(conn):
    _fill(conn, "t1", "10", "2026-07-24 10:35:01", underlying="TSLA", conid="T1")
    _fill(conn, "t2", "11", "2026-08-03 11:11:19")
    assert len(_cards(conn)) == 2


def test_a_roll_chains_its_episodes_into_one_card(conn):
    """A roll closes episode A and opens episode B in one event; sharing an
    episode with each side links the whole chain into one card."""
    _fill(conn, "t1", "10", "2026-07-24 10:00:00")
    _fill(conn, "t2", "11", "2026-08-20 10:00:00", qty=1, open_close="C", pnl=100.0)
    _fill(conn, "t3", "11", "2026-08-20 10:00:00", conid="P2", expiry="2026-10-16")
    (card,) = _cards(conn)
    assert not card.is_decided, "the rolled-into leg is still open"
    assert card.closed_at is None
    assert card.realized_pnl == _usd(100.0), "the closed near leg counts already"
    assert [event.label for event in card.events] == ["Short put", "Roll"]


def test_a_card_counts_the_times_it_was_rolled(conn):
    """The Trades row says how often a position was rolled, so the count is the
    card's: one per roll event, and none for a position opened and closed."""
    _fill(conn, "t1", "10", "2026-07-24 10:00:00")
    _fill(conn, "t2", "11", "2026-08-20 10:00:00", qty=1, open_close="C", pnl=100.0)
    _fill(conn, "t3", "11", "2026-08-20 10:00:00", conid="P2", expiry="2026-10-16")
    _fill(conn, "t4", "12", "2026-10-09 10:00:00", conid="P2", expiry="2026-10-16",
          qty=1, open_close="C", pnl=50.0)
    _fill(conn, "t5", "12", "2026-10-09 10:00:00", conid="P3", expiry="2026-11-20")
    _fill(conn, "t6", "13", "2026-11-10 10:00:00", conid="P3", expiry="2026-11-20",
          qty=1, open_close="C", pnl=20.0)
    _fill(conn, "t7", "20", "2026-07-24 10:35:01", underlying="TSLA", conid="T1")
    _fill(conn, "t8", "21", "2026-08-03 09:55:23", underlying="TSLA", conid="T1",
          qty=1, open_close="C", pnl=30.0)
    rolled = {card.opening.underlying: card for card in _cards(conn)}
    assert [event.kind for event in rolled["META"].events] == [
        "open", "roll", "roll", "close"]
    assert (rolled["META"].rolls, rolled["TSLA"].rolls) == (2, 0)


def test_a_card_holds_only_its_own_positions_expiry(conn):
    """Two positions expiring together: IBKR's expirations share a timestamp, so
    the window groups them, while the campaigns keep the positions apart. Drawn on
    whichever card its first order leads to, one card would carry the other's
    expiry and the other card none. Each card draws its own."""
    _fill(conn, "t1", "1001", "2026-09-01 10:00:00", underlying="SPY")
    _fill(conn, "t2", "1002", "2026-09-20 11:00:00", underlying="SPY", conid="C1",
          put_call="C", qty=1, proceeds=-80.0)
    _fill(conn, "t3", "9001", "2026-10-16 16:20:00", underlying="SPY", qty=1,
          open_close="C", proceeds=0.0, pnl=115.0, notes="Ep")
    _fill(conn, "t4", "9002", "2026-10-16 16:20:00", underlying="SPY", conid="C1",
          put_call="C", open_close="C", proceeds=0.0, pnl=-80.0, notes="Ep")
    got = {card.campaign.anchor: card for card in _cards(conn)}
    assert {anchor: _ids(card) for anchor, card in got.items()} == {
        "1001": [["1001"], ["9001"]], "1002": [["1002"], ["9002"]]}
    assert [event.label for event in got["1001"].events] == ["Short put", "Short put close"]


def test_an_order_ibkr_generated_is_an_event_apart_from_one_placed_beside_it(conn):
    """A strangle's call bought back a minute before its put expires: nobody
    placed the expiry, so it is not one act with the buyback, however close."""
    _fill(conn, "t1", "1", "2026-10-01 10:00:00", underlying="SPY", expiry="2026-10-16")
    _fill(conn, "t2", "2", "2026-10-01 10:00:00", underlying="SPY", conid="C1",
          put_call="C", strike=600.0, expiry="2026-10-16")
    _fill(conn, "t3", "3", "2026-10-16 16:19:00", underlying="SPY", conid="C1",
          put_call="C", strike=600.0, expiry="2026-10-16", qty=1, open_close="C",
          proceeds=-20.0, pnl=95.0)
    _fill(conn, "t4", "9001", "2026-10-16 16:20:00", underlying="SPY", expiry="2026-10-16",
          qty=1, open_close="C", proceeds=0.0, pnl=115.0, notes="Ep")
    (card,) = _cards(conn)
    assert _ids(card) == [["1", "2"], ["3"], ["9001"]]
    assert [event.label for event in card.events] == [
        "Strangle", "Short call close", "Short put close"]


def test_a_trade_type_keeps_a_cards_orders_without_regrouping_its_events(conn):
    """The window groups every order of the category once, so a trade type drops
    the orders it does not keep from a card's events and leaves the rest grouped
    as the whole card groups them: two 0DTE puts 160s apart, chained by a call
    sold between them, are one event either way."""
    _fill(conn, "t1", "1", "2026-08-03 11:00:00", expiry="2026-08-03")
    _fill(conn, "t2", "2", "2026-08-03 11:01:20", conid="C1", put_call="C", strike=675.0)
    _fill(conn, "t3", "3", "2026-08-03 11:02:40", conid="P2", strike=500.0,
          expiry="2026-08-03")
    (whole,) = _cards(conn)
    (odte,) = _cards(conn, in_scope=is_odte)
    assert (_ids(whole), _ids(odte)) == ([["1", "2", "3"]], [["1", "3"]])
    assert odte.opening.label == "Put vertical"


def test_an_order_on_two_underlyings_is_grouped_by_its_first_fills(conn):
    """The window keys an order on its first fill, as the cards are linked: an
    order whose legs span two underlyings joins the orders placed with it on the
    first one's."""
    _fill(conn, "t1", "1", "2026-08-03 11:11:19")
    _fill(conn, "t2", "2", "2026-08-03 11:11:19", conid="C1", put_call="C", strike=675.0)
    _fill(conn, "t3", "2", "2026-08-03 11:11:20", conid="T1", underlying="TSLA",
          strike=250.0)
    (card,) = _cards(conn)
    assert _ids(card) == [["1", "2"]]
    assert card.opening.label == "3-leg combo"


def test_a_fill_the_statement_gave_no_order_id_is_an_order_of_its_own(conn):
    """A fill with no order id is an order of its own, apart from another such fill
    on its contract: its card draws it as an event, a write-up can be filed on the
    card, the Calendar lists it, the order list lists it with its leg, and the
    Dashboard and the Costs tab count it."""
    _fill(conn, "t1", None, "2026-08-03 11:11:19")
    book = Books(conn)["OPT"]
    (card,) = _cards(conn)
    assert [event.label for event in card.events] == ["Short put"]
    assert event_data(card.events[0])["order_ids"] == []
    assert card.campaign.key is not None
    assert position_count(book.campaigns, in_scope=EVERYTHING.has_episode) == 1
    _fill(conn, "t2", None, "2026-08-20 15:00:00", qty=1, open_close="C",
          proceeds=-40.0, pnl=75.0)
    book = Books(conn)["OPT"]
    (card,) = _cards(conn)
    assert [event.label for event in card.events] == ["Short put", "Short put close"]
    assert [event.label for event in calendar_events(
        book.campaigns, orders(conn, "OPT"), book.fills)] == ["Short put close", "Short put"]
    assert [(order.ib_order_id, [leg.quantity for leg in order.legs])
            for order in orders(conn, "OPT")] == [(None, [1]), (None, [-1])]
    assert month_stats(conn, None).orders == 2
    assert [cost.orders for cost in build_costs(conn, scope=FillScope()).by_category] == [2]


# ---------------------------------------------------------- counting positions


def test_a_strangle_is_one_open_position_not_two(conn):
    """An episode is per CONTRACT, so counting episodes reads "open 5" for two
    strangles and a LEAP. Five open contracts is a true number; five open
    positions is not, and Holdings groups the same book into three cards.
    """
    _fill(conn, "t1", "10", "2026-08-03 11:11:00")
    _fill(conn, "t2", "10", "2026-08-03 11:11:00", conid="C1", put_call="C", strike=675.0)
    (card,) = _cards(conn)
    assert not card.is_decided
    assert position_count(Books(conn)["OPT"].campaigns, in_scope=EVERYTHING.has_episode) == 1
    assert len({e.conid for e in card.campaign.episodes}) == 2, (
        "the control: the position really does hold two contracts, so the "
        "count of 1 is a grouping and not a dropped leg"
    )


def test_a_position_its_scope_filtered_out_draws_no_card(conn):
    """A trade-type scope must survive: a position whose episodes were all
    filtered out draws no card, as it counts for nothing
    (test_campaigns.test_the_count_applies_a_scope)."""
    _fill(conn, "t1", "10", "2026-08-03 11:11:00")
    assert _cards(conn), "the control"
    assert _cards(conn, in_scope=lambda e: False) == []


# ---------------------------------------------------------- what a card holds


def _row(conid: str, unrealized: Money | None, *, value: Money | None = None) -> Snapshot:
    """A held contract's row on the newest statement, carrying the figures a card
    reads off it."""
    return Snapshot(
        broker="ibkr", account_id="U1", report_date="2026-10-13", conid=conid,
        symbol="CRWD P", asset_category="OPT", underlying_symbol="CRWD", put_call="P",
        strike=500.0, expiry="2026-11-20", multiplier=100.0, position=-1,
        mark_price=1.0, value=value, cost_basis=None, cost_basis_price=None,
        unrealized=unrealized, side="Short", open_date_time=None, currency="USD",
        fx_rate_to_base=0.9)


def _strangle(conn) -> None:
    _fill(conn, "t1", "1", "2026-10-14 10:38:17", underlying="CRWD")
    _fill(conn, "t2", "2", "2026-10-14 10:38:17", underlying="CRWD", conid="C1",
          put_call="C", strike=600.0)


def test_an_open_card_has_no_unrealised_figure_until_every_held_leg_is_marked(conn):
    """A position opened since the newest statement has no row in it, and a sum of
    the rows found would print "Unrealised €0.00" on a strangle sold that morning,
    which reads as break-even. A partial sum is the same lie on one leg, so the
    figure is the whole sum or nothing. Zero stays a reading.
    """
    _strangle(conn)

    def unrealised(marks):
        (card,) = _cards(conn, marks={("U1", conid): _row(conid, mark)
                                      for conid, mark in marks.items()})
        return card.unrealized

    put_mark = Money(base=-90.0, native=-100.0, currency="USD")
    call_mark = Money(base=45.0, native=50.0, currency="USD")
    flat = Money(base=0.0, native=0.0, currency="USD")
    assert unrealised({}) is None, "no mark at all was summed to a figure"
    assert unrealised({"P1": put_mark}) is None, "one leg's mark stood for both"
    assert unrealised({"P1": put_mark, "C1": None}) is None, (
        "a row with no figure was read as zero")
    assert unrealised({"P1": put_mark, "C1": call_mark}) == Money(
        base=-45.0, native=-50.0, currency="USD")
    assert unrealised({"P1": flat, "C1": flat}).base == 0.0


def test_a_closed_card_carries_no_unrealised_figure(conn):
    """Nothing is held, so there is nothing to mark, whatever the snapshot says."""
    _fill(conn, "t1", "10", "2026-07-24 10:35:01", underlying="TSLA")
    _fill(conn, "t2", "11", "2026-08-03 09:55:23", underlying="TSLA", qty=1,
          open_close="C", pnl=10.0)
    (card,) = _cards(conn, marks={("U1", "P1"): _row("P1", _usd(1.0))})
    assert card.is_decided and card.unrealized is None


def test_a_holdings_cards_value_is_what_the_statement_values_the_rows_it_groups_at(conn):
    """Holdings prints it over the card's rows, so it sums those the statement
    lists and no other, charged from them as each row's own value is: a row no
    card holds, a contract with no fill on record, is in no card's."""
    from optjournal.strategies import book_cards, holdings_data

    _strangle(conn)
    worth = Money(base=-90.0, native=-100.0, currency="USD")
    book = Books(conn)["OPT"]
    (card,) = position_groups(book.campaigns, orders(conn, "OPT"), marks={})
    claims = book_cards([card], book.report.newest())
    rows = [_row("P1", None, value=worth), _row("X9", None, value=_usd(-700.0))]
    (held,) = holdings_data([card], claims, rows)
    assert held["value"] == worth.payload()


def test_two_holdings_cards_on_one_underlying_each_sum_their_own_rows(conn):
    """A CRWD put and a CRWD call sold a week apart are two decisions on one name,
    so two cards, and each sums the row it holds, not every row on the name."""
    from optjournal.strategies import book_cards, holdings_data

    _fill(conn, "t1", "1", "2026-10-07 10:00:00", underlying="CRWD")
    _fill(conn, "t2", "2", "2026-10-14 10:00:00", underlying="CRWD", conid="C1",
          put_call="C", strike=600.0)
    book = Books(conn)["OPT"]
    cards = position_groups(book.campaigns, orders(conn, "OPT"), marks={})
    claims = book_cards(cards, book.report.newest())
    rows = [_row("P1", None, value=_usd(-100.0)), _row("C1", None, value=_usd(-300.0))]
    assert sorted((h["label"], h["value"]["base"])
                  for h in holdings_data(cards, claims, rows)) == [
        ("Short call", -300.0), ("Short put", -100.0)]


def test_a_book_row_finds_its_card_whichever_walk_of_the_journal_named_its_episode(conn):
    """A position's newest episode is the same episode however many times the
    journal is walked, so a newest from one walk names the card another drew.
    Matched by object identity, every row read as held by no card."""
    from optjournal.strategies import book_cards

    _fill(conn, "t1", "1", "2026-03-10 10:00:00", expiry="2026-06-19")
    one, two = Books(conn)["OPT"], Books(conn)["OPT"]
    (card,) = position_groups(one.campaigns, orders(conn, "OPT"), marks={})
    assert {position: drawn.anchor for position, drawn in book_cards(
        [card], two.report.newest()).items()} == {Position("U1", "P1"): card.anchor}


def test_an_opening_event_ships_no_realised_pnl_and_a_close_ships_its_own(conn):
    """An opening realises nothing, so its card says nothing rather than
    "realised 0.00" beside the credit; the close it led to keeps IBKR's figure."""
    _fill(conn, "t1", "1", "2026-08-03 11:11:19", pnl=0.0)
    _fill(conn, "t2", "2", "2026-08-20 15:00:00", qty=1, open_close="C",
          proceeds=-40.0, pnl=75.0)
    (card,) = _cards(conn)
    opened, closed = (event_data(event) for event in card.events)
    assert opened["realized_pnl"] is None
    assert closed["realized_pnl"] is not None and closed["realized_pnl"]["native"] == 75.0
