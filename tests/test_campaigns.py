"""Tests for the campaign unit: which episodes were one decision.

Every case here runs against literals, real episodes built by hand, with no
SQLite, no statement and no fixture, because `campaigns.py` opens no database.
"""

from __future__ import annotations

import pytest

from optjournal.campaigns import (
    cluster_orders,
    link,
    named,
    open_by_underlying,
    position_count,
    took,
)
from optjournal.fills import OrderId, fill_key, fill_of
from optjournal.history import STATUS_CLOSED, STATUS_OPEN, Episode
from optjournal.money import Money
from optjournal.scope import EVERYTHING
from optjournal.stored import Fill, OrderLeg


def _fill(trade_id="", **over) -> Fill:
    """A fill as stored, known by its id alone unless `over` says more."""
    return Fill(**{
        "trade_id": trade_id, "ib_order_id": None, "account_id": "", "trade_date": "",
        "date_time": None, "asset_category": "OPT", "symbol": "", "conid": None,
        "underlying_symbol": None, "put_call": None, "strike": None, "expiry": None,
        "buy_sell": None, "open_close": "", "notes": None,
        "quantity": 0, "trade_price": None, "currency": "USD", "fx_rate_to_base": 1.0,
        "proceeds": None, "commission": None, "taxes": None, "realized_pnl": None,
        "fx_rate_estimated": 0, **over})


#: A fill known by its id alone: no time, no marker, no money.
_FILL = _fill()


def _ep(conid, trade_ids, *, closed=True):
    """A round trip in `conid` holding these fills, closed unless `closed` is False."""
    zero = Money(base=0.0, native=0.0, currency="USD")
    return Episode(conid=conid, symbol="", asset_category="OPT", currency="USD",
                   account_id="U1", status=STATUS_CLOSED if closed else STATUS_OPEN,
                   realized_pnl=zero, commission=zero, proceeds=zero,
                   fill_parts=dict.fromkeys(trade_ids, _FILL))


def _o(order_id):
    """An order, named by its id in the account `_ep` defaults to."""
    return OrderId("", order_id)


def _orders(order_of_trade):
    """Each trade's order, named as `_o` names it."""
    return {tid: _o(oid) for tid, oid in order_of_trade.items()}


def _groups(groups):
    """Decisions as `cluster_orders` returns them, of orders named as `_o` names them."""
    return [tuple(map(_o, group)) for group in groups]


def _events(groups):
    """A campaign's events, of orders named as `_o` names them."""
    return tuple(_groups(groups))


def _one_group(*order_ids):
    """Every named order as ONE decision, the shape a combo or a roll has."""
    return _groups([order_ids])


def _at(camp, eps):
    """Where in `eps` each of the campaign's episodes is."""
    return tuple(next(i for i, ep in enumerate(eps) if ep is held) for held in camp.episodes)


# ------------------------------------------------------------------ the window


def test_an_order_without_an_underlying_is_never_merged():
    """IBKR can report a combo exercise spanning several underlyings. The
    heuristic only trusts itself where it can see one, so such an order stays
    alone rather than being folded into whatever filled beside it."""
    groups = cluster_orders([
        (_o("1"), "2026-08-03 11:11:19", "META"),
        (_o("2"), "2026-08-03 11:11:19", None),
    ], standalone=())
    assert len(groups) == 2


def test_an_order_without_a_time_is_never_merged():
    groups = cluster_orders([
        (_o("1"), "2026-08-03 11:11:19", "META"),
        (_o("2"), None, "META"),
    ], standalone=())
    assert len(groups) == 2


def test_orders_the_broker_generated_are_grouped_only_with_each_other():
    """IBKR stamps every expiration at 16:20:00, each under its own order id.
    Nobody placed one, so it is never one placement with an order someone
    placed, in the same second or not; two expirations are one group, for the
    event they are on a card holding both (`link` joins nothing through them)."""
    items = [(_o("9001"), "2026-10-16 16:20:00", "SPY"),
             (_o("9002"), "2026-10-16 16:20:00", "SPY"),
             (_o("5"), "2026-10-16 16:20:00", "SPY"),
             (_o("6"), "2026-10-16 16:20:30", "SPY")]
    assert len(cluster_orders(items, standalone=())) == 1, "the control: the window alone merges"
    assert sorted(cluster_orders(items, standalone={_o("9001"), _o("9002")})) == _groups([
        ("5", "6"), ("9001", "9002")])


def test_expirations_at_one_instant_join_no_positions():
    """A short put opened in September and a long call opened three weeks later
    both expire at 16:20:00, so the window would join them into ONE decision.
    Each order IBKR generated joins only the contracts it filled itself, so they
    are two positions, each with its own expiry as an event."""
    eps = [_ep("P", ["t1", "t3"]), _ep("C", ["t2", "t4"])]
    orders = _orders({"t1": "1", "t2": "2", "t3": "9001", "t4": "9002"})
    groups = _groups([("1",), ("2",), ("9001", "9002")])
    assert len(link(eps, order_groups=groups, order_of_trade=orders,
                    standalone=(), links=())) == 1, "the control"
    camps = link(eps, order_groups=groups, order_of_trade=orders,
                 standalone={_o("9001"), _o("9002")}, links=())
    assert [c.events for c in camps] == [_events([("1",), ("9001",)]),
                                         _events([("2",), ("9002",)])]


def test_a_spreads_legs_expiring_together_are_one_event():
    """A vertical opened as one decision expires as two IBKR orders at one
    instant, which are one event on its one card."""
    eps = [_ep("P1", ["t1", "t3"]), _ep("P2", ["t2", "t4"])]
    (camp,) = link(eps, order_groups=_groups([("1", "2"), ("9001", "9002")]),
                   order_of_trade=_orders({"t1": "1", "t2": "2", "t3": "9001", "t4": "9002"}),
                   standalone={_o("9001"), _o("9002")}, links=())
    assert camp.events == _events([("1", "2"), ("9001", "9002")])


# ------------------------------------------------------------------- the union


def test_a_spread_is_one_decision_though_it_is_two_contracts():
    """No roll involved, and still wrong on the episode unit. A put vertical whose
    legs closed at a gain and a loss is one win PLUS one loss on that unit, and
    it is one card."""
    eps = [_ep("A", ["t1", "t2"]),
           _ep("B", ["t3", "t4"])]
    (camp,) = link(eps, order_groups=_one_group("open", "close"),
                   order_of_trade=_orders({"t1": "open", "t3": "open",
                                   "t2": "close", "t4": "close"}), standalone=(), links=())
    assert _at(camp, eps) == (0, 1)


def test_a_spread_closed_by_two_orders_on_two_days_is_still_one_decision():
    """The grouping has to be transitive. A vertical opened as one order and closed
    by two separate orders on separate days would otherwise make TWO cards sharing
    a contract, double-counting the position's P&L.
    """
    eps = [_ep("A", ["t1", "t3"]),
           _ep("B", ["t2", "t4"])]
    camps = link(
        eps,
        # Three separate decisions by the window: the open, then each close on
        # its own day. Only the shared OPEN ties the two legs together.
        order_groups=_groups([("open",), ("close1",), ("close2",)]),
        order_of_trade=_orders({"t1": "open", "t2": "open",
                        "t3": "close1", "t4": "close2"}), standalone=(), links=()
    )
    assert len(camps) == 1, "one position, not two cards sharing a contract"


def test_re_entering_the_same_contract_is_a_new_decision():
    """Closing a position and opening the same contract again later are two
    decisions. This is why the union is by ORDER rather than by contract: a
    conid-keyed rule would fuse the completed round trip with the re-entry,
    leaving it undecided and dropping a real outcome from the scoreboard."""
    eps = [_ep("A", ["t1", "t2"]),
           _ep("A", ["t3"], closed=False)]
    camps = link(eps, order_groups=_groups([("first",), ("again",)]),
                 order_of_trade=_orders({"t1": "first", "t2": "first", "t3": "again"}),
                 standalone=(), links=())
    assert len(camps) == 2
    assert [[e.is_closed for e in c.episodes] for c in camps] == [[True], [False]]


def test_a_fill_through_zero_is_two_decisions_not_a_roll():
    """Long 2 calls, then one SELL 3 (IBKR `C;O`): the long closed and a short
    opened, in the same contract, by the same fill.

    `history.py` splits that fill across the two episodes, so both hold its
    trade id and one order touches both. A roll or a spread joins DIFFERENT
    contracts; an order touching two episodes of the SAME contract has reversed
    the position, and the finished long is an outcome of its own rather than
    cash in flight inside the short.
    """
    eps = [_ep("C1", ["t1", "t2"]),
           _ep("C1", ["t2"], closed=False)]
    camps = link(eps, order_groups=_groups([("open",), ("flip",)]),
                 order_of_trade=_orders({"t1": "open", "t2": "flip"}), standalone=(), links=())
    assert len(camps) == 2
    assert [[e.is_closed for e in c.episodes] for c in camps] == [[True], [False]]


def test_a_group_that_joins_nothing_lends_neither_side_its_other_order():
    """Sell a long, buy the same contract back 30 seconds later under a second
    order: one window group on one contract, so it joins nothing. The Trades tab
    reaches a campaign through its orders, so a campaign listing every order of
    the group would draw both orders whole in both cards. Each lists the orders
    of its own fills, and answers to the lowest of them."""
    eps = [_ep("C1", ["t1", "t2"]), _ep("C1", ["t3", "t4"])]
    camps = link(eps, order_groups=_groups([("1001",), ("1002", "1003"), ("1004",)]),
                 order_of_trade=_orders({"t1": "1001", "t2": "1002", "t3": "1003",
                                 "t4": "1004"}), standalone=(), links=())
    assert [c.events for c in camps] == [
        _events([("1001",), ("1002",)]), _events([("1003",), ("1004",)])]
    assert [c.anchor for c in camps] == ["1001", "1003"]


def _part(trade_id, order, quantity, open_close, at, price, *, proceeds=0.0, pnl=0.0):
    """The part of a fill of `order` on C1 an episode took."""
    return _fill(trade_id, ib_order_id=order, conid="C1", trade_date=at[:10], date_time=at,
                 quantity=quantity, open_close=open_close, trade_price=price,
                 proceeds=Money(base=proceeds, native=proceeds, currency="USD"),
                 commission=Money(base=-1.0, native=-1.0, currency="USD"),
                 realized_pnl=Money(base=pnl, native=pnl, currency="USD"))


#: An order leg on C1 as `trade_legs` reads it; `OrderLeg.over` replaces its sums.
_LEG = OrderLeg(
    broker="ibkr", ib_order_id="flip", conid="C1", account_id="", asset_category="OPT",
    symbol="C1", underlying_symbol="SPY", put_call="P", strike=500.0, expiry="2026-10-16",
    multiplier=100.0, buy_sell="SELL", open_close="C;O", currency="USD", fills=0,
    first_fill_at=None, last_fill_at=None, trade_date="", last_trade_date="", quantity=0,
    avg_price=None, proceeds=None, commission=Money(base=0.0, native=0.0, currency="USD"),
    realized_pnl=None, fx_rate_estimated=0, settled=1)


def _share(camp, order):
    """What `camp` took of `order`'s leg on C1, as a card draws it."""
    return _LEG.over(took(camp.episodes)[_o(order)]["C1"])


def test_a_leg_two_campaigns_took_is_divided_by_the_fills_each_took():
    """One order filled C at 1.50, then C;O at 1.60 through zero: the long took
    the first fill and the closing half of the second, the short the opening
    half. Each campaign took its own fill parts of that leg, and draws it as
    those make it: summed, counted and dated from them, read as what it took
    first."""
    eps = [_ep("C1", ["t1", "t2", "t3"]), _ep("C1", ["t3", "t4"])]
    eps[0].fill_parts = {
        "t1": _part("t1", "open", 2, "O", "2026-09-10 10:00:00", 1.0, proceeds=-200.0),
        "t2": _part("t2", "flip", -1, "C", "2026-09-15 10:00:00", 1.5, proceeds=150.0,
                    pnl=48.0),
        "t3": _part("t3", "flip", -1, "C", "2026-09-15 10:00:01", 1.6, proceeds=160.0,
                    pnl=47.0),
    }
    eps[1].fill_parts = {
        "t3": _part("t3", "flip", -1, "O", "2026-09-15 10:00:01", 1.6, proceeds=160.0),
        "t4": _part("t4", "out", 1, "C", "2026-09-20 10:00:00", 1.0, proceeds=-100.0,
                    pnl=40.0),
    }
    camps = link(eps, order_groups=_groups([("open",), ("flip",), ("out",)]),
                 order_of_trade=_orders({"t1": "open", "t2": "flip", "t3": "flip",
                                 "t4": "out"}), standalone=(), links=())
    usd = lambda amount: Money(base=amount, native=amount, currency="USD")  # noqa: E731
    long, short = (_share(c, "flip") for c in camps)
    assert (long.quantity, long.fills, long.proceeds, long.commission, long.realized_pnl,
            long.first_fill_at, long.last_fill_at, long.open_close) == (
        -2, 2, usd(310.0), usd(-2.0), usd(95.0),
        "2026-09-15 10:00:00", "2026-09-15 10:00:01", "C")
    assert long.avg_price == pytest.approx(1.55)
    assert (short.quantity, short.fills, short.proceeds, short.commission,
            short.realized_pnl, short.avg_price, short.first_fill_at, short.open_close) == (
        -1, 1, usd(160.0), usd(-1.0), usd(0.0), 1.6, "2026-09-15 10:00:01", "O")
    assert [set(took(c.episodes)) for c in camps] == [{_o("open"), _o("flip")},
                                              {_o("flip"), _o("out")}]


def test_a_share_holding_both_halves_of_a_split_counts_that_execution_once():
    """A card counts every execution it draws. When a hand link puts both sides
    of a reversal in one campaign while another campaign took an earlier fill of
    the same order, the leg is still divided, and the one execution whose two
    halves it holds is one fill, not two."""
    eps = [_ep("C1", ["t1"]), _ep("C1", ["t2", "t5"]), _ep("C1", ["t2", "t3", "t6"])]
    eps[0].fill_parts = {"t1": _part("t1", "x", -1, "C", "2026-09-15 10:00:00", 1.0)}
    eps[1].fill_parts = {"t2": _part("t2", "x", -1, "C", "2026-09-15 10:00:01", 1.0),
                         "t5": _part("t5", "y", 1, "C", "2026-09-16 10:00:00", 1.0)}
    eps[2].fill_parts = {"t2": _part("t2", "x", -1, "O", "2026-09-15 10:00:01", 1.0),
                         "t3": _part("t3", "x", -1, "O", "2026-09-15 10:00:02", 1.0),
                         "t6": _part("t6", "z", 1, "O", "2026-09-17 10:00:00", 1.0)}
    camps = link(eps, order_groups=_groups([("x",), ("y",), ("z",)]),
                 order_of_trade=_orders({"t1": "x", "t2": "x", "t3": "x", "t5": "y",
                                 "t6": "z"}),
                 links=[("t:t5", "t:t6")], standalone=())
    fills = sorted(_share(c, "x").fills for c in camps)
    assert fills == [1, 2], "t1 in one card; t2 (both halves) and t3 in the other"


def test_a_share_reads_as_what_it_took_first():
    """A share holding a closing AND an opening fill reads as the first: by time,
    and of one split execution's two halves, the closing one."""
    eps = [_ep("C1", ["t1", "t3"]), _ep("C1", ["t2"]), _ep("C1", ["t4", "t6"])]
    eps[0].fill_parts = {"t1": _part("t1", "x", -1, "C", "2026-09-15 10:00:02", 1.0),
                         "t3": _part("t3", "x", -1, "O", "2026-09-15 10:00:00", 1.0)}
    eps[1].fill_parts = {"t2": _part("t2", "x", -1, "O", "2026-09-15 10:00:01", 1.0)}
    # Both halves of one split execution: the opening half is listed first.
    eps[2].fill_parts = {"t4": _part("t4", "y", 1, "O", "2026-09-20 10:00:00", 1.0),
                         "t6": _part("t4", "y", 2, "C", "2026-09-20 10:00:00", 1.0)}
    x = dict.fromkeys(("t1", "t2", "t3"), "x") | {"t4": "y", "t6": "y"}
    camps = link(eps, order_groups=_groups([("x",), ("y",)]), order_of_trade=_orders(x),
                 standalone=(), links=())
    assert [_share(c, "x").open_close for c in camps[:2]] == ["O", "O"], (
        "its 10:00:00 fill opened")
    assert _share(camps[2], "y").open_close == "C", "the closing half was taken first"


def test_a_flip_placed_with_another_contract_is_still_one_decision():
    """The same-contract exception only covers a group of ONE contract. A
    reversal filled in the same second as a leg on another contract is a
    multi-leg placement, and the group joins all of it."""
    eps = [_ep("C1", ["t1", "t2"]),
           _ep("C1", ["t2"], closed=False),
           _ep("P1", ["t3"], closed=False)]
    (camp,) = link(eps, order_groups=_groups([("open",), ("flip", "hedge")]),
                   order_of_trade=_orders({"t1": "open", "t2": "flip", "t3": "hedge"}),
                   standalone=(), links=())
    assert _at(camp, eps) == (0, 1, 2)


def test_an_episode_no_order_reached_is_its_own_decision():
    """The LEAP: held from before the archive begins, so it has no fills at all
    and no order to group by. Still a position, and dropping it would
    undercount the book by exactly the position with the most history in it."""
    eps = [_ep("LEAP", [], closed=False)]
    (camp,) = link(eps, order_groups=[], order_of_trade={}, standalone=(), links=())
    assert _at(camp, eps) == (0,)
    assert camp.events == ()


def test_every_episode_lands_in_exactly_one_campaign():
    """The partition invariant: an episode counted twice or dropped would move the
    position count and the strategy ranking without moving the money."""
    eps = [_ep(str(i), [f"t{i}"], closed=bool(i % 2)) for i in range(6)]
    camps = link(eps, order_groups=_groups([("a",), ("b",)]),
                 order_of_trade=_orders({"t0": "a", "t1": "a", "t2": "b"}), standalone=(), links=())
    seen = [i for c in camps for i in _at(c, eps)]
    assert sorted(seen) == list(range(6))
    assert len(seen) == len(set(seen)), "an episode landed in two campaigns"


# ---------------------------------------------------------- counting positions


def test_two_accounts_placing_inside_the_window_hold_two_positions():
    """A position is held in one account. U1 selling a SPY put and U2 a SPY call
    thirty seconds later fall inside the window, and are two bets, not a
    strangle spanning both accounts."""
    eps = [_ep("P1", ["t1"], closed=False), _ep("C1", ["t2"], closed=False)]
    eps[0].account_id, eps[1].account_id = "U1", "U2"
    put, call = OrderId("U1", "1"), OrderId("U2", "2")
    groups = cluster_orders([(put, "2026-09-02 10:00:00", "SPY"),
                             (call, "2026-09-02 10:00:30", "SPY")], standalone=())
    assert groups == [(put, call)], "the control: the window joins the two orders"
    camps = link(eps, order_groups=groups, order_of_trade={"t1": put, "t2": call},
                 standalone=(), links=())
    assert position_count(camps, in_scope=EVERYTHING.has_episode) == 2


def test_a_strangle_allocated_to_two_accounts_is_a_card_in_each():
    """One order allocated to two accounts belongs to two cards (the module
    docstring): each account holds a strangle of its own."""
    eps = [_ep("P1", ["t1"], closed=False), _ep("C1", ["t2"], closed=False),
           _ep("P1", ["t3"], closed=False), _ep("C1", ["t4"], closed=False)]
    for ep, account in zip(eps, ("U1", "U1", "U2", "U2"), strict=True):
        ep.account_id = account
    orders = {"t1": OrderId("U1", "put"), "t2": OrderId("U1", "call"),
              "t3": OrderId("U2", "put"), "t4": OrderId("U2", "call")}
    camps = link(eps, order_groups=[tuple(orders.values())], order_of_trade=orders,
                 standalone=(), links=())
    assert sorted(_at(c, eps) for c in camps) == [(0, 1), (2, 3)]


def test_a_decided_position_is_not_an_open_one():
    eps = [_ep("A", ["t1"])]
    camps = link(eps, order_groups=_one_group("o"), order_of_trade=_orders({"t1": "o"}),
                 standalone=(), links=())
    assert position_count(camps, in_scope=EVERYTHING.has_episode) == 0


def test_the_count_applies_a_scope():
    """A trade-type filter counts only the open positions holding an episode it
    keeps."""
    eps = [_ep("A", ["t1"], closed=False), _ep("B", ["t2"], closed=False)]
    camps = link(eps, order_groups=_groups([("a",), ("b",)]),
                 order_of_trade=_orders({"t1": "a", "t2": "b"}), standalone=(), links=())
    assert position_count(camps, in_scope=EVERYTHING.has_episode) == 2, "the control"
    assert position_count(camps, in_scope=lambda e: e.conid == "A") == 1
    assert position_count(camps, in_scope=lambda e: False) == 0


# ------------------------------------------------------------------- the anchor


def test_the_anchor_is_the_decisions_lowest_order_id():
    """A campaign's stable handle, the one the page finds its card by.

    Its episodes cannot be one, because every ingest rebuilds them. An order id is
    IBKR's own and names one placement forever.
    """
    campaigns = link(
        [_ep("C1", ["T1"]), _ep("C2", ["T2"])],
        order_groups=_one_group("1241544750", "1241544513"),
        order_of_trade=_orders({"T1": "1241544750", "T2": "1241544513"}), standalone=(), links=()
    )
    assert len(campaigns) == 1
    assert campaigns[0].anchor == "1241544513"


def test_a_roll_added_later_does_not_move_the_anchor():
    """The property that makes it a key: a decision that GROWS keeps its handle.

    A roll opens a new contract under a new, higher order id. If the anchor were
    the newest order, or anything derived from membership, every roll would move
    the handle the page finds the card, and its write-up, by.
    """
    before = link(
        [_ep("C1", ["T1"])],
        order_groups=_one_group("1247248833"),
        order_of_trade=_orders({"T1": "1247248833"}), standalone=(), links=()
    )
    after = link(
        [_ep("C1", ["T1"]), _ep("C2", ["T2"])],
        order_groups=_one_group("1247248833", "1299999999"),
        order_of_trade=_orders({"T1": "1247248833", "T2": "1299999999"}), standalone=(), links=()
    )
    assert before[0].anchor == after[0].anchor == "1247248833"


def test_an_orders_first_fill_at_one_instant_is_the_one_ibkr_numbered_first():
    """Order 100 allocated to two accounts fills both in one second, IBKR's
    execution 999999999 in U2 and 1000000000 in U1. The order's first fill, which
    gives its card the anchor, is the first one IBKR numbered (`fills.taken_first`),
    not the account that sorts first nor the trade id that does as text."""
    eps = [_ep("P1", ["1000000000"], closed=False), _ep("P1", ["999999999"], closed=False)]
    eps[0].account_id, eps[1].account_id = "U1", "U2"
    for ep in eps:
        ep.fill_parts = {tid: _part(tid, "100", -1, "O", "2026-09-02 10:00:00", 1.0)
                         for tid in ep.fill_parts}
    orders = {"1000000000": OrderId("U1", "100"), "999999999": OrderId("U2", "100")}
    u1, u2 = link(eps, order_groups=[tuple(orders.values())], order_of_trade=orders,
                  standalone=(), links=())
    assert (u1.anchor, u2.anchor) == ("t:1000000000", "100")


def test_the_anchor_compares_numerically_not_as_text():
    """`min` on strings ranks '999' above '1000'.

    True of the real ids only because they are all ten digits, which is the kind
    of accident that holds until IBKR issues a shorter one. Asserted on ids of
    different lengths, since equal lengths cannot tell the two orderings apart.
    """
    campaigns = link(
        [_ep("C1", ["T1"]), _ep("C2", ["T2"])],
        order_groups=_one_group("999", "1000"),
        order_of_trade=_orders({"T1": "999", "T2": "1000"}), standalone=(), links=()
    )
    assert campaigns[0].anchor == "999", "text ordering would have chosen 1000"


def test_a_non_numeric_order_id_sorts_last_rather_than_raising():
    """A broker that labels an order 'A17' must not break a page render.

    Numbers first, so the anchor stays IBKR's earliest placement whenever one is
    present, and the odd label is merely last instead of an exception thrown
    halfway through building the payload.
    """
    campaigns = link(
        [_ep("C1", ["T1"]), _ep("C2", ["T2"])],
        order_groups=_one_group("A17", "1000"),
        order_of_trade=_orders({"T1": "A17", "T2": "1000"}), standalone=(), links=()
    )
    assert campaigns[0].anchor == "1000"


def test_a_campaign_with_no_fills_has_no_anchor():
    """The LEAP held from before the archive: a position with no orders.

    None rather than a placeholder, because two such campaigns would collide on
    any placeholder chosen, so `journal.save` refuses them instead of filing both
    under one key.
    """
    campaigns = link([_ep("C1", [])], order_groups=[], order_of_trade={}, standalone=(), links=())
    assert campaigns[0].anchor is None


def test_the_two_halves_of_a_fill_through_zero_are_two_keys():
    """A long held from before the archive, closed by one SELL through zero:
    the closed card's only fill is the closing half, the open card's the
    opening half. Named by the trade id alone, both cards would be filed under it."""
    eps = [_ep("C1", ["t2"]), _ep("C1", ["t2"], closed=False)]
    eps[0].fill_parts = {"t2": _part("t2", "100", -2, "C", "2026-09-02 10:00:00", 1.0)}
    eps[1].fill_parts = {"t2": _part("t2", "100", -1, "O", "2026-09-02 10:00:00", 1.0)}
    closed, opened = link(eps, order_groups=_one_group("100"),
                          order_of_trade=_orders({"t2": "100"}), standalone=(), links=())
    assert (closed.key, opened.key) == (("U1", "t:t2~C"), ("U1", "t:t2"))
    assert (closed.anchor, opened.anchor) == ("t:t2~C", "100")
    find = named([closed, opened])
    assert (find("t:t2~C")[0], find("t:t2")[0]) == (closed, opened)


def test_a_fill_key_names_its_fill_and_an_order_id_names_none():
    """Every reader of a stored key asks `fill_of`, so a key it misreads would be
    a write-up filed on, or looked for on, the wrong fill."""
    assert [fill_of(fill_key("t2")), fill_of(fill_key("t2", closing=True)),
            fill_of("5040")] == ["t2", "t2", None]


# ------------------------------------------------------------ links by hand


def _two_separate_decisions():
    """A put closed at a loss on Monday and a new one opened on Tuesday: a roll
    the window cannot see, because the two orders are a day apart."""
    eps = [_ep("A", ["t1", "t2"]), _ep("B", ["t3", "t4"])]
    groups = _groups([("a1",), ("a2",), ("b1",), ("b2",)])
    orders = _orders({"t1": "a1", "t2": "a2", "t3": "b1", "t4": "b2"})
    return eps, groups, orders


def test_a_roll_the_window_missed_is_one_decision_once_linked_by_hand():
    """Without the link it is two cards, a loss and a win. With it, it is one card,
    the losing roll the module docstring describes."""
    eps, groups, orders = _two_separate_decisions()
    assert len(link(eps, order_groups=groups, order_of_trade=orders, standalone=(), links=())) == 2

    (camp,) = link(eps, order_groups=groups, order_of_trade=orders,
                   links=[("t:t1", "t:t3")], standalone=())
    assert _at(camp, eps) == (0, 1)
    assert camp.links == (("t:t1", "t:t3"),)


def test_a_link_naming_a_fill_no_episode_holds_is_skipped():
    """Another category's fill, say, or an order id whose fill is gone. The row
    is the reader's, so it is left alone rather than raised, and the cards stay
    as the window built them."""
    eps, groups, orders = _two_separate_decisions()
    camps = link(eps, order_groups=groups, order_of_trade=orders,
                 links=[("t:t1", "t:zz"), ("a1", "b1")], standalone=())
    assert len(camps) == 2
    assert all(c.links == () for c in camps)


def test_a_split_spread_roll_keeps_both_legs_of_each_spread_and_follows_its_fills():
    eps = [_ep(contract, ids) for contract, ids in [
        ("A", ["c1"]), ("B", ["c2"]), ("C", ["o1"]), ("D", ["o2"])]]
    order_of_trade = _orders({key: key for ep in eps for key in ep.fill_parts})
    for ep in eps:
        for key in list(ep.fill_parts):
            ep.fill_parts[key] = _fill(key, open_close="C" if key.startswith("c") else "O")

    def cards_with(splits):
        return link(eps, order_groups=[order_of_trade.values()],
                    order_of_trade=order_of_trade, standalone=(), links=(), splits=splits)

    (joined,) = cards_with([])
    pair, = joined.inferred_rolls.values()
    # A later statement adds an earlier partial execution to the close. The
    # correction remains attached to the fills it was originally made on.
    order_of_trade["c0"] = order_of_trade["c1"]
    eps[0].fill_parts["c0"] = _fill("c0", open_close="C")
    old, new = cards_with([pair])
    assert [ep.conid for ep in old.episodes] == ["A", "B"]
    assert [ep.conid for ep in new.episodes] == ["C", "D"]
    assert old.splits == new.splits == (pair,)
    # One broker order explicitly closing and opening is no inferred roll.
    order_of_trade["c1"] = order_of_trade["o1"]
    (combo,) = cards_with([])
    assert not combo.inferred_rolls


def _link_lines(n: int) -> int:
    """Lines `link` runs, helpers included, for `n` round trips on one contract
    whose orders are one 90-second chain, scalping-style."""
    import sys

    from optjournal import campaigns

    eps = [_ep("C1", [f"o{k}", f"c{k}"]) for k in range(n)]
    orders = _orders({f"{side}{k}": f"{side}{k}" for k in range(n) for side in "oc"})
    chain = [tuple(orders.values())]
    count = 0

    def local(frame, event, arg):
        nonlocal count
        count += event == "line"
        return local

    sys.settrace(lambda frame, event, arg: (
        local if frame.f_code.co_filename == campaigns.__file__ else None))
    try:
        assert len(link(eps, order_groups=chain, order_of_trade=orders,
                        standalone=(), links=())) == n
    finally:
        sys.settrace(None)
    return count


def test_a_long_window_chain_costs_its_length_not_its_square():
    """A scalper's day is one window chain of hundreds of orders, and reading an
    anchor across every order of a card's groups would make the linkage grow with
    the square of its length. Counted in lines run rather than timed. Three times
    the chain is about three times the work."""
    small, large = _link_lines(50), _link_lines(150)
    assert large < 4 * small, (small, large)


def test_the_header_names_each_open_underlying_once_nearest_expiry_first():
    """The dateline reads the campaigns, not the newest statement's snapshot, which
    misses a position sold since. A position is named once its fill is in, a
    strangle is one name, a closed one is none, and the soonest expiry leads."""
    def ep(conid, under, expiry, trade, closed=False):
        e = _ep(conid, [trade], closed=closed)
        e.underlying_symbol, e.symbol, e.expiry = under, conid, expiry
        return e

    eps = [ep("T1", "TSLA", "2027-06-17", "t1"),
           ep("Q1", "QQQ", "2026-10-30", "t2"), ep("Q2", "QQQ", "2026-11-20", "t3"),
           ep("C1", "CRWD", "2026-11-20", "t4"),
           ep("M1", "META", "2026-10-16", "t5", closed=True)]
    camps = link(eps, order_groups=_groups([("a",), ("b", "c"), ("d",), ("e",)]),
                 order_of_trade=_orders({"t1": "a", "t2": "b", "t3": "c", "t4": "d",
                                 "t5": "e"}), standalone=(), links=())
    assert list(open_by_underlying(camps)) == ["QQQ", "CRWD", "TSLA"]


def test_each_open_name_lists_its_contracts_in_symbol_order():
    """A watched row's options read the same on every load: under one name the
    contracts come in symbol order, not in the order the cards hold them."""
    def ep(conid, symbol, trade):
        e = _ep(conid, [trade], closed=False)
        e.underlying_symbol, e.symbol, e.expiry = "SPY", symbol, "2026-12-18"
        return e

    eps = [ep("P1", "SPY   261218P00590000", "t1"), ep("C1", "SPY   261218C00740000", "t2")]
    camps = link(eps, order_groups=_groups([("a",), ("b",)]),
                 order_of_trade=_orders({"t1": "a", "t2": "b"}), standalone=(), links=())
    assert [e.symbol for e in open_by_underlying(camps)["SPY"]] == [
        "SPY   261218C00740000", "SPY   261218P00590000"]
