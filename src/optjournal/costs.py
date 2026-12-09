"""What the broker cost, over the journal's whole life, scoped by the reader.

Read from SQLite rather than from one raw statement, which buys the three
things a statement cannot give:

* **The account's whole history.** A statement covers one window (the daily
  one, 30 days), so a cost tab backed by it would narrow to that window. The
  database holds every ingested fill.
* **A scope the reader chooses.** Costs can be narrowed to any set of asset
  categories, so "options only" and "options plus the stock I hedge with" are
  both answerable. A statement is a fixed slice of one account.

  0DTE is offered in the same selector but is not a category -- it is a subset of
  options, classified per round trip -- so it arrives as an explicit set of
  fills. This module takes that set and does not compute it: deciding what counts
  as 0DTE needs episodes, `scope.is_odte` already answers it, and duplicating
  the rule here is how two surfaces come to disagree about which trades are which.
  See `scope.FillScope`.
* **A cost that stays as-charged when the scope widens.** Figures are `Charge`,
  not `Money`: the per-currency ledger survives a mixed scope instead of
  collapsing to a restatement. See `money.Charge`.

**Attribution is the whole design.** Three kinds of cost, and they differ in what
they can honestly be pinned to:

1. *Execution commission and taxes* carry an asset category, so they narrow
   exactly with the scope.
2. *Fees and withholding* carry none. Market-data subscriptions and custody
   charges are levied on the account, and no fee row in this archive carries a
   contract id or trade id -- so they are reported whole, always, and labelled
   unattributable. Pro-rating them into a fill subset would be inventing a
   split, and hiding them under a narrow scope would make the tab claim a total
   it is not measuring.
3. *The AutoFX rate markup* is estimated, never billed. It is the only figure
   here with no billing currency at all, and it is kept structurally apart from
   everything stated -- see `Friction`.

Costs are presented POSITIVE. IBKR stores charges negative, and a report whose
breakdown disagreed in sign with the total it decomposes would be worse than no
breakdown. A commission arrives a cost already (`stored.Fill.commission`), as it
does on every surface; fees and taxes flip here, where they are read.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TypedDict

from optjournal import ibkr
from optjournal.fills import OrderId, order_of
from optjournal.history import HistoryReport
from optjournal.money import Charge, ChargeData
from optjournal.scope import COST_OPTIONS, CostOptions, FillScope, View, cost_options_data
from optjournal.stored import cash_transactions, category_counts, fills, journal_base_currency

#: Markup IBKR embeds in the exchange rate on auto-conversions, in basis points.
#: Interactive Brokers Ireland Limited (the entity for EUR-base accounts, CBI ref
#: C423427) publishes it under Commissions -> Spot Currencies: "For currency
#: trades executed under the auto currency conversion service, IB will typically
#: add or subtract (at its discretion) 0.03% to the exchange rate that would
#: otherwise apply. Please note that IB does not separately charge a commission
#: on these auto-conversion trades." 0.03% is 3 bps, which is why `ibCommission`
#: is zero on every AFx row.
#:
#: A published constant rather than something computed from reference rates: per
#: conversion the deviation from ECB daily mid is dominated by intraday drift (sd
#: ~37 bps on EUR.USD) and is not measurable, and only the aggregate converges.
AUTOFX_MARKUP_BPS = 3.0

#: What a year of this account's conversions actually implied, volume-weighted
#: against ECB daily mid. IBKR publishes 3.0 and hedges it with "typically" and
#: "at its discretion", so the realised markup is a RANGE, and this is its far end.
#:
#: Carried as data rather than left in prose because it is the one part of
#: account friction estimated rather than billed, so the report's largest single
#: uncertainty, and a reader deserves to see the band rather than a point
#: estimate dressed up as a measurement.
AUTOFX_MARKUP_MEASURED_BPS = 3.2

#: Fee description patterns, most specific first. IBKR fee descriptions are
#: free text, so this is heuristic by necessity.
FEE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Market data", re.compile(r"\b(OPRA|NP L1|L1|L2|SNAPSHOT|MARKET DATA)\b", re.I)),
    ("Custody", re.compile(r"CUSTODY", re.I)),
    ("Commission adj", re.compile(r"COMMISSION|EXECUTION", re.I)),
    ("Interest", re.compile(r"INTEREST|CREDIT INT", re.I)),
    ("Transaction tax", re.compile(r"STAMP|FTT|TRANSACTION TAX", re.I)),
)


def categorise_fee(description: str | None) -> str:
    text = description or ""
    for name, pattern in FEE_PATTERNS:
        if pattern.search(text):
            return name
    return "Other"


# --- stated costs ------------------------------------------------------------


@dataclass(slots=True)
class CategoryCost:
    """Execution cost for one asset category: what it was billed, and per unit.

    `quantity` is contracts or shares, and is deliberately absent for `CASH`,
    where the traded amount is money.
    """

    category: str
    fills: int = 0
    orders: int = 0
    quantity: float = 0.0
    commission: Charge = field(default_factory=Charge)
    taxes: Charge = field(default_factory=Charge)
    #: Fills whose commission was a CREDIT. IBKR issues these when it adjusts a
    #: per-order minimum across a split order, and they are netted off rather
    #: than added -- surfaced because a negative cost is worth explaining.
    credit_fills: int = 0

    @property
    def total(self) -> Charge:
        return self.commission + self.taxes

    @property
    def per_unit(self) -> Charge | None:
        """Cost per contract or share, or None where that is not a rate."""
        if not self.quantity:
            return None
        total = self.total
        return Charge(
            base=total.base / self.quantity,
            by_ccy={c: a / self.quantity for c, a in total.by_ccy.items()},
        )


# --- fx ----------------------------------------------------------------------


@dataclass(slots=True)
class FxLeg:
    """One side of the AutoFX split for a pair: how much moved, and what it cost.

    The split is the point: a manual conversion pays a stated commission and an
    auto-conversion pays a markup embedded in the rate, so charging a markup on
    the manual leg would double-count a cost that is already in `commission`.
    """

    conversions: int = 0
    notional: float = 0.0
    #: Zero on the auto leg by construction: IBKR charges no commission on
    #: auto-conversions, and the archive's AFx rows show it.
    commission: Charge = field(default_factory=Charge)

    def markup_at(self, bps: float) -> float:
        """The rate markup on this leg's notional, at `bps`.

        A float and not a `Charge`, because no currency was ever billed: it is
        an estimate of value lost in a rate. `Friction` is where it is kept
        apart from everything stated.
        """
        return self.notional * bps / 10_000.0


@dataclass(slots=True)
class FxPair:
    """One currency pair's conversion activity, split manual against automatic."""

    symbol: str
    auto: FxLeg = field(default_factory=FxLeg)
    manual: FxLeg = field(default_factory=FxLeg)

    @property
    def conversions(self) -> int:
        return self.auto.conversions + self.manual.conversions

    @property
    def notional(self) -> float:
        return self.auto.notional + self.manual.notional

    @property
    def commission(self) -> Charge:
        return self.auto.commission + self.manual.commission

    @property
    def commission_bps(self) -> float | None:
        """Stated commission as basis points of notional.

        Comparable with `AUTOFX_MARKUP_BPS` on purpose: it is the only way to
        see that a manual conversion's dollar minimum (8.9 bps on a €1,944
        trade in this archive) costs multiples of the 3 bps an auto-conversion
        embeds in the rate.
        """
        if not self.notional:
            return None
        return self.commission.base / self.notional * 10_000.0


# --- unattributable ----------------------------------------------------------

def _refunded(charge: Charge) -> bool:
    """Whether `charge` nets to nothing in every currency it was billed in, to the
    cent: refunded in full, whatever the two days' rates left in base."""
    return not any(round(amount, 2) for amount in charge.by_ccy.values())


@dataclass(slots=True)
class FeeGroup:
    """One category of account-level fee. Carries no asset attribution, ever."""

    name: str
    count: int = 0
    total: Charge = field(default_factory=Charge)
    examples: list[str] = field(default_factory=list)


@dataclass(slots=True)
class WithholdingLine:
    """Tax withheld at source on one symbol's dividends.

    Not a broker charge -- the broker forwards it -- but a real recurring loss,
    and the effective rate is the only way to see that a non-treaty rate is
    being applied when a treaty rate was available.
    """

    symbol: str
    currency: str
    gross: Charge = field(default_factory=Charge)
    withheld: Charge = field(default_factory=Charge)

    @property
    def effective_rate(self) -> float | None:
        """Withheld over gross, or None when there is no matching dividend.

        IBKR's Dividends row IS the gross amount, with the tax withheld as a
        separate row: 0.8609 IBKR shares at USD 0.0875 is 0.0753, reported as a
        0.08 dividend beside 0.02 withheld. Withholding on credit interest arrives
        with no DIVIDEND counterpart, and dividing by nothing would be meaningless.
        """
        if not self.gross.base:
            return None
        return self.withheld.base / self.gross.base * 100.0


# --- the report --------------------------------------------------------------


@dataclass(slots=True)
class Friction:
    """Every cost in scope, with measured and estimated kept structurally apart.

    The split is a type, not a caption: a total that silently blends the AutoFX
    estimate with figures IBKR actually billed would present one number where the
    reader needs two, so `stated` is a `Charge` (billed, per currency) and
    `estimated` is a bare range in base currency (no currency was ever charged).
    """

    stated: Charge = field(default_factory=Charge)
    #: Low and high ends of the rate-markup estimate, from the published and the
    #: measured bps.
    estimated_low: float = 0.0
    estimated_high: float = 0.0

    @property
    def estimated_mid(self) -> float:
        """The midpoint of the estimate, for a surface that shows one figure.

        The honest single value, since the published and the measured rate are
        equally credible. It is NOT a measurement, so a surface that prints it
        carries the range with it (`total_low`, `total_high`).
        """
        return (self.estimated_low + self.estimated_high) / 2.0

    @property
    def total_low(self) -> float:
        return self.stated.base + self.estimated_low

    @property
    def total_mid(self) -> float:
        return self.stated.base + self.estimated_mid

    @property
    def total_high(self) -> float:
        return self.stated.base + self.estimated_high

    @property
    def is_estimated(self) -> bool:
        """Whether any part of this total was never billed."""
        return bool(self.estimated_low or self.estimated_high)

    @property
    def headline(self) -> float:
        """The one figure a report leads with: the midpoint while any of it is
        estimated, else the billed total, which all three ends then equal."""
        return self.total_mid if self.is_estimated else self.total_low


@dataclass(slots=True)
class CostReport:
    """What the broker cost, in one scope, over one period.

    `by_category`, `fx`, `fees` and `withholding` are the raw material, and
    `friction` composes it. Nothing here decides presentation: the scope narrows
    what is attributable and the unattributable is always present, so a caller
    can render either without re-querying.
    """

    base_currency: str
    scope: FillScope
    from_date: str | None
    to_date: str | None
    by_category: list[CategoryCost] = field(default_factory=list)
    fx: list[FxPair] = field(default_factory=list)
    fees: list[FeeGroup] = field(default_factory=list)
    withholding: list[WithholdingLine] = field(default_factory=list)

    @property
    def attributable(self) -> Charge:
        """Commission and taxes on the categories in scope."""
        return sum((c.total for c in self.by_category), Charge())

    @property
    def fills(self) -> int:
        return sum(c.fills for c in self.by_category)

    @property
    def credit_fills(self) -> int:
        return sum(c.credit_fills for c in self.by_category)

    @property
    def is_empty(self) -> bool:
        """Whether the selection holds no line to show. Rows, not a sum: a fee and
        its refund net to zero, and a period holding only dividend withholding has
        neither fills nor fees, yet both have lines to show."""
        return not (self.fills or self.fees or self.withholding)

    @property
    def unattributable(self) -> Charge:
        """Fees, whole: never narrowed by the scope."""
        return sum((f.total for f in self.fees), Charge())

    @property
    def autofx(self) -> FxLeg:
        """Every pair's auto-conversions as one leg, so the report's markup is the
        one rate applied to their summed notional."""
        return FxLeg(conversions=sum(p.auto.conversions for p in self.fx),
                     notional=sum(p.auto.notional for p in self.fx))

    @property
    def friction(self) -> Friction:
        """Everything in scope, measured apart from estimated.

        The AutoFX markup enters only when conversions are in scope, with no test
        here: the scope narrows the QUERY, so a report built without CASH holds no
        pairs and its markup is zero.
        """
        return Friction(
            stated=self.attributable + self.unattributable,
            estimated_low=self.autofx.markup_at(AUTOFX_MARKUP_BPS),
            estimated_high=self.autofx.markup_at(AUTOFX_MARKUP_MEASURED_BPS),
        )


# --- building ----------------------------------------------------------------


def build_costs(
    conn: sqlite3.Connection,
    *,
    scope: FillScope,
    period: str | None = None,
) -> CostReport:
    """Every cost in the database, narrowed to `scope` and `period`. Fees and
    withholding take the period and never the scope (see the module docstring).
    """
    report = CostReport(
        base_currency=journal_base_currency(conn) or "",
        scope=scope,
        from_date=None,
        to_date=None,
    )

    categories: dict[str, CategoryCost] = {}
    pairs: dict[str, FxPair] = {}
    orders_by_category: dict[str, set[OrderId]] = {}

    rows = [scope.halves.get(row.trade_id, row) for row in fills(
        conn, categories=scope.categories, ids=scope.fill_ids, period=period, by="day")]

    for row in rows:
        category = row.asset_category
        cost = categories.setdefault(category, CategoryCost(category=category))
        cost.fills += 1
        orders_by_category.setdefault(category, set()).add(
            order_of(row.account_id, row.ib_order_id, row.trade_id))

        commission = row.commission
        commission_base = 0.0 if commission is None else commission.base
        commission_native = 0.0 if commission is None else commission.native or 0.0
        commission_ccy = "" if commission is None else str(commission.currency)
        cost.commission += Charge.of(
            [(commission_base, commission_native, commission_ccy)]
        )
        if commission_base < 0:
            cost.credit_fills += 1

        taxes = row.taxes
        if taxes is not None and taxes.native:
            # Taxes carry no currency of their own, so the instrument's is the
            # only reading the data supports.
            cost.taxes += Charge.of(
                [(-taxes.base, -taxes.native, row.currency)]
            )

        if category != ibkr.CASH:
            cost.quantity += abs(float(row.quantity))
            continue

        pair = pairs.setdefault(row.symbol, FxPair(symbol=row.symbol))
        leg = pair.auto if ibkr.has_code(row.notes, ibkr.AUTOFX) else pair.manual
        leg.conversions += 1
        # Turnover accumulates regardless of direction, so magnitude.
        leg.notional += abs(0.0 if row.proceeds is None else row.proceeds.base)
        leg.commission += Charge.of(
            [(commission_base, commission_native, commission_ccy)]
        )

    for category, cost in categories.items():
        cost.orders = len(orders_by_category.get(category, ()))

    report.by_category = sorted(
        categories.values(), key=lambda c: -c.total.base
    )
    report.fx = sorted(pairs.values(), key=lambda p: -p.notional)
    if rows:
        report.from_date = rows[0].trade_date
        report.to_date = rows[-1].trade_date

    _read_cash(conn, report, period=period)
    return report


def _read_cash(
    conn: sqlite3.Connection, report: CostReport, *, period: str | None
) -> None:
    """Fees, withholding and the dividends it is withheld from, over `period`.
    Deliberately ignores the scope: these carry no asset category."""
    fees: dict[str, FeeGroup] = {}
    dividends: dict[str, Charge] = {}
    withheld: dict[str, Charge] = {}
    ccy_of: dict[str, str] = {}

    for row in cash_transactions(conn, period):
        kind = ibkr.cash_kind(row.type)
        currency = row.amount.currency or ""
        # SIGNED, and summed with the sign. A refund is a real row: IBKR cancels
        # a market-data charge with a positive `CANCEL[...]` row of the same
        # size, reclaims withholding the same way, and reverses a dividend with a
        # negative one. The sign flips once, on the charge, and a period refunded
        # more than it paid is a net credit.
        stated = Charge.of([(row.amount.base, row.amount.native, currency)])
        charge = Charge.of([(-row.amount.base, -(row.amount.native or 0.0), currency)])

        if kind is ibkr.CashKind.FEE:
            name = categorise_fee(row.description)
            group = fees.setdefault(name, FeeGroup(name=name))
            group.count += 1
            group.total += charge
            if len(group.examples) < 3 and row.description:
                group.examples.append(str(row.description))
        elif kind is ibkr.CashKind.WITHHOLDING:
            key = str(row.symbol or "") or "(non-dividend)"
            withheld[key] = withheld.get(key, Charge()) + charge
            ccy_of.setdefault(key, currency)
        elif kind is ibkr.CashKind.DIVIDEND:
            key = str(row.symbol or "") or "(unknown)"
            # Income, so read as stated rather than flipped: the gross figure the
            # withholding is a fraction of.
            dividends[key] = dividends.get(key, Charge()) + stated
            ccy_of.setdefault(key, currency)

    report.fees = sorted(fees.values(), key=lambda f: -f.total.base)
    # Only the lines with tax withheld: a dividend nothing was withheld from is
    # income, not a cost.
    report.withholding = [
        WithholdingLine(
            symbol=key,
            currency=ccy_of.get(key, ""),
            gross=dividends.get(key, Charge()),
            withheld=tax,
        )
        for key, tax in sorted(withheld.items())
    ]


#: What a report says in place of its span when no fill in the selection dates one,
#: so the fees below it read as real rather than as a range that failed to load.
NO_TRADES = "no trades in this selection"

#: The two rates the markup's range spans, and why the fees cannot be split: clauses
#: each surface ends in its own words.
AUTOFX_RATES = (f"IBKR publishes {AUTOFX_MARKUP_BPS:g} bps and this account's own year"
                f" of conversions implied {AUTOFX_MARKUP_MEASURED_BPS:g} bps")
#: What the conversions table says of its markup column, whole: an estimate
#: between those two rates, or none to estimate (`CostNotes.markup`).
AUTOFX_ESTIMATE = ("The markup is an ESTIMATE: IBKR reports no commission on an"
                   " auto-conversion, because the cost is inside the rate it gave you."
                   f" {AUTOFX_RATES}, and the range spans the two.")
NO_AUTOFX = ("No conversion carries the AutoFX flag, so no rate markup is estimated; the"
             " commission shown is what IBKR reported.")
FEES_UNSPLIT = ("no fee row carries a contract or trade id, so these cannot be split"
                " across instruments")
FEES_UNNARROWED = "These do not narrow with the selection."


def _refunded_says(lines: int, what: str) -> str | None:
    """What a section says of its `lines` refunded in full, which it lists apart."""
    return f"{lines} {what}{'' if lines == 1 else 's'} refunded in full" if lines else None


def _scope_label(scope: FillScope) -> str:
    """The selection in the words its chips use, as the Costs tab and `friction` both
    caption a total."""
    labels = {o.key: o.label for o in COST_OPTIONS}
    named = " + ".join(labels.get(c, c) for c in sorted(scope.categories)) or "everything"
    return f"{named}, {scope.subset} only" if scope.subset else named


class CostNotes(TypedDict):
    credit: str | None
    rates: str
    markup: str
    fees: str
    narrow: str
    #: Each section's lines that net to zero, counted, or None for none.
    fees_refunded: str | None
    withholding_refunded: str | None


class CostSelection(TypedDict):
    """The selection a report covers, echoed back."""

    categories: list[str]
    is_everything: bool
    subset: str | None
    is_subset: bool
    label: str


class CategoryCostData(TypedDict):
    category: str
    fills: int
    orders: int
    quantity: float
    commission: ChargeData
    taxes: ChargeData
    total: ChargeData
    per_unit: ChargeData | None
    credit_fills: int


class FxAuto(TypedDict):
    conversions: int
    notional_base: float
    markup_base: float
    markup_high_base: float


class FxManual(TypedDict):
    conversions: int
    notional_base: float
    commission: ChargeData


class FxPairCost(TypedDict):
    symbol: str
    conversions: int
    notional_base: float
    commission: ChargeData
    commission_bps: float | None
    auto: FxAuto
    manual: FxManual


class FeeGroupData(TypedDict):
    name: str
    count: int
    total: ChargeData
    examples: list[str]
    #: It nets to zero (`_refunded`), so the surfaces list it apart.
    refunded: bool


class WithholdingData(TypedDict):
    symbol: str
    currency: str
    gross: ChargeData
    withheld: ChargeData
    effective_rate: float | None
    #: As `FeeGroupData.refunded`.
    refunded: bool


class AutoFxData(TypedDict):
    conversions: int
    notional_base: float
    bps: float


class FrictionData(TypedDict):
    """Measured and estimated friction, kept apart (`_friction_payload`)."""

    stated: ChargeData
    estimated_low_base: float
    estimated_mid_base: float
    estimated_high_base: float
    total_low_base: float
    total_mid_base: float
    total_high_base: float
    is_estimated: bool
    headline_base: float


class CostTotals(TypedDict):
    attributable: ChargeData
    unattributable: ChargeData
    fills: int
    credit_fills: int
    autofx: AutoFxData
    friction: FrictionData


class BrokerCosts(TypedDict):
    """The cost report as the Costs tab's block and `friction --json` carry it
    (`broker_costs_data`)."""

    base_currency: str
    from_date: str | None
    to_date: str | None
    span_note: str | None
    empty: bool
    notes: CostNotes
    scope: CostSelection
    by_category: list[CategoryCostData]
    fx: list[FxPairCost]
    fees: list[FeeGroupData]
    withholding: list[WithholdingData]
    totals: CostTotals


class CostsBlock(BrokerCosts, CostOptions):
    """The Costs tab's block (`costs_data`): the report and the selector's choices."""


def broker_costs_data(report: CostReport) -> BrokerCosts:
    """The report as the Costs tab's block and `friction --json` carry it. Every
    cost is a `Charge`, so each figure carries the ledger it was billed in
    (`money.Charge.payload`)."""
    credits = report.credit_fills
    return {
        "base_currency": report.base_currency,
        "from_date": report.from_date,
        "to_date": report.to_date,
        "span_note": None if report.from_date and report.to_date else NO_TRADES,
        "empty": report.is_empty,
        # The words under the tables, which the tab and `friction` both print.
        "notes": {
            "credit": f"{credits} fill{'' if credits == 1 else 's'} carried a commission"
                      " CREDIT, netted off rather than added. IBKR issues one when it"
                      " adjusts a per-order minimum across a split order."
                      if credits else None,
            "rates": AUTOFX_RATES,
            "markup": AUTOFX_ESTIMATE if report.autofx.notional else NO_AUTOFX,
            "fees": FEES_UNSPLIT,
            "narrow": FEES_UNNARROWED,
            "fees_refunded": _refunded_says(
                sum(_refunded(f.total) for f in report.fees), "charge"),
            "withholding_refunded": _refunded_says(
                sum(_refunded(w.withheld) for w in report.withholding), "withholding"),
        },
        # What the reader selected, echoed back so the page labels its own scope
        # from the payload rather than from its local state -- the two drifting is
        # how a total comes to be captioned with the wrong scope.
        "scope": {
            "categories": sorted(report.scope.categories),
            "is_everything": report.scope.is_everything,
            "subset": report.scope.subset,
            "is_subset": report.scope.is_subset,
            "label": _scope_label(report.scope),
        },
        "by_category": [
            {
                "category": c.category,
                "fills": c.fills,
                "orders": c.orders,
                "quantity": c.quantity,
                "commission": c.commission.payload(),
                "taxes": c.taxes.payload(),
                "total": c.total.payload(),
                "per_unit": None if c.per_unit is None else c.per_unit.payload(),
                "credit_fills": c.credit_fills,
            }
            for c in report.by_category
        ],
        "fx": [
            {
                "symbol": p.symbol,
                "conversions": p.conversions,
                "notional_base": p.notional,
                "commission": p.commission.payload(),
                "commission_bps": p.commission_bps,
                "auto": {
                    "conversions": p.auto.conversions,
                    "notional_base": p.auto.notional,
                    "markup_base": p.auto.markup_at(AUTOFX_MARKUP_BPS),
                    "markup_high_base": p.auto.markup_at(AUTOFX_MARKUP_MEASURED_BPS),
                },
                "manual": {
                    "conversions": p.manual.conversions,
                    "notional_base": p.manual.notional,
                    "commission": p.manual.commission.payload(),
                },
            }
            for p in report.fx
        ],
        "fees": [
            {
                "name": f.name,
                "count": f.count,
                "total": f.total.payload(),
                "examples": list(f.examples),
                "refunded": _refunded(f.total),
            }
            for f in report.fees
        ],
        "withholding": [
            {
                "symbol": w.symbol,
                "currency": w.currency,
                "gross": w.gross.payload(),
                "withheld": w.withheld.payload(),
                "effective_rate": w.effective_rate,
                "refunded": _refunded(w.withheld),
            }
            for w in report.withholding
        ],
        "totals": {
            "attributable": report.attributable.payload(),
            "unattributable": report.unattributable.payload(),
            "fills": report.fills,
            "credit_fills": report.credit_fills,
            "autofx": {
                "conversions": report.autofx.conversions,
                "notional_base": report.autofx.notional,
                "bps": AUTOFX_MARKUP_BPS,
            },
            "friction": _friction_payload(report.friction),
        },
    }


def _friction_payload(friction: Friction) -> FrictionData:
    """Measured and estimated, kept apart in the payload as they are in the type.

    The estimate goes as its range, and its midpoint beside the ends it came from
    rather than instead of them, since a point estimate alone would invite the
    page to render it as a measurement. `total_*` are precomputed so no consumer
    has to know the estimate is additive.
    """
    return {
        "stated": friction.stated.payload(),
        "estimated_low_base": friction.estimated_low,
        "estimated_mid_base": friction.estimated_mid,
        "estimated_high_base": friction.estimated_high,
        "total_low_base": friction.total_low,
        "total_mid_base": friction.total_mid,
        "total_high_base": friction.total_high,
        "is_estimated": friction.is_estimated,
        # What the headline prints, chosen here so the figure on screen and the
        # one in `friction` cannot drift.
        "headline_base": friction.headline,
    }


def costs_data(conn: sqlite3.Connection, view: View,
               report_of: Callable[[str], HistoryReport]) -> CostsBlock:
    """The Costs tab's block (`broker_costs`): the report over the view's
    selection, beside the selector's vocabulary."""
    return {**broker_costs_data(build_costs(conn, scope=view.costs)),
            **cost_options_data(report_of, category_counts(conn))}
