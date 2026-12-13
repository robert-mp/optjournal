"""The Money value type: what it guarantees, and what it makes unrepresentable.

Each test pins a property the type enforces, so no reader has to check it by eye
across two or three fields.
"""

import pytest

from optjournal.money import Charge, Money


def test_an_amount_without_its_currency_cannot_be_constructed():
    """An amount with no currency cannot be labelled, and a currency with no amount
    says nothing, so either half alone would render as `$None` or a bare number."""
    with pytest.raises(ValueError, match="both be set or both absent"):
        Money(base=1.0, native=2.0)
    with pytest.raises(ValueError, match="both be set or both absent"):
        Money(base=1.0, currency="USD")


def test_charged_accumulates_and_gates_in_one_pass():
    """A row with no native amount counts in base only and is ignored by the gate,
    and a row that states no figure counts nothing."""
    single = Money.charged([Money(-3.00, -3.50, "USD"), Money(-3.07, -3.47, "USD")])
    assert single.base == pytest.approx(-6.07)
    assert single.native == pytest.approx(-6.97)
    assert single.currency == "USD"

    spanning = Money.charged([Money(-3.00, -3.50, "USD"), Money(-3.07, -20.0, "SEK")])
    assert spanning.base == pytest.approx(-6.07)
    assert spanning.native is None

    partial = Money.charged([Money(-3.00, -3.50, "USD"), Money.restated(-1.00), None])
    assert partial.base == pytest.approx(-4.00)
    assert (partial.native, partial.currency) == (-3.50, "USD")

    assert Money.charged([]) == Money(base=0.0)


def test_an_estimate_in_any_leaf_is_one_in_what_it_sums_to():
    """The flag is built where the figure is, so no level ORs it by hand; it
    stays off the wire, where the payload states it beside the figure."""
    known = Money(base=1.0, native=1.1, currency="USD")
    priced = Money(base=2.0, native=2.2, currency="USD", estimated=True)
    assert not Money.charged([known, None]).estimated
    total = Money.charged([known, priced, None])
    assert total.estimated and total.per(2).estimated
    assert "estimated" not in total.payload()


def test_fill_money_charges_each_figure_from_the_rows():
    """Each figure of a set of rows is charged from the rows' own `Money`: exact
    where one currency accounts for it, the base alone where they are mixed, and
    nothing as charged where no row states an amount."""
    from types import SimpleNamespace

    from optjournal.money import fill_money

    rows = [SimpleNamespace(proceeds=Money(base=90.0, native=100.0, currency="USD"),
                            commission=Money(base=-0.9, native=-1.0, currency="USD"),
                            realized_pnl=None),
            SimpleNamespace(proceeds=Money(base=95.0, native=1000.0, currency="SEK"),
                            commission=Money(base=-0.95, native=-10.0, currency="SEK"),
                            realized_pnl=Money(base=4.5, native=5.0, currency="SEK"))]
    money = fill_money(rows)
    assert (money.proceeds.base, money.proceeds.native) == (185.0, None)
    assert money.realized_pnl == Money(base=4.5, native=5.0, currency="SEK")
    assert fill_money(rows[:1]).payload() == {
        "proceeds": {"base": 90.0, "native": 100.0, "ccy": "USD"},
        "commission": {"base": -0.9, "native": -1.0, "ccy": "USD"},
        "realized_pnl": {"base": 0.0, "native": None, "ccy": None}}


def test_per_divides_both_halves_by_the_same_quantity():
    """A per-unit figure cannot be an as-charged numerator over a restated
    denominator."""
    per = Money.gated(-6.07, {"USD": -6.97}).per(10)
    assert per is not None
    assert per.base == pytest.approx(-0.607)
    assert per.native == pytest.approx(-0.697)
    assert per.currency == "USD"
    # No quantity, no rate, and None rather than a division by zero.
    assert Money.gated(-6.07, {"USD": -6.97}).per(0) is None


def test_at_rate_derives_base_from_the_row_that_owns_the_rate():
    """IBKR reports a position's cost basis and unrealised P&L natively, with no
    base column, so the base comes from that row's own `fxRateToBase`. A single
    row is single-currency by construction, so the gate has nothing to decide and
    the native is offered wherever the row names its currency.
    """
    # The real LEAP row: 818.30 USD at 0.86714 is the 709.580662 IBKR stored.
    value = Money.at_rate(818.30, 0.86714, "USD")
    assert value.native == 818.30
    assert value.base == pytest.approx(709.580662)
    assert value.currency == "USD"

    # Nothing to interpret: no figure, not a zero, which would read as a
    # position that cost nothing.
    assert Money.at_rate(None, 0.86714, "USD") is None


# --- Charge: a cost that keeps every currency it was billed in ---------------
#
# `Money` withholds the native figure the moment a scope spans currencies, which
# is right for any figure and wrong for a cost report the reader scopes: the
# charges are all still known, so widening from options to the whole account
# should add columns, not delete exactness. These pin that difference.


def test_a_mixed_charge_withholds_the_single_figure_but_not_the_ledger():
    """The headline falls back to base and the detail survives.

    `Charge.money` delegates to `Money.gated` rather than reimplementing it, so
    the fallback cannot disagree with the rest of the payload.
    """
    c = Charge.of([(15.16, 17.46, "USD"), (18.90, 208.41, "SEK")])
    assert c.money.native is None
    assert c.money.base == pytest.approx(34.06)
    assert c.by_ccy == {"USD": 17.46, "SEK": 208.41}


def test_charges_add_by_merging_their_ledgers():
    """Addition is what makes the tab scopeable. A report sums the categories in
    scope, and each currency stays its own column through the sum."""
    opt = Charge.of([(15.16, 17.46, "USD")])
    stk = Charge.of([(1.66, 1.66, "EUR"), (4.46, 5.16, "USD")])
    total = opt + stk
    assert total.by_ccy == {"USD": pytest.approx(22.62), "EUR": 1.66}
    assert total.base == pytest.approx(21.28)
    # Addition mutates neither operand, because both are frozen.
    assert opt.by_ccy == {"USD": 17.46}


def test_a_zero_amount_currency_is_not_a_currency():
    """Same rule as `one_currency`, applied at construction.

    A USD option scope plus a zero-commission EUR conversion row is a USD
    charge; carrying `EUR: 0.0` would make it mixed and cost it its exactness.
    """
    c = Charge.of([(15.16, 17.46, "USD"), (0.0, 0.0, "EUR")])
    assert c.by_ccy == {"USD": 17.46}
    assert c.money.native == 17.46


def test_charge_payload_carries_moneys_keys_plus_the_ledger():
    """A consumer already reading a money-shaped payload needs no new branch."""
    p = Charge.of([(15.16, 17.46, "USD")]).payload()
    assert p == {"base": 15.16, "native": 17.46, "ccy": "USD",
                 "charged": {"USD": 17.46}}
    assert set(Charge.of([]).payload()) == {"base", "native", "ccy", "charged"}
