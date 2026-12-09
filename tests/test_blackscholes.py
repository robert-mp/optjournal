"""Black-Scholes: the identities that must hold, and the refusals that must.

No fixture prices are copied from a textbook. Each test asserts a property the
model itself guarantees (parity, monotonicity, a round trip), so a wrong
formula fails rather than a wrong constant.
"""

from __future__ import annotations

import math

import pytest

from optjournal.blackscholes import (
    RISK_FREE,
    bs_delta,
    bs_price,
    implied_vol,
)


def test_put_call_parity_holds():
    """C - P == S - K*exp(-rT). The single strongest check on the formula, since a
    misplaced discount factor or a swapped d1/d2 breaks it immediately.
    """
    spot, strike, years, vol = 100.0, 95.0, 0.75, 0.35
    call = bs_price(spot, strike, years, vol, "C")
    put = bs_price(spot, strike, years, vol, "P")
    expected = spot - strike * math.exp(-RISK_FREE * years)
    assert call - put == pytest.approx(expected, abs=1e-9)


def test_delta_matches_a_hand_computed_case():
    """S = K = 100, one year, 20% vol, 4% rate, no dividend: d1 = (0.04 + 0.02) / 0.2
    = 0.30, and N(0.30) = 0.6179 from the normal table. The replay tests take their
    expectation from `bs_delta` itself, so N(d2) in place of N(d1) would pass them all.
    """
    assert bs_delta(100, 100, 1.0, 0.2, "C") == pytest.approx(0.6179, abs=1e-4)
    assert bs_delta(100, 100, 1.0, 0.2, "P") == pytest.approx(-0.3821, abs=1e-4)


def test_value_rises_with_volatility():
    """Both rights are long vega. A sign slip inside the normal CDF would still
    produce plausible-looking numbers while inverting this.
    """
    prices = [bs_price(100.0, 100.0, 0.5, vol, "P") for vol in (0.1, 0.2, 0.4, 0.8)]
    assert prices == sorted(prices)
    calls = [bs_price(100.0, 100.0, 0.5, vol, "C") for vol in (0.1, 0.2, 0.4, 0.8)]
    assert calls == sorted(calls)


def test_at_expiry_the_value_is_intrinsic():
    """A journal legitimately holds expired contracts, so asking is not an error."""
    assert bs_price(100.0, 90.0, 0.0, 0.5, "C") == pytest.approx(10.0)
    assert bs_price(100.0, 90.0, 0.0, 0.5, "P") == pytest.approx(0.0)
    assert bs_price(80.0, 90.0, 0.0, 0.5, "P") == pytest.approx(10.0)


def test_implied_vol_round_trips():
    """Price at a known vol, solve it back. Exact to the solver's precision."""
    for vol in (0.12, 0.35, 0.80, 2.5):
        for right in ("P", "C"):
            price = bs_price(100.0, 105.0, 0.4, vol, right)
            assert implied_vol(price, 100.0, 105.0, 0.4, right) == pytest.approx(
                vol, abs=1e-6
            )


def test_implied_vol_solves_deep_out_of_the_money():
    """The population a premium seller's journal is full of, and exactly where
    Newton-Raphson diverges: vega collapses toward zero, so a step divided by it
    runs away. Bisection has to land here.
    """
    price = bs_price(100.0, 55.0, 0.02, 1.4, "P")
    assert implied_vol(price, 100.0, 55.0, 0.02, "P") == pytest.approx(1.4, abs=1e-5)


@pytest.mark.parametrize(
    "price,spot,strike,years,right,why",
    [
        (1.0, 100.0, 130.0, 0.5, "P", "below intrinsic -- a stale or crossed quote"),
        (200.0, 100.0, 100.0, 0.5, "C", "above the no-arbitrage ceiling"),
        (5.0, 100.0, 105.0, 0.0, "P", "expiry today, priced at intrinsic"),
        (5.0, 100.0, 105.0, -0.1, "P", "expiry has passed"),
        (0.0, 100.0, 100.0, 0.5, "P", "a zero price implies no vol"),
        (-1.0, 100.0, 100.0, 0.5, "P", "a negative price is not a price"),
    ],
)
def test_an_unsolvable_price_returns_none(price, spot, strike, years, right, why):
    """None rather than a clamped guess. A gap in the band is honest; a
    fabricated vol is a number the reader would trust.
    """
    assert implied_vol(price, spot, strike, years, right) is None, why

