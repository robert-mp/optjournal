"""The DB-backed cost engine: what it attributes, and what it refuses to.

Costs are stated as literal rows and the arithmetic asserted, because a report
is only as good as its attribution rules and each of those is a decision worth
pinning.
"""

from __future__ import annotations

import html
import json
import re
import sqlite3
import subprocess

import pytest
from conftest import ROOT, add_statement, connect_migrated, node

from optjournal.costs import (
    AUTOFX_MARKUP_BPS,
    build_costs,
    categorise_fee,
)
from optjournal.history import build_history
from optjournal.scope import FillScope, Scope
from optjournal.scope import costs as costs_scope

# `currency` and `ib_commission_currency` are separate columns on purpose: IBKR
# bills conversion commission in the BASE currency while the row's currency is
# the pair's quote, and a fixture that could not express that could not test it.
_TRADE_SQL = (
    "INSERT INTO trades (trade_id, ib_exec_id, transaction_id, ib_order_id,"
    " account_id, trade_date, date_time, asset_category, symbol, conid, notes,"
    " quantity, trade_price, currency, fx_rate_to_base, proceeds, proceeds_base,"
    " ib_commission, ib_commission_base, ib_commission_currency, taxes,"
    " fifo_pnl_realized, fifo_pnl_realized_base, raw, source_file, first_seen_at)"
    " VALUES (?,?,?,?, 'U1', ?, ?, ?, ?, ?, ?, ?, 1.0, ?, ?, ?, ?, ?, ?, ?, ?,"
    " 0, 0, '{}', 't.xml', 'now')"
)


@pytest.fixture
def conn(tmp_path) -> sqlite3.Connection:
    c = connect_migrated(tmp_path / "costs.db")
    add_statement(c, from_date="2025-01-01", to_date="2026-12-31")
    return c


def add_fill(
    conn,
    tid: str,
    *,
    asset: str = "OPT",
    date: str = "2026-03-01",
    symbol: str = "SPY",
    qty: float = 1.0,
    notional: float = 1000.0,
    commission: float = -1.0,
    commission_ccy: str = "USD",
    currency: str = "USD",
    rate: float = 1.0,
    taxes: float = 0.0,
    notes: str | None = None,
    order: str = "",
) -> None:
    """One fill. Amounts are as IBKR states them: a charge is NEGATIVE."""
    conn.execute(
        _TRADE_SQL,
        (tid, f"e{tid}", f"x{tid}", order or f"o{tid}", date, f"{date} 10:00:00",
         asset, symbol, f"c{tid}", notes, qty, currency, rate,
         -notional, -notional * rate, commission, commission * rate,
         commission_ccy, taxes),
    )


def add_cash(
    conn,
    tid: str,
    *,
    kind: str = "Other Fees",
    description: str = "OPRA NP L1",
    symbol: str | None = None,
    amount: float = -1.30,
    currency: str = "EUR",
    rate: float = 1.0,
    date: str = "2026-03-01",
) -> None:
    conn.execute(
        "INSERT INTO cash_transactions (transaction_id, account_id, date_time,"
        " type, description, symbol, amount, currency, fx_rate_to_base,"
        " amount_base, raw, source_file, first_seen_at)"
        " VALUES (?, 'U1', ?, ?, ?, ?, ?, ?, ?, ?, '{}', 't.xml', 'now')",
        (tid, f"{date} 10:00:00", kind, description, symbol, amount, currency,
         rate, amount * rate),
    )


# --- cost is positive --------------------------------------------------------


def test_a_commission_credit_is_netted_and_counted(conn):
    """IBKR credits commission when it adjusts a per-order minimum across a
    split order. Netting it off is right; hiding that it happened is not, so the
    fill is counted and the surface can explain a cost that went down."""
    add_fill(conn, "1", commission=-3.00)
    add_fill(conn, "2", commission=+1.00)
    r = build_costs(conn, scope=FillScope())
    assert r.attributable.base == pytest.approx(2.00)
    assert r.credit_fills == 1


# --- attribution -------------------------------------------------------------


def test_commission_narrows_with_the_scope(conn):
    """Execution commission carries an asset category, so it narrows exactly."""
    add_fill(conn, "1", asset="OPT", commission=-2.00)
    add_fill(conn, "2", asset="STK", commission=-5.00)
    assert build_costs(conn, scope=FillScope.of(["OPT"])).attributable.base == 2.00
    assert build_costs(conn, scope=FillScope.of(["STK"])).attributable.base == 5.00
    both = build_costs(conn, scope=FillScope.of(["OPT", "STK"]))
    assert both.attributable.base == pytest.approx(7.00)


def test_an_empty_scope_means_everything_not_nothing(conn):
    """An untouched filter is 'no narrowing asked for'. Reading it as 'show
    nothing' would make the tab open empty and look broken."""
    add_fill(conn, "1", asset="OPT", commission=-2.00)
    add_fill(conn, "2", asset="STK", commission=-5.00)
    assert FillScope.of(None).is_everything
    assert FillScope.of([]).is_everything
    assert build_costs(conn, scope=FillScope.of([])).attributable.base == 7.00


def test_fees_are_never_narrowed_by_the_scope(conn):
    """The rule that keeps the total honest.

    A market-data subscription carries no asset category (no fee row in the
    real archive carries a contract or trade id), so it cannot be attributed,
    and pro-rating it into a fill subset would be inventing a split. It is
    reported whole under EVERY scope, including one it has nothing to do with and
    a subset of a category's fills, such as 0DTE.
    """
    add_fill(conn, "1", asset="OPT", commission=-2.00)
    add_cash(conn, "f1", amount=-1.30)
    scopes = [FillScope.of(c) for c in (None, ["OPT"], ["STK"], ["OPT", "STK", "CASH"])]
    for scope in [*scopes, FillScope.of(["OPT"], kept=Scope(fill_ids=frozenset({"1"})))]:
        r = build_costs(conn, scope=scope)
        assert r.unattributable.base == pytest.approx(1.30), scope


def test_a_fee_refund_reduces_the_total_it_reverses(conn):
    """IBKR cancels a charge with a POSITIVE row of the same size.

    In the real archive's EUR market data, 1.30 is charged for August, the same
    1.30 cancelled (`CANCEL[...]`), and 1.29 charged for September. Summing each
    row's magnitude would book the cancellation as a third charge, 3.89 where the
    account paid 1.29.
    """
    add_cash(conn, "f1", amount=-1.30, description="OPRA NP L1 FOR AUG 2026")
    add_cash(conn, "f2", amount=1.30,
             description="CANCEL[OPRA NP L1] FOR AUG 2026")
    add_cash(conn, "f3", amount=-1.29, description="OPRA NP L1 FOR SEP 2026")
    r = build_costs(conn, scope=FillScope())
    assert r.unattributable.base == pytest.approx(1.29)
    (group,) = r.fees
    assert group.count == 3, "a refund is still a row the reader can see"
    assert dict(group.total.by_ccy) == {"EUR": pytest.approx(1.29)}


def test_a_period_refunded_more_than_it_was_charged_is_a_net_credit(conn):
    """September 2026 on the real account: the August cancellation (+1.30) and
    the September charge (-1.29) both land in it, so the month cost -0.01."""
    add_cash(conn, "f1", amount=-1.30, date="2026-08-04")
    add_cash(conn, "f2", amount=1.30, date="2026-09-02",
             description="CANCEL[OPRA NP L1] FOR AUG 2026")
    add_cash(conn, "f3", amount=-1.29, date="2026-09-02")
    assert build_costs(conn, period="2026-09", scope=FillScope()).unattributable.base == (
        pytest.approx(-0.01))
    assert build_costs(conn, period="2026-08", scope=FillScope()).unattributable.base == (
        pytest.approx(1.30))


def test_only_fee_rows_are_counted_as_fees(conn):
    """Interest received is income, a dividend is income, and neither is a fee,
    though the interest row's type holds "INT" as a fee's description can."""
    add_cash(conn, "f1", amount=-1.30)
    add_cash(conn, "i1", kind="Broker Interest Received", amount=4.20,
             description="EUR CREDIT INT FOR SEP-2026")
    add_cash(conn, "d1", kind="Dividends", amount=3.51, currency="USD",
             symbol="NVDA", description="NVDA CASH DIVIDEND")
    r = build_costs(conn, scope=FillScope())
    assert [(f.name, f.count) for f in r.fees] == [("Market data", 1)]
    assert r.unattributable.base == pytest.approx(1.30)


@pytest.mark.parametrize(
    "description,expected",
    [
        ("R*******99:OPRA NP L1 FOR JUN 2026", "Market data"),
        ("KRW CUSTODY FEE ON STK FOR 2026-05-29 FOR JUN 2026", "Custody"),
        ("WITHHOLDING @ 20% ON CREDIT INT FOR MAY-2026", "Interest"),
        ("SOMETHING ENTIRELY NEW", "Other"),
        (None, "Other"),
        ("", "Other"),
    ],
)
def test_categorise_fee(description, expected):
    assert categorise_fee(description) == expected


def test_fees_are_not_mixed_into_the_attributable_figure(conn):
    """Two properties on the report, because they answer different questions:
    'what did trading this cost' and 'what did the account cost'."""
    add_fill(conn, "1", commission=-2.00)
    add_cash(conn, "f1", amount=-1.30)
    r = build_costs(conn, scope=FillScope())
    assert r.attributable.base == pytest.approx(2.00)
    assert r.unattributable.base == pytest.approx(1.30)
    assert r.friction.stated.base == pytest.approx(3.30)


# --- currency ----------------------------------------------------------------


def test_commission_is_read_in_the_currency_it_was_billed_in(conn):
    """Not the instrument's currency.

    IBKR bills conversion commission in the base currency while the row's
    currency is the pair's quote. In the real archive every CASH commission is
    EUR, on SEK, USD and KRW instruments. Reading the instrument's column would
    label a EUR charge as SEK.
    """
    add_fill(conn, "1", asset="CASH", symbol="EUR.SEK", currency="SEK",
             commission=-1.73, commission_ccy="EUR", rate=0.09)
    r = build_costs(conn, scope=FillScope())
    assert r.attributable.by_ccy == {"EUR": pytest.approx(1.73)}


def test_a_mixed_scope_keeps_every_charge_and_withholds_only_the_single_figure(conn):
    """The reason costs are `Charge` and not `Money`.

    Widening from options to the account should add columns, not delete
    exactness: each charge is still known, and only the claim that one currency
    speaks for the total becomes false.
    """
    add_fill(conn, "1", asset="OPT", commission=-2.00, commission_ccy="USD")
    add_fill(conn, "2", asset="STK", commission=-10.00, commission_ccy="SEK",
             currency="SEK", rate=0.09)
    r = build_costs(conn, scope=FillScope.of(["OPT", "STK"]))
    assert r.attributable.by_ccy == {"USD": pytest.approx(2.00),
                                     "SEK": pytest.approx(10.00)}
    assert r.attributable.money.native is None
    # And a single-currency scope still answers exactly.
    opt = build_costs(conn, scope=FillScope.of(["OPT"]))
    assert opt.attributable.money.native == pytest.approx(2.00)


def test_taxes_are_read_at_the_instruments_rate(conn):
    """Taxes carry no currency field of their own, so the instrument's is the
    only reading the data supports, unlike commission, which has its own."""
    add_fill(conn, "1", commission=0.0, taxes=-5.00, currency="SEK", rate=0.10)
    r = build_costs(conn, scope=FillScope())
    assert r.by_category[0].taxes.base == pytest.approx(0.50)
    assert r.by_category[0].taxes.by_ccy == {"SEK": pytest.approx(5.00)}


# --- per unit ----------------------------------------------------------------


def test_per_unit_divides_both_halves_by_the_same_quantity(conn):
    """So a per-unit figure can never be an as-charged numerator over a restated
    divisor, the defect `Money.per` prevents, here for a ledger."""
    add_fill(conn, "1", qty=4, commission=-2.00, commission_ccy="USD")
    per = build_costs(conn, scope=FillScope()).by_category[0].per_unit
    assert per.base == pytest.approx(0.50)
    assert per.by_ccy == {"USD": pytest.approx(0.50)}


def test_a_conversion_has_no_per_unit_cost(conn):
    """Its quantity is an amount of money, so a per-unit figure would be
    commission per euro, which is not a rate anyone charges or reads."""
    add_fill(conn, "1", asset="CASH", symbol="EUR.USD", qty=1000, commission=-1.00)
    assert build_costs(conn, scope=FillScope()).by_category[0].per_unit is None


def test_fractional_lots_are_not_truncated(conn):
    """Dividend reinvestment buys fractional shares. Truncating each fill toward
    zero before summing would make a thousand of them total nothing."""
    for i in range(4):
        add_fill(conn, str(i), asset="STK", qty=0.25, commission=-1.00)
    cost = build_costs(conn, scope=FillScope()).by_category[0]
    assert cost.quantity == pytest.approx(1.0)
    assert cost.per_unit.base == pytest.approx(4.0)


# --- autofx ------------------------------------------------------------------


def test_the_markup_is_estimated_only_on_flagged_conversions(conn):
    """A manual conversion pays a stated commission; an auto-conversion pays a
    markup embedded in the rate. Charging both to one row double-counts it."""
    add_fill(conn, "auto", asset="CASH", symbol="EUR.USD", notional=10_000,
             commission=0.0, notes="AFx")
    add_fill(conn, "manual", asset="CASH", symbol="EUR.USD", notional=10_000,
             commission=-2.00, commission_ccy="EUR")
    r = build_costs(conn, scope=FillScope())
    pair = r.fx[0]
    assert pair.auto.notional == pytest.approx(10_000)
    assert pair.manual.notional == pytest.approx(10_000)
    # 3bps of 10,000, NOT of the pair's 20,000 turnover.
    assert r.friction.estimated_low == pytest.approx(3.00)
    assert pair.manual.commission.base == pytest.approx(2.00)


def test_the_markup_is_one_rate_over_every_pairs_auto_conversions(conn):
    """One rate prices each pair's auto conversions and the report's total, which
    is the rate over the pairs' summed notional."""
    add_fill(conn, "a", asset="CASH", symbol="EUR.USD", notional=1234.567,
             commission=0.0, notes="AFx")
    add_fill(conn, "b", asset="CASH", symbol="EUR.SEK", notional=8901.234,
             commission=0.0, notes="AFx")
    r = build_costs(conn, scope=FillScope())
    assert sorted(p.auto.markup_at(AUTOFX_MARKUP_BPS) for p in r.fx) == pytest.approx(
        [0.3703701, 2.6703702])
    assert r.friction.estimated_low == pytest.approx(3.0407403)
    assert r.autofx.conversions == 2


def test_the_markup_is_read_from_the_stored_note_string(conn):
    """The shape the DATABASE holds, which is where this engine reads from.

    The ingest stores IBKR's codes joined by `;`, so a conversion that was also
    a partial fill is stored `AFx;P`, and comparing the whole field to `AFx`
    misses its markup.
    """
    add_fill(conn, "1", asset="CASH", symbol="EUR.USD", notional=10_000,
             commission=0.0, notes="AFx;P")
    assert build_costs(conn, scope=FillScope()).friction.estimated_low == pytest.approx(3.00)


def test_no_markup_is_added_when_conversions_are_out_of_scope(conn):
    """A reader looking at options alone is not paying a conversion cost on that
    scope's terms, and adding it there would attribute a currency cost to a
    contract."""
    add_fill(conn, "opt", asset="OPT", commission=-2.00)
    add_fill(conn, "fx", asset="CASH", symbol="EUR.USD", notional=10_000,
             commission=0.0, notes="AFx")
    opt_only = build_costs(conn, scope=FillScope.of(["OPT"])).friction
    assert not opt_only.is_estimated
    assert opt_only.total_low == opt_only.total_high == pytest.approx(2.00)
    with_fx = build_costs(conn, scope=FillScope.of(["OPT", "CASH"])).friction
    assert with_fx.is_estimated


def test_stated_commission_is_comparable_in_bps(conn):
    """The only way to see that a manual conversion's fixed minimum costs
    multiples of the 3 bps an auto-conversion embeds: 2.00 on 10,000 is 2 bps."""
    add_fill(conn, "1", asset="CASH", symbol="EUR.SEK", notional=10_000,
             commission=-2.00, commission_ccy="EUR")
    assert build_costs(conn, scope=FillScope()).fx[0].commission_bps == pytest.approx(2.0)


# --- 0DTE, and subsets that are not categories -------------------------------
#
# 0DTE sits in the same selector as Options and Stocks but is a different KIND of
# thing: a subset of options, classified per round trip by comparing entry date to
# expiry, so it cannot be a WHERE on a column. It arrives as fills.


def test_a_fill_subset_narrows_within_the_categories(conn):
    """Both conditions apply, so Options + 0DTE is the 0DTE options.

    A union would be the wrong reading, because ticking a subset of what is
    already selected cannot widen the result, and a union is what treating 0DTE
    as a peer category produces.
    """
    add_fill(conn, "a", asset="OPT", commission=-2.00)
    add_fill(conn, "b", asset="OPT", commission=-3.00)
    add_fill(conn, "c", asset="STK", commission=-9.00)
    scope = FillScope.of(["OPT"], kept=Scope(fill_ids=frozenset({"a"})), subset="0DTE")
    r = build_costs(conn, scope=scope)
    assert r.attributable.base == pytest.approx(2.00)
    assert r.fills == 1
    assert scope.is_subset


def test_a_subset_matching_nothing_reports_zeros_not_everything(conn):
    """An empty fill set is a subset that matched nothing (an account with no 0DTE
    trades), and is different from None, which is no subset: read as None, it
    would widen the report back to the whole scope.
    """
    add_fill(conn, "a", asset="OPT", commission=-2.00)
    r = build_costs(conn, scope=FillScope.of(["OPT"], kept=Scope(fill_ids=frozenset())))
    assert r.attributable.base == 0.0
    assert r.fills == 0
    assert r.by_category == []


def test_no_fill_subset_is_distinct_from_an_empty_one(conn):
    add_fill(conn, "a", asset="OPT", commission=-2.00)
    assert not FillScope.of(["OPT"]).is_subset
    assert FillScope.of(["OPT"], kept=Scope(fill_ids=frozenset())).is_subset
    assert build_costs(
        conn, scope=FillScope.of(["OPT"])
    ).attributable.base == pytest.approx(2.00)


def test_the_odte_subset_narrows_a_journal_that_has_some(tmp_path):
    """The 0DTE subset is the episode layer's, `scope.is_odte` per round trip, and
    NOT "every fill whose trade date equals its expiry", which would also catch
    the expiry-day close of a position held for a month.

    The demo statement carries a purpose-built 0DTE trade (opened and closed on
    expiry day), so the subset is a PROPER narrowing: that round trip's two fills,
    of the five whose trade date is their expiry, and a cost above zero.
    """
    from optjournal.ingest import ingest_file
    from optjournal.synthetic import build_demo_statement

    path = tmp_path / "demo.xml"
    path.write_text(build_demo_statement(), encoding="utf-8")
    conn = connect_migrated(tmp_path / "demo.db")
    ingest_file(conn, path)

    options = build_costs(conn, scope=FillScope.of(["OPT"]))
    odte = build_costs(conn, scope=costs_scope(
        ["0DTE"], lambda category: build_history(conn, asset_category=category)))
    assert odte.fills == 2 < options.fills, "the 0DTE round trip's fills alone"
    assert 0 < odte.attributable.base < options.attributable.base


# --- withholding -------------------------------------------------------------


def test_withholding_reports_an_effective_rate(conn):
    """Withheld over the GROSS dividend, which is what IBKR's Dividends row is.

    On the real account, 0.8609 IBKR shares at USD 0.0875 is 0.0753, reported as
    a 0.08 Dividends row with 0.02 withheld beside it. So the row is the gross,
    and dividing by gross plus withheld would understate a 30% rate as about 23%.
    """
    add_cash(conn, "d1", kind="Dividends", symbol="IBKR", amount=80.0,
             description="IBKR cash dividend")
    add_cash(conn, "w1", kind="Withholding Tax", symbol="IBKR", amount=-24.0,
             description="IBKR withholding")
    line = build_costs(conn, scope=FillScope()).withholding[0]
    assert line.symbol == "IBKR"
    assert line.effective_rate == pytest.approx(30.0)


def test_a_withholding_refund_and_a_dividend_reversal_net_off(conn):
    """Both carry signs, and the signs are summed.

    A reclaimed withholding arrives positive and a reversed dividend negative;
    read as magnitudes they would double the tax and the dividend instead of
    cancelling them.
    """
    add_cash(conn, "d1", kind="Dividends", symbol="ACME", amount=100.0)
    add_cash(conn, "d2", kind="Dividends", symbol="ACME", amount=-100.0)
    add_cash(conn, "d3", kind="Dividends", symbol="ACME", amount=100.0)
    add_cash(conn, "w1", kind="Withholding Tax", symbol="ACME", amount=-30.0)
    add_cash(conn, "w2", kind="Withholding Tax", symbol="ACME", amount=15.0)
    (line,) = build_costs(conn, scope=FillScope()).withholding
    assert line.gross.base == pytest.approx(100.0)
    assert line.withheld.base == pytest.approx(15.0)


def test_withholding_with_no_dividend_reports_no_rate(conn):
    """Withholding on credit interest arrives with no DIVIDEND counterpart, and
    dividing by the withholding alone would report a meaningless 100%."""
    add_cash(conn, "w1", kind="Withholding Tax", symbol=None, amount=-0.02)
    line = build_costs(conn, scope=FillScope()).withholding[0]
    assert line.effective_rate is None
    assert line.withheld.base == pytest.approx(0.02)


# --- period ------------------------------------------------------------------


def test_a_period_narrows_trades_and_fees_alike(conn):
    add_fill(conn, "1", date="2026-03-01", commission=-2.00)
    add_fill(conn, "2", date="2026-04-01", commission=-5.00)
    add_cash(conn, "f1", date="2026-03-01", amount=-1.00)
    add_cash(conn, "f2", date="2026-04-01", amount=-3.00)
    march = build_costs(conn, period="2026-03", scope=FillScope())
    assert march.attributable.base == pytest.approx(2.00)
    assert march.unattributable.base == pytest.approx(1.00)
    year = build_costs(conn, period="2026", scope=FillScope())
    assert year.attributable.base == pytest.approx(7.00)
    assert year.unattributable.base == pytest.approx(4.00)


def test_the_reported_period_comes_from_the_rows_in_scope(conn):
    """Not from the statement's own window. The newest statement covers 30 days
    and the journal does not, which is why this engine reads the journal."""
    add_fill(conn, "1", date="2025-08-28", commission=-1.00)
    add_fill(conn, "2", date="2026-08-07", commission=-1.00)
    r = build_costs(conn, scope=FillScope())
    assert (r.from_date, r.to_date) == ("2025-08-28", "2026-08-07")


def test_orders_are_counted_once_per_order_not_per_fill(conn):
    add_fill(conn, "1", commission=-1.00, order="o1")
    add_fill(conn, "2", commission=-1.00, order="o1")
    add_fill(conn, "3", commission=-1.00, order="o2")
    cost = build_costs(conn, scope=FillScope()).by_category[0]
    assert (cost.fills, cost.orders) == (3, 2)


# --- the payload -------------------------------------------------------------


def test_every_cost_in_the_payload_carries_its_ledger(conn):
    """The shape that makes 'lead with one number, then dissect' possible without
    a second request: Money's three keys, plus `charged`."""
    from optjournal.costs import broker_costs_data

    add_fill(conn, "1", asset="OPT", commission=-2.00, commission_ccy="USD")
    add_fill(conn, "2", asset="STK", commission=-10.00, commission_ccy="SEK",
             currency="SEK", rate=0.09)
    totals = broker_costs_data(build_costs(conn, scope=FillScope()))["totals"]
    attributable = totals["attributable"]
    assert set(attributable) == {"base", "native", "ccy", "charged"}
    assert attributable["native"] is None, "mixed scope cannot name one currency"
    assert attributable["charged"] == {"USD": pytest.approx(2.00),
                                       "SEK": pytest.approx(10.00)}


def test_the_payload_keeps_the_estimate_out_of_the_charged_ledger(conn):
    """`stated` is billed money; the estimate is a range of bare floats.

    Sending the markup as a Charge would let the page render an as-charged figure
    for a cost that was never itemised in any currency.
    """
    from optjournal.costs import broker_costs_data

    add_fill(conn, "1", asset="CASH", symbol="EUR.USD", notional=10_000,
             commission=0.0, notes="AFx")
    friction = broker_costs_data(build_costs(conn, scope=FillScope()))["totals"]["friction"]
    assert friction["stated"]["charged"] == {}
    assert friction["estimated_low_base"] == pytest.approx(3.00)
    assert friction["estimated_high_base"] == pytest.approx(3.20)
    assert friction["total_low_base"] < friction["total_high_base"]
    assert friction["is_estimated"] is True
    # The headline figure travels with the range it came from, never instead of
    # it, so the page cannot print a point estimate without the band beside it.
    assert (
        friction["total_low_base"]
        < friction["total_mid_base"]
        < friction["total_high_base"]
    )


def test_the_report_leads_with_the_midpoint_only_while_part_of_it_is_estimated(conn):
    """One headline rule, in the block both surfaces print: the billed total where
    everything was billed, the midpoint where a markup is estimated."""
    from optjournal.costs import broker_costs_data
    from optjournal.render import render_friction

    add_fill(conn, "opt", asset="OPT", commission=-2.00)
    add_fill(conn, "fx", asset="CASH", symbol="EUR.USD", notional=10_000,
             commission=0.0, notes="AFx")
    for asked, headline in (("OPT", 2.00), ("CASH", 3.10)):
        data = broker_costs_data(build_costs(conn, scope=FillScope.of([asked])))
        assert data["totals"]["friction"]["headline_base"] == pytest.approx(headline)
        total = next(line for line in render_friction(
            data, remedy=None, again="optjournal friction").splitlines()
                     if line.startswith("  total"))
        assert total.split()[1] == f"{headline:,.2f}", asked


def test_the_notes_under_the_tables_are_the_blocks_words_which_friction_prints(conn):
    """The commission-credit note with its reason, the markup's two rates and what
    the markup column is, why the fees cannot be split and that they do not narrow
    are composed once, in the block, and `optjournal friction` prints them whole,
    as the Costs tab does."""
    from optjournal.costs import broker_costs_data
    from optjournal.render import render_friction

    add_fill(conn, "1", commission=-3.00)
    add_fill(conn, "2", commission=+1.00)
    add_fill(conn, "fx", asset="CASH", symbol="EUR.USD", notional=10_000,
             commission=0.0, notes="AFx")
    add_cash(conn, "f1")
    data = broker_costs_data(build_costs(conn, scope=FillScope()))
    assert data["notes"] == {
        "credit": "1 fill carried a commission CREDIT, netted off rather than added. IBKR"
                  " issues one when it adjusts a per-order minimum across a split order.",
        "rates": "IBKR publishes 3 bps and this account's own year of conversions implied"
                 " 3.2 bps",
        "markup": "The markup is an ESTIMATE: IBKR reports no commission on an"
                  " auto-conversion, because the cost is inside the rate it gave you. IBKR"
                  " publishes 3 bps and this account's own year of conversions implied 3.2"
                  " bps, and the range spans the two.",
        "fees": "no fee row carries a contract or trade id, so these cannot be split"
                " across instruments",
        "narrow": "These do not narrow with the selection.",
        "fees_refunded": None,
        "withholding_refunded": None,
    }
    text = render_friction(data, remedy=None, again="optjournal friction")
    assert [note in text for note in data["notes"].values() if note] == [True] * 5, text
    assert broker_costs_data(build_costs(conn, scope=FillScope.of(["CASH"])))["notes"][
        "credit"] is None


def test_a_line_that_nets_to_zero_is_sent_marked_and_counted_by_its_section(conn):
    """A fee cancelled in full and tax withheld and reclaimed in full are lines a
    reader may open rather than read past: each is sent marked, whatever the rates
    of its two days left in base, and its section's note counts them. A line still
    owing something is not marked."""
    from optjournal.costs import broker_costs_data

    add_cash(conn, "f1", amount=-1.30, description="OPRA NP L1 FOR AUG 2026")
    add_cash(conn, "f2", amount=1.30, description="CANCEL[OPRA NP L1] FOR AUG 2026")
    add_cash(conn, "f3", amount=-0.02, description="EUR CUSTODY FEE FOR FEB 2026")
    add_cash(conn, "w1", kind="Withholding Tax", symbol="KO", amount=-3.00,
             currency="USD", rate=0.92)
    add_cash(conn, "w2", kind="Withholding Tax", symbol="KO", amount=3.00,
             currency="USD", rate=0.95, date="2026-03-30")
    add_cash(conn, "w3", kind="Withholding Tax", symbol="PEP", amount=-1.00,
             currency="USD", rate=0.92)
    data = broker_costs_data(build_costs(conn, scope=FillScope()))
    assert [(fee["name"], fee["refunded"]) for fee in data["fees"]] == [
        ("Custody", False), ("Market data", True)]
    assert [(line["symbol"], line["refunded"]) for line in data["withholding"]] == [
        ("KO", True), ("PEP", False)]
    assert (data["notes"]["fees_refunded"], data["notes"]["withholding_refunded"]) == (
        "1 charge refunded in full", "1 withholding refunded in full")
    add_cash(conn, "f4", amount=-1.29, description="OPRA NP L1 FOR SEP 2026")
    data = broker_costs_data(build_costs(conn, scope=FillScope()))
    assert [fee["refunded"] for fee in data["fees"]] == [False, False]
    assert data["notes"]["fees_refunded"] is None


def test_friction_counts_a_line_that_nets_to_zero_under_its_section_instead(conn):
    """`optjournal friction` follows the Costs tab: a fee or a withholding that nets
    to zero is not a row of its table, and one line under the section counts what
    was left out, which `--json` sends marked."""
    from optjournal.costs import broker_costs_data
    from optjournal.render import render_friction

    add_cash(conn, "f1", amount=-1.30, description="OPRA NP L1 FOR AUG 2026")
    add_cash(conn, "f2", amount=1.30, description="CANCEL[OPRA NP L1] FOR AUG 2026")
    add_cash(conn, "f3", amount=-0.02, description="EUR CUSTODY FEE FOR FEB 2026")
    add_cash(conn, "w1", kind="Withholding Tax", symbol="KO", amount=-3.00)
    add_cash(conn, "w2", kind="Withholding Tax", symbol="KO", amount=3.00)
    text = render_friction(broker_costs_data(build_costs(conn, scope=FillScope())), remedy=None,
                           again="optjournal friction")
    rows = [line.split()[0] for line in text.splitlines() if line.strip()]
    assert ("Custody" in rows, "Market" in rows, "KO" in rows) == (True, False, False), text
    unlisted = ('  not listed: {} refunded in full (marked "refunded" under'
                ' `optjournal friction --json`)')
    assert unlisted.format("1 charge") in text and unlisted.format("1 withholding") in text, text


def test_a_ledger_is_sent_largest_charge_first_and_printed_as_sent(conn):
    """The block orders each ledger, so `friction` prints it in the order sent, though
    the account was billed the smaller charge first."""
    from optjournal.costs import broker_costs_data
    from optjournal.render import render_friction

    add_cash(conn, "f1", amount=-1.00, currency="EUR")
    add_cash(conn, "f2", amount=-5.00, currency="USD", rate=0.9, date="2026-03-02")
    data = broker_costs_data(build_costs(conn, scope=FillScope()))
    assert list(data["totals"]["friction"]["stated"]["charged"]) == ["USD", "EUR"]
    assert "as billed: USD 5.00, EUR 1.00" in render_friction(data, remedy=None,
                                                              again="optjournal friction")


def test_a_selection_no_fill_dates_says_so_and_lists_only_what_was_withheld(conn):
    """A dividend with nothing withheld is income, not a cost, so the block leaves
    it out of the lines both surfaces print, while the selection still holds
    lines; and with no fill in scope the caption says so instead of a span."""
    from optjournal.costs import NO_TRADES, broker_costs_data
    from optjournal.render import render_friction

    add_cash(conn, "d1", kind="Dividends", symbol="KO", amount=10.0)
    add_cash(conn, "d2", kind="Dividends", symbol="PEP", amount=5.0)
    add_cash(conn, "w1", kind="Withholding Tax", symbol="KO", amount=-1.5)
    data = broker_costs_data(build_costs(conn, scope=FillScope()))
    assert (data["span_note"], data["empty"]) == (NO_TRADES, False)
    assert [line["symbol"] for line in data["withholding"]] == ["KO"]
    text = render_friction(data, remedy=None, again="optjournal friction")
    assert text.startswith(f"Broker cost  {NO_TRADES}  (everything, base ")
    assert "KO" in text and "PEP" not in text
    add_fill(conn, "1", date="2026-03-04")
    assert broker_costs_data(build_costs(conn, scope=FillScope()))["span_note"] is None


def test_every_friction_table_keeps_its_columns_whatever_a_figure_s_width(conn):
    """Each table in `optjournal friction` is as wide as its widest cell, so a
    figure wider than the ones it was first laid out for keeps its row in line
    with the header rather than running into the column beside it."""
    from optjournal.costs import broker_costs_data
    from optjournal.render import render_friction

    big = 100_000_000
    add_fill(conn, "1", commission=-2.0 * big)
    add_fill(conn, "2", asset="CASH", symbol="EUR.USD", notional=10_000 * big,
             commission=-2.0, notes="AFx")
    add_cash(conn, "f1", amount=-1.30 * big)
    add_cash(conn, "d1", kind="Dividends", symbol="X", amount=10.0 * big)
    add_cash(conn, "w1", kind="Withholding Tax", symbol="X", amount=-1.5 * big)
    text = render_friction(broker_costs_data(build_costs(conn, scope=FillScope())), remedy=None,
                           again="optjournal friction")
    # The tables are the indented runs of lines between the headings; the notes
    # under some of them are prose and wrap as they will.
    tables = [[line for line in block.splitlines()[1:] if not line.startswith("  note:")]
              for block in text.split("\n\n")]
    assert len(tables) == 5, text
    for rows in tables:
        assert len({len(row) for row in rows}) == 1, "\n".join(rows)
    assert "200,000,002.00" in text and "130,000,000.00" in text


def test_the_payload_echoes_the_scope_it_measured(conn):
    """So the page labels a total from the payload rather than from its own
    state. The two drifting is how a figure gets captioned with the wrong scope.
    The caption names each category by its chip, and one no chip offers by its code.
    """
    from optjournal.costs import broker_costs_data

    add_fill(conn, "a", asset="OPT", commission=-2.00)
    scope = FillScope.of(["OPT"], kept=Scope(fill_ids=frozenset({"a"})), subset="0DTE")
    sent = broker_costs_data(build_costs(conn, scope=scope))["scope"]
    assert sent == {"categories": ["OPT"], "is_everything": False,
                    "subset": "0DTE", "is_subset": True, "label": "Options, 0DTE only"}
    labels = [broker_costs_data(build_costs(conn, scope=FillScope.of(asked)))["scope"]["label"]
              for asked in (None, ["STK", "FUT"])]
    assert labels == ["everything", "FUT + Stocks"]


@pytest.mark.parametrize(("flag", "says"), [
    ("AFx", "The markup is an ESTIMATE: IBKR reports no commission on an auto-conversion,"
            " because the cost is inside the rate it gave you. IBKR publishes 3 bps and this"
            " account's own year of conversions implied 3.2 bps, and the range spans the two."),
    ("A", "No conversion carries the AutoFX flag, so no rate markup is estimated; the"
          " commission shown is what IBKR reported."),
], ids=["autofx", "manual"])
def test_friction_says_what_the_markup_column_is_in_the_blocks_one_sentence(conn, flag, says):
    """The conversions table's markup column is an estimate between two rates, or
    there is none to estimate, and both surfaces say which in the block's sentence:
    `optjournal friction` prints it whole, as the Costs tab does under its table,
    followed by the range where there is one."""
    from optjournal.costs import broker_costs_data
    from optjournal.render import render_friction

    add_fill(conn, "1", asset="CASH", symbol="EUR.USD", notional=10_000,
             commission=0.0 if flag == "AFx" else -2.00, commission_ccy="EUR", notes=flag)
    data = broker_costs_data(build_costs(conn, scope=FillScope()))
    text = render_friction(data, remedy=None, again="optjournal friction")
    assert f"  note: {says}" in text, text
    assert data["notes"]["markup"] == says

    static = ROOT / "src" / "optjournal" / "static"
    run = subprocess.run([node(), "--input-type=module", "-e",
                          f"import {{S}} from '{(static / 'state.js').as_uri()}';"
                          f"import {{costs}} from '{(static / 'costs-view.js').as_uri()}';"
                          f"S.state={{broker_costs:{json.dumps({**data, 'options': []})},"
                          "fx:{base:'EUR',quotes:[]}};console.log(JSON.stringify(costs()));"],
                         capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert run.returncode == 0, run.stderr
    tab = json.loads(run.stdout)
    note = re.search(r'Currency conversions</h2>.*?<div class="note">(.*?)</div>', tab, re.S)
    friction = data["totals"]["friction"]
    assert " ".join(html.unescape(note[1]).split()) == (
        f"{says} The total sits near €{friction['estimated_low_base']:.2f}–"
        f"€{friction['estimated_high_base']:.2f}." if flag == "AFx" else says)


def test_friction_draws_no_fee_table_when_every_fee_was_refunded(conn):
    """A section whose every line nets to zero has no table, the fees' as the
    withholding's, as on the Costs tab: the count under its heading is all it says
    of them."""
    from optjournal.costs import broker_costs_data
    from optjournal.render import render_friction

    add_cash(conn, "f1", amount=-1.30, description="OPRA NP L1 FOR AUG 2026")
    add_cash(conn, "f2", amount=1.30, description="CANCEL[OPRA NP L1] FOR AUG 2026")
    add_cash(conn, "w1", kind="Withholding Tax", symbol="KO", amount=-3.00)
    add_cash(conn, "w2", kind="Withholding Tax", symbol="KO", amount=3.00)
    lines = render_friction(broker_costs_data(build_costs(conn, scope=FillScope())),
                            remedy=None, again="optjournal friction").splitlines()
    fees, withheld = (lines.index(heading) for heading in (
        "Account-level -- attributable to nothing", "Dividend withholding"))
    unlisted = ('  not listed: {} refunded in full (marked "refunded" under'
                ' `optjournal friction --json`)')
    assert lines[fees + 1:fees + 2] == [unlisted.format("1 charge")], lines
    assert lines[withheld + 1:] == [unlisted.format("1 withholding")], lines
