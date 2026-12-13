"""Realised volatility.

The arithmetic is short enough that "does stdev work" is not worth a test. What
IS worth testing is what the watchlist claims on top of it:

* that too little history reports NOTHING rather than a plausible number;
* that the input order is the one the caller has, newest first, as
  `bars.session_closes` returns it.

Each expected figure is arithmetic the test does itself, never a value read off
a previous run.
"""

from __future__ import annotations

import math

import pytest

from optjournal import vol
from optjournal.vol import (
    MIN_RETURNS,
    RANK_MIDPOINT,
    RANK_MIN_WINDOWS,
    TRADING_DAYS,
    WEEK_SESSIONS,
    Rank,
    change,
    expected_move,
    log_returns,
    rank,
    rank_band,
    realised_vol,
    realised_vol_series,
    session_move,
)


def test_closes_arrive_newest_first_because_that_is_what_sql_gives():
    """`bars.session_closes` returns closes newest first, the recent window on top.

    So the reversal belongs here, once, rather than at every call site. Asserted
    on a rising series: read newest-first and reversed correctly, every return is
    POSITIVE. Read in the wrong order they would all be negative. Stdev is
    sign-blind, so the vol would not show it, while `trend`, which reads closes
    through the same `usable_closes`, would report the opposite sign.
    """
    newest_first = [110.0, 105.0, 100.0]     # rose 100 -> 105 -> 110
    rets = log_returns(newest_first)
    assert len(rets) == 2
    assert all(r > 0 for r in rets), "the series was read backwards"
    assert rets[0] == pytest.approx(math.log(105 / 100))


def test_a_missing_close_is_skipped_not_treated_as_zero():
    """A bar's close is nullable by design, because a quiet strike has no print.

    `log(0)` is not a number this can report, and treating a gap as zero would
    manufacture a -100% return. Skipped, so the series shortens rather than
    acquiring a catastrophe.
    """
    assert log_returns([110.0, None, 100.0]) == pytest.approx(
        [math.log(110 / 100)]
    )
    assert log_returns([110.0, 0.0, 100.0]) == pytest.approx([math.log(110 / 100)])
    assert log_returns([]) == []
    assert log_returns([100.0]) == [], "one close is no return"


def test_too_little_history_reports_none_not_zero():
    """Zero vol is a claim; a symbol added yesterday has not made it.

    The distinction is the whole reason the watchlist can show a dash. A row with
    four closes reads as "not enough data" rather than as a stock that never
    moved.
    """
    rising = [100.0 + n for n in range(MIN_RETURNS)]      # one return short
    assert realised_vol(rising) is None
    assert realised_vol([]) is None
    assert realised_vol([100.0]) is None
    # One more close crosses the threshold and produces a figure.
    assert realised_vol([100.0 + n for n in range(MIN_RETURNS + 1)]) is not None


def test_the_annualisation_is_checkable_by_hand():
    """A known daily deviation must give a known annual figure.

    The expected figure is worked here step by step: the sample stdev of the
    returns, times sqrt(TRADING_DAYS), times 100. So the module annualising by
    anything but `TRADING_DAYS`, or dividing by n instead of n-1, fails.
    """
    # Closes alternating by a fixed log step: returns are +s, -s, +s, -s, ...
    step = 0.01
    closes = []
    price = 100.0
    for i in range(12):
        closes.append(price)
        price *= math.exp(step if i % 2 == 0 else -step)
    got = realised_vol(list(reversed(closes)))    # caller passes newest first

    rets = log_returns(list(reversed(closes)))
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / (len(rets) - 1)
    expected = math.sqrt(var) * math.sqrt(TRADING_DAYS) * 100
    assert got == pytest.approx(expected)


def test_a_flat_series_really_is_zero_vol():
    """A stock that did not move has zero realised vol, which is a real answer.

    Distinct from None: this series HAS enough history and made the claim. If the
    two collapsed, the watchlist could not tell "no data" from "no movement".
    """
    assert realised_vol([100.0] * 10) == pytest.approx(0.0)


def test_expected_move_scales_with_the_square_root_of_time():
    """Four times the horizon is twice the move, which is the whole shape of it.

    Checked as a RATIO rather than against two absolute figures, so the test says
    what the rule is instead of restating the output.
    """
    one = expected_move(100.0, 0.20, (TRADING_DAYS // 4) / TRADING_DAYS)
    four = expected_move(100.0, 0.20, 1.0)
    assert four == pytest.approx(one * 2)
    # A full year at 20% vol is 20 points on a 100 stock, by definition.
    assert four == pytest.approx(20.0)


def test_the_expected_move_narrows_as_expiry_approaches():
    """Why the replay envelope tapers across a held trade, and steps back out
    when a roll pushes expiry further away."""
    moves = [expected_move(100.0, 0.4, years) for years in (0.5, 0.25, 0.1, 0.01)]
    assert moves == sorted(moves, reverse=True)


def test_expected_move_refuses_what_it_cannot_answer():
    """No price or no vol means no move, not zero.

    Zero would render as "±0.00", which reads as a stock the market expects to be
    motionless rather than as a symbol with no bars stored yet.
    """
    assert expected_move(None, 0.20, 0.02) is None
    assert expected_move(100.0, None, 0.02) is None
    assert expected_move(0.0, 0.20, 0.02) is None
    assert expected_move(100.0, 0.20, 0.0) is None
    assert expected_move(100.0, 0.0, 0.02) == 0.0, "a stock that never moved"


# ---------------------------------------------------------------- the rank
#
# Where today's realised vol sits in the symbol's own year. Two of these tests are
# about a rank NOT being produced, which is the balance of risk here: the formula
# is one line and a hand vector settles it, while every way of getting a plausible
# 0-to-100 figure out of too little history looks exactly like a working gauge.


def _series(now: float, low: float, high: float, *, count: int) -> list[float]:
    """A vol series, NEWEST FIRST, whose low, high and newest reading are known.

    Padded with a value strictly inside the range so the bounds stay where the test
    put them however long the series is.
    """
    inside = (low + high) / 2
    body = [low, high] + [inside] * max(0, count - 3)
    return [now, *body]


def _value(series: list[float]) -> float | None:
    ranked = rank(series)
    assert ranked is not None, "past the gate, a series is always placed"
    return ranked.value


def test_the_rank_is_a_min_max_position_in_the_symbols_own_year():
    """`(now - lo) / (hi - lo) * 100`, which is what the word rank means here.

    Hand computed rather than compared against a second implementation: 35 sitting
    between a low of 20 and a high of 60 is 15/40 of the way up, so 37.5. That is
    also the arithmetic a reader can check against the two bounds printed beside the
    gauge, which is the whole reason both bounds are on the wire.

    A percentile over the same series would answer something else entirely (the
    share of readings below 35, which here is dominated by the padding). The two
    are not substitutes, as `vol`'s module docstring explains.
    """
    series = _series(35.0, 20.0, 60.0, count=RANK_MIN_WINDOWS)
    # The bounds come back with the rank, so the figure and the year it was placed
    # in cannot be read off two different computations.
    assert rank(series) == Rank(pytest.approx(37.5), 20.0, 60.0)
    # Today AT the year's low reads 0, and at its high 100.
    assert _value(_series(20.0, 20.0, 60.0, count=RANK_MIN_WINDOWS)) == pytest.approx(0.0)
    assert _value(
        _series(60.0, 20.0, 60.0, count=RANK_MIN_WINDOWS)
    ) == pytest.approx(100.0)


def test_a_flat_year_ranks_nothing_rather_than_fifty():
    """`hi == lo` is 0/0, and 50.0 would be the worst available answer.

    It would render mid-gauge, in the middle of a range that does not exist, on the
    one symbol whose realised vol genuinely never moved, and mid-gauge is a
    perfectly ordinary reading that no reader would question. This is the same line
    `realised_vol` draws between "no data" and "no movement", except that here even
    the flat case has no position to report.
    """
    flat = [22.5] * RANK_MIN_WINDOWS
    # Past the gate, so the year is placed, with no position in it.
    assert rank(flat) == Rank(None, 22.5, 22.5)
    # And the band inherits the refusal rather than inventing a side to be on.
    assert rank_band(_value(flat)) is None


def test_a_quarter_of_a_year_of_windows_ranks_nothing():
    """Below the gate the bounds are not bounds, so there is no position.

    A min-max rank rests on two SINGLE observations, and neither gains precision
    from the windows around it, unlike a mean or a standard deviation. Over a
    handful of windows today's vol often IS the extreme, so the figure prints 0 or
    100 with nothing wrong with the arithmetic. That is `trend.MIN_SETTLED`'s
    failure mode in a different statistic.

    Asserted at the boundary in both directions, because a gate written `>` instead
    of `>=` passes any test that only checks a number far below it.
    """
    quarter = _series(35.0, 20.0, 60.0, count=RANK_MIN_WINDOWS // 4)
    assert len(quarter) == RANK_MIN_WINDOWS // 4
    assert rank(quarter) is None
    exact = _series(35.0, 20.0, 60.0, count=RANK_MIN_WINDOWS)
    assert rank(exact) is not None, (
        "the gate counts windows, and exactly RANK_MIN_WINDOWS of them is enough"
    )
    one_short = _series(35.0, 20.0, 60.0, count=RANK_MIN_WINDOWS - 1)
    assert len(one_short) == RANK_MIN_WINDOWS - 1
    assert rank(one_short) is None, "one window fewer must not answer"


def test_the_rank_bands_cut_at_the_middle_of_the_range_with_the_edge_below():
    """The cut point is the middle of the range and the edge belongs to "lower", so
    the two bands partition the range instead of leaving the midpoint in neither."""
    assert RANK_MIDPOINT == 50.0
    assert rank_band(RANK_MIDPOINT + 0.1) == "upper"
    assert rank_band(RANK_MIDPOINT) == "lower"
    assert rank_band(RANK_MIDPOINT - 0.1) == "lower"


def test_the_vol_series_reads_newest_first_like_everything_else_here(monkeypatch):
    """Newest first, like the rest of `vol`, and a reversal here is invisible.

    A reversed series has the SAME low and the SAME high, so the bounds beside the
    gauge would look right while the rank reported where the year STARTED as where
    it is now. Asserted on a series whose two halves have deliberately different
    volatility, so the newest window and the oldest cannot coincide.

    The window is asserted in the same breath. It is the 21 sessions the
    watchlist's realised-vol column uses, so the reading being ranked is the
    reading on screen rather than a second figure that resembles it.
    """
    quiet = [100.0 * (1.002 if i % 2 else 1.0) for i in range(40)]
    lively = [100.0 * (1.03 if i % 2 else 1.0) for i in range(40)]
    newest_first = list(reversed(quiet + lively))     # the lively half is NEWEST

    series = realised_vol_series(newest_first)
    assert series[0] == pytest.approx(realised_vol(newest_first[:21]))
    assert series[0] > series[-1], "the series was built from the wrong end"
    assert len(series) == len(newest_first) - 20, (
        "one window per session that has 21 closes behind it"
    )
    # The count is capped without moving what the newest window is.
    monkeypatch.setattr(vol, "SERIES_WINDOWS", 10)
    capped = realised_vol_series(newest_first)
    assert len(capped) == 10 and capped[0] == pytest.approx(series[0])


def test_a_change_counts_sessions_back_from_the_newest_close():
    """Newest first, like every reading here, so `closes[n]` is n sessions ago.

    A change with no close that far back is None, not 0.0, because a symbol added
    yesterday has stated no week's move. A flat-looking row beside a real one is
    the defect `realised_vol` refuses for the same reason.
    """
    closes = [110.0, 100.0, 104.0, 102.0, 101.0, 88.0]
    assert change(closes, 1) == pytest.approx(10.0)
    assert change(closes, WEEK_SESSIONS) == pytest.approx(25.0)
    assert change(closes[:WEEK_SESSIONS], WEEK_SESSIONS) is None
    assert change([], 1) is None


def test_a_realised_move_is_de_annualised_by_the_year_that_annualised_it():
    """Sessions over `TRADING_DAYS`, the year `realised_vol` annualised by, not a
    calendar year. 5/365 would shrink the week's move by about a sixth."""
    assert session_move(100.0, 40.0, WEEK_SESSIONS) == pytest.approx(
        100.0 * 0.40 * math.sqrt(WEEK_SESSIONS / TRADING_DAYS))
    assert session_move(100.0, None, WEEK_SESSIONS) is None
