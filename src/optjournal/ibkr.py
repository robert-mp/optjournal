"""IBKR's vocabulary: the values IBKR writes that this journal reads by name.

They are IBKR's facts rather than this journal's, so each is spelled here once,
beside the one rule for reading it, and a reader asks this module instead of
matching IBKR's strings itself.

A leaf: it imports nothing from this package, so every layer can hold it.
"""

from __future__ import annotations

import enum
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

# --- stored code lists -------------------------------------------------------

#: The separator a stored code list is joined with: a fill's note codes are
#: stored as `"AFx;P"`, and its open/close marker as `"C;O"`.
CODE_SEP = ";"


def split_codes(stored: str | None) -> tuple[str, ...]:
    """The codes in a stored list, as exact tokens.

    They must be matched as whole tokens. A substring test finds `"AFx"` in
    `"AFx;P"` by luck and `"A"` -- assignment -- in `"AFx"` by accident, and
    those are different events. Splitting first makes an exact comparison
    possible; substring matching cannot be made correct by being careful.
    """
    if not stored:
        return ()
    return tuple(token for token in (p.strip() for p in stored.split(CODE_SEP)) if token)


def join_codes(codes: Iterable[str]) -> str | None:
    """`codes` as a stored list, or None for none."""
    return CODE_SEP.join(codes) or None


def has_code(notes: str | None, code: str) -> bool:
    """Whether `notes` carries `code`, matched as a whole token."""
    return code in split_codes(notes)


# --- note codes --------------------------------------------------------------

#: Auto-conversion. IBKR prices these as a markup embedded in the exchange rate
#: and reports zero commission on them, which is why the flag is load-bearing:
#: it is the only thing distinguishing a conversion whose cost must be estimated
#: from a manual one that paid a real commission. See `costs.AUTOFX_MARKUP_BPS`.
AUTOFX = "AFx"


#: How a position a note code closes ended.
Disposition = Literal["EXPIRED", "ASSIGNED", "EXERCISED"]


#: The note codes of a fill IBKR generated rather than the trader placing it,
#: stamped with IBKR's own processing time (every expiration at 16:20:00), by
#: IBKR's token, each to how the position the fill closed ended, or None where
#: the code does not say. A code not here (`P` a partial execution, `SL` a tax
#: lot election, `AFx`) says neither.
NOTE_CODES: dict[str, Disposition | None] = {
    "Ep": "EXPIRED",     # resulted from an expired position
    "A": "ASSIGNED",     # assignment
    "Ex": "EXERCISED",   # exercise
    "AEx": "EXERCISED",  # automatic exercise
    "MEx": "EXERCISED",  # manual exercise
    "GEA": "EXERCISED",  # exercise or assignment, offsetting
    "L": None,           # liquidated by IBKR (margin)
    "R": None,           # dividend reinvestment
}

#: Of several dispositions on one close, the more specific outcome wins:
#: assignment and exercise over expiry.
_DISPOSITION_RANK: dict[Disposition, int] = {"ASSIGNED": 3, "EXERCISED": 2, "EXPIRED": 1}


def disposition(codes: Iterable[str]) -> Disposition | None:
    """How a position closed by fills carrying `codes` ended, or None where no
    code says."""
    found = [said for code in codes if (said := NOTE_CODES.get(code)) is not None]
    return max(found, key=_DISPOSITION_RANK.__getitem__, default=None)


def placed_by_broker(notes: str | None) -> bool:
    """Whether a fill's stored note codes say IBKR generated it."""
    return any(code in NOTE_CODES for code in split_codes(notes))


# --- the open/close marker ---------------------------------------------------

#: IBKR's open/close marker on a fill: `O` opened a position, `C` closed one, and
#: `C;O` closed one side and opened the other, a fill through zero. Its realised
#: P&L is all the close's.
OPEN = "O"
CLOSE = "C"


def closes(marker: str | None) -> bool:
    """Whether a fill closed anything: `C`, or `C;O` through zero."""
    return CLOSE in split_codes(marker)


def opens(marker: str | None) -> bool:
    """Whether a fill opened anything: `O`, or `C;O` through zero."""
    return OPEN in split_codes(marker)


def reverses(marker: str | None) -> bool:
    """Whether a fill closed one side and opened the other: `C;O`.

    A bare `C` closes only, so a quantity past flat in one was held before the
    archive began rather than opened.
    """
    return closes(marker) and opens(marker)


#: What a fill did to its position, as a leg ships it (`action`).
Action = Literal["open", "close"]


def action(marker: str | None) -> Action | None:
    """What a fill did, by its marker: `close` when it closed anything, so a `C;O`
    through zero is its close, whose P&L it books; else `open`; else None."""
    return "close" if closes(marker) else "open" if opens(marker) else None


def closes_sql(column: str) -> str:
    """`closes` as an SQL condition over a stored marker `column`, which the reader
    stores as whole upper-case tokens."""
    return f"'{CODE_SEP}' || {column} || '{CODE_SEP}' LIKE '%{CODE_SEP}{CLOSE}{CODE_SEP}%'"


# --- asset categories --------------------------------------------------------

#: The asset categories read by name, as IBKR's `assetCategory` writes them and
#: every table stores them.
OPT = "OPT"    # options
STK = "STK"    # stocks
CASH = "CASH"  # currency conversions

#: The categories whose fills form the positions this journal reports: a history
#: is one of theirs or all of them, and the journal's cards are theirs. Not a
#: currency conversion, which IBKR marks neither open nor close (126 of 126
#: blank), so every one would read as an opening fill and a year of EUR.USD fuse
#: into one endless episode. Not a future, a future's option or a bond either:
#: no tab draws one, and no NAV figure can say its book went flat.
POSITION_CATEGORIES = (OPT, STK)


# --- cash transaction types --------------------------------------------------

#: IBKR's `Deposits/Withdrawals`, stored as `Deposits & Withdrawals`, the spelling
#: the rows already stored hold, so the column holds one spelling.
CASH_TYPE_SPELLINGS = {"Deposits/Withdrawals": "Deposits & Withdrawals"}


class CashKind(enum.Enum):
    """What a cash transaction is, by a word its stored type holds: IBKR's types
    read "Other Fees", "Withholding Tax", "Payment In Lieu Of Dividends" and
    "Deposits & Withdrawals". By word rather than by the whole type, because IBKR
    qualifies them; a type is the first kind here whose word it holds."""

    FEE = ("FEES",)
    WITHHOLDING = ("WITHHOLDING", "WHTAX")
    DIVIDEND = ("DIVIDEND",)
    DEPOSIT = ("DEPOSIT",)


def cash_kind(cash_type: str | None) -> CashKind | None:
    """The kind of a stored cash type, or None for one no reader counts (interest,
    an adjustment)."""
    text = (cash_type or "").upper()
    return next((kind for kind in CashKind if any(word in text for word in kind.value)),
                None)


# --- the two Flex replies ----------------------------------------------------

@dataclass(frozen=True, slots=True)
class ReplyKind:
    """One of the two Flex queries this journal asks: how IBKR types its reply,
    what the archive files it under, how a trade row records it, which wins a
    fill both describe, and how soon it may be asked again."""

    #: The `type` on the reply's root element.
    query_type: str
    #: What the archive names its files with. A confirm must never land under the
    #: statement's: every archive walker globs `activity-*.xml`, and a confirm is a
    #: different schema, not a smaller statement.
    prefix: str
    #: `trades.source_kind` on the fills it brought.
    source_kind: str
    #: Of two kinds' rows for one fill, the higher's stands.
    rank: int
    #: The least time between two fetches of one query id: a local guard on IBKR's
    #: request budget, not an IBKR rule, and `force` skips it. Keyed by query id,
    #: so the two kinds' budgets are apart and neither loosens the other's.
    cooldown_s: int


#: The Activity Statement: T+1 and the settled record, carrying the realised P&L,
#: the FIFO match and the final commission a same-session confirm cannot know.
#: IBKR regenerates it once a day, so a second fetch inside the cooldown cannot
#: return new information, only spend a request against IBKR's lockout allowance.
#: Fifteen minutes never obstructs a daily sync or a deliberate manual one, and
#: absorbs a retry loop, a duplicate trigger or a second process on one journal.
ACTIVITY = ReplyKind(query_type="AF", prefix="activity-", source_kind="activity", rank=2,
                     cooldown_s=15 * 60)

@dataclass(frozen=True, slots=True)
class PolledKind(ReplyKind):
    """A reply the scheduler polls in session rather than asks on a schedule of
    its own job's."""

    #: How often it is polled. Over its cooldown, or every scheduled poll would be
    #: refused before it asked.
    cadence_s: int

    def __post_init__(self) -> None:
        if self.cadence_s <= self.cooldown_s:
            raise ValueError(f"a {self.query_type} poll every {self.cadence_s}s is inside its "
                             f"{self.cooldown_s}s cooldown: raise the cadence over it")


#: A Trade Confirmation: same-session and provisional, so the next statement's
#: row for a fill replaces its own and never the reverse. Its payload grows with
#: every fill, so its cooldown is far below the statement's: ten minutes is far
#: inside IBKR's published pacing of 10 requests a minute per token, so how often
#: it is asked is bounded by use rather than by budget.
CONFIRM = PolledKind(query_type="TCF", prefix="confirm-", source_kind="confirm", rank=1,
                     cooldown_s=10 * 60, cadence_s=25 * 60)


# --- Client Portal -----------------------------------------------------------

#: Where in Client Portal a reader gets a Flex token and finds the Flex queries,
#: by IBKR's names for its menus. IBKR can rename a menu, so every message
#: sending a reader there prints these.
TOKEN_PAGE = "Client Portal → Settings → Flex Web Service"
QUERY_PAGE = "Client Portal → Performance & Reports → Flex Queries"
