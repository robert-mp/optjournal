"""The days ahead of ForexFactory's week, from Nasdaq: placed, graded, and replaced.

No test here touches the network. Nasdaq is a function from the `date` asked for
to a reply, built from rows captured from the live endpoint on 2026-10-15, and it
can be told to answer the way it does today (a day late, New York times) or the
way it would if Nasdaq fixed it.

The defects worth catching are the quiet ones: next week's events filed a day
early once Nasdaq fixes its dates, a release shown twice once ForexFactory serves
its week, a moved release left behind under its old time, and the headline US
prints hidden by the default filter because Nasdaq grades nothing.
"""

from __future__ import annotations

import io
import json
import re
import sqlite3
import urllib.error
import urllib.request
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import partial

import pytest
from conftest import connect_migrated, journal_path, render

from optjournal import events, jobs, net
from optjournal.bars import upsert_bars
from optjournal.clock import MARKET_TZ
from optjournal.config import Home
from optjournal.db import connect
from optjournal.events import (
    DEFAULT_COUNTRIES,
    DEFAULT_IMPACTS,
    MEASURED,
    NASDAQ,
    Placing,
    Refreshed,
    market_data,
    parse_day,
    parse_events,
    refresh_ahead,
    store_events,
)
from optjournal.feeds import Feeds, fetch_calendar_day
from optjournal.marketdata import Bar
from optjournal.net import FetchError, Malformed, RateLimited
from optjournal.odte import odte_context_data

#: Thursday 15 Oct 2026, 11:00 New York: ForexFactory serves Sun 11 to Sat 17.
THURSDAY = datetime(2026, 10, 15, 15, 0, tzinfo=UTC)
MONDAY = datetime(2026, 10, 19, 15, 0, tzinfo=UTC)


def _ff(stamp: str, country: str, impact: str, title: str, zone: str = "-04:00") -> dict:
    return {"title": title, "country": country, "date": f"{stamp}{zone}",
            "impact": impact, "forecast": "", "previous": ""}


#: ForexFactory's week of Sun 11 Oct, as stored on the real journal.
FF_WEEK = [
    _ff("2026-10-13T10:00:00", "USD", "Low", "Existing Home Sales"),
    _ff("2026-10-13T13:00:00", "USD", "Low", "FOMC Member Barkin Speaks"),
    _ff("2026-10-14T08:30:00", "USD", "High", "CPI m/m"),
    _ff("2026-10-14T08:30:00", "USD", "High", "Core CPI m/m"),
    _ff("2026-10-14T14:00:00", "USD", "Low", "Beige Book"),
    _ff("2026-10-15T08:30:00", "USD", "High", "PPI m/m"),
    _ff("2026-10-15T08:30:00", "USD", "High", "Retail Sales m/m"),
    _ff("2026-10-17T10:15:00", "All", "Low", "IMF Meetings"),
]
FF_NEXT = [
    _ff("2026-10-20T10:00:00", "USD", "Low", "NAHB Housing Market Index"),
    _ff("2026-10-22T08:30:00", "USD", "Medium", "Unemployment Claims"),
]


def _row(gmt: str, name: str, *, country: str = "United States",
         consensus: str = " ", previous: str = "&nbsp;") -> dict:
    """One row as Nasdaq sends it, blanks and all."""
    return {"gmt": gmt, "country": country, "eventName": name, "actual": "&nbsp;",
            "consensus": consensus, "previous": previous, "description": "..."}


def _reply(rows: list[dict], code: int = 200) -> dict:
    return {"data": {"asOf": "Thu, Oct 15, 2026", "headers": {}, "rows": rows},
            "message": None, "status": {"rCode": code}}


#: The live reply to `date=2026-11-07`, asked on 2026-10-15.
UNLISTED = {"data": None, "message": None, "status": {
    "rCode": 200, "bCodeMessage": [
        {"code": 1002, "errorMessage": "Economic Events Calendar: No record found."}],
    "developerMessage": None}}


#: What really happens on each New York day, in Nasdaq's words.
TRUTH = {
    date(2026, 10, 13): [_row("10:00", "Existing Home Sales"),
                         _row("13:00", "FOMC Member Barkin Speaks")],
    date(2026, 10, 14): [_row("08:30", "CPI", consensus="0.6%"),
                         _row("08:30", "CPI", consensus="3.6%"),
                         _row("08:30", "Core CPI", consensus="0.2%"),
                         _row("14:00", "Beige Book")],
    date(2026, 10, 15): [_row("08:30", "PPI"), _row("08:30", "Retail Sales")],
    date(2026, 10, 18): [_row("22:00", "GDP", country="China", previous="4.3%")],
    date(2026, 10, 20): [_row("10:00", "NAHB Housing Market Index")],
    date(2026, 10, 22): [_row("08:30", "Initial Jobless Claims")],
    date(2026, 10, 23): [_row("10:00", "Michigan Consumer Sentiment",
                              consensus="46.3", previous="48.1")],
    date(2026, 10, 28): [_row("14:00", "Fed Interest Rate Decision", consensus="3.75%")],
}


class Nasdaq:
    """The endpoint: `date=D` answers with the events of `D + shift`.

    `shift=-1` is what it does today, measured. `hours` moves every timed row,
    which is what switching the `gmt` field to real GMT would look like. `down`
    refuses every request, `fail_on` only the one for that `date`, and a `date`
    after `reach` answers "No record found" as the live endpoint does.
    """

    def __init__(self, shift: int = -1, *, hours: int = 0, truth: dict | None = None,
                 down: bool = False, fail_on: date | None = None,
                 reach: date | None = None) -> None:
        self.shift, self.hours, self.down, self.fail_on = shift, hours, down, fail_on
        self.truth = TRUTH if truth is None else truth
        self.reach = reach
        self.asked: list[date] = []

    def __call__(self, day: date) -> dict:
        self.asked.append(day)
        if self.down or day == self.fail_on:
            raise FetchError(f"Nasdaq's calendar for {day}: URLError: down")
        if self.reach and day > self.reach:
            return UNLISTED
        rows = []
        for row in self.truth.get(day + timedelta(days=self.shift), []):
            if ":" in row["gmt"]:
                hh, mm = map(int, row["gmt"].split(":"))
                row = {**row, "gmt": f"{(hh + self.hours) % 24:02d}:{mm:02d}"}
            rows.append(row)
        return _reply(rows)


@pytest.fixture
def conn(tmp_path) -> sqlite3.Connection:
    db = connect_migrated(tmp_path / "ahead.db")
    store_events(db, parse_events(FF_WEEK))
    db.commit()
    return db


def _listed(conn) -> set[tuple[str, str, str, str]]:
    """The Nasdaq rows held, as (New York day, time, currency, title)."""
    out = set()
    for row in conn.execute(
            "SELECT starts_at, country, title FROM market_events WHERE source = ?",
            (NASDAQ,)):
        when = datetime.fromtimestamp(row["starts_at"], MARKET_TZ)
        out.add((when.date().isoformat(), when.strftime("%H:%M"), row["country"],
                 row["title"]))
    return out


def _days(first: date, last: date) -> set[date]:
    return {first + timedelta(days=n) for n in range((last - first).days + 1)}


LISTED = {
    ("2026-10-18", "22:00", "CNY", "GDP"),
    ("2026-10-20", "10:00", "USD", "NAHB Housing Market Index"),
    ("2026-10-22", "08:30", "USD", "Initial Jobless Claims"),
    ("2026-10-23", "10:00", "USD", "Michigan Consumer Sentiment"),
    ("2026-10-28", "14:00", "USD", "Fed Interest Rate Decision"),
}


# ------------------------------------------------------------- placing the days


def test_todays_quirk_is_measured_and_each_day_asked_for_a_day_late(conn):
    """The calibration day is the Wednesday ForexFactory served; every other
    request is a day the Market tab shows that ForexFactory does not: Sun 18 Oct
    to Sun 1 Nov, asked for as 19 Oct to 2 Nov because Nasdaq answers a day late."""
    nasdaq = Nasdaq(shift=-1)

    listed = refresh_ahead(journal_path(conn), now=THURSDAY, fetch=nasdaq)

    assert listed.placing == Placing(shift=-1, clock=-4)
    assert Refreshed(8, None, listed).detail.endswith("date shift -1, clock UTC-4"), (
        "a calibrated placing is this refresh's own, so no date is named")
    assert nasdaq.asked[0] == date(2026, 10, 14), "calibrated on the served Wednesday"
    assert set(nasdaq.asked[1:]) == _days(date(2026, 10, 19), date(2026, 11, 2))
    assert len(nasdaq.asked) == 16, "one request per day, and one to calibrate"
    assert _listed(conn) == LISTED
    assert (listed.stored, listed.days) == (5, 15)


def test_a_fix_on_nasdaqs_side_is_followed_rather_than_assumed(conn):
    """The day Nasdaq answers `date=D` with D's own events, the same refresh asks
    for 18 Oct to 1 Nov and files every release on the day it happens. Assuming the
    measured shift would file next week's jobless claims on the Wednesday."""
    nasdaq = Nasdaq(shift=0)

    listed = refresh_ahead(journal_path(conn), now=THURSDAY, fetch=nasdaq)

    assert listed.placing.shift == 0
    assert set(nasdaq.asked[1:]) == _days(date(2026, 10, 18), date(2026, 11, 1))
    assert _listed(conn) == LISTED


def test_a_clock_that_no_longer_lines_up_is_refused_and_writes_nothing(
        conn):
    """Times in real GMT would put every release four hours late, and no day
    shift can place them on ForexFactory's minutes. That raises before a single
    day is asked for, and the listing already held stands."""
    refresh_ahead(journal_path(conn), now=THURSDAY, fetch=Nasdaq(shift=-1))

    moved = Nasdaq(shift=-1, hours=4)
    with pytest.raises(Malformed, match="cannot be placed"):
        refresh_ahead(journal_path(conn), now=THURSDAY, fetch=moved)

    assert moved.asked == [date(2026, 10, 14)], "nothing asked past the calibration"
    assert _listed(conn) == LISTED


#: ForexFactory's week of Sun 1 Nov, the first on New York's winter clock.
FF_WINTER = [
    _ff("2026-11-03T10:00:00", "USD", "Medium", "JOLTS Job Openings", "-05:00"),
    _ff("2026-11-03T10:00:00", "USD", "Low", "Factory Orders m/m", "-05:00"),
]
#: The day the probe answers with and the next week, at New York's winter times.
WINTER = {
    date(2026, 11, 3): [_row("10:00", "JOLTS Job Openings"),
                        _row("10:00", "Factory Orders")],
    date(2026, 11, 11): [_row("All Day", "United States - Veterans Day")],
    date(2026, 11, 12): [_row("08:30", "Initial Jobless Claims")],
}


@pytest.mark.parametrize("clock", [-4, -5], ids=["utc-4-all-year", "follows-new-york"])
def test_a_winter_week_is_filed_at_new_york_time_on_either_clock(
        conn, clock):
    """Every winter date asked on 15 Oct read on UTC-4, the claims an hour late
    at 09:30, and once New York is on UTC-5 Nasdaq may follow it instead. Either
    way the probe on ForexFactory's Wednesday finds the clock, so the claims are
    filed at 08:30, and Veterans Day on its own day rather than at 23:00 the
    evening before."""
    store_events(conn, parse_events(FF_WINTER))
    conn.commit()

    listed = refresh_ahead(journal_path(conn), now=datetime(2026, 11, 5, 16, 0, tzinfo=UTC),
                           fetch=Nasdaq(truth=WINTER, hours=clock + 5))

    assert listed.placing == Placing(shift=-1, clock=clock)
    assert _listed(conn) == {
        ("2026-11-11", "00:00", "USD", "United States - Veterans Day"),
        ("2026-11-12", "08:30", "USD", "Initial Jobless Claims"),
    }


def test_a_row_an_hour_before_its_listed_day_is_replaced_with_that_day(
        tmp_path):
    """On UTC-4 in winter, Nasdaq lists Tokyo's 23:30 New York release under the
    next day at 00:30. When it moves to 00:50, the 23:30 row goes, because the
    day's replace reaches back the hour its clock is ahead of New York's."""
    db = connect_migrated(tmp_path / "winter.db")
    thursday = datetime(2026, 11, 12, 15, 0, tzinfo=UTC)
    for at in ("00:30", "00:50"):
        truth = {date(2026, 11, 12): [_row(at, "Machinery Orders", country="Japan")]}
        refresh_ahead(journal_path(db), now=thursday, fetch=Nasdaq(truth=truth))

    assert _listed(db) == {("2026-11-11", "23:50", "JPY", "Machinery Orders")}


def test_a_row_on_a_day_forexfactory_served_is_not_listed(tmp_path):
    """On UTC-4 in winter, Nasdaq lists Tokyo's Saturday 23:30 New York release
    under Sunday at 00:30. ForexFactory has served the week that Saturday ends,
    so the row is ForexFactory's to show, though the Sunday it came under starts
    a week only Nasdaq lists."""
    db = connect_migrated(tmp_path / "winter.db")
    store_events(db, parse_events([
        _ff("2026-11-10T10:00:00", "USD", "Medium", "JOLTS Job Openings", "-05:00")]))
    db.commit()
    nasdaq = Nasdaq(truth={
        date(2026, 11, 10): [_row("11:00", "JOLTS Job Openings")],
        date(2026, 11, 15): [_row("00:30", "Machinery Orders", country="Japan")]})

    listed = refresh_ahead(journal_path(db), now=datetime(2026, 11, 12, 15, 0, tzinfo=UTC),
                           fetch=nasdaq)

    assert listed.placing == Placing(shift=-1, clock=-4)
    assert date(2026, 11, 16) in nasdaq.asked, "the Sunday's listing was fetched"
    assert _listed(db) == set(), "Saturday 14 Nov is in the week ForexFactory served"


@pytest.mark.parametrize("measured", [Placing(-1, -4), Placing(-1, -5)])
def test_a_tie_goes_to_the_measured_placing(monkeypatch, measured):
    """One CPI row that lands on a ForexFactory minute on either clock scores the
    same under both placings, so neither is better evidence than the other, and
    the hand measurement decides."""
    monkeypatch.setattr(events, "MEASURED", measured._replace(measured=date(2026, 10, 15)))
    # Tuesday's 08:30, the day `date=Wednesday` answers with, on each clock.
    edt = int(datetime(2026, 10, 13, 8, 30, tzinfo=MARKET_TZ).timestamp())
    held = [(edt, "USD", "CPI m/m"), (edt + 3600, "USD", "CPI m/m")]

    placing = events.calibrate(_reply([_row("08:30", "CPI")]),
                               requested=date(2026, 10, 14), held=held)

    assert placing == measured


def test_with_no_forexfactory_week_the_measured_shift_stands(tmp_path):
    """A journal whose calendar feed never answered has nothing to calibrate
    against, so it asks no calibration request and lists from today, placed as
    measured by hand, and the refresh's detail, which the run logs, says when
    that was."""
    conn = connect_migrated(tmp_path / "empty.db")
    nasdaq = Nasdaq(shift=MEASURED.shift)

    listed = refresh_ahead(journal_path(conn), now=THURSDAY, fetch=nasdaq)

    assert listed.placing == MEASURED
    assert set(nasdaq.asked) == _days(date(2026, 10, 16), date(2026, 11, 2))
    assert ("2026-10-15", "08:30", "USD", "PPI") in _listed(conn)
    assert Refreshed(0, None, listed).detail.endswith(
        "date shift -1, clock UTC-4 as measured on 2026-10-15")


# ------------------------------------------------------------ the overlap rule


def test_forexfactory_takes_a_week_over_even_when_nasdaq_is_down(
        conn, tmp_path):
    """Once ForexFactory serves the week of Sun 18, its rows are the week's only
    rows. The Nasdaq rows go first and are committed, so an unreachable Nasdaq
    cannot leave Thursday's claims listed twice, read through a connection of its
    own as the page's next load would."""
    refresh_ahead(journal_path(conn), now=THURSDAY, fetch=Nasdaq())
    store_events(conn, parse_events(FF_NEXT))
    conn.commit()
    with pytest.raises(FetchError):
        refresh_ahead(journal_path(conn), now=MONDAY, fetch=Nasdaq(down=True))

    seen = connect(tmp_path / "ahead.db")
    assert _listed(seen) == {row for row in LISTED if row[0] > "2026-10-24"}, (
        "a week ForexFactory serves kept Nasdaq's rows, or a later week lost its own")
    week = market_data(seen, now=MONDAY)
    claims = [e for e in week["events"] if "Claims" in e["title"]]
    assert [e["day"] for e in claims] == ["2026-10-22"], "Nasdaq's listing of the claims stayed"
    assert [d["day"] for d in week["week"] if d["ahead"]] == ["2026-10-25"], (
        "only the Sunday that starts ForexFactory's next week is still ahead")


def test_nasdaq_fills_only_the_days_forexfactory_has_not_served(conn):
    """With the week of Sun 18 served, Monday's refresh asks for Sun 25 Oct to
    Sun 8 Nov and nothing inside the served week."""
    store_events(conn, parse_events(FF_NEXT))
    conn.commit()
    nasdaq = Nasdaq()

    listed = refresh_ahead(journal_path(conn), now=MONDAY, fetch=nasdaq)

    assert nasdaq.asked[0] == date(2026, 10, 21), "the newest served Wednesday"
    assert set(nasdaq.asked[1:]) == _days(date(2026, 10, 26), date(2026, 11, 9))
    assert listed.days == 15


def test_the_listing_ends_where_nasdaqs_reach_does(conn):
    """Nasdaq answers "No record found" for a day past its listing's reach, which
    a Monday's refresh can ask for. The days before it are listed, the FOMC among
    them, and the refresh does not fail on the tail."""

    listed = refresh_ahead(journal_path(conn), now=THURSDAY,
                           fetch=Nasdaq(reach=date(2026, 10, 30)))

    assert listed.days == 12, "18 to 29 Oct, asked for as 19 to 30"
    assert _listed(conn) == LISTED


def test_a_refresh_replaces_each_days_listing_whole(conn):
    """Twice is the same as once, and a release Nasdaq moves to 10:30 is held
    at 10:30 only, where an upsert keyed on the time would keep both."""
    nasdaq = Nasdaq()
    refresh_ahead(journal_path(conn), now=THURSDAY, fetch=nasdaq)
    refresh_ahead(journal_path(conn), now=THURSDAY, fetch=nasdaq)
    assert _listed(conn) == LISTED

    moved = dict(TRUTH)
    moved[date(2026, 10, 23)] = [_row("10:30", "Michigan Consumer Sentiment")]
    refresh_ahead(journal_path(conn), now=THURSDAY, fetch=Nasdaq(truth=moved))

    michigan = {row for row in _listed(conn) if "Michigan" in row[3]}
    assert michigan == {("2026-10-23", "10:30", "USD", "Michigan Consumer Sentiment")}


# -------------------------------------------------------------- failing safely


class _Body(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def _raises(exc):
    def urlopen(*_a, **_k):
        raise exc
    return urlopen


@pytest.mark.parametrize("failure", [
    "http-503", "url-error", "timeout", "not-json", "rcode-400", "no-data",
])
def test_every_way_a_request_fails_is_an_event_fetch_error(conn, monkeypatch, failure):
    """Each is what Nasdaq or the link really does: an HTTP error, no route, a
    stall, an HTML error page, and HTTP 200 carrying a refusal in `rCode` or no
    data at all. The listing already held stands through every one."""
    refresh_ahead(journal_path(conn), now=THURSDAY, fetch=Nasdaq())
    urlopen = {
        "http-503": _raises(urllib.error.HTTPError("u", 503, "Unavailable", {}, None)),
        "url-error": _raises(urllib.error.URLError("no route")),
        "timeout": _raises(TimeoutError("timed out")),
        "not-json": lambda *_a, **_k: _Body(b"<html>maintenance</html>"),
        "rcode-400": lambda *_a, **_k: _Body(json.dumps(_reply([], 400)).encode()),
        "no-data": lambda *_a, **_k: _Body(
            json.dumps({"data": None, "status": {"rCode": 200}}).encode()),
    }[failure]
    monkeypatch.setattr(net.urllib.request, "urlopen", urlopen)

    with pytest.raises(FetchError):
        refresh_ahead(journal_path(conn), now=THURSDAY, fetch=fetch_calendar_day)
    assert _listed(conn) == LISTED


def test_one_day_failing_after_calibration_writes_no_day(conn):
    """Calibration answered and every day but one did. No day is replaced, not
    even those that answered, so the listing never mixes two refreshes."""
    refresh_ahead(journal_path(conn), now=THURSDAY, fetch=Nasdaq())
    emptied = {day: rows for day, rows in TRUTH.items() if day < date(2026, 10, 18)}

    with pytest.raises(FetchError):
        refresh_ahead(journal_path(conn), now=THURSDAY,
                      fetch=Nasdaq(truth=emptied, fail_on=date(2026, 10, 24)))
    assert _listed(conn) == LISTED


def test_forexfactorys_week_is_named_where_it_fails_as_its_siblings_are(monkeypatch):
    """Every feed's failure starts with the feed's name, which the page prints
    after "Calendar refresh failed:", so ForexFactory's is a name as Nasdaq's
    is, not a sentence carrying the URL."""
    from optjournal.feeds import fetch_calendar_week

    monkeypatch.setattr(net.urllib.request, "urlopen", _raises(
        urllib.error.HTTPError("u", 500, "Internal Server Error", {}, None)))
    with pytest.raises(FetchError) as caught:
        fetch_calendar_week()
    assert str(caught.value) == "ForexFactory's week: HTTP 500"


def _outage():
    raise FetchError("ForexFactory's week: HTTP 500", status=500)


def _throttled():
    raise RateLimited("ForexFactory's week: HTTP 429", status=429, retry_after="92")


def test_a_calendar_refresh_counts_the_releases_the_table_holds_once(conn, tmp_path, clock):
    """A release the week sends twice has one id, so the table holds it once. A
    refresh reports one count, the releases it stored, and the run says it once."""
    from optjournal.events import FOREXFACTORY
    from optjournal.runner import run_job

    week = [*FF_WEEK, dict(FF_WEEK[0])]
    ctx = jobs.Context(Home(tmp_path / "ahead.db", tmp_path), feeds=replace(
        Feeds.offline(), calendar_week=lambda: week, calendar_day=Nasdaq()))
    clock["t"] = THURSDAY
    outcome = run_job(jobs.job_by_name("market"), ctx=ctx)
    [held] = conn.execute("SELECT COUNT(*) FROM market_events WHERE source = ?",
                          (FOREXFACTORY,)).fetchone()
    assert (outcome.value.stored, held) == (len(FF_WEEK), len(FF_WEEK)), (outcome, held)
    assert outcome.detail.startswith(f"Calendar refreshed: {held} events stored. "), (
        outcome.detail)


@pytest.mark.parametrize(("feed", "nasdaq", "status", "cause", "says"), [
    (lambda: FF_WEEK, Nasdaq(down=True), "ok", "warnings", "The days ahead were not refreshed"),
    (_outage, Nasdaq(), "failed", "feed", "HTTP 500. 5 events listed ahead."),
    (_throttled, Nasdaq(), "nothing", "rate_limited", "rate limiting; retry in 92s"),
], ids=["nasdaq-down", "forexfactory-down", "forexfactory-throttled"])
def test_the_market_job_is_judged_on_forexfactory_and_lists_ahead_anyway(
        conn, tmp_path, clock, feed, nasdaq, status, cause, says):
    """ForexFactory's week is the history, so it alone is the run's cause and
    decides the status. A back-off stays `nothing` though the days ahead were
    rewritten. Nasdaq down is the run's warning, named in the detail, and an outage
    or a back-off at ForexFactory still lists the days ahead, which is when they
    are most worth having."""
    from optjournal.runner import run_job

    ctx = jobs.Context(Home(tmp_path / "ahead.db", tmp_path), feeds=replace(
        Feeds.offline(), calendar_week=feed, calendar_day=nasdaq))
    clock["t"] = THURSDAY

    outcome = run_job(jobs.job_by_name("market"), ctx=ctx)

    assert (outcome.status, outcome.cause) == (status, cause)
    assert says in outcome.detail
    assert _listed(conn) == (set() if nasdaq.down else LISTED)


def test_the_cli_fetch_lists_ahead_and_keeps_its_exit_code(conn, tmp_path, monkeypatch,
                                                          clock):
    """`optjournal market --fetch` is what a scheduled caller runs, so
    ForexFactory's back-off is still exit 4, and the days ahead are listed all
    the same."""
    from optjournal import cli

    db = tmp_path / "ahead.db"
    monkeypatch.setattr(cli, "Context", partial(jobs.Context, feeds=replace(
        Feeds.offline(), calendar_week=_throttled, calendar_day=Nasdaq())))
    clock["t"] = THURSDAY

    assert cli.main(["market", "--fetch", "--db", str(db),
                     "--archive", str(tmp_path / "raw")]) == cli.EXIT_THROTTLED
    assert _listed(conn) == LISTED
    run = conn.execute("SELECT status, detail FROM job_runs WHERE job = 'market'"
                       " ORDER BY id DESC").fetchone()
    assert run["status"] == "nothing" and "5 events listed ahead" in run["detail"]


# -------------------------------------------------------- reading Nasdaq's rows


def test_the_default_filter_keeps_the_releases_that_move_a_us_book():
    """Nasdaq grades nothing, and the Market tab opens on High and Medium. The
    titles are Nasdaq's own, captured; the variants it lists beside each
    headline stay Low, so the default view is the prints and not their parts."""
    shown = ["CPI", "Core CPI", "PPI", "Core PPI", "Nonfarm Payrolls",
             "Unemployment Rate", "Average Hourly Earnings", "Core PCE Price Index",
             "PCE price index", "GDP", "Retail Sales", "Core Retail Sales",
             "ISM Manufacturing PMI", "ISM Non-Manufacturing PMI",
             "Fed Interest Rate Decision", "FOMC Statement", "FOMC Press Conference",
             "Fed Chair Warsh Speaks", "Initial Jobless Claims", "JOLTS Job Openings",
             "Michigan Consumer Sentiment", "Philadelphia Fed Manufacturing Index"]
    hidden = ["CPI Index, n.s.a.", "Core CPI Index", "Cleveland CPI",
              "Philly Fed CAPEX Index", "Private Nonfarm Payrolls",
              "U6 Unemployment Rate", "Atlanta Fed GDPNow", "GDP Sales",
              "Retail Sales Ex Gas/Autos", "ISM Manufacturing Employment",
              "Interest Rate Projection - Current", "3-Month Bill Auction",
              "Fed Waller Speaks", "Natural Gas Storage"]
    reply = _reply([_row("08:30", name) for name in shown + hidden])

    events = parse_day(reply, day=date(2026, 10, 14), requested=date(2026, 10, 15),
                       clock=MEASURED.clock)

    kept = [e.title for e in events
            if e.country in DEFAULT_COUNTRIES and e.impact in DEFAULT_IMPACTS]
    assert sorted(kept) == sorted(shown)


def test_a_reply_is_filed_the_way_forexfactory_files_its_own():
    """Countries become ForexFactory's currencies, and one it does not cover is
    dropped. A blank is no figure, a holiday is a Holiday, a euro member's
    release is named for its country, and Nasdaq's month-on-month and
    year-on-year prints under one title are two rows rather than one."""
    reply = _reply([
        _row("08:30", "Core CPI", consensus="0.2%"),
        _row("08:30", "Core CPI", consensus="2.5%"),
        _row("05:00", "ZEW Economic Sentiment", country="Germany"),
        _row("02:00", "German CPI", country="Germany"),
        _row("All Day", "China - National Day", country="China"),
        _row("All Day", "Hong Kong - National Day", country="Hong Kong"),
    ])

    events = parse_day(reply, day=date(2026, 10, 14), requested=date(2026, 10, 15),
                       clock=MEASURED.clock)

    assert [(e.country, e.title, e.impact) for e in events] == [
        ("CNY", "China - National Day", "Holiday"),
        ("EUR", "German CPI", "Low"),
        ("EUR", "German ZEW Economic Sentiment", "Low"),
        ("USD", "Core CPI", "High"),
        ("USD", "Core CPI", "High"),
    ]
    assert len({e.event_id for e in events}) == 5
    core = [e for e in events if e.title == "Core CPI"]
    assert [(e.forecast, e.previous) for e in core] == [("0.2%", None), ("2.5%", None)]
    assert datetime.fromtimestamp(events[0].starts_at, MARKET_TZ).strftime("%H:%M") == "00:00"
    assert events[0].raw["requested"] == "2026-10-15"


@pytest.mark.parametrize("gmt", ["Tentative", "24:00"])
def test_a_time_it_cannot_read_raises_rather_than_dropping_the_row(gmt):
    with pytest.raises(Malformed, match="unreadable time"):
        parse_day(_reply([_row(gmt, "CPI")]), day=date(2026, 10, 14),
                  requested=date(2026, 10, 15), clock=MEASURED.clock)


# -------------------------------------------------------- what the page reads


def test_next_week_is_its_own_page_of_the_calendar(conn):
    """`week=1` is Mon 19 to Sun 25, named on the stepper and in a link by the
    payload, with its own vocabulary and counts, and every day of it is marked as
    listed ahead, the quiet ones too, because ForexFactory has served none of it.
    `week=2` reaches the FOMC decision on Wed 28. The 18th starts ForexFactory's
    next week, so it is the one day marked on this week's page."""
    refresh_ahead(journal_path(conn), now=THURSDAY, fetch=Nasdaq())

    nxt = market_data(conn, now=THURSDAY, week=1)
    assert (nxt["label"], nxt["key"]) == ("Next week", "next")
    assert (nxt["from_day"], nxt["to_day"]) == ("2026-10-19", "2026-10-25")
    assert all(d["ahead"] for d in nxt["week"])
    assert not any(d["today"] for d in nxt["week"])
    assert [(e["day"], e["title"]) for e in nxt["events"]] == [
        ("2026-10-20", "NAHB Housing Market Index"),
        ("2026-10-22", "Initial Jobless Claims"),
        ("2026-10-23", "Michigan Consumer Sentiment"),
    ]
    assert nxt["default_events"] == 2, "claims and Michigan, graded Medium"
    assert [f["value"] for f in nxt["countries"]] == ["All", "USD"]
    assert nxt["ahead_source"] == NASDAQ

    after = market_data(conn, now=THURSDAY, week=2)
    assert (after["label"], after["key"]) == ("Week after next", "after-next")
    assert (after["from_day"], after["to_day"]) == ("2026-10-26", "2026-11-01")
    assert [(e["day"], e["title"], e["impact"]) for e in after["events"]] == [
        ("2026-10-28", "Fed Interest Rate Decision", "High")]

    this = market_data(conn, now=THURSDAY)
    assert (this["label"], this["key"]) == ("This week", "")
    assert [d["day"] for d in this["week"] if d["ahead"]] == ["2026-10-18"]
    assert NASDAQ in this["attribution"], "the week's Nasdaq rows are not attributed"


def test_an_untimed_monday_release_is_counted_on_its_own_week_only(conn):
    """A holiday is filed at 00:00, the instant one Market week ends and the next
    begins. New Zealand's Labour Day on Mon 26 is next week's row, and this
    week's chips, totals and hidden count must not include it."""
    store_events(conn, parse_events(FF_NEXT))
    conn.commit()
    truth = dict(TRUTH)
    truth[date(2026, 10, 26)] = [
        _row("All Day", "New Zealand - Labour Day", country="New Zealand")]
    refresh_ahead(journal_path(conn), now=MONDAY, fetch=Nasdaq(truth=truth))

    this, nxt = (market_data(conn, now=MONDAY, week=w) for w in (0, 1))

    assert "NZD" not in {f["value"] for f in this["countries"]}
    assert all(e["day"] <= this["to_day"] for e in this["events"])
    assert [(e["day"], e["impact"]) for e in nxt["events"] if e["country"] == "NZD"] == [
        ("2026-10-26", "Holiday")]


def test_the_0dte_chips_read_mondays_listing_on_a_friday_evening(
        conn, tmp_path, clock):
    """After Friday's settle the calculator is drawn for Monday, a day
    ForexFactory has not served. Its chips are Nasdaq's rows, and the payload
    and the chip's own title say so, because their grade is then this journal's."""
    truth = dict(TRUTH)
    truth[date(2026, 10, 19)] = [_row("10:00", "ISM Manufacturing PMI")]
    refresh_ahead(journal_path(conn), now=THURSDAY, fetch=Nasdaq(truth=truth))
    evening = clock["t"] = datetime(2026, 10, 16, 21, 30, tzinfo=UTC)
    for symbol, close in (("^GSPC", 6600.0), ("^VIX", 17.0)):
        upsert_bars(conn, conid=symbol, symbol=symbol, bar_size="1d", source="yahoo",
                    bars=[Bar(ts=int(datetime(2026, 10, 16, 16, tzinfo=MARKET_TZ)
                                     .timestamp()), open=close, close=close)])
    conn.commit()                       # the page below reads on its own connection

    ctx = odte_context_data(conn, now=evening)

    assert ctx is not None and ctx["today"] == "2026-10-19"
    assert [e["title"] for e in ctx["events_today"]] == ["ISM Manufacturing PMI"]
    assert (ctx["events_ahead"], ctx["events_stored"]) == (True, True)
    friday = odte_context_data(conn, now=datetime(2026, 10, 16, 14, 0, tzinfo=UTC))
    assert friday is not None and friday["today"] == "2026-10-16"
    assert friday["events_ahead"] is False, "Friday is in the week ForexFactory served"
    _text, markup = _render(tmp_path / "ahead.db", tmp_path, clock, "#tab=odte",
                            now=evening)
    assert "Listed ahead of the feed, so the journal grades it" in markup


@pytest.mark.parametrize(("feed", "nasdaq", "tone", "said"), [
    (lambda: FF_WEEK, Nasdaq(), "ok", "5 events listed ahead."),
    (lambda: FF_WEEK, Nasdaq(down=True), "warn",
     "The days ahead were not refreshed, so the earlier listing stands"),
    (_throttled, Nasdaq(), "warn", "Nothing is lost, the same week is served later. "
                                   "5 events listed ahead."),
], ids=["both", "nasdaq-down", "forexfactory-throttled"])
def test_refresh_on_the_page_lists_the_days_ahead_too(
        conn, tmp_path, clock, feed, nasdaq, tone, said):
    """The Market tab's Refresh is the job's refresh, so pressing it on next week
    refreshes next week even while ForexFactory is backing off, and every answer
    says what happened to the days ahead."""
    from optjournal import web

    clock["t"] = THURSDAY
    feeds = replace(Feeds.offline(), calendar_week=feed, calendar_day=nasdaq)
    with web.serve_ephemeral(db_path=tmp_path / "ahead.db", archive_dir=tmp_path,
                             feeds=feeds) as base:
        request = urllib.request.Request(
            f"{base}/api/jobs/run", method="POST", data=json.dumps({"job": "market"}).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=10) as response:
            status, reply = response.status, json.loads(response.read())

    assert (status, reply["tone"]) == (200, tone), reply
    assert said in reply["message"], reply
    assert _listed(conn) == (set() if nasdaq.down else LISTED)


def _render(db, tmp_path, clock, fragment: str,
            now: datetime = THURSDAY) -> tuple[str, str]:
    """The page at `fragment`, executed in a browser, served at `now`."""
    from optjournal import web

    clock["t"] = now
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
        shown = render(f"{base}/{fragment}")
    return " ".join(shown.text.split()), shown.markup


def test_the_market_tab_opens_on_next_week_from_its_link(conn, tmp_path, clock):
    """`#tab=market&week=next` over ForexFactory's week and Nasdaq's listing of the
    next, executed in a browser: the stepper names the week in the page's date
    style, its seven days are dashed, the open day is a listed one and says whose
    listing and whose grades these are, and its rows are on screen. This week's
    attribution names the listed days only, and the week after next reaches the
    FOMC with its step forward closed."""
    refresh_ahead(journal_path(conn), now=THURSDAY, fetch=Nasdaq())

    text, markup = _render(tmp_path / "ahead.db", tmp_path, clock,
                           "#tab=market&week=next")

    assert "Next week · 19 Oct to 25 Oct" in text
    assert markup.count("mkahead") == 7, "every day of next week is listed ahead"
    assert "22 Oct" in text and "Initial Jobless Claims" in text
    assert ("Listed ahead by nasdaq, since forexfactory has not published this day "
            "yet. Nothing on it is released yet.") in text
    assert ("every day here is listed ahead by nasdaq, as forexfactory has not "
            "published these days yet, and impact is this journal's grade") in text

    text, _markup = _render(tmp_path / "ahead.db", tmp_path, clock, "#tab=market")
    assert "This week · 12 Oct to 18 Oct" in text
    assert ("impact is forexfactory's assessment, not this journal's, except rows "
            "nasdaq lists for days forexfactory has not published yet") in text

    text, _markup = _render(tmp_path / "ahead.db", tmp_path, clock,
                            "#tab=market&week=after-next")
    assert "Week after next · 26 Oct to 1 Nov" in text
    assert "28 Oct" in text and "Fed Interest Rate Decision" in text
    assert re.search(r'data-mkweek="3"[^>]*\bdisabled\b', _markup), (
        "the last week's step forward is open")


def test_the_market_tabs_default_view_is_the_rows_its_label_counts(tmp_path, clock):
    """`Default (N)` counts the rows the server's default filter passes, and the
    page at its default shows exactly those rows. A week of EUR releases has none,
    so the default shows nothing and says what the filter hides, rather than
    every row. No currency chip is a default here, and an axis with none chosen
    filters nothing out."""
    db = tmp_path / "eur.db"
    conn = connect_migrated(db)
    store_events(conn, parse_events([
        _ff("2026-10-14T04:00:00", "EUR", "High", "German Prelim CPI m/m"),
        _ff("2026-10-15T05:00:00", "EUR", "Low", "Italian Trade Balance")]))
    conn.commit()

    text, _markup = _render(db, tmp_path, clock, "#tab=market")

    assert "Default (0)" in text
    assert "No events match this filter. 2 of 2 stored events hidden by the filter" in text
    assert "German Prelim CPI" not in text


def test_the_page_dates_its_days_by_the_servers_year_not_the_browsers(tmp_path, clock):
    """Served at a frozen clock in a year the browser is not in, the Market week
    reads as any week of the year it falls in. The year is elided by the server's
    today, which the payload carries, rather than by the browser's own clock."""
    db = tmp_path / "bare.db"
    connect_migrated(db)

    text, _markup = _render(db, tmp_path, clock, "#tab=market",
                            now=datetime(2020, 10, 15, 15, 0, tzinfo=UTC))

    assert "This week · 12 Oct to 18 Oct" in text


def test_a_listed_day_that_is_today_does_not_claim_nothing_is_out(
        tmp_path, clock):
    """With no ForexFactory week stored, today is a listed day too, and by the
    afternoon some of its rows are out. The note keeps its provenance and drops
    "nothing is released yet", which only a day still to come can say."""
    db = tmp_path / "bare.db"
    refresh_ahead(journal_path(connect_migrated(db)), now=THURSDAY, fetch=Nasdaq())

    text, _markup = _render(db, tmp_path, clock, "#tab=market")

    assert "This week · 12 Oct to 18 Oct" in text
    assert "15 Oct" in text and "PPI" in text
    assert "Listed ahead by nasdaq, since forexfactory has not published this day yet" in text
    assert "Nothing on it is released yet" not in text
