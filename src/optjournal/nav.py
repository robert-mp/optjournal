"""What the account is worth, as the broker reports it: what it holds by holding,
as a share of its net liquidation (`allocation_data`), and its net liquidation
over time against the money put in to make it (`portfolio_data`).

Read from the book's positions, the NAV breakdown (`equity_summaries`) and the
deposit rows of `cash_transactions`, all through `stored`. Unscoped: an
account's value is not something a trade-type filter narrows.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from typing import Any, TypedDict

from optjournal import ibkr
from optjournal.clock import day_of
from optjournal.stored import (
    NAV_FIGURES,
    book_date,
    book_values,
    cash_transactions,
    navs,
    newest_navs,
)


class AllocationRow(TypedDict):
    """One holding: its stock and its options, summed, as a share of the account."""

    holding: str
    stock: float
    options: float
    net: float
    share: float | None


class Allocation(TypedDict):
    """What the account holds, by holding (`allocation_data`)."""

    as_of: str | None
    nav: float | None
    cash: float | None
    cash_share: float | None
    #: What the net liquidation holds beyond the rows and cash, or None for nothing.
    other: float | None
    other_share: float | None
    rows: list[AllocationRow]


def allocation_data(conn: sqlite3.Connection) -> Allocation:
    """What the account holds, by holding, as a share of net liquidation.

    A HOLDING is the stock, or the underlying an option is written on, so TSLA
    stock and a TSLA put are one line: the question is how much of the account
    rides on one name. Stocks and options are kept apart within the line because
    they are different kinds of exposure, and summed into `net` because that is
    what the name contributes to the account's value.

    Read from each account's current book (`stored.book_join_sql`), the same
    rows Holdings and the episode walk treat as held, and "as of" is the newer of
    the two category books read here (`stored.book_date`).

    The denominator is the broker's own net liquidation (`equity_summaries`), so a
    share can be read against the figure the statement prints, and the rows,
    `cash` and `other` sum to it: `other` is the rest of it, what IBKR counts
    beyond the book's positions and cash (accruals, bonds, funds) and any gap
    between the book's values and the NAV's own stock and options figures, None
    where that rounds to nothing. It is `portfolio_data`'s `other` only while the
    book's values are the NAV's. A short option is a liability and its share
    is negative, which is true: it is money the account owes back. Without an
    equity summary the shares are None rather than a share of some other total.
    """
    holdings: dict[str, dict[str, float]] = {}
    dates: list[str] = []
    for cat, key in NAV_FIGURES.items():
        for holding, value in book_values(conn, cat):
            figures = holdings.setdefault(holding, dict.fromkeys(NAV_FIGURES.values(), 0.0))
            figures[key] += value or 0.0
        day = book_date(conn, cat)
        if day:
            dates.append(day)
    as_of = max(dates, default=None)
    # Each account's newest NAV, summed, so a second account's holdings are a
    # share of a total that includes them.
    newest = newest_navs(conn)
    total = sum(nav.total for nav in newest) if newest else None
    cashes = [nav.cash for nav in newest if nav.cash is not None]

    def share(value: float | None) -> float | None:
        return value / total if total and value is not None else None

    rows: list[AllocationRow] = []
    for holding, figures in holdings.items():
        net = sum(figures.values())
        rows.append({"holding": holding, "stock": figures["stock"],
                     "options": figures["options"], "net": net, "share": share(net)})
    rows.sort(key=lambda r: (-abs(r["net"]), r["holding"]))
    cash = sum(cashes) if cashes else None
    rest = None if total is None else total - (cash or 0.0) - sum(r["net"] for r in rows)
    other = None if rest is None or round(rest, 2) == 0 else rest
    return {
        "as_of": as_of,
        "nav": total,
        "cash": cash,
        "cash_share": share(cash),
        "other": other,
        "other_share": share(other),
        "rows": rows,
    }


class PortfolioDay(TypedDict):
    day: str
    nav: float
    put_in: float


class PortfolioMonth(TypedDict):
    month: str
    nav: float
    cash: float
    stock: float
    options: float
    other: float
    deposits: float
    gain: float


class PortfolioTotal(TypedDict):
    start: str
    start_nav: float
    end: str
    nav: float
    deposits: float
    put_in: float
    gain: float


class Portfolio(TypedDict):
    """Net liquidation over time against the money put in (`portfolio_data`)."""

    days: list[PortfolioDay]
    months: list[PortfolioMonth]
    total: PortfolioTotal | None


def portfolio_data(conn: sqlite3.Connection) -> Portfolio:
    """Net liquidation over time, against the money that was put in to make it.

    `days` is one point per session the broker reported a value for: `nav`, and
    `put_in`, which is the first reported value plus every deposit since, less
    every withdrawal. `months` is one row per calendar month, closing at its last
    reported session, with the account split into cash, stock and options, what
    was deposited that month, and `gain`: the change in value that deposits do not
    explain. `total` is the same reckoning across the whole span. All base
    currency, all None/empty until an equity summary exists.

    WHY `put_in` IS THE POINT. A net-liquidation curve on its own reads a deposit
    as a gain: on this account 43,300 of the value came from transfers in, so the
    raw curve would credit the account with most of what was simply sent to it.
    The gap between the two lines is what the account EARNED, and the monthly
    `gain` is that gap measured one month at a time. A money figure rather than a
    return percentage on purpose -- a percentage needs a weighting rule for money
    that arrived mid-month, and printing one nobody chose would be the precise-
    looking guess this journal refuses elsewhere.

    REPORTED, NOT DERIVED. Every value is the broker's `EquitySummaryInBase` row,
    for the reason `equity_summaries` exists at all: a trade ledger cannot rebuild
    cash without a starting balance no statement carries. Deposits are the cash
    rows the broker types as such (`ibkr.cash_kind`), as the fee reader reads fees.

    A deposit on or before the first reported session is already INSIDE that
    session's value, so it is not added again; one after the last reported
    session has not landed in any value yet, so it waits. Both are what make the
    gap between the lines zero on day one and honest on the last.

    The account's value is each account's NAV summed, so a session counts only
    where EVERY account reported: summing a day one account skipped would print
    the other's value as the whole and read the missing one as a loss. `other` is
    whatever the broker's total holds beyond cash, stock and options (bonds,
    funds, accruals), so the split always sums to the value.
    """
    reported = navs(conn)
    accounts = {nav.account_id for nav in reported}
    by_day: dict[str, dict[str, Any]] = {}
    for nav in reported:
        row = by_day.setdefault(nav.report_date, {
            "accounts": set(), "nav": 0.0, "cash": 0.0, "stock": 0.0, "options": 0.0})
        row["accounts"].add(nav.account_id)
        row["nav"] += nav.total
        row["cash"] += nav.cash or 0.0
        row["stock"] += nav.stock or 0.0
        row["options"] += nav.options or 0.0
    days = sorted(day for day, row in by_day.items() if row["accounts"] == accounts)
    if not days:
        return {"days": [], "months": [], "total": None}

    flows: defaultdict[str, float] = defaultdict(float)
    for moved in cash_transactions(conn):
        if ibkr.cash_kind(moved.type) is not ibkr.CashKind.DEPOSIT:
            continue
        day = day_of(moved.date_time)
        if day is not None and days[0] < day <= days[-1]:
            flows[day] += moved.amount.base

    def moved_in(after: str, through: str) -> float:
        return sum(v for day, v in flows.items() if after < day <= through)

    start = by_day[days[0]]["nav"]
    points: list[PortfolioDay] = [{"day": day, "nav": by_day[day]["nav"],
                                   "put_in": start + moved_in(days[0], day)} for day in days]

    ends: dict[str, str] = {}
    for day in days:
        ends[day[:7]] = day  # ascending, so the last write is the month's close
    months: list[PortfolioMonth] = []
    before = days[0]
    for month, end in ends.items():
        row = by_day[end]
        deposits = moved_in(before, end)
        months.append({
            "month": month,
            "nav": row["nav"],
            "cash": row["cash"],
            "stock": row["stock"],
            "options": row["options"],
            "other": row["nav"] - row["cash"] - row["stock"] - row["options"],
            "deposits": deposits,
            "gain": row["nav"] - by_day[before]["nav"] - deposits,
        })
        before = end

    last = points[-1]
    return {
        "days": points,
        "months": months,
        "total": {
            "start": days[0],
            "start_nav": start,
            "end": last["day"],
            "nav": last["nav"],
            "deposits": last["put_in"] - start,
            "put_in": last["put_in"],
            "gain": last["nav"] - last["put_in"],
        },
    }
