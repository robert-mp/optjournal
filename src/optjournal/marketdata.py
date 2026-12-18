"""Historical price bars, fetched and parsed. No database, no journal.

A leaf module like ``money``: it knows how to ask a market-data source for
bars and how to read the answer, and nothing about episodes, lifecycles
or SQLite. ``barplan`` decides which contract, ``window`` which span of it a holding's
replay reads, and ``bars`` keeps what comes back.

Three facts about the data drove the design, each verified against the live
endpoint rather than assumed:

* Bars are requested by an explicit epoch window (``period1``/``period2``)
  rather than a coarse range bucket, so one request maps exactly onto a
  position's holding span. A 2026-07-22 -> 2026-08-05 hourly request for TSLA
  returns 70 bars from 13:30Z to 19:30Z: session-aligned to 09:30-15:30 ET.

* The last hourly bar of a US session is a HALF bar. The session ends at
  16:00 ET, so the 15:30 bar spans thirty minutes, giving **seven** bars per
  session rather than six or eight. Nothing may assume uniform bar width --
  not the chart's x-axis, not any aggregation.

* Option contracts are served at DAILY granularity only. An intraday request
  for an OCC symbol returns a well-formed response with an *empty* timestamp
  array. That is neither an error nor a symbol-format problem, so
  :func:`fetch_bars` returns an empty list for it and callers can distinguish
  "no bars here" from "the request failed".

Every failure is `net`'s: a `NotFound` when the source has no chart for the
symbol, which an expired option's endpoint becomes once its history is gone, a
`Malformed` for a reply that is not a chart, and a `FetchError` for the rest.

One correctness rule outranks the rest: ``close`` and friends arrive as nulls
on sessions with no print -- roughly one day in five on a quiet option strike.
They stay ``None`` all the way into the database. Coercing them to ``0.0``
would draw an option's value collapsing to nothing, which reads as a
catastrophic loss rather than as a gap.

The source does not stamp two daily series alike: an option's bar at ET
midnight, an underlying's at the open, the VIX's before dawn. So every daily bar
is read stamped at the open of its ET session (`clock.session_open`), and a
session has one stamp in every daily series stored.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from optjournal.clock import (
    MARKET_TZ,
    SESSION_S,
    day_of,
    expiry_epoch,
    midnight,
    parse_day,
    session_open,
)
from optjournal.net import Malformed, get_json, number


class BarSize(StrEnum):
    """A bar size this journal stores, with what each reader needs to know of it.

    Hourly for a position held days, daily for one held months. Not every interval
    the source offers: the ones the chart renders. The value is the source's own
    interval name and what `price_bars.bar_size` holds, so a size binds into SQL and
    prints as itself.
    """

    #: How long a bar spans: its price is the one printed this long after its stamp,
    #: and never after its session's close.
    seconds: int
    #: Whether the source serves it on an intraday grid, whose off-grid live stub
    #: the parser drops (`_on_grid`).
    intraday: bool
    #: The most context a replay chart draws either side of a trade, in bars: a
    #: session of lead-in on the hourly grid, a trading week on the daily one.
    context_cap: int
    _fallback: str

    def __new__(cls, value: str, seconds: int, intraday: bool, context_cap: int,
                fallback: str) -> BarSize:
        size = str.__new__(cls, value)
        size._value_ = value
        size.seconds, size.intraday, size.context_cap = seconds, intraday, context_cap
        size._fallback = fallback
        return size

    HOURLY = "1h", 3600, True, 7, "DAILY"
    DAILY = "1d", SESSION_S, False, 5, "HOURLY"

    @property
    def fallback(self) -> BarSize:
        """The size a replay chart draws when this one holds nothing."""
        return BarSize[self._fallback]


#: How far back the source serves hourly bars. It refuses an hourly range starting
#: more than 730 days ago, so an older underlying window is asked daily only, and
#: its replay draws the daily series.
HOURLY_HISTORY_DAYS = 729



def horizon(moment: datetime) -> int:
    """The end of any window of bars asked for at `moment`: tomorrow, the furthest
    the source has anything to answer with."""
    return int((moment + timedelta(days=1)).timestamp())


#: The grid the vol solve reads an option's closes and its underlying's on,
#: whatever grid the chart is on: the source keeps an option's history daily only,
#: so each daily close is paired with the underlying's daily close of its session.
VOL_GRID = BarSize.DAILY


#: Above this many calendar days a window is charted daily rather than hourly:
#: a 5-8 day hold wants hourly (21-42 points), while a months-long position
#: wants daily or the series becomes hundreds of points for no added insight.
HOURLY_LIMIT_DAYS = 40


#: How far back to look for a contract whose open date is unknown.
#: The source truncates to whatever it actually holds -- a 2025-01-01 request
#: for the LEAP returned bars from 2025-02-03, the contract's listing date --
#: so asking wide costs nothing and needs no guess about an unknown open date.
SNAPSHOT_FLOOR_DAYS = 1100


def day_epoch(stamp: str | None) -> int | None:
    """The ET midnight that begins a journal timestamp's day, or None when
    unparseable.

    Journal stamps are ``YYYY-MM-DD`` or ``YYYY-MM-DD HH:MM:SS``, in ET like every
    fill; only the date matters for a bar window, so the time is ignored.
    """
    day = parse_day(day_of(stamp))
    return None if day is None else midnight(day)


def _calendar_days(sessions: int) -> int:
    """Calendar days that hold `sessions` trading days, with the weekends they
    reach across."""
    return sessions + 2 * math.ceil(sessions / 5)


def _pad_days(grid: BarSize) -> int:
    """Calendar days of context fetched either side of a hold charted on `grid`:
    the trading days its widest context spans (`BarSize.context_cap` bars, a
    session of hourly ones, a trading week of daily ones) and one more for a
    holiday, with the weekends they reach across."""
    return _calendar_days(
        math.ceil(grid.context_cap / math.ceil(SESSION_S / grid.seconds)) + 1)


#: Trading sessions after a closed holding's exit that its replay can carry the
#: what-if to (`replay.WhatIfData`): a week's, the furthest horizon the panel
#: offers ("+1w").
WHATIF_SESSIONS = 5


def beyond(closed_at: str | None, expiry: str | None, now: datetime) -> int | None:
    """Where the bars a closed holding's what-if reads end: `WHATIF_SESSIONS`
    sessions after the day it closed, one more for a holiday, with the weekends
    they reach across, and never past its contract's expiry session or the
    source's `horizon`. None for a holding still held, or for one with no expiry,
    which no option model prices past its exit.

    Planned AHEAD, beside the hold's own window (`barplan`): the source removes an
    option's chart days after it expires, so a contract's closes after the exit
    exist only if they were asked for while it was listed, never on the day a
    reader asks what holding on would have done.

    The end of that last day, so a close on a Friday still reaches the Monday
    session a holiday pushes the fifth one to. The expiry's close is the 16:00 of
    its session, which every bar of that session is stamped before.
    """
    closed, settles = day_epoch(closed_at), expiry_epoch(expiry)
    if closed is None or settles is None:
        return None
    end = closed + (_calendar_days(WHATIF_SESSIONS + 1) + 1) * 86400
    return min(end, settles, horizon(now))


def window(
    opened_at: str | None, closed_at: str | None, now: datetime,
) -> tuple[BarSize, int, int]:
    """The grid a holding's replay draws its underlying on, and the window of bars
    it reads, as ``(grid, start, end)``: what `barplan` fetches for the holding,
    its hold padded either side for that grid (`_pad_days`) and never past the
    source's `horizon`.

    Hourly when the hold, padded for an hourly chart, spans at most
    `HOURLY_LIMIT_DAYS` and starts within the source's hourly history
    (`HOURLY_HISTORY_DAYS`); daily otherwise. Sized from the padded window, the
    one fetched, so a chart reads the grid its bars were fetched on.
    """
    opened, closed = day_epoch(opened_at), day_epoch(closed_at)
    ceiling = horizon(now)

    def padded(grid: BarSize) -> tuple[BarSize, int, int]:
        pad = _pad_days(grid) * 86400
        # No open date on record: ask wide and let the source truncate
        # to the contract's real listed life. Guessing an open date from the
        # cost basis would match several sessions and state a fact we lack.
        start = (opened - pad) if opened is not None else int(
            (now - timedelta(days=SNAPSHOT_FLOOR_DAYS)).timestamp())
        return grid, start, min((closed + pad) if closed is not None else ceiling, ceiling)

    grid, start, end = padded(BarSize.HOURLY)
    if ((end - start) / 86400 > HOURLY_LIMIT_DAYS
            or start < int((now - timedelta(days=HOURLY_HISTORY_DAYS)).timestamp())):
        return padded(BarSize.DAILY)
    return grid, start, end


#: The value stored in ``price_bars.source`` for every bar this module fetches.
SOURCE = "yahoo"

#: The demo's option bars, computed rather than fetched (`demo.write_demo_bars`).
SYNTHETIC_SOURCE = "synthetic"

#: Trust order for the same ``(conid, bar_size, ts)``. A fetch from a
#: higher-ranked source overwrites a stored row; a re-fetch from a lower-ranked
#: one leaves it alone.
#:
#: ``synthetic`` is the demo's computed bars and sits below everything real, so a
#: genuine fetch always displaces one and never the reverse. It is listed rather
#: than left to the ELSE-0 default so the ordering is stated in one place.
SOURCE_RANK: dict[str, int] = {SYNTHETIC_SOURCE: 0, SOURCE: 10}

_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"


@dataclass(frozen=True)
class Bar:
    """One bar's open and close, the two prices a reader reads. ``ts`` is the
    bar's OPEN, epoch seconds, UTC. Either price may be ``None`` -- see the module
    docstring.
    """

    ts: int
    open: float | None
    close: float | None


@dataclass(frozen=True)
class BarRequest:
    """One contract, one granularity, one window. ``start``/``end`` are epoch
    seconds. ``kind`` is ``option``, ``reference``, ``underlying``, ``watchlist`` or ``context``,
    which names the window in a dry run and orders the manifest: what the source
    does with a request is told by the facts it was planned with.
    """

    conid: str
    symbol: str
    bar_size: BarSize
    start: int
    end: int
    kind: str
    #: The source removes the contract's chart once it has expired, an option's,
    #: so a 404 for a window wholly past says there is nothing left to ask for.
    may_vanish: bool = False
    #: The contract is one this journal never traded, named from a strike ladder
    #: (`money_strike`), so the exchange may never have listed it: a 404 says so,
    #: at any time, and is no failure of the run.
    may_not_exist: bool = False

    @property
    def key(self) -> tuple[str, BarSize]:
        return (self.conid, self.bar_size)


@dataclass(frozen=True)
class Quote:
    """The last trade the source knows about, and WHEN it was.

    Already in every chart response, in a `meta` block the bar parser reads past
    and drops. So this costs no extra request: `fetch_bars` and `fetch_quote` hit
    the same URL, and the watchlist's stored close and live price come from one
    endpoint.

    `at` is NOT decoration. A quote has no meaning without its age: outside
    market hours the source keeps serving Friday's last trade, and a number that
    old presented as "live" is worse than showing yesterday's close honestly. The
    page renders the age, and the age comes from here.

    Deliberately NOT `market_state`. Verified rather than assumed: the chart
    response carries no `marketState` field for either a stock or an ETF, so a
    boolean "market open" here would have to be inferred from the clock -- a
    second calendar, wrong on holidays and half-days. The age is a measurement;
    open-or-closed would be a guess wearing a measurement's clothes.

    `previous_close` comes from the same block, so the change is computed against
    what the source itself considers the prior settle rather than against a stored
    bar that may be a different session.
    """

    price: float | None
    #: Epoch seconds, UTC, of the last trade. None when the source omits it,
    #: which makes the price unusable rather than merely undated -- see
    #: `parse_quote`.
    at: int | None
    previous_close: float | None
    #: The company or fund name, from the same `meta` block, at NO extra request.
    #: Nullable because it is fetched fact and the surface has to work without it:
    #: a watchlist row shows the bare symbol until a quote has arrived.
    #:
    #: Probed live across nine symbols (six stocks, an ETF, a dual-class ticker and
    #: an OCC option): present on every one, in a 25-key block that carries no
    #: implied vol. Kept with the quote rather than stored, and not taken from
    #: `securities.description`, which is IBKR's spelling ("TESLA INC" against
    #: this source's "Tesla, Inc.") and names only what a statement has.
    name: str | None = None


def occ_symbol(symbol: str) -> str:
    """The journal's padded OCC symbol as the price source spells it.

    IBKR writes ``TSLA  260904P00270000``, padding the root to six characters;
    the endpoint wants ``TSLA260904P00270000``. Plain underlying tickers have
    no padding and pass through unchanged, so this is safe to apply to both.
    """
    return "".join(symbol.split())


@dataclass(frozen=True)
class OptionParts:
    """What an OCC symbol says of its contract (`option_parts`)."""

    #: The root as the symbol spells it, unpadded: `SPXW` and `SPX` are two roots
    #: on one index, settled at different times, and are kept apart.
    root: str
    #: The expiry as the journal spells a day, ``YYYY-MM-DD``.
    expiry: str
    right: str
    strike: float


#: The tail every OCC symbol ends in: the expiry as YYMMDD, the right, and the
#: strike in thousandths over eight digits.
_OCC_TAIL = 15


def option_parts(symbol: str) -> OptionParts | None:
    """The contract an OCC symbol names, padded as IBKR writes it or not, or None
    for anything that is not one: a stock, an index, a symbol a test made up."""
    text = occ_symbol(symbol)
    root, tail = text[:-_OCC_TAIL], text[-_OCC_TAIL:]
    if (not root or len(tail) != _OCC_TAIL or tail[6] not in "PC"
            or not (tail[:6] + tail[7:]).isdecimal()):
        return None
    try:
        expiry = datetime.strptime(tail[:6], "%y%m%d").date()
    except ValueError:
        return None
    return OptionParts(root=root, expiry=expiry.isoformat(), right=tail[6],
                       strike=int(tail[7:]) / 1000)


def option_symbol(root: str, expiry: str, right: str, strike: float) -> str:
    """The OCC symbol of a contract, padded as IBKR writes one, so a contract the
    journal names itself is spelled like the ones a statement names. `expiry` is
    ``YYYY-MM-DD``."""
    day = datetime.strptime(expiry, "%Y-%m-%d")
    return f"{root:<6}{day:%y%m%d}{right}{round(strike * 1000):08d}"


#: How far from the money a contract may sit and still be read as AT the money,
#: in standard deviations of the underlying's move to its expiry (`money_reach`).
#: A quarter: near enough that the skew has little to add, and far enough that a
#: hold is served by a few strikes rather than by one for each day the money
#: moved. Measured on this journal's SPY January puts on 2026-11-27, vol rose 0.9
#: points for each 1% out of the money; a quarter of a standard deviation was
#: 1.4% there, so a contract at the edge of this reach reads a point and a third
#: off a level of 23, and one nearer reads less.
MONEY_REACH = 0.25


def money_reach(years: float, realised: float | None) -> float | None:
    """How far from the money, as a fraction of spot, a contract with `years` left
    is still read as at the money: `MONEY_REACH` standard deviations of the move
    to its expiry, at the underlying's own `realised` vol (`vol.realised_vol`, a
    percentage).

    The realised vol and not an implied one, because it measures a distance and
    prices nothing: the planner that names a contract by it holds no option model
    (`barplan`), and the reader that picks one draws the same line
    (`replay.MoneyVols`), each through `bars.MoneyReach`. None where the
    underlying's history is too short to have one, and then nothing is known to
    be near the money.
    """
    if realised is None:
        return None
    return MONEY_REACH * realised / 100 * math.sqrt(max(years, 0.0))


#: The strike spacings exchanges list on, coarsest first. A round strike is
#: listed for every expiry, a fine one only near the money on a near expiry, so
#: the coarsest that reaches is the one most surely there to ask for.
_STRIKE_STEPS = (1000.0, 500.0, 250.0, 100.0, 50.0, 25.0, 10.0, 5.0, 2.5, 1.0, 0.5)


def money_strike(spot: float, reach: float) -> float | None:
    """The roundest strike within `reach` of `spot`, as a fraction of it, or None
    where no listed spacing has one that near.

    The journal holds no option chain, so it cannot look a strike up: it names
    one, and the source answers 404 for a contract that was never listed
    (`BarRequest.may_not_exist`). Round strikes are what makes the guess good.
    """
    for step in _STRIKE_STEPS:
        strike = round(spot / step) * step
        if strike > 0 and abs(strike / spot - 1) <= reach:
            return strike
    return None


#: Index roots as IBKR names them, mapped to the price source's spelling of the
#: SAME index. Two vocabularies for one instrument: `SPX` sent verbatim answers
#: 404 for every request, so untranslated, an account holding SPX options would
#: collect no underlying bars at all.
#:
#: EVERY ENTRY WAS PROBED against the live endpoint rather than inferred from the
#: ticker's shape: `^GSPC`, `^VIX`, `^NDX`, `^RUT` and `^XSP` all return daily
#: bars, `SPX` and `SPX.INDX` do not. `^SPX` also resolves and is
#: byte-identical to `^GSPC` over 32 sessions -- open, high, low, close and
#: volume -- so the choice between them is consistency, not correctness, and
#: `^GSPC` is the spelling `CONTEXT_SYMBOLS` already stores.
#:
#: `XSP` is a mapping, not an alias: the mini-SPX is a different instrument at a
#: tenth of the index (measured: 770.60 against 7706.03 the same session), and it
#: gets its own series. `DJX` has no entry for the same reason: it is the Dow at a
#: hundredth, and `^DJI` charted 46,000 beside a 460 strike. `^DJX` exists but
#: held only the day's bar (measured 2026-10-16), and the bare root answers an
#: empty series, which is true.
#:
#: Matched on the WHOLE symbol, so an option on one of these roots is untouched:
#: `SPX   261120C07000000` is not `SPX`. A stock ticker colliding with an index
#: root would be mistranslated here, which is why this is an explicit list rather
#: than a rule about leading carets.
INDEX_SYMBOLS = {
    "SPX": "^GSPC",
    "VIX": "^VIX",
    "NDX": "^NDX",
    "RUT": "^RUT",
    "XSP": "^XSP",
}

#: The S&P 500 and the VIX, as the price source spells them, and so the key each
#: is stored under (`bars.series_key`), whether or not an option on it was traded.
CONTEXT_SYMBOLS = (INDEX_SYMBOLS["SPX"], INDEX_SYMBOLS["VIX"])

#: Calendar days of the two series asked for on every fetch. The ladder reads the
#: last settled S&P close and the newest VIX, and 60 survives a long holiday
#: weekend or a missed fetch with a recent close still in hand. The scoring reads
#: every session stored, so a journal left unopened for longer stores a hole, which
#: `odte.odte_scoring_data` does not score across.
CONTEXT_LOOKBACK_DAYS = 60


def context_requests(now: datetime) -> list[BarRequest]:
    """The two series' daily windows, `CONTEXT_LOOKBACK_DAYS` back to tomorrow.

    What every scheduled run plans, and what the tab fetches when it opens and
    while it stays open, so the reading on screen is the feed's as of now rather
    than as of the last scheduled job. The daily bar of an open session carries
    the current level, so this is also the live VIX.
    """
    start = int((now - timedelta(days=CONTEXT_LOOKBACK_DAYS)).timestamp())
    return [BarRequest(conid=symbol, symbol=symbol, bar_size=BarSize.DAILY, start=start,
                       end=horizon(now), kind="context")
            for symbol in CONTEXT_SYMBOLS]


def source_symbol(symbol: str) -> str:
    """The journal's symbol as the price source spells it, indices included.

    The one translation point between the two vocabularies, applied in `_get_chart`
    so bars and quotes cannot disagree about it -- a watchlist row for an index
    would otherwise 404 in the quote column while its bars worked, or the reverse.
    """
    trimmed = occ_symbol(symbol)
    return INDEX_SYMBOLS.get(trimmed.upper(), trimmed)


def fetch_bars(
    symbol: str,
    *,
    bar_size: BarSize,
    start: int,
    end: int,
) -> list[Bar]:
    """Bars for ``symbol`` over ``[start, end]`` in epoch seconds, oldest first.

    Returns ``[]`` when the source knows the symbol but holds no bars for that
    window and granularity. Raises `net.FetchError` when the request itself
    failed or the response was unreadable.
    """
    query = f"?interval={bar_size}&period1={start}&period2={end}"
    payload = _get_chart(symbol, query, what=bar_size)
    return parse_chart(payload, symbol=symbol, bar_size=bar_size)


def _get_chart(symbol: str, query: str, *, what: str) -> Any:
    """One chart request. Bars and quotes come from the SAME url and differ only
    in the query string; the parsers stay separate because they read different
    parts of the response.
    """
    name = source_symbol(symbol)
    return get_json(_CHART_URL.format(symbol=name) + query, what=f"{name} {what}")


def fetch_quote(symbol: str) -> Quote:
    """The last trade for ``symbol``, from the same endpoint the bars come from.

    `range=1d` is the smallest window that still carries the `meta` block; the
    bars in the reply are discarded. A quote is never written to `price_bars`: a
    live price is not a settled close (`watchlist.quotes`).
    """
    payload = _get_chart(symbol, "?interval=1d&range=1d", what="quote")
    return parse_quote(payload, symbol=symbol)


def fx_quote(currency: str, base: str) -> Quote:
    """The live rate from `currency` into `base`: the source's quote of the pair,
    which it names `USDEUR=X`."""
    return fetch_quote(f"{currency}{base}=X")


def parse_quote(payload: Any, *, symbol: str) -> Quote:
    """Read a chart response's `meta` block into a :class:`Quote`.

    Separate from the fetch for the same reason as `parse_chart`: the suite
    exercises it against replies it builds and never touches the network.

    A PRICE WITHOUT A TIME IS DISCARDED. If `regularMarketTime` is missing, or
    names no instant (`_instant`), the price goes to None as well, because the
    page's whole defence against a stale quote is showing its age -- an undated
    price would render as live and could be Friday's.

    THE NAME PREFERS `longName`, and the fallback order is measured rather than
    stylistic. `shortName` is truncated at 31 characters by the source -- SPY reads
    "State Street SPDR S&P 500 ETF T" there against the full "State Street SPDR
    S&P 500 ETF Trust" in `longName` -- and it disagrees outright on a dual-class
    ticker (BRK-B: "Berkshire Hathaway Inc. New"). It is kept as a fallback because
    a truncated name is still worth more than a bare symbol, and because the two
    were identical on seven of the nine symbols probed, so which one answered would
    not be visible in the output. Unlike the price, the name is
    NOT tied to the timestamp: it does not go stale within a session, so an undated
    quote may still carry it.
    """
    meta = _shaped(_chart_result(payload, what=f"{symbol} quote").get("meta"), dict,
                   what=f"{symbol} quote: 'meta'")

    def text(*names: str) -> str | None:
        """The first of `names` holding a non-empty string.

        A string check rather than a truthiness one, because the source has been
        seen to answer numbers where a name was expected on other keys.
        """
        for name in names:
            value = meta.get(name)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    at = _instant(number(meta.get("regularMarketTime")))
    return Quote(
        # Undated means unusable. See the docstring.
        price=number(meta.get("regularMarketPrice")) if at is not None else None,
        at=at,
        previous_close=number(meta.get("chartPreviousClose")),
        name=text("longName", "shortName"),
    )


def parse_chart(payload: Any, *, symbol: str, bar_size: BarSize) -> list[Bar]:
    """Read a chart response into bars. Separate from the fetch so the suite
    can exercise it against replies it builds and never touch the network.
    """
    what = f"{symbol} {bar_size}"
    result = _chart_result(payload, what=what)
    stamps = _shaped(result.get("timestamp"), list, what=f"{what}: 'timestamp'")
    if not stamps:
        return []

    indicators = _shaped(result.get("indicators"), dict, what=f"{what}: 'indicators'")
    quotes = _shaped(indicators.get("quote"), list, what=f"{what}: 'quote'")
    quote = _shaped(quotes[0] if quotes else None, dict, what=f"{what}: 'quote'[0]")

    def series(name: str) -> list[Any]:
        """One price column, padded to the timestamp count.

        A short column would otherwise raise IndexError on a response that is
        merely incomplete, which is a gap rather than a fault.
        """
        values = list(_shaped(quote.get(name), list, what=f"{what}: {name!r}"))
        if len(values) < len(stamps):
            values += [None] * (len(stamps) - len(values))
        return values

    def at(stamp: Any) -> int:
        if (value := number(stamp)) is None:
            raise Malformed(f"{what}: timestamp {stamp!r} is not a number")
        if (instant := _instant(value)) is None:
            raise Malformed(f"{what}: timestamp {stamp!r} is not an instant")
        return instant

    opens, closes = series("open"), series("close")
    bars = [
        Bar(
            ts=at(stamp),
            open=number(opens[index]),
            close=number(closes[index]),
        )
        for index, stamp in enumerate(stamps)
        if stamp is not None
    ]
    bars.sort(key=lambda bar: bar.ts)
    if bar_size.intraday:
        return _on_grid(bars, bar_size.seconds)
    # Not grid-filtered: a daily bar for a session in progress is legitimately
    # incomplete, the level the 0DTE tab reads as the live VIX. Each is stamped at
    # its session's open, so the newest of a session's bars is its bar.
    return list({bar.ts: bar for bar in (
        replace(bar, ts=session_open(bar.ts)) for bar in bars)}.values())


def _on_grid(bars: list[Bar], seconds: int) -> list[Bar]:
    """Intraday bars aligned to the series' own grid, dropping the live stub.

    The source appends a synthetic bar for the moment you asked, stamped at that
    moment rather than on the grid: a 13:17 request returns 09:00, 10:00, 11:00,
    12:00 and then 12:35. Its timestamp is unique per request, so it would upsert
    over nothing, and each poll would deposit a fresh phantom bar.

    Anchored on the FIRST bar's phase rather than the modal phase or a clock.
    The first bar of a window is always a real session bar, whereas a modal vote
    is ambiguous on a two-bar series and a clock comparison would make the parser
    depend on when it ran -- untestable against a fixture, which is the whole
    reason this function lives beside the reader rather than in the fetch.

    One real bar is dropped by this: the underlying's post-close 16:00 print,
    which is half an hour off a 09:30 grid. That costs nothing, because the
    session's close is what the DAILY series carries -- the hourly series exists
    to show movement WITHIN a session, not to restate its close.
    """
    if not bars:
        return bars
    phase = bars[0].ts % seconds
    return [bar for bar in bars if bar.ts % seconds == phase]


def _chart_result(payload: Any, *, what: str) -> dict[str, Any]:
    """The one result a chart reply carries, for both readers of it: the bars and
    the quote come from the same url. `net.Malformed`, naming `what`, for a reply
    that is not a chart or one the source answered with an error."""
    chart = payload.get("chart") if isinstance(payload, dict) else None
    if not isinstance(chart, dict):
        raise Malformed(f"{what}: response was not a chart payload")
    error = chart.get("error")
    if error:
        code = error.get("code") if isinstance(error, dict) else error
        raise Malformed(f"{what}: source reported {code!r}")
    results = chart.get("result") or []
    if not results:
        raise Malformed(f"{what}: response carried no result")
    if not isinstance(results, list):
        raise Malformed(f"{what}: 'result' was not a list")
    return _shaped(results[0], dict, what=f"{what}: 'result'[0]")


def _instant(value: float | None) -> int | None:
    """`value` as whole epoch seconds, or None where it names no instant the clock
    can place: NaN and the infinities, which Python's `json` reads as numbers, and
    a second outside the calendar. Every reader of a stored stamp places it in its
    ET day (`clock.et_day`), so one it cannot place would stop them all."""
    if value is None:
        return None
    try:
        datetime.fromtimestamp(value, MARKET_TZ)
    except (OverflowError, OSError, ValueError):
        return None
    return int(value)


def _shaped(value: Any, shape: type[list[Any]] | type[dict[str, Any]], *, what: str) -> Any:
    """`value` where it is a `shape`, and an empty one where the reply left it out
    or sent it empty or null: a part of a chart reply the source drops for a
    symbol it has nothing of. `net.Malformed`, naming `what`, for anything else,
    so a reply of another shape fails its symbol alone, as every caller of a
    reader expects."""
    if not value:
        return shape()
    if not isinstance(value, shape):
        raise Malformed(f"{what} was not {'a list' if shape is list else 'an object'}")
    return value


