"""Same-session fills priced where a Trade Confirmation is silent.

A confirm carries no FX rate and no realised P&L, so the journal supplies both
until the next Activity Statement replaces them with IBKR's own: each
currency's live rate into the base, asked once per confirm before the unit that
stores it opens (`live_rates`, through `marketdata.fx_quote`), and each
same-session close's P&L, replayed from the fills on record by the lot-matching
rule IBKR books (`fifo_realized`). `ingest` stores what this decides and marks it
on the row.

THIS IS A DEPARTURE FROM A RULE THIS PROJECT OTHERWISE HOLDS: every figure the
accounting layers report is broker-stated, with modelled numbers quarantined so
none can reach a headline.
An estimate does reach them, because the owner chose same-session P&L over a
strictly broker-stated one. The estimate is therefore RECORDED rather than
hidden: `trades.fx_rate_estimated` and `trades.pnl_estimated` mark the row, and
the page labels it.
The one other departure is the AutoFX markup, which `costs.Friction` keeps apart
from every billed charge as a range and which reaches the Costs headline
through `headline_base`.
"""

from __future__ import annotations

import logging
import sqlite3
from collections import deque
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from optjournal import ibkr
from optjournal.ingest import (
    IngestResult,
    LedgerFill,
    store_confirms,
    store_realized,
    unpriced_closes,
)
from optjournal.marketdata import Quote
from optjournal.net import FetchError
from optjournal.statement import read_reply

log = logging.getLogger(__name__)


def live_rates(path: Path, base: str,
               quote: Callable[[str, str], Quote]) -> dict[str, float | None]:
    """Each currency the confirm at `path` charges in, its live rate into `base`,
    or None where `quote` gives none.

    Asked before the unit that stores the confirm opens (`ingest_confirms`): a
    unit holds the journal's write lock, and a fetch inside it would hold every
    other writer out for as long as the feed takes to answer.

    ONE FETCH PER CURRENCY, not per fill: a session with fourteen USD fills must
    not make fourteen identical HTTP requests, and a rate that moved between the
    first and the last would also store fills converted at different rates for the
    same minute. Asked per confirm rather than kept, so a long-running server
    re-reads the rate on the next poll instead of holding one from the open. On
    this account the live rate read 0.8795 against the 0.87228 IBKR stated for a
    fill three sessions earlier.

    A rate that cannot be fetched is logged rather than raised, because it must not
    cost you the fill: the confirm states the fill's native figures, and only the
    base ones wait for the next statement.
    """
    stmt = read_reply(path.read_bytes(), expect=ibkr.CONFIRM, source=path.name)
    currencies = {fill.currency for block in stmt.blocks for fill in block.fills} - {base}
    return {currency: _rate(quote, currency, base) for currency in sorted(currencies)}


def _rate(quote: Callable[[str, str], Quote], currency: str, base: str) -> float | None:
    try:
        price = quote(currency, base).price
    except FetchError as exc:
        log.warning("no live %s rate into %s (%s)", currency, base, exc)
        return None
    if price is None or price <= 0:
        log.warning("the live %s rate into %s came back empty", currency, base)
        return None
    return float(price)


def ingest_confirms(
    conn: sqlite3.Connection,
    path: Path,
    *,
    base: str,
    rates: Mapping[str, float | None],
) -> IngestResult:
    """Ingest one archived Trade Confirmation payload, each fill converted into
    `base` at the rate `rates` holds for its currency (`live_rates`), then every
    same-session close IBKR has not priced, priced from the fills on record.
    Safe to call repeatedly, in a unit of its own, as `ingest.ingest_file` is.

    The base is the one the journal's statements state, because a confirm has no
    AccountInformation section to state its own, so a journal with no statement
    yet cannot take one: its callers say so before they spend a request on it. A
    close the replay cannot price stays without a P&L, and the page says it has
    none yet.
    """
    result = store_confirms(conn, path, base, rates)
    store_realized(conn, {trade_id: native
                          for trade_id, ledger in unpriced_closes(conn).items()
                          if (native := fifo_realized(ledger, trade_id)) is not None})
    return result


def fifo_realized(fills: Iterable[LedgerFill], trade_id: str) -> float | None:
    """The native P&L IBKR books on one closing fill, replayed from the fills.

    `fills` are one contract's fills in one account, oldest first. A fill's cash
    is spread evenly over its units, and each unit that closes realises its own
    cash plus that of the oldest open unit it matches. So both sides' commissions
    are inside the figure, as they are inside IBKR's `fifoPnlRealized`. Hand-built
    ledgers in test_confirms.py pin the rule, and only a run over the real archive
    (`OPTJOURNAL_LIVE=1`) holds it to IBKR's own figures.

    Units left over after matching open a lot, except on a plain close (`C`
    without `O`), whose leftover units close lots opened before the journal's
    records begin. The target is None in that case, since those lots' prices are
    unknown here, and None when it matches nothing at all.
    """
    lots: deque[list[float]] = deque()  # [units still open, cash per unit]
    side = 0
    for fill in fills:
        units = abs(fill.quantity)
        if not units:
            continue
        sign = 1 if fill.quantity > 0 else -1
        per_unit = fill.cash / units
        realized = 0.0
        if sign == -side:
            while units and lots:
                lot = lots[0]
                taken = min(units, lot[0])
                realized += taken * (lot[1] + per_unit)
                units -= taken
                lot[0] -= taken
                if not lot[0]:
                    lots.popleft()
        plain_close = ibkr.closes(fill.open_close) and not ibkr.opens(fill.open_close)
        if fill.trade_id == trade_id:
            matched = units < abs(fill.quantity)
            return realized if matched and not (plain_close and units) else None
        if units and not plain_close:
            lots.append([units, per_unit])
            side = sign
        elif not lots:
            side = 0
    return None
