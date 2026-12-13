"""A monetary figure together with the currency it was actually charged in.

Every cash figure in this journal has two readings, and conflating them is the
defect this type exists to prevent:

* **base** -- the accounting translation. Each contributing row converted at
  IBKR's own rate for *its own date*, then summed. Always available, always
  addable across currencies, and never exactly what left the account.
* **native** -- the amount as charged, in the currency it was charged in.
  Exact, but unaddable: USD, SEK and KRW commission cannot share a number.
  Offered only when one currency accounts for the whole figure.

Two types. `Money` is any figure. `Charge` is a *cost*, and keeps its whole
per-currency ledger rather than withholding the native (see `Charge`).

This module imports nothing internal on purpose: it is a value type, so every
layer may hold one without acquiring a dependency direction.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields, replace
from typing import Any, TypedDict

#: One row's figure as `(base, native, currency)`: what `Charge.of` accumulates.
Leg = tuple[float | None, float | None, str | None]


class MoneyData(TypedDict):
    """A `Money` on the wire (`Money.payload`)."""

    base: float
    native: float | None
    ccy: str | None


class ChargeData(MoneyData):
    """A `Charge` on the wire (`Charge.payload`): the gated figure and the amount
    billed per currency, largest first."""

    charged: dict[str, float]


class LegMoney(TypedDict):
    """A `FillMoney` on the wire (`FillMoney.payload`)."""

    proceeds: MoneyData
    commission: MoneyData
    realized_pnl: MoneyData


def one_currency(by_ccy: dict[str, float]) -> tuple[float | None, str | None]:
    """The total and its currency, when exactly one currency accounts for it.

    The primitive behind `Money.gated`. Kept separate and public because it is
    the whole judgement in one place, testable without constructing a figure.

    A withheld native, `(None, None)`, is the display's signal to fall back to
    the base restatement rather than show an exact-looking figure that silently
    dropped part of the total.

    Currencies with no amount are ignored rather than counted: a scope of USD
    option trades plus a zero-commission EUR conversion row is still honestly
    a USD figure.
    """
    live = {ccy: amount for ccy, amount in by_ccy.items() if amount}
    if len(live) != 1:
        return None, None
    ccy, amount = next(iter(live.items()))
    return amount, ccy


@dataclass(frozen=True, slots=True)
class Money:
    """A figure in base currency, plus the as-charged amount where one exists.

    Frozen so a figure cannot be half-updated: changing the amount without the
    currency, or the reverse, is not expressible.
    """

    base: float
    #: The as-charged amount, or None when no single currency accounts for it.
    native: float | None = None
    #: The currency `native` is in. None exactly when `native` is None.
    currency: str | None = None
    #: Whether any row it sums holds the journal's estimate rather than IBKR's
    #: figure: a same-session close's P&L, priced from the fills until the next
    #: statement books IBKR's own. Not on the wire: the payload says so beside
    #: the figure, where the page marks it.
    estimated: bool = False

    def __post_init__(self) -> None:
        # The two halves are meaningless apart: an amount with no currency
        # cannot be labelled, and a currency with no amount says nothing.
        if (self.native is None) != (self.currency is None):
            raise ValueError(
                f"native and currency must both be set or both absent, got "
                f"native={self.native!r} currency={self.currency!r}"
            )

    @classmethod
    def restated(cls, base: float) -> Money:
        """Base only, with no as-charged amount: the zero a figure holds before
        any fill reaches it, or a sum whose parts withheld theirs (`summed`)."""
        return cls(base=base)

    @classmethod
    def gated(cls, base: float, by_ccy: dict[str, float]) -> Money:
        """Base, plus the native figure when one currency accounts for all of it."""
        native, ccy = one_currency(by_ccy)
        return cls(base=base, native=native, currency=ccy)

    @classmethod
    def charged(cls, figures: Iterable[Money | None]) -> Money:
        """Accumulate leaf figures' base and per-currency ledger in one pass, then
        gate.

        Each is one row's figure -- a fill's, a leg's, an episode's -- or None for a
        row that states none. The accumulating is `Charge.of`'s, so a figure and a
        cost built from the same rows agree, and the total is an estimate when any
        row is one.
        """
        held = [f for f in figures if f is not None]
        money = Charge.of((f.base, f.native, f.currency) for f in held).money
        return replace(money, estimated=any(f.estimated for f in held))

    @classmethod
    def summed(cls, figures: Iterable[Money]) -> Money:
        """Figures already gated, added: as charged only when each that holds an
        amount offered one, since a part withheld for mixing hides its currencies.
        """
        live = [m for m in figures if m.base or m.native]
        if any(m.native is None for m in live):
            return cls.restated(sum(m.base for m in live))
        return cls.charged(live)

    @classmethod
    def at_rate(cls, native: float | None, rate: float, currency: str) -> Money | None:
        """One row's amount, with the base derived from that row's own rate, or
        None where the row states no amount: a zero would read as a position that
        cost nothing, or one at break-even.

        For figures IBKR reports natively and never converts -- a position's
        cost basis and unrealised P&L both arrive with the row's `fxRateToBase`
        and no base column at all. A single row is single-currency by
        construction, so the gate has nothing to decide: the native is offered
        wherever the row names its currency.
        """
        if native is None:
            return None
        amount = float(native)
        return cls(base=amount * float(rate), native=amount, currency=currency)

    def per(self, quantity: float) -> Money | None:
        """This figure divided by a quantity, or None when the quantity is zero.

        Both halves divide by the *same* quantity, so a per-unit figure can
        never be an as-charged amount over a restated denominator.
        """
        if not quantity:
            return None
        return Money(
            base=self.base / quantity,
            native=None if self.native is None else self.native / quantity,
            currency=self.currency,
            estimated=self.estimated,
        )

    def payload(self) -> MoneyData:
        """The JSON shape. Keys are always present, `null` when withheld.

        Stable shape rather than omitted keys, so the page tests for a null
        value and never for a missing property.
        """
        return {"base": self.base, "native": self.native, "ccy": self.currency}


def payload_of(figure: Money | None) -> MoneyData | None:
    """A figure a row may not state: null where it states none, which is not a
    zero."""
    return None if figure is None else figure.payload()


@dataclass(frozen=True, slots=True)
class FillMoney:
    """The money figures every fill row in this journal carries, of a set of fills,
    each charged from the same leaves (`fill_money`), so a leg, an order, a
    strategy group and a lifecycle cannot disagree about which figures exist."""

    proceeds: Money
    commission: Money
    realized_pnl: Money

    def payload(self) -> LegMoney:
        return {"proceeds": self.proceeds.payload(), "commission": self.commission.payload(),
                "realized_pnl": self.realized_pnl.payload()}


def fill_money(rows: Iterable[Any]) -> FillMoney:
    """The figures of fill rows, each charged from the rows themselves: rows that
    hold their figures as `Money`, a stored fill, a leg, or the part of a fill an
    episode took.

    Every level above a leg (order, strategy group, position lifecycle) derives
    its figures from the SAME leaf rows rather than summing the level below. The
    base is identical either way because sums are associative -- but the gate is
    not: asked at each level against the union of those legs' currencies it
    answers correctly everywhere, where re-gating an already-gated total cannot
    tell a native withheld for being mixed from one that was never there.

    `trade_legs` carries a currency; `trade_orders` deliberately carries none,
    because an order can span them. That asymmetry is why the leaf is the only
    honest source.
    """
    held = list(rows)
    return FillMoney(**{f.name: Money.charged(getattr(row, f.name) for row in held)
                        for f in fields(FillMoney)})


@dataclass(frozen=True, slots=True)
class Charge:
    """A cost, kept as the set of amounts actually billed, plus the translation.

    `Money` answers "what is this figure, and can one currency speak for it?".
    Under a scope spanning asset categories the answer to the second half is no,
    and `Money.gated` then withholds the native entirely -- correctly, because
    USD, SEK and KRW cannot share a number. But in a *cost* report that
    withholding loses the thing the reader came for: widening the scope from
    options to the whole account should not turn every as-charged figure into a
    restatement, because the charges are all still known individually.

    So this keeps the ledger. `base` is the addable translation, `by_ccy` is what
    IBKR actually billed, per currency, and no information is discarded at any
    scope. A single-currency `Charge` still answers `money` for the surfaces that
    want one figure, so the two types agree where they overlap and this one is
    strictly more informative where they do not.

    Normalised by `of` and `+`: zero-amount currencies are dropped, so a USD
    option scope plus a zero-commission EUR conversion row is a USD charge rather
    than one claiming two currencies. Build with `of`; the constructor is for
    callers that already hold a clean ledger.
    """

    #: Defaults to zero so `Charge()` is the empty cost -- the identity for `+`,
    #: and what a category with no charges yet honestly holds. `Money` takes no
    #: such default on purpose: a figure with no amount says nothing, where a
    #: cost of nothing is a fact.
    base: float = 0.0
    #: Amount billed per currency, non-zero entries only.
    by_ccy: Mapping[str, float] = field(default_factory=dict)

    @classmethod
    def of(cls, rows: Iterable[Leg]) -> Charge:
        """Accumulate `(base, native, currency)` rows into one charge.

        `Money.charged` is this, gated, so a caller holding rows can ask for
        either without reshaping them.
        """
        base = 0.0
        ledger: dict[str, float] = {}
        for row_base, row_native, row_ccy in rows:
            base += row_base or 0.0
            if row_native and row_ccy:
                ledger[row_ccy] = ledger.get(row_ccy, 0.0) + row_native
        return cls(base=base, by_ccy={c: a for c, a in ledger.items() if a})

    @property
    def money(self) -> Money:
        """This charge as a `Money`, gating the native the way every other figure does."""
        return Money.gated(self.base, dict(self.by_ccy))

    def __add__(self, other: Charge) -> Charge:
        """Each currency stays its own entry through the sum, so a total over
        several categories (`costs.CostReport.attributable`) keeps every charge
        as billed."""
        merged = dict(self.by_ccy)
        for ccy, amount in other.by_ccy.items():
            merged[ccy] = merged.get(ccy, 0.0) + amount
        return Charge(base=self.base + other.base,
                      by_ccy={c: a for c, a in merged.items() if a})

    def payload(self) -> ChargeData:
        """The JSON shape: the gated figure, plus the ledger that produced it.

        Carries `Money`'s three keys verbatim so a consumer already reading a
        money-shaped payload needs no new branch, and adds `charged` as the
        per-currency detail, largest charge first, the order the page lists it in.
        """
        return {**self.money.payload(),
                "charged": dict(sorted(self.by_ccy.items(), key=lambda kv: -abs(kv[1])))}
