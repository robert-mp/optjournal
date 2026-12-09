"""The economic calendar: the parser, the table, the filters and the 0DTE strip.

No test here touches the network. The parser runs against a slice of a real
response captured from the live feed, so the shape under test is the shape the
feed sends.

What is worth testing is not "does it parse". It is the three ways a calendar
can be quietly wrong: an event filed under the wrong importance, an event stored
twice, and an event whose past disappears when the feed moves on.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import UTC, date, datetime

import pytest
from conftest import ROOT, connect_migrated, node

from optjournal.clock import MARKET_TZ
from optjournal.events import (
    DEFAULT_COUNTRIES,
    DEFAULT_IMPACTS,
    FOREXFACTORY,
    Chip,
    StoredEvent,
    default_scope,
    parse_events,
    replace_span,
    session_events,
    store_events,
    tier,
    upcoming,
)
from optjournal.feeds import fetch_calendar_week
from optjournal.net import FetchError, Malformed, RateLimited

#: A slice of the live response: one row per impact value the feed emits, plus a
#: second USD high-impact release. Captured rather than written, because an
#: invented fixture tests the shape assumed rather than the shape that arrives.
FEED = [
    {"title": "OPEC-JMMC Meetings", "country": "All",
     "date": "2026-08-02T05:15:00-04:00", "impact": "Medium",
     "forecast": "", "previous": ""},
    {"title": "Bank Holiday", "country": "AUD",
     "date": "2026-08-02T17:00:00-04:00", "impact": "Holiday",
     "forecast": "", "previous": ""},
    {"title": "Building Consents m/m", "country": "NZD",
     "date": "2026-08-02T18:45:00-04:00", "impact": "Low",
     "forecast": "", "previous": "-4.0%"},
    {"title": "ISM Manufacturing PMI", "country": "USD",
     "date": "2026-08-03T10:00:00-04:00", "impact": "High",
     "forecast": "54.0", "previous": "53.3"},
    {"title": "Non-Farm Employment Change", "country": "USD",
     "date": "2026-08-07T08:30:00-04:00", "impact": "High",
     "forecast": "75K", "previous": "147K"},
]


@pytest.fixture
def conn(tmp_path) -> sqlite3.Connection:
    return connect_migrated(tmp_path / "events.db")


def test_an_unknown_impact_raises_rather_than_being_filed_as_low():
    """A high-impact event must not be quietly downgraded.

    A calendar exists to say which day matters. Bucketing an unrecognised
    importance as Low produces a well-formed calendar with the one row that
    mattered de-emphasised, and nothing reports it. So a change in the feed's
    vocabulary fails loudly, and adding a value is a deliberate edit to
    IMPACT_ORDER.
    """
    row = dict(FEED[0], impact="Critical")
    with pytest.raises(Malformed, match="unknown impact 'Critical'"):
        parse_events([row])


def test_a_date_without_an_offset_is_drift_not_a_default():
    """The feed sends an offset, so its absence is drift. Assuming one would invent a zone.

    An event stored at the wrong instant lands on the wrong DAY in the week strip
    whenever it sits near midnight, which is the one error a calendar cannot
    absorb.
    """
    with pytest.raises(Malformed, match="no timezone offset"):
        parse_events([dict(FEED[0], date="2026-08-02T05:15:00")])


def test_a_missing_field_raises_rather_than_skipping_the_row():
    """Skipping malformed rows would make a broken feed look like a quiet week."""
    del_title = {k: v for k, v in FEED[0].items() if k != "title"}
    with pytest.raises(Malformed, match="missing"):
        parse_events([del_title])
    with pytest.raises(Malformed, match="expected a list"):
        parse_events({"events": FEED})


def test_the_instant_is_stored_not_the_local_wall_clock():
    """08:30 EDT (UTC-4) on release day is 12:30Z, and that is what gets stored.

    One timeline, like every other stamp in this journal. The page renders in
    MARKET_TZ. Asserted against a hand-computed UTC instant so a timezone library
    change cannot quietly move it.
    """
    events = {e.title: e for e in parse_events(FEED)}
    nfp = events["Non-Farm Employment Change"]
    assert datetime.fromtimestamp(nfp.starts_at, UTC) == datetime(
        2026, 8, 7, 12, 30, tzinfo=UTC
    )


def test_an_unpublished_forecast_is_none_not_an_empty_string():
    """The feed sends "" for a figure it has not published.

    None and 0 and "" are three different claims. A holiday has no forecast, and a
    release forecast of zero would be a number. Kept distinct so the page can
    render a dash rather than a misleading value.
    """
    holiday = next(e for e in parse_events(FEED) if e.title == "Bank Holiday")
    assert holiday.forecast is None and holiday.previous is None
    ism = next(e for e in parse_events(FEED) if e.title == "ISM Manufacturing PMI")
    assert (ism.forecast, ism.previous) == ("54.0", "53.3")


def test_the_event_id_is_stable_and_distinct():
    """The feed supplies no id, so ours has to be both.

    Stable: parsing the same response twice must give the same ids, or every
    fetch would duplicate the week. Distinct: two events at the same instant in
    the same country (three USD releases share 08:30) must not collide.
    """
    first = {e.event_id for e in parse_events(FEED)}
    second = {e.event_id for e in parse_events(FEED)}
    assert first == second, "ids are not stable across parses"
    assert len(first) == len(FEED), "two events collided on one id"

    # Same instant and country, different title, as at 08:30 on a payrolls day.
    same_time = [
        dict(FEED[4], title="Unemployment Rate"),
        dict(FEED[4], title="Average Hourly Earnings m/m"),
    ]
    assert len({e.event_id for e in parse_events(same_time)}) == 2


def test_a_refetch_corrects_a_revised_forecast_without_duplicating(conn):
    """Forecasts are revised between announcement and release.

    So the write corrects the row in place. Storing a second
    copy would put two NFPs on the same day in the week strip, and a stale
    forecast beside a released number reads as a miss that never happened.
    """
    assert store_events(conn, parse_events(FEED)) == len(FEED)
    revised = [dict(row, forecast="80K") if "Non-Farm" in row["title"] else row
               for row in FEED]
    store_events(conn, parse_events(revised))

    rows = conn.execute("SELECT COUNT(*) AS n FROM market_events").fetchone()
    assert rows["n"] == len(FEED), "the re-fetch duplicated events"
    got = conn.execute(
        "SELECT forecast FROM market_events WHERE title = ?",
        ("Non-Farm Employment Change",),
    ).fetchone()
    assert got["forecast"] == "80K", "the revision was not applied"


def test_a_retimed_event_replaces_its_old_row(conn):
    """ForexFactory re-times a released event to the minute (one morning's fetches
    put "ADP Weekly Employment Change" at 08:14, 08:15 and 08:16), and the id
    hashes the instant, so a kept row would stand beside its re-timed copy. The
    batch is the truth for the span it covers.
    """
    store_events(conn, parse_events(FEED))
    retimed = [dict(row, date="2026-08-03T10:01:00-04:00")
               if row["title"].startswith("ISM") else row for row in FEED]
    store_events(conn, parse_events(retimed))
    got = conn.execute(
        "SELECT starts_at FROM market_events WHERE title LIKE 'ISM%'").fetchall()
    assert [row["starts_at"] for row in got] == [
        int(datetime(2026, 8, 3, 14, 1, tzinfo=UTC).timestamp())]
    total = conn.execute("SELECT COUNT(*) AS n FROM market_events").fetchone()["n"]
    assert total == len(FEED)


def test_stored_events_outlive_the_week_the_feed_serves(conn):
    """The table is the history, because the feed will not serve one.

    The feed serves only the current week: `ff_calendar_nextweek`, `_thismonth`
    and `_lastweek` all 404. A store that cleared the table first would make the
    journal's past calendar exactly as short as the feed's, which is why
    `store_events` replaces only the span its batch covers.
    """
    store_events(conn, parse_events(FEED))
    # A later week arrives, sharing no event with the first.
    later = [dict(row, date=row["date"].replace("2026-08-0", "2026-08-1"))
             for row in FEED]
    store_events(conn, parse_events(later))
    total = conn.execute("SELECT COUNT(*) AS n FROM market_events").fetchone()["n"]
    assert total == 2 * len(FEED), (
        f"{total} rows: storing a new week discarded the old one, so the journal "
        f"has no calendar history the feed cannot re-serve"
    )


def test_upcoming_filters_are_the_callers_to_state(conn):
    """An empty filter means everything.

    The Market tab narrows to DEFAULT_COUNTRIES/DEFAULT_IMPACTS, but the table
    holds ten countries and a reader may want all of them, so the default here
    is not to narrow.
    """
    store_events(conn, parse_events(FEED))
    lo, hi = 0, 2 ** 31
    assert len(upcoming(conn, start=lo, end=hi)) == len(FEED)

    usd_high = upcoming(conn, start=lo, end=hi, countries=("USD",),
                        impacts=("High",))
    assert {e.title for e in usd_high} == {
        "ISM Manufacturing PMI", "Non-Farm Employment Change",
    }
    # And the window really windows: nothing before the first event.
    assert upcoming(conn, start=lo, end=1) == []


def test_an_upcoming_event_carries_what_the_feed_stated_and_no_provenance(conn):
    """`optjournal market --json` prints these rows field for field, so the reply
    the row was parsed from and the stamp it was fetched at stay in the table."""
    from optjournal.events import upcoming_data

    store_events(conn, parse_events(FEED))
    first = min(parse_events(FEED), key=lambda e: e.starts_at)
    (row, *_) = upcoming_data(conn, now=datetime.fromtimestamp(first.starts_at, UTC), days=7,
                              everything=True)["events"]
    assert set(row) == {"source", "event_id", "starts_at", "country", "title",
                        "impact", "forecast", "previous"}


def test_the_two_axes_are_independent_not_one_conjunction(conn):
    """Each axis narrows alone, which a single "key" flag could not express.

    One server-side boolean meaning "USD AND High" cannot answer "USD, every
    impact", the question a US book asks, without a new field. Filtering on one
    axis at a time is what makes two axes worth having, so it is asserted rather
    than assumed from the fact that both parameters exist.
    """
    store_events(conn, parse_events(FEED))
    lo, hi = 0, 2 ** 31

    usd_any = upcoming(conn, start=lo, end=hi, countries=("USD",))
    assert {e.impact for e in usd_any} == {"High"}, "the fixture's USD rows"
    assert len(usd_any) == 2

    any_medium = upcoming(conn, start=lo, end=hi, impacts=("Medium",))
    assert [e.country for e in any_medium] == ["All"], (
        "impact alone must not imply a country -- the feed's global rows are a "
        "country value ('All'), and dropping them would lose OPEC from an "
        "oil-sensitive book"
    )


# ------------------------------------------------------- the view's filter axes
#
# `events.market_data` builds what the Market tab filters ON: two vocabularies
# with counts, plus the journal's defaults marked. Tested here rather than in a
# web test because it is calendar behaviour, like `upcoming`.
#
# These guard against a filter the page applies disagreeing with a count the
# server derives, so that a day shows three dots and then opens empty. A
# precomputed flag per event or count per day produces exactly that.


def _market(conn):
    """`market_data` for the two weeks the fixture spans: the fixture is one
    ForexFactory week, Sunday to Friday, so its Sunday's three rows fall in the
    Monday-anchored week before the one holding its two USD releases.

    Anchored on the fixture's own first event rather than on the real clock, so
    the shape under test does not depend on the day the suite runs.
    """
    from optjournal.events import market_data

    store_events(conn, parse_events(FEED))
    first = min(parse_events(FEED), key=lambda e: e.starts_at)
    at = datetime.fromtimestamp(first.starts_at, UTC)
    return [market_data(conn, now=at, week=week) for week in (0, 1)]


def test_the_filter_axes_carry_their_vocabulary_with_counts(conn):
    """Each axis lists what is STORED in the window, with a count.

    Built from the stored rows (and the defaults, below) rather than from the
    feed's full alphabet: a currency the filter does not hold and the week lacks
    would be a chip that does nothing. The count is what lets a chip state its cost
    before it is pressed.
    """
    sunday, weekdays = _market(conn)

    countries = {row["value"]: row["events"] for row in sunday["countries"]}
    assert countries == {"All": 1, "AUD": 1, "NZD": 1, "USD": 0}
    assert {row["value"]: row["events"] for row in weekdays["countries"]} == {"All": 0, "USD": 2}
    # Case-insensitively alphabetical. A plain `sorted` ranks "AUD" before "All"
    # by codepoint, which puts the feed's one non-currency chip in the middle of
    # the row. Asserted because it is a choice, not an accident of `sorted`.
    assert [row["value"] for row in sunday["countries"]] == ["All", "AUD", "NZD", "USD"]

    impacts = {row["value"]: row["events"] for row in sunday["impacts"]}
    assert impacts == {"High": 0, "Medium": 1, "Low": 1, "Holiday": 1}
    assert {row["value"]: row["events"] for row in weekdays["impacts"]} == {"High": 2, "Medium": 0}
    assert [row["value"] for row in sunday["impacts"]] == ["High", "Medium", "Low", "Holiday"], (
        "the impact axis renders in severity order, most important first, and Holiday "
        "is a category, not a grade above Low"
    )

    # The default filter is sent whole, so the page need not know it, a value the
    # window lacks included: a week of Low rows still opens on High and Medium.
    for payload in (sunday, weekdays):
        assert (payload["default_countries"], payload["default_impacts"]) == (
            list(DEFAULT_COUNTRIES), list(DEFAULT_IMPACTS))


def test_a_day_count_is_the_total_so_the_strip_cannot_lie(conn):
    """`total_events` is the week's TOTAL, and every event is sent.

    The page counts its own filtered subset from `events`, which is the only way
    the strip and the rows it opens cannot disagree. A per-filter count computed
    here would need one field per filter combination, 2^n of them, and each one
    can drift from the filter the page applies.
    """
    weeks = _market(conn)

    assert sum(payload["total_events"] for payload in weeks) == len(FEED)
    for payload in weeks:
        # Every event is present with the two values the page filters on, so no
        # narrowing needs a new request or a new server-side flag.
        for event in payload["events"]:
            assert event["country"] and event["impact"]
        assert len(payload["events"]) == payload["total_events"]


def test_the_default_scope_is_named_from_the_filter_it_applies(conn):
    """The label comes from the constants, so it cannot describe a stale filter.

    A hard-coded "USD high-impact" goes stale the moment the defaults gain an
    impact. A label narrating a filter it does not apply is worse than no label.
    """
    assert default_scope() == "USD, All high/medium-impact"
    weeks = _market(conn)
    assert sum(payload["default_events"] for payload in weeks) == 3, (
        "USD High x2 plus the 'All' Medium row -- the slice the label describes"
    )


def test_the_market_tab_opens_on_the_rows_its_default_button_counts_and_the_cli_prints(conn):
    """The page filters with its own copy of `passes` (market.js `eventPasses`), so
    the rows it opens on are drawn by the page over a real payload, every day of
    each week pressed in turn, and held equal to `default_events` (the Default
    button) and to what `optjournal market` prints for the same week. A USD
    holiday and a USD Low row are refused by a default on their impact alone, and
    a EUR High row on its country alone."""
    from optjournal.clock import midnight
    from optjournal.events import market_data, upcoming_data

    extra = [dict(FEED[3], title="Independence Day", impact="Holiday",
                  date="2026-08-04T00:00:00-04:00"),
             dict(FEED[3], title="Wholesale Inventories m/m", impact="Low",
                  date="2026-08-05T10:00:00-04:00"),
             dict(FEED[3], title="Main Refinancing Rate", country="EUR",
                  date="2026-08-06T08:15:00-04:00")]
    store_events(conn, parse_events(FEED + extra))
    first = datetime.fromtimestamp(min(e.starts_at for e in parse_events(FEED)), UTC)
    weeks = [market_data(conn, now=first, week=week) for week in (0, 1)]
    static = ROOT / "src/optjournal/static"
    script = f"""
import {{ render }} from '{(ROOT / "tests/frontend/dom.mjs").as_uri()}';
import {{ S }} from '{(static / "state.js").as_uri()}';
import {{ M, market, marketView }} from '{(static / "market-view.js").as_uri()}';
S.state = {{ market: {json.dumps(weeks)}, scheduler: {{ scheduled: true, jobs: [
  {{ job: "market", role: "calendar", label: "calendar", schedule: "weekdays",
    why_not: null }}] }} }};
let doc;
const ctx = {{ draw: () => {{
  doc = render(market(), {{ actions: [marketView.actions], ctx }});
}} }};
const out = [];
for (const mk of S.state.market) {{
  Object.assign(M, {{ mkweek: mk.key, marketday: null, mkcountries: null, mkimpacts: null }});
  ctx.draw();
  const rows = [];
  for (const day of mk.week) {{
    doc.querySelector(`[data-marketday="${{day.day}}"]`).fire("click");
    if (doc.querySelector(".mkday.selected").dataset.marketday !== day.day) continue;
    rows.push(...doc.querySelectorAll(".mkrow-h b").map((b) => b.textContent));
  }}
  out.push({{ rows, button: doc.querySelector("[data-mkreset]").textContent }});
}}
console.log(JSON.stringify(out));
"""
    drawn = json.loads(subprocess.run([node(), "--input-type=module"], input=script,
                                      capture_output=True, text=True, encoding="utf-8",
                                      timeout=60, check=True).stdout)
    for payload, page in zip(weeks, drawn, strict=True):
        start = datetime.fromtimestamp(midnight(date.fromisoformat(payload["from_day"])), UTC)
        cli = [e["title"] for e in upcoming_data(conn, now=start, days=7,
                                                 everything=False)["events"]]
        assert (page["rows"], page["button"]) == (cli, f"Default ({len(cli)})"), payload["label"]
        assert payload["default_events"] == len(cli)
    assert sum(len(page["rows"]) for page in drawn) == 3


def test_events_are_stamped_with_the_source_that_issued_them(conn):
    """The identity is (source, event_id), so the source has to be on the row.

    Same reason `trades` carries `broker`: an id belongs to the feed that issued
    it. A second feed numbering an event the same way must not overwrite this
    one's row.
    """
    store_events(conn, parse_events(FEED))
    sources = {r["source"] for r in conn.execute("SELECT source FROM market_events")}
    assert sources == {FOREXFACTORY}

    # The same events under another source coexist rather than colliding.
    events = parse_events(FEED)
    replace_span(conn, "othercal", events, events[0].starts_at, events[-1].starts_at + 1)
    total = conn.execute("SELECT COUNT(*) AS n FROM market_events").fetchone()["n"]
    assert total == 2 * len(FEED), "a second feed overwrote the first's rows"


# --------------------------------------------------------------- rate limiting
#
# The feed sits behind Cloudflare, which answers 429 with `retry-after: 92`
# after a handful of requests and keeps refusing for minutes. The question is
# whether a caller can tell that apart from the feed having changed shape.


def test_a_missing_retry_after_falls_back_rather_than_crashing(monkeypatch):
    """The header is the server's courtesy, not a guarantee.

    Guessing short is harmless, because the request is simply refused again, so a
    missing or unparseable value must not turn a back-off into a traceback.
    """
    import urllib.error

    from optjournal import net
    from optjournal.events import Refreshed

    for headers in ({}, {"retry-after": "soon"}):
        def limited(*_a, _h=headers, **_k):
            raise urllib.error.HTTPError("u", 429, "Too Many", _h, None)

        monkeypatch.setattr(net.urllib.request, "urlopen", limited)
        with pytest.raises(RateLimited) as caught:
            fetch_calendar_week()
        said = Refreshed(0, caught.value, caught.value).said
        assert said is not None and "retry in 60s" in said


@pytest.mark.parametrize("ahead", ["listed", "failed"])
def test_a_rate_limited_refresh_says_rate_limited_once(ahead):
    """The detail is the line the market job logs (`jobs._market`)."""
    from optjournal.events import Ahead, Placing, Refreshed

    days = (Ahead(5, 15, Placing(-1, -4)) if ahead == "listed"
            else FetchError("nasdaq: URLError: down"))
    done = Refreshed(0, RateLimited("ff: HTTP 429", status=429, retry_after="92"), days)
    assert done.detail.count("rate limit") == 1, done.detail
    assert done.detail.startswith("the calendar feed is rate limiting; retry in 92s; ")


# ------------------------------------------------------------- the 0DTE strip
#
# What the 0DTE tab shows beside its ladder: the session's US releases, ranked by
# the journal's tier with the feed's grade breaking ties, and the Fed's speakers
# as one chip. A rule that can be wrong while the strip renders perfectly.


def _ev(at: str, country: str, title: str, impact: str) -> StoredEvent:
    """One stored row on Wednesday 21 Oct 2026, at `at` New York time."""
    hh, mm = (int(part) for part in at.split(":"))
    when = datetime(2026, 10, 21, hh, mm, tzinfo=MARKET_TZ)
    return StoredEvent(source=FOREXFACTORY, event_id=title, starts_at=int(when.timestamp()),
                       country=country, title=title, impact=impact, forecast=None,
                       previous=None)


def _strip(*rows: tuple[str, str, str, str]) -> tuple[list[Chip], int]:
    return session_events([_ev(*row) for row in rows])


#: A day the reference implementation's own calendar describes as "Fed speakers
#: (Barkin, others)". This journal's feed has eight US rows for it, seven graded
#: Low and four of them the same event four times, plus the rest of the world,
#: which this tab is not about.
DAY = [
    ("03:30", "CHF", "SNB Monetary Policy Assessment", "High"),
    ("04:00", "EUR", "ECB Economic Bulletin", "Low"),
    ("04:10", "USD", "FOMC Member Williams Speaks", "Low"),
    ("05:30", "GBP", "MPC Member Dhingra Speaks", "Low"),
    ("08:30", "USD", "Current Account", "Low"),
    ("08:30", "USD", "FOMC Member Barkin Speaks", "Low"),
    ("08:30", "USD", "Unemployment Claims", "Medium"),
    ("08:50", "USD", "FOMC Member Hammack Speaks", "Low"),
    ("10:00", "USD", "New Home Sales", "Low"),
    ("10:10", "USD", "FOMC Member Paulson Speaks", "Low"),
    ("10:30", "USD", "Natural Gas Storage", "Low"),
]


def test_the_strip_is_us_releases_only_ranked_by_what_moves_the_index():
    shown, _hidden = _strip(*DAY)
    assert len(shown) == 4, "four chips, then the strip counts instead"
    assert shown[0].title == "Unemployment Claims", "the only Medium leads"
    assert not any(word in chip.title for chip in shown for word in ("SNB", "ECB", "MPC")), (
        "a Swiss rate decision is not news on a tab that sells SPX")
    assert [chip.at for chip in shown[1:]] == ["04:10", "08:30", "10:00"], (
        "time breaks a tie, so same-grade rows read in the order the session meets them")


def test_four_fed_speakers_are_one_chip_named_and_counted():
    """The FIRST speaker names the chip, because the time beside it is also the
    first. A label reading "Barkin" over "04:10" would describe two different
    events. Without the merge, speakers fill the three chips after Unemployment
    Claims and every other release is hidden."""
    shown, hidden = _strip(*DAY)
    fed = next(chip for chip in shown if chip.count > 1)
    assert (fed.title, fed.count, fed.at) == ("Fed speakers (Williams, +3)", 4, "04:10")
    assert hidden == 1
    assert [chip.title for chip in shown] == [
        "Unemployment Claims", "Fed speakers (Williams, +3)", "Current Account",
        "New Home Sales"]


def test_a_group_takes_the_highest_grade_and_the_best_tier_any_member_carries():
    """A Chair is not a Low because a president was, nor tier 2, and the group
    still starts when the first one speaks."""
    (chip,), _ = _strip(("09:00", "USD", "FOMC Member Barkin Speaks", "Low"),
                        ("14:00", "USD", "Fed Chairman Warsh Speaks", "High"))
    assert (chip.title, chip.impact, chip.tier, chip.at) == (
        "Fed speakers (Barkin, +1)", "High", 1, "09:00")


def test_a_chip_says_what_its_tier_means_whichever_tier_the_ranking_gives():
    """The strip prints a chip's tier in the server's words, so every tier the
    ranking can give, a matched title's or an unmatched one's by its grade, is
    worded beside its patterns."""
    shown, _ = _strip(("08:30", "USD", "CPI m/m", "Low"),
                      ("09:00", "USD", "Unheard Index", "High"),
                      ("10:00", "USD", "Unheard Survey", "Low"))
    assert [(chip.tier, chip.payload()["tier_says"]) for chip in shown] == [
        (1, "the session is about this"), (2, "moves the open, or the range"),
        (3, "background")]


def test_one_speaker_keeps_the_feeds_own_wording():
    """The journal invents no title it was not given: a group of one is not a group."""
    shown, _ = _strip(("08:30", "USD", "FOMC Member Barkin Speaks", "Low"),
                      ("10:00", "USD", "New Home Sales", "Low"))
    assert [(chip.title, chip.count) for chip in shown] == [
        ("FOMC Member Barkin Speaks", 1), ("New Home Sales", 1)]


def test_a_rate_decision_is_never_folded_into_the_speakers():
    """The one release that reprices the whole curve must not disappear into a chip
    captioned "speakers", so the match is on the verb, narrowly."""
    shown, _ = _strip(("14:00", "USD", "FOMC Statement", "High"),
                      ("14:00", "USD", "Federal Funds Rate", "High"),
                      ("14:30", "USD", "FOMC Press Conference", "High"),
                      ("09:00", "USD", "FOMC Member Barkin Speaks", "Low"),
                      ("11:00", "USD", "FOMC Member Hammack Speaks", "Low"))
    assert [chip.title for chip in shown] == [
        "FOMC Statement", "Federal Funds Rate", "FOMC Press Conference",
        "Fed speakers (Barkin, +1)"]


def test_only_the_feds_speakers_are_merged():
    """A merge on any "Speaks" would caption this day "Fed speakers (Trump, +3)".
    Other speakers keep their own chip and the feed's own wording."""
    shown, _ = _strip(("09:00", "USD", "President Trump Speaks", "Medium"),
                      ("10:00", "USD", "FOMC Member Barkin Speaks", "Low"),
                      ("12:00", "USD", "Treasury Secretary Bessent Speaks", "Low"),
                      ("13:00", "USD", "Fed Chair Powell Speaks", "High"))
    assert [(chip.title, chip.count) for chip in shown] == [
        ("Fed speakers (Barkin, +1)", 2), ("President Trump Speaks", 1),
        ("Treasury Secretary Bessent Speaks", 1)]


def test_nasdaqs_fed_speakers_fold_into_the_same_group():
    """Nasdaq names a Fed speaker three ways in one week, and its rows reach this
    strip on a Friday evening, before ForexFactory has served Monday. Unmerged, the
    three take three of the four chips."""
    shown, _ = _strip(("09:05", "USD", "FOMC Member Barkin Speaks", "Low"),
                      ("10:00", "USD", "Fed Waller Speaks", "Low"),
                      ("15:30", "USD", "Fed Governor Cook Speaks", "Low"),
                      ("10:00", "USD", "ISM Manufacturing PMI", "High"))
    assert [(chip.title, chip.count) for chip in shown] == [
        ("ISM Manufacturing PMI", 1), ("Fed speakers (Barkin, +2)", 3)]


def test_nasdaqs_titles_rank_as_forexfactorys_own_do():
    """Nasdaq spells the payrolls report, the claims print, sentiment and the Philly
    Fed survey its own way, and each spelling ranks in the tier of ForexFactory's
    row for the same release. ADP's estimate contains the payrolls title and is a
    second-tier print, not the payrolls report."""
    assert tier("Nonfarm Payrolls", "Medium") == tier("Non-Farm Employment Change", "Medium") == 1
    assert tier("Private Nonfarm Payrolls", "Medium") == 3
    assert tier("Initial Jobless Claims", "Medium") == tier("Unemployment Claims", "Medium") == 2
    assert tier("Michigan Consumer Sentiment", "Medium") == 2
    assert tier("Philadelphia Fed Manufacturing Index", "Medium") == 2
    assert tier("ADP Non-Farm Employment Change", "Medium") == 2


def test_an_empty_day_is_empty():
    assert session_events([]) == ([], 0)


def test_the_journals_tier_outranks_the_feeds_grade_which_breaks_ties_inside_it():
    """The feed grades every Fed speaker Low, level with Natural Gas Storage and New
    Home Sales, so a strip sorted on the feed's judgement can put a gas-storage
    number above four regional presidents talking into an FOMC meeting. The tier
    table exists to prevent that."""
    shown, _ = _strip(("10:30", "USD", "Natural Gas Storage", "Low"),
                      ("10:00", "USD", "New Home Sales", "Low"),
                      ("09:00", "USD", "FOMC Member Barkin Speaks", "Low"))
    assert [(chip.title, chip.tier) for chip in shown] == [
        ("FOMC Member Barkin Speaks", 2), ("New Home Sales", 3), ("Natural Gas Storage", 3)]
    shown, _ = _strip(("10:00", "USD", "New Home Sales", "Medium"),
                      ("09:00", "USD", "FOMC Member Barkin Speaks", "Low"))
    assert [chip.title for chip in shown] == ["FOMC Member Barkin Speaks", "New Home Sales"], (
        "a print the feed grades higher still ranks below a higher tier")


def test_policy_and_the_inflation_and_labour_prints_are_the_first_tier():
    shown, _ = _strip(("08:30", "USD", "Unemployment Claims", "Medium"),
                      ("08:30", "USD", "Core PCE Price Index m/m", "High"),
                      ("14:00", "USD", "FOMC Statement", "High"),
                      ("10:00", "USD", "Existing Home Sales", "Low"))
    assert [(chip.title, chip.tier) for chip in shown] == [
        ("Core PCE Price Index m/m", 1), ("FOMC Statement", 1), ("Unemployment Claims", 2),
        ("Existing Home Sales", 3)], "two first-tier prints, then the clock decides"


def test_a_release_this_table_has_never_met_is_neither_buried_nor_promoted_on_a_name():
    shown, _ = _strip(("09:00", "USD", "Emergency Liquidity Facility", "High"),
                      ("09:30", "USD", "Widget Shipments m/m", "Low"),
                      ("08:30", "USD", "CPI m/m", "High"),
                      ("11:00", "USD", "Crude Oil Inventories", "Low"))
    assert [(chip.title, chip.tier) for chip in shown] == [
        ("CPI m/m", 1),
        ("Emergency Liquidity Facility", 2),   # unmatched, but the feed says High
        ("Widget Shipments m/m", 3),           # unmatched and Low: background
        ("Crude Oil Inventories", 3)]


def test_whose_grades_the_rows_are_is_one_sentence_per_case():
    """The Market tab and `optjournal market` print one sentence under their rows:
    the feed's grades, except the rows Nasdaq lists ahead, which this journal graded,
    or this journal's alone when every day shown is listed ahead and a row is."""
    from optjournal.events import attribution
    assert attribution(False, [True]) == "impact is forexfactory's assessment, not this journal's"
    assert attribution(True, [False]) == attribution(False, [True])
    assert attribution(True, [False, True]).endswith(
        ", except rows nasdaq lists for days forexfactory has not published yet, which "
        "this journal graded")
    assert attribution(True, [True, True]).startswith("every day here is listed ahead by nasdaq")


def test_the_report_and_the_tab_judge_every_day_listed_ahead_by_the_days_shown(conn):
    """A Saturday: ForexFactory's week, quiet today, is stored, and Nasdaq lists
    next week's payrolls. Today is not listed ahead, so neither `optjournal market`
    nor the Market tab says every day here is, however few rows are shown."""
    from datetime import timedelta

    from optjournal.events import NASDAQ, MarketEvent, market_data, upcoming_data

    def store(source: str, when: datetime, title: str) -> None:
        stamp = int(when.timestamp())
        replace_span(conn, source, [MarketEvent(f"{source}{stamp}", stamp, "USD", title,
                                                "High", None, None, {})], stamp, stamp + 1)

    store(FOREXFACTORY, datetime(2026, 12, 3, 8, 30, tzinfo=MARKET_TZ), "CPI m/m")
    store(NASDAQ, datetime(2026, 12, 8, 8, 30, tzinfo=MARKET_TZ), "Nonfarm Payrolls")
    saturday = datetime(2026, 12, 5, 10, 0, tzinfo=MARKET_TZ)
    except_ahead = ("impact is forexfactory's assessment, not this journal's, except rows "
                    "nasdaq lists for days forexfactory has not published yet, which this "
                    "journal graded")
    assert upcoming_data(conn, now=saturday, days=7, everything=False)["attribution"] == (
        except_ahead)
    assert market_data(conn, now=saturday, week=0)["attribution"] == (
        "impact is forexfactory's assessment, not this journal's")
    sunday = saturday + timedelta(days=1)
    assert upcoming_data(conn, now=sunday, days=7, everything=False)["attribution"] == (
        market_data(conn, now=saturday, week=1)["attribution"])
    assert market_data(conn, now=saturday, week=1)["attribution"].startswith(
        "every day here is listed ahead by nasdaq")
