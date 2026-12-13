"""The clock: the one read of the wall clock, the stored stamp, the market's zone
and the conversions stated against it.

Nothing here opens a database or reads a bar, so a test that needs the `conn`
fixture is testing something other than the clock.
"""

from __future__ import annotations

import ast
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from conftest import ROOT

from optjournal import clock as wall
from optjournal.clock import (
    MARKET_TZ,
    epoch_et,
    et_day,
    expiry_epoch,
    in_session,
    last_settle,
    parse_day,
    parse_stamp,
)

#: The calls that read the wall clock, by what they resolve to.
_WALL_READS = {"datetime.datetime.now", "datetime.datetime.utcnow", "datetime.datetime.today",
               "datetime.date.today", "time.time", "time.time_ns"}


def _wall_reads(source: str) -> list[str]:
    """Where `source` reads the wall clock itself, or imports `clock.now` by name,
    which the suite's `clock` fixture could then not stop."""
    tree = ast.parse(source)
    names: dict[str, str] = {}
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update((a.asname or a.name, a.name) for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module in ("datetime", "time"):
            names.update((a.asname or a.name, f"{node.module}.{a.name}") for a in node.names)
        elif isinstance(node, ast.ImportFrom) and (node.module or "").endswith("clock"):
            found += [f"{node.lineno}: imports now by name" for a in node.names
                      if a.name == "now"]

    def dotted(expr: ast.expr) -> str:
        if isinstance(expr, ast.Name):
            return names.get(expr.id, expr.id)
        if isinstance(expr, ast.Attribute):
            return f"{dotted(expr.value)}.{expr.attr}"
        return ""

    found += [f"{node.lineno}: {dotted(node.func)}()" for node in ast.walk(tree)
              if isinstance(node, ast.Call) and dotted(node.func) in _WALL_READS]
    return found


def test_the_wall_clock_is_read_only_through_clock_now():
    """One read, so one payload holds one notion of now and the suite stops time in
    one place. Monotonic timers are not the wall clock, and stay where they are."""
    files = [*sorted((ROOT / "src" / "optjournal").glob("*.py")), ROOT / "launcher" / "app.py"]
    assert _wall_reads((ROOT / "src" / "optjournal" / "clock.py").read_text(encoding="utf-8")), (
        "the scanner finds the one read `clock.py` makes, so an empty result below means none")
    reads = {path.name: found for path in files if path.name != "clock.py"
             if (found := _wall_reads(path.read_text(encoding="utf-8")))}
    assert reads == {}, (
        "these read the wall clock themselves; ask `clock.now()`, `clock.stamp()`, "
        f"`clock.file_stamp()` or `clock.today()` instead: {reads}")


def test_the_stored_stamp_is_utc_to_the_second_with_its_offset():
    """The spelling every stored stamp already has, because stored stamps are
    compared as text and a released journal holds thousands of them."""
    moment = datetime(2026, 10, 21, 14, 0, 7, 654321, tzinfo=MARKET_TZ)
    assert wall.stamp(moment) == "2026-10-21T18:00:07+00:00"
    assert wall.stamp(moment) == moment.astimezone(UTC).isoformat(timespec="seconds")
    assert wall.stamp(datetime(2026, 1, 1, 12, tzinfo=timezone(timedelta(hours=5)))) == (
        "2026-01-01T07:00:00+00:00")
    assert parse_stamp(wall.stamp(moment)) == moment.replace(microsecond=0)


def test_a_filed_instant_is_its_utc_second():
    moment = datetime(2026, 10, 21, 14, 0, 7, 654321, tzinfo=MARKET_TZ)
    assert wall.file_stamp(moment) == "20261021T180007Z"


def test_each_reading_takes_now_from_the_clock(clock):
    """`stamp`, `file_stamp` and `today` read the clock they are given, else `now`."""
    clock["t"] = datetime(2026, 11, 1, 0, 30, tzinfo=UTC)
    assert wall.now() == clock["t"]
    assert (wall.stamp(), wall.file_stamp(), wall.today()) == (
        "2026-11-01T00:30:00+00:00", "20261101T003000Z", date(2026, 10, 31))


def _utc_day(day: str) -> int:
    """Epoch seconds for a YYYY-MM-DD day read as UTC.

    Built without `clock.py`, so the test that uses it does not check the module
    against itself.
    """
    return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC).timestamp())


def test_journal_stamps_are_read_as_us_eastern():
    """The data settles the zone. Stockholm fills land at 03:19-10:57 and a Korean
    fill at 20:03, inside those exchanges' sessions in ET and outside them in UTC.
    A wrong zone would put every entry marker four hours off the line it marks.
    """
    # 10:35 EDT is 14:35Z in July (UTC-4) and 15:35Z in January (UTC-5).
    assert epoch_et("2026-07-24 10:35:01") == 1784903701
    summer = datetime.fromtimestamp(epoch_et("2026-07-24 10:35:00"), UTC)
    winter = datetime.fromtimestamp(epoch_et("2026-01-15 10:35:00"), UTC)
    assert (summer.hour, winter.hour) == (14, 15), "DST is not being applied"


@pytest.mark.parametrize("stamp", [None, "", "nonsense", "24/07/2026"])
def test_an_unparseable_stamp_is_none_not_zero(stamp):
    """Epoch zero is 1970, which would place a marker at the far left of every
    chart rather than nowhere.
    """
    assert epoch_et(stamp) is None


def test_a_stamp_anywhere_in_an_et_day_names_its_session_and_its_open():
    """The source stamps an option's daily bar at 04:00Z (midnight ET) and its
    underlying's at 13:30Z (the session open), and both stand for one session:
    one ET day, at whose open each is stored."""
    day = _utc_day("2026-07-27")
    option, underlying = day + 4 * 3600, day + 13 * 3600 + 1800
    assert et_day(option) == et_day(underlying) == "2026-07-27"
    assert wall.session_open(option) == wall.session_open(underlying) == underlying


def test_the_cached_helpers_stay_pure_across_a_dst_boundary():
    """`et_day` and `expiry_epoch` are `functools.cache`d, so they must stay pure.

    Each is keyed on one scalar and reads no clock, no database and no global,
    which is what makes caching it safe. The ET offset changes across a DST
    boundary (EDT is UTC-4, EST UTC-5), so a fixed offset would answer one of
    `edt` and `est` wrongly, and a cache keyed on anything coarser than the exact
    timestamp, such as its UTC day, would answer one of `eve` and `edt` wrongly.
    The account has held positions across two such boundaries.
    """
    # Half an hour either side of midnight, where a fixed offset names the wrong day.
    edt = int(datetime(2026, 7, 1, 0, 30, tzinfo=MARKET_TZ).timestamp())
    est = int(datetime(2026, 1, 15, 23, 30, tzinfo=MARKET_TZ).timestamp())
    eve = edt - 3600
    assert datetime.fromtimestamp(eve, UTC).date() == datetime.fromtimestamp(edt, UTC).date()
    assert (et_day(eve), et_day(edt), et_day(est)) == ("2026-06-30", "2026-07-01", "2026-01-15")
    # A cached function must still accept the None the payload really carries.
    assert expiry_epoch(None) is None and expiry_epoch("") is None


def test_an_expiry_lands_on_the_sixteen_hundred_close_of_its_iso_day():
    """Every stored expiry is YYYY-MM-DD, and that is the one spelling read."""
    assert expiry_epoch("20260904") is None
    assert expiry_epoch("nonsense") is None
    close = datetime.fromtimestamp(expiry_epoch("2026-09-04"), MARKET_TZ)
    assert (close.hour, close.minute) == (16, 0), "an expiry is the 16:00 ET close"


def test_a_day_is_read_back_only_in_the_spelling_this_journal_writes():
    """`parse_day` accepts `et_day`'s own output and nothing that merely resembles it.

    On this interpreter `date.fromisoformat("20260827")` returns 2026-08-27 and
    `"2026-W35-1"` returns 2026-08-24. Parsing alone would let a typed earnings
    date be stored in a spelling the column has never held, and `20260827` would
    print beside `2026-08-27` in one column, sort differently and read as a number.
    """
    assert parse_day("2026-08-27") == date(2026, 8, 27)
    assert parse_day("  2026-08-27  ") == date(2026, 8, 27), "typed input has spaces"
    for other in ("20260827", "2026-W35-1", "2026-8-27", "27/08/2026"):
        assert parse_day(other) is None, f"{other} is not the spelling we write"
    # Round trip against the function that produces the spelling in the first place.
    noon = int(datetime(2026, 8, 27, 12, tzinfo=MARKET_TZ).timestamp())
    assert parse_day(et_day(noon)) == date(2026, 8, 27)


@pytest.mark.parametrize("text", [None, "", "   ", "2026-13-45", "2026-02-30",
                                  "next thursday"])
def test_a_value_that_is_not_a_day_is_none_rather_than_a_raise(text):
    """None, because two of its three callers read a stored value.

    Both writers validate before storing, so only a hand-edited journal reaches
    this, and a single-user SQLite file invites one. A raise there would take the
    whole payload, and the page, down over one cell.

    `2026-13-45` and `2026-02-30` pass any regex a reader would write and are not
    days, and a countdown to one would be arithmetic over something that does not
    exist.
    """
    assert parse_day(text) is None


def test_the_last_settle_skips_the_weekend_and_waits_for_the_close():
    mon_10 = datetime(2026, 9, 28, 10, 0, tzinfo=MARKET_TZ)
    assert last_settle(mon_10) == datetime(2026, 9, 25, 16, 15, tzinfo=MARKET_TZ)
    mon_17 = datetime(2026, 9, 28, 17, 0, tzinfo=MARKET_TZ)
    assert last_settle(mon_17) == datetime(2026, 9, 28, 16, 15, tzinfo=MARKET_TZ)
    sat = datetime(2026, 9, 26, 12, 0, tzinfo=MARKET_TZ)
    assert last_settle(sat) == datetime(2026, 9, 25, 16, 15, tzinfo=MARKET_TZ)


def test_the_last_close_skips_the_weekend_and_is_the_close_itself_once_it_has_passed():
    def close(when: datetime) -> datetime:
        return datetime.fromtimestamp(wall.last_close(when), MARKET_TZ)
    assert close(datetime(2026, 9, 28, 10, 0, tzinfo=MARKET_TZ)) == datetime(
        2026, 9, 25, 16, 0, tzinfo=MARKET_TZ)
    assert close(datetime(2026, 9, 28, 16, 0, tzinfo=MARKET_TZ)) == datetime(
        2026, 9, 28, 16, 0, tzinfo=MARKET_TZ)
    assert close(datetime(2026, 9, 26, 12, 0, tzinfo=MARKET_TZ)) == datetime(
        2026, 9, 25, 16, 0, tzinfo=MARKET_TZ)
    # The page reads it off the clock it is sent.
    now = datetime(2026, 9, 28, 17, 0, tzinfo=MARKET_TZ)
    assert wall.facts(now)["last_close"] == wall.last_close(now)


@pytest.mark.parametrize("when, live", [
    (datetime(2026, 9, 28, 9, 29, tzinfo=MARKET_TZ), False),   # before the open
    (datetime(2026, 9, 28, 9, 30, tzinfo=MARKET_TZ), True),
    (datetime(2026, 9, 28, 16, 14, tzinfo=MARKET_TZ), True),
    (datetime(2026, 9, 28, 16, 15, tzinfo=MARKET_TZ), False),  # settled
    (datetime(2026, 9, 26, 12, 0, tzinfo=MARKET_TZ), False),   # Saturday
])
def test_the_session_runs_from_the_open_to_the_settle_on_a_weekday(when, live):
    assert in_session(when) is live


def test_a_fetch_stamp_without_a_zone_is_utc_and_a_bad_one_is_none():
    """`fetched_at` is written aware, in UTC. A naive one is read as UTC, the
    zone it was written in, so it compares with an aware settle rather than
    raising; text that is not a stamp is no stamp."""
    assert parse_stamp("2026-09-28T20:20:00") == datetime(2026, 9, 28, 20, 20, tzinfo=UTC)
    assert parse_stamp("2026-09-28T20:20:00+00:00") == parse_stamp("2026-09-28T20:20:00")
    assert parse_stamp("yesterday") is None
    assert parse_stamp(None) is None
    assert wall.read_stamp("2026-09-28T20:20:00") == parse_stamp("2026-09-28T20:20:00")
    with pytest.raises(ValueError):
        wall.read_stamp("yesterday")


def test_a_session_follows_the_weekend_and_a_holiday_is_a_weekday_like_any_other():
    """The calendar is weekdays only: Friday's next session is Monday, and the
    Monday of Labor Day (7 September 2026) is one weekday between two sessions."""
    friday, saturday = date(2026, 9, 25), date(2026, 9, 26)
    assert (wall.next_session(friday), wall.next_session(saturday)) == (
        date(2026, 9, 28), date(2026, 9, 28))
    assert not wall.is_trading_day(saturday) and wall.is_trading_day(friday)
    assert wall.sessions_between(friday, date(2026, 9, 28)) == 0
    assert wall.sessions_between(date(2026, 9, 4), date(2026, 9, 8)) == 1
    assert wall.sessions_between(date(2026, 9, 28), date(2026, 10, 2)) == 3


def test_a_week_starts_on_its_monday():
    assert [wall.week_start(date(2026, 10, d)) for d in (12, 15, 18)] == [
        date(2026, 10, 12)] * 3


def test_a_day_begins_and_its_session_closes_in_new_york_across_dst():
    """US clocks spring forward on 8 March 2026 at 02:00, so that day begins at 05:00Z
    and the next at 04:00Z, and a winter close is 21:00Z where a summer one is 20:00Z."""
    assert wall.midnight(date(2026, 3, 8)) == int(datetime(2026, 3, 8, 5, tzinfo=UTC).timestamp())
    assert wall.midnight(date(2026, 3, 9)) == int(datetime(2026, 3, 9, 4, tzinfo=UTC).timestamp())
    winter, summer = date(2026, 1, 15), date(2026, 7, 15)
    # An option's daily bar is stamped at midnight ET, an underlying's at the open.
    for day, close in ((winter, 21), (summer, 20)):
        at = int(datetime(day.year, day.month, day.day, close, tzinfo=UTC).timestamp())
        assert wall.session_close(wall.midnight(day)) == at
        assert wall.session_close(wall.midnight(day) + 9 * 3600 + 1800) == at
        assert wall.session_open(wall.midnight(day)) == at - wall.SESSION_S


def test_a_flex_day_and_instant_are_read_in_each_format_a_query_can_be_set_to():
    """IBKR's compact `20260924` and `20260924;101659`, and the dashes, comma and
    colons a Flex query can be set to. A day where an instant goes is its midnight,
    because cash rows send one."""
    assert wall.read_flex_day("20260924") == wall.read_flex_day("2026-09-24") == date(2026, 9, 24)
    for text in ("20260924;101659", "2026-09-24;10:16:59", "20260924, 101659",
                 "2026-09-24,10:16:59"):
        assert wall.read_flex_stamp(text) == datetime(2026, 9, 24, 10, 16, 59), text
    assert wall.read_flex_stamp("20260924") == datetime(2026, 9, 24)


@pytest.mark.parametrize("text", ["", "2026924", "2026-W39-4", "20261324", "20260230",
                                  "24/09/2026", "20260924;1016", "20260924;101659;1"])
def test_anything_else_is_neither_a_flex_day_nor_an_instant(text):
    with pytest.raises(ValueError):
        wall.read_flex_day(text)
    with pytest.raises(ValueError):
        wall.read_flex_stamp(text)


def test_a_stored_value_is_read_as_its_iso_day_and_its_naive_time():
    """`day_of` cuts the ISO day off a date or stamp and refuses any other spelling,
    `parse_stored` reads the wall time a journal stamp states, both None for junk."""
    assert [wall.day_of(v) for v in ("2026-10-21 10:15:00", "2026-10-21", "20261021",
                                     None)] == ["2026-10-21", "2026-10-21", None, None]
    assert wall.parse_stored("2026-10-21 10:15:00") == datetime(2026, 10, 21, 10, 15)
    assert wall.parse_stored("2026-10-21") == datetime(2026, 10, 21)
    assert wall.parse_stored("not a day") is None and wall.parse_stored(None) is None
