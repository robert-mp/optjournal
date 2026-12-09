"""Black-Scholes pricing and the implied vol backed out of a market price.

A leaf: pure functions over floats, no journal shapes, no I/O, no dependencies.
``math.erf`` supplies the normal CDF, so this needs neither numpy nor scipy and
the project's runtime dependency rule survives intact.

Its vols come from the option's own market price. The reference implementation
the replay band imitates labels its band ``IV ref: VIX`` (S&P 500 implied vol
applied to a gold ETF) because the underlying is all it has. The journal holds
each contract's own closes, so it asks what vol the market charged for THIS
contract instead of borrowing an index's.

Nothing here feeds the accounting layer. A modelled number is a different kind
of claim from a broker-stated one, and the journal's credibility rests on not
mixing them: `stats.py` never reads this module.
"""

from __future__ import annotations

import math

#: Continuously-compounded risk-free rate, as an ASSUMPTION rather than a
#: measurement. A term structure would be more precise, but the sensitivity is
#: small over the holding periods this journal sees: on a 45-day option a full
#: percentage point of rate error moves the implied vol by well under a vol
#: point.
RISK_FREE = 0.04

#: Dividend yield, likewise assumed, and zero for every underlying. That is
#: right only for an underlying with no dividend yield: for an index, a fund or
#: a stock that has one, zero is wrong and its vols and bands carry an error.
#: The error is small at 0DTE and grows with tenor. A yield per underlying would
#: remove it.
DIVIDEND_YIELD = 0.0

#: Search bracket for the vol solver. The upper bound is deliberately generous:
#: a 0DTE contract minutes from expiry can genuinely imply several hundred
#: percent, and clamping it would silently report a wrong number instead of
#: reporting none.
_VOL_LO, _VOL_HI = 1e-4, 8.0

#: Bisection steps. Sixty halvings of an 8.0 bracket resolve far beyond the
#: precision of the price that seeded it, so this is cheap certainty rather than
#: a tuning knob.
_ITERATIONS = 60


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _d1(spot: float, strike: float, years: float, sigma: float) -> float:
    return (
        math.log(spot / strike) + (RISK_FREE - DIVIDEND_YIELD + 0.5 * sigma * sigma) * years
    ) / (sigma * math.sqrt(years))


def bs_price(spot: float, strike: float, years: float, sigma: float, right: str) -> float:
    """Black-Scholes value of one option, per unit of underlying.

    ``right`` is "P" or "C". At or past expiry, and at zero vol, the value is
    intrinsic -- returned rather than raising, because a journal legitimately
    holds expired contracts and asking for their value is not an error.
    """
    is_put = str(right).upper().startswith("P")
    if years <= 0 or sigma <= 0:
        edge = (strike - spot) if is_put else (spot - strike)
        return max(0.0, edge)
    d1 = _d1(spot, strike, years, sigma)
    d2 = d1 - sigma * math.sqrt(years)
    discount, carry = math.exp(-RISK_FREE * years), math.exp(-DIVIDEND_YIELD * years)
    if is_put:
        return strike * discount * _norm_cdf(-d2) - spot * carry * _norm_cdf(-d1)
    return spot * carry * _norm_cdf(d1) - strike * discount * _norm_cdf(d2)


def bs_delta(spot: float, strike: float, years: float, sigma: float, right: str) -> float:
    """Rate of change of value per unit of underlying, per contract unit.

    Signed by the RIGHT only, not by the position: a call is positive and a put
    negative, and multiplying by a signed quantity is the caller's job. A short
    put therefore ends up positive, which is the whole point of selling one.

    At or past expiry delta is the step function -- fully in or fully out -- which
    is what a held-to-expiry contract actually behaves like on its last day.
    """
    is_put = str(right).upper().startswith("P")
    if years <= 0 or sigma <= 0:
        if is_put:
            return -1.0 if spot < strike else 0.0
        return 1.0 if spot > strike else 0.0
    d1 = _d1(spot, strike, years, sigma)
    carry = math.exp(-DIVIDEND_YIELD * years)
    return -carry * _norm_cdf(-d1) if is_put else carry * _norm_cdf(d1)


def implied_vol(
    price: float, spot: float, strike: float, years: float, right: str,
) -> float | None:
    """The vol that reprices ``price``, or None when no vol can.

    Bisection rather than Newton-Raphson: vega collapses toward zero for deep
    out-of-the-money and near-expiry contracts, which is exactly the population
    a premium seller's journal is full of, and a Newton step divided by a
    near-zero vega diverges. Bisection cannot -- it is slower and it always
    lands.

    None is returned rather than a clamped guess whenever the price sits outside
    what ANY vol can produce: below intrinsic (a stale or crossed quote), above
    the no-arbitrage ceiling, or at an expiry that has passed. A gap in the band
    is honest; a fabricated vol is not.
    """
    if price <= 0 or spot <= 0 or strike <= 0 or years <= 0:
        return None
    low = bs_price(spot, strike, years, _VOL_LO, right)
    high = bs_price(spot, strike, years, _VOL_HI, right)
    if not (low <= price <= high):
        return None
    lo, hi = _VOL_LO, _VOL_HI
    for _ in range(_ITERATIONS):
        mid = 0.5 * (lo + hi)
        if bs_price(spot, strike, years, mid, right) < price:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)
