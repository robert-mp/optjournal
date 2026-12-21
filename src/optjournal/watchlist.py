"""The watchlist's writes: which symbols the reader watches, and what they typed
about each.

The one writer the page's endpoint and `optjournal watch` both call, so the two
surfaces cannot store different rows for one request. The block both surfaces
print is `watchlist_data`, with what its figures are measured against
(`rules_data`). The fetched figures beside them, quotes, IV ranks and
earnings dates, are asked here through the feeds value a caller hands in
(`quotes`, `refresh_earnings`); only the page asks, because a command that shows
the list spends no request.

KEY-PRESENT SEMANTICS. A field absent from a write is left alone; a field
present and empty is written NULL. Presence rather than emptiness, because the
page's add form sends no `note` at all: that is what makes a bare re-add keep an
existing note, while an emptied note box still clears it.
"""

from __future__ import annotations

import logging
import math
import re
import sqlite3
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal, TypedDict

from optjournal import clock, iv, trend, vol
from optjournal.bars import session_closes, underlying_conids, watch_key, weekly_closes
from optjournal.campaigns import Campaign, open_by_underlying
from optjournal.clock import DAY_FORM, parse_day
from optjournal.config import Refused
from optjournal.db import open_journal, upsert
from optjournal.db import write as unit
from optjournal.earnings import Earnings
from optjournal.feeds import Feeds
from optjournal.iv import band as iv_band
from optjournal.net import FetchError
from optjournal.outcome import plural
from optjournal.tasty import CredentialsMissing, CredentialsRefused, CredentialsUnreadable
from optjournal.trend import bucket, bxtrender_short
from optjournal.vol import (
    WEEK_SESSIONS,
    WINDOW_SESSIONS,
    change,
    rank,
    rank_band,
    realised_vol,
    realised_vol_series,
    session_move,
)

log = logging.getLogger(__name__)

#: A symbol is letters, digits, dot, dash -- enough for BRK.B and foreign
#: listings, and not enough for a path or a quote. Not a ticker universe: this
#: journal has no such list, and inventing one would reject a legitimate foreign
#: listing. A symbol that does not exist stores a row with no bars, which the tab
#: renders as a dash.
_SYMBOL_OK = re.compile(r"^[A-Za-z0-9.\-]+$")

#: The longest symbol stored: enough for any listing's ticker with its suffix.
SYMBOL_LENGTH = 24

#: What tastytrade's figures wait on the reader for, rather than on a retry: no
#: credentials stored, a pair tastytrade refuses, or a keyring that cannot be
#: read. Nothing was asked of tastytrade.
_NEEDS_READER = (CredentialsMissing, CredentialsRefused, CredentialsUnreadable)

#: Whose a row's earnings date is (`WatchRow.earnings_source`).
EarningsSource = Literal["typed", "confirmed", "estimated"]

#: Which feed a fetched earnings date came from (`WatchRow.earnings_feed`).
EarningsFeed = Literal["nasdaq", "tastytrade", "history"]

#: What an estimated earnings date is printed after, on the tab and in `optjournal
#: watch`, so a guess never reads as a known date.
EARNINGS_MARK = "~"

#: Whose a row's earnings date is, in words, as the tab's title and drawer say it.
EARNINGS_SAID: dict[EarningsSource, str] = {
    "typed": "recorded by you",
    "confirmed": "announced (Nasdaq, from Zacks)",
    "estimated": "estimated by Zacks from past reporting dates, not yet announced",
}

#: The same for a date tastytrade listed, which does not say which kind its date
#: is (`tasty`): one with a release time is taken as announced, and one without
#: says it may not be.
EARNINGS_LISTED: dict[Literal["confirmed", "estimated"], str] = {
    "confirmed": "listed by tastytrade with its release time",
    "estimated": "listed by tastytrade with no release time yet, so it may be an estimate",
}

#: The same for a date estimated here from past report days (`earnings.parse_history`).
EARNINGS_GUESSED = ("estimated a year after the same quarter's last report, as neither "
                    "Nasdaq nor tastytrade lists the next one yet")

#: Whose earnings date a row counts down to, as the tab's two tips and `optjournal
#: watch` say it: a recorded one wins over a fetched one, and Nasdaq's over
#: tastytrade's (`watchlist_data`, `refresh_earnings`).
EARNINGS_WHOSE = (
    "Earnings dates are the ones you recorded, else the ones Nasdaq lists from Zacks, "
    "else the ones tastytrade lists, else a year after the same quarter's last report, "
    f"and {EARNINGS_MARK} marks an estimate rather than "
    "a date the company announced"
)

#: The columns a write may set, in the order the upsert names them. A tuple
#: rather than "whatever keys the request has", because these names are
#: interpolated into the SQL: what is writable is decided here, and no write sets
#: a fetched or derived figure.
FIELDS = ("note", "earnings_on", "alert_above", "alert_below")


def symbol(text: str) -> str:
    """`text` as the watchlist stores a symbol: stripped and upper-cased, then held
    to `_SYMBOL_OK` and `SYMBOL_LENGTH`, so no surface stores a symbol the page's
    Remove would refuse."""
    typed = text.strip().upper()
    if len(typed) <= SYMBOL_LENGTH and _SYMBOL_OK.match(typed):
        return typed
    raise Refused("symbol", f"{typed!r} is not a symbol: letters, digits, dot and dash, "
                            f"like BRK.B.")


def fields(values: Mapping[str, str | None]) -> dict[str, str | float | None]:
    """The `FIELDS` present in `values`, as they are stored, or `Refused`.

    Each is stripped first, so a field emptied to spaces clears rather than
    storing whitespace the reader can neither see nor delete. `earnings_on` is a
    YYYY-MM-DD day: a FORMAT check only, since the reader's date outranks the
    fetched estimate and nothing here can call it wrong, while a countdown derived
    from `2026-13-45` would be arithmetic over something that does not exist
    (`clock.parse_day`). An alert is a price above zero.
    """
    out: dict[str, str | float | None] = {}
    for column in FIELDS:
        if column not in values:
            continue
        typed = (values[column] or "").strip()
        if column == "earnings_on" and typed and parse_day(typed) is None:
            raise Refused(
                "date", f"{typed} is not a {DAY_FORM} date. A typed earnings date "
                        f"outranks the fetched one, so it is checked only for being a "
                        f"real day in that form.")
        if column.startswith("alert_") and typed:
            # ASCII only, and no digit separators: `float` reads "1_000" and other
            # scripts' digits, SQLite does not, so a level is held to what both
            # read as a number.
            try:
                level = float(typed) if typed.isascii() and "_" not in typed else -1.0
            except ValueError:
                level = -1.0
            if not (level > 0 and math.isfinite(level)):
                raise Refused("alert", f"{typed} is not a price. An alert is a level "
                                       f"above zero, or empty to clear it.")
            out[column] = level
            continue
        out[column] = typed or None
    return out


def _inverted_alert(conn: sqlite3.Connection, watched: str,
                    values: dict[str, Any]) -> str | None:
    """Why this alert pair can never be quiet, or None when it can.

    Above 100 and below 900 is crossed at every price, so the bell would ring for
    ever. Judged with the level already stored for a side the write does not
    carry, because a write may set one side only. Clearing a side is never
    refused, so an old inverted pair can always be undone.
    """
    stored = conn.execute(
        "SELECT alert_above, alert_below FROM watchlist WHERE symbol = ?", (watched,)
    ).fetchone()
    pair = []
    for column in ("alert_above", "alert_below"):
        value = values[column] if column in values else (
            stored[column] if stored else None)
        pair.append(None if value is None else float(value))
    above, below = pair
    if above is None or below is None or above > below:
        return None
    return (f"an alert above {above:g} and below {below:g} is crossed at every "
            f"price: the level above has to be higher than the level below.")


def write(conn: sqlite3.Connection, watched: str,
          values: dict[str, str | float | None], *,
          if_absent: bool = False) -> tuple[bool, bool]:
    """Watch `watched`, and store the `fields` it was given, in the caller's
    unit (`db.write`), so a command naming several symbols writes all of them or
    none. Whether it inserted, False when `watched` was already watched, and
    whether it stored anything: an insert, or a field whose stored value moved.

    Only the columns present are assigned on conflict, so an absent one is
    untouched by construction, and only where one of them differs from what is
    stored. DO NOTHING when there are none, which is the bare re-add, and when
    `if_absent` asks it to leave a symbol already watched as it is, which is how a
    seed writes without blanking what the reader typed.
    """
    if "alert_above" in values or "alert_below" in values:
        problem = _inverted_alert(conn, watched, values)
        if problem:
            raise Refused("alert", problem)
    watching = conn.execute("SELECT 1 FROM watchlist WHERE symbol = ?", (watched,)).fetchone()
    assigned = () if if_absent else [c for c in FIELDS if c in values]
    stored = upsert(conn, "watchlist", {"symbol": watched, **{c: values.get(c) for c in FIELDS},
                                        "added_at": clock.stamp()},
                    key=("symbol",), update=assigned,
                    where=" OR ".join(f"{c} IS NOT excluded.{c}" for c in assigned))
    return watching is None, stored.rowcount > 0


def remove(conn: sqlite3.Connection, watched: str) -> int:
    """Stop watching `watched`, in the caller's unit. How many rows went, so a
    caller can say "was not on the list" rather than claim a removal."""
    return conn.execute("DELETE FROM watchlist WHERE symbol = ?", (watched,)).rowcount


def symbols(conn: sqlite3.Connection) -> list[str]:
    """Every watched symbol, in order, as `symbol` stored it, so a caller takes each
    as given."""
    return [str(row["symbol"]) for row in conn.execute(
        "SELECT symbol FROM watchlist ORDER BY symbol")]


#: How old a fetched earnings date may be before a refresh asks again. Under a
#: day: a company confirming its date is a once-a-quarter event, and one request
#: per symbol per day is what that is worth.
EARNINGS_MAX_AGE_S = 20 * 3600

#: How long a fetched IV rank is reused. tastytrade's figures move with the
#: session, and the watchlist refreshes far more often than they change.
IV_RANK_MAX_AGE_S = 15 * 60

#: Requests in flight at once on a quote refresh. Measured live on 2026-10-16,
#: eight answered eleven symbols in 1.9 s where one after another took 11.8 s.
QUOTE_WORKERS = 8


def refresh_earnings(db_path: Path, watched: list[str], feeds: Feeds) -> int:
    """Fetch the next earnings date for symbols whose stored one is stale.

    Returns how many it stored, so the page knows whether its payload is now
    stale. A symbol with no earnings (a fund) is an answer and is stored as
    none, and an answered symbol is stamped as checked. A failed fetch keeps the
    stored date and its stale stamp, so the next refresh asks again rather than
    a dead endpoint staying silent behind it for a day.

    NASDAQ FIRST, THEN TASTYTRADE FOR WHAT IS LEFT. Nasdaq says in words whether
    a date is announced or estimated, which tastytrade's reply does not (`tasty`),
    so it stays the first feed. The symbols it gave no date for, or could not be
    asked about, go to tastytrade in one request, where the reader has connected
    it. A date already past is no answer from either feed: tastytrade lists the
    next report or the most recent one, and Nasdaq can name the report just made.
    tastytrade's date counts as announced only when it carries a release time, the
    one thing that set the announced dates apart in the reply measured.
    `earnings_feed` keeps which answered.

    THEN AN ESTIMATE FROM HISTORY, for a symbol neither dated that Nasdaq did not
    call a fund and that holds no upcoming date of either feed's: for weeks after a
    report both feeds have none (`earnings`). The stored date of a feed is kept
    over the estimate when Nasdaq merely failed, as before.

    EVERY FETCH FIRST, THEN EVERY WRITE in one unit of work. A fetch can take up
    to `net.TIMEOUT_S`, and writing after each one would hold the journal's write
    lock across the next, so a watchlist save made meanwhile would wait out the
    busy timeout and get a 503.
    """
    now = clock.now()
    stamp = clock.stamp(now)
    today = clock.today(now).isoformat()
    due: list[str] = []
    #: Due symbols holding no upcoming date of a feed's: none, a past one, or our
    #: own estimate, which each refresh makes again.
    bare: set[str] = set()
    with open_journal(db_path) as conn:
        for name in watched:
            row = conn.execute(
                "SELECT earnings_checked_at, earnings_next, earnings_feed"
                " FROM watchlist WHERE symbol = ?", (name,)
            ).fetchone()
            if row is None:
                continue
            checked = row["earnings_checked_at"]
            if checked and (now - clock.read_stamp(checked)
                            ).total_seconds() < EARNINGS_MAX_AGE_S:
                continue
            due.append(name)
            if (not row["earnings_next"] or row["earnings_next"] < today
                    or row["earnings_feed"] == "history"):
                bare.add(name)
    if not due:
        return 0
    found: dict[str, Earnings | None] = {}
    funds: set[str] = set()
    # Side by side: Nasdaq takes seconds a symbol, and the quotes wait on these.
    with ThreadPoolExecutor(max_workers=QUOTE_WORKERS) as pool:
        asked = {name: pool.submit(feeds.earnings, name) for name in due}
    for name in due:
        try:
            answer = asked[name].result()
        except FetchError as exc:
            # Above debug: the reply counts only what was stored, so a dead endpoint
            # shows nowhere else.
            log.warning("earnings %s failed: %s", name, exc)
            continue
        if answer is None:
            funds.add(name)
        found[name] = answer if answer is None or answer.day >= today else None
    undated = [name for name in due if found.get(name) is None]
    try:
        listed = feeds.reports(undated) if undated else {}
    except _NEEDS_READER:
        # Not connected: Nasdaq's answers stand alone, as they always did.
        listed = {}
    except FetchError as exc:
        log.warning("tastytrade earnings for %s failed: %s", ", ".join(undated), exc)
        listed = {}
    theirs: set[str] = set()
    for name, report in listed.items():
        if report.day >= today:
            found[name] = Earnings(day=report.day, confirmed=report.timing is not None,
                                   timing=report.timing)
            theirs.add(name)
    guess = [name for name in due
             if found.get(name) is None and name in bare and name not in funds]
    guessed: set[str] = set()
    if guess:
        day = clock.today(now)
        with ThreadPoolExecutor(max_workers=QUOTE_WORKERS) as pool:
            estimates = {name: pool.submit(feeds.history, name, day) for name in guess}
        for name in guess:
            try:
                estimate = estimates[name].result()
            except FetchError as exc:
                log.warning("earnings history %s failed: %s", name, exc)
                continue
            if estimate is not None:
                found[name] = estimate
                guessed.add(name)
    with unit(db_path) as conn:
        for name, answer in found.items():
            feed: EarningsFeed | None = (
                None if answer is None else "tastytrade" if name in theirs
                else "history" if name in guessed else "nasdaq")
            conn.execute(
                "UPDATE watchlist SET earnings_next = ?, earnings_confirmed = ?,"
                " earnings_timing = ?, earnings_feed = ?, earnings_checked_at = ?"
                " WHERE symbol = ?",
                (answer.day if answer else None,
                 (1 if answer.confirmed else 0) if answer else None,
                 answer.timing if answer else None, feed,
                 stamp, name),
            )
    return len(found)


def ask_undated_again(db_path: Path) -> None:
    """Mark every symbol with no earnings date, typed or fetched, as not yet
    checked, so the next refresh asks for it: what a feed connected since may
    answer (`refresh_earnings`)."""
    with unit(db_path) as conn:
        conn.execute("UPDATE watchlist SET earnings_checked_at = NULL"
                     " WHERE earnings_on IS NULL AND earnings_next IS NULL")


class IvRankData(TypedDict):
    """tastytrade's IV rank for one symbol, with the level it places."""

    rank: float
    iv_index: float | None
    band: str | None
    as_of: int | None


class Ranked(TypedDict):
    """The IV ranks asked, and why one is absent (`_iv_ranks`)."""

    ranks: dict[str, IvRankData]
    unranked: list[str]
    ranks_failed: list[str]
    ranks_setup: str | None


class QuoteData(TypedDict):
    """One symbol's last trade, as the source stated it (`quotes`)."""

    price: float | None
    at: int | None
    previous_close: float | None
    name: str | None


class QuoteReply(Ranked):
    """`GET /api/quotes`: every watched symbol's last trade and IV rank (`quotes`)."""

    quotes: dict[str, QuoteData]
    failed: list[str]
    earnings_asked: int
    asked_at: int


def _iv_ranks(watched: list[str], feeds: Feeds) -> Ranked:
    """tastytrade's IV rank per symbol, and why one is absent.

    ONE request for every symbol whose answer is older than `IV_RANK_MAX_AGE_S`.
    An answer, a rank or tastytrade's none, is kept in `feeds.iv_ranks` with the
    time it was fetched (`clock.now`); a failure is not kept, so the next refresh
    asks again, and a symbol answered earlier keeps its rank through it.

    THREE ABSENCES. `unranked` is tastytrade's answer: it has no rank for the
    symbol. `ranks_failed` is a request that failed, kept apart so a server
    having a bad minute does not render as "this symbol has no options", which is
    a false statement about the reader's own watchlist. `ranks_setup` is a
    sentence, set when no rank can come back until the reader acts: saves
    tastytrade credentials where none are stored or tastytrade refused them, or
    lets the keyring holding them be read (`_NEEDS_READER`). It leaves
    `ranks_failed` empty, since asking again would change nothing.
    """
    held = feeds.iv_ranks
    # Read once: a save empties `held` while this refresh's request is out.
    known = dict(held)
    now = clock.now().timestamp()
    out: Ranked = {"ranks": {}, "unranked": [], "ranks_failed": [], "ranks_setup": None}
    due = [name for name in watched
           if name not in known or now - known[name][0] >= IV_RANK_MAX_AGE_S]
    unanswered: set[str] = set()
    if due:
        try:
            got = feeds.ranks(due)
        except _NEEDS_READER as exc:
            out["ranks_setup"] = str(exc)
            unanswered = set(due)
        except FetchError as exc:
            log.warning("tastytrade IV ranks failed: %s", exc)
            unanswered = set(due)
            out["ranks_failed"] = list(due)
        else:
            for name in due:
                known[name] = held[name] = (now, got.get(name))
    for name in watched:
        if name in unanswered:
            continue
        kept = known[name][1]
        if kept is None:
            out["unranked"].append(name)
            continue
        out["ranks"][name] = {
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


def quotes(db_path: Path, feeds: Feeds) -> QuoteReply:
    """Every watched symbol's last trade and IV rank, asked now through `feeds`,
    and its earnings date where the stored one is stale (`refresh_earnings`).

    Never written to `price_bars`. A live intraday price is not a settled
    close, and storing one would feed a half-formed session into
    `realised_vol` -- a measurement quietly corrupted by a display feature.
    The quote lives in the reply and nowhere else.

    A symbol that fails is named in `failed` rather than failing the whole
    refresh: one dead ticker should not blank the others.
    """
    with open_journal(db_path) as conn:
        watched = symbols(conn)
    earnings_asked = refresh_earnings(db_path, watched, feeds)
    with ThreadPoolExecutor(max_workers=QUOTE_WORKERS) as pool:
        asked = {name: pool.submit(feeds.quote, name) for name in watched}
        # On this thread while the pool fetches the quotes: one request.
        ranked = _iv_ranks(watched, feeds)
    quoted: dict[str, QuoteData] = {}
    failed: list[str] = []
    for name in watched:
        try:
            quote = asked[name].result()
        except FetchError as exc:
            log.debug("quote %s failed: %s", name, exc)
            failed.append(name)
            continue
        quoted[name] = {
            "price": quote.price,
            "at": quote.at,
            "previous_close": quote.previous_close,
            #: The company name rides HERE rather than in `/api/state`: it is
            #: already inside the quote this request pays for, while a name on
            #: the state payload would spend a request per symbol on every state
            #: read. A row shows its bare symbol until the quotes arrive.
            "name": quote.name,
        }
    return {
        "quotes": quoted,
        "failed": failed,
        #: How many earnings dates were re-asked and stored; nonzero means the
        #: state payload's dates may have moved, so the page reloads it.
        "earnings_asked": earnings_asked,
        #: IV ranks ride this reply: one request to tastytrade for the whole
        #: watchlist, with the reader's own credentials, at most once per
        #: `IV_RANK_MAX_AGE_S`. That is why nothing on the state payload
        #: triggers it.
        #:
        #: A SEPARATE KEY, not a field on each quote, and the reason is
        #: provenance rather than tidiness: a quote is Yahoo's and a rank is
        #: tastytrade's, and the page attributes each rank to them
        #: (`iv.IVR_SOURCE`).
        #: Merging them into one per-symbol dict would put two sources under
        #: one name and make the attribution a thing the renderer has to
        #: remember rather than a thing the shape carries.
        **ranked,
        #: The server's clock at the moment it answered, so the page renders
        #: an AGE rather than a timestamp it would have to trust its own clock
        #: to interpret. A quote is meaningless without one -- run on a
        #: Saturday every one of these is Friday's close, 22 hours old.
        "asked_at": int(clock.now().timestamp()),
    }


def _days_until(recorded: str | None, *, today: date) -> int | None:
    """Whole days from `today` to a YYYY-MM-DD day, typed or fetched. Signed, or None.

    Derived on every read rather than stored beside the date: a stored "14 days" is
    wrong tomorrow, silently, while the date it was counted from still reads
    correctly beside it.

    SIGNED, so a date that has passed reports a negative count rather than being
    clamped to zero or swallowed. A typed date stands until the reader records the
    next one, and a fetched one until a fetch replaces it. The surfaces print the
    past case as "past" (`_countdown`), where a bare "-14d" invites reading it as a
    countdown that ran backwards and a clamp to 0 would claim the company reports
    today.

    Zero means today. None means either no date or a stored value that is not a
    day at all; both writers store only real days, so the second only happens to a
    hand-edited journal, and reporting None there is what keeps one bad cell from
    taking the payload, and the page, down with it.
    """
    day = parse_day(recorded)
    return None if day is None else (day - today).days


def _countdown(days: int | None) -> str | None:
    """The countdown both surfaces print beside the date: "36d", "today", or "past"
    for a date gone by; None with no day to count to."""
    if days is None:
        return None
    return "past" if days < 0 else "today" if days == 0 else f"{days}d"


#: The daily arm's readings a row carries for its histogram, newest last (`bx_recent`).
BX_HISTORY = 5

#: How many sessions of closes a watchlist row reads back: two years of them, and
#: never fewer than its widest daily figure needs, the realised rank's year of
#: windows or the daily arm's gate and the sessions its histogram looks back.
WATCH_SESSIONS = max(520, vol.SERIES_WINDOWS + vol.WINDOW_SESSIONS - 1,
                     trend.MIN_SETTLED + BX_HISTORY - 1)

#: Calendar days of daily history `barplan` fetches for a watched symbol: three
#: years, asked wider than any figure needs and left to the source to truncate, and
#: never less than the weekly arm's gate in ISO weeks with the week in progress, or
#: the sessions a row reads. One daily request per symbol whatever the span, so the
#: width costs storage rather than requests.
WATCH_LOOKBACK_DAYS = max(1100, (trend.MIN_SETTLED + 1) * 7, WATCH_SESSIONS * 7 // 5)

#: The order `watchlist_data`'s rows come in, as the page names a sort: the table
#: opens on it, so the page and the terminal agree which row is first. The ORDER BY
#: is spelled from it, so it can only name a column `watchlist` stores.
SORT = "symbol:asc"

#: Why a row's daily B-Xtrender is absent, for each reason (`bx_daily_absent`), in
#: the words the tab and `optjournal watch` print.
_BX_DAILY_WHY = {
    "warming": "{closes} of {settled} sessions stored: inside that window the reading is"
               " a warm-up figure and its sign can be wrong",
    "waiting": "{closes} sessions stored and the reading settled: it is shown with the"
               " realised rank once that has its {windows} windows",
}
#: Why a row's histogram (`bx_recent`) draws no bar, for the same reasons.
_BX_RECENT_WHY = {
    "warming": "{closes} of {settled} sessions stored: no settled reading to draw yet",
    "waiting": _BX_DAILY_WHY["waiting"],
}
#: Why a row's weekly B-Xtrender is absent: trend's gate, in the arm's own unit.
_BX_WEEKLY_WHY = "{weeks} of {settled} ISO weeks stored"
#: Why a row's realised vol is absent: too few closes for a standard deviation.
_REALISED_VOL_WHY = ("{sessions} stored; {fewest} is the fewest a standard deviation is"
                     " worth reporting over")
#: Why a row's realised rank is absent, for each reason (`rv_rank_absent`).
_RV_RANK_WHY = {
    "warming": "{measured} of {windows} windows measured: a rank is a position between a"
               " low and a high, and each of those is a single reading",
    "flat": "{measured} windows measured and they do not differ, so there is no low and"
            " high to place today between",
    "waiting": "{measured} windows measured: it is shown with the daily B-Xtrender once"
               " that has its {settled} sessions",
}

_WORDS = ("no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")


def _said(count: int) -> str:
    return _WORDS[count] if count < len(_WORDS) else str(count)


class WatchRules(TypedDict):
    """What the Watchlist's figures are measured against (`rules_data`)."""

    sort: str
    symbol_length: int
    day_form: str
    bx_low: float
    bx_high: float
    bx_edges: str
    bx_bound: int
    bx_history_said: str
    ivr_high: float
    rank_midpoint: float
    params: str
    bands: str
    rank_bands: str
    ivr_bands: str
    ivr_source: str
    ivr_cost: str
    earnings_whose: str
    earnings_mark: str
    earnings_said: dict[EarningsSource, str]
    earnings_listed: dict[Literal["confirmed", "estimated"], str]
    earnings_guessed: str


class WatchOption(TypedDict):
    """An open option on a watched underlying."""

    symbol: str
    quantity: int | float
    put_call: str | None
    strike: float | None
    expiry: str | None


class WatchRow(TypedDict):
    """One watched symbol (`watchlist_data`)."""

    symbol: str
    note: str | None
    added_at: str
    last: float | None
    closes: int
    closes_through: str | None
    change_1d: float | None
    change_5d: float | None
    realised_vol: float | None
    realised_vol_why: str | None
    expected_move_5d: float | None
    bx_daily: float | None
    bx_daily_delta: float | None
    bx_bucket: str | None
    bx_daily_absent: Literal["waiting", "warming"] | None
    bx_daily_why: str | None
    bx_weekly: float | None
    bx_weekly_why: str | None
    bx_weekly_week: str | None
    bx_weekly_sessions: int | None
    rv_rank: float | None
    rv_rank_low: float | None
    rv_rank_high: float | None
    rv_rank_windows: int
    rv_rank_band: str | None
    rv_rank_absent: Literal["warming", "flat", "waiting"] | None
    rv_rank_why: str | None
    earnings_on: str | None
    earnings_date: str | None
    earnings_source: EarningsSource | None
    earnings_timing: str | None
    earnings_feed: EarningsFeed | None
    alert_above: float | None
    alert_below: float | None
    bx_recent: list[float | None]
    bx_recent_why: str | None
    earnings_in_days: int | None
    earnings_when: str | None
    options: list[WatchOption]
    held: bool


def rules_data() -> WatchRules:
    """What the Watchlist's figures are measured against and what it accepts, each
    from the module that owns it, so the tab and `optjournal watch` print one copy."""
    return {
        "sort": SORT,
        "symbol_length": SYMBOL_LENGTH,
        "day_form": DAY_FORM,
        "bx_low": trend.BX_OVERSOLD,
        "bx_high": trend.BX_OVERBOUGHT,
        "bx_edges": trend.band_edges(trend.BX_OVERSOLD, trend.BX_OVERBOUGHT),
        #: The arm is an RSI less `trend.CENTRE`, so it lives within this either side.
        "bx_bound": trend.CENTRE,
        #: How many readings a row's histogram draws, in words.
        "bx_history_said": _said(BX_HISTORY),
        "ivr_high": iv.IVR_HIGH,
        "rank_midpoint": vol.RANK_MIDPOINT,
        "params": trend.PARAMS_CAPTION,
        "bands": trend.BANDS_SOURCE,
        "rank_bands": vol.RANK_BANDS_SOURCE.format(ivr_high=iv.IVR_HIGH),
        "ivr_bands": iv.IVR_BANDS_SOURCE,
        "ivr_source": iv.IVR_SOURCE,
        "ivr_cost": iv.IVR_COST,
        "earnings_whose": EARNINGS_WHOSE,
        "earnings_mark": EARNINGS_MARK,
        "earnings_said": EARNINGS_SAID,
        "earnings_listed": EARNINGS_LISTED,
        "earnings_guessed": EARNINGS_GUESSED,
    }


def watchlist_data(conn: sqlite3.Connection, campaigns: Sequence[Campaign], *,
                   now: datetime | None = None) -> list[WatchRow]:
    """Watched symbols with price, realised vol, and this journal's own context.

    The context is the part a broker app cannot show: whether YOU hold it, and
    which option positions are open against it, read off `campaigns`, the home
    category's cards, as the header's carrying is (`campaigns.open_by_underlying`).
    That is the reason the watchlist lives here rather than being a second quote
    screen.

    `realised_vol` is named for what it is: measured from stored closes (`vol.py`),
    NOT implied. tastytrade's implied vol arrives with the quotes (`quotes`), never here.
    A column headed IV showing realised vol would be a well-formed number under a
    label that does not describe it.

    A symbol with too little history reports None rather than 0.0, so a row added
    yesterday reads as "not enough data" instead of "a stock that never moved".

    TWO WINDOWS, deliberately separate. `WATCH_SESSIONS` is how many SESSIONS are
    read back, wide because everything derived from these closes needs more of
    them than one column does; `vol.WINDOW_SESSIONS` is the realised vol window,
    so widening the read cannot silently move a figure the whole watchlist story
    is built on.

    Each derived figure travels with the count or the bounds that explain its
    absence. `bx_daily` and `bx_weekly` are `trend`'s two arms, `rv_rank` is
    `vol`'s position of today's realised vol inside its own year, and every one of
    them is None below its own gate, never 0.0, which on a signed oscillator would
    read as a neutral measurement and on a rank as the quiet end of the year. What
    makes a dash explainable rather than mute is the sentence every surface says it
    in, which states the count its gate reads (`bx_daily_why`, `bx_weekly_why`,
    `rv_rank_why`), and for the daily arm and the rank, which appear together, the
    reason beside each (`bx_daily_absent`, `rv_rank_absent`).

    The arithmetic is in two leaves (`vol`, `trend`) that import no journal shapes,
    and the two band labels, `bx_bucket` and `rv_rank_band`, come from those
    modules' own functions rather than from comparisons written here, so a cut point
    cannot drift from the constant a caption quotes.

    THE WEEKLY ARM IS READ IN FULL, not through `WATCH_SESSIONS`. Its gate in ISO
    weeks is more sessions than the daily read, and a cap counted in sessions cannot
    express a week count -- so `bars.weekly_closes` reads everything stored (what
    `WATCH_LOOKBACK_DAYS` fetched) and the session cap governs the daily figures
    only.

    The reader's own facts are TYPED, not measured: `note`, `earnings_on` and the
    two alert levels (`FIELDS`). The earnings date can also be FETCHED
    (`earnings_next`, Nasdaq's or tastytrade's as `earnings_feed` says, see
    `refresh_earnings`), and `earnings_date` is the one in force, the typed one
    winning. `earnings_source` says whose it is, so no surface prints an estimate
    as a date, and `earnings_in_days` beside it is derived here on every read
    rather than stored.

    `now` is the instant the rest of the caller's payload is stated at, and the
    clock's own when not given. "Today" is its market date (`clock.today`), the
    trading day the closes are bucketed by, so "today" on this tab means the
    trading day the rest of the tab is stated in.
    """
    rows = conn.execute(
        "SELECT symbol, note, earnings_on, alert_above, alert_below, added_at,"
        " earnings_next, earnings_confirmed, earnings_timing, earnings_feed"
        " FROM watchlist ORDER BY " + SORT.replace(":", " ")
    ).fetchall()
    # One ET day for the whole payload, so two rows of one response cannot land on
    # opposite sides of midnight and report countdowns a day apart.
    today = clock.today(now)
    conids = underlying_conids(conn)

    held: dict[str, list[WatchOption]] = {name: [{
        "symbol": episode.symbol,
        "quantity": int(episode.net_qty) if float(episode.net_qty).is_integer()
                    else episode.net_qty,
        "put_call": episode.put_call,
        "strike": episode.strike,
        "expiry": episode.expiry,
    } for episode in episodes] for name, episodes in open_by_underlying(campaigns).items()}

    out: list[WatchRow] = []
    for row in rows:
        symbol = str(row["symbol"])
        key = watch_key(symbol, conids)
        series = session_closes(conn, key, sessions=WATCH_SESSIONS)
        closes = [close for _, close in series]
        # The vol's own slice, taken here rather than by reading less: the whole
        # series is what says how much history exists, and `closes` reports that.
        window = closes[:WINDOW_SESSIONS]
        last = window[0] if window else None
        realised = realised_vol(window)
        # The last `BX_HISTORY` sessions of the daily arm, OLDEST FIRST, for the row's
        # histogram and its one-session delta. `bxtrender_short` returns the newest
        # value, so dropping the NEWEST closes (the series is newest first) reads the
        # arm as it stood at an earlier close. Each is gated, so a symbol holding
        # exactly `MIN_SETTLED` sessions gets a value and no delta rather than a
        # delta against nothing, and a session inside the warm-up window is None and
        # draws no bar.
        bx_recent = [bxtrender_short(closes[back:]) for back in range(BX_HISTORY - 1, -1, -1)]
        weekly = weekly_closes(conn, key)
        # Oldest first out of `bars`, newest first into `trend`. The reversal is
        # here, once, at the seam between the two conventions.
        bx_weekly = bxtrender_short([close for _, close, _ in reversed(weekly)])
        vol_series = realised_vol_series(closes)
        ranked = rank(vol_series)
        # The daily arm and the realised rank appear TOGETHER, once both their
        # gates are met, so a settled figure never sits beside one still warming
        # up on a symbol whose history is filling in. Each gate is its own leaf's.
        settled = bx_recent[-1] is not None
        together = settled and ranked is not None
        if not together:
            bx_recent = [None] * len(bx_recent)
        bx_daily = bx_recent[-1]
        bx_previous = bx_recent[-2]
        placed = ranked if together and ranked and ranked.value is not None else None
        bx_absent: Literal["waiting", "warming"] | None = (
            None if together else "waiting" if settled else "warming")
        rank_absent: Literal["warming", "flat", "waiting"] | None = (
            None if placed else "warming" if ranked is None
            else "flat" if ranked.value is None else "waiting")
        counts = {"closes": len(series), "measured": len(vol_series), "weeks": len(weekly),
                  "settled": trend.MIN_SETTLED, "windows": vol.RANK_MIN_WINDOWS}
        in_days = _days_until(row["earnings_on"] or row["earnings_next"], today=today)
        out.append({
            "symbol": symbol,
            "note": row["note"],
            "added_at": row["added_at"],
            "last": last,
            #: Settled SESSIONS held, the count `realised_vol_why`, `bx_daily_why`
            #: and `bx_recent_why` state, shipped beside them for `watch --json`. It
            #: counts the same thing the figures were computed over.
            "closes": len(series),
            #: The ET trading day of the newest close used, so the page's stale
            #: marker names the session a stored close came from.
            "closes_through": series[0][0] if series else None,
            "change_1d": change(closes, 1),
            "change_5d": change(closes, WEEK_SESSIONS),
            #: REALISED, not implied. See vol.py.
            "realised_vol": realised,
            #: One close more than `vol.MIN_RETURNS`, the fewest returns a vol is
            #: stated over, is the fewest closes it is stated from.
            "realised_vol_why": None if realised is not None else _REALISED_VOL_WHY.format(
                sessions=plural(len(series), "session"),
                fewest=f"{_said(vol.MIN_RETURNS + 1)} closes"),
            "expected_move_5d": session_move(last, realised, WEEK_SESSIONS),
            #: B-Xtrender's short arm over daily closes, and its one-session
            #: change. The delta carries the published indicator's SECOND state
            #: (rising or falling), which the surfaces render as a glyph rather
            #: than as a second shade of the sign's colour.
            "bx_daily": bx_daily,
            "bx_daily_delta": None if (bx_daily is None or bx_previous is None)
                              else bx_daily - bx_previous,
            "bx_bucket": bucket(bx_daily),
            #: Why `bx_daily` is None, as trend and the shared appearance judge it:
            #: "warming" below trend's own gate, "waiting" past it for the rank's.
            "bx_daily_absent": bx_absent,
            "bx_daily_why": None if bx_absent is None else _BX_DAILY_WHY[bx_absent].format(
                **counts),
            #: The same arm over ISO weeks, with the newest bucket named and
            #: counted. A weekly value over an incomplete week repaints every
            #: session (measured on TSLA: -19.02, -18.63, -19.71 across one week's
            #: three sessions), so it may never be shown as a bare figure.
            "bx_weekly": bx_weekly,
            "bx_weekly_why": None if bx_weekly is not None else _BX_WEEKLY_WHY.format(**counts),
            #: The ISO week of the newest close, and how many of its sessions are
            #: stored. Both are facts about the stored series rather than figures,
            #: like `closes_through`, so they answer even when `bx_weekly` does not.
            "bx_weekly_week": weekly[-1][0] if weekly else None,
            "bx_weekly_sessions": weekly[-1][2] if weekly else None,
            #: Today's realised vol as a MIN-MAX position inside its own trailing
            #: year, 0 to 100, with both bounds and the window count beside it. A
            #: rank, not a percentile, and not tastytrade's IV rank (`quotes`). See vol.py.
            "rv_rank": placed.value if placed else None,
            #: The bounds the rank was measured against, and they answer exactly
            #: when it does. A low and a high off a dozen windows would read as a
            #: year's extremes while being two adjacent readings from one fortnight
            #: -- the count is what says a range exists, and below the gate it says
            #: one does not.
            "rv_rank_low": placed.low if placed else None,
            "rv_rank_high": placed.high if placed else None,
            #: Windows actually measured. Reported below the gate too, because it
            #: is the number that turns the rank's dash into a sentence.
            "rv_rank_windows": len(vol_series),
            #: The midpoint (`vol.RANK_MIDPOINT`) is the middle of THIS symbol's own
            #: year, never IV rank's cut (`iv.IVR_HIGH`).
            "rv_rank_band": rank_band(placed.value if placed else None),
            #: Why `rv_rank` is None, as `vol.rank` judges it: "warming" below its
            #: window gate, "flat" for a year whose readings are one number, and
            #: "waiting" past its gate for the daily arm's.
            "rv_rank_absent": rank_absent,
            "rv_rank_why": None if rank_absent is None else _RV_RANK_WHY[rank_absent].format(
                **counts),
            #: The next earnings date, TYPED. Verbatim from the column, because the
            #: only claim being made about it is that this is what the reader
            #: recorded.
            "earnings_on": row["earnings_on"],
            #: The date in force: the typed one when there is one, else the one a
            #: feed listed (`earnings_feed`). `earnings_source` says which, and for
            #: a fetched one whether it is the company's announced date or an
            #: estimate, so the page never prints a guess as a date.
            #: `earnings_timing` is the feed's `earnings.BEFORE_OPEN`,
            #: `DURING_HOURS` or `AFTER_CLOSE`.
            "earnings_date": row["earnings_on"] or row["earnings_next"],
            "earnings_source": ("typed" if row["earnings_on"]
                                else None if not row["earnings_next"]
                                else "confirmed" if row["earnings_confirmed"]
                                else "estimated"),
            "earnings_timing": None if row["earnings_on"] else row["earnings_timing"],
            #: Which feed the date in force came from, so the tab names it. None
            #: for a typed date and for none. A date fetched before the column
            #: was Nasdaq's.
            "earnings_feed": (None if row["earnings_on"] or not row["earnings_next"]
                              else row["earnings_feed"] or "nasdaq"),
            #: The reader's price alerts, verbatim. Crossed or not is the page's
            #: to say, against the price it is showing (`watch.alertState`).
            "alert_above": row["alert_above"],
            "alert_below": row["alert_below"],
            "bx_recent": bx_recent,
            "bx_recent_why": None if bx_absent is None else _BX_RECENT_WHY[bx_absent].format(
                **counts),
            #: Days from the ET trading day to `earnings_date`, derived here and
            #: never stored. Negative for a date that has gone by, 0 for today, None
            #: with no date. See `_days_until` for why it is signed.
            "earnings_in_days": in_days,
            "earnings_when": _countdown(in_days),
            "options": held.get(symbol, []),
            "held": bool(held.get(symbol)),
        })
    return out
