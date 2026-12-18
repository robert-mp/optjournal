"""Which bars this journal needs, and fetching them.

``marketdata`` knows how to ask a source for bars, and ``bars`` keeps them. This
module decides which to ask for, from what each reader reads: a replay its
holding's window on its grids (`marketdata.window`, `marketdata.VOL_GRID`), the
watchlist a watched symbol's daily history, the 0DTE tab its two indices. And it
fetches them, through the one path every bar fetch takes (`fetch_requests`).

**The fetch set is derived, not scheduled.** A position's bar window is a
finite, immutable interval -- once a position closes, the bars covering it
never change again. So there is nothing to poll: the manifest falls out of the
positions the accounting layer already computed, the cards and the episodes
they group (``history.build_history``).

Four consequences worth stating because they are easy to "fix" wrongly:

* **A card's span for its underlying, an episode's for its contract.** A
  replay draws a card from its first fill to its last close, on the grid that
  span gives, so its underlying is planned over that span: a roll's holds are
  each short, and planned one by one they would pad a daily chart too little
  and ask for an hourly series it never draws. A contract's own closes are its
  episode's. An option on no card, a contract the archive holds no fills for
  (``Verdict.SNAPSHOT_ONLY``), is planned over its own window, as Holdings
  replays it.

* **Merging is per ``(conid, bar_size)``, never per conid.** One underlying can
  legitimately want two windows at two granularities -- TSLA hourly across a
  five-day short put, and TSLA daily across a LEAP's whole life. Those are
  different keys and both are kept; collapsing them by conid would silently
  pick one and lose the other.

* **A closed hold is planned on past its close.** The replay can draw what
  holding on would have done (`replay.what_if`), for a week of sessions, and the
  source removes an option's history days after it expires, so those bars are
  asked for while they exist, every run while the week runs, and never on the
  day a reader asks (`marketdata.beyond`). Only the END moves: the grid is the
  hold's own, so a replay draws on the grid it drew before.

* **Option legs are daily whatever the window.** Not a policy choice: the
  public source serves option contracts at daily granularity only (an intraday
  request returns an empty series). Underlyings get hourly for a short window
  and daily for a long one, so a five-day trade shows an hourly underlying
  against daily option marks. That asymmetry is real and the chart must say so
  rather than imply the option line has intraday resolution.

**A reference contract is one the journal never traded.** The replay's band is
the underlying's expected move, which the vol AT THE MONEY states, and the
contracts a premium seller holds are far from it: their vols carry the skew, not
the move. So beside each option held, the plan names the put nearest the money
on its expiry (`_references`) and asks for its closes. Three things follow:

* **Its strike is named, not looked up.** The journal holds no option chain, so
  the plan names the roundest strike within reach of the money
  (`marketdata.money_strike`) and the source answers 404 where the exchange
  never listed it. That is no failure (`BarRequest.may_not_exist`): the band
  then reads the vols of the strikes held and says so.

* **Only while its expiry is ahead, or just behind.** The source removes an
  option's chart days after it expires, so a contract never asked for while it
  was listed is gone, and a plan that asked for every one of them would spend a
  run on 404s. Just behind (`EXPIRED_DAYS`), because a 0DTE is first heard of
  the day after it expired, in the statement that reports it.

* **It follows the money.** The money moves, so over a hold the plan names a
  strike for each stretch the last one no longer reaches, each asked only for
  the days it is the nearest.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import TypedDict

from optjournal import clock, ibkr
from optjournal.bars import (
    MoneyReach,
    close_series,
    first_stored,
    fold_watch_bars,
    mark_asked,
    reference_key,
    series_key,
    underlying_conids,
    upsert_bars,
    watch_key,
)
from optjournal.cards import Books
from optjournal.db import open_journal, write
from optjournal.history import Episode
from optjournal.marketdata import (
    SOURCE,
    VOL_GRID,
    Bar,
    BarRequest,
    BarSize,
    beyond,
    context_requests,
    horizon,
    money_strike,
    option_parts,
    option_symbol,
    window,
)
from optjournal.net import FetchError, NotFound
from optjournal.scope import TRADE_TYPES
from optjournal.stored import orders
from optjournal.strategies import position_groups
from optjournal.watchlist import WATCH_LOOKBACK_DAYS, symbols

#: Days after a window's end past which its stored bars are final. See `_settled`.
SETTLED_DAYS = 7

#: What the price source answers for a contract it lists over days it holds no
#: bar of. Measured on 2026-12-10: the TSM December 325 put, first traded on
#: 2026-11-24, asked for the 20th, answered 400 "Data doesn't exist for
#: startDate", where a strike never listed answers 404.
_NO_DATA = 400


class BackfillData(TypedDict):
    """A `BackfillOutcome`, as `optjournal bars --json` publishes it."""

    requested: int
    written: int
    skipped: int
    failures: list[str]


class BarWindow(TypedDict):
    """A window `bars_manifest` derives, as `optjournal bars --dry-run --json`
    publishes it."""

    conid: str
    symbol: str
    bar_size: BarSize
    start: int
    end: int
    kind: str


def window_data(window: BarRequest) -> BarWindow:
    return {"conid": window.conid, "symbol": window.symbol, "bar_size": window.bar_size,
            "start": window.start, "end": window.end, "kind": window.kind}


@dataclass(frozen=True)
class BackfillOutcome:
    """What one `fetch_requests` call did.

    ``skipped`` counts requests with no obtainable bars: the source returned an
    empty series, a historical option endpoint has disappeared after the
    requested window ended, or a contract the plan named itself is not listed or
    did not trade over the days asked for. None is repaired by retrying the rest
    of the same run.
    """

    requested: int = 0
    written: int = 0
    skipped: int = 0
    failures: tuple[str, ...] = ()

    def payload(self) -> BackfillData:
        return {"requested": self.requested, "written": self.written,
                "skipped": self.skipped, "failures": list(self.failures)}


def _watch_request(name: str, conids: Mapping[str, str], moment: datetime) -> BarRequest:
    """A watched symbol's daily window, `WATCH_LOOKBACK_DAYS` back to tomorrow.

    Daily only. A watchlist wants a trend and a volatility, both of which daily
    closes answer; hourly bars for a symbol holding no position would multiply
    requests for a column nobody reads at that resolution.
    """
    return BarRequest(
        conid=watch_key(name, conids), symbol=name, bar_size=BarSize.DAILY,
        start=int((moment - timedelta(days=WATCH_LOOKBACK_DAYS)).timestamp()),
        end=horizon(moment), kind="watchlist",
    )


#: Days after an option's expiry the price source still serves its chart, so a
#: reference on an expiry that far behind is still asked for. Measured on
#: 2026-12-10: a contract expired on the 9th answered, one expired on the 4th did
#: not. Four covers the weekend after a Friday expiry and a run missed on Monday.
EXPIRED_DAYS = 4

#: The right a reference contract is asked for. A put and a call at the money
#: state one vol, so one is enough.
REFERENCE_RIGHT = "P"


def _references(
    closes: list[tuple[int, float]], expiry: int, *, measure: MoneyReach, end: int,
) -> dict[float, tuple[int, int]]:
    """The strikes nearest the money over an expiry's holds, each with the span
    it is asked for: ``{strike: (start, end)}``.

    `closes` are the underlying's settled daily closes on the sessions the expiry
    was held, oldest first, `expiry` its close, as an epoch, and `measure` the
    underlying's reach, which the replay reads the money by too. Each session is
    served by the strike already named that sits nearest its close, when that one
    is within reach (`marketdata.money_reach`, which narrows as the expiry
    nears), and names the roundest one that is (`marketdata.money_strike`)
    otherwise. So a strike's span is the sessions it serves, and one the money
    has left for good stops being asked for, where the whole hold for each would
    ask for every strike a LEAP's underlying ever passed, on every run.

    The strike serving the newest close is asked to `end`, the holds' own: the
    sessions after it have no settled close to name another by yet.
    """
    spans: dict[float, tuple[int, int]] = {}
    newest: float | None = None
    for stamp, spot in closes:
        reach = measure.at(stamp, expiry, spot)
        if reach is None:
            continue
        near = min(spans, key=lambda strike: abs(strike / spot - 1), default=None)
        if near is None or abs(near / spot - 1) > reach:
            near = money_strike(spot, reach)
        if near is None:
            continue
        day = clock.midnight(datetime.fromtimestamp(stamp, clock.MARKET_TZ).date())
        first, _last = spans.get(near, (day, day))
        spans[near] = (first, day + 86400)
        newest = near
    if newest is not None:
        spans[newest] = (spans[newest][0], max(spans[newest][1], end))
    return spans


def _last_expiry(episodes: Iterable[Episode]) -> str | None:
    """The latest expiry of the options among `episodes`, the day the last of a
    card's contracts settles, or None for a card holding no option."""
    days = [parts.expiry for episode in episodes
            if (parts := option_parts(episode.symbol)) is not None]
    return max(days, default=None)


def bars_manifest(
    conn: sqlite3.Connection, *, now: datetime | None = None,
) -> list[BarRequest]:
    """Every (contract, granularity, window) the journal reads: for its positions,
    its watched symbols and the 0DTE tab.

    Windows for the same ``(conid, bar_size)`` that overlap or touch are merged
    to their union, so an overlapping pair becomes one request rather than two.
    Two holds years apart stay two requests: their union would fetch every bar
    between them.
    """
    moment = now or clock.now()
    underlyings = underlying_conids(conn)
    windows: dict[tuple[str, BarSize], list[BarRequest]] = {}

    def held_window(opened_at: str | None, closed_at: str | None,
                    expiry: str | None) -> tuple[BarSize, int, int]:
        """A hold's `window`, on past its close for its what-if (`marketdata.beyond`).

        The GRID is the hold's own: the end moves and the grid does not, so a
        replay draws on the grid it drew before there was a what-if, and on the
        grid its bars were fetched on (`replay.replay_bars` asks `window` too)."""
        grid, start, end = window(opened_at, closed_at, moment)
        return grid, start, max(end, beyond(closed_at, expiry, moment) or end)

    def keep(request: BarRequest) -> None:
        windows.setdefault(request.key, []).append(request)

    def keep_underlying(name: str, opened_at: str | None, closed_at: str | None,
                        expiry: str | None) -> None:
        """A replay's underlying across the span it draws, on the chart's grid and
        on the one the vol solve reads (`replay.replay_bars`, `replay._vol_series`),
        and on past a closed hold for its what-if (`marketdata.beyond`) to the
        `expiry` its last contract settles on. A stock is its own underlying; an
        option whose row names none asks for none."""
        grid, start, end = held_window(opened_at, closed_at, expiry)
        key = series_key(name, underlyings)
        if end > start and name and key:
            for size in dict.fromkeys((grid, VOL_GRID)):
                keep(BarRequest(conid=key, symbol=name, bar_size=size, start=start,
                                end=end, kind="underlying"))

    # Each card's replay is drawn from its first fill to its last close
    # (`replay.replays`), under every trade type that draws it.
    books, on_card = Books(conn), set[int]()
    for trade_type in TRADE_TYPES:
        for card in position_groups(books[trade_type.category].campaigns,
                                    orders(conn, trade_type.category), marks={},
                                    in_scope=trade_type.keeps):
            on_card.update(map(id, card.episodes))
            opening = card.opening
            stated = trade_type.category != ibkr.OPT or all(
                leg.underlying_symbol for leg in opening.legs)
            keep_underlying((opening.underlying or "").strip() if stated else "",
                            opening.first_fill_at, card.closed_at, _last_expiry(card.episodes))
    # Each option's own closes, which the vol solve reads, across its own hold and on
    # past its close for the what-if; and an option on no card (held from before the
    # archive, no fill), replayed alone. Each expiry the source still serves is held
    # over its options' holds, by its root and underlying: what a reference contract
    # is named for (`_references`). Over the holds alone, since the band it reads is
    # drawn over them and no what-if draws one.
    served = int(moment.timestamp()) - EXPIRED_DAYS * 86400
    held_on: dict[tuple[str, str, str], list[tuple[int, int]]] = {}
    for episode in books[ibkr.OPT].report.episodes:
        parts = option_parts(episode.symbol)
        _grid, start, end = window(episode.opened_at, episode.closed_at, moment)
        if end > start:
            keep(BarRequest(conid=episode.conid, symbol=episode.symbol,
                            bar_size=VOL_GRID, start=start,
                            end=held_window(episode.opened_at, episode.closed_at,
                                            parts.expiry if parts else None)[2],
                            kind="option", may_vanish=True))
            expiry = clock.expiry_epoch(parts.expiry) if parts else None
            name = (episode.underlying_symbol or "").strip()
            if parts and expiry is not None and expiry > served and name:
                held_on.setdefault((parts.root, parts.expiry, name), []).append((start, end))
        if id(episode) not in on_card:
            keep_underlying((episode.underlying_symbol or "").strip(),
                            episode.opened_at, episode.closed_at,
                            parts.expiry if parts else None)

    # The put nearest the money on each of those expiries, for the vol the band
    # reads (`replay.MoneyVols`), named from the underlying's closes stored so
    # far: a hold whose underlying is not stored yet names none until it is.
    for (root, day, name), holds in held_on.items():
        key, expiry = series_key(name, underlyings), clock.expiry_epoch(day)
        if key is None or expiry is None:
            continue
        closes = [
            (stamp, close)
            for stamp, close in close_series(
                conn, key, bar_size=VOL_GRID, start=min(start for start, _end in holds),
                end=max(end for _start, end in holds))
            if any(start <= stamp <= end for start, end in holds)
        ]
        spans = _references(closes, expiry, measure=MoneyReach.of(conn, key),
                            end=max(end for _start, end in holds))
        for strike, (first, last) in spans.items():
            symbol = option_symbol(root, day, REFERENCE_RIGHT, strike)
            keep(BarRequest(conid=reference_key(symbol), symbol=symbol, bar_size=VOL_GRID,
                            start=first, end=last, kind="reference", may_vanish=True,
                            may_not_exist=True))

    # Watched symbols: one merely watched is in no position, so only this asks
    # for its bars.
    for name in symbols(conn):
        keep(_watch_request(name, underlyings, moment))

    # Market context for the 0DTE planner: the S&P 500 and the VIX, always.
    # Unconditional -- unlike watched symbols and positions these do not come
    # from the journal, they ARE the market the journal trades in, so the
    # planner should have them on a fresh clone before a single symbol is
    # watched.
    for request in context_requests(moment):
        keep(request)

    merged: list[BarRequest] = []
    for group in windows.values():
        group.sort(key=lambda r: r.start)
        current = group[0]
        for request in group[1:]:
            if request.start <= current.end:
                current = replace(current, end=max(current.end, request.end))
            else:
                merged.append(current)
                current = request
        merged.append(current)
    return sorted(merged, key=lambda r: (r.kind, r.symbol, r.bar_size, r.start))


def backfill_bars(
    db_path: Path,
    *,
    fetch: Callable[..., list[Bar]],
    now: datetime,
) -> BackfillOutcome:
    """Fetch and store every window the manifest names that is not settled."""
    cutoff = int(now.timestamp())
    with open_journal(db_path) as conn:
        due = [r for r in bars_manifest(conn, now=now) if not _settled(conn, r, cutoff)]
    return fetch_requests(db_path, due, fetch=fetch, now=now)


def fetch_watch_bars(
    db_path: Path, symbol: str, *, fetch: Callable[..., list[Bar]], now: datetime,
) -> BackfillOutcome:
    """Fetch one watched symbol's window now: the window and key `bars_manifest`
    gives it, so the job and this call write the same rows. `symbol` is as
    `watchlist.symbol` stored it.

    What adding a symbol calls, so its B-Xtrender, realised vol and changes are
    on screen at once instead of dashes until the next `bars_daily` run.
    """
    with open_journal(db_path) as conn:
        conids = underlying_conids(conn)
    return fetch_requests(db_path, [_watch_request(symbol, conids, now)], fetch=fetch, now=now)


def fetch_requests(
    db_path: Path,
    requests: list[BarRequest],
    *,
    fetch: Callable[..., list[Bar]],
    now: datetime,
) -> BackfillOutcome:
    """Fetch and store `requests` through `fetch` (a server's or a job's
    `feeds.Feeds.bars`), the one path every bar fetch takes. A
    per-request failure is collected rather than raised: one unreachable contract
    should not abandon the rest of the book. Each window is written in a unit of
    its own once it has answered, so no fetch waits with the write lock held.
    """
    cutoff = int(now.timestamp())
    written = skipped = 0
    failures: list[str] = []
    for request in requests:
        try:
            bars = fetch(
                request.symbol,
                bar_size=request.bar_size,
                start=request.start,
                end=request.end,
            )
        except FetchError as exc:
            # Once a window that may vanish is wholly historical, a 404 is data
            # that is gone rather than a broken run, and for a contract the plan
            # named itself it is the exchange never having listed it. Keep it
            # loud for a live option or anything else: it can mean a malformed
            # symbol or a provider outage, which should still fail the job.
            absent = isinstance(exc, NotFound) and (
                request.may_not_exist or (request.may_vanish and request.end <= cutoff))
            # The source's own answer for a contract it lists and holds nothing of
            # over the days asked for, one that first traded after them: "Data
            # doesn't exist for startDate", a 400. Only a named contract is asked
            # for days it may not have traded on.
            if absent or (request.may_not_exist and exc.status == _NO_DATA):
                skipped += 1
                with write(db_path) as conn:
                    _mark_asked(conn, request, cutoff)
                continue
            failures.append(str(exc))
            continue
        with write(db_path) as conn:
            if bars:
                written += upsert_bars(
                    conn, conid=request.conid, symbol=request.symbol,
                    bar_size=request.bar_size, source=SOURCE, bars=bars, now=now,
                )
            _mark_asked(conn, request, cutoff)
        if not bars:
            skipped += 1
    # A statement naming a watched symbol's conid may have landed mid-fetch.
    with write(db_path) as conn:
        fold_watch_bars(conn)
    return BackfillOutcome(
        requested=len(requests), written=written,
        skipped=skipped, failures=tuple(failures),
    )


def _mark_asked(conn: sqlite3.Connection, request: BarRequest, cutoff: int) -> None:
    """Record a finished window as asked (`mark_asked`) when nothing stored
    reaches its start, so `_settled` stops asking for it.

    The source has nothing there to give: an expired option answers 404 or an
    empty series, and a contract that first traded days into its window starts
    late. Without this each would be asked on every run for good. A window widened
    backwards later starts before the start recorded, so it is asked again.
    """
    if request.end <= cutoff - SETTLED_DAYS * 86400 and not _settled(
            conn, request, cutoff):
        mark_asked(conn, request.conid, bar_size=request.bar_size, start=request.start)


def _settled(conn: sqlite3.Connection, request: BarRequest, cutoff: int) -> bool:
    """Whether a window ended over `SETTLED_DAYS` ago and is stored from its start.

    From its START, not merely somewhere inside: an older statement ingested later
    widens a window backwards, and a check for any row would never fetch the new
    part. A week of slack covers a weekend and a holiday at the window's start.
    """
    slack = SETTLED_DAYS * 86400
    if request.end > cutoff - slack:
        return False
    first = first_stored(conn, request.conid, bar_size=request.bar_size,
                         start=request.start, end=request.end)
    return first is not None and first <= request.start + slack
