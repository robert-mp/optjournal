"""The earnings date parser, against replies captured from Nasdaq itself.

Fixtures rather than a network call. The three shapes that matter were saved from
the live endpoint on 2026-09-29, and each is one branch of `parse_earnings`.

WHY THE THREE. A CONFIRMED date reads "is expected* to report earnings on
10/01/2026 after market close". The company has announced it, and the sentence
carries the timing. An ESTIMATED one reads "is estimated to report earnings on
10/28/2026" and is Zacks' guess from past reporting dates, which moves when the
company announces; printing it as a date would be a guess wearing a date's
clothes. A FUND has no earnings at all, and the endpoint says so with a 400 and no
data block, which is an ANSWER rather than a failure.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from optjournal.earnings import parse_earnings
from optjournal.net import FetchError, Malformed

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "earnings"


def _reply(name: str):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def test_an_announced_date_is_confirmed_and_carries_its_timing():
    found = parse_earnings(_reply("NKE"))
    assert found is not None
    assert (found.day, found.confirmed, found.timing) == (
        "2026-10-01", True, "after close")


def test_zacks_estimate_is_marked_as_an_estimate():
    """The distinction the column depends on: this date can move."""
    found = parse_earnings(_reply("TSLA"))
    assert found is not None
    assert (found.day, found.confirmed) == ("2026-10-28", False)


def test_a_fund_has_no_earnings_and_that_is_an_answer():
    """SPY answers rCode 400 and no data block. That is None, not a raise, since a
    fund reporting earnings would be the surprise."""
    assert parse_earnings(_reply("SPY")) is None


@pytest.mark.parametrize("data", [
    {"reportText": "no date in this sentence"},
    {"reportText": "report earnings on 13/45/2026"},
    None,
])
def test_an_unreadable_reply_is_a_failure_not_an_absence(data):
    """Only the documented no-earnings reply (400, a fund) says there is none. A
    reply this cannot read says nothing, and read as "no earnings" it would wipe
    a stored date that is still right. An impossible date (13/45) is not stored
    either, as a countdown to it would be arithmetic over a day that does not
    exist."""
    with pytest.raises(Malformed):
        parse_earnings({"data": data, "status": {"rCode": 200}})


def test_a_reply_that_is_not_an_object_is_loud():
    """A malformed reply is a broken source, not an absent date, and the two have
    different remedies."""
    with pytest.raises(FetchError):
        parse_earnings("<html>403</html>")


@pytest.mark.parametrize("code", [429, 500, 503])
def test_an_error_reply_is_a_failure_not_an_absence(code):
    """Nasdaq answers a throttled or failed request with HTTP 200, a non-200
    `rCode` and no data. Read as "no earnings", that would wipe a stored date, so
    only the documented no-earnings reply (400, a fund) is an absence."""
    payload = {"data": None, "message": None,
               "status": {"rCode": code, "bCodeMessage": None}}
    with pytest.raises(FetchError, match=str(code)):
        parse_earnings(payload)



def test_a_status_with_no_code_is_a_failure_not_an_answer():
    """A status block whose `rCode` is null or missing is no success: only a 200
    vouches for a reply, so its date is not taken."""
    payload = {"data": {"reportText": "Nike is expected* to report earnings on "
                                      "10/01/2026 after market close."},
               "status": {"rCode": None, "bCodeMessage": None}}
    with pytest.raises(FetchError, match="rCode None"):
        parse_earnings(payload)


def test_a_reply_with_no_status_is_a_failure_not_an_answer():
    """Nasdaq answers HTTP 200 for a refusal too, so only its `rCode` 200 vouches
    for a reply, as the calendar reads its own: a reply stating none is not one."""
    payload = {"data": {"reportText": "Nike is expected* to report earnings on "
                                      "10/01/2026 after market close."}}
    with pytest.raises(FetchError, match="rCode None"):
        parse_earnings(payload)


def test_history_estimates_the_next_report_a_year_after_the_same_quarter():
    """NVDA's table, saved 2026-12-21, when neither feed had its next date: it
    reported 2/25/2026, so the next is a year on, the same weekday."""
    from datetime import date

    from optjournal.earnings import parse_history

    found = parse_history(_reply("NVDA-history"), date(2026, 12, 21))
    assert found is not None
    assert (found.day, found.confirmed, found.timing) == ("2027-02-24", False, None)


def test_history_still_estimates_when_the_table_lags_the_last_report():
    """The table not yet listing the report just made: its oldest row a year on is
    already past, and the next anniversary is the one estimated."""
    from datetime import date

    from optjournal.earnings import parse_history

    rows = [{"dateReported": d} for d in ("9/23/2026", "6/25/2026", "3/20/2026", "12/17/2025")]
    reply = {"data": {"earningsSurpriseTable": {"rows": rows}}, "status": {"rCode": 200}}
    found = parse_history(reply, date(2026, 12, 21))
    assert found is not None and found.day == "2027-03-19"


def test_a_fund_has_no_history_and_that_is_an_answer():
    from datetime import date

    from optjournal.earnings import parse_history

    reply = {"data": None, "status": {"rCode": 200, "bCodeMessage": [
        {"code": 1002, "errorMessage": "No record found."}]}}
    assert parse_history(reply, date(2026, 12, 21)) is None
    with pytest.raises(FetchError):
        parse_history({"data": None, "status": {"rCode": 429}}, date(2026, 12, 21))
