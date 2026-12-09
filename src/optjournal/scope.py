"""What one request views: the trade type, the period and the Costs selection,
each resolved once from the one spelling the page, the wire and Python share.

A trade type is a category and the episodes of it the type keeps, decided once
per episode (`TradeType.keeps`), so every block a type narrows reads the same
answer: the cards and the open book by episode, the scoreboard by those
episodes' fills. Equities is a category of its own rather than a subset of
options, which is why a type carries its category instead of the page switching
it.

The Costs selection is a different control with a different vocabulary: asset
categories, any set of which reads as their union, and 0DTE, a subset of
options. `FillScope` holds it as storage reads fills (`stored.fills`).
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import NamedTuple, TypedDict

from optjournal import ibkr
from optjournal.history import Episode, HistoryReport
from optjournal.stored import Fill, first_activity

# --- the trade type ------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Scope:
    """The episodes of one category's history a trade type keeps, and their fills.

    Membership is by episode (`keeps`), and the fills are the kept episodes' own
    (`Episode.fill_parts`, read through `read`), so a count of open positions, a
    card and the closes they hold agree by construction. `fill_ids` None is no
    fill-level narrowing; an EMPTY set is a subset that matched nothing, and
    reports zeros rather than widening back to everything.
    """

    keeps: Callable[[Episode], bool] | None = None
    fill_ids: frozenset[str] | None = None
    #: By trade id, the half of a reversal it keeps without the other
    #: (`history._through_zero`): the stored fill holds both halves.
    halves: Mapping[str, Fill] = field(default_factory=dict)

    def has_episode(self, episode: Episode) -> bool:
        return self.keeps is None or self.keeps(episode)

    def read(self, fills: Iterable[Fill]) -> list[Fill]:
        """The fills of `fills` it keeps, each as much of it as it keeps."""
        return [self.halves.get(f.trade_id, f) for f in fills
                if self.fill_ids is None or f.trade_id in self.fill_ids]


EVERYTHING = Scope()


def keeping(report: HistoryReport, keeps: Callable[[Episode], bool] | None) -> Scope:
    """Fills of whole episodes, open ones included: an open 0DTE position is odd but
    reachable (a statement cut on expiry day), and a scope that filters the journal
    should not hide a position Holdings would still show.
    """
    if keeps is None:
        return EVERYTHING
    held = Counter(t for e in report.episodes for t in e.fill_parts)
    kept = [(t, part) for e in report.episodes if keeps(e) for t, part in e.fill_parts.items()]
    taken = Counter(t for t, _ in kept)
    return Scope(keeps, frozenset(taken), {t: part for t, part in kept if taken[t] < held[t]})


def is_odte(episode: Episode) -> bool:
    """Opened on its own expiry day: what makes a round trip 0DTE.

    Not every fill whose trade date equals its expiry, which would also catch the
    expiry-day close of a position held for a month.
    """
    return episode.is_odte


@dataclass(frozen=True, slots=True)
class TradeType:
    """One choice of the Trade Types control. `key` is its spelling on the wire
    and in the page's hash."""

    key: str
    label: str
    category: str
    #: What its button says it selects. `{n}` and `{s}` are the category's fill
    #: count and its plural ending.
    offered: str
    #: What its button says when the journal holds nothing it would select.
    missing: str = ""
    #: Which of the category's episodes it keeps, or None for every one.
    keeps: Callable[[Episode], bool] | None = None
    #: What it keeps, in one line, for a type whose label does not say it.
    definition: str = ""

    def note(self, offerable: bool, fills: int) -> str:
        """What its button says, with what it keeps."""
        said = (self.offered.format(n=fills, s="" if fills == 1 else "s") if offerable
                else self.missing)
        return f"{said} {self.definition}" if self.definition else said


ODTE = TradeType("odte", "0DTE", ibkr.OPT, keeps=is_odte,
                 offered="Restrict this view to 0DTE.",
                 missing="Nothing in the archive is 0DTE.",
                 definition="A round trip is 0DTE when it was opened on its own expiry date.")

#: Every trade type, in the order the control offers them. The first is the
#: default, and what an unknown key falls back to: the key arrives from a query
#: parameter, and an unrecognised one shows the default rather than failing.
TRADE_TYPES: tuple[TradeType, ...] = (
    TradeType("all", "Options", ibkr.OPT, offered=f"Every {ibkr.OPT} trade in the journal."),
    TradeType("equities", "Equities", ibkr.STK,
              offered="Show the {n} stock fill{s} instead of options. Stocks are a different"
                      " asset category, not a subset.",
              missing="No stocks in the journal."),
    ODTE,
)
_BY_KEY = {t.key: t for t in TRADE_TYPES}


def trade_type(key: str | None) -> TradeType:
    return _BY_KEY.get((key or "").lower(), TRADE_TYPES[0])


# --- the period ----------------------------------------------------------------

#: The period's spellings beside a month (`YYYY-MM`): every month at once, and the
#: month today falls in, which only the server can resolve.
ALL_TIME = "all"
CURRENT = "current"


def month_range(conn: sqlite3.Connection, today: date) -> list[str]:
    """Every calendar month from the account's first activity to `today`'s, newest
    first.

    This is the *browsable* range, deliberately wider than `stats.available_months`
    (months with fills in the current scope). The month stepper walks it: a month
    you held positions but did not trade is a real month of the account's life,
    and rendering it as an honest zero beats pretending it does not exist.
    """
    first = (first_activity(conn) or "")[:7]
    if len(first) != 7:
        return []
    y, m = int(first[:4]), int(first[5:7])
    out: list[str] = []
    while (y, m) <= (today.year, today.month):
        out.append(f"{y:04d}-{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    out.reverse()
    return out


def period(month: str, months: list[str]) -> str | None:
    """The month `month` selects among `months` (`month_range`), or None for all time.

    A month outside the account's lifetime heals to all time, so a hand-edited
    `#month=1999-01` cannot render a calendar of nothing.
    """
    if month == CURRENT:
        return months[0] if months else None
    return month if month in months else None


# --- the Costs selection -------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FillScope:
    """A subset of the journal's fills, in the terms storage reads them by
    (`stored.fills`): the Costs tab's selection, and `optjournal friction`'s.

    Two independent narrowings, because the selector offers two different kinds
    of thing and conflating them would misreport one of them:

    * `categories` is a set of asset categories (OPT, STK, CASH). A fill is in
      exactly one, so several read as their union, which is what makes them
      safe to multi-select. Empty is every category, not none.
    * `fill_ids` is an explicit set of fills, which is how 0DTE arrives. 0DTE is
      NOT a category: it is a subset of options, decided per round trip, so it
      cannot be a `WHERE` on a column. Of a reversal it keeps one half of, it
      reads that half (`halves`, as `Scope.halves`).

    Both apply at once, so 0DTE beside Options is the 0DTE options, and the
    surface says which figures a subset selection moved rather than letting the
    total look category-wide.
    """

    categories: frozenset[str] = frozenset()
    #: Fills of the round trips a subset selection resolved to, or None for no
    #: fill-level narrowing. An EMPTY frozenset is a subset that matched nothing.
    fill_ids: frozenset[str] | None = None
    #: Which Costs option the fill-level narrowing is, "" where there is none.
    subset: str = ""
    halves: Mapping[str, Fill] = field(default_factory=dict)

    @classmethod
    def of(cls, categories: Iterable[str] | None = None, *,
           fill_ids: Iterable[str] | None = None, subset: str = "",
           halves: Mapping[str, Fill] | None = None) -> FillScope:
        return cls(categories=frozenset(categories or ()),
                   fill_ids=None if fill_ids is None else frozenset(fill_ids), subset=subset,
                   halves=halves or {})

    @property
    def is_everything(self) -> bool:
        return not self.categories and self.fill_ids is None

    @property
    def is_subset(self) -> bool:
        return self.fill_ids is not None


ODTE_SELECTION = "0DTE"


class CostChoice(NamedTuple):
    """One option of the Costs selector, as the page offers it."""

    #: Its spelling on the wire and in the hash.
    key: str
    label: str
    #: The trade type a subset narrows the categories to, or None for a category
    #: it adds.
    narrows: TradeType | None
    #: What its button says it bills.
    note: str


#: The Costs selector's options, in the order the page offers them.
COST_OPTIONS: tuple[CostChoice, ...] = (
    CostChoice(ibkr.OPT, "Options", None, "Commission and taxes on options, as billed."),
    CostChoice(ibkr.STK, "Stocks", None, "Commission and taxes on stocks, as billed."),
    CostChoice(ibkr.CASH, "FX conversions", None,
               "Currency conversions. Includes the AutoFX rate markup, which IBKR never"
               " itemises -- an estimate, shown as a range."),
    CostChoice(ODTE_SELECTION, "0DTE", ODTE,
               "A subset of options, not a fourth category: narrows whichever categories"
               " are selected to the 0DTE round trips."),
)

#: What the Costs tab selects when the reader has not chosen. The journal's home
#: category, so the tab opens on the category the default trade type and the
#: home tabs (`CONTROLS`) show rather than on an account-wide total. Widening is
#: one click, and the unattributable fees are on screen at every scope, so
#: nothing is hidden by it.
DEFAULT_COSTS: tuple[str, ...] = (ibkr.OPT,)


def costs(selection: Iterable[str] | None,
          report_of: Callable[[str], HistoryReport]) -> FillScope:
    """The Costs tab's scope for one reader selection (`?cost=`, repeated), with
    `report_of`, a category's history.

    A subset (a `COST_OPTIONS` row that narrows) keeps the fills of the trade
    type it narrows to, and selected alone implies that type's category: asking
    for a subset of options is asking about options. A key no option has is read
    as the category it names; the page heals it out of the hash and reads again.
    """
    chosen = {str(c).upper() for c in selection or () if str(c).strip()}
    subsets = {c.key: c.narrows for c in COST_OPTIONS if c.narrows is not None}
    categories = chosen - subsets.keys() if chosen else set(DEFAULT_COSTS)
    for key, narrows in subsets.items():
        if key in chosen:
            kept = keeping(report_of(narrows.category), narrows.keeps)
            return FillScope.of(categories or [narrows.category], subset=key,
                                fill_ids=kept.fill_ids, halves=kept.halves)
    return FillScope.of(categories)


# --- the view ------------------------------------------------------------------

#: Which of the page's tabs each control drives, and (`home`) the tabs whose
#: figures stay on the journal's home category whatever the trade type. The page
#: reads this rather than spelling it.
CONTROLS: dict[str, tuple[str, ...]] = {
    "month": ("dashboard", "calendar"),
    "type": ("dashboard", "calendar", "trades", "review"),
    "home": ("positions", "costs", "annual", "odte"),
}


@dataclass(frozen=True, slots=True)
class View:
    """Everything a request asked to see, resolved once."""

    trade_type: TradeType
    #: What `trade_type` keeps of its category's history.
    scope: Scope
    #: Every browsable month, newest first (`month_range`).
    months: list[str]
    #: The selected month, or None for all time.
    period: str | None
    costs: FillScope


def resolve(conn: sqlite3.Connection, report_of: Callable[[str], HistoryReport], *,
            today: date, month: str, trade_type_key: str | None,
            cost: Iterable[str] | None) -> View:
    """The view one request names, from its three wire values, and `report_of`, a
    category's history."""
    chosen = trade_type(trade_type_key)
    months = month_range(conn, today)
    return View(
        trade_type=chosen,
        scope=keeping(report_of(chosen.category), chosen.keeps),
        months=months,
        period=period(month, months),
        costs=costs(cost, report_of),
    )


def _narrows_to_a_fill(report_of: Callable[[str], HistoryReport],
                       counts: Mapping[str, int], category: str,
                       keeps: Callable[[Episode], bool] | None) -> bool:
    if keeps is None:
        return counts.get(category, 0) > 0
    return bool(keeping(report_of(category), keeps).fill_ids)


class TradeTypeData(TypedDict):
    """One choice of the Trade Types control (`trade_types_data`)."""

    key: str
    label: str
    category: str
    offerable: bool
    #: What its button says (`TradeType.note`).
    note: str


class Controls(TypedDict):
    """Which tabs each control drives (`CONTROLS`)."""

    month: list[str]
    type: list[str]
    home: list[str]


class CostOption(TypedDict):
    """One choice of the Costs control (`cost_options_data`)."""

    key: str
    label: str
    subset: bool
    offerable: bool
    #: What its button says: what it bills, or why it cannot be pressed.
    note: str


class CostOptions(TypedDict):
    options: list[CostOption]


def trade_types_data(report_of: Callable[[str], HistoryReport],
                     counts: Mapping[str, int]) -> list[TradeTypeData]:
    """The Trade Types control's choices. `counts` is the journal's fills per
    category (`stored.category_counts`). A choice is `offerable` when it would
    select at least one fill; the first, the default, always is."""
    out: list[TradeTypeData] = []
    for t in TRADE_TYPES:
        offerable = t is TRADE_TYPES[0] or _narrows_to_a_fill(report_of, counts, t.category,
                                                              t.keeps)
        out.append({"key": t.key, "label": t.label, "category": t.category,
                    "offerable": offerable, "note": t.note(offerable, counts.get(t.category, 0))})
    return out


def controls_data() -> Controls:
    return {"month": list(CONTROLS["month"]), "type": list(CONTROLS["type"]),
            "home": list(CONTROLS["home"])}


def cost_options_data(report_of: Callable[[str], HistoryReport],
                      counts: Mapping[str, int]) -> CostOptions:
    """The Costs control's options. One is `offerable` when it would cover at least
    one fill; the default selection always is."""
    out: list[CostOption] = []
    for o in COST_OPTIONS:
        narrows = o.narrows
        offerable = o.key in DEFAULT_COSTS or _narrows_to_a_fill(
            report_of, counts, narrows.category if narrows else o.key,
            narrows.keeps if narrows else None)
        if narrows is None:
            note = o.note if offerable else f"No {o.label.lower()} in the journal."
        else:
            note = f"{o.note} {narrows.definition}" if offerable else narrows.note(False, 0)
        out.append({"key": o.key, "label": o.label, "subset": narrows is not None,
                    "offerable": offerable, "note": note})
    return {"options": out}
