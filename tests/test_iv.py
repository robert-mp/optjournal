"""The watchlist's IV rank cut: where 30 is, and which side a rank falls on.

The rank itself is tastytrade's; `test_tasty.py` covers reading it.
"""

from __future__ import annotations

from optjournal.iv import IVR_HIGH, band


def test_the_band_cuts_at_thirty_with_the_edge_on_the_low_side():
    """The chips read `> 30` and `<= 30`, so the pair must partition the range.

    A rank landing exactly on 30 belongs to one of them rather than to neither,
    which is the defect a `>= / <=` pair would ship: 30.0 in both, or in neither,
    depending on which chip was tested first.
    """
    assert band(30.01) == "upper"
    assert band(78.7) == "upper"
    assert band(30.0) == "lower"
    assert band(0.0) == "lower"
    assert band(9.6) == "lower"
    # And the constant is the one the chips are worded from.
    assert IVR_HIGH == 30.0


def test_an_unranked_symbol_is_not_on_the_low_side_of_anything():
    """None in, None out.

    The failure this prevents is specific and silent: a filter that banded an
    unmeasured row as "lower" would exclude it from `> 30` on the strength of a
    number that was never fetched, and the reader would believe the set they are
    looking at was measured.
    """
    assert band(None) is None
