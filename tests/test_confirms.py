"""Trade Confirmations: the parse, the estimate, and the supersede.

IBKR publishes no XSD and no sample for a `TCF` query, so every attribute name in
`CONFIRM_XML` is copied from a payload IBKR sent, and every name asserted below is
read off it.

The supersede matters most. The same fill arrives twice, once same-session and
once settled, and the settled one has to win without being announced as new.
Getting that backwards gives a journal whose realised P&L silently walks back to
what the fill looked like mid-session.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable
from datetime import date
from pathlib import Path

import pytest
from conftest import (
    DEMO_STATEMENT,
    LIVE_STATEMENTS,
    add_statement,
    connect_migrated,
    needs_live,
)

from optjournal import ibkr
from optjournal.cli import main
from optjournal.db import write
from optjournal.estimate import fifo_realized, ingest_confirms, live_rates
from optjournal.fills import NormalisedFill
from optjournal.flex import FetchResult
from optjournal.ingest import IngestResult, LedgerFill, ingest_file, unpriced_closes
from optjournal.jobs import Outcome, cause_of
from optjournal.marketdata import Quote
from optjournal.net import FetchError
from optjournal.outcome import Cause
from optjournal.statement import Statement, StatementUnreadable, read_reply
from optjournal.stored import journal_base_currency, provisional

#: One execution on the demo's account, shaped like a real confirm:
#: `levelOfDetail="EXECUTION"`, and no `fxRateToBase`, `transactionID` or P&L field
#: anywhere, the three absences the design turns on.
CONFIRM_XML = """<?xml version="1.0" encoding="UTF-8"?>
<FlexQueryResponse queryName="Confirms" type="TCF">
<FlexStatements count="1">
<FlexStatement accountId="U0000000" fromDate="20260924" toDate="20260924"
 period="Today" whenGenerated="20260924;111200">
<TradeConfirms>
<TradeConfirm accountId="U0000000" acctAlias="" currency="USD" assetCategory="OPT"
 symbol="GOOG  261030P00310000" description="GOOG 30OCT26 310 P" conid="922397461"
 underlyingConid="208813720" underlyingSymbol="GOOG" putCall="P" strike="310"
 expiry="20261030" multiplier="100" tradeID="1000000840"
 execID="00012345.6a000002.01.01" orderID="1100000394" reportDate="20260924"
 tradeDate="20260924" dateTime="20260924;101659" orderTime="20260924;100458"
 settleDate="20260925" exchange="PHLX" buySell="SELL" quantity="-2" price="4.9"
 amount="-980" proceeds="980" netCash="978.606632" commission="-1.393368"
 commissionCurrency="USD" tax="0" code="O" levelOfDetail="EXECUTION"
 orderType="LMT" isAPIOrder="N" traderID="C1" transactionType="ExchTrade"/>
</TradeConfirms>
</FlexStatement>
</FlexStatements>
</FlexQueryResponse>
"""

#: The same execution as the Activity Statement sends it, under the statement's
#: names (`tradePrice` not `price`, `ibCommission` not `commission`), and with the
#: three things a confirm cannot carry: an FX rate, a transaction id and a realised
#: P&L.
ACTIVITY_XML = """<?xml version="1.0" encoding="UTF-8"?>
<FlexQueryResponse queryName="Activity" type="AF">
<FlexStatements count="1">
<FlexStatement accountId="U0000000" fromDate="20260924" toDate="20260925"
 period="LastMonth" whenGenerated="20260925;050000">
<AccountInformation accountId="U0000000" currency="EUR"/>
<Trades>
<Trade accountId="U0000000" currency="USD" fxRateToBase="0.87" assetCategory="OPT"
 symbol="GOOG  261030P00310000" conid="922397461" underlyingConid="208813720"
 underlyingSymbol="GOOG" putCall="P" strike="310" expiry="20261030"
 multiplier="100" tradeID="1000000840" ibExecID="00012345.6a000002.01.01"
 transactionID="6711999999" ibOrderID="1100000394" reportDate="20260925"
 tradeDate="20260924" dateTime="20260924;101659" settleDateTarget="20260925"
 exchange="PHLX" buySell="SELL" quantity="-2" tradePrice="4.9" tradeMoney="-980"
 proceeds="980" ibCommission="-1.5" ibCommissionCurrency="USD" taxes="0"
 openCloseIndicator="O" notes="" levelOfDetail="EXECUTION" fifoPnlRealized="0"
 mtmPnl="0"/>
</Trades>
</FlexStatement>
</FlexStatements>
</FlexQueryResponse>
"""


def _confirm_at(directory: Path) -> Path:
    """The tracked confirm, written into `directory` byte for byte as IBKR sent it
    (text mode would end its lines in CRLF on Windows), under the name IBKR gives it."""
    path = directory / "confirm-20260924.xml"
    path.write_bytes(CONFIRM_XML.encode())
    return path


@pytest.fixture()
def confirm_file(tmp_path) -> Path:
    return _confirm_at(tmp_path)


def _quoted(rate: float = 0.8795):
    """An FX source that makes no network call, quoting every pair at `rate`."""
    return lambda currency, base: Quote(price=rate, at=0,
                                        previous_close=None)


def _down(currency: str, base: str) -> Quote:
    """An FX source that cannot be reached."""
    raise FetchError(f"{currency}{base}=X quote: HTTP Error 502")


def _journal(path: Path, base: str = "EUR") -> sqlite3.Connection:
    """A journal whose one statement states `base`, which a confirm converts into."""
    conn = connect_migrated(path)
    add_statement(conn, base_currency=base)
    conn.commit()
    return conn


def _ingest(conn: sqlite3.Connection, path: Path,
            quote: Callable[[str, str], Quote]) -> IngestResult:
    """The confirm at `path` ingested as the `confirm` job ingests one: into the
    base the journal's statements state, at the rates `quote` gives."""
    base = journal_base_currency(conn)
    assert base is not None, "premise: the journal states a base"
    return ingest_confirms(conn, path, base=base, rates=live_rates(path, base, quote))


def _stub_fetch_confirms(monkeypatch) -> None:
    """The confirm fetch answers `CONFIRM_XML`, archived under `archive_dir`."""
    from optjournal import jobs

    def fetch_confirms(_query_id, *, archive_dir, **_kw):
        archive_dir.mkdir(parents=True, exist_ok=True)
        path = _confirm_at(archive_dir)
        return FetchResult(raw_path=path, raw_bytes=path.stat().st_size)

    monkeypatch.setattr(jobs, "fetch_confirms", fetch_confirms)


def _run_confirm(monkeypatch, db: Path, raw: Path,
                 fx: Callable[[str, str], Quote]) -> Outcome:
    """The `confirm` job over `db`, its fetch answering `CONFIRM_XML` into `raw`
    and its rates asked of `fx`."""
    from optjournal import jobs
    from optjournal.config import Home
    from optjournal.feeds import Feeds

    _stub_fetch_confirms(monkeypatch)
    return jobs._confirm(jobs.Context(Home(db, raw), confirm_query_id="777",
                                      feeds=Feeds(fx=fx)))


def test_a_confirm_that_stored_a_fill_unconverted_reads_as_warned(tmp_path, monkeypatch):
    """A confirm whose rate could not be fetched still stores its fills, and says
    so, which is a run that did its work and met what its reader should see: its
    cause is warnings, as a sync's is, so it tints warn rather than ok."""
    from optjournal.outcome import tone_of

    db = tmp_path / "j.db"
    _journal(db).close()
    outcome = _run_confirm(monkeypatch, db, tmp_path / "raw", _down)
    assert (outcome.status, outcome.cause, tone_of(outcome.status, outcome.cause)) == (
        "ok", Cause.WARNINGS, "warn"), outcome
    assert "without a rate into EUR" in outcome.detail, outcome.detail
    _journal(tmp_path / "quoted.db").close()
    quoted = _run_confirm(monkeypatch, tmp_path / "quoted.db", tmp_path / "raw2", _quoted())
    assert quoted.cause is None, "a confirm that met nothing is no warning"


def _read(path: Path) -> Statement:
    return read_reply(path.read_bytes(), expect=ibkr.CONFIRM, source=path.name)


def _fills(path: Path) -> list[NormalisedFill]:
    return [fill for block in _read(path).blocks for fill in block.fills]


def test_the_parse_reads_the_confirms_own_attribute_names(confirm_file):
    """The confirm's attribute names diverge from the Activity Statement's.

    A parser built on the statement's names would produce a row of nulls that
    ingests cleanly and reports a fill worth nothing.
    """
    (fill,) = _fills(confirm_file)
    assert fill.account_id == "U0000000"                  # the FlexStatement's accountId
    assert fill.trade_id == "1000000840"
    assert fill.ib_exec_id == "00012345.6a000002.01.01"   # execID, not ibExecID
    assert fill.trade_price == 4.9                        # price, not tradePrice
    assert fill.ib_commission == -1.393368                # commission, not ibCommission
    assert fill.taxes == 0.0                              # tax, not taxes
    assert fill.ib_order_id == "1100000394"               # orderID, not ibOrderID
    assert fill.proceeds == 980.0
    assert fill.quantity == -2
    assert fill.buy_sell == "SELL"
    assert fill.currency == "USD"
    assert fill.asset_category == "OPT"
    assert fill.level_of_detail == "EXECUTION"
    billed = confirm_file.with_name("confirm-20260925.xml")
    billed.write_text(_with(CONFIRM_XML, commissionCurrency="CHF"), encoding="utf-8")
    (fill,) = _fills(billed)
    assert (fill.currency, fill.ib_commission_currency) == ("USD", "CHF")  # commissionCurrency


def test_open_close_comes_out_of_the_code_field(confirm_file):
    """A confirm has no `openCloseIndicator`; the letter is inside `code`.

    Split into the same two columns the Activity Statement fills, because that is
    what the rest of the journal reads: `history.py` tests `open_close`, and a row
    with 'O' sitting in `notes` instead would read as neither open nor close.
    """
    (fill,) = _fills(confirm_file)
    assert fill.open_close == "O"
    assert fill.notes is None, "the open marker was left in the notes as well"

    def split(code: str) -> tuple[str | None, str | None]:
        path = confirm_file.with_name("confirm-code.xml")
        path.write_text(CONFIRM_XML.replace(' code="O"', code), encoding="utf-8")
        (coded,) = _fills(path)
        return coded.open_close, coded.notes

    # And the mixed case, which is what a real close with a code looks like.
    assert split(' code="C;P"') == ("C", "P")
    # A fill through zero carries both markers, which the Activity Statement
    # stores as "C;O". Keeping only the first reads it as a plain close.
    assert split(' code="C;O;P"') == ("C;O", "P")
    assert split(' code="IPO;M"') == (None, "IPO;M")
    # IBKR's list comma-separated, read by the rule an Activity fill's notes are.
    assert split(' code="O,AFx"') == ("O", "AFx")
    assert split("") == (None, None)


def test_only_execution_rows_are_read(tmp_path):
    """`<Order>` rows carry the SAME attributes and differ only in the level.

    So filtering on the element name would double-count every fill on a query with
    order-level detail enabled. One fill would read as two, at twice the proceeds.
    """
    doubled = CONFIRM_XML.replace(
        "</TradeConfirms>",
        '<Order accountId="U0000000" tradeID="1000000840" quantity="-2"'
        ' price="4.9" proceeds="980" levelOfDetail="ORDER" currency="USD"/>'
        "</TradeConfirms>",
    )
    path = tmp_path / "confirm-doubled.xml"
    path.write_text(doubled, encoding="utf-8")
    fills = _fills(path)
    assert len(fills) == 1, "an ORDER-level row was read as a second execution"
    assert fills[0].level_of_detail == "EXECUTION"


def test_an_activity_statement_pointed_at_this_reader_is_refused(tmp_path):
    """Pointing the confirm query id at the wrong saved query is an easy mistake.

    Refused on the root's `type`, because the alternative is silent: an Activity
    payload has no `<TradeConfirm>` rows, so it would parse to zero fills and report
    a healthy, empty run forever.
    """
    path = tmp_path / "confirm-wrong.xml"
    path.write_text(ACTIVITY_XML, encoding="utf-8")
    with pytest.raises(StatementUnreadable, match="not a Trade Confirmation"):
        _read(path)


def test_a_confirm_takes_the_base_currency_the_journals_statements_state(
    tmp_path, monkeypatch, confirm_file,
):
    """A confirm has no AccountInformation section, so it cannot state the base.

    Read from the journal rather than defaulted, because defaulting to EUR on an
    account that reports in USD would convert every figure by a rate it does not
    need. Here the USD fill is in the base, so no rate is asked for at all.
    """
    def forbidden(*args):
        raise AssertionError("fetched a rate for the base currency")

    assert _read(confirm_file).base_currency is None
    db = tmp_path / "j.db"
    conn = _journal(db, base="USD")
    assert _run_confirm(monkeypatch, db, tmp_path / "raw", forbidden).status == "ok"
    assert conn.execute("SELECT base_currency FROM statements WHERE source_file = ?",
                        (confirm_file.name,)).fetchone()[0] == "USD"
    assert tuple(conn.execute(
        "SELECT fx_rate_to_base, fx_rate_estimated FROM trades").fetchone()) == (1.0, 0)


def test_a_payload_asks_one_rate_per_currency(tmp_path):
    """Fourteen USD fills must not make fourteen requests, nor be converted at
    whatever the rate was at each of them."""
    asked: list[tuple[str, str]] = []

    def quote(currency, base):
        asked.append((currency, base))
        return Quote(price=0.8795, at=0, previous_close=None)

    row = re.search(r"<TradeConfirm .*?/>", CONFIRM_XML, re.S).group(0)
    again = _with(row, tradeID="1000000841", execID="00012345.6a000002.01.02")
    path = tmp_path / "confirm-20260924.xml"
    path.write_text(CONFIRM_XML.replace(row, f"{row}\n{again}"), encoding="utf-8")
    conn = _journal(tmp_path / "j.db")
    assert _ingest(conn, path, quote).trades_inserted == 2
    assert asked == [("USD", "EUR")]


def test_a_rate_that_cannot_be_fetched_is_stored_apart_from_an_estimate(
    tmp_path, confirm_file,
):
    """The fill matters more than the conversion.

    Every native figure on the row is broker-stated and correct; only the base
    conversion is unavailable. Refusing the fill would lose real data over a
    derived number, so the row stands at 1.0, marked 2 where a fetched rate is
    marked 1, so a reader can tell the placeholder from an estimate. The next
    statement corrects both.
    """
    conn = _journal(tmp_path / "j.db")
    _ingest(conn, confirm_file, _down)
    row = conn.execute(
        "SELECT fx_rate_to_base, proceeds_base, fx_rate_estimated FROM trades").fetchone()
    assert tuple(row) == (1.0, 980.0, 2), (
        "a rate the journal could not fetch is stored as one it estimated, so no "
        "reader can tell a 1.0 placeholder from a live rate"
    )


def test_a_rate_that_cannot_be_fetched_is_warned_of_for_the_fills_it_leaves_unconverted(
    tmp_path, confirm_file,
):
    """A warning reports a decision taken. A re-poll finds the fill already held
    and stores nothing at 1.0, so it says nothing, however the fetch went."""
    conn = _journal(tmp_path / "j.db")
    first = _ingest(conn, confirm_file, _down)
    again = _ingest(conn, confirm_file, _down)
    assert first.warnings == [
        "1 USD fill without a rate into EUR: stored unconverted until the statement lands"]
    assert again.warnings == [], "a fill already held was warned of again"


def test_a_confirm_that_names_a_watched_symbols_conid_folds_its_bars(tmp_path, confirm_file):
    """A same-session fill is often the first to name a watched symbol's conid,
    so its ingest moves the `watch:` bars onto it, as a statement's does."""
    from optjournal.bars import upsert_bars
    from optjournal.marketdata import Bar

    conn = _journal(tmp_path / "j.db")
    upsert_bars(conn, conid="watch:GOOG", symbol="GOOG", bar_size="1d", source="yahoo",
                bars=[Bar(ts=1790000000, open=300.0, close=301.0)])
    _ingest(conn, confirm_file, _quoted())
    assert [tuple(r) for r in conn.execute("SELECT conid, close FROM price_bars")] == [
        ("208813720", 301.0)]


def test_ingesting_a_confirm_stores_it_as_provisional(tmp_path, confirm_file):
    """End to end into a real journal: native figures exact, base figures marked."""
    conn = _journal(tmp_path / "j.db")
    result = _ingest(conn, confirm_file, _quoted())
    assert result.trades_inserted == 1

    row = conn.execute("SELECT * FROM trades").fetchone()
    assert row["source_kind"] == "confirm"
    assert row["fx_rate_estimated"] == 1
    assert row["transaction_id"] is None
    # Broker-stated, and therefore exact.
    assert row["trade_price"] == 4.9
    assert row["proceeds"] == 980.0
    # Ours, and therefore approximate, but consistent with the rate stored beside
    # it, which makes the estimate auditable.
    assert row["proceeds_base"] == pytest.approx(980.0 * 0.8795)
    assert row["fifo_pnl_realized"] is None, (
        "a confirm reported a realised P&L, which IBKR does not send"
    )


def test_re_polling_the_same_session_is_free(tmp_path, confirm_file):
    """The poll runs all session, so re-reading this morning must cost nothing.

    Not deduplicated by digest, because `whenGenerated` changes on every request,
    so the bytes are never identical and a digest check would re-ingest every fill
    every poll. The rank check is what makes it idempotent.
    """
    conn = _journal(tmp_path / "j.db")
    first = _ingest(conn, confirm_file, _quoted())
    second = _ingest(conn, confirm_file, _quoted(0.90))
    assert (first.trades_inserted, second.trades_inserted) == (1, 0)
    assert second.trades_skipped_existing == 1
    assert conn.execute("SELECT COUNT(*) AS n FROM trades").fetchone()["n"] == 1
    # The second poll's different rate leaves the stored row alone. A fill has one
    # conversion, and re-rating it every poll would make the day's P&L drift with
    # the FX market rather than with the trading.
    assert conn.execute(
        "SELECT fx_rate_to_base AS r FROM trades").fetchone()["r"] == 0.8795


def test_the_statement_supersedes_the_confirm_without_announcing_it(
    tmp_path, confirm_file,
):
    """The case the ranking exists for.

    The same execution, same `tradeID`, arrives twice: same-session first, settled
    the next morning. The statement has to win, because it carries the realised
    P&L, the settled commission and IBKR's own FX rate. It must not re-announce the
    fill as new, because the morning a reader stops needing to be told about a
    trade is the morning it settles.
    """
    conn = _journal(tmp_path / "j.db")
    _ingest(conn, confirm_file, _quoted())
    # Backdated, because the stamp has second resolution and two ingests a second
    # apart would tie.
    seen_first = "2026-09-24T15:00:00+00:00"
    conn.execute("UPDATE trades SET first_seen_at = ?", (seen_first,))
    conn.commit()

    activity = tmp_path / "activity-20260925T050000Z.xml"
    activity.write_text(ACTIVITY_XML, encoding="utf-8")
    result = ingest_file(conn, activity)

    assert result.trades_superseded == 1, "the statement did not supersede"
    assert result.trades_inserted == 0, (
        "a settled fill was announced as NEW, so the reader is told twice about one "
        "trade -- once when it filled and once when it settled"
    )
    row = conn.execute("SELECT * FROM trades").fetchone()
    assert conn.execute("SELECT COUNT(*) AS n FROM trades").fetchone()["n"] == 1
    assert row["source_kind"] == "activity"
    # The broker's rate replaces ours, and the row stops claiming an estimate.
    assert (row["fx_rate_to_base"], row["fx_rate_estimated"]) == (0.87, 0)
    assert row["transaction_id"] == "6711999999", "the settled id did not land"
    assert row["ib_commission"] == -1.5, "the settled commission did not land"
    assert row["fifo_pnl_realized"] == 0.0, "realised P&L is still unknown"
    assert row["first_seen_at"] == seen_first, (
        "a supersede re-dated first_seen_at, so every trade confirmed yesterday "
        "reads as new the morning its statement lands"
    )


def test_a_superseded_row_equals_one_the_statement_wrote_from_scratch(
    tmp_path, confirm_file,
):
    """A supersede must leave the winning source's row ENTIRE, not a blend.

    Every column the confirm wrote is SCRAMBLED first, so a column the supersede
    forgets is a column that stays wrong. Against a confirm that diverges in only
    two fields, a column dropped from the update goes unnoticed. The key and
    `source_kind` are left alone, since a scrambled rank makes the supersede
    unreachable, and `first_seen_at` is the one field a supersede keeps.
    """
    activity = tmp_path / "activity-20260925T050000Z.xml"
    activity.write_text(ACTIVITY_XML, encoding="utf-8")

    superseded = _journal(tmp_path / "superseded.db")
    _ingest(superseded, confirm_file, _quoted())
    keep = {"broker", "trade_id", "source_kind"}
    columns = [r["name"] for r in superseded.execute("PRAGMA table_info(trades)")
               if r["name"] not in keep]
    # `source_file` stays a valid foreign key while still being the wrong answer.
    superseded.execute("UPDATE trades SET " + ", ".join(
        f"{c} = " + (f"'{confirm_file.name}'" if c == "source_file"
                     else "'SCRAMBLED-' || trade_id")
        for c in columns))
    superseded.commit()
    ingest_file(superseded, activity)

    direct = connect_migrated(tmp_path / "direct.db")
    ingest_file(direct, activity)

    def row(conn):
        stored = dict(conn.execute("SELECT * FROM trades").fetchone())
        return {k: v for k, v in stored.items() if k != "first_seen_at"}

    got, want = row(superseded), row(direct)
    assert {c: (got[c], want[c]) for c in want if got[c] != want[c]} == {}


def test_a_confirm_cannot_walk_a_settled_row_back(tmp_path, confirm_file, conn):
    """The other direction, which is the one that would corrupt the journal.

    A confirm query re-run after the statement has landed is ordinary, since the
    poll does not know what the sync did, and it must not replace settled figures
    with what the fill looked like mid-session.
    """
    activity = tmp_path / "activity-20260925T050000Z.xml"
    activity.write_text(ACTIVITY_XML, encoding="utf-8")
    ingest_file(conn, activity)

    result = _ingest(conn, confirm_file, _quoted())
    assert result.trades_skipped_existing == 1
    assert result.trades_superseded == 0
    row = conn.execute("SELECT * FROM trades").fetchone()
    assert (row["source_kind"], row["fx_rate_estimated"]) == ("activity", 0)
    assert row["ib_commission"] == -1.5, "a confirm overwrote the settled commission"


def test_a_confirm_that_fails_part_way_leaves_nothing_behind(tmp_path):
    """A payload is one unit of work.

    A second execution restating the first's execution id under another trade id
    is refused by `trades_exec` after the provenance row and the first fill are
    written, so a unit that kept them would claim a file whose fills never landed
    whole.
    """
    db = tmp_path / "j.db"
    conn = _journal(db)
    path = tmp_path / "confirm-20260924.xml"
    row = re.search(r"<TradeConfirm .*?/>", CONFIRM_XML, re.S).group(0)
    again = row.replace('tradeID="1000000840"', 'tradeID="1000000841"')
    path.write_text(CONFIRM_XML.replace(row, f"{row}\n{again}"), encoding="utf-8")
    with pytest.raises(sqlite3.IntegrityError, match="ib_exec_id"), write(db) as unit:
        _ingest(unit, path, _quoted())
    assert conn.execute("SELECT COUNT(*) FROM statements WHERE source_file = ?",
                        (path.name,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0

    path.write_text(CONFIRM_XML, encoding="utf-8")
    with write(db) as unit:
        result = _ingest(unit, path, _quoted())
    assert result.trades_inserted == 1


def test_a_confirm_stores_its_dates_in_the_forms_the_statement_does(
    tmp_path, confirm_file,
):
    """Every reader of these columns expects the statement's forms.

    The statement's `20260924;101659` is stored as `2026-09-24 10:16:59`. Stored as
    IBKR's compact text, a same-session fill reads as no time at all to replay's
    `epoch_et`, a month filter's `LIKE '2026-09%'` misses it, and the page shows the
    raw stamp. Compared against the activity row for the SAME execution, so the two
    forms cannot drift apart.
    """
    from optjournal.clock import epoch_et

    columns = "trade_date, date_time, expiry"
    confirm_db = _journal(tmp_path / "c.db")
    _ingest(confirm_db, confirm_file, _quoted())
    from_confirm = tuple(confirm_db.execute(f"SELECT {columns} FROM trades").fetchone())

    activity = tmp_path / "activity-20260925T050000Z.xml"
    activity.write_text(ACTIVITY_XML, encoding="utf-8")
    activity_db = connect_migrated(tmp_path / "a.db")
    ingest_file(activity_db, activity)
    from_activity = tuple(
        activity_db.execute(f"SELECT {columns} FROM trades").fetchone())

    assert from_confirm == from_activity == (
        "2026-09-24", "2026-09-24 10:16:59", "2026-10-30")
    assert epoch_et(from_confirm[1]) is not None

    stored = confirm_db.execute(
        "SELECT from_date, to_date, when_generated FROM statements WHERE source_file = ?",
        (confirm_file.name,)).fetchone()
    assert tuple(stored) == ("2026-09-24", "2026-09-24", "2026-09-24 11:12:00")
    statement = activity_db.execute(
        "SELECT from_date, when_generated FROM statements").fetchone()
    assert tuple(statement) == ("2026-09-24", "2026-09-25 05:00:00"), (
        "the statement's own forms moved; the confirm must follow them"
    )


@pytest.mark.parametrize(("body", "says"), [
    ('<FlexQueryResponse type="TCF"><FlexStatements count="0"/></FlexQueryResponse>',
     "holds no FlexStatement"),
    (CONFIRM_XML.replace("FlexQueryResponse", "FlexReply"), "not a Flex statement"),
], ids=["no-statement", "another-root"])
def test_a_confirm_that_is_not_a_flex_statement_is_refused(tmp_path, body, says):
    """Read by the statement's own root check, so a payload holding no statement is
    a refusal rather than a healthy run that found no fill."""
    path = tmp_path / "confirm-20260924.xml"
    path.write_text(body, encoding="utf-8")
    conn = _journal(tmp_path / "j.db")
    with pytest.raises(StatementUnreadable, match=says):
        _ingest(conn, path, _quoted())


@pytest.mark.parametrize(("attribute", "sent"), [
    ("price", "4.9"), ("proceeds", "980"), ("commission", "-1.393368"),
    ("strike", "310"),
])
@pytest.mark.parametrize("value", ["1.2.3", "nan", "inf", "1_0",
                                   pytest.param("9" * 400, id="overflow")])
def test_a_number_that_does_not_parse_refuses_the_confirm(tmp_path, attribute,
                                                          sent, value):
    """A confirm's figures are read by the statement's rule: a value that is not a
    finite decimal refuses the payload, naming the file and the field, and nothing
    is written from it. The refusal is the statement's too, which the job records
    as a refused run."""
    assert f'{attribute}="{sent}"' in CONFIRM_XML
    path = tmp_path / "confirm-broken.xml"
    path.write_text(CONFIRM_XML.replace(f'{attribute}="{sent}"',
                                        f'{attribute}="{value}"'), encoding="utf-8")
    conn = _journal(tmp_path / "j.db")
    with pytest.raises(StatementUnreadable,
                       match=rf"confirm-broken.xml could not be parsed: {attribute}=") as refused:
        _ingest(conn, path, _quoted())
    assert cause_of(refused.value) is Cause.REFUSED, "the job read the refusal as a bug"
    assert conn.execute("SELECT COUNT(*) FROM statements WHERE source_file = ?",
                        (path.name,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0


def test_a_confirm_archive_is_named_for_the_session_it_holds(tmp_path, monkeypatch):
    """Named by the payload's own `toDate`, not the poll's UTC date.

    By the UTC date an evening poll files Monday's session under Tuesday. By
    `toDate` a file holds what its name says, and the next day's first poll cannot
    overwrite it.
    """
    from optjournal import flex

    payload = CONFIRM_XML.replace('fromDate="20260924" toDate="20260924"',
                                  'fromDate="20260928" toDate="20260928"').encode()
    monkeypatch.setattr(flex, "read_token", lambda: "tok")
    monkeypatch.setattr(flex, "_download", lambda *_a: payload)
    result = flex.fetch_confirms("1621016", archive_dir=tmp_path,
                                 from_date=None, to_date=None, force=True, interactive=False)
    assert result.raw_path.name == "confirm-20260928.xml"
    assert result.raw_path.read_bytes() == payload


def test_re_ingesting_a_grown_confirm_refreshes_its_statement_row(tmp_path):
    """Each poll overwrites the day's file with a payload that is later and may
    cover more, so the provenance row follows the file it describes, not the
    first poll's period and stamp.
    """
    conn = _journal(tmp_path / "j.db")
    path = _confirm_at(tmp_path)
    _ingest(conn, path, _quoted())

    path.write_text(CONFIRM_XML.replace(
        'toDate="20260924"', 'toDate="20260925"').replace(
        'whenGenerated="20260924;111200"', 'whenGenerated="20260925;153000"'),
        encoding="utf-8")
    _ingest(conn, path, _quoted())
    row = conn.execute(
        "SELECT from_date, to_date, when_generated FROM statements WHERE source_file = ?",
        (path.name,)).fetchone()
    assert tuple(row) == ("2026-09-24", "2026-09-25", "2026-09-25 15:30:00")


# --------------------------------------------------------------------------
# A same-session close's P&L, replayed FIFO from the fills on record.
# --------------------------------------------------------------------------

def _ledger(*fills: tuple[int, float, str]) -> list[LedgerFill]:
    """One contract's fills, oldest first, numbered from 1: (quantity, cash, code)."""
    return [LedgerFill(str(n), quantity, cash, code)
            for n, (quantity, cash, code) in enumerate(fills, 1)]


def test_a_partial_close_realises_only_the_units_it_closes():
    fills = _ledger((-3, 597.0, "O"), (1, -101.0, "C"), (2, -202.0, "C"))
    assert fifo_realized(fills, "2") == pytest.approx(98.0)
    assert fifo_realized(fills, "3") == pytest.approx(196.0)


def test_a_close_matches_the_oldest_lots_first():
    """One unit opened at 300 and two at 200, bought back two at 100 and one at 50."""
    fills = _ledger((-1, 300.0, "O"), (-2, 400.0, "O"),
                    (2, -200.0, "C"), (1, -50.0, "C"))
    assert fifo_realized(fills, "3") == pytest.approx((300 - 100) + (200 - 100))
    assert fifo_realized(fills, "4") == pytest.approx(200 - 50)


def test_a_reversal_realises_only_the_part_that_closes():
    """Long one, sold three through zero: one unit closes, two open a short lot."""
    fills = _ledger((1, -101.0, "O"), (-3, 597.0, "C;O"), (2, -202.0, "C"))
    assert fifo_realized(fills, "2") == pytest.approx(199 - 101)
    assert fifo_realized(fills, "3") == pytest.approx(2 * (199 - 101))


def test_a_close_larger_than_the_lots_on_record_has_no_estimate():
    """The rest was opened before the journal's records begin, at a price unknown here."""
    assert fifo_realized(_ledger((-1, 199.0, "O"), (2, -202.0, "C")), "2") is None
    assert fifo_realized(_ledger((1, -101.0, "C")), "1") is None


def test_a_fill_through_zero_that_closes_nothing_on_record_has_no_estimate():
    """A `C;O` sale whose closing part closes a lot from before the journal's
    records matches nothing here: it is not a plain close, so its leftover opens a
    lot, but a close priced against nothing is no estimate, not a P&L of zero."""
    assert fifo_realized(_ledger((-3, 597.0, "C;O")), "1") is None


def test_closing_a_lot_from_before_the_records_opens_nothing():
    """Opened as a long, that leftover would absorb the next sell and misprice the close."""
    fills = _ledger((1, -50.0, "C"), (-1, 199.0, "O"), (1, -101.0, "C"))
    assert fifo_realized(fills, "3") == pytest.approx(98.0)


@pytest.mark.parametrize("statements", [
    pytest.param([DEMO_STATEMENT], id="demo"),
    pytest.param(LIVE_STATEMENTS, id="live", marks=needs_live)])
def test_the_replay_reproduces_every_settled_close(conn, statements):
    """The standing check that the estimate follows IBKR's own rule, over the
    demo's statement and the live archive: each settled close read as one this
    session's confirm brought, unpriced, and priced as a poll prices it. A close
    the replay cannot price is allowed, since that is the honest answer for a
    lot opened before the archive. A priced one that misses by a cent is not.
    """
    for path in statements:
        ingest_file(conn, path)
    booked = dict(conn.execute(
        "SELECT trade_id, fifo_pnl_realized FROM trades"
        " WHERE open_close LIKE '%C%' AND fifo_pnl_realized IS NOT NULL").fetchall())
    conn.execute("UPDATE trades SET source_kind = 'confirm', fifo_pnl_realized = NULL"
                 f" WHERE trade_id IN ({', '.join('?' * len(booked))})", list(booked))
    priced, wrong = 0, []
    for trade_id, ledger in unpriced_closes(conn).items():
        estimate = fifo_realized(ledger, trade_id)
        if estimate is None:
            continue
        priced += 1
        if abs(estimate - booked[trade_id]) >= 0.005:
            wrong.append((trade_id, estimate, booked[trade_id]))
    assert priced, "no settled close in the corpus was priced at all"
    assert not wrong, f"{len(wrong)} of {priced} closes disagree with IBKR, first: {wrong[:5]}"


# --------------------------------------------------------------------------
# The estimate in the journal: written by the confirm, replaced by the statement.
# --------------------------------------------------------------------------

def _with(xml: str, **attrs: str) -> str:
    """`xml` with each named attribute set. Each name must occur exactly once."""
    for name, value in attrs.items():
        xml, count = re.subn(rf'(?<=\s){name}="[^"]*"', f'{name}="{value}"', xml)
        assert count == 1, name
    return xml


#: The GOOG 310P sold in ACTIVITY_XML, bought back the next session for 1.20.
_BUYBACK = {"tradeID": "1000100001", "tradeDate": "20260925",
            "dateTime": "20260925;143000", "buySell": "BUY", "quantity": "2",
            "proceeds": "-240"}
BUYBACK_CONFIRM_XML = _with(
    CONFIRM_XML, **_BUYBACK, execID="00012345.6a000002.02.01",
    orderID="1100000395", price="1.2", amount="240", netCash="-241.393368", code="C")
BUYBACK_ACTIVITY_XML = _with(
    ACTIVITY_XML, **_BUYBACK, ibExecID="00012345.6a000002.02.01",
    transactionID="6712000000", ibOrderID="1100000395", tradePrice="1.2",
    tradeMoney="240", ibCommission="-1.4", openCloseIndicator="C",
    fifoPnlRealized="737.1", whenGenerated="20260926;050000")
#: The sale's 980 less 1.50, plus the buyback's -240 less 1.393368.
BUYBACK_ESTIMATE = 978.5 - 241.393368


def _sold(tmp_path: Path):
    """A journal holding the settled sale, and the buyback's confirm on disk."""
    conn = connect_migrated(tmp_path / "j.db")
    sale = tmp_path / "activity-20260925T050000Z.xml"
    sale.write_text(ACTIVITY_XML, encoding="utf-8")
    ingest_file(conn, sale)
    confirm = tmp_path / "confirm-20260925.xml"
    confirm.write_text(BUYBACK_CONFIRM_XML, encoding="utf-8")
    return conn, confirm


def _buyback(conn):
    return conn.execute("SELECT * FROM trades WHERE trade_id = '1000100001'").fetchone()


def test_a_same_session_close_is_priced_from_the_sale_it_closes(tmp_path):
    conn, confirm = _sold(tmp_path)
    _ingest(conn, confirm, _quoted())
    row = _buyback(conn)
    assert row["pnl_estimated"] == 1
    assert row["fifo_pnl_realized"] == pytest.approx(BUYBACK_ESTIMATE)
    assert row["fifo_pnl_realized_base"] == pytest.approx(BUYBACK_ESTIMATE * 0.8795), (
        "the base figure is not the native at the row's own rate")


def test_a_close_counts_as_unpriced_until_the_estimate_prices_it(tmp_path):
    """The closes the estimate prices and the closes the page counts unpriced are
    one rule: a close priced from the sale it closes leaves the count, and one with
    nothing on record to close stays in it."""
    conn, confirm = _sold(tmp_path)
    _ingest(conn, confirm, _quoted())
    alone = _journal(tmp_path / "alone" / "j.db")
    _ingest(alone, confirm, _quoted())
    today = date(2026, 9, 24)
    assert (provisional(conn, today=today)["unpriced"],
            provisional(alone, today=today)["unpriced"]) == (0, 1)


def test_re_polling_a_priced_close_changes_nothing(tmp_path):
    conn, confirm = _sold(tmp_path)
    _ingest(conn, confirm, _quoted())
    before = [tuple(r) for r in conn.execute("SELECT * FROM trades ORDER BY trade_id")]
    again = _ingest(conn, confirm, _quoted(0.90))
    assert (again.trades_inserted, again.trades_skipped_existing) == (0, 1)
    assert [tuple(r) for r in conn.execute(
        "SELECT * FROM trades ORDER BY trade_id")] == before


def test_the_statement_replaces_the_estimate_with_ibkrs_own(tmp_path):
    conn, confirm = _sold(tmp_path)
    _ingest(conn, confirm, _quoted())
    assert _buyback(conn)["pnl_estimated"] == 1
    settled = tmp_path / "activity-20260926T050000Z.xml"
    settled.write_text(BUYBACK_ACTIVITY_XML, encoding="utf-8")
    assert ingest_file(conn, settled).trades_superseded == 1
    row = _buyback(conn)
    assert (row["source_kind"], row["pnl_estimated"]) == ("activity", 0), (
        "the settled row still claims an estimate")
    assert row["fifo_pnl_realized"] == 737.1
    assert row["fifo_pnl_realized_base"] == pytest.approx(737.1 * 0.87)


def test_a_close_with_nothing_on_record_to_close_stays_unpriced(tmp_path):
    """No sale in the journal, so the replay has no lot and the close has no P&L."""
    conn = _journal(tmp_path / "j.db")
    confirm = tmp_path / "confirm-20260925.xml"
    confirm.write_text(BUYBACK_CONFIRM_XML, encoding="utf-8")
    _ingest(conn, confirm, _quoted())
    row = _buyback(conn)
    assert (row["fifo_pnl_realized"], row["pnl_estimated"]) == (None, 0)


# --- the statement is the record of its own period ----------------------------


def _confirmed_then_settled(tmp_path: Path, **settled: str):
    """A journal holding the sale's confirm, then a statement with `settled` set,
    and that statement's ingest result."""
    conn = _journal(tmp_path / "j.db")
    confirm = _confirm_at(tmp_path)
    _ingest(conn, confirm, _quoted())
    activity = tmp_path / "activity-20260925T050000Z.xml"
    activity.write_text(_with(ACTIVITY_XML, **settled), encoding="utf-8")
    return conn, ingest_file(conn, activity)


def _stored(conn) -> list[tuple]:
    return [tuple(r) for r in conn.execute(
        "SELECT trade_id, source_kind, quantity FROM trades ORDER BY trade_id")]


def test_a_confirm_the_statement_records_under_another_id_is_replaced_not_kept(
    tmp_path,
):
    """The statement holds the sale under its own trade id. The confirm's row, which
    it does not hold, would stand beside it as a second sale, so the contract would
    net -4 where the account holds -2."""
    conn, result = _confirmed_then_settled(tmp_path, tradeID="1000000999",
                                           ibExecID="00012345.6a000002.09.01")
    assert _stored(conn) == [("1000000999", "activity", -2)]
    assert result.confirms_dropped == 1


def test_a_confirm_the_statement_records_under_another_id_with_its_exec_id_lands(
    tmp_path,
):
    """The same execution id under a new trade id. While the confirm's row holds
    that id, the one-row-per-execution index would refuse the statement's row, and
    the whole statement with it."""
    conn, result = _confirmed_then_settled(tmp_path, tradeID="1000000999")
    assert _stored(conn) == [("1000000999", "activity", -2)]
    assert result.confirms_dropped == 1


def test_a_statement_for_an_earlier_period_leaves_todays_confirms_alone(tmp_path):
    """A statement speaks for its own days only: today's fills are not in it
    because they have not settled, not because they did not happen."""
    conn, result = _confirmed_then_settled(
        tmp_path, fromDate="20260922", toDate="20260923", tradeID="1000000001",
        ibExecID="00012345.6a000001.01.01", transactionID="6711000001",
        tradeDate="20260922", dateTime="20260922;101659", reportDate="20260922")
    assert _stored(conn) == [("1000000001", "activity", -2),
                             ("1000000840", "confirm", -2)]
    assert result.confirms_dropped == 0


def test_each_account_block_settles_its_own_confirms(tmp_path):
    """One provenance row stands for the whole file, so it names one account. The
    confirm of the account whose block comes second is settled all the same."""
    other = ('<FlexStatement accountId="U1111111" fromDate="20260924"'
             ' toDate="20260925" period="LastMonth" whenGenerated="20260925;050000">\n'
             '<AccountInformation accountId="U1111111" currency="EUR"/>\n'
             '</FlexStatement>\n')
    two = ACTIVITY_XML.replace('<FlexStatements count="1">\n',
                               '<FlexStatements count="2">\n' + other)
    assert two != ACTIVITY_XML
    conn = _journal(tmp_path / "j.db")
    confirm = _confirm_at(tmp_path)
    _ingest(conn, confirm, _quoted())
    activity = tmp_path / "activity-20260925T050000Z.xml"
    activity.write_text(_with(two, tradeID="1000000999"), encoding="utf-8")
    assert ingest_file(conn, activity).confirms_dropped == 1
    assert _stored(conn) == [("1000000999", "activity", -2)]


def test_ingest_names_the_confirms_a_statement_dropped(tmp_path, capsys):
    db = tmp_path / "j.db"
    confirm = _confirm_at(tmp_path)
    with write(db) as conn:
        add_statement(conn)
        _ingest(conn, confirm, _quoted())
    activity = tmp_path / "activity-20260925T050000Z.xml"
    activity.write_text(_with(ACTIVITY_XML, tradeID="1000000999"), encoding="utf-8")
    assert main(["ingest", str(activity), "--db", str(db)]) == 0
    assert "confirms dropped 1," in capsys.readouterr().out


def test_optjournal_confirms_before_any_statement_is_no_data_and_asks_nothing(
        tmp_path, capsys, monkeypatch):
    """A journal no statement has landed in has no base currency to convert a
    confirm into, which the next sync clears: no data (3), which a scheduled
    caller reads as nothing to report, not a configuration it must fix, and no
    request is spent finding that out."""
    from optjournal import cli, jobs

    def spent(*_a, **_k):
        raise AssertionError("a confirm was fetched for a journal with no base currency")

    monkeypatch.setattr(jobs, "fetch_confirms", spent)
    code = main(["confirms", "777", "--db", str(tmp_path / "j.db"),
                 "--archive", str(tmp_path / "raw")])
    assert (code, capsys.readouterr().err.strip()) == (
        cli.EXIT_NO_DATA, "Nothing fetched: no ingested statement to read the base currency "
                          "from; a sync has to land first.")


def test_optjournal_confirms_reports_what_it_folded_in(tmp_path, capsys, monkeypatch, clock):
    """The fetch is stubbed and the rate fixed; the report is the command's own."""
    from datetime import UTC, datetime

    from optjournal import marketdata

    clock["t"] = datetime(2026, 9, 24, 18, tzinfo=UTC)

    db = tmp_path / "j.db"
    conn = connect_migrated(db)
    add_statement(conn)
    conn.commit()
    conn.close()

    _stub_fetch_confirms(monkeypatch)
    monkeypatch.setattr(marketdata, "fetch_quote", lambda symbol, **_k: Quote(
        price=0.8795, at=0, previous_close=None))
    assert main(["confirms", "777", "--db", str(db),
                 "--archive", str(tmp_path / "raw")]) == 0
    size = len(CONFIRM_XML.encode())
    assert capsys.readouterr().out.splitlines() == [
        f"confirms 777  {size:,} bytes -> confirm-20260924.xml",
        "  1 new, 0 already known",
        "  1 same-session fill (newest 24 Sep). Their P&L is estimated from your fills,",
        "  and base-currency figures use a live FX rate. The next statement replaces",
        "  both with IBKR's.",
    ]


def test_the_confirm_job_asks_its_rates_with_the_write_lock_free(tmp_path, monkeypatch):
    """A rate is a fetch, as slow as the feed is, and the unit that stores the
    confirm holds the journal's write lock, so asked inside it a slow feed holds
    every other writer out: a write-up or a watchlist save waits as long as the
    fetch may take (`net.TIMEOUT_S`, `db.BUSY_TIMEOUT_MS`), then fails."""
    db = tmp_path / "j.db"
    _journal(db).close()
    asked: list[tuple[str, str | None]] = []

    def fx(currency: str, base: str) -> Quote:
        other = sqlite3.connect(db, timeout=0)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
            asked.append((currency, None))
        except sqlite3.OperationalError as exc:
            asked.append((currency, str(exc)))
        finally:
            other.close()
        return _quoted()(currency, base)

    assert _run_confirm(monkeypatch, db, tmp_path / "raw", fx).status == "ok"
    assert asked == [("USD", None)], "another writer was refused while a rate was asked"


def test_optjournal_confirms_is_the_confirm_job_run_by_hand(tmp_path, capsys, monkeypatch,
                                                            ibkr):
    """The command runs the `confirm` job, so its run is in the ledger the page
    reads, and a confirm poll already running answers busy rather than fetching a
    second time beside it."""
    from conftest import FLEX_ACCEPTED

    from optjournal import cli, locks, marketdata, runner
    from optjournal.config import Home

    db, raw = tmp_path / "j.db", tmp_path / "raw"
    conn = connect_migrated(db)
    add_statement(conn)
    conn.commit()
    # Not the demo's account, which a journal holding it refuses to fetch for.
    reply = CONFIRM_XML.replace('accountId="U0000000"', 'accountId="U1"').encode()
    ibkr.answer = lambda stage, _q: FLEX_ACCEPTED if stage == "SendRequest" else reply
    monkeypatch.setattr(marketdata, "fetch_quote", lambda symbol, **_k: Quote(
        price=0.8795, at=0, previous_close=None))
    argv = ["confirms", "777", "--db", str(db), "--archive", str(raw)]

    assert main(argv) == cli.EXIT_OK
    assert [(r["job"], r["status"]) for r in conn.execute(
        "SELECT job, status FROM job_runs")] == [("confirm", "ok")]
    with locks.locked(Home(db, raw).job_lock("confirm")):
        monkeypatch.setattr(runner, "STEP_S", 0)
        assert main([*argv, "--force"]) == cli.EXIT_THROTTLED
    assert "confirm is already running" in capsys.readouterr().err
    assert len([a for a in ibkr.asked if a[0] == "SendRequest"]) == 1


def test_every_report_over_an_estimate_says_what_the_page_says(tmp_path, capsys, clock):
    """`history`, `orders` and `history --json` carry the provisional sentence the
    Dashboard's banner prints, and a settled journal prints none of it."""
    import json
    from datetime import UTC, datetime

    clock["t"] = datetime(2026, 10, 21, 18, tzinfo=UTC)
    db = tmp_path / "j.db"
    with write(db) as conn:
        add_statement(conn)
    argv = ["--db", str(db)]
    main(["history", *argv])
    main(["orders", *argv])
    assert "same-session" not in capsys.readouterr().out

    confirm = _confirm_at(tmp_path)
    with write(db) as conn:
        _ingest(conn, confirm, _quoted())
    said = ("  1 same-session fill (newest 24 Sep). Their P&L is estimated from your fills,\n"
            "  and base-currency figures use a live FX rate. The next statement replaces\n"
            "  both with IBKR's.")
    for command in ("history", "orders"):
        assert main([command, *argv]) == 0
        assert said in capsys.readouterr().out, command
    assert main(["history", "--json", *argv]) == 0
    assert json.loads(capsys.readouterr().out)["provisional"]["says"] == {
        "count": "1 same-session fill (newest 24 Sep)",
        "means": "Their P&L is estimated from your fills, and base-currency figures use a"
                 " live FX rate. The next statement replaces both with IBKR's."}


def test_a_report_says_so_only_of_the_same_session_fills_it_holds(populated, capsys):
    """`orders` lists options and `history` the categories it is asked for, options
    by default, so each prints the same-session sentence of those fills alone: a
    stock fill from a confirm qualifies the stock history and every category's,
    never the options orders or the options history."""
    import json

    with write(populated) as conn:
        conn.execute("UPDATE trades SET source_kind = 'confirm', fx_rate_estimated = 1"
                     " WHERE trade_id = (SELECT trade_id FROM trades"
                     " WHERE asset_category = 'STK' ORDER BY trade_date DESC LIMIT 1)")
    said = {}
    for argv in (["orders"], ["history"], ["history", "--assets", "STK"],
                 ["history", "--assets", "ALL"]):
        assert main([*argv, "--db", str(populated)]) == 0, argv
        said[" ".join(argv)] = "same-session fill" in capsys.readouterr().out
    assert main(["history", "--json", "--db", str(populated)]) == 0
    said["history --json"] = json.loads(capsys.readouterr().out)["provisional"]["says"] is not None
    assert said == {"orders": False, "history": False, "history --assets STK": True,
                    "history --assets ALL": True, "history --json": False}


def test_the_provisional_sentence_says_a_rate_that_could_not_be_fetched_is_missing(
        tmp_path):
    """A EUR account's USD confirm whose rate could not be fetched is stored at 1.0,
    so its base figures are its native ones: the sentence says so, never that they
    use a live rate, and counts it apart from a fill converted at one."""
    conn = _journal(tmp_path / "j.db")
    confirm = _confirm_at(tmp_path)
    _ingest(conn, confirm, _down)
    pending = provisional(conn, today=date(2026, 9, 24))
    assert pending["says"] == {
        "count": "1 same-session fill (newest 24 Sep)",
        "means": "Their P&L is estimated from your fills. 1 fill has no FX rate, so its"
                 " base-currency figures are its native ones. The next statement"
                 " replaces both with IBKR's."}
    assert (pending["estimated"], pending["unconverted"]) == (0, 1)


def test_the_provisional_sentence_names_what_is_estimated_and_the_year_when_not_this_one(
        tmp_path):
    """A confirm on an account of its own currency has an estimated P&L and no
    estimated rate, so the statement replaces one thing, not both; a newest day in
    another year says its year, as the page's dates do."""
    conn = _journal(tmp_path / "j.db", base="USD")
    confirm = _confirm_at(tmp_path)
    _ingest(conn, confirm, _down)
    assert provisional(conn, today=date(2027, 1, 4))["says"] == {
        "count": "1 same-session fill (newest 24 Sep '26)",
        "means": "Their P&L is estimated from your fills. The next statement replaces it"
                 " with IBKR's."}
