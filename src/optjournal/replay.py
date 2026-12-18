"""Modelled numbers for the replay panel: implied vol, the band, and the marks.

THE MODELLED NUMBERS LIVE HERE. The replay panel shows numbers nobody was
charged: an expected-move envelope, a modelled mark-to-market series, an
effective delta. Those come from an option model, the panel captions them as
modelled, and a quarantine keeps them here: only this module and `demo`, which
prices the demo's option bars, may import `blackscholes`.

That quarantine is why this is a module apart from `bars.py`, whose job is
storage: a module that prices is one whose whole purpose is pricing, and
`bars.py` imports no pricing at all.

TWO VOLS, TWO QUESTIONS. The marks price the contracts held, so each leg is
priced at its own vol, the one the market charged for THAT strike
(`_vol_series`). The band is the underlying's expected move, which is no
strike's: it is what the vol AT THE MONEY states, and a strike far from the
money carries the skew on top of it. Measured on this journal's SPY January
puts at one close, 2026-11-27: 23.0% at the 700 strike, 26.8% at the 670 and
32.2% at the 625, with the money at 727. A band from the strike held would be a
different expected move for each of the three. So the band reads the contract
nearest the money on the expiry it measures to (`MoneyVols`), and the vols of
the strikes held only where the journal holds no such contract, and the payload
says which (`ReplayData.band_from`).

`replay_model` solves each once and hands the legs' vols to both, so where the
band does fall back on them it cannot disagree with the marks about what the
market charged for a contract.

WHAT PRICING READS FROM STORAGE. A vol solve reads an option's and its
underlying's daily closes (`bars.close_series`), and `_path` reads the
underlying's session opens (`bars.opens`), because a fill in a session's first
hour happened next to the open. Storage never reaches back for a model.

EVERY PRICE IS READ AT ITS CLOSE. A stored bar is stamped at its open and carries
its close, so the model places it where it was printed (`_closed_at`): the vol a
bar sees, the fills it holds and the time it has left all run from its close,
and a daily close, stamped at its session's open, is not known until 16:00. The
payload is stamped the same way: every point, band row and mark carries that
close, so the chart draws a price where it was printed and an event inside a
bar is reached at the bar whose P&L already holds it.

TWO HALVES, ONE CONCERN. Below the arithmetic sits the ASSEMBLY: the `replays`
map the panel reads, built from the cards and the position snapshots. `replays`
is the whole interface. It lives here because it needs the marks to build its
event cards (`_annotations` reads the delta a roll removed out of them), so
apart, the marks would cross a module boundary or vol would be solved twice.

ONE FIGURE FURTHER STILL. A closed card's replay also carries what holding on
past the exit would have done (`what_if`), a figure about something that did
not happen. It is built here because it is the marks again, of the legs held at
the exit, and it is kept in a shape of its own (`WhatIfData`): bare numbers, no
`Money`, in a payload no accounting module imports, so it cannot be summed into
anything the broker stated.
"""

from __future__ import annotations

import math
import sqlite3
from bisect import bisect_left
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from functools import cache
from typing import Any, Literal, TypedDict

from optjournal import ibkr
from optjournal.bars import (
    MoneyReach,
    close_series,
    opens,
    option_series,
    series_key,
    underlying_conids,
)
from optjournal.blackscholes import bs_delta, bs_price, implied_vol
from optjournal.clock import (
    MARKET_TZ,
    SESSION_S,
    YEAR_S,
    epoch_et,
    et_day,
    expiry_epoch,
    is_trading_day,
    session_close,
    session_open,
)
from optjournal.fills import OrderId, Position, order_of, position_key
from optjournal.marketdata import (
    VOL_GRID,
    WHATIF_SESSIONS,
    BarSize,
    OptionParts,
    beyond,
    day_epoch,
    option_parts,
    window,
)
from optjournal.money import Money, MoneyData, payload_of
from optjournal.scope import is_odte
from optjournal.stored import Fill, Snapshot, position_of
from optjournal.strategies import Card, Event, Kind
from optjournal.vol import TRADING_DAYS

#: Every option whose daily closes are stored, by root and expiry, as
#: `bars.option_series` reads them.
OptionSeries = Mapping[tuple[str, str], Mapping[str, OptionParts]]

#: The vol at the money on each expiry a replay's legs hold, by the root and
#: expiry it is listed under (`_listing`), as `MoneyVols.on` solves it.
AtTheMoney = Mapping[tuple[str, str], list[tuple[int, float]]]

#: Where a replay's band read its vol: at the money, from the strikes held, or
#: from each on some of its bars.
BandFrom = Literal["money", "strikes", "both"]


@dataclass(frozen=True, slots=True)
class Basis:
    """What a position held before its first fill on record and the price it was
    acquired at, and no entry instant: a snapshot's position and cost, or what the
    history walk says a card's held from before the archive
    (`history.Episode.pre_archive_qty`, `pre_archive_cost`). A holding nothing
    sized is held at 0 at no price (`history.Episode.held_cost_unknown`).

    Its leg is held from before the chart's first bar, so its strike runs from the
    left edge and every bar's P&L counts it. A snapshot's replay is windowed on the
    open date the snapshot states; without one it is fetched as far back as the
    source holds (`window`) and draws the most recent bars (`_drawn_bars`).
    """

    quantity: float
    #: What a unit of it cost, or None where that is unknown, and then the replay
    #: models no P&L for its position (`modelled_marks`).
    price: float | None

    @classmethod
    def at_cost(cls, quantity: float, cost: Money | None, multiplier: float) -> Basis:
        """`quantity` at what a unit of it cost, from what acquiring all of it cost
        as IBKR signs a cost basis (a credit negative), and at no price where that
        is unknown. That cost is the figure the Dashboard's open premium counts the
        holding at (`history.Episode.premium`), so the chart and the Dashboard agree
        on whether it is known."""
        return cls(quantity, None if cost is None or cost.native is None
                   else cost.native / (quantity * multiplier))


@dataclass(frozen=True, slots=True)
class ReplayLeg:
    """One episode's leg, with everything the modelled P&L needs to follow it over
    time, and its position's facts as the history walk decided them."""

    conid: str
    strike: float
    right: str
    expiry: str
    #: When its position opened (`history.Episode.opened_at`), as an epoch; None
    #: when that was before the archive.
    opened: int | None
    #: When its position closed (`history.Episode.closed_at`), as an epoch; None
    #: while it is held.
    closed: int | None
    #: Whether its position opened short (`history.Episode.sold`).
    sold: bool
    #: What it held before its first fill on record, or None for nothing.
    basis: Basis | None
    multiplier: float = 100.0
    #: (epoch, signed quantity delta, price per unit) per fill, oldest first.
    fills: tuple[tuple[int, float, float], ...] = ()
    #: Its contract's OCC symbol, which names the root its expiry is listed
    #: under: what the vol at the money is looked up by (`MoneyVols`). Empty
    #: where a statement gave none, and then its expiry has no such vol.
    symbol: str = ""


#: Cached for `clock.et_day`'s reason: a pure function of a bar stamp, called
#: from inside every per-bar loop, over a key space of the stored bars.
@cache
def _closed_at(stamp: int, bar_size: BarSize) -> int:
    """When a stored bar's price was observed: at its close, not at its stamp.

    Every price here is a CLOSE, and the source stamps a bar at its OPEN (see
    `marketdata.Bar`), so a price belongs at its stamp plus the span of its size,
    and never later than the session's close: the 10:30 hourly bar's price is the
    one printed at 11:30 and the 15:30 bar's the one at 16:00. A daily bar spans
    its session from the open it is stamped at, so its price is the 16:00 close.
    """
    return min(stamp + bar_size.seconds, session_close(stamp))


def _at_close(
    points: list[tuple[int, float]], bar_size: BarSize
) -> list[tuple[int, float]]:
    """Stored ``(stamp, close)`` points, each restamped at its `_closed_at`.

    Every point, band row and mark the replay emits is keyed this way, so the
    three name one instant, the one the bar was priced at.
    """
    return [(_closed_at(stamp, bar_size), close) for stamp, close in points]


def _path(
    conn: sqlite3.Connection,
    conid: str,
    points: list[tuple[int, float]],
    bar_size: BarSize,
) -> list[tuple[int, float]]:
    """The underlying's price at each instant one was printed, oldest first.

    Every bar's close at its close (see `_closed_at`), and a bar's OPEN at its
    stamp wherever that comes after the last close: the start of each session,
    which is the price a fill in the first hour happened next to. The night
    between a 16:00 close and the next open is not trading time, and the gap
    across it is often the largest move in the series. Measured on the real S&P
    on 2026-09-03: 7667.45 at the close, 7686.71 at the open, 7703.52 at 10:30.
    A 09:34 fill interpolated across the night from the prior close solved 22.4%
    for the 7755C, where the price around it (7688.02) solves 18.4%.
    """
    opened = opens(conn, conid, bar_size=bar_size, start=points[0][0], end=points[-1][0])
    path: list[tuple[int, float]] = []
    for stamp, close in points:
        if stamp in opened and (not path or stamp > path[-1][0]):
            path.append((stamp, opened[stamp]))
        path.append((_closed_at(stamp, bar_size), close))
    return path


def _spot_at(path: list[tuple[int, float]], ts: int) -> float | None:
    """Underlying price at ``ts``, between the two prints either side of it.

    ``path`` is stamped at the instant of each print (see `_path`), so the two
    prices bracketing a fill really do surround it.
    """
    if not path or ts < path[0][0] or ts > path[-1][0]:
        return None
    for index in range(1, len(path)):
        if path[index][0] >= ts:
            prev_ts, prev_px = path[index - 1]
            next_ts, next_px = path[index]
            width = (next_ts - prev_ts) or 1
            return prev_px + ((ts - prev_ts) / width) * (next_px - prev_px)
    return path[-1][1]


def _vol_series(
    conn: sqlite3.Connection,
    legs: list[ReplayLeg],
    points: list[tuple[int, float]],
    underlying_conid: str | None,
    bar_size: BarSize,
) -> dict[str, list[tuple[int, float]]]:
    """Implied vol per contract, as ``(observed_at, vol)``, from each option's OWN
    prices.

    What a leg is priced at: the vol the market charged for THIS contract, which
    the marks read, and the band only where it has no vol at the money
    (`MoneyVols`).

    An option's daily close is paired with the underlying's daily close for the
    same session, which both are stamped at the open of, and both are the 16:00
    close. So the vol is solved at 16:00, with the time to expiry left at 16:00,
    and it is observed from 16:00: observed from the stamp, it was known across
    the whole session it closed, which on a 0DTE is the settlement read from the
    open. Pairing against the CHART series instead
    looks equivalent and is not: a chart may be hourly, and interpolating a
    daily close into it prices the option against a spot the market never
    showed and books the discrepancy as volatility.

    Per CONTRACT rather than averaged, because pricing a leg wants its own vol.
    A contract closed and opened again on one card is two legs (`_replay_legs`),
    so its vol is solved once, from its closes and every leg's fills of it.
    """
    if not points or not legs or not underlying_conid:
        return {}
    low, high = points[0][0], points[-1][0]
    path = _path(conn, underlying_conid, points, bar_size)
    daily = dict(close_series(conn, underlying_conid, bar_size=VOL_GRID))
    out: dict[str, list[tuple[int, float]]] = {}
    for leg in legs:
        expiry = expiry_epoch(leg.expiry)
        if expiry is None:
            continue
        if leg.conid not in out:
            found = out[leg.conid] = []
            # From the open of the chart's first session, which an hourly chart's
            # first bar can be hours after.
            closes = close_series(
                conn, leg.conid, bar_size=VOL_GRID, start=session_open(low), end=high,
            )
            for stamp, close in closes:
                spot = daily.get(stamp)
                if spot is None:
                    continue
                at = _closed_at(stamp, VOL_GRID)
                years = (expiry - at) / YEAR_S
                vol = implied_vol(close, spot, leg.strike, years, leg.right)
                if vol is not None:
                    found.append((at, vol))
        out[leg.conid].extend(_anchor_vols(leg, path, expiry))
    return {conid: sorted(found) for conid, found in out.items() if found}


def _anchor_vols(
    leg: ReplayLeg, path: list[tuple[int, float]], expiry: int
) -> list[tuple[int, float]]:
    """Implied vol from the trade's own fills.

    This exists because a price source's history can start AFTER a trade did.
    Measured on this journal: the TSLA 270P was sold on 2026-07-24, and the
    source's first bar for that contract is 2026-07-27 -- so the band, the
    effective delta and the modelled P&L were all absent across the entry
    session, which is the one part of a replay a reader most wants. Asking the
    source for an earlier window returns nothing; the data does not exist. The
    fill does: the market charged 5.24 for that contract at 10:35, which is an
    option price as real as any close.

    Spot comes from _spot_at, between the two prints that surround the fill's
    own instant (see `_path`), and this is the one place that pairing is
    correct, where pairing a daily close that way is not: a fill carries a
    genuine intraday instant that the series brackets, while a daily close is a
    16:00 price the hourly series only reaches at its last bar.

    Only fills inside the chart window are used, since a spot outside it cannot
    be read; anything the solve rejects (a price below intrinsic, a fill after
    expiry) is dropped rather than defaulted, so a gap stays a gap. A
    snapshot-only leg has no fills, so it anchors on nothing: its cost basis
    carries no timestamp.
    """
    found: list[tuple[int, float]] = []
    for stamp, _quantity, price in leg.fills:
        spot = _spot_at(path, stamp)
        if spot is None:
            continue
        years = (expiry - stamp) / YEAR_S
        vol = implied_vol(price, spot, leg.strike, years, leg.right)
        if vol is not None:
            found.append((stamp, vol))
    return found


#: The share of a trading day's variance that lands between one close and the
#: next open, as an ASSUMPTION rather than a per-underlying measurement. Measured
#: on this journal's stored daily opens and closes, nineteen underlyings over up
#: to 843 sessions each: 0.27 to 0.50, 0.39 on average, 0.37 on SPY and 0.31 on
#: the S&P's own index, whose open is printed from stocks not yet open.
OVERNIGHT_SHARE = 0.4


@cache
def _sessions_after(day: date, last: date) -> int:
    """The trading days after `day` up to and including `last`: five to a week,
    and the weekdays of what is left of one, as `clock.is_trading_day` counts."""
    weeks, rest = divmod(max((last - day).days, 0), 7)
    return weeks * 5 + sum(is_trading_day(day + timedelta(days=n)) for n in range(1, rest + 1))


def _trading_years(at: int, expiry: int) -> float:
    """The time left from `at` to `expiry` on the clock the vol at the money is
    solved and spent on: in TRADING days, each a night and then a session, over
    the trading-day year (`vol.TRADING_DAYS`).

    A calendar clock spends an expected move evenly over nights and weekends,
    when the market is shut and the underlying does not move. At a close that is
    harmless, since the vol solved there carries the same clock back out. Between
    closes it is not: held forward from Friday's close, a Monday 0DTE would have
    spent nine tenths of its time by the open with all of its session ahead. On
    this clock a night is `OVERNIGHT_SHARE` of a day and lands at the open, and
    the session spends the rest evenly, so the band tapers across the hours a
    chart draws and holds across the ones it does not.
    """
    if expiry <= at:
        return 0.0
    moment = datetime.fromtimestamp(at, MARKET_TZ)
    day, last = moment.date(), datetime.fromtimestamp(expiry, MARKET_TZ).date()
    today = 0.0
    if is_trading_day(day):
        if at < session_open(at):
            today = 1.0
        else:
            close = min(session_close(at), expiry)
            today = (1 - OVERNIGHT_SHARE) * max(close - at, 0) / SESSION_S
    return (today + _sessions_after(day, last)) / TRADING_DAYS


#: How long a vol at the money is held forward, in seconds: four days, so a
#: Friday's close reaches the Tuesday after a holiday Monday. A reference
#: contract prints every session, so this spans a missed print and no more.
#: Older than that it was observed in another market, which is what a contract
#: the journal traded, near the money for a day and far from it since, leaves
#: behind: measured on the real S&P, a 7625 put near the money on 2026-09-18
#: would have banded the 25th, a week later and three days from its expiry. The
#: band then reads the strikes held, and says so.
MONEY_FRESH_S = 4 * 86400


def _listing(leg: ReplayLeg) -> tuple[str, str] | None:
    """The root and expiry a leg's contract is listed under, what the vol at the
    money is kept by, or None where its symbol is no OCC one."""
    parts = option_parts(leg.symbol)
    return None if parts is None else (parts.root, leg.expiry)


@dataclass
class MoneyVols:
    """Implied vol AT THE MONEY per expiry, as ``(observed_at, vol)``, oldest
    first: what the band reads, solved once for every replay on an expiry.

    An expected move is the underlying's, and the vol that states it is the one at
    the money: a strike away from it carries the skew (see the module docstring),
    so the band of a put sold far below the market drew wider than the same
    underlying's band beside a call.

    At each session's close it is solved from the contract nearest the money of
    every one stored on that expiry (`bars.option_series`): the ones the journal
    traded and the reference ones fetched beside them (`barplan`). One further
    out than the reach `barplan` names them by (`bars.MoneyReach`) is not at the
    money, and one whose close solves no plausible vol is a print and not a price
    (`_plausible`). A session with none, or whose underlying closed at 0.0, which
    no strike is near, has no observation, and the band holds the last one forward
    for as long as it is fresh (`_fresh`). Of two as near, the one out of the
    money is read, where the trading is.

    Solved on the trading clock (`_trading_years`), the one the band spends it
    on, so at a close the two cancel and the band is what the option's price
    said.

    One for a whole payload (`replays`), because several cards hold one expiry
    and each would solve it again: a listing is solved when the first replay on
    it asks, over every close stored, and read by the rest.
    """

    conn: sqlite3.Connection
    #: Every option whose daily closes are stored, by root and expiry.
    series: OptionSeries
    _solved: dict[tuple[str, tuple[str, str]], list[tuple[int, float]]] = field(
        default_factory=dict)

    @classmethod
    def stored(cls, conn: sqlite3.Connection) -> MoneyVols:
        return cls(conn, option_series(conn))

    def on(self, underlying_conid: str, listing: tuple[str, str]) -> list[tuple[int, float]]:
        """The vol at the money on `listing`, a root and expiry (`_listing`), of
        the underlying whose series `underlying_conid` keys."""
        key = (underlying_conid, listing)
        if key not in self._solved:
            self._solved[key] = self._solve(underlying_conid, listing)
        return self._solved[key]

    def _solve(self, underlying_conid: str, listing: tuple[str, str]) -> list[tuple[int, float]]:
        expiry, contracts = expiry_epoch(listing[1]), self.series.get(listing)
        measure = MoneyReach.of(self.conn, underlying_conid)
        realised = measure.realised
        if expiry is None or not contracts or realised is None:
            return []
        daily = dict(close_series(self.conn, underlying_conid, bar_size=VOL_GRID))
        closes = {conid: dict(close_series(self.conn, conid, bar_size=VOL_GRID))
                  for conid in contracts}
        observed: list[tuple[int, float]] = []
        for stamp in sorted({stamp for by_stamp in closes.values() for stamp in by_stamp}):
            spot, at = daily.get(stamp), _closed_at(stamp, VOL_GRID)
            if spot is None or (reach := measure.at(stamp, expiry, spot)) is None:
                continue
            nearest = sorted(
                (abs(parts.strike / spot - 1), _in_the_money(parts, spot), conid)
                for conid, parts in contracts.items() if stamp in closes[conid])
            for distance, _inside, conid in nearest:
                if distance > reach:
                    break
                parts = contracts[conid]
                vol = implied_vol(closes[conid][stamp], spot, parts.strike,
                                  _trading_years(at, expiry), parts.right)
                if vol is not None and _plausible(vol, realised):
                    observed.append((at, vol))
                    break
        return observed


#: How many times over, or under, an implied vol at the money may sit from what
#: its underlying has realised and still be a vol. A close is a last print, and
#: on a strike nobody was trading yet the last print is no price: measured on
#: this journal's reference contracts, the SNDK January 100 put printed 0.15 with
#: its underlying at 101.14, which solves 4% on a stock realising 106%. Of 920
#: closes within reach of the money the other 918 solved between 0.48 and 1.77
#: times the realised vol, those two 0.02 and 0.04.
MONEY_VOL_SANE = 4.0


def _plausible(vol: float, realised: float) -> bool:
    """Whether an implied vol at the money is within `MONEY_VOL_SANE` times of the
    underlying's `realised` one, a percentage on the same trading-day year."""
    return realised / MONEY_VOL_SANE <= vol * 100 <= realised * MONEY_VOL_SANE


def _in_the_money(parts: OptionParts, spot: float) -> bool:
    return parts.strike > spot if parts.right == "P" else parts.strike < spot


def _held_forward(series: list[tuple[int, float]], stamp: int) -> float | None:
    """The last observed value at or before ``stamp``, or None before the first.

    Held forward rather than interpolated toward the next observation: an
    interpolated vol asserts a value between two closes that nothing was priced
    at, while holding forward says only "this is the last thing the market told
    us". None before the first observation, so a gap reads as absent information
    rather than as a narrow range or a zero P&L.
    """
    found: float | None = None
    for observed_at, value in series:
        if observed_at > stamp:
            break
        found = value
    return found


def _fresh(series: list[tuple[int, float]], stamp: int) -> float | None:
    """The last value observed at or before ``stamp`` and no more than
    `MONEY_FRESH_S` before it, or None."""
    found: float | None = None
    for observed_at, value in series:
        if observed_at > stamp:
            break
        found = value if stamp - observed_at <= MONEY_FRESH_S else None
    return found


def _position(leg: ReplayLeg, at: int) -> tuple[float, float]:
    """A leg's signed quantity and the cash it has moved by ``at``: ``(quantity, cash)``.

    A fill counts once it has happened, one at exactly ``at`` included, and a
    `Basis` before any bar. Cash is money received, so a sale is positive; a
    `Basis` of unknown cost counts as none, and `modelled_marks` draws no P&L.
    """
    quantity, cost = (leg.basis.quantity, leg.basis.price or 0.0) if leg.basis else (0.0, 0.0)
    cash = -quantity * cost * leg.multiplier
    for fill_at, delta_qty, price in leg.fills:
        if fill_at > at:
            break
        quantity += delta_qty
        cash -= delta_qty * price * leg.multiplier
    return quantity, cash


def _priced(legs: list[ReplayLeg]) -> bool:
    """Whether what every leg held before its first fill on record cost is known."""
    return all(leg.basis is None or leg.basis.price is not None for leg in legs)


def _basis(legs: list[ReplayLeg], at: int) -> list[tuple[ReplayLeg, int]]:
    """The legs a bar is modelled from, each with its expiry epoch.

    The legs HELD at ``at``, less any that have expired by then: an expired
    contract has no horizon left to measure. Held rather than ever-held, because a
    roll closes one contract and opens another, and the position after it is the
    new one's. Empty when everything held has expired, which is a settled position.

    With nothing held, the context AFTER the trade is measured to what the
    position ended on (the legs held just before its last fill), and any other
    flat bar, the context before entry included, to every contract, each once.
    Measured to every leg after the close, a near leg closed weeks earlier would
    pull the horizon in, and the band would taper to nothing at that leg's expiry
    and then reappear.
    """
    held = [leg for leg in legs if _position(leg, at)[0]]
    if not held:
        held = _ended_on(legs, at) or list({leg.conid: leg for leg in legs}.values())
    return [
        (leg, expiry)
        for leg in held
        if (expiry := expiry_epoch(leg.expiry)) is not None and expiry >= at
    ]


def _ended_on(legs: list[ReplayLeg], at: int) -> list[ReplayLeg]:
    """The legs held just before the last fill, when ``at`` is past every fill."""
    stamps = sorted({fill_at for leg in legs for fill_at, _qty, _price in leg.fills})
    if not stamps or at < stamps[-1]:
        return []
    for stamp in reversed(stamps):
        held = [leg for leg in legs if _position(leg, stamp - 1)[0]]
        if held:
            return held
    return []


def expected_move_band(
    legs: list[ReplayLeg],
    points: list[tuple[int, float]],
    bar_size: BarSize,
    vols: dict[str, list[tuple[int, float]]],
    money: AtTheMoney,
) -> tuple[list[list[float]], BandFrom | None]:
    """A one-standard-deviation envelope, per underlying bar, keyed by its close,
    and where it read its vol: ``(band, band_from)``.

    Spot and time-to-expiry are per BAR, so the envelope moves and tapers hourly;
    the vol input steps daily, because the source serves no intraday option
    history and there is nothing finer to solve against. Each bar is read at its
    CLOSE (see `_closed_at`): its spot is the close, the vol is the latest one
    observed by then, and the time left runs from then. That instant is also the
    row's stamp, the same one the chart's point carries (see `_at_close`). So
    the last bar of an expiry session, which closes AT the expiry, is drawn with
    no width: nothing is left to move.

    Each bar is measured from its `_basis`, the legs held at that bar, to the
    NEAREST of their expiries, which is the one that dominates the risk. That is
    what makes the envelope narrow as a trade ages and step outward when a roll
    pushes expiry further out.

    The vol is the one AT THE MONEY on that expiry (`MoneyVols`), spent on the
    trading clock it was solved on. Where the journal holds none by that bar it
    is the average of the vols of the legs held on that expiry, on the calendar
    clock those are solved on (`_vol_series`): the strikes' own vols, which carry
    their skew, so the payload says which a band read (`BandFrom`). A leg on a
    later expiry plays no part in either, since its vol is what the market charges
    to that later date.

    The edges are a standard deviation of the LOG of the price either side of
    it, ``spot * exp(-sd)`` and ``spot * exp(sd)``, because a price moves by
    ratios: it cannot fall as far as it can rise. ``spot - move`` and ``spot +
    move`` are near enough on a month and wrong on a LEAP, where on the real TSLA
    June 2027 call they drew a lower edge of 8.39 under a price of 263.55.
    """
    band: list[list[float]] = []
    sources: set[BandFrom] = set()
    for at, spot in _at_close(points, bar_size):
        basis = _basis(legs, at)
        if not basis:
            continue
        horizon = min(expiry for _, expiry in basis)
        nearest = (_listing(leg) for leg, expiry in basis if expiry == horizon)
        at_money = [
            vol
            for listing in sorted({found for found in nearest if found is not None})
            if (vol := _fresh(money.get(listing, []), at)) is not None
        ]
        if at_money:
            deviation = sum(at_money) / len(at_money) * math.sqrt(_trading_years(at, horizon))
            sources.add("money")
        else:
            observed = [
                vol
                for vol in (_held_forward(vols.get(leg.conid, []), at)
                            for leg, expiry in basis if expiry == horizon)
                if vol is not None
            ]
            if not observed:
                continue
            deviation = sum(observed) / len(observed) * math.sqrt((horizon - at) / YEAR_S)
            sources.add("strikes")
        band.append([at, round(spot * math.exp(-deviation), 4),
                     round(spot * math.exp(deviation), 4)])
    return band, "both" if len(sources) > 1 else next(iter(sources), None)


def modelled_marks(
    legs: list[ReplayLeg],
    points: list[tuple[int, float]],
    bar_size: BarSize,
    vols: dict[str, list[tuple[int, float]]],
) -> list[list[float | None]]:
    """Modelled P&L and effective delta per bar: ``[close, pnl, delta]``.

    P&L is cash flow to date plus the mark-to-market of whatever is still open --
    the standard formulation, and the reason it behaves correctly through a
    partial close or a roll rather than only for a clean open-then-close. A
    closing fill moves value out of the open leg and into realised cash, so once
    a position is flat the figure FREEZES at what the trade made instead of
    continuing to mark a contract nobody holds.

    Each bar is read at its CLOSE (see `_closed_at`), the instant its price was
    printed: a fill inside the bar is already in the position, the vol is the
    latest one observed by then, and the time to expiry runs from then. The row
    is stamped at that close too, like the point it is drawn on, so the first
    mark holding a fill is the first one stamped at or after it.

    The PRICING is exact: repricing an option's own close at the vol solved from
    it returns that close to 1e-14, so nothing is approximated in the model
    itself. The chart's mark is not a restatement of a broker figure though --
    it applies that vol to the BAR's spot and the BAR's time to expiry. So the
    series TRACKS the broker's mark rather than matching it: close enough to trust
    the shape, not close enough to quote as the position's value, which is why the
    card beside the chart states the broker's figure.

    Gross of commission, unlike every accounting figure in this journal. A
    per-bar commission would have to invent when the cost was incurred, and the
    card beside the chart already states the net figure the broker billed.

    Effective delta is ``sum(signed quantity * delta)``, without the multiplier,
    so a delta-neutral strangle reads 0.0 and a short put reads a positive
    fraction -- the scale the reference chart uses.

    It is ``None`` on any bar where nothing is HELD: before the opening fill, and
    after a close takes the position flat. 0.0 cannot serve there, because on a
    symmetric axis 0.0 means delta-neutral -- a real state, and the one a strangle
    is opened in -- so reporting it for an empty position states a position that
    was never held. P&L keeps reporting through the same bars; see the note at
    the append.

    A LEG BRINGS ITS CASH AND ITS VALUE TOGETHER, OR NEITHER. A held leg the
    model cannot price on a bar (no vol observed yet, or none ever solved) is
    left out of that bar whole: booking the cash it paid without the value it
    bought would read a covered LEAP as its whole debit lost until its first
    close. Once flat a leg's value is zero whatever the model can say, so its
    cash always counts, and a closed trade ends at what its fills made. A leg
    past its expiry and still held (no closing fill yet) is worth its
    settlement: intrinsic at the expiry's own spot, frozen there, with no delta.

    A bar is modelled when a leg it is measured from (see `_basis`) has a vol. So
    a trade whose every contract has expired ends where the envelope does rather
    than drawing a P&L that swings with spot for a contract that settled. The
    envelope can start before it, on a bar the money had a vol by and the strike
    held did not.

    Its P&L is None on every bar of a position part of whose cost is unknown
    (`Basis.price`): what it made is unknown, and its exposure is still drawn.
    """
    if not vols:
        return []
    closes = _at_close(points, bar_size)
    priced = _priced(legs)
    marks: list[list[float | None]] = []
    for at, spot in closes:
        if not any(
            _held_forward(vols.get(leg.conid, []), at) is not None
            for leg, _ in _basis(legs, at)
        ):
            continue
        pnl = delta = 0.0
        # Whether any HELD leg was priced, a different question from whether the
        # bar could be: a bar before the opening fill or after the close is priced
        # with nothing held, and its delta is None rather than 0.0 (see the
        # docstring).
        exposed = False
        for leg in legs:
            quantity, cash = _position(leg, at)
            if not quantity:
                pnl += cash
                continue
            expiry = expiry_epoch(leg.expiry)
            if expiry is None:
                continue
            if at > expiry:
                # Settled: its intrinsic at the expiry's spot, so its P&L stops
                # moving with spot.
                settled = _spot_at(closes, expiry)
                if settled is not None:
                    unit = bs_price(settled, leg.strike, 0.0, 0.0, leg.right)
                    pnl += cash + quantity * unit * leg.multiplier
                continue
            vol = _held_forward(vols.get(leg.conid, []), at)
            if vol is None:
                continue
            years = (expiry - at) / YEAR_S
            unit = bs_price(spot, leg.strike, years, vol, leg.right)
            pnl += cash + quantity * unit * leg.multiplier
            delta += quantity * bs_delta(spot, leg.strike, years, vol, leg.right)
            exposed = True
        # P&L is still reported when nothing is held, and that asymmetry is
        # deliberate rather than an oversight. Cash flow to date with no open leg
        # left to mark IS the trade's result: it is frozen because the trade
        # finished, so the figure is true. Exposure has no such post-close value
        # -- there is nothing to be exposed by -- so it is absent instead.
        marks.append([at, round(pnl, 2) if priced else None,
                      round(delta, 4) if exposed else None])
    return marks


def replay_model(
    conn: sqlite3.Connection,
    legs: list[ReplayLeg],
    points: list[tuple[int, float]],
    *,
    underlying_conid: str | None,
    bar_size: BarSize | None,
    money: MoneyVols | None = None,
) -> tuple[list[list[float]], list[list[float | None]], BandFrom | None]:
    """The band, the modelled marks and where the band read its vol, for one
    replay: ``(band, marks, band_from)``.

    ``bar_size`` is the grid ``points`` are on, which is what places each price
    at its close. None only for an underlying the journal does not know, and
    then there is nothing to model. ``money`` is the payload's `MoneyVols`, from
    a caller that models many replays, and made here for one that models one.

    The legs' vols are solved once here and handed to both, so where the band
    falls back on them it cannot disagree with the P&L series drawn inside it
    about what the market charged for a contract (see the module docstring).

    A bar whose underlying closed at 0.0 is modelled at nothing: it is no price
    the underlying traded at, so no option is priced against it.
    """
    points = [(stamp, spot) for stamp, spot in points if spot > 0]
    if not points or bar_size is None:
        return [], [], None
    vols = _vol_series(conn, legs, points, underlying_conid, bar_size)
    money = money or MoneyVols.stored(conn)
    at_money = {listing: money.on(underlying_conid, listing)
                for listing in map(_listing, legs) if listing and underlying_conid}
    band, band_from = expected_move_band(legs, points, bar_size, vols, at_money)
    return band, modelled_marks(legs, points, bar_size, vols), band_from


def delta_around(
    marks: list[list[float | None]], stamp: int
) -> tuple[float | None, float | None]:
    """Effective delta immediately before and after an event, as ``(before, after)``.

    The pair a roll is judged by: the reference implementation this feature
    imitates puts "Eff Delta 17 -> 10" on its roll card, because the number that
    matters about a roll is how much exposure it removed.

    ``before`` is the last mark whose bar CLOSED strictly before the event and
    ``after`` the first that closed at or after it, so an opening fill correctly
    reports ``None -> 0.56``: there was no position to have a delta, and inventing
    0.0 there would read as "we were delta-neutral" rather than "we were not in
    the trade". A mark is stamped at its bar's close (see `modelled_marks`), so
    the bar a 10:35 fill falls in is the one stamped 11:30, already holding it,
    and the "after" read here is the frame the page lights the event's card at.

    Either side may be None at a window edge, when no bar in the window had a
    solvable vol, or because the neighbouring bar HELD nothing -- `modelled_marks`
    reports delta as None off-position, and this carries that through rather than
    flattening it to 0.0. A closing event therefore reads ``0.32 -> None``, which
    is the honest shape: it had exposure, and now there is none to have.
    """
    before: float | None = None
    after: float | None = None
    for row in marks:
        row_stamp = row[0]
        assert row_stamp is not None, "every mark is stamped at its bar's close"
        if row_stamp < stamp:
            before = row[2]
        else:
            after = row[2]
            break
    return before, after


# --------------------------------------------------------------------------
# Assembly: the payload the replay panel reads, from the cards and the book.
# `replays` is the whole interface.
# --------------------------------------------------------------------------


#: Context either side of the trade window when CHARTING, as a FRACTION of the
#: window itself. `window` pads what gets FETCHED (wide is free and already
#: stored); this is what gets drawn.
#:
#: Proportional rather than fixed, because a fixed count cannot serve both ends
#: of the range. A fixed session of 7 hourly bars suits a multi-day hold, but on
#: a one-day-old position it is 8 pad bars around 6 real ones, 57% of the chart,
#: measured on the real journal, and on a 0DTE held two hours it would be 14
#: around 3.
#:
#: 0.15 rather than a larger share because the preference is explicitly for LESS
#: padding: it holds the pad at or under ~25% of the chart for every window
#: length the journal actually produces, where 0.25 peaked at 40%.
CONTEXT_FRACTION = 0.15

#: The floor on that fraction, in bars; the ceiling is each size's
#: `BarSize.context_cap`.
#:
#: The floor keeps the shortest trades an answer to "what was it doing just
#: before I entered": pure proportionality gives a one-bar trade no lead-in at
#: all. One rather than two because two makes a 1-bar trade 80% padding; at one
#: it is 67%, and a chart with a single bar inside has no good answer anyway.
#:
#: The ceiling exists because context stops paying at some width: three years of
#: daily bars around a LEAP is not context, it is a different chart.
CONTEXT_MIN_BARS = 1

#: Calendar days of bars READ either side of a window, before trimming. Wider
#: than any ceiling above can keep, so the trim decides the chart rather than the
#: query silently capping it. Free: these rows are already stored locally.
_READ_PAD_DAYS = 14

#: Bars DRAWN for a contract whose open date is unknown. Fetching `SNAPSHOT_FLOOR_DAYS`
#: days (`marketdata`) is right; charting all of them is not -- the real LEAP produced 757
#: daily points spanning three years for a position held about one, and a chart
#: that wide answers a different question than "how has this position behaved".
#:
#: A count rather than a date, because the honest statement is "we do not know
#: when this was opened" and any date would be a guess. Anchored on the RIGHT
#: edge: the most recent bars are the ones a holder is actually looking at, and
#: truncating the left says nothing false -- the series simply starts where the
#: chart starts, as it already does for a contract whose history begins at its
#: listing date.
#:
#: Two years of sessions, so a LEAP still shows its whole life when its life is
#: shorter than that, and the longest-dated one shows the part that matters.
SNAPSHOT_DRAW_BARS = 504


@dataclass(frozen=True, slots=True)
class ReplaySeries:
    """The underlying series one replay chart draws, and which grid it is on.

    `bar_size` is carried even when `points` is empty, because the panel says
    which grid it drew: a reader comparing two charts must not have to guess
    whether a flat stretch is a quiet week or a coarser grid.
    """

    #: None when the symbol resolves to no underlying the journal knows.
    conid: str | None
    #: The grid actually drawn, or the preferred one when nothing was stored.
    bar_size: BarSize | None
    points: list[tuple[int, float]] = field(default_factory=list)


def _drawn_bars(
    points: list[tuple[int, float]], start: int | None, end: int, bar_size: BarSize
) -> list[tuple[int, float]]:
    """The bars a chart draws of those read: the trade window plus context
    proportional to it, floored and capped, or for a window with no start
    (`start` None) the most recent `SNAPSHOT_DRAW_BARS`.

    Trimming by BAR COUNT rather than by clock is what keeps two charts
    comparable: a window measured in calendar days lands on a different number
    of sessions depending on which weekday the trade opened, and once the x axis
    is ordinal a calendar-day pad has no consistent width at all.

    The COUNT is proportional to the window because one number cannot serve a
    two-hour 0DTE and a ten-day hold (see `CONTEXT_FRACTION`).
    """
    if start is None:
        return points[-SNAPSHOT_DRAW_BARS:]
    inside = [p for p in points if start <= p[0] <= end]
    keep = max(CONTEXT_MIN_BARS,
               min(bar_size.context_cap, round(len(inside) * CONTEXT_FRACTION)))
    before = [p for p in points if p[0] < start]
    after = [p for p in points if p[0] > end]
    return before[-keep:] + inside + after[:keep]


def replay_bars(
    conn: sqlite3.Connection,
    symbol: str,
    *,
    conids: dict[str, str],
    opened_at: str | None,
    closed_at: str | None,
    now: datetime,
) -> ReplaySeries:
    """The underlying series a replay chart should draw for one trade window.

    On the grid `window` gives the window, the one `barplan` fetched it on, so a
    short trade gets its hourly series and a LEAP its daily one.

    A preferred size that yields nothing falls back to the other
    (`BarSize.fallback`), because a partial backfill should draw the other grid
    rather than a blank chart. The size actually drawn is returned, for the
    reason `ReplaySeries` carries it.

    ``conids`` is `underlying_conids`, read once by the caller rather than once
    per card.
    """
    conid = series_key(symbol.strip(), conids)
    if not conid:
        return ReplaySeries(conid=None, bar_size=None)
    preferred = window(opened_at, closed_at, now)[0]
    start = day_epoch(opened_at)
    # A journal stamp truncates to its date, so a closing day's epoch is that
    # day's MIDNIGHT -- every bar of the session the trade closed in sorts after
    # it.
    closed = day_epoch(closed_at)
    end = (closed + 86400 - 1) if closed is not None else int(now.timestamp())
    pad = _READ_PAD_DAYS * 86400
    lo, hi = (0 if start is None else max(0, start - pad)), end + pad
    for size in (preferred, preferred.fallback):
        points = close_series(conn, conid, bar_size=size, start=lo, end=hi)
        if points:
            return ReplaySeries(conid=conid, bar_size=size,
                                points=_drawn_bars(points, start, end, size))
    return ReplaySeries(conid=conid, bar_size=preferred)


class StrikeData(TypedDict):
    """One holding's strike (a leg, `_replay_legs`), sided by its opening and spanning
    that holding."""

    strike: float
    put_call: str
    side: Literal["short", "long"]
    frm: int | None
    to: int | None


class AnnotationLeg(TypedDict):
    strike: float | None
    put_call: str | None
    buy_sell: str | None
    action: ibkr.Action | None
    quantity: int | float
    avg_price: float | None
    currency: str


class Annotation(TypedDict):
    """One event's card on the replay's timeline (`_annotations`)."""

    ts: int
    bar: int
    label: str
    kind: Kind
    legs: list[AnnotationLeg]
    cash: MoneyData
    commission: MoneyData
    realized: MoneyData | None
    delta_before: float | None
    delta_after: float | None
    #: Whether any leg is still held once the event's last fill is done: a delta
    #: after it can be missing while exposure remains, before a bar has closed.
    held_after: bool


class ReplayData(TypedDict):
    """One replay, in the one shape the panel reads for every replay (`_replay`)."""

    key: str
    underlying: str | None
    currency: str | None
    #: The grid its points are on, as the panel names it ("hourly", "daily", or
    #: "no" for an underlying the journal does not know), and whether a bar is
    #: part of a session.
    bars: Literal["hourly", "daily", "no"]
    intraday: bool
    points: list[list[float]]
    strikes: list[StrikeData]
    opened_ts: int | None
    closed_ts: int | None
    fills: list[int]
    band: list[list[float]]
    #: Where the band read its vol (`expected_move_band`): at the money, from
    #: the strikes held, or from each on some of its bars. None with no band.
    band_from: BandFrom | None
    marks: list[list[float | None]]
    #: Whether what it held before its first fill on record cost is unknown, so no
    #: mark carries a P&L (`modelled_marks`).
    cost_unknown: bool
    events: list[Annotation]
    #: What holding on past the exit would have done (`what_if`), HYPOTHETICAL and
    #: drawn only when the reader asks; None while held, and for a closed card the
    #: journal cannot model one for, which `whatif_missing` then says why.
    whatif: WhatIfData | None
    whatif_missing: WhatIfMissing | None


def _strikes_of(legs: list[ReplayLeg]) -> list[StrikeData]:
    """One entry per leg, a holding of one contract (`_replay_legs`), sided by how it
    was OPENED and spanning when it was held: a contract held twice on one card is
    two segments.

    The window is what makes a strike a SEGMENT rather than a full-width rule.
    Drawn edge to edge, a strike claims to have existed for the whole chart --
    including the session of context before entry, and every bar after a roll
    moved it somewhere else. The reference implementation draws segments for
    exactly this reason: the picture should say which levels were live when.

    Side is the position's as it opened (`ReplayLeg.sold`) because a closed
    contract holds the same strike twice, sold to open and bought to close. A
    strike you sold is a level you are defending and one you bought is a level
    you paid for; the chart encodes that difference, so reading it off the wrong
    fill inverts the meaning of every line.

    The segment runs from when the position opened to when it closed, the
    history walk's (`ReplayLeg.opened`, `closed`). ``to`` is None while the
    contract is still held, which the page draws to the right edge. ``frm`` is
    None for a leg whose entry is unknown, held from before the archive -- drawn
    full width, because the honest statement there is "held throughout" rather
    than a guessed start.
    """
    out: list[StrikeData] = [{"strike": leg.strike, "put_call": leg.right,
                              "side": "short" if leg.sold else "long",
                              "frm": leg.opened, "to": leg.closed} for leg in legs]
    return sorted(out, key=lambda row: row["strike"])


def _held(leg: ReplayLeg, at: int) -> bool:
    """Whether its position is held at ``at``, opened by then and not yet closed."""
    return (leg.opened is None or leg.opened <= at) and (leg.closed is None or at < leg.closed)


def _replay_legs(card: Card) -> list[ReplayLeg]:
    """One ReplayLeg per episode of the card that took fills of a leg it draws,
    carrying its fill schedule.

    One per position rather than one per fill, because the mark-to-market walks a
    running position: a contract sold to open and bought to close is ONE leg with
    two fills, and treating it as two legs would hold both at once and double the
    position. One per episode rather than per contract, because a contract closed
    and opened again on one card was held twice, and as one leg it would read as
    held between the two.

    Quantities are signed as the fill states them -- IBKR sends -3 for a sale --
    so cash flow and position both fall out of the same number without a
    buy_sell branch. Each order leg the card draws is on the leg of each episode
    that took fills of it, as what that episode took (`stored.OrderLeg.over`).

    When the position opened and closed, its side and what it held before its
    first fill on record are its episode's: walked from flat instead, a put sold
    before the archive and bought back inside it would chart as a long opened by
    the buyback.
    """
    took: list[dict[tuple[OrderId, str | None], list[Fill]]] = []
    for episode in card.episodes:
        mine: dict[tuple[OrderId, str | None], list[Fill]] = {}
        for part in episode.fill_parts.values():
            key = (order_of(part.account_id, part.ib_order_id, part.trade_id), part.conid)
            mine.setdefault(key, []).append(part)
        took.append(mine)
    grouped: dict[int, dict[str, Any]] = {}
    for order in (order for event in card.events for order in event.orders):
        for leg in order.legs:
            conid = leg.conid or ""
            if not conid or leg.strike is None or not leg.expiry:
                continue
            holders = [(i, mine[(order.key, leg.conid)]) for i, mine in enumerate(took)
                       if (order.key, leg.conid) in mine]
            if not holders:
                raise ValueError(f"card {card.anchor} draws {conid}, which none of its "
                                 "episodes holds")
            for i, parts in holders:
                share = leg.over(parts)
                entry = grouped.setdefault(i, {
                    "conid": conid,
                    "symbol": leg.symbol,
                    "strike": leg.strike,
                    "right": leg.put_call or "",
                    "expiry": leg.expiry,
                    "multiplier": leg.multiplier or 100.0,
                    "fills": [],
                })
                stamp = epoch_et(share.first_fill_at)
                if stamp is not None and share.avg_price is not None:
                    entry["fills"].append((stamp, float(share.quantity), share.avg_price))
    out: list[ReplayLeg] = []
    for i, entry in grouped.items():
        episode = card.episodes[i]
        quantity, cost, multiplier = (episode.pre_archive_qty, episode.pre_archive_cost,
                                      entry["multiplier"])
        out.append(ReplayLeg(
            conid=entry["conid"], strike=entry["strike"], right=entry["right"],
            expiry=entry["expiry"], opened=epoch_et(episode.opened_at),
            closed=epoch_et(episode.closed_at) if episode.is_closed else None,
            sold=episode.sold,
            basis=Basis.at_cost(quantity, cost, multiplier) if quantity
            else Basis(0.0, None) if episode.held_cost_unknown else None,
            multiplier=multiplier, fills=tuple(sorted(entry["fills"])),
            symbol=entry["symbol"],
        ))
    return out


def _snapshot_leg(snapshot: Snapshot) -> ReplayLeg:
    """The single leg a position snapshot implies.

    One constructor because the strikes and the modelled marks need the SAME
    leg: built twice, the two could disagree about the basis and the chart would
    draw a strike segment for a position the P&L series was not following.

    A `Basis` rather than a fill: a position reaching this path has no fills
    anywhere -- that is what makes it snapshot-only -- so it is held flat across
    the window at the cost basis the snapshot states, the one its episode is
    counted at (`history.Verdict.SNAPSHOT_ONLY`).
    """
    multiplier = snapshot.multiplier or 100.0
    return ReplayLeg(
        conid=snapshot.conid,
        strike=snapshot.strike or 0.0,
        right=snapshot.put_call or "",
        expiry=snapshot.expiry or "",
        opened=None,
        closed=None,
        sold=snapshot.position < 0,
        basis=Basis.at_cost(float(snapshot.position), snapshot.cost_basis, multiplier),
        multiplier=multiplier,
        symbol=snapshot.symbol,
    )


def _annotations(
    events: Sequence[Event], legs: list[ReplayLeg], marks: list[list[float | None]],
    stamps: list[int],
) -> list[Annotation]:
    """One card per EVENT on the timeline: what was done, what it cost, what it changed.

    An event, not a fill. A four-leg iron condor opened in one order is one
    decision and belongs on one card; splitting it per fill would turn a single
    act into four annotations that each look like a separate trade. The grouping
    is strategies.py's, already computed, and so is ``kind``, what the event did
    (`strategies.kind`), so the card needs no detection of its own and cannot
    disagree with the event caption shown elsewhere on the same page.

    Delta before and after come from the modelled marks, so a roll states the
    exposure it removed. An OPENING event reports ``None -> x``: there was no
    position to have a delta. ``held_after`` is read off when each leg's position
    opened and closed (`_held`), not the marks, so an event after the newest bar is
    not mistaken for a close.

    Each names its ``bar``, the index into the drawn points (`stamps`) of the
    first whose close is at or after it: a point is stamped at its bar's close
    (`_drawn`), so that bar spans the event and its P&L already holds it, and
    it is the frame the page lights the card at, seeks to and stops on. The
    nearer point before it closed before the event happened, which on a daily
    chart is a whole session early. An event after the last close is reached at
    the last bar.
    """
    last = max(len(stamps) - 1, 0)
    out: list[Annotation] = []
    for event in events:
        stamp = epoch_et(event.first_fill_at)
        if stamp is None:
            continue
        money = event.money
        before, after = delta_around(marks, stamp)
        done = max((epoch_et(leg.last_fill_at) or stamp for leg in event.legs), default=stamp)
        out.append({
            "ts": stamp,
            "bar": min(bisect_left(stamps, stamp), last),
            "label": event.label,
            "kind": event.kind,
            # Only what a card shows. Passing the whole leg would ship account
            # ids and both currencies' worth of every figure into a tooltip.
            "legs": [
                {
                    "strike": leg.strike,
                    "put_call": leg.put_call,
                    "buy_sell": leg.buy_sell,
                    "action": ibkr.action(leg.open_close),
                    "quantity": leg.quantity,
                    "avg_price": leg.avg_price,
                    "currency": leg.currency,
                }
                for leg in event.legs
            ],
            "cash": money.proceeds.payload(),
            "commission": money.commission.payload(),
            "realized": payload_of(event.realized_pnl),
            "delta_before": before,
            "delta_after": after,
            "held_after": any(_held(leg, done) for leg in legs),
        })
    return sorted(out, key=lambda row: row["ts"])


# --------------------------------------------------------------------------
# What if I held? The one figure here that is not even modelled from what
# happened, but from what did not: kept in its own shape, beside the rest.
# --------------------------------------------------------------------------

#: Where a what-if point's figure comes from (`WhatIfData.series`): a bar every
#: contract still held closed a real daily close at, which the model reprices
#: exactly (`close`); any other bar the model marks (`model`); and the settlement,
#: intrinsic at the expiry's own print, which is a fact rather than a mark
#: (`exact`).
WhatIfSource = Literal["close", "model", "exact"]

#: Why a closed card's replay carries no what-if, as the panel says it: its
#: realised P&L is not stated in its contracts' one currency, or a cost it held
#: is unknown (`unpriced`); it was held to its expiry, so nothing was left to hold
#: (`expired`); no bar after its exit is stored (`no_bars`); or the model can
#: price none (`no_model`).
WhatIfMissing = Literal["unpriced", "expired", "no_bars", "no_model"]


class WhatIfData(TypedDict):
    """What holding the position on past its exit would have done: HYPOTHETICAL.

    Nothing here was charged, booked or even held, so nothing here is Money: the
    figures are bare numbers in the contracts' currency, and no accounting module
    reads a replay (`test_replay`'s import check), so a figure that never happened
    cannot reach a total, a stat or a cost.

    WHAT IS HELD. The legs held just before the exit, as if it never happened: the
    exit is the run of fills that only closed, after the last that opened anything
    (`_exit`), so a partial close is part of it and a roll is not. A rolled
    campaign holds what it held before its final close.

    ANCHORED TO WHAT YOU TOOK. At each bar the figure is the broker-stated realised
    P&L of the position, plus the change in the model's mark of the legs held from
    the exit's bar to this one: `realised + (mark(t) - mark(exit))`. So at the exit
    bar it IS the realised figure, Δ is exactly 0 there, and the model's error in
    the LEVEL of a mark cannot show up as a gain or a loss nobody made: only its
    movement does. It carries the commission the real trade paid, the closing one
    included, as an exit at that bar would have; the drawn line before the exit is
    the same modelled P&L, moved by one constant to meet the realised figure.

    The settlement is the one figure that is not anchored, because it is not
    modelled: once every contract held has expired, the position is worth its
    intrinsic at each expiry's own print (`modelled_marks` says the same of a leg
    held past expiry), and the figure is what the fills before the exit booked
    plus that, with no closing commission to pay (`exact`). Where the model was
    off at the exit, the line steps to it there, and the step is the model's
    error, shown rather than spread.
    """

    #: The broker-stated realised P&L the series is anchored to, net of
    #: commission, in the contracts' currency.
    realised: float
    #: The bar the series is anchored at, where Δ is 0: the first whose close holds
    #: the exit's last fill, or the one before it where that bar is the settlement.
    exit_ts: int
    #: The first bar whose close holds the opening fill: where the series starts,
    #: and an exit rule is applied from.
    entry_ts: int
    #: The underlying's ``[close, price]`` after the last bar the replay draws, so a
    #: chart drawing the what-if runs on past its own last point.
    points: list[list[float]]
    #: ``(close, pnl, source)`` per bar, from the entry's to the last the what-if
    #: reads, the settlement's where it settles first.
    series: list[tuple[int, float, WhatIfSource]]
    #: The last bar of each session after the exit's, oldest first, up to
    #: `marketdata.WHATIF_SESSIONS`: what "+1d", "+3d" and "+1w" end at.
    sessions: list[int]
    #: The settlement's bar where the series ends at one, else None.
    settles: int | None
    #: Opened on its own expiry day (`scope.is_odte`): the what-if runs to that
    #: session's close and no further.
    odte: bool
    #: The 09:30 of the exit's session, which a clock time on it is counted from.
    session_open: int
    #: The opening credit (positive) or debit (negative), net of commission, which
    #: an exit rule's target and stop are measured against (`strategies.Card.
    #: premium`); None where the opening fill is not on record.
    premium: float | None


@dataclass(frozen=True, slots=True)
class Booked:
    """What the broker stated of a closed card, which its what-if is anchored to."""

    #: Its realised P&L, net of commission, in its contracts' currency, or None
    #: where no one currency states it.
    realised: float | None
    #: Its opening credit or debit (`strategies.Card.premium`), likewise.
    premium: float | None
    #: Opened on its own expiry day (`scope.is_odte`).
    odte: bool
    #: When it closed, as the card says it.
    closed_at: str | None

    @classmethod
    def of(cls, card: Card, currency: str | None) -> Booked:
        def native(figure: Money | None) -> float | None:
            ok = figure is not None and currency is not None and figure.currency == currency
            return figure.native if ok and figure is not None else None
        return cls(realised=native(card.realized_pnl), premium=native(card.premium),
                   odte=bool(card.episodes) and all(map(is_odte, card.episodes)),
                   closed_at=card.closed_at)


def _opens_at(leg: ReplayLeg, stamp: int) -> bool:
    """Whether a leg's fills at `stamp` took its position further from flat."""
    before, after = _position(leg, stamp - 1)[0], _position(leg, stamp)[0]
    return abs(after) > abs(before) + 1e-9


def _exit(legs: list[ReplayLeg]) -> tuple[int, int] | None:
    """When a closed position's exit began and ended, ``(first, last)``: the run of
    fills at the end that only closed, after the last fill that opened anything.
    None while anything is still held, or with no fill on record."""
    stamps = sorted({fill_at for leg in legs for fill_at, _qty, _price in leg.fills})
    if not stamps or any(_position(leg, stamps[-1])[0] for leg in legs):
        return None
    first = stamps[-1]
    for stamp in reversed(stamps):
        if any(_opens_at(leg, stamp) for leg in legs):
            break
        first = stamp
    return first, stamps[-1]


def _closes_of(conn: sqlite3.Connection, conid: str) -> set[int]:
    """The instants a contract's real daily closes were printed at (`_closed_at`)."""
    return {_closed_at(stamp, VOL_GRID) for stamp, _ in close_series(conn, conid,
                                                                     bar_size=VOL_GRID)}


def what_if(
    conn: sqlite3.Connection,
    legs: list[ReplayLeg],
    bars: ReplaySeries,
    events: Sequence[Event],
    booked: Booked,
    *,
    now: datetime,
) -> tuple[WhatIfData | None, WhatIfMissing | None]:
    """What holding a closed card's position on past its exit would have done, or
    why the journal cannot say: ``(whatif, missing)``, both None while it is held.

    Read on the replay's own grid, over the bars it draws and on past them to
    `marketdata.beyond`, which `barplan` fetches ahead of time for every closed
    hold (see `WhatIfData` for what is held and how it is anchored). The legs' vols
    are solved again over that span, from every fill they took, the exit's
    included: the market's price for a contract at the exit says what it was
    worth whether or not it was sold, so the what-if is marked at what the
    market charged after it as the hold was.
    """
    spans = _exit(legs)
    if spans is None:
        return None, None
    begun, last = spans
    held = [leg for leg in legs if _position(leg, begun - 1)[0]]
    settling = [expiry_epoch(leg.expiry) for leg in held]
    if not held or None in settling:
        return None, "no_model"
    expiries = [stamp for stamp in settling if stamp is not None]
    settles = max(expiries)
    if last >= settles:
        return None, "expired"
    commissions = [event.money.commission.native for event in events
                   if (stamp := epoch_et(event.first_fill_at)) is not None and stamp >= begun]
    if booked.realised is None or not _priced(legs) or None in commissions:
        return None, "unpriced"
    if bars.conid is None or bars.bar_size is None or not bars.points:
        return None, "no_bars"
    size, drawn = bars.bar_size, bars.points
    end = beyond(booked.closed_at, max(leg.expiry for leg in held), now)
    later = close_series(conn, bars.conid, bar_size=size, start=drawn[-1][0] + 1,
                         end=end) if end is not None else []
    points = [(stamp, spot) for stamp, spot in [*drawn, *later] if spot > 0]
    closes = _at_close(points, size)
    after = [at for at, _spot in closes if at >= last]
    if not after or (after[0] < settles and len(after) < 2):
        return None, "no_bars"
    # The exit's bar, or the one before it where the exit and the settlement fall
    # in one bar: an anchor there would set the settlement equal to what you took.
    anchor = after[0] if after[0] < settles else max(
        (at for at, _spot in closes if at < last), default=None)
    entry = min((at for at, _spot in closes
                 if at >= min(f[0] for leg in legs for f in leg.fills)), default=None)
    if anchor is None or entry is None:
        return None, "no_model"

    vols = _vol_series(conn, legs, points, bars.conid, size)
    kept = [replace(leg, fills=tuple(f for f in leg.fills if f[0] < begun), closed=None)
            for leg in legs]
    marked = {int(row[0]): row[1] for row in modelled_marks(kept, points, size, vols)
              if row[0] is not None}
    at_exit = marked.get(anchor)
    if at_exit is None:
        return None, "no_model"
    exit_cash = sum(-qty * price * leg.multiplier for leg in legs
                    for fill_at, qty, price in leg.fills if fill_at >= begun)
    # A commission is stated as the cost it is, a charge positive (`stored._cost`).
    exit_cash -= sum(c for c in commissions if c is not None)
    printed = {leg.conid: _closes_of(conn, leg.conid) for leg in held}
    series: list[tuple[int, float, WhatIfSource]] = []
    for at, _spot in closes:
        if at < entry or (end is not None and at > max(end, anchor)):
            continue
        if at >= settles:
            spots = [_spot_at(closes, expiry) for expiry in expiries]
            if None in spots:
                break
            value = sum(_position(leg, begun - 1)[0] * leg.multiplier
                        * bs_price(spot, leg.strike, 0.0, 0.0, leg.right)
                        for leg, spot in zip(held, spots, strict=True) if spot is not None)
            series.append((at, round(booked.realised - exit_cash + value, 2), "exact"))
            break
        pnl = marked.get(at)
        if pnl is None:
            continue
        live = [leg for leg in held if (expiry_epoch(leg.expiry) or 0) > at]
        source: WhatIfSource = ("close" if at == session_close(at)
                                and all(at in printed[leg.conid] for leg in live)
                                else "model")
        series.append((at, round(booked.realised + pnl - at_exit, 2), source))
    if not any(at > anchor for at, _pnl, _source in series):
        return None, "no_model"
    shown = series[-1][0]
    exit_day = et_day(anchor)
    sessions = [at for at, _pnl, _source in series
                if at > anchor and at == session_close(at) and et_day(at) != exit_day]
    return {
        "realised": round(booked.realised, 2),
        "exit_ts": anchor,
        "entry_ts": entry,
        "points": [[at, spot] for at, spot in closes
                   if at > _closed_at(drawn[-1][0], size) and at <= shown],
        "series": series,
        "sessions": sessions[:WHATIF_SESSIONS],
        "settles": shown if series[-1][2] == "exact" else None,
        "odte": booked.odte,
        "session_open": session_open(anchor),
        "premium": None if booked.premium is None else round(booked.premium, 2),
    }, None


def _drawn(points: list[tuple[int, float]], bar_size: BarSize | None) -> list[list[float]]:
    """The chart's points: each close at the instant it was printed.

    Stamped as the band and the marks are (see `_at_close`), so the chart draws a
    close where it happened. That is what lets the page read every event with
    one rule: a fill inside a bar lies between the previous close and this one,
    so its dot is revealed, its card lit and its fill counted in the P&L readout
    on the same frame. ``bar_size`` is None only for an underlying the journal
    does not know, and then there is nothing to draw.
    """
    if bar_size is None:
        return []
    return [[at, close] for at, close in _at_close(points, bar_size)]


_BARS_NAMED: dict[BarSize, Literal["hourly", "daily"]] = {
    BarSize.HOURLY: "hourly", BarSize.DAILY: "daily"}


def _replay(
    conn: sqlite3.Connection,
    underlyings: dict[str, str],
    money: MoneyVols,
    *,
    key: str,
    underlying: str | None,
    start: str | None,
    opened: str | None,
    closed: str | None,
    legs: list[ReplayLeg],
    currency: str | None,
    filled: Sequence[str | None],
    events: Sequence[Event],
    booked: Booked | None,
    now: datetime,
) -> ReplayData:
    """One replay, in the one shape the panel reads for every replay.

    `legs` drive the strikes and the marks together, so a segment can never be
    drawn for a position the P&L series was not following. `currency` is the
    contracts', the one the marks are in, or None where they are in several.
    `filled` is when each leg was first filled, and it and `events` are empty for
    a snapshot, which has no fills anywhere. The bars start at `start`, and
    `opened` is when the trade opened, None where that is unknown: a card's
    first fill on record, and its open date, which a card held from before the
    archive does not have. `booked` is what the broker stated of a card, which its
    what-if is anchored to, and None for a snapshot, which has no exit to hold past.
    """
    bars = replay_bars(conn, underlying or "", conids=underlyings,
                       opened_at=start, closed_at=closed, now=now)
    band, marks, band_from = replay_model(
        conn, legs, bars.points, underlying_conid=bars.conid, bar_size=bars.bar_size,
        money=money)
    points = _drawn(bars.points, bars.bar_size)
    whatif, missing = (None, None) if booked is None else what_if(
        conn, legs, bars, events, booked, now=now)
    return {
        "key": key,
        "underlying": underlying,
        "currency": currency,
        "bars": _BARS_NAMED[bars.bar_size] if bars.bar_size else "no",
        "intraday": bars.bar_size is not None and bars.bar_size.intraday,
        "points": points,
        "strikes": _strikes_of(legs),
        # Epochs, so the page never parses a timezone. Every journal stamp is
        # US Eastern (clock.epoch_et carries the evidence) and the chart
        # labels the same zone, so fills and bars share one timeline.
        "opened_ts": epoch_et(opened),
        "closed_ts": epoch_et(closed),
        "fills": sorted({ts for ts in map(epoch_et, filled) if ts is not None}),
        "band": band,
        "band_from": band_from,
        "marks": marks,
        "cost_unknown": not _priced(legs),
        "events": _annotations(events, legs, marks, [int(at) for at, _close in points]),
        "whatif": whatif,
        "whatif_missing": missing,
    }


def replays(
    conn: sqlite3.Connection,
    cards: Sequence[Card],
    book: Sequence[Snapshot],
    *,
    holdings: Sequence[Card],
    claims: Mapping[Position, Card],
    now: datetime,
) -> tuple[dict[str, ReplayData], dict[str, str]]:
    """Every replay the page opens, by its key, and the key of the one each position
    on `book` opens, by its position key: ``(replays, of_position)``.

    One per card, keyed by its anchor, the handle the page finds the card by: the
    cards the Trades tab draws (`cards`) and `holdings`, the home category's cards
    Holdings names, unscoped. Replays live in one map rather than inline on each row,
    because a strangle's two position rows are ONE trade: a copy each would ship
    the underlying series twice and let a reader open two charts of the same
    position and wonder why they differ. A drawn card that is also held is
    replayed as held, so a Holdings row opens one chart whatever the trade type.

    A row of `book` opens the replay of the card its position's newest episode is
    on (`claims`, `strategies.book_cards`), still held or closed by fills since the
    snapshot, whatever subset of trades the Trades tab is showing. Close a strike
    and reopen it and both cards share a conid, and two accounts can hold one
    contract, so claiming by conid alone would aim a live position at another
    trade's chart. A position no card holds gets its own single-strike replay,
    keyed `pos:` and its position key. That is the snapshot-only case -- a
    contract held from before the archive, which has no fills anywhere and is
    otherwise the position with the most history and no way to see it.
    """
    underlyings, money = underlying_conids(conn), MoneyVols.stored(conn)
    held = {card.anchor: card for card in holdings}
    shown = {card.anchor: card for card in cards} | held
    out: dict[str, ReplayData] = {}
    for key, card in shown.items():
        opening, currencies = card.opening, {leg.currency for leg in card.legs}
        currency = currencies.pop() if len(currencies) == 1 else None
        out[key] = _replay(
            conn, underlyings, money, key=key, underlying=opening.underlying,
            start=opening.first_fill_at, opened=card.opened_at, closed=card.closed_at,
            legs=_replay_legs(card), currency=currency,
            filled=[leg.first_fill_at for leg in card.legs], events=card.events,
            booked=Booked.of(card, currency), now=now,
        )
    of_position = {position_key(position): card.anchor for position, card in claims.items()}
    for snapshot in book:
        position = position_key(position_of(snapshot))
        if position in of_position:
            continue
        key = of_position[position] = "pos:" + position
        # A snapshot has no fills, so its side comes from the signed position and
        # its window from the open date the snapshot states, if any.
        out[key] = _replay(
            conn, underlyings, money, key=key, underlying=snapshot.underlying_symbol,
            start=snapshot.open_date_time, opened=snapshot.open_date_time, closed=None,
            legs=[_snapshot_leg(snapshot)], currency=snapshot.currency, filled=[], events=[],
            booked=None, now=now,
        )
    return out, of_position
