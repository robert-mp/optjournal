"""What the statements stored, read back for every module above storage.

Each table a statement fills, and each view over the fills, is read as one typed
row: a `Fill`, an `OrderLeg`, an `Order`, a `Snapshot`, a `Cash` and a `Nav`.
Each column is a field and each native amount a `Money` under one name, so a
module reading them spells no column and pairs no `x` with its `x_base` by name.
What only provenance needs (`raw`, `source_file`, the ingest stamps) is not read
out.

Each account's current book is decided here: the date it is as of, and the join
that narrows the position snapshots to it. Every reader of a held position uses
it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Container, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from enum import IntEnum
from typing import Literal, TypedDict

from optjournal import ibkr
from optjournal.clock import day_of
from optjournal.fills import (
    IN_ORDER_SQL,
    UNDERLYING_SQL,
    OrderId,
    Position,
    order_of,
    position_key,
    taken_first,
    underlying,
)
from optjournal.money import Charge, ChargeData, LegMoney, Money, MoneyData, fill_money, payload_of

#: The figure IBKR's NAV breakdown prices each position-bearing category in, so a
#: zero in it says the book in that category is empty. These two are the only
#: position figures `equity_summaries` keeps, each as `<figure>_base`, so a fund,
#: a bond or a future has no figure here and no NAV row ever calls one flat.
NAV_FIGURES: dict[str, str] = {
    ibkr.STK: "stock",
    ibkr.OPT: "options",
}


def _nav_flat_where(asset_category: str) -> str:
    """The equity-summary predicate saying this category holds nothing, or "".

    Per category, because each figure speaks only for its own: the option book is
    flat when `options_base` is 0 whatever the stock figure. Read together, the
    two would leave a journal that holds no stock position rows on a stale option
    book for good: the day its options go flat has no position row at all, and its
    NAV still prices the stock the journal does not hold.

    A category the NAV cannot price gets "": no NAV row may empty it.
    """
    figure = NAV_FIGURES.get(asset_category)
    return f"{figure}_base = 0" if figure else ""


def book_dates_sql(asset_category: str) -> str:
    """The date each account's position book is as of, as a derived table.

    The newest day the account reported a position in ANY category, or on which
    its NAV breakdown priced the category at nothing.

    Any category, because IBKR's OpenPositions lists only what is held and every
    row of one statement carries the same reportDate (checked across the real
    archive). The day the option book goes flat there is no OPT row at all, so the
    newest date that had an option is a stale book, one that still holds what was
    sold. A Trade Confirmation carries no positions, so it never moves this date.

    The NAV clause is the one case no position row can speak for: everything in
    the scope sold, and no row for it in any category. A statement whose query
    lacks the OpenPositions section leaves no row either, but the account still
    holds things and its NAV says so, so that silence keeps the older book rather
    than reading as flat. `_nav_flat_where` says which figure answers.

    Per `(broker, account_id)`, so an account whose statements lag is read at its
    own date rather than against another's. GROUPED and joined, not one subquery
    per row: a correlated scalar subquery would run the UNION once for every
    snapshot row it filters, which is quadratic in the snapshot count.
    """
    flat = _nav_flat_where(asset_category)
    nav = (
        " UNION ALL SELECT broker, account_id, report_date FROM equity_summaries"
        f"  WHERE {flat}"
    ) if flat else ""
    return (
        "SELECT broker, account_id, MAX(d) AS book_date FROM ("
        " SELECT broker, account_id, report_date AS d FROM position_snapshots"
        f"{nav})"
        " GROUP BY broker, account_id"
    )


def book_join_sql(asset_category: str) -> str:
    """The join narrowing a `position_snapshots p` to each account's current book of
    `asset_category` (`book_dates_sql`)."""
    return (f" JOIN ({book_dates_sql(asset_category)}) b ON b.broker = p.broker"
            f" AND b.account_id = p.account_id AND b.book_date = p.report_date")


def book_dates(conn: sqlite3.Connection, asset_category: str) -> dict[str, str]:
    """The date each account's book is as of (`book_dates_sql`), by account: an
    account missing from it has no book."""
    return {str(account): str(day)
            for _broker, account, day in conn.execute(book_dates_sql(asset_category))}


def book_date(conn: sqlite3.Connection, asset_category: str) -> str | None:
    """The newest account's book date, for labelling a book "as of".

    The newest across accounts because a label for a mixed-date book should name
    its most recent statement. Deciding what is held stays per account.
    """
    return max(book_dates(conn, asset_category).values(), default=None)


def _figure(native: float | None, base: float | None, currency: str, *,
            estimated: bool = False) -> Money | None:
    """A stored figure as one `Money`, or None where the row states no amount.

    An amount ingest could not convert (a commission billed in a currency the
    statement gives no rate for) has no base, and counts as nothing in one, as
    every sum over the rows counts it.
    """
    if native is None:
        return None
    return Money(base=0.0 if base is None else base, native=native, currency=currency,
                 estimated=estimated)


def _cost(native: float | None, base: float | None, currency: str) -> Money | None:
    """A commission as the cost it is, a charge positive and a credit negative:
    IBKR states it the other way round. `0.0 -` rather than a minus, so a zero
    stays a zero rather than reading -0.0."""
    return _figure(None if native is None else 0.0 - native,
                   None if base is None else 0.0 - base, currency)


@dataclass(frozen=True, slots=True)
class Fill:
    """One fill as the journal holds it, a `trades` row: its figures in the
    currency they were charged in, with the base ingest converted them to."""

    trade_id: str
    ib_order_id: str | None
    account_id: str
    #: IBKR's trade date, the day a fill's P&L is booked on.
    trade_date: str
    date_time: str | None
    asset_category: str
    symbol: str
    conid: str | None
    underlying_symbol: str | None
    put_call: str | None
    strike: float | None
    expiry: str | None
    buy_sell: str | None
    open_close: str | None
    notes: str | None
    quantity: int | float
    trade_price: float | None
    currency: str
    fx_rate_to_base: float
    proceeds: Money | None
    #: In the currency IBKR billed it in (`_COMMISSION_CURRENCY`), as a cost.
    commission: Money | None
    #: At the fill's own rate, which ingest stores no base for.
    taxes: Money | None
    #: None until IBKR books it, or the journal estimates a same-session close's,
    #: which it marks `estimated`.
    realized_pnl: Money | None
    #: 0 for IBKR's rate, 1 for one the journal estimated, 2 for none at all.
    fx_rate_estimated: int


#: The currency IBKR billed a fill's commission in: the instrument's where the
#: fill names none. A conversion's commission is billed in the base currency while
#: its row is in the pair's quote.
_COMMISSION_CURRENCY = "COALESCE(NULLIF(ib_commission_currency, ''), currency)"

_FILL_COLUMNS = (
    "trade_id, ib_order_id, account_id, trade_date, date_time, asset_category,"
    " symbol, conid, underlying_symbol, put_call, strike, expiry, buy_sell,"
    " open_close, notes, quantity, trade_price, currency, fx_rate_to_base, proceeds,"
    f" proceeds_base, ib_commission, ib_commission_base, {_COMMISSION_CURRENCY}"
    " AS commission_currency, taxes, fifo_pnl_realized, fifo_pnl_realized_base,"
    " fx_rate_estimated, pnl_estimated"
)

#: The orders `fills(by=...)` offers. `position`: a position's fills together
#: (account, contract), each in the order they executed. `day`: by trade date.
#: `happened`: in the order they executed.
_FILL_ORDERS = {
    "position": f"account_id, conid, {IN_ORDER_SQL}",
    "day": "trade_date",
    "happened": IN_ORDER_SQL,
}


def _fill(row: sqlite3.Row) -> Fill:
    currency = row["currency"]
    return Fill(
        trade_id=row["trade_id"], ib_order_id=row["ib_order_id"],
        account_id=row["account_id"], trade_date=row["trade_date"],
        date_time=row["date_time"], asset_category=row["asset_category"],
        symbol=row["symbol"], conid=row["conid"],
        underlying_symbol=row["underlying_symbol"], put_call=row["put_call"],
        strike=row["strike"], expiry=row["expiry"],
        buy_sell=row["buy_sell"], open_close=row["open_close"], notes=row["notes"],
        quantity=row["quantity"], trade_price=row["trade_price"], currency=currency,
        fx_rate_to_base=row["fx_rate_to_base"],
        proceeds=_figure(row["proceeds"], row["proceeds_base"], currency),
        commission=_cost(row["ib_commission"], row["ib_commission_base"],
                         row["commission_currency"]),
        taxes=Money.at_rate(row["taxes"], row["fx_rate_to_base"], currency),
        realized_pnl=_figure(row["fifo_pnl_realized"], row["fifo_pnl_realized_base"],
                             currency, estimated=bool(row["pnl_estimated"])),
        fx_rate_estimated=row["fx_rate_estimated"],
    )


def fills(
    conn: sqlite3.Connection,
    *,
    categories: Iterable[str] = (),
    ids: Iterable[str] | None = None,
    period: str | None = None,
    by: Literal["position", "day", "happened"] | None = None,
) -> list[Fill]:
    """The fills of `categories` (every one when empty), in `period`, and among the
    trade ids `ids` when given, ordered `by` (as stored when None).

    `period` is a year or a month, matched as a prefix of the ISO trade date, so
    "2025-03" selects a month and "2025" a year with one predicate. An empty `ids`
    is a set that holds no fill, so it reads none; None reads every one.
    """
    where, params = _selecting(categories, ids, period)
    sql = f"SELECT {_FILL_COLUMNS} FROM trades"
    if where:
        sql += " WHERE " + " AND ".join(where)
    if by:
        sql += f" ORDER BY {_FILL_ORDERS[by]}"
    return [_fill(row) for row in conn.execute(sql, params)]


def _selecting(categories: Iterable[str], ids: Iterable[str] | None,
               period: str | None) -> tuple[list[str], list[str]]:
    """The predicates on `trades`, with their parameters, that `fills` selects by."""
    where: list[str] = []
    params: list[str] = []
    if names := sorted(categories):
        where.append(f"asset_category IN ({','.join('?' * len(names))})")
        params += names
    if ids is not None:
        listed = sorted(ids)
        where.append(f"trade_id IN ({','.join('?' * len(listed))})")
        params += listed
    if period:
        where.append("trade_date LIKE ?")
        params.append(f"{period}%")
    return where, params


class FxRate(IntEnum):
    """Where a fill's rate into the base currency came from, as
    `trades.fx_rate_estimated` stores it."""

    #: The broker stated it.
    STATED = 0
    #: The journal converted at a live quote it fetched.
    ESTIMATED = 1
    #: There was none, so it is stored at 1.0 and the base figures are the native ones.
    MISSING = 2


#: A same-session close IBKR has not priced: a Trade Confirmation's closing fill
#: with no realised P&L, which the journal prices from the fills on record
#: (`estimate`) until the statement books IBKR's own.
UNPRICED_CLOSE = (f"source_kind = '{ibkr.CONFIRM.source_kind}'"
                  f" AND {ibkr.closes_sql('open_close')} AND fifo_pnl_realized IS NULL")


class Provisional(TypedDict):
    """How much of some fills is same-session rather than settled, in four counts,
    because they answer different questions."""

    #: Fills converted at a live rate the journal fetched (`FxRate.ESTIMATED`),
    #: which makes a base-currency total approximate.
    estimated: int
    #: Fills with no rate at all (`FxRate.MISSING`), whose base figures are their
    #: native ones.
    unconverted: int
    #: Fills from a Trade Confirmation at all, estimated rate or not, whose P&L is
    #: the journal's estimate until the statement lands.
    unsettled: int
    #: The closes among them the estimate could not price (`UNPRICED_CLOSE`).
    unpriced: int
    #: The newest trade date among them.
    newest: str | None
    #: What a surface prints over figures these fills make, or None when none of
    #: them is same-session.
    says: ProvisionalSays | None


class ProvisionalSays(TypedDict):
    """The provisional sentence: the count a surface makes stand out, then what
    it means."""

    count: str
    means: str


def provisional(conn: sqlite3.Connection, *, today: date, categories: Iterable[str] = (),
                ids: Iterable[str] | None = None, period: str | None = None) -> Provisional:
    """`Provisional` over the fills `fills` reads for the same `categories`, `ids`
    and `period`: by default the whole journal."""
    where, params = _selecting(categories, ids, period)
    row = conn.execute(
        "SELECT"
        f" COALESCE(SUM(fx_rate_estimated = {FxRate.ESTIMATED:d}), 0)  AS estimated,"
        f" COALESCE(SUM(fx_rate_estimated = {FxRate.MISSING:d}), 0)    AS unconverted,"
        f" COALESCE(SUM(source_kind = '{ibkr.CONFIRM.source_kind}'), 0) AS unsettled,"
        f" COALESCE(SUM({UNPRICED_CLOSE}), 0)                         AS unpriced,"
        " MAX(trade_date)                                            AS newest"
        f" FROM trades WHERE (source_kind = '{ibkr.CONFIRM.source_kind}'"
        f" OR fx_rate_estimated != {FxRate.STATED:d})"
        + "".join(f" AND {predicate}" for predicate in where),
        params,
    ).fetchone()
    # An aggregate with no GROUP BY is one row, even over no trades.
    estimated, unconverted = int(row["estimated"]), int(row["unconverted"])
    unsettled, unpriced = int(row["unsettled"]), int(row["unpriced"])
    newest = str(row["newest"]) if row["newest"] else None
    return {"estimated": estimated, "unconverted": unconverted, "unsettled": unsettled,
            "unpriced": unpriced, "newest": newest,
            "says": _provisional_says(estimated, unconverted, unsettled, unpriced, newest,
                                      today)}


def _provisional_says(estimated: int, unconverted: int, unsettled: int, unpriced: int,
                      newest: str | None, today: date) -> ProvisionalSays | None:
    """Same-session P&L is the journal's FIFO estimate, and an estimated rate makes
    the base figures approximate too, where a missing one leaves them native. A
    close the estimate could not price has no P&L at all, the stronger claim, so it
    is said on its own."""
    if not unsettled:
        return None
    day = ""
    if newest:
        on = date.fromisoformat(newest)
        day = f" (newest {on.day} {on:%b}{'' if on.year == today.year else f" '{on:%y}"})"
    means = (f"Their P&L is estimated from your fills"
             f"{', and base-currency figures use a live FX rate' if estimated else ''}.")
    if unconverted:
        one = unconverted == 1
        means += (f" {unconverted} fill{'' if one else 's'} {'has' if one else 'have'} no FX"
                  f" rate, so {'its' if one else 'their'} base-currency figures are"
                  f" {'its' if one else 'their'} native ones.")
    means += (f" The next statement replaces {'both' if estimated or unconverted else 'it'}"
              f" with IBKR's.")
    if unpriced:
        means += (f" No realised P&L yet for {unpriced} close{'' if unpriced == 1 else 's'},"
                  " because the journal does not hold the fills they close.")
    return {"count": f"{unsettled} same-session fill{'' if unsettled == 1 else 's'}{day}",
            "means": means}


@dataclass(frozen=True, slots=True)
class Coverage:
    """What the journal's Activity Statements cover: the first day and the last
    of every account's blocks, and the day the account was opened as the newest
    statement states it. Each is None when no statement says."""

    first: date | None
    last: date | None
    opened: date | None


#: Statements newest first: the one covering the latest period, of two ending on
#: one day the later name.
_NEWEST_FIRST = " ORDER BY to_date DESC, source_file DESC"
_NEWEST_STATEMENT = f"SELECT source_file FROM statements WHERE kind = :kind{_NEWEST_FIRST} LIMIT 1"


def coverage(conn: sqlite3.Connection) -> Coverage:
    """The journal's `Coverage`. Activity Statements only: a confirmation writes
    rows too, for one day of fills, which is not coverage of the days before it.

    The newest statement is the one covering the latest period, not the latest
    download, of two ending on one day the later name. Its opening is the
    earliest its blocks state, so a history import reaches every account's.
    """
    row = conn.execute(
        "SELECT MIN(from_date), MAX(to_date), (SELECT MIN(date_opened) FROM statements"
        f" WHERE source_file = ({_NEWEST_STATEMENT})) FROM statements WHERE kind = :kind",
        {"kind": ibkr.ACTIVITY.source_kind}).fetchone()
    return Coverage(*(None if day is None else date.fromisoformat(day) for day in row))


def original(conn: sqlite3.Connection, digest: str) -> str | None:
    """The file the journal first ingested the bytes `digest` hashes from: the one
    a twin, the same bytes under another name, is skipped for."""
    row = conn.execute("SELECT source_file FROM statements WHERE sha256 = ?"
                       " ORDER BY ingested_at, source_file LIMIT 1", (digest,)).fetchone()
    return None if row is None else row["source_file"]


def journal_base_currency(conn: sqlite3.Connection) -> str | None:
    """The account's base currency, from the newest Activity Statement by period
    (`coverage`'s order) that states one: a history import's older year is not
    the account as it stands, and a confirmation states no base of its own.

    None before any statement states one, and no caller guesses one: every
    `*_base` figure is IBKR's conversion into whatever this account's base is, so
    a default would label a USD account's money in euros.
    """
    row = conn.execute(
        "SELECT base_currency FROM statements WHERE kind = :kind AND base_currency != ''"
        f"{_NEWEST_FIRST}, account_id LIMIT 1",
        {"kind": ibkr.ACTIVITY.source_kind}).fetchone()
    return None if row is None else str(row["base_currency"])


def has_fill(conn: sqlite3.Connection, *, trade_id: str | None = None,
             order_id: str | None = None) -> bool:
    column, value = ("ib_order_id", order_id) if trade_id is None else ("trade_id", trade_id)
    return conn.execute(f"SELECT 1 FROM trades WHERE {column} = ? LIMIT 1",
                        (value,)).fetchone() is not None


def category_counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {str(row["asset_category"]): row["n"] for row in conn.execute(
        "SELECT asset_category, COUNT(*) AS n FROM trades GROUP BY asset_category")}


def first_activity(conn: sqlite3.Connection) -> str | None:
    """The day this account first did anything, or None for an empty journal.

    Any activity at all -- a fill or a cash row -- so an account that funded in
    one month and traded in the next dates from the funding. Both callers need
    the same instant and would drift if each asked separately: `month_range`
    walks forward from it, and `logbook_data` counts days since it.

    Cut to its day through `clock.day_of`, because a cash row's `date_time` carries a
    clock.
    """
    row = conn.execute(
        "SELECT MIN(d) FROM (SELECT MIN(trade_date) AS d FROM trades"
        " UNION ALL SELECT MIN(date_time) FROM cash_transactions)"
    ).fetchone()
    return day_of(str(row[0])) if row and row[0] else None


@dataclass(frozen=True, slots=True)
class Cash:
    """One cash transaction (`cash_transactions`): a fee, a dividend, a
    withholding, a deposit, with its amount signed as IBKR states it."""

    date_time: str
    #: IBKR's type, which `ibkr.cash_kind` classifies.
    type: str
    description: str | None
    symbol: str | None
    amount: Money


def cash_transactions(conn: sqlite3.Connection, period: str | None = None) -> list[Cash]:
    """The cash transactions in `period`, a year or a month matched as a prefix of
    the ISO stamp, or every one when None."""
    where, params = ("WHERE date_time LIKE ?", (f"{period}%",)) if period else ("", ())
    return [Cash(date_time=row["date_time"], type=row["type"],
                 description=row["description"], symbol=row["symbol"],
                 amount=Money(base=row["amount_base"], native=row["amount"],
                              currency=row["currency"]))
            for row in conn.execute(
                "SELECT date_time, type, description, symbol, amount, amount_base, currency"
                f" FROM cash_transactions {where}", params)]


@dataclass(frozen=True, slots=True)
class OrderLeg:
    """One contract's fills within one order, summed (`trade_legs`): what a Trades
    card lists and every level above re-aggregates."""

    broker: str
    ib_order_id: str | None
    conid: str | None
    account_id: str
    asset_category: str
    symbol: str
    underlying_symbol: str | None
    put_call: str | None
    strike: float | None
    expiry: str | None
    multiplier: float | None
    buy_sell: str | None
    open_close: str | None
    currency: str
    fills: int
    first_fill_at: str | None
    last_fill_at: str | None
    #: IBKR's trade dates of the first fill and the last.
    trade_date: str
    last_trade_date: str
    quantity: int | float
    #: Always in the contract's own currency.
    avg_price: float | None
    proceeds: Money | None
    #: In the currency IBKR billed its fills' in, as a cost.
    commission: Money | None
    #: An estimate when any of its fills' is (`Fill.realized_pnl`).
    realized_pnl: Money | None
    #: The largest of the fills': one estimated fill makes the leg's sums estimates.
    fx_rate_estimated: int
    #: 0 while any fill is same-session only.
    settled: int

    def over(self, fills: Sequence[Fill]) -> OrderLeg:
        """This leg as some of its fills make it: `trade_legs`' sums over `fills`,
        each the fill as stored or the half of a reversal an episode took of it
        (`history.Episode.fill_parts`). How a card draws the share of a leg its
        position took. Over all of a leg's fills its sums are the leg's, and so is
        its marker where the fills share one: of a leg whose fills carry two,
        `trade_legs` states either.

        `fills` counts executions, so a share holding both halves of a split one
        counts it once. The marker is that of what it took first: of a split
        execution's two halves, the closing one, which closed one position before
        the other opened. The leg's contract, side, rate flag and settlement stay.
        """
        size = sum(abs(f.quantity) for f in fills)
        priced = [abs(f.quantity) * f.trade_price for f in fills
                  if f.trade_price is not None]
        times = [f.date_time for f in fills if f.date_time]
        first = min(fills, key=lambda f: (*taken_first(f.date_time, f.trade_id),
                                          not ibkr.closes(f.open_close)))
        return replace(
            self,
            open_close=first.open_close,
            fills=len({f.trade_id for f in fills}),
            first_fill_at=min(times, default=None),
            last_fill_at=max(times, default=None),
            trade_date=min(f.trade_date for f in fills),
            last_trade_date=max(f.trade_date for f in fills),
            quantity=sum(f.quantity for f in fills),
            avg_price=sum(priced) / size if priced and size else None,
            proceeds=_summed((f.proceeds for f in fills), self.currency),
            commission=_summed((f.commission for f in fills),
                               (self.commission and self.commission.currency) or self.currency),
            realized_pnl=_summed((f.realized_pnl for f in fills), self.currency),
        )


def _summed(figures: Iterable[Money | None], currency: str) -> Money | None:
    """Stored figures added as `trade_legs` adds a column: None where none states
    an amount, and an estimate where any is."""
    held = [f for f in figures if f is not None]
    if not held:
        return None
    return Money(base=sum(f.base for f in held), native=sum(f.native or 0.0 for f in held),
                 currency=currency, estimated=any(f.estimated for f in held))


_LEG_COLUMNS = (
    "broker, ib_order_id, conid, account_id, asset_category, symbol, underlying_symbol,"
    " put_call, strike, expiry, multiplier, buy_sell, open_close, currency, fills,"
    " first_fill_at, last_fill_at, trade_date, last_trade_date, quantity, avg_price,"
    " proceeds, proceeds_base, commission, commission_base, realized_pnl, realized_pnl_base,"
    " fx_rate_estimated, pnl_estimated, settled,"
    f" (SELECT MAX({_COMMISSION_CURRENCY}) FROM trades t WHERE t.broker = l.broker"
    " AND t.account_id = l.account_id AND t.ib_order_id IS l.ib_order_id"
    " AND t.conid IS l.conid) AS commission_currency"
)


def _order_leg(row: sqlite3.Row) -> OrderLeg:
    currency = row["currency"]
    return OrderLeg(
        broker=row["broker"], ib_order_id=row["ib_order_id"], conid=row["conid"],
        account_id=row["account_id"], asset_category=row["asset_category"],
        symbol=row["symbol"], underlying_symbol=row["underlying_symbol"],
        put_call=row["put_call"], strike=row["strike"], expiry=row["expiry"],
        multiplier=row["multiplier"], buy_sell=row["buy_sell"],
        open_close=row["open_close"], currency=currency, fills=row["fills"],
        first_fill_at=row["first_fill_at"], last_fill_at=row["last_fill_at"],
        trade_date=row["trade_date"], last_trade_date=row["last_trade_date"],
        quantity=row["quantity"], avg_price=row["avg_price"],
        proceeds=_figure(row["proceeds"], row["proceeds_base"], currency),
        commission=_cost(row["commission"], row["commission_base"],
                         row["commission_currency"]),
        realized_pnl=_figure(row["realized_pnl"], row["realized_pnl_base"], currency,
                             estimated=bool(row["pnl_estimated"])),
        fx_rate_estimated=row["fx_rate_estimated"], settled=row["settled"],
    )


#: The fills the statement gave no order id, each the one leg of an order of its
#: own (`fills.order_of`): `trade_legs`' columns over its one row.
_UNNUMBERED_LEGS = (
    "SELECT trade_id, broker, ib_order_id, conid, account_id, asset_category, symbol,"
    " underlying_symbol, put_call, strike, expiry, multiplier, buy_sell, open_close,"
    " currency, 1 AS fills, date_time AS first_fill_at, date_time AS last_fill_at,"
    " trade_date, trade_date AS last_trade_date, quantity,"
    " CASE WHEN quantity THEN trade_price END AS avg_price, proceeds, proceeds_base,"
    " ib_commission AS commission, ib_commission_base AS commission_base,"
    " fifo_pnl_realized AS realized_pnl, fifo_pnl_realized_base AS realized_pnl_base,"
    f" fx_rate_estimated, pnl_estimated, source_kind = '{ibkr.ACTIVITY.source_kind}'"
    f" AS settled, {_COMMISSION_CURRENCY} AS commission_currency"
    " FROM trades WHERE ib_order_id IS NULL AND asset_category = ?"
)


def order_legs(conn: sqlite3.Connection, asset_category: str, *,
               order: OrderId | None = None) -> list[OrderLeg]:
    """The legs of `asset_category` as stored, a fill with no order id a leg of its
    own (`_UNNUMBERED_LEGS`), or one order's by expiry and strike."""
    if order is None:
        return [_order_leg(row) for row in conn.execute(
            f"SELECT {_LEG_COLUMNS} FROM trade_legs l WHERE asset_category = ?"
            " AND ib_order_id IS NOT NULL", (asset_category,))] + [
            _order_leg(row) for row in conn.execute(_UNNUMBERED_LEGS, (asset_category,))]
    return [_order_leg(row) for row in conn.execute(
        f"SELECT {_LEG_COLUMNS} FROM trade_legs l WHERE account_id = ?"
        " AND ib_order_id = ? AND asset_category = ? ORDER BY expiry, strike",
        (*order, asset_category))]


@dataclass(frozen=True, slots=True)
class Order:
    """One order's legs counted and dated (`trade_orders`), with its legs. Its
    figures are its legs', charged from them, so they are not read here."""

    broker: str
    ib_order_id: str | None
    account_id: str
    asset_category: str
    #: A multi-leg order is a strategy placed as one: a spread, a straddle.
    leg_count: int
    fills: int
    first_fill_at: str | None
    last_fill_at: str | None
    underlyings: str | None
    expiries: str | None
    fx_rate_estimated: int
    pnl_estimated: int
    settled: int
    #: What the cards find it by (`fills.order_of`).
    key: OrderId
    #: By expiry and strike.
    legs: tuple[OrderLeg, ...]


def orders(conn: sqlite3.Connection, asset_category: str) -> list[Order]:
    """One category's orders, newest first."""
    out: list[Order] = []
    for row in map(dict, conn.execute(
            "SELECT broker, ib_order_id, account_id, asset_category, leg_count, fills,"
            " first_fill_at, last_fill_at, underlyings, expiries, fx_rate_estimated,"
            " pnl_estimated, settled FROM trade_orders WHERE asset_category = ?"
            " AND ib_order_id IS NOT NULL ORDER BY first_fill_at DESC", (asset_category,))):
        key = OrderId(row["account_id"], row["ib_order_id"])
        out.append(Order(**row, key=key, legs=tuple(order_legs(conn, asset_category,
                                                              order=key))))
    for row in conn.execute(_UNNUMBERED_LEGS, (asset_category,)):
        leg = _order_leg(row)
        out.append(Order(
            broker=leg.broker, ib_order_id=None, account_id=leg.account_id,
            asset_category=leg.asset_category, leg_count=1, fills=1,
            first_fill_at=leg.first_fill_at, last_fill_at=leg.last_fill_at,
            underlyings=leg.underlying_symbol, expiries=leg.expiry,
            fx_rate_estimated=leg.fx_rate_estimated, pnl_estimated=row["pnl_estimated"],
            settled=leg.settled, key=order_of(leg.account_id, None, row["trade_id"]),
            legs=(leg,)))
    # Stable, so the orders one instant holds keep the order the view gave them.
    out.sort(key=lambda order: order.first_fill_at or "", reverse=True)
    return out


@dataclass(frozen=True, slots=True)
class Snapshot:
    """One position as one statement reported it, a `position_snapshots` row: its
    figures in the contract's currency, with the base at the row's own rate."""

    broker: str
    account_id: str
    report_date: str
    conid: str
    symbol: str
    asset_category: str
    underlying_symbol: str | None
    put_call: str | None
    strike: float | None
    expiry: str | None
    multiplier: float | None
    position: int | float
    mark_price: float | None
    #: The market value, its base the one ingest stored.
    value: Money | None
    #: IBKR states these natively only, so their base is at the row's rate.
    cost_basis: Money | None
    cost_basis_price: float | None
    unrealized: Money | None
    side: str | None
    open_date_time: str | None
    currency: str
    fx_rate_to_base: float


_SNAPSHOT_COLUMNS = (
    "broker", "account_id", "report_date", "conid", "symbol", "asset_category",
    "underlying_symbol", "put_call", "strike", "expiry", "multiplier", "position",
    "mark_price", "position_value", "position_value_base", "cost_basis_money",
    "cost_basis_price", "fifo_pnl_unrealized", "side", "open_date_time", "currency",
    "fx_rate_to_base",
)


def _snapshot(row: sqlite3.Row) -> Snapshot:
    currency, rate = row["currency"], row["fx_rate_to_base"]
    return Snapshot(
        broker=row["broker"], account_id=row["account_id"], report_date=row["report_date"],
        conid=row["conid"], symbol=row["symbol"], asset_category=row["asset_category"],
        underlying_symbol=row["underlying_symbol"], put_call=row["put_call"],
        strike=row["strike"], expiry=row["expiry"], multiplier=row["multiplier"],
        position=row["position"], mark_price=row["mark_price"],
        value=_figure(row["position_value"], row["position_value_base"], currency),
        cost_basis=Money.at_rate(row["cost_basis_money"], rate, currency),
        cost_basis_price=row["cost_basis_price"],
        unrealized=Money.at_rate(row["fifo_pnl_unrealized"], rate, currency),
        side=row["side"], open_date_time=row["open_date_time"], currency=currency,
        fx_rate_to_base=rate,
    )


def _snapshots(conn: sqlite3.Connection, source: str, params: Iterable[str] = (), *,
               alias: str = "") -> list[Snapshot]:
    columns = ", ".join(alias + column for column in _SNAPSHOT_COLUMNS)
    return [_snapshot(row) for row in conn.execute(f"SELECT {columns} {source}", tuple(params))]


def snapshots(conn: sqlite3.Connection) -> list[Snapshot]:
    return _snapshots(conn, "FROM position_snapshots")


def book(conn: sqlite3.Connection, asset_category: str, *, held: bool = False) -> list[Snapshot]:
    """The snapshots on each account's current book of `asset_category`; with
    `held`, only the positions still open."""
    where = "p.asset_category = ?" + (" AND p.position != 0" if held else "")
    return _snapshots(conn, f"FROM position_snapshots p{book_join_sql(asset_category)}"
                      f" WHERE {where}", [asset_category], alias="p.")


def book_values(conn: sqlite3.Connection, asset_category: str) -> list[tuple[str, float | None]]:
    """Each holding on the category's current book with its value in base: what it
    is written on (`fills.underlying`)."""
    return [(row["holding"], row["value"]) for row in conn.execute(
        f"SELECT {UNDERLYING_SQL} AS holding, SUM(position_value_base) AS value"
        f" FROM position_snapshots p{book_join_sql(asset_category)}"
        " WHERE asset_category = ? GROUP BY 1", (asset_category,))]


def option_book(conn: sqlite3.Connection) -> list[Snapshot]:
    """The options still held on the book (`book`), by expiry and then strike, as
    Holdings lists them: the newest statement's, so a fill since may have closed
    one, which the history walk then calls closed (`history.HistoryReport.newest`)."""
    return sorted(book(conn, ibkr.OPT, held=True),
                  key=lambda p: (p.expiry or "", p.strike or 0.0))


@dataclass(frozen=True, slots=True)
class Nav:
    """One account's value on one day (`equity_summaries`), in base, as IBKR's NAV
    breakdown states it: the one figure a trade ledger cannot rebuild. The
    breakdown's figures are named as `NAV_FIGURES` names them."""

    account_id: str
    report_date: str
    cash: float | None
    stock: float | None
    options: float | None
    total: float


def navs(conn: sqlite3.Connection) -> list[Nav]:
    return [Nav(*row) for row in conn.execute(
        "SELECT account_id, report_date, cash_base, stock_base, options_base,"
        " total_base FROM equity_summaries")]


def newest_navs(conn: sqlite3.Connection, period: str | None = None) -> list[Nav]:
    """Each account's newest NAV on or before the end of `period`, a year or a
    month, or its newest of all when None.

    Per account, because the journal's value is the sum of its accounts', and an
    account whose statements lag still counts at its own newest. "On or before"
    rather than "inside": a period with trades but no summary row still gets the
    latest known value. ISO days compare as text, and the period's end is its
    prefix and '\\uffff', which sorts after every day inside it and before the next.
    """
    end = f"{period or ''}\uffff"
    newest: dict[str, Nav] = {}
    for nav in sorted(navs(conn), key=lambda nav: nav.report_date):
        if nav.report_date <= end:
            newest[nav.account_id] = nav
    return list(newest.values())


def position_of(row: Fill | Snapshot) -> Position:
    return Position(row.account_id, row.conid or "")


def _native(figure: Money | None) -> float | None:
    return None if figure is None else figure.native


def _base(figure: Money | None) -> float | None:
    return None if figure is None else figure.base


class LegData(TypedDict):
    """An order leg on the wire (`_leg`)."""

    broker: str
    ib_order_id: str | None
    conid: str | None
    account_id: str
    asset_category: str
    symbol: str
    underlying_symbol: str | None
    underlying: str
    put_call: str | None
    strike: float | None
    expiry: str | None
    multiplier: float | None
    buy_sell: str | None
    open_close: str | None
    action: ibkr.Action | None
    currency: str
    fills: int
    first_fill_at: str | None
    last_fill_at: str | None
    trade_date: str
    last_trade_date: str
    quantity: int | float
    avg_price: float | None
    proceeds: float | None
    proceeds_base: float | None
    commission: float | None
    commission_base: float | None
    realized_pnl: float | None
    realized_pnl_base: float | None
    fx_rate_estimated: int
    pnl_estimated: int
    settled: int
    money: LegMoney


def _leg(leg: OrderLeg) -> LegData:
    """A leg as the page reads it: its figures as their raw triple, as
    `trade_legs` sums them, and under `money` as one gated `Money` each, the one
    reading a surface shows."""
    return {
        "broker": leg.broker,
        "ib_order_id": leg.ib_order_id,
        "conid": leg.conid,
        "account_id": leg.account_id,
        "asset_category": leg.asset_category,
        "symbol": leg.symbol,
        "underlying_symbol": leg.underlying_symbol,
        "underlying": underlying(leg.underlying_symbol, leg.symbol),
        "put_call": leg.put_call,
        "strike": leg.strike,
        "expiry": leg.expiry,
        "multiplier": leg.multiplier,
        "buy_sell": leg.buy_sell,
        "open_close": leg.open_close,
        "action": ibkr.action(leg.open_close),
        "currency": leg.currency,
        "fills": leg.fills,
        "first_fill_at": leg.first_fill_at,
        "last_fill_at": leg.last_fill_at,
        "trade_date": leg.trade_date,
        "last_trade_date": leg.last_trade_date,
        "quantity": leg.quantity,
        "avg_price": leg.avg_price,
        "proceeds": _native(leg.proceeds),
        "proceeds_base": _base(leg.proceeds),
        "commission": _native(leg.commission),
        "commission_base": _base(leg.commission),
        "realized_pnl": _native(leg.realized_pnl),
        "realized_pnl_base": _base(leg.realized_pnl),
        "fx_rate_estimated": leg.fx_rate_estimated,
        "pnl_estimated": int(leg.realized_pnl is not None and leg.realized_pnl.estimated),
        "settled": leg.settled,
        "money": fill_money([leg]).payload(),
    }


class OrderData(TypedDict):
    """An order on the wire (`order_data`): its legs and their money summed."""

    broker: str
    ib_order_id: str | None
    account_id: str
    asset_category: str
    leg_count: int
    fills: int
    first_fill_at: str | None
    last_fill_at: str | None
    underlyings: str | None
    expiries: str | None
    proceeds: MoneyData
    commission: MoneyData
    realized_pnl: MoneyData
    fx_rate_estimated: int
    pnl_estimated: int
    settled: int
    legs: list[LegData]


def order_data(order: Order) -> OrderData:
    """An order with its legs, as the page and every level above read it: whole,
    or as one position took it (`strategies.position_groups`)."""
    return {
        "broker": order.broker,
        "ib_order_id": order.ib_order_id,
        "account_id": order.account_id,
        "asset_category": order.asset_category,
        "leg_count": order.leg_count,
        "fills": order.fills,
        "first_fill_at": order.first_fill_at,
        "last_fill_at": order.last_fill_at,
        "underlyings": order.underlyings,
        "expiries": order.expiries,
        **fill_money(order.legs).payload(),
        "fx_rate_estimated": order.fx_rate_estimated,
        "pnl_estimated": order.pnl_estimated,
        "settled": order.settled,
        "legs": [_leg(leg) for leg in order.legs],
    }


def orders_data(orders: Iterable[Order]) -> list[OrderData]:
    """Orders with their legs (`stored.orders`)."""
    return [order_data(order) for order in orders]


class PositionData(TypedDict):
    """A position on the current book on the wire (`positions_data`)."""

    broker: str
    report_date: str
    conid: str
    account_id: str
    symbol: str
    asset_category: str
    underlying_symbol: str | None
    underlying: str
    put_call: str | None
    strike: float | None
    expiry: str | None
    multiplier: float | None
    position: int | float
    mark_price: float | None
    position_value: float | None
    position_value_base: float | None
    cost_basis_money: float | None
    cost_basis_price: float | None
    fifo_pnl_unrealized: float | None
    side: str | None
    open_date_time: str | None
    currency: str
    fx_rate_to_base: float
    value: MoneyData
    cost_basis: MoneyData | None
    unrealized: MoneyData | None
    position_key: str


class ReplayablePosition(PositionData):
    """A position as the page reads it, with the key of the replay its row opens,
    how much of it the archive holds, and whether it is still held or fills have
    closed it since the snapshot."""

    replay_key: str
    record: str
    held: bool


def positions_data(conn: sqlite3.Connection) -> list[PositionData]:
    """The current option book, each position as IBKR reported it, with its money
    figures interpreted.

    The `Money` keys are the interpretation: a position carries its native amount
    and its own `fxRateToBase`, and two of the three have no base column at all,
    so the base is derived here and the page shows the native verbatim. Derived
    in the page and then restated at the display rate, a USD value shown under a
    USD toggle would round-trip through the base at two different rates. A cost
    basis or an unrealised P&L the statement did not carry is null, as
    `Money.at_rate` gives it.
    """
    return [{
        "broker": p.broker,
        "report_date": p.report_date,
        "conid": p.conid,
        "account_id": p.account_id,
        "symbol": p.symbol,
        "asset_category": p.asset_category,
        "underlying_symbol": p.underlying_symbol,
        "underlying": underlying(p.underlying_symbol, p.symbol),
        "put_call": p.put_call,
        "strike": p.strike,
        "expiry": p.expiry,
        "multiplier": p.multiplier,
        "position": p.position,
        "mark_price": p.mark_price,
        "position_value": _native(p.value),
        "position_value_base": _base(p.value),
        "cost_basis_money": _native(p.cost_basis),
        "cost_basis_price": p.cost_basis_price,
        "fifo_pnl_unrealized": _native(p.unrealized),
        "side": p.side,
        "open_date_time": p.open_date_time,
        "currency": p.currency,
        "fx_rate_to_base": p.fx_rate_to_base,
        "value": (p.value or Money.restated(0.0)).payload(),
        "cost_basis": payload_of(p.cost_basis),
        "unrealized": payload_of(p.unrealized),
        "position_key": position_key(position_of(p)),
    } for p in option_book(conn)]


def replayable_positions(conn: sqlite3.Connection, replay_keys: Mapping[str, str],
                         records: Mapping[str, str],
                         held: Container[str]) -> list[ReplayablePosition]:
    """`positions_data`, each row with the key of the replay it opens
    (`replay.replays`), its record (`history.Verdict.record`) and whether `held`
    holds it, all by position key."""
    return [{**row, "replay_key": replay_keys[row["position_key"]],
             "record": records[row["position_key"]], "held": row["position_key"] in held}
            for row in positions_data(conn)]


class BookData(TypedDict):
    """The option book's date and totals (`book_data`)."""

    as_of: str | None
    value: MoneyData
    unrealized: ChargeData


def book_data(conn: sqlite3.Connection) -> BookData:
    """The option book's date and totals, charged from its rows: the value Holdings
    prints over them, and the unrealised P&L `positions` prints per currency."""
    held = option_book(conn)
    return {
        "as_of": book_date(conn, ibkr.OPT),
        "value": Money.charged(p.value for p in held).payload(),
        "unrealized": Charge.of((p.unrealized.base, p.unrealized.native, p.unrealized.currency)
                                for p in held if p.unrealized is not None).payload(),
    }


def position_marks(conn: sqlite3.Connection, asset_category: str) -> dict[Position, Snapshot]:
    """Each position on the category's current book to its row: what a Trades card
    marks the positions it still holds from (`strategies._unrealized`, `_value`).
    By category because the cards are, so a stock position under Equities is
    marked from the stock book."""
    return {position_of(p): p for p in book(conn, asset_category)}


class FxQuote(TypedDict):
    """One display currency and the rate restating base into it (`fx_quotes`)."""

    code: str
    per_base: float
    as_of: str
    source: Literal["position snapshot", "trade"]


class FxData(TypedDict):
    """The base currency and the display currencies offered (`fx_data`)."""

    base: str
    quotes: list[FxQuote]


def fx_quotes(conn: sqlite3.Connection, base: str) -> list[FxQuote]:
    """Alternative display currencies, with the rate converting base into each.

    A quote here is a *presentation* rate, not a reconciliation. Every `*_base`
    figure was converted at the rate of its own trade or snapshot date, so no
    single rate reproduces them all. On this account the order-implied USD rate
    (0.87952, trade date) and the snapshot rate (0.86732) differ by 1.4%.
    Displaying totals in a non-base currency therefore restates them at one stated
    rate, and the page labels it that way rather than letting the numbers look
    like IBKR's own.

    The rate is the newest one IBKR stated, from either of two places. Every
    position snapshot row carries the rate for its report date, and every fill
    the rate for its trade date. Fills count because a Flex query without Open
    Positions, or an account that never held a USD position on a statement date,
    has no snapshot rate at all, while each USD option fill still says what IBKR
    converted it at. The two compare as days (`clock.day_of`). On the same day the
    snapshot wins, because it is the rate IBKR valued the positions at, so
    restating them reproduces IBKR's native figures. A fill marked
    `fx_rate_estimated` is skipped, because a same-session confirm was converted
    at a live quote this journal fetched, not at IBKR's rate. With no IBKR rate
    there are no quotes, and the page hides the toggle rather than inventing one.

    Offered codes are restricted to currencies that appear on *option* trades.
    The snapshot table carries every currency the account holds anything in,
    stock positions' included, but this is an options journal, and restating its
    figures into a currency no option ever traded in is noise, not information.
    IBKR's rates are the *rate* source; option trades define the *set*.
    """
    option_codes = {f.currency for f in fills(conn, categories=[ibkr.OPT])}
    stated = [(p.currency, p.fx_rate_to_base, p.report_date, True)
              for p in snapshots(conn) if p.fx_rate_to_base > 0]
    stated += [(f.currency, f.fx_rate_to_base, f.trade_date, False)
               for f in fills(conn) if f.fx_rate_to_base > 0 and not f.fx_rate_estimated]
    newest: dict[str, tuple[str, bool, float]] = {}
    for currency, rate, stated_on, snapshot in stated:
        day = day_of(stated_on)
        if currency not in option_codes or currency == base or day is None:
            continue
        candidate = (day, snapshot, rate)
        if currency not in newest or candidate[:2] > newest[currency][:2]:
            newest[currency] = candidate
    return [
        {
            "code": code,
            # Stored rate is native -> base, so invert for base -> native.
            "per_base": 1.0 / rate,
            "as_of": day,
            "source": "position snapshot" if snapshot else "trade",
        }
        for code, (day, snapshot, rate) in sorted(newest.items())
    ]


def fx_data(conn: sqlite3.Connection, base: str) -> FxData:
    return {"base": base, "quotes": fx_quotes(conn, base)}
