"""The modelled layer: the vol solve, the band, the marks and the delta.

Every figure here is MODELLED rather than broker-stated, the one place in this
journal that is true, so these are the tests that hold the numbers nobody was
charged.

A vol solve reads an option's own daily closes and the underlying's, so the layer
under test depends on storage and needs a `conn`. It needs no statement corpus or
payload, which is why the tests state their own bars.
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from conftest import add_statement, connect_migrated

from optjournal import ibkr
from optjournal.bars import upsert_bars
from optjournal.blackscholes import bs_price
from optjournal.campaigns import Campaign
from optjournal.clock import MARKET_TZ, YEAR_S, epoch_et, et_day, midnight
from optjournal.fills import OrderId, Position
from optjournal.history import Episode, Verdict
from optjournal.marketdata import Bar, BarSize, option_symbol
from optjournal.money import Money
from optjournal.replay import Basis, ReplayLeg, delta_around, replay_model, replays
from optjournal.stored import Fill, Order, OrderLeg, Snapshot
from optjournal.strategies import Card, Event, classify, kind


@pytest.fixture()
def conn(tmp_path) -> sqlite3.Connection:
    """A journal holding only the statement row that trade rows hang off."""
    c = connect_migrated(tmp_path / "replay.db")
    add_statement(c)
    return c


def _ts(day: str) -> int:
    """Epoch seconds at a YYYY-MM-DD day's ET midnight, matching `marketdata.day_epoch`."""
    return midnight(date.fromisoformat(day))


def _bar(ts, close=1.0) -> Bar:
    return Bar(ts=ts, open=close, close=close)


def test_with_no_vol_at_the_money_the_band_solves_vol_from_the_options_own_closes(conn):
    """The reference implementation applies an INDEX's vol to a single name
    because the underlying is all it has. This journal holds the contract's own
    prices, so where it holds none at the money the band reports what the market
    charged for this contract, and says that it did.
    """
    spot, strike, vol = 100.0, 90.0, 0.40
    expiry = "2026-03-20"
    expiry_ts = epoch_et("2026-03-20 16:00:00")
    # Every daily bar is stored at its session's open, the option's and the
    # underlying's alike. Each is PRICED at 16:00, though: a daily bar's price is
    # its close.
    days = ["2026-01-05", "2026-01-06"]
    opens = [epoch_et(f"{day} 09:30:00") for day in days]
    opt = []
    for day, opened in zip(days, opens, strict=True):
        years = (expiry_ts - epoch_et(f"{day} 16:00:00")) / (365.0 * 86400)
        opt.append(_bar(opened, bs_price(spot, strike, years, vol, "P")))
    upsert_bars(conn, conid="OPT1", symbol="AAA  260320P00090000", bar_size="1d",
                source="yahoo", bars=opt)
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1d", source="yahoo",
                bars=[_bar(s, spot) for s in opens])

    points = [(s, spot) for s in opens]
    band, _marks, band_from = replay_model(
        conn,
        [ReplayLeg(conid="OPT1", strike=strike, right="P", expiry=expiry, opened=None,
                   closed=None, sold=True, basis=None)],
        points,
        underlying_conid="U1",
        bar_size=BarSize.DAILY,
    )
    assert len(band) == 2, "no band -- the daily series failed to join"
    assert band_from == "strikes"
    stamp, low, high = band[0]
    years = (expiry_ts - epoch_et(f"{days[0]} 16:00:00")) / (365.0 * 86400)
    assert math.log(high / low) / 2 == pytest.approx(vol * years ** 0.5, abs=1e-6)
    assert low < spot < high


def test_the_band_is_absent_rather_than_narrow_without_a_vol(conn):
    """A point before the first solvable close gets NO band. A zero-width
    envelope would read as "the market expected nothing to happen".
    """
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1d", source="yahoo",
                bars=[_bar(_ts("2026-01-05") + 13 * 3600, 100.0)])
    band, _marks, band_from = replay_model(
        conn,
        [ReplayLeg(conid="OPT1", strike=90.0, right="P", expiry="2026-03-20", opened=None,
                   closed=None, sold=True, basis=None)],
        [(_ts("2026-01-05") + 13 * 3600, 100.0)],
        underlying_conid="U1",
        bar_size=BarSize.DAILY,
    )
    assert band == []
    assert band_from is None, "a band that is not drawn was read from somewhere"


def test_marks_stop_at_expiry_rather_than_pricing_a_settled_contract(conn):
    """Past expiry the model does not degrade, it lies with confidence. bs_price
    clamps to intrinsic and bs_delta to 1.0, so a position still marked open
    would draw a P&L that keeps swinging with spot and a delta pinned at the top
    of its axis for as long as the window runs.

    The band stops at expiry: an expired contract has no horizon left to measure.
    The two series are drawn on one chart, so a mark outstaying its band says the
    position was live after the envelope said it had expired.
    """
    spot, strike, vol = 100.0, 90.0, 0.40
    expiry, expiry_ts = "2026-01-16", epoch_et("2026-01-16 16:00:00")
    # A daily series that runs a fortnight PAST expiry.
    days = [f"2026-01-{n:02d}" for n in (12, 13, 14, 15, 16, 20, 21, 22, 23)]
    opens = [epoch_et(f"{day} 09:30:00") for day in days]
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1d", source="yahoo",
                bars=[_bar(stamp, spot) for stamp in opens])
    option = []
    for day in days:
        years = (expiry_ts - epoch_et(f"{day} 16:00:00")) / (365.0 * 86400)
        if years <= 0:
            continue      # the source stops too: an expired contract has no close
        option.append(_bar(epoch_et(f"{day} 09:30:00"),
                           bs_price(spot, strike, years, vol, "P")))
    upsert_bars(conn, conid="OPT1", symbol="AAA  260116P00090000", bar_size="1d",
                source="yahoo", bars=option)

    points = [(stamp, spot) for stamp in opens]
    leg = ReplayLeg(
        conid="OPT1", strike=strike, right="P", expiry=expiry, opened=opens[0], closed=None,
        sold=True, basis=None, fills=((opens[0], -1.0, 3.0),),
    )
    band, marks, _from = replay_model(conn, [leg], points, underlying_conid="U1",
                                      bar_size=BarSize.DAILY)
    assert marks, "the control: marks must exist while the contract is alive"
    assert max(row[0] for row in marks) <= expiry_ts, (
        "a settled contract is still being priced"
    )
    assert max(row[0] for row in marks) == max(row[0] for row in band), (
        "the mark series and the band end on different bars"
    )
    assert all(abs(row[2]) <= 1.0 for row in marks), (
        "delta pinned past its true range, which is the clamp showing through"
    )


def test_a_fill_anchors_vol_where_the_source_has_no_history(conn):
    """The price source can start a contract's bars after its fill. In the real
    journal the TSLA 270P was sold on 2026-07-24 and the source's first bar for it
    is 2026-07-27, and asking the source for an earlier window returns nothing.
    The fill is a price the market charged, so the entry session, the part of a
    replay a reader most wants, still gets a band.
    """
    spot, strike, vol = 100.0, 90.0, 0.40
    expiry, expiry_ts = "2026-03-20", epoch_et("2026-03-20 16:00:00")
    # An hourly chart over one session, with NO option bar anywhere.
    opens = [epoch_et("2026-01-05 09:30:00") + i * 3600 for i in range(4)]
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1h", source="yahoo",
                bars=[_bar(s, spot) for s in opens])
    points = [(s, spot) for s in opens]
    leg = ReplayLeg(conid="OPT1", strike=strike, right="P", expiry=expiry, opened=None,
                    closed=None, sold=True, basis=None)

    assert replay_model(conn, [leg], points, underlying_conid="U1",
                        bar_size=BarSize.HOURLY)[0] == [], (
        "the control: with no option price at all there is nothing to solve")

    # The same contract, sold halfway through the second bar: the fill is an
    # option price the market really charged.
    fill_at = opens[1] + 1800
    years = (expiry_ts - fill_at) / (365.0 * 86400)
    sold = replace(
        leg, fills=((fill_at, -1.0, bs_price(spot, strike, years, vol, "P")),)
    )
    band, _marks, _from = replay_model(conn, [sold], points, underlying_conid="U1",
                                       bar_size=BarSize.HOURLY)
    # Each row is keyed by its bar's close, an hour after the bar opened.
    assert [row[0] for row in band] == [stamp + 3600 for stamp in opens[1:]], (
        "the band should start at the bar the fill falls in and not before it: "
        "a vol held backwards would price a position that did not exist yet"
    )
    stamp, low, high = band[0]
    # Read at that bar's close, which is the row's stamp.
    closes = (expiry_ts - stamp) / (365.0 * 86400)
    assert math.log(high / low) / 2 == pytest.approx(vol * closes ** 0.5, abs=1e-6)


def test_a_contract_on_two_legs_anchors_its_vol_on_the_fills_of_both(conn):
    """A contract closed and opened again on one card is two legs, one per round
    trip, and a fill on either is a price the market charged for it: the band
    starts at the bar the first round trip's sale falls in, not the second's, and
    from the second's sale it reads the vol that sale was priced at, not the last
    the first round trip's fills said."""
    spot, strike, expiry = 100.0, 90.0, "2026-03-20"
    expiry_ts = epoch_et(f"{expiry} 16:00:00")
    opens = [epoch_et("2026-01-05 09:30:00") + i * 3600 for i in range(6)]
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1h", source="yahoo",
                bars=[_bar(s, spot) for s in opens])

    def trip(vol: float, sold_at: int, bought_at: int | None) -> ReplayLeg:
        def price(at: int) -> float:
            return bs_price(spot, strike, (expiry_ts - at) / YEAR_S, vol, "P")
        fills = ((sold_at, -1.0, price(sold_at)),) + (
            () if bought_at is None else ((bought_at, 1.0, price(bought_at)),))
        return ReplayLeg(conid="OPT1", strike=strike, right="P", expiry=expiry,
                         opened=sold_at, closed=bought_at, sold=True, basis=None, fills=fills)

    legs = [trip(0.40, opens[1] + 1800, opens[2] + 1800), trip(0.60, opens[4] + 1800, None)]
    band, _marks, _from = replay_model(conn, legs, [(s, spot) for s in opens],
                                       underlying_conid="U1", bar_size=BarSize.HOURLY)
    assert band[0][0] == opens[1] + 3600
    # Each row is keyed by its bar's close, an hour after the bar opened.
    stamp, low, high = next(row for row in band if row[0] == opens[4] + 3600)
    assert math.log(high / low) / 2 == pytest.approx(
        0.60 * ((expiry_ts - stamp) / YEAR_S) ** 0.5, abs=1e-6)


def test_delta_around_reports_none_before_a_position_existed():
    """An opening event has no delta "before". Reporting 0.0 there would read as
    "we were delta-neutral" rather than "we were not in the trade", and for a
    roll, whose whole point is the exposure it removed, the pair is the number.
    """
    # Hourly marks, each stamped at its bar's close.
    closes = [epoch_et(f"2026-01-05 {hour}:30:00") for hour in (10, 11, 12)]
    marks = [[closes[0], 0.0, 0.60], [closes[1], 5.0, 0.40], [closes[2], 9.0, 0.0]]

    def around(at: str):
        return delta_around(marks, epoch_et(f"2026-01-05 {at}"))

    assert around("10:30:00") == (None, 0.60), "an event at the first bar's close"
    assert around("11:30:00") == (0.60, 0.40), "a roll mid-series"
    assert around("09:00:00") == (None, 0.60), "before every mark"
    assert around("13:00:00") == (0.0, None), "after every mark"
    assert delta_around([], closes[0]) == (None, None)


def test_delta_around_carries_an_absent_delta_rather_than_flattening_it():
    """A None in the marks must reach the card as None.

    `modelled_marks` reports delta as None on a bar holding nothing, and a closing
    event's "after" is exactly such a bar. Flattened to 0.0 here, the card would
    read "0.32 -> 0.00", which on a symmetric axis claims the position ended
    delta-neutral rather than ended.
    """
    closes = [epoch_et(f"2026-01-05 {hour}:30:00") for hour in (10, 11, 12)]
    marks = [[closes[0], 0.0, None], [closes[1], 5.0, 0.32], [closes[2], 9.0, None]]
    closing, opening = epoch_et("2026-01-05 12:00:00"), epoch_et("2026-01-05 11:00:00")
    assert delta_around(marks, closing) == (0.32, None), "a CLOSING event"
    assert delta_around(marks, opening) == (None, 0.32), "an OPENING event"


def test_delta_is_absent_off_position_while_pnl_keeps_reporting(conn):
    """Delta is None before the entry and after the close; P&L is not.

    "Can this bar be priced" and "is anything held here" are two questions, and
    they diverge exactly when quantity hits zero. Answered by one flag,
    `delta += 0 * bs_delta(...)` would write an exact 0.0, and on an axis that is
    symmetric BECAUSE delta-neutral is a real state, that draws the centre line for
    a position nobody holds.

    P&L keeps reporting through the same bars, and that asymmetry is the point:
    cash flow to date with nothing left to mark IS the trade's result, so the
    figure is true and frozen. Exposure has no such post-close value.
    """
    spot, strike, vol = 100.0, 90.0, 0.40
    expiry = "2026-03-20"
    days = [f"2026-01-{n:02d}" for n in (12, 13, 14, 15, 16, 19, 20)]
    opens = [epoch_et(f"{day} 09:30:00") for day in days]
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1d", source="yahoo",
                bars=[_bar(stamp, spot) for stamp in opens])
    expiry_ts = _ts(expiry) + 16 * 3600
    upsert_bars(
        conn, conid="OPT1", symbol="AAA  260320P00090000", bar_size="1d",
        source="yahoo",
        bars=[
            _bar(
                epoch_et(f"{day} 09:30:00"),
                bs_price(
                    spot, strike,
                    (expiry_ts - epoch_et(f"{day} 16:00:00")) / (365.0 * 86400),
                    vol, "P",
                ),
            )
            for day in days
        ],
    )
    points = [(stamp, spot) for stamp in opens]
    # Sold on the third bar, bought back on the fifth: two flat stretches, one at
    # each end, which are the two real shapes (context before entry, and after a
    # close) in a single series.
    leg = ReplayLeg(
        conid="OPT1", strike=strike, right="P", expiry=expiry, opened=opens[2],
        closed=opens[4], sold=True, basis=None,
        fills=((opens[2], -1.0, 3.0), (opens[4], 1.0, 1.0)),
    )
    _band, marks, _from = replay_model(conn, [leg], points, underlying_conid="U1",
                                       bar_size=BarSize.DAILY)
    by_ts = {row[0]: row for row in marks}
    # Each mark is keyed by its bar's close, 16:00 of the session.
    closes = [epoch_et(f"{day} 16:00:00") for day in days]

    for stamp in closes[:2]:
        assert by_ts[stamp][2] is None, "delta before the opening fill"
    for stamp in closes[2:4]:
        assert by_ts[stamp][2], "delta must be reported while the position is held"
    for stamp in closes[4:]:
        assert by_ts[stamp][2] is None, "delta after the position went flat"

    # P&L is present on EVERY bar, including the flat ones, and frozen after the
    # close at what the trade made.
    assert all(row[1] is not None for row in marks), "P&L went missing"
    closed = [by_ts[stamp][1] for stamp in closes[4:]]
    assert len(set(closed)) == 1, "the realised figure moved after the close"
    assert closed[0] == pytest.approx((3.0 - 1.0) * 100.0), (
        "the frozen figure is not the credit received less the cost to close"
    )


# --------------------------------------------------------------------------
# Through `replays`, the interface `build_state` calls: when each price was
# observed, and which legs a bar is modelled from.
# --------------------------------------------------------------------------

_YEAR = 365.0 * 86400

#: When the replays below are built: after every bar they draw.
_NOW = datetime(2026, 11, 2, 12, tzinfo=UTC)


def _hourly(conn, conid: str, closes: dict[str, float]) -> None:
    """Hourly underlying bars, stamped at their OPEN as the source stamps them."""
    upsert_bars(conn, conid=conid, symbol="AAA", bar_size="1h", source="yahoo",
                bars=[_bar(epoch_et(stamp), close) for stamp, close in closes.items()])


def _session(day: str, closes: list[float]) -> dict[str, float]:
    """One regular session of hourly bars from 09:30, one close each."""
    hours = ["09:30", "10:30", "11:30", "12:30", "13:30", "14:30", "15:30"]
    return {f"{day} {hour}:00": close for hour, close in zip(hours, closes, strict=False)}


def _option_close(conn, conid: str, day: str, price: float) -> None:
    """A contract's daily close, stored at its session's open as every daily bar is."""
    upsert_bars(conn, conid=conid, symbol=f"AAA {conid}", bar_size="1d",
                source="yahoo", bars=[_bar(epoch_et(f"{day} 09:30:00"), price)])


def _leg(conid, strike, right, expiry, at, quantity, price, marker="O", *,
         realized: Money | None = None) -> OrderLeg:
    """One fill of a contract on AAA, as the leg of an order of its own."""
    return OrderLeg(
        broker="ibkr", ib_order_id="1", conid=conid, account_id="U1", asset_category="OPT",
        symbol=f"AAA {conid}", underlying_symbol="AAA", put_call=right, strike=strike,
        expiry=expiry, multiplier=100, buy_sell="SELL" if quantity < 0 else "BUY",
        open_close=marker, currency="USD", fills=1, first_fill_at=at, last_fill_at=at,
        trade_date=at[:10], last_trade_date=at[:10], quantity=quantity, avg_price=price,
        proceeds=None, commission=None, realized_pnl=realized, fx_rate_estimated=0, settled=1)


def _episodes(legs: list[OrderLeg]) -> tuple[Episode, ...]:
    """A position per contract, as the history walk reads these legs: opened by its
    first on the side it was filled, stamped by each closing leg and closed by the
    one that takes it flat, each leg the one fill of it the position took."""
    nothing = Money(0.0, 0.0, "USD")
    out: dict[str | None, Episode] = {}
    for leg in legs:
        episode = out.setdefault(leg.conid, Episode(
            conid=str(leg.conid), symbol=leg.symbol, asset_category="OPT", currency="USD",
            account_id="U1", opened_at=leg.first_fill_at, sold=leg.quantity < 0,
            realized_pnl=nothing, commission=nothing, proceeds=nothing))
        episode.fill_parts[str(leg.ib_order_id)] = Fill(
            trade_id=str(leg.ib_order_id), ib_order_id=leg.ib_order_id, account_id="U1",
            trade_date=leg.trade_date, date_time=leg.first_fill_at, asset_category="OPT",
            symbol=leg.symbol, conid=leg.conid, underlying_symbol=leg.underlying_symbol,
            put_call=leg.put_call, strike=leg.strike, expiry=leg.expiry,
            buy_sell=leg.buy_sell, open_close=leg.open_close, notes=None,
            quantity=leg.quantity, trade_price=leg.avg_price, currency="USD",
            fx_rate_to_base=1.0, proceeds=None, commission=None, taxes=None,
            realized_pnl=leg.realized_pnl, fx_rate_estimated=0)
        episode.net_qty += leg.quantity
        if ibkr.closes(leg.open_close):
            episode.closed_at = leg.last_fill_at
        if not episode.net_qty:
            episode.status = "CLOSED"
    return tuple(out.values())


def _card(legs: list[OrderLeg], *, closed: str | None = None, kinds: list | None = None,
          anchor: str = "1") -> Card:
    """A card of hand-stated legs, an order and an event each, which did what
    `kinds` says or what their markers say."""
    legs = [replace(leg, ib_order_id=str(n)) for n, leg in enumerate(legs, 1)]
    events = tuple(
        Event(classify([leg]), done or kind([leg]), (Order(
            broker="ibkr", ib_order_id=leg.ib_order_id, account_id="U1",
            asset_category="OPT", leg_count=1, fills=1, first_fill_at=leg.first_fill_at,
            last_fill_at=leg.last_fill_at, underlyings="AAA", expiries=leg.expiry,
            fx_rate_estimated=0, pnl_estimated=0, settled=1,
            key=OrderId("U1", str(leg.ib_order_id)), legs=(leg,)),))
        for leg, done in zip(legs, kinds or [None] * len(legs), strict=True))
    decided = closed is not None
    return Card(campaign=Campaign(episodes=(), anchor=anchor), episodes=_episodes(legs),
                anchor=anchor,
                events=events, is_decided=decided, opened_at=legs[0].first_fill_at,
                closed_at=closed, unrealized=None)


def _snapshot(conid: str, position: float = -1.0) -> Snapshot:
    """A put on AAA the newest statement lists in U1, at no stated cost."""
    return Snapshot(
        broker="ibkr", account_id="U1", report_date="2026-10-20", conid=conid,
        symbol=f"AAA {conid}", asset_category="OPT", underlying_symbol="AAA", put_call="P",
        strike=100.0, expiry="2026-12-18", multiplier=100, position=position, mark_price=None,
        value=None, cost_basis=None, cost_basis_price=None, unrealized=None, side=None,
        open_date_time=None, currency="USD", fx_rate_to_base=1.0)


def _replays(conn, cards: list[Card], *, book: list[Snapshot] = (),
             holdings: list[Card] = (), claims: dict[Position, Card] | None = None,
             ) -> tuple[dict, dict]:
    """`replays` over hand-made cards, each contract on record under AAA."""
    for conid in {leg.conid for card in [*cards, *holdings] for leg in card.legs}:
        conn.execute(
            "INSERT OR IGNORE INTO securities (conid, symbol, underlying_conid,"
            " underlying_symbol, raw, updated_at) VALUES (?, ?, 'U1', 'AAA', '{}', 'now')",
            (conid, f"AAA {conid}"),
        )
    return replays(conn, cards, book, holdings=holdings, claims=claims or {}, now=_NOW)


def _replay(conn, legs: list[OrderLeg], *, closed: str | None = None,
            kinds: list | None = None) -> dict:
    """The replay of one card of hand-stated legs, an event each."""
    return next(iter(_replays(conn, [_card(legs, closed=closed, kinds=kinds)])[0].values()))


def test_a_contract_partly_closed_is_drawn_to_the_right_edge(conn):
    """Sold 3 and bought back 1 is still short 2, so the strike stays live: ended
    at the last fill, the chart would retire a level still held."""
    legs = [_leg("C3", 590.0, "C", "2026-10-16", "2026-10-12 10:00:00", -3, 2.5),
            _leg("C3", 590.0, "C", "2026-10-16", "2026-10-13 10:00:00", 1, 1.2, "C")]
    [row] = _replay(conn, legs)["strikes"]
    assert (row["side"], row["to"]) == ("short", None), row


def test_a_card_states_realised_pnl_on_what_closed_and_none_on_an_opening(conn):
    """IBKR books 0.0 on an opening fill, and "realised $0.00" beside an opening
    credit reads as a trade that made nothing. What an event did is the server's
    `kind`, so a roll states its closed leg's P&L as a close does."""
    pnl = Money(40.0, 40.0, "USD")
    legs = [_leg("C1", 100.0, "P", "2026-10-16", f"2026-10-{day} 10:00:00", qty, 1.0, marker,
                 realized=pnl)
            for day, qty, marker in (("12", -1, "O"), ("13", 1, "C;O"), ("14", 1, "C"))]
    replay = _replay(conn, legs, closed="2026-10-14 10:00:00", kinds=["open", "roll", "close"])
    assert [(event["kind"], event["realized"]) for event in replay["events"]] == [
        ("open", None), ("roll", pnl.payload()), ("close", pnl.payload())]


def test_each_card_is_replayed_under_its_anchor_and_a_position_under_what_holds_it(conn):
    """A replay is keyed by the anchor of the card it draws. Two trades on one
    contract on one day are two cards, an SPX 0DTE bought and sold twice at one
    strike, and a key made of the contracts and the day would name both. A position
    an open card holds opens that card's replay, and one no card holds its own."""
    def put(at):
        return [_leg("C1", 7000.0, "P", "2026-10-14", at, -1, 2.0)]

    late = _card(put("2026-10-14 13:00:00"), closed="2026-10-14 14:00:00", anchor="3")
    early = _card(put("2026-10-14 10:00:00"), closed="2026-10-14 11:00:00", anchor="1")
    held = _card([_leg("C2", 7000.0, "P", "2026-12-18", "2026-10-20 10:00:00", -1, 2.0)],
                 anchor="5")
    charts, of_position = _replays(conn, [late, early], book=[_snapshot("C2"), _snapshot("C3")],
                                   holdings=[held], claims={Position("U1", "C2"): held})
    assert list(charts) == ["3", "1", "5", "pos:U1|C3"]
    assert [charts[key]["opened_ts"] for key in ("3", "1")] == [
        epoch_et("2026-10-14 13:00:00"), epoch_et("2026-10-14 10:00:00")]
    assert of_position == {"U1|C2": "5", "U1|C3": "pos:U1|C3"}
    assert charts["pos:U1|C3"]["strikes"] == [
        {"strike": 100.0, "put_call": "P", "side": "short", "frm": None, "to": None}]


def test_a_drawn_card_that_is_held_is_replayed_as_held(conn):
    """A trade type draws a card as the type keeps it, and Holdings reads the card
    whole, so a card both draw is one card with two pictures. Its one replay is
    the held one, so a Holdings row opens the same chart whatever the trade type."""
    opened = _leg("C1", 100.0, "P", "2026-10-16", "2026-10-16 10:00:00", -1, 1.0)
    rolled = _leg("C2", 100.0, "P", "2026-10-23", "2026-10-16 14:00:00", -1, 1.5)
    kept = _card([opened], closed="2026-10-16 14:00:00", anchor="5")
    whole = _card([opened, rolled], anchor="5")
    charts, of_position = _replays(conn, [kept], holdings=[whole],
                                   claims={Position("U1", "C2"): whole})
    assert list(charts) == ["5"] and of_position == {"U1|C2": "5"}
    assert (charts["5"]["closed_ts"], len(charts["5"]["events"])) == (None, 2)


def test_a_snapshot_is_replayed_on_the_side_its_signed_position_says(conn):
    """A snapshot-only contract's strike takes the side its position's sign says.

    A short held with no fills in the archive takes the snapshot path, as the
    LEAP did before it was traded. The sign decides the strike's side, a level
    you are defending versus one you paid for; the modelled P&L's sign is the
    next test's.
    """
    for position, side in ((-5.0, "short"), (2.0, "long")):
        charts, _ = _replays(conn, [], book=[_snapshot("C1", position)])
        assert charts["pos:U1|C1"]["strikes"][0]["side"] == side, position


@pytest.mark.parametrize(("position", "pnl"), [
    pytest.param(-2.0, 2 * 100 * (3.0 - 1.0), id="short gains as the put falls"),
    pytest.param(2.0, -2 * 100 * (3.0 - 1.0), id="long loses as the put falls"),
])
def test_a_snapshot_only_position_is_modelled_on_the_side_its_sign_says(conn, position, pnl):
    """Two puts held from before the archive, no fill on record, entered at 3.00 and
    now priced at 1.00: the short is 400 up, the long 400 down. Read unsigned, the
    short would be drawn as the long."""
    days = ["2026-10-16", "2026-10-19", "2026-10-20"]
    for conid, symbol, price in (("C1", "AAA  261218P00100000", 1.0), ("U1", "AAA", 100.0)):
        upsert_bars(conn, conid=conid, symbol=symbol, bar_size="1d", source="yahoo",
                    bars=[_bar(epoch_et(f"{day} 09:30:00"), price) for day in days])
    conn.execute(
        "INSERT INTO securities (conid, symbol, underlying_conid, underlying_symbol, raw,"
        " updated_at) VALUES ('C1', 'AAA C1', 'U1', 'AAA', '{}', 'now')")
    snapshot = replace(_snapshot("C1", position), cost_basis_price=3.0,
                       cost_basis=Money(position * 300.0, position * 300.0, "USD"))
    charts, _ = _replays(conn, [], book=[snapshot])
    assert charts["pos:U1|C1"]["marks"][-1][1] == pytest.approx(pnl, abs=0.01)


def test_an_events_kind_is_the_one_the_server_decided(conn):
    """The label is prose meant for a human ("Short put close"), so an annotation
    reads what the event did off the event (`strategies.kind`), never out of
    the label or again from the markers. A ROLL is the case that matters: it
    closes and opens in one act, so neither marker alone describes it.
    """
    events = _replay(conn, [
        _leg("C1", 270.0, "P", "2026-08-21", "2026-07-24 10:35:01", -3, 5.24),
        _leg("C1", 270.0, "P", "2026-08-21", "2026-08-03 09:55:23", 3, 2.60, "C"),
        _leg("C2", 410.0, "C", "2026-08-21", "2026-08-10 11:00:00", -1, 2.30, "C;O")],
        kinds=["open", "close", "roll"])["events"]
    assert [row["kind"] for row in events] == ["open", "close", "roll"]


def test_an_opening_event_reports_no_realised_pnl(conn):
    """The episode layer reports 0.0 on an opening event, and a card reading
    "realised $0.00" beside an opening credit invites the reader to conclude the
    trade made nothing rather than that it has not finished.
    """
    sold = _leg("C1", 270.0, "P", "2026-08-21", "2026-07-24 10:35:01", -3, 5.24,
                realized=Money(0.0))
    assert _replay(conn, [sold])["events"][0]["realized"] is None
    bought = _leg("C1", 270.0, "P", "2026-08-21", "2026-08-03 09:55:23", 3, 2.60, "C",
                  realized=Money(684.59, 787.86, "USD"))
    got = _replay(conn, [bought])["events"][0]["realized"]
    assert got is not None and got["native"] == 787.86, (
        "the control: a CLOSING event must keep its realised figure"
    )


def test_annotations_carry_the_delta_an_event_changed(conn):
    """What a roll is judged by: each event's delta before and after it, read off
    the modelled marks around it. The opening event reports None -> x because
    there was no position to have a delta, and the closing one x -> None.
    """
    spot, strike = 100.0, 95.0
    expiry = epoch_et("2026-01-07 16:00:00")
    _hourly(conn, "U1",
            _session("2026-01-05", [spot] * 7) | _session("2026-01-06", [spot] * 7))
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1d", source="yahoo",
                bars=[_bar(epoch_et(f"{day} 09:30:00"), spot)
                      for day in ("2026-01-05", "2026-01-06")])
    years = (expiry - epoch_et("2026-01-05 16:00:00")) / _YEAR
    _option_close(conn, "OPT1", "2026-01-05", bs_price(spot, strike, years, 0.30, "P"))
    replay = _replay(conn, [
        _leg("OPT1", strike, "P", "2026-01-07", "2026-01-06 09:45:00", -3, 0.50),
        _leg("OPT1", strike, "P", "2026-01-07", "2026-01-06 14:45:00", 3, 0.20, "C")],
        closed="2026-01-06 14:45:00")
    rows = [(row["delta_before"], row["delta_after"]) for row in replay["events"]]
    assert rows == [delta_around(replay["marks"], row["ts"]) for row in replay["events"]]
    (before_open, after_open), (before_close, after_close) = rows
    assert (before_open, after_close) == (None, None)
    assert None not in (after_open, before_close), "premise: the held position has a delta"
    assert [row["held_after"] for row in replay["events"]] == [True, False]


def test_an_event_past_the_newest_bar_says_the_position_is_still_held(conn):
    """No bar has closed since the event, so its delta after is unknown, not
    zero: a partial close that leaves two puts short has exposure the chart has
    not marked yet, and only `held_after` tells that from a close that left
    nothing held."""
    spot, strike = 100.0, 95.0
    expiry = epoch_et("2026-01-09 16:00:00")
    _hourly(conn, "U1", _session("2026-01-05", [spot] * 7))
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1d", source="yahoo",
                bars=[_bar(epoch_et("2026-01-05 09:30:00"), spot)])
    years = (expiry - epoch_et("2026-01-05 16:00:00")) / _YEAR
    _option_close(conn, "OPT1", "2026-01-05", bs_price(spot, strike, years, 0.30, "P"))
    replay = _replay(conn, [
        _leg("OPT1", strike, "P", "2026-01-09", "2026-01-05 09:45:00", -3, 0.50),
        _leg("OPT1", strike, "P", "2026-01-09", "2026-01-07 10:45:00", 1, 0.20, "C")])
    _opened, partial = replay["events"]
    assert partial["delta_before"] is not None, "premise: the event had exposure before it"
    assert partial["delta_after"] is None, "premise: no bar closed after the event"
    assert partial["held_after"] is True


def test_an_event_without_a_timestamp_is_dropped(conn):
    """It could not be placed on the timeline, and defaulting it to the epoch
    would put it at the far left of every chart as if it happened first.
    """
    undated = replace(_leg("C1", 270.0, "P", "2026-08-21", "2026-07-24 10:35:01", -3, 5.24),
                      first_fill_at=None)
    dated = _leg("C1", 270.0, "P", "2026-08-21", "2026-08-03 09:55:23", 3, 2.60, "C")
    assert [row["kind"] for row in _replay(conn, [undated, dated])["events"]] == ["close"]


def test_an_event_names_the_bar_whose_close_holds_it(conn):
    """A point is stamped at its bar's close, so an event inside a bar is reached
    at that bar, the first whose close is at or after it, and the page steps by
    the bar the server names rather than by a rule about stamps. One at a close is
    that bar's; one before the chart, its first; one after it, its last."""
    _hourly(conn, "U1", _session("2026-07-24", [100.0, 100.0, 100.0]))
    times = ["09:40:00", "10:30:00", "10:35:00", "12:30:00", "15:00:00"]
    replay = _replay(conn, [_leg("C1", 270.0, "P", "2026-08-21", f"2026-07-24 {at}", -1, 5.0)
                            for at in times], closed="2026-07-24 15:00:00")
    assert [point[0] for point in replay["points"]] == [
        epoch_et(f"2026-07-24 {hour}:30:00") for hour in (10, 11, 12)]
    assert [row["bar"] for row in replay["events"]] == [0, 0, 1, 2, 2]


def _deviation(band: list[list[float]]) -> dict[int, float]:
    """Each band row's standard deviation by stamp: half the log of its upper edge
    over its lower, since the edges are a deviation of the log of the price either
    side of it. The band is rounded to four places, which is why the comparisons
    below allow 1e-6."""
    return {row[0]: math.log(row[2] / row[1]) / 2 for row in band}


def test_each_bar_is_priced_at_its_close_and_a_close_is_known_only_after_it(conn):
    """A bar is stamped at its OPEN and carries its CLOSE, so that is when it is priced.

    Priced at its stamp, the 10:30 bar would have an hour more to expiry than its
    price had. And an option's daily bar, stamped at midnight ET, would be known
    from midnight, so the whole session would be banded with the vol of a close
    that has not happened yet. On the real 0DTE vertical of 2026-09-03 that band
    would be a third of its true width at the open.
    """
    spot, strike = 100.0, 95.0
    expiry = epoch_et("2026-01-07 16:00:00")
    _hourly(conn, "U1",
            _session("2026-01-05", [spot] * 7) | _session("2026-01-06", [spot] * 7))
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1d", source="yahoo",
                bars=[_bar(epoch_et(f"{day} 09:30:00"), spot)
                      for day in ("2026-01-05", "2026-01-06")])
    # Monday's close at 30% vol and Tuesday's at 60%, each priced at 16:00.
    for day, vol in (("2026-01-05", 0.30), ("2026-01-06", 0.60)):
        years = (expiry - epoch_et(f"{day} 16:00:00")) / _YEAR
        _option_close(conn, "OPT1", day, bs_price(spot, strike, years, vol, "P"))
    sold = epoch_et("2026-01-06 09:45:00")
    price = bs_price(spot, strike, (expiry - sold) / _YEAR, 0.30, "P")
    # Closed the same session, so the window is short enough to draw hourly.
    replay = _replay(conn, [_leg("OPT1", strike, "P", "2026-01-07",
                                 "2026-01-06 09:45:00", -1, price)],
                     closed="2026-01-06 15:50:00")

    deviation = _deviation(replay["band"])
    # Tuesday's rows by the close each is keyed at: the 09:30 bar's 10:30 on.
    for closes in [epoch_et(f"2026-01-06 {h}:30:00") for h in range(10, 16)]:
        assert deviation[closes] == pytest.approx(
            0.30 * ((expiry - closes) / _YEAR) ** 0.5, abs=1e-6
        ), "a bar before 16:00 used Tuesday's close, or its open rather than its close"
    # The 15:30 bar closes at 16:00: the first moment Tuesday's close exists.
    settles = epoch_et("2026-01-06 16:00:00")
    assert deviation[settles] == pytest.approx(
        0.60 * ((expiry - settles) / _YEAR) ** 0.5, abs=1e-6,
    )


def test_the_settlement_bar_has_a_band_of_no_width_and_a_mark_at_intrinsic(conn):
    """The last bar of an expiry session closes AT the expiry: nothing is left to move.

    Priced at its 15:30 stamp, it would keep half an hour of expected move and a
    time value the contract no longer has.
    """
    spot, strike = 100.0, 95.0
    expiry = epoch_et("2026-01-06 16:00:00")
    _hourly(conn, "U1",
            _session("2026-01-05", [spot] * 7) | _session("2026-01-06", [spot] * 7))
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1d", source="yahoo",
                bars=[_bar(epoch_et("2026-01-05 09:30:00"), spot)])
    years = (expiry - epoch_et("2026-01-05 16:00:00")) / _YEAR
    _option_close(conn, "OPT1", "2026-01-05", bs_price(spot, strike, years, 0.30, "P"))
    # Held to expiry: the lifecycle ends that session with no closing fill yet.
    replay = _replay(conn, [_leg("OPT1", strike, "P", "2026-01-06",
                                 "2026-01-06 09:45:00", -1, 0.50)],
                     closed="2026-01-06 16:20:00")

    last = epoch_et("2026-01-06 16:00:00")      # the 15:30 bar, at its close
    band = {row[0]: row for row in replay["band"]}
    marks = {row[0]: row for row in replay["marks"]}
    assert band[last][1] == band[last][2] == spot, "a band at settlement"
    assert marks[last][1] == pytest.approx(50.0), (
        "the put expired out of the money, so the trade kept its whole credit"
    )


def _reached(replay: dict, at: str) -> int:
    """The stamp of the point the event at `at` is reached at: its `bar`, the
    frame the page lights its card at."""
    (bar,) = [event["bar"] for event in replay["events"] if event["ts"] == epoch_et(at)]
    return replay["points"][bar][0]


def test_a_point_is_stamped_at_the_close_it_is_priced_at(conn):
    """A point, its band row and its mark carry the instant the bar was priced at.

    The model reads each bar at its close, so a 10:35 sale is already in the
    10:30 bar's P&L. The page reaches an event at the first point stamped at or
    after it, so with that bar stamped at 10:30 the sale's card would light, and
    its dot appear, one bar AFTER the readout started showing its P&L. Stamped at
    its close, the bar is drawn where its price was printed, and the frame an
    event lights at is the first frame that holds it.
    """
    spot, strike, vol = 100.0, 95.0, 0.30
    expiry = epoch_et("2026-01-16 16:00:00")
    days = ["2026-01-05", "2026-01-06", "2026-01-07"]
    _hourly(conn, "U1", {stamp: close for day in days
                         for stamp, close in _session(day, [spot] * 7).items()})
    _daily(conn, days, spot)
    _closes(conn, "OPT1", strike, "P", expiry, vol, dict.fromkeys(days, spot))
    sold, bought = "2026-01-06 10:35:00", "2026-01-06 13:10:00"

    def price(at):
        return bs_price(spot, strike, (expiry - epoch_et(at)) / _YEAR, vol, "P")

    replay = _replay(conn, [
        _leg("OPT1", strike, "P", "2026-01-16", sold, -1, price(sold)),
        _leg("OPT1", strike, "P", "2026-01-16", bought, 1, price(bought), marker="C"),
    ], closed=bought)

    stamps = [stamp for stamp, _close in replay["points"]]
    assert [stamp for stamp in stamps if et_day(stamp) == "2026-01-06"] == [
        *(epoch_et(f"2026-01-06 {hour}:30:00") for hour in range(10, 16)),
        epoch_et("2026-01-06 16:00:00"),
    ], "a point is stamped at its bar's open rather than at the close it carries"
    marks = {row[0]: row for row in replay["marks"]}
    assert marks, "the control: the trade must be modelled at all"
    assert set(marks) <= set(stamps), "a mark is keyed off the points it is drawn on"
    assert {row[0] for row in replay["band"]} <= set(stamps), (
        "a band row is keyed off the points it is drawn on")

    # The frame each fill lights at is the first whose mark holds it.
    for at, held_before, held_after in ((sold, False, True), (bought, True, False)):
        reached = _reached(replay, at)
        earlier = stamps[stamps.index(reached) - 1]
        assert (marks[earlier][2] is not None) == held_before, (
            f"the frame before the {at} fill's card lights already counts it")
        assert (marks[reached][2] is not None) == held_after, (
            f"the frame the {at} fill's card lights at does not count it yet")
    assert marks[_reached(replay, bought)][1] == pytest.approx(
        (price(sold) - price(bought)) * 100, abs=0.01)


def test_a_daily_point_is_stamped_at_its_sessions_close(conn):
    """A daily bar, stored at its session's open, closes at 16:00 ET of it.

    So the point sits on the day it traded (which is what the axis labels it by),
    and a fill that session is reached on that session's point rather than on the
    next morning's.
    """
    spot, strike, vol = 100.0, 95.0, 0.30
    expiry = epoch_et("2026-02-20 16:00:00")
    days = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09"]
    _daily(conn, days, spot)
    _closes(conn, "OPT1", strike, "P", expiry, vol, dict.fromkeys(days, spot))
    sold = "2026-01-07 10:15:00"
    price = bs_price(spot, strike, (expiry - epoch_et(sold)) / _YEAR, vol, "P")
    replay = _replay(conn, [_leg("OPT1", strike, "P", "2026-02-20", sold, -1, price)])

    assert (replay["bars"], replay["intraday"]) == ("daily", False)
    stamps = [stamp for stamp, _close in replay["points"]]
    assert stamps == [epoch_et(f"{et_day(stamp)} 16:00:00") for stamp in stamps], (
        "a daily point is not at its session's 16:00 close")
    assert "2026-01-07" in [et_day(stamp) for stamp in stamps]
    reached = _reached(replay, sold)
    assert et_day(reached) == "2026-01-07", "the sale was reached the next session"
    marks = {row[0]: row for row in replay["marks"]}
    assert marks[reached][2] is not None, "the session of the sale does not hold it"


def test_a_daily_bar_fetched_mid_session_is_not_drawn_or_modelled_as_its_close(conn):
    """A daily bar fetched before its session's settle holds the price of that
    moment, and the source keeps moving it until the close. Read as the session's
    16:00 close it draws a close that has not happened and solves a vol at an
    instant its prices were not printed at, so the replay reads settled sessions."""
    from optjournal.clock import MARKET_TZ, stamp

    spot, strike, vol = 100.0, 95.0, 0.30
    expiry = epoch_et("2026-02-20 16:00:00")
    days = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09"]
    _daily(conn, days, spot)
    _closes(conn, "OPT1", strike, "P", expiry, vol, dict.fromkeys(days, spot))
    conn.execute("UPDATE price_bars SET fetched_at = ? WHERE ts >= ?",
                 (stamp(datetime(2026, 1, 9, 11, 0, tzinfo=MARKET_TZ)),
                  epoch_et("2026-01-09 00:00:00")))
    sold = "2026-01-06 10:15:00"
    price = bs_price(spot, strike, (expiry - epoch_et(sold)) / _YEAR, vol, "P")
    replay = _replay(conn, [_leg("OPT1", strike, "P", "2026-02-20", sold, -1, price)])

    assert (replay["bars"], replay["intraday"]) == ("daily", False)
    assert [et_day(row[0]) for row in replay["points"]] == days[:-1]
    assert {et_day(row[0]) for row in replay["band"] + replay["marks"]} <= set(days[:-1])


@pytest.mark.parametrize(("filled", "spot_then"), [
    # Inside a session: between the 10:30 close and the 11:30 close.
    ("2026-01-06 10:45:00", 105.0),
    # Fifteen minutes after the open: between the 102 the session opened at and
    # the first bar's 104 close. Not across the night from Monday's 100 close.
    ("2026-01-06 09:45:00", 102.5),
])
def test_a_fill_is_paired_with_the_spot_either_side_of_it(conn, filled, spot_then):
    """A fill's vol is solved against the underlying AT the fill, not an hour later.

    Paired with the next bar's close instead, a fill would meet a spot up to an hour
    after it. On the real 7755C at 09:34 that would be 7706.80 against 7688.02,
    which solves 14.1% for an 18.4% contract.
    """
    strike, vol = 100.0, 0.40
    expiry = epoch_et("2026-01-09 16:00:00")
    _hourly(conn, "U1", {"2026-01-05 15:30:00": 100.0}
            | _session("2026-01-06", [104.0, 108.0, 112.0, 112.0]))
    # Tuesday opened 2 above Monday's close, as a session often does.
    opening = epoch_et("2026-01-06 09:30:00")
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1h", source="yahoo",
                bars=[Bar(ts=opening, open=102.0, close=104.0)])
    at = epoch_et(filled)
    price = bs_price(spot_then, strike, (expiry - at) / _YEAR, vol, "C")
    replay = _replay(conn, [_leg("OPT1", strike, "C", "2026-01-09", filled, -1, price)])

    # The first bar to close after the fill is the first one its vol reaches,
    # and each row is keyed by that close.
    row = next(row for row in replay["band"] if row[0] >= at)
    assert math.log(row[2] / row[1]) / 2 == pytest.approx(
        vol * ((expiry - row[0]) / _YEAR) ** 0.5, abs=1e-6
    ), "the fill was paired with a spot other than the one around it"


def _daily(conn, days: list[str], spot: float) -> None:
    """Daily underlying bars, stamped at the session open as the source stamps them."""
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1d", source="yahoo",
                bars=[_bar(epoch_et(f"{day} 09:30:00"), spot) for day in days])


def test_the_band_measures_to_the_legs_held_at_each_bar(conn):
    """After a roll the envelope is the NEW leg's: its expiry and its vol.

    Measured to the nearest expiry over every leg the lifecycle ever held, at the
    vol of their average, a roll outward would keep measuring to the contract it
    had just closed. On the real QCOM position, a short 10/16 call rolled into an
    11/20 put, that band would be 43% too narrow and vanish on 10/16 while the put
    is still open. On a bar holding nothing (the context before entry) every leg
    still alive is the basis, read on the nearest expiry among them.
    """
    spot = 100.0
    days = ["2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08",
            "2026-01-09", "2026-01-12", "2026-01-13"]
    _daily(conn, days, spot)
    near, far = epoch_et("2026-01-09 16:00:00"), epoch_et("2026-01-23 16:00:00")
    for conid, strike, right, expiry, vol in (("CALL", 110.0, "C", near, 0.30),
                                              ("PUT", 90.0, "P", far, 0.50)):
        for day in days:
            closes = epoch_et(f"{day} 16:00:00")
            if closes < expiry:
                years = (expiry - closes) / _YEAR
                _option_close(conn, conid, day, bs_price(spot, strike, years, vol, right))

    def price(strike, right, expiry, vol, at):
        return bs_price(spot, strike, (expiry - epoch_et(at)) / _YEAR, vol, right)

    rolled = "2026-01-07 10:15:00"
    replay = _replay(conn, [
        _leg("CALL", 110.0, "C", "2026-01-09", "2026-01-05 10:15:00", -1,
             price(110.0, "C", near, 0.30, "2026-01-05 10:15:00")),
        _leg("CALL", 110.0, "C", "2026-01-09", rolled, 1,
             price(110.0, "C", near, 0.30, rolled), marker="C"),
        _leg("PUT", 90.0, "P", "2026-01-23", rolled, -1,
             price(90.0, "P", far, 0.50, rolled)),
    ])

    deviation = _deviation(replay["band"])

    def close(day):
        return epoch_et(f"{day} 16:00:00")      # a daily row is keyed by its close

    def want(day, vol, horizon):
        return vol * ((horizon - close(day)) / _YEAR) ** 0.5

    # Before entry nothing is held, so both legs are the basis, measured to the
    # call's expiry at the call's vol: the put's is the market's for a later date.
    assert deviation[close("2026-01-02")] == pytest.approx(
        want("2026-01-02", 0.30, near), abs=1e-6)
    for day in ("2026-01-05", "2026-01-06"):
        assert deviation[close(day)] == pytest.approx(
            want(day, 0.30, near), abs=1e-6), f"{day}: the call alone was held"
    for day in ("2026-01-07", "2026-01-08", "2026-01-09", "2026-01-12", "2026-01-13"):
        assert close(day) in deviation, f"{day}: the band vanished with the put held"
        assert deviation[close(day)] == pytest.approx(
            want(day, 0.50, far), abs=1e-6), f"{day}: measured to a leg rolled away"


def test_after_the_close_the_band_measures_to_what_was_last_held(conn):
    """A roll outward, then a close: the context after the close is measured to
    the leg the position ended on, not to a nearer leg closed days before it.

    Were every leg still alive the basis once nothing is held, the long-closed
    near call would pull the horizon in, and the band would taper to nothing at
    that call's expiry and then reappear, measured to the put.
    """
    spot = 100.0
    days = ["2026-01-02", "2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08",
            "2026-01-09", "2026-01-12", "2026-01-13"]
    _daily(conn, days, spot)
    near, far = epoch_et("2026-01-09 16:00:00"), epoch_et("2026-01-23 16:00:00")
    for conid, strike, right, expiry, vol in (("CALL", 110.0, "C", near, 0.30),
                                              ("PUT", 90.0, "P", far, 0.50)):
        _closes(conn, conid, strike, right, expiry, vol, dict.fromkeys(days, spot))

    def price(strike, right, expiry, vol, at):
        return bs_price(spot, strike, (expiry - epoch_et(at)) / _YEAR, vol, right)

    rolled, closed = "2026-01-06 10:15:00", "2026-01-07 10:15:00"
    replay = _replay(conn, [
        _leg("CALL", 110.0, "C", "2026-01-09", "2026-01-05 10:15:00", -1,
             price(110.0, "C", near, 0.30, "2026-01-05 10:15:00")),
        _leg("CALL", 110.0, "C", "2026-01-09", rolled, 1,
             price(110.0, "C", near, 0.30, rolled), marker="C"),
        _leg("PUT", 90.0, "P", "2026-01-23", rolled, -1,
             price(90.0, "P", far, 0.50, rolled)),
        _leg("PUT", 90.0, "P", "2026-01-23", closed, 1,
             price(90.0, "P", far, 0.50, closed), marker="C"),
    ], closed=closed)

    deviation = _deviation(replay["band"])
    after = [stamp for stamp, _spot in replay["points"] if stamp > epoch_et(closed)]
    assert after, "no context bar after the close to measure"
    for stamp in after:
        assert stamp in deviation, "the band vanished after the close"
        # A row is keyed by its bar's 16:00 close, which is when it is read.
        want = 0.50 * ((far - stamp) / _YEAR) ** 0.5
        assert deviation[stamp] == pytest.approx(want, abs=1e-6), (
            "measured to a leg closed before the position ended")


def _closes(conn, conid, strike, right, expiry, vol, spots: dict[str, float]) -> None:
    """A contract's daily closes at one vol, each priced at its own 16:00 close."""
    for day, spot in spots.items():
        at = epoch_et(f"{day} 16:00:00")
        if at < expiry:
            _option_close(conn, conid, day,
                          bs_price(spot, strike, (expiry - at) / _YEAR, vol, right))


def test_a_held_leg_the_model_cannot_price_yet_books_neither_its_cash_nor_its_value(conn):
    """P&L is cash plus value, so a leg must bring both or neither.

    A leg with no vol yet that booked its cash and dropped its value would carry
    the whole premium in the P&L as if it were lost. A LEAP bought at 100.00 for a
    strike 100 in the money is below the European floor at 4%, so no vol reprices
    it, and until its first close the covered call it pays for would read
    -$10,000 on the day it opens.
    """
    spots = {"2026-01-05": 250.0, "2026-01-06": 250.0, "2026-01-07": 250.0}
    _daily(conn, list(spots), 250.0)
    leap, short = epoch_et("2028-01-21 16:00:00"), epoch_et("2026-02-20 16:00:00")
    _closes(conn, "SHORT", 270.0, "C", short, 0.30, spots)
    # The LEAP's first close is Tuesday's: nothing prices it on Monday.
    _closes(conn, "LEAP", 150.0, "C", leap, 0.30,
            {day: spot for day, spot in spots.items() if day != "2026-01-05"})
    opened = "2026-01-05 10:15:00"
    credit = bs_price(250.0, 270.0, (short - epoch_et(opened)) / _YEAR, 0.30, "C")
    replay = _replay(conn, [
        _leg("LEAP", 150.0, "C", "2028-01-21", opened, 1, 100.0),
        _leg("SHORT", 270.0, "C", "2026-02-20", opened, -1, credit),
    ])
    marks = {row[0]: row for row in replay["marks"]}

    monday = epoch_et("2026-01-05 16:00:00")      # keyed, and read, at its close
    worth = bs_price(250.0, 270.0, (short - epoch_et("2026-01-05 16:00:00")) / _YEAR,
                     0.30, "C")
    assert marks[monday][1] == pytest.approx((credit - worth) * 100, abs=0.01), (
        "the LEAP's debit was booked without the LEAP"
    )
    assert marks[monday][2] == pytest.approx(
        -_delta(250.0, 270.0, short, "2026-01-05", 0.30, "C"), abs=1e-4)
    # From its first close the LEAP is priced, cash and value together.
    at = epoch_et("2026-01-06 16:00:00")
    both = (bs_price(250.0, 150.0, (leap - at) / _YEAR, 0.30, "C") - 100.0
            + credit - bs_price(250.0, 270.0, (short - at) / _YEAR, 0.30, "C")) * 100
    assert marks[at][1] == pytest.approx(both, abs=0.01)


def _delta(spot, strike, expiry, day, vol, right):
    from optjournal.blackscholes import bs_delta

    at = epoch_et(f"{day} 16:00:00")
    return bs_delta(spot, strike, (expiry - at) / _YEAR, vol, right)


def test_a_leg_that_never_prices_still_books_its_cash_once_flat(conn):
    """Flat, a leg's value is zero whatever the model can say, so its cash counts.

    A leg with no solvable vol skipped whole, even after it closes, would keep a
    lifecycle holding one from ending at what it made.
    """
    spots = {"2026-01-05": 250.0, "2026-01-06": 250.0, "2026-01-07": 250.0}
    _daily(conn, list(spots), 250.0)
    short = epoch_et("2026-02-20 16:00:00")
    _closes(conn, "SHORT", 270.0, "C", short, 0.30, spots)
    opened, closed = "2026-01-05 10:15:00", "2026-01-06 10:15:00"

    def price(at):
        return bs_price(250.0, 270.0, (short - epoch_et(at)) / _YEAR, 0.30, "C")

    replay = _replay(conn, [
        _leg("LEAP", 150.0, "C", "2028-01-21", opened, 1, 100.0),
        _leg("SHORT", 270.0, "C", "2026-02-20", opened, -1, price(opened)),
        _leg("LEAP", 150.0, "C", "2028-01-21", closed, -1, 101.0, marker="C"),
        _leg("SHORT", 270.0, "C", "2026-02-20", closed, 1, price(closed), marker="C"),
    ], closed=closed)
    gross = (101.0 - 100.0 + price(opened) - price(closed)) * 100
    assert replay["marks"][-1][1] == pytest.approx(gross, abs=0.01), (
        "the flat LEAP's $100 of realised cash never reached the modelled P&L"
    )


def test_an_expired_leg_still_held_is_valued_at_its_settlement(conn):
    """A contract past expiry with no closing fill yet is worth what it settled at.

    A calendar's near short call expires $10 in the money while the far call keeps
    the series going. Dropped from the value but not from the cash, the near
    leg's credit would stay in the P&L and its $1,000 settlement never reach it.
    """
    spots = {"2026-01-05": 100.0, "2026-01-06": 100.0, "2026-01-07": 110.0,
             "2026-01-08": 110.0, "2026-01-09": 110.0}
    for day, spot in spots.items():
        _daily(conn, [day], spot)
    near, far = epoch_et("2026-01-07 16:00:00"), epoch_et("2026-02-20 16:00:00")
    _closes(conn, "NEAR", 100.0, "C", near, 0.30, spots)
    _closes(conn, "FAR", 100.0, "C", far, 0.30, spots)
    opened = "2026-01-05 10:15:00"
    credit = bs_price(100.0, 100.0, (near - epoch_et(opened)) / _YEAR, 0.30, "C")
    debit = bs_price(100.0, 100.0, (far - epoch_et(opened)) / _YEAR, 0.30, "C")
    replay = _replay(conn, [
        _leg("NEAR", 100.0, "C", "2026-01-07", opened, -1, credit),
        _leg("FAR", 100.0, "C", "2026-02-20", opened, 1, debit),
    ])
    marks = {row[0]: row for row in replay["marks"]}

    thursday = epoch_et("2026-01-08 16:00:00")    # keyed, and read, at its close
    worth = bs_price(110.0, 100.0, (far - epoch_et("2026-01-08 16:00:00")) / _YEAR,
                     0.30, "C")
    assert marks[thursday][1] == pytest.approx(
        (credit - 10.0 - debit + worth) * 100, abs=0.01
    ), "the expired leg's settlement is missing from the P&L"
    assert marks[thursday][2] == pytest.approx(
        _delta(110.0, 100.0, far, "2026-01-08", 0.30, "C"), abs=1e-4
    ), "an expired contract has no delta left"


def test_the_modelled_pnl_prints_in_the_contracts_currency(conn):
    """The marks are in the contract's currency, so the replay names it. Unnamed,
    the readout would print a euro contract's modelled P&L as dollars."""
    import json

    from conftest import ROOT
    from test_web import _node_run, _static

    spot, strike, vol = 100.0, 95.0, 0.30
    expiry = epoch_et("2026-02-20 16:00:00")
    days = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09"]
    _daily(conn, days, spot)
    _closes(conn, "OPT1", strike, "P", expiry, vol, dict.fromkeys(days, spot))
    sold = "2026-01-07 10:15:00"
    price = bs_price(spot, strike, (expiry - epoch_et(sold)) / _YEAR, vol, "P")
    replay = _replay(conn, [replace(_leg("OPT1", strike, "P", "2026-02-20", sold, -1, price),
                                    currency="EUR")])
    assert replay["marks"], "the control: the trade must be modelled at all"
    shown = _node_run([
        f"import {{render}} from '{(ROOT / 'tests' / 'frontend' / 'dom.mjs').as_uri()}';",
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{replayPanel}} from '{_static('replay-view.js')}';",
        "S.state = {fx: {base: 'USD', quotes: []}};",
        f"const doc = render(replayPanel({json.dumps(replay)}, 'Unrealised', ''));",
        "console.log(JSON.stringify(doc.querySelector('#rread b').textContent));",
    ])
    assert shown.lstrip("−+")[0] == "€", shown


def test_a_replay_names_its_grid_as_the_panel_says_it(conn):
    """The panel reads the grid's name and whether a bar sits inside a session off
    the replay: hourly bars are, and a replay of an underlying the journal does not
    know names none."""
    leg = _leg("OPT1", 100.0, "P", "2026-02-20", "2026-01-07 10:15:00", -1, 1.0)
    _hourly(conn, "U1", _session("2026-01-07", [100.0, 101.0, 102.0]))
    hourly = _replay(conn, [leg])
    assert (hourly["bars"], hourly["intraday"]) == ("hourly", True)
    unknown = _replay(conn, [replace(leg, underlying_symbol="ZZZ", symbol="ZZZ OPT1")])
    assert (unknown["bars"], unknown["intraday"], unknown["points"]) == ("no", False, [])



# --------------------------------------------------------------------------
# A card held from before the archive, through the cards `build_state` draws.
# --------------------------------------------------------------------------

#: Four sessions of an S&P put's daily bars, one before the trade the card's
#: record starts with and one after it.
_SESSIONS = ["2026-10-05", "2026-10-06", "2026-10-07", "2026-10-08"]


def _sessions(conn) -> None:
    """The S&P and its 5900 put at one close a session, each bar stored at its open."""
    for conid, close in (("^GSPC", 6000.0), ("P1", 6.0)):
        upsert_bars(conn, conid=conid, symbol=conid, bar_size="1d", source="yahoo",
                    bars=[_bar(epoch_et(f"{day} 09:30:00"), close) for day in _SESSIONS])


def _drawn(conn, *, closed: bool = False) -> tuple[Card, dict]:
    """The journal's one card, or with `closed` its one closed card, and its replay,
    as `build_state` builds them."""
    from optjournal.cards import Books
    from optjournal.stored import option_book, orders, position_marks
    from optjournal.strategies import position_groups

    (card,) = [card for card in position_groups(Books(conn)["OPT"].campaigns,
                                                orders(conn, "OPT"),
                                                marks=position_marks(conn, "OPT"))
               if card.is_decided or not closed]
    charts, _ = replays(conn, [card], option_book(conn),
                        holdings=[card] if not card.is_decided else [], claims={}, now=_NOW)
    return card, charts[card.anchor]


@pytest.mark.parametrize(("verdict", "sign"), [
    pytest.param(Verdict.SEEDED, 1, id="sized"),
    pytest.param(Verdict.BOOK, 1, id="its book"),
    pytest.param(Verdict.REENTRY, 1, id="a re-entry"),
    pytest.param(Verdict.NO_BOOK, 1, id="no book"),
    pytest.param(Verdict.NO_BOOK, -1, id="a long, no book"),
])
def test_a_position_held_from_before_the_archive_and_closed_replays_as_that_position(
        conn, verdict, sign):
    """A put sold before the first statement has no opening fill on record: its
    first fill is the buyback. A snapshot sizes it at -1, so the walk starts short
    and the buyback takes it flat. Where nothing sizes it, the walk cannot, and
    the buyback closing it says it held what the buyback took, whatever decided it
    closed: its account's book from before the buyback, a sale to open after it, or
    no book at all. Its chart is that short: a strike defended from before the
    chart begins to the buyback, no exposure after it, and a modelled P&L that ends
    at what the put was sold for less what buying it back cost, which IBKR booked.
    Walked from flat, the buyback opens a long. A put bought before the archive and
    sold inside it is the same chart the other way up: a long, not a short the sale
    opened."""
    from test_history import add_snapshot
    from test_strategies import _fill

    if verdict is Verdict.SEEDED:
        add_snapshot(conn, "P1", position=-1, symbol="SPX P1", date="2026-10-01")
    elif verdict is Verdict.BOOK:
        add_snapshot(conn, "S1", position=10, symbol="SPY", date="2026-10-01", asset="STK")
    bought = "2026-10-07 10:30:00"
    # Sold before the archive at 3.50 and bought back at 3.00, or the other way
    # round for the long, so IBKR books the 50 between them and the 0.71 the
    # commission credits.
    _fill(conn, "c1", "9", bought, conid="P1", qty=sign, open_close="C", underlying="SPX",
          strike=5900.0, expiry="2026-12-18", proceeds=-300.0 * sign, pnl=50.0 * sign + 0.71)
    if verdict is Verdict.REENTRY:
        _fill(conn, "o1", "10", "2026-10-08 10:30:00", conid="P1", underlying="SPX",
              strike=5900.0, expiry="2026-12-18", proceeds=250.0)
    _sessions(conn)
    card, chart = _drawn(conn, closed=True)
    assert (card.is_decided, card.opened_at) == (True, None), "premise: a closed pre-archive card"
    assert [episode.verdict for episode in card.episodes] == [verdict], "premise"
    side = "short" if sign > 0 else "long"
    assert chart["strikes"] == [{"strike": 5900.0, "put_call": "P", "side": side,
                                 "frm": None, "to": epoch_et(bought)}]
    [event] = chart["events"]
    assert (event["label"], event["held_after"], event["delta_after"]) == (
        f"{side.title()} put close", False, None)
    assert event["delta_before"] is not None, "the position was exposed before its close"
    before, *after = chart["marks"]
    assert before[1] == pytest.approx(sign * (350.0 - 600.0), abs=0.01), (
        "held at the 3.50 it was sold or bought for, marked at the put's 6.00 close")
    assert [row[1:] for row in after] == [[50.0 * sign, None], [50.0 * sign, None]], (
        "flat after the close, at what it was sold for less what it was bought for")


def test_an_add_on_to_a_holding_from_before_the_archive_replays_the_whole_holding(conn):
    """Two puts held from before the archive, as both snapshots size them, and a
    third sold inside it: the card holds three, as the book does. Walked from
    flat, its chart would model the one sold on record. The two are priced at what
    selling them brought, which IBKR's cost basis of the three less the third's
    credit leaves."""
    from test_history import add_snapshot
    from test_strategies import _fill

    add_snapshot(conn, "P1", position=-2, symbol="SPX P1", date="2026-10-01")
    added = "2026-10-07 10:30:00"
    _fill(conn, "t1", "1", added, conid="P1", underlying="SPX", strike=5900.0,
          expiry="2026-12-18", proceeds=400.0)
    # IBKR's cost basis of the three: the 700 the two brought, and the 400 the
    # third did with the 0.71 its commission credits.
    add_snapshot(conn, "P1", position=-3, symbol="SPX P1", date="2026-10-30",
                 cost_basis=-1100.71)
    _sessions(conn)
    card, chart = _drawn(conn)
    assert (card.is_decided, card.opened_at) == (False, None), "premise: an open pre-archive card"
    assert chart["strikes"] == [{"strike": 5900.0, "put_call": "P", "side": "short",
                                 "frm": None, "to": None}]
    [event] = chart["events"]
    assert (event["delta_after"] / event["delta_before"]) == pytest.approx(1.5, rel=0.05), (
        "the add-on takes the short from two puts to three")
    marks = {row[0]: row[1] for row in chart["marks"]}
    assert marks[epoch_et("2026-10-06 16:00:00")] == pytest.approx(700.0 - 2 * 600.0, abs=0.01)
    assert marks[epoch_et("2026-10-08 16:00:00")] == pytest.approx(1100.0 - 3 * 600.0, abs=0.01)


@pytest.mark.parametrize(("fills", "books", "before"), [
    pytest.param([dict(at="2026-10-07 10:30:00", qty=1, open_close="C", proceeds=-300.0,
                       pnl=50.0)],
                 [dict(position=-3, date="2026-10-01", cost_basis=-1050.0),
                  dict(position=-3, date="2026-10-06", cost_basis=-1050.0)],
                 1050.0 - 3 * 600.0, id="closed in part after the snapshot"),
    pytest.param([dict(at="2026-10-06 10:30:00", qty=1, open_close="C", proceeds=-300.0,
                       pnl=50.0)],
                 [dict(position=-3, date="2026-10-01", cost_basis=-1050.0),
                  dict(position=-2, date="2026-10-06", cost_basis=-700.0)],
                 1050.0 - 3 * 600.0, id="closed in part on its day"),
    pytest.param([dict(at="2026-10-07 10:30:00", proceeds=400.0)],
                 [dict(position=-2, date="2026-10-01", cost_basis=-700.0),
                  dict(position=-2, date="2026-10-06", cost_basis=-700.0)],
                 700.0 - 2 * 600.0, id="added to after the snapshot"),
    pytest.param([dict(at="2026-10-06 10:30:00", proceeds=400.0),
                  dict(at="2026-10-07 10:30:00", qty=2, open_close="C", proceeds=-600.0,
                       pnl=150.0)],
                 [], 350.0 - 600.0, id="a bare close past flat"),
    pytest.param([dict(at="2026-10-07 10:30:00", qty=5, open_close="C", proceeds=-1500.0,
                       pnl=250.0)],
                 [dict(position=-2, date="2026-10-01", cost_basis=-700.0)],
                 5 * (350.0 - 600.0), id="a bare close past a seeded holding"),
])
def test_a_holding_from_before_the_archive_is_modelled_at_what_ibkr_says_it_held_and_cost(
        conn, fills, books, before):
    """Puts sold at 3.50 before the first statement, then closed in part or added to
    inside it. The bar before the first fill on record models what was held then at
    what IBKR says it cost: the snapshot's cost basis of what it holds, plus the cash
    the fills up to that snapshot moved less what IBKR realised. A fill booked after
    the snapshot, a confirm's, is in no cost basis yet, so it moves nothing: counted,
    a close after the snapshot priced the puts at 4.67 and an add-on at 1.50. With no
    snapshot at all, a bare `C` buying back more than the record sold says the rest
    was held before it: one put more, sold at 3.50, a credit IBKR's realised figure
    holds. Commission is left out so the arithmetic is plain."""
    from test_history import add_snapshot
    from test_strategies import _fill

    for n, fill in enumerate(fills, 1):
        _fill(conn, f"t{n}", str(n), fill.pop("at"), conid="P1", underlying="SPX",
              strike=5900.0, expiry="2026-12-18", **fill)
    conn.execute("UPDATE trades SET ib_commission = 0, ib_commission_base = 0")
    for book in books:
        add_snapshot(conn, "P1", symbol="SPX P1", **book)
    _sessions(conn)
    _card, chart = _drawn(conn)
    assert chart["marks"][0][1] == pytest.approx(before, abs=0.01)


def test_a_card_from_before_the_archive_is_charted_from_its_first_fill_on_record(conn):
    """Its open date is unknown, but its record is not: the chart is windowed on
    the first fill on record, with a bar of context either side, rather than
    drawing every bar stored as a position with no fill does."""
    from test_history import add_snapshot
    from test_strategies import _fill

    add_snapshot(conn, "P1", position=-1, symbol="SPX P1", date="2026-10-01")
    _fill(conn, "c1", "9", "2026-10-07 10:30:00", conid="P1", qty=1, open_close="C",
          underlying="SPX", strike=5900.0, expiry="2026-12-18", proceeds=-300.0, pnl=50.71)
    _sessions(conn)
    _card, chart = _drawn(conn)
    assert [point[0] for point in chart["points"]] == [
        epoch_et(f"{day} 16:00:00") for day in _SESSIONS[1:]]


def test_an_event_holds_what_is_left_once_its_last_fill_is_done(conn):
    """A strangle bought back leg by leg inside one event is flat once the second
    leg fills, though the call is still held when the first does: read at the
    event's first fill, the close would say something is still held."""
    opened = [_leg("C1", 95.0, "P", "2026-10-16", "2026-10-12 10:00:00", -1, 1.0),
              _leg("C2", 105.0, "C", "2026-10-16", "2026-10-12 10:00:00", -1, 1.0)]
    closed = [_leg("C1", 95.0, "P", "2026-10-16", "2026-10-14 10:00:00", 1, 0.5, "C"),
              _leg("C2", 105.0, "C", "2026-10-16", "2026-10-14 10:05:00", 1, 0.5, "C")]
    one = _card([*opened, *closed], closed="2026-10-14 10:05:00")
    orders = [event.orders[0] for event in one.events]
    card = replace(one, events=(Event("Strangle", "open", tuple(orders[:2])),
                                Event("Strangle", "close", tuple(orders[2:]))))
    events = next(iter(_replays(conn, [card])[0].values()))["events"]
    assert [row["held_after"] for row in events] == [True, False]


@pytest.mark.parametrize("path", ["card", "snapshot"])
def test_a_holding_whose_cost_is_unknown_is_modelled_with_no_pnl(conn, path):
    """Two puts held from before the archive whose snapshots state no cost: on a
    card that sold a third inside it, or on the book alone. What the chart can say
    is their exposure; priced at nothing, its P&L read as if the two were given
    away, so it models none and says why."""
    from test_history import add_snapshot
    from test_strategies import _fill

    _sessions(conn)
    if path == "card":
        add_snapshot(conn, "P1", position=-2, symbol="SPX P1", date="2026-10-01")
        _fill(conn, "t1", "1", "2026-10-07 10:30:00", conid="P1", underlying="SPX",
              strike=5900.0, expiry="2026-12-18", proceeds=400.0)
        add_snapshot(conn, "P1", position=-3, symbol="SPX P1", date="2026-10-30")
        _card, chart = _drawn(conn)
    else:
        held = replace(_snapshot("P1", -2.0), underlying_symbol="SPX", strike=5900.0)
        chart = replays(conn, [], [held], holdings=[], claims={}, now=_NOW)[0]["pos:U1|P1"]
    assert chart["marks"], "premise: the puts are modelled"
    assert [(row[1], row[2] is not None) for row in chart["marks"]] == [
        (None, True)] * len(chart["marks"]), "exposure, and no P&L"
    assert chart["cost_unknown"] is True


def test_a_holding_nothing_sized_is_charted_at_the_unknown_cost_the_dashboard_counts(conn):
    """Three puts transferred in after the first book, so nothing sizes them, and
    one bought back. The Dashboard's open premium counts their cost unknown, and the
    chart says the same and models no P&L, rather than reading the buyback as a
    long bought for 300."""
    from test_history import add_snapshot
    from test_strategies import _fill

    from optjournal.cards import Books
    from optjournal.scope import EVERYTHING
    from optjournal.stats import open_book

    add_snapshot(conn, "S1", position=10, symbol="SPY", date="2026-09-15", asset="STK")
    add_snapshot(conn, "P1", position=-3, symbol="SPX P1", date="2026-10-01",
                 cost_basis=-900.0)
    _fill(conn, "c1", "9", "2026-10-07 10:30:00", conid="P1", qty=1, open_close="C",
          underlying="SPX", strike=5900.0, expiry="2026-12-18", proceeds=-300.0, pnl=200.0)
    add_snapshot(conn, "P1", position=-2, symbol="SPX P1", date="2026-10-30",
                 cost_basis=-600.0)
    _sessions(conn)

    assert open_book(Books(conn)["OPT"], EVERYTHING).unknown == 1
    _card, chart = _drawn(conn)
    assert chart["marks"], "premise: the puts are modelled"
    assert (chart["cost_unknown"], {row[1] for row in chart["marks"]}) == (True, {None})


@pytest.mark.parametrize(("money", "price", "premium"), [
    pytest.param(-1000.0, None, 1000.0, id="its cost basis alone"),
    pytest.param(None, 5.0, None, id="its cost price alone"),
])
def test_a_holding_on_the_book_alone_is_charted_at_the_cost_the_dashboard_counts(
        conn, money, price, premium):
    """Two puts held from before the archive with no fill on record, on a statement
    row that carries one of IBKR's two cost figures and not the other. The
    Dashboard's open premium counts the holding at its cost basis, so the chart
    reads that figure too: sold for 1000 and marked at 6.00, the short is 200 down.
    Read off the price, the chart would model a P&L the Dashboard counts as
    unknown, or none for a cost the Dashboard counts."""
    from optjournal.cards import Books
    from optjournal.scope import EVERYTHING
    from optjournal.stats import open_book
    from optjournal.stored import option_book

    conn.execute(
        "INSERT INTO position_snapshots (report_date, conid, account_id, symbol,"
        " asset_category, underlying_symbol, put_call, strike, expiry, multiplier,"
        " position, cost_basis_money, cost_basis_price, currency, fx_rate_to_base,"
        " raw, source_file, ingested_at)"
        " VALUES ('2026-10-08', 'P1', 'U1', 'SPX P1', 'OPT', 'SPX', 'P', 5900.0,"
        " '2026-12-18', 100, -2, ?, ?, 'USD', 1.0, '{}', 't.xml', 'now')",
        (money, price))
    _sessions(conn)

    counted = open_book(Books(conn)["OPT"], EVERYTHING)
    charts, of_position = replays(conn, [], option_book(conn), holdings=[], claims={},
                                  now=_NOW)
    chart = charts[of_position["U1|P1"]]
    assert chart["marks"], "premise: the puts are modelled"
    dashboard = None if counted.unknown else counted.premium.native
    assert (dashboard, chart["cost_unknown"]) == (premium, premium is None)
    assert chart["marks"][-1][1] == (
        None if premium is None else pytest.approx(premium - 2 * 100 * 6.0, abs=0.01))


def test_a_bar_with_no_price_yet_for_the_leg_of_unknown_cost_models_no_pnl_either(conn):
    """Two puts short: one held from before the archive at a cost no statement
    states, which has no close of its own on the first day, and one sold that day
    and priced throughout. The first day's bar leaves the unpriced put out, as a
    bar leaves out any leg it cannot price, and the P&L it would draw is the other
    put's alone: what the position made is unknown on every bar."""
    days = ["2026-01-05", "2026-01-06", "2026-01-07"]
    opens = [epoch_et(f"{day} 09:30:00") for day in days]
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1d", source="yahoo",
                bars=[_bar(stamp, 100.0) for stamp in opens])
    expiry = epoch_et("2026-02-20 16:00:00")
    for conid, strike, first in (("A", 90.0, 1), ("B", 95.0, 0)):
        for day in days[first:]:
            years = (expiry - epoch_et(f"{day} 16:00:00")) / _YEAR
            _option_close(conn, conid, day, bs_price(100.0, strike, years, 0.3, "P"))
    sold = epoch_et("2026-01-05 10:30:00")
    held = ReplayLeg(conid="A", strike=90.0, right="P", expiry="2026-02-20", opened=None,
                     closed=None, sold=True, basis=Basis(-2.0, None))
    priced = ReplayLeg(conid="B", strike=95.0, right="P", expiry="2026-02-20", opened=sold,
                       closed=None, sold=True, basis=None, fills=((sold, -1.0, bs_price(
                           100.0, 95.0, (expiry - sold) / _YEAR, 0.3, "P")),))
    _band, marks, _from = replay_model(
        conn, [held, priced], [(stamp, 100.0) for stamp in opens], underlying_conid="U1",
        bar_size=BarSize.DAILY)
    assert [(row[1], row[2] is not None) for row in marks] == [(None, True)] * len(days)


_PUT = {"underlying": "SPX", "strike": 5900.0, "expiry": "2026-12-18"}
_SOLD, _BOUGHT, _AGAIN = "2026-10-05 10:30:00", "2026-10-06 10:30:00", "2026-10-07 10:30:00"


def _rolled(conn, *, back: bool = True) -> None:
    """The 5900 put sold and rolled to the 5800 a session later, and with `back`,
    rolled back to the 5900 the session after."""
    from test_strategies import _fill

    other = {**_PUT, "strike": 5800.0}
    _fill(conn, "t1", "1", _SOLD, conid="P1", **_PUT)
    _fill(conn, "t2", "2", _BOUGHT, conid="P1", qty=1, open_close="C", proceeds=-50.0,
          pnl=65.0, **_PUT)
    _fill(conn, "r1", "2", _BOUGHT, conid="P2", **other)
    if back:
        _fill(conn, "r2", "3", _AGAIN, conid="P2", qty=1, open_close="C", proceeds=-50.0,
              pnl=65.0, **other)
        _fill(conn, "t3", "3", _AGAIN, conid="P1", **_PUT)


@pytest.mark.parametrize("joined", ["rolled", "linked"])
def test_a_contract_closed_and_opened_again_on_one_card_is_drawn_held_only_while_held(
        conn, joined):
    """A put sold, bought back, and sold again later, all on one card: rolled out to
    another put and back, or joined by hand. Its two round trips are two segments
    of one strike, and between them it is not held: drawn as one, the strike would
    span the roll's other put, and the hand-joined card would read as still
    holding something after its first close."""
    from test_strategies import _fill

    from optjournal import journal

    if joined == "rolled":
        _rolled(conn)
    else:
        _fill(conn, "t1", "1", _SOLD, conid="P1", **_PUT)
        _fill(conn, "t2", "2", _BOUGHT, conid="P1", qty=1, open_close="C", proceeds=-50.0,
              pnl=65.0, **_PUT)
        _fill(conn, "t3", "3", _AGAIN, conid="P1", **_PUT)
        journal.link(conn, "t:t1", "t:t3")
    _sessions(conn)
    card, chart = _drawn(conn)
    assert len(card.episodes) == (3 if joined == "rolled" else 2), "premise: one card"
    assert [(row["frm"], row["to"]) for row in chart["strikes"] if row["strike"] == 5900.0] == [
        (epoch_et(_SOLD), epoch_et(_BOUGHT)), (epoch_et(_AGAIN), None)]
    if joined == "linked":
        assert [event["held_after"] for event in chart["events"]] == [True, False, True]


@pytest.mark.parametrize("shared", ["reversal", "re-entry"])
def test_an_order_two_round_trips_on_one_card_took_is_drawn_on_each_as_its_share(
        conn, shared):
    """One order ends a round trip in the 5900 put and begins the next, and the two
    are joined on one card by hand: a long of two sold three times in one fill,
    which IBKR marks `C;O`, or a short held from before the archive bought back
    twice, one execution closing it and the next opening a long. Each round trip's
    leg holds only what it took of that order. Given all of it, the long would end
    short after its close, and the short would be bought back into a long it never
    held."""
    from test_strategies import _fill

    from optjournal import journal

    if shared == "reversal":
        # Bought at 6.00 and sold at 6.50, so the close of two makes 100 and the
        # short of one is bought back at 6.00 for 50.
        _fill(conn, "t1", "1", _SOLD, conid="P1", qty=2, proceeds=-1200.0, **_PUT)
        _fill(conn, "t2", "2", _BOUGHT, conid="P1", qty=-3, open_close="C;O",
              proceeds=1950.0, pnl=100.0, **_PUT)
        _fill(conn, "t3", "3", _AGAIN, conid="P1", qty=1, open_close="C", proceeds=-600.0,
              pnl=50.0, **_PUT)
        journal.link(conn, "t:t1", "t:t2")
        trips = [("long", _SOLD, _BOUGHT), ("short", _BOUGHT, _AGAIN)]
        marks = [(0.0, "long"), (150.0, "short"), (150.0, None), (150.0, None)]
    else:
        # Sold before the archive at 3.50 and bought back at 3.00, the long bought
        # at 3.00 and sold at 3.50: 50 each.
        reentered = "2026-10-06 10:31:00"
        _fill(conn, "c1", "9", _BOUGHT, conid="P1", qty=1, open_close="C", proceeds=-300.0,
              pnl=50.71, **_PUT)
        _fill(conn, "o1", "9", reentered, conid="P1", qty=1, proceeds=-300.0, **_PUT)
        _fill(conn, "x1", "10", _AGAIN, conid="P1", qty=-1, open_close="C", proceeds=350.0,
              pnl=48.58, **_PUT)
        journal.link(conn, "t:c1", "t:o1")
        trips = [("short", None, _BOUGHT), ("long", reentered, _AGAIN)]
        marks = [(350.0 - 600.0, "short"), (50.0 + 600.0 - 300.0, "long"), (100.0, None),
                 (100.0, None)]
    _sessions(conn)
    card, chart = _drawn(conn)
    assert len(card.episodes) == 2, "premise: both round trips on one card"
    assert sorted(chart["strikes"], key=lambda row: row["to"]) == [
        {"strike": 5900.0, "put_call": "P", "side": side,
         "frm": opened and epoch_et(opened), "to": epoch_et(closed)}
        for side, opened, closed in trips]
    # A put's delta is negative held long and positive held short.
    assert [(row[1], None if row[2] is None else "short" if row[2] > 0 else "long")
            for row in chart["marks"]] == [(pytest.approx(pnl, abs=0.01), held)
                                           for pnl, held in marks]


def test_a_contract_held_twice_on_a_card_counts_once_in_the_band_before_it_opens(
        conn, tmp_path):
    """Before the first fill nothing is held, and the band is measured to every
    contract the card draws. The 5900 put rolled out and back is drawn twice, for
    its two round trips, and weighs in the vol averaged there once, as on a card
    that only rolled out: twice, the band would lean to the 5900's vol."""
    once = connect_migrated(tmp_path / "once.db")
    add_statement(once)
    for journal_, back in ((conn, True), (once, False)):
        _rolled(journal_, back=back)
        _sessions(journal_)
        before = epoch_et("2026-10-02 09:30:00")
        for conid, close in (("^GSPC", 6000.0), ("P1", 6.0), ("P2", 1.5)):
            upsert_bars(journal_, conid=conid, symbol=conid, bar_size="1d", source="yahoo",
                        bars=[_bar(before, close)])
        upsert_bars(journal_, conid="P2", symbol="P2", bar_size="1d", source="yahoo",
                    bars=[_bar(epoch_et(f"{day} 09:30:00"), 1.5) for day in _SESSIONS])
    bands = [_drawn(journal_)[1]["band"][0] for journal_ in (conn, once)]
    assert bands[0][0] == epoch_et("2026-10-02 16:00:00"), "premise: a bar before entry"
    assert bands[0] == bands[1]


def test_a_card_drawing_a_contract_none_of_its_episodes_holds_is_refused_by_name(conn):
    """A leg's position facts are its episode's, so a card whose legs name a
    contract none of its episodes holds has nothing to chart that leg by: the
    replay says which card and contract rather than failing on a missing key."""
    card = replace(_card([_leg("C1", 105.0, "P", "2026-10-16", "2026-10-12 10:00:00", -1,
                                2.5)]), episodes=())
    with pytest.raises(ValueError, match="card 1 draws C1, which none of its episodes holds"):
        _replays(conn, [card])


# --------------------------------------------------------------------------
# The vol at the money: what the band reads where the journal holds a contract
# near it, on the trading clock, and what it falls back on where it does not.
# --------------------------------------------------------------------------

#: The expiry the tests below hold, and the root it is listed under.
_EXPIRY = "2026-03-20"
_EXPIRES = epoch_et("2026-03-20 16:00:00")
_WEEK = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08", "2026-01-09"]


def _restless(conn, *, spot: float = 100.0, days: list[str] = _WEEK) -> None:
    """AAA's daily closes: thirty sessions swinging 2% either side of `spot`, so
    it has a realised vol to measure a reach by, then `days` at `spot` itself."""
    day, before = date.fromisoformat(days[0]), []
    while len(before) < 30:
        day -= timedelta(days=1)
        if day.weekday() < 5:
            before.append(day.isoformat())
    swings = [(day, spot * (1.02 if n % 2 else 0.98)) for n, day in enumerate(reversed(before))]
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1d", source="yahoo",
                bars=[_bar(epoch_et(f"{day} 09:30:00"), close)
                      for day, close in [*swings, *((day, spot) for day in days)]])


def _trading_days(at: int, expiry: int = _EXPIRES) -> float:
    """The sessions after `at`'s day through the expiry's, counted by hand, and
    for an `at` inside a session the 60% of a day its hours spend, pro rata."""
    day, last = (datetime.fromtimestamp(stamp, MARKET_TZ) for stamp in (at, expiry))
    whole = sum(1 for n in range(1, (last.date() - day.date()).days + 1)
                if (day.date() + timedelta(days=n)).weekday() < 5)
    close = day.replace(hour=16, minute=0, second=0)
    return whole + 0.6 * max((min(close, last) - day).total_seconds(), 0) / (6.5 * 3600)


def _listed(conn, conid: str, strike: float, right: str, vol: float, days: list[str],
            *, spot: float = 100.0, expiry: str = _EXPIRY) -> None:
    """A listed contract's daily closes, stored under its OCC symbol and priced at
    `vol` on the trading clock, the one a vol at the money is solved on."""
    expires = epoch_et(f"{expiry} 16:00:00")
    upsert_bars(
        conn, conid=conid, symbol=option_symbol("AAA", expiry, right, strike), bar_size="1d",
        source="yahoo", bars=[
            _bar(epoch_et(f"{day} 09:30:00"), bs_price(
                spot, strike, _trading_days(epoch_et(f"{day} 16:00:00"), expires) / 252,
                vol, right)) for day in days])


def _far_put(strike: float = 80.0, *, expiry: str = _EXPIRY) -> ReplayLeg:
    """A put sold far below the money, as a premium seller holds one."""
    return ReplayLeg(conid="FAR", strike=strike, right="P", expiry=expiry, opened=None,
                     closed=None, sold=True, basis=None,
                     symbol=option_symbol("AAA", expiry, "P", strike))


def _far_closes(conn, vol: float, days: list[str] = _WEEK, *, strike: float = 80.0) -> None:
    """The far put's own daily closes at `vol`, on the calendar clock a leg's vol
    is solved on."""
    for day in days:
        years = (_EXPIRES - epoch_et(f"{day} 16:00:00")) / _YEAR
        upsert_bars(conn, conid="FAR", symbol=option_symbol("AAA", _EXPIRY, "P", strike),
                    bar_size="1d", source="yahoo",
                    bars=[_bar(epoch_et(f"{day} 09:30:00"),
                               bs_price(100.0, strike, years, vol, "P"))])


def _week(conn, legs: list[ReplayLeg], days: list[str] = _WEEK):
    return replay_model(conn, legs, [(epoch_et(f"{day} 09:30:00"), 100.0) for day in days],
                        underlying_conid="U1", bar_size=BarSize.DAILY)


def test_the_band_reads_the_vol_at_the_money_not_the_vol_of_the_strike_held(conn):
    """An expected move is the underlying's, and the vol at the money is what
    states it. A put sold far below the market is charged more vol than that, for
    the skew, so a band read from it draws wider than the underlying's own: on the
    real SPY January puts of 2026-11-27, 32.2% at the 625 strike against 23.0% at
    the 700 nearest the money. The journal holds a put at the money on the same
    expiry, a reference it fetched, and the band is that contract's."""
    _restless(conn)
    _far_closes(conn, 0.60)
    _listed(conn, "ref:AAA260320P00100000", 100.0, "P", 0.30, _WEEK)

    band, marks, band_from = _week(conn, [_far_put()])
    assert band_from == "money"
    assert marks, "the control: the leg is still priced, at its own vol"
    for at, deviation in _deviation(band).items():
        assert deviation == pytest.approx(0.30 * (_trading_days(at) / 252) ** 0.5, abs=1e-6), (
            "the band was read from the strike held, or spent on the calendar clock")


@pytest.mark.parametrize(("strike", "price", "why"), [
    # 20% above the money, where a put is as much the skew's as the one held.
    (120.0, None, "a contract out of reach of the money was read as at it"),
    # At the money and printed at five cents: the last print on a strike nobody
    # traded that day, which solves a vol of next to nothing.
    (100.0, 0.05, "a print that is no price was read as the vol at the money"),
])
def test_a_contract_that_does_not_state_the_vol_at_the_money_is_not_read_as_one(
        conn, strike, price, why):
    """The band falls back on the strikes held, at their vol on their clock, and
    says that it did."""
    _restless(conn)
    _far_closes(conn, 0.60)
    if price is None:
        _listed(conn, "OTHER", strike, "P", 0.30, _WEEK)
    else:
        upsert_bars(conn, conid="OTHER", symbol=option_symbol("AAA", _EXPIRY, "P", strike),
                    bar_size="1d", source="yahoo",
                    bars=[_bar(epoch_et(f"{day} 09:30:00"), price) for day in _WEEK])

    band, _marks, band_from = _week(conn, [_far_put()])
    assert band_from == "strikes", why
    for at, deviation in _deviation(band).items():
        assert deviation == pytest.approx(0.60 * ((_EXPIRES - at) / _YEAR) ** 0.5, abs=1e-6)


def test_the_nearest_contract_to_the_money_is_the_one_read_and_of_two_as_near_the_one_out(conn):
    """Every contract stored on the expiry is a candidate, the ones traded and the
    ones fetched. The nearest the money states its vol, and of a put and a call at
    one strike the one out of the money is read, where the trading is."""
    _restless(conn, spot=101.0)
    _far_closes(conn, 0.60)
    for conid, strike, right, vol in (("P100", 100.0, "P", 0.30), ("C100", 100.0, "C", 0.45),
                                      ("P105", 105.0, "P", 0.50)):
        _listed(conn, conid, strike, right, vol, _WEEK, spot=101.0)

    band, _marks, band_from = replay_model(
        conn, [_far_put()], [(epoch_et(f"{day} 09:30:00"), 101.0) for day in _WEEK],
        underlying_conid="U1", bar_size=BarSize.DAILY)
    assert band_from == "money"
    for at, deviation in _deviation(band).items():
        assert deviation == pytest.approx(0.30 * (_trading_days(at) / 252) ** 0.5, abs=1e-6)


def test_a_band_on_two_expiries_reads_the_vol_at_the_money_of_the_nearest(conn):
    """A calendar holds puts on two expiries, and the plan fetches a contract at
    the money on each. The band measures to the nearer, so it reads that expiry's
    vol at the money and not the June one's, which states the move to June."""
    far = "2026-06-19"
    _restless(conn)
    _far_closes(conn, 0.60)
    _listed(conn, "ref:AAA260320P00100000", 100.0, "P", 0.30, _WEEK)
    _listed(conn, "ref:AAA260619P00100000", 100.0, "P", 0.50, _WEEK, expiry=far)

    band, _marks, band_from = _week(conn, [_far_put(), replace(_far_put(expiry=far),
                                                               conid="FAR2")])
    assert band_from == "money"
    assert len(band) == len(_WEEK)
    for at, deviation in _deviation(band).items():
        assert deviation == pytest.approx(0.30 * (_trading_days(at) / 252) ** 0.5, abs=1e-6)


def test_a_vol_at_the_money_is_held_forward_four_days_and_no_longer(conn):
    """A contract the journal traded sits near the money for a day and far from it
    after, and what it said that day is not the vol a week later. Held from
    Monday's close through Friday's, which is as far as a holiday weekend makes a
    reference contract's last print, and then the band is the strikes' again and
    says it was read from both."""
    days = [*_WEEK, "2026-01-12", "2026-01-13"]
    _restless(conn, days=days)
    _far_closes(conn, 0.60, days)
    _listed(conn, "ref:AAA260320P00100000", 100.0, "P", 0.30, _WEEK[:1])

    band, _marks, band_from = _week(conn, [_far_put()], days)
    assert band_from == "both"
    deviation = _deviation(band)
    for day in _WEEK:
        at = epoch_et(f"{day} 16:00:00")
        assert deviation[at] == pytest.approx(0.30 * (_trading_days(at) / 252) ** 0.5,
                                              abs=1e-6), f"{day}: Monday's vol was dropped"
    for day in days[5:]:
        at = epoch_et(f"{day} 16:00:00")
        assert deviation[at] == pytest.approx(0.60 * ((_EXPIRES - at) / _YEAR) ** 0.5,
                                              abs=1e-6), f"{day}: a week-old vol was held"


def test_a_vol_at_the_money_from_before_the_charts_first_bar_is_read(conn):
    """A chart's first bar closes before its session's own close is known, so the
    vol it is banded with is the one the session before closed at. Read from the
    chart's first session only, the bars before that session's close would have
    none, and a band at the money would open on the strikes' vol."""
    _restless(conn)
    _far_closes(conn, 0.60)
    _listed(conn, "ref:AAA260320P00100000", 100.0, "P", 0.30, _WEEK[:1])

    band, _marks, band_from = _week(conn, [_far_put()], _WEEK[1:])
    assert band_from == "money"
    assert [et_day(row[0]) for row in band] == _WEEK[1:]


def test_the_band_spends_its_time_in_sessions_and_holds_across_a_weekend(conn):
    """A Monday 0DTE, banded from the vol its expiry closed Friday at.

    On a calendar clock Friday's close is three days from the expiry and Monday's
    10:30 five and a half hours, so the band would open Monday at 28% of Friday's
    width with the whole session still ahead. The market was shut for the rest.
    On the trading clock Friday's close is one day out: the weekend's gap is two
    fifths of it, landed by the open, and the session spends the other three
    evenly, so 10:30 keeps 5.5 of its 6.5 hours of them."""
    expiry = "2026-01-12"
    expires = epoch_et(f"{expiry} 16:00:00")
    _restless(conn, days=["2026-01-09", expiry])
    _hourly(conn, "U1", {"2026-01-09 15:30:00": 100.0} | _session(expiry, [100.0] * 7))
    _listed(conn, "ref:AAA260112P00100000", 100.0, "P", 0.20, ["2026-01-09"], expiry=expiry)
    sold = epoch_et(f"{expiry} 09:45:00")
    leg = ReplayLeg(conid="FAR", strike=97.0, right="P", expiry=expiry, opened=sold, closed=None,
                    sold=True, basis=None, fills=((sold, -1.0, 0.10),),
                    symbol=option_symbol("AAA", expiry, "P", 97.0))
    stamps = [epoch_et("2026-01-09 15:30:00"),
              *(epoch_et(f"{expiry} {hour}:30:00") for hour in range(9, 16))]

    band, _marks, band_from = replay_model(conn, [leg], [(stamp, 100.0) for stamp in stamps],
                                           underlying_conid="U1", bar_size=BarSize.HOURLY)
    assert band_from == "money"
    deviation = _deviation(band)
    day = 0.20 / 252 ** 0.5
    assert deviation[epoch_et("2026-01-09 16:00:00")] == pytest.approx(day, abs=1e-6), (
        "Friday's close is one trading day from Monday's")
    for hour in range(10, 16):
        at = epoch_et(f"{expiry} {hour}:30:00")
        left = (expires - at) / (6.5 * 3600)
        assert deviation[at] == pytest.approx(day * (0.6 * left) ** 0.5, abs=1e-6), (
            f"{hour}:30 did not keep its share of the session")
    assert deviation[expires] == 0.0, "nothing is left to move at the expiry"


def test_the_bands_edges_are_a_deviation_of_the_log_of_the_price_either_side(conn):
    """A price moves by ratios, so it cannot fall as far as it can rise. On a LEAP
    the standard deviation passes the price itself: ``spot - move`` draws a lower
    edge at or under nothing, as the real TSLA June 2027 call's did at 8.39 under
    a price of 263.55, and the edge a price can reach is ``spot * exp(-sd)``."""
    expiry, vol = "2028-01-21", 0.90
    expires = epoch_et(f"{expiry} 16:00:00")
    opens = [epoch_et(f"{day} 09:30:00") for day in _WEEK]
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1d", source="yahoo",
                bars=[_bar(stamp, 100.0) for stamp in opens])
    for day in _WEEK:
        years = (expires - epoch_et(f"{day} 16:00:00")) / _YEAR
        _option_close(conn, "LEAP", day, bs_price(100.0, 150.0, years, vol, "C"))
    leg = ReplayLeg(conid="LEAP", strike=150.0, right="C", expiry=expiry, opened=None,
                    closed=None, sold=False, basis=None)

    band, _marks, _from = replay_model(conn, [leg], [(stamp, 100.0) for stamp in opens],
                                       underlying_conid="U1", bar_size=BarSize.DAILY)
    at, low, high = band[0]
    deviation = vol * ((expires - at) / _YEAR) ** 0.5
    assert deviation > 1, "premise: a standard deviation wider than the price"
    assert low == pytest.approx(100.0 * math.exp(-deviation), abs=1e-4)
    assert high == pytest.approx(100.0 * math.exp(deviation), abs=1e-4)
    assert low > 0 and low * high == pytest.approx(100.0 ** 2, rel=1e-4)


def _calendar() -> list[ReplayLeg]:
    """A put sold on the March expiry and one bought on the June one, at the 90."""
    return [ReplayLeg(conid=conid, strike=90.0, right="P", expiry=expiry, opened=None,
                      closed=None, sold=sold, basis=None,
                      symbol=option_symbol("AAA", expiry, "P", 90.0))
            for conid, expiry, sold in (("NEAR", _EXPIRY, True), ("FAR", "2026-06-19", False))]


def test_with_no_vol_at_the_money_the_band_reads_the_strikes_on_its_expiry(conn):
    """A calendar measures to its near expiry, the one that dominates the risk. With
    no vol at the money stored, the band reads the near put's own vol, as it would
    read that expiry's at the money: the far put's is what the market charges to
    June, and averaged in, it widened the band by half."""
    _daily(conn, _WEEK, 100.0)
    for conid, expiry, vol in (("NEAR", _EXPIRES, 0.30),
                               ("FAR", epoch_et("2026-06-19 16:00:00"), 0.60)):
        _closes(conn, conid, 90.0, "P", expiry, vol, dict.fromkeys(_WEEK, 100.0))

    band, _marks, band_from = _week(conn, _calendar())
    assert band_from == "strikes"
    assert len(band) == len(_WEEK)
    for at, deviation in _deviation(band).items():
        assert deviation == pytest.approx(0.30 * ((_EXPIRES - at) / _YEAR) ** 0.5, abs=1e-6)


def test_a_replay_says_where_its_band_read_its_vol(conn):
    """Through `replays`, as the page gets it: a card's legs carry the OCC symbol
    their fills were reported under, which is what finds the contract at the money
    on their expiry, and the replay names the source for the legend to say."""
    _restless(conn)
    _far_closes(conn, 0.60)
    sold = "2026-01-06 10:15:00"
    price = bs_price(100.0, 80.0, (_EXPIRES - epoch_et(sold)) / _YEAR, 0.60, "P")
    leg = replace(_leg("FAR", 80.0, "P", _EXPIRY, sold, -1, price),
                  symbol=option_symbol("AAA", _EXPIRY, "P", 80.0))
    assert _replay(conn, [leg])["band_from"] == "strikes"

    _listed(conn, "ref:AAA260320P00100000", 100.0, "P", 0.30, _WEEK)
    replay = _replay(conn, [leg])
    assert replay["band_from"] == "money"
    assert replay["marks"], "the control: the leg is still priced at its own vol"


def _drawn_state(conn, tmp_path) -> dict:
    """The far put sold on 6 January, as a statement stores it under its OCC
    symbol on AAA, and the state payload `/api/state` sends for the journal."""
    from conftest import journal_path
    from test_strategies import _fill

    from optjournal.config import Home
    from optjournal.state import ServeConfig, build_state

    symbol = option_symbol("AAA", _EXPIRY, "P", 80.0)
    _fill(conn, "t1", "1", "2026-01-06 10:15:00", conid="FAR", strike=80.0, expiry=_EXPIRY,
          underlying="AAA", proceeds=150.0)
    conn.execute("UPDATE trades SET symbol = ? WHERE trade_id = 't1'", (symbol,))
    conn.execute("INSERT INTO securities (conid, symbol, underlying_conid, underlying_symbol,"
                 " raw, updated_at) VALUES ('FAR', ?, 'U1', 'AAA', '{}', 'now')", (symbol,))
    conn.commit()
    return build_state(ServeConfig(Home(journal_path(conn), tmp_path / "raw"), query_id=None))


@pytest.mark.parametrize("close", [0.0, math.inf], ids=["zero", "infinite"])
def test_an_underlying_close_that_is_no_price_is_read_as_no_close(conn, tmp_path, clock, close):
    """A close of 0.0, or of a figure no number states, is no price the underlying
    traded at, and no strike is near it: nothing is measured or priced at its
    session, and the band holds the vol at the money of the session before
    forward."""
    import json

    clock["t"] = datetime(2026, 1, 12, 12, tzinfo=UTC)
    _restless(conn)
    _far_closes(conn, 0.60)
    _listed(conn, "ref:AAA260320P00100000", 100.0, "P", 0.30, _WEEK)
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1d", source="yahoo",
                bars=[_bar(epoch_et("2026-01-07 09:30:00"), close)])

    state = _drawn_state(conn, tmp_path)
    json.dumps(state, allow_nan=False)
    [replay] = state["replays"].values()
    assert replay["band_from"] == "money"
    deviation = _deviation(replay["band"])
    assert epoch_et("2026-01-07 16:00:00") not in deviation
    assert epoch_et("2026-01-07 16:00:00") not in [row[0] for row in replay["marks"]]
    at = epoch_et("2026-01-08 16:00:00")
    assert deviation[at] == pytest.approx(0.30 * (_trading_days(at) / 252) ** 0.5, abs=1e-6)


# --------------------------------------------------------------------------
# What if I held? The hypothetical beside the replay (`replay.what_if`).
# --------------------------------------------------------------------------

#: Two weeks of a put sold on Monday and bought back on Wednesday, its expiry the
#: second Friday, as the underlying falls through the strike after the exit.
_HELD = {"2026-01-05": 100.0, "2026-01-06": 100.0, "2026-01-07": 99.0,
         "2026-01-08": 97.0, "2026-01-09": 96.0, "2026-01-12": 94.0, "2026-01-13": 93.0,
         "2026-01-14": 92.0, "2026-01-15": 91.0, "2026-01-16": 90.0, "2026-01-20": 90.0}
_PUT_EXPIRES = epoch_et("2026-01-16 16:00:00")
#: A fill's commission, stated as the cost it is (`stored._cost`).
_FEE = Money(1.0, 1.0, "USD")


def _put(day: str, spot: float) -> float:
    """The 95 put's price at `day`'s 16:00, at the one vol its closes are at."""
    return bs_price(spot, 95.0, (_PUT_EXPIRES - epoch_et(f"{day} 16:00:00")) / _YEAR, 0.30, "P")


def _sold_and_bought(conn, closes: list[tuple[str, int]]) -> tuple[dict, float]:
    """The put sold 2 on Monday at its close and bought back as `closes` says, each
    `(day, quantity)` at that day's close, its fills charged $1 apiece, and the
    realised P&L IBKR would book on it: the replay and that figure."""
    for day, spot in _HELD.items():
        _daily(conn, [day], spot)
    _closes(conn, "P95", 95.0, "P", _PUT_EXPIRES, 0.30, _HELD)
    credit = _put("2026-01-05", 100.0)
    legs = [replace(_leg("P95", 95.0, "P", "2026-01-16", "2026-01-05 15:59:00", -2, credit),
                    commission=_FEE)]
    for day, quantity in closes:
        legs.append(replace(_leg("P95", 95.0, "P", "2026-01-16", f"{day} 15:59:00", quantity,
                                 _put(day, _HELD[day]), marker="C"), commission=_FEE))
    realised = round(sum(-leg.quantity * leg.avg_price * 100 for leg in legs) - len(legs), 2)
    legs[-1] = replace(legs[-1], realized_pnl=Money(realised, realised, "USD"))
    return _replay(conn, legs, closed=f"{closes[-1][0]} 15:59:00"), realised


def test_the_what_if_meets_what_you_took_at_the_exit_and_settles_on_the_print(conn):
    """Held on, the put is marked from the exit at the model's moves, so the line
    meets the realised figure at the exit's bar and Δ is 0 there; each session the
    contract closed is a real close; and at the expiry it is worth its intrinsic,
    exactly, with no closing commission to pay. The chart drawn with the what-if
    off is untouched: its bars end where they did, and the what-if's carry on."""
    replay, realised = _sold_and_bought(conn, [("2026-01-07", 2)])
    whatif = replay["whatif"]
    assert replay["whatif_missing"] is None and whatif, replay["whatif_missing"]
    series = {at: (pnl, source) for at, pnl, source in whatif["series"]}
    exit_bar = epoch_et("2026-01-07 16:00:00")
    assert (whatif["exit_ts"], series[exit_bar][0]) == (exit_bar, realised)
    friday = epoch_et("2026-01-09 16:00:00")
    moved = (_put("2026-01-09", 96.0) - _put("2026-01-07", 99.0)) * 2 * 100
    assert series[friday] == (pytest.approx(realised - moved, abs=0.01), "close")
    # Sold for the credit less its commission, and settled $5 in the money on two.
    held_to_expiry = _put("2026-01-05", 100.0) * 2 * 100 - 1 - 5 * 2 * 100
    assert whatif["series"][-1] == (_PUT_EXPIRES, pytest.approx(held_to_expiry, abs=0.01), "exact")
    assert whatif["settles"] == _PUT_EXPIRES
    # The sessions after the exit's: Thursday to the following Wednesday is five,
    # and the settlement on the Friday ends the series after seven.
    assert whatif["sessions"] == [epoch_et(f"{day} 16:00:00") for day in (
        "2026-01-08", "2026-01-09", "2026-01-12", "2026-01-13", "2026-01-14")]
    drawn = [at for at, _spot in replay["points"]]
    assert drawn[-1] < whatif["points"][0][0] and whatif["points"][-1][0] == _PUT_EXPIRES
    assert drawn[-1] == epoch_et("2026-01-08 16:00:00"), "the drawn chart moved"


def test_a_partial_close_is_part_of_the_exit_so_the_what_if_holds_both(conn):
    """Bought back one on Tuesday and the other on Wednesday, the exit began on
    Tuesday: the what-if holds the two contracts held before it, and settles both."""
    replay, _realised = _sold_and_bought(conn, [("2026-01-06", 1), ("2026-01-07", 1)])
    held_to_expiry = _put("2026-01-05", 100.0) * 2 * 100 - 1 - 5 * 2 * 100
    assert replay["whatif"]["series"][-1][1] == pytest.approx(held_to_expiry, abs=0.01)


def test_a_what_if_is_missing_for_a_reason_the_panel_can_say(conn):
    """Still held, there is no exit to hold past and nothing to say. Held to its
    expiry, nothing was left to hold. Closed with no bar stored after the exit,
    the journal has nothing to mark it at."""
    _daily(conn, list(_HELD), 100.0)
    open_leg = _leg("P95", 95.0, "P", "2026-01-16", "2026-01-05 15:59:00", -1, 1.0)
    held = _replay(conn, [open_leg])
    assert (held["whatif"], held["whatif_missing"]) == (None, None)
    expired = _replay(conn, [open_leg, _leg("P95", 95.0, "P", "2026-01-16",
                                            "2026-01-16 16:00:00", 1, 0.0, marker="C")],
                      closed="2026-01-16 16:00:00")
    assert (expired["whatif"], expired["whatif_missing"]) == (None, "expired")
    conn.execute("DELETE FROM price_bars WHERE ts > ?", (epoch_et("2026-01-07 10:00:00"),))
    late = _replay(conn, [replace(open_leg, commission=_FEE),
                          replace(_leg("P95", 95.0, "P", "2026-01-16", "2026-01-07 15:59:00",
                                       1, 0.5, marker="C"), commission=_FEE,
                                  realized_pnl=Money(48.0, 48.0, "USD"))],
                   closed="2026-01-07 15:59:00")
    assert (late["whatif"], late["whatif_missing"]) == (None, "no_bars")


def test_no_accounting_module_reads_a_replay():
    """The what-if is a figure nobody was charged, kept apart by type and by import:
    no module that totals, scores or costs anything imports `replay`, so nothing a
    replay carries can reach a stat, a card's figure or a cost."""
    import ast

    from conftest import ROOT

    readers = []
    for name in ("stats", "cards", "costs", "history", "campaigns", "strategies",
                 "estimate", "ledger", "money", "nav"):
        tree = ast.parse((ROOT / "src" / "optjournal" / f"{name}.py").read_text("utf-8"))
        for node in ast.walk(tree):
            named = ([alias.name for alias in node.names] if isinstance(node, ast.Import)
                     else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
            if any(module.endswith("replay") for module in named) or (
                    isinstance(node, ast.ImportFrom) and node.module == "optjournal"
                    and any(alias.name == "replay" for alias in node.names)):
                readers.append(name)
    assert readers == [], f"these accounting modules import the replay: {readers}"
