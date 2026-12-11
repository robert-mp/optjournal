"""Block arithmetic that a hand-seeded journal can settle on its own.

Most blocks are exercised through `state.build_state` in `tests/test_web.py`,
against the demo statement, which is the right way round for a payload contract.
A rule that lives entirely inside one block's builder, over tables a test can
seed, belongs here, where each test states its own rows.
"""

from __future__ import annotations

import json
import math
import sqlite3
import subprocess
from datetime import UTC, date, datetime, timedelta

import pytest
from conftest import ROOT, add_statement, as_released, node

from optjournal.bars import upsert_bars
from optjournal.clock import MARKET_TZ
from optjournal.db import migrate
from optjournal.fills import JournalKey
from optjournal.marketdata import Bar
from optjournal.nav import allocation_data, portfolio_data
from optjournal.stored import orders, orders_data, positions_data
from optjournal.trend import MIN_SETTLED, bucket, bxtrender_short
from optjournal.vol import rank, rank_band, realised_vol, realised_vol_series
from optjournal.watchlist import BX_HISTORY, watchlist_data


def _sessions(count: int) -> list[str]:
    """`count` ET weekdays, oldest first, ending on 7 August 2026.

    Weekends are skipped so the series is a plausible run of sessions rather than
    a calendar. Nothing in `session_closes` knows about holidays; the sessions
    present in the data are the definition.
    """
    days: list[str] = []
    day = date(2026, 8, 7)
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day -= timedelta(days=1)
    return list(reversed(days))


def _bar(day: str, hour: int, close: float) -> Bar:
    stamp = int(
        datetime.strptime(day, "%Y-%m-%d").replace(hour=hour, tzinfo=MARKET_TZ)
        .timestamp()
    )
    return Bar(ts=stamp, open=close, close=close)


def _seed_watched_symbol(
    conn: sqlite3.Connection, symbol: str, days: list[str], prices: list[float],
) -> None:
    """One watched symbol never traded: its closes under `watch:SYMBOL`."""
    conn.execute(
        "INSERT INTO watchlist (symbol, note, added_at) VALUES (?, NULL, ?)",
        (symbol, days[0]),
    )
    conn.commit()
    upsert_bars(
        conn, conid=f"watch:{symbol}", symbol=symbol, bar_size="1d", source="yahoo",
        bars=[_bar(d, 0, p) for d, p in zip(days, prices, strict=True)],
    )


#: A path that alternates +2% / -2% every session. Annualises to about 31%, which
#: is the order of magnitude a real watched name reports.
def _zigzag(count: int) -> list[float]:
    return [100.0 * (1.02 if i % 2 else 1.0) for i in range(count)]


def _wobble(count: int) -> list[float]:
    """A path whose VOLATILITY itself varies, oldest first.

    `_zigzag`'s constant step is useless for the rank: every 21-session window of
    it has the same standard deviation, so the year's low and high would be one
    number and the rank would correctly refuse to answer. Here the step size
    cycles slowly, as real realised vol drifts in regimes, so the series of
    windows has a range for today's reading to sit inside.
    """
    prices: list[float] = []
    price = 100.0
    for index in range(count):
        prices.append(price)
        step = 0.004 + 0.016 * (1 + math.sin(index / 17.0)) / 2
        price *= math.exp(step if index % 2 == 0 else -step)
    return prices


def test_a_watched_symbol_once_traded_counts_each_session_once(conn):
    """End to end: the payload reads a watched symbol by the conid a trade gave it,
    and counts sessions, not rows.

    A journal a release wrote can hold a watched symbol's closes under
    `watch:SYMBOL` alone, from before it was traded, while the payload reads it
    by its conid once a security row names one. Opening such a journal folds the
    closes onto the conid, one row per session, so the row reads every session
    it had and none twice.
    """
    days = _sessions(30)
    prices = _zigzag(30)
    _seed_watched_symbol(conn, "NVDA", days, prices)
    conn.execute(
        "INSERT INTO securities (conid, symbol, underlying_conid, underlying_symbol,"
        " raw, updated_at) VALUES ('C1', 'NVDA  260918P00195000', '4815747', 'NVDA',"
        " '{}', 'now')")
    migrate(as_released(conn))

    row = watchlist_data(conn, [])[0]

    newest_first = list(reversed(prices))
    assert row["realised_vol"] == pytest.approx(realised_vol(newest_first[:21]))
    assert row["closes"] == 30, (
        "`closes` is what the page prints to explain a missing figure, so it has "
        "to count the same thing the figure was computed over: sessions"
    )
    assert row["closes_through"] == days[-1]
    assert row["change_1d"] == pytest.approx((prices[-1] - prices[-2]) / prices[-2] * 100)
    assert row["last"] == pytest.approx(prices[-1])


def test_widening_the_read_does_not_widen_the_vol_window(conn):
    """`WATCH_SESSIONS` is how much is READ; `vol.WINDOW_SESSIONS` is what the vol
    is computed over.

    As one number, fetching a year of closes for an indicator would silently move
    the realised vol, and nothing in the suite would report it as a change.

    Asserted against a 60-session series whose two halves have deliberately
    different volatility, so a 21-session vol and a 60-session vol cannot
    coincide.
    """
    days = _sessions(60)
    quiet = [100.0 * (1.002 if i % 2 else 1.0) for i in range(39)]
    lively = [100.0 * (1.03 if i % 2 else 1.0) for i in range(21)]
    _seed_watched_symbol(conn, "NVDA", days, quiet + lively)

    row = watchlist_data(conn, [])[0]
    newest_first = list(reversed(quiet + lively))

    assert row["closes"] == 60, "the read is wide; that is what `history` is for"
    assert row["realised_vol"] == pytest.approx(realised_vol(newest_first[:21]))
    assert row["realised_vol"] != pytest.approx(realised_vol(newest_first)), (
        "the vol widened with the read -- the two windows are one again"
    )


# --------------------------------------------------------- the derived figures
#
# Four figures with four gates, and the interesting assertion is the same one in
# both directions: a symbol past its gates carries numbers, and a symbol short of
# them carries None BESIDE THE COUNT that says why. A zero here would be a claim
# (a neutral oscillator reading, or a vol sitting at the quiet end of its year), so
# the two cases are what the panel's dash-with-a-reason rests on.


def test_a_settled_symbol_carries_every_derived_figure(conn):
    """200 sessions: past `trend.MIN_SETTLED` and past `vol.RANK_MIN_WINDOWS`.

    The figures are checked against the leaves' own functions over the same closes
    rather than against transcribed numbers, so this test says "the serializer
    composes these correctly" and leaves "is the arithmetic right" to
    `test_trend.py`'s hand-computed vector and `test_vol.py`'s hand-computed rank.
    That split matters: a transcribed figure here would have to be rewritten on any
    honest change to a leaf, and would be rewritten from the output.

    The seeded path alternates, so realised vol moves window to window and the rank
    has a range to sit inside. A straight line would be the degenerate year, which
    has its own test.
    """
    days = _sessions(200)
    prices = _wobble(200)
    _seed_watched_symbol(conn, "NVDA", days, prices)

    row = watchlist_data(conn, [])[0]
    newest_first = list(reversed(prices))

    assert row["closes"] == 200
    assert row["bx_daily"] == pytest.approx(bxtrender_short(newest_first))
    assert row["bx_daily_delta"] == pytest.approx(
        bxtrender_short(newest_first) - bxtrender_short(newest_first[1:])
    ), "the delta is the same arm one session back, not a change in the price"
    assert row["bx_bucket"] == bucket(row["bx_daily"])
    assert row["bx_bucket"] in ("low", "mid", "high")

    # The weekly arm over the same sessions: 200 sessions is ~40 ISO weeks, which is
    # well short of the gate, so the value is absent and the WEEK is still named.
    assert row["bx_weekly"] is None
    assert row["bx_weekly_why"] == f"40 of {MIN_SETTLED} ISO weeks stored"
    assert row["bx_weekly_week"] == "2026-W32"
    assert row["bx_weekly_sessions"] == 5

    series = realised_vol_series(newest_first)
    assert row["rv_rank_windows"] == len(series) == 180
    ranked = rank(series)
    assert ranked is not None
    assert row["rv_rank"] == pytest.approx(ranked.value)
    # The bounds are the ones the rank was placed between, which are the year's.
    assert (row["rv_rank_low"], row["rv_rank_high"]) == (ranked.low, ranked.high)
    assert (ranked.low, ranked.high) == (min(series), max(series))
    assert row["rv_rank_low"] < row["rv_rank_high"], (
        "a rank needs a range; identical bounds are the degenerate case"
    )
    assert row["rv_rank_band"] == rank_band(row["rv_rank"])
    assert 0.0 <= row["rv_rank"] <= 100.0


def test_a_thin_symbol_reports_none_with_the_count_that_says_why(conn):
    """45 sessions: past the realised vol's window and short of every other gate.

    Every derived figure is None and every count is a real number, which is the pair
    the surfaces need, because a dash alone cannot say whether a symbol is new, thin
    or quiet. The realised vol itself DOES answer at 45 sessions (its window is 21), and
    that asymmetry is the point of separate gates: the row is not uniformly empty,
    it is empty exactly where the window is not full.
    """
    days = _sessions(45)
    _seed_watched_symbol(conn, "GOOG", days, _wobble(45))

    row = watchlist_data(conn, [])[0]

    assert row["closes"] == 45
    assert row["realised_vol"] is not None, "21 sessions is enough for the vol"
    for key in (
        "bx_daily", "bx_daily_delta", "bx_bucket", "bx_weekly",
        "rv_rank", "rv_rank_low", "rv_rank_high", "rv_rank_band",
    ):
        assert row[key] is None, f"{key} answered from inside its own warm-up window"
    # The counts that turn each dash into a sentence, and the reasons beside them.
    assert row["rv_rank_windows"] == 25
    assert (row["bx_weekly_why"], row["realised_vol_why"]) == (
        f"9 of {MIN_SETTLED} ISO weeks stored", None)
    assert (row["bx_daily_absent"], row["rv_rank_absent"]) == ("warming", "warming")
    assert row["bx_weekly_week"] == "2026-W32", (
        "the newest week is a fact about the stored series, like closes_through, so "
        "it answers even where the weekly figure cannot"
    )


def test_the_daily_arm_waits_for_the_rank_so_the_two_appear_together(conn):
    """130 sessions: past trend's 120 and short of the rank's 120 windows, which
    need 140. Each gate is its own leaf's, and the arm a session holds settled is
    not shown beside a rank still filling in, so both wait, and say so; at 140
    both answer."""
    _seed_watched_symbol(conn, "GOOG", _sessions(130), _wobble(130))
    _seed_watched_symbol(conn, "META", _sessions(140), _wobble(140))

    waiting, settled = watchlist_data(conn, [])

    assert bxtrender_short(list(reversed(_wobble(130)))) is not None, (
        "the fixture is meant to hold the arm past its own gate")
    for key in ("bx_daily", "bx_daily_delta", "bx_bucket", "rv_rank", "rv_rank_low"):
        assert waiting[key] is None, f"{key} lit up before the figure it appears with"
    assert waiting["bx_recent"] == [None] * BX_HISTORY
    assert (waiting["bx_daily_absent"], waiting["rv_rank_absent"]) == ("waiting", "warming")
    assert settled["bx_daily"] is not None and settled["rv_rank"] is not None
    assert (settled["bx_daily_absent"], settled["rv_rank_absent"]) == (None, None)


def test_a_flat_year_is_its_own_reason_and_does_not_hold_back_the_arm(conn):
    """A year whose readings never move is past the rank's gate with no position
    in it: the rank says flat, and the arm, whose own gate is met, answers."""
    _seed_watched_symbol(conn, "BIL", _sessions(200), _zigzag(200))

    row = watchlist_data(conn, [])[0]

    assert row["rv_rank"] is None and row["rv_rank_windows"] == 180
    assert row["rv_rank_absent"] == "flat"
    assert row["bx_daily"] is not None and row["bx_daily_absent"] is None


# ------------------------------------------------------- the one typed figure
#
# `earnings_on` is the only cell on this tab whose input is the reader, and
# `earnings_in_days` is the only figure derived from something other than a close.
# It is derived rather than stored precisely so it cannot drift from the date beside
# it, which is what these assert: the same stored date reads differently on two
# different days, and nothing in the table changed.


def _at(day: str) -> datetime:
    """Midday ET on `day`, as an aware datetime.

    Midday rather than midnight because the ET day is what the countdown is stated
    against: a UTC midnight instant belongs to the PREVIOUS ET day, so a fixture
    stamped at 00:00 would be asserting the timezone conversion by accident.
    """
    return datetime.strptime(day, "%Y-%m-%d").replace(hour=12, tzinfo=MARKET_TZ)


def _watch_earnings(conn, symbol: str, **cols) -> None:
    conn.execute("INSERT INTO watchlist (symbol, added_at) VALUES (?, '2026-01-01')",
                 (symbol,))
    if cols:
        sets = ", ".join(f"{k} = ?" for k in cols)
        conn.execute(f"UPDATE watchlist SET {sets} WHERE symbol = ?",
                     (*cols.values(), symbol))
    conn.commit()


def test_the_countdown_is_derived_from_the_date_and_the_et_day(conn):
    """One stored date, four different ET days, four different countdowns.

    The date is never touched; only the day it is counted from moves. That is the
    whole argument for deriving it: a stored "14 days" is wrong tomorrow, silently,
    while the date it was computed from still reads correctly beside it.

    The PAST case is the one with a decision in it. It reports a NEGATIVE count
    rather than being clamped or dropped, because a recorded date stands until the
    reader records the next one. A clamp to 0 would claim the company reports
    today, and dropping the date would delete what the reader typed. The surfaces
    print the negative as "past" (`watchlist._countdown`); the payload carries the
    number.
    """
    _watch_earnings(conn, "DELL", earnings_on="2026-08-27")

    def days(on: str) -> int | None:
        return watchlist_data(conn, [], now=_at(on))[0]["earnings_in_days"]

    assert days("2026-08-13") == 14
    assert days("2026-08-26") == 1
    assert days("2026-08-27") == 0, "the day itself is zero, not one"
    assert days("2026-09-03") == -7, (
        "a date that has gone by must report a negative count: it is what the "
        "reader typed, and only they can replace it"
    )
    # The date itself is verbatim on every one of those days.
    assert watchlist_data(conn, [], now=_at("2026-09-03"))[0]["earnings_on"] == "2026-08-27"


def test_a_stored_value_that_is_not_a_day_reports_no_countdown(conn):
    """A hand-edited journal cannot take the payload down with it.

    Both writers validate through `clock.parse_day`, so this is reachable only by
    editing the SQLite file, which a single-user local journal invites.
    A raise here would blank every tab on the page rather than one cell, so the
    countdown withholds and the date is still carried verbatim for the one person who
    can correct it.
    """
    _watch_earnings(conn, "COHR", earnings_on="next thursday")
    row = watchlist_data(conn, [], now=_at("2026-08-13"))[0]
    assert row["earnings_on"] == "next thursday"
    assert row["earnings_in_days"] is None


def test_the_countdown_is_counted_from_the_et_day_not_the_utc_one(conn):
    """The tab is stated in one clock, and it is the market's.

    20:00 ET on the 13th is 00:00 UTC on the 14th, so a countdown taken off a UTC
    date is a day short for four or five hours every evening, the same class of
    defect `clock.et_day` exists for, because a bar's session is its ET day.
    """
    _watch_earnings(conn, "DELL", earnings_on="2026-08-27")
    evening = datetime.strptime("2026-08-13", "%Y-%m-%d").replace(
        hour=20, tzinfo=MARKET_TZ)
    assert evening.astimezone(UTC).date().isoformat() == "2026-08-14", (
        "the fixture is meant to sit on an instant where the two calendars disagree"
    )
    assert watchlist_data(conn, [], now=evening)[0]["earnings_in_days"] == 14


def _fetched_on(conn, symbol: str, day: str, at: datetime) -> None:
    start = int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=MARKET_TZ).timestamp())
    conn.execute(
        "UPDATE price_bars SET fetched_at = ? WHERE symbol = ? AND ts >= ? AND ts < ?",
        (at.astimezone(UTC).isoformat(timespec="seconds"), symbol, start, start + 86400))
    conn.commit()


@pytest.mark.parametrize("fetched, read, through, last", [
    ((11, 0), (11, 0), "2026-08-07", 101.0),    # mid-session: Friday is the newest
    ((11, 0), (17, 0), "2026-08-07", 101.0),    # an 11:00 price is not the close
    ((16, 20), (17, 0), "2026-08-10", 105.0),   # fetched after the settle, it is
])
def test_a_daily_bar_is_a_close_once_it_was_fetched_after_its_settle(
    conn, fetched, read, through, last,
):
    """Adding a symbol mid-session, or running `bars` by hand, stores today's daily
    bar while it still moves. Read at 17:00, that 11:00 price would be the stored
    close from today, with its change against Friday, until the next morning's
    job."""
    _seed_watched_symbol(conn, "NVDA", ["2026-08-06", "2026-08-07", "2026-08-10"],
                         [100.0, 101.0, 105.0])
    _fetched_on(conn, "NVDA", "2026-08-10", datetime(2026, 8, 10, *fetched,
                                                     tzinfo=MARKET_TZ))
    row = watchlist_data(conn, [], now=datetime(2026, 8, 10, *read, tzinfo=MARKET_TZ))[0]
    assert (row["closes_through"], row["last"]) == (through, last)


def test_the_countdown_is_worded_once_for_both_surfaces(conn):
    """Days to the date in force, in the words the tab and the terminal print: a
    count, "today", or "past" rather than a countdown that ran backwards."""
    for symbol, day in (("A", "2026-08-27"), ("B", "2026-08-13"), ("C", "2026-08-01"),
                        ("D", None)):
        _watch_earnings(conn, symbol, earnings_on=day)

    words = [r["earnings_when"] for r in watchlist_data(conn, [], now=_at("2026-08-13"))]

    assert words == ["14d", "today", "past", None]


def test_the_fetch_and_the_read_hold_the_history_every_gate_needs():
    """Every reading a row needs can fill in, rather than leaving a dash that never
    does: the fetch reaches back past the weekly arm's gate and covers the
    sessions a row reads, and those hold the rank's windows and the daily arm's
    gate with the sessions its histogram reads."""
    from optjournal import trend, vol, watchlist

    settled, history = trend.MIN_SETTLED, watchlist.BX_HISTORY
    days, sessions = watchlist.WATCH_LOOKBACK_DAYS, watchlist.WATCH_SESSIONS
    assert days >= (settled + 1) * 7, "the fetch no longer holds the weekly arm's gate"
    assert sessions >= vol.SERIES_WINDOWS + vol.WINDOW_SESSIONS - 1, (
        "the read no longer holds the rank's windows")
    assert sessions >= settled + history - 1, (
        "the read no longer holds the daily arm's gate and the sessions its histogram reads")
    assert days >= sessions * 7 // 5, "the fetch no longer holds what a row reads"


def _seed_index(conn, symbol: str, day: str, close: float) -> None:
    """One daily index close under the symbol's own conid, as the manifest stores it.

    `^GSPC` and `^VIX` are not contracts, so the symbol IS the conid (see
    `marketdata.CONTEXT_SYMBOLS`). Daily, because that is what the calculator reads and what
    the manifest fetches for them.
    """
    upsert_bars(conn, conid=symbol, symbol=symbol, bar_size="1d", source="yahoo",
                bars=[_bar(day, 16, close)])


def test_the_calculator_pairs_the_latest_index_closes_with_the_days_events(conn):
    """`odte_context_data` reads the newest S&P and VIX closes, and nothing else.

    The whole reading in one assertion: the two levels come back as stored and the
    dates ride along so a reader can see which session each figure is from. NO
    derived level is here to check. The strike ladder is built in `static/zdte.js`
    from a reading the tab lets you retype, and is checked against the reference
    implementation's own screen in tests/frontend/zdte.test.mjs.
    """
    from optjournal.odte import odte_context_data
    _seed_index(conn, "^GSPC", "2026-08-27", 6000.0)
    _seed_index(conn, "^GSPC", "2026-08-28", 6120.0)   # newer, so this one wins
    _seed_index(conn, "^VIX", "2026-08-28", 16.0)
    now = datetime(2026, 8, 31, 13, 0, tzinfo=UTC)

    ctx = odte_context_data(conn, now=now)
    assert ctx is not None
    assert ctx["spx_prev_close"] == 6120.0, "the newest close is the reading"
    assert ctx["vix"] == 16.0
    assert ctx["spx_date"] == "2026-08-28" and ctx["vix_date"] == "2026-08-28"
    assert set(ctx) == {
        "spx_prev_close", "spx_date", "vix", "vix_date", "events_today", "events_hidden",
        "today", "events_ahead", "events_stored", "vix_fetched_ts", "live",
        "fresh", "stale_reason", "date_gap",
    }, "a derived level in the payload is a second copy of the ladder"


def test_the_calculator_says_whether_its_sessions_calendar_was_stored(conn):
    """An empty strip is either a quiet session or one no calendar was stored for,
    and the context says which: none stored at all, then ForexFactory's week with
    nothing on Monday, which is a quiet Monday."""
    from optjournal.events import parse_events, store_events
    from optjournal.odte import odte_context_data
    _seed_index(conn, "^GSPC", "2026-08-28", 6120.0)
    _seed_index(conn, "^VIX", "2026-08-28", 16.0)
    monday = datetime(2026, 8, 31, 13, 0, tzinfo=UTC)

    assert odte_context_data(conn, now=monday)["events_stored"] is False

    store_events(conn, parse_events([
        {"title": "ISM Services PMI", "country": "USD", "date": "2026-09-02T10:00:00-04:00",
         "impact": "High", "forecast": "", "previous": ""}]))
    ctx = odte_context_data(conn, now=monday)
    assert (ctx["events_today"], ctx["events_stored"]) == ([], True)


@pytest.mark.parametrize("spx_close, vix_close", [
    (0.0, 16.0),      # a bad index row
    (-1.0, 16.0),     # a bad index row
    (6000.0, -1.0),   # an impossible VIX
])
def test_an_unusable_index_row_is_an_absence(conn, spx_close, vix_close):
    """A reading the calculator cannot draw from is None, not a ladder of zeros.

    The same bound `static/zdte.js` holds against a typed reading, kept here too
    because the two inputs arrive by different routes and only one of them passes
    through the page.
    """
    from optjournal.odte import odte_context_data
    _seed_index(conn, "^GSPC", "2026-08-28", spx_close)
    _seed_index(conn, "^VIX", "2026-08-28", vix_close)
    assert odte_context_data(conn, now=datetime(2026, 8, 31, 13, 0, tzinfo=UTC)) is None


def test_a_zero_vix_is_a_reading_not_an_absence(conn):
    """Zero means "no expected move", which is a figure; the feed missing is not.

    `>= 0` for the VIX and `> 0` for the close, and the asymmetry is the point.
    """
    from optjournal.odte import odte_context_data
    _seed_index(conn, "^GSPC", "2026-08-28", 6120.0)
    _seed_index(conn, "^VIX", "2026-08-28", 0.0)
    ctx = odte_context_data(conn, now=datetime(2026, 8, 31, 13, 0, tzinfo=UTC))
    assert ctx is not None and ctx["vix"] == 0.0


def test_the_calculator_is_absent_until_both_feeds_have_landed(conn):
    """One index without the other is not half a reading, it is none.

    A ladder needs the S&P close and the VIX together, so a fetch that got one and
    not the other is an absence the tab renders as "run bars", not a partial
    reading that implies a range it cannot compute.
    """
    from optjournal.odte import odte_context_data
    now = datetime(2026, 8, 31, 13, 0, tzinfo=UTC)
    assert odte_context_data(conn, now=now) is None, "nothing fetched yet"

    _seed_index(conn, "^GSPC", "2026-08-28", 6120.0)
    assert odte_context_data(conn, now=now) is None, "S&P alone is not enough"

    _seed_index(conn, "^VIX", "2026-08-28", 16.0)
    assert odte_context_data(conn, now=now) is not None, "both present now"


def test_the_prior_close_is_the_last_settled_session_not_todays_moving_bar(conn):
    """"Prior close" must exclude today, whose bar is still moving on a trading day.

    The newest daily bar during a session is TODAY's, still moving. Printing it
    as the prior close labels a live quote as a settled one AND shifts every rail
    under the reader mid-session, which is the opposite of what a pre-open
    calculator is for. The reference implementation reads Friday's 7711.76 here,
    while the newest row holds Monday's 7686.14.

    The VIX is deliberately the newest row: the plan wants CURRENT volatility
    against the prior close, so the two dates differ during a session by design.
    """
    from optjournal.odte import odte_context_data
    _seed_index(conn, "^GSPC", "2026-08-28", 7711.76)   # Friday, settled
    _seed_index(conn, "^GSPC", "2026-08-31", 7686.14)   # Monday, in progress
    _seed_index(conn, "^VIX", "2026-08-28", 14.43)
    _seed_index(conn, "^VIX", "2026-08-31", 15.25)
    now = datetime(2026, 8, 31, 17, 0, tzinfo=UTC)      # Monday, mid-session ET
    _fetched_on(conn, "^GSPC", "2026-08-31", now)
    _fetched_on(conn, "^VIX", "2026-08-31", now)

    ctx = odte_context_data(conn, now=now)
    assert ctx["spx_prev_close"] == 7711.76, "Monday's moving bar is not a close"
    assert ctx["spx_date"] == "2026-08-28"
    assert ctx["vix"] == 15.25, "the VIX is the live level, so today's row stands"
    assert ctx["vix_date"] == "2026-08-31"
    # That the rails then follow the settled close is checked where they are built,
    # in tests/frontend/zdte.test.mjs: this session's close and VIX (7711.76, 15.25)
    # give the reference's 73.50-point move, its rails at 7638.26 and 7785.26.


def test_the_reading_says_whether_its_two_dates_differ_by_design_or_by_a_lag(conn):
    """Mid-session the VIX is today's live level and the S&P close the last settled
    one, so their dates differ all session and no fetch can align them: that is the
    design. Once the VIX's session has settled, the S&P bar a fetch brings settles
    too, so a gap left then is a lag the next fetch closes."""
    from optjournal.odte import odte_context_data
    _seed_index(conn, "^GSPC", "2026-08-28", 7711.76)
    _seed_index(conn, "^GSPC", "2026-08-31", 7686.14)   # fetched mid-session below
    _seed_index(conn, "^VIX", "2026-08-28", 14.43)
    _seed_index(conn, "^VIX", "2026-08-31", 15.25)
    midday = datetime(2026, 8, 31, 17, 0, tzinfo=UTC)
    _fetched_on(conn, "^GSPC", "2026-08-31", midday)
    _fetched_on(conn, "^VIX", "2026-08-31", midday)

    assert odte_context_data(conn, now=midday)["date_gap"] == "session"
    assert "differ until this session settles" in _expected_move_tip(conn, midday)
    evening = datetime(2026, 8, 31, 22, 0, tzinfo=UTC)  # after the 16:15 ET settle
    assert odte_context_data(conn, now=evening)["date_gap"] == "lag"
    assert "the next fetch aligns them" in _expected_move_tip(conn, evening)
    _fetched_on(conn, "^GSPC", "2026-08-31", evening)
    assert odte_context_data(conn, now=evening)["date_gap"] is None
    aligned = _expected_move_tip(conn, evening)
    assert "the next fetch aligns them" not in aligned and "differ until" not in aligned


def _expected_move_tip(conn, now: datetime) -> str:
    """The 0DTE tab, drawn by the page over the context the builder makes at `now`
    with both readings typed, so the expected move and its tip are on screen."""
    from optjournal.clock import facts
    from optjournal.odte import odte_context_data
    static = (ROOT / "src" / "optjournal" / "static").as_uri()
    script = "\n".join([
        f"import {{setClock}} from '{static}/format.js';",
        f"import {{S}} from '{static}/state.js';",
        f"import {{Z, odte}} from '{static}/zdte-view.js';",
        "const cohort={closes:0,total_trades:0,wins:0,losses:0,win_rate:null,",
        "  net_pnl:{base:0,native:null,ccy:null},avg_pnl:null};",
        f"const context={json.dumps(odte_context_data(conn, now=now))};",
        "Object.assign(S,{tab:'odte',theme:null,state:{odte:{context,history:[],cohort,",
        "  rest:cohort,definition:'x'},fx:{base:'EUR',quotes:[]},",
        "  scheduler:{jobs:[{job:'bars_daily',role:'prices',label:'daily prices',",
        "  schedule:'s'},{job:'market',role:'calendar',label:'economic calendar',",
        "  schedule:'s'}]}}});",
        f"setClock({json.dumps(facts(now))});",
        "Object.assign(Z,{zat:Date.now(),zspx:'7700',zvix:'15'});",
        "console.log(odte());",
    ])
    run = subprocess.run([node(), "--input-type=module"], input=script, capture_output=True,
                         text=True, encoding="utf-8", timeout=60, check=False)
    assert run.returncode == 0, run.stderr[-3000:]
    return " ".join(run.stdout.split())


def test_scoring_pairs_each_settled_session_with_the_close_before_it(conn):
    """`odte_scoring_data` walks the stored series into band-and-outcome pairs.

    The whole point of the function in one assertion: a session's row carries the
    close a band would have been drawn FROM, the VIX it would have been drawn AT
    (the prior session's, the newest settled reading before the open), and the close
    the index actually printed. NO level is here, for the same reason
    `odte_context_data` carries none. The rails are `railScores`' to draw from the
    ladder's own `RAIL_PCTS`, and a stored rail is one that can disagree with the
    drawn one.

    This is the half the reference implementation keeps a whole table for
    (`zdte_snapshots`, ten derived columns a session) and can only fill going
    forward. Here it falls out of `price_bars`, which already holds both series.
    """
    from optjournal.odte import odte_scoring_data
    for day, spx, vix in [
        ("2026-08-26", 7600.0, 15.0),
        ("2026-08-27", 7650.0, 16.0),
        ("2026-08-28", 7711.76, 14.43),
    ]:
        _seed_index(conn, "^GSPC", day, spx)
        _seed_index(conn, "^VIX", day, vix)

    rows = odte_scoring_data(conn)
    assert rows == [
        {"prev_close": 7600.0, "vix": 15.0, "close": 7650.0},
        {"prev_close": 7650.0, "vix": 16.0, "close": 7711.76},
    ], "each row is the band's inputs and the outcome, oldest first"
    # The first stored session is not scorable and must not appear: there is no
    # close before it to have drawn a band from.


def test_scoring_counts_today_once_it_has_settled_as_the_calculator_does(conn):
    """At 17:00 ET, once a session has settled, the calculator plans off its close,
    so scoring's newest session is that one too. One rule for both."""
    from optjournal.odte import odte_context_data, odte_scoring_data
    for day, spx, vix in (("2026-10-13", 6600.0, 18.0), ("2026-10-14", 6650.0, 17.0)):
        _seed_index(conn, "^GSPC", day, spx)
        _seed_index(conn, "^VIX", day, vix)
    now = datetime(2026, 10, 14, 17, 0, tzinfo=MARKET_TZ)
    scored = odte_scoring_data(conn)
    context = odte_context_data(conn, now=now)
    assert len(scored) == 1, scored
    assert scored[-1]["close"] == context["spx_prev_close"], (
        "the scored session is not the one the calculator plans from")


def test_an_index_bar_fetched_mid_session_is_not_that_sessions_close(conn):
    """At 17:00 ET a 15:00 fetch of today's bar holds a 15:00 price. Taken as the
    close, the calculator would plan tomorrow off it and today's rails would be
    scored against it."""
    from optjournal.odte import odte_context_data, odte_scoring_data
    for day, spx, vix in (("2026-10-13", 6600.0, 18.0), ("2026-10-14", 6650.0, 17.0)):
        _seed_index(conn, "^GSPC", day, spx)
        _seed_index(conn, "^VIX", day, vix)
        _fetched_on(conn, "^GSPC", day, datetime(2026, 10, 14, 15, 0, tzinfo=MARKET_TZ))
    now = datetime(2026, 10, 14, 17, 0, tzinfo=MARKET_TZ)
    assert odte_scoring_data(conn) == [], "a 15:00 price was scored"
    assert odte_context_data(conn, now=now)["spx_date"] == "2026-10-13", (
        "the calculator planned off a 15:00 price")


@pytest.mark.parametrize("before, after, vix", [
    (0.0, 6050.0, 16.0),     # a bad close to draw the band from
    (6000.0, -1.0, 16.0),    # a bad close to score it against
    (6000.0, 6050.0, -1.0),  # an impossible VIX
])
def test_scoring_skips_a_session_its_series_rules_refuse(conn, before, after, vix):
    """The rule each series has for a usable reading is the one the context reads
    by, applied where the scoring reads the series too, so the page's rails need
    no second check: a refused reading is skipped, never counted as a miss."""
    from optjournal.odte import odte_scoring_data
    _seed_index(conn, "^GSPC", "2026-08-27", before)
    _seed_index(conn, "^GSPC", "2026-08-28", after)
    _seed_index(conn, "^VIX", "2026-08-27", vix)
    assert odte_scoring_data(conn) == []


def test_scoring_skips_a_session_whose_vix_never_landed(conn):
    """A missing reading is an absence, not a band that broke.

    Counting it would make every rail's hit rate read worse than the history it is
    supposed to be measuring, which is the one failure a score must not have.
    """
    from optjournal.odte import odte_scoring_data
    for day, spx in [("2026-08-26", 7600.0), ("2026-08-27", 7650.0),
                     ("2026-08-28", 7711.76)]:
        _seed_index(conn, "^GSPC", day, spx)
    _seed_index(conn, "^VIX", "2026-08-26", 15.0)
    # Nothing for the 27th, so the session it would have drawn the 28th's band from
    # is unusable.
    rows = odte_scoring_data(conn)
    assert [row["vix"] for row in rows] == [15.0], "the 28th was scored on no VIX"


def test_scoring_skips_a_pair_the_stored_series_has_a_hole_between(conn):
    """Two stored sessions are only a band and its outcome if they are ADJACENT.

    `price_bars` keeps the index series from a 60-day window, so a journal left
    unopened for longer than that stores June and then August. Pairing across the
    hole would score an eight-week move against a one-session band and book it as
    a broken rail. A single weekday between two sessions is still adjacent, because
    that is what an exchange holiday looks like: the real series runs 2026-09-04
    to 2026-09-08 across Labor Day.
    """
    from optjournal.odte import odte_scoring_data
    for day, spx in [("2026-06-01", 7000.0), ("2026-06-02", 7010.0),
                     ("2026-08-03", 7600.0), ("2026-08-04", 7605.0),
                     ("2026-09-04", 7700.0), ("2026-09-08", 7710.0)]:
        _seed_index(conn, "^GSPC", day, spx)
        _seed_index(conn, "^VIX", day, 16.0)
    rows = odte_scoring_data(conn)
    assert [row["close"] for row in rows] == [7010.0, 7605.0, 7710.0], (
        "the session after the hole was scored against a close from before it, or "
        "the holiday weekend was mistaken for a hole"
    )


# ------------------------------------------------------------------ allocation


def _alloc_fixture(conn):
    add_statement(conn, from_date="2026-09-01", to_date="2026-09-24")

    def snap(day, conid, symbol, under, cat, value, rate):
        # The base as ingest stores it: the value at the row's rate.
        conn.execute(
            "INSERT INTO position_snapshots (report_date, conid, account_id, symbol,"
            " underlying_symbol, asset_category, position, position_value,"
            " position_value_base, currency, fx_rate_to_base, raw, source_file,"
            " ingested_at) VALUES (?,?,'U1',?,?,?,1,?,?,'USD',?,'{}','t.xml','now')",
            (day, conid, symbol, under, cat, value, value * rate, rate))

    snap("2026-09-24", "1", "TSLA", None, "STK", 1000.0, 0.5)
    snap("2026-09-24", "2", "TSLA  260918P00300000", "TSLA", "OPT", -100.0, 0.5)
    snap("2026-09-24", "3", "MRVL  260918P00070000", "MRVL", "OPT", -40.0, 0.5)
    # An older option snapshot that must not be read: only the book's newest
    # date counts.
    snap("2026-09-01", "4", "OLD", "OLD", "OPT", -999.0, 0.5)
    conn.execute(
        "INSERT INTO equity_summaries (report_date, account_id, currency,"
        " cash_base, stock_base, options_base, total_base, raw, source_file,"
        " ingested_at) VALUES ('2026-09-24','U1','EUR',80,500,-70,510,'{}','t.xml','now')")
    conn.commit()
    return snap


def test_allocation_folds_a_stock_and_its_options_into_one_holding(conn):
    """TSLA shares and a TSLA put are one line, read from the newest snapshot,
    and rows plus cash sum to the broker's net liquidation."""
    _alloc_fixture(conn)
    al = allocation_data(conn)
    by = {r["holding"]: r for r in al["rows"]}
    assert set(by) == {"TSLA", "MRVL"}, "a stale snapshot date was read"
    assert (by["TSLA"]["stock"], by["TSLA"]["options"], by["TSLA"]["net"]) == (
        500.0, -50.0, 450.0)
    assert by["MRVL"]["share"] == pytest.approx(-20 / 510)
    assert sum(r["net"] for r in al["rows"]) + al["cash"] == pytest.approx(al["nav"])
    assert (al["other"], al["other_share"]) == (None, None), "nothing beyond them"


def test_allocation_ranks_a_holding_by_its_size_whatever_its_sign(conn):
    """A large short option is the account's biggest exposure, so it leads the
    Portfolio tab's list above a smaller long rather than sinking below it."""
    snap = _alloc_fixture(conn)
    snap("2026-09-24", "5", "NVDA  260918C00200000", "NVDA", "OPT", -2000.0, 0.5)
    conn.commit()
    assert [r["holding"] for r in allocation_data(conn)["rows"]] == ["NVDA", "TSLA", "MRVL"]


def test_allocation_names_what_the_nav_counts_beyond_the_book_and_cash(conn):
    """IBKR's net liquidation can hold more than the book's positions and cash, an
    accrual for one, as `portfolio_data`'s other does. It is a line of its own, so
    the lines and their shares add up to the whole."""
    _alloc_fixture(conn)
    conn.execute("UPDATE equity_summaries SET total_base = 522.34")
    al = allocation_data(conn)
    assert al["other"] == pytest.approx(12.34)
    assert sum(r["share"] for r in al["rows"]) + al["cash_share"] + al["other_share"] == (
        pytest.approx(1.0))


def test_an_option_book_gone_flat_leaves_no_options_in_the_allocation(conn):
    """Every row of one statement carries the same reportDate, so options absent
    from the newest date were sold, not reported late. Reading each category from
    its own latest snapshot would keep a sold put in the allocation."""
    snap = _alloc_fixture(conn)
    snap("2026-09-25", "1", "TSLA", None, "STK", 1000.0, 0.5)
    conn.commit()
    al = allocation_data(conn)
    assert al["as_of"] == "2026-09-25"
    assert [(r["holding"], r["stock"], r["options"]) for r in al["rows"]] == [
        ("TSLA", 500.0, 0.0)]


def test_allocation_drops_an_option_book_the_nav_prices_at_zero(conn):
    """A journal ingested with `--assets OPT` holds no stock position row, so the
    day its options go flat has no position row at all and only the NAV says the
    book is empty. Requiring the stock figure to be zero too would keep every sold
    option in the allocation, because this account does hold stock and its NAV
    prices it."""
    _alloc_fixture(conn)
    conn.execute("DELETE FROM position_snapshots WHERE asset_category = 'STK'")
    conn.execute(
        "INSERT INTO equity_summaries (report_date, account_id, currency,"
        " cash_base, stock_base, options_base, total_base, raw, source_file,"
        " ingested_at) VALUES ('2026-09-25','U1','EUR',80,500,0,580,'{}','t.xml','now')")
    conn.commit()
    al = allocation_data(conn)
    assert al["as_of"] == "2026-09-25"
    assert al["rows"] == []


def test_allocation_sums_every_accounts_net_liquidation(conn):
    """Two accounts, each with its own NAV. Reading one row would make the other
    account's holdings a share of a total that excluded them. Each account's
    newest summary counts, so an account whose statements lag still does."""
    _alloc_fixture(conn)
    conn.execute(
        "INSERT INTO position_snapshots (report_date, conid, account_id, symbol,"
        " underlying_symbol, asset_category, position, position_value,"
        " position_value_base, currency, fx_rate_to_base, raw, source_file, ingested_at)"
        " VALUES ('2026-09-23','9','U2','MRVL','MRVL','STK',1,400.0,200.0,'USD',0.5,'{}',"
        " 't.xml','now')")
    conn.execute(
        "INSERT INTO equity_summaries (report_date, account_id, currency,"
        " cash_base, stock_base, options_base, total_base, raw, source_file,"
        " ingested_at) VALUES ('2026-09-23','U2','EUR',20,200,0,220,'{}','t.xml','now')")
    conn.commit()
    al = allocation_data(conn)
    assert (al["nav"], al["cash"]) == (730, 100)
    by = {r["holding"]: r for r in al["rows"]}
    assert (by["MRVL"]["stock"], by["MRVL"]["options"]) == (200.0, -20.0)
    assert sum(r["net"] for r in al["rows"]) + al["cash"] == pytest.approx(al["nav"])


def test_the_option_book_is_dated_as_the_allocation_is_not_by_its_first_row(conn):
    """Two accounts whose statements lag each other: the book carries the newest
    account's book date, the one the allocation names, and `optjournal positions`
    prints it, though the lagging account's row sorts first."""
    from optjournal.render import render_positions
    from optjournal.stored import book_data

    add_statement(conn)
    for day, account, conid, expiry in (("2026-09-20", "U1", "1", "2026-10-16"),
                                        ("2026-09-24", "U2", "2", "2026-12-18")):
        conn.execute(
            "INSERT INTO position_snapshots (report_date, conid, account_id, symbol,"
            " underlying_symbol, asset_category, put_call, strike, expiry, position,"
            " position_value, position_value_base, currency, fx_rate_to_base, raw,"
            " source_file, ingested_at) VALUES (?,?,?,'SPY P','SPY','OPT','P',500,?,-1,"
            " -100.0,-50.0,'USD',0.5,'{}','t.xml','now')",
            (day, conid, account, expiry))
    data, book = positions_data(conn), book_data(conn)
    assert data[0]["report_date"] == "2026-09-20", "precondition: the lagging row leads"
    assert book["as_of"] == allocation_data(conn)["as_of"] == "2026-09-24"
    said = render_positions(data, book, remedy=None)
    assert said.splitlines()[0] == "Option book as of 2026-09-24"


def test_holdings_the_allocation_and_the_positions_report_total_one_base_value(conn):
    """A position's base value is the one ingest stored. Holdings totals each
    row's `value`, the allocation each holding's and `optjournal positions` the
    stored figure, so a snapshot whose stored base is not its value at the rate the
    row carries, as a statement restated by an older release can leave, must read
    one figure in all three."""
    _alloc_fixture(conn)
    conn.execute("UPDATE position_snapshots SET position_value_base = -45.0"
                 " WHERE conid = '2'")
    (put,) = [p for p in positions_data(conn) if p["conid"] == "2"]
    tsla = {r["holding"]: r for r in allocation_data(conn)["rows"]}["TSLA"]
    assert (put["value"]["base"], put["position_value_base"], tsla["options"]) == (
        -45.0, -45.0, -45.0)


def test_allocation_without_a_net_liquidation_figure_has_no_shares(conn):
    """A share of some other total would be a different number wearing the same
    label, so without an equity summary there are none."""
    _alloc_fixture(conn)
    conn.execute("DELETE FROM equity_summaries")
    al = allocation_data(conn)
    assert al["nav"] is None and al["cash"] is None
    assert all(r["share"] is None for r in al["rows"])


# ------------------------------------------------------------------ portfolio


def _portfolio_fixture(conn, *, navs, deposits=(), account="U1"):
    """Reported values per session and cash moved in, as the ingest stores them.

    `navs` is (YYYY-MM-DD, cash, stock, options, total); `deposits` is
    (YYYY-MM-DD, amount_base). A deposit's `date_time` carries a clock, as the
    ingest stores it, so the reader's cut to a day is exercised rather than
    assumed.
    """
    add_statement(conn, from_date="2025-08-01", to_date="2026-09-30")
    for day, cash, stock, options, total in navs:
        conn.execute(
            "INSERT INTO equity_summaries (report_date, account_id, currency,"
            " cash_base, stock_base, options_base, total_base, raw, source_file,"
            " ingested_at) VALUES (?,?,'EUR',?,?,?,?,'{}','t.xml','now')",
            (day, account, cash, stock, options, total))
    for i, (day, amount) in enumerate(deposits):
        conn.execute(
            "INSERT INTO cash_transactions (transaction_id, account_id,"
            " date_time, type, amount, currency, fx_rate_to_base, amount_base, raw,"
            " source_file, first_seen_at) VALUES"
            " (?,?,?,'Deposits & Withdrawals',?,'EUR',1,?,'{}','t.xml','now')",
            (f"{account}-d{i}", account, f"{day} 00:00:00", amount, amount))
    conn.commit()


def test_portfolio_separates_what_was_earned_from_what_was_deposited(conn):
    """A deposit raises net liquidation and the result by nothing.

    The whole reason the tab draws two lines: 1,000 grows to 1,600, and 500 of
    that was sent in, so the account earned 100, not 600.
    """
    _portfolio_fixture(conn, navs=[
        ("2026-01-30", 100, 900, 0, 1000),
        ("2026-02-27", 600, 950, 0, 1550),    # +500 deposited, +50 earned
        ("2026-03-31", 600, 1000, 0, 1600),   # +50 earned
    ], deposits=[("2026-02-10", 500)])

    pf = portfolio_data(conn)
    assert pf["total"] == {
        "start": "2026-01-30", "start_nav": 1000, "end": "2026-03-31",
        "nav": 1600, "deposits": 500, "put_in": 1500, "gain": 100,
    }
    assert [(d["day"], d["put_in"]) for d in pf["days"]] == [
        ("2026-01-30", 1000), ("2026-02-27", 1500), ("2026-03-31", 1500)]
    assert [(m["month"], m["deposits"], m["gain"]) for m in pf["months"]] == [
        ("2026-01", 0, 0), ("2026-02", 500, 50), ("2026-03", 0, 50)]
    assert sum(m["gain"] for m in pf["months"]) == pf["total"]["gain"], (
        "the months must account for the headline, or one of them is wrong")


def test_a_deposit_outside_the_reported_span_is_not_counted_twice(conn):
    """One before the first session is already inside its value; one after the
    last has not reached any value yet. Counting either would put a gap between
    the lines that the account did not earn."""
    _portfolio_fixture(conn, navs=[
        ("2026-01-30", 1000, 0, 0, 1000),
        ("2026-02-27", 1000, 0, 0, 1000),
    ], deposits=[("2026-01-30", 999), ("2026-01-02", 999), ("2026-03-02", 999)])
    total = portfolio_data(conn)["total"]
    assert (total["deposits"], total["gain"]) == (0, 0)


def test_a_withdrawal_lowers_what_was_put_in(conn):
    """Money taken out is the same flow with the other sign, not a loss."""
    _portfolio_fixture(conn, navs=[
        ("2026-01-30", 1000, 0, 0, 1000),
        ("2026-02-27", 700, 0, 0, 700),
    ], deposits=[("2026-02-05", -300)])
    total = portfolio_data(conn)["total"]
    assert (total["put_in"], total["gain"]) == (700, 0)


def test_the_monthly_split_sums_to_the_value_it_splits(conn):
    """Short options are a negative share, and whatever the broker's total holds
    beyond the three named classes lands in `other` rather than going missing."""
    _portfolio_fixture(conn, navs=[("2026-01-30", 200, 900, -150, 1000)])
    (month,) = portfolio_data(conn)["months"]
    assert (month["cash"], month["stock"], month["options"], month["other"]) == (
        200, 900, -150, 50)


def test_a_session_counts_only_where_every_account_reported(conn):
    """A NAV row is one account's value. Two accounts at one broker, and U2's
    statement skips January, so summing that day would print U1's value as the
    whole."""
    _portfolio_fixture(conn, navs=[
        ("2026-01-30", 0, 1000, 0, 1000), ("2026-02-27", 0, 1100, 0, 1100)])
    _portfolio_fixture(conn, account="U2", navs=[("2026-02-27", 0, 400, 0, 400)])
    pf = portfolio_data(conn)
    assert [(d["day"], d["nav"]) for d in pf["days"]] == [("2026-02-27", 1500)]


def test_the_account_value_is_each_account_summed_as_the_dashboard_sums_it(conn):
    """The Dashboard's net liquidation sums each account's NAV (`stats`), and so
    must the Portfolio's. A last session U2 skipped would close the month on U1's
    value alone, and read U2's 400 as a loss the account never made."""
    from optjournal.stats import month_stats

    _portfolio_fixture(conn, navs=[
        ("2026-01-30", 0, 1000, 0, 1000), ("2026-02-27", 0, 1000, 0, 1000)])
    _portfolio_fixture(conn, account="U2", navs=[("2026-01-30", 0, 400, 0, 400)])
    total = portfolio_data(conn)["total"]
    assert (total["end"], total["nav"], total["gain"]) == ("2026-01-30", 1400, 0)
    assert month_stats(conn, "2026-01").net_liq_base == total["nav"]


def test_no_equity_summary_is_an_absence_not_a_zero_account(conn):
    assert portfolio_data(conn) == {"days": [], "months": [], "total": None}


# ------------------------------------------------------------ journal review


def _card(anchor, pnl, status="closed"):
    """A card that booked `pnl` on its one closing fill, decided unless `status`
    says it is open."""
    from optjournal.campaigns import Campaign
    from optjournal.fills import OrderId
    from optjournal.money import Money
    from optjournal.stored import Order, OrderLeg
    from optjournal.strategies import Card, Event

    usd = Money(base=pnl, native=pnl, currency="USD")
    leg = OrderLeg(
        broker="ibkr", ib_order_id=anchor, conid="C1", account_id="U1",
        asset_category="OPT", symbol="SPY P", underlying_symbol="SPY", put_call="P",
        strike=500.0, expiry="2026-10-16", multiplier=100.0, buy_sell="BUY",
        open_close="C", currency="USD", fills=1, first_fill_at="2026-10-01 10:00:00",
        last_fill_at="2026-10-01 10:00:00", trade_date="2026-10-01",
        last_trade_date="2026-10-01", quantity=1, avg_price=1.0, proceeds=usd,
        commission=None, realized_pnl=usd, fx_rate_estimated=0, settled=1)
    order = Order(broker="ibkr", ib_order_id=anchor, account_id="U1", asset_category="OPT",
                  leg_count=1, fills=1, first_fill_at=leg.first_fill_at,
                  last_fill_at=leg.last_fill_at, underlyings="SPY", expiries=leg.expiry,
                  fx_rate_estimated=0, pnl_estimated=0, settled=1,
                  key=OrderId("U1", anchor), legs=(leg,))
    decided = status == "closed"
    return Card(campaign=Campaign(episodes=(), anchor=anchor), episodes=(), anchor=anchor,
                events=(Event("Short put", "close", (order,)),), is_decided=decided,
                opened_at=leg.first_fill_at, closed_at=None, unrealized=None)


def test_the_journal_block_carries_the_forms_vocabulary_in_its_order(conn):
    """The form's fields with their moment and kind, each trigger with the short
    form its tap shows, and each answer with its one label, in the order the form
    asks and offers them, so the page spells none of them."""
    from optjournal.cards import Shown
    from optjournal.strategies import journal_data

    block = journal_data(conn, Shown(entries={}, orphans=[], orphan_links=[]), cards=[],
                         today=date(2026, 10, 1))
    fields = [(f["name"], f["at"], f["kind"]) for f in block["fields"]]
    assert fields[:4] == [("plan_target", "entry", "text"),
                          ("plan_invalidation", "entry", "text"),
                          ("entry_note", "entry", "text"),
                          ("followed_target", "close", "choice")]
    assert [name for name, *_ in fields][4:6] == ["why_not_target", "followed_invalidation"]
    assert ("exit_trigger", "close", "trigger") in fields
    assert block["adherence"] == [{"key": "yes", "label": "yes"}, {"key": "no", "label": "no"},
                                  {"key": "na", "label": "N/A"}]
    assert block["triggers"][2] == {"key": "max_loss", "label": "Hit the maximum loss",
                                    "tap": "max loss"}


def _entries(written):
    """Each anchor's write-up as the payload carries it (`journal.Entry.payload`)."""
    from optjournal import journal

    return {anchor: journal.Entry(key=JournalKey("U1", f"t:{anchor}"), underlying_symbol=None,
                                  opened_on=None, created_at="", updated_at="",
                                  values=values).payload()
            for anchor, values in written.items()}


def test_the_review_counts_held_broken_and_silent_plans_apart(conn):
    """Silence is not discipline: a card with only `na` answers, or none, is
    unreviewed rather than held. Either half answered `no` breaks the plan even
    when the other said `yes`. Open cards have no outcome and are left out."""
    from optjournal.strategies import journal_review

    cards = [_card("1", 100.0), _card("2", -40.0), _card("3", 10.0),
             _card("4", 5.0), _card("5", 0.0, status="open")]
    entries = {
        "1": {"plan_target": "50%", "followed_target": "yes", "exit_trigger": "target"},
        "2": {"followed_target": "yes", "followed_invalidation": "no",
              "exit_trigger": "max_loss"},
        "3": {"followed_target": "na", "followed_invalidation": "na"},
        "5": {"followed_target": "no"},
    }
    rv = journal_review(conn, cards, _entries(entries), today=date(2026, 10, 1))
    assert (rv["closed"], rv["written"], rv["planned"], rv["reviewed"]) == (4, 3, 1, 3)
    assert rv["plan"]["held"] == {"count": 1, "win_rate": 100.0, "pnl": 100.0}
    assert rv["plan"]["broken"] == {"count": 1, "win_rate": 0.0, "pnl": -40.0}
    assert rv["plan"]["unreviewed"]["count"] == 2
    assert rv["adherence"]["target"] == {"yes": 2, "no": 0, "na": 1}
    assert (rv["breaks"], rv["holds"]) == ("no", "yes"), "the words the rule's sentence prints"


def test_the_review_lists_only_used_triggers_in_the_journals_order(conn):
    from optjournal.journal import TRIGGERS
    from optjournal.strategies import journal_review

    cards = [_card("1", 1.0), _card("2", 2.0), _card("3", -3.0)]
    # `max_loss` sorts before `target` alphabetically and after it in TRIGGERS,
    # so this pins the journal's order rather than an accident of spelling.
    entries = {"1": {"exit_trigger": "max_loss"}, "2": {"exit_trigger": "target"},
               "3": {"exit_trigger": "max_loss"}}
    rv = journal_review(conn, cards, _entries(entries), today=date(2026, 10, 1))
    labels = [t["label"] for t in rv["triggers"]]
    assert labels == [TRIGGERS["target"].label, TRIGGERS["max_loss"].label]
    stop = next(t for t in rv["triggers"] if t["label"] == TRIGGERS["max_loss"].label)
    assert (stop["count"], stop["win_rate"], stop["pnl"]) == (2, 50.0, -2.0)


def test_the_review_counts_every_closed_position_by_its_trigger(conn):
    """One tap on a closed card gives it a trigger and no words, so the trigger
    rows and the unanswered ones add up to the closed positions, and a tap alone
    counts as reviewed but not as written up, as the card's badge reads it."""
    from optjournal.strategies import journal_review

    cards = [_card("1", 10.0), _card("2", -5.0), _card("3", 7.0)]
    entries = {"1": {"exit_trigger": "target"},
               "2": {"exit_trigger": "max_loss", "lessons": "sized too big"}}
    rv = journal_review(conn, cards, _entries(entries), today=date(2026, 10, 1))
    assert (rv["written"], rv["reviewed"]) == (1, 2)
    assert rv["untriggered"] == {"count": 1, "win_rate": 100.0, "pnl": 7.0}
    assert sum(t["count"] for t in rv["triggers"]) + rv["untriggered"]["count"] == rv["closed"]


def test_the_reviews_win_rate_leaves_a_scratched_position_out_as_the_scoreboard_does(conn):
    """A position that closed at exactly zero neither won nor lost, so the rate is
    of the positions that did, by the scoreboard's rule, per position."""
    from optjournal.strategies import journal_review

    cards = [_card("1", 30.0), _card("2", -10.0), _card("3", 0.0)]
    untriggered = journal_review(conn, cards, {}, today=date(2026, 10, 1))["untriggered"]
    assert (untriggered["count"], untriggered["win_rate"]) == (3, 50.0)
    assert journal_review(conn, [_card("1", 0.0)], {},
                          today=date(2026, 10, 1))["untriggered"]["win_rate"] is None


# ------------------------------------------------------ 0DTE freshness


def _fetched(conn, symbol: str, at: datetime) -> None:
    """Stamp every stored bar of one index as fetched at `at`."""
    conn.execute("UPDATE price_bars SET fetched_at = ? WHERE conid = ?",
                 (at.astimezone(UTC).isoformat(timespec="seconds"), symbol))
    conn.commit()


def test_a_close_fetched_before_the_last_settle_is_stale(conn):
    """Friday's fetch failed offline, so on Monday the newest close is Thursday's,
    and the calculator says so rather than plan off it in silence."""
    from optjournal.odte import odte_context_data
    _seed_index(conn, "^GSPC", "2026-09-24", 7704.13)
    _seed_index(conn, "^VIX", "2026-09-25", 15.11)
    _fetched(conn, "^GSPC", datetime(2026, 9, 25, 7, 0, tzinfo=MARKET_TZ))
    _fetched(conn, "^VIX", datetime(2026, 9, 25, 15, 0, tzinfo=MARKET_TZ))
    ctx = odte_context_data(conn, now=datetime(2026, 9, 28, 10, 0, tzinfo=MARKET_TZ))
    assert ctx is not None and ctx["fresh"] is False
    assert "S&P" in ctx["stale_reason"] and "Fri 25 Sep" in ctx["stale_reason"]
    # The page prints this after "Not current, so not shown.", so it is a
    # sentence, and a lower-case "the S&P close…" there would read as a typo.
    assert ctx["stale_reason"].startswith("The S&P close was last fetched")


def test_a_close_fetched_after_the_settle_with_a_recent_vix_is_fresh(conn):
    from optjournal.odte import odte_context_data
    _seed_index(conn, "^GSPC", "2026-09-25", 7710.0)
    _seed_index(conn, "^GSPC", "2026-09-28", 7690.0)   # today, still moving
    _seed_index(conn, "^VIX", "2026-09-28", 16.2)
    now = datetime(2026, 9, 28, 10, 0, tzinfo=MARKET_TZ)
    _fetched(conn, "^GSPC", now - timedelta(minutes=1))
    _fetched(conn, "^VIX", now - timedelta(minutes=1))
    ctx = odte_context_data(conn, now=now)
    assert ctx["fresh"] is True and ctx["live"] is True
    assert (ctx["spx_date"], ctx["spx_prev_close"]) == ("2026-09-25", 7710.0), \
        "an open session's bar is not the prior close"


def test_a_live_vix_older_than_ten_minutes_in_session_is_stale(conn):
    from optjournal.odte import odte_context_data
    _seed_index(conn, "^GSPC", "2026-09-25", 7710.0)
    _seed_index(conn, "^VIX", "2026-09-28", 16.2)
    now = datetime(2026, 9, 28, 11, 0, tzinfo=MARKET_TZ)
    _fetched(conn, "^GSPC", now - timedelta(minutes=1))
    _fetched(conn, "^VIX", now - timedelta(minutes=11))
    ctx = odte_context_data(conn, now=now)
    assert ctx["fresh"] is False and ctx["stale_reason"].startswith("The VIX was")


def test_after_the_settle_todays_close_is_the_prior_close(conn):
    """Planning tomorrow in the evening means today's settled close, not
    yesterday's."""
    from optjournal.odte import odte_context_data
    _seed_index(conn, "^GSPC", "2026-09-25", 7710.0)
    _seed_index(conn, "^GSPC", "2026-09-28", 7690.0)
    _seed_index(conn, "^VIX", "2026-09-28", 16.2)
    now = datetime(2026, 9, 28, 17, 0, tzinfo=MARKET_TZ)
    _fetched(conn, "^GSPC", datetime(2026, 9, 28, 16, 30, tzinfo=MARKET_TZ))
    _fetched(conn, "^VIX", datetime(2026, 9, 28, 16, 30, tzinfo=MARKET_TZ))
    ctx = odte_context_data(conn, now=now)
    assert ctx["fresh"] is True and ctx["live"] is False
    assert (ctx["spx_date"], ctx["spx_prev_close"]) == ("2026-09-28", 7690.0)


@pytest.mark.parametrize("when, session", [
    (datetime(2026, 9, 28, 10, 0, tzinfo=MARKET_TZ), "2026-09-28"),   # Monday, open
    (datetime(2026, 9, 28, 17, 0, tzinfo=MARKET_TZ), "2026-09-29"),   # Monday, settled
    (datetime(2026, 9, 26, 12, 0, tzinfo=MARKET_TZ), "2026-09-28"),   # Saturday
    (datetime(2026, 9, 25, 17, 0, tzinfo=MARKET_TZ), "2026-09-28"),   # Friday, settled
])
def test_the_ladder_is_for_the_next_session_once_today_has_settled(conn, when, session):
    from optjournal.odte import odte_context_data
    _seed_index(conn, "^GSPC", "2026-09-24", 7700.0)
    _seed_index(conn, "^VIX", "2026-09-24", 16.0)
    assert odte_context_data(conn, now=when)["today"] == session


def test_the_row_histogram_reads_each_session_as_it_closed(conn):
    """`bx_recent` is the daily arm at the close of each of the last five sessions,
    OLDEST FIRST: its first bar drops the four newest closes, its last is today's
    reading. Pinned against `trend` directly, because the newest bar and `bx_daily`
    share one source and cannot catch an order flip between themselves.
    """
    days = _sessions(160)
    prices = _wobble(160)
    _seed_watched_symbol(conn, "WOB", days, prices)
    row = watchlist_data(conn, [])[0]
    newest_first = list(reversed(prices))
    assert row["bx_recent"][0] == pytest.approx(bxtrender_short(newest_first[BX_HISTORY - 1:]))
    assert row["bx_recent"][-1] == pytest.approx(bxtrender_short(newest_first))
    assert row["bx_recent"][0] != pytest.approx(row["bx_recent"][-1])


# ---------------------------------------------------- earnings, typed and fetched


def test_a_typed_earnings_date_outranks_the_fetched_one(conn):
    """Yours is yours: the feed's date is stored beside it, never over it, and the
    countdown follows the one on screen."""
    _watch_earnings(conn, "AAA", earnings_on="2026-11-05",
                    earnings_next="2026-10-28", earnings_confirmed=0)
    row = watchlist_data(conn, [], now=datetime(2026, 10, 1, 16, 0, tzinfo=UTC))[0]
    assert (row["earnings_date"], row["earnings_source"]) == ("2026-11-05", "typed")
    assert row["earnings_in_days"] == 35, "the countdown follows the typed date"
    assert row["earnings_on"] == "2026-11-05"


@pytest.mark.parametrize("confirmed, source", [(1, "confirmed"), (0, "estimated")])
def test_the_fetched_date_says_whether_it_was_announced(conn, confirmed, source):
    """An estimate and an announced date are different claims, so the page is told
    which it is rather than being handed a bare date."""
    _watch_earnings(conn, "BBB", earnings_next="2026-10-28",
                    earnings_confirmed=confirmed, earnings_timing="after close")
    row = watchlist_data(conn, [], now=datetime(2026, 10, 1, 16, 0, tzinfo=UTC))[0]
    assert (row["earnings_date"], row["earnings_source"]) == ("2026-10-28", source)
    assert row["earnings_timing"] == "after close"
    assert row["earnings_in_days"] == 27


@pytest.mark.parametrize(("cols", "feed"), [
    ({"earnings_next": "2026-10-28", "earnings_feed": "tastytrade"}, "tastytrade"),
    ({"earnings_next": "2026-10-28", "earnings_feed": "nasdaq"}, "nasdaq"),
    # Fetched before the column existed, when Nasdaq was the only feed.
    ({"earnings_next": "2026-10-28"}, "nasdaq"),
    # A typed date is the reader's, whatever a feed stored beside it.
    ({"earnings_on": "2026-11-05", "earnings_next": "2026-10-28",
      "earnings_feed": "tastytrade"}, None),
    ({}, None),
])
def test_the_date_in_force_names_the_feed_it_came_from(conn, cols, feed):
    """The tab prints whose date it is, and either feed can hold it."""
    _watch_earnings(conn, "BBB", **cols)
    row = watchlist_data(conn, [], now=datetime(2026, 10, 1, 16, 0, tzinfo=UTC))[0]
    assert row["earnings_feed"] == feed


def test_no_date_anywhere_is_a_null_source(conn):
    """A fund. Absent rather than 'estimated for never'."""
    _watch_earnings(conn, "CCC")
    row = watchlist_data(conn, [], now=datetime(2026, 10, 1, 16, 0, tzinfo=UTC))[0]
    assert (row["earnings_date"], row["earnings_source"]) == (None, None)
    assert row["earnings_in_days"] is None


# ------------------------------------------------------------ journal orphans


def test_a_note_no_decision_claims_is_listed_rather_than_lost(conn):
    """A note whose key names no card would vanish from the page without a word,
    so the payload lists it. A note on a live decision, options or equities, is
    not listed, and `entries` holds what the cards show."""
    from optjournal import journal
    from optjournal.cards import Books, shown
    from optjournal.strategies import journal_data

    add_statement(conn)
    for tid, order, cat, conid in (("1", "100", "OPT", "C1"), ("2", "200", "STK", "S1")):
        conn.execute(
            "INSERT INTO trades (trade_id, ib_exec_id, transaction_id, ib_order_id,"
            " account_id, trade_date, date_time, asset_category, symbol, conid,"
            " underlying_symbol, open_close, quantity, currency, fx_rate_to_base,"
            " raw, source_file, first_seen_at) VALUES (?,?,?,?,'U1','2026-09-01',"
            " '2026-09-01 10:00:00',?,?,?,'SPY','O',1,'USD',1.0,'{}','t.xml','now')",
            (tid, tid, tid, order, cat, conid, conid),
        )
    for anchor in ("100", "200", "999"):
        journal.save(conn, JournalKey("U1", anchor), underlying_symbol="SPY",
                     opened_on="2026-09-01", values={"entry_note": f"note {anchor}"})
    migrate(as_released(conn))
    data = journal_data(conn, shown(conn, Books(conn)), cards=[], today=date(2026, 9, 1))
    assert [(o["fill"], o["order"]) for o in data["orphans"]] == [(None, "999")]
    assert data["orphans"][0]["entry_note"] == "note 999"
    assert set(data["entries"]) == {"100", "200"}


# ---------------------------------------------------------------- collection status


#: A run's keys `collection_status` reads, as a finished run that said nothing has them.
_RUN = {"status": "ok", "detail": None, "cause": None, "in_flight": False, "ended": None}


def _scheduler(*, running: bool = True, ever_ran: bool = True, scheduled: bool = True,
               sync: dict | None = None, history: dict | None = None,
               jobs: list | None = None) -> dict:
    """The `scheduler` block `collection_status` reads: whether this server runs a
    scheduler, the heartbeat's two flags, no failed ledger write, and each job's
    newest run (`jobs`, as name and run, or the sync's and the import's), each run
    filled out from `_RUN`."""
    named = jobs or [(name, run) for name, run in (("sync", sync), ("history", history))
                     if run is not None]
    return {"scheduled": scheduled, "running": running, "ever_ran": ever_ran, "degraded": [],
            "jobs": [{"job": name, "last_run": {**_RUN, **run}} for name, run in named]}


def _failed_sync(exc: Exception) -> dict:
    """A failed sync run, as the real job records `exc`."""
    from optjournal.runner import outcome_of
    outcome = outcome_of(exc)
    return {"status": "failed", "detail": outcome.detail, "cause": outcome.cause}


#: A Tuesday, so "behind" counts the weekdays since the newest statement.
_TODAY = date(2026, 10, 6)
#: How the server restarts, as the install block would say it.
_REMEDY = "Restart it."


@pytest.mark.parametrize(("kwargs", "state", "fix"), [
    ({"demo": True, "configured": False}, "demo", None),
    ({"configured": False}, "setup", "settings"),
    ({"sync": {"status": "running", "in_flight": True}}, "running", None),
    ({"history": {"status": "running", "in_flight": True}}, "running", None),
    ({"sync": "rejected"}, "attention", "settings"),
    ({"sync": "missing"}, "attention", "settings"),
    ({"running": False}, "stalled", None),
    ({"running": False, "ever_ran": False}, "starting", None),
    ({"newest": None}, "waiting", None),
    ({"newest": date(2026, 9, 30)}, "behind", None),
    ({"newest": date(2026, 10, 2)}, "ok", None),
])
def test_collection_status_names_one_state(kwargs, state, fix):
    """Every state the header can show, from the inputs that produce it. Only
    setup and attention point at Settings: a failure that clears by itself is the
    schedule's to retry, and saying "fix this" over it would send the reader
    looking for something that is not broken."""
    from optjournal.collection import collection_status
    from optjournal.keychain import TokenMissing, TokenRejected
    made = {"rejected": _failed_sync(TokenRejected("IBKR error 1012")),
            "missing": _failed_sync(TokenMissing("no token for 'me'"))}
    sync = kwargs.get("sync")
    got = collection_status(
        _scheduler(running=kwargs.get("running", True),
                   ever_ran=kwargs.get("ever_ran", True),
                   sync=made.get(sync, sync) if isinstance(sync, str) else sync,
                   history=kwargs.get("history")),
        configured=kwargs.get("configured", True), demo=kwargs.get("demo", False),
        newest=kwargs.get("newest", date(2026, 10, 5)), today=_TODAY,
        requested=False, remedy=_REMEDY, token_saved=None)
    assert (got["state"], got["fix"]) == (state, fix), got
    assert got["message"]


def test_the_header_asks_for_the_token_whichever_job_that_sends_it_was_refused():
    """The confirm poll and the history import send the token as the sync does,
    so either refused for it asks the reader, though the sync before it was fine.
    A run since that brought something shows the token works, and so does a sync
    that ended with nothing new: it runs only once configured, so it fetched. Any
    other run that ended with nothing does not, since the confirm poll with no
    query configured ends so on every poll, and a sync held back by its cooldown
    asked IBKR nothing."""
    from optjournal.collection import collection_status, reader_fix
    from optjournal.keychain import TokenRejected
    from optjournal.outcome import Cause

    rejected = {**_failed_sync(TokenRejected("IBKR error 1012")), "ended": 2}

    def said(*runs: tuple[str, dict]) -> tuple[str, str | None]:
        got = collection_status(_scheduler(jobs=list(runs)), configured=True, demo=False,
                                newest=date(2026, 10, 5), today=_TODAY, requested=False,
                                remedy=_REMEDY, token_saved=None)
        if got["state"] == "attention":
            assert got["message"] == reader_fix(Cause.TOKEN_REJECTED, _REMEDY), got
        return got["state"], got["fix"]

    synced = ("sync", {"status": "ok", "ended": 1})
    assert said(synced, ("confirm", rejected)) == ("attention", "settings")
    assert said(synced, ("history", rejected)) == ("attention", "settings")
    assert said(("sync", {**rejected, "ended": 1}),
                ("confirm", {"status": "nothing", "ended": 2})) == ("attention", "settings")
    assert said(("confirm", rejected),
                ("bars_daily", {"status": "ok", "ended": 3})) == ("attention", "settings")
    assert said(("sync", {"status": "ok", "ended": 3}), ("confirm", rejected)) == ("ok", None)
    assert said(("confirm", {**rejected, "ended": 1}),
                ("history", {"status": "ok", "ended": 2})) == ("ok", None)
    nothing_new = {"status": "nothing", "detail": "Synced. Nothing new.", "cause": None}
    unconfigured = {"status": "nothing", "detail": "no Trade Confirmation query configured"}
    assert said(("sync", {**nothing_new, "ended": 3}), ("history", rejected),
                ("confirm", {**unconfigured, "ended": 4})) == ("ok", None)
    assert said(("sync", {**nothing_new, "ended": 9}), ("history", rejected),
                ("confirm", {"status": "nothing", "ended": 10})) == ("ok", None)
    assert said(("sync", {**nothing_new, "cause": Cause.WARNINGS, "ended": 3}),
                ("history", rejected)) == ("ok", None)
    assert said(("sync", {"status": "nothing", "cause": Cause.COOLDOWN, "ended": 3}),
                ("history", rejected)) == ("attention", "settings")


def test_a_requested_run_is_carried_while_the_loop_is_alive_to_take_it():
    """A page follows a save's collection by `requested`, from the ask until the
    run ends, whatever state the journal is in. A loop that stopped answering
    never takes the request, so nothing would end the following."""
    from optjournal.collection import collection_status
    said = {running: collection_status(_scheduler(running=running), configured=True,
                                       demo=False, newest=date(2026, 10, 5), today=_TODAY,
                                       requested=True,
                                       remedy=_REMEDY, token_saved=None)["requested"]
            for running in (True, False)}
    assert said == {True: True, False: False}
    assert collection_status(_scheduler(), configured=True, demo=False,
                             newest=date(2026, 10, 5), today=_TODAY,
                             requested=False,
                             remedy=_REMEDY, token_saved=None)["requested"] is False


def test_a_journal_behind_says_why_and_that_it_keeps_trying():
    """Behind is the one state a transient failure reaches, and only once three
    weekdays have gone by. It names the last day the statements cover and what the
    last attempt said, so the reader can tell a holiday from IBKR being down."""
    from optjournal.collection import collection_status
    from optjournal.flex import FlexUnreachable
    down = _failed_sync(FlexUnreachable("could not reach IBKR: timed out"))
    got = collection_status(_scheduler(sync=down), configured=True, demo=False,
                            newest=date(2026, 9, 30), today=_TODAY,
                            requested=False, remedy=_REMEDY, token_saved=None)
    assert got["state"] == "behind" and got["through"] == "2026-09-30"
    assert "keeps trying" in got["message"] and "timed out" in got["message"]
    assert got["fix"] is None, "a failure that clears by itself is not the reader's"
    # Two weekdays behind is not yet worth a banner: a morning before the sync,
    # or a holiday, looks exactly like this.
    calm = collection_status(_scheduler(sync=down), configured=True, demo=False,
                             newest=date(2026, 10, 1), today=_TODAY,
                             requested=False, remedy=_REMEDY, token_saved=None)
    assert calm["state"] == "ok"


def test_a_long_first_collection_reads_running_not_stalled():
    """The loop stamps its heartbeat once per tick, and a first collection (a
    year's statement, the prices, then four years of history) holds one tick for
    minutes. Read off the heartbeat alone, the page would say "stalled, restart"
    in the middle of the import, and a reader who did as told would interrupt it."""
    from optjournal.collection import collection_status
    stale = _scheduler(running=False, jobs=[
        ("sync", {"status": "ok"}), ("bars_daily", {"status": "running", "in_flight": True})])
    got = collection_status(stale, configured=True, demo=False, newest=None, today=_TODAY,
                            requested=False, remedy=_REMEDY, token_saved=None)
    assert got["state"] == "running", got
    # And it says which: the import is the long one, worth naming.
    importing = collection_status(_scheduler(history={"status": "running", "in_flight": True}),
                                  configured=True, demo=False, newest=_TODAY, today=_TODAY,
                                  requested=False, remedy=_REMEDY, token_saved=None)
    assert "earlier years" in importing["message"], importing


def test_sync_held_by_a_run_calls_no_run_a_fetch_that_reaches_no_ibkr():
    """Sync is held while any job runs, and the prices and calendar jobs fetch
    nothing from IBKR, so why Sync waits names no fetch for them."""
    from optjournal.collection import collection_status
    from optjournal.jobs import JOBS

    def held(name: str) -> str:
        running = _scheduler(jobs=[(name, {"status": "running", "in_flight": True})])
        got = collection_status(running, configured=True, demo=False, newest=_TODAY,
                                today=_TODAY, requested=False,
                                remedy=_REMEDY, token_saved=None)
        assert got["state"] == "running", got
        return got["sync_held"]

    said = {job.name: held(job.name) for job in JOBS if not job.spends_broker_request}
    assert {name: why for name, why in said.items() if "fetch" in why.lower()} == {}


def test_sync_is_held_during_its_own_run_whatever_else_the_status_says():
    """A recorded ledger fault is the status's message, which comes before the
    runs; Sync is still held while its own run is in flight."""
    from optjournal.collection import collection_status

    running = _scheduler(sync={"status": "running", "in_flight": True})
    running["degraded"] = [{"fact": "heartbeat", "detail": "disk I/O error"}]
    got = collection_status(running, configured=True, demo=False, newest=_TODAY,
                            today=_TODAY, requested=False, remedy=_REMEDY, token_saved=None)
    assert (got["state"], got["sync_held"]) == (
        "attention", "Wait for the run in progress to finish."), got


@pytest.mark.parametrize(("detail", "cause", "state", "fix"), [
    # IBKR refused the query: no retry changes that, and the fix is in Settings.
    ("FlexError: Flex API Error 1014: Query is invalid.", "refused", "attention",
     "settings"),
    # Something else broke: said, but not sent to Settings for it.
    ("KeyError: 'FlexStatements'", None, "attention", None),
    # IBKR down at the first try: the schedule retries, so this still waits.
    ("FlexUnreachable: timed out after 30s", "transient", "waiting", None),
])
def test_a_first_sync_that_cannot_succeed_says_why(detail, cause, state, fix):
    """A mistyped query id fails every run with IBKR's 1014, so the header says so
    rather than "Waiting for the first statement" for ever."""
    from optjournal.collection import collection_status
    from optjournal.outcome import Cause
    got = collection_status(_scheduler(sync={"status": "failed", "detail": detail,
                                             "cause": cause and Cause(cause)}),
                            configured=True, demo=False, newest=None, today=_TODAY,
                            requested=False, remedy=_REMEDY, token_saved=None)
    assert (got["state"], got["fix"]) == (state, fix), got
    if state == "attention":
        assert detail[:40] in got["message"]


def test_a_server_without_a_scheduler_is_off_not_stalled():
    """`serve --no-scheduler` on a journal a scheduler once fed: the old heartbeat
    is stale, and "stopped answering, restart" would be advice that changes
    nothing. The server knows it has none."""
    from optjournal.collection import collection_status
    def said(scheduled: bool) -> str:
        return collection_status(_scheduler(running=False, ever_ran=True, scheduled=scheduled),
                                 configured=True, demo=False, newest=date(2026, 10, 5),
                                 today=_TODAY, requested=False, remedy=_REMEDY,
                                 token_saved=None)["state"]
    assert said(False) == "off"
    assert said(True) == "stalled"


def test_a_weekend_does_not_count_toward_behind():
    """Friday's statement read on Monday is up to date, and so is Thursday's read
    on Tuesday: Saturday and Sunday have no session to report."""
    from optjournal.collection import collection_status
    monday = collection_status(_scheduler(), configured=True, demo=False,
                               newest=date(2026, 10, 2), today=date(2026, 10, 5),
                               requested=False, remedy=_REMEDY, token_saved=None)
    assert monday["state"] == "ok" and monday["through"] == "2026-10-02"
    tuesday = collection_status(_scheduler(), configured=True, demo=False,
                                newest=date(2026, 10, 1), today=_TODAY,
                                requested=False, remedy=_REMEDY, token_saved=None)
    assert tuesday["state"] == "ok"
    # The edge: three weekdays missing (Wed..Fri), with the weekend between.
    late = collection_status(_scheduler(), configured=True, demo=False,
                             newest=date(2026, 9, 29), today=date(2026, 10, 5),
                             requested=False, remedy=_REMEDY, token_saved=None)
    assert late["state"] == "behind"


def test_a_legs_commission_is_in_the_currency_ibkr_billed_it_in(conn):
    """A leg's commission is charged as its fills' is: in the currency IBKR billed
    it in, which a fill names apart from the instrument's, on the leg and on the
    order its legs make. Here a dollar option whose commission came in euros."""
    add_statement(conn)
    conn.execute(
        "INSERT INTO trades (trade_id, ib_exec_id, transaction_id, ib_order_id,"
        " account_id, trade_date, date_time, asset_category, symbol, conid, quantity,"
        " trade_price, currency, fx_rate_to_base, proceeds, proceeds_base,"
        " ib_commission, ib_commission_base, ib_commission_currency, raw, source_file,"
        " first_seen_at) VALUES ('t1','e1','x1','o1','U1','2026-03-02',"
        " '2026-03-02 10:00:00','OPT','SPY P500','c1',1,1.0,'USD',0.9,-100.0,-90.0,"
        " -1.0,-1.0,'EUR','{}','t.xml','now')")
    (order,) = orders_data(orders(conn, "OPT"))
    euros = {"base": 1.0, "native": 1.0, "ccy": "EUR"}
    assert (order["commission"], order["legs"][0]["money"]["commission"]) == (euros, euros)


def test_a_leg_is_named_by_what_it_is_written_on(conn):
    """An option leg by its underlying, a stock leg, which carries none because it
    is one, by its own symbol (`fills.underlying`): the name the page prints."""
    add_statement(conn)
    for tid, cat, symbol, under in (("t1", "OPT", "SPY P500", "SPY"), ("t2", "STK", "AAPL", None)):
        conn.execute(
            "INSERT INTO trades (trade_id, ib_exec_id, transaction_id, ib_order_id,"
            " account_id, trade_date, date_time, asset_category, symbol, conid,"
            " underlying_symbol, quantity, currency, fx_rate_to_base, raw, source_file,"
            " first_seen_at) VALUES (?,?,?,?,'U1','2026-03-02','2026-03-02 10:00:00',"
            " ?,?,?,?,1,'USD',1.0,'{}','t.xml','now')",
            (tid, tid, tid, tid, cat, symbol, tid, under))
    named = [leg["underlying"] for cat in ("OPT", "STK")
             for order in orders_data(orders(conn, cat)) for leg in order["legs"]]
    assert named == ["SPY", "AAPL"]


def test_each_absent_reading_says_why_in_its_count_and_the_gate_it_waits_for(conn):
    """The sentence a dash says on the tab and in `optjournal watch`, from the
    gates `trend` and `vol` keep, for each reason a reading is absent; a reading
    that answers has none."""
    from optjournal import trend, vol

    _seed_watched_symbol(conn, "BIL", _sessions(200), _zigzag(200))
    _seed_watched_symbol(conn, "GOOG", _sessions(130), _wobble(130))
    _seed_watched_symbol(conn, "META", _sessions(45), _wobble(45))
    _seed_watched_symbol(conn, "QQQ", _sessions(140), _wobble(140))
    flat, waiting, thin, settled = watchlist_data(conn, [])
    settle, windows = trend.MIN_SETTLED, vol.RANK_MIN_WINDOWS

    assert thin["bx_daily_why"] == (f"45 of {settle} sessions stored: inside that window the"
                                    " reading is a warm-up figure and its sign can be wrong")
    assert thin["rv_rank_why"] == (f"25 of {windows} windows measured: a rank is a position"
                                   " between a low and a high, and each of those is a single"
                                   " reading")
    assert waiting["bx_daily_why"] == ("130 sessions stored and the reading settled: it is"
                                       f" shown with the realised rank once that has its"
                                       f" {windows} windows")
    assert flat["rv_rank_why"] == ("180 windows measured and they do not differ, so there is"
                                   " no low and high to place today between")
    assert (flat["bx_daily_why"], settled["bx_daily_why"], settled["rv_rank_why"]) == (
        None, None, None)


def test_a_histogram_with_no_bar_says_why_in_the_server_s_words(conn):
    """A row's histogram draws nothing until both gates are met, and says which one
    it waits for: the warm-up count, or the settled arm's own sentence."""
    from optjournal import trend

    _seed_watched_symbol(conn, "GOOG", _sessions(130), _wobble(130))
    _seed_watched_symbol(conn, "META", _sessions(45), _wobble(45))
    _seed_watched_symbol(conn, "QQQ", _sessions(140), _wobble(140))
    waiting, thin, settled = watchlist_data(conn, [])
    assert thin["bx_recent_why"] == (f"45 of {trend.MIN_SETTLED} sessions stored: no settled"
                                     " reading to draw yet")
    assert waiting["bx_recent_why"] == waiting["bx_daily_why"] is not None
    assert settled["bx_recent_why"] is None


def test_the_weekly_arm_and_the_realised_vol_say_why_they_are_absent_by_their_gates(conn):
    """Each dash's reason counts what its figure is computed over against the gate
    the code holds, so a retune of either cannot leave a surface explaining a dash
    with a threshold that no longer applies."""
    from optjournal import trend

    _seed_watched_symbol(conn, "META", _sessions(3), _wobble(3))
    (row,) = watchlist_data(conn, [])
    assert row["bx_weekly_why"] == f"1 of {trend.MIN_SETTLED} ISO weeks stored"
    assert row["realised_vol_why"] == ("3 sessions stored; six closes is the fewest a "
                                       "standard deviation is worth reporting over")


def test_a_row_carries_the_readings_its_histogram_draws_and_the_rules_count_them(conn):
    """One constant sets how many daily readings a row carries, and the rules block
    says that count in the words the tab prints."""
    from optjournal.watchlist import rules_data

    _seed_watched_symbol(conn, "QQQ", _sessions(140), _wobble(140))
    (row,) = watchlist_data(conn, [])
    assert len(row["bx_recent"]) == BX_HISTORY
    assert None not in row["bx_recent"], "a settled row draws every reading it carries"
    words = ("no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")
    assert rules_data()["bx_history_said"] == words[BX_HISTORY]
