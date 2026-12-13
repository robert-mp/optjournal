"""B-Xtrender, pinned to arithmetic rather than to a previous run.

The risk this file exists for is not that the code crashes. It is that it returns
a well-formed number in the right range which is a DIFFERENT indicator from the
one the column will be headed with, the defect shape this project keeps hunting.
There are three separate ways to arrive there, and each has a test:

* compose the pieces in the wrong order (`ema(rsi(close, 5) - 50, 3)`, which a
  popular repository really does publish under this name);
* smooth the RSI with an EMA rather than with Wilder's average, which is a
  one-character difference in the constant and a visible difference in the value;
* seed either recursion with the first value rather than with an SMA, which is
  what pandas does by default and is worth more than ten points near the start of
  a series.

None of the three produces a number a reader could tell was wrong, so each is
pinned against arithmetic that can be done on paper. The vectors are built so the
answer has a CLOSED FORM: a ramp plus a period-two wobble drives the smoothed
averages of an RSI of length L into a two-cycle whose ratio is exactly L:(L-1), so
the expected value is `100 * L/(2L-1) - 50` and depends on neither the slope nor
the wobble's size. Pinning against the module's own output would assert that
today equals today.

The fourth way to be wrong is to answer at all when the window is too short, which
is `MIN_SETTLED`'s job and its own test.
"""

from __future__ import annotations

import math

import pytest

from optjournal.trend import (
    BANDS_SOURCE,
    BX_OVERBOUGHT,
    BX_OVERSOLD,
    CENTRE,
    MIN_SETTLED,
    SHORT_L1,
    SHORT_L2,
    SHORT_L3,
    bands_source,
    bucket,
    bxtrender_short,
    ema,
    rsi,
)

# --- the vectors --------------------------------------------------------------

#: A ramp of +1.00 a session with a +2.00 wobble on alternate sessions, 400 long.
#: Two properties make it hand-computable; see the vector test for the derivation.
ALTERNATING = [100.0 + t + 2.0 * (t % 2) for t in range(400)]

#: A 38-session sine, 300 long. Chosen by search as a case where the published
#: formula and the popular wrong one disagree in SIGN while neither is pegged at
#: an extreme, so the disagreement cannot be dismissed as a boundary artefact.
#:
#: Which period separates the two depends on the smoothing, so a retune of
#: `SHORT_L3` needs a new search rather than a relaxed assertion. A discriminating
#: vector that no longer discriminates is the silent no-op this whole module hunts.
SINE_DISCRIMINATING = [
    100.0 + 10.0 * math.sin(2 * math.pi * t / 38.0) for t in range(300)
]

#: A falling 24-session sine, 400 long, whose first 35 values are the warm-up zone
#: the seeding test reads. Falling because the two seedings then disagree in sign
#: as well as in magnitude.
WARM_UP = [
    100.0 - 0.5 * t + 3.0 * math.sin(2 * math.pi * t / 24.0) for t in range(400)
]

#: Strictly falling, 40 sessions: past the arithmetic floor and short of the gate.
FALLING = [200.0 - t for t in range(40)]


def newest_first(oldest_first: list[float]) -> list[float]:
    """These functions take closes newest first, as `bars.session_closes` gives them.

    The vectors above are written chronologically because that is how a series is
    read on paper, so every call reverses. Spelled as a named helper rather than
    inline so no test can accidentally be the one that forgot.
    """
    return list(reversed(oldest_first))


def raw_short(oldest_first: list[float]) -> float | None:
    """The short arm with NO settled-window gate, straight from the primitives.

    Needed because the gate is the thing under test in one place: to show what
    `MIN_SETTLED` is standing in front of, something has to be able to look past
    it. Deliberately spelled out here rather than exposed from the module, so the
    ungated value has no import path a serializer could reach for.
    """
    fast, slow = ema(oldest_first, SHORT_L1), ema(oldest_first, SHORT_L2)
    offset = len(fast) - len(slow)
    difference = [f - s for f, s in zip(fast[offset:], slow, strict=True)]
    series = rsi(difference, SHORT_L3)
    return series[-1] - CENTRE if series else None


# --- the arithmetic -----------------------------------------------------------


def test_the_short_arm_matches_a_hand_computed_vector():
    """+5.5556 on `ALTERNATING`, derived on paper and not read off a run.

    The derivation, which is why this series and not a random walk:

    1. `ALTERNATING` is a ramp of slope 1 plus a period-two wobble. An EMA is a
       linear filter, so each output is the ramp lagged plus a period-two
       response. An SMA-seeded EMA's lag on a ramp is EXACT rather than
       asymptotic: the mean of the first `L` values is the ramp's value at that
       window's centre, which is `b*(L-1)/2` behind its last value, and
       `b*(1-alpha)/alpha` with `alpha = 2/(L+1)` is the same distance. So the
       ramp contributes a CONSTANT to `ema(c,5) - ema(c,20)`: `1 * (19-4)/2 =
       7.5`. Measured on the difference series' tail: it alternates 7.35, 7.65,
       7.35, 7.65, a constant 7.5 plus a wobble of +/-0.15.
    2. A constant contributes nothing to the CHANGES the RSI reads, so the RSI
       sees a strictly alternating +0.30, -0.30, +0.30 ... series.
    3. Wilder's average of a one-on-one-off sequence settles into a two-cycle.
       With `r = (L-1)/L`, the peak solves `g = m/L + r^2 * g`, giving
       `g = mL/(2L-1)`; on that same step the average of the down moves is `r`
       times its own peak, `m(L-1)/(2L-1)`. They sum to exactly `m`, so the wobble
       size cancels in the ratio.
    4. `rsi = 100 * gain / (gain + loss) = 100 * L/(2L-1)`, so the arm reads
       `100*L/(2L-1) - 50`, independent of the slope AND of the wobble.

    Written against `SHORT_L3` rather than a literal, because the closed form is
    what makes this test worth having: it holds at ANY smoothing, so a retune
    keeps a real check instead of needing a fresh number pasted in from a run.
    At L=5 it is +5.5555555556.

    This vector also separates Wilder's smoothing from an EMA of the same period,
    which is the difference between `ta.rma` and `ta.ema` and a one-character
    difference in a constant. Smoothing with `2/(L+1)` instead solves
    `g = alpha*m + (1-alpha)^2 * g`, which at L=5 gives `3m/5` against `2m/5` and
    so `100 * 3/5 - 50 = +10.0` against the module's +5.5556, so the two
    conventions stay far apart at this length too.
    """
    closed_form = 100.0 * SHORT_L3 / (2 * SHORT_L3 - 1) - CENTRE
    got = bxtrender_short(newest_first(ALTERNATING))
    assert got == pytest.approx(closed_form, abs=1e-9)


def test_the_rsi_reads_the_ema_difference_not_the_price():
    """The published formula and the popular wrong one disagree in SIGN here.

    A widely-copied Python implementation computes `ema(rsi(close, 5) - 50, 3)`:
    an RSI of PRICE, smoothed, landing in the same [-50, +50] range with a
    plausible sign. Nothing about the output says which one produced it, so the
    only way to hold the composition is to run both on a series where they
    disagree about the answer to the question the column asks: is this symbol
    positive or negative.

    `SINE_DISCRIMINATING` meets exactly that condition, with the extra
    requirement that NEITHER reading is pegged at +/-50. A disagreement
    between two saturated values proves nothing, since almost any formula
    saturates on a contrived series. At L3=5 the published formula reads +25.2040
    and the wrong one -5.4298 on the same 300 closes.
    """
    correct = bxtrender_short(newest_first(SINE_DISCRIMINATING))

    # The wrong composition, written out so the difference is visible: the same
    # primitives, with the RSI applied to the PRICES.
    smoothed = ema([v - CENTRE for v in rsi(SINE_DISCRIMINATING, SHORT_L1)], 3)
    wrong = smoothed[-1]

    assert correct == pytest.approx(25.2039923, abs=1e-6)
    assert wrong == pytest.approx(-5.4297571, abs=1e-6)
    assert correct > 0 > wrong, (
        "the two compositions must disagree in sign on this vector, or the test "
        "has stopped distinguishing them"
    )
    # And neither is pegged, so the disagreement is about the indicator rather
    # than about a boundary.
    assert abs(correct) < 45.0 and abs(wrong) < 45.0


def test_the_ema_is_seeded_with_an_sma_not_the_first_value():
    """TradingView seeds with an SMA; pandas seeds with the first value.

    Both converge, and inside the warm-up the choice still decides the SIGN. On
    `WARM_UP`'s first 35 closes the published seeding reads **+5.7523** and the
    recursive one **-10.1443**, opposite states of the indicator's primary
    published signal, from one line of seeding.

    The window is short because a Wilder smoothing of 5 leaves its seed behind
    fast, so the zone where seeding changes the answer is narrow. The published
    seeding is kept because the figure's whole meaning is "what the published
    indicator says about this symbol", not because the alternative is dramatic,
    and the other seeding is a bug that looks like a number.

    Asserted here twice: directly, that the first EMA value IS the SMA of the
    first `length` closes, and end to end, that the two seedings disagree
    materially in the warm-up zone and agree once settled. That is the same
    convergence `MIN_SETTLED` is sized by, on a hermetic series so the assertion
    needs no network.
    """
    # Directly: 2, 4, 9 seeds at their mean, 5.0, not at 2.0. Then one step of
    # alpha = 2/(3+1) = 0.5 on the next value: 0.5*10 + 0.5*5 = 7.5.
    assert ema([2.0, 4.0, 9.0, 10.0], 3) == pytest.approx([5.0, 7.5])
    # The series begins where the seed completes: n - length + 1 values, and
    # nothing before it, because a smoothed mean of fewer bars than its own period
    # is a different statistic under the same name.
    assert ema([1.0, 2.0], 3) == []

    published = raw_short(WARM_UP[:35])
    recursive = _recursively_seeded_short(WARM_UP[:35])
    assert published == pytest.approx(5.7523152, abs=1e-6)
    assert recursive == pytest.approx(-10.1442692, abs=1e-6)
    assert abs(published - recursive) > 4.0, (
        "the two seedings must still disagree in the warm-up zone, or this test "
        "has stopped measuring the choice"
    )
    assert published > 0 > recursive, "and the disagreement reaches the sign"

    # Settled, the choice stops mattering, which is why the answer is a window gate
    # rather than a warning: the two agree at 400 closes.
    assert raw_short(WARM_UP) == pytest.approx(
        _recursively_seeded_short(WARM_UP), abs=1e-6
    )


def _recursively_seeded_short(oldest_first: list[float]) -> float:
    """The short arm as pandas' `ewm(adjust=False)` would compute it.

    Exists only for the comparison above: every recursion starts from its first
    observation instead of from an SMA. Written out rather than imported because
    pandas is not a dependency of this project and the point is the seeding, not
    the library.
    """

    def ema_recursive(values: list[float], length: int) -> list[float]:
        alpha = 2.0 / (length + 1)
        current = values[0]
        out = [current]
        for value in values[1:]:
            current = alpha * value + (1.0 - alpha) * current
            out.append(current)
        return out

    def rsi_recursive(values: list[float], length: int) -> list[float]:
        changes = [values[i + 1] - values[i] for i in range(len(values) - 1)]
        gains = [c if c > 0.0 else 0.0 for c in changes]
        losses = [-c if c < 0.0 else 0.0 for c in changes]
        gain, loss = gains[0], losses[0]
        out = [100.0 * gain / (gain + loss) if gain + loss else float(CENTRE)]
        for i in range(1, len(changes)):
            gain = (gain * (length - 1) + gains[i]) / length
            loss = (loss * (length - 1) + losses[i]) / length
            out.append(100.0 * gain / (gain + loss) if gain + loss else float(CENTRE))
        return out

    fast = ema_recursive(oldest_first, SHORT_L1)
    slow = ema_recursive(oldest_first, SHORT_L2)
    difference = [f - s for f, s in zip(fast, slow, strict=True)]
    return rsi_recursive(difference, SHORT_L3)[-1] - CENTRE


def test_reading_the_closes_backwards_flips_the_sign():
    """The input order is a convention, and getting it wrong is silent.

    `vol.log_returns` documents newest-first because that is what
    `bars.session_closes` gives, and this module follows it so the watchlist panel
    hands one list of closes to both leaves. A reversed read costs nothing
    visible: the value stays inside [-50, +50] and stays plausible, and only the
    SIGN is wrong. The sign is the indicator's primary published state and the
    thing the column's colour is driven by.

    `ALTERNATING` makes the failure exact rather than approximate: read the wrong
    way round it is the same magnitude with the opposite sign, because the
    two-cycle is symmetric.
    """
    forwards = bxtrender_short(newest_first(ALTERNATING))
    backwards = bxtrender_short(ALTERNATING)          # deliberately wrong order
    assert forwards == pytest.approx(-backwards, abs=1e-9)
    assert forwards > 0 > backwards


# --- the gate -----------------------------------------------------------------

#: Where the arithmetic first produces a value, the floor below the gate (see the
#: test below).
MIN_CLOSES = SHORT_L2 + SHORT_L3


def test_fewer_than_the_gate_returns_none_rather_than_a_warm_up_reading():
    """Below the settled window the answer is None, never a warm-up figure.

    Two constants, two jobs. `MIN_CLOSES` is where the arithmetic first produces
    anything (an SMA-seeded EMA(20) over n closes yields n-19 values, and Wilder's
    RSI(5) needs 6 of them, so 25), and `MIN_SETTLED` is where the answer is worth
    showing: inside the warm-up the SIGN flips on every symbol measured (see
    `MIN_SETTLED`), and the sign is the indicator's primary published state. So
    the gated function must answer None one past the floor, not a value and not
    0.0, which would be a claim that the indicator is neutral.

    The behavioural assertions come FIRST and the relationship between the two
    constants comes last, deliberately: a defect collapsing the gate onto the floor
    is then reported as what a reader would see, not as "25 is not less than 25".
    """
    assert bxtrender_short(newest_first(FALLING[: MIN_CLOSES + 1])) is None

    # Well past the arithmetic floor and still short of the gate.
    ramp = newest_first(ALTERNATING)
    assert bxtrender_short(ramp[:45]) is None
    # One close short of the gate is refused; the gate itself answers.
    assert bxtrender_short(ramp[: MIN_SETTLED - 1]) is None
    assert bxtrender_short(ramp[:MIN_SETTLED]) is not None

    # The gate is a count of USABLE closes, so a series of the right length made
    # of holes is refused too. A null close is dropped rather than crashing the
    # recursion, by `vol.usable_closes`.
    punctured = [None if i % 2 else 100.0 + i for i in range(MIN_SETTLED)]
    assert bxtrender_short(newest_first(punctured)) is None

    # The arithmetic floor is where it says it is: one value at MIN_CLOSES, none
    # below it. This is what makes MIN_CLOSES a measurement rather than a comment.
    assert raw_short(FALLING[:MIN_CLOSES]) is not None
    assert raw_short(FALLING[: MIN_CLOSES - 1]) is None
    assert MIN_CLOSES < MIN_SETTLED, "the floor cannot be the gate"


# --- the bands, and what they may be called -----------------------------------


def test_the_bucket_boundaries_are_inclusive_and_the_bands_are_named(monkeypatch):
    """Three buckets that partition the range, cut at the named constants.

    Inclusive edges because the three buckets have to cover everything: with
    exclusive ones, exactly `BX_OVERSOLD` belongs to no bucket and the row falls
    out of every filter, which is the sort of hole that shows up as a missing row
    rather than as an error.

    Read from the constants rather than from literals. The failure this prevents
    is a cut point inlined at a second site (a filter chip, a server-side bucket)
    drifting from the constant the caption prints.

    None in, None out. A symbol with no reading is NOT in the middle band: a
    filter that bucketed it as "mid" would put an unmeasured row inside a set the
    reader believes was measured, which is this project's defect shape wearing a
    filter's clothes.
    """
    assert bucket(BX_OVERSOLD) == "low"
    assert bucket(BX_OVERSOLD - 0.01) == "low"
    assert bucket(BX_OVERSOLD + 0.01) == "mid"
    assert bucket(0.0) == "mid"
    assert bucket(BX_OVERBOUGHT - 0.01) == "mid"
    assert bucket(BX_OVERBOUGHT) == "high"
    assert bucket(BX_OVERBOUGHT + 0.01) == "high"
    assert bucket(None) is None
    assert bucket(float("nan")) is None
    # The whole range is covered, both saturation points included.
    assert {bucket(v) for v in (-50.0, -20.0, 0.0, 20.0, 50.0)} == {
        "low", "mid", "high"
    }

    monkeypatch.setattr("optjournal.trend.BX_OVERSOLD", -20.0)
    assert bucket(-25.0) == "low", "the cut point is inlined, not read"


def test_the_band_caption_names_each_edge_bucket_cuts():
    """A retune of one edge alone reaches the caption: a band symmetric about zero
    is stated as one number, and any other as both edges, so the sentence never
    describes a band `bucket` no longer cuts."""
    assert bands_source(BX_OVERSOLD, BX_OVERBOUGHT) == BANDS_SOURCE
    assert bands_source(-30.0, 30.0).startswith("band at ±30, ")
    assert bands_source(-25.0, 30.0).startswith("band at \N{MINUS SIGN}25/+30, ")
