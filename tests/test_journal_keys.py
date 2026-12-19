"""What a write-up is filed under, through the real handlers.

A new row is filed under `t:` and its card's first fill, a key no other card
can hold and that stays with the fill whatever the cards do (`campaigns`, "What
a write-up is filed under"). Rows the pre-v0.3.0 code wrote under an order id
are filed under the fill it named, by account and by the day it records, when
the journal is opened (`db._rekey_released`). Each case here is a way a write-up
lands on the wrong card, or two cards share one. Driven through
`serve_ephemeral`, so the page's posts meet the handlers that file them.
"""

from __future__ import annotations

import json
import random
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from conftest import ROOT, add_statement, as_released, connect_migrated, node

from optjournal import journal, web
from optjournal.bars import upsert_bars
from optjournal.clock import epoch_et
from optjournal.db import connect
from optjournal.fills import JournalKey, fill_of
from optjournal.journal import FIELDS
from optjournal.marketdata import Bar


def _insert(db: Path, fills: list[tuple], *, category: str = "OPT") -> None:
    """Fills `(trade, account, order, at, qty, open_close, realised, conid[,
    notes])`, all on QQQ, options unless `category` says otherwise."""
    option = category == "OPT"
    conn = connect(db)
    for tid, account, oid, at, qty, open_close, pnl, conid, *notes in fills:
        conn.execute(
            "INSERT INTO trades (broker, trade_id, ib_exec_id, transaction_id,"
            " ib_order_id, account_id, trade_date, date_time, asset_category,"
            " symbol, conid, underlying_symbol, put_call, strike, expiry,"
            " multiplier, buy_sell, open_close, notes, quantity, trade_price,"
            " currency, fx_rate_to_base, proceeds, proceeds_base, ib_commission,"
            " ib_commission_base, fifo_pnl_realized, fifo_pnl_realized_base,"
            " raw, source_file, first_seen_at)"
            " VALUES ('ibkr',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1.0,'USD',1.0,?,?,"
            "-1.0,-1.0,?,?,'{}','t.xml','now')",
            (tid, tid, tid, oid, account, at[:10], at, category,
             f"QQQ {conid}" if option else "QQQ", conid, "QQQ" if option else None,
             "C" if option else None, 500 if option else None,
             "2026-12-18" if option else None, 100 if option else 1,
             "SELL" if qty < 0 else "BUY", open_close, notes[0] if notes else None,
             qty, -qty * 100.0, -qty * 100.0, pnl, pnl))
    conn.commit()
    conn.close()


def _journal(tmp_path: Path, fills: list[tuple]) -> Path:
    db = tmp_path / "journal.db"
    conn = connect_migrated(db)
    add_statement(conn)
    conn.commit()
    conn.close()
    _insert(db, fills)
    (tmp_path / "raw").mkdir(exist_ok=True)
    return db


def _post(base: str, path: str, body: dict) -> tuple[int, dict]:
    request = urllib.request.Request(
        f"{base}{path}", data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def _state(base: str) -> dict:
    with urllib.request.urlopen(f"{base}/api/state", timeout=120) as response:
        return json.loads(response.read())


def _pair(state: dict, *anchors: str) -> list[str]:
    """What the page names a link between the cards `anchors` by: their keys."""
    filed = {lc["anchor"]: lc["filed"] for lc in state["lifecycles"]}
    return [filed[anchor] for anchor in anchors]


def _cards(state: dict) -> list[dict]:
    """Each card's anchor, opening date, status, links and the note it shows."""
    entries = state["journal"]["entries"]
    return sorted(({"anchor": lc["anchor"], "opened": str(lc["opened_at"])[:10],
                    "status": lc["status"], "links": lc["links"],
                    "note": (entries.get(lc["anchor"] or "") or {}).get("entry_note"),
                    "lessons": (entries.get(lc["anchor"] or "") or {}).get("lessons")}
                   for lc in state["lifecycles"]), key=lambda c: c["opened"])


def _full_rows(db: Path) -> dict[tuple, tuple]:
    """Every stored row, key to everything written in it."""
    conn = connect(db)
    rows = {tuple(r)[:2]: tuple(r)[2:] for r in conn.execute(
        "SELECT account_id, anchor_order_id, * FROM journal_entries")}
    conn.close()
    return rows


def _rows(db: Path) -> list[tuple]:
    conn = connect(db)
    rows = [tuple(r) for r in conn.execute(
        "SELECT broker, account_id, anchor_order_id, entry_note FROM journal_entries"
        " ORDER BY 1, 2, 3")]
    conn.close()
    return rows


def _form(state: dict, anchor: str, **changes) -> dict:
    """What the page's Save posts: every field, as the form was filled from the
    entry the card shows, and which row that is."""
    je = state["journal"]["entries"].get(anchor)
    body = {"anchor": anchor, **{f: (je or {}).get(f) or "" for f in FIELDS},
            "shows": je["key"] if je else None}
    body.update(changes)
    return body


def _released(db: Path, anchor: str, account: str, opened_on: str, note: str) -> None:
    """A row as the released version filed it: under the card's lowest order id,
    with the order's first fill date on record when it was written. The next
    request opens the journal, which files it under the fill that id named."""
    conn = connect(db)
    journal.save(conn, JournalKey(account, anchor), opened_on=opened_on,
                 underlying_symbol="QQQ", values={"entry_note": note})
    as_released(conn).close()


#: GTC order 5040 opens A, which expires; the same order fills again a week
#: later and opens B.
_GTC = [("t1", "U1", "5040", "2026-09-01 10:34:11", 1, "O", None, "21"),
        ("t2", "U1", "5082", "2026-09-03 16:20:00", -1, "C", -200.0, "21", "Ep")]
_REFILL = [("t3", "U1", "5040", "2026-09-08 09:50:02", 1, "O", None, "21")]


def test_a_gtc_order_that_fills_again_files_the_new_card_under_its_own_fill(tmp_path):
    """If both cards answer to 5040, B shows A's write-up, and writing B's plan
    posts 5040 and overwrites A's row in the database."""
    db = _journal(tmp_path, _GTC)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        (a,) = _cards(_state(base))
        assert _post(base, "/api/journal", _form(_state(base), a["anchor"],
                                                 entry_note="plan A"))[0] == 200
        _insert(db, _REFILL)
        first, second = _cards(_state(base))
        assert (first["anchor"], second["anchor"]) == ("5040", "t:t3")
        assert (first["note"], second["note"]) == ("plan A", None)
        status, wrote = _post(base, "/api/journal", _form(_state(base), second["anchor"],
                                                          entry_note="plan B"))
        assert (status, wrote["entry"]["entry_note"]) == (200, "plan B")
        assert [c["note"] for c in _cards(_state(base))] == ["plan A", "plan B"]
    assert _rows(db) == [("ibkr", "U1", "t:t1", "plan A"), ("ibkr", "U1", "t:t3", "plan B")]


def test_a_history_import_of_an_orders_first_fill_moves_no_write_up(tmp_path):
    """The archive holds only GTC 5040's refill (B), and the reader writes B up.
    A history import brings 5040's first fill (A). Answering to 5040, A would
    show B's text, its editor would come prefilled with it, and typing A's note
    would overwrite B's sentence. A page loaded before the import, saving from B,
    would edit the row now drawn on A, so it is refused."""
    db = _journal(tmp_path, _REFILL)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        (b,) = _cards(_state(base))
        _post(base, "/api/journal", _form(_state(base), b["anchor"], entry_note="B note"))
        before = _state(base)
        _insert(db, _GTC)
        a, b = _cards(_state(base))
        assert (a["anchor"], a["note"], b["anchor"], b["note"]) == (
            "5040", None, "t:t3", "B note")
        status, reply = _post(base, "/api/journal", _form(before, "5040", lessons="stale"))
        assert (status, reply["kind"]) == (409, "stale")
        assert _post(base, "/api/journal", _form(_state(base), "5040",
                                                 entry_note="A note"))[0] == 200
        assert [c["note"] for c in _cards(_state(base))] == ["A note", "B note"]
    assert _rows(db) == [("ibkr", "U1", "t:t1", "A note"), ("ibkr", "U1", "t:t3", "B note")]


def test_an_earlier_fill_joining_a_card_does_not_change_the_write_up_it_shows(tmp_path):
    """B is written up, then A. A roll joins the two cards, which shows A, filed
    under the earlier fill, and lists B. The reader revises A on the joined card.
    A history import then brings an older fill of A's contract, so the card's
    first fill moves and neither row is its own any more. The revised A keeps the
    card, and the older row, B's stale one, is the one listed as unclaimed."""
    db = _journal(tmp_path, [("a1", "U1", "200", "2026-09-10 10:00:00", 1, "O", None, "21"),
                             ("b1", "U1", "300", "2026-09-12 10:00:00", 1, "O", None, "22")])
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        for anchor, note in (("300", "B"), ("200", "A")):
            assert _post(base, "/api/journal", _form(_state(base), anchor,
                                                     entry_note=note))[0] == 200
        conn = connect(db)
        conn.execute("UPDATE journal_entries SET created_at = '2026-09-01T00:00:00+00:00'"
                     " WHERE anchor_order_id = 't:b1'")
        conn.commit()
        conn.close()
        _insert(db, [("r1", "U1", "400", "2026-09-15 10:00:00", -1, "C", 10.0, "21"),
                     ("r2", "U1", "401", "2026-09-15 10:00:30", -1, "C", 10.0, "22")])
        (card,) = _cards(_state(base))
        assert _post(base, "/api/journal", _form(_state(base), card["anchor"],
                                                 entry_note="A, revised"))[0] == 200
        _insert(db, [("h1", "U1", "150", "2026-09-05 10:00:00", 1, "O", None, "21")])
        state = _state(base)
    assert [c["note"] for c in _cards(state)] == ["A, revised"]
    assert [o["entry_note"] for o in state["journal"]["orphans"]] == ["B"]


@pytest.mark.parametrize("then", ["link", "import"])
def test_a_released_write_up_keeps_its_card_when_the_cards_anchor_moves(tmp_path, then):
    """A carries a row the released version filed under 200, now under its fill,
    and B is written up now. A roll joins them, the card shows B's row, under the
    earlier fill, and the reader revises it. Then the card's anchor moves, by a
    link to an older unwritten card (order 100) or by a history import of 200's
    first fill into a card of its own. Picked by the card's anchor, the card
    would switch rows and list the revised one as unclaimed."""
    db = _journal(tmp_path, [
        ("c1", "U1", "100", "2026-09-01 10:00:00", 1, "O", None, "23"),
        ("c2", "U1", "110", "2026-09-03 10:00:00", -1, "C", 5.0, "23"),
        ("b1", "U1", "300", "2026-09-05 10:00:00", 1, "O", None, "22"),
        ("a1", "U1", "200", "2026-09-10 10:00:00", 1, "O", None, "21")])
    _released(db, "200", "U1", "2026-09-10", "A, by the released version")
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        assert _post(base, "/api/journal", _form(_state(base), "300",
                                                 entry_note="B"))[0] == 200
        _insert(db, [("r1", "U1", "400", "2026-09-15 10:00:00", -1, "C", 10.0, "21"),
                     ("r2", "U1", "401", "2026-09-15 10:00:30", -1, "C", 10.0, "22")])
        assert _post(base, "/api/journal", _form(_state(base), "200",
                                                 entry_note="A, revised"))[0] == 200
        if then == "link":
            assert _post(base, "/api/links",
                         {"pair": _pair(_state(base), "200", "100")})[0] == 200
        else:
            _insert(db, [("h1", "U1", "200", "2026-08-20 10:00:00", 1, "O", None, "21"),
                         ("h2", "U1", "150", "2026-08-22 10:00:00", -1, "C", 3.0, "21")])
        state = _state(base)
    assert "A, revised" in [c["note"] for c in _cards(state)]
    assert [o["entry_note"] for o in state["journal"]["orphans"]] == [
        "A, by the released version"]


def test_a_link_from_the_second_card_of_an_order_joins_that_card(tmp_path):
    """A link from B (the GTC order's second fill, closed by 5090) to C (5100)
    is stored under the two cards' first fills, so it joins B and C. Posted as
    5040, the order id, it would land on A."""
    db = _journal(tmp_path, [
        *_GTC[:1], ("t2", "U1", "5082", "2026-09-04 16:20:00", -1, "C", -100.0, "21", "Ep"),
        *_REFILL, ("t4", "U1", "5090", "2026-09-09 10:00:00", -1, "C", 40.0, "21"),
        ("t5", "U1", "5100", "2026-09-10 10:00:00", 1, "O", None, "22")])
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        state = _state(base)
        b = next(c for c in _cards(state) if c["opened"] == "2026-09-08")
        status, wrote = _post(base, "/api/links", {"pair": _pair(state, b["anchor"], "5100")})
        assert status == 200, wrote
        state = _state(base)
    joined = [lc for lc in state["lifecycles"] if lc["links"]]
    assert [(lc["opened_at"][:10], lc["links"]) for lc in joined] == [
        ("2026-09-08", [["t:t3", "t:t5"]])]
    assert len(state["lifecycles"]) == 2
    # Closed one day and re-opened the next is no roll event: the reader's link
    # is what says it was one, so the row counts it.
    assert sorted(lc["rolls"] for lc in state["lifecycles"]) == [0, 1]


def test_one_order_allocated_to_two_accounts_is_two_rows(tmp_path):
    """Order 100 sold one put in each of two accounts. Two cards answering to 100
    together would share one row and one editor."""
    db = _journal(tmp_path, [
        ("t1", "U1", "100", "2026-09-01 10:00:00", -1, "O", None, "21"),
        ("t2", "U2", "100", "2026-09-01 10:00:00", -1, "O", None, "21")])
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        cards = _cards(_state(base))
        assert sorted(c["anchor"] for c in cards) == ["100", "t:t2"]
        for card in cards:
            _post(base, "/api/journal", _form(_state(base), card["anchor"],
                                              entry_note=f"on {card['anchor']}"))
        assert sorted(c["note"] for c in _cards(_state(base))) == ["on 100", "on t:t2"]
    assert _rows(db) == [("ibkr", "U1", "t:t1", "on 100"), ("ibkr", "U2", "t:t2", "on t:t2")]


def test_a_reversal_by_an_older_order_keeps_both_rows_through_a_history_import(tmp_path):
    """Long one from order 200, then GTC order 100, placed earlier, sells three
    through zero: one card for the long it closed and one for the short it
    opened, both answering to 100. Then a history import brings an older fill of
    the long (order 40), and each card keeps its own write-up."""
    db = _journal(tmp_path, [
        ("t1", "U1", "200", "2026-09-01 10:00:00", 1, "O", None, "21"),
        ("t2", "U1", "100", "2026-09-02 10:00:00", -3, "C;O", 30.0, "21")])
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        cards = {c["status"]: c for c in _cards(_state(base))}
        assert (cards["closed"]["anchor"], cards["open"]["anchor"]) == ("t:t1", "100")
        for card in cards.values():
            assert _post(base, "/api/journal", _form(
                _state(base), card["anchor"], entry_note=f"{card['status']} side"))[0] == 200
        _insert(db, [("h1", "U1", "40", "2026-08-15 10:00:00", 1, "O", None, "21")])
        after = {c["status"]: c for c in _cards(_state(base))}
    assert (after["closed"]["anchor"], after["open"]["anchor"]) == ("40", "100")
    assert (after["closed"]["note"], after["open"]["note"]) == ("closed side", "open side")
    assert _rows(db) == [("ibkr", "U1", "t:t1", "closed side"),
                         ("ibkr", "U1", "t:t2", "open side")]


def test_the_review_reads_each_write_up_once(tmp_path):
    """If A and B, both closed, answer to 5040, the review counts A's one
    write-up as two written cards."""
    db = _journal(tmp_path, [*_GTC, *_REFILL,
                             ("t4", "U1", "5090", "2026-09-09 10:00:00", -1, "C", 40.0, "21")])
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        _post(base, "/api/journal", _form(_state(base), "5040", entry_note="A"))
        review = _state(base)["journal"]["review"]
    assert (review["closed"], review["written"]) == (2, 1)


def test_a_new_write_up_is_dated_by_its_cards_first_fill(tmp_path):
    """The open date a row records is what makes it legible once no card shows
    it, and what a released row is found again by: the card's first fill day."""
    db = _journal(tmp_path, _GTC)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        _, wrote = _post(base, "/api/journal", _form(_state(base), "5040", entry_note="A"))
    assert (wrote["entry"]["opened_on"], wrote["entry"]["underlying"]) == ("2026-09-01", "QQQ")


def test_a_write_up_on_a_card_from_before_the_archive_records_no_open_date(tmp_path):
    """A card whose first fill on record closes what the archive never saw opened
    reads as opened pre-archive, so its write-up records no open date either,
    rather than the day of that close, which a row no card shows would print as
    the day the decision opened."""
    db = _journal(tmp_path, [("t1", "U1", "100", "2026-09-05 10:00:00", 1, "C", -50.0, "21")])
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        state = _state(base)
        assert [lc["opened_at"] for lc in state["lifecycles"]] == [None], (
            "premise: the card is dated pre-archive")
        _, wrote = _post(base, "/api/journal", _form(state, "100", entry_note="A"))
    assert (wrote["entry"]["opened_on"], wrote["entry"]["underlying"]) == (None, "QQQ")


def test_an_edit_records_where_and_when_the_card_says_the_decision_opened(tmp_path):
    """A row keeps the underlying and open date it was first saved with only until
    its next save, which records the card's again: a row a release dated by the
    close of a card opened before the archive, or one whose fill now names another
    underlying, reads as the card does once it is edited."""
    db = _journal(tmp_path, [("t1", "U1", "100", "2026-09-05 10:00:00", 1, "C", -50.0, "21")])
    conn = connect(db)
    conn.execute("INSERT INTO journal_entries (broker, account_id, anchor_order_id,"
                 " underlying_symbol, opened_on, entry_note, created_at, updated_at)"
                 " VALUES ('ibkr', 'U1', 't:t1', 'QQQ', '2026-09-05', 'old', 'x', 'x')")
    conn.execute("UPDATE trades SET underlying_symbol = 'SPY' WHERE trade_id = 't1'")
    conn.commit()
    conn.close()
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        status, wrote = _post(base, "/api/journal", _form(_state(base), "100",
                                                          entry_note="edited"))
    assert status == 200
    assert (wrote["entry"]["opened_on"], wrote["entry"]["underlying"]) == (None, "SPY")


def test_a_write_up_records_the_underlying_of_the_first_fill_stored_on_its_first_day(tmp_path):
    """Of the fills booked on a card's first day, the first stored names the
    underlying its write-up records: here one order on QQQ and on SPY, stored in
    that order and against the order of their trade ids."""
    db = _journal(tmp_path, [("y1", "U1", "100", "2026-09-02 10:00:00", 1, "O", None, "21"),
                             ("x1", "U1", "100", "2026-09-02 10:00:00", 1, "O", None, "25")])
    conn = connect(db)
    conn.execute("UPDATE trades SET underlying_symbol = 'SPY' WHERE trade_id = 'x1'")
    conn.commit()
    conn.close()
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        _, wrote = _post(base, "/api/journal", _form(_state(base), "100", entry_note="A"))
    assert (wrote["entry"]["opened_on"], wrote["entry"]["underlying"]) == ("2026-09-02", "QQQ")


def test_a_write_naming_no_current_card_is_refused_and_keeps_the_text(tmp_path):
    """A page loaded before a statement regrouped its card posts an anchor no
    card answers to now. It is refused with 409 and nothing is written. The reply
    asks the reader to copy their text before reloading, since reloading closes
    the editor, and does not tell them to save again."""
    db = _journal(tmp_path, _GTC)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        state = _state(base)
        for anchor in ("5082", "t:t2"):
            status, reply = _post(base, "/api/journal", _form(state, anchor, entry_note="x"))
            assert (status, reply["kind"]) == (409, "stale"), anchor
            assert "Copy what you typed" in reply["message"]
            assert "Nothing was saved" in reply["message"]
            assert "save again" not in reply["message"]
        status, reply = _post(base, "/api/links", {"pair": ["t:t2", "t:t1"]})
        assert (status, reply["kind"]) == (409, "stale")
        written = _post(base, "/api/journal", _form(state, "t:t2", entry_note="x"))[1]
    regrouped = ("no current position is filed under t:t2: a statement since this page "
                 "loaded has regrouped it. ")
    assert reply["message"] == f"{regrouped}Reload the page and link again. Nothing was linked."
    assert written["message"].startswith(regrouped), written
    assert _rows(db) == []


def test_a_key_no_fill_is_is_refused_alike_by_a_write_up_and_a_link(tmp_path):
    """Whether a key names anything is the cards' to decide, once, so a write-up
    and a link sent a key no fill in this journal is, from a page left open over
    a rebuilt journal or a request made by hand, are refused alike: as stale, in
    one sentence, each with its route's remedy, and nothing is written."""
    db = _journal(tmp_path, _GTC)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        wrote = _post(base, "/api/journal", {"anchor": "t:nope", "lessons": "x"})
        linked = _post(base, "/api/links", {"pair": ["t:nope", "t:t1"]})
    said = "no fill in this journal is t:nope, so no position is filed under it."
    assert wrote == (409, {"ok": False, "kind": "stale", "message": (
        f"{said} Copy what you typed before you reload the page, since reloading closes"
        " this editor. Nothing was saved.")})
    assert linked == (409, {"ok": False, "kind": "stale", "message": (
        f"{said} Reload the page and link again. Nothing was linked.")})
    assert _rows(db) == []


def _orphan_lines(journal_block: dict) -> list[str]:
    """What the Trades tab prints under each unclaimed note, drawn by the page's own
    module from the journal block the server sent."""
    static, frontend = ROOT / "src" / "optjournal" / "static", ROOT / "tests" / "frontend"
    script = f"""
import {{render}} from {json.dumps((frontend / "dom.mjs").as_uri())};
import {{setClock}} from {json.dumps((static / "format.js").as_uri())};
import {{S}} from {json.dumps((static / "state.js").as_uri())};
import {{trades}} from {json.dumps((static / "trades-view.js").as_uri())};
setClock({{now: 1790000000, today: "2026-09-21", zone: "America/New_York"}});
Object.assign(S, {{type: null, tshow: "all", tsearch: "", topen: new Set()}});
S.state = {{lifecycles: [], replays: {{}}, fx: {{base: "EUR", quotes: []}},
            journal: {json.dumps(journal_block)}}};
console.log(JSON.stringify(render(trades()).querySelectorAll(".note .mono")
  .map((el) => el.textContent.replace(/\\s+/g, " ").trim())));
"""
    run = subprocess.run([node(), "--input-type=module", "-e", script],
                         capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def test_an_unclaimed_note_on_a_closing_half_is_listed_by_its_fill(tmp_path):
    """A row filed under the closing half of a fill through zero (`t:t2~C`) that no
    card holds any more is listed by the fill it names, as `fills.fill_of` reads
    the key. A page reading the key itself prints "fill t2~C"."""
    db = _journal(tmp_path, _GTC)
    conn = connect(db)
    journal.save(conn, JournalKey("U1", "t:t2~C"), opened_on="2026-09-01",
                 values={"lessons": "kept"}, underlying_symbol=None)
    conn.commit()
    conn.close()
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        state = _state(base)
    assert _orphan_lines(state["journal"]) == ["opened 1 Sep · fill t2"]


@pytest.mark.parametrize("shows", [5, True, "U1", {"a": 1}, ["U1"],
                                   ["ibkr", "U1", "5040"], [["U1"], "5040"]],
                         ids=["int", "true", "text", "object", "one", "three", "nested"])
def test_a_shows_that_is_not_a_row_key_is_refused_with_400(tmp_path, shows):
    """Read unchecked, `shows: 5` raises a TypeError, a 500."""
    db = _journal(tmp_path, _GTC)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        status, reply = _post(base, "/api/journal", _form(_state(base), "5040",
                                                          entry_note="x", shows=shows))
    assert (status, reply["kind"]) == (400, "journal")
    assert _rows(db) == []


def test_one_order_in_two_categories_files_neither(tmp_path):
    """IBKR does not give one order id to an option and a stock, but if it did,
    both cards would answer to it. Neither shows a row filed under it, which is
    listed as unclaimed, and a write naming it is refused rather than filed on
    whichever came first."""
    db = _journal(tmp_path, [("t1", "U1", "700", "2026-09-01 10:00:00", 1, "O", None, "21")])
    _insert(db, [("s1", "U1", "700", "2026-09-01 10:00:00", 100, "O", None, "S1")],
            category="STK")
    _released(db, "700", "U1", "2026-09-01", "on main")
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        state = _state(base)
        assert "700" not in state["journal"]["entries"]
        assert [o["entry_note"] for o in state["journal"]["orphans"]] == ["on main"]
        status, reply = _post(base, "/api/journal", {"anchor": "700", "lessons": "x"})
    assert status == 409 and "names 2 current positions" in reply["message"]


#: A holding from before the archive, closed by order 100; a history import
#: later brings its opening fill, order 50, so the card answers to 50.
_CLOSED = [("t1", "U1", "100", "2026-09-02 10:00:00", -1, "C", 50.0, "21")]
_OPENED = [("h1", "U1", "50", "2026-08-01 10:00:00", 1, "O", None, "21")]


@pytest.mark.parametrize("released", [False, True], ids=["filed under t:", "released"])
def test_a_write_edits_the_row_its_card_shows_in_place(tmp_path, released):
    """A write on a card whose anchor moved edits the row under its own key, and
    records the day the card now says it opened, its opening fill's. A second row
    would leave the first, with its sentence, in the unclaimed notes, and
    re-keying the row would move it to whichever card the new key names."""
    db = _journal(tmp_path, _CLOSED)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        if released:
            _released(db, "100", "U1", "2026-09-02", "took profits")
            _state(base)
        else:
            _post(base, "/api/journal", _form(_state(base), "100", entry_note="took profits"))
        key = ("U1", "t:t1")
        _insert(db, _OPENED)
        state = _state(base)
        assert state["journal"]["entries"]["50"]["key"] == list(key)
        status, reply = _post(base, "/api/journal", _form(state, "50", lessons="later"))
        assert status == 200, reply
        state = _state(base)
    assert state["journal"]["orphans"] == []
    assert state["journal"]["entries"]["50"]["lessons"] == "later"
    assert list(_full_rows(db)) == [key]
    assert _full_rows(db)[key][4] == "2026-08-01", "the open date it records is not the card's"


def test_emptying_a_write_up_deletes_the_row_its_card_shows(tmp_path):
    """Emptying every field deletes the row the card shows, filed under 100 by
    the released version, so it does not come back on the next load."""
    db = _journal(tmp_path, _CLOSED)
    _released(db, "100", "U1", "2026-09-02", "took profits")
    _insert(db, _OPENED)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        status, reply = _post(base, "/api/journal", _form(
            _state(base), "50", **dict.fromkeys(FIELDS, "")))
        assert (status, reply["entry"]) == (200, None)
        state = _state(base)
    assert (state["journal"]["entries"], state["journal"]["orphans"]) == ({}, [])
    assert _rows(db) == []


def test_a_write_that_names_another_row_than_the_card_shows_is_refused(tmp_path):
    """A page that names a row the card does not show, or names none while the
    card shows one filed elsewhere, could only edit the wrong text."""
    db = _journal(tmp_path, _CLOSED)
    _released(db, "100", "U1", "2026-09-02", "took profits")
    _insert(db, _OPENED)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        state = _state(base)
        for body in (_form(state, "50", shows=None),
                     _form(state, "50", shows=["U1", "999"]),
                     {"anchor": "50", "lessons": "x"}):
            status, reply = _post(base, "/api/journal", body)
            assert (status, reply["kind"]) == (409, "stale"), body
    assert _rows(db) == [("ibkr", "U1", "t:t1", "took profits")]


#: Z, an older position on another contract (30, closed by 35), and Y, opened
#: by 100 and closed by 110.
_Z = [("z1", "U1", "30", "2026-07-01 10:00:00", 1, "O", None, "22"),
      ("z2", "U1", "35", "2026-07-20 10:00:00", -1, "C", 20.0, "22")]
_Y = [("y1", "U1", "100", "2026-09-02 10:00:00", 1, "O", None, "21"),
      ("y2", "U1", "110", "2026-09-09 10:00:00", -1, "C", 50.0, "21")]


def test_link_edit_unlink_leaves_each_write_up_on_its_own_card(tmp_path):
    """Z, with no write-up, is linked to Y, with one. The joined card's write-up
    is edited, which records the day the joined card opened, Z's, and the link is
    undone. An edit that re-keyed Y's row to the joined card's anchor, 30, would
    leave Y's text on Z and Y not written up."""
    db = _journal(tmp_path, _Z + _Y)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        _post(base, "/api/journal", _form(_state(base), "100", entry_note="Y note",
                                          lessons="Y lesson"))
        status, wrote = _post(base, "/api/links", {"pair": _pair(_state(base), "30", "100")})
        assert status == 200, wrote
        (joined,) = _cards(_state(base))
        assert (joined["anchor"], joined["note"]) == ("30", "Y note")
        assert _post(base, "/api/journal", _form(_state(base), "30",
                                                 lessons="rewritten on the joined card"))[0] == 200
        assert _full_rows(db)[("U1", "t:y1")][4] == "2026-07-01"
        pair = _cards(_state(base))[0]["links"][0]
        assert _post(base, "/api/links", {"pair": pair, "unlink": True})[0] == 200
        z, y = _cards(_state(base))
    assert (z["anchor"], z["note"]) == ("30", None)
    assert (y["anchor"], y["note"], y["lessons"]) == ("100", "Y note",
                                                      "rewritten on the joined card")


def test_a_link_between_two_written_cards_is_refused_whatever_ids_they_show(tmp_path):
    """Y shows the write-up the released version filed under 100, since its
    anchor moved to 50, and Z has its own. A guard looking only for a row under
    the later anchor, 50, finds none and links them, and Y's write-up then shows
    nowhere."""
    db = _journal(tmp_path, [*_Z, *_CLOSED])
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        _post(base, "/api/journal", _form(_state(base), "30", entry_note="Z: earnings play"))
        _released(db, "100", "U1", "2026-09-02", "Y: took profits")
        _insert(db, _OPENED)
        status, reply = _post(base, "/api/links", {"pair": _pair(_state(base), "50", "30")})
        state = _state(base)
    assert (status, reply["ok"]) == (409, False)
    assert sorted(c["note"] for c in _cards(state)) == ["Y: took profits", "Z: earnings play"]
    assert state["journal"]["orphans"] == []


def test_the_body_that_links_two_cards_unlinks_them(tmp_path):
    """A link is named by the pair it is stored as, to make it and to undo it,
    so the body that linked Z and Y, sent again with `unlink`, removes it."""
    db = _journal(tmp_path, _Z + _Y)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        body = {"pair": _pair(_state(base), "30", "100")}
        assert _post(base, "/api/links", body) == (200, {"ok": True})
        assert [c["links"] for c in _cards(_state(base))] == [[["t:y1", "t:z1"]]]
        assert _post(base, "/api/links", {**body, "unlink": True}) == (
            200, {"ok": True, "removed": True})
        assert [c["anchor"] for c in _cards(_state(base))] == ["30", "100"]


def test_each_card_offers_exactly_the_links_the_server_accepts(tmp_path):
    """Z and Y are written up, V is not, and W is on SPY. Each card offers the
    cards the server would join it to: V to Z and to Y, but not Z and Y to each
    other, since one write-up would then show on no card, and nothing to W."""
    db = _journal(tmp_path, [*_Z, *_Y,
                             ("v1", "U1", "200", "2026-10-01 10:00:00", 1, "O", None, "23"),
                             ("w1", "U1", "300", "2026-10-02 10:00:00", 1, "O", None, "24")])
    conn = connect(db)
    conn.execute("UPDATE trades SET underlying_symbol = 'SPY' WHERE trade_id = 'w1'")
    conn.commit()
    conn.close()
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        for anchor in ("30", "100"):
            _post(base, "/api/journal", _form(_state(base), anchor, entry_note="written"))
        state = _state(base)
        offered = {lc["anchor"]: sorted(lc["link_candidates"]) for lc in state["lifecycles"]}
        accepted: dict[str, list[str]] = {anchor: [] for anchor in offered}
        for a in offered:
            for b in offered:
                if a == b:
                    continue
                pair = _pair(state, a, b)
                if _post(base, "/api/links", {"pair": pair})[0] == 200:
                    accepted[a].append(b)
                    _post(base, "/api/links", {"pair": pair, "unlink": True})
    assert offered == accepted == {"30": ["200"], "100": ["200"], "200": ["100", "30"],
                                   "300": []}


def test_a_link_no_card_holds_is_listed_and_can_be_undone(tmp_path):
    """A stored link between a QQQ option card and a QQQ stock card: each
    category's cards hold one end only, so the link joins nothing. Like a write-up
    no card shows, it is listed, and it can be undone from there."""
    db = _journal(tmp_path, _Y)
    _insert(db, [("s1", "U1", "900", "2026-09-05 10:00:00", 100, "O", None, "S1")],
            category="STK")
    conn = connect(db)
    journal.link(conn, "t:y1", "t:s1")
    conn.commit()
    conn.close()
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        state = _state(base)
        assert [lc["links"] for lc in state["lifecycles"]] == [[]]
        assert state["journal"]["orphan_links"] == [
            {"pair": ["t:s1", "t:y1"], "fills": ["s1", "y1"]}]
        assert _post(base, "/api/links", {"pair": ["t:s1", "t:y1"], "unlink": True}) == (
            200, {"ok": True, "removed": True})
        assert _state(base)["journal"]["orphan_links"] == []


# ------------------------------------------------------------------- fuzz
#
# Random option journals arriving as statements do, then a history import of
# older fills, written up through the handlers after each, against the
# properties the cases above break.


def _random_fills(rnd: random.Random) -> tuple[list[tuple], list[tuple]]:
    """A journal of re-entries, GTC refills, allocations and reversals, and a
    history import: older fills, some of them earlier fills of its orders."""
    fills: list[tuple] = []
    held: dict[tuple[str, str], int] = {}
    order = 1000
    when = 86400 * 10
    for _ in range(rnd.randint(3, 9)):
        order += rnd.choice([1, 1, 2, 30])
        when += rnd.choice([20, 40, 3600, 86400])
        account = rnd.choice(["U1", "U1", "U2"])
        conid = rnd.choice(["21", "22"])
        kind = rnd.choice(["open", "close", "flip", "gtc", "alloc", "pre"])
        oid = str(order)
        if kind == "gtc" and fills:
            oid = rnd.choice(fills)[2]
        accounts = ["U1", "U2"] if kind == "alloc" else [account]
        for acct in accounts:
            have = held.get((acct, conid), 0)
            qty = (-(have or 1) if kind == "close" else -2 * (have or 1) if kind == "flip"
                   else -1 if kind == "pre" else 1)
            after = have + qty
            open_close = ("C;O" if have and after and (have > 0) != (after > 0)
                          else "C" if kind == "pre" or (have and abs(after) < abs(have))
                          else "O")
            fills.append((f"t{len(fills) + 1}", acct, oid, _at(when), qty, open_close,
                          5.0 if "C" in open_close else None, conid))
            held[(acct, conid)] = after
    older = []
    for k in range(rnd.randint(0, 3)):
        oid = rnd.choice(fills)[2] if rnd.random() < 0.3 else str(500 + k)
        older.append((f"h{k + 1}", rnd.choice(["U1", "U2"]), oid,
                      _at(86400 * rnd.randint(1, 8) + 3600 * k), 1, "O", None,
                      rnd.choice(["21", "22"])))
    return fills, older


def _at(seconds: int) -> str:
    return (f"2026-09-{1 + seconds // 86400:02d} {10 + seconds % 86400 // 3600:02d}:"
            f"{seconds % 3600 // 60:02d}:{seconds % 60:02d}")


def _check(db: Path, state: dict) -> None:
    """Anchors and keys unique; each row on one card at most, and a `t:` row on
    the card holding its fill."""
    from optjournal.cards import Books, journal_cards

    conn = connect(db)
    cards = {c.anchor: c for c in journal_cards(Books(conn))}
    conn.close()
    anchors = [lc["anchor"] for lc in state["lifecycles"] if lc["anchor"]]
    assert len(anchors) == len(set(anchors)), anchors
    keys = [c.key for c in cards.values() if c.key]
    assert len(keys) == len(set(keys)), keys
    shown = {anchor: tuple(e["key"]) for anchor, e in state["journal"]["entries"].items()}
    assert len(shown) == len(set(shown.values()))
    for anchor, (_account, filed) in shown.items():
        if fill_of(filed) is not None:
            assert filed in cards[anchor].parts, (anchor, filed)


@pytest.mark.parametrize("seed", range(12))
def test_no_write_through_the_handlers_touches_a_row_another_card_shows(tmp_path, seed):
    """Keys are unique across the current cards, every stored row is shown on at
    most one card and a `t:` row on the card holding its fill, and a write from
    one card changes no row another card shows, through a statement, a later
    one and a history import, with a write on every card after each."""
    rnd = random.Random(seed)
    fills, older = _random_fills(rnd)
    cut = rnd.randint(1, len(fills))
    db = _journal(tmp_path, fills[:cut])
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        for step, batch in enumerate(([], fills[cut:], older)):
            _insert(db, batch)
            state = _state(base)
            _check(db, state)
            for anchor in [lc["anchor"] for lc in state["lifecycles"] if lc["anchor"]]:
                before = {a: tuple(e["key"]) for a, e in state["journal"]["entries"].items()}
                rows = _full_rows(db)
                status, reply = _post(base, "/api/journal", _form(
                    state, anchor, lessons=f"{step} {anchor}"))
                assert status == 200, (anchor, reply)
                state = _state(base)
                after = _full_rows(db)
                for other, row in before.items():
                    if other != anchor:
                        assert after.get(row) == rows.get(row), (anchor, other)
                _check(db, state)


def test_event_notes_save_atomically_and_follow_fills_on_reload(tmp_path):
    db = _journal(tmp_path, [
        ("1", "U1", "100", "2026-09-01 10:00:00", -1, "O", None, "21"),
        ("2", "U1", "200", "2026-09-10 10:00:00", 1, "C", 2.0, "21"),
        ("3", "U1", "200", "2026-09-10 10:00:00", -1, "O", None, "22"),
        ("4", "U1", "300", "2026-09-12 10:00:00", 1, "C", 3.0, "22")])
    with connect(db) as conn:
        conn.execute("UPDATE trades SET put_call='P' WHERE conid='22'")
        conn.execute("UPDATE trades SET underlying_conid='800'")
        prices = [("800", "QQQ", 500), ("21", "QQQ 21", 14), ("22", "QQQ 22", 11)]
        for conid, symbol, price in prices:
            upsert_bars(conn, conid=conid, symbol=symbol, bar_size="1d", source="yahoo",
                        bars=[Bar(ts=epoch_et(f"2026-09-{day} 09:30:00"), open=price, close=price)
                              for day in ("01", "02", "10", "11")])
    url = "/api/journal/event"
    when = "2026-09-10T09:58:01-04:00"

    def leg(value, at=when):
        return {"delta": value, "observed_at": at}

    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        before = _state(base)
        opening, roll, _ = before["journal"]["events"]["100"]
        assert [opening["kind"], roll["kind"]] == ["open", "roll"]
        assert [row["delta"] for row in roll["legs"]] == [None, None]
        assert _post(base, url, {"anchor": "100", "event": "1",
                                 "deltas": {"1": leg("0", "2026-09-01T14:00:00Z")}})[0] == 200
        note = {"anchor": "100", "event": "2", "reasons": {"2": "Extend expiry"},
                "deltas": {"2": leg("0.42"), "3": leg("-0.24")}}
        assert _post(base, url, note) == (200, {"ok": True})
        for bad in (leg("0.2"), leg("-1.01"), leg("nan"), leg("-0.3", "2026-09-10T10:00"),
                    leg("-0.3", ""), leg("")):
            assert _post(base, url, {**note, "reasons": {"2": "Do not save"},
                                     "deltas": {"3": bad}})[0] == 400
        assert _post(base, url, {**note, "deltas": {"1": leg("0.1")}})[0] == 409

    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        saved = _state(base)
        opening, roll, _ = saved["journal"]["events"]["100"]
        assert opening["legs"][0]["delta"] == 0
        assert roll["reason"] == "Extend expiry"
        assert {row["fill"]: (row["delta"], row["observed_at"]) for row in roll["legs"]} == {
            "2": (0.42, "2026-09-10T13:58:01+00:00"), "3": (-0.24, "2026-09-10T13:58:01+00:00")}
        marks = before["replays"]["100"]["marks"]
        assert any(row[2] for row in marks)
        assert saved["replays"]["100"]["marks"] == marks
        assert saved["journal"]["review"]["next_anchor"] == "100"
        assert _post(base, "/api/journal", {"anchor": "100", "exit_trigger": "target"})[0] == 200
        assert _state(base)["journal"]["review"]["next_anchor"] is None
        cleared = {**note, "reasons": {"2": ""}, "deltas": {"3": leg("", "")}}
        assert _post(base, url, cleared)[0] == 200
        roll = _state(base)["journal"]["events"]["100"][1]
        assert roll["reason"] is None
        assert [(row["fill"], row["delta"], row["observed_at"]) for row in roll["legs"]] == [
            ("2", 0.42, "2026-09-10T13:58:01+00:00"), ("3", None, None)]


def test_hand_roll_reason_and_observations_survive_an_unlink(tmp_path):
    db = _journal(tmp_path, [
        ("a", "U1", "100", "2026-09-01 10:00:00", -1, "O", None, "21"),
        ("b", "U1", "101", "2026-09-03 11:00:00", 1, "C", 2.0, "21"),
        ("c", "U1", "102", "2026-09-04 10:00:00", -1, "O", None, "22")])
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        pair = _pair(_state(base), "100", "102")
        assert _post(base, "/api/links", {"pair": pair})[0] == 200
        events = _state(base)["journal"]["events"]["100"]
        assert [row["fill"] for row in events if row["reasons"]] == ["c"]
        assert _post(base, "/api/journal/event", {
            "anchor": "100", "event": "c", "reasons": {"c": "Maintain exposure"},
            "deltas": {"c": {"delta": "0.17", "observed_at": "2026-09-04T14:00:00Z"}}})[0] == 200
        assert _post(base, "/api/links", {"pair": pair, "unlink": True})[0] == 200
        events = _state(base)["journal"]["events"]
        assert all(e["reason"] is None for e in events["100"])
        assert [(e["reason"], e["legs"][0]["delta"]) for e in events["102"]] == [
            ("Maintain exposure", 0.17)]


def test_automatic_journal_prompt_starts_with_the_next_new_sync_and_survives_restart(
    tmp_path, monkeypatch
):
    from test_confirms import ACTIVITY_XML

    from optjournal import flex, sync

    raw = tmp_path / "raw"
    raw.mkdir()
    db = tmp_path / "journal.db"

    def collect(xml, name):
        path = tmp_path / name
        path.write_text(xml, encoding="utf-8")
        monkeypatch.setattr(sync, "fetch", lambda *_a, **_kw: flex.FetchResult(
            raw_path=path, raw_bytes=path.stat().st_size))
        return sync.sync_journal(db_path=db, archive_dir=raw, query_id="1", from_date=None,
                                 to_date=None, force=False, interactive=False, token=None)

    def queue(state):
        return [f for group in state["journal"]["events"].values()
                for event in group for f in event.get("prompt_fills", [])]

    with web.serve_ephemeral(db_path=db, archive_dir=raw) as base:
        assert _state(base)["settings"]["journal_prompts"] is False
        assert _post(base, "/api/settings", {"journal_prompts": True})[0] == 200
        assert collect(ACTIVITY_XML, "initial.xml")["new_trades"] == 1
        assert queue(_state(base)) == []
        fresh = ACTIVITY_XML.replace("1000000840", "1000000841").replace("6711999999", "6711999998")
        fresh = fresh.replace(".01.01", ".02.01").replace("1100000394", "1100000395")
        assert collect(fresh, "next.xml")["new_trades"] == 1
        assert collect(fresh, "next.xml")["new_trades"] == 0
    with web.serve_ephemeral(db_path=db, archive_dir=raw) as base:
        state = _state(base)
        assert state["settings"]["journal_prompts"] is True
        assert queue(state) == ["1000000841"]
        assert _post(base, "/api/journal/prompts/dismiss", {"fills": queue(state)})[0] == 200
        assert queue(_state(base)) == []
        another = fresh.replace("1000000841", "1000000842").replace("6711999998", "6711999997")
        assert collect(another.replace(".02.01", ".03.01"), "last.xml")["new_trades"] == 1
        assert queue(_state(base)) == ["1000000842"]
        for enabled in (False, True):
            assert _post(base, "/api/settings", {"journal_prompts": enabled})[0] == 200
            assert queue(_state(base)) == []
