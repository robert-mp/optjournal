"""Local web UI for the options journal.

Deliberately a stdlib HTTP server and one self-contained HTML page. The whole
project has no runtime dependency beyond py_ibkr and keyring, and a journal
that reads a 220KB SQLite file for a two-position book does not justify a web
framework, a build step or a node_modules.

SECURITY. This binds to 127.0.0.1 only and has no authentication. That is a
deliberate pair: the page exposes an entire brokerage account -- positions,
realised P&L, account costs -- and one endpoint spends real IBKR requests, so
it must never be reachable off-host. The bind address is passed explicitly
rather than defaulted, and `serve()` refuses anything that is not a loopback
address. Do not put this behind a reverse proxy without adding auth first.

TWO different attackers, and the loopback bind only stops one. It keeps the
journal off the NETWORK; it does nothing about YOUR OWN BROWSER, which will POST
here on behalf of any page you have open. With no auth and a request-spending
endpoint, that means a site in another tab could push you toward an IBKR lockout
while the journal runs. Found by testing it rather than by reasoning: a POST
carrying `Origin: https://evil.example` ran a real sync. So `do_POST` checks the
origin BEFORE it routes, which is what makes a write endpoint added later safe by
default instead of safe by remembering. See `_origin_is_same`.

That check compares scheme-host-AND-PORT against the socket the server bound,
because the first version compared only the hostname and a page served on
`http://127.0.0.1:8799` walked straight through it -- demonstrated in a real
browser, which is the only place it was visible. "Loopback" is not one origin;
every local port is its own, so anything that can serve a single file locally
would otherwise have write access.

The Origin check does nothing about READS, and a third attacker reads. A page
on a domain it controls can re-point that name at 127.0.0.1 (DNS rebinding), and
its requests are then same-origin to the browser, so every reply is readable.
What such a request cannot change is its `Host` header, so every route checks
that `Host` names this server before anything else. See `_host_is_self`.

The page reads a single /api/state payload rather than one endpoint per panel.
At this data volume the whole journal is a few KB of JSON, so one round trip is
simpler than five and the panels can never disagree with each other.
"""

from __future__ import annotations

import contextlib
import http.client
import http.server
import ipaddress
import json
import logging
import math
import os
import re
import signal
import socket
import sqlite3
import sys
import threading
import time
import urllib.parse
import zipfile
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path
from typing import Any

from py_ibkr import FlexError, FlexLockoutError, FlexRateLimitError

from optjournal import __version__, install, journal, replay, tasty, updates
from optjournal import earnings as earnings_mod
from optjournal import settings as prefs
from optjournal.ahead import WEEKS_SHOWN, refresh_calendar
from optjournal.bars import fetch_watch_bars
from optjournal.campaigns import open_underlyings, position_count
from optjournal.clock import MARKET_TZ, parse_day
from optjournal.costs import CostScope, build_costs
from optjournal.db import (
    CONFIRM_SOURCE,
    DEFAULT_BROKER,
    connect,
    open_journal,
)
from optjournal.events import EventFetchError, EventRateLimited
from optjournal.flex import (
    FETCH_COOLDOWN_S,
    TOKEN_MAX_LEN,
    FetchCooldown,
    TokenMissing,
    TokenRejected,
    TokenUnreadable,
    cooldown_remaining,
    last_fetch,
    read_token,
    write_token,
)
from optjournal.history import build_history
from optjournal.ingest import DEFAULT_ASSET_FILTER
from optjournal.iv import band as iv_band
from optjournal.jobs import (
    FIRST_COLLECTION,
    JOBS,
    JobBusy,
    Scheduler,
    UnknownJob,
    interrupted_runs,
    record_manual_sync,
    run_job,
)
from optjournal.jobs import (
    Context as JobContext,
)
from optjournal.locks import LockTimeout
from optjournal.marketdata import BarFetchError, fetch_quote
from optjournal.serialize import (
    allocation_data,
    broker_costs_data,
    collection_status,
    history_data,
    jobs_data,
    journal_cards,
    journal_data,
    journal_review,
    journal_shown,
    logbook_data,
    market_data,
    odte_context_data,
    odte_scoring_data,
    orders_data,
    portfolio_data,
    position_marks,
    positions_data,
    quote_bx,
    refresh_odte_bars,
    statements_data,
    watchlist_data,
)
from optjournal.stats import (
    EQUITY_CATEGORY,
    EQUITY_TRADES,
    annual_stats,
    available_months,
    campaigns_for,
    cohort_data,
    fx_quotes,
    month_range,
    month_stats,
    monthly_stats,
    odte_cohorts,
    odte_scope,
    scope_for,
    stats_data,
    strategy_ranking,
)
from optjournal.strategies import (
    campaign_events,
    fill_shapes,
    position_groups,
)
from optjournal.sync import history_plan, newest_statement_end, sync_journal

__all__ = ["build_state", "serve", "serve_ephemeral"]

log = logging.getLogger(__name__)

#: Only loopback. Checked rather than documented, because the cost of getting
#: this wrong is publishing an unauthenticated brokerage dashboard onto a
#: network.
def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


#: A symbol is letters, digits, dot, dash -- enough for BRK.B and foreign
#: listings, and not enough for a path or a quote. Not a ticker universe:
#: see `_watchlist_write` on why this journal has no such list.
_SYMBOL_OK = re.compile(r"^[A-Za-z0-9.\-]+$")


def watch_symbol(text: str) -> str | None:
    """`text` as the watchlist stores a symbol, or None when it is not one.

    Stripped and upper-cased, then held to `_SYMBOL_OK` and 24 characters. The
    endpoint and `optjournal watch` both ask this, so neither stores a symbol
    the page's Remove would refuse.
    """
    symbol = text.strip().upper()
    return symbol if len(symbol) <= 24 and _SYMBOL_OK.match(symbol) else None

#: A Flex query id as Client Portal shows it: ASCII digits, and not many.
#: Spelled `[0-9]` rather than `\d` or `str.isdigit()`, both of which also
#: accept superscripts and other scripts' digits ("²³", "١٢٣") that IBKR can
#: only refuse.
_QUERY_ID_OK = re.compile(r"[0-9]{1,32}")

#: How long `/api/settings/token` waits for the OS credential store before
#: answering "unreadable". Not a guess: `keyring.get_password` was measured on
#: this machine returning nothing at all within 10s while the keychain waited for
#: an unlock, so the read needs a deadline or the request never replies. Long
#: enough that a keychain which merely needs a moment still answers, short enough
#: that a button does not look stuck.
KEYRING_TIMEOUT_S = 4.0

#: How large a journal entry POST may be. Eight times `_body`'s default, because
#: eleven free-text fields -- two exit plans, two "why not", lessons, notes -- run
#: past 8KB for a reader who writes properly, and this is the one endpoint where
#: an over-long body must not be read as an empty one: `journal.save` deletes an
#: entry emptied of every field. See `_journal_write`, which refuses rather than
#: truncating.
JOURNAL_BODY_LIMIT = 65536

#: The dashboard's tiles, in default order -- a mirror of `TILES` in page.html,
#: held here so `_settings_write` can refuse a key the page cannot render. Two
#: copies of one list, pinned together by tests/test_web.py the way `sweep.TABS`
#: is pinned to the page's `TABS`: the page needs the labels, the server needs
#: the vocabulary, and neither can import the other.
DASHBOARD_TILES = (
    "net_pnl", "trades", "win_rate", "profit_factor",
    "wins", "losses", "avg_win", "avg_loss",
    "commissions", "avg_pnl", "gain", "open_premium",
    "open_positions", "green_days", "red_days", "orders",
    "best_strategy", "worst_strategy", "largest_win", "largest_loss",
)
#: The visible count must be a multiple of this, because `.stats` runs 4, 2 and 1
#: columns and any other count leaves an empty cell. Mirrors `TILE_STEP` in the
#: page, pinned by the same test.
TILE_STEP = 4
#: What the page shows when nothing is stored. A stored copy of it is stored as
#: absence instead, so a later change to the default reaches every reader who
#: never chose.
TILE_DEFAULT = DASHBOARD_TILES[:12]


def _tiles_problem(tiles: Any) -> str | None:
    """Why a submitted tile list cannot be stored, or None when it can.

    A reason rather than a bool, because the page shows the server's message
    rather than guessing one -- the same arrangement as the query-id check. Every
    rule is one the grid or the page depends on: a known key renders, a repeated
    one would render twice, and a count off the step leaves a hole.
    """
    if not isinstance(tiles, list) or not all(isinstance(k, str) for k in tiles):
        return "tiles must be a list of tile names"
    unknown = sorted(set(tiles) - set(DASHBOARD_TILES))
    if unknown:
        return f"unknown tile(s): {', '.join(unknown)}"
    if len(set(tiles)) != len(tiles):
        return "a tile is listed twice"
    if len(tiles) % TILE_STEP:
        return (f"{len(tiles)} tiles leaves an empty cell in the grid; "
                f"show a multiple of {TILE_STEP}")
    return None

#: The keys `/api/journal` reads for itself. Everything else in the body is a
#: journal field, and `journal.FIELDS` is what judges it -- see `_journal_write`
#: on why this endpoint must not do its own filtering.
_JOURNAL_CONTROL = frozenset({"anchor", "broker", "account", "shows"})


def _the_card(cards: list[Any], anchor: str, body: dict[str, Any], *,
              after: str) -> tuple[Any, str | None]:
    """The one current card `anchor` names, or None and why not, ending `after`.

    An anchor is unique among the current cards (`campaigns.Campaign.anchor`),
    so it names one card or none: none where the statements since the page
    loaded regrouped the card it was drawn on. A `broker` or `account` the body
    sends must be that card's, so a stale page cannot file writing under the
    wrong account's row either.
    """
    cards = [c for c in cards if c.anchor == anchor and c.key is not None
             and all(body.get(name) in (None, "", c.key[k])
                     for name, k in (("broker", 0), ("account", 1)))]
    if len(cards) == 1:
        return cards[0], None
    if not cards:
        return None, (f"no current position is filed under {anchor}: a statement "
                      f"since this page loaded has regrouped it. {after}")
    return None, (f"{anchor} names {len(cards)} current positions, so there is no "
                  f"telling which one this is about. {after}")


#: What a refused journal write tells the reader to do. Not to reload: the
#: editor does not survive a reload, so that loses what they typed.
_KEEP_TEXT = ("Copy what you typed before you reload the page, since reloading "
              "closes this editor. Nothing was saved.")


def _shows(body: dict[str, Any]) -> tuple[str, str, str] | None | str:
    """The row the page says the card shows, None for none, or "bad" when
    `shows` is not null or three strings."""
    said = body.get("shows")
    if said is None:
        return None
    if isinstance(said, list) and len(said) == 3 and all(isinstance(x, str) for x in said):
        return (said[0], said[1], said[2])
    return "bad"

#: The watchlist columns a request may write, in the order the upsert names them.
#: A tuple rather than "whatever keys the body has", because these names are
#: interpolated into the SQL: what is writable is a decision of this module's, and
#: the derived and fetched figures on that table's tab have no column to write.
_WATCH_FIELDS = ("note", "earnings_on", "alert_above", "alert_below")


#: How old a fetched earnings date may be before a refresh asks again. A day:
#: a company confirming its date is a once-a-quarter event, and one request per
#: symbol per day is what that is worth.
EARNINGS_MAX_AGE_S = 20 * 3600


def _refresh_earnings(conn: sqlite3.Connection, symbols: list[str], *,
                      force: bool = False) -> int:
    """Fetch the next earnings date for symbols whose stored one is stale.

    Returns how many were asked, so the page knows whether its payload is now
    stale. A symbol with no earnings (a fund) is an answer and is stored as
    none, while a failed fetch keeps the stored date. Every asked symbol is
    stamped, success or not, so a dead endpoint costs one request per symbol per
    day rather than one per refresh.

    NASDAQ FIRST, THEN TASTYTRADE FOR WHAT IS LEFT. Nasdaq says in words whether
    a date is announced or estimated, which tastytrade's reply does not (see
    `tasty.py`), so it stays the first feed. The symbols it gave no date for, or
    could not be asked about, go to tastytrade in one request, where the reader
    has connected it. tastytrade lists the next report or the most recent one, so
    a date already past is no answer; and its date counts as announced only when
    it carries a release time, which is the one thing that set the announced
    dates apart in the reply measured. `earnings_feed` records which answered.

    EVERY FETCH FIRST, THEN EVERY WRITE in one short transaction. A fetch can
    take up to `earnings._TIMEOUT_S`, and writing after each one held the
    journal's write lock across the next, so a watchlist save made meanwhile
    waited out the busy timeout and got a 503.
    """
    now = datetime.now(UTC)
    stamp = now.isoformat(timespec="seconds")
    due: list[str] = []
    for symbol in symbols:
        row = conn.execute(
            "SELECT earnings_checked_at FROM watchlist WHERE symbol = ?", (symbol,)
        ).fetchone()
        if row is None:
            continue
        checked = row["earnings_checked_at"]
        if not force and checked:
            try:
                age = (now - datetime.fromisoformat(checked)).total_seconds()
            except ValueError:
                age = EARNINGS_MAX_AGE_S
            if age < EARNINGS_MAX_AGE_S:
                continue
        due.append(symbol)
    found: dict[str, earnings_mod.Earnings | None] = {}
    # Side by side: Nasdaq takes seconds a symbol, and the quotes wait on these.
    with ThreadPoolExecutor(max_workers=QUOTE_WORKERS) as pool:
        asked = {symbol: pool.submit(earnings_mod.fetch_earnings, symbol) for symbol in due}
    for symbol in due:
        try:
            found[symbol] = asked[symbol].result()
        except earnings_mod.EarningsFetchError as exc:
            log.debug("earnings %s failed: %s", symbol, exc)
    undated = [symbol for symbol in due if found.get(symbol) is None]
    try:
        listed = tasty.fetch_earnings(undated) if undated else {}
    except tasty.TastyError as exc:
        # Not connected, refused or failed: Nasdaq's answers stand alone.
        log.debug("tastytrade earnings failed: %s", exc)
        listed = {}
    today = datetime.now(MARKET_TZ).date().isoformat()
    theirs: set[str] = set()
    for symbol, report in listed.items():
        if report.day >= today:
            found[symbol] = earnings_mod.Earnings(
                day=report.day, confirmed=report.timing is not None,
                timing=report.timing)
            theirs.add(symbol)
    for symbol in due:
        if symbol not in found:
            conn.execute("UPDATE watchlist SET earnings_checked_at = ? WHERE symbol = ?",
                         (stamp, symbol))
            continue
        answer = found[symbol]
        conn.execute(
            "UPDATE watchlist SET earnings_next = ?, earnings_confirmed = ?,"
            " earnings_timing = ?, earnings_feed = ?, earnings_checked_at = ?"
            " WHERE symbol = ?",
            (answer.day if answer else None,
             (1 if answer.confirmed else 0) if answer else None,
             answer.timing if answer else None,
             ("tastytrade" if symbol in theirs else "nasdaq") if answer else None,
             stamp, symbol),
        )
    conn.commit()
    return len(due)


def _inverted_alert(conn: sqlite3.Connection, symbol: str,
                    fields: dict[str, Any]) -> str | None:
    """Why this alert pair can never be quiet, or None when it can.

    Above 100 and below 900 is crossed at every price, so the bell would ring
    for ever. Judged with the level already stored for a side the request does
    not carry, because a request may set one side only. Clearing a side is
    never refused, so an old inverted pair can always be undone.
    """
    stored = conn.execute(
        "SELECT alert_above, alert_below FROM watchlist WHERE symbol = ?", (symbol,)
    ).fetchone()
    pair = []
    for column in ("alert_above", "alert_below"):
        value = fields[column] if column in fields else (
            stored[column] if stored else None)
        try:
            pair.append(float(value) if value is not None else None)
        except (TypeError, ValueError):
            pair.append(None)
    above, below = pair
    if above is None or below is None or above > below:
        return None
    return (f"an alert above {above:g} and below {below:g} is crossed at every "
            f"price: the level above has to be higher than the level below.")


#: How long a fetched IV rank is reused. tastytrade's figures move with the
#: session, and the watchlist refreshes far more often than they change.
IV_RANK_MAX_AGE_S = 15 * 60

#: Requests in flight at once on /api/quotes. Measured live on 2026-10-16, eight
#: answered eleven symbols in 1.9 s where one after another took 11.8 s.
QUOTE_WORKERS = 8

#: How long saving tastytrade credentials waits for tastytrade to accept them.
#: Short, because a Save button is waiting on it; a save that cannot reach
#: tastytrade stores them unchecked and says so.
TASTY_CHECK_TIMEOUT_S = 10

#: How large a tastytrade credentials POST may be: two values of up to
#: `tasty.SECRET_MAX_LEN` each, which is past `_body`'s default.
TASTY_BODY_LIMIT = 4 * tasty.SECRET_MAX_LEN


def _iv_ranks(
    symbols: list[str], *, held: dict[str, tuple[float, tasty.IvRank | None]],
) -> dict[str, Any]:
    """tastytrade's IV rank per symbol, and why one is absent.

    ONE request for every symbol whose answer is older than `IV_RANK_MAX_AGE_S`.
    An answer, a rank or "tastytrade has none", is kept in `held` with the
    monotonic time it was fetched; a failure is not kept, so the next refresh
    asks again, and a symbol answered earlier keeps its rank through it.

    Three absences. `unranked` is tastytrade's answer: it has no rank for the
    symbol. `ranks_failed` is a request that failed, so a bad minute does not read
    as "this symbol has no options". `ranks_setup` is a sentence, set when no rank
    can come back until the reader saves tastytrade credentials: none stored, or
    tastytrade refused them. It leaves `ranks_failed` empty, since asking again
    would change nothing.

    `band` is computed HERE rather than in the page, so the cut point that the two
    filter chips are worded from lives once, in `iv.py`, beside the comment that
    says it is the reader's chosen line and not tastytrade's.

    The demo asks too, unlike a Flex fetch: a rank is market data about a ticker,
    so nothing of the account behind the credential reaches the demo's pages.
    """
    out: dict[str, Any] = {"ranks": {}, "unranked": [], "ranks_failed": [],
                           "ranks_setup": None}
    now = time.monotonic()
    stale = [symbol for symbol in symbols
             if symbol not in held or now - held[symbol][0] >= IV_RANK_MAX_AGE_S]
    unanswered: set[str] = set()
    if stale:
        try:
            got = tasty.fetch_ranks(stale)
        except (tasty.CredentialsMissing, tasty.CredentialsRefused) as exc:
            out["ranks_setup"] = str(exc)
            unanswered = set(stale)
        except tasty.TastyError as exc:
            log.warning("tastytrade IV ranks failed: %s", exc)
            unanswered = set(stale)
            out["ranks_failed"] = list(stale)
        else:
            for symbol in stale:
                held[symbol] = (now, got.get(symbol))
    for symbol in symbols:
        if symbol in unanswered:
            continue
        kept = held[symbol][1]
        if kept is None:
            out["unranked"].append(symbol)
            continue
        out["ranks"][symbol] = {
            "rank": kept.rank,
            #: The level travels WITH the rank: a high rank on a modest implied
            #: vol is a different fact from one on a high implied vol.
            "iv_index": kept.iv_index,
            "band": iv_band(kept.rank),
            #: tastytrade's own stamp, not the moment of the fetch: outside
            #: market hours it keeps serving the last session's reading.
            "as_of": kept.as_of,
        }
    return out


def _origin_is_same(origin: str | None, *, host: str, port: int) -> bool:
    """Whether a POST's `Origin` is THIS server, port included.

    Binding loopback keeps the journal off the NETWORK. It does nothing about
    your own browser, which will POST here on behalf of any page you have open --
    and these writes are not idempotent reads. `/api/sync` spends an IBKR request
    against a lockout budget, so an unguarded endpoint means a page in another tab
    can push you toward a lockout while the journal runs. Confirmed, not
    theorised: a POST carrying `Origin: https://evil.example` ran a real sync and
    moved `last_fetch`.

    THE PORT IS PART OF THE ORIGIN, and leaving it out was a real hole in the
    first version of this function -- caught by a browser test, not by reasoning.
    Checking only that the hostname was loopback let a page served by ANY local
    process through: an attacker page on `http://127.0.0.1:8799` POSTed to the
    journal on 8792 and got past the guard. Anything that can serve one file on a
    high port -- a dev server, a `python -m http.server` in a downloads folder,
    another tool's UI -- could then spend the request budget. Same-origin means
    scheme, host AND port; two ports on one machine are two origins, which is
    exactly what the browser's own rules say.

    `None` is allowed, and that is the load-bearing decision. A browser ALWAYS
    sends `Origin` on a fetch POST -- verified in a real browser against a probe
    server, which reported `Origin: http://127.0.0.1:<port>` plus
    `Sec-Fetch-Site: same-origin` -- so a missing header means the caller is not a
    browser. curl and a future CLI are not the threat model; a page in a tab is.
    Refusing `None` would break the former and stop nothing.

    THE BOUND ADDRESS OR `localhost`, and nothing else on loopback. A journal
    served on `127.0.0.1` accepts its own page loaded as `localhost`, the same
    server under the name a reader may type. It no longer accepts any loopback
    host, which it used to: the listener is IPv4 on one address, so a page from
    `http://[::1]:8765` or `http://127.0.0.2:8765` came from a DIFFERENT process
    that bound the same port number on another address, which is the same hole
    the port check above closed. Compared as exact strings, so
    `http://127.0.0.1.evil.com` and a trailing path both fail.
    """
    if origin is None:
        return True
    return origin.strip().lower() in {
        f"http://{authority}" for authority in _authorities(host, port, "localhost")
    }


#: The names a client may put in `Host` for this server, beside the bound
#: address itself: every spelling of loopback a reader or a tool could type.
_HOST_NAMES = ("127.0.0.1", "localhost", "[::1]")


def _authorities(host: str, port: int, *names: str) -> set[str]:
    """`name:port` for the bound host and each of `names`, lower-cased.

    The bare name is included only on port 80, the one port a browser leaves
    out of a URL's authority.
    """
    bound = f"[{host}]" if ":" in host else host
    every = {bound.lower(), *names}
    return {f"{name}:{port}" for name in every} | (every if port == 80 else set())


def _host_is_self(header: str | None, *, host: str, port: int) -> bool:
    """Whether a request's `Host` names THIS server, port included.

    DNS REBINDING is what this stops. A page on `attacker.example` re-points
    that name at 127.0.0.1 once it has loaded, and its script then fetches
    `http://attacker.example:8765/api/state`: to the browser that is the page's
    own origin, so the Origin guard never sees it and the reply, the whole
    account, is readable. Measured before the fix: 200 and 231 KB. The one
    thing such a request cannot fake is `Host`, which names the attacker's
    domain, so every route, GET or POST, refuses a Host that is not this
    server's address or a loopback name on the bound port.

    A missing header is refused too. Unlike `Origin`, every client sends
    `Host` (HTTP/1.1 requires it, and urllib and curl always do), so its absence
    is not a way to tell a tool from a browser.
    """
    if header is None:
        return False
    return header.strip().lower() in _authorities(host, port, *_HOST_NAMES)


def _is_busy(exc: sqlite3.OperationalError) -> bool:
    """Whether SQLite raised because another connection holds the journal.

    By the primary result code (the low byte of the extended one), because the
    wording is SQLite's to change, and BUSY and LOCKED are its only two
    "someone else has it" answers.
    """
    code = getattr(exc, "sqlite_errorcode", None)
    return code is not None and (code & 0xFF) in (sqlite3.SQLITE_BUSY,
                                                  sqlite3.SQLITE_LOCKED)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


#: What the Costs tab selects when the reader has not chosen. The journal's own
#: category, so the tab opens agreeing with every other tab rather than jumping to
#: an account-wide figure four times larger. Widening is one click, and the
#: unattributable fees are on screen at every scope, so nothing is hidden by it.
DEFAULT_COST_SCOPE = ("OPT",)

#: The Costs selector's fourth option. Not an asset category -- it is a subset of
#: options, classified per round trip -- so it resolves to fills rather than to a
#: `WHERE` on a column. Named here because the page, the query parameter and this
#: resolution must share one spelling.
ODTE_SELECTION = "0DTE"


def _broker_costs(
    conn: sqlite3.Connection,
    *,
    selection: list[str] | None,
    report: Any,
    asset_category: str,
) -> dict[str, Any]:
    """The Costs tab's payload for one reader selection.

    Translates the wire vocabulary (a repeated `?cost=` parameter, four peer
    options) into the two independent narrowings `CostScope` models: asset
    categories, and an explicit fill set for 0DTE. They are different kinds of
    thing -- 0DTE is a subset of options rather than a sibling of them -- and
    this is the seam where that is reconciled, so neither the page nor the cost
    engine has to know both vocabularies.

    Selecting 0DTE alone means the 0DTE options, so the options category is
    implied: a fill set with no category would also admit a stock fill that
    happened to share an id, and asking for a subset of options is asking about
    options.
    """
    chosen = [str(c).upper() for c in (selection or ()) if str(c).strip()]
    if not chosen:
        chosen = list(DEFAULT_COST_SCOPE)
    wants_odte = ODTE_SELECTION in chosen
    categories = [c for c in chosen if c != ODTE_SELECTION]
    fill_ids = None
    if wants_odte:
        # Resolved by the episode layer, which owns the definition -- entry date
        # against expiry, per round trip. Recomputing it here would give the page
        # a second answer to the same question.
        fill_ids = odte_scope(
            conn, asset_category=asset_category, report=report
        ).trade_ids or frozenset()
        if not categories:
            categories = [asset_category]
    scope = CostScope.of(
        categories,
        fill_ids=fill_ids,
        subset=ODTE_SELECTION if wants_odte else "",
    )
    return broker_costs_data(
        build_costs(conn, scope=scope)
    )


def build_state(
    *,
    db_path: Path,
    archive_dir: Path,
    query_id: str | None,
    asset_category: str = "OPT",
    month: str | None = None,
    trade_type: str | None = None,
    cost_scope: list[str] | None = None,
    query_id_source: str | None = None,
    demo: bool = False,
    scheduled: bool = True,
) -> dict[str, Any]:
    """Everything the page renders, in one JSON-safe payload.

    `query_id` is the id in force and `query_id_source` which step of
    `settings.query_id`'s precedence supplied it (`settings.query_id_source`).
    A caller that passes an id without a source resolved it itself, which by
    that precedence is an argument, so the source defaults to "override".
    `demo` blanks the confirm query id the same way the handler blanks the
    statement's: the demo journal shows no real id and fetches with none.
    `scheduled` is whether this server runs a scheduler, so a journal a
    scheduler once fed, served with `--no-scheduler`, does not read "stalled".

    Opens its own connection: sqlite3 objects cannot cross threads and the
    server is threaded, so a shared handle would fail intermittently under the
    one condition nobody tests for.

    `trade_type` drives the Trade Types control for the four views that carry
    the filter bar -- Dashboard, Calendar, Trades and Journal. Two kinds of selection
    hide behind one control: "odte" is a fill-level *scope* within options,
    while "equities" switches the *category* the summations run over, because
    stocks are not a subset of options trades. Either way it deliberately
    reaches no further: Positions, Costs, Annual and 0DTE render no filter
    bar, so they stay pinned to the journal's home category. The invariant is
    that a tab's figures change only in response to a control that tab
    displays.
    """
    with open_journal(db_path) as conn:
        # RESOLVE ABANDONED RUNS FIRST, before anything reads `job_runs`.
        #
        # On page load rather than from a scheduled job: a watchdog that is itself
        # scheduled stops when the scheduler does.
        #
        # The KERNEL answers it -- a `running` row whose per-job file lock can be
        # acquired has no live holder, because OS locks release on process death
        # including SIGKILL. No PID, no staleness threshold, and correct across
        # laptop sleep, where every wall-clock rule is wrong (44.6 hours of sleep
        # measured as excluded from `monotonic` on this machine). Four
        # sub-millisecond `LOCK_NB` attempts in the common case, and zero when no
        # row says `running`.
        interrupted_runs(conn, archive_dir=archive_dir)
        # BEFORE anything is read: a run finishing mid-build then leaves an old
        # stamp over new figures, and the next pulse reloads once more for
        # nothing. Read after, it would leave a new stamp over old figures, and
        # the page would never reload for that run at all.
        stamp = data_stamp(conn)
        plan = history_plan(conn, archive_dir)
        # One history pass over the home category, reused by the scope, the
        # cohorts and every period row below.
        report = build_history(conn, asset_category=asset_category)
        if (trade_type or "").lower() == EQUITY_TRADES.key:
            view_category = EQUITY_CATEGORY
            view_report = build_history(conn, asset_category=view_category)
            scope = EQUITY_TRADES
        else:
            view_category = asset_category
            view_report = report
            scope = scope_for(conn, trade_type, asset_category=view_category,
                              report=view_report)
        months = available_months(conn, view_category, scope)
        browsable = month_range(conn)
        # Any month in the account's lifetime is selectable, not just months
        # this scope has fills in. The previous rule (`month in months`) made a
        # month with no option fills silently fall back to the all-time view --
        # the reader picked May, every figure stayed identical, and nothing on
        # the page said why. An empty month now shows an honest zero month.
        # Months outside the account's lifetime still heal to all-time, so a
        # hand-edited `#month=1999-01` cannot render a calendar of nothing.
        # `current` is the page's default: the month today falls in, which is
        # what the reference app opens on. Resolved here because only the server
        # knows the range. An absent month stays all-time, so the CLI and every
        # existing caller keep the reading they had.
        if month == "current":
            month = browsable[0] if browsable else None
        selected = month if month in browsable else None
        # Fill counts per category, so the page can derive which Trade Types
        # buttons are offerable instead of asserting it in markup.
        asset_counts = {
            str(r["asset_category"]): r["n"]
            for r in conn.execute(
                "SELECT asset_category, COUNT(*) AS n FROM trades"
                " GROUP BY asset_category"
            )
        }
        # One fetch, three lenses: `orders`, `strategies` and `lifecycles`
        # all present the same rows, and neither grouping layer mutates
        # what it receives (pinned in test_strategies), so fetching per
        # consumer was three times the queries buying nothing.
        orders = orders_data(conn, scope.order_ids, view_category)
        # The campaign linkage, built ONCE per report and handed to everything
        # that draws a position: the lifecycle cards and the open-position
        # headline. Indexed against `report.episodes` verbatim, never a
        # reordering of it: a campaign holds positions into that exact list.
        view_episodes = view_report.episodes
        view_campaigns = campaigns_for(conn, view_category, view_episodes)
        # The home category, all time, unfiltered: the Annual table's total row
        # and the history's scoreboard.
        whole = month_stats(conn, None, asset_category=asset_category, report=report)
        state: dict[str, Any] = {
            "version": __version__,
            # The code on disk is newer than the code this process runs, so every
            # figure below may come from the old version. See `_CODE_MTIME`.
            "restart_needed": _code_mtime() > _CODE_MTIME,
            "generated_at": _now(),
            # What `/api/pulse` is compared against: see `data_stamp`.
            "stamp": stamp,
            # Developer-only surfaces on? Resolved per request from the env var or
            # the stored flag (`settings.dev`), never from anything the browser
            # sent -- so a page in another tab cannot turn it on over this
            # unauthenticated server. Off for every friend who never set it.
            "dev": prefs.dev(),
            # The demo journal never reaches IBKR, and the server refuses a sync or
            # a request-spending job under it; the page reads this to disable
            # those controls rather than offer a click the server will refuse.
            "demo": demo,
            "asset_category": asset_category,
            "asset_counts": asset_counts,
            "db": str(db_path),
            "archive": str(archive_dir),
            "months": months,
            "month_range": browsable,
            "selected_month": selected,
            "trade_type": scope.key,
            "trade_type_label": scope.label,
            "stats": stats_data(
                month_stats(conn, selected, asset_category=view_category,
                            scope=scope, report=view_report)
            ),
            # The selected month's whole year over the same scope, for the
            # Dashboard's year scorecard. None under All time, which has no year.
            "year": stats_data(
                month_stats(conn, selected[:4], asset_category=view_category,
                            scope=scope, report=view_report)
            ) if selected else None,
            "positions": positions_data(conn),
            "allocation": allocation_data(conn),
            # Net liquidation over time against the money put in, for the
            # Portfolio tab. All-time and unfiltered like `allocation`: an
            # account's value is not something a trade-type filter narrows.
            "portfolio": portfolio_data(conn),
            "orders": orders,
            # The same orders folded into the strategies they were placed
            # as (a strangle sold as two same-second orders is one group), and
            # never across two campaigns, so two positions expiring together
            # are not labelled one strategy.
            "strategies": campaign_events(orders, view_campaigns),
            # ... and further linked into position lifecycles: the open and
            # the close of one position share an episode, so they are one
            # card. The union is `campaigns.link`'s, shared with the
            # open-position count.
            "lifecycles": position_groups(
                orders,
                episodes=view_episodes,
                campaign_list=view_campaigns,
                marks=position_marks(conn, view_category),
            ),
            "history": history_data(report, whole),
            "statements": statements_data(archive_dir, conn),
            # Read-only: a page load never fetches the calendar. The daily
            # `market` job does (and Refresh, by hand), because the feed rate
            # limits (429 with a retry-after) and a tab reload is not a reason to
            # spend a request against it.
            "market": [market_data(conn, now=datetime.now(UTC), week=week)
                       for week in range(WEEKS_SHOWN)],
            # Prices and realised vol from bars already stored, so this
            # spends nothing. The daily `bars_daily` job is what fills them in.
            "watchlist": watchlist_data(conn),
            # What the scheduler has done, and whether it is running at all.
            # Read-only here: the runner writes, the page renders.
            "scheduler": _with_request_counts(
                jobs_data(conn, now=datetime.now(UTC)), plan),
            # The requests a history import would make now, newest first, so the
            # Advanced panel can say how many before anyone presses it.
            "history_plan": [{"from": fd, "to": td} for fd, td in plan],
            # The header's dateline. Deliberately outside `stats`:
            # how long the log has been kept is a fact about the JOURNAL, not
            # about a selected month or a trade-type scope, and a header figure
            # that moved with a filter the header does not display is the same
            # defect the Annual total was fixed for.
            "logbook": logbook_data(conn, today=date.today()),
            # What the reader wrote, by decision anchor. The whole map in one
            # payload because the Trades tab asks "was this written up" per card,
            # and the only table here that a re-ingest cannot rebuild is the one
            # worth reading in a single query.
            "journal": journal_data(conn),
        }
        # How many POSITIONS the open contracts form, which needs the campaign
        # grouping and so cannot be computed inside month_stats. Period-invariant:
        # the open book is the open book whatever month is selected.
        state["stats"]["open_positions"] = position_count(
            view_campaigns, view_episodes, in_scope=scope.has_episode,
        )
        # The header's open book, over the HOME category's campaigns whatever the
        # trade type, because the dateline is a fact about the journal and shows on
        # tabs the trade type does not reach. Only Equities builds other ones.
        state["logbook"]["carrying"] = open_underlyings(
            view_campaigns if view_category == asset_category
            else campaigns_for(conn, asset_category, report.episodes),
            report.episodes)
        # The strategy ranking, for the same reason as open_positions: a close is
        # ranked under its card's opening shape, and the cards are built here
        # rather than inside month_stats. Unlike open_positions it IS
        # period-bound, so it ranks the selected period, over the scope the
        # tiles beside it count.
        shapes = fill_shapes(state["lifecycles"], view_campaigns, view_episodes)
        ranking = strategy_ranking(conn, selected, shapes=shapes,
                                   asset_category=view_category, scope=scope)
        state["stats"]["best_strategy"] = ranking["best"]
        state["stats"]["worst_strategy"] = ranking["worst"]
        # Over the same cards the Trades tab draws, so the review and the cards
        # are one reading of one scope.
        state["journal"]["review"] = journal_review(
            state["lifecycles"], state["journal"]["entries"])
        # Annual is all-time by construction and ignores both filters. The month
        # selector because a year-by-year table filtered to one month would have
        # a single row -- and the trade-type scope because this tab renders no
        # filter bar. A tab whose numbers move with a control it does not display
        # gives the reader nothing to explain the change with, which is the same
        # failure as a total that silently spans a wider scope than its label.
        state["annual"] = [
            stats_data(s) for s in annual_stats(
                conn, asset_category=asset_category,
                report=report,
            )
        ]
        state["monthly"] = [
            stats_data(s) for s in monthly_stats(
                conn, asset_category=asset_category,
                report=report,
            )
        ]
        # The Annual table's total row. Deliberately not `stats` at All time, which
        # is the Dashboard's figure and therefore scoped: under an active filter the
        # year rows stayed whole while that total shrank, so the table stopped
        # adding up -- destroying the one reconciliation it exists to show.
        state["annual_total"] = stats_data(whole)
        # Cohorts are the whole book by definition -- they exist to compare the
        # 0DTE subset against everything else, so scoping them to 0DTE would
        # leave nothing on the other side of the comparison.
        odte, rest = odte_cohorts(conn, asset_category=asset_category, report=report)
        # Inside the connection block, unlike where it is ASSIGNED below: the
        # journal closes before the settings and sync blocks are built, and reading
        # a closed connection there raised `Cannot operate on a closed database`
        # across 24 tests at once. Computed here, attached there, so the payload's
        # reading order still matches how a reader thinks about it.
        provisional = _provisional(conn)
        statements_end = newest_statement_end(conn)   # for `collection`, likewise
        state["odte"] = {
            "cohort": cohort_data(odte),
            "rest": cohort_data(rest),
            # Whether the filter is offerable at all, derived rather than
            # asserted in the page.
            "selectable": odte.total_trades > 0,
            # The pre-open planner: the day's expected range from the S&P close
            # and the VIX, both read from stored bars. None until a `bars` fetch
            # has landed them, and the page draws that absence as "run bars"
            # rather than an empty gauge -- it is context on top of the cohort
            # comparison, not a reason to blank the tab.
            "context": odte_context_data(conn, now=datetime.now(UTC)),
            # The settled sessions behind that planner, so the rails can be SCORED
            # rather than only drawn: one row per closed session carrying the close
            # a band was drawn from, the VIX it was drawn at, and what the index
            # actually did. `static/zdte.railScores` turns it into hit rates, from
            # the same rails the ladder uses -- no level is stored on either side.
            # Empty until two sessions of bars have landed, which the page renders
            # the same way it renders the absent planner.
            "history": odte_scoring_data(conn),
        }
        state["fx"] = {"base": report.base_currency,
                       "quotes": fx_quotes(conn, report.base_currency)}
        replay.attach(conn, state)
        state["broker_costs"] = _broker_costs(
            conn,
            selection=cost_scope,
            report=report,
            asset_category=asset_category,
        )

    # WHERE the effective id came from, so the settings page can offer to edit it
    # only when editing would actually take effect. A `--query-id` flag or an
    # exported variable outranks the stored setting (see `settings.query_id`), and
    # a form that saved into a value something else overrides is a form that lies
    # about having worked.
    state["settings"] = {
        "query_id": query_id,
        "query_id_source": (query_id_source
                            or ("override" if query_id else "unset")),
        # The intraday query. No `_source` twin: it has no `--confirm-query-id`
        # flag, so the stored value is the only thing that can be in force and a
        # form offering to edit it can never be lying about taking effect.
        "confirm_query_id": None if demo else prefs.confirm_query_id(),
        # The reader's dashboard tiles, or null for the default arrangement.
        "tiles": prefs.tiles(),
        # Deliberately NOT a keyring lookup. `flex.read_token` reaches the OS
        # credential store, which has been measured at 8.2s on this machine when
        # the keychain needs unlocking -- once per page load, on every tab. The
        # page asks `GET /api/settings/token` from a button instead, so the cost
        # is paid by someone who wants the answer.
        "token": None,
        # The same, for the tastytrade credentials the IV rank is read with:
        # `GET /api/settings/tastytrade`.
        "tastytrade": None,
    }
    # WHAT IN THIS PAYLOAD IS NOT SETTLED YET.
    #
    # Same-session fills reach the journal through the Trade Confirmation query,
    # which carries no realised P&L and no FX rate -- so their base-currency
    # figures are converted at a live rate and every headline that sums them
    # contains an estimate. `docs/design-notes.md` otherwise forbids a modelled
    # number reaching a headline card; this is the one sanctioned exception, and
    # the price of it is that the page must SAY SO. Hence a payload block rather
    # than a detail buried in a row: the caption needs one number to decide
    # whether to warn at all.
    state["provisional"] = provisional
    # What the launcher and the updater need the page to know. `previous` is
    # empty unless this journal is: see `install.previous_journals`.
    supervised = bool(os.environ.get("OPTJOURNAL_SUPERVISED"))
    state["install"] = {
        "home": str(db_path.parent),
        "supervised": supervised,
        # Whether `/api/restart` restarts rather than refuses (`restart_by`).
        # Under a key only a server with that endpoint sends, so a page in front
        # of an older one shows the restart banner's text alone.
        "restartable": restart_by() is not None,
        "previous": [str(p) for p in install.previous_journals(db_path.parent)],
    }
    state["sync"] = {
        "query_id": query_id,
        "configured": bool(query_id),
        "last_fetch": last_fetch(archive_dir, query_id) if query_id else None,
        "cooldown_s": FETCH_COOLDOWN_S,
        "cooldown_remaining_s": (
            cooldown_remaining(archive_dir, query_id) if query_id else 0
        ),
    }
    # The header's one answer to "is this journal being fed", which replaced the
    # Dashboard's Collection card: see `collection_status`.
    state["collection"] = _collection(state["scheduler"], statements_end,
                                      query_id=query_id, demo=demo, scheduled=scheduled)
    return state


def _collection(scheduler: dict[str, Any], newest: date | None, *, query_id: str | None,
                demo: bool, scheduled: bool) -> dict[str, Any]:
    """`collection_status` as both `/api/state` and `/api/pulse` call it."""
    return collection_status(scheduler, configured=bool(query_id), demo=demo,
                             newest=newest, today=datetime.now(MARKET_TZ).date(),
                             scheduled=scheduled)


def data_stamp(conn: sqlite3.Connection) -> str:
    """What moves when something the page shows changed outside the page: the
    newest run that wrote anything. Every way data arrives records one (the
    scheduler, Sync, the CLI), and `ok` is the status that means it wrote:
    `nothing` changed nothing, so it reloads nothing.

    Never the heartbeat, which moves every minute and would reload an idle page
    with it. A journal entry or a watchlist edit is made BY the page, which
    reloads after its own writes.
    """
    row = conn.execute("SELECT MAX(id) FROM job_runs WHERE status = 'ok'").fetchone()
    return str(row[0] or 0)


def pulse_state(*, db_path: Path, archive_dir: Path, query_id: str | None, demo: bool,
                scheduled: bool) -> dict[str, Any]:
    """What an open page checks every minute (`GET /api/pulse`): `stamp`, to
    reload when the data moved, and `collection`, which moves with the clock
    alone (a sync failing overnight, a scheduler that stopped) and is cheap.

    A full `/api/state` every minute would cost the whole payload and a redraw
    for the few times a day anything changes.
    """
    with open_journal(db_path) as conn:
        # As `build_state` does, so a run whose process died reads as such here
        # too, rather than as `running` until the next full load.
        interrupted_runs(conn, archive_dir=archive_dir)
        stamp = data_stamp(conn)
        scheduler = jobs_data(conn, now=datetime.now(UTC))
        newest = newest_statement_end(conn)
    return {"stamp": stamp, "collection": _collection(
        scheduler, newest, query_id=query_id, demo=demo, scheduled=scheduled)}


def _with_request_counts(
    scheduler: dict[str, Any], plan: list[tuple[str, str]],
) -> dict[str, Any]:
    """Stamp each job row with the IBKR requests one run of it would spend.

    `spends_request` says WHETHER; the confirm dialogue also has to say HOW MANY,
    and for `history` that is the plan's length, which only this layer can see
    (it needs the archive as well as the database). One count per spending run
    for the rest.
    """
    for row in scheduler.get("jobs", []):
        row["requests"] = (len(plan) if row["job"] == "history"
                           else int(bool(row.get("spends_request"))))
    return scheduler


def _provisional(conn: sqlite3.Connection) -> dict[str, Any]:
    """How much of this journal is same-session rather than settled.

    Three counts, because they answer different questions. `fills` is how many
    rows carry an ESTIMATED FX rate, which is what makes a base-currency total
    approximate. `unsettled` is how many came from a Trade Confirmation at all,
    estimated rate or not, because their P&L is the journal's FIFO estimate until
    the statement lands. `unpriced` is the closes among them that estimate could
    not price, which have no realised P&L at all yet.

    Whole-journal rather than scoped to the current filter. A caption that appeared
    and vanished as the reader changed month would be read as a glitch, and the
    claim being made is about the DATA, not about the selection.
    """
    row = conn.execute(
        "SELECT"
        " COALESCE(SUM(fx_rate_estimated), 0)                        AS fills,"
        " COALESCE(SUM(source_kind = ?), 0)                          AS unsettled,"
        " COALESCE(SUM(source_kind = ? AND open_close LIKE '%C%'"
        "              AND fifo_pnl_realized IS NULL), 0)            AS unpriced,"
        " MAX(trade_date)                                            AS newest"
        " FROM trades WHERE source_kind = ? OR fx_rate_estimated = 1",
        (CONFIRM_SOURCE, CONFIRM_SOURCE, CONFIRM_SOURCE),
    ).fetchone()
    return {
        "fills": int(row["fills"] or 0) if row else 0,
        "unsettled": int(row["unsettled"] or 0) if row else 0,
        "unpriced": int(row["unpriced"] or 0) if row else 0,
        "newest": str(row["newest"]) if row and row["newest"] else None,
    }


def _do_sync(
    *, db_path: Path, archive_dir: Path, query_id: str, assets: tuple[str, ...]
) -> dict[str, Any]:
    """The `POST /api/sync` reply: `sync_journal` plus this endpoint's own shapes.

    Thin by design. The `except` clauses are the whole reason it exists: the
    page needs `retry_after_s` as a number to render a countdown, and a cooldown
    is not an error the way a missing token is. `sync_journal` raises so that each
    caller can make that distinction in its own vocabulary.

    EVERY FAILURE ANSWERS AND IS RECORDED. Only the cooldown and the two token
    errors used to be caught, so any other FlexError (no network, IBKR's rate
    limit, a lockout) left the page with an empty reply and the ledger with no
    row. `kind` is `throttled` when IBKR asked for a pause, `flex` for any other
    refused request, `busy` when another process held the fetch lock past its
    timeout (the route answers that 409), and `internal` for anything else (500).
    A failure is ROLLED BACK before its ledger row is committed on the same
    connection, so a sync that raised mid-ingest cannot commit half a statement.
    A locked or unwritable journal is re-raised for `do_POST` to answer, since
    the ledger write would fail the same way.
    """
    with open_journal(db_path) as conn:
        try:
            reply = sync_journal(
                conn=conn, archive_dir=archive_dir, query_id=query_id, assets=assets,
            )
        except sqlite3.OperationalError:
            conn.rollback()
            raise
        except Exception as exc:  # noqa: BLE001 - every failure is answered below
            conn.rollback()
            # RECORDED, not just reported. Until this call existed, a sync from the
            # page wrote no ledger row, so pressing Sync could fix the journal and
            # leave the scheduler's backoff counter exactly where it was.
            record_manual_sync(conn, exc)
            return _sync_refusal(exc)
        record_manual_sync(conn, reply)
        return reply


def _sync_refusal(exc: Exception) -> dict[str, Any]:
    """The page's reply for a sync that raised `exc`. See `_do_sync`."""
    if isinstance(exc, FetchCooldown):
        return {
            "ok": False,
            "kind": "cooldown",
            "retry_after_s": exc.retry_after_s,
            "message": str(exc),
        }
    if isinstance(exc, TokenMissing | TokenRejected):
        return {"ok": False, "kind": "config", "message": str(exc)}
    if isinstance(exc, FlexRateLimitError | FlexLockoutError):
        return {"ok": False, "kind": "throttled",
                "message": f"IBKR asked for a pause: {exc}"}
    if isinstance(exc, FlexError):
        return {"ok": False, "kind": "flex",
                "message": f"the Flex request failed: {exc}"}
    if isinstance(exc, LockTimeout):
        return {"ok": False, "kind": "busy", "message": str(exc)}
    log.exception("sync failed")
    return {"ok": False, "kind": "internal",
            "message": f"the sync failed: {type(exc).__name__}: {exc}"}


#: The HTTP status of a `_do_sync` reply, by kind. The rest answer 200 with
#: `ok: false`, which is what the page has always read.
_SYNC_STATUS = {"busy": 409, "internal": 500}


def _keyring_call(
    work: Callable[[], tuple[str, str]], busy: threading.Lock,
) -> tuple[str, str] | None:
    """Run one keyring WRITE with a deadline. `None` means it never answered.

    THE DEADLINE IS THE POINT, and it is measured rather than defensive:
    `keyring.get_password` on this machine did not return at all within 10s while
    the keychain waited for an unlock the HTTP caller could not provide, and a
    write waits on the same unlock. Without a cap the request stays open with no
    reply and the Save button spins forever. Reads do not come here: `flex`
    bounds them, shared with the fetches (see `_token_status`).

    The worker is a DAEMON so a still-blocked call cannot keep the process alive;
    the OS resolves or cancels its own prompt in its own time. A late answer lands
    in a list nobody reads any more, which is why `work` must not have a side
    effect the caller reports as not having happened. Storing is idempotent, so a
    write that lands after the deadline is reported as a timeout and is still
    stored -- the page's advice, try again, costs nothing in that case.

    ONE WORKER AT A TIME, per server, and that bound is the other half of the
    daemon choice. A keychain waiting on an unlock never lets its worker
    finish, so a thread per call leaked one stuck thread per click, or per
    `<img src>` on a page elsewhere: 50 checks, 50 threads for the life of the
    process. `busy` is held by the worker until its call returns, so a new
    call first waits, inside the same deadline, for the one still pending, and
    answers `None` like any other timeout if it never frees up. The keyring
    answers one question at a time anyway.

    `work` returns its own (kind, message); any exception becomes ('error', str).
    """
    deadline = time.monotonic() + KEYRING_TIMEOUT_S
    if not busy.acquire(timeout=KEYRING_TIMEOUT_S):
        return None
    outcome: list[tuple[str, str]] = []

    def run() -> None:
        try:
            outcome.append(work())
        except Exception as exc:  # pragma: no cover - backend failures
            outcome.append(("error", str(exc)))
        finally:
            busy.release()

    worker = threading.Thread(target=run, name="keyring-write", daemon=True)
    worker.start()
    worker.join(max(0.0, deadline - time.monotonic()))
    return outcome[0] if outcome else None


@dataclass(frozen=True)
class ServeConfig:
    """Everything a request handler needs, bound at serve() time.

    Injected per instance rather than written onto the handler class. Class
    attributes are process-global mutable state: two serve() calls in one
    process (which the test suite performs routinely) would silently
    reconfigure each other's handlers, and nothing marks the writes as the
    dependency wiring they are. A frozen dataclass makes the configuration
    explicit, immutable, and local to one server.
    """

    db_path: Path
    archive_dir: Path
    #: ONLY an explicit override: `--query-id` or `$OPTJOURNAL_QUERY_ID`
    #: (`settings.query_id_override`). Never the stored id, which the settings
    #: page can change while this runs; `_effective_query_id` resolves that per
    #: request.
    query_id: str | None
    assets: tuple[str, ...]
    #: Serving the synthetic journal from `optjournal demo`. Nothing may then
    #: resolve a real query id: not the payload, not Sync, not a job that spends
    #: an IBKR request. `query_id=None` alone did not do it, because the stored
    #: id is resolved per request.
    demo: bool = False
    #: Serialised because two concurrent syncs would each spend an IBKR
    #: request and race on the same archive directory. Lives on the config --
    #: one lock per server -- not on the handler class, where it would be one
    #: lock per process.
    sync_lock: threading.Lock = field(default_factory=threading.Lock)
    #: Held by the one keyring write allowed at a time. See `_keyring_call`.
    keyring_busy: threading.Lock = field(default_factory=threading.Lock)
    #: Set by an update, a journal import or the page's Restart now: `serve`
    #: stops and reports it, and the launcher starts it again (see
    #: `cli.EXIT_RESTART`).
    restart: threading.Event = field(default_factory=threading.Event)
    #: This server's scheduler, so a settings save can ask it to collect now
    #: (`_Handler._collect_now`). None with `--no-scheduler` and in the demo.
    collector: Scheduler | None = None
    #: tastytrade's answers by symbol, kept for `IV_RANK_MAX_AGE_S`. See
    #: `_iv_ranks`.
    iv_ranks: dict[str, tuple[float, tasty.IvRank | None]] = field(default_factory=dict)


class _Handler(http.server.BaseHTTPRequestHandler):
    server_version = f"optjournal/{__version__}"

    def __init__(self, cfg: ServeConfig, *args: Any, **kwargs: Any) -> None:
        # Assigned before super().__init__, which handles the request inside
        # the constructor -- stdlib quirk, not a style choice.
        self.cfg = cfg
        #: Whether a status line has gone out, so `_failed` never sends a
        #: second response into one that is already half written.
        self._replied = False
        super().__init__(*args, **kwargs)

    def log_message(self, fmt: str, *args: Any) -> None:
        log.debug("%s - %s", self.address_string(), fmt % args)

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self._replied = True
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # No external resources are loaded, so lock that down rather than relying on
        # the page never gaining a <script src>.
        #
        # `'unsafe-inline'` IS SCOPED TO SCRIPTS, and it used to sit on `default-src`,
        # where it also licensed inline STYLE -- an `<style>` block and every
        # `style="..."` attribute, which is the easiest thing for an injected string
        # to reach and the hardest to notice. Nothing here needs it: the 20 inline
        # style attributes were converted to classes, `app.css` is an external
        # stylesheet, and there are no `.style.x =` assignments anywhere in the page.
        # That is not a hope, it is pinned -- see the inline-style and CSP tests in
        # tests/test_web.py. So style falls back to `default-src 'self'` and stays
        # strict, while the one thing that genuinely needs the exemption keeps it.
        #
        # The exemption is for page.html's single inline <script>, 6000 lines of it.
        # A hash (`script-src 'self' 'sha256-...'`) would remove it entirely and was
        # considered and not done: the page is read from disk per request, so the
        # hash would have to be recomputed per response over bytes extracted by
        # parsing the document, and any drift between what is hashed and what is
        # served is not a degraded page but a completely blank one. On a
        # loopback-only, single-user server that is a bad trade. Revisit it if this
        # ever listens on anything but 127.0.0.1.
        #
        # NOTHING HERE MAY BE FRAMED, not even by this server's own pages: a page
        # in another tab could load the journal in an invisible frame and have
        # you click Update or "Use this journal", and the framed page's POSTs
        # carry its own Origin, so the Origin guard lets them through.
        # `frame-ancestors` is the CSP spelling and `X-Frame-Options` the older
        # one. The Broker Companion is a `window.open` window, not a frame.
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; frame-ancestors 'none'",
        )
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        # NOTHING HERE IS CACHEABLE. The page is read from disk per request and the
        # payload is a live brokerage account, so a cached copy is a stale copy in
        # both cases. Sent because the absence bit: with no headers at all a
        # browser may reuse the page indefinitely, and an edit to page.html then
        # appears to have no effect -- which cost real time during a fix, with the
        # server correctly serving new code to a tab still running the old.
        # Everything is loopback and a few KB, so there is no bandwidth to save.
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, payload: Any) -> None:
        self._send(code, json.dumps(payload, default=str).encode(), "application/json")

    def _failed(self, exc: Exception) -> None:
        """The last resort: an exception no route caught still gets a JSON 500.

        `BaseHTTPRequestHandler` has no error handler of its own. An exception
        that escapes a handler closes the connection with no reply at all, which
        the page can only show as "Failed to fetch", naming neither the route nor
        the cause. Found on several shapes (a huge run id, a NUL in a static path,
        deeply nested JSON, a download that was not a zip), each fixed where it
        happens; this is for the next one. Called from an `except` block, so the
        log line carries the traceback.
        """
        log.exception("%s %s failed", self.command, self.path.partition("?")[0])
        if not self._replied:
            self._json(500, {"ok": False, "kind": "internal",
                             "message": f"{type(exc).__name__}: {exc}"})

    def do_GET(self) -> None:  # noqa: N802 - stdlib naming
        if not self._addressed_here():
            return
        path, _, query = self.path.partition("?")
        # EVERY API GET, not a list of the ones that do work today, for the
        # reason the POST guard sits ahead of its router: a route added later is
        # covered by default. Several do work a page elsewhere could trigger with
        # an `<img src>`: /api/quotes spends Yahoo, tastytrade and Nasdaq requests
        # and writes the journal, /api/settings/token wakes the keyring, /api/update
        # reaches GitHub. The page, its assets and the companion are not under
        # /api/ and stay reachable from a link.
        if path.startswith("/api/") and self._from_another_site():
            self._json(403, {
                "ok": False, "kind": "origin",
                "message": "requests from another site's page are refused: this "
                           "journal has no authentication.",
            })
            return
        try:
            self._route_get(path, urllib.parse.parse_qs(query))
        except Exception as exc:  # noqa: BLE001 - the last resort, see `_failed`
            self._failed(exc)

    def _route_get(self, path: str, params: dict[str, list[str]]) -> None:
        """The GET routing, so `do_GET` can wrap all of it in one guard."""
        if path in ("/", "/index.html"):
            self._send(200, page_html().encode(), "text/html; charset=utf-8")
        elif path == "/companion":
            # The 0DTE tab's Broker Companion window. A document of its own rather
            # than the page in a narrow window: it needs no payload, so it makes no
            # request here beyond this one and the two modules it shares with the
            # page. Everything it renders arrives in its own URL hash.
            self._send(200, companion_html().encode(), "text/html; charset=utf-8")
        elif path.startswith("/static/"):
            # Same-origin only, and only the files shipped beside the page: the
            # CSP is `default-src 'self'`, and a path that could escape this
            # directory would turn a local journal viewer into a file server.
            name = path[len("/static/"):]
            if "\0" in name:
                # `Path.resolve` raises on a NUL rather than answering False.
                self._json(404, {"error": "not found"})
                return
            asset = (Path(__file__).parent / "static" / name).resolve()
            root = (Path(__file__).parent / "static").resolve()
            ctype = STATIC_TYPES.get(asset.suffix)
            if name and ctype and root in asset.parents and asset.is_file():
                self._send(200, asset.read_bytes(), ctype)
            else:
                self._json(404, {"error": "not found"})
        elif path == "/api/state":
            try:
                month = params.get("month")
                trade_type = params.get("type")
                self._json(200, build_state(
                    db_path=self.cfg.db_path,
                    archive_dir=self.cfg.archive_dir,
                    # RESOLVED per request, not taken from the frozen config: the
                    # settings page can save a new id while this process runs, and
                    # reading `cfg.query_id` here left the page showing "no query
                    # id" immediately after a save that had genuinely worked.
                    query_id=self._effective_query_id(),
                    query_id_source=("unset" if self.cfg.demo
                                     else prefs.query_id_source(self.cfg.query_id)),
                    demo=self.cfg.demo,
                    scheduled=self.cfg.collector is not None,
                    month=month[0] if month else None,
                    trade_type=trade_type[0] if trade_type else None,
                    # Repeatable, so `?cost=OPT&cost=CASH` is a multi-select
                    # rather than a delimiter this layer has to invent and the
                    # page has to match. parse_qs already hands us the list.
                    cost_scope=params.get("cost"),
                ))
            except sqlite3.OperationalError as exc:
                self._json(500, {"error": f"database not readable: {exc}"})
        elif path == "/api/pulse":
            try:
                self._json(200, pulse_state(
                    db_path=self.cfg.db_path, archive_dir=self.cfg.archive_dir,
                    query_id=self._effective_query_id(), demo=self.cfg.demo,
                    scheduled=self.cfg.collector is not None))
            except sqlite3.OperationalError as exc:
                self._json(500, {"error": f"database not readable: {exc}"})
        elif path == "/api/settings/token":
            self._json(*self._token_status())
        elif path == "/api/settings/tastytrade":
            self._json(*self._tasty_status())
        elif path == "/api/quotes":
            self._json(*self._quotes())
        elif path == "/api/jobs/run":
            self._json(*self._job_status(params))
        elif path == "/api/update":
            # A GET that may reach GitHub, once per `updates.CHECK_EVERY_S`. Its
            # own route rather than a key on /api/state, so a slow or absent
            # network never delays the page itself.
            #
            # `started` is this process's, not the check's: the page waiting on a
            # restart polls here, and a restart onto the same version changes
            # nothing else in the reply.
            self._json(200, {**updates.check(), "started": _STARTED})
        else:
            self._json(404, {"error": "not found"})

    def _quotes(self) -> tuple[int, dict[str, Any]]:
        """Last-trade prices for the watched symbols, fetched on demand.

        A GET because it reads, but it is NOT free: one HTTP request per symbol to
        a public endpoint. That is exactly why it is a separate route rather than
        part of `/api/state` -- putting it there would spend N requests on every
        page load, every tab switch and every month filter, for a column only one
        tab shows. The page asks when the Watchlist opens and when Refresh is
        pressed, and nothing else triggers it.

        Never written to `price_bars`. A live intraday price is not a settled
        close, and storing one would feed a half-formed session into
        `realised_vol` -- a measurement quietly corrupted by a display feature.
        The quote lives in the response and nowhere else.

        A symbol that fails is reported as a null price rather than failing the
        whole request: one dead ticker should not blank the other three.
        """
        with open_journal(self.cfg.db_path) as conn:
            symbols = [str(row["symbol"]) for row in conn.execute(
                "SELECT symbol FROM watchlist ORDER BY symbol")]
            # Earnings ride along, but only for dates over a day old: one request
            # per symbol per day, whatever the quote cadence.
            earnings_asked = _refresh_earnings(conn, symbols)
        with ThreadPoolExecutor(max_workers=QUOTE_WORKERS) as pool:
            asked = {symbol: pool.submit(fetch_quote, symbol) for symbol in symbols}
            # On this thread while the pool fetches the quotes: one request.
            ranked = _iv_ranks(symbols, held=self.cfg.iv_ranks)
        quotes: dict[str, Any] = {}
        failed: list[str] = []
        with open_journal(self.cfg.db_path) as conn:
            for symbol in symbols:
                try:
                    quote = asked[symbol].result()
                except BarFetchError as exc:
                    log.debug("quote %s failed: %s", symbol, exc)
                    failed.append(symbol)
                    continue
                quotes[symbol] = {
                    "price": quote.price,
                    "at": quote.at,
                    "previous_close": quote.previous_close,
                    "currency": quote.currency,
                    #: The company name rides HERE rather than in `/api/state`, and
                    #: that is the split this route exists for: it is fetched fact,
                    #: already inside the reply this request pays for, so it costs
                    #: nothing extra -- while a per-symbol name on the state payload
                    #: would spend a request on every page load and every tab switch.
                    #: The consequence is designed for rather than hidden: a row shows
                    #: its bare symbol until Refresh has run.
                    "name": quote.name,
                    **quote_bx(conn, symbol, quote.price, quote.at),
                }
        return 200, {
            "ok": True,
            "quotes": quotes,
            "failed": failed,
            #: How many earnings dates were re-asked; nonzero means the state
            #: payload's dates may have moved, so the page reloads it.
            "earnings_asked": earnings_asked,
            #: IV ranks ride this route for the reason the route exists: they are
            #: fetched, one request to tastytrade for the whole watchlist at most
            #: once per `IV_RANK_MAX_AGE_S`, and with the reader's own credentials.
            #: That is why nothing on the state payload triggers it.
            #:
            #: A SEPARATE KEY, not a field on each quote, and the reason is
            #: provenance rather than tidiness: a quote is Yahoo's and a rank is
            #: tastytrade's, and the page prints whose each figure is. Merging them into
            #: one per-symbol dict would put two sources under one name and make the
            #: attribution a thing the renderer has to remember rather than a thing
            #: the shape carries.
            **ranked,
            #: The server's clock at the moment it answered, so the page renders
            #: an AGE rather than a timestamp it would have to trust its own clock
            #: to interpret. A quote is meaningless without one -- run on a
            #: Saturday every one of these is Friday's close, 22 hours old.
            "asked_at": int(datetime.now(UTC).timestamp()),
        }

    def _bound(self) -> tuple[str, int]:
        """The address and port the listening socket really bound.

        From `server_address`, not the `Host` header: the socket is what the
        process is really listening on, while `Host` is client-supplied and so
        cannot be trusted to decide whether a client is trusted.
        """
        address = self.server.server_address
        if not isinstance(address, tuple):
            return "", 0
        return str(address[0]), int(address[1])

    def _same_origin(self) -> bool:
        """`Origin` against the socket this server actually bound."""
        host, port = self._bound()
        return _origin_is_same(self.headers.get("Origin"), host=host, port=port)

    def _from_another_site(self) -> bool:
        """Whether the browser says another site's page made this request.

        `Sec-Fetch-Site` is set by the browser and cannot be changed by a page's
        script. `same-origin` is this server's own page and `none` a typed URL
        or a bookmark; `same-site` and `cross-site` are someone else's page,
        and `same-site` includes another port on 127.0.0.1. A missing header is
        a client that is not a browser (curl, urllib, the CLI), the same
        reading `_origin_is_same` gives a missing `Origin`.
        """
        site = (self.headers.get("Sec-Fetch-Site") or "none").strip().lower()
        return site not in ("same-origin", "none")

    def _addressed_here(self) -> bool:
        """Whether this request's `Host` names this server. See `_host_is_self`.

        Answers the refusal itself when it does not, so each verb's first line
        can be `if not self._addressed_here(): return`.
        """
        host, port = self._bound()
        if _host_is_self(self.headers.get("Host"), host=host, port=port):
            return True
        self._json(403, {
            "ok": False, "kind": "host",
            "message": f"this journal answers only to its own address on port "
                       f"{port} (127.0.0.1 or localhost). A request naming another "
                       f"host is how a web page reads a local server, so it is "
                       f"refused.",
        })
        return False

    def _body(self, limit: int = 8192) -> dict[str, Any]:
        """The request's JSON object, or {}.

        Length-capped because `rfile.read` on a Content-Length the client chose is
        an unbounded allocation, and this server has no framework to do it for us.
        8KB is four orders of magnitude more than any body here needs.
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if length <= 0 or length > limit:
            return {}
        try:
            parsed = json.loads(self.rfile.read(length) or b"{}")
        except (ValueError, OSError, RecursionError):
            # RecursionError is what deeply nested JSON raises ("[" repeated
            # 60,000 times fits the journal endpoint's cap), and it is not a
            # ValueError.
            return {}
        return parsed if isinstance(parsed, dict) else {}

    def _market_fetch(self) -> tuple[int, dict[str, Any]]:
        """Refresh the calendar and the days ahead of it. No IBKR request, no lock.

        Deliberately NOT behind the sync lock: that lock exists to stop two IBKR
        fetches racing on the archive, and this touches neither. It does hit a
        rate-limited feed, so a 429 comes back as its own `kind` and the page says
        so rather than reporting a failure -- nothing is lost, the same week is
        served tomorrow.
        """
        with open_journal(self.cfg.db_path) as conn:
            done = refresh_calendar(conn, now=datetime.now(UTC))
        ahead = ({"ahead": 0, "ahead_error": str(done.ahead)}
                 if isinstance(done.ahead, EventFetchError)
                 else {"ahead": done.ahead.stored, "ahead_error": None})
        if isinstance(done.error, EventRateLimited):
            return 429, {"ok": False, "kind": "throttled",
                         "message": str(done.error), **ahead}
        if done.error is not None:
            return 502, {"ok": False, "kind": "feed", "message": str(done.error),
                         **ahead}
        return 200, {"ok": True, "kind": "market", "fetched": done.fetched,
                     "stored": done.stored, **ahead}

    def _effective_query_id(self) -> str | None:
        """The id a sync would actually use, resolved per request.

        Read here rather than trusted from `self.cfg`, because the settings page
        can change it while this process runs and `ServeConfig` is frozen. The
        alternative was telling the reader to restart the server after saving,
        which for a setting this basic is not a workable answer.

        None for the demo, whatever is stored: one Sync there fetched the real
        statement into `demo/` and the synthetic database.
        """
        if self.cfg.demo:
            return None
        return prefs.query_id(self.cfg.query_id)

    def _token_status(self) -> tuple[int, dict[str, Any]]:
        """Whether a Flex token is in the OS keyring. On demand, and bounded.

        Its own endpoint because the credential store is SLOW, and worse than
        slow: measured on this machine, `keyring.get_password` did not return AT
        ALL within 10s when the keychain wanted an unlock the caller could not
        answer. On `/api/state` that would hold the whole page hostage to a
        system dialog; here a button asks and a page load never does.

        A timeout is reported as `present: null` -- UNREADABLE, which is a
        different answer from missing. Telling someone their stored token is gone
        because a dialog was pending would send them to re-enter a credential
        that is already there.

        Reports PRESENCE, never the value, and never whether IBKR accepts it:
        only a real fetch can answer that, and that costs a request.

        The read is `flex.read_token` with twice this endpoint's write deadline,
        on the request's own thread. NOT through `_keyring_call`: `flex` already bounds
        the keychain calls, shared with the fetches, and a check that took the
        one-worker slot while it waited on a stuck call made a Save pressed
        straight after it answer 503, "Nothing was stored".
        """
        import getpass

        account = getpass.getuser()
        try:
            # Two of the write's deadline: a read never takes an answer asked for
            # before it began, so behind a fetch's read it waits for that one and
            # then asks, two round trips where a write makes one.
            read_token(account, timeout_s=2 * KEYRING_TIMEOUT_S)
        except TokenUnreadable as exc:
            # A `TokenMissing`, but not absent: a pending unlock prompt is this.
            log.warning("keyring unreadable: %s", exc)
            return 200, {"ok": False, "kind": "keyring", "present": None,
                         "account": account, "message": str(exc)}
        except TokenMissing as exc:
            return 200, {"ok": True, "kind": "token", "present": False,
                         "account": account, "message": str(exc)}
        except Exception as exc:  # noqa: BLE001 - a backend failure is an answer
            log.warning("keyring unreadable: %s", exc)
            return 200, {"ok": False, "kind": "keyring", "present": None,
                         "account": account, "message": str(exc)}
        return 200, {"ok": True, "kind": "token", "present": True,
                     "account": account,
                     "message": "a token is stored for this account"}

    def _token_write(self) -> tuple[int, dict[str, Any]]:
        """Store a new Flex token from the settings page.

        THIS REVERSES A DELIBERATE REFUSAL, so the reasoning that refused it is
        answered rather than deleted. `_settings_write` still declines the token,
        and used to say that putting a brokerage credential in an HTTP body on a
        server with no authentication was reason enough not to have this at all.
        What changed:

        1. NO AUTHENTICATION, but not no guard. `do_POST` checks `Origin` against
           the socket this server bound before it routes anything, so a page you
           have open cannot post here -- the concrete attack that objection was
           about. A local process can, and a local process running as you can
           read the keyring directly anyway; what it still cannot do is READ the
           token back, because no endpoint returns it.
        2. FORM STATE was a real cost, and is paid down rather than argued with:
           the field is `type=password`, `autocomplete=off`, and the page clears
           it on success, so the value is not sitting in a tab hours later.
        3. DEVTOOLS HISTORY is unfixable for anything a browser submits, and is
           local to the machine that already stores the token. Named here so the
           trade is on the record instead of implied.

        What it buys: rotating an expired token is a paste into the page, not a
        terminal command. That case is not hypothetical -- this journal sat dead
        for two weeks on an expired token, and `optjournal setup` is a poor answer
        to hand somebody you gave a trading journal to.

        Storing is not verifying, and the save does not fetch. It ASKS this
        server's scheduler for the first collection (`Scheduler.request`), which
        runs the same `sync` job as the schedule: under the fetch lock and the
        statement cooldown, so saving twice in a minute costs one request, not
        two. It used to say "press Sync", which left a new user's setup one step
        short of collecting anything. With no scheduler (`--no-scheduler`) the
        reply still says to press Sync.
        """
        import getpass

        account = getpass.getuser()
        if self.cfg.demo:
            # The keyring entry is the REAL journal's credential.
            return 400, {
                "ok": False, "kind": "demo", "present": None, "account": account,
                "message": "the demo never fetches from IBKR, so it stores no token; "
                           "set it from your real journal's Settings.",
            }
        token = str(self._body().get("token") or "").strip()
        # Shape-checked only for length and whitespace inside, and the reasoning
        # is `write_token`'s: IBKR does not document the format, so a stricter
        # rule here could refuse a token that works. Every limb answers with
        # `present: null` -- nothing was written, so the previous token is
        # untouched and this endpoint has learned nothing about it.
        if not token:
            return 400, {
                "ok": False, "kind": "token", "present": None, "account": account,
                "message": "no token in the request: paste the one from Client "
                           "Portal → Settings → Flex Web Service.",
            }
        if len(token) > TOKEN_MAX_LEN:
            return 400, {
                "ok": False, "kind": "token", "present": None, "account": account,
                "message": f"that is {len(token)} characters; IBKR's tokens are "
                           f"under {TOKEN_MAX_LEN}, so it is not one.",
            }
        if any(c.isspace() for c in token):
            return 400, {
                "ok": False, "kind": "token", "present": None, "account": account,
                "message": "that has a space or line break inside it, which "
                           "no request can carry: copy the token again from "
                           "Client Portal → Settings → Flex Web Service.",
            }

        def store() -> tuple[str, str]:
            write_token(token, account)
            return "stored", "the token is in the OS keyring"

        # Bounded like the read, and for the same measurement: a keychain waiting
        # on an unlock dialog blocks the call, and an unbounded write would hold
        # this request open with the Save button spinning forever.
        answer = _keyring_call(store, self.cfg.keyring_busy)
        if answer is None:
            log.warning("keyring did not accept a write within %ss",
                        KEYRING_TIMEOUT_S)
            return 503, {
                "ok": False, "kind": "keyring", "present": None,
                "account": account,
                "message": f"the OS keyring did not answer within "
                           f"{KEYRING_TIMEOUT_S}s, usually because it is waiting "
                           f"for you to unlock it. Nothing was stored. Check for "
                           f"a system prompt and try again.",
            }
        kind, message = answer
        if kind == "error":  # pragma: no cover - backend failures
            # The MESSAGE, never the token: a keyring backend that echoes its
            # input into an exception string would otherwise put the credential
            # in this log line.
            log.warning("keyring refused a write: %s", message)
            return 503, {"ok": False, "kind": "keyring", "present": None,
                         "account": account,
                         "message": f"the OS keyring refused the write: {message}"}
        log.info("stored a new Flex token for account %s", account)
        # Only with a query id to fetch with: without one the sync would record a
        # failure the reader has not caused yet, mid-setup.
        has_query = bool(self._effective_query_id())
        collecting = has_query and self._collect_now()
        return 200, {
            "ok": True, "kind": "token", "present": True, "account": account,
            "collecting": collecting,
            "message": ("stored in the OS keyring, and fetching from IBKR now, which "
                        "is the only thing that can confirm it works" if collecting
                        else "stored in the OS keyring. Save the query id too, and "
                             "collection starts by itself" if not has_query
                        else "stored in the OS keyring — press Sync to try it against "
                             "IBKR, which is the only thing that can confirm it works"),
        }

    def _tasty_status(self) -> tuple[int, dict[str, Any]]:
        """Whether tastytrade credentials are in the OS keyring. On demand, bounded.

        `_token_status`'s shape and its three answers: stored, missing, or the
        keyring could not be read, which is not "missing". Presence only: neither
        value is returned by any endpoint, and whether tastytrade still accepts
        them is answered by the next watchlist refresh.
        """
        import getpass

        account = getpass.getuser()
        try:
            tasty.read_credentials(account, timeout_s=KEYRING_TIMEOUT_S)
        except tasty.CredentialsMissing as exc:
            return 200, {"ok": True, "kind": "tastytrade", "present": False,
                         "account": account, "message": str(exc)}
        except tasty.TastyError as exc:
            log.warning("keyring unreadable: %s", exc)
            return 200, {"ok": False, "kind": "keyring", "present": None,
                         "account": account, "message": str(exc)}
        return 200, {"ok": True, "kind": "tastytrade", "present": True,
                     "account": account,
                     "message": "credentials are stored for this account"}

    def _tasty_write(self) -> tuple[int, dict[str, Any]]:
        """Store tastytrade's client secret and refresh token from the settings page.

        `_token_write`'s trade, for the same reason: `do_POST` has checked `Origin`
        before this runs, the fields are `type=password` and cleared on success,
        and no endpoint returns either value. Neither is logged, and no message
        here quotes one.

        CHECKED BEFORE IT IS STORED, which the Flex token cannot be: exchanging
        the pair for an access token costs nothing and spends no budget. A pair
        tastytrade refuses is not stored, so a bad paste cannot replace a working
        one. A pair it could not be asked about (offline) is stored, and the reply
        says it is unchecked.
        """
        import getpass

        account = getpass.getuser()

        def unstored(status: int, kind: str, message: str) -> tuple[int, dict[str, Any]]:
            return status, {"ok": False, "kind": kind, "present": None,
                            "account": account, "message": message}

        body = self._body(limit=TASTY_BODY_LIMIT)
        try:
            creds = tasty.Credentials(
                client_secret=tasty.clean_secret(
                    str(body.get("client_secret") or ""), "client secret"),
                refresh_token=tasty.clean_secret(
                    str(body.get("refresh_token") or ""), "refresh token"),
            )
        except ValueError as exc:
            return unstored(400, "tastytrade", f"{exc}.")
        checked = True
        try:
            tasty.exchange(creds, timeout=TASTY_CHECK_TIMEOUT_S)
        except tasty.CredentialsRefused:
            return unstored(400, "tastytrade",
                            "tastytrade refused that client secret and refresh token, "
                            "so nothing was stored. Copy both again: the secret from "
                            "the OAuth client, the refresh token from its grant.")
        except tasty.TastyError as exc:
            log.warning("could not check tastytrade credentials: %s", exc)
            checked = False
        try:
            tasty.write_credentials(creds.client_secret, creds.refresh_token, account,
                                    timeout_s=KEYRING_TIMEOUT_S)
        except tasty.CredentialsUnreadable as exc:
            log.warning("keyring refused a write: %s", exc)
            return unstored(503, "keyring", f"{exc} Nothing was stored.")
        # Answers held from before these credentials, "no rank" among them, are
        # asked again on the next refresh.
        self.cfg.iv_ranks.clear()
        log.info("stored tastytrade credentials for account %s", account)
        return 200, {
            "ok": True, "kind": "tastytrade", "present": True, "account": account,
            "message": ("tastytrade accepted them, and they are in the OS keyring"
                        if checked else
                        "stored in the OS keyring, but tastytrade could not be "
                        "reached to check them: the Watchlist's next refresh will"),
        }

    def _collect_now(self) -> bool:
        """Ask this server's scheduler for the first collection. False with none
        (`--no-scheduler`), when the reader has to press Sync. The demo never gets
        here: it refuses both saves that call this."""
        clock = self.cfg.collector
        if clock is None:
            return False
        clock.request(*FIRST_COLLECTION)
        return True

    def _settings_write(self) -> tuple[int, dict[str, Any]]:
        """Save preferences from the settings page.

        Only the keys `settings.update` knows, and it refuses the rest -- so a
        renamed field fails loudly here instead of silently storing a preference
        nothing reads.

        The token is not settable HERE, which is now a matter of shape rather than
        of principle: it goes to the OS keyring instead of `.optjournal.json`, the
        call needs a deadline, and the reply is a token status. `POST
        /api/settings/token` does it, and carries the reasoning.
        """
        body = self._body()
        # The demo reads the REAL journal's settings file, and shows its ids as
        # unset, so a Save beside a blank field there deleted the real ids and a
        # typed one replaced them. Refused, like every other way the demo could
        # reach the real account.
        if self.cfg.demo and {"query_id", "confirm_query_id"} & set(body):
            return 400, {"ok": False, "kind": "demo",
                         "message": "the demo never fetches from IBKR, and shares its "
                                    "settings file with your real journal, so its "
                                    "query ids are set from the real one"}
        changes: dict[str, Any] = {}
        if "query_id" in body:
            raw = str(body.get("query_id") or "").strip()
            # Length- and shape-checked, not verified: only IBKR can say whether
            # a well-formed id exists, and an id that does not simply fails the
            # next fetch with a message that says so.
            if raw and not _QUERY_ID_OK.fullmatch(raw):
                return 400, {"ok": False, "kind": "query_id",
                             "message": f"{raw!r} is not a Flex query id: "
                                        "Client Portal shows it as digits."}
            changes["query_id"] = raw or None
        if "confirm_query_id" in body:
            raw = str(body.get("confirm_query_id") or "").strip()
            # Same shape rule as the statement's, and the same reasoning: only IBKR
            # can say whether a well-formed id exists. Absence is a real choice here
            # rather than an error -- clearing the field turns the intraday poll off,
            # which is the supported way to stop it.
            if raw and not _QUERY_ID_OK.fullmatch(raw):
                return 400, {"ok": False, "kind": "confirm_query_id",
                             "message": f"{raw!r} is not a Flex query id: "
                                        "Client Portal shows it as digits."}
            changes["confirm_query_id"] = raw or None
        if "tiles" in body:
            tiles = body.get("tiles")
            if tiles in (None, []):
                # An explicit reset. Absence is the default.
                changes["tiles"] = None
            else:
                problem = _tiles_problem(tiles)
                if problem:
                    return 400, {"ok": False, "kind": "tiles", "message": problem}
                changes["tiles"] = None if tuple(tiles) == TILE_DEFAULT else list(tiles)
        if not changes:
            return 400, {"ok": False, "kind": "empty",
                         "message": "no known setting in the request"}
        stored = prefs.update(**changes)
        if self.cfg.demo:
            # The file is the real journal's: its ids are not the demo's to show.
            stored = {k: v for k, v in stored.items()
                      if k not in ("query_id", "confirm_query_id")}
        # A statement id saved is setup finished, so collection starts now; see
        # `_token_write` for why a save may ask for it.
        collecting = bool(changes.get("query_id")) and self._collect_now()
        return 200, {"ok": True, "kind": "settings", "stored": stored,
                     "query_id": self._effective_query_id(), "collecting": collecting}

    def _watchlist_write(self) -> tuple[int, dict[str, Any]]:
        """Add or remove one watched symbol, and write the fields the body carries.

        One symbol per request rather than a submitted list, because the UI edits
        one row at a time and a list would need a merge rule (is an absent symbol
        a removal?) that nothing asks for.

        The symbol is upper-cased and length-checked but NOT validated against a
        ticker universe: this journal has no such list, and inventing one would
        reject a legitimate foreign listing. A symbol that does not exist simply
        stores a row with no bars, which the tab already renders as a dash.

        KEY-PRESENT SEMANTICS, and they are the fix rather than a convenience. A
        field ABSENT from the body is left alone; a field PRESENT and empty is
        written NULL. The two readings were previously collapsed by
        `str(note) if note else None`, which maps "" to None, which the upsert's
        `COALESCE(excluded.note, note)` then reads as "keep the old value" -- so a
        note could be set and never cleared, and the endpoint answered `ok` while
        doing nothing. Presence is what tells the two apart, and it has to be
        presence rather than emptiness because the add form deliberately sends no
        `note` key at all: that is what makes a bare re-add keep an existing note,
        which is behaviour with its own test.

        `earnings_on` is validated as a YYYY-MM-DD day and refused with kind
        `"date"` otherwise. A FORMAT check only, in the spirit of `_SYMBOL_OK`:
        this journal cannot know whether a company reports that day, and refusing
        a date for being implausible would be inventing a calendar it does not
        have. What it can know is that `27/08/2026` is not a day this journal
        writes, and that a countdown derived from `2026-13-45` would be arithmetic
        over something that does not exist -- see `clock.parse_day`.
        """
        body = self._body()
        typed = str(body.get("symbol") or "")
        symbol = watch_symbol(typed)
        action = str(body.get("action") or "add")
        if symbol is None:
            return 400, {"ok": False, "kind": "symbol",
                         "message": f"{typed.strip().upper() or '(empty)'} is not a symbol"}
        if action not in ("add", "remove"):
            return 400, {"ok": False, "kind": "action",
                         "message": f"unknown action {action!r}"}
        # The typed fields, from a LITERAL tuple rather than from the body's own
        # keys: the column names are interpolated into SQL below, so what may be
        # written is decided here and not by the caller.
        fields: dict[str, str | float | None] = {}
        for column in _WATCH_FIELDS:
            if column not in body:
                continue
            typed = str(body[column] or "").strip()
            if column == "earnings_on" and typed and parse_day(typed) is None:
                return 400, {
                    "ok": False, "kind": "date",
                    "message": f"{typed} is not a YYYY-MM-DD date. An earnings "
                               f"date is typed, so it is checked for spelling "
                               f"rather than against a calendar this journal "
                               f"does not have.",
                }
            # Blank means CLEAR. Stripped first, so a field emptied to spaces by a
            # textarea clears rather than storing whitespace that renders as a
            # value the reader cannot see or delete.
            if column.startswith("alert_") and typed:
                # ASCII only, and no digit separators: `float` reads "1_000"
                # and other scripts' digits, SQLite does not, and the level
                # used to be stored as the typed TEXT, which never fires.
                try:
                    level = (float(typed) if typed.isascii() and "_" not in typed
                             else -1.0)
                except ValueError:
                    level = -1.0
                if not (level > 0 and math.isfinite(level)):
                    return 400, {
                        "ok": False, "kind": "alert",
                        "message": f"{typed} is not a price. An alert is a level "
                                   f"above zero, or empty to clear it.",
                    }
                fields[column] = level
                continue
            fields[column] = typed or None
        with open_journal(self.cfg.db_path) as conn:
            if action == "add" and ("alert_above" in fields or "alert_below" in fields):
                problem = _inverted_alert(conn, symbol, fields)
                if problem:
                    return 400, {"ok": False, "kind": "alert", "message": problem}
            if action == "remove":
                cursor = conn.execute(
                    "DELETE FROM watchlist WHERE symbol = ?", (symbol,))
                changed = cursor.rowcount
            else:
                # Only the columns the body actually carried are assigned, so an
                # absent one is untouched by construction rather than by a
                # COALESCE that cannot tell "" from missing. DO NOTHING when the
                # body carried none, which is the bare re-add.
                updates = ", ".join(
                    f"{column}=excluded.{column}"
                    for column in _WATCH_FIELDS if column in fields
                )
                conn.execute(
                    "INSERT INTO watchlist (symbol, note, earnings_on, alert_above,"
                    " alert_below, added_at)"
                    " VALUES (:symbol, :note, :earnings_on, :alert_above,"
                    " :alert_below, :added_at)"
                    " ON CONFLICT(symbol) DO "
                    + (f"UPDATE SET {updates}" if updates else "NOTHING"),
                    {"symbol": symbol, "added_at": _now(),
                     **{column: fields.get(column) for column in _WATCH_FIELDS}},
                )
                changed = 1
            conn.commit()
            # A bare add (no fields) is a new watch: fetch its history now, so the
            # row arrives with its figures rather than dashes until the next job.
            # One request, and a failure is reported rather than refused -- the
            # symbol is watched either way and the job will fill it in.
            fetched = (fetch_watch_bars(conn, symbol)
                       if action == "add" and not fields else None)
            if action == "add" and not fields:
                _refresh_earnings(conn, [symbol], force=True)
        return 200, {"ok": True, "kind": "watchlist", "action": action,
                     "symbol": symbol, "changed": changed, "fetch_error": fetched}

    def _journal_write(self) -> tuple[int, dict[str, Any]]:
        """Write one decision's journal entry.

        The request carries the ANCHOR and the text, and nothing else. Which
        account the decision belongs to, which underlying, and when it opened are
        read here from the fills the anchor named -- broker facts, so a form has
        no business sending them and no way to send them wrong. It also means an
        anchor no fill matches is refused: the journal cannot hold writing about a
        decision this journal has never seen, and a row keyed on a typo would be
        invisible from every surface afterwards.

        KEY-PRESENT SEMANTICS, matching `_watchlist_write` and for the same
        reason: a field absent from the body is left alone, a field present and
        empty is cleared. That is what lets the entry form and the close review be
        two surfaces without either erasing the other's fields -- a whole-row
        write would mean the review blanks the plan it is reviewing.

        THE BODY LIMIT IS RAISED, and that is not a nicety. `_body` answers `{}`
        for a body over its cap, which here would parse as "no fields", which
        `journal.save` reads as an entry emptied -- so a reader whose lessons ran
        long would get `ok` back and find their writing deleted. The length is
        therefore checked explicitly and refused with 413, because this is the one
        table where a silent loss is unrecoverable: everything else in the
        database can be rebuilt from `raw/`.
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > JOURNAL_BODY_LIMIT:
            return 413, {
                "ok": False, "kind": "too-long",
                "message": f"that entry is {length:,} bytes, over the "
                           f"{JOURNAL_BODY_LIMIT:,} this endpoint accepts. Nothing "
                           f"was saved and nothing was changed: shorten it and "
                           f"save again, or the text would have been lost.",
            }
        body = self._body(limit=JOURNAL_BODY_LIMIT)
        anchor = str(body.get("anchor") or "").strip()
        if not anchor:
            return 400, {"ok": False, "kind": "anchor",
                         "message": "no decision named: this position has no "
                                    "fills in the archive, so there is no order "
                                    "to attach an entry to."}
        # Everything except this endpoint's own control keys, PASSED THROUGH rather
        # than filtered to `journal.FIELDS`. Filtering here would drop a name the
        # journal does not declare and answer `ok` -- so a typo in the page's form
        # would post successfully and the text would never be seen again, which for
        # this table means gone, since nothing can re-derive it. `journal.save`
        # decides what is writable, in one place, and refuses the rest loudly.
        told = _shows(body)
        if told == "bad":
            return 400, {"ok": False, "kind": "journal",
                         "message": "`shows` must be null or the [broker, account, "
                                    "anchor] of the entry the card shows. Nothing "
                                    "was saved."}
        values = {k: v for k, v in body.items() if k not in _JOURNAL_CONTROL}
        with open_journal(self.cfg.db_path) as conn:
            if anchor.startswith("t:"):
                seen = conn.execute("SELECT 1 FROM trades WHERE trade_id = ? LIMIT 1",
                                    (anchor[2:].partition("~")[0],)).fetchone()
            else:
                seen = conn.execute("SELECT 1 FROM trades WHERE ib_order_id = ? LIMIT 1",
                                    (anchor,)).fetchone()
            if seen is None:
                return 404, {
                    "ok": False, "kind": "anchor",
                    "message": f"no fill in this journal is {anchor}, so there is "
                               f"no decision to write up.",
                }
            cards = journal_cards(conn)
            card, why = _the_card(cards, anchor, body, after=_KEEP_TEXT)
            if card is None:
                return 409, {"ok": False, "kind": "stale", "message": why}
            # The row the card shows is the one the write edits, IN PLACE under
            # its own key: a key names a fill, which stays with its card, so the
            # row stays on the card it was written on whatever links and later
            # statements do. A card showing none starts one under its own key.
            # The page says which row it shows, and is refused where that is no
            # longer this card's, which a write could only get wrong.
            shown = journal_shown(journal.entries(conn), cards).get(anchor)
            showing = (None if shown is None else
                       (shown.broker, shown.account_id, shown.anchor_order_id))
            own = (card.key, (card.key[0], card.key[1], card.anchor))
            if ("shows" in body and told != showing) or (
                    "shows" not in body and showing is not None and showing not in own):
                return 409, {
                    "ok": False, "kind": "stale",
                    "message": "this position's write-up has changed since the page "
                               f"loaded, so saving here could overwrite other text. "
                               f"{_KEEP_TEXT}"}
            if shown is not None:
                broker, account, filed = shown.broker, shown.account_id, shown.anchor_order_id
                underlying, opened_on = shown.underlying_symbol, shown.opened_on
            else:
                broker, account, filed = card.key
                trades = sorted({part.partition("~")[0] for _b, part in card.parts})
                target = conn.execute(
                    # Options carry the underlying; equities ARE it.
                    "SELECT COALESCE(underlying_symbol, symbol) AS underlying,"
                    f" MIN(trade_date) AS opened_on FROM trades WHERE broker = ?"
                    f" AND trade_id IN ({', '.join('?' for _ in trades)})",
                    (broker, *trades),
                ).fetchone()
                underlying, opened_on = target["underlying"], target["opened_on"]
            try:
                entry = journal.save(
                    conn, filed, account_id=account, values=values,
                    underlying_symbol=underlying, opened_on=opened_on, broker=broker,
                )
            except journal.JournalError as exc:
                return 400, {"ok": False, "kind": "journal", "message": str(exc)}
        return 200, {
            "ok": True, "kind": "journal", "anchor": anchor,
            # None when the write emptied the entry, which the page renders as an
            # un-journalled card again rather than leaving a stale badge on it.
            "entry": entry.payload() if entry else None,
        }

    def _odte_refresh(self) -> tuple[int, dict[str, Any]]:
        """Fetch the S&P and VIX now and answer the calculator's reading.

        What the 0DTE tab calls on open and on a timer while open. A fetch that
        fails still answers 200 with the stored reading and its verdict, because
        the reading's own `fresh` flag is what the page acts on: a failed network
        call is one reason a reading can be stale, not a different kind of reply.
        """
        now = datetime.now(UTC)
        with open_journal(self.cfg.db_path) as conn:
            error = refresh_odte_bars(conn, now=now)
            context = odte_context_data(conn, now=datetime.now(UTC))
        return 200, {"ok": error is None, "kind": "odte", "error": error,
                     "context": context}

    def _link_write(self) -> tuple[int, dict[str, Any]]:
        """Join two decisions by hand, or undo a join.

        The body names two ANCHORS, the handles of the two cards, and
        `unlink: true` to remove the pair instead, as stored (`Lifecycle.links`).
        Both must be current cards, on one underlying: a roll continues a
        position, and joining two symbols would merge two decisions the reader
        can then only see as one. The pair is stored under the two cards' keys,
        their first fills, so it stays with the fills it joined.

        REFUSED when it would hide writing. A card shows one write-up, so where
        BOTH cards show one, whatever id each was filed under, the joined card
        would show one of them and the other would stop showing on any card. It
        would still be in the table, but nothing on the page reaches it, and for
        the one table a re-ingest cannot rebuild that reads as lost. Where only
        one shows a write-up, the joined card shows it.
        """
        body = self._body()
        a = str(body.get("anchor") or "").strip()
        b = str(body.get("joins") or "").strip()
        broker = str(body.get("broker") or DEFAULT_BROKER).strip()
        if not a or not b:
            return 400, {"ok": False, "kind": "link",
                         "message": "a link needs two positions to join."}
        if a == b:
            return 400, {"ok": False, "kind": "link",
                         "message": "a position cannot be linked to itself."}
        with open_journal(self.cfg.db_path) as conn:
            if body.get("unlink"):
                gone = journal.unlink(conn, a, b, broker=broker)
                return 200, {"ok": True, "kind": "link", "removed": gone}
            # Each end the one current card it names, as a journal write's is:
            # the anchor alone, never the order, which can name two cards.
            cards = journal_cards(conn)
            ends = []
            for end in (a, b):
                card, why = _the_card(cards, end, {"broker": broker},
                                      after="Reload the page and link again. Nothing "
                                            "was linked.")
                if card is None:
                    return 409, {"ok": False, "kind": "stale", "message": why}
                ends.append(card)
            unders = [conn.execute(
                "SELECT COALESCE(underlying_symbol, symbol) AS u FROM trades"
                " WHERE broker = ? AND trade_id = ?",
                (card.key[0], card.key[2][2:].partition("~")[0])).fetchone()["u"]
                for card in ends]
            if unders[0] != unders[1]:
                return 400, {"ok": False, "kind": "link",
                             "message": f"{unders[0]} and {unders[1]} are different "
                                        f"underlyings, so they cannot be one "
                                        f"position."}
            shown = journal_shown(journal.entries(conn), cards)
            if all(card.anchor in shown for card in ends):
                return 409, {"ok": False, "kind": "link",
                             "message": "both positions have a write-up, and the "
                                        "joined card shows one, so the other would "
                                        "stop showing. Copy what you need into one "
                                        "and clear the other first. Nothing was "
                                        "linked."}
            try:
                # Filed under the two cards' keys, their first fills, so the link
                # stays with the fills it joined; see `campaigns.link`.
                pair = journal.link(conn, ends[0].key[2], ends[1].key[2], broker=broker)
            except journal.JournalError as exc:
                return 400, {"ok": False, "kind": "link", "message": str(exc)}
        return 200, {"ok": True, "kind": "link", "pair": list(pair)}

    def _restart_soon(self) -> None:
        """Ask `serve` to stop once this reply has been sent.

        Deferred, because setting the event here would race the reply: the
        server can shut down before the page learns that it asked for this.
        """
        threading.Timer(0.5, self.cfg.restart.set).start()

    def _update_apply(self) -> tuple[int, dict[str, Any]]:
        """Download and stage the latest release, then restart to swap it in."""
        try:
            release = updates.latest_release()
            updates.stage(release)
        except updates.UpdateCurrent as exc:
            # Its own kind, so a banner from an older check can take itself down.
            return 409, {"ok": False, "kind": "current", "message": str(exc)}
        except updates.UpdateRefused as exc:
            return 409, {"ok": False, "kind": "refused", "message": str(exc)}
        except (OSError, ValueError, KeyError, zipfile.BadZipFile,
                http.client.HTTPException) as exc:
            # BadZipFile for a body that is not a zip (an error page), and
            # HTTPException for one cut off mid-download (IncompleteRead):
            # neither is an OSError.
            return 502, {"ok": False, "kind": "download",
                         "message": f"could not download the update: {exc}"}
        self._restart_soon()
        return 202, {"ok": True, "kind": "restarting", "version": release.version}

    def _import_journal(self) -> tuple[int, dict[str, Any]]:
        """Adopt a journal another download left, then restart to move it.

        The source must be one `install.previous_journals` found: `choose_import`
        checks that, so this endpoint cannot move an arbitrary folder.
        """
        if not os.environ.get("OPTJOURNAL_SUPERVISED"):
            return 409, {"ok": False, "kind": "refused",
                         "message": "start optjournal with its Start file to do this"}
        source = str(self._body().get("source") or "")
        try:
            install.choose_import(Path(source))
        except install.RelocateRefused as exc:
            return 400, {"ok": False, "kind": "refused", "message": str(exc)}
        self._restart_soon()
        return 202, {"ok": True, "kind": "restarting", "source": source}

    def _restart(self) -> tuple[int, dict[str, Any]]:
        """Restart onto the code on disk, for the restart banner's Restart now."""
        if restart_by() is None:
            return 409, {"ok": False, "kind": "refused",
                         "message": "this optjournal was not opened with its Start "
                                    "file, so nothing would start it again. Stop it "
                                    "and start it yourself."}
        self._restart_soon()
        return 202, {"ok": True, "kind": "restarting"}

    def _job_run(self) -> tuple[int, dict[str, Any]]:
        """Run one registered job now. The page's only write to the scheduler.

        The target is in the request BODY, not the path, matching `/api/watchlist`.
        That is what keeps `do_POST`'s routing to exact string comparisons, which is
        in turn what makes the `Origin` guard's position ahead of the router a
        STRUCTURAL guarantee for every endpoint added later rather than something
        each new route has to remember. A path like `/api/jobs/run/sync` would need
        prefix matching, and a prefix match is where an unguarded route hides.

        Returns 202, not 200: the run has completed by the time this returns (there
        is no worker thread until step 6), but the status the caller wants is in the
        ledger row, and `GET /api/jobs/run?id=` is where it lives. Answering 200
        with a body would invite the page to read an outcome from the wrong place.
        """
        body = self._body()
        name = str(body.get("job") or "").strip()
        if self.cfg.demo and any(job.name == name and job.spends_broker_request
                                 for job in JOBS):
            # The jobs resolve the stored query id themselves, so the demo's
            # refusal has to be here rather than in an id it hands them.
            return 400, {"ok": False, "kind": "demo",
                         "message": f"{name} fetches from IBKR, and the demo journal "
                                    f"never does."}
        try:
            with open_journal(self.cfg.db_path) as conn:
                run_id = run_job(
                    conn, name,
                    ctx=JobContext(
                        archive_dir=self.cfg.archive_dir,
                        db_path=self.cfg.db_path,
                        # The override only, like the scheduler's: the job
                        # resolves the stored id per run, so one saved in
                        # Settings since startup is the one this run uses.
                        query_id=self.cfg.query_id,
                        assets=self.cfg.assets,
                    ),
                )
        except UnknownJob:
            return 400, {
                "ok": False, "kind": "unknown",
                "message": f"no job named {name or '(empty)'}",
                "jobs": [job.name for job in JOBS],
            }
        except JobBusy as exc:
            # 409 with the run to watch, so the page polls the run already in
            # flight instead of showing an error for a working system.
            return 409, {"ok": False, "kind": "busy", "job": exc.job,
                         "run_id": exc.run_id,
                         "message": f"{exc.job} is already running"}
        return 202, {"ok": True, "kind": "queued", "job": name, "run_id": run_id}

    def _job_status(self, params: dict[str, list[str]]) -> tuple[int, dict[str, Any]]:
        """One ledger row by id. Read-only, no migrate, ~1 ms.

        NO MIGRATE, deliberately: this is polled every second or two while a job
        runs, and `migrate` takes the cross-process lock the job's own writes need.
        `open_journal` is not used for the same reason.
        """
        try:
            run_id = int((params.get("id") or ["0"])[0])
        except ValueError:
            return 400, {"ok": False, "kind": "id", "message": "id must be an integer"}
        if not 0 < run_id < 2**63:
            # No run has it, and SQLite cannot bind an integer past 64 bits
            # (OverflowError), so this is answered before asking.
            return 404, {"ok": False, "kind": "missing",
                         "message": f"no run {run_id}"}
        conn = connect(self.cfg.db_path)
        try:
            row = conn.execute(
                "SELECT id, job, fired_for, started_at, finished_at, status,"
                " detail, done, total FROM job_runs WHERE id = ?", (run_id,)
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            return 404, {"ok": False, "kind": "missing",
                         "message": f"no run {run_id}"}
        return 200, {"ok": True, "kind": "run", **dict(row)}

    def do_POST(self) -> None:  # noqa: N802 - stdlib naming
        path, _, _q = self.path.partition("?")
        # BEFORE the route check, so every write endpoint added later is covered
        # by default rather than by remembering. A 403 here costs a foreign page
        # nothing; letting it through costs an IBKR request.
        if not self._addressed_here():
            return
        if not self._same_origin():
            self._json(403, {
                "ok": False, "kind": "origin",
                "message": "cross-origin writes are refused: this journal has no "
                           "authentication, so a page you have open could "
                           "otherwise spend your IBKR request budget.",
            })
            return
        try:
            self._route_post(path)
        except sqlite3.OperationalError as exc:
            if not _is_busy(exc):
                # Only a busy journal is "locked, try again". A read-only file,
                # a full disk or a damaged database will not change by waiting,
                # so the reply carries SQLite's own words instead.
                log.warning("POST %s hit a database error: %s", path, exc)
                self._json(500, {"ok": False, "kind": "database",
                                 "message": f"the journal could not be written: "
                                            f"{exc}"})
                return
            # A LOCKED DATABASE OTHERWISE ANSWERS NOTHING AT ALL, and that was
            # measured rather than assumed: `do_POST` caught nothing, and
            # `BaseHTTPRequestHandler` has no error handler, so the exception
            # escaped the handler and the connection was dropped. A real request
            # against a journal held by `BEGIN EXCLUSIVE` got
            # `RemoteDisconnected: Remote end closed connection without response`
            # after 16.06s -- one BUSY_TIMEOUT_MS -- while the same journal
            # answered `GET /api/state` in 0.03s, because WAL lets readers through.
            # The page then shows a browser network error, which names neither the
            # cause nor the fact that waiting would fix it.
            #
            # Guarded HERE, before routing, for the same reason as the `Origin`
            # check: every endpoint added later inherits it instead of remembering.
            log.warning("POST %s hit a locked database: %s", path, exc)
            self._json(503, {
                "ok": False, "kind": "busy",
                "message": "the journal is locked by another writer; try again in "
                           "a moment.",
            })
            return
        except Exception as exc:  # noqa: BLE001 - the last resort, see `_failed`
            self._failed(exc)

    def _route_post(self, path: str) -> None:
        """The routing itself, so `do_POST` can wrap all of it in one guard."""
        if path == "/api/market/fetch":
            self._json(*self._market_fetch())
            return
        if path == "/api/watchlist":
            self._json(*self._watchlist_write())
            return
        if path == "/api/journal":
            self._json(*self._journal_write())
            return
        if path == "/api/jobs/run":
            self._json(*self._job_run())
            return
        if path == "/api/links":
            self._json(*self._link_write())
            return
        if path == "/api/odte/refresh":
            self._json(*self._odte_refresh())
            return
        if path == "/api/settings":
            self._json(*self._settings_write())
            return
        # Its own path rather than a key on /api/settings, because it is a
        # different KIND of write: a credential to the OS keyring, bounded by a
        # deadline, with a reply shaped like the token status rather than like a
        # preferences save. See `_token_write` and `_settings_write`.
        if path == "/api/settings/token":
            self._json(*self._token_write())
            return
        if path == "/api/settings/tastytrade":
            self._json(*self._tasty_write())
            return
        if path == "/api/update":
            self._json(*self._update_apply())
            return
        if path == "/api/install/import":
            self._json(*self._import_journal())
            return
        if path == "/api/restart":
            self._json(*self._restart())
            return
        if path != "/api/sync":
            self._json(404, {"error": "not found"})
            return
        if self.cfg.demo:
            self._json(400, {"ok": False, "kind": "demo",
                             "message": "this is the demo journal, which never "
                                        "fetches from IBKR."})
            return
        query_id = self._effective_query_id()
        if not query_id:
            self._json(400, {
                "ok": False, "kind": "config",
                "message": "No Flex query ID configured. Set one in Settings, "
                           "or run `optjournal setup`.",
            })
            return
        # Serialised: two concurrent syncs would each spend a request and race
        # on the same archive directory.
        if not self.cfg.sync_lock.acquire(blocking=False):
            self._json(409, {"ok": False, "kind": "busy",
                             "message": "A sync is already running."})
            return
        try:
            reply = _do_sync(
                db_path=self.cfg.db_path,
                archive_dir=self.cfg.archive_dir,
                query_id=query_id,
                assets=self.cfg.assets,
            )
            self._json(_SYNC_STATUS.get(str(reply.get("kind")), 200), reply)
        finally:
            self.cfg.sync_lock.release()


class _Server(http.server.ThreadingHTTPServer):
    """The listener `serve` and `serve_ephemeral` both run."""

    daemon_threads = True
    address_family = socket.AF_INET
    # `http.server` turns SO_REUSEADDR on, which lets a restart bind past the
    # last run's TIME_WAIT on POSIX. On Windows it lets a second socket bind a
    # port another is listening on, so two Start files opened at once ran two
    # servers and two schedulers on one journal. asyncio makes the same choice.
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # Set once `serve_forever()` runs. The constructor binds and listens, so
        # a supervisor can see the port and signal a stop while socketserver's
        # private shutdown event is still unset, and `shutdown()` in that
        # interval waits forever. `service_actions()` is first called after
        # `serve_forever()` has cleared that event and entered its loop.
        self.serving = threading.Event()
        super().__init__(*args, **kwargs)

    def service_actions(self) -> None:
        self.serving.set()


def serve(
    *,
    db_path: Path,
    archive_dir: Path,
    query_id: str | None = None,
    assets: tuple[str, ...] = DEFAULT_ASSET_FILTER,
    host: str = "127.0.0.1",
    port: int = 8765,
    scheduler: bool = True,
    demo: bool = False,
) -> bool:
    """Serve the UI until interrupted. Loopback only, by construction.

    Returns True when it stopped for a restart (an update or a journal import
    is waiting for the launcher, or the page asked), False when it was asked to
    stop. The caller starts it again: see `restart_by`.

    `scheduler=True` starts the 60-second reconciler in this process, which is what
    makes `serve` the application rather than a viewer. In-process for one measured
    reason: the IBKR fetch cooldown is a check-then-act guard on a hard lockout
    budget, so the scheduled sync and the browser's Sync button being two threads in
    one process beats two blind processes sharing a file.
    """
    if not _is_loopback(host):
        raise ValueError(
            f"refusing to bind {host!r}: this UI has no authentication and "
            f"exposes an entire brokerage account. Loopback only."
        )

    # Read once here and discard. The page is now read per request, so without
    # this a missing or unreadable page.html would not surface until someone
    # loaded the browser and got a 500. Failing at startup keeps the fast
    # signal the old import-time read gave us.
    page_html()

    # `query_id` is the explicit override only, for the reason `ServeConfig`
    # gives: each run resolves the stored id through `settings.query_id`, so
    # one saved from the page reaches the next scheduled sync. Built before the
    # config, which carries it so a settings save can ask it to collect now.
    clock = Scheduler(ctx=JobContext(
        archive_dir=archive_dir, db_path=db_path, query_id=query_id,
        assets=tuple(assets),
    )) if scheduler else None
    cfg = ServeConfig(
        db_path=db_path,
        archive_dir=archive_dir,
        query_id=query_id,
        assets=tuple(assets),
        demo=demo,
        collector=clock,
    )

    # ThreadingHTTPServer instantiates its handler class per request; partial
    # prepends the config, which is the stdlib-sanctioned way to inject
    # dependencies into a BaseHTTPRequestHandler.

    # Install stop handlers BEFORE binding the listener. A parent process can
    # observe the bound socket immediately, and the shutdown tests do exactly
    # that; installing below `_Server(...)` left a real interval where SIGINT,
    # SIGTERM or Windows Ctrl+Break took its default action or was missed.
    #
    # A LIST THE HANDLER APPENDS TO, not an Event it sets, and not a print.
    # CPython runs the handler on the main thread between two bytecodes, and that
    # can be inside `Event.wait` just as it re-acquires the event's lock: `set()`
    # then waits for a lock its own thread holds, for ever, and every later
    # signal lands in the same wait. Observed once on a real `serve` after
    # SIGTERM. `print` has the same shape through the stdout buffer's lock. An
    # append takes no lock, and the main loop below polls for it.
    stopped: list[int] = []

    def _bye(signum: int, _frame: Any) -> None:
        stopped.append(signum)

    # Installed only when this is the main thread. `signal.signal` raises
    # ValueError elsewhere, and `serve` is importable and callable from a test.
    stop_signals = [signal.SIGTERM, signal.SIGINT]
    if hasattr(signal, "SIGBREAK"):
        # Ctrl+Break is the Windows console event a parent process can send
        # to a new process group. Ctrl+C still arrives as SIGINT.
        stop_signals.append(signal.SIGBREAK)
    for sig in stop_signals:
        with contextlib.suppress(ValueError):
            signal.signal(sig, _bye)

    with _Server((host, port), partial(_Handler, cfg)) as httpd:
        actual = httpd.socket.getsockname()[1]
        print(f"optjournal UI on http://{host}:{actual}")
        print("  loopback only, no authentication -- do not expose this port")
        if not demo and not prefs.query_id(query_id):
            # NAMES THE SCHEDULER, not just the button. The button being disabled is
            # visible in the page; the sync JOB failing on every due tick is only
            # visible to someone who opens the ledger, and that is the shape this
            # went wrong in -- a supervised serve logged `failed -- no Flex query id
            # configured` for as long as it ran while `optjournal sync` in a shell
            # worked, because only the CLI read $OPTJOURNAL_QUERY_ID.
            print("  no query id (Settings, --query-id or $OPTJOURNAL_QUERY_ID):"
                  " Sync now is disabled until one is set")
            if scheduler:
                print("  and the scheduled sync job fails until then")
        if clock is None:
            print("  scheduler OFF (--no-scheduler): nothing runs unless you press it")
        else:
            clock.start()
            print(f"  scheduler on, {clock.tick_s}s tick; Settings > Advanced shows "
                  f"what each job did")

        # SERVE_FOREVER ON A THREAD, MAIN THREAD BLOCKED ON AN EVENT, and this
        # shape is forced rather than stylistic.
        #
        # The natural reading -- `serve_forever()` on the main thread plus a
        # `SIGTERM` handler calling `httpd.shutdown()` -- DEADLOCKS. Reproduced from
        # first principles with the bare stdlib:
        #
        #     serve_forever on the MAIN thread:  HANDLER ENTERED, then still alive
        #                                        3s later; shutdown() never returned
        #     serve_forever on a THREAD:         SHUTDOWN RETURNED, exited in 1.0s
        #
        # CPython delivers signals on the main thread, so the handler interrupts
        # `serve_forever` and then calls `shutdown()`, which waits on an event only
        # `serve_forever` can set. `socketserver`'s own docstring says it: "This must
        # be called while serve_forever() is running in another thread, or it will
        # deadlock."
        #
        # The consequence is worse than a slow exit BECAUSE this process now holds a
        # scheduler: `clock.stop()` below would never run, so the heartbeat would
        # keep advancing while the listener was dead -- inverting the one honesty
        # signal this whole plan was built to provide. The port would also stay
        # LISTEN-bound, so launchd's respawn fails with Errno 48 and its
        # `ExitTimeOut` eventually SIGKILLs, orphaning the in-flight run's `running`
        # row on every NORMAL stop.
        #
        # `serve_ephemeral` has always had this shape, which is why the suite never
        # saw the problem: it exercised the safe arrangement and shipped the unsafe
        # one.
        server_thread = threading.Thread(
            target=httpd.serve_forever,
            name="optjournal-http",
            daemon=True,
        )
        server_thread.start()
        while not httpd.serving.wait(0.1):
            if not server_thread.is_alive():
                raise RuntimeError("HTTP serving thread exited during startup")
        try:
            # POLLED ON A SHORT SLEEP, for the same reason the `serving` barrier
            # above is, and this asymmetry was a real bug: a bare `Event.wait()`
            # parks the main thread in a lock acquire that Windows does not
            # interrupt, so CPython (which runs signal and console-control
            # handlers on the main thread only) could not run `_bye` until the
            # wait returned. Whether that deadlocked depended purely on whether
            # Ctrl+Break arrived before or after the main thread entered the wait,
            # which is why it presented as flakiness: three consecutive
            # windows-latest runs failed `tests/test_shutdown.py`, each on a
            # different test in the file, while the same suite passed on ubuntu and
            # on the commit before. A sleep holds no lock the handler could want,
            # and ends in at most 0.2 s on every platform.
            #
            # Waking five times a second costs nothing measurable and makes the stop
            # deterministic on every platform.
            while not stopped and not cfg.restart.is_set():
                time.sleep(0.2)
            if stopped:
                print(f"\nsignal {stopped[0]}, stopping")
        except KeyboardInterrupt:
            print("\nstopped")
        finally:
            # ORDER MATTERS: the scheduler stops first, so no tick is mid-write when
            # the listener goes away, and joined rather than abandoned -- a tick
            # writing to a journal the caller is about to move is the kind of race
            # that shows up once.
            if clock is not None:
                clock.stop()
            httpd.shutdown()
    return cfg.restart.is_set()


@contextmanager
def serve_ephemeral(
    *,
    db_path: Path,
    archive_dir: Path,
    query_id: str | None = None,
    assets: tuple[str, ...] = DEFAULT_ASSET_FILTER,
    demo: bool = False,
    collector: Scheduler | None = None,
) -> Iterator[str]:
    """A real server on an OS-picked port, for the duration of the block.

    Yields the base URL. Wired through the same `ServeConfig` and `_Handler` as
    `serve()`, so a caller exercises the production request path rather than a
    lookalike -- which is the whole point, and the reason this lives here rather
    than in whichever caller needed it first.

    It exists because the sweep and the browser-render test had each built this
    twelve-line spin-up for themselves, byte-identical down to the docstring
    phrase "not a lookalike", and both reached through `web._Handler` -- a
    private name, so the copies could not even be called wrong, only kept in
    step by hand. Port 0 in both, so neither collides with a journal already
    serving on 8765.

    Unlike `serve()` this does not print, does not block, and does not refuse a
    non-loopback host, because it never binds one: 127.0.0.1 is hardcoded.

    IT NEVER STARTS THE SCHEDULER, and that is a safety property rather than a
    convenience. `tests/conftest.py` points `RAW_DIR` at the LIVE `raw/` directory,
    and six call sites -- four in `tests/test_web.py`, one in `test_rendered.py`, one
    in `sweep.py` -- pass it here. A scheduler started by default would let the test
    suite fire real IBKR fetches against the real archive and the real
    `.fetch-state.json`, spending a rate-limited budget on a `pytest` run. There is
    deliberately no parameter to turn it on: a test that wants the loop constructs
    `jobs.Scheduler` directly against a scratch database, which is explicit at the
    call site and cannot be defaulted wrong. Such a test may hand it in as
    `collector`, so a settings save reaches it; it is never started here.
    """
    cfg = ServeConfig(
        db_path=db_path,
        archive_dir=archive_dir,
        query_id=query_id,
        assets=tuple(assets),
        demo=demo,
        collector=collector,
    )

    httpd = _Server(("127.0.0.1", 0), partial(_Handler, cfg))
    port = httpd.socket.getsockname()[1]
    # A twentieth of a second between polls rather than the default half:
    # `shutdown()` waits out one poll, and most tests open one of these.
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05},
                     daemon=True).start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        httpd.shutdown()


#: The page is a separate file so it can be edited with HTML/CSS tooling and
#: diffed sensibly, rather than living as a multi-hundred-line string literal.
PAGE_PATH = Path(__file__).resolve().parent / "page.html"

#: The 0DTE tab's Broker Companion: the two scratch pads in a window small enough
#: to float over a broker's order ticket. A SECOND DOCUMENT, and the reason is in
#: its own comment block -- the shell, the nine tabs and the /api/state fetch are
#: neither wanted nor needed at 330 pixels, and three numbers in a hash are the
#: whole of its input. It shares `app.css` and both pure modules with the page, so
#: nothing about it is a second implementation of anything.
COMPANION_PATH = Path(__file__).resolve().parent / "companion.html"

#: What `/static/` will serve, by extension. An allowlist rather than a lookup
#: through `mimetypes`, and the reason is the 404 above: an extension absent
#: here is not served at all. The handler used to answer `text/javascript` for
#: every file it held, which was true while the directory held one .js module
#: and would have shipped the favicon as a script the moment a second file
#: arrived -- `nosniff` is set, so the browser would have refused it rather
#: than guessing. Adding a type is a deliberate act, which is the point.
STATIC_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    # The stylesheet, extracted from page.html's <style> block. `nosniff` is set,
    # so the type has to be right or the browser drops it and the page renders
    # unstyled -- which is the loud failure this allowlist is for.
    ".css": "text/css; charset=utf-8",
    # Geist and Geist Mono, self-hosted under static/fonts/ with their license.
    # Same-origin like everything else here, so `default-src 'self'` covers
    # them with no CSP change; the license and provenance note beside them are
    # .txt and .md, which are absent from this table and therefore not served.
    ".woff2": "font/woff2",
}


def page_html() -> str:
    """The page markup, read fresh on every call.

    Deliberately not cached at import, which is what it used to do. The stale
    copy cost real time: a server left running from an earlier session kept
    serving a pre-edit page, three restart attempts silently failed to bind
    the port and so appeared to change nothing, and a screenshot taken to
    verify a UI change showed the old layout -- which would have been reported
    as the change not working rather than as a stale process.

    Re-reading is ~40KB from the page cache on a loopback-only, single-user
    tool where the page is fetched once per load. That is orders of magnitude
    cheaper than the failure mode it removes, and it means editing the file is
    enough: reload the browser and the edit is there.
    """
    return PAGE_PATH.read_text(encoding="utf-8")


#: The folder whose `*.py` files this process imported. The page is re-read per
#: request (above) but the Python is not, so a server left running across a merge
#: serves the new page against the old payload and nothing on screen says so.
_PACKAGE = Path(__file__).resolve().parent


def _code_mtime() -> float:
    """The newest modification time among this package's own Python files."""
    return max(p.stat().st_mtime for p in _PACKAGE.glob("*.py"))


#: `_code_mtime()` when this module was imported. Newer on disk means the code
#: changed under a running process, and only a restart loads it.
_CODE_MTIME = _code_mtime()


#: When this process imported the server. A restart is a new process, so a
#: page waiting on one sees this change even where the version does not.
_STARTED = time.time()


def restart_by() -> str | None:
    """What starts `serve` again once the page's Restart now has stopped it.

    "launcher" where the Start file's launcher runs it: `serve` exits with
    `cli.EXIT_RESTART` and the launcher starts it again. "self" for a `serve`
    run any other way on POSIX, a shell or a launchd agent: it replaces itself
    with the same command (`cli.cmd_serve`). None on Windows run by hand, where
    replacing a process starts a second one the console no longer holds.

    An update and a journal import need the launcher itself, which swaps files
    in between two runs, so they ask `OPTJOURNAL_SUPERVISED` and not this.
    """
    if os.environ.get("OPTJOURNAL_SUPERVISED"):
        return "launcher"
    return "self" if os.name == "posix" else None


def companion_html() -> str:
    """The Broker Companion's markup, read fresh on every call, like the page."""
    return COMPANION_PATH.read_text(encoding="utf-8")
