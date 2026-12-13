"""A synthetic Flex statement, the demo journal's, for exercising paths a real
account's statements need not reach.

What the demo holds is decided here, in `_script`, each entry labelled with the
case it reaches: round trips won and lost, an expiry, an assignment, a spread, a
roll, a 0DTE trade, a credited multi-fill order and the rest. Any other account
of what the demo holds is a copy of this one.

It is generated rather than checked in as a file so the arithmetic is derived,
not transcribed: cost, netCash and tradeMoney are computed from quantity, price
and rate exactly as IBKR computes them, and each fill's realised P&L from the
fills before it, FIFO (`_realised`), which is what makes it usable as an oracle
instead of merely as something that parses.

Deliberately obvious as a fake: account `U0000000` and query name
`optjournal-demo`. `demo.assert_not_real` refuses to write it beside a real
statement or into a real journal, because the archive is the provenance root for
every report and costs IBKR requests to rebuild.
"""

from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

#: Marks the output unmistakably: `optjournal demo` reports the query name.
QUERY_NAME = "optjournal-demo"
DEMO_ACCOUNT = "U0000000"
BASE_CURRENCY = "EUR"

#: Fourteen months, spanning two calendar years so the Annual view has
#: something to compare. Ends mid-period so positions are still open.
FROM_DATE = date(2025, 1, 2)
TO_DATE = date(2026, 2, 27)


def is_demo(accounts: Collection[str]) -> bool:
    """Whether a journal holding statements for `accounts` is the demo: it holds
    this statement's. A fact of the data, so whoever serves or runs a journal
    tells the demo apart the same way."""
    return DEMO_ACCOUNT in accounts


#: Why the demo journal's IBKR jobs do not run, as every surface says it.
DEMO_REFUSAL = ("the demo journal never reaches IBKR: its statements are synthetic, "
                "and the Flex token is your real journal's.")


#: One rate per calendar month, drifting. A constant rate would hide a native
#: amount read as though it were already base currency.
_FX = {
    (2025, 1): "0.9682", (2025, 2): "0.9601", (2025, 3): "0.9245",
    (2025, 4): "0.8811", (2025, 5): "0.8842", (2025, 6): "0.8776",
    (2025, 7): "0.8534", (2025, 8): "0.8607", (2025, 9): "0.8519",
    (2025, 10): "0.8622", (2025, 11): "0.8648", (2025, 12): "0.8503",
    (2026, 1): "0.8721", (2026, 2): "0.8790",
}

MULTIPLIER = Decimal("100")
#: IBKR US options, tiered: USD 0.65 per contract, USD 1.00 minimum per order.
PER_CONTRACT = Decimal("0.65")
ORDER_MINIMUM = Decimal("1.00")


def fx_for(day: date) -> Decimal:
    return Decimal(_FX[(day.year, day.month)])


def _occ(underlying: str, expiry: date, put_call: str, strike: Decimal) -> str:
    """An OCC-21 symbol, the format IBKR reports for options."""
    root = f"{underlying:<6}"
    cents = int(strike * 1000)
    return f"{root}{expiry:%y%m%d}{put_call}{cents:08d}"


@dataclass(slots=True)
class Leg:
    """One contract's worth of a single order."""

    underlying: str
    expiry: date | None
    put_call: str
    strike: Decimal | None
    quantity: int          #: signed; negative is short
    price: Decimal
    open_close: str        #: "O" or "C", and "" for a currency conversion
    notes: str = ""
    #: "OPT", "STK" or "CASH". Non-options have no expiry, put/call or strike
    #: and trade at multiplier 1.
    asset: str = "OPT"
    #: Instrument and commission currency. Cash conversions in the base
    #: currency use EUR; exchange-listed demo instruments use USD.
    currency: str = "USD"
    #: Explicit commission for rows whose economics are not option contracts,
    #: and for an expiry, which IBKR charges nothing for. None applies the
    #: option order minimum model above.
    commission: Decimal | None = None
    #: Split this leg across several fills. Exercises the per-order commission
    #: minimum being charged once and adjusted across fills, which is how a
    #: commission *credit* arises.
    fills: tuple[int, ...] = ()


@dataclass(slots=True)
class Order:
    """One `ibOrderID`. More than one leg is what makes a spread."""

    day: date
    legs: list[Leg]
    label: str = ""
    time: str = "143005"


@dataclass(slots=True)
class Position:
    """A row of the closing OpenPositions snapshot. Its cost basis is what its
    open lots cost (`_position_elements`), unless no fill opened it."""

    underlying: str
    expiry: date | None
    put_call: str
    strike: Decimal | None
    quantity: int
    mark: Decimal
    asset: str = "OPT"
    #: The basis of a contract with no opening fill anywhere in the period, the
    #: case `position_snapshots` is the only source for; None for every other.
    cost_basis: Decimal | None = None


@dataclass(slots=True)
class Cash:
    day: date
    type: str
    description: str
    amount: Decimal
    currency: str = "USD"
    symbol: str = ""


def commission_for(quantity: int, fills: tuple[int, ...] = ()) -> list[Decimal]:
    """Per-fill commission for one leg, honouring the per-order minimum.

    Modelled on what IBKR's statements do: each fill is charged provisionally
    as though it were its own order -- so the minimum binds on each -- and the
    final fill is trued up to the real order total. When the provisional
    charges over-collect, that true-up is a *credit*: a positive
    `ibCommission`.

    That credit is the whole reason commission must be summed signed rather
    than per-fill absolute, so the demo data has to contain one.
    """
    total = max(abs(Decimal(quantity)) * PER_CONTRACT, ORDER_MINIMUM)
    if not fills:
        return [-total]
    provisional = [
        max(abs(Decimal(q)) * PER_CONTRACT, ORDER_MINIMUM) for q in fills[:-1]
    ]
    return [-p for p in provisional] + [-(total - sum(provisional))]


def _script() -> tuple[list[Order], list[Position], list[Cash]]:
    """The script. Each entry exists to reach a specific code path."""
    orders: list[Order] = []

    def d(y: int, m: int, day: int) -> date:
        return date(y, m, day)

    # 1. A winning round trip: short put sold for 6.40, bought back at 1.85.
    exp = d(2025, 2, 21)
    orders.append(Order(d(2025, 1, 14), label="win: short put", legs=[
        Leg("NVDA", exp, "P", Decimal("120"), -2, Decimal("6.40"), "O"),
    ]))
    orders.append(Order(d(2025, 2, 10), label="win: closed", legs=[
        Leg("NVDA", exp, "P", Decimal("120"), 2, Decimal("1.85"), "C"),
    ]))

    # 2. A losing round trip, so Avg Loss and Win Rate have both sides.
    exp = d(2025, 4, 17)
    orders.append(Order(d(2025, 3, 5), label="loss: long call", legs=[
        Leg("SPY", exp, "C", Decimal("580"), 1, Decimal("9.10"), "O"),
    ]))
    orders.append(Order(d(2025, 4, 14), label="loss: closed", legs=[
        Leg("SPY", exp, "C", Decimal("580"), -1, Decimal("2.05"), "C"),
    ]))

    # 3. Expiry. Closing quantity at zero price, note Ep -> disposition EXPIRED.
    exp = d(2025, 6, 20)
    orders.append(Order(d(2025, 5, 12), label="expiry: opened", legs=[
        Leg("NVDA", exp, "P", Decimal("105"), -3, Decimal("2.10"), "O"),
    ]))
    orders.append(Order(d(2025, 6, 20), label="expiry: worthless", time="160000",
                        legs=[
        Leg("NVDA", exp, "P", Decimal("105"), 3, Decimal("0"), "C", notes="Ep",
            commission=Decimal("0")),
    ]))

    # 4. Assignment, note A -> disposition ASSIGNED.
    exp = d(2025, 8, 15)
    orders.append(Order(d(2025, 7, 9), label="assignment: opened", legs=[
        Leg("NVDA", exp, "P", Decimal("112"), -1, Decimal("3.35"), "O"),
    ]))
    orders.append(Order(d(2025, 8, 15), label="assignment", time="160000", legs=[
        Leg("NVDA", exp, "P", Decimal("112"), 1, Decimal("0"), "C", notes="A"),
    ]))

    # 5. A vertical spread: two legs, one order, so `trade_orders` counts two
    #    legs under one order id.
    exp = d(2025, 10, 17)
    orders.append(Order(d(2025, 9, 8), label="spread: put credit vertical", legs=[
        Leg("NVDA", exp, "P", Decimal("170"), -4, Decimal("4.55"), "O"),
        Leg("NVDA", exp, "P", Decimal("160"), 4, Decimal("2.10"), "O"),
    ]))
    orders.append(Order(d(2025, 10, 13), label="spread: closed", legs=[
        Leg("NVDA", exp, "P", Decimal("170"), 4, Decimal("1.20"), "C"),
        Leg("NVDA", exp, "P", Decimal("160"), -4, Decimal("0.40"), "C"),
    ]))

    # 6. A roll: close the near expiry and open the next in one order.
    near, far = d(2025, 11, 21), d(2025, 12, 19)
    orders.append(Order(d(2025, 10, 20), label="roll: original", legs=[
        Leg("SPY", near, "P", Decimal("560"), -2, Decimal("5.80"), "O"),
    ]))
    orders.append(Order(d(2025, 11, 17), label="roll: out to December", legs=[
        Leg("SPY", near, "P", Decimal("560"), 2, Decimal("2.40"), "C"),
        Leg("SPY", far, "P", Decimal("555"), -2, Decimal("6.15"), "O"),
    ]))
    orders.append(Order(d(2025, 12, 19), label="roll: expired worthless",
                        time="160000", legs=[
        Leg("SPY", far, "P", Decimal("555"), 2, Decimal("0"), "C", notes="Ep",
            commission=Decimal("0")),
    ]))

    # 7. A 0DTE round trip: opened and closed on expiry day.
    #    The strike is OTM against the REAL SPY series this journal charts (692
    #    on 2026-01-16), not against a round number: in the money, the 1.95 sale
    #    would be below intrinsic, which no volatility can produce, so the vol
    #    solve would refuse it and the band, the delta and the modelled P&L would
    #    be absent. 3.4 points OTM implies 46% at the sale rising to 69% at the
    #    buyback, which is the shape a 0DTE call really does trade at.
    same = d(2026, 1, 16)
    orders.append(Order(same, label="0DTE: opened", time="100200", legs=[
        Leg("SPY", same, "C", Decimal("695"), -3, Decimal("1.95"), "O"),
    ]))
    orders.append(Order(same, label="0DTE: closed", time="153000", legs=[
        Leg("SPY", same, "C", Decimal("695"), 3, Decimal("0.35"), "C"),
    ]))

    # 8. A multi-fill order, which is what produces a commission credit.
    exp = d(2026, 3, 20)
    orders.append(Order(d(2026, 1, 27), label="multi-fill, credited commission",
                        legs=[
        Leg("NVDA", exp, "P", Decimal("140"), -5, Decimal("5.05"), "O",
            fills=(-1, -1, -1, -1, -1)),
    ]))

    # 9. A PARTIAL close, still open at period end. Sold 3, bought back 1:
    #    IBKR realises the 1-lot on that fill, so Net P&L and the Calendar
    #    count it that day, while the scoreboard waits for the contract to be
    #    flat. Every other scripted round trip closes fully, so without this
    #    one the money and the outcomes agree everywhere and the distinction
    #    is untested.
    exp = d(2026, 4, 17)
    orders.append(Order(d(2026, 1, 8), label="partial: sold 3", legs=[
        Leg("SPY", exp, "P", Decimal("590"), -3, Decimal("7.20"), "O"),
    ]))
    orders.append(Order(d(2026, 2, 11), label="partial: bought back 1 of 3",
                        legs=[
        Leg("SPY", exp, "P", Decimal("590"), 1, Decimal("3.10"), "C"),
    ]))

    # 10. A stock round trip and a stock buy-and-hold, so the Equities view
    #     has both an outcome and an open position.
    orders.append(Order(d(2025, 4, 8), label="stock: bought 20", legs=[
        Leg("NVDA", None, "", None, 20, Decimal("94.30"), "O", asset="STK"),
    ]))
    orders.append(Order(d(2025, 9, 16), label="stock: sold 20", legs=[
        Leg("NVDA", None, "", None, -20, Decimal("176.50"), "C", asset="STK"),
    ]))
    orders.append(Order(d(2025, 11, 4), label="stock: buy and hold", legs=[
        Leg("SPY", None, "", None, 6, Decimal("571.40"), "O", asset="STK"),
    ]))

    # 11. Currency conversions, one automatic and one manual. The distinction
    # is load-bearing: AutoFX has no stated commission and carries an estimated
    # spread, while a manual conversion carries the commission IBKR charged.
    orders.append(Order(d(2025, 7, 2), label="autofx conversion", legs=[
        Leg("USD.EUR", None, "", None, 1000, Decimal("0.90"), "",
            notes="AFx", asset="CASH", currency="EUR", commission=Decimal("0")),
    ]))
    orders.append(Order(d(2025, 7, 3), label="manual fx conversion", legs=[
        Leg("USD.EUR", None, "", None, -500, Decimal("0.92"), "",
            asset="CASH", currency="EUR", commission=Decimal("-2")),
    ]))

    # Still open at period end. The second has no opening fill in the
    # period at all, so its basis exists only in the snapshot.
    #
    # The long call's strike is OTM against the real SPY series for the same
    # reason as the 0DTE above, and it matters more here: a snapshot-only
    # contract has no fills to fall back on, so bars are the ONLY thing that can
    # price it. At 740 the mark implies 18%, which is ordinary for SPY.
    exp = d(2026, 3, 20)
    positions = [
        Position("NVDA", exp, "P", Decimal("140"), -5, Decimal("3.80")),
        Position("SPY", d(2026, 6, 18), "C", Decimal("740"), 2, Decimal("11.40"),
                 cost_basis=Decimal("3980.00")),
        Position("SPY", d(2026, 4, 17), "P", Decimal("590"), -2, Decimal("4.05")),
        Position("SPY", None, "", None, 6, Decimal("612.80"), asset="STK"),
    ]

    cash: list[Cash] = []
    day = FROM_DATE.replace(day=5)
    while day <= TO_DATE:
        cash.append(Cash(day, "Other Fees",
                         f"OPRA NP L1 FOR {day:%b %Y}".upper(), Decimal("-1.50")))
        day = (day.replace(day=28) + timedelta(days=8)).replace(day=5)
    cash += [
        Cash(d(2025, 6, 12), "Dividends", "NVDA CASH DIVIDEND USD 0.01 PER SHARE",
             Decimal("4.00"), symbol="NVDA"),
        Cash(d(2025, 6, 12), "Withholding Tax", "NVDA CASH DIVIDEND - US TAX",
             Decimal("-0.60"), symbol="NVDA"),
        Cash(d(2025, 3, 6), "Other Fees", "EUR CUSTODY FEE FOR FEB 2026",
             Decimal("-0.02"), currency="EUR"),
    ]
    return orders, positions, cash


# --------------------------------------------------------------------- rendering

#: Every attribute IBKR emits on a Trade, copied from a real element, so the
#: synthetic one is read exactly as a real one is rather than as a lenient subset.
_TRADE_TEMPLATE: dict[str, str] = {
    "accountId": DEMO_ACCOUNT, "acctAlias": "", "currency": "USD",
    "assetCategory": "OPT", "subCategory": "", "symbol": "", "description": "",
    "conid": "", "securityID": "", "securityIDType": "", "cusip": "", "isin": "",
    "figi": "", "listingExchange": "CBOE", "underlyingConid": "",
    "underlyingSymbol": "", "underlyingSecurityID": "",
    "underlyingListingExchange": "NASDAQ", "issuer": "", "issuerCountryCode": "",
    "multiplier": "100", "strike": "", "expiry": "", "putCall": "",
    "principalAdjustFactor": "", "reportDate": "", "tradeDate": "",
    "dateTime": "", "settleDateTarget": "",
    "transactionType": "ExchTrade", "exchange": "CBOE", "quantity": "",
    "tradePrice": "", "tradeMoney": "", "proceeds": "", "taxes": "0",
    "ibCommission": "", "ibCommissionCurrency": "USD", "netCash": "",
    "closePrice": "", "openCloseIndicator": "", "notes": "", "cost": "",
    "fifoPnlRealized": "0", "mtmPnl": "0", "origTradePrice": "0",
    "origTradeDate": "", "origTradeID": "", "origOrderID": "0",
    "clearingFirmID": "", "transactionID": "", "buySell": "",
    "ibOrderID": "", "ibExecID": "", "brokerageOrderID": "", "orderReference": "",
    "volatilityOrderLink": "", "exchOrderId": "N/A", "extExecID": "",
    "orderTime": "", "openDateTime": "", "holdingPeriodDateTime": "",
    "whenRealized": "", "whenReopened": "", "levelOfDetail": "EXECUTION",
    "changeInPrice": "0", "changeInQuantity": "0", "orderType": "LMT",
    "traderID": "", "isAPIOrder": "N", "accruedInt": "0", "serialNumber": "",
    "deliveryType": "", "commodityType": "", "fineness": "0.0", "weight": "0.0",
    "tradeID": "", "fxRateToBase": "", "relatedTradeID": "",
    "relatedTransactionID": "", "origTransactionID": "0", "positionActionID": "",
    "initialInvestment": "", "model": "", "requestID": "", "rtn": "",
}


def _conid(symbol: str) -> str:
    """A stable synthetic conid.

    Uses a content hash rather than `hash()`, which Python randomises per
    process: conids would then differ between runs, so re-ingesting the demo
    would create a second set of contracts instead of being idempotent.
    """
    digest = hashlib.sha1(symbol.encode()).hexdigest()[:8]
    return str(900_000_000 + int(digest, 16) % 90_000_000)


UNDERLYING_CONID = {"NVDA": "4815747", "SPY": "756733"}


def _q(v: Decimal | int | str) -> str:
    """Render a number the way IBKR does: plain, no exponent, no padding."""
    if isinstance(v, Decimal):
        v = v.normalize()
        return format(v, "f")
    return str(v)


def _instrument(contract: Leg | Position) -> dict[str, str]:
    """What names one contract, alike on its trades, its position and its security.

    A stock or a currency pair is its own symbol at multiplier 1, and a pair lists
    on no exchange; an option is an OCC symbol on its underlying.
    """
    stock = contract.asset == "STK"
    if contract.asset != "OPT":
        name = contract.underlying
        # Real statements carry the ticker itself on a stock row.
        return {
            "assetCategory": contract.asset, "subCategory": "COMMON" if stock else "",
            "symbol": name, "description": name, "conid": _conid(name),
            "underlyingConid": "", "underlyingSymbol": name if stock else "",
            "listingExchange": "NASDAQ" if stock else "", "multiplier": "1",
            "strike": "", "expiry": "", "putCall": "",
        }
    underlying, expiry, right, strike = (
        contract.underlying, contract.expiry, contract.put_call, contract.strike)
    assert expiry is not None and strike is not None
    symbol = _occ(underlying, expiry, right, strike)
    return {
        "assetCategory": "OPT", "subCategory": right, "symbol": symbol,
        "description": f"{underlying} {expiry:%d%b%y} {_q(strike)} {right}".upper(),
        "conid": _conid(symbol), "underlyingConid": UNDERLYING_CONID[underlying],
        "underlyingSymbol": underlying, "listingExchange": "CBOE",
        "multiplier": _q(MULTIPLIER), "strike": _q(strike),
        "expiry": f"{expiry:%Y%m%d}", "putCall": right,
    }


def _realised(lots: list[tuple[Decimal, Decimal]], qty: Decimal, cash: Decimal) -> Decimal:
    """What a fill of `qty` for `cash` (its netCash) realises against its
    contract's open `lots`, each (quantity, netCash), oldest first, which it
    leaves as the fill does: FIFO, each side's cash shared by quantity, so both
    legs' commission is in it, as IBKR's `fifoPnlRealized` is."""
    realised, left = Decimal("0"), qty
    while left and lots and (lots[0][0] > 0) != (left > 0):
        held, held_cash = lots.pop(0)
        take = min(abs(left), abs(held))
        realised += held_cash * take / abs(held) + cash * take / abs(qty)
        if take < abs(held):
            lots.insert(0, (held - take.copy_sign(held),
                            held_cash * (abs(held) - take) / abs(held)))
        left -= take.copy_sign(left)
    if left:
        lots.append((left, cash * abs(left) / abs(qty)))
    return realised


#: Each contract's open lots, by conid, as `_realised` keeps them.
Lots = dict[str, list[tuple[Decimal, Decimal]]]


def _trade_elements(orders: list[Order]) -> tuple[list[dict[str, str]], Lots]:
    """Expand the script into one attribute dict per fill, and the lots the fills
    leave open."""
    out: list[dict[str, str]] = []
    seq = 0
    lots: Lots = {}
    for order_no, order in enumerate(orders, start=1):
        order_id = str(1_100_000_000 + order_no * 137)
        for leg in order.legs:
            instrument = _instrument(leg)
            rate = Decimal("1") if leg.currency == BASE_CURRENCY else fx_for(order.day)
            mult = Decimal(instrument["multiplier"])
            splits = leg.fills or (leg.quantity,)
            if leg.commission is None:
                comms = commission_for(leg.quantity, leg.fills)
            else:
                assert not leg.fills, "an explicit commission is one fill"
                comms = [leg.commission]
            for i, (qty, comm) in enumerate(zip(splits, comms, strict=True)):
                seq += 1
                proceeds = -Decimal(qty) * leg.price * mult
                money = Decimal(qty) * leg.price * mult
                # A currency conversion opens and closes nothing.
                realized = (Decimal("0") if leg.asset == "CASH" else _realised(
                    lots.setdefault(instrument["conid"], []), Decimal(qty), proceeds + comm))
                a = dict(_TRADE_TEMPLATE)
                a.update(
                    instrument,
                    currency=leg.currency,
                    reportDate=f"{order.day:%Y%m%d}", tradeDate=f"{order.day:%Y%m%d}",
                    dateTime=f"{order.day:%Y%m%d};{order.time}",
                    orderTime=f"{order.day:%Y%m%d};{order.time}",
                    settleDateTarget=f"{order.day + timedelta(days=1):%Y%m%d}",
                    quantity=_q(qty), tradePrice=_q(leg.price),
                    tradeMoney=_q(money), proceeds=_q(proceeds),
                    ibCommission=_q(comm), netCash=_q(proceeds + comm),
                    ibCommissionCurrency=leg.currency,
                    cost=_q(-(proceeds + comm)),
                    closePrice=_q(leg.price), openCloseIndicator=leg.open_close,
                    notes=leg.notes, fifoPnlRealized=_q(realized),
                    buySell="BUY" if qty > 0 else "SELL",
                    exchange={"CASH": "IDEALFX", "STK": "NASDAQ"}.get(leg.asset, "CBOE"),
                    ibOrderID=order_id,
                    tradeID=str(1_500_000_000 + seq),
                    transactionID=str(6_300_000_000 + seq),
                    ibExecID=f"0000{seq:04d}.demo.01.01",
                    brokerageOrderID=f"demo.{order_id}.{i}",
                    extExecID=str(2_000_000 + seq),
                    fxRateToBase=_q(rate),
                )
                out.append(a)
    return out, lots


def _position_elements(positions: list[Position], lots: Lots) -> list[dict[str, str]]:
    rate = fx_for(TO_DATE)
    out = []
    for p in positions:
        instrument = _instrument(p)
        held = lots.get(instrument["conid"])
        if held:
            assert sum(q for q, _ in held) == p.quantity, f"{instrument['symbol']}'s fills"
            # IBKR's costBasisMoney: what the open lots cost, their commission in it.
            basis = -sum(cash for _, cash in held)
        else:
            assert p.cost_basis is not None, f"{instrument['symbol']} has no fills"
            basis = p.cost_basis
        mult = Decimal(instrument["multiplier"])
        value = Decimal(p.quantity) * p.mark * mult
        out.append({
            "accountId": DEMO_ACCOUNT, "acctAlias": "", "currency": "USD",
            "fxRateToBase": _q(rate), **instrument,
            "securityID": "", "securityIDType": "", "cusip": "", "isin": "", "figi": "",
            "underlyingSecurityID": "",
            "underlyingListingExchange": "NASDAQ" if p.asset == "OPT" else "",
            "issuer": "",
            "reportDate": f"{TO_DATE:%Y%m%d}", "position": _q(p.quantity),
            "markPrice": _q(p.mark), "positionValue": _q(value),
            "openPrice": _q(basis / Decimal(p.quantity) / mult),
            "costBasisPrice": _q(abs(basis / Decimal(p.quantity) / mult)),
            "costBasisMoney": _q(basis),
            "percentOfNAV": "", "fifoPnlUnrealized": _q(value - basis),
            "side": "Short" if p.quantity < 0 else "Long",
            "levelOfDetail": "SUMMARY",
            "openDateTime": f"{FROM_DATE:%Y%m%d};143005" if held else "",
            "holdingPeriodDateTime": "", "code": "", "originatingOrderID": "",
            "originatingTransactionID": "", "accruedInt": "",
        })
    return out


def _cash_elements(cash: list[Cash]) -> list[dict[str, str]]:
    out = []
    for i, c in enumerate(cash, start=1):
        rate = Decimal("1") if c.currency == BASE_CURRENCY else fx_for(c.day)
        out.append({
            "accountId": DEMO_ACCOUNT, "acctAlias": "", "currency": c.currency,
            "fxRateToBase": _q(rate),
            "assetCategory": "OPT" if c.symbol else "",
            "symbol": c.symbol, "description": c.description,
            "conid": "", "securityID": "", "securityIDType": "", "cusip": "",
            "isin": "", "figi": "", "listingExchange": "",
            "underlyingConid": "", "underlyingSymbol": "",
            "issuer": "", "multiplier": "0", "strike": "", "expiry": "",
            "putCall": "", "principalAdjustFactor": "",
            "dateTime": f"{c.day:%Y%m%d};000000",
            "settleDate": f"{c.day:%Y%m%d}",
            "amount": _q(c.amount), "type": c.type,
            "tradeID": "", "code": "", "transactionID": str(7_100_000 + i),
            "reportDate": f"{c.day:%Y%m%d}", "clientReference": "",
            "actionID": "", "levelOfDetail": "DETAIL",
        })
    return out


def _security_elements(orders: list[Order], positions: list[Position]) -> list[dict[str, str]]:
    seen: dict[str, dict[str, str]] = {}
    for leg in (leg for order in orders for leg in order.legs if leg.asset != "CASH"):
        instrument = _instrument(leg)
        seen.setdefault(instrument["conid"], {
            **instrument, "securityID": "", "securityIDType": "", "cusip": "",
            "isin": "", "figi": "", "underlyingSecurityID": "",
            "underlyingListingExchange": "NASDAQ" if leg.asset == "OPT" else "",
            "maturity": "", "issueDate": "", "issuer": "",
            "currency": leg.currency, "settlementPolicyMethod": "",
        })
    for p in positions:
        instrument = _instrument(p)
        seen.setdefault(instrument["conid"], dict(instrument, currency="USD"))
    return list(seen.values())


def build_demo_statement() -> str:
    """The synthetic statement, as XML text."""
    orders, positions, cash = _script()
    trades, lots = _trade_elements(orders)
    pos = _position_elements(positions, lots)

    root = ET.Element("FlexQueryResponse", queryName=QUERY_NAME, type="AF")
    stmts = ET.SubElement(root, "FlexStatements", count="1")
    st = ET.SubElement(stmts, "FlexStatement",
                       accountId=DEMO_ACCOUNT,
                       fromDate=f"{FROM_DATE:%Y%m%d}", toDate=f"{TO_DATE:%Y%m%d}",
                       period="", whenGenerated=f"{TO_DATE:%Y%m%d};060000")
    ET.SubElement(st, "AccountInformation", accountId=DEMO_ACCOUNT,
                  acctAlias="", currency=BASE_CURRENCY, name="DEMO ACCOUNT",
                  accountType="Individual", ibEntity="IBIE",
                  dateOpened=f"{FROM_DATE:%Y%m%d}")

    for tag, container, rows in (
        ("EquitySummaryByReportDateInBase", "EquitySummaryInBase",
         _equity_summary_elements(pos)),
        ("OpenPosition", "OpenPositions", pos),
        ("Trade", "Trades", trades),
        ("CashTransaction", "CashTransactions", _cash_elements(cash)),
        ("SecurityInfo", "SecuritiesInfo", _security_elements(orders, positions)),
    ):
        parent = ET.SubElement(st, container)
        for row in rows:
            ET.SubElement(parent, tag, attrib=row)
    for empty in ("CorporateActions", "Transfers"):
        ET.SubElement(st, empty)

    ET.indent(root, space=" ")
    return ET.tostring(root, encoding="unicode", xml_declaration=True) + "\n"


#: Each month end's Net Asset Value before the snapshot's (`_SNAPSHOT_CASH`), in
#: base currency, for the EquitySummaryInBase section: (cash, stock, options).
#: Total is their sum by construction, which is asserted in tests -- so a bug in
#: emission or parsing surfaces as a broken identity rather than a quietly wrong
#: percentage.
_NAV: dict[tuple[int, int], tuple[str, str, str]] = {
    (2025, 1): ("38400.00", "1780.20", "1214.60"),
    (2025, 2): ("39655.10", "1800.00", "-380.00"),
    (2025, 3): ("38720.45", "1855.10", "890.30"),
    (2025, 4): ("38210.80", "1902.40", "310.00"),
    (2025, 5): ("38830.15", "1940.00", "605.10"),
    (2025, 6): ("39480.20", "1988.60", "-120.40"),
    (2025, 7): ("39760.65", "2011.90", "290.75"),
    (2025, 8): ("40095.30", "2064.20", "150.00"),
    (2025, 9): ("41530.85", "310.40", "-980.20"),
    (2025, 10): ("42410.10", "324.75", "410.60"),
    (2025, 11): ("42980.55", "3510.20", "-830.45"),
    (2025, 12): ("44205.40", "3595.85", "220.10"),
    (2026, 1): ("44880.25", "3640.10", "1105.30"),
}

#: The cash on the snapshot's month end. Its stock and options are the snapshot's
#: rows in base, so the rows and the cash add up to its net liquidation, as a
#: statement's do and the allocation reads them.
_SNAPSHOT_CASH = "45310.70"


def _month_end(year: int, month: int) -> date:
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    return min(nxt - timedelta(days=1), TO_DATE)


def _equity_summary_elements(snapshot: list[dict[str, str]]) -> list[dict[str, str]]:
    """One NAV row per month end, base currency, the last valued from the
    `snapshot`'s rows.

    The stock figure is deliberately emitted as a `stockLong`/`stockShort`
    split rather than a single `stock` attribute: IBKR emits both shapes,
    and the split is the one `statement._combined` adds up -- so the demo
    exercises it through the real pipeline instead of a fixture.
    """
    held = {category: sum((Decimal(row["positionValue"]) * Decimal(row["fxRateToBase"])
                           for row in snapshot if row["assetCategory"] == category),
                          Decimal("0"))
            for category in ("STK", "OPT")}
    navs = {month: tuple(map(Decimal, figures)) for month, figures in _NAV.items()}
    navs[TO_DATE.year, TO_DATE.month] = (Decimal(_SNAPSHOT_CASH), held["STK"], held["OPT"])
    out = []
    for (year, month), (cash_d, stock_d, options_d) in sorted(navs.items()):
        day = _month_end(year, month)
        short = min(stock_d, Decimal("0"))
        out.append({
            "accountId": DEMO_ACCOUNT, "acctAlias": "", "currency": BASE_CURRENCY,
            "reportDate": f"{day:%Y%m%d}",
            "cash": _q(cash_d),
            "stockLong": _q(stock_d - short), "stockShort": _q(short),
            "options": _q(options_d),
            "total": _q(cash_d + stock_d + options_d),
        })
    return out
