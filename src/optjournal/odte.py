"""The 0DTE tab's market context: the two series it reads, what is fetched for
them, the calculator's opening reading, and the settled sessions its rails are
scored on.

The S&P 500 and the VIX (`marketdata.CONTEXT_SYMBOLS`), whose windows
(`marketdata.context_requests`) `barplan` plans and fetches with every other daily
series rather than by a job of their own, because "two more daily closes" is what
they are. The tab's opening reading is
`odte_context_data`, and the levels drawn from it are `static/zdte.js`'s.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, date, datetime, timedelta
from typing import Literal, TypedDict

from optjournal import clock
from optjournal.bars import close_series, last_fetched, session_closes
from optjournal.clock import MARKET_TZ, et_day, in_session, last_settle
from optjournal.events import ChipData, covered_weeks, is_listed_ahead, session_events, upcoming
from optjournal.history import HistoryReport
from optjournal.marketdata import CONTEXT_SYMBOLS, BarSize
from optjournal.scope import ODTE
from optjournal.stats import Cohort, ProvisionalSays, cohort_data, odte_cohorts, same_session


def _usable_close(close: float) -> bool:
    """Whether an S&P close can draw or score a band: a non-positive one is a bad
    row, and a band drawn around it would sit at a level nothing traded at."""
    return close > 0


def _usable_vix(level: float) -> bool:
    """Whether a VIX is a reading: a negative one is impossible, and zero is usable,
    a real if never-seen "no expected move"."""
    return level >= 0


class OdteSession(TypedDict):
    """A settled session a rail is scored against (`odte_scoring_data`)."""

    prev_close: float
    vix: float
    close: float


def odte_scoring_data(conn: sqlite3.Connection) -> list[OdteSession]:
    """Settled sessions the 0DTE rails can be scored against, oldest first.

    One row per session that has CLOSED: `{prev_close, vix, close}` -- the
    close a band would have been drawn from, the VIX it would have been drawn at,
    and what the index actually did that day. Empty when either series is missing,
    the same absence `odte_context_data` reports.

    NO LEVELS HERE EITHER, for the reason given there and one more. The rails are
    `static/zdte.railScores`' to draw, from the same `RAIL_PCTS` the ladder uses, so
    a rail cannot be scored against a definition of itself that the tab no longer
    holds. This function's whole job is to pair two stored series by trading day.

    WHY THERE IS NO SNAPSHOT TABLE BEHIND THIS. The reference implementation keeps
    `zdte_snapshots`, a row per session carrying all ten of its derived levels, and
    so begins counting the day its calculator was first opened. Everything a band
    needs is ALREADY stored here: `price_bars` holds the daily ^GSPC and ^VIX closes
    and is a cache that only ever grows (see `db.py`), so the entire bar history is
    scorable the first time this runs, and a level that is recomputed cannot drift
    from the one on screen. A new table would have bought nothing but the drift.

    THE VIX IS THE PRIOR SESSION'S CLOSE, WHICH THE LIVE TAB'S IS NOT. That tab
    reads the CURRENT level against the last completed close, and a daily series
    cannot reproduce an intraday reading: the newest settled VIX before a session
    opens is the one before it. So these are the rails as the last settled readings
    would have drawn them, which is close to what the tab showed that morning
    without being it. The difference is real -- the reference's own row for
    2026-09-24 carries VIX 16.33 against the 15.67 the tab was read at on the same
    close -- so `railScores` says so rather than implying the two are one thing.

    A SESSION IS SCORED ONCE ITS BAR WAS FETCHED AFTER ITS SETTLE, by the
    calculator's rule. Before that its close is still moving, and scoring a band
    against a price that has not settled would report a hit that the afternoon can
    take back. After it, the calculator plans off that close, and leaving it
    unscored all evening would put the two a session apart.

    SO IS A PAIR ACROSS A HOLE. The index series is fetched over
    `CONTEXT_LOOKBACK_DAYS`, so a journal left unopened for longer stores June and
    then August, and the first August session would be scored against a June
    close: weeks of movement against a one-session band. Two stored sessions pair
    only when at most ONE weekday lies between them, which is what an exchange
    holiday looks like (the real series runs 2026-09-04 to 2026-09-08 across Labor
    Day). No US holiday closes two weekdays in a row outside an emergency closure,
    so this needs no holiday calendar.
    """
    spx, vix = CONTEXT_SYMBOLS
    sessions = session_closes(conn, spx)[::-1]
    vix_by_day = dict(session_closes(conn, vix))
    if not sessions or not vix_by_day:
        return []

    rows: list[OdteSession] = []
    # Sliding pairs, so the shorter tail is the point rather than a mismatch: the
    # oldest stored session has no close before it to have drawn a band from.
    for (before, opened_from), (day, close) in zip(sessions, sessions[1:],
                                                  strict=False):
        level = vix_by_day.get(before)
        # A session missing a reading, or holding one its series' rule refuses, is
        # SKIPPED rather than scored, because counting an absence as a broken band
        # would make every rail read worse than it is.
        if (level is None or not _usable_vix(level)
                or not (_usable_close(opened_from) and _usable_close(close))):
            continue
        if clock.sessions_between(date.fromisoformat(before), date.fromisoformat(day)) > 1:
            continue
        rows.append({
            "prev_close": opened_from,
            "vix": level,
            "close": close,
        })
    return rows


#: How old a live VIX may be during the session (`clock.in_session`).
VIX_LIVE_MAX_S = 10 * 60


class OdteContext(TypedDict):
    """The 0DTE calculator's opening reading (`odte_context_data`)."""

    spx_prev_close: float
    spx_date: str
    vix: float
    vix_date: str
    date_gap: Literal["session", "lag"] | None
    vix_fetched_ts: int | None
    live: bool
    fresh: bool
    stale_reason: str | None
    events_today: list[ChipData]
    events_hidden: int
    events_ahead: bool
    events_stored: bool
    today: str


def odte_context_data(conn: sqlite3.Connection, *, now: datetime) -> OdteContext | None:
    """The 0DTE calculator's opening reading, or None when the feed has not landed.

    Two numbers and the day around them: the S&P 500's last completed session
    close, the current VIX, and today's events. None when either close is missing
    -- a fresh clone, or a `bars` fetch that has not run -- because a calculator
    drawn from no data is worse than one that says the readings are not
    available yet.

    NO LEVELS ARE DERIVED HERE, and that is a decision rather than a gap. The tab
    lets a reader type either reading over the feed's against a moving tape, so
    the ladder is recomputed on a keystroke and lives in `static/zdte.js`, where
    `node --test` runs it. A second, server-built copy of the same levels would
    disagree with the one on screen the moment a digit is typed.

    The S&P figure is the last COMPLETED session's close, which is not the newest
    row: on a trading day the newest daily bar is TODAY's, still moving, and
    printing it as "prior close" would label a live quote as a settled one and
    shift every rail under the reader mid-session.
    Measured against the reference implementation on 2026-08-31, which read
    7711.76 (Friday's close) while the newest row held 7686.14 (Monday, in
    progress).

    The VIX is deliberately NOT excluded the same way: the plan wants the CURRENT
    level of volatility against the prior close, which is the live reading, and a
    seller sizing a strangle at 09:40 wants today's VIX rather than Friday's. The
    two dates therefore differ by design until the VIX's session settles, and both
    are carried so the page can say so rather than printing one date over two
    figures; `date_gap` says whether a difference is that design or a lag.

    Today's events are the same rows the Market tab holds, narrowed to the ET
    session date -- an economic print at 08:30 is exactly the "big day" warning a
    same-day seller wants beside the ladder -- and to the US releases the strip
    shows, ranked and merged by `events.session_events`. Filtered here rather than
    in the page so the two surfaces cannot disagree about which day "today" is.
    """
    spx_key, vix_key = CONTEXT_SYMBOLS
    spx = session_closes(conn, spx_key, sessions=1)
    vix = close_series(conn, vix_key, bar_size=BarSize.DAILY, live=True)
    if not spx or not vix:
        return None

    settle = last_settle(now)
    spx_date, spx_close = spx[0]
    vix_ts, vix_close = vix[-1]
    # A reading its series' rule refuses is an absence the tab renders as "not
    # available yet". `static/zdte.js` holds the same bounds against a TYPED
    # reading, which this function never sees.
    if not (_usable_close(spx_close) and _usable_vix(vix_close)):
        return None

    # THE SESSION THE LADDER IS FOR: today until its settle, then the next
    # trading day. After Monday's close the reader is planning Tuesday, and
    # Monday's 08:15 release beside Tuesday's ladder would be a stale warning.
    session = clock.today(now)
    if settle.date() == session or not clock.is_trading_day(session):
        session = clock.next_session(session)
    rows = upcoming(conn, start=clock.midnight(session),
                    end=clock.midnight(session + timedelta(days=1)))
    shown, hidden = session_events(rows)
    # A session after the current week (a Friday evening or a weekend) holds
    # Nasdaq's listing ahead, whose `impact` is this journal's grade.
    events_ahead = is_listed_ahead(session, covered_weeks(conn))

    # FRESHNESS, judged against the clock rather than assumed from the rows. A
    # stored close is only the prior close if it was fetched after the last
    # settle; the VIX is only live if it was fetched in the last few minutes of an
    # open session. A reading that fails either is reported, and the page will not
    # pre-fill the calculator with it.
    spx_at = last_fetched(conn, spx_key, bar_size=BarSize.DAILY)
    vix_at = last_fetched(conn, vix_key, bar_size=BarSize.DAILY)
    live = in_session(now)
    problems = []
    if spx_at is None or spx_at < settle:
        problems.append(
            f"the S&P close was last fetched "
            f"{spx_at.astimezone(MARKET_TZ).strftime('%a %d %b %H:%M ET') if spx_at else 'never'},"
            f" before the {settle.strftime('%a %d %b')} settle")
    if vix_at is None or (live and (now - vix_at).total_seconds() > VIX_LIVE_MAX_S) \
            or (not live and vix_at < settle):
        problems.append(
            f"the VIX was last fetched "
            f"{vix_at.astimezone(MARKET_TZ).strftime('%a %d %b %H:%M ET') if vix_at else 'never'}")
    # A sentence of its own: the page prints it after "Not current, so not
    # shown.", where a lower-case "the S&P close" would read as a typo.
    reason = "; ".join(problems)
    vix_date = et_day(vix_ts)

    return {
        "spx_prev_close": spx_close,
        "spx_date": spx_date,
        "vix": vix_close,
        "vix_date": vix_date,
        #: Why the two dates differ, when they do: "session" while the VIX's own
        #: session has not settled, so no S&P close for it can exist yet, which is
        #: the design; "lag" once it has, when the next fetch aligns them.
        "date_gap": None if vix_date == spx_date
                    else "session" if clock.settle_of(datetime.fromtimestamp(vix_ts, UTC)) > now
                    else "lag",
        "vix_fetched_ts": int(vix_at.timestamp()) if vix_at else None,
        "live": live,
        "fresh": not problems,
        "stale_reason": reason[:1].upper() + reason[1:] + "." if reason else None,
        "events_today": [chip.payload() for chip in shown],
        "events_hidden": hidden,
        "events_ahead": events_ahead,
        #: Whether a calendar was stored for the session at all: a row on it, or
        #: ForexFactory's week, on which an empty day is a quiet one.
        "events_stored": bool(rows) or not events_ahead,
        "today": session.isoformat(),
    }


class OdteData(TypedDict):
    """The 0DTE tab's block (`odte_data`)."""

    cohort: Cohort
    rest: Cohort
    #: Over the fills of both cohorts, which are every fill of the history's category.
    same_session: ProvisionalSays | None
    context: OdteContext | None
    history: list[OdteSession]
    #: What makes a round trip 0DTE, as the 0DTE trade type says it.
    definition: str


def odte_data(conn: sqlite3.Connection, report: HistoryReport, *, now: datetime) -> OdteData:
    """The 0DTE tab's block: the cohorts over `report`, the option history, the
    calculator's opening reading at `now`, and the sessions its rails are scored on.
    """
    # Cohorts are the whole book by definition -- they exist to compare the
    # 0DTE subset against everything else, so scoping them to 0DTE would
    # leave nothing on the other side of the comparison.
    odte, rest = odte_cohorts(conn, report)
    return {
        "cohort": cohort_data(odte),
        "rest": cohort_data(rest),
        "same_session": same_session(conn, None, today=clock.today(now),
                                     asset_category=report.asset_category),
        # None until a `bars` fetch has landed the closes, and the page draws that
        # absence as a note rather than blanking the tab: it is context on top of
        # the cohort comparison.
        "context": odte_context_data(conn, now=now),
        "history": odte_scoring_data(conn),
        "definition": ODTE.definition,
    }
