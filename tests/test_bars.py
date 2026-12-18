"""Price bars: the parser, the windows, and the write.

No test here touches the network. The parser is exercised against replies built
in the shape the endpoint returns (`_chart`) and the backfill against an injected
fetch, so the suite stays offline and deterministic.
"""

from __future__ import annotations

import json
import sqlite3
import urllib.error
from datetime import UTC, date, datetime, timedelta

import pytest
from conftest import DEMO_STATEMENT, add_statement, as_released, connect_migrated, journal_path

from optjournal import marketdata, net
from optjournal.barplan import (
    EXPIRED_DAYS,
    BackfillOutcome,
    backfill_bars,
    bars_manifest,
    fetch_requests,
    fetch_watch_bars,
)
from optjournal.bars import (
    close_series,
    option_series,
    reference_key,
    session_closes,
    underlying_conids,
    upsert_bars,
    weekly_closes,
)
from optjournal.clock import MARKET_TZ, et_day, midnight, session_open
from optjournal.db import migrate, write
from optjournal.ingest import ingest_file
from optjournal.marketdata import (
    MONEY_REACH,
    Bar,
    BarRequest,
    BarSize,
    OptionParts,
    context_requests,
    money_reach,
    money_strike,
    occ_symbol,
    option_parts,
    option_symbol,
    parse_chart,
    parse_quote,
)
from optjournal.net import FetchError, Malformed, NotFound
from optjournal.replay import (
    CONTEXT_MIN_BARS,
    SNAPSHOT_DRAW_BARS,
    replay_bars,
)
from optjournal.trend import MIN_SETTLED

DAY = 86400


@pytest.fixture()
def conn(conn) -> sqlite3.Connection:
    """A journal holding only the statement row that trade rows hang off."""
    add_statement(conn)
    conn.commit()
    return conn


def _chart(stamps, **columns) -> dict:
    """A response in the shape the endpoint actually returns."""
    return {"chart": {"error": None, "result": [
        {"timestamp": list(stamps), "indicators": {"quote": [dict(columns)]}}
    ]}}


# --------------------------------------------------------------------------
# marketdata: reading the wire
# --------------------------------------------------------------------------

def test_the_live_stub_bar_is_dropped():
    """The source appends a synthetic bar for the moment you asked, stamped at
    that moment rather than on the grid: a 13:17 request returns 09:00, 10:00,
    11:00, 12:00 and then 12:35. Its timestamp is unique per request, so it
    upserts over nothing, and each poll would deposit a fresh phantom bar, seven a
    day per contract polled hourly through a session.
    """
    hour = 3600
    base = 1785_000_000 - (1785_000_000 % hour)   # on the grid by construction
    stamps = [base, base + hour, base + 2 * hour, base + 2 * hour + 2100]
    bars = parse_chart(
        _chart(stamps, open=[1.0] * 4, high=[1.0] * 4, low=[1.0] * 4,
               close=[1.0, 2.0, 3.0, 4.0], volume=[1] * 4),
        symbol="X", bar_size=BarSize.HOURLY,
    )
    assert [b.ts for b in bars] == stamps[:3], "the off-grid stub survived"
    assert [b.close for b in bars] == [1.0, 2.0, 3.0]


def test_the_grid_is_anchored_on_the_first_bar_not_the_clock():
    """An underlying's hourly bars sit on the half hour (09:30 ET), an option's
    on the hour. Anchoring on the first bar, always a real session bar, keeps
    both correct without the parser knowing which asset it is reading, and
    without depending on when it ran, which is what lets a fixture test it.
    """
    hour = 3600
    base = 1785_000_000 - (1785_000_000 % hour) + 1800   # half-past grid
    stamps = [base, base + hour, base + hour + 900]
    bars = parse_chart(
        _chart(stamps, open=[1.0] * 3, high=[1.0] * 3, low=[1.0] * 3,
               close=[1.0] * 3, volume=[1] * 3),
        symbol="X", bar_size=BarSize.HOURLY,
    )
    assert [b.ts for b in bars] == stamps[:2]


#: Three sessions' ET midnights, where the source stamps an option's daily bar.
_MIDNIGHTS = [midnight(date(2026, 8, day)) for day in (3, 4, 5)]


def test_a_daily_bar_is_stamped_at_its_sessions_open_whatever_the_source_stamped():
    """The source stamps an option's daily bar at ET midnight, an underlying's at
    the open and the VIX's before dawn, so each is read stamped at its session's
    open: one session has one stamp in every daily series, which is what joins
    them."""
    stamps = [_MIDNIGHTS[0], _MIDNIGHTS[1] + 3 * 3600, session_open(_MIDNIGHTS[2])]
    bars = parse_chart(_chart(stamps, close=[1.0, 2.0, 3.0]), symbol="X",
                       bar_size=BarSize.DAILY)
    assert [b.ts for b in bars] == [session_open(stamp) for stamp in _MIDNIGHTS]


def test_a_daily_bar_for_a_live_session_is_kept():
    """Daily bars are deliberately NOT grid-filtered. A daily bar for a session
    in progress is legitimately incomplete and the 0DTE tab reads it as the live
    VIX, so filtering it would delete the live point. Two of one session are its
    bar and a newer reading of it, and the newer stands.
    """
    opened = session_open(_MIDNIGHTS[0])
    bars = parse_chart(
        _chart([opened, opened + 123], open=[1.0, 1.0], high=[1.0, 1.0], low=[1.0, 1.0],
               close=[1.0, 2.0], volume=[1, 1]),
        symbol="X", bar_size=BarSize.DAILY,
    )
    assert [(b.ts, b.close) for b in bars] == [(opened, 2.0)]


def test_null_prices_survive_as_null():
    """The rule that outranks the rest. A quiet option strike has no print on
    roughly one session in five; writing 0.0 there would draw the position's
    value collapsing to nothing, which reads as a catastrophic loss rather than
    as a gap.
    """
    bars = parse_chart(
        _chart(_MIDNIGHTS[:2], open=[1.0, None], high=[1.0, None],
               low=[1.0, None], close=[1.0, None], volume=[5, None]),
        symbol="X", bar_size=BarSize.DAILY,
    )
    assert [b.close for b in bars] == [1.0, None]
    assert not any(b.close == 0.0 for b in bars), "a gap became a zero"


def test_an_empty_series_is_an_answer_not_a_failure():
    """Option contracts return a well-formed response with an empty timestamp
    array for every intraday request. That is the source having no data at that
    granularity, not an error and not a bad symbol, so callers can tell the
    two apart.
    """
    assert parse_chart(_chart([]), symbol="X", bar_size=BarSize.HOURLY) == []


def test_a_short_column_pads_rather_than_raising():
    """An incomplete response is a gap, not a fault: indexing a short column
    against the timestamp count would raise instead of recording the hole.
    """
    bars = parse_chart(
        _chart(_MIDNIGHTS, close=[1.0]), symbol="X", bar_size=BarSize.DAILY
    )
    assert [b.close for b in bars] == [1.0, None, None]


def test_bars_come_back_in_time_order():
    later, first, second = _MIDNIGHTS[2], _MIDNIGHTS[0], _MIDNIGHTS[1]
    bars = parse_chart(_chart([later, first, second], close=[3.0, 1.0, 2.0]),
                       symbol="X", bar_size=BarSize.DAILY)
    assert [b.close for b in bars] == [1.0, 2.0, 3.0]


# --------------------------------------------------------------------------
# marketdata: the live quote, from the same response
# --------------------------------------------------------------------------

def _quote_payload(**meta):
    """A chart response carrying only what `parse_quote` reads.

    Shaped from a REAL capture. The live `meta` block holds 25 keys, five of them
    are read, and the field names are copied from the capture rather than guessed:
    `chartPreviousClose`, not `previousClose`, which the response does not carry at
    all. None of the 25 is an implied vol, which is why the panel's gauge carries a
    realised figure.
    """
    return {"chart": {"error": None, "result": [{"meta": dict(meta)}]}}


@pytest.mark.parametrize(("payload", "says"), [
    ({"unexpected": True}, "response was not a chart payload"),
    ({"chart": {"error": {"code": "Not Found"}, "result": None}}, "source reported 'Not Found'"),
    ({"chart": {"error": None, "result": []}}, "response carried no result"),
    ({"chart": {"error": None, "result": "x"}}, "'result' was not a list"),
    ({"chart": {"error": None, "result": ["x"]}}, r"'result'\[0\] was not an object"),
], ids=["not-a-chart", "source-error", "no-result", "results-not-a-list",
        "result-not-an-object"])
def test_both_readers_of_a_chart_reply_refuse_its_envelope_alike(payload, says):
    """Bars and quotes come from one url, so a reply that is not a chart is read
    one way by both, each naming what it asked for."""
    with pytest.raises(Malformed, match=f"^X 1d: {says}$"):
        parse_chart(payload, symbol="X", bar_size=BarSize.DAILY)
    with pytest.raises(Malformed, match=f"^X quote: {says}$"):
        parse_quote(payload, symbol="X")


@pytest.mark.parametrize(("result", "says"), [
    ({"timestamp": 1786114800}, "'timestamp' was not a list"),
    ({"timestamp": ["x"], "indicators": {"quote": [{"close": [1.0]}]}},
     "timestamp 'x' is not a number"),
    ({"timestamp": [1786114800], "indicators": ["x"]}, "'indicators' was not an object"),
    ({"timestamp": [1786114800], "indicators": {"quote": {"close": [1.0]}}},
     "'quote' was not a list"),
    ({"timestamp": [1786114800], "indicators": {"quote": ["x"]}},
     r"'quote'\[0\] was not an object"),
    ({"timestamp": [1786114800], "indicators": {"quote": [{"close": 1.0}]}},
     "'close' was not a list"),
], ids=["timestamp-a-number", "timestamp-text", "indicators-a-list", "quote-an-object",
        "quote-text", "column-a-number"])
def test_bars_of_another_shape_are_a_malformed_reply_not_a_crash(result, says):
    """Every caller of the reader catches a `FetchError`, so that one symbol the
    source answers oddly fails alone, as the iv and earnings readers make theirs.
    A part left out is a gap, and one of another shape is no chart."""
    with pytest.raises(Malformed, match=f"^X 1d: {says}$"):
        parse_chart({"chart": {"error": None, "result": [result]}},
                    symbol="X", bar_size=BarSize.DAILY)


def test_a_quote_whose_meta_is_of_another_shape_is_a_malformed_reply_not_a_crash():
    with pytest.raises(Malformed, match="^X quote: 'meta' was not an object$"):
        parse_quote({"chart": {"error": None, "result": [{"meta": ["x"]}]}}, symbol="X")


#: Stamps a JSON reply can carry that are numbers to Python and no instant: its
#: `json` reads NaN and Infinity, and a second outside the calendar is no day.
_NO_INSTANT = [json.loads("NaN"), json.loads("Infinity"), json.loads("-Infinity"),
               10**15, -10**12]
_NO_INSTANT_IDS = ["nan", "infinity", "-infinity", "year-31690708", "year--29719"]


@pytest.mark.parametrize("bar_size", [BarSize.DAILY, BarSize.HOURLY])
@pytest.mark.parametrize("stamp", _NO_INSTANT, ids=_NO_INSTANT_IDS)
def test_a_bar_stamped_at_no_instant_is_a_malformed_reply_not_a_crash(stamp, bar_size):
    """A stamp is read as the instant its bar is filed under, so one the clock
    cannot place is no chart, as a stamp that is not a number is."""
    with pytest.raises(Malformed,
                       match=rf"^X {bar_size}: timestamp .+ is not (a number|an instant)$"):
        parse_chart(_chart([stamp], open=[1.0], close=[1.0]), symbol="X", bar_size=bar_size)


@pytest.mark.parametrize("stamp", _NO_INSTANT, ids=_NO_INSTANT_IDS)
def test_a_quote_timed_at_no_instant_is_undated(stamp):
    """A quote's time that names no instant is no time, as one that is not a
    number is, so its price goes with it (see `parse_quote`)."""
    quote = parse_quote(_quote_payload(regularMarketPrice=10.0, regularMarketTime=stamp,
                                       chartPreviousClose=9.0), symbol="X")
    assert (quote.price, quote.at, quote.previous_close) == (None, None, 9.0)


@pytest.mark.parametrize("value", [True, "330.9"], ids=["boolean", "string"])
def test_a_figure_that_is_not_a_json_number_is_none_in_bars_and_quotes(value):
    """Every feed reads a figure one way, and only a JSON number is one. To
    Python a boolean is an int and a numeric string parses, so a reader that took
    either would print a price the source did not send as a number."""
    (bar,) = parse_chart(_chart([1786114800], open=[value], close=[value]),
                         symbol="X", bar_size=BarSize.DAILY)
    assert (bar.open, bar.close) == (None, None)
    quote = parse_quote(_quote_payload(regularMarketPrice=value, regularMarketTime=1786114925,
                                       chartPreviousClose=value), symbol="X")
    assert (quote.price, quote.previous_close) == (None, None)


def test_a_quote_carries_the_price_and_when_it_was():
    quote = parse_quote(_quote_payload(
        regularMarketPrice=330.915, regularMarketTime=1786114925,
        chartPreviousClose=311.21, currency="USD",
    ), symbol="TSLA")
    assert (quote.price, quote.at) == (330.915, 1786114925)
    assert quote.previous_close == 311.21


def test_an_undated_price_is_discarded():
    """The rule that makes the live column honest.

    The page's only defence against a stale quote is showing its age, so a price
    with no timestamp would render as live and could be Friday's last trade. Same
    rule as `money.py` applies to a figure whose currency cannot be established:
    drop the number rather than present it unqualified.
    """
    quote = parse_quote(_quote_payload(regularMarketPrice=330.915), symbol="TSLA")
    assert quote.at is None
    assert quote.price is None, "an undated price must not reach the page"


def test_a_quote_carries_the_company_name():
    """The name the watchlist shows beside the symbol, at NO extra request.

    It arrives in the `meta` block this parser reads, which is why it rides on
    `/api/quotes` rather than becoming a stored column: the request is already
    being spent on the price.

    `longName` verbatim, with no cleanup, because a name is the source's fact and
    "improving" it is how one column comes to show two data qualities.
    """
    quote = parse_quote(_quote_payload(
        longName="Dell Technologies Inc.", shortName="Dell Technologies Inc.",
        regularMarketPrice=484.60, regularMarketTime=1786114925,
    ), symbol="DELL")
    assert quote.name == "Dell Technologies Inc."


def test_the_name_falls_back_to_the_short_one_but_prefers_the_long():
    """The order is measured, not stylistic.

    `shortName` is truncated at 31 characters by the source: SPY reads "State Street
    SPDR S&P 500 ETF T" there against the full "...ETF Trust" in `longName`, and on
    a dual-class ticker the two disagree outright (BRK-B: "Berkshire Hathaway Inc.
    New"). So `longName` wins whenever it is there, and the short one is still worth
    more than a bare symbol when it is not.
    """
    both = parse_quote(_quote_payload(
        longName="State Street SPDR S&P 500 ETF Trust",
        shortName="State Street SPDR S&P 500 ETF T",
    ), symbol="SPY")
    assert both.name == "State Street SPDR S&P 500 ETF Trust"

    short_only = parse_quote(
        _quote_payload(shortName="State Street SPDR S&P 500 ETF T"), symbol="SPY"
    )
    assert short_only.name == "State Street SPDR S&P 500 ETF T"


def test_a_nameless_quote_reports_none_so_the_row_shows_its_symbol():
    """None rather than the symbol repeated, or an empty string.

    ZVZZT, the exchange's own test ticker, answers with a price and NO name at
    all, so this is a live case rather than a defensive one. None is what
    lets the row render the bare symbol and lets a later search box say whether
    company search is available yet; a symbol echoed into the name slot would make
    "DELL DELL" look like data.

    An empty or blank string is treated as absent for the same reason, and a
    non-string is refused: a number under a company-name label is the defect shape
    this project keeps hunting.
    """
    assert parse_quote(_quote_payload(regularMarketPrice=26.98), symbol="X").name is None
    assert parse_quote(_quote_payload(longName="   "), symbol="X").name is None
    assert parse_quote(_quote_payload(longName=42), symbol="X").name is None
    # A blank long name must not shadow a usable short one.
    assert parse_quote(
        _quote_payload(longName="", shortName="Coherent Corp."), symbol="COHR"
    ).name == "Coherent Corp."


def test_a_name_survives_an_undated_price():
    """The price is discarded without a timestamp; the name is not.

    Different rules for different facts, and the reason is what each one goes stale
    against: a price is meaningless without its age (outside market hours the source
    keeps serving Friday's), while a company name does not change within a session.
    Tying the two would blank the name on exactly the rows whose price is already
    unusable, which is the reader's worst moment to lose the label.
    """
    quote = parse_quote(_quote_payload(
        longName="Palantir Technologies Inc.", regularMarketPrice=177.32,
    ), symbol="PLTR")
    assert quote.price is None and quote.at is None
    assert quote.name == "Palantir Technologies Inc."


def test_a_quote_for_a_symbol_with_no_meta_is_empty_not_an_error():
    """A known symbol the source has no quote for is an answer, not a failure,
    the same distinction `parse_chart` draws for an empty timestamp array."""
    quote = parse_quote(_quote_payload(), symbol="X")
    assert (quote.price, quote.at, quote.previous_close) == (None, None, None)


def test_occ_symbol_drops_ibkrs_padding():
    """IBKR pads the root to six characters; the source wants it unpadded. Plain
    underlying tickers have no padding, so this is safe to apply to both.
    """
    assert occ_symbol("TSLA  260904P00270000") == "TSLA260904P00270000"
    assert occ_symbol("TSLA") == "TSLA"


# --------------------------------------------------------------------------
# windows
# --------------------------------------------------------------------------

def _ts(day: str) -> int:
    """Epoch seconds at a YYYY-MM-DD day's ET midnight, matching `marketdata.day_epoch`."""
    return midnight(date.fromisoformat(day))


def _option_trade(conn, *, conid, symbol, underlying, ucid, date, trade_id,
                  open_close="O", quantity=-1):
    """One option fill. `open_close`/`quantity` default to a short open, and are
    parameters so a test can close an episode.
    """
    conn.execute(
        "INSERT INTO trades (trade_id, ib_exec_id, transaction_id, account_id,"
        " trade_date, date_time, asset_category, symbol, conid,"
        " underlying_symbol, underlying_conid, open_close, quantity,"
        " trade_price, currency, fx_rate_to_base, raw, source_file,"
        " first_seen_at)"
        " VALUES (?,?,?, 'U1', ?, ?, 'OPT', ?, ?, ?, ?, ?, ?, 1.0,"
        " 'USD', 1.0, '{}', 't.xml', 'now')",
        (trade_id, trade_id, trade_id, date, f"{date} 15:00:00",
         symbol, conid, underlying, ucid, open_close, quantity),
    )
    conn.commit()


#: A fixed "now" so window lengths are arithmetic rather than wall-clock.
_NOW = datetime(2026, 8, 6, 12, 0, tzinfo=UTC)


def test_a_short_open_option_is_asked_for_daily_bars_only(conn):
    """Nothing reads an option's hourly bars: the replay solves its vol from the
    option's DAILY closes and draws the underlying's hourly ones. A short open
    position is the window where an hourly request would be most tempting.
    """
    _option_trade(conn, conid="C1", symbol="AAA  260801P00100000",
                  underlying="AAA", ucid="U1", date="2026-08-03",
                  trade_id="t1")
    options = [r for r in bars_manifest(conn, now=_NOW) if r.kind == "option"]
    assert {r.bar_size for r in options} == {"1d"}
    underlying = {r.bar_size for r in bars_manifest(conn, now=_NOW)
                  if r.kind == "underlying"}
    assert underlying == {"1h", "1d"}, "the replay still draws the underlying hourly"


def test_a_stock_round_trip_has_its_replay_bars_planned(conn):
    """A stock card is replayed as an option card is, on its own symbol's series,
    so its hold is planned too: the series an option on the name keys, and no
    option request, since a stock's chart is its own price."""
    _round_trip(conn, conid="C1", symbol="AAA  260116P00100000", underlying="AAA",
                ucid="UA", opened="2026-01-05", closed="2026-01-09")
    for trade_id, day, open_close, quantity in (("s1", "2026-04-08", "O", 10),
                                                ("s2", "2026-04-16", "C", -10)):
        conn.execute(
            "INSERT INTO trades (trade_id, ib_exec_id, transaction_id, account_id,"
            " trade_date, date_time, asset_category, symbol, conid, underlying_symbol,"
            " open_close, quantity, trade_price, currency, fx_rate_to_base, raw,"
            " source_file, first_seen_at) VALUES (?,?,?, 'U1', ?, ?, 'STK', 'AAA', 'S1',"
            " 'AAA', ?, ?, 100.0, 'USD', 1.0, '{}', 't.xml', 'now')",
            (trade_id, trade_id, trade_id, day, f"{day} 15:00:00", open_close, quantity))
    conn.commit()
    manifest = bars_manifest(conn, now=_NOW)
    held = (_ts("2026-04-08"), _ts("2026-04-17"))
    assert any(r.kind == "underlying" and r.conid == "UA" and r.start <= held[0]
               and r.end >= held[1] for r in manifest), [
        (r.kind, r.conid, r.bar_size, r.start, r.end) for r in manifest]
    assert {r.conid for r in manifest if r.kind == "option"} == {"C1"}


def test_a_stock_the_book_alone_holds_plans_no_series(conn):
    """Holdings replays an option held from before the archive with no fill, and no
    stock: planned, a stock the book alone holds would be years of daily bars
    nothing draws, asked again on every run."""
    from test_history import add_snapshot

    _round_trip(conn, conid="C1", symbol="AAA  260116P00100000", underlying="AAA",
                ucid="UA", opened="2026-01-05", closed="2026-01-09")
    planned = bars_manifest(conn, now=_NOW)
    add_snapshot(conn, "S1", position=10, symbol="AAA", date="2026-07-31", asset="STK")
    conn.commit()
    assert bars_manifest(conn, now=_NOW) == planned


def test_an_option_that_states_no_underlying_asks_for_no_underlying_series(conn):
    """Only a stock is its own underlying: an option row naming none plans its own
    bars and no underlying's, even where its symbol is a name the journal keys."""
    _round_trip(conn, conid="C1", symbol="AAA  260116P00100000", underlying="AAA",
                ucid="UA", opened="2026-01-05", closed="2026-01-09")
    _round_trip(conn, conid="C2", symbol="AAA", underlying=None, ucid=None,
                opened="2026-04-08", closed="2026-04-16")
    manifest = bars_manifest(conn, now=_NOW)
    assert {r.conid for r in manifest if r.kind == "option"} == {"C1", "C2"}
    assert [(r.bar_size, r.start, r.end) for r in manifest
            if r.kind == "underlying" and r.end > _ts("2026-04-01")] == []


def _round_trip(conn, *, conid, symbol, opened, closed, underlying="TSLA",
                ucid="UT"):
    for trade_id, day, open_close, quantity in (
        (f"{conid}-{opened}", opened, "O", -1), (f"{conid}-{closed}", closed, "C", 1),
    ):
        _option_trade(conn, conid=conid, symbol=symbol, underlying=underlying,
                      ucid=ucid, date=day, trade_id=trade_id,
                      open_close=open_close, quantity=quantity)


def _underlying(conn) -> dict[str, list[tuple[int, int]]]:
    """The underlying's windows per bar size, oldest first."""
    out: dict[str, list[tuple[int, int]]] = {}
    for r in bars_manifest(conn, now=_NOW):
        if r.kind == "underlying":
            out.setdefault(r.bar_size, []).append((r.start, r.end))
    return {size: sorted(windows) for size, windows in out.items()}


def test_a_window_opens_and_closes_at_new_york_midnight(conn):
    """Fills are stamped in ET, so the day a fill falls on begins at ET midnight:
    read at UTC midnight, every window opened at 20:00 the evening before its pad."""
    _round_trip(conn, conid="C1", symbol="TSLA  260807P00300000",
                opened="2026-07-20", closed="2026-07-22")
    (window,) = [r for r in bars_manifest(conn, now=_NOW) if r.kind == "option"]
    assert (window.start, window.end) == (midnight(date(2026, 7, 16)),
                                          midnight(date(2026, 7, 26)))


def test_overlapping_windows_on_one_underlying_are_one_request(conn):
    """Two short holds a few days apart pad into one span, so they are fetched as
    one window rather than twice over the same days.
    """
    _round_trip(conn, conid="C1", symbol="TSLA  260807P00300000",
                opened="2026-07-20", closed="2026-07-22")
    _round_trip(conn, conid="C2", symbol="TSLA  260814P00300000",
                opened="2026-07-27", closed="2026-07-29")
    windows = _underlying(conn)
    assert windows == {"1h": [(_ts("2026-07-16"), _ts("2026-08-02"))],
                       "1d": [(_ts("2026-07-16"), _ts("2026-08-02"))]}, windows


def test_windows_years_apart_stay_apart_and_an_old_one_is_not_hourly(conn):
    """A 5-day put from an imported 2023 statement and one open today are two
    windows, not one from 2023 to now. Their union would ask hourly bars back to
    2023, which the source refuses past 730 days, so the open trade's hourly bars
    would never land; inside 730 days it would re-fetch a year of hourly bars every
    day. The old window is asked daily only, which its replay draws, and so with
    a daily chart's context either side.
    """
    _round_trip(conn, conid="C0", symbol="TSLA  230113P00120000",
                opened="2023-01-10", closed="2023-01-12")
    _option_trade(conn, conid="C1", symbol="TSLA  260807P00300000",
                  underlying="TSLA", ucid="UT", date="2026-08-03", trade_id="t1")
    windows = _underlying(conn)
    recent = (_ts("2026-07-30"), int((_NOW + timedelta(days=1)).timestamp()))
    assert windows == {"1h": [recent],
                       "1d": [(_ts("2022-12-31"), _ts("2023-01-22")), recent]}, windows


def test_the_sp_500_is_one_series_for_the_0dte_tab_and_an_spx_replay(conn):
    """An SPX option's underlying is the index the 0DTE tab reads as `^GSPC`, so
    both are fetched as one daily series and read back as one: the session an
    SPX replay draws is the one the tab reads."""
    from optjournal.marketdata import CONTEXT_SYMBOLS

    spx = CONTEXT_SYMBOLS[0]
    _option_trade(conn, conid="C1", symbol="SPX   260807P06000000", underlying="SPX",
                  ucid="416904", date="2026-08-03", trade_id="t1")
    daily = {r.conid for r in bars_manifest(conn, now=_NOW)
             if r.bar_size is BarSize.DAILY and r.kind in ("underlying", "context")}
    assert daily == set(CONTEXT_SYMBOLS), "the S&P is asked for under two keys"
    upsert_bars(conn, conid=spx, symbol=spx, bar_size=BarSize.DAILY, source="yahoo",
                bars=[_et_bar("2026-07-31", 9, 6200.0)], now=_NOW)
    got = _replay(conn, "SPX", opened_at="2026-07-30", closed_at="2026-08-03")
    assert [close for _, close in got.points] == [6200.0]


def test_a_flat_book_asks_only_for_the_market_context(conn):
    """A flat book has no positions and no watched symbols, so nothing
    position-derived is fetched. The S&P and VIX context is unconditional,
    because it is the market the journal trades in, not something the journal
    traded. A fresh clone should have the 0DTE planner before its first fill.
    """
    manifest = bars_manifest(conn)
    assert {(r.symbol, r.kind, r.bar_size) for r in manifest} == {
        ("^GSPC", "context", "1d"),
        ("^VIX", "context", "1d"),
    }


def test_the_market_context_is_fetched_over_the_window_the_0dte_tab_reads(conn):
    """The 0DTE tab declares the window its ladder and its scoring read, and the
    planner asks for that window, to tomorrow, for each of its two indices."""
    from optjournal.marketdata import CONTEXT_LOOKBACK_DAYS, CONTEXT_SYMBOLS

    context = {(r.symbol, r.start, r.end) for r in bars_manifest(conn, now=_NOW)
               if r.kind == "context"}
    start = int((_NOW - timedelta(days=CONTEXT_LOOKBACK_DAYS)).timestamp())
    assert context == {(symbol, start, int((_NOW + timedelta(days=1)).timestamp()))
                       for symbol in CONTEXT_SYMBOLS}


# --------------------------------------------------------------------------
# the write
# --------------------------------------------------------------------------

def _bar(ts, close=1.0) -> Bar:
    return Bar(ts=ts, open=close, close=close)


def test_the_write_is_idempotent(conn):
    """Bars for a closed session never change, so a re-run must cost nothing
    and duplicate nothing.
    """
    for _ in range(2):
        upsert_bars(conn, conid="C1", symbol="AAA", bar_size="1d",
                    source="yahoo", bars=[_bar(100), _bar(200)])
    count = conn.execute("SELECT COUNT(*) AS n FROM price_bars").fetchone()["n"]
    assert count == 2


def test_a_series_never_splices_two_granularities(conn):
    """One conid can hold hourly across a short trade AND daily across a LEAP.
    Selecting both would append two weeks of hourly to three years of daily and
    draw the join as a price move.
    """
    upsert_bars(conn, conid="C1", symbol="AAA", bar_size="1d",
                source="yahoo", bars=[_bar(100, 10.0), _bar(200, 11.0)])
    upsert_bars(conn, conid="C1", symbol="AAA", bar_size="1h",
                source="yahoo", bars=[_bar(300, 99.0), _bar(400, 98.0)])
    daily = close_series(conn, "C1", bar_size=BarSize.DAILY)
    assert daily == [(100, 10.0), (200, 11.0)]
    assert 99.0 not in [close for _, close in daily]


def test_a_series_carries_timestamps_and_drops_nulls(conn):
    """Sessions are not evenly spaced (weekends, holidays, and a half-length
    15:30 bar), so x cannot be inferred from position in the list. A quiet
    strike with no print stays absent rather than becoming a zero.
    """
    upsert_bars(conn, conid="C1", symbol="AAA", bar_size="1d", source="yahoo",
                bars=[_bar(100, 10.0), _bar(200, None), _bar(300, 12.0)])
    assert close_series(conn, "C1", bar_size=BarSize.DAILY) == [(100, 10.0), (300, 12.0)]


def test_a_series_clips_to_the_window_inclusively(conn):
    upsert_bars(conn, conid="C1", symbol="AAA", bar_size="1d", source="yahoo",
                bars=[_bar(100, 1.0), _bar(200, 2.0), _bar(300, 3.0)])
    got = close_series(conn, "C1", bar_size=BarSize.DAILY, start=200, end=300)
    assert got == [(200, 2.0), (300, 3.0)]


def _replay(conn, symbol, **window):
    return replay_bars(conn, symbol, conids=underlying_conids(conn), now=_NOW, **window)


def test_replay_picks_the_granularity_the_backfill_stored(conn):
    """The chart must ask for what the manifest wrote. Both read `marketdata.window`
    over the span the chart draws, a card's (`barplan.bars_manifest`), so a short
    trade gets hourly and a long one daily by construction rather than by
    coincidence. Both grids are stored, so the one drawn is the one chosen.
    """
    _option_trade(conn, conid="OPT1", symbol="AAA  260101P00100000",
                  underlying="AAA", ucid="U1", date="2026-01-05", trade_id="o1")
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1h", source="yahoo",
                bars=[_bar(_ts("2026-01-06"), 50.0), _bar(_ts("2026-01-07"), 51.0)])
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1d", source="yahoo",
                bars=[_bar(_ts("2026-01-06"), 60.0), _bar(_ts("2026-01-07"), 61.0)])
    got = _replay(conn, "AAA", opened_at="2026-01-05", closed_at="2026-01-12")
    assert got.bar_size == "1h"
    assert got.conid == "U1"
    assert [c for _, c in got.points] == [50.0, 51.0]


def test_replay_falls_back_to_a_coarser_series_rather_than_drawing_nothing(conn):
    """A partial backfill should degrade to a coarser chart, not a blank panel.
    The size actually drawn is returned so the panel can say which it is.
    """
    _option_trade(conn, conid="OPT1", symbol="AAA  260101P00100000",
                  underlying="AAA", ucid="U1", date="2026-01-05", trade_id="o1")
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1d", source="yahoo",
                bars=[_bar(_ts("2026-01-06"), 50.0)])
    got = _replay(conn, "AAA", opened_at="2026-01-05", closed_at="2026-01-12")
    assert got.bar_size == "1d", "hourly was empty, so daily should be drawn"
    assert got.points


def test_replay_of_an_unknown_symbol_is_empty_not_invented(conn):
    """A symbol resolving to no underlying yields an empty series, not a guess.

    Every field explicitly None or empty: the page reads one shape for every
    replay, so the unresolved case has to answer the same three questions the
    populated one does rather than be absent.
    """
    got = _replay(conn, "NOPE", opened_at="2026-01-05", closed_at="2026-01-12")
    assert (got.conid, got.bar_size, got.points) == (None, None, [])


def test_context_is_counted_in_bars_not_calendar_days(conn):
    """A pad of four calendar days can make the lead-in larger than a ten-bar
    trade, and it varies with the weekday: Thursday plus four days is two
    sessions, Monday plus four is four.
    """
    _option_trade(conn, conid="OPT1", symbol="AAA  260201P00100000",
                  underlying="AAA", ucid="U1", date="2026-01-12", trade_id="o1")
    # 40 daily bars straddling a trade that ran 2026-01-12 .. 2026-01-16.
    bars = [_bar(_ts("2026-01-01") + n * DAY, 100.0 + n) for n in range(40)]
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1d",
                source="yahoo", bars=bars)
    got = _replay(conn, "AAA", opened_at="2026-01-12", closed_at="2026-01-16")
    kept = [ts for ts, _ in got.points]
    before = [ts for ts in kept if ts < _ts("2026-01-12")]
    inside = [ts for ts in kept
              if _ts("2026-01-12") <= ts <= _ts("2026-01-16") + DAY - 1]
    after = [ts for ts in kept if ts > _ts("2026-01-16") + DAY - 1]
    # 5 bars inside x 0.15 = 0.75, rounded to 1, which is CONTEXT_MIN_BARS too.
    assert len(inside) == 5, f"{len(inside)} bars inside the window"
    assert len(before) == CONTEXT_MIN_BARS, f"{len(before)} bars of lead-in"
    assert len(after) == CONTEXT_MIN_BARS, f"{len(after)} bars of run-out"
    # And the padding is a minority of the chart, which is the whole point.
    assert len(before) + len(after) < len(inside)


def test_context_scales_with_the_window_it_pads(conn):
    """One fixed count cannot serve a two-hour 0DTE and a ten-day hold.

    A fixed 7-hourly-bar pad (exactly one session, and reasonable for a
    multi-day trade) puts 14 pad bars around the 3 real ones of a 0DTE held two
    hours.

    Asserted as a RATIO rather than as counts, because the property that matters
    is "the trade is the subject of its own chart", and a count would have to be
    restated every time the fraction is tuned.
    """
    _option_trade(conn, conid="OPT1", symbol="BBB  260601P00100000",
                  underlying="BBB", ucid="U2", date="2026-01-05", trade_id="o2")
    # 120 daily bars, so a long window has room for real context either side.
    bars = [_bar(_ts("2026-01-01") + n * DAY, 100.0 + n) for n in range(120)]
    upsert_bars(conn, conid="U2", symbol="BBB", bar_size="1d",
                source="yahoo", bars=bars)

    def shape(opened: str, closed: str) -> tuple[int, int]:
        got = _replay(conn, "BBB", opened_at=opened, closed_at=closed)
        lo, hi = _ts(opened), _ts(closed) + DAY - 1
        kept = [ts for ts, _ in got.points]
        inside = sum(1 for ts in kept if lo <= ts <= hi)
        return inside, len(kept) - inside

    # A one-session trade: the floor applies, so context exists but is minimal.
    short_in, short_pad = shape("2026-01-10", "2026-01-10")
    assert short_in == 1, f"{short_in} bars inside a one-day window"
    assert short_pad == 2 * CONTEXT_MIN_BARS, f"{short_pad} pad bars on 1 inside"

    # A 40-session trade: proportional, and CAPPED. 40 x 0.15 = 6, above the
    # daily ceiling of 5, which is the case that stops a LEAP from dragging in
    # years of lead-in.
    long_in, long_pad = shape("2026-01-10", "2026-02-18")
    assert long_in == 40, f"{long_in} bars inside a 40-day window"
    assert long_pad == 2 * BarSize.DAILY.context_cap, (
        f"{long_pad} pad bars: a long window should hit the ceiling, not scale "
        f"forever -- three years of context around a LEAP is a different chart"
    )

    # The ratio is what a reader sees, and it must improve with window length.
    assert long_pad / long_in < short_pad / short_in
    assert long_pad / (long_pad + long_in) < 0.25


def _every_session(symbol, *, bar_size, start, end):
    """A source answering a daily bar, stamped at the open, for every weekday in
    the window asked, and no intraday bar."""
    if bar_size is not BarSize.DAILY:
        return []
    first = datetime.fromtimestamp(start, MARKET_TZ).date()
    days = (first + timedelta(days=n) for n in range((end - start) // DAY + 1))
    return [_et_bar(day.isoformat(), 9, 100.0) for day in days
            if day.weekday() < 5 and start <= _et_bar(day.isoformat(), 9, 0.0).ts <= end]


def test_a_daily_chart_draws_its_widest_context_from_the_bars_the_planner_fetched(conn):
    """A daily chart draws up to a trading week of context either side of a trade
    (`BarSize.DAILY.context_cap` sessions), so the planner asks for the calendar
    days that hold that many sessions across a weekend and a holiday: a source
    answering every session asked for fills the chart's context both sides."""
    _round_trip(conn, conid="C1", symbol="TSLA  260515P00300000",
                opened="2026-03-02", closed="2026-04-20")
    backfill_bars(journal_path(conn), fetch=_every_session, now=_NOW)
    got = _replay(conn, "TSLA", opened_at="2026-03-02", closed_at="2026-04-20")
    assert got.bar_size is BarSize.DAILY
    before = [ts for ts, _ in got.points if ts < _ts("2026-03-02")]
    after = [ts for ts, _ in got.points if ts >= _ts("2026-04-21")]
    assert (len(before), len(after)) == (BarSize.DAILY.context_cap,) * 2


def test_a_roll_card_draws_its_widest_context_from_the_bars_the_planner_fetched(conn):
    """A roll is one card over two contracts' holds, drawn from the first fill to
    the last close (`replay.replays`): daily over seven weeks, though each hold
    alone is short enough for hourly. The planner plans the card's span on the
    card's grid, so the chart draws a trading week either side, and asks for no
    hourly series the chart never draws."""
    from optjournal.cards import Books
    from optjournal.replay import replays
    from optjournal.stored import orders
    from optjournal.strategies import position_groups

    _round_trip(conn, conid="C1", symbol="TSLA  260417P00300000",
                opened="2026-03-02", closed="2026-03-20")
    _round_trip(conn, conid="C2", symbol="TSLA  260515P00290000",
                opened="2026-03-20", closed="2026-04-20")
    (card,) = position_groups(Books(conn)["OPT"].campaigns, orders(conn, "OPT"), marks={})
    assert len(card.episodes) == 2, "precondition: the roll is one card"
    backfill_bars(journal_path(conn), fetch=_every_session, now=_NOW)
    (drawn,) = replays(conn, [card], [], holdings=[], claims={}, now=_NOW)[0].values()
    stamps = [at for at, _ in drawn["points"]]
    before = [ts for ts in stamps if ts < _ts("2026-03-02")]
    after = [ts for ts in stamps if ts >= _ts("2026-04-21")]
    assert (drawn["bars"], len(before), len(after)) == (
        "daily", BarSize.DAILY.context_cap, BarSize.DAILY.context_cap)
    assert {r.bar_size for r in bars_manifest(conn, now=_NOW)
            if r.kind == "underlying"} == {BarSize.DAILY}


def test_a_0dte_card_cut_from_a_longer_campaign_has_its_hourly_day_planned(conn):
    """A put held seven weeks and a put opened and closed on its own expiry day,
    on one name, are one card under Options, drawn daily. Under 0DTE the
    expiry-day put is a card of its own, drawn hourly over that day, so the
    planner plans that day's hourly underlying too."""
    from optjournal.cards import Books
    from optjournal.stored import orders
    from optjournal.strategies import position_groups

    _round_trip(conn, conid="A", symbol="AAA  260417P00100000", underlying="AAA",
                ucid="UA", opened="2026-02-02", closed="2026-03-20")
    for trade_id, open_close, quantity in (("b1", "O", -1), ("b2", "C", 1)):
        _option_trade(conn, conid="B", symbol="AAA  260320P00095000", underlying="AAA",
                      ucid="UA", date="2026-03-20", trade_id=trade_id,
                      open_close=open_close, quantity=quantity)
    conn.execute("UPDATE trades SET expiry = CASE conid WHEN 'B' THEN '2026-03-20'"
                 " ELSE '2026-04-17' END, put_call = 'P', strike = 100, multiplier = 100")
    conn.execute("UPDATE trades SET date_time = '2026-03-20 15:30:00' WHERE open_close = 'C'")
    conn.commit()
    (card,) = position_groups(Books(conn)["OPT"].campaigns, orders(conn, "OPT"), marks={})
    assert len(card.episodes) == 2, "precondition: Options draws one card"
    assert any(start <= _ts("2026-03-20") and end >= _ts("2026-03-21")
               for start, end in _underlying(conn).get("1h", [])), _underlying(conn)


def test_the_closing_session_belongs_to_the_trade(conn):
    """A journal stamp truncates to its date, so a closing day's epoch is that
    day's MIDNIGHT and every bar of the session sorts after it. Harmless with a
    window padded by whole days, it cuts the closing session out of the trade
    once the trim is precise.
    """
    _option_trade(conn, conid="OPT1", symbol="AAA  260201P00100000",
                  underlying="AAA", ucid="U1", date="2026-01-12", trade_id="o1")
    # Three bars DURING the closing session, hours after midnight.
    close_day = _ts("2026-01-16")
    bars = [_bar(_ts("2026-01-12") + 14 * 3600, 100.0),
            _bar(close_day + 14 * 3600, 101.0),
            _bar(close_day + 15 * 3600, 102.0),
            _bar(close_day + 16 * 3600, 103.0)]
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1d",
                source="yahoo", bars=bars)
    got = _replay(conn, "AAA", opened_at="2026-01-12", closed_at="2026-01-16")
    inside = [ts for ts, _ in got.points
              if _ts("2026-01-12") <= ts <= close_day + DAY - 1]
    assert len(inside) == 4, "the closing session's bars were treated as context"


@pytest.mark.parametrize("opened, closed", [
    ("2026-07-01", "2026-08-05"),   # closed after 35 days
    ("2026-06-28", None),           # open, 39 days old at _NOW
])
def test_replay_draws_the_grid_the_backfill_fetched(conn, opened, closed):
    """The manifest pads a window 4 days each side before choosing hourly or
    daily, so these holds are fetched daily. Sized from the bare hold, the chart
    would choose hourly and draw only what a shorter trade on the same name left,
    with the hold's first sessions missing.
    """
    _option_trade(conn, conid="OPT1", symbol="AAA  261016P00100000",
                  underlying="AAA", ucid="U1", date=opened, trade_id="o1")
    if closed:
        _option_trade(conn, conid="OPT1", symbol="AAA  261016P00100000",
                      underlying="AAA", ucid="U1", date=closed, trade_id="c1",
                      open_close="C", quantity=1)
    fetched = {r.bar_size for r in bars_manifest(conn, now=_NOW) if r.conid == "U1"}
    assert fetched == {"1d"}
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1d", source="yahoo",
                bars=[_bar(_ts("2026-06-20") + n * DAY, 100.0 + n) for n in range(50)])
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1h", source="yahoo",
                bars=[_bar(_ts("2026-07-20") + 14 * 3600 + n * DAY, 1.0) for n in range(15)])
    got = _replay(conn, "AAA", opened_at=opened, closed_at=closed)
    assert got.bar_size in fetched
    assert any(ts == _ts(opened) for ts, _ in got.points), "the opening session is drawn"


def test_replay_draws_the_grid_fetched_for_a_hold_past_the_hourly_reach(conn):
    """A short hold that began before the source's hourly history is fetched daily,
    so its replay draws the daily series, even beside hourly bars an earlier fetch
    stored for it: the chart reads the grid the planner fetched."""
    _round_trip(conn, conid="C0", symbol="TSLA  230113P00120000",
                opened="2023-01-10", closed="2023-01-12")
    fetched = {r.bar_size for r in bars_manifest(conn, now=_NOW) if r.conid == "UT"}
    assert fetched == {BarSize.DAILY}
    for size in BarSize:
        upsert_bars(conn, conid="UT", symbol="TSLA", bar_size=size, source="yahoo",
                    bars=[_bar(_ts("2023-01-10") + 14 * 3600 + n * DAY, 100.0) for n in range(3)])
    got = _replay(conn, "TSLA", opened_at="2023-01-10", closed_at="2023-01-12")
    assert got.bar_size in fetched


def test_a_snapshot_only_window_draws_its_most_recent_bars(conn):
    """Three years of daily bars around a position held for one is a different
    chart, and with no entry date there is no window to trim to: it draws the
    most recent `SNAPSHOT_DRAW_BARS`, the ones a holder is looking at.
    """
    bars = [_bar(_ts("2023-01-02") + n * DAY, 10.0 + n) for n in range(SNAPSHOT_DRAW_BARS + 10)]
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size="1d", source="yahoo", bars=bars)
    conn.execute(
        "INSERT INTO securities (conid, symbol, underlying_symbol, underlying_conid,"
        " raw, updated_at) "
        "VALUES ('OPTZ', 'AAA  270101C00700000', 'AAA', 'U1', '{}', 'now')"
    )
    got = _replay(conn, "AAA", opened_at=None, closed_at=None)
    assert [c for _, c in got.points] == [10.0 + n for n in range(10, SNAPSHOT_DRAW_BARS + 10)]


def test_a_computed_bar_never_displaces_a_fetched_one(conn):
    """The demo computes option bars because its symbols do not exist upstream.
    They are ranked below every real source so the relationship is one-way: a
    genuine fetch upgrades a computed row, and a re-run of the demo generator can
    never overwrite real market history it happens to also cover.
    """
    stamp = _ts("2026-01-05") + 13 * 3600
    upsert_bars(conn, conid="X", symbol="AAA", bar_size="1d",
                source="synthetic", bars=[_bar(stamp, 1.0)])
    upsert_bars(conn, conid="X", symbol="AAA", bar_size="1d",
                source="yahoo", bars=[_bar(stamp, 2.0)])
    assert close_series(conn, "X", bar_size=BarSize.DAILY) == [(stamp, 2.0)], (
        "a real fetch failed to upgrade a computed row"
    )
    upsert_bars(conn, conid="X", symbol="AAA", bar_size="1d",
                source="synthetic", bars=[_bar(stamp, 3.0)])
    assert close_series(conn, "X", bar_size=BarSize.DAILY) == [(stamp, 2.0)], (
        "a computed bar overwrote real market history"
    )


# --------------------------------------------------------------------------
# watched symbols: rows stored, SESSIONS read
# --------------------------------------------------------------------------

def _et_bar(day: str, hour: int, close: float) -> Bar:
    """A daily bar stamped at a given hour inside one ET session, which a reader
    of sessions names by its ET day whatever the hour."""
    stamp = int(
        datetime.strptime(day, "%Y-%m-%d").replace(hour=hour, tzinfo=MARKET_TZ)
        .timestamp()
    )
    return Bar(ts=stamp, open=close, close=close)


def test_a_fetch_is_stamped_at_the_instant_it_was_asked_for(conn, clock):
    """`fetched_at` is the fetch's own `now`, the instant its windows were judged
    at: a fetch asked at 16:14 ET holds 16:14's price, so its session is not yet
    settled however late after the 16:15 settle the write lands."""
    from optjournal.clock import stamp

    asked = datetime(2026, 9, 28, 16, 14, tzinfo=MARKET_TZ)
    session = int(datetime(2026, 9, 28, 9, 30, tzinfo=MARKET_TZ).timestamp())

    def slow(*_a, **_k) -> list[Bar]:
        clock["t"] = asked + timedelta(minutes=5)
        return [Bar(ts=session, open=100.0, close=101.0)]

    fetch_requests(journal_path(conn), [BarRequest(conid="^GSPC", symbol="^GSPC", bar_size="1d",
                                     start=session, end=session + DAY, kind="context")],
                   fetch=slow, now=asked)
    assert conn.execute("SELECT fetched_at FROM price_bars").fetchone()[0] == stamp(asked)
    assert session_closes(conn, "^GSPC") == [], "a 16:14 price was read as the close"


def test_a_watched_symbol_once_traded_keeps_its_bars_under_one_key(conn):
    """A watched name is keyed `watch:SYMBOL` until a trade names its conid, and
    then by the conid, so its old rows would freeze beside the live ones, every
    session held twice and a 10:45 price beside the settled close. Opening a
    journal a release wrote folds them into one key. A stamp both hold keeps the
    row the upsert would keep, the better source and then the later fetch. A
    stamp only the watch key holds moves, and a name no trade has named stays
    under its watch key.
    """
    _option_trade(conn, conid="C1", symbol="NVDA  260918P00195000",
                  underlying="NVDA", ucid="4815747", date="2026-08-10",
                  trade_id="t1")
    days = ["2026-08-03", "2026-08-04", "2026-08-05", "2026-08-06"]
    upsert_bars(conn, conid="4815747", symbol="NVDA", bar_size="1d", source="yahoo",
                bars=[_et_bar(d, 9, p) for d, p in zip(days[1:], (11.0, 12.0, 13.0),
                                                       strict=True)])
    upsert_bars(conn, conid="watch:NVDA", symbol="NVDA", bar_size="1d", source="yahoo",
                bars=[_et_bar(d, 9, p) for d, p in zip(days, (10.0, 11.0, 99.0, 77.0),
                                                       strict=True)])
    upsert_bars(conn, conid="watch:BE", symbol="BE", bar_size="1d", source="yahoo",
                bars=[_et_bar(days[0], 9, 5.0)])
    conn.execute("UPDATE price_bars SET fetched_at = '2026-08-07T12:00:00+00:00'")
    # The 08-05 watch row is the older fetch, the 08-06 one the newer.
    conn.execute("UPDATE price_bars SET fetched_at = '2026-08-05T14:45:00+00:00'"
                 " WHERE conid = 'watch:NVDA' AND close = 99.0")
    conn.execute("UPDATE price_bars SET fetched_at = '2026-08-08T12:00:00+00:00'"
                 " WHERE conid = 'watch:NVDA' AND close = 77.0")
    migrate(as_released(conn))

    def stored() -> list[tuple[str, str, float]]:
        return [(r["conid"], et_day(r["ts"]), r["close"]) for r in conn.execute(
            "SELECT conid, ts, close FROM price_bars ORDER BY conid, ts")]

    assert stored() == [
        ("4815747", "2026-08-03", 10.0),
        ("4815747", "2026-08-04", 11.0),
        ("4815747", "2026-08-05", 12.0),
        ("4815747", "2026-08-06", 77.0),
        ("watch:BE", "2026-08-03", 5.0),
    ]
    migrate(as_released(conn))
    assert len(stored()) == 5, "a second run changed the folded rows"


def test_the_statement_that_names_a_watched_symbols_conid_folds_its_bars(conn):
    """A symbol watched before it was traded has its bars under `watch:SYMBOL`.
    The statement holding its first trade names the conid, and its ingest moves
    those bars onto it, so the series keeps one key whatever opens the journal
    next. A name no statement has named stays under its watch key."""
    upsert_bars(conn, conid="watch:NVDA", symbol="NVDA", bar_size="1d", source="yahoo",
                bars=[_et_bar("2026-02-02", 9, 180.0)])
    upsert_bars(conn, conid="watch:BE", symbol="BE", bar_size="1d", source="yahoo",
                bars=[_et_bar("2026-02-02", 9, 5.0)])

    ingest_file(conn, DEMO_STATEMENT)

    assert [tuple(r) for r in conn.execute(
        "SELECT conid, symbol, close FROM price_bars ORDER BY conid")] == [
        ("4815747", "NVDA", 180.0), ("watch:BE", "BE", 5.0)]


def test_a_watch_fetch_the_statement_naming_its_conid_lands_during_keeps_one_key(
        tmp_path):
    """A fetch keys a watched name before it asks the source, so the statement
    naming its conid can land, and fold, while it waits, and the bars then arrive
    under `watch:NVDA`. Whatever opens the journal next still meets one key."""
    db = tmp_path / "j.db"
    conn = connect_migrated(db)

    def fetch(symbol, **_window):
        with write(db) as unit:
            ingest_file(unit, DEMO_STATEMENT)
        return [_et_bar("2026-08-05", 9, 180.0)]

    fetch_watch_bars(db, "NVDA", fetch=fetch, now=_NOW)
    conn.close()

    conn = connect_migrated(db)
    assert [tuple(r) for r in conn.execute("SELECT conid, close FROM price_bars")] == [
        ("4815747", 180.0)]
    conn.close()


def test_a_watched_name_two_conids_claim_is_read_as_one_series(conn):
    """A trade can name one conid for an underlying and the securities table
    another, so a name's daily rows can sit under both and under its `watch:` key.
    The manifest writes the name under one of them, its `watch:` rows fold onto
    that one, and the watchlist reads that one key: each session once, and the
    sessions only the watch key held among them."""
    from optjournal.watchlist import watchlist_data

    days = ["2026-08-03", "2026-08-04", "2026-08-05"]
    fetched = [_et_bar(day, 9, 100.0 + n) for n, day in enumerate(days)][1:]
    upsert_bars(conn, conid="watch:NVDA", symbol="NVDA", bar_size=BarSize.DAILY,
                source="yahoo", bars=[_et_bar(days[0], 9, 100.0)], now=_NOW)
    upsert_bars(conn, conid="7777777", symbol="NVDA", bar_size=BarSize.DAILY,
                source="yahoo", bars=fetched, now=_NOW)
    _option_trade(conn, conid="C1", symbol="NVDA  260918P00195000", underlying="NVDA",
                  ucid="4815747", date="2026-08-03", trade_id="t1")
    conn.execute("INSERT INTO securities (conid, symbol, underlying_symbol, underlying_conid,"
                 " raw, updated_at) VALUES ('C2', 'NVDA  261218C00200000', 'NVDA',"
                 " '7777777', '{}', 'now')")
    conn.execute("INSERT INTO watchlist (symbol, added_at) VALUES ('NVDA', '2026-08-01')")
    conn.commit()
    fetch_watch_bars(journal_path(conn), "NVDA", fetch=lambda symbol, **_window: fetched,
                     now=_NOW)
    (row,) = watchlist_data(conn, [], now=_NOW)
    assert (row["closes"], row["last"]) == (len(days), 102.0)


def test_a_series_sessions_read_newest_first_and_the_cap_counts_sessions(conn):
    """Newest first is `vol.log_returns`' documented input order, and `sessions`
    caps the read in the caller's unit."""
    days = ["2026-08-03", "2026-08-04", "2026-08-05", "2026-08-06", "2026-08-07"]
    prices = [100.0, 101.0, 102.0, 103.0, 104.0]
    upsert_bars(
        conn, conid="4815747", symbol="NVDA", bar_size="1d", source="yahoo",
        bars=[_et_bar(d, 9, p) for d, p in zip(days, prices, strict=True)],
    )
    assert session_closes(conn, "4815747") == list(zip(reversed(days), reversed(prices),
                                                       strict=True))
    assert session_closes(conn, "4815747", sessions=3) == [
        ("2026-08-07", 104.0), ("2026-08-06", 103.0), ("2026-08-05", 102.0),
    ]


def test_the_watch_window_covers_a_year_of_sessions(conn):
    """The read window cannot be trimmed back to a month without a red test.

    60 calendar days is ~41 sessions, which sizes the fetch to ONE column, so
    anything computed over a longer window is structurally absent. The floor
    asserted here is the weekly indicator's gate in ISO weeks with the week in
    progress, which the window is derived from.

    The request COST is asserted in the same breath, because that is what makes
    the width free: one daily request per watched symbol, whatever the span.
    """
    conn.execute(
        "INSERT INTO watchlist (symbol, note, added_at) VALUES ('NVDA', NULL, ?)",
        ("2026-08-01",),
    )
    conn.commit()

    watched = [r for r in bars_manifest(conn, now=_NOW) if r.kind == "watchlist"]
    assert len(watched) == 1, "one request per watched symbol, or the span is not free"
    request = watched[0]
    assert request.bar_size == "1d"
    span_days = (request.end - request.start) / DAY
    assert span_days >= (MIN_SETTLED + 1) * 7, (
        f"the watch window is {span_days:.0f} calendar days; the weekly arm needs "
        f"{MIN_SETTLED} settled ISO weeks and the one in progress"
    )


def test_a_fetch_on_demand_asks_the_window_the_job_asks(conn):
    """Adding a symbol and opening the 0DTE tab fetch at once rather than waiting
    for the job, and must write the rows the job would: the same key, the same
    granularity and the same window, so neither leaves the other a gap or a
    duplicate to resolve."""
    conn.execute("INSERT INTO watchlist (symbol, added_at) VALUES ('NVDA', '2026-08-01')")
    conn.commit()
    asked: list[tuple[str, str, int, int]] = []

    def recording(symbol, *, bar_size, start, end):
        asked.append((symbol, bar_size, start, end))
        return []

    job = {(r.symbol, r.bar_size, r.start, r.end): r.kind
           for r in bars_manifest(conn, now=_NOW)}
    fetch_watch_bars(journal_path(conn), "NVDA", fetch=recording, now=_NOW)
    assert [job.get(window) for window in asked] == ["watchlist"], (
        f"the add asked {asked}, which is not the job's watch window"
    )
    asked.clear()
    fetch_requests(journal_path(conn), context_requests(_NOW), fetch=recording, now=_NOW)
    assert sorted(job.get(window) for window in asked) == ["context", "context"], (
        f"the 0DTE refresh asked {asked}, which are not the job's context windows"
    )


# --------------------------------------------------------------------------
# watched symbols: sessions bucketed into ISO weeks
# --------------------------------------------------------------------------

def test_a_week_is_its_last_session_and_a_short_week_is_still_a_week(conn):
    """A week's close is where it ENDED, and a holiday-shortened week is one week.

    No gap filling and no holiday calendar: the sessions present in the data are
    the definition. That is not an edge case either. Over 755 fetched closes, 31
    of 158 ISO weeks hold four sessions and 2 hold three, so filling
    them to five would invent a third of a year of closes the market never printed.

    Seeded as two full weeks around one whose Wednesday is missing, which is the
    shape a real holiday leaves. The middle week must still appear, exactly once,
    carrying its own last session's close.
    """
    days = [
        "2026-08-03", "2026-08-04", "2026-08-05", "2026-08-06", "2026-08-07",
        "2026-08-10", "2026-08-11", "2026-08-13", "2026-08-14",   # no 08-12
        "2026-08-17", "2026-08-18", "2026-08-19", "2026-08-20", "2026-08-21",
    ]
    prices = [100.0 + n for n in range(len(days))]
    upsert_bars(
        conn, conid="watch:AAA", symbol="AAA", bar_size="1d", source="yahoo",
        bars=[_et_bar(d, 0, p) for d, p in zip(days, prices, strict=True)],
    )

    weeks = weekly_closes(conn, "watch:AAA")
    assert [key for key, _, _ in weeks] == ["2026-W32", "2026-W33", "2026-W34"], (
        "ISO weeks, Monday start, OLDEST FIRST -- and the short week is one week"
    )
    assert [close for _, close, _ in weeks] == [104.0, 108.0, 113.0], (
        "a week's close is its last session's close, not its first or its mean"
    )
    assert [count for _, _, count in weeks] == [5, 4, 5], (
        "the short week reports the four sessions it actually holds"
    )


def test_the_current_week_reports_how_many_sessions_are_in(conn):
    """The newest bucket is normally partial, and its count is what says so.

    Measured on 755 real closes, the newest ISO week held 3 sessions against 5 in
    each of the five weeks before it, and the weekly indicator over that partial
    week repaints every session (TSLA: -19.02, -18.63, -19.71 across those three).
    Including it matches TradingView and this repo's own rule that a bar for a
    session in progress is legitimately incomplete. Shown UNLABELLED it would be
    an undated price, so the count travels with the value.

    A second session is then added to the same week and the count, not the number
    of weeks, is what moves, which is the property the caption depends on.
    """
    upsert_bars(
        conn, conid="watch:AAA", symbol="AAA", bar_size="1d", source="yahoo",
        bars=[_et_bar(d, 0, p) for d, p in (
            ("2026-08-14", 99.0),      # a Friday: the previous week, complete
            ("2026-08-17", 100.0),     # the Monday of the newest week
        )],
    )
    assert weekly_closes(conn, "watch:AAA")[-1] == ("2026-W34", 100.0, 1)

    upsert_bars(
        conn, conid="watch:AAA", symbol="AAA", bar_size="1d", source="yahoo",
        bars=[_et_bar("2026-08-18", 0, 101.0)],
    )
    weeks = weekly_closes(conn, "watch:AAA")
    assert len(weeks) == 2, "a second session in the same week is not a second week"
    assert weeks[-1] == ("2026-W34", 101.0, 2), (
        "the newest week's close follows its newest session, and the count says how "
        "much of the week is in"
    )


def test_a_symbol_with_no_bars_has_no_weeks(conn):
    """Zero weeks, not one empty one: the count is what explains the weekly dash."""
    assert weekly_closes(conn, "watch:NOTHING") == []


def test_backfill_collects_failures_without_abandoning_the_book(conn):
    """One unreachable contract must not cost the rest of the run."""
    _option_trade(conn, conid="C1", symbol="AAA  260101P00100000",
                  underlying="AAA", ucid="U1", date="2026-01-05",
                  trade_id="t1")
    calls: list[str] = []

    def fetch(symbol, *, bar_size, start, end):
        calls.append(symbol)
        if symbol.startswith("AAA "):
            raise FetchError("boom")
        return [_bar(start + DAY)]

    outcome = backfill_bars(journal_path(conn), fetch=fetch, now=datetime.now(UTC))
    assert isinstance(outcome, BackfillOutcome)
    assert outcome.failures, "the failure was swallowed"
    assert outcome.written >= 1, "one failure abandoned the whole run"
    assert not calls[-1].startswith("AAA "), calls


def test_a_contract_the_source_answers_in_another_shape_fails_alone(conn, monkeypatch):
    """The source is an unofficial endpoint, so a reply for one contract may come
    back as something other than a chart. That contract's window fails, named,
    and the rest of the book is still fetched and stored."""
    _option_trade(conn, conid="C1", symbol="AAA  260101P00100000",
                  underlying="AAA", ucid="U1", date="2026-01-05", trade_id="t1")

    def reply(url, *, what, headers=None):
        if "/AAA260101P00100000?" in url:
            return {"chart": {"error": None, "result": ["x"]}}
        return _chart([1767623400], open=[100.0], close=[100.0])

    monkeypatch.setattr(marketdata, "get_json", reply)
    outcome = backfill_bars(journal_path(conn), fetch=marketdata.fetch_bars,
                            now=datetime(2026, 2, 1, tzinfo=UTC))
    assert [failure.partition(":")[0] for failure in outcome.failures] == [
        "AAA  260101P00100000 1d"]
    assert outcome.written >= 1, "one odd reply abandoned the whole run"


def test_the_chart_source_is_asked_with_a_bare_user_agent(monkeypatch):
    """Bars and quotes are asked with `CHART_HEADERS`, not the full browser string
    Nasdaq needs: the chart source throttles that string with HTTP 429."""
    from optjournal.net import HEADERS

    asked = []

    def reply(url, *, what, headers=None):
        asked.append(headers)
        return _chart([1767623400], open=[100.0], close=[100.0])

    monkeypatch.setattr(marketdata, "get_json", reply)
    marketdata.fetch_bars("SPY", bar_size=marketdata.BarSize.DAILY, start=0, end=1)
    assert asked == [marketdata.CHART_HEADERS]
    assert asked[0]["User-Agent"] != HEADERS["User-Agent"]


def test_a_symbol_the_source_quotes_in_another_shape_fails_alone(tmp_path, monkeypatch):
    """One watched symbol's odd reply blanks its own row of the quote refresh, as a
    failed request does, and the others are quoted."""
    from dataclasses import replace

    from optjournal.db import open_journal
    from optjournal.feeds import Feeds
    from optjournal.watchlist import quotes

    def reply(url, *, what, headers=None):
        if "/BBB?" in url:
            return {"chart": {"error": None, "result": [{"meta": ["x"]}]}}
        return _quote_payload(regularMarketPrice=10.0, regularMarketTime=1786114925)

    db = tmp_path / "j.db"
    with open_journal(db) as watched:
        watched.executemany("INSERT INTO watchlist (symbol, added_at, earnings_checked_at)"
                            " VALUES (?, 'x', ?)",
                            [(s, datetime.now(UTC).isoformat()) for s in ("AAA", "BBB")])
        watched.commit()
    monkeypatch.setattr(marketdata, "get_json", reply)
    feeds = replace(Feeds.offline(), quote=marketdata.fetch_quote, ranks=lambda symbols: {})
    asked = quotes(db, feeds)
    assert (sorted(asked["quotes"]), asked["failed"]) == (["AAA"], ["BBB"])


def test_backfill_counts_an_empty_series_as_skipped_not_failed(conn):
    _option_trade(conn, conid="C1", symbol="AAA  260101P00100000",
                  underlying="AAA", ucid="U1", date="2026-01-05",
                  trade_id="t1")
    outcome = backfill_bars(journal_path(conn), fetch=lambda *a, **k: [],
                            now=datetime.now(UTC))
    assert not outcome.failures
    assert outcome.written == 0
    assert outcome.skipped == outcome.requested


def test_backfill_treats_a_past_option_404_as_unavailable(conn):
    """An expired contract removed by the source must not fail forever."""
    for trade_id, day, open_close, quantity in (
        ("open", "2026-01-05", "O", -1),
        ("close", "2026-01-06", "C", 1),
    ):
        _option_trade(
            conn, conid="C1", symbol="AAA  260109P00100000",
            underlying="AAA", ucid="U1", date=day, trade_id=trade_id,
            open_close=open_close, quantity=quantity,
        )

    def fetch(symbol, *, bar_size, start, end):
        if symbol.startswith("AAA "):
            raise NotFound("AAA260109P00100000 1d: HTTP Error 404")
        return [_bar(start + DAY)]

    outcome = backfill_bars(
        journal_path(conn), fetch=fetch, now=datetime(2026, 2, 1, tzinfo=UTC)
    )
    assert not outcome.failures
    assert outcome.skipped == 1
    assert outcome.written >= 1, "the unavailable option abandoned its underlying"


def test_a_window_long_closed_and_already_stored_is_not_asked_again(conn):
    """A session's bars do not change once it has long closed, so a daily job
    asking for every window the book ever implied would spend most of its
    requests on windows that ended over a week before, growing with every
    contract traded. A window whose stored rows do not reach its start is still
    asked, because an older statement ingested later widens it backwards.
    """
    for trade_id, day, open_close, quantity in (
        ("open", "2026-01-05", "O", -1),
        ("close", "2026-01-06", "C", 1),
    ):
        _option_trade(conn, conid="C1", symbol="AAA  260109P00100000",
                      underlying="AAA", ucid="U1", date=day, trade_id=trade_id,
                      open_close=open_close, quantity=quantity)
    asked: list[tuple[str, str]] = []

    def fetch(symbol, *, bar_size, start, end):
        asked.append((symbol, bar_size))
        return [_bar(start + DAY)]

    def run() -> set[tuple[str, str]]:
        asked.clear()
        backfill_bars(journal_path(conn), fetch=fetch, now=datetime(2026, 2, 1, tzinfo=UTC))
        return set(asked)

    first = run()
    assert {("AAA  260109P00100000", "1d"), ("AAA", "1h"), ("AAA", "1d")} <= first
    context = first - {("AAA  260109P00100000", "1d"), ("AAA", "1h"), ("AAA", "1d")}
    assert context, "the context symbols' windows reach today"
    assert run() == context, "a window that reaches this week is still asked"

    for trade_id, day, open_close, quantity in (
        ("old-open", "2025-11-03", "O", -1),
        ("old-close", "2025-11-04", "C", 1),
    ):
        _option_trade(conn, conid="C0", symbol="AAA  251107P00100000",
                      underlying="AAA", ucid="U1", date=day, trade_id=trade_id,
                      open_close=open_close, quantity=quantity)
    assert run() == context | {("AAA  251107P00100000", "1d"), ("AAA", "1h"), ("AAA", "1d")}


def _asked_per_run(conn, fetch, now):
    """A `run()` that backfills at `now` and returns the (symbol, size) it asked."""
    asked: list[tuple[str, str]] = []

    def recording(symbol, *, bar_size, start, end):
        asked.append((symbol, bar_size))
        return fetch(symbol, bar_size=bar_size, start=start, end=end)

    def run() -> set[tuple[str, str]]:
        asked.clear()
        backfill_bars(journal_path(conn), fetch=recording, now=now)
        return set(asked)

    return run


def test_a_finished_window_whose_first_bar_comes_late_is_asked_once(conn):
    """The TSLA 260904P270 put sold 2026-07-24 has its first stored bar 7 days and 4
    hours after its padded start, past the week `_settled` allows, so on its stored
    bars alone it would be asked on every daily run for good.
    """
    _round_trip(conn, conid="C1", symbol="TSLA  260904P00270000",
                opened="2026-07-24", closed="2026-07-28")
    run = _asked_per_run(
        conn, lambda symbol, *, bar_size, start, end:
        [_bar(start + 7 * DAY + 4 * 3600)], now=datetime(2026, 10, 11, tzinfo=UTC))
    option = ("TSLA  260904P00270000", "1d")
    assert option in run()
    assert option not in run(), "a finished window with a late first bar is asked again"


def test_an_expired_option_that_answers_404_is_asked_once(conn):
    """An expired contract answers 404, and an imported history can hold over a
    hundred of them, so asking each on every run costs tens of seconds a day,
    growing with the history. Asked once, it is not asked again until an older
    statement widens its window backwards, when the new part is fetched.
    """
    _round_trip(conn, conid="C1", symbol="TSLA  260109P00250000",
                opened="2026-01-05", closed="2026-01-06")

    def fetch(symbol, *, bar_size, start, end):
        if symbol.startswith("TSLA "):
            raise NotFound(f"{symbol} {bar_size}: HTTP Error 404")
        return [_bar(start + DAY)]

    run = _asked_per_run(conn, fetch, now=datetime(2026, 2, 1, tzinfo=UTC))
    option = ("TSLA  260109P00250000", "1d")
    assert option in run()
    assert option not in run(), "an expired option's 404 is asked on every run"

    # An older round trip on the same contract, close enough to widen the window.
    _round_trip(conn, conid="C1", symbol="TSLA  260109P00250000",
                opened="2025-12-26", closed="2025-12-29")
    assert option in run(), "a window widened backwards was not asked again"


def test_an_asked_window_is_recorded_apart_from_the_bars(conn):
    """A finished window the source had nothing for is recorded as asked, so
    `_settled` stops asking, in a table of its own: no bar is stored for it, so no
    reader of the bars has a marker to filter, and a later fetch reads as fetched.
    """
    _round_trip(conn, conid="C1", symbol="TSLA  260109P00250000",
                opened="2026-01-05", closed="2026-01-06")

    def fetch(symbol, *, bar_size, start, end):
        if symbol.startswith("TSLA "):
            raise NotFound(f"{symbol} {bar_size}: HTTP 404")
        return []

    backfill_bars(journal_path(conn), fetch=fetch, now=datetime(2026, 2, 1, tzinfo=UTC))
    assert [tuple(r) for r in conn.execute(
        "SELECT conid, bar_size FROM asked_windows ORDER BY conid, bar_size")] == [
        ("C1", "1d"), ("UT", "1d"), ("UT", "1h")]
    assert conn.execute("SELECT COUNT(*) FROM price_bars").fetchone()[0] == 0

    stamp = _ts("2026-01-06") + 14 * 3600
    upsert_bars(conn, conid="UT", symbol="TSLA", bar_size=BarSize.DAILY, source="yahoo",
                bars=[_bar(stamp, 250.0)])
    assert session_closes(conn, "UT") == [("2026-01-06", 250.0)]


@pytest.mark.parametrize(("kind", "may_vanish", "fails"), [
    ("context", True, False),
    ("option", False, True),
])
def test_a_404_is_read_by_the_facts_a_window_was_planned_with(conn, kind, may_vanish, fails):
    """`kind` names a window in a dry run. Whether a 404 for a window that has
    ended fails the run is the fact the planner set on the request."""

    def gone(symbol, *, bar_size, start, end):
        raise NotFound(f"{symbol} {bar_size}: HTTP 404")

    request = BarRequest(conid="C1", symbol="X", bar_size=BarSize.DAILY, start=_ts("2026-01-05"),
                         end=_ts("2026-01-09"), kind=kind, may_vanish=may_vanish)
    outcome = fetch_requests(journal_path(conn), [request], fetch=gone,
                             now=datetime(2026, 2, 1, tzinfo=UTC))
    assert bool(outcome.failures) is fails


def test_backfill_keeps_a_current_option_404_loud(conn):
    """A live contract missing from the source may be malformed or an outage."""
    _option_trade(
        conn, conid="C1", symbol="AAA  261001P00100000",
        underlying="AAA", ucid="U1", date="2026-09-08", trade_id="open",
    )

    def fetch(symbol, *, bar_size, start, end):
        if symbol.startswith("AAA "):
            raise NotFound(f"{symbol} {bar_size}: HTTP Error 404")
        return [_bar(start + DAY)]

    outcome = backfill_bars(
        journal_path(conn), fetch=fetch, now=datetime(2026, 9, 9, tzinfo=UTC)
    )
    assert outcome.failures


def test_backfill_keeps_an_underlying_404_loud(conn):
    """Only expired option endpoints receive the unavailable treatment."""
    for trade_id, day, open_close, quantity in (
        ("open", "2026-01-05", "O", -1),
        ("close", "2026-01-06", "C", 1),
    ):
        _option_trade(
            conn, conid="C1", symbol="AAA  260109P00100000",
            underlying="AAA", ucid="U1", date=day, trade_id=trade_id,
            open_close=open_close, quantity=quantity,
        )

    def fetch(symbol, *, bar_size, start, end):
        if symbol == "AAA":
            raise NotFound(f"AAA {bar_size}: HTTP Error 404")
        return []

    outcome = backfill_bars(
        journal_path(conn), fetch=fetch, now=datetime(2026, 2, 1, tzinfo=UTC)
    )
    assert set(outcome.failures) == {
        "AAA 1h: HTTP Error 404",
        "AAA 1d: HTTP Error 404",
    }


# --------------------------------------------------------------------------
# Index symbols: two vocabularies for one instrument.
# --------------------------------------------------------------------------

def test_an_index_root_is_translated_to_the_sources_spelling():
    """IBKR's `SPX` is not a ticker at the price source, so it is translated.

    `SPX` answers 404 on every request while `^GSPC` returns bars, so untranslated,
    an account holding SPX options collects no underlying history at all. The
    whole symbol is matched, so an OPTION on the same root is left alone, which is
    the one way this could break working symbols.
    """
    from optjournal.marketdata import source_symbol

    assert source_symbol("SPX") == "^GSPC"
    assert source_symbol("XSP") == "^XSP", "the mini-SPX is its own instrument"
    assert source_symbol("VIX") == "^VIX"
    assert source_symbol("DJX") == "DJX", (
        "^DJI is the Dow itself, a hundred times DJX: it charted 46,000 beside a "
        "460 strike"
    )
    # An option on an index root keeps its OCC spelling: the padding goes, the
    # translation does not apply, because `SPX   261120C07000000` is not `SPX`.
    assert source_symbol("SPX   261120C07000000") == "SPX261120C07000000"
    # A plain equity is untouched, which is every other symbol in the manifest.
    assert source_symbol("TSLA") == "TSLA"
    assert source_symbol("^GSPC") == "^GSPC", "an already-correct symbol is stable"


def test_the_translation_is_applied_where_bars_and_quotes_share_it(monkeypatch):
    """One choke point, so a watchlisted index cannot work in one column and 404
    in the other: bars and the quote both ask the source for `^GSPC` when the
    journal says SPX, and the symbol in the ERROR text is translated too, because
    a failure naming a symbol nobody requested reads as a mystery."""
    asked = []

    def missing(request, **_kwargs):
        asked.append(request.full_url.partition("?")[0].rpartition("/")[2])
        raise urllib.error.HTTPError("u", 404, "Not Found", {}, None)

    monkeypatch.setattr(net.urllib.request, "urlopen", missing)
    with pytest.raises(NotFound, match=r"^\^GSPC 1d: HTTP 404"):
        marketdata.fetch_bars("SPX", bar_size=BarSize.DAILY, start=1, end=2)
    with pytest.raises(NotFound, match=r"^\^GSPC quote: HTTP 404"):
        marketdata.fetch_quote("SPX")
    assert asked == ["^GSPC", "^GSPC"]



# --------------------------------------------------------------------------
# Reference contracts: the put nearest the money on each expiry held, which the
# journal never traded and names itself.
# --------------------------------------------------------------------------


def test_an_occ_symbol_says_its_contract_padded_or_not_and_nothing_else_does():
    """IBKR pads the root to six characters and the price source does not, and
    both name one contract. `SPXW` and `SPX` are two roots on one index, settled
    at different times, so the root is kept as spelled."""
    want = OptionParts(root="TSLA", expiry="2026-09-04", right="P", strike=270.0)
    assert option_parts("TSLA  260904P00270000") == want
    assert option_parts("TSLA260904P00270000") == want
    assert option_parts("SPXW  260831P07495000") == OptionParts(
        root="SPXW", expiry="2026-08-31", right="P", strike=7495.0)
    assert option_parts("SNDK  270115P00066250").strike == 66.25
    for other in ("TSLA", "^GSPC", "AAA OPT1", "260904P00270000", "TSLA  261304P00270000",
                  "TSLA  260904X00270000", "TSLA  260904P0027000²", ""):
        assert option_parts(other) is None, other


def test_a_contract_the_journal_names_is_spelled_as_a_statement_spells_one():
    for symbol in ("TSLA  260904P00270000", "SPXW  260831P07495000", "SNDK  270115P00066250",
                   "AAOI  261218C00002500"):
        parts = option_parts(symbol)
        assert option_symbol(parts.root, parts.expiry, parts.right, parts.strike) == symbol
    assert reference_key("TSLA  260904P00270000") == "ref:TSLA260904P00270000"


def test_the_reach_of_the_money_is_a_quarter_of_a_standard_deviation():
    """At 20% vol a quarter of a year's standard deviation is 10%, and a quarter
    of that is how far a contract may sit and still state the vol at the money. An
    underlying with no realised vol yet has no reach to measure."""
    assert money_reach(0.25, 20.0) == pytest.approx(MONEY_REACH * 0.20 * 0.5)
    assert MONEY_REACH == 0.25
    assert money_reach(0.0, 20.0) == 0.0
    assert money_reach(0.25, None) is None


@pytest.mark.parametrize(("spot", "reach", "strike"), [
    (446.52, 0.058, 450.0),     # the roundest that reaches: 50s before 10s and 5s
    (446.52, 0.005, 445.0),     # 450 is 0.8% away, so the 5s
    (446.52, 0.002, 447.0),     # and only a dollar strike is within 0.2%
    (7257.08, 0.0021, 7250.0),  # the S&P a day out: 7250 is 7 points away
    (54.55, 0.09, 50.0),
    (0.4, 0.3, 0.5),            # under a dollar the roundest is the first above nothing
    (446.52, 0.00001, None),    # nothing listed is that near
])
def test_the_strike_named_at_the_money_is_the_roundest_within_reach(spot, reach, strike):
    """The journal holds no option chain, so the strike it asks for is a guess,
    and a round strike is listed on every expiry where a fine one is listed only
    near the money on a near one."""
    assert money_strike(spot, reach) == strike


def _session_bar(day: str, close: float) -> Bar:
    return _bar(session_open(_ts(day) + 12 * 3600), close)


def test_a_hold_is_served_by_a_strike_for_each_stretch_the_money_stays_within_reach():
    """At 20% vol and three months out the reach is 2.5%. The money sits at 100,
    moves to 106 for a day and comes back: the 100 strike serves every session
    but that one, which names the 105, and the 105 is asked for that session
    alone. The strike serving the newest close is asked to the hold's end, since
    the sessions after it have no close to name another by."""
    from optjournal.barplan import _references
    from optjournal.bars import MoneyReach

    days = ["2026-01-05", "2026-01-06", "2026-01-07", "2026-01-08"]
    closes = [(session_open(_ts(day) + 12 * 3600), close)
              for day, close in zip(days, (100.0, 101.5, 106.0, 101.0), strict=True)]
    expiry = _ts("2026-04-06") + 16 * 3600
    end = _ts("2026-01-20")

    spans = _references(closes, expiry, measure=MoneyReach(20.0), end=end)
    assert spans == {100.0: (_ts("2026-01-05"), end),
                     105.0: (_ts("2026-01-07"), _ts("2026-01-08"))}
    # A strike already named is kept while it reaches, though a rounder one now
    # reaches too: at 102.5 the 100 and the 105 are as near, and the 105 is stored.
    drifted = [(closes[0][0], 106.0), (closes[1][0], 102.5)]
    assert _references(drifted, expiry, measure=MoneyReach(20.0), end=end) == {
        105.0: (_ts("2026-01-05"), end)}
    assert _references(closes, expiry, measure=MoneyReach(None), end=end) == {}, (
        "an underlying with no realised vol has no reach to name a strike by")
    assert _references(closes, _ts("2026-01-05"), measure=MoneyReach(20.0), end=end) == {}, (
        "an expiry behind every close has no money left to be near")
    # The session before the expiry, at 20%, reaches 0.26% of a market at 54.30,
    # and the nearest strike listed, the 54.50, is 0.37% away.
    eve = [(session_open(_ts("2026-01-08") + 12 * 3600), 54.30)]
    assert _references(eve, _ts("2026-01-09") + 16 * 3600, measure=MoneyReach(20.0),
                       end=end) == {}, "a session no strike is near enough names one"


def _held_put(conn, *, expiry: str, opened: str = "2026-11-02") -> None:
    """A put on AAA sold far below a market closing at 100 and 101 by turns, its
    underlying's daily closes stored from a fortnight before the sale."""
    _option_trade(conn, conid="C1", symbol=option_symbol("AAA", expiry, "P", 80.0),
                  underlying="AAA", ucid="U1", date=opened, trade_id="t1")
    day, closes = date.fromisoformat(opened) - timedelta(days=14), []
    while len(closes) < 20:
        if day.weekday() < 5:
            closes.append(_session_bar(day.isoformat(), 100.0 + len(closes) % 2))
        day += timedelta(days=1)
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size=BarSize.DAILY, source="yahoo",
                bars=closes)
    conn.commit()


def test_an_option_on_an_expiry_ahead_has_the_put_nearest_the_money_asked_for(conn):
    """The replay's band is the underlying's expected move, which the vol at the
    money states and the far strike held does not. So beside the 80 put the plan
    asks for the 100, a contract the journal never traded: keyed apart from any
    conid, daily like every option, and marked as one the exchange may not list."""
    _held_put(conn, expiry="2026-12-18")
    now = datetime(2026, 11, 20, 12, tzinfo=UTC)

    (reference,) = [r for r in bars_manifest(conn, now=now) if r.kind == "reference"]
    assert (reference.symbol, reference.conid, reference.bar_size) == (
        "AAA   261218P00100000", "ref:AAA261218P00100000", BarSize.DAILY)
    assert reference.may_not_exist and reference.may_vanish
    (held,) = [r for r in bars_manifest(conn, now=now) if r.kind == "option"]
    assert (reference.start, reference.end) == (_ts("2026-10-29"), held.end), (
        "asked from the day of the first close in the hold's window to the hold's own end")


@pytest.mark.parametrize(("days_past", "asked"), [(EXPIRED_DAYS - 1, True),
                                                  (EXPIRED_DAYS + 1, False)])
def test_a_reference_is_asked_for_only_while_the_source_still_serves_its_expiry(
        conn, days_past, asked):
    """The source removes an option's chart days after it expires, so a reference
    never asked for while it was listed is gone, and asking for every one of them
    would spend a run on 404s. Just behind is still asked: a 0DTE is first heard
    of the day after it expired."""
    _held_put(conn, expiry="2026-11-13")
    now = datetime(2026, 11, 13, 21, tzinfo=UTC) + timedelta(days=days_past)
    assert bool([r for r in bars_manifest(conn, now=now) if r.kind == "reference"]) is asked


@pytest.mark.parametrize("swings", [
    # Restless for months, then calm: the newest weeks alone would read a reach
    # a twentieth as wide.
    [(40, 0.02), (14, 0.001)],
    # Calm for months, then restless: the newest weeks alone would read one
    # twice as wide.
    [(60, 0.001), (14, 0.02)],
], ids=["calm lately", "restless lately"])
def test_the_band_reads_at_the_money_the_contract_the_plan_fetched_for_it(conn, swings):
    """The planner names the contract nearest the money for each session a put is
    held, and the band reads the vol at the money off what it fetched: the two draw
    one line for how near the money is, so the reader takes every contract the
    planner asked for. Of a market at 103, ten sessions from the expiry, the 105 is
    near enough by the reach every close states, and by the newest weeks' alone it
    is too far, or the only one near enough."""
    from optjournal.blackscholes import bs_price
    from optjournal.replay import ReplayLeg, replay_model

    expiry = "2026-11-13"
    expires = _ts(expiry) + 16 * 3600
    _option_trade(conn, conid="C1", symbol=option_symbol("AAA", expiry, "P", 80.0),
                  underlying="AAA", ucid="U1", date="2026-11-02", trade_id="t1")
    day, held = date(2026, 11, 11), []
    while len(held) < 8 + sum(count for count, _swing in swings):
        if day.weekday() < 5:
            held.append(day.isoformat())
        day -= timedelta(days=1)
    held.reverse()
    spots = [103.0 * (1 + swing * (1 if n % 2 else -1))
             for count, swing in swings for n in range(count)] + [103.0] * 8
    upsert_bars(conn, conid="U1", symbol="AAA", bar_size=BarSize.DAILY, source="yahoo",
                bars=[_session_bar(day, spot) for day, spot in zip(held, spots, strict=True)])
    for request in bars_manifest(conn, now=datetime(2026, 11, 12, 12, tzinfo=UTC)):
        if request.kind != "reference":
            continue
        strike = option_parts(request.symbol).strike
        upsert_bars(conn, conid=request.conid, symbol=request.symbol, bar_size=BarSize.DAILY,
                    source="yahoo", bars=[
                        _session_bar(day, bs_price(spot, strike, (expires - _ts(day) - 16 * 3600)
                                                   / (365 * DAY), 0.30, "P"))
                        for day, spot in zip(held, spots, strict=True)
                        if request.start <= _ts(day) < request.end])

    hold = [session_open(_ts(day) + 12 * 3600) for day in held[-8:]]
    band, _marks, band_from = replay_model(
        conn, [ReplayLeg(conid="C1", strike=80.0, right="P", expiry=expiry, opened=hold[0],
                         closed=None, sold=True, basis=None,
                         symbol=option_symbol("AAA", expiry, "P", 80.0))],
        [(stamp, 103.0) for stamp in hold], underlying_conid="U1", bar_size=BarSize.DAILY)
    assert band_from == "money"
    assert [et_day(row[0]) for row in band] == held[-8:], (
        "the band refused a contract the plan fetched as at the money")


def _reference(end: str = "2026-12-01") -> BarRequest:
    return BarRequest(conid="ref:AAA261218P00100000", symbol="AAA   261218P00100000",
                      bar_size=BarSize.DAILY, start=_ts("2026-11-02"), end=_ts(end),
                      kind="reference", may_vanish=True, may_not_exist=True)


@pytest.mark.parametrize("error", [
    NotFound("AAA261218P00100000 1d: HTTP 404", status=404),
    FetchError("AAA261218P00100000 1d: HTTP 400", status=400),
])
def test_a_reference_the_source_does_not_hold_is_no_failure_while_its_window_is_live(
        conn, error):
    """The plan names a reference's strike without a chain to look it up in, so
    the exchange may never have listed it (a 404), or listed it after the days
    asked for (a 400, "Data doesn't exist for startDate"). Either is the answer,
    whenever it comes: the band then reads the strikes held."""

    def absent(symbol, *, bar_size, start, end):
        raise error

    outcome = fetch_requests(journal_path(conn), [_reference()], fetch=absent,
                             now=datetime(2026, 11, 20, tzinfo=UTC))
    assert (outcome.failures, outcome.skipped) == ((), 1)


def test_a_400_for_a_contract_the_journal_traded_is_still_a_failure(conn):
    """Only a contract the plan named is asked for days it may not have traded on.
    For one a statement names, a 400 is a request gone wrong."""

    def refused(symbol, *, bar_size, start, end):
        raise FetchError(f"{symbol} {bar_size}: HTTP 400", status=400)

    traded = BarRequest(conid="C1", symbol="AAA   261218P00080000", bar_size=BarSize.DAILY,
                        start=_ts("2026-11-02"), end=_ts("2026-12-01"), kind="option",
                        may_vanish=True)
    outcome = fetch_requests(journal_path(conn), [traded], fetch=refused,
                             now=datetime(2026, 11, 20, tzinfo=UTC))
    assert outcome.failures


def test_every_stored_option_is_found_by_its_root_and_expiry(conn):
    """What the band reads a vol at the money from: every option whose daily closes
    are stored on an expiry, the ones traded under their conids and the references
    under theirs, and nothing that is no option."""
    stamp = session_open(_ts("2026-11-02") + 12 * 3600)
    for conid, symbol, size in (
            ("C1", "AAA   261218P00080000", BarSize.DAILY),
            ("ref:AAA261218P00100000", "AAA   261218P00100000", BarSize.DAILY),
            ("C2", "AAA   270115C00120000", BarSize.DAILY),
            ("U1", "AAA", BarSize.DAILY),
            ("C3", "AAA   261218P00090000", BarSize.HOURLY)):
        upsert_bars(conn, conid=conid, symbol=symbol, bar_size=size, source="yahoo",
                    bars=[_bar(stamp)])
    assert option_series(conn) == {
        ("AAA", "2026-12-18"): {
            "C1": OptionParts("AAA", "2026-12-18", "P", 80.0),
            "ref:AAA261218P00100000": OptionParts("AAA", "2026-12-18", "P", 100.0)},
        ("AAA", "2027-01-15"): {"C2": OptionParts("AAA", "2027-01-15", "C", 120.0)},
    }
