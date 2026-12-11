"""The watchlist's implied-volatility rank: whose it is, and where it is cut.

The rank itself is tastytrade's, read by ``tasty.py`` and passed on as sent. This
module holds what the journal says about it: the line the reader filters at,
which side of it a rank falls on, and the sentences that attribute the figure and
its cost on every surface that shows it. A leaf over `vol`.
"""

from __future__ import annotations

from optjournal.vol import band_at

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
    "tastytrade's own IV rank, the figure their platform shows: where implied vol "
    "sits between its low and high of the past 52 weeks. Read from your tastytrade "
    "account"
)

#: What asking for the ranks costs, as the tab says it where one is absent
#: (`tasty.fetch_ranks`).
IVR_COST = "a request to tastytrade"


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
