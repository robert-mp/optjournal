"""The public feeds one server asks, as one value: each fetcher, and what it
keeps between asks.

`Feeds()` reaches Yahoo, tastytrade, Nasdaq and ForexFactory; `Feeds.offline()` refuses
every fetch with the `FetchError` a dead network raises, so a server that must
reach nothing (the suite's, a page rendered for checking) is built that way rather
than patched into it. A leaf over the feed leaves.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date
from typing import NoReturn

from optjournal.earnings import Earnings, fetch_earnings, fetch_history
from optjournal.marketdata import Bar, Quote, fetch_bars, fetch_quote, fx_quote
from optjournal.net import FetchError, get_json
from optjournal.tasty import (
    Credentials,
    EarningsReport,
    IvRank,
    exchange,
    fetch_ranks,
    fetch_reports,
)

_FF_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
_NASDAQ_URL = "https://api.nasdaq.com/api/calendar/economicevents?date={day}"


def fetch_calendar_week() -> object:
    """ForexFactory's economic calendar for this week, as it answered, which
    `events.parse_events` reads.

    No local cooldown, unlike `flex.fetch`: this spends nothing against a lockout
    budget and returns the same bytes all week, so a repeat is wasteful rather
    than damaging. But the SERVER rate limits, so a caller that retries in a loop
    will be refused, and the scheduler's daily `market` job (`jobs.py`) is the
    intended caller for that reason.

    Raises `net.RateLimited` on 429, carrying the server's own `retry-after`, so
    the job can tell "try later" from "something changed": a parse failure or a
    404 means something changed and a human should look, while a 429 means nothing
    is wrong. The feed is behind Cloudflare, which answered 429 with
    `retry-after: 92` after a handful of requests and was still limiting three
    minutes later.
    """
    return get_json(_FF_URL, what="ForexFactory's week")


def fetch_calendar_day(day: date) -> object:
    """Nasdaq's economic calendar for `day`, as it answered, which `events` places
    and reads (`events.refresh_ahead`)."""
    return get_json(_NASDAQ_URL.format(day=day.isoformat()),
                    what=f"Nasdaq's calendar for {day}")


def _offline(*_args: object, **_kwargs: object) -> NoReturn:
    raise FetchError("offline: this server reaches no feed")


@dataclass(frozen=True)
class Feeds:
    quote: Callable[[str], Quote] = fetch_quote
    #: `marketdata.fx_quote`'s signature: a currency, then the base it converts into.
    fx: Callable[[str, str], Quote] = fx_quote
    #: `marketdata.fetch_bars`'s signature: a symbol, then `bar_size`, `start`, `end`.
    bars: Callable[..., list[Bar]] = fetch_bars
    #: `tasty.fetch_ranks`: tastytrade's IV rank for each symbol that has one,
    #: in one request, with the reader's own credentials.
    ranks: Callable[[Iterable[str]], dict[str, IvRank]] = fetch_ranks
    #: `tasty.exchange`: whether tastytrade accepts a client secret and refresh
    #: token, asked before a pair is stored.
    tasty_exchange: Callable[[Credentials], tuple[str, float]] = exchange
    earnings: Callable[[str], Earnings | None] = fetch_earnings
    #: `tasty.fetch_reports`: the earnings report tastytrade lists for each symbol
    #: that has one, in one request, for a symbol Nasdaq has no date for.
    reports: Callable[[Iterable[str]], dict[str, EarningsReport]] = fetch_reports
    #: `earnings.fetch_history`: an estimate from past report days, for a symbol
    #: neither feed above has an upcoming date for.
    history: Callable[[str, date], Earnings | None] = fetch_history
    calendar_week: Callable[[], object] = fetch_calendar_week
    calendar_day: Callable[[date], object] = fetch_calendar_day
    #: tastytrade's answers by symbol, a rank or none, with the epoch second each
    #: came (`watchlist.IV_RANK_MAX_AGE_S`).
    iv_ranks: dict[str, tuple[float, IvRank | None]] = field(default_factory=dict)

    @classmethod
    def offline(cls) -> Feeds:
        return cls(quote=_offline, fx=_offline, bars=_offline, ranks=_offline,
                   tasty_exchange=_offline, earnings=_offline, reports=_offline, history=_offline,
                   calendar_week=_offline, calendar_day=_offline)
