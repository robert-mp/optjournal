"""Realised volatility and the move it implies, from closes alone.

A leaf: no database, no journal shapes, and nothing internal. Deliberately NOT
`blackscholes` -- and that is the point of the module existing.

WHY REALISED AND NOT IMPLIED. Implied vol is what the market CHARGES for what a
stock might do; realised is what the stock DID. An options seller reads them
differently, and the two are not substitutes.

True IV is not reachable for a symbol this journal does not hold. `replay._vol_series`
solves IV from an OPTION's own daily closes, so it exists only for contracts
already traded -- measured on the real journal: 461 bars for the held LEAP, 14-15
for the traded legs, and none at all for a symbol merely watched. Yahoo's option
chain endpoint answers `{"error":{"code":"Unauthorized"}}` and the v6 path is
gone, so there is no keyless chain to solve against either.

What IS computable from stored closes is this. So the watchlist reports realised
vol, named `realised_vol` in the payload rather than `iv`, because a column headed
IV showing realised vol would be this project's recurring defect: a well-formed
number under a label that does not describe it.

WHY THIS IS NOT A MODELLED NUMBER. `stdev(log returns) * sqrt(252)` is arithmetic
over broker-stated prices -- no option model, no assumption about a distribution's
tails, nothing solved. So the watchlist stays OUTSIDE the modelled-number
quarantine, and the modules that import `blackscholes` stay at two, `replay` and
`demo`. Those two ARE the quarantine; growing it for a convenience column would be
the expensive kind of small decision.

The watchlist's expected move follows from the same input and inherits the same
character: one standard deviation of what the stock has ALREADY been doing,
scaled to a horizon. It is not the market's expected move. `expected_move` is
only the arithmetic, so the replay band uses it too, over an implied vol
`replay` solved; what makes a figure modelled is the vol fed in, not the formula.

WHY THE RANK LIVES HERE TOO. `realised_vol_series` and `rank` are realised vol's
own DISTRIBUTION -- the same statistic read 253 times over a trailing year and
then located inside its own range -- so they belong beside the figure they are
made of rather than in `watchlist`, which reads them. They also keep this module
importing nothing internal, which is the reason the watchlist can grow a 0-to-100
gauge without the modelled-number quarantine growing with it.

`rank` is a MIN-MAX rank, not a percentile, and the difference is the whole point
of the word. In options vocabulary, which is the vocabulary a 0-to-100 gauge
borrows, IV *Rank* is `(now - 52w min) / (52w max - 52w min)` while IV
*Percentile* is the share of days below now. They are different numbers, they are
differently distributed, and only the first one can print its own meaning in a
sentence a caption has room for: "21-session realised vol is 70% of the way from
this year's low, 28.6%, to its high, 79.6%, over 253 windows". Both bounds ride on
the wire beside it (`rv_rank_low`, `rv_rank_high`) so an outlier is visible rather
than hidden inside a rate.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

#: Trading days in a year. The convention for annualising a daily vol; 365 would
#: annualise weekends the market was closed for.
TRADING_DAYS = 252

#: The week a change and a move are stated over, in sessions.
WEEK_SESSIONS = 5

#: The realised vol window, in sessions: the watchlist's `realised_vol` column,
#: and each reading `realised_vol_series` ranks, so the reading ranked is the
#: reading on screen rather than a second figure that resembles it.
WINDOW_SESSIONS = 21

#: How many windows `realised_vol_series` reads: a trailing year of them (252
#: sessions plus the one that closes the newest window), which is the span the
#: word "1y" on the gauge claims.
SERIES_WINDOWS = 253

#: Fewest returns worth a standard deviation. Six closes give five returns, and a
#: stdev of fewer than that is noise presented as a measurement -- a watchlist row
#: for a symbol added yesterday should say "not enough history", not "8%".
MIN_RETURNS = 5

#: Fewest windows worth a RANK. Below this, `rank` returns None.
#:
#: The denominator of a min-max rank is a maximum minus a minimum, and each of
#: those is a SINGLE observation -- unlike a mean or a standard deviation, neither
#: gains precision from the other 252 windows. So the whole figure rests on two
#: readings being plausible bounds, and over a handful of windows they are not: the
#: chance that the NEWEST of n exchangeable readings is one of the two extremes is
#: 2/n, so a 10-window series pegs the gauge at 0.0 or 100.0 about one time in five
#: against under 2% at 120. And 2/n is the optimistic bound here, because
#: consecutive windows share 19 of their 20 returns, so a reading near an extreme
#: stays near it for weeks. A pegged extreme reads as the strongest signal on the
#: page, which is exactly the failure `trend.MIN_SETTLED` guards in the oscillator.
#: At 120 windows the newest is an extreme under one time in fifty.
RANK_MIN_WINDOWS = 120

#: The cut point on a 0-to-100 rank: the middle of the symbol's OWN observed
#: range, so it needs no external calibration and no import. Above it means nearer
#: this year's high than its low, which is a statement the arithmetic supports.
#:
#: The IV rank chips' cut (`iv.IVR_HIGH`) is deliberately NOT carried over, and
#: this is not the median either, which is the thing a reader is most likely to
#: assume it is. MEASURED over 253 trailing 21-session windows of real fetched
#: closes, the share of windows sitting above this midpoint is 8.3% (PLTR), 15.4%
#: (TSLA), 20.9% (DELL), 39.1% (SPY), 41.9% (GOOG) and 55.7% (NVDA): realised
#: vol spends most of its time near the quiet end of its own year and spikes, so
#: the midpoint of the RANGE is nowhere near the middle of the population. A
#: percentile would have been ~50% on every one of those six by construction,
#: which is exactly why the two statistics cannot share a threshold, or a name.
RANK_MIDPOINT = 50.0

#: Where the cut point came from and what it does not claim, as one string, which
#: `optjournal watch`'s footer prints after the midpoint. `{ivr_high}` is the IV
#: rank chips' cut, which `watchlist.rules_data` fills in from `iv.IVR_HIGH`: `iv`
#: imports this module.
RANK_BANDS_SOURCE = (
    "the middle of this symbol's own year of realised vol; IV rank's {ivr_high:.0f} is "
    "your own screening line on implied vol, a different measure, and is deliberately "
    "not carried over"
)


def usable_closes(closes: Sequence[float | None]) -> list[float]:
    """Usable closes, OLDEST FIRST, from a newest-first list: the rule
    `log_returns` and `trend` read closes by.

    Non-positive and missing closes are dropped rather than crashing: a bar's
    close is nullable by design (a quiet strike has no print on roughly one
    session in five) and `log(0)` is not a number. Dropping shortens the window
    instead of manufacturing a level, and the shortened window is what each gate
    then counts -- so a symbol whose stored closes are mostly holes reports a dash
    rather than a figure over a punctured series.
    """
    return [c for c in reversed(closes) if c is not None and c > 0]


def log_returns(closes: list[float]) -> list[float]:
    """Log returns from closes, NEWEST FIRST in, oldest-to-newest out.

    Newest first, the order `bars.session_closes` returns and every series
    function in this module takes, so `closes[0]` is the newest close and the
    latest window is `closes[:n]`.

    Log rather than simple returns because they are additive over time and
    symmetric in sign, which is what makes annualising by `sqrt(252)` valid.
    """
    usable = usable_closes(closes)
    return [
        math.log(usable[i + 1] / usable[i])
        for i in range(len(usable) - 1)
    ]


def realised_vol(closes: list[float]) -> float | None:
    """Annualised realised volatility as a PERCENTAGE, or None if too little data.

    None rather than 0.0 for a short series: zero vol is a claim about a stock
    that never moved, and a symbol added yesterday has not made that claim. The
    two must stay distinguishable or the watchlist would report a flat row for a
    new one.

    Sample standard deviation (n-1), which is the right estimator for a sample of
    a longer history -- the population form would understate a 20-day window.
    """
    rets = log_returns(closes)
    if len(rets) < MIN_RETURNS:
        return None
    mean = sum(rets) / len(rets)
    variance = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    daily = math.sqrt(variance)
    return daily * math.sqrt(TRADING_DAYS) * 100


def realised_vol_series(closes: list[float]) -> list[float]:
    """A trailing year of realised vol readings, NEWEST FIRST, from one series.

    Input newest first (the module's convention, see `log_returns`) and output the
    same way, so `series[0]` is today's reading and the caller never has to know
    which end it is holding. Two functions over one list disagreeing about its
    direction is a silent wrong-answer defect, and this one would be invisible: a
    reversed series has the same low and the same high, so only the RANK moves --
    it would report where the year STARTED as where it is now.

    Windows that cannot be measured are DROPPED rather than filled, so the length
    of the result is the honest count of readings and is what the surfaces print to
    explain a dash ("94 of 120 windows"). A window can fail to measure even on a
    long series: `realised_vol` needs `MIN_RETURNS` usable returns, and a bar's
    close is nullable by design, so a stretch of holes shortens the count instead of
    contributing a zero.
    """
    out: list[float] = []
    for offset in range(min(SERIES_WINDOWS, max(0, len(closes) - WINDOW_SESSIONS + 1))):
        value = realised_vol(closes[offset:offset + WINDOW_SESSIONS])
        if value is not None:
            out.append(value)
    return out


@dataclass(frozen=True, slots=True)
class Rank:
    """Today's reading placed in its own year, with the year it was placed in.

    The bounds travel with the rank, as `iv.IvRank`'s do: the same 76.7 inside a
    two-point year is a different fact from one inside a seventy-point one.
    """

    #: 0 to 100, or None for a year whose readings are one number (see `rank`).
    value: float | None
    low: float
    high: float


def rank(series: list[float]) -> Rank | None:
    """Where the newest reading sits between the lowest and the highest, 0 to 100.

    `(now - lo) / (hi - lo) * 100` over `series` NEWEST FIRST, which is what the
    word rank means in the vocabulary this figure borrows. See the module docstring
    for why it is not a percentile.

    None below `RANK_MIN_WINDOWS`, because the denominator is one observation minus
    one observation and a handful of windows cannot make either a plausible bound.

    A DEGENERATE YEAR HAS NO VALUE, NEVER 50.0. If `hi == lo` the position is
    undefined -- 0/0 -- and 50.0 would be the arithmetic's worst possible lie: it
    would render mid-gauge, in the middle of a range that does not exist, on the
    one symbol whose vol genuinely never moved. That is the same line `realised_vol`
    draws between "no data" and "no movement", except here even the flat case has no
    answer to give.
    """
    if len(series) < RANK_MIN_WINDOWS:
        return None
    low, high = min(series), max(series)
    return Rank(min_max_rank(series[0], low, high), low, high)


def min_max_rank(now: float, low: float, high: float) -> float | None:
    """Where `now` sits from `low` (0) to `high` (100); None for a degenerate range.

    The one rank rule, held by `rank` here and by `iv.rank` for CBOE's implied
    vol. A range of nothing (`high == low`) has no position in it: see `rank`.
    """
    if high == low:
        return None
    return (now - low) / (high - low) * 100


def band_at(value: float | None, cut: float) -> str | None:
    """Which side of `cut` a value sits on: "upper", "lower", or None for none.

    The edge belongs to "lower", so the pair partitions the range and a value
    landing on the cut is in one of them rather than in neither. `rank_band` and
    `iv.band` are this at their own cut points.
    """
    if value is None or math.isnan(value):
        return None
    return "upper" if value > cut else "lower"


def rank_band(value: float | None) -> str | None:
    """Which side of `RANK_MIDPOINT` a rank sits on: "upper", "lower", or None.

    There is no third band: a "mid" here would be a range this figure does not
    define, unlike the oscillator's three, whose middle is the whole space between
    two named bounds.

    None in, None out -- a symbol with no rank is not on the low side of anything,
    and a filter that quietly banded it would put an unmeasured row inside a set
    the reader believes was measured.
    """
    return band_at(value, RANK_MIDPOINT)


def change(closes: list[float], sessions: int) -> float | None:
    """The percent change over `sessions`, from closes NEWEST FIRST; None without a
    close that far back, rather than 0.0, for `realised_vol`'s reason."""
    if len(closes) <= sessions:
        return None
    return (closes[0] - closes[sessions]) / closes[sessions] * 100


def session_move(spot: float | None, realised: float | None, sessions: int) -> float | None:
    """`expected_move` over `sessions` of a realised vol in percent: de-annualised
    by the trading-day year `TRADING_DAYS` that annualised it."""
    return None if realised is None else expected_move(spot, realised / 100,
                                                        sessions / TRADING_DAYS)


def expected_move(spot: float | None, sigma: float | None, years: float) -> float | None:
    """One standard deviation of movement over `years`, in price units.

    ``spot * sigma * sqrt(years)``, the formula tastylive states for expected move.
    `sigma` is a fraction (0.40, not 40) and `years` is the horizon in that vol's
    own year: sessions over `TRADING_DAYS` for a realised vol (`session_move`),
    calendar time to expiry for the replay band's implied one.

    None when there is no price, no vol or no horizon -- not zero, which would
    render as "±0.00", a stock the market expects to be motionless. A vol of
    exactly zero is a real measurement and moves nothing.
    """
    if spot is None or sigma is None or spot <= 0 or sigma < 0 or years <= 0:
        return None
    return spot * sigma * math.sqrt(years)
