"""The terminal reports, over the payloads they actually receive.

The payload is built by the REAL serializer from a real database rather than
hand-written, so a serializer that changes shape fails these tests instead of
failing at a terminal. A hand-built
dict keeps passing while the real command dies on `float(dict)`.
"""

from __future__ import annotations

import contextlib
import json
import math
import shlex
import shutil
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from conftest import DEMO_STATEMENT, connect_migrated

from optjournal import jobs, sync
from optjournal.archive import statement_files
from optjournal.barplan import BackfillOutcome
from optjournal.bars import upsert_bars
from optjournal.cli import main
from optjournal.clock import MARKET_TZ
from optjournal.events import (
    MEASURED,
    NASDAQ,
    Ahead,
    MarketEvent,
    Refreshed,
    default_scope,
    store_events,
)
from optjournal.flex import FetchResult
from optjournal.history import RECORD_MEANS, Episode, Verdict, build_history, episode_data
from optjournal.ingest import ingest_file
from optjournal.marketdata import Bar
from optjournal.money import Charge, Money
from optjournal.render import (
    render_history,
    render_market,
    render_orders,
    render_positions,
    render_watchlist,
    table,
)
from optjournal.stats import history_data
from optjournal.stored import book_data, orders, orders_data, positions_data
from optjournal.trend import MIN_SETTLED, PARAMS_CAPTION
from optjournal.vol import RANK_MIDPOINT, RANK_MIN_WINDOWS
from optjournal.watchlist import rules_data, watchlist_data

#: What a journal with nothing same-session holds (`stored.provisional`).
SETTLED = {"estimated": 0, "unconverted": 0, "unsettled": 0, "unpriced": 0, "newest": None,
           "says": None}


@pytest.fixture
def conn(tmp_path) -> sqlite3.Connection:
    """A journal holding the demo statement, as the CLI sees it."""
    c = connect_migrated(tmp_path / "render.db")
    ingest_file(c, DEMO_STATEMENT)
    return c


# A renderer that reads a key the serializer does not send raises: `float(dict)`
# a TypeError, a missing key a KeyError. Calling each renderer over the real
# payload catches both.


def test_orders_render_over_the_real_payload(conn):
    data = orders_data(orders(conn, "OPT"))
    assert data, "the archive should hold option orders"
    out = render_orders(data, SETTLED, remedy=None)
    assert "option order(s)" in out
    # The Money keys are read through their own halves, not as a dict: a
    # stringified dict would put "{'base'" in the output rather than raising.
    assert "{" not in out


def test_an_order_the_statement_gave_no_id_says_it_has_none(conn):
    """A fill with no order id is an order of its own (`fills.order_of`), with no id
    to print."""
    conn.execute("UPDATE trades SET ib_order_id = NULL WHERE trade_id = (SELECT MIN(trade_id)"
                 " FROM trades WHERE asset_category = 'OPT')")
    out = render_orders(orders_data(orders(conn, "OPT")), SETTLED, remedy=None)
    assert "order None" not in out
    assert sum(line.startswith("no order id  ") for line in out.splitlines()) == 1


def test_history_renders_both_tables_over_the_real_payload(conn):
    data = history_data(conn, [build_history(conn, asset_category="OPT")], today=date(2026, 10, 21))
    out = render_history(data, remedy=None, again="optjournal history")
    assert "Position history" in out
    assert "Closed" in out and "Open" in out
    assert "All time, as on the Dashboard" in out
    assert "{" not in out


def test_history_prints_the_close_the_page_defines(conn):
    """One definition of a close, the payload's (`close_rule`), in the terminal too."""
    from optjournal.stats import CLOSE_RULE

    out = render_history(history_data(conn, [build_history(conn, asset_category="OPT")],
                                      today=date(2026, 10, 21)),
                         remedy=None, again="optjournal history")
    assert CLOSE_RULE in " ".join(out.split())


def test_history_prints_each_open_episodes_record_in_the_words_holdings_prints():
    """A position whose entry predates the archive reads alike in the terminal and on
    the page, from the one label the episode carries."""
    nothing = Money(base=0.0, native=0.0, currency="USD")

    def held(verdict: Verdict) -> dict:
        return episode_data(Episode(conid="1", symbol="X", asset_category="OPT",
                                    currency="USD", account_id="U1", verdict=verdict,
                                    realized_pnl=nothing, commission=nothing,
                                    proceeds=nothing))

    totals = {"net_pnl": {"base": 0.0}, "commissions": {"base": 0.0}, "closes": 0,
              "wins": 0, "losses": 0, "win_rate": None}
    out = render_history({
        "closed": [], "base_currency": "EUR", "asset_category": "OPT", "partial_record": 0,
        "snapshot_decided": 0, "snapshot_date": None, "records": RECORD_MEANS, "totals": totals,
        "provisional": SETTLED,
        "open": [held(Verdict.FILLS), held(Verdict.SEEDED),
                 held(Verdict.SNAPSHOT_ONLY)]}, remedy=None, again="optjournal history")
    records = [line.split("  -  ")[-1].strip() for line in out.splitlines()
               if line.startswith("  X ")]
    assert records == ["complete", "entry missing", "snapshot only"]


def test_positions_render_over_the_real_payload(conn):
    out = render_positions(positions_data(conn), book_data(conn), remedy=None)
    assert "{" not in out


def test_an_order_shows_the_charge_and_the_translation(conn):
    """Both readings, from one `Money`, and not one figure printed twice.

    A "base" column that read the same half as the proceeds column would print
    one figure twice, so the order chosen has two halves that differ.
    """
    placed = orders_data(orders(conn, "OPT"))
    order = next(
        o for o in placed
        if o["proceeds"]["native"] is not None
        and o["proceeds"]["base"] != o["proceeds"]["native"]
    )
    out = render_orders([order], SETTLED, remedy=None)
    assert f"{order['proceeds']['native']:,.2f}" in out
    assert f"{order['proceeds']['base']:,.2f}" in out


def test_a_wrapped_sentence_keeps_a_hyphenated_word_on_one_line(conn):
    """The margin moves `base-currency` to the next line whole: split at its hyphen
    it reads as two words."""
    says = {"count": "10 same-session fills",
            "means": "Their P&L is estimated from your fills, and base-currency figures use a"
                     " live FX rate. The next statement replaces both with IBKR's."}
    out = render_orders(orders_data(orders(conn, "OPT")),
                        {**SETTLED, "estimated": 10, "unsettled": 10, "says": says},
                        remedy=None)
    assert "base-currency" in out, out


def test_a_withheld_native_renders_as_a_dash_not_a_crash():
    """An order spanning currencies has `native: null`, and must still render.

    Hand-built because the demo's option orders are all in USD, so none spans
    currencies.
    """
    order = {
        "ib_order_id": "1", "underlyings": "GOOG", "leg_count": 1, "fills": 1,
        "first_fill_at": "2026-08-04 11:24:00",
        "proceeds": {"base": 373.74, "native": None, "ccy": None},
        "commission": {"base": -0.61, "native": None, "ccy": None},
        "legs": [{"symbol": "GOOG  260918C00200000", "open_close": "O", "buy_sell": "SELL",
                  "quantity": -1, "avg_price": 3.7374, "fills": 1}],
    }
    out = render_orders([order], SETTLED, remedy=None)
    assert "proceeds -" in out
    # The base translation always answers, so the row is never information-free.
    assert "373.74" in out


def test_the_position_book_never_adds_unrealised_pnl_across_currencies():
    """USD and SEK amounts cannot share a number.

    A footer summing every row's unrealised P&L as stated, in the row's own
    currency, would print 900.00 for -100 USD plus 1,000 SEK, which is neither.
    Each currency totals on its own line, and the base translation is the one
    figure that spans them.
    """
    def row(symbol, ccy, unrealised, rate):
        return {
            "symbol": symbol, "position": -1,
            "mark_price": 1.0, "currency": ccy,
            "value": {"base": -100.0 * rate, "native": -100.0, "ccy": ccy},
            "unrealized": {"base": unrealised * rate, "native": unrealised, "ccy": ccy},
        }

    rows = [row("SPY P", "USD", -100.0, 0.9), row("OMX C", "SEK", 1000.0, 0.08)]
    book = {"as_of": "2026-09-29", "value": {"base": -98.0, "native": None, "ccy": None},
            "unrealized": Charge.of([(-90.0, -100.0, "USD"), (80.0, 1000.0, "SEK")]).payload()}
    out = render_positions(rows, book, remedy=None)
    assert "900.00" not in out
    assert "unrealised (USD)" in out and "-100.00" in out
    assert "unrealised (SEK)" in out and "1,000.00" in out
    # -90 + 80 in base.
    assert "unrealised (base ccy)" in out and "-10.00" in out


def test_an_empty_watchlist_says_so_rather_than_raising():
    """The watchlist's empty state is a sentence naming the command that fills it,
    which is this report's whole answer on a fresh journal."""
    assert "`optjournal watch" in render_watchlist([], rules_data(), watch="optjournal watch",
                                                   bars="optjournal bars")


# ------------------------------------------------------------ the watchlist
#
# `render_watchlist` holds a literal header list beside an align string, the shape
# where a column added to the body and forgotten in the header prints a misaligned
# table and nothing fails. It carries eleven columns, so its payload is built with
# the REAL serializer over a seeded journal, as every other case here is.


def _watched(conn: sqlite3.Connection, symbol: str, sessions: int) -> None:
    """Seed one watched symbol with `sessions` daily closes, newest ending Friday.

    Local rather than shared with `test_blocks.py`'s version. The closes there are
    the SUBJECT (which arithmetic runs over which sessions), while here they only
    set up "does the renderer read the shapes the serializer sends". That is the
    line `conftest.py` draws in its own docstring.

    The path's step cycles so realised vol varies window to window, which is what
    gives the rank a range to sit in; a constant step would make the year flat and
    the rank correctly absent, testing the wrong branch.
    """
    day = date(2026, 8, 7)
    days: list[str] = []
    while len(days) < sessions:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day -= timedelta(days=1)
    price = 100.0
    bars = []
    for index, stamp_day in enumerate(reversed(days)):
        step = 0.004 + 0.016 * (1 + math.sin(index / 17.0)) / 2
        price *= math.exp(step if index % 2 == 0 else -step)
        stamp = int(
            datetime.strptime(stamp_day, "%Y-%m-%d")
            .replace(hour=0, tzinfo=MARKET_TZ).timestamp()
        )
        bars.append(Bar(ts=stamp, open=price, close=price))
    conn.execute(
        "INSERT INTO watchlist (symbol, note, added_at) VALUES (?, NULL, ?)",
        (symbol, days[-1]),
    )
    conn.commit()
    upsert_bars(conn, conid=f"watch:{symbol}", symbol=symbol, bar_size="1d",
                source="yahoo", bars=bars)


def _prose(text: str) -> str:
    """Text with every run of whitespace collapsed, for reading a wrapped note.

    The watchlist's footnotes are wrapped to a terminal width from sentences that
    live in `vol.py` and `trend.py`, so a test that matched them verbatim would be
    asserting where the wrap fell, which is a property of their length and not of
    what they say.
    """
    return " ".join(text.split())


#: The ET instant every watchlist assertion here is stated against. Fixed, because
#: one column of this report is a COUNTDOWN: read against the real clock, "14d"
#: becomes "today" and then "past" as the calendar moves, and the test would start
#: failing on a date rather than on a change.
_NOW = datetime(2026, 8, 13, 12, tzinfo=MARKET_TZ)


@pytest.fixture
def watched(tmp_path) -> sqlite3.Connection:
    """A journal watching one settled symbol and one thin one.

    Two rows rather than one, because the report's footnotes are per-symbol lists:
    with a single thin row every dash could be explained by "nothing is stored yet",
    which is the case that hides a missing column.

    The settled symbol also carries a recorded earnings date and the thin one does
    not, so the earnings column is exercised in both states.
    """
    c = connect_migrated(tmp_path / "watch.db")
    _watched(c, "NVDA", 200)
    _watched(c, "PLTR", 45)
    c.execute("UPDATE watchlist SET earnings_on = '2026-08-27' WHERE symbol = 'NVDA'")
    c.commit()
    return c


def test_the_watchlist_table_prints_every_derived_figure(watched):
    """Eleven columns, and each derived one actually reaches the terminal.

    The figures are read off the payload and looked for as FORMATTED text, so a
    column silently dropped from the header list (which shifts every cell one place
    left) or a body cell that never made it into the row fails here. Asserted per
    figure rather than by a row count, because a count passes just as happily over
    the wrong eleven columns.
    """
    rows = watchlist_data(watched, [], now=_NOW)
    settled = next(r for r in rows if r["symbol"] == "NVDA")
    assert settled["bx_daily"] is not None and settled["rv_rank"] is not None, (
        "the fixture is meant to seed one symbol past every gate"
    )

    out = render_watchlist(rows, rules_data(), watch="optjournal watch", bars="optjournal bars")
    for header in ("realised vol", "rvr", "bx daily", "bx weekly", "earnings",
                   "options"):
        assert header in out
    assert f"{settled['rv_rank']:.0f}" in out
    assert f"{settled['bx_daily']:+.1f}" in out
    assert "{" not in out, "a payload value reached the table as a dict"

    # The align string has to cover every column: it defaults to right beyond its
    # own length, so a stale one leaves the last column silently right-aligned.
    lines = out.splitlines()
    header, _sep, first_row = lines[0], lines[1], lines[2]
    assert len({len(line) for line in lines[:3]}) == 1, f"ragged table:\n{out}"
    assert first_row.index("NVDA") == header.index("symbol")
    # The options cell is a dash on a symbol nothing is held against, and it sits
    # under the LEFT edge of its header only while the align string reaches that far.
    assert first_row[header.index("options")] == "-", (
        f"the options column is not left-aligned, so the align string is shorter "
        f"than the header list:\n{out}"
    )


def test_a_thin_symbol_gets_a_dash_and_the_count_it_is_waiting_on(watched):
    """A dash, never a zero, and a footnote naming the count, per gate.

    45 sessions clears the realised vol gate and no other. Each gate is named
    separately because a symbol can be past one and short of another. The realised
    vol answers at 21 sessions, the daily arm wants 120, the rank 120 windows, and
    the weekly arm 120 ISO weeks, which is over two years of them.
    """
    rows = watchlist_data(watched, [], now=_NOW)
    thin = next(r for r in rows if r["symbol"] == "PLTR")
    assert thin["bx_daily"] is None and thin["rv_rank"] is None

    # The footnotes are wrapped to a terminal width, so they are read as prose
    # rather than as lines: the sentences come from constants in `vol` and `trend`,
    # and asserting on line breaks would be asserting on their length.
    prose = _prose(render_watchlist(rows, rules_data(), watch="optjournal watch",
                                    bars="optjournal bars"))
    assert f"no B-Xtrender yet for PLTR. {thin['bx_daily_why']}." in prose
    assert f"{thin['closes']} of {MIN_SETTLED} sessions stored" in thin["bx_daily_why"]
    assert f"no weekly B-Xtrender yet for PLTR. {thin['bx_weekly_why']}." in prose
    assert f"no rvr yet for PLTR. {thin['rv_rank_why']}." in prose
    assert f"{thin['rv_rank_windows']} of {RANK_MIN_WINDOWS} windows" in thin["rv_rank_why"]

    # And the row itself dashes rather than zeroing: five of its eleven cells are a
    # bare dash, which is what the reader sees instead of a neutral-looking figure.
    row_line = next(
        line for line in render_watchlist(rows, rules_data(), watch="optjournal watch",
                                          bars="optjournal bars").splitlines()
        if line.strip().startswith("PLTR")
    )
    assert row_line.split().count("-") == 5, (
        f"expected a dash for the rank, both arms, the earnings date nobody has "
        f"recorded and the options cell:\n{row_line}"
    )


def test_the_earnings_column_prints_the_typed_date_and_a_dash_for_none(watched):
    """One typed date with its derived countdown, one dash, and the provenance.

    A dash is this column's NORMAL state for a symbol with nothing recorded or
    fetched, so it has to be distinguishable from a date. A blank in a table of
    measured figures reads as "nothing scheduled", which is why the footnote says
    what the column is, the same treatment `rvr` and `bx` get for numbers a reader
    would otherwise assume came from somewhere.

    The countdown is asserted as text against a fixed `_NOW`, so this fails on a
    change to the derivation rather than on the date the suite happens to run.
    """
    rows = watchlist_data(watched, [], now=_NOW)
    out = render_watchlist(rows, rules_data(), watch="optjournal watch", bars="optjournal bars")

    nvda = next(line for line in out.splitlines() if line.strip().startswith("NVDA"))
    assert "2026-08-27 14d" in nvda, (
        f"the recorded date and the days to it belong in one cell: the date alone "
        f"makes the reader do the arithmetic\n{nvda}"
    )
    pltr = next(line for line in out.splitlines() if line.strip().startswith("PLTR"))
    header = out.splitlines()[0]
    assert pltr[header.index("earnings")] == "-", (
        f"a symbol with no recorded date must dash in that column\n{pltr}"
    )

    prose = _prose(out)
    assert rules_data()["earnings_whose"] in prose
    assert "A dash means neither is stored" in prose, (
        "a blank earnings cell means nothing stored, never nothing due, and the "
        "report is the only place that distinction can be stated"
    )


def test_a_past_earnings_date_says_so_rather_than_counting_backwards(watched):
    """A recorded date that has gone by, in the cell and in a footnote.

    Read a week AFTER the recorded date, so `earnings_in_days` is negative. The cell
    says "past" instead of printing -7d, which in a column of countdowns reads as one
    running backwards, and the footnote names the symbol. The date stands until the
    reader replaces it, and only the surface showing it can say so.
    """
    later = datetime(2026, 9, 3, 12, tzinfo=MARKET_TZ)
    rows = watchlist_data(watched, [], now=later)
    assert next(r for r in rows if r["symbol"] == "NVDA")["earnings_in_days"] == -7

    out = render_watchlist(rows, rules_data(), watch="optjournal watch", bars="optjournal bars")
    nvda = next(line for line in out.splitlines() if line.strip().startswith("NVDA"))
    assert "2026-08-27 past" in nvda, f"a past date rendered as a countdown:\n{nvda}"
    assert "-7" not in nvda
    assert "recorded and now past: NVDA (2026-08-27)" in _prose(out)


def test_a_fetched_earnings_date_is_printed_and_an_estimate_is_marked(watched):
    """With no typed date, the report prints the one fetched from Nasdaq, and one
    gone by reads "past" like a typed one. Zacks' estimate is marked "~" as the
    page marks it.
    """
    watched.execute("UPDATE watchlist SET earnings_next = '2026-08-20',"
                    " earnings_confirmed = 0 WHERE symbol = 'PLTR'")
    watched.commit()

    def pltr(now: datetime) -> str:
        out = render_watchlist(watchlist_data(watched, [], now=now), rules_data(),
                               watch="optjournal watch", bars="optjournal bars")
        assert "(None)" not in out
        return next(line for line in out.splitlines() if line.strip().startswith("PLTR"))

    assert "~2026-08-20 7d" in pltr(_NOW)
    marked = render_watchlist(watchlist_data(watched, [], now=_NOW),
                              {**rules_data(), "earnings_mark": "≈"},
                              watch="optjournal watch", bars="optjournal bars")
    assert "≈2026-08-20 7d" in marked, "the report marks an estimate as the rules mark it"
    assert "~2026-08-20 past" in pltr(datetime(2026, 9, 3, 12, tzinfo=MARKET_TZ))
    watched.execute("UPDATE watchlist SET earnings_confirmed = 1 WHERE symbol = 'PLTR'")
    watched.commit()
    assert " 2026-08-20 7d" in pltr(_NOW), "an announced date is not marked"


def test_the_table_says_what_its_two_ranked_numbers_mean(watched):
    """The provenance sentences, generated from the constants rather than typed.

    A 0-to-100 column beside an options journal reads as IV rank to every reader who
    has one in another tool, and a BXTRENDER column at unstated periods is a figure
    nobody can reproduce. Both footnotes are interpolated from `vol` and `trend`, so
    a retune cannot leave the terminal claiming the old numbers, the same rule the
    calendar's `impact_source` follows.
    """
    prose = _prose(render_watchlist(watchlist_data(watched, [], now=_NOW), rules_data(),
                                    watch="optjournal watch", bars="optjournal bars"))
    assert _prose(rules_data()["rank_bands"]) in prose
    assert _prose(PARAMS_CAPTION) in prose
    assert f"{RANK_MIDPOINT:.0f} is" in prose
    assert "realised vol is what the stock DID" in prose, (
        "the attribution that stops a reader importing an IV rank's meaning onto "
        "this gauge"
    )


# ------------------------------------------------------------- column sizing
#
# `table` sits under every report in this module, and a sizing defect does not
# raise. It produces a table whose header row runs past its separator and whose
# columns no longer line up under their labels, the failure a reader is least
# likely to report as a bug and most likely to work around.


def test_a_header_wider_than_its_content_still_fits():
    """Width is max(header, cells).

    'commission' over a cell of '1.0' is the everyday case: the reports in this
    module label narrow numeric columns with long words. Sizing to the cells
    alone gives a 3-wide column holding a 10-character label.
    """
    out = table(["commission", "q"], [["1.0", "2"]])
    lines = out.splitlines()
    assert len({len(line) for line in lines}) == 1, (
        f"rows disagree on width:\n{out}"
    )
    # The separator is built from the same widths, so it is the honest witness.
    header, sep, row = lines
    assert len(header) == len(sep) == len(row)
    assert "commission" in header


def test_content_wider_than_its_header_widens_the_column():
    """The other direction, so the max() cannot be replaced by the header alone."""
    out = table(["q", "n"], [["1234567890", "2"]])
    lines = out.splitlines()
    assert len({len(line) for line in lines}) == 1, f"ragged:\n{out}"
    assert "1234567890" in lines[2]


def test_alignment_defaults_to_label_then_numbers():
    """First column left, the rest right, the convention `table`'s docstring states."""
    out = table(["asset", "qty"], [["OPT", "5"]])
    label, _sep, row = out.splitlines()
    assert row.index("OPT") == label.index("asset"), "first column is not left-aligned"
    assert row.rstrip().endswith("5"), "a numeric column is not right-aligned"


# ------------------------------------------- the reports of the commands that write
#
# Each of these commands builds one payload, emits it under `--json`, and hands the
# same dict to its `render_*`. Run through `main` over a scratch demo journal, with
# every fetch stubbed, so a renderer reaching for a key its command does not send
# fails here rather than at a terminal. The figures are checked against the journal
# itself, not against the payload that produced them.


def _report(capsys, *argv: str) -> tuple[int, str]:
    capsys.readouterr()
    code = main(list(argv))
    return code, capsys.readouterr().out


def _count(db: Path, table: str) -> int:
    with contextlib.closing(connect_migrated(db)) as c:
        return int(c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


@pytest.fixture
def demo_journal(tmp_path, capsys) -> tuple[Path, Path, str]:
    """A demo archive and journal, and what `optjournal demo` said building them."""
    out, db = tmp_path / "demo", tmp_path / "demo.db"
    code, said = _report(capsys, "demo", "--out", str(out), "--db", str(db))
    assert code == 0
    return out, db, said


def test_demo_reports_what_it_built_and_how_to_serve_it(demo_journal, capsys):
    out, db, said = demo_journal
    (statement,) = statement_files(out)
    assert f"wrote {statement.name}  ({statement.stat().st_size:,} bytes)" in said
    assert (f"  {_count(db, 'trades')} fills, {_count(db, 'cash_transactions')} cash"
            f" rows, 4 open positions, {_count(db, 'equity_summaries')} NAV rows") in said
    assert f"  {_count(db, 'watchlist')} watched symbol(s) added" in said
    assert said.rstrip().endswith(f"--db {db} --archive {out} --port 8766"), said
    assert f"`optjournal bars --db {db} --archive {out}`" in said, (
        "the advised bars run names the demo's archive, or it takes the real "
        "journal's job lock")

    _, again = _report(capsys, "demo", "--out", str(out), "--db", str(db))
    assert "0 write-ups seeded" in again and "watchlist already seeded" in again


def test_the_demo_report_serves_the_demo_beside_the_real_app(demo_journal, monkeypatch):
    """The command the report prints is a `serve` of the demo on the port after
    the real app's default, so the two run side by side, spelled as the launcher
    spells the flag."""
    from optjournal.cli import build_parser, cmd_serve
    from optjournal.envelope import DEFAULT_PORT, PORT_ENV, PORT_FLAG, SERVE

    monkeypatch.delenv(PORT_ENV, raising=False)
    _out, _db, said = demo_journal
    (line,) = [line.strip() for line in said.splitlines()
               if line.strip().startswith(f"optjournal {SERVE} ")]
    command = line.split()
    args = build_parser().parse_args(command[1:])
    assert (args.func, args.db, args.archive, args.port) == (
        cmd_serve, _db, _out, DEFAULT_PORT + 1), line
    assert PORT_FLAG in command


def test_ingest_reports_each_file_and_the_journal_it_left(demo_journal, tmp_path, capsys):
    out, _db, _said = demo_journal
    db = tmp_path / "ingested.db"
    code, said = _report(capsys, "ingest", "--archive", str(out), "--db", str(db))
    trades = _count(db, "trades")
    assert code == 0
    assert f": trades +{trades} (dup 0)" in said
    assert f"  totals: trades={trades}, cash_transactions=" in said


def test_prune_reports_the_duplicate_it_would_remove_and_then_did(demo_journal, capsys):
    out, db, _said = demo_journal
    (statement,) = statement_files(out)
    shutil.copy(statement, out / "activity-demo-copy.xml")
    _, dry = _report(capsys, "prune", "--archive", str(out), "--db", str(db))
    assert dry.startswith(f"Would remove 1 duplicate file(s), {statement.stat().st_size:,}")
    again = shlex.join(["optjournal", "prune", "--db", str(db), "--archive", str(out)])
    assert f"  dry run -- `{again} --apply` deletes them" in dry
    _, done = _report(capsys, "prune", "--archive", str(out), "--db", str(db), "--apply")
    assert done.startswith("Removed 1 duplicate file(s)") and "dry run" not in done
    assert len(list(out.glob("*.xml"))) == 1


def test_bars_reports_what_it_stored_and_every_window_that_failed(
        tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(jobs, "backfill_bars", lambda _db, fetch, now: BackfillOutcome(
        requested=22, written=8889, skipped=2, failures=("SPX 1d: HTTP Error 404",)))
    _, said = _report(capsys, "bars", "--db", str(tmp_path / "j.db"),
                      "--archive", str(tmp_path / "raw"))
    assert said.splitlines() == [
        "8889 bar(s) stored across 22 window(s), 2 with no bars at that granularity",
        "  FAILED: SPX 1d: HTTP Error 404",
    ]


def test_a_calendar_fetch_reports_both_feeds(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(jobs, "refresh_calendar", lambda _db, now, feeds: Refreshed(
        4, None, Ahead(stored=2, days=6, placing=MEASURED)))
    code, said = _report(capsys, "market", "--fetch", "--db", str(tmp_path / "j.db"),
                         "--archive", str(tmp_path / "raw"))
    assert code == 0
    assert said.splitlines()[:2] == ["calendar 4 events stored",
                                     f"ahead 2 listed by {NASDAQ}"]


@pytest.mark.parametrize(("flags", "days", "scope"), [
    ((), 7, default_scope()), (("--days", "14", "--all"), 14, "all")])
def test_market_json_carries_the_window_and_scope_its_text_prints(
        tmp_path, capsys, flags, days, scope):
    """The text heads its list "Next N day(s), <scope>", and `--json` holds both,
    so the JSON says what the text says."""
    db = str(tmp_path / "j.db")
    _, said = _report(capsys, "market", "--db", db, *flags)
    _, sent = _report(capsys, "market", "--json", "--db", db, *flags)
    assert f"Next {days} day(s), {scope}: 0 event(s)" in said
    assert {key: json.loads(sent).get(key) for key in ("days", "scope")} == {
        "days": days, "scope": scope}
    # The caption under the rows is the block's, which the Market tab prints too.
    assert render_market({**json.loads(sent), "events": [{
        "starts_at": 0, "country": "USD", "impact": "High", "title": "CPI",
        "forecast": None, "previous": None}]}, again="optjournal market").endswith(
            json.loads(sent)["attribution"])


def test_market_tells_a_slice_nothing_matches_from_a_calendar_never_fetched(
        tmp_path, capsys, clock):
    """Three low-impact euro releases are stored, and the default slice keeps none
    of them: the remedy is `--all`, not a fetch."""
    clock["t"] = datetime(2026, 10, 19, 12, tzinfo=MARKET_TZ)
    db = tmp_path / "j.db"
    again = shlex.join(["optjournal", "market", "--db", str(db)])
    _, said = _report(capsys, "market", "--db", str(db))
    assert f"(none stored -- run `{again} --fetch`)" in said
    at = int(clock["t"].timestamp())
    with contextlib.closing(connect_migrated(db)) as conn:
        store_events(conn, [MarketEvent(f"e{n}", at + n * 86400, "EUR", f"German print {n}",
                                        "Low", None, None, {}) for n in (1, 2, 3)])
        conn.commit()
    _, said = _report(capsys, "market", "--db", str(db))
    assert f"  (none in this slice -- `{again} --all` shows 3)" in said.splitlines()
    _, said = _report(capsys, "market", "--all", "--db", str(db))
    assert ": 3 event(s)" in said


def test_a_market_line_names_its_day_as_a_reader_writes_it(tmp_path, capsys, clock):
    """An event's line gives its weekday, month, day and time in New York, the day
    without a leading zero, then the country, the impact, the title and the figures."""
    clock["t"] = datetime(2026, 10, 1, 12, tzinfo=MARKET_TZ)
    db = tmp_path / "j.db"
    at = int(datetime(2026, 10, 2, 8, 30, tzinfo=MARKET_TZ).timestamp())
    with contextlib.closing(connect_migrated(db)) as conn:
        store_events(conn, [MarketEvent("e1", at, "USD", "Nonfarm Payrolls", "High",
                                        "50K", "22K", {})])
        conn.commit()
    _, said = _report(capsys, "market", "--db", str(db))
    assert ("  Fri Oct 2 08:30 USD  High    Nonfarm Payrolls   [fc 50K prev 22K]"
            in said.splitlines()), said


def test_a_sync_reports_the_statement_and_every_new_trade(
        demo_journal, tmp_path, capsys, monkeypatch):
    out, _db, _said = demo_journal
    (statement,) = statement_files(out)

    def fetch(_query_id, *, archive_dir, **_kw):
        archive_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy(statement, archive_dir / "activity-x.xml")
        return FetchResult(raw_path=archive_dir / "activity-x.xml",
                           raw_bytes=statement.stat().st_size)

    monkeypatch.setattr(sync, "fetch", fetch)
    db = tmp_path / "synced.db"
    code, said = _report(capsys, "sync", "7000001", "--db", str(db),
                         "--archive", str(tmp_path / "raw"))
    assert code == 0
    assert said.startswith(
        f"sync 7000001  {statement.stat().st_size:,} bytes -> activity-x.xml")
    assert len([line for line in said.splitlines() if " qty " in line]) == \
        _count(db, "trades")
