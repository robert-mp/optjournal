"""IBKR's vocabulary, tested against the values IBKR writes and the journal stores.

Every reader matches a note code through `ibkr`, because the field holds a
`;`-joined list, and a reader that compares the whole field to one code misses
it as soon as a fill carries two.
"""

from __future__ import annotations

import sqlite3

import pytest

from optjournal import ibkr
from optjournal.ibkr import AUTOFX, has_code, split_codes


@pytest.mark.parametrize(
    ("notes", "expected"),
    [
        ("AFx", ("AFx",)),
        ("AFx;P", ("AFx", "P")),
        ("P;AFx", ("P", "AFx")),
        (" AFx ; P ", ("AFx", "P")),
        ("AFx;;P", ("AFx", "P")),
        (";", ()),
        ("", ()),
        (None, ()),
    ],
)
def test_split_reads_the_stored_string(notes, expected):
    """The shape the ingest stores: `";".join(codes)`, whitespace and all."""
    assert split_codes(notes) == expected


def test_a_stored_list_reads_back_as_the_codes_written():
    """The writers' join and the readers' split are one format."""
    assert split_codes(ibkr.join_codes(["C", "O"])) == ("C", "O")
    assert ibkr.join_codes([]) is None


# --- token matching ----------------------------------------------------------


def test_has_code_matches_a_whole_token():
    assert has_code("AFx;P", AUTOFX)
    assert has_code("P;AFx", AUTOFX)


@pytest.mark.parametrize("notes", ["A", "A;P", "AFxx", "afx", ""])
def test_has_code_is_not_a_substring_search(notes):
    """`A` is assignment and `AFx` is auto-conversion, and only a whole token is a code.

    A substring search finds `AFx` in `AFxx`, and `A` in every auto-conversion.
    IBKR's codes are case-significant (`P` is partial, `p` is not a code), so
    `afx` is a token that does not exist rather than a misspelling to forgive.
    """
    assert not has_code(notes, AUTOFX)


# --- what a note code says ---------------------------------------------------


def test_autofx_is_not_read_as_assignment():
    """'A' is a substring of 'AFx' and 'Adj'. Exact-token matching is required."""
    assert ibkr.disposition(split_codes("AFx")) is None
    assert ibkr.disposition(split_codes("AFx;P")) is None
    assert ibkr.disposition(split_codes("Adj")) is None
    assert ibkr.disposition(split_codes("A")) == "ASSIGNED"


def test_tax_lot_method_is_not_a_disposition():
    """SL is 'Specific Lot tax lot-matching method', not a closure type."""
    assert ibkr.disposition(["SL"]) is None
    assert ibkr.disposition(["LI"]) is None
    assert ibkr.disposition(["P"]) is None


@pytest.mark.parametrize(("code", "expected"), [
    ("Ep", "EXPIRED"), ("A", "ASSIGNED"), ("Ex", "EXERCISED"), ("AEx", "EXERCISED"),
    ("MEx", "EXERCISED"), ("GEA", "EXERCISED"), ("L", None), ("R", None),
])
def test_dispositions_recognised(code, expected):
    assert ibkr.disposition([code]) == expected


def test_assignment_outranks_expiry_when_both_present():
    assert ibkr.disposition(split_codes("Ep;A")) == "ASSIGNED"


@pytest.mark.parametrize("notes, expected", [
    ("Ep", True), ("A", True), ("A;P", True), ("Ex", True), ("AEx", True),
    ("MEx", True), ("GEA", True), ("L", True), ("R", True),
    ("AFx", False), ("P", False), ("SL", False), ("", False), (None, False),
])
def test_which_fills_the_broker_generated(notes, expected):
    """Expiry, assignment, exercise, a margin liquidation and a dividend
    reinvestment are stamped by IBKR. Matched as whole codes: `AFx` (an
    auto-conversion) contains `A` (assignment) and is not one."""
    assert ibkr.placed_by_broker(notes) is expected


# --- the open/close marker ---------------------------------------------------


@pytest.mark.parametrize(("marker", "closes", "opens"), [
    ("O", False, True),
    ("C", True, False),
    ("C;O", True, True),
    ("O;C", True, True),
    ("C;", True, False),
    ("", False, False),
    (None, False, False),
    ("CO", False, False),
    ("XC", False, False),
])
def test_the_marker_is_read_as_whole_letters(marker, closes, opens):
    """`C;O` is a close and an open, a fill through zero. A letter inside a
    longer token is not the marker. The reader stores it in upper case
    (`test_statement`), so a reader compares it exactly."""
    assert ibkr.closes(marker) is closes
    assert ibkr.opens(marker) is opens
    assert ibkr.reverses(marker) is (closes and opens)


@pytest.mark.parametrize(("marker", "action"), [
    ("O", "open"), ("C", "close"), ("C;O", "close"),
    ("", None), (None, None), ("CO", None),
])
def test_a_fill_did_one_thing_and_a_fill_through_zero_closed(marker, action):
    """What a leg did, as the page labels it. A `C;O` books its realised P&L as a
    close, so that is what it did, and a marker that says neither says nothing."""
    assert ibkr.action(marker) == action


def test_the_sql_close_selects_what_the_python_close_reads():
    """The SQL that filters on the marker is the same rule, row for row."""
    markers = ["O", "C", "C;O", "O;C", "C;", ";C", "", None, "CO", "XC", "OC"]
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE trades (open_close TEXT)")
    conn.executemany("INSERT INTO trades VALUES (?)", [(m,) for m in markers])
    selected = [m for (m,) in conn.execute(
        f"SELECT open_close FROM trades WHERE {ibkr.closes_sql('open_close')}"
        " ORDER BY rowid")]
    assert selected == [m for m in markers if ibkr.closes(m)]
    assert selected == ["C", "C;O", "O;C", "C;", ";C"]


# --- cash transaction types --------------------------------------------------


@pytest.mark.parametrize(("cash_type", "kind"), [
    ("Other Fees", ibkr.CashKind.FEE),
    ("Broker Fees", ibkr.CashKind.FEE),
    ("Withholding Tax", ibkr.CashKind.WITHHOLDING),
    ("US WHTAX", ibkr.CashKind.WITHHOLDING),
    ("Dividends", ibkr.CashKind.DIVIDEND),
    ("Payment In Lieu Of Dividends", ibkr.CashKind.DIVIDEND),
    ("Deposits & Withdrawals", ibkr.CashKind.DEPOSIT),
    ("Broker Interest Received", None),
    ("Broker Interest Paid", None),
    ("", None),
    (None, None),
])
def test_a_cash_type_is_one_kind(cash_type, kind):
    """Every cash type the real journal holds, and the other words a kind
    matches, read by the one classifier."""
    assert ibkr.cash_kind(cash_type) is kind
