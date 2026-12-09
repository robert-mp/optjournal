"""The clock: the one read of the wall clock, how an instant is stored, and the
market's zone with the conversions stated against it.

`now` is the only place this package reads the wall clock. Every other module asks
it, so one payload holds one notion of now and a test stops time in one place.

Every timestamp this journal stores is a local time in ONE zone, and which zone
is a property of the market rather than of any module -- `epoch_et` records the
evidence that settled it from real fills.

A leaf, for the reason `ibkr.py` and `money.py` are: the rule is shared across
layers that must not hold each other, so it lives where every layer can hold it
and depends on nothing itself.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, timedelta
from functools import cache
from typing import TypedDict
from zoneinfo import ZoneInfo

#: The clock every journal timestamp is stated in. See epoch_et for the
#: evidence; it is also the zone the chart labels its x axis in, so fills and
#: bars land on one timeline without conversion.
MARKET_TZ = ZoneInfo("America/New_York")

#: The regular session, in ET: the cash open and the close.
OPEN_H, OPEN_M = 9, 30
CLOSE_H, CLOSE_M = 16, 0
SESSION_S = ((CLOSE_H - OPEN_H) * 60 + CLOSE_M - OPEN_M) * 60

#: When a session's daily bar is final, in ET: the close plus a margin for the
#: source to publish the settled print. Before it, the day's bar is still moving;
#: after it, that bar IS the prior close for the next session.
SETTLE_H, SETTLE_M = 16, 15

#: The end of the window a poll for the session's own fills runs in, in ET: ten
#: minutes past the close, which a Trade Confirmation reports a fill within.
POLL_END_H, POLL_END_M = 16, 10

#: A year in seconds, the unit an option's time to expiry is priced in: 365
#: calendar days. The replay model solves vols with it and the demo prices its
#: synthetic bars with it, so the demo's vols solve back to the ones it drew.
YEAR_S = 365.0 * 86400


def now() -> datetime:
    return datetime.now(UTC)


def stamp(moment: datetime | None = None) -> str:
    """How an instant is stored: UTC to the second, `2026-10-21T18:00:00+00:00`.

    Stored stamps are compared AS TEXT (a daily bar is settled when its
    `fetched_at` is at or past its session's settle, the freshest fetch is
    `MAX(fetched_at)`), which orders them only while every one has this precision
    and this offset.
    """
    return (moment or now()).astimezone(UTC).isoformat(timespec="seconds")


def file_stamp(moment: datetime | None = None) -> str:
    """An instant in a file name, `20261021T180000Z`: the names then sort in the
    order they were written, which pruning by name relies on."""
    return (moment or now()).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def today(moment: datetime | None = None) -> date:
    """The ET calendar day, not the local date."""
    return (moment or now()).astimezone(MARKET_TZ).date()


def is_trading_day(day: date) -> bool:
    """There is no holiday calendar, and each rule that counts sessions tolerates
    a holiday its own way."""
    return day.weekday() < 5


def next_session(day: date) -> date:
    day += timedelta(days=1)
    while not is_trading_day(day):
        day += timedelta(days=1)
    return day


def sessions_between(first: date, last: date) -> int:
    """Trading days strictly between `first` and `last`: both are excluded."""
    return sum(1 for n in range(1, (last - first).days)
               if is_trading_day(first + timedelta(days=n)))


def week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def midnight(day: date) -> int:
    """Epoch seconds at which `day` begins in ET."""
    return int(datetime(day.year, day.month, day.day, tzinfo=MARKET_TZ).timestamp())


def _on_day_of(stamp: int, hour: int, minute: int) -> int:
    """Epoch seconds of `hour`:`minute` ET on the ET day that epoch `stamp` falls in."""
    day = datetime.fromtimestamp(stamp, MARKET_TZ)
    return int(day.replace(hour=hour, minute=minute, second=0, microsecond=0).timestamp())


def session_open(stamp: int) -> int:
    """Epoch seconds of the open (ET) on the ET day that epoch `stamp` falls in."""
    return _on_day_of(stamp, OPEN_H, OPEN_M)


def session_close(stamp: int) -> int:
    """Epoch seconds of the close (ET) on the ET day that epoch `stamp` falls in."""
    return _on_day_of(stamp, CLOSE_H, CLOSE_M)


def poll_end(stamp: int) -> int:
    """Epoch seconds of the poll window's end (ET) on the ET day that epoch `stamp`
    falls in."""
    return _on_day_of(stamp, POLL_END_H, POLL_END_M)


def settle_of(moment: datetime) -> datetime:
    """The settle, as an ET datetime, on the ET day `moment` falls in."""
    return moment.astimezone(MARKET_TZ).replace(
        hour=SETTLE_H, minute=SETTLE_M, second=0, microsecond=0)


def last_settle(now: datetime) -> datetime:
    """The latest weekday settle at or before `now`, in ET.

    NO HOLIDAY CALENDAR, deliberately, and it does not need one: this is the
    moment after which a fetch MUST contain every completed session. On a holiday
    it names a settle nothing happened at, and a fetch after it still returns the
    last real session as newest, which is correct. What it catches is a close
    that was never fetched, such as Thursday's printed on Monday because Friday's
    is missing.
    """
    day = settle_of(now)
    if now < day:
        day -= timedelta(days=1)
    while not is_trading_day(day):
        day -= timedelta(days=1)
    return day


def last_close(now: datetime) -> int:
    """The epoch of the most recent weekday close at or before `now`: what a quote
    stamped no later than it is the close of. No holiday calendar, by
    `last_settle`'s argument."""
    day = now.astimezone(MARKET_TZ).replace(hour=CLOSE_H, minute=CLOSE_M, second=0,
                                            microsecond=0)
    if now < day:
        day -= timedelta(days=1)
    while not is_trading_day(day):
        day -= timedelta(days=1)
    return int(day.timestamp())


def in_session(now: datetime) -> bool:
    """A trading day, from the open (included) to the settle (excluded), ET."""
    et = now.astimezone(MARKET_TZ)
    if not is_trading_day(et):
        return False
    return (et.replace(hour=OPEN_H, minute=OPEN_M, second=0, microsecond=0) <= et
            < settle_of(et))


def in_poll_window(now: datetime) -> bool:
    """A trading day, from the open to the poll's end, both included, ET.

    No holiday calendar: a poll on a holiday finds no new fill and records
    `nothing`, which is the right outcome rather than a failure.
    """
    et = now.astimezone(MARKET_TZ)
    return is_trading_day(et) and (
        et.replace(hour=OPEN_H, minute=OPEN_M, second=0, microsecond=0) <= et
        <= et.replace(hour=POLL_END_H, minute=POLL_END_M, second=0, microsecond=0))


def day_of(value: str | None) -> str | None:
    """The day of a stored date or stamp, which every writer stores ISO, or None."""
    day = str(value or "")[:10]
    return day if len(day) == 10 and day[4] == "-" else None


def parse_stored(value: str | None) -> datetime | None:
    """A stored date or journal timestamp as the naive datetime it spells, or None."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def read_stamp(text: str) -> datetime:
    """A stored stamp as an aware datetime, a naive one read as UTC. Raises
    ValueError for text that is not a stamp, for a reader that trusts its writer."""
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def parse_stamp(text: str | None) -> datetime | None:
    """`read_stamp`, or None when `text` is absent or not a stamp, for a reader
    that must not stop on one bad value."""
    try:
        return read_stamp(text or "")
    except ValueError:
        return None


#: How a Flex reply writes a day, `20260924`, and an instant, the day then `;` and
#: `101659`. A query set to IBKR's other formats writes `2026-09-24`, `,` and
#: `10:16:59`.
_FLEX_DAY = r"\d{8}|\d{4}-\d{2}-\d{2}"
_FLEX_INSTANT = re.compile(rf"({_FLEX_DAY})(?:[;,] *(\d{{6}}|\d{{2}}:\d{{2}}:\d{{2}}))?")


def read_flex_day(text: str) -> date:
    if not re.fullmatch(_FLEX_DAY, text):
        raise ValueError(f"{text!r} is not a day")
    return date.fromisoformat(text)


def read_flex_stamp(text: str) -> datetime:
    """An instant as a Flex reply writes it, as the naive time it states."""
    found = _FLEX_INSTANT.fullmatch(text)
    if found is None:
        raise ValueError(f"{text!r} is not an instant")
    day, at = found.groups()
    return datetime.combine(date.fromisoformat(day), time.fromisoformat(at) if at else time.min)


def epoch_et(stamp: str | None) -> int | None:
    """Epoch seconds from a journal timestamp, read as US EASTERN time.

    Settled from the data rather than assumed, because a wrong zone would put
    every entry marker four hours off the line it marks. Fills carry the local
    time of ONE clock, and three markets agree on which: Nasdaq Stockholm fills
    land 03:19-10:57 (its 09:00-17:30 CET session is 03:00-11:30 ET), a Korean
    fill lands 20:03 (KRX opens 20:00 ET), and every US option fill lands
    09:55-11:24 inside the 09:30-16:00 session. Under UTC, Stockholm's 03:19 and
    Korea's 20:03 are both outside any session those exchanges run.

    ZoneInfo rather than a fixed offset because the account has held positions
    across a DST boundary -- the LEAP spans two -- and EDT is UTC-4 while EST is
    UTC-5.
    """
    if not stamp:
        return None
    text = str(stamp).strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            naive = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return int(naive.replace(tzinfo=MARKET_TZ).timestamp())
    return None


#: Cached: a pure function of one short string, called from inside per-bar loops.
#: Measured over the demo journal, one `build_state` made 1,490 calls against 11
#: distinct expiries. The key space is the expiries the journal has ever held, so
#: it cannot grow with traffic.
@cache
def expiry_epoch(expiry: str | None) -> int | None:
    """Public because `demo.py` prices its synthetic contracts against the same
    expiry instant `replay` solves vol at, a property of the market rather than of
    either caller.
    """
    try:
        day = datetime.strptime(str(expiry or "").strip(), "%Y-%m-%d")
    except ValueError:
        return None
    return int(day.replace(hour=CLOSE_H, minute=CLOSE_M, tzinfo=MARKET_TZ).timestamp())


#: Cached, and this is the one that pays: `zoneinfo` conversion plus `strftime`
#: per call, from inside every bar loop. One `build_state` made 11,446 calls
#: against 1,030 distinct timestamps -- an 11x repeat, and caching both this and
#: `expiry_epoch` took the demo payload from 61ms to 40ms.
#:
#: Unbounded is correct here rather than lazy: the key space is the distinct
#: timestamps of the stored bars (1,291 in the real journal, 1,554 in the demo,
#: growing by roughly fifteen a trading day) and of the calendar's events, and an
#: entry is an int plus a ten-character string. A `maxsize` would add eviction
#: bookkeeping to protect against a few hundred kilobytes.
@cache
def et_day(stamp: int) -> str:
    """The ET calendar date a bar belongs to, as YYYY-MM-DD: the session a daily
    bar is, and the day an hourly one falls in."""
    return datetime.fromtimestamp(stamp, MARKET_TZ).strftime("%Y-%m-%d")


#: The one spelling a day is written in here: `et_day`'s own output, and the format
#: every date column in this journal already holds. Pinned as a pattern as well as
#: parsed, for a MEASURED reason -- on this interpreter (3.12)
#: `date.fromisoformat("20260827")` returns 2026-08-27 and `"2026-W35-1"` returns
#: 2026-08-24, so parsing alone would accept two spellings this journal never
#: writes and a column would then show `20260827` beside `2026-08-27`.
_DAY_SPELLING = re.compile(r"^\d{4}-\d{2}-\d{2}$")

#: `_DAY_SPELLING` as a reader types it.
DAY_FORM = "YYYY-MM-DD"


def parse_day(text: str | None) -> date | None:
    """A YYYY-MM-DD day, or None if that is not what `text` is.

    The date half of `et_day`, and here for the reason every other rule in this
    module is: two layers need it. `watchlist.fields` validates a typed earnings
    date with it, and the watchlist's countdown and the replay's bar window read a
    stored day back through it. Written twice, the rule would drift, and the
    writer would store a date the reader cannot count down to.

    NONE RATHER THAN RAISING, because its readers call it. A payload that raises
    on one unparseable cell takes every tab on the page with it, and a journal is
    an SQLite file a human can edit; the writer validates, so this only has to be
    true of the value it wrote, and honest about anything else.

    A calendar check as well as a format one: `2026-13-45` and `2026-02-30` have the
    right shape and are not days, and a countdown derived from one would be
    arithmetic over something that does not exist.
    """
    stamp = str(text or "").strip()
    if not _DAY_SPELLING.match(stamp):
        return None
    try:
        return date.fromisoformat(stamp)
    except ValueError:
        return None


class Clock(TypedDict):
    """The clock a page judges by (`facts`)."""

    now: int
    today: str
    zone: str
    last_close: int


def facts(now: datetime) -> Clock:
    """The clock a page judges by, so no date or age on it depends on the
    browser's own clock or zone."""
    return {"now": int(now.timestamp()), "today": today(now).isoformat(),
            "zone": str(MARKET_TZ), "last_close": last_close(now)}
