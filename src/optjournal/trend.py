"""B-Xtrender: an RSI of an EMA difference, and the window it needs to mean anything.

A leaf beside `vol.py`: no database, no journal shapes, and nothing internal but
`vol.usable_closes`, the rule both read closes by. It is a separate module from
`vol.py` rather than two more functions in it because `vol.py` is titled for
realised volatility and its whole body is one argument about realised against
implied -- an oscillator in there would make the module name and the docstring a
lie -- and because `MIN_RETURNS = 5` is not this indicator's floor. This one's is
25 by arithmetic and about 120 by honesty, which is the same discipline applied
to a different number.

ATTRIBUTION. The algorithm is Bharat Jhunjhunwala's, published in the IFTA
Journal (2019); the implementation everyone actually reads is QuantTherapy's
TradingView (Pine) port. The arm, both seedings and every default here are that
implementation's, because the whole meaning of the figure is "what the published
indicator says about this symbol":

    short arm   rsi(ema(close, 5) - ema(close, 20), 5) - 50

THE RSI READS THE EMA DIFFERENCE, NOT THE PRICE. That is the one step every wrong
copy drops. A popular Python repository computes `ema(rsi(close, 5) - 50, 3)`
instead: an RSI of price, smoothed, landing in the same [-50, +50] range, signed
plausibly, and a DIFFERENT indicator. It is exactly the defect shape this project
keeps hunting, a well-formed number under a label that does not describe it, so
`tests/test_trend.py` pins a series on which the two disagree in SIGN rather than
merely in magnitude, and a hand-computed vector rather than a shape.

WHY THIS IS NOT A MODELLED NUMBER. Every value here is arithmetic over
broker-stated closes: two exponential means, their difference, and Wilder's
average of up moves against down moves. No option model, no assumed
distribution, nothing solved. So the watchlist stays OUTSIDE the modelled-number
quarantine, and the modules that may import `blackscholes` stay at two -- which is
what `vol.py` names as the expensive kind of small decision to grow.

WHAT THE NUMBER IS NOT A STATEMENT ABOUT. The sign, and the bands below, describe
the SHAPE OF RECENT CLOSES. They say nothing about whether a share is cheaper or
dearer than it should be, which is why `bucket` returns "low", "mid" and "high"
and why the RSI convention's own valuation words survive only inside
`BANDS_SOURCE`, attributed. The precedent is `market_events.impact`: the feed's
judgement, stored verbatim and printed with whose judgement it is beside it.

INPUT ORDER. NEWEST FIRST, the same convention `vol.log_returns` documents,
because `watchlist` hands the same list of closes to both leaves. Two functions
over one list disagreeing about its direction is the trap worth spending a
`reversed()` to avoid: an EMA read backwards is still a well-formed number, still
in range, and carries the wrong sign -- and the sign is this indicator's primary
published state. `test_reading_the_closes_backwards_flips_the_sign` is what would
catch it.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

from optjournal.vol import usable_closes

#: The short arm's three periods: fast EMA, slow EMA, RSI SMOOTHING.
#:
#: L3 IS 5, NOT 15, and the difference is the whole reading. 15 is a length some
#: Pine ports carry, and it is not the setting the published setup names.
#: B-Xtrender at 5/20/5 and at 5/20/15 are different indicators, which is why
#: `PARAMS_CAPTION` prints the periods beside the value: a column headed BXTRENDER
#: showing +22.4 with no periods stated cannot be reproduced by its reader.
#:
#: Measured on the real journal over 520 closes each, the smoothing at 15 against
#: 5: TSLA's short arm reads +19.21 against +29.15, SPY's -7.51 against -22.17,
#: META's +5.32 against +28.46. Several cross a band edge and GOOG's short arm
#: changes sign, so this is not a rounding difference.
SHORT_L1 = 5
SHORT_L2 = 20
SHORT_L3 = 5

#: An RSI runs 0 to 100; the indicator subtracts this so its zero is the RSI's
#: midpoint and the sign carries the state. It also bounds the output to
#: [-50, +50] BY CONSTRUCTION, which is what lets the meter in the panel carry a
#: fixed scale instead of auto-scaling to whatever rows are visible.
CENTRE = 50

#: The gate the functions actually enforce, in the arm's own unit (sessions for a
#: daily series, ISO weeks for a weekly one). Below this they return None.
#:
#: MEASURED at the smoothing of 5 over 520 daily closes each for TSLA, GOOG, PLTR
#: and SPY, as trailing windows against each symbol's own full-series reading:
#:
#: * at 30 closes the short arm is 9.1 to 27.3 points from its settled value
#:   (GOOG 9.12, TSLA 15.71, SPY 18.01, PLTR 27.35), against a range 100 points
#:   wide and cut points at +/-30 (`BX_OVERSOLD`, `BX_OVERBOUGHT`);
#: * the SIGN flips inside the warm-up on every one of the four -- TSLA and GOOG
#:   at 25 to 27 closes, PLTR at 40 to 41, SPY at 25 -- and the sign is this
#:   indicator's primary published state;
#: * by 60 closes the four are within 0.35 points, by 90 within 0.016, and by 120
#:   within 0.0012 -- under the last digit anything prints.
#:
#: This is `vol.MIN_RETURNS`' discipline per indicator: a warm-up value is noise
#: presented as a measurement. 120 is where the warm-up error has fallen into the
#: last decimal (see `ema`'s convergence measurement).
MIN_SETTLED = 120

#: The bucket edges, and the only imported numbers in this module.
#:
#: The published indicator states no oversold or overbought level AT ALL -- no
#: hline, no level input, only the sign crossed with rising-or-falling -- so any
#: band here comes from somewhere else and the somewhere has to be named.
#:
#: +/-30, the reference implementation's own default (where it is a setting
#: adjustable from 1 to 50). Not Wilder's RSI 70/30 re-centred, which gives +/-20:
#: at the published RSI smoothing of 5 that describes no band at all.
#:
#: MEASURED over 731 to 750 daily short-arm values per symbol at L3=5:
#:
#: * +/-20 cuts 27.4% to 31.7% above and 28.5% to 33.4% below -- a "band" holding
#:   three sessions in ten on each side, which names nothing;
#: * +/-30 cuts 16.1% to 21.9% above and 17.2% to 22.2% below, across TSLA, GOOG,
#:   PLTR, SPY, META and NVDA.
#:
#: So the reference's 30 is corroborated here rather than merely copied.
BX_OVERSOLD = -30.0
BX_OVERBOUGHT = 30.0


def band_edges(oversold: float, overbought: float) -> str:
    """The band in the page's signs: one figure while its edges mirror about zero,
    else both. The Watchlist's filter labels the band with it, beside the caption
    that states it (`bands_source`)."""
    if oversold == -overbought:
        return f"±{overbought:.0f}"
    return f"{oversold:+.0f}/{overbought:+.0f}".replace("-", "\N{MINUS SIGN}")


#: Where the band came from and what its words do and do not claim, as one string
#: so the caption on the page and the constants above cannot drift apart.
#:
#: The band is the reference implementation's default, corroborated by the
#: distribution measured above -- two independent reasons, both named, because "a
#: widely used tool defaults to it" and "it cuts a fifth of sessions here" are
#: different kinds of evidence and a reader deserves to know the band rests on
#: both.
#:
#: Both edges are interpolated so a retune cannot leave the screen quoting the old
#: band. The valuation words stay quarantined in this string: they are the RSI
#: convention's vocabulary for above and below a band, and `bucket` deliberately
#: answers "low"/"mid"/"high" instead, because this figure describes the shape of
#: recent closes and says nothing about what a share is worth.
def bands_source(oversold: float, overbought: float) -> str:
    """The band's provenance at the edges `bucket` cuts."""
    edges = band_edges(oversold, overbought)
    return (f"band at {edges}, the reference implementation's default and the outer "
            "fifth of sessions measured here; 'oversold' and 'overbought' are the RSI "
            "convention's words for below and above it, not this journal's view of "
            "what a share is worth")


BANDS_SOURCE = bands_source(BX_OVERSOLD, BX_OVERBOUGHT)

#: The caption a tile prints, generated from the periods above so a retune cannot
#: leave the screen claiming the old ones. Names the author for the same reason
#: `impact_source` names the feed: a reader who cannot reproduce a figure has to
#: be able to look it up.
PARAMS_CAPTION = (
    f"B-Xtrender, short arm {SHORT_L1}/{SHORT_L2}/{SHORT_L3}, "
    f"centred on {CENTRE}; Jhunjhunwala 2019"
)


def ema(values: list[float], length: int) -> list[float]:
    """Exponential moving average, OLDEST FIRST in and out, SMA-seeded.

    `n` values give `n - length + 1` results: the series begins where the seed
    completes, and carries no values before it. Absent rather than back-filled,
    because a smoothed average of fewer bars than its own period is a different
    statistic wearing the same name.

    SEEDING IS NOT TASTE, and this is the decision most re-implementations get
    wrong. TradingView's `ta.ema` starts from an SMA of the first `length` values;
    pandas' `ewm(adjust=False)` starts from the first value alone. Both converge,
    and near the start they disagree by a lot: MEASURED over TSLA's 755 fetched
    daily closes, the short arm over a 44-close window reads **-1.3487** with both
    recursions SMA-seeded against **+9.4472** with both seeded from their first
    observation, a 10.80 point gap that flips the sign inside the mid band; the same
    comparison at 120 closes is 0.0104, at 200 closes 0.0003, and over the whole
    series 0.0000.

    Since the number's whole meaning is "what the published indicator says", the
    published seeding is the correct one and the other is a bug that looks like a
    number. That convergence measurement is also where `MIN_SETTLED` comes from.
    """
    if len(values) < length:
        return []
    alpha = 2.0 / (length + 1)
    current = sum(values[:length]) / length
    out = [current]
    for value in values[length:]:
        current = alpha * value + (1.0 - alpha) * current
        out.append(current)
    return out


def _rsi_of(avg_gain: float, avg_loss: float) -> float:
    """One RSI reading from Wilder's two averages.

    Written as `100 * gain / (gain + loss)` rather than as `100 - 100/(1+rs)` so
    the two one-sided cases need no special case: nothing but down moves gives
    exactly 0, and nothing but up moves exactly 100 where the ratio form would
    divide by a zero average loss. Only a perfectly flat input reaches the branch
    below, and it answers `CENTRE` -- no movement, which is a real measurement and
    distinct from the None that means no history. `vol.py` draws the same line when
    it lets a flat series report a genuine zero vol.
    """
    total = avg_gain + avg_loss
    if total == 0.0:
        return float(CENTRE)
    return 100.0 * avg_gain / total


def rsi(values: list[float], length: int) -> list[float]:
    """Wilder's RSI, OLDEST FIRST in and out, over whatever series is passed.

    `n` values give `n - length` results, because the first result needs `length`
    CHANGES and so `length + 1` values.

    Wilder's smoothing (`ta.rma` in Pine, not `ta.ema`) is a different constant
    from an EMA of the same period: `1/length` against `2/(length+1)`. Using the
    EMA form here would produce a plausible oscillator that is not an RSI, and
    nothing on screen would say which one it was.

    Seeded with an SMA of the first `length` gains and losses, for the reason in
    `ema`: it is what the published implementation does, and near the start of a
    series the choice is worth more than ten points of the output.

    This reads whatever it is given. The short arm gives it an EMA DIFFERENCE,
    not prices, which is the step the wrong copies drop.
    """
    if len(values) < length + 1:
        return []
    changes = [values[i + 1] - values[i] for i in range(len(values) - 1)]
    gains = [c if c > 0.0 else 0.0 for c in changes]
    losses = [-c if c < 0.0 else 0.0 for c in changes]

    avg_gain = sum(gains[:length]) / length
    avg_loss = sum(losses[:length]) / length
    out = [_rsi_of(avg_gain, avg_loss)]
    for i in range(length, len(changes)):
        avg_gain = (avg_gain * (length - 1) + gains[i]) / length
        avg_loss = (avg_loss * (length - 1) + losses[i]) / length
        out.append(_rsi_of(avg_gain, avg_loss))
    return out


def bxtrender_short(closes: Sequence[float | None]) -> float | None:
    """The short arm's newest value, or None below `MIN_SETTLED`.

    `rsi(ema(c, 5) - ema(c, 20), 5) - 50`. The two EMAs are aligned on the SLOW
    one before subtracting: the fast series begins 15 values earlier, and in Pine
    those bars have `na` for the slow leg, so their difference does not exist. The
    alignment is the fiddly part and it is load-bearing -- pairing the two series
    from their own starts instead would subtract sessions that are 15 apart,
    producing a number in the right range for a stock nobody traded.

    None rather than a warm-up value: see `MIN_SETTLED` for what those look like.
    """
    usable = usable_closes(closes)
    if len(usable) < MIN_SETTLED:
        return None
    fast = ema(usable, SHORT_L1)
    slow = ema(usable, SHORT_L2)
    offset = len(fast) - len(slow)
    difference = [f - s for f, s in zip(fast[offset:], slow, strict=True)]
    series = rsi(difference, SHORT_L3)
    return series[-1] - CENTRE if series else None


def bucket(value: float | None) -> str | None:
    """Which band `value` sits in: "low", "mid", "high", or None for no value.

    The keys carry no valuation vocabulary ON PURPOSE. "Oversold" and
    "overbought" are claims that a share is cheaper or dearer than it should be;
    an RSI of an EMA difference re-centred by 50 is a statement about the shape of
    recent closes. Those two words survive in `BANDS_SOURCE`, attributed to the
    convention they belong to, and nowhere else -- the same treatment
    `market_events.impact` gets.

    An edge belongs to the OUTER bucket, so the three buckets partition the whole
    range and no value can fall through: a reading of exactly `BX_OVERSOLD` is
    "low" and exactly `BX_OVERBOUGHT` is "high". With exclusive edges a row landing
    on the band would belong to no bucket and drop out of every filter, which shows
    up as a missing row rather than as an error.

    None in, None out. A symbol with no value is not in the middle band; a filter
    that quietly bucketed it as "mid" would put a row with no measurement inside a
    set the reader believes was measured.
    """
    if value is None or math.isnan(value):
        return None
    if value <= BX_OVERSOLD:
        return "low"
    if value >= BX_OVERBOUGHT:
        return "high"
    return "mid"
