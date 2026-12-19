"""What `/api/state` and `/api/pulse` answer: the page's payload, built once
per request.

The page reads a single /api/state payload rather than one endpoint per panel,
so one round trip serves every panel and the panels can never disagree with
each other.

Each block is one call to the builder in the module that owns its concept, made
inside one read unit (`db.read`). Each category the payload shows is derived
once (`cards.Books`) and handed to every builder that reads it, and every block
is complete when it is built.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TypedDict

from optjournal import cards, clock, ibkr, install, replay
from optjournal import settings as prefs
from optjournal.archive import StatementRow, statements_data
from optjournal.campaigns import open_by_underlying
from optjournal.cards import Logbook
from optjournal.collateral import Collateral
from optjournal.collection import (
    DEMO_SAYS,
    CollectionData,
    SchedulerData,
    collection_status,
    jobs_data,
)
from optjournal.config import Home, current_version
from optjournal.costs import CostsBlock, costs_data
from optjournal.db import accounts, data_version, read
from optjournal.events import WEEKS, MarketWeek, market_data
from optjournal.fills import position_key
from optjournal.flex import SyncData, sync_data
from optjournal.install import InstallData
from optjournal.jobs import Role, job_for
from optjournal.ledger import NEVER_RAN, as_found, fold
from optjournal.nav import Allocation, Portfolio, allocation_data, portfolio_data
from optjournal.odte import OdteData, odte_data
from optjournal.replay import ReplayData
from optjournal.runner import declined, once_says
from optjournal.scheduler import Scheduler
from optjournal.scope import (
    ALL_TIME,
    EVERYTHING,
    Controls,
    TradeTypeData,
    controls_data,
    resolve,
    trade_types_data,
)
from optjournal.stats import (
    CLOSE_RULE,
    PNL_RULE,
    AnnualTotal,
    DashboardData,
    HistoryNote,
    PeriodData,
    StatsData,
    annual_stats,
    annual_total,
    available_months,
    dashboard_data,
    history_note,
    month_stats,
    monthly_stats,
    period_data,
    stats_data,
)
from optjournal.stored import (
    BookData,
    FxData,
    ReplayablePosition,
    book_data,
    category_counts,
    coverage,
    fx_data,
    option_book,
    orders,
    position_marks,
    position_of,
    replayable_positions,
)
from optjournal.strategies import (
    EventData,
    HoldingCard,
    JournalData,
    LifecycleData,
    book_cards,
    calendar_events,
    event_data,
    fill_shapes,
    holdings_data,
    journal_data,
    lifecycle_data,
    position_groups,
)
from optjournal.sync import HistoryPlan, history_plan_data
from optjournal.synthetic import is_demo
from optjournal.watchlist import WatchRow, WatchRules, rules_data, watchlist_data


@dataclass(frozen=True)
class ServeConfig:
    """How one journal is served, as far as the payload needs it, bound at
    `web.serve()` time; what only the server holds is `web.WebConfig`'s.

    Injected per instance rather than written onto the handler class. Class
    attributes are process-global mutable state: two `serve()` calls in one
    process (which the test suite performs routinely) would silently
    reconfigure each other's handlers, and nothing marks the writes as the
    dependency wiring they are. A frozen dataclass makes the wiring explicit and
    local to one server: each field is bound once, though the scheduler it holds
    changes as it runs.
    """

    home: Home
    #: ONLY the `--query-id` `serve` was given, the argument step of the
    #: precedence. Never the stored id, which the settings page can change while
    #: this runs; `settings()` resolves the rest per request.
    query_id: str | None
    #: This server's scheduler, so a settings save can ask it to collect now
    #: (`web._collect_now`). None with `--no-scheduler`, and for the demo journal.
    collector: Scheduler | None = None

    def settings(self) -> prefs.Settings:
        """The served journal's preferences, read per request rather than frozen
        here, because the settings page can save a query id while this process
        runs, and telling the reader to restart after saving is not a workable
        answer."""
        return prefs.read(self.home, query_id=self.query_id)



class State(TypedDict):
    """The page's payload (`build_state`): one block per concept, each built by the
    module that owns it."""

    version: str
    #: The code on disk is newer than the code this process runs. Not
    #: `restart_needed`, which the previous release's page requires before it
    #: draws, so a tab of it left open raises its restart banner here.
    code_changed: bool
    generated_at: str
    clock: clock.Clock
    stamp: str
    dev: bool
    account_count: int
    db: str
    archive: str
    months: list[str]
    month_range: list[str]
    selected_month: str | None
    current_month: str | None
    trade_type: str
    trade_type_label: str
    trade_types: list[TradeTypeData]
    controls: Controls
    close_rule: str
    pnl_rule: str
    stats: DashboardData
    #: The selected month's whole year, for the Dashboard's year scorecard.
    #: None under All time, which has no year.
    year: StatsData | None
    positions: list[ReplayablePosition]
    book: BookData
    allocation: Allocation
    portfolio: Portfolio
    strategies: list[EventData]
    lifecycles: list[LifecycleData]
    holdings: list[HoldingCard]
    replays: dict[str, ReplayData]
    history: HistoryNote
    statements: list[StatementRow]
    market: list[MarketWeek]
    watchlist: list[WatchRow]
    watch_rules: WatchRules
    scheduler: SchedulerData
    history_plan: HistoryPlan
    logbook: Logbook
    journal: JournalData
    annual: list[PeriodData]
    monthly: list[PeriodData]
    annual_total: AnnualTotal
    odte: OdteData
    fx: FxData
    broker_costs: CostsBlock
    settings: prefs.StateSettings
    install: InstallData
    sync: SyncData
    collection: CollectionData


class Pulse(TypedDict):
    """What an open page checks every minute (`pulse_state`)."""

    stamp: str
    clock: clock.Clock
    collection: CollectionData


def build_state(
    cfg: ServeConfig,
    *,
    month: str = ALL_TIME,
    trade_type: str | None = None,
    cost_scope: list[str] | None = None,
) -> State:
    """Everything the page renders for the journal `cfg` serves, in one JSON-safe
    payload.

    Every preference is resolved from the served journal's settings, read once,
    so the payload never mixes two saves. Whether this server runs a scheduler
    (`cfg.collector`) is read too, so a journal a scheduler once fed, served with
    `--no-scheduler`, does not read "stalled".

    Opens its own connection: sqlite3 objects cannot cross threads, and the
    server is threaded.

    `month`, `trade_type` and `cost_scope` are the request's view, spelled as the
    page spells them and resolved once (`scope.resolve`). The blocks the trade
    type views read its category and keep what it keeps; the rest stay on the
    journal's home category.
    """
    # The journal's home category: the page asks for no other.
    asset_category = ibkr.OPT
    served = cfg.home
    db_path, archive_dir = served.journal, served.archive
    preferences = cfg.settings()
    in_force = preferences.query_id.value
    # Before the job rows, so a requested run that ends meanwhile is in them or
    # still requested: read after them, it could be neither.
    requested = bool(cfg.collector and cfg.collector.requested)
    # One read transaction, so the stamp and every figure are one commit's.
    with read(db_path) as conn:
        stamp = data_stamp(conn)
        # One instant for the whole payload, so no two blocks disagree about now,
        # and one day, the market's.
        now = clock.now()
        today = clock.today(now)
        # Every category the payload reads, each derived once, when first read:
        # the home one, the one the Trade Types control views, and the two the
        # journal files on.
        books = cards.Books(conn)
        chosen = resolve(conn, books.report, today=today, month=month,
                         trade_type_key=trade_type, cost=cost_scope)
        view_category, scope = chosen.trade_type.category, chosen.scope
        home, view = books[asset_category], books[view_category]
        report = home.report
        browsable, selected = chosen.months, chosen.period
        # One fetch, two lenses: `strategies` and `lifecycles` present the same
        # orders.
        view_orders = orders(conn, view_category)
        # The open and the close of one position share an episode, so they are
        # one card. The union is `campaigns.link`'s, shared with the
        # open-position count.
        view_cards = position_groups(view.campaigns, view_orders,
                                     marks=position_marks(conn, view_category),
                                     in_scope=scope.keeps)
        # The write-ups the cards show, and what each card the lifecycles draw may
        # be linked with, by the rules a link is refused by: within the viewed
        # category, as a link joins two cards of one.
        shown = cards.shown(conn, books)
        candidates = cards.link_candidates(conn, view.campaigns, shown.entries)
        # Holdings groups its rows under the home category's cards whatever the
        # trade type: the Trades tab's own when it draws them unscoped.
        home_cards = view_cards if view is home and scope is EVERYTHING else position_groups(
            home.campaigns, view_orders if view is home else orders(conn, asset_category),
            marks=position_marks(conn, asset_category))
        collateral = Collateral(conn, home_cards)
        same_cards = view_cards is home_cards
        home_cards = collateral.apply(home_cards)
        if view is home:
            view_cards = home_cards if same_cards else collateral.apply(view_cards)
        # Each row of the book is grouped under the card its position's newest
        # episode is on, and Holdings names those and the open cards.
        book, newest = option_book(conn), report.newest()
        claims = book_cards(home_cards, {p: newest[p] for p in map(position_of, book)})
        claimed = {card.anchor for card in claims.values()}
        held = [card for card in home_cards if not card.is_decided or card.anchor in claimed]
        replays, of_position = replay.replays(conn, view_cards, book, holdings=held,
                                              claims=claims, now=now)
        base = report.base_currency
        counts = category_counts(conn)
        named = accounts(conn)
        scheduler = jobs_data(conn, now=now, home=served, scheduled=cfg.collector is not None)
        history_job = job_for(Role.HISTORY)
        state: State = {
            "version": current_version(),
            # The code on disk is newer than the code this process runs, so every
            # figure below may come from the old version. See `_CODE_MTIME`.
            "code_changed": _code_mtime() > _CODE_MTIME,
            "generated_at": clock.stamp(now),
            "clock": clock.facts(now),
            # What `/api/pulse` is compared against: see `data_stamp`.
            "stamp": stamp,
            # Developer-only surfaces on? Resolved per request from the env var or
            # the stored flag (`settings.Settings.dev`), never from the request.
            "dev": preferences.dev,
            # How many accounts the statements name, which the view options print.
            "account_count": len(named),
            "db": str(db_path),
            "archive": str(archive_dir),
            "months": available_months(conn, view_category, scope),
            "month_range": browsable,
            "selected_month": selected,
            # The month today falls in, which `month=current` selects.
            "current_month": browsable[0] if browsable else None,
            "trade_type": chosen.trade_type.key,
            "trade_type_label": chosen.trade_type.label,
            "trade_types": trade_types_data(books.report, counts),
            "controls": controls_data(),
            # What a close is, for every figure that counts them.
            "close_rule": CLOSE_RULE,
            # What the P&L figures are, beside it.
            "pnl_rule": PNL_RULE,
            # The Dashboard's period, beside the open book and the strategy
            # ranking, which need the cards: a close is ranked under its card's
            # opening shape. A period row of Annual or Monthly has none of them.
            "stats": dashboard_data(conn, selected, view, scope=scope,
                                    shapes=fill_shapes(view_cards), today=today),
            # The selected month's whole year over the same scope, under it.
            "year": stats_data(month_stats(conn, selected[:4],
                                           asset_category=view.report.asset_category,
                                           scope=scope)) if selected else None,
            # Each row with the key of the replay it opens, its card's or its own, how
            # much of its position the archive holds (`Verdict.record`) and whether
            # it is still held: its newest episode's, the closed one for a row fills
            # have closed since its snapshot.
            "positions": replayable_positions(conn, of_position, {
                position_key(position): e.verdict.record for position, e in newest.items()},
                {position_key(position) for position, e in newest.items() if not e.is_closed}),
            "book": book_data(conn),
            "allocation": allocation_data(conn),
            # Net liquidation over time against the money put in, for the
            # Portfolio tab. All-time and unfiltered like `allocation`: an
            # account's value is not something a trade-type filter narrows.
            "portfolio": portfolio_data(conn),
            # The same orders folded into the strategies they were placed
            # as (a strangle sold as two same-second orders is one group), and
            # never across two campaigns, so two positions expiring together
            # are not labelled one strategy.
            "strategies": [event_data(event) for event in calendar_events(
                view.campaigns, view_orders, scope.read(view.fills))],
            "lifecycles": [lifecycle_data(card, candidates, today=today)
                           for card in view_cards],
            "holdings": holdings_data(held, claims, book),
            "replays": replays,
            "history": history_note(),
            "statements": statements_data(archive_dir, conn),
            # Read-only: a page load never fetches the calendar. The daily
            # `market` job does (and Refresh, by hand), because the feed rate
            # limits (429 with a retry-after) and a tab reload is not a reason to
            # spend a request against it.
            "market": [market_data(conn, now=now, week=week)
                       for week in range(len(WEEKS))],
            # Prices and realised vol from bars already stored, so this
            # spends nothing. The daily `bars_daily` job is what fills them in.
            "watchlist": watchlist_data(conn, home.campaigns, now=now),
            "watch_rules": rules_data(),
            "scheduler": scheduler,
            "history_plan": history_plan_data(conn, when=once_says(
                history_job, as_found(served, fold(conn).get(history_job.name, NEVER_RAN)),
                scheduled=cfg.collector is not None),
                declined=DEMO_SAYS if declined(history_job, named) else None),
            # The header's dateline. Deliberately outside `stats`:
            # how long the log has been kept is a fact about the JOURNAL, not
            # about a selected month or a trade-type scope, and the header does
            # not display the filter it would move with. Its open book is the
            # HOME category's for the same reason, whatever the trade type.
            "logbook": cards.logbook_data(conn, today=today,
                                          carrying=list(open_by_underlying(home.campaigns))),
            # What the reader wrote, by decision anchor. The whole map in one
            # payload because the Trades tab asks "was this written up" per card.
            "journal": journal_data(conn, shown, cards=view_cards, today=today,
                                    prompts=preferences.journal_prompts),
            # Annual is all-time by construction and ignores both filters. The
            # month selector because a year-by-year table filtered to one month
            # would have a single row -- and the trade-type scope because this tab
            # renders no filter bar. A tab whose numbers move with a control it
            # does not display gives the reader nothing to explain the change
            # with, which is the same failure as a total that silently spans a
            # wider scope than its label.
            "annual": [period_data(s) for s in annual_stats(conn)],
            "monthly": [period_data(s) for s in monthly_stats(conn)],
            # The Annual table's total row, unscoped like the year rows so the
            # table adds up. Deliberately not `stats` at All time, which is the
            # Dashboard's figure and therefore scoped.
            "annual_total": annual_total(conn, today=today),
            "odte": odte_data(conn, report, now=now),
            "fx": fx_data(conn, base),
            "broker_costs": costs_data(conn, chosen, books.report),
            "settings": preferences.state_data(),
            "install": install.install_data(served),
            "sync": sync_data(archive_dir, in_force),
            "collection": _collection(conn, scheduler, now=now, preferences=preferences,
                                      requested=requested),
        }
    return state


def data_stamp(conn: sqlite3.Connection) -> str:
    """What moves when something the page shows changed outside the page: the
    journal's data version (`db.data_version`), which every write that changed a
    row moves, a command's as much as a run's, and a write that changed nothing
    does not, so it reloads nothing.

    Never the ledger, whose heartbeat moves every minute and would reload an idle
    page with it.
    """
    return str(data_version(conn))


def pulse_state(cfg: ServeConfig) -> Pulse:
    """What an open page checks every minute (`GET /api/pulse`): `stamp`, to
    reload when the data moved, and `collection`, which moves with the clock
    alone (a sync failing overnight, a scheduler that stopped) and is cheap.

    A full `/api/state` every minute would cost the whole payload and a redraw
    for the few times a day anything changes.
    """
    preferences = cfg.settings()
    # Before the job rows, as `build_state` reads it.
    requested = bool(cfg.collector and cfg.collector.requested)
    with read(cfg.home.journal) as conn:
        stamp = data_stamp(conn)
        now = clock.now()
        return {"stamp": stamp, "clock": clock.facts(now), "collection": _collection(
            conn, jobs_data(conn, now=now, home=cfg.home,
                                 scheduled=cfg.collector is not None), now=now,
            preferences=preferences, requested=requested)}


def _collection(conn: sqlite3.Connection, scheduler: SchedulerData, *, now: datetime,
                preferences: prefs.Settings, requested: bool) -> CollectionData:
    """The header's one answer to "is this journal being fed"
    (`collection_status`) for the journal `conn` reads, as its server runs it
    (`scheduler`) and its `preferences` say: the payload's and the pulse's, which
    the page compares, built alike. `requested` is read before the read
    transaction began (see `build_state`)."""
    return collection_status(scheduler, configured=preferences.collection_configured,
                             demo=is_demo(accounts(conn)), newest=coverage(conn).last,
                             today=clock.today(now), requested=requested,
                             remedy=install.remedy(), token_saved=preferences.token_saved)


#: The folder whose `*.py` files this process imported. The page is re-read per
#: request but the Python is not, so a server left running across a merge serves
#: the new page against the old payload and nothing on screen says so.
_PACKAGE = Path(__file__).resolve().parent


def _code_mtime() -> float:
    return max(p.stat().st_mtime for p in _PACKAGE.glob("*.py"))


#: `_code_mtime()` when this module was imported. Newer on disk means the code
#: changed under a running process, and only a restart loads it.
_CODE_MTIME = _code_mtime()
