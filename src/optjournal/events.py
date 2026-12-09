"""The economic calendar: ForexFactory's week, the days after it from Nasdaq, the
refresh both feeds run through, every query of `market_events`, and the two rules
a release is ranked by, both sent with it: its grade on the feed's scale and the
journal's 0DTE tier (see `tier`).

Two feeds and no Protocol. ForexFactory's week is the history; Nasdaq's listing is
a stand-in that fills the days after that week and gives way when ForexFactory
serves them. So they share the model (`MarketEvent`), the writer they store their
rows through (`replace_span`) and the table rather than a Protocol with a
registry, which would pretend they were alike. The `(source, event_id)` primary
key keeps their rows apart in one table.

FOREXFACTORY publishes a keyless weekly JSON at
`nfs.faireconomy.media/ff_calendar_thisweek.json`: a flat list of
`{title, country, date, impact, forecast, previous}`, ISO dates carrying an
offset. Fetched through the server's `feeds.Feeds` like every other feed.

ONE WEEK ONLY, verified rather than assumed: `ff_calendar_nextweek`,
`_thismonth` and `_lastweek` all 404. Two consequences.

* No forward view beyond the current week, so a "next FOMC in 12 days" card
  cannot be built from this feed. Nasdaq lists the days after it until this feed
  serves them.
* The TABLE is the history. Rows persist rather than being replaced per fetch, so
  weekly fetches accumulate a past calendar the feed itself will not serve. That
  is why `store_events` replaces only the span the batch covers.

WHAT IS NOT OURS TO JUDGE. `impact` is the feed's assessment of importance. It is
stored verbatim and attributed to the feed when displayed. An unrecognised value
RAISES rather than being bucketed as Low: a silently downgraded event is
well-formed and wrong.

NASDAQ's keyless `api.nasdaq.com/api/calendar/economicevents?date=YYYY-MM-DD`,
the provider `earnings` already reads, lists weeks ahead.

ONE RULE FOR OVERLAP. A week that holds any ForexFactory row shows ForexFactory's
rows only. ForexFactory's week runs Sunday to Saturday in New York, measured on
every week stored since August. So `refresh_ahead` first deletes the Nasdaq rows
in every such week, and then fetches only the days outside them. Nothing is shown
twice, and no read has to choose between two sources.

THE DATES ARE A DAY LATE AND THE CLOCK IS UTC-4, measured on 2026-10-15 against
the week ForexFactory had served: `date=D` answers with the events of D-1, and the
field Nasdaq calls `gmt` holds UTC-4 all year, which is New York time only while
New York is on daylight time. CPI (14 Oct 08:30 ET in ForexFactory) came back
under `date=2026-10-15` at "08:30" and the 28 Oct FOMC decision under
`date=2026-10-29`, while the jobless claims of 15 Jan and the productivity release
of 5 Nov, both 08:30 in New York, read "09:30". Both are bugs Nasdaq could fix.
Whether its clock stayed at UTC-4 once New York left daylight time on 1 Nov is not
known: nothing has been measured since 2026-10-15, and measuring needs the
network. So every refresh CALIBRATES rather than trusting either: it asks for the
Wednesday of the newest week ForexFactory served and counts, for each shift of
-1, 0 and +1 days and each clock of UTC-4 and UTC-5, how many rows land on the
same minute as a ForexFactory row with a matching title. Over twelve measured
days the true shift matched 7 to 46 rows and the others 0 or 1. When nothing
matches, the dates or the clock changed in a way this cannot place, and it raises
rather than filing events on the wrong day or at the wrong hour. With no
ForexFactory week stored there is nothing to calibrate against, and the
2026-10-15 reading (`MEASURED`) places the rows; the run's detail names its date.

NASDAQ GRADES NOTHING, so `grade` does, and the page says the grade is this
journal's. The patterns name Nasdaq's own titles and give each release the grade
ForexFactory gave the same release in the weeks stored since August, so the
default filter (`DEFAULT_IMPACTS`) keeps CPI, PPI, the jobs report, the FOMC,
PCE, GDP, retail sales and ISM. The 0DTE tab's tiers do not fit: they are
deliberately loose, so on Nasdaq's titles they put five "Philly Fed" sub-indexes
level with the headline "Philadelphia Fed Manufacturing Index" and every "CPI
Index, n.s.a." variant level with CPI itself.

COUNTRIES ARE ForexFactory's. Nasdaq lists twenty countries by name; the ones
ForexFactory covers map to its currency codes, so the Market tab's country filter
and the 0DTE tab's USD rule read both sources alike. The rest are dropped: a
country that vanishes the day ForexFactory takes the week over would make the
same week read two ways.
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import sqlite3
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, fields
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple, NotRequired, TypedDict

from optjournal import clock
from optjournal.clock import MARKET_TZ, et_day, midnight, stamp, today, week_start
from optjournal.db import open_journal, upsert, write
from optjournal.feeds import Feeds
from optjournal.net import FetchError, Malformed, RateLimited, nasdaq_code

#: The values stored in `market_events.source`: the calendar, and the listing
#: ahead of it.
FOREXFACTORY = "forexfactory"
NASDAQ = "nasdaq"

#: Every `impact` the feed emits, observed across a full week (99 events), and
#: the feed's importance scale: ordered by how much they move a book, which is
#: the order a reader wants the choices offered in -- sorting by count instead
#: would reshuffle the buttons as the week filled up. Checked rather than mapped:
#: see the module docstring on why an unknown value raises instead of defaulting.
#: `Holiday` sits last because it is a category rather than a grade: a closed
#: session is worth knowing about, but it is not "more than Low".
IMPACT_ORDER = ("High", "Medium", "Low", "Holiday")
HIGH, MEDIUM, LOW, HOLIDAY = IMPACT_ORDER

#: The default VIEW: what an options book actually reacts to. Measured over a
#: real stored week -- 99 events, of which 82 are Low impact and 25 are EUR rows
#: that are all Low.
#:
#: `Medium` is included and `High` alone is not enough: High-only was 4 of that
#: 99, which is too quiet to consult, and the table held 10 USD High rows against
#: 11 USD Medium, so excluding Medium would discard half the releases that move a
#: US book. `All` is a COUNTRY the feed really sends (its global rows -- OPEC
#: meetings and the like), so a USD-only default that omitted it would silently
#: drop oil from an oil-sensitive book.
#:
#: Here, not in `cli.py`, because the page and the CLI both need the same default,
#: and two copies would drift the moment one of them gained a country. Narrowing
#: the VIEW only: `store_events` keeps every country and impact the feed sends,
#: because a filter applied on the way IN cannot be undone without a refetch, and
#: the feed will not serve a past week.
DEFAULT_COUNTRIES = ("USD", "All")
DEFAULT_IMPACTS = (HIGH, MEDIUM)

#: The pages the Market tab shows, Monday-anchored from this week on: each one's
#: label, and the word a link names it by (`#week=next`). Within Nasdaq's reach,
#: which on 2026-10-15 answered `date=` up to 22 days on and "No record found"
#: past that (see `_unlisted`), so a Monday asks for 21.
WEEKS = (("This week", ""), ("Next week", "next"), ("Week after next", "after-next"))


def default_scope() -> str:
    """The default filter in words, for whoever is about to label it.

    Countries are comma-separated: space-separated, "USD All high-impact" reads as
    a currency called "USD All" rather than as two choices, and `All` really is a
    country value here (the feed's global rows) rather than a wildcard.
    """
    return (", ".join(DEFAULT_COUNTRIES) + " "
            + "/".join(impact.lower() for impact in DEFAULT_IMPACTS) + "-impact")


@dataclass(frozen=True, slots=True)
class MarketEvent:
    """One event, in the shape the journal stores.

    Frozen for the reason `NormalisedFill` is: a parser cannot hand back a
    half-built row that a later line mutates.

    `event_id` is OURS. The feed supplies no id, so it is a short hash of
    `(starts_at, country, title)` -- verified distinct across all 99 rows of a
    real week. A re-fetch corrects a revised forecast in place. A re-timed event
    gets a new id, and `store_events` drops the old one.
    """

    event_id: str
    #: Epoch seconds UTC. The feed sends an offset; the instant is what is stored,
    #: and it is shown in `clock.MARKET_TZ` like every other stamp here.
    starts_at: int
    country: str
    title: str
    impact: str
    forecast: str | None
    previous: str | None
    raw: dict


@dataclass(frozen=True, slots=True)
class StoredEvent:
    """One row of `market_events`, as `upcoming` reads it back: what the feed
    stated and which feed it was. The reply a row was parsed from and when it was
    fetched stay in the table."""

    source: str
    event_id: str
    starts_at: int
    country: str
    title: str
    impact: str
    forecast: str | None
    previous: str | None


def passes(event: StoredEvent, countries: tuple[str, ...] = DEFAULT_COUNTRIES,
           impacts: tuple[str, ...] = DEFAULT_IMPACTS) -> bool:
    """Whether a filter on the two axes shows `event`: the default one unless the
    caller names another. An empty axis filters nothing out, so "no currency
    chosen" reads as a question not yet asked rather than as an empty calendar."""
    return ((not countries or event.country in countries)
            and (not impacts or event.impact in impacts))


def impact_rank(impact: str) -> int:
    """An impact's place on the feed's scale, 1 for High: what the page draws its
    dot by."""
    return IMPACT_ORDER.index(impact) + 1


# ------------------------------------------------------------- ForexFactory's week


def _event_id(starts_at: int, country: str, title: str) -> str:
    key = f"{starts_at}|{country}|{title}"
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def parse_events(payload: object) -> list[MarketEvent]:
    """The feed's JSON as `MarketEvent`s, oldest first.

    Separate from the fetch (`feeds.fetch_calendar_week`) so the parser is
    testable against a captured response with no network -- the same split
    `marketdata.parse_chart` uses, and
    for the same reason: the parse is where drift shows up.

    Raises on a shape it does not recognise rather than skipping rows. A calendar
    missing half its events looks like a quiet week.
    """
    if not isinstance(payload, list):
        raise Malformed(
            f"expected a list of events, got {type(payload).__name__}"
        )

    events: list[MarketEvent] = []
    for row in payload:
        if not isinstance(row, dict):
            raise Malformed(f"event is not an object: {row!r}")
        missing = {"title", "country", "date", "impact"} - set(row)
        if missing:
            raise Malformed(f"event missing {sorted(missing)}: {row!r}")

        impact = str(row["impact"])
        if impact not in IMPACT_ORDER:
            raise Malformed(
                f"unknown impact {impact!r} for {row['title']!r}. The feed's "
                f"vocabulary changed; add it to IMPACT_ORDER deliberately rather than "
                f"letting an event be filed under the wrong importance."
            )

        sent = str(row["date"])
        try:
            when = datetime.fromisoformat(sent)
        except ValueError as exc:
            raise Malformed(f"unreadable date {sent!r}") from exc
        # An offset-naive stamp would be an assumption about the feed's zone, and
        # the feed has always sent one. Treat its absence as drift.
        if when.tzinfo is None:
            raise Malformed(f"date {sent!r} carries no timezone offset")

        starts_at = int(when.timestamp())
        title = str(row["title"])
        country = str(row["country"])
        events.append(MarketEvent(
            event_id=_event_id(starts_at, country, title),
            starts_at=starts_at,
            country=country,
            title=title,
            impact=impact,
            # Empty strings mean "not published", which is not the same as zero.
            forecast=str(row.get("forecast") or "") or None,
            previous=str(row.get("previous") or "") or None,
            raw=dict(row),
        ))
    events.sort(key=lambda e: (e.starts_at, e.country, e.title))
    return events


# ------------------------------------------------------------- the table


def replace_span(
    conn: sqlite3.Connection, source: str, events: list[MarketEvent],
    start: int, end: int,
) -> int:
    """Make `source`'s rows in `[start, end)` exactly `events`. Returns how many
    rows that leaves, one per id, however often the batch repeats one.

    Both feeds store their rows through it. A row the batch no longer carries
    goes, and a row it carries is rewritten whole: `forecast` and `previous` are
    revised between the announcement and the release.
    """
    fetched_at = stamp()
    conn.execute("DELETE FROM market_events WHERE source = ? AND starts_at >= ?"
                 " AND starts_at < ?", (source, start, end))
    for e in events:
        row = {"source": source, "event_id": e.event_id, "starts_at": e.starts_at,
               "country": e.country, "title": e.title, "impact": e.impact,
               "forecast": e.forecast, "previous": e.previous,
               "raw": json.dumps(e.raw, sort_keys=True), "fetched_at": fetched_at}
        upsert(conn, "market_events", row, key=("source", "event_id"),
               update=[c for c in row if c not in ("source", "event_id")])
    return len({e.event_id for e in events})


def store_events(conn: sqlite3.Connection, events: list[MarketEvent]) -> int:
    """Write ForexFactory's week. Returns how many rows it holds (`replace_span`).

    Only the span from the batch's first event to its last is replaced, never
    the week or the table: the feed serves one week, so anything wider would
    throw away every past event the journal has accumulated -- which is the only
    place that history exists. Inside the span the batch is the truth: the feed
    re-times a released event to the minute (one morning's fetches put "ADP Weekly
    Employment Change" at 08:14, 08:15 and 08:16), and its id hashes the instant,
    so a row kept from an earlier fetch would stand beside its re-timed copy.
    """
    if not events:
        return 0
    return replace_span(conn, FOREXFACTORY, events, min(e.starts_at for e in events),
                        max(e.starts_at for e in events) + 1)


def upcoming(
    conn: sqlite3.Connection,
    *,
    start: int,
    end: int,
    countries: tuple[str, ...] = (),
    impacts: tuple[str, ...] = (),
) -> list[StoredEvent]:
    """Stored events in `[start, end)` that `passes` the filter, oldest first.

    Half-open, so a window ending at a midnight leaves that midnight's events to
    the next window. Closed, an untimed release (a holiday, stamped 00:00) on the
    Monday after a Market week would count on both weeks' pages.

    Filtering is the caller's to state rather than this function's to assume: the
    Market tab defaults to `DEFAULT_COUNTRIES` / `DEFAULT_IMPACTS`, but the table
    holds ten countries and a reader may want any slice of them. An empty filter
    means no filter.
    """
    rows = conn.execute(
        f"SELECT {', '.join(f.name for f in fields(StoredEvent))} FROM market_events"
        " WHERE starts_at >= ? AND starts_at < ? ORDER BY starts_at, country, title",
        (start, end))
    return [event for event in (StoredEvent(*row) for row in rows)
            if passes(event, countries, impacts)]


def week_days(day: date, week: int) -> list[date]:
    """The seven days of the Market tab's page `week` (an index into `WEEKS`)
    when `day` is today, from its Monday."""
    monday = week_start(day) + timedelta(days=7 * week)
    return [monday + timedelta(days=n) for n in range(7)]


def week_of(day: date) -> date:
    """The Sunday that starts ForexFactory's week holding `day`."""
    return day - timedelta(days=(day.weekday() + 1) % 7)


def covered_weeks(conn: sqlite3.Connection) -> set[date]:
    """The Sundays of every week ForexFactory has served at least one row in."""
    rows = conn.execute(
        "SELECT starts_at FROM market_events WHERE source = ?", (FOREXFACTORY,))
    return {week_of(date.fromisoformat(et_day(row[0]))) for row in rows}


def is_listed_ahead(day: date, covered: set[date]) -> bool:
    """Whether `day`'s calendar is Nasdaq's listing ahead, a quiet day included:
    ForexFactory has served no row of its week (`covered`, from `covered_weeks`)."""
    return week_of(day) not in covered


# ------------------------------------------------------------- Nasdaq's listing ahead


class Placing(NamedTuple):
    """Where a reply's rows go: the day they describe, relative to the `date`
    asked for, and the UTC offset in hours of the clock their times are on."""

    shift: int
    clock: int
    #: The day it was measured by hand; None for a placing `calibrate` found.
    measured: date | None = None


#: Stands when there is no ForexFactory week to calibrate against, and wins
#: `calibrate`'s ties.
MEASURED = Placing(shift=-1, clock=-4, measured=date(2026, 10, 15))
_PLACINGS = tuple(Placing(shift, clock) for shift in (-1, 0, 1) for clock in (-4, -5))

_PARALLEL = 8

#: Nasdaq's country -> ForexFactory's currency, and the adjective ForexFactory
#: puts before a euro member's release ("German Prelim CPI m/m").
_COUNTRIES = {
    "United States": ("USD", ""),
    "Euro Zone": ("EUR", ""),
    "Germany": ("EUR", "German"),
    "France": ("EUR", "French"),
    "Italy": ("EUR", "Italian"),
    "Spain": ("EUR", "Spanish"),
    "United Kingdom": ("GBP", ""),
    "Japan": ("JPY", ""),
    "Australia": ("AUD", ""),
    "New Zealand": ("NZD", ""),
    "Canada": ("CAD", ""),
    "Switzerland": ("CHF", ""),
    "China": ("CNY", ""),
}

#: Matched on Nasdaq's titles as sent, anchored so the variants it lists beside a
#: headline ("Core CPI Index", "Cleveland CPI", "Philly Fed CAPEX Index") stay Low.
_HIGH = re.compile("|".join([
    r"^(core )?(cpi|ppi|pce price index|retail sales)$",
    r"^nonfarm payrolls$", r"^unemployment rate$", r"^average hourly earnings$",
    r"^gdp$", r"^ism manufacturing pmi$", r"interest rate decision$",
    r"^fomc (statement|press conference|economic projections|meeting minutes)$",
    r"^fed chair \w+ speaks$",
]), re.I)
_MEDIUM = re.compile("|".join([
    r"^initial jobless claims$", r"^adp nonfarm employment change$",
    r"^ism (non-manufacturing|services) pmi$", r"^ism manufacturing prices$",
    r"^jolts job openings$", r"^cb consumer confidence$",
    r"^michigan (consumer sentiment|\d-year inflation expectations)$",
    r"^philadelphia fed manufacturing index$", r"^gdp price index$",
    r"president trump speaks$",
]), re.I)

_CLOCK = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
#: Nasdaq's two untimed spellings: a market holiday, and a release with no hour.
_UNTIMED = ("All Day", "24H")


def grade(title: str) -> str:
    """This journal's grade for one of Nasdaq's titles, on the feed's scale:
    High, Medium or Low."""
    if _HIGH.search(title):
        return HIGH
    return MEDIUM if _MEDIUM.search(title) else LOW


def _on_clock(day: date, hh: int, mm: int, clock: int) -> int:
    zone = timezone(timedelta(hours=clock))
    return int(datetime(day.year, day.month, day.day, hh, mm, tzinfo=zone).timestamp())


def _rows(payload: object, requested: date) -> list[dict]:
    """A reply's rows, or a refusal: Nasdaq's own code decides (`net.nasdaq_code`)."""
    if not isinstance(payload, dict):
        raise Malformed(f"Nasdaq's calendar for {requested} was not an object")
    if (code := nasdaq_code(payload)) != "200":
        raise FetchError(f"Nasdaq's calendar for {requested} answered rCode {code}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise Malformed(f"Nasdaq's calendar for {requested} carried no data")
    rows = data.get("rows")
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise Malformed(f"Nasdaq's calendar rows for {requested} were not a list")
    for row in rows:
        if not isinstance(row, dict) or {"gmt", "country", "eventName"} - set(row):
            raise Malformed(f"Nasdaq calendar row not understood: {row!r}")
    return rows


def _unlisted(payload: object) -> bool:
    """Whether a reply is Nasdaq's "No record found": code 1002 and no data, its
    answer for a day past the reach of its listing."""
    if not isinstance(payload, dict) or payload.get("data") is not None:
        return False
    status = payload.get("status")
    notes = status.get("bCodeMessage") if isinstance(status, dict) else None
    return any(isinstance(n, dict) and n.get("code") == 1002 for n in notes or ())


def _text(value: object) -> str | None:
    """Nasdaq's figure, or None for the `&nbsp;` and blank it sends for "none"."""
    text = html.unescape(str(value or "")).strip()
    return text or None


def parse_day(
    payload: object, *, day: date, requested: date, clock: int,
) -> list[MarketEvent]:
    """One reply's rows as events on `day`, their times read on `clock`.

    `requested` is the `date` asked for, kept in `raw` so a stored row says which
    reply it came from. Raises on a shape or a time it does not recognise, like
    `parse_events`: a day missing half its rows looks like a quiet day.
    """
    events: list[MarketEvent] = []
    seen: dict[tuple[int, str, str], int] = {}
    for row in _rows(payload, requested):
        country = str(row["country"])
        if country not in _COUNTRIES:
            continue
        currency, adjective = _COUNTRIES[country]
        name = _text(row["eventName"]) or ""
        gmt = str(row["gmt"]).strip()
        hour = _CLOCK.fullmatch(gmt)
        if hour is None and gmt not in _UNTIMED:
            raise Malformed(f"unreadable time {gmt!r} for {name!r}")
        # Untimed is the day itself, at New York midnight as ForexFactory files
        # a holiday, not midnight on Nasdaq's clock, which is 23:00 in winter.
        starts_at = (_on_clock(day, int(hour[1]), int(hour[2]), clock) if hour
                     else midnight(day))
        # Nasdaq lists a month-on-month and a year-on-year print under one title
        # ("Core CPI" twice), so the occurrence is part of the identity.
        key = (starts_at, country, name)
        seen[key] = seen.get(key, 0) + 1
        ident = f"{starts_at}|{country}|{name}|{seen[key]}"
        holiday = gmt == "All Day" and name.startswith(f"{country} - ")
        events.append(MarketEvent(
            event_id=hashlib.sha256(ident.encode()).hexdigest()[:16],
            starts_at=starts_at,
            country=currency,
            title=(f"{adjective} {name}" if adjective and adjective not in name
                   and country not in name else name),
            impact=HOLIDAY if holiday else grade(name),
            forecast=_text(row.get("consensus")),
            previous=_text(row.get("previous")),
            raw={**row, "requested": requested.isoformat()},
        ))
    events.sort(key=lambda e: (e.starts_at, e.country, e.title))
    return events


def _words(title: str) -> frozenset[str]:
    # One-letter words go: they are the "m/m" and "y/y" ForexFactory appends.
    return frozenset(w for w in re.findall(r"[a-z0-9]+", title.lower()) if len(w) > 1)


def _same(ours: str, theirs: str) -> bool:
    a, b = _words(ours), _words(theirs)
    return bool(a and b) and (a <= b or b <= a or 2 * len(a & b) >= len(a | b))


def calibrate(
    payload: object, *, requested: date, held: Iterable[tuple[int, str, str]],
) -> Placing:
    """Where a reply for `requested` belongs: which day, on which clock.

    `held` is ForexFactory's `(starts_at, country, title)` rows over the days
    either side of `requested`. A placing scores one for each row it puts on the
    minute of a ForexFactory row with the same currency and a matching title.
    Ties go to `MEASURED`. Raises when no placing puts a single row there.
    """
    at: dict[tuple[int, str], list[str]] = {}
    for starts_at, country, title in held:
        at.setdefault((starts_at, country), []).append(title)
    counts = {
        placing: sum(
            1 for event in parse_day(payload, day=requested + timedelta(days=placing.shift),
                                     requested=requested, clock=placing.clock)
            if any(_same(event.title, title)
                   for title in at.get((event.starts_at, event.country), ())))
        for placing in _PLACINGS
    }
    best = max(_PLACINGS, key=lambda placing: (counts[placing], placing[:2] == MEASURED[:2]))
    if not counts[best]:
        raise Malformed(
            f"Nasdaq's calendar for {requested} lines up with none of "
            f"ForexFactory's events either side of it, so its dates cannot be placed")
    return best


@dataclass(frozen=True, slots=True)
class Ahead:
    """What one refresh wrote, for the job's detail line."""

    stored: int
    days: int
    #: The calibrated placing, so a fix on Nasdaq's side shows up here, or
    #: `MEASURED` when there was nothing to calibrate against.
    placing: Placing


def refresh_ahead(db_path: Path, *, now: datetime,
                  fetch: Callable[[date], object]) -> Ahead:
    """Replace the Nasdaq rows on every day the Market tab shows and ForexFactory
    does not cover, from today on, each day's listing asked of `fetch`
    (`feeds.Feeds.calendar_day`).

    The rows ForexFactory now covers are deleted FIRST, in a unit of their own, so
    they go even when Nasdaq cannot be reached. Then one request to calibrate and
    one per day, and the fetched days' rows are replaced whole: a listing that
    moves an event must not leave the old row behind. Nothing is written until
    every day has answered, so a failure leaves the previous listing standing.

    The days are asked for `_PARALLEL` at a time because the page's Refresh waits
    on this. Each request takes two to three seconds, so fifteen days took 13.0s
    four at a time and 6.2s eight at a time, measured on 2026-10-15.
    """
    with write(db_path) as conn:
        covered = covered_weeks(conn)
        stale = [row[0] for row in conn.execute(
            "SELECT event_id, starts_at FROM market_events WHERE source = ?", (NASDAQ,))
            if not is_listed_ahead(date.fromisoformat(et_day(row[1])), covered)]
        conn.executemany("DELETE FROM market_events WHERE source = ? AND event_id = ?",
                         [(NASDAQ, event_id) for event_id in stale])

    # Never empty: ForexFactory serves the current week only, so the last Sunday
    # shown starts a week it cannot have served.
    current = today(now)
    days = [day for week in range(len(WEEKS)) for day in week_days(current, week)
            if day >= current and is_listed_ahead(day, covered)]

    placing = MEASURED
    if covered:
        wednesday = max(covered) + timedelta(days=3)
        with open_journal(db_path) as conn:
            held = conn.execute(
                "SELECT starts_at, country, title FROM market_events WHERE source = ?"
                " AND starts_at >= ? AND starts_at < ?",
                (FOREXFACTORY, midnight(wednesday - timedelta(days=1)),
                 midnight(wednesday + timedelta(days=2))),
            ).fetchall()
        placing = calibrate(fetch(wednesday), requested=wednesday,
                            held=[(r[0], r[1], r[2]) for r in held])

    asked = [day - timedelta(days=placing.shift) for day in days]
    with ThreadPoolExecutor(max_workers=_PARALLEL) as pool:
        replies = list(pool.map(fetch, asked))
    # The days past Nasdaq's reach are the tail, so the listing ends where they
    # begin rather than failing on them.
    reached = next((n for n, reply in enumerate(replies) if _unlisted(reply)), len(days))
    if not reached:
        raise Malformed(f"Nasdaq's calendar lists no day from {days[0]} on")
    days, asked, replies = days[:reached], asked[:reached], replies[:reached]
    listed = [event for day, on, reply in zip(days, asked, replies, strict=True)
              for event in parse_day(reply, day=day, requested=on, clock=placing.clock)]

    # The coverage read before the network still holds: `run_job`'s lock keeps a
    # second refresh from storing ForexFactory's week meanwhile. Each row is judged
    # by its own instant: on a UTC-4 clock in winter, a row listed under a Sunday
    # can be Saturday's 23:30 in New York. One span, from the first instant the
    # first day's listing can hold to the last the last day's can. A day inside it
    # that was not fetched is in a week ForexFactory serves, which holds no Nasdaq
    # row after the delete above.
    listed = [e for e in listed
              if is_listed_ahead(date.fromisoformat(et_day(e.starts_at)), covered)]
    first, end = days[0], days[-1] + timedelta(days=1)
    with write(db_path) as conn:
        stored = replace_span(
            conn, NASDAQ, listed,
            min(midnight(first), _on_clock(first, 0, 0, placing.clock)),
            max(midnight(end), _on_clock(end, 0, 0, placing.clock)),
        )
    return Ahead(stored, len(days), placing)


# ------------------------------------------------------------- the 0DTE strip


#: WHAT MOVES THE S&P, IN THIS JOURNAL'S OWN JUDGEMENT -- and it is the journal's,
#: which is why the page attributes it as such and prints the feed's grade beside
#: it. The feed is a general economic calendar and grades for a general audience;
#: on this account's own data it calls CPI, PCE, the FOMC statement, payrolls and
#: the unemployment rate High, which is right, and then grades EVERY Fed speaker
#: Low -- level with Natural Gas Storage, the Current Account and New Home Sales.
#: That is the one thing an index seller cannot accept: four regional presidents
#: talking into an FOMC meeting is the dominant event risk on a day with no print,
#: and a gas-storage number has never moved a same-day SPX range.
#:
#: So each row gets a TIER, the strip sorts on it, and the feed's grade breaks
#: ties inside a tier. Three tiers, because a longer scale would be a judgement
#: nobody can check:
#:
#:   1  the session is about this -- policy and the inflation/labour prints
#:   2  moves the open, or the range -- second-tier data, and anyone at the Fed
#:      with a microphone
#:   3  background -- housing, trade, inventories, weekly energy
#:
#: MATCHED ON BOTH FEEDS' TITLES, which are stable ("Core PCE Price Index m/m",
#: "FOMC Member Barkin Speaks"), and the patterns are deliberately loose about the
#: suffixes ForexFactory appends. An UNMATCHED title is tier 2 when the feed
#: grades it High and tier 3 otherwise: a release nobody here has seen before must
#: not be buried because this table has not met it, and must not lead the strip on
#: the strength of a name alone.
_TIERS = (
    (1, "the session is about this", re.compile("|".join([
        r"FOMC (Statement|Press Conference|Meeting Minutes|Economic Projections)",
        r"Federal Funds Rate", r"Interest Rate Decision",
        # Anchored, because ADP's private estimate is titled "ADP Non-Farm
        # Employment Change" and would otherwise be read as the payrolls report.
        r"\bCPI\b", r"\bPCE\b", r"^\s*Non-Farm Employment", r"Unemployment Rate",
        r"Fed Chair(man|woman)? \w+ Speaks", r"Payrolls Revision",
        # Nasdaq's spelling of the payrolls report, anchored for ADP's reason:
        # Nasdaq also lists "Private Nonfarm Payrolls".
        r"^\s*Nonfarm Payrolls",
    ]), re.I)),
    (2, "moves the open, or the range", re.compile("|".join([
        r"Unemployment Claims", r"Initial Jobless Claims", r"Retail Sales", r"\bPPI\b",
        r"\bGDP\b", r"Michigan Consumer Sentiment", r"Philadelphia Fed Manufacturing",
        r"ISM (Manufacturing|Services) PMI", r"Consumer Confidence",
        r"UoM (Consumer Sentiment|Inflation Expectations)", r"ADP Non-Farm",
        r"JOLTS", r"Average Hourly Earnings", r"Durable Goods", r"Philly Fed",
        # Everyone at the Fed with a microphone, plus the two other podiums whose
        # remarks move a US index -- the feed grades all of them Low.
        r"Speaks", r"Fed speakers", r"Treasury (Note|Bond|Bill) Auction",
    ]), re.I)),
    (3, "background", re.compile("|".join([
        r"Home Sales", r"Building Permits", r"Housing Starts", r"House Price",
        r"Current Account", r"Trade Balance", r"Inventories", r"Natural Gas Storage",
        r"Baker Hughes", r"Mortgage", r"Redbook", r"Factory Orders", r"Wholesale",
    ]), re.I)),
)


def tier(title: str, impact: str) -> int:
    """The journal's 0DTE relevance for one release, 1 (highest) to 3."""
    for rank, _says, pattern in _TIERS:
        if pattern.search(title):
            return rank
    return 2 if impact == HIGH else 3


#: What each tier means, in the reader's words, which the strip's chips say.
TIER_SAYS = {rank: says for rank, says, _pattern in _TIERS}


#: The only country whose releases move the index the 0DTE tab sells, and the
#: chips its strip shows before it counts instead.
SESSION_COUNTRY = "USD"
SESSION_CHIPS = 4

#: A central banker with a microphone: anyone at the Fed, speaking. Matched on
#: ForexFactory's titles, "FOMC Member Barkin Speaks" and "Fed Chair Powell
#: Speaks", which are the same kind of event, and on Nasdaq's, which also writes
#: "Fed Waller Speaks" and "Fed Governor Cook Speaks". Applied only AFTER the
#: country filter, so an MPC or SNB speaker never reaches it.
#:
#: DELIBERATELY NARROW, in two directions. "FOMC Statement", "FOMC Press
#: Conference" and a rate decision do not match, and must not: those are the
#: day's main event, and folding one into a group captioned "speakers" would bury
#: the only release that reprices the whole curve. And a speaker who is not at the
#: Fed does not match either, or "President Trump Speaks" would caption the group
#: "Fed speakers (Trump, +3)". Those rows keep their own chip.
_FED_SPEAKER = re.compile(r"\b(FOMC Member|Fed)\b.*\bspeaks\b", re.I)
#: The feed's verb for a speech, which is how a speaker's surname is found.
_SPEAKS = re.compile(r"\bspeaks\b", re.I)


@dataclass(frozen=True, slots=True)
class Chip:
    """One release on the 0DTE strip, or the session's Fed speakers as one."""

    #: HH:MM in the market zone; a merged chip's earliest.
    at: str
    #: The feed's own, or "Fed speakers (Barkin, +3)".
    title: str
    #: The feed's grade; the highest of a merged group.
    impact: str
    #: The journal's ranking (`tier`); the best of a merged group.
    tier: int
    #: How many rows this chip stands for.
    count: int

    def payload(self) -> ChipData:
        return {"at": self.at, "title": self.title, "impact": self.impact,
                "tier": self.tier, "tier_says": TIER_SAYS[self.tier], "count": self.count}


class ChipData(TypedDict):
    """A `Chip` on the wire."""

    at: str
    title: str
    impact: str
    tier: int
    tier_says: str
    count: int


def _speaker(title: str) -> str:
    """"FOMC Member Barkin Speaks" -> "Barkin". The surname is what a reader
    recognises, and the feed's phrasing is stable enough to take the word before
    the verb. Falls back to the whole title when it is phrased some other way,
    which keeps an unfamiliar row readable instead of blank."""
    words = title.split()
    at = next((n for n, word in enumerate(words) if _SPEAKS.search(word)), 0)
    return words[at - 1] if at > 0 else title


def session_events(events: Iterable[StoredEvent]) -> tuple[list[Chip], int]:
    """The releases the 0DTE strip shows for one session, and how many US ones
    it does not.

    WHAT IT IS FOR. The tab sells SPX, and the calendar is worldwide: 23 entries
    on an ordinary Wednesday, most of them a Swiss rate decision, a British retail
    print and four speeches by the same central bank. All of it as chips would be
    six rows of noise above the two readings. The Market tab is the diary and shows
    every country; this is a warning light. So: US releases only, ranked by `tier`
    with the feed's grade and then the clock breaking ties.

    THE FOUR SPEAKERS ARE ONE EVENT. A feed that lists four FOMC members' speeches
    as four Low-impact rows has described one thing four times, and a strip capped
    at four chips then shows nothing else. Merged, they read as the day's actual
    shape. The FIRST speaker names the group and the group carries that speaker's
    time, so the two halves of the chip describe one event: which of four regional
    presidents matters most is a judgement the feed does not carry. The group takes
    the BEST grade and tier its members carry -- a Chair speaking at an inflation
    conference is not a Low because three regional presidents spoke that morning.
    One speaker is not a group, so the feed's own title stands.
    """
    def at(event: StoredEvent) -> str:
        return datetime.fromtimestamp(event.starts_at, MARKET_TZ).strftime("%H:%M")

    mine = [event for event in events if event.country == SESSION_COUNTRY]
    talks = sorted((e for e in mine if _FED_SPEAKER.search(e.title)), key=at)
    if len(talks) > 1:
        led = min(talks, key=lambda e: impact_rank(e.impact))
        merged = [Chip(at(talks[0]), f"Fed speakers ({_speaker(talks[0].title)}, "
                                     f"+{len(talks) - 1})",
                       led.impact, min(tier(e.title, e.impact) for e in talks), len(talks))]
    else:
        merged = [Chip(at(e), e.title, e.impact, tier(e.title, e.impact), 1) for e in talks]
    chips = [Chip(at(e), e.title, e.impact, tier(e.title, e.impact), 1)
             for e in mine if not _FED_SPEAKER.search(e.title)] + merged
    chips.sort(key=lambda chip: (chip.tier, impact_rank(chip.impact), chip.at))
    return chips[:SESSION_CHIPS], max(0, len(chips) - SESSION_CHIPS)


# ------------------------------------------------------------- the refresh


@dataclass(frozen=True, slots=True)
class Refreshed:
    """One refresh of both feeds, in the order they run, with each failure kept
    as the facts it is: ForexFactory's is what the run stopped on (its `cause`),
    and the days ahead are reported whatever it was.
    """

    #: ForexFactory's releases the table holds from this refresh.
    stored: int
    #: ForexFactory's failure, None when its week was stored.
    error: FetchError | None
    ahead: Ahead | FetchError

    @property
    def ahead_stored(self) -> int:
        return 0 if isinstance(self.ahead, FetchError) else self.ahead.stored

    @property
    def ahead_error(self) -> str | None:
        return str(self.ahead) if isinstance(self.ahead, FetchError) else None

    @property
    def said(self) -> str | None:
        if isinstance(self.error, RateLimited):
            return f"the calendar feed is rate limiting; retry in {_retry_in(self.error)}s"
        return None if self.error is None else str(self.error)

    @property
    def detail(self) -> str:
        week = self.said or f"{self.stored} stored"
        if isinstance(self.ahead, FetchError):
            return f"{week}; ahead failed: {self.ahead}"
        days = "day" if self.ahead.days == 1 else "days"
        shift, clock, measured = self.ahead.placing
        return (f"{week}; {self.ahead.stored} ahead from {NASDAQ} over "
                f"{self.ahead.days} {days}, date shift {shift:+d}, clock UTC{clock:+d}"
                + (f" as measured on {measured}" if measured else ""))


def _retry_in(error: RateLimited) -> int:
    """The feed's own delay in seconds, or a minute when its header is absent or
    unparseable: the observed value was 92s, and guessing short would just be
    refused again rather than causing harm."""
    try:
        return int(str(error.retry_after).strip())
    except ValueError:
        return 60


def refresh_calendar(db_path: Path, *, now: datetime, feeds: Feeds) -> Refreshed:
    """ForexFactory's week, then the days ahead of it whatever ForexFactory
    answered: an outage or a back-off there is when the days ahead are most worth
    having, both through `feeds`. A feed's failure is in the result rather than
    raised."""
    stored = 0
    error: FetchError | None = None
    try:
        events = parse_events(feeds.calendar_week())
    except FetchError as exc:
        error = exc
    else:
        with write(db_path) as conn:
            stored = store_events(conn, events)
    ahead: Ahead | FetchError
    try:
        ahead = refresh_ahead(db_path, now=now, fetch=feeds.calendar_day)
    except FetchError as exc:
        ahead = exc
    return Refreshed(stored, error, ahead)


def attribution(listed: bool, ahead: Iterable[bool]) -> str:
    """Whose judgement `impact` is, as the Market tab and `optjournal market` print
    it under the rows: `FOREXFACTORY`'s, except the rows `NASDAQ` lists ahead of it,
    which this journal graded, and all of them when every day shown is listed ahead.
    `listed` is whether any row shown is Nasdaq's, so a journal that has fetched
    nothing yet is not said to have its days listed; `ahead` is each day shown,
    whether it is listed ahead (`is_listed_ahead`)."""
    days = list(ahead)
    if listed and all(days):
        return (f"every day here is listed ahead by {NASDAQ}, as {FOREXFACTORY} has not "
                f"published these days yet, and impact is this journal's grade")
    return (f"impact is {FOREXFACTORY}'s assessment, not this journal's"
            + (f", except rows {NASDAQ} lists for days {FOREXFACTORY} has not published"
               f" yet, which this journal graded" if listed and any(days) else ""))


class MarketEventData(TypedDict):
    """One stored release, as the Market tab draws it (`market_data`)."""

    day: str
    at: str
    country: str
    title: str
    impact: str
    grade: int
    forecast: str | None
    previous: str | None


class MarketDay(TypedDict):
    """One day of the week strip."""

    day: str
    label: str
    dom: int
    today: bool
    ahead: bool


class MarketFacet(TypedDict):
    """One value of a filter axis, with what choosing it shows."""

    value: str
    events: int


class MarketWeek(TypedDict):
    """A week of the economic calendar (`market_data`)."""

    label: str
    key: str
    week: list[MarketDay]
    events: list[MarketEventData]
    from_day: str
    to_day: str
    today: str
    impact_source: str
    ahead_source: str
    attribution: str
    zone: str
    countries: list[MarketFacet]
    impacts: list[MarketFacet]
    default_countries: list[str]
    default_impacts: list[str]
    total_events: int
    default_events: int


def market_data(
    conn: sqlite3.Connection, *, now: datetime, week: int = 0
) -> MarketWeek:
    """The economic calendar as the Market tab draws it: a week, and its events.

    `week` counts Mondays on from the current one, so 1 is next week. The page
    gets one of these for each of `events.WEEKS`, each with its own label, filter
    vocabulary and counts, because a chip that counts two weeks while the strip
    shows one would state a cost the reader cannot see.

    Two shapes rather than one list, because the page needs both and deriving the
    week strip in JavaScript would put a second calendar in a second language.
    The returned `week` strip is always seven days even when empty -- a strip with
    gaps in it would read as missing data rather than as a quiet Tuesday.

    The week is Monday-anchored (`events.week_days`), which is what an economic
    calendar means by a week.

    Rendered in `MARKET_TZ` from stored UTC. One timeline, like every other stamp
    here -- the feed sends offsets, the table holds instants, and the page never
    parses a zone.

    `impact` travels as stored, and `attribution` says whose judgement it is: an
    assessment presented without attribution reads as a measurement.

    TWO INDEPENDENT AXES, not one flag, because a reader asks for one without the
    other ("USD, but all impacts"). An event carries its `country` and `impact`
    already, and a server-side boolean that ANDs them throws away which half
    failed, so no finer question can be asked of the payload without a new field
    per question. The page filters on the two values, and `countries` and
    `impacts` here carry the VOCABULARY (what is present in this window, with
    counts), so the buttons are built from what was stored rather than from a
    hard-coded list that would drift from the feed. Beside them the default filter
    is sent whole (`default_countries`, `default_impacts`), and the page seeds both
    axes from it and filters every view by one rule, so the rows it opens on are
    the ones its Default button counts and the CLI shows (`events.passes`).

    Per-day counts are NOT precomputed per axis combination: there are 2^n of
    them, and the page already holds every event. A `MarketDay` carries no count:
    the page counts each day's events among the rows its filters leave, which is
    why the strip cannot disagree with the rows.
    """
    today = clock.today(now)
    days = week_days(today, week)
    rows = upcoming(conn, start=clock.midnight(days[0]),
                    end=clock.midnight(days[-1] + timedelta(days=1)))
    events: list[MarketEventData] = []
    for row in rows:
        events.append({
            "day": et_day(row.starts_at),
            "at": datetime.fromtimestamp(row.starts_at, MARKET_TZ).strftime("%H:%M"),
            "country": row.country,
            "title": row.title,
            "impact": row.impact,
            "grade": impact_rank(row.impact),
            "forecast": row.forecast,
            "previous": row.previous,
        })

    served = covered_weeks(conn)

    strip: list[MarketDay] = []
    for day in days:
        strip.append({
            "day": day.isoformat(),
            "label": day.strftime("%a"),
            "dom": day.day,
            "today": day == today,
            "ahead": is_listed_ahead(day, served),
        })

    #: The axis vocabularies, each ordered for the buttons that render them and
    #: carrying the count so a choice states what it costs before it is pressed.
    #: Built from what is STORED in the window rather than from the feed's full
    #: alphabet, plus each default value the window lacks, at a count of 0: the page
    #: seeds its filter from the defaults, and a value the filter holds must be a
    #: chip the reader can press off.
    countries: list[MarketFacet] = [
        {"value": value,
         "events": sum(1 for event in events if event["country"] == value)}
        # Alphabetical, because no severity order exists for a currency and
        # ordering by count would reshuffle the row as the week filled up.
        # CASE-INSENSITIVELY: the feed's global rows use the country `All`, and a
        # plain `sorted` puts it after every all-caps code (`AUD` < `All` by
        # codepoint), so the one non-currency chip would land in the middle of the row.
        for value in sorted({event["country"] for event in events} | set(DEFAULT_COUNTRIES),
                            key=lambda value: value.casefold())
    ]
    impacts: list[MarketFacet] = [
        {"value": value,
         "events": sum(1 for event in events if event["impact"] == value)}
        # Severity order, from `events.IMPACT_ORDER`, so the page holds no copy
        # of what "more important" means. Intersected with what is present or default.
        for value in IMPACT_ORDER
        if value in DEFAULT_IMPACTS or any(event["impact"] == value for event in events)
    ]

    label, key = WEEKS[week]
    return {
        "label": label,
        "key": key,
        "week": strip,
        "events": events,
        "from_day": strip[0]["day"],
        "to_day": strip[-1]["day"],
        "today": today.isoformat(),
        #: Whose judgement `impact` is. The page shows this rather than implying
        #: the journal graded the event itself.
        "impact_source": FOREXFACTORY,
        #: Who lists the `ahead` days. Their `impact` is this journal's grade.
        "ahead_source": NASDAQ,
        "attribution": attribution(any(row.source == NASDAQ for row in rows),
                                   (day["ahead"] for day in strip)),
        "zone": str(MARKET_TZ),
        "countries": countries,
        "impacts": impacts,
        #: The default filter whole, values this window lacks included, so the page
        #: seeds both axes from the filter `passes` applies and keeps no copy of it.
        "default_countries": list(DEFAULT_COUNTRIES),
        "default_impacts": list(DEFAULT_IMPACTS),
        "total_events": len(events),
        #: How many rows the DEFAULT filter shows, so the page can report what
        #: resetting would cost without recomputing the server's own defaults.
        "default_events": sum(1 for row in rows if passes(row)),
    }


class StoredEventData(TypedDict):
    """A `StoredEvent` on the wire."""

    source: str
    event_id: str
    starts_at: int
    country: str
    title: str
    impact: str
    forecast: str | None
    previous: str | None


class Upcoming(TypedDict):
    """What `optjournal market` reports (`upcoming_data`)."""

    days: int
    scope: str
    ahead_error: NotRequired[str]
    ahead: NotRequired[int]
    stored: NotRequired[int]
    events: list[StoredEventData]
    #: Stored events of the window the slice leaves out, so an empty list can say
    #: whether a fetch or `--all` is its remedy.
    hidden: int
    attribution: str


def upcoming_data(conn: sqlite3.Connection, *, now: datetime, days: int, everything: bool,
                  refreshed: Refreshed | None = None) -> Upcoming:
    """What `optjournal market` reports: what a refresh just stored, when one ran,
    and the stored events of the next `days` from `now`, every country and impact
    when `everything`, else the default slice, with the window and the slice in
    words (`scope`)."""
    start, end = int(now.timestamp()), int((now + timedelta(days=days)).timestamp())
    rows = upcoming(conn, start=start, end=end,
                    countries=() if everything else DEFAULT_COUNTRIES,
                    impacts=() if everything else DEFAULT_IMPACTS)
    first, served = today(now), covered_weeks(conn)
    shown = (first + timedelta(days=n)
             for n in range((date.fromisoformat(et_day(end - 1)) - first).days + 1))
    out: Upcoming = {
        "days": days, "scope": "all" if everything else default_scope(),
        "events": [{"source": e.source, "event_id": e.event_id, "starts_at": e.starts_at,
                    "country": e.country, "title": e.title, "impact": e.impact,
                    "forecast": e.forecast, "previous": e.previous} for e in rows],
        "hidden": 0 if everything else len(upcoming(conn, start=start, end=end)) - len(rows),
        "attribution": attribution(any(row.source == NASDAQ for row in rows),
                                   (is_listed_ahead(day, served) for day in shown))}
    if refreshed is not None:
        # The days ahead get no exit code of their own, and a failure there is
        # reported in place of their count.
        if refreshed.ahead_error:
            out["ahead_error"] = refreshed.ahead_error
        else:
            out["ahead"] = refreshed.ahead_stored
        out["stored"] = refreshed.stored
    return out
