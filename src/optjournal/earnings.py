"""The next earnings date for a symbol, from Nasdaq's public analyst endpoint.

A leaf like ``marketdata``: it knows how to ask and how to read the answer. No
database, no journal shapes, no page.

WHERE THE DATE COMES FROM. ``api.nasdaq.com/api/analyst/{symbol}/earnings-date``
answers with Zacks Investment Research's next date, and it says which KIND of date
it is, in words. Two shapes, both measured against the live endpoint:

* CONFIRMED -- "is expected* to report earnings on 10/01/2026 after market
  close". The company has announced it, and the sentence carries the timing.
* ESTIMATED -- "is estimated to report earnings on 10/28/2026. The upcoming
  earnings date is derived from an algorithm based on a company's historical
  reporting dates." A guess from the cadence, which can move when the company
  announces.

A fund has no earnings: SPY answers ``rCode`` 400 with no data, which is an answer
(``None``) rather than a failure. Every other ``rCode`` but 200 (a 429 when
throttled, a 500) is a failure, and so is a reply that does not read as a date
(`net.Malformed`), raised so the caller keeps the date it has.

Nasdaq rather than Yahoo, whose endpoints this journal reaches carry no earnings
date: the chart meta block has no earnings key, its ``events`` parameter serves
dividends and splits, and ``quoteSummary`` answers 401.

Not the only feed: for a symbol this one has no date for, or could not be asked
about, tastytrade's is used where the reader has connected it
(`tasty.fetch_reports`, `watchlist.refresh_earnings`).

AFTER A REPORT, NEITHER MAY HAVE ONE. Measured on 2026-12-21: for weeks after a
company reports, Nasdaq answers "Zacks ... hasn't provided us with the upcoming
earnings report date" and tastytrade still lists the report just made (NVDA,
reported 2026-11-17, had no next date from either). Nasdaq's
``earnings-surprise`` endpoint lists the last four report days, and a company
reports a quarter a year on, on the same weekday, so `parse_history` estimates
the next one from them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from optjournal.net import FetchError, Malformed, get_json, nasdaq_code

_URL = "https://api.nasdaq.com/api/analyst/{symbol}/earnings-date"
_HISTORY_URL = "https://api.nasdaq.com/api/company/{symbol}/earnings-surprise"
_ON = re.compile(r"report earnings on\s+(\d{2})/(\d{2})/(\d{4})")

#: When in the day a report is released, in the words the watchlist stores and
#: prints whichever feed said it: Nasdaq's sentence here, tastytrade's codes in
#: `tasty`.
BEFORE_OPEN = "before open"
DURING_HOURS = "during market hours"
AFTER_CLOSE = "after close"

_REPORTED = re.compile(r"(\d{1,2})/(\d{1,2})/(\d{4})")

#: A year in whole weeks, so the estimate lands on the weekday the company reports.
YEAR_ON = timedelta(weeks=52)

_TIMING = {"before market open": BEFORE_OPEN, "after market close": AFTER_CLOSE}


@dataclass(frozen=True)
class Earnings:
    """One symbol's next earnings date and what kind of date it is."""

    #: ISO day, YYYY-MM-DD.
    day: str
    #: True when the company has announced it; False for an estimate.
    confirmed: bool
    #: `BEFORE_OPEN`, `DURING_HOURS` or `AFTER_CLOSE`, or None when the source
    #: does not say.
    timing: str | None


def parse_earnings(payload: Any) -> Earnings | None:
    """Read one reply: its date, or None for a symbol with no earnings (a fund).

    The reply's own code (`net.nasdaq_code`) decides between an answer and a
    failure. 400 is the documented "no earnings" answer (SPY). Any other code
    but 200, a 429 when throttled, a 500 or none at all, raises, and so does a
    reply with no date this can read: read as "no earnings", either would wipe a
    stored date that is still right.
    """
    if not isinstance(payload, dict):
        raise Malformed("response was not an object")
    code = nasdaq_code(payload)
    if code == "400":
        return None
    if code != "200":
        raise FetchError(f"Nasdaq answered rCode {code}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise Malformed("response carried no data")
    text = str(data.get("reportText") or "")
    found = _ON.search(text)
    if not found:
        raise Malformed(f"no earnings date in {text!r}")
    month, day, year = (int(part) for part in found.groups())
    try:
        iso = date(year, month, day).isoformat()
    except ValueError:
        raise Malformed(f"{found.group(0)!r} is not a day") from None
    lowered = text.lower()
    timing = next((word for phrase, word in _TIMING.items() if phrase in lowered), None)
    # "estimated" is the source's own word for a cadence guess; a confirmed date
    # reads "expected*" and carries its timing.
    return Earnings(day=iso, confirmed="estimated to report" not in lowered,
                    timing=timing)


def fetch_earnings(symbol: str) -> Earnings | None:
    """One symbol's next earnings date, or None when it has none."""
    name = symbol.strip().upper()
    return parse_earnings(get_json(_URL.format(symbol=name), what=f"{name} earnings"))


def parse_history(payload: Any, today: date) -> Earnings | None:
    """An estimate of the next report: the soonest of the listed report days, a
    year on, that is not already past. None for a symbol with no history (a fund
    answers "No record found" with no data) or none still ahead.

    The soonest rather than the oldest row a year on, so a table that has not yet
    listed the report just made (its oldest row then five quarters back, a year on
    already past) still estimates the next one.
    """
    if not isinstance(payload, dict):
        raise Malformed("response was not an object")
    code = nasdaq_code(payload)
    if code != "200":
        raise FetchError(f"Nasdaq answered rCode {code}")
    data = payload.get("data")
    if data is None:
        return None
    table = data.get("earningsSurpriseTable") if isinstance(data, dict) else None
    rows = table.get("rows") if isinstance(table, dict) else None
    if not isinstance(rows, list):
        raise Malformed("response carried no report table")
    ahead: list[date] = []
    for row in rows:
        found = _REPORTED.fullmatch(str(row.get("dateReported") or "")) \
            if isinstance(row, dict) else None
        if not found:
            continue
        month, day, year = (int(part) for part in found.groups())
        try:
            next_one = date(year, month, day) + YEAR_ON
        except ValueError:
            continue
        if next_one >= today:
            ahead.append(next_one)
    return Earnings(day=min(ahead).isoformat(), confirmed=False, timing=None) \
        if ahead else None


def fetch_history(symbol: str, today: date) -> Earnings | None:
    """An estimate of one symbol's next earnings date from its past report days."""
    name = symbol.strip().upper()
    return parse_history(get_json(_HISTORY_URL.format(symbol=name),
                                  what=f"{name} earnings history"), today)
