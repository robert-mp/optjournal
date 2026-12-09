"""Implied volatility rank: a FETCHED implied vol, ranked inside its own year.

A leaf like ``marketdata`` and ``vol``: it knows how to ask CBOE for an implied
volatility and its trailing-year bounds, and how to read the answer. No database,
no journal shapes, no page.

WHY THIS IS NOT A MODELLED NUMBER, and why the watchlist can carry it.
``vol.py`` records the measurement that implied vol is unreachable for a symbol
this journal does not hold: it is solved from an OPTION's own closes, and a watched
name has none. That is still true of any IV this journal would COMPUTE. It is not
true of an IV this journal is TOLD. CBOE publishes ``iv30`` -- a 30-day implied
volatility it computes itself -- and publishes the high and low of its own iv30
over the trailing year. Reading three numbers off an endpoint needs no option
model, no assumed distribution and nothing solved, so ``blackscholes`` stays out of
the watchlist path and only ``replay`` and ``demo`` import it. The quarantine was
never a rule against implied vol; it is
a rule against MODELLING, and this module does none.

What that costs instead is PROVENANCE, and the cost is real. iv30 is CBOE's
computation over CBOE's own series, so every figure here is attributed to CBOE
rather than presented as the journal's. The precedent is ``market_events.impact``,
stored verbatim as "the FEED's judgement, not the journal's" and printed with that
sentence beside it.

THE FORMULA IS TASTYTRADE'S, and it was checked against theirs rather than
assumed. Their published definition is a min-max position of the current IV inside
the previous 52 weeks::

    ivr = (iv30 - iv30_annual_low) / (iv30_annual_high - iv30_annual_low) * 100

Measured against a ten-row screenshot of their platform's numbers: all ten came
within 15 points on a different session, and -- the check that actually
distinguishes a rank from a level -- the INVERSION reproduced. LOW had the
second-lowest absolute iv30 of the ten (33.58%) and the highest rank (78.7), while
COHR had nearly the highest iv30 (80.26%) and one of the lowest ranks (54.3). Only
a rank behaves that way, and their screenshot shows the same inversion.

WHAT THIS IS NOT: tastytrade's own number. Their API returns TWO ranks per symbol
(``tos_implied_volatility_index_rank`` and ``tw_implied_volatility_index_rank``)
plus an ``implied_volatility_index_rank_source`` field naming which one their
platform used. A choice that is not observable cannot be reproduced, and they do
not publish which IV series feeds the rank either. So this is their FORMULA over
CBOE's series, which is a different number by construction, and it says CBOE on
screen. Matching their figure exactly would mean asking their API for it, which
needs an account and OAuth credentials; this module deliberately needs neither.

THE RANK IS CLAMPED, and the clamp is a measurement rather than defensive habit.
CBOE's annual bounds are computed on a slower cadence than its live iv30, so the
live figure can sit OUTSIDE its own published year. Measured on TSLA: iv30 37.12
against an annual low of 37.18, which is a raw rank of -0.2. A rank is defined as
a position between two bounds, so a number outside 0 to 100 is not a rank at all
-- it is the bounds being stale. Clamping states that the
position is at the edge, which is true; publishing -0.2 would state a position
that does not exist.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from optjournal.net import FetchError, Malformed, get_json, number
from optjournal.vol import band_at, min_max_rank

#: The cut point the two filter chips are worded around: above 30 and at or
#: below 30. THIRTY IS A CHOSEN THRESHOLD, NOT A MEASURED ONE, and it is not
#: tastytrade's: their published guidance leans on 50 for selling premium, calls 80
#: and above extreme and under 20 depressed. 30 is the level this journal's reader
#: asked to filter at, so it is what the chips cut at, and because it is a
#: preference rather than a finding, the page attributes it as the reader's own
#: line rather than dressing it as anyone's research. The edge belongs to the LOWER
#: chip (`vol.band_at`).
IVR_HIGH = 30.0

IVR_BANDS_SOURCE = (
    "your own screening line, not tastytrade's: they lean on 50 for selling premium, "
    f"call 80 and above extreme and under 20 depressed. {IVR_HIGH:.0f} is the wider net"
)

IVR_SOURCE = (
    "CBOE's own 30-day implied vol, ranked between the high and low of that same "
    "series over the trailing year. tastytrade's formula, CBOE's numbers, delayed"
)

#: Requests one symbol's rank costs: `fetch_iv_rank` asks CBOE's two paths.
REQUESTS = 2

#: The quote WITHOUT the option chain. `options/{symbol}.json` carries the same
#: fields plus every contract, none of which is read: DELL measured 1.68 MB with
#: 3,796 contracts against 528 bytes here, and iv30 matched on DELL (62.33) and
#: AAPL (26.411) fetched together on 2026-10-16. A symbol CBOE does not carry is
#: a 403 on both.
_QUOTE_URL = "https://cdn.cboe.com/api/global/delayed_quotes/quotes/{symbol}.json"
_HIST_URL = (
    "https://cdn.cboe.com/api/global/delayed_quotes/historical_data/{symbol}.json"
)

#: What CBOE answers for a symbol it does not carry. Measured rather than guessed:
#: both `ZZZDEMO` and `NOTATICKER` came back 403, NOT 404, so "this symbol has no
#: options here" and "the request failed" are distinguishable and the page can say
#: which. A synthetic demo symbol hitting this is the normal case, not an error.
_NOT_CARRIED = 403


@dataclass(frozen=True)
class IvRank:
    """One symbol's implied vol and its position inside its own trailing year.

    Every term of the rank travels WITH the rank, which is the same discipline
    `Quote` applies to a price and its age. A bare 76.7 is unreproducible and
    unfalsifiable: the reader cannot tell whether the year was wide or narrow, and
    a rank inside a two-point range is a different fact from the same rank inside a
    seventy-point one. So `iv30`, `low` and `high` are all here and all rendered.

    `as_of` is CBOE's own timestamp, not the moment of the fetch. Outside market
    hours the endpoint keeps serving the last session's figure, and a rank that old
    presented as current is the defect `Quote.at` exists to prevent -- so the age
    comes from the source and the page states it.
    """

    #: CBOE's 30-day implied volatility, in percent (83.625, not 0.83625).
    iv30: float
    #: The trailing-year low and high of that same series, CBOE's own computation.
    low: float
    high: float
    #: The rank, 0 to 100, clamped.
    rank: float
    #: CBOE's timestamp for the quote, verbatim. A string rather than an epoch
    #: because that is what the endpoint sends and re-formatting it here would put
    #: a second date parser between the source and the reader.
    as_of: str


def rank(iv30: float, low: float, high: float) -> float | None:
    """Where `iv30` sits between `low` and `high`, 0 to 100, clamped.

    tastytrade's published formula. See the module docstring for the check against
    their platform and for why the result is clamped.

    None when the year is DEGENERATE (`high == low`). That is `vol.rank`'s rule
    and it is deliberate: the position would be 0/0, and 50.0 would be the
    arithmetic's worst available lie, rendering mid-gauge inside a range that does
    not exist. A symbol whose implied vol never moved has no answer to give rather
    than a middling one.
    """
    value = min_max_rank(iv30, low, high)
    return None if value is None else max(0.0, min(100.0, value))


def band(value: float | None) -> str | None:
    """Which side of `IVR_HIGH` a rank sits on: "upper", "lower", or None.

    Computed once here rather than at each surface: the cut point lives beside the
    constant and the comment that justify it, so a chip label and a filter cannot
    end up disagreeing about where 30 is.

    None in, None out. A symbol with no rank is not on the low side of anything,
    and a filter that quietly banded it would put an unmeasured row inside a set
    the reader believes was measured -- which is the whole failure mode a filter on
    a fetched number has.
    """
    return band_at(value, IVR_HIGH)


def parse_iv30(payload: Any, *, symbol: str) -> tuple[float | None, str]:
    """Read `iv30` and CBOE's timestamp out of the delayed-quotes reply.

    Separate from the fetch for `parse_chart`'s reason: the suite exercises it
    against a captured fixture and never touches the network.

    A ZERO iv30 IS AN ANSWER THAT THERE IS NONE. Measured in CBOE's option chain:
    224 of DELL's 3138 contracts carry `iv` exactly 0.0, which is the endpoint's
    way of saying it has no volatility for that instrument rather than a claim that
    volatility is nil. The same convention has to hold for the underlying's iv30,
    because a rank computed from a zero would place the symbol at the very bottom
    of its year on the strength of a missing number. A reply with no iv30 or no
    timestamp says nothing, and is `net.Malformed`: an undated reading is unusable
    for the reason an undated price is, as the page's only defence against a
    stale figure is showing its age.
    """
    data = _data(payload, symbol=symbol, what="quote")
    stamp = payload.get("timestamp")
    if not isinstance(stamp, str):
        raise Malformed(f"{symbol} quote: response carried no timestamp")
    return (_term(data, "iv30", symbol, "quote") or None), stamp


def parse_bounds(payload: Any, *, symbol: str) -> tuple[float, float]:
    """Read the trailing-year low and high of iv30 out of the historical reply.

    The endpoint also carries iv60's and iv90's ranges, a 30-day realised-vol
    range and the price's. Only the iv30 pair is read, because the rank has to be
    computed from the SAME series as the current reading beside it -- ranking a
    30-day IV inside a 60-day IV's year would be a well-formed number describing
    nothing.
    """
    data = _data(payload, symbol=symbol, what="history")
    return (_term(data, "iv30_annual_low", symbol, "history"),
            _term(data, "iv30_annual_high", symbol, "history"))


def fetch_iv_rank(symbol: str) -> IvRank | None:
    """One symbol's IV rank, or None when CBOE answers that it has none.

    None when the symbol is not carried (HTTP 403, measured), when CBOE has no
    implied vol for it, and when its year never moved (`rank`'s degenerate case).
    Raises `FetchError` when the request itself failed and `net.Malformed` for a
    reply a rank cannot be read from, so a caller can tell an absent symbol from
    an absent network or a changed reply, and the page can say which.
    """
    quote = _get(_QUOTE_URL, symbol, what="quote")
    if quote is None:
        return None
    iv30, as_of = parse_iv30(quote, symbol=symbol)
    if iv30 is None:
        return None

    history = _get(_HIST_URL, symbol, what="history")
    if history is None:
        return None
    low, high = parse_bounds(history, symbol=symbol)
    value = rank(iv30, low, high)
    if value is None:
        return None
    return IvRank(iv30=iv30, low=low, high=high, rank=value, as_of=as_of)


def _get(template: str, symbol: str, *, what: str) -> Any | None:
    try:
        return get_json(template.format(symbol=symbol.upper()), what=f"{symbol} {what}")
    except FetchError as exc:
        if exc.status == _NOT_CARRIED:
            return None
        raise


def _data(payload: Any, *, symbol: str, what: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise Malformed(f"{symbol} {what}: response was not an object")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise Malformed(f"{symbol} {what}: response carried no data block")
    return data


def _term(data: dict[str, Any], key: str, symbol: str, what: str) -> float:
    value = number(data.get(key))
    if value is None:
        raise Malformed(f"{symbol} {what}: {key} is not a number")
    return value

