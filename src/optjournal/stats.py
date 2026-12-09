"""Monthly statistics and daily P&L series for the journal dashboard.

Kept separate from `costs` (what the broker charged) and from `history`
(which reconstructs position episodes). This
module answers the calendar-shaped questions a journal dashboard asks: what
happened in March, and what happened on the 14th.

Two deliberate choices about what gets counted:

* **Money is what IBKR booked, on the day it booked it.** Realised P&L and
  commission are each fill's (`stored.Fill.realized_pnl` and `commission`), on
  the fill's trade date, for every asset category. So a partial close counts the
  day it fills (sell 6, buy back 2: IBKR realises the 2-lot then, and so does
  every figure here), and a month's net P&L and commission reconcile with the
  statement's own. Premium collected on a contract still held is not P&L: IBKR
  realises none of it until a fill closes some of the contract.

* **Win/loss counts closes.** A close is one order's closing fills on one
  contract on one trade day (IBKR's `C`, its `C;O` reversal included), and its
  result is what IBKR booked on them. A close counts once its P&L is known.
  For a fill closed this session that is the journal's FIFO estimate
  (`estimate.fifo_realized`) until the next statement books IBKR's own, and a
  close the estimate cannot price counts when the statement settles it.
  Each time you close all or part of a contract counts once, so buying back 2
  of 4 puts is a close, decided that day, while the other 2 stay open. An
  order filled in two parts is one close, not two, since counting fills would
  inflate both the trade count and the win rate. The day is part of a close
  because it is the money's clock. IBKR books each fill on its own trade date
  and every realising fill is a closing fill, so the closes' results sum to
  Net P&L for every period and scope, an order still working overnight
  included. A roll's closing leg is a close on the day of the roll, and a
  strangle bought back is two. Grouping contracts into positions is the Trades
  tab's view (`campaigns.py`), and the scoreboard does not count by it, so a
  Trades card and the Dashboard can never disagree about a roll.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any, TypedDict

from optjournal import ibkr
from optjournal.campaigns import position_count
from optjournal.cards import Book
from optjournal.fills import OrderId, booked_on, order_of, position_key
from optjournal.history import (
    RECORD_MEANS,
    Episode,
    EpisodeData,
    HistoryReport,
    combined,
    episode_data,
    win_rate,
)
from optjournal.money import Charge, Money, MoneyData
from optjournal.scope import EVERYTHING, Scope, is_odte, keeping
from optjournal.stored import (
    Fill,
    Provisional,
    ProvisionalSays,
    fills,
    newest_navs,
    provisional,
)


def _fills(
    conn: sqlite3.Connection,
    scope: Scope,
    asset_category: str,
    period: str | None = None,
) -> list[Fill]:
    """The fills of `asset_category` in `scope` and `period`, a year or a month
    (`stored.fills`), as `scope` keeps them (`Scope.read`)."""
    return scope.read(fills(conn, categories={asset_category}, ids=scope.fill_ids,
                            period=period))


def same_session(
    conn: sqlite3.Connection,
    period: str | None,
    *,
    today: date,
    asset_category: str = ibkr.OPT,
    scope: Scope = EVERYTHING,
) -> ProvisionalSays | None:
    """The provisional sentence (`stored.provisional`) over the executions
    `month_stats` reads for the same period, category and scope, or None when none
    of them is same-session. It counts each execution whole, as the statement
    settles it: of a reversal the scope keeps the opening half of, it counts the
    close too, unpriced while the execution is."""
    return provisional(conn, today=today, categories={asset_category}, ids=scope.fill_ids,
                       period=period)["says"]


#: What the P&L figures are, as both surfaces state it beside them: the rule
#: `month_stats` books by.
PNL_RULE = ("P&L is IBKR's per-fill realisation, net of commission, on the day each "
            "fill trades, so a partial close counts the day it fills.")

#: What a close is, as the page and the terminal state it beside the figures that
#: count them: the rule `_close_of` keys a close by, and the fills it skips.
CLOSE_RULE = ("A close is one order's closing fills on one contract on one trade day, "
              "counted once its P&L is known: each time you close all or part of a "
              "contract counts once, an order filled in several parts is one close, one "
              "still working the next day is a close on each day it fills, and a strangle "
              "bought back is two.")


def _close_of(fill: Fill) -> tuple[Any, ...] | None:
    """The close a fill is part of (see the module docstring), or None for an
    opening or unpriced fill. Shared with the strategy ranking, so the two count
    the same closes."""
    if not ibkr.closes(fill.open_close) or fill.realized_pnl is None:
        return None
    return (order_of(fill.account_id, fill.ib_order_id, fill.trade_id), fill.conid,
            booked_on(fill.trade_date, fill.date_time))


@dataclass(slots=True)
class DayPnl:
    day: str
    trades: int = 0
    #: Realised P&L IBKR booked on the day's fills. It is an estimate while it
    #: holds a close the journal priced from the fills.
    realized: Money = Money.restated(0.0)
    #: What the period's fills booked from its first day through this one: the
    #: equity curve's point.
    cumulative: Money = Money.restated(0.0)

    @property
    def is_green(self) -> bool:
        return self.realized.base > 0

    @property
    def is_red(self) -> bool:
        return self.realized.base < 0


@dataclass(slots=True)
class MonthStats:
    month: str            #: "YYYY-MM", "YYYY" for an annual row, or "ALL"
    asset_category: str = ibkr.OPT

    total_trades: int = 0          #: fills
    orders: int = 0
    #: Realised P&L IBKR booked on the period's fills, already net of
    #: commission.
    net_pnl: Money = Money.restated(0.0)
    #: Commission IBKR billed on the period's fills, as a cost (a credit is
    #: negative), on each fill's trade date. A closing fill's realised P&L
    #: already nets the opening fill's commission, so a month that opens a
    #: position bills it here and the month that closes it nets it again in
    #: `net_pnl`. That is what the statement shows, month by month.
    commissions: Money = Money.restated(0.0)

    #: Closes, as the module docstring defines one.
    closes: int = 0
    #: Of `closes`, those that netted up and those that netted down. A scratch is
    #: neither, so the two need not sum to it.
    wins: int = 0
    losses: int = 0
    #: None -- not zero -- when nothing won or lost: an average of no outcomes
    #: is undefined, and zero would read as a break-even trade.
    avg_win: Money | None = None
    avg_loss: Money | None = None
    #: The mean outcome over every close, wins, losses and scratches
    #: together. None under the rule above: no close, no average.
    avg_pnl: Money | None = None
    #: Gross won over gross lost, both in base. None when nothing was lost -- the
    #: ratio is then infinite, and a very large finite number would read as a
    #: measurement rather than as the absence of a denominator. Summed from the
    #: same `won` and `lost` lists the averages divide, so it cannot disagree
    #: with the Avg Win and Avg Loss tiles beside it.
    profit_factor: float | None = None
    #: The single best and worst closes. None when nothing won or lost,
    #: under the averages' rule. Chosen from the same `won` and `lost` lists, so
    #: the largest win can never be smaller than Avg Win beside it.
    largest_win: Money | None = None
    largest_loss: Money | None = None

    #: Net Asset Value at the period's end, from the newest equity summary on
    #: or before it. None when the Flex query template does not have the
    #: "Net Asset Value (NAV) in Base" section enabled -- unavailable, not zero.
    net_liq_base: float | None = None
    #: The summary date the figure came from, so a stale NAV is labelled.
    net_liq_date: str | None = None

    days: list[DayPnl] = field(default_factory=list)
    #: What the fills booked in each calendar month the days fall in: the
    #: Calendar's grid is one month, which under All time is not the period.
    months: dict[str, Money] = field(default_factory=dict)

    @property
    def win_rate(self) -> float | None:
        return win_rate(self.wins, self.losses)

    @property
    def green_days(self) -> int:
        return sum(1 for d in self.days if d.is_green)

    @property
    def red_days(self) -> int:
        return sum(1 for d in self.days if d.is_red)

    @property
    def gain_pct_of_net_liq(self) -> float | None:
        if not self.net_liq_base:
            return None
        # Base over base: NAV arrives from IBKR in base only (the section is
        # EquitySummaryByReportDateInBase), so the ratio has no native form.
        return self.net_pnl.base / self.net_liq_base * 100.0


def available_months(
    conn: sqlite3.Connection,
    asset_category: str = ibkr.OPT,
    scope: Scope = EVERYTHING,
) -> list[str]:
    """Months with at least one trade in scope, newest first.

    Scoped, so the month dropdown cannot offer a month that the active filter
    has emptied -- picking one would show a blank dashboard and look broken.
    """
    months = {(booked_on(f.trade_date, f.date_time) or "")[:7]
              for f in _fills(conn, scope, asset_category)}
    return sorted(months - {""}, reverse=True)


def available_years(conn: sqlite3.Connection) -> list[str]:
    """Years with at least one options trade, newest first.

    Unscoped, unlike `available_months`: the only caller is the Annual tab,
    which shows no filter bar and so must not narrow. See `build_state`.
    """
    years = {d[:4] for d in (booked_on(f.trade_date, f.date_time) for f in _fills(
        conn, EVERYTHING, ibkr.OPT)) if d}
    return sorted(years, reverse=True)


def annual_stats(conn: sqlite3.Connection) -> list[MonthStats]:
    """One `MonthStats` per calendar year of options trading, newest first.

    Each year is `month_stats` over a year-wide period rather than a separate
    aggregation, so a change to how P&L or win rate is counted lands on the
    monthly and annual views together. A year with fills but nothing closed
    still gets a row: "traded, decided nothing" is a real outcome and hiding
    it would make the years stop accounting for all the activity.

    Takes no scope, unlike `month_stats`. The Annual tab renders no
    filter bar, and a tab whose numbers move with a control it does not display
    leaves the reader nothing to explain the change with. A scope parameter here
    would be an unused hook inviting exactly that.
    """
    return [month_stats(conn, year) for year in available_years(conn)]


def monthly_stats(conn: sqlite3.Connection) -> list[MonthStats]:
    """One `MonthStats` per calendar month of options trading, newest first.

    Unscoped for the same reason as `annual_stats`: it feeds the Annual tab,
    which carries no filter.
    """
    return [month_stats(conn, month) for month in available_months(conn)]


def odte_cohorts(
    conn: sqlite3.Connection, report: HistoryReport,
) -> tuple[MonthStats, MonthStats]:
    """0DTE against everything else, over the whole journal.

    A pair because a 0DTE win rate in isolation says nothing: the question is
    whether same-day expiries did better or worse than the rest of the book.

    Each side is `month_stats` over a scope, so it counts closes, P&L and
    commission by the Dashboard's rule, and the two add up to its all-time
    figures, a partial close on a position still open included.
    """
    def side(keeps: Callable[[Episode], bool]) -> MonthStats:
        return month_stats(conn, None, asset_category=report.asset_category,
                           scope=keeping(report, keeps))

    return side(is_odte), side(lambda episode: not is_odte(episode))


def _net_liq_for(
    conn: sqlite3.Connection, period: str | None
) -> tuple[float | None, str | None]:
    """NAV at a period's end: each account's newest equity summary on or before
    it (`stored.newest_navs`), summed, and the newest of their dates, so the
    display can say how stale the figure is."""
    navs = newest_navs(conn, period)
    if not navs:
        return None, None
    return (sum(nav.total for nav in navs),
            max(nav.report_date for nav in navs))


def month_stats(
    conn: sqlite3.Connection,
    period: str | None,
    *,
    asset_category: str = ibkr.OPT,
    scope: Scope = EVERYTHING,
) -> MonthStats:
    """Statistics for one period, or for everything when `period` is None.

    `period` is a month ("2025-03") or a whole year ("2025"). Period figures
    only: what is open now is the open book's (`open_book`).

    `days` is realised P&L and fill count per calendar day, ascending, so a day
    holding only opening fills shows activity and no P&L.
    """
    stats = MonthStats(month=period or "ALL", asset_category=asset_category)

    orders: set[OrderId] = set()
    #: Rows, not running totals, so every figure here is charged by one rule,
    #: `Money.charged`, from the fills that contributed.
    fill_commission: list[Money | None] = []
    fill_pnl: list[Money | None] = []
    #: The P&L rows of each close (see the module docstring).
    closing: dict[tuple[Any, ...], list[Money | None]] = {}
    ledger: dict[str, list[Money | None]] = {}
    for fill in _fills(conn, scope, asset_category, period):
        stats.total_trades += 1
        orders.add(order_of(fill.account_id, fill.ib_order_id, fill.trade_id))
        pnl = fill.realized_pnl
        fill_pnl.append(pnl)
        close = _close_of(fill)
        if close is not None:
            closing.setdefault(close, []).append(pnl)
        fill_commission.append(fill.commission)
        day = booked_on(fill.trade_date, fill.date_time)
        if day is not None:
            ledger.setdefault(day, []).append(pnl)
    stats.orders = len(orders)
    stats.commissions = Money.charged(fill_commission)
    stats.net_pnl = Money.charged(fill_pnl)

    closes = list(closing.values())
    won = [rows for rows in closes if Money.charged(rows).base > 0]
    lost = [rows for rows in closes if Money.charged(rows).base < 0]

    def gross(group: list[list[Money | None]]) -> Money:
        # Charged from the fills, not summed from each close's gated `Money`, which
        # cannot tell a native withheld for mixing from one that was never there.
        return Money.charged(row for rows in group for row in rows)

    stats.closes = len(closes)
    stats.wins, stats.losses = len(won), len(lost)
    gross_won, gross_lost = gross(won), gross(lost)
    stats.avg_win = gross_won.per(len(won))
    stats.avg_loss = gross_lost.per(len(lost))
    stats.avg_pnl = gross(closes).per(len(closes))
    stats.profit_factor = gross_won.base / -gross_lost.base if gross_lost.base else None
    stats.largest_win = max(map(Money.charged, won), key=lambda m: m.base, default=None)
    stats.largest_loss = min(map(Money.charged, lost), key=lambda m: m.base, default=None)
    stats.net_liq_base, stats.net_liq_date = _net_liq_for(conn, period)
    # Running and monthly totals add each day's ledger, which a `Charge` can and
    # a gated `Money` cannot, so each is charged from the fills it sums.
    running, months = _Tally(), dict[str, _Tally]()
    for day, rows in sorted(ledger.items()):
        running = running.plus(rows)
        months[day[:7]] = months.get(day[:7], _Tally()).plus(rows)
        stats.days.append(DayPnl(day=day, trades=len(rows), realized=Money.charged(rows),
                                 cumulative=running.money))
    stats.months = {month: tally.money for month, tally in months.items()}
    return stats


@dataclass(frozen=True, slots=True)
class _Tally:
    """Fills' figures added up as they arrive, to the figure `Money.charged` gives
    over all of them."""

    charge: Charge = field(default_factory=Charge)
    estimated: bool = False

    def plus(self, rows: list[Money | None]) -> _Tally:
        held = [row for row in rows if row is not None]
        return _Tally(self.charge + Charge.of((m.base, m.native, m.currency) for m in held),
                      self.estimated or any(m.estimated for m in held))

    @property
    def money(self) -> Money:
        return replace(self.charge.money, estimated=self.estimated)


class StrategyRank(TypedDict):
    """A strategy and what its closes booked in the period (`strategy_ranking`)."""

    label: str
    pnl: MoneyData
    decided: int


class Ranking(TypedDict):
    best: StrategyRank | None
    worst: StrategyRank | None


def strategy_ranking(
    conn: sqlite3.Connection,
    period: str | None,
    *,
    shapes: Mapping[str, str],
    asset_category: str,
    scope: Scope,
) -> Ranking:
    """The best and worst strategy by what IBKR booked in `period`.

    A strategy is the shape a position was OPENED as, the name its Trades card
    carries, and `shapes` maps each closing fill's trade id to it
    (`strategies.fill_shapes`). Its figure is the sum of its closes in the
    period, counted as `month_stats` counts them, so the strategies sum to Net
    P&L and a position still open ranks by what it has booked. Summed rather
    than averaged: one lucky trade should not top a strategy that earned more
    across twenty. `decided` is how many closes that is.

    `worst` is None when only one strategy closed anything: it would repeat
    `best`. Ties break on the label, so the answer is stable.
    """
    closes: dict[str, dict[tuple[Any, ...], list[Money | None]]] = {}
    for fill in _fills(conn, scope, asset_category, period):
        close = _close_of(fill)
        shape = shapes.get(str(fill.trade_id))
        if close is None or shape is None:
            continue
        closes.setdefault(shape, {}).setdefault(close, []).append(fill.realized_pnl)
    if not closes:
        return {"best": None, "worst": None}
    totals = {shape: (Money.charged(r for rows in by_close.values() for r in rows),
                      len(by_close))
              for shape, by_close in closes.items()}
    ranked = sorted(totals.items(), key=lambda kv: (-kv[1][0].base, kv[0]))

    def entry(label: str, total: tuple[Money, int]) -> StrategyRank:
        return {"label": label, "pnl": total[0].payload(), "decided": total[1]}

    return {
        "best": entry(*ranked[0]),
        "worst": entry(*ranked[-1]) if len(ranked) > 1 else None,
    }


class DayData(TypedDict):
    """One session of a period (`stats_data`)."""

    day: str
    trades: int
    realized: MoneyData
    pnl_estimated: bool
    cumulative: MoneyData
    green: bool
    red: bool


class MonthTally(TypedDict):
    """One month of a period: what it booked and its green and red days."""

    realized: MoneyData
    green_days: int
    red_days: int


class PeriodData(TypedDict):
    """One period's row as Annual and Monthly print it (`period_data`)."""

    month: str
    total_trades: int
    orders: int
    net_pnl: MoneyData
    commissions: MoneyData
    closes: int
    wins: int
    losses: int
    win_rate: float | None
    avg_win: MoneyData | None
    avg_loss: MoneyData | None
    green_days: int
    red_days: int


class StatsData(PeriodData):
    """One period's figures (`stats_data`): a period row, and what the Dashboard
    prints of the period beyond it."""

    asset_category: str
    avg_pnl: MoneyData | None
    profit_factor: float | None
    largest_win: MoneyData | None
    largest_loss: MoneyData | None
    net_liq_base: float | None
    net_liq_date: str | None
    gain_pct_of_net_liq: float | None
    days: list[DayData]
    months: dict[str, MonthTally]


def period_data(stats: MonthStats) -> PeriodData:
    """One period's row, the computed properties `asdict` would drop included."""
    return {
        "month": stats.month,
        "total_trades": stats.total_trades,
        "orders": stats.orders,
        "net_pnl": stats.net_pnl.payload(),
        "commissions": stats.commissions.payload(),
        "closes": stats.closes,
        "wins": stats.wins,
        "losses": stats.losses,
        "win_rate": stats.win_rate,
        "avg_win": None if stats.avg_win is None else stats.avg_win.payload(),
        "avg_loss": None if stats.avg_loss is None else stats.avg_loss.payload(),
        "green_days": stats.green_days,
        "red_days": stats.red_days,
    }


def stats_data(stats: MonthStats) -> StatsData:
    """One period's figures: its row (`period_data`) and the rest of what the
    Dashboard prints of it."""
    return {
        **period_data(stats),
        "asset_category": stats.asset_category,
        "avg_pnl": None if stats.avg_pnl is None else stats.avg_pnl.payload(),
        "profit_factor": stats.profit_factor,
        "largest_win": None if stats.largest_win is None else stats.largest_win.payload(),
        "largest_loss": None if stats.largest_loss is None else stats.largest_loss.payload(),
        "net_liq_base": stats.net_liq_base,
        "net_liq_date": stats.net_liq_date,
        "gain_pct_of_net_liq": stats.gain_pct_of_net_liq,
        "days": [
            {"day": d.day, "trades": d.trades, "realized": d.realized.payload(),
             "pnl_estimated": d.realized.estimated, "cumulative": d.cumulative.payload(),
             "green": d.is_green, "red": d.is_red}
            for d in stats.days
        ],
        "months": {
            month: {"realized": total.payload(),
                    "green_days": sum(d.is_green for d in stats.days if d.day[:7] == month),
                    "red_days": sum(d.is_red for d in stats.days if d.day[:7] == month)}
            for month, total in stats.months.items()
        },
    }


class AnnualTotal(PeriodData):
    """The Annual table's total row (`annual_total`)."""

    #: Over every fill the table's rows are made of.
    same_session: ProvisionalSays | None


def annual_total(conn: sqlite3.Connection, *, today: date) -> AnnualTotal:
    """Every options fill, all time and unscoped like the year rows, so the table
    adds up, and the provisional sentence over them."""
    return {**period_data(month_stats(conn, None)),
            "same_session": same_session(conn, None, today=today)}


class Cohort(TypedDict):
    """The figures a cohort box shows (`cohort_data`)."""

    closes: int
    total_trades: int
    wins: int
    losses: int
    win_rate: float | None
    net_pnl: MoneyData
    avg_pnl: MoneyData | None


def cohort_data(stats: MonthStats) -> Cohort:
    """The figures a cohort box shows, as `stats_data` states them."""
    view = stats_data(stats)
    return {"closes": view["closes"], "total_trades": view["total_trades"],
            "wins": view["wins"], "losses": view["losses"], "win_rate": view["win_rate"],
            "net_pnl": view["net_pnl"], "avg_pnl": view["avg_pnl"]}


class Scoreboard(TypedDict):
    """The `stats_data` figures the history block prints under its episodes."""

    net_pnl: MoneyData
    commissions: MoneyData
    closes: int
    wins: int
    losses: int
    win_rate: float | None


class OpenEpisodeData(EpisodeData):
    """An open episode, keyed by its position as every position is."""

    position_key: str


class HistoryNote(TypedDict):
    """What the state payload carries of the history (`history_note`)."""

    #: `history.RECORD_MEANS`, for the records Holdings and `optjournal history` show.
    records: dict[str, str]


def history_note() -> HistoryNote:
    """The words a position's record is explained in, which Holdings prints."""
    return {"records": RECORD_MEANS}


class HistoryData(HistoryNote):
    """One position category's history, or several as one (`history_data`)."""

    asset_category: str
    base_currency: str
    snapshot_date: str | None
    partial_record: int
    snapshot_decided: int
    closed: list[EpisodeData]
    open: list[OpenEpisodeData]
    totals: Scoreboard
    #: How much of its categories' fills is same-session rather than settled.
    provisional: Provisional


def _summed(parts: Sequence[MonthStats]) -> MonthStats:
    """Several categories' scoreboards as one: each figure of a `Scoreboard` added."""
    first = parts[0]
    return MonthStats(
        month=first.month, asset_category=first.asset_category,
        net_pnl=Money.summed(p.net_pnl for p in parts),
        commissions=Money.summed(p.commissions for p in parts),
        closes=sum(p.closes for p in parts),
        wins=sum(p.wins for p in parts),
        losses=sum(p.losses for p in parts),
    )


def history_data(conn: sqlite3.Connection, reports: Sequence[HistoryReport], *,
                 today: date) -> HistoryData:
    """One position category's history, or several as one (`history.combined`),
    with the scoreboard under it.

    The scoreboard is `month_stats` over each report's category and all time,
    summed, so it is the Dashboard's: a partial close on a position still open
    counts, which a sum over the closed episodes misses.
    """
    report = reports[0] if len(reports) == 1 else combined(list(reports))
    board = stats_data(_summed([
        month_stats(conn, None, asset_category=part.asset_category)
        for part in reports]))
    return {
        "asset_category": report.asset_category,
        "base_currency": report.base_currency,
        "snapshot_date": report.snapshot_date,
        "partial_record": report.partial_record,
        "snapshot_decided": report.snapshot_decided,
        "records": RECORD_MEANS,
        "closed": [episode_data(e) for e in report.closed],
        # Two accounts holding one contract are two open episodes of one conid.
        "open": [{**episode_data(e), "position_key": position_key(e.position)}
                 for e in report.open],
        "totals": {"net_pnl": board["net_pnl"], "commissions": board["commissions"],
                   "closes": board["closes"], "wins": board["wins"], "losses": board["losses"],
                   "win_rate": board["win_rate"]},
        "provisional": provisional(conn, today=today,
                                   categories={part.asset_category for part in reports}),
    }


@dataclass(frozen=True, slots=True)
class OpenBook:
    """What is open now, whatever period is selected: point-in-time figures, which
    no period row carries."""

    #: Open episodes: CONTRACTS, so a strangle is two.
    episodes: int
    #: Net premium sitting in them: positive when short premium was collected,
    #: negative for long debits. Reported so the money excluded from Net P&L is
    #: visible somewhere honest -- collected premium is a liability until the
    #: position closes, not profit. A partial close has already put its share in
    #: Net P&L, so that share is taken back out here and no cash is in both.
    premium: Money
    #: Those of them whose cost no record states (`history.Episode.premium`), left
    #: out of `premium` rather than counted as nothing.
    unknown: int
    #: The POSITIONS those contracts form (`campaigns.position_count`).
    positions: int


def open_book(book: Book, scope: Scope) -> OpenBook:
    """The open episodes of `book` that `scope` keeps, and the positions they form."""
    held = [e for e in book.report.open if scope.has_episode(e)]
    premiums = [e.premium for e in held]
    return OpenBook(episodes=len(held), premium=Money.charged(premiums),
                    unknown=sum(p is None for p in premiums),
                    positions=position_count(book.campaigns, in_scope=scope.has_episode))


class DashboardData(StatsData):
    """The Dashboard's period (`dashboard_data`): a period row, with the open book
    and the period's best and worst strategy."""

    open_episodes: int
    open_premium: MoneyData
    #: The open contracts left out of `open_premium`, their cost unknown.
    open_premium_unknown: int
    open_positions: int
    best_strategy: StrategyRank | None
    worst_strategy: StrategyRank | None
    #: Over the period's fills.
    same_session: ProvisionalSays | None


def dashboard_data(conn: sqlite3.Connection, period: str | None, book: Book, *,
                   scope: Scope, shapes: Mapping[str, str], today: date) -> DashboardData:
    """The Dashboard's block: `book`'s category over `period`, what `scope` keeps
    of it, beside its open book, the period's best and worst strategy
    (`strategy_ranking`, over the cards' opening shapes `shapes`) and the
    provisional sentence over its fills."""
    category = book.report.asset_category
    held = open_book(book, scope)
    ranking = strategy_ranking(conn, period, shapes=shapes, asset_category=category,
                               scope=scope)
    return {
        **stats_data(month_stats(conn, period, asset_category=category, scope=scope)),
        "open_episodes": held.episodes,
        "open_premium": held.premium.payload(),
        "open_premium_unknown": held.unknown,
        "open_positions": held.positions,
        "best_strategy": ranking["best"],
        "worst_strategy": ranking["worst"],
        "same_session": same_session(conn, period, today=today, asset_category=category,
                                     scope=scope),
    }
