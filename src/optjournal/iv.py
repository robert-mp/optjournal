"""Where the watchlist cuts an implied-volatility rank.

The rank itself is tastytrade's, read by ``tasty.py``. This module holds the one
thing about it that is the journal's own: the line the reader filters at, and
which side of it a rank falls on. A leaf, so the server and the tests can both
hold it.
"""

from __future__ import annotations

__all__ = [
    "IVR_HIGH",
    "band",
]

#: The cut point the two filter chips are worded around: `IVR > 30` and
#: `IVR <= 30`. THIRTY IS A CHOSEN THRESHOLD, NOT A MEASURED ONE, and it is not
#: tastytrade's: their published guidance leans on 50 for selling premium, calls 80
#: and above extreme and under 20 depressed. 30 is the level this journal's reader
#: asked to filter at, twice, so it is what the chips cut at -- and because it is a
#: preference rather than a finding, the page attributes it as the reader's own
#: line rather than dressing it as anyone's research. The edge belongs to the LOWER
#: chip so the pair partitions the range and a rank landing exactly on 30 is in one
#: of them rather than in neither, which is `vol.rank_band`'s rule for the same
#: reason.
IVR_HIGH = 30.0


def band(value: float | None) -> str | None:
    """Which side of `IVR_HIGH` a rank sits on: "upper", "lower", or None.

    Computed once here rather than at each surface, for `trend.bucket`'s reason:
    the cut point lives beside the constant and the comment that justify it, so a
    chip label, a filter and a column cannot end up disagreeing about where 30 is.

    None in, None out. A symbol with no rank is not on the low side of anything,
    and a filter that quietly banded it would put an unmeasured row inside a set
    the reader believes was measured -- which is the whole failure mode a filter on
    a fetched number has.
    """
    if value is None:
        return None
    return "upper" if value > IVR_HIGH else "lower"
