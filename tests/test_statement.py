"""The broker seam: a statement read once, into broker-neutral shapes.

`ingest` writes the `Statement` that `statement.read_statement` returns, never an
IBKR attribute. These tests pin what the reader takes from the XML, what it
refuses, and that the schema keeps two brokers' rows apart.
"""

from __future__ import annotations

import dataclasses
import json
import re
from typing import get_args, get_type_hints

import pytest
from conftest import DEMO_STATEMENT, ROOT, connect_migrated

from optjournal import ibkr
from optjournal.db import DEFAULT_BROKER
from optjournal.fills import (
    NormalisedCash,
    NormalisedFill,
    NormalisedNav,
    NormalisedPosition,
    NormalisedSecurity,
)
from optjournal.ingest import ingest_file
from optjournal.statement import StatementMeta, StatementUnreadable, read_reply, read_statement
from optjournal.stored import option_book


def test_dates_and_codes_are_stored_in_the_forms_the_journal_reads(tmp_path):
    """IBKR's compact `20250114;143005` reaches every reader as ISO, and a code
    list as `;`-joined tokens, whichever separator IBKR used."""
    text = DEMO_STATEMENT.read_text(encoding="utf-8")
    first = re.search(r"<Trade [^>]*/>", text).group(0)
    assert 'dateTime="20250114;143005"' in first and 'notes=""' in first
    path = tmp_path / DEMO_STATEMENT.name
    path.write_text(text.replace(first, first.replace('notes=""', 'notes="P,AFx"')),
                    encoding="utf-8")
    fill = read_statement(path).blocks[0].fills[0]
    assert (fill.trade_date, fill.date_time, fill.notes) == (
        "2025-01-14", "2025-01-14 14:30:05", "P;AFx")


def test_an_attribute_is_read_without_the_spaces_around_it(tmp_path, conn):
    """One text rule for both readers. A statement's `buySell=" SELL "` is stored as
    `SELL`, as a confirm's is, because no filter on `SELL` finds `" SELL "`."""
    text = DEMO_STATEMENT.read_text(encoding="utf-8")
    first = re.search(r"<Trade [^>]*/>", text).group(0)
    assert 'buySell="SELL"' in first
    path = tmp_path / DEMO_STATEMENT.name
    path.write_text(text.replace(first, first.replace('buySell="SELL"', 'buySell=" SELL "')),
                    encoding="utf-8")
    ingest_file(conn, path)
    stored = conn.execute("SELECT buy_sell FROM trades WHERE trade_id = ?",
                          (re.search(r'tradeID="(\d+)"', first).group(1),)).fetchone()
    assert stored["buy_sell"] == "SELL"


#: The attributes the row maps of both replies read as one of IBKR's codes: a
#: category, a right, a side, a currency and the open/close marker, which a
#: confirm states inside `code`.
_CODES = ("assetCategory", "putCall", "buySell", "currency", "ibCommissionCurrency",
          "commissionCurrency", "openCloseIndicator", "code")


def _rows(text: str, reply: ibkr.ReplyKind) -> list[object]:
    """Every row `text` reads into, each without the attributes it kept as sent."""
    blocks = read_reply(text.encode(), expect=reply, source=f"{reply.prefix}.xml").blocks
    return [dataclasses.replace(row, raw={}) for block in blocks
            for rows in (block.fills, block.cash, block.positions, block.securities)
            for row in rows]


@pytest.mark.parametrize("reply", [ibkr.ACTIVITY, ibkr.CONFIRM])
def test_ibkrs_codes_are_read_in_upper_case_whatever_case_they_arrive_in(reply):
    """Codes the journal compares exactly, in SQL too, so every row map of both
    replies reads each in upper case, as IBKR writes them: a fill stored as `opt`
    would be in no category's book, and one marked `c` would close nothing."""
    from test_confirms import CONFIRM_XML

    text = (DEMO_STATEMENT.read_text(encoding="utf-8") if reply is ibkr.ACTIVITY
            else CONFIRM_XML)
    lowered, count = re.subn(rf'\b({"|".join(_CODES)})="([^"]+)"',
                             lambda m: f'{m[1]}="{m[2].lower()}"', text)
    assert count > 5 and lowered != text
    assert _rows(lowered, reply) == _rows(text, reply)


def test_an_absent_transaction_id_is_stored_as_none_as_a_confirms_is(tmp_path, conn):
    """One spelling of an absent identifier. A statement's fill with an empty
    transactionID is stored as None, as a confirm's is, never as ''."""
    text = DEMO_STATEMENT.read_text(encoding="utf-8")
    first = re.search(r"<Trade [^>]*/>", text).group(0)
    path = tmp_path / DEMO_STATEMENT.name
    path.write_text(text.replace(first, re.sub(r'transactionID="[^"]*"', 'transactionID=""',
                                               first)), encoding="utf-8")
    ingest_file(conn, path)
    stored = conn.execute("SELECT transaction_id FROM trades WHERE trade_id = ?",
                          (re.search(r'tradeID="(\d+)"', first).group(1),)).fetchone()
    assert stored["transaction_id"] is None


def test_missing_execution_ids_do_not_collide(tmp_path, conn):
    """Trade id is the identity when a broker omits its secondary execution id."""
    text, blanked = re.subn(r'ibExecID="[^"]*"', 'ibExecID=""',
                            DEMO_STATEMENT.read_text(encoding="utf-8"))
    assert blanked >= 2
    statement = tmp_path / DEMO_STATEMENT.name
    statement.write_text(text, encoding="utf-8")
    result = ingest_file(conn, statement)

    assert result.trades_inserted == blanked
    rows = conn.execute("SELECT ib_exec_id FROM trades").fetchall()
    assert len(rows) == blanked
    assert all(row["ib_exec_id"] is None for row in rows)


@pytest.mark.parametrize(("shape", "table"), [
    (NormalisedFill, "trades"), (NormalisedCash, "cash_transactions"),
    (NormalisedPosition, "position_snapshots"), (NormalisedSecurity, "securities"),
    (NormalisedNav, "equity_summaries"), (StatementMeta, "statements"),
])
def test_a_seam_field_is_required_exactly_where_its_table_requires_it(shape, table, conn):
    """The reader leaves a row out for a field its shape requires, so the shape must
    require what the table does: a column the table requires that the shape allows
    empty is a row the database refuses part-way through, and the reverse is a row
    thrown away for nothing. A fill's rate is the one exception: a confirm states
    none, and the journal estimates it before the fill is written."""
    columns = {r["name"]: bool(r["notnull"]) and r["dflt_value"] is None
               for r in conn.execute(f"PRAGMA table_info({table})")}
    hints = {name: hint for name, hint in get_type_hints(shape).items()
             if name in columns and name != "raw"}
    required = {name for name, hint in hints.items() if type(None) not in get_args(hint)}
    exempt = {"fx_rate_to_base"} if shape is NormalisedFill else set()
    assert required == {name for name in hints if columns[name]} - exempt


# --------------------------------------------- a second broker, end to end
#
# Every test above exercises ONE broker, and a key or a view that leaves out
# `broker` passes them all. These store the demo statement, copy every row under
# a second broker name, and assert the two stay separate. The copy holds the
# DATA identical, so any difference in the output is the journal's handling of
# `broker` and nothing else. Identical trade ids, order ids and conids across two
# brokers is precisely the collision the composite keys exist for.

#: The tables keyed by broker. `statements` is keyed by file, which both brokers'
#: rows may name.
_BROKER_TABLES = ("trades", "cash_transactions", "position_snapshots",
                  "securities", "equity_summaries")


@pytest.fixture
def two_brokers(conn):
    """A journal holding the same statement under two broker names.

    Yields (conn, single_broker_counts) so each test can compare against what
    one broker alone produced, rather than against a hard-coded number that
    would drift with the archive.
    """

    statement = DEMO_STATEMENT
    ingest_file(conn, statement)

    def count(sql: str) -> int:
        return conn.execute(f"SELECT COUNT(*) AS n FROM {sql}").fetchone()["n"]

    before = {t: count(t) for t in (
        "trades", "cash_transactions", "position_snapshots",
        "securities", "equity_summaries",
        "trade_legs", "trade_orders",
    )}
    before["option_book"] = len(option_book(conn))

    # A plain INSERT, so a key without the broker raises rather than merging.
    for table in _BROKER_TABLES:
        columns = [r["name"] for r in conn.execute(f"PRAGMA table_info({table})")]
        copied = ", ".join("'testbroker'" if c == "broker" else c for c in columns)
        conn.execute(f"INSERT INTO {table} ({', '.join(columns)})"
                     f" SELECT {copied} FROM {table}")
    conn.commit()
    assert count("trades") > before["trades"] > 0, "the second broker stored no trades"
    return conn, before


def test_a_second_brokers_rows_are_stored_not_swallowed(two_brokers):
    """Same identifiers, two brokers, nothing lost: each table holds both
    brokers' rows in full, which a key without the broker cannot."""
    conn, before = two_brokers
    # All five row tables, because each is keyed on an identifier that is the
    # BROKER's rather than universal.
    for table in _BROKER_TABLES:
        rows = {
            r["broker"]: r["n"] for r in conn.execute(
                f"SELECT broker, COUNT(*) AS n FROM {table} GROUP BY broker")
        }
        assert set(rows) == {DEFAULT_BROKER, "testbroker"}, f"{table}: {rows}"
        assert rows[DEFAULT_BROKER] == rows["testbroker"], (
            f"{table}: identical statements gave {rows} -- rows were dropped"
        )
        total = conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
        assert total == before[table] * 2, f"{table}: {total} != {before[table]} x 2"


def test_the_views_do_not_merge_two_brokers_fills(two_brokers):
    """The read side, where rows stored correctly can still merge.

    A `trade_legs` grouped by `(ib_order_id, conid)` alone sums two brokers' fills
    into one leg at DOUBLED quantities, a position of -3 reported as -6. Nothing
    raises, and a doubled quantity is not obviously wrong on sight, which is why
    this asserts the per-broker quantity rather than just the row count.
    """
    conn, before = two_brokers
    # Not the option book. Both statements here share a report_date, so a
    # global MAX(report_date) is invisible until one broker lags. That case is
    # the next test, because a count assertion here would pass against a broken
    # view and read as coverage it does not have.
    for view in ("trade_legs", "trade_orders"):
        total = conn.execute(f"SELECT COUNT(*) AS n FROM {view}").fetchone()["n"]
        assert total == before[view] * 2, (
            f"{view}: {total} rows, expected {before[view] * 2} -- two brokers "
            f"are being folded into one"
        )

    # Same order id under both brokers must keep its own quantity, not their sum.
    pairs = conn.execute(
        "SELECT ib_order_id, conid, COUNT(DISTINCT broker) AS brokers,"
        " COUNT(DISTINCT quantity) AS quantities"
        " FROM trade_legs GROUP BY ib_order_id, conid"
    ).fetchall()
    assert pairs, "no legs to compare"
    for row in pairs:
        assert row["brokers"] == 2, (
            f"order {row['ib_order_id']} is not present for both brokers"
        )
        assert row["quantities"] == 1, (
            f"order {row['ib_order_id']} has different quantities per broker; "
            f"identical statements must produce identical legs"
        )


def test_a_lagging_brokers_positions_are_still_current(two_brokers):
    """"Most recent snapshot" is per broker, or the broker who lags disappears.

    It needs its own test because a single `MAX(report_date)` over the whole table
    is HARMLESS while both brokers file on the same date, which is exactly what
    identical fixture statements do. So the lag is simulated, and without it the
    assertions below pass against the broken code.
    """
    conn, before = two_brokers
    conn.execute(
        "UPDATE position_snapshots SET report_date = '20200101' WHERE broker = ?",
        ("testbroker",),
    )
    conn.commit()

    # The book: both brokers' latest, not one date applied to both.
    brokers = [p.broker for p in option_book(conn)]
    assert set(brokers) == {DEFAULT_BROKER, "testbroker"}, (
        f"the option book holds only {sorted(set(brokers))}; "
        f"one broker's report_date is deciding what is current for the other"
    )
    assert len(brokers) == before["option_book"] * 2, (
        f"{len(brokers)} rows, expected {before['option_book'] * 2}"
    )


def test_ingest_reads_no_broker_vocabulary_of_its_own():
    """Ingest writes the seam's shapes, never IBKR's own.

    `ingest.py` must not name IBKR's camelCase fields in CODE: `statement.py`
    reads them and hands it the seam's shapes. Enforced statically because that
    is what the claim IS. A runtime test cannot distinguish "never reads an IBKR
    field" from "happened not to hit one on this fixture".

    Over the AST rather than the text, so prose is not scanned as code: the
    commission rule's docstring legitimately explains what `fxRateToBase` is and
    why it cannot be trusted for a commission, and a text search fails on that
    explanation. Attribute names and string constants are checked; comments and
    docstrings are not, since documenting a broker's vocabulary is the opposite
    of depending on it.

    A new section wired straight into the writer fails here, rather than at the
    point someone tries to add a second broker.
    """
    import ast

    tree = ast.parse((ROOT / "src" / "optjournal" / "ingest.py").read_text("utf-8"))

    # Attribute accesses (`t.fxRateToBase`) and string constants (a section name,
    # or a `row.get("camelCase")` key). Docstrings are Constants too, so only
    # short ones are treated as identifiers. A paragraph is prose.
    used: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            used.add(node.attr)
        elif (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and len(node.value) < 40):
            used.add(node.value)

    # IBKR spells every field and section in camelCase (`fxRateToBase`,
    # `CashTransactions`), and this codebase spells none of its own names so.
    leaked = sorted(name for name in used
                    if re.fullmatch(r"\w+", name) and re.search(r"[a-z][A-Z]", name))
    assert not leaked, (
        f"ingest.py reads IBKR's own vocabulary: {leaked}. Read it in "
        f"statement.py and hand the writer a normalised shape."
    )


def test_an_open_position_is_its_summary_row_not_its_last_lot(tmp_path, conn):
    """With the Flex query's Lot option ticked, IBKR follows each SUMMARY row with
    one LOT row per opening. They share the position's key, so a lot read as a
    position overwrites the summary. A -5 put made of lots of -3 and -2 would be
    stored as -2, with that lot's cost."""
    summary = 'conid="985393011"'
    text = DEMO_STATEMENT.read_text(encoding="utf-8")
    (row,) = [line for line in text.splitlines() if "<OpenPosition " in line
              and summary in line]
    lots = "".join(
        "\n" + row.replace('levelOfDetail="SUMMARY"', 'levelOfDetail="LOT"')
        .replace('position="-5"', f'position="{qty}"')
        .replace('costBasisMoney="-2521.75"', f'costBasisMoney="{cost}"')
        for qty, cost in ((-3, -1500), (-2, -1021.75))
    )
    assert 'position="-5"' in row and 'costBasisMoney="-2521.75"' in row
    path = tmp_path / DEMO_STATEMENT.name
    path.write_text(text.replace(row, row + lots), encoding="utf-8")

    ingest_file(conn, path)
    stored = conn.execute(
        "SELECT position, cost_basis_money FROM position_snapshots"
        " WHERE conid = '985393011'").fetchall()
    assert [tuple(r) for r in stored] == [(-5, -2521.75)]


# --- the base currency is read from the statement, never assumed --------------


def _without(tmp_path, *sections: str):
    """The fixture statement with whole sections cut out."""
    text = DEMO_STATEMENT.read_text(encoding="utf-8")
    for name in sections:
        text, n = re.subn(rf"\s*<{name}\b[^>]*?(/>|>.*?</{name}>)", "", text,
                          count=1, flags=re.S)
        assert n == 1, f"fixture has no {name} section"
    path = tmp_path / "activity-cut.xml"
    path.write_text(text, encoding="utf-8")
    return path


def test_the_base_currency_comes_from_the_equity_summary_without_account_info(
    tmp_path,
):
    """The EquitySummaryInBase rows state the same currency, in every statement
    the journal holds, so they are a second honest source. USD here, so a default
    of EUR cannot pass by coincidence."""
    path = _without(tmp_path, "AccountInformation")
    text = path.read_text(encoding="utf-8")
    marker = 'acctAlias="" currency="EUR" reportDate='
    assert marker in text
    path.write_text(text.replace(marker, 'acctAlias="" currency="USD" reportDate='),
                    encoding="utf-8")
    assert read_statement(path).base_currency == "USD"


def test_a_statement_that_states_no_base_currency_is_refused_not_defaulted(tmp_path, conn):
    """Defaulting to EUR is wrong for any account in USD.

    Refused with the section to enable named, and nothing is written from it.
    """
    path = _without(tmp_path, "AccountInformation", "EquitySummaryInBase")
    with pytest.raises(StatementUnreadable, match="AccountInformation"):
        ingest_file(conn, path)
    assert conn.execute("SELECT COUNT(*) FROM statements").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 0


# --- a row outside the base currency is converted at IBKR's rate, never at 1 --


def _rates_cut(tmp_path, currency: str):
    """The fixture statement with `fxRateToBase` cut from every row in `currency`."""
    text = DEMO_STATEMENT.read_text(encoding="utf-8")
    lines = [re.sub(r' fxRateToBase="[^"]*"', "", line)
             if f'currency="{currency}"' in line else line
             for line in text.splitlines(keepends=True)]
    path = tmp_path / "activity-cut.xml"
    path.write_text("".join(lines), encoding="utf-8")
    assert path.read_text(encoding="utf-8") != text
    return path


def test_a_foreign_currency_row_without_a_rate_is_refused_not_read_at_one(tmp_path, conn):
    """Read at a rate of 1, this EUR account's USD fills would book dollars as
    euros. Refused with the field to enable named, and nothing is written from
    it, which is how `optjournal ingest` meets such a file on disk."""
    path = _rates_cut(tmp_path, "USD")
    with pytest.raises(StatementUnreadable, match="FX Rate To Base"):
        ingest_file(conn, path)
    for table in ("statements", "trades", "cash_transactions"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


@pytest.mark.parametrize(("tag", "section"), [
    ("Trade", "Trades"), ("CashTransaction", "CashTransactions"),
    ("OpenPosition", "OpenPositions"),
])
def test_each_section_that_converts_refuses_a_foreign_row_without_a_rate(tmp_path, tag,
                                                                         section):
    """Every row read at a rate takes it from one rule, so the refusal names the
    section whose row lacked one, whichever section that is."""
    text = DEMO_STATEMENT.read_text(encoding="utf-8")
    row = re.search(rf'<{tag} [^>]*?currency="USD"[^>]*?fxRateToBase="[^"]*"', text).group(0)
    path = tmp_path / "activity-cut.xml"
    path.write_text(text.replace(row, re.sub(r' fxRateToBase="[^"]*"', "", row), 1),
                    encoding="utf-8")
    with pytest.raises(StatementUnreadable, match=rf"has rows in {section} in a currency"):
        read_statement(path)


def test_a_base_currency_row_without_a_rate_is_read_at_one(tmp_path, conn):
    """A euro in an EUR account is a euro: the rate it lacks is 1, and the
    statement is not refused for it."""
    path = _rates_cut(tmp_path, "EUR")
    ingest_file(conn, path)
    rates = conn.execute(
        "SELECT currency, fx_rate_to_base FROM trades WHERE currency = 'EUR'"
        " UNION ALL SELECT currency, fx_rate_to_base FROM cash_transactions"
        " WHERE currency = 'EUR'").fetchall()
    assert [tuple(r) for r in rates] == [("EUR", 1.0)] * 3


# --- a value is read as IBKR sent it, or the statement is refused ------------


def test_a_value_ibkr_adds_to_a_vocabulary_is_stored_as_sent(tmp_path, conn):
    """No closed list of IBKR's values stands between a statement and the
    journal: an order type, a trade type or a cash type nobody has seen before
    ingests, and the value is stored, not guessed at or dropped."""
    text = DEMO_STATEMENT.read_text(encoding="utf-8")
    for old, new in (('orderType="LMT"', 'orderType="LIT"'),
                     ('transactionType="ExchTrade"', 'transactionType="ZZQTrade"'),
                     ('type="Other Fees"', 'type="Broker Fees"')):
        assert old in text, f"fixture changed: {old}"
        text = text.replace(old, new, 1)
    path = tmp_path / "activity-unfamiliar.xml"
    path.write_text(text, encoding="utf-8")

    assert ingest_file(conn, path).trades_inserted > 0
    kinds = {r[0] for r in conn.execute("SELECT type FROM cash_transactions")}
    assert "Broker Fees" in kinds
    stored = [json.loads(r[0]) for r in conn.execute("SELECT raw FROM trades")]
    assert {"LIT", "ZZQTrade"} <= {v for raw in stored
                                   for v in (raw.get("orderType"), raw.get("transactionType"))}


def test_a_deposit_keeps_the_one_spelling_the_journal_stores(tmp_path):
    """IBKR writes `Deposits/Withdrawals`; every deposit already stored reads
    `Deposits & Withdrawals`, so the column holds one spelling."""
    text = DEMO_STATEMENT.read_text(encoding="utf-8")
    assert 'type="Other Fees"' in text
    path = tmp_path / DEMO_STATEMENT.name
    path.write_text(text.replace('type="Other Fees"', 'type="Deposits/Withdrawals"', 1),
                    encoding="utf-8")
    kinds = {c.type for c in read_statement(path).blocks[0].cash}
    assert "Deposits & Withdrawals" in kinds
    assert "Deposits/Withdrawals" not in kinds


@pytest.mark.parametrize(("section", "attribute"), [
    ("Trade", "tradePrice"),
    ("CashTransaction", "amount"),
    ("OpenPosition", "markPrice"),
    ("SecurityInfo", "strike"),
])
@pytest.mark.parametrize("value", ["1.2.3", "nan", "inf", "1_0",
                                   pytest.param("9" * 400, id="overflow")])
def test_a_number_that_does_not_parse_refuses_the_statement(
        tmp_path, section, attribute, value, conn):
    """Never half-read: a figure IBKR sent that is not a number is not stored as
    a missing one. The statement is refused, naming the file and the field, and
    nothing is written from it. Python's `float` reads `nan`, `inf` and `1_0`,
    none of them a decimal IBKR writes, and reads 400 nines as infinity."""
    text = DEMO_STATEMENT.read_text(encoding="utf-8")
    row = re.search(rf'<{section} [^>]*?{attribute}="[^"]+"', text)
    assert row, f"fixture has no {section} with a {attribute}"
    broken = row.group(0)[:row.group(0).rindex(f'{attribute}="')] + f'{attribute}="{value}"'
    path = tmp_path / "activity-broken.xml"
    path.write_text(text.replace(row.group(0), broken, 1), encoding="utf-8")

    with pytest.raises(StatementUnreadable,
                       match=rf"activity-broken.xml could not be parsed: {attribute}="):
        ingest_file(conn, path)
    for table in ("statements", "trades", "position_snapshots", "securities"):
        assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


@pytest.mark.parametrize(("attribute", "value", "column", "stored"), [
    ("markPrice", "N/A", "mark_price", None),
    ("markPrice", "1,234.50", "mark_price", 1234.5),
    ("openDateTime", "0", "open_date_time", None),
    ("openDateTime", "N/A", "open_date_time", None),
])
def test_what_ibkr_writes_for_no_figure_or_a_large_one_is_read_not_refused(
        tmp_path, conn, attribute, value, column, stored):
    """IBKR writes "N/A" for a figure it has none for, "0" or "N/A" for a date it
    has none for, and a figure in the thousands with its commas. Each is read as
    what it says, so the statement is stored, not refused as unreadable."""
    text = DEMO_STATEMENT.read_text(encoding="utf-8")
    row = re.search(r'<OpenPosition [^>]*conid="985393011"[^>]*>', text).group(0)
    stated = re.search(rf'\s{attribute}="[^"]*"', row).group(0)
    path = tmp_path / DEMO_STATEMENT.name
    path.write_text(text.replace(row, row.replace(stated, f' {attribute}="{value}"')),
                    encoding="utf-8")

    ingest_file(conn, path)
    assert conn.execute(f"SELECT {column} FROM position_snapshots"
                        " WHERE conid = '985393011'").fetchone()[0] == stored


# --- a row missing a field its table requires is left out, and counted ---------


@pytest.mark.parametrize(("tag", "attribute", "table", "field"), [
    ("Trade", "quantity", "trades", "quantity"),
    ("Trade", "symbol", "trades", "symbol"),
    ("CashTransaction", "amount", "cash_transactions", "amount"),
    ("OpenPosition", "currency", "position_snapshots", "currency"),
    ("SecurityInfo", "conid", "securities", "conid"),
    ("EquitySummaryByReportDateInBase", "total", "equity_summaries", "total_base"),
])
def test_a_row_missing_a_field_its_table_requires_is_left_out_and_counted(
    tmp_path, conn, tag, attribute, table, field,
):
    """One rule for every section: the row is not stored, under a guessed value or
    a broker id of '', and the ingest says how many rows went and for what."""
    text = DEMO_STATEMENT.read_text(encoding="utf-8")
    row = re.search(rf'<{tag} [^>]*?\s{attribute}="[^"]+"', text).group(0)
    blank = row[:row.rindex(f'{attribute}="')] + f'{attribute}=""'
    path = tmp_path / DEMO_STATEMENT.name
    path.write_text(text.replace(row, blank, 1), encoding="utf-8")

    whole = connect_migrated(tmp_path / "whole.db")
    ingest_file(whole, DEMO_STATEMENT)
    result = ingest_file(conn, path)
    assert f"1 {tag} row without {field}: not stored" in result.warnings

    def count(db) -> int:
        return db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    assert count(conn) == count(whole) - 1


def test_a_block_that_names_no_account_is_refused(tmp_path, conn):
    """Every row of a block is filed under the block's account and period, so a
    block naming none has nothing to file them under: refused, naming what is
    missing, rather than stopped by the database part-way through."""
    text = DEMO_STATEMENT.read_text(encoding="utf-8")
    path = tmp_path / DEMO_STATEMENT.name
    path.write_text(text.replace('<FlexStatement accountId="U0000000"',
                                 '<FlexStatement accountId=""', 1), encoding="utf-8")
    with pytest.raises(StatementUnreadable, match="FlexStatement without account_id"):
        ingest_file(conn, path)
    assert conn.execute("SELECT COUNT(*) FROM statements").fetchone()[0] == 0


def test_snapshot_nav_and_contract_dates_are_stored_iso(conn):
    """The form every trade and statement row holds, so no reader meets two."""
    ingest_file(conn, DEMO_STATEMENT)
    stored = [
        *conn.execute("SELECT report_date, expiry, open_date_time FROM position_snapshots"
                      " WHERE conid = '985393011'").fetchone(),
        conn.execute("SELECT MIN(report_date) FROM equity_summaries").fetchone()[0],
        conn.execute("SELECT expiry FROM securities WHERE conid = '985393011'"
                     ).fetchone()[0],
    ]
    assert stored[0] == "2026-02-27" and stored[1] == "2026-03-20"
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", stored[2]), stored[2]
    assert re.fullmatch(r"\d{4}-\d\d-\d\d", stored[3]) and stored[4] == "2026-03-20"
