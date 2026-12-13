"""Tests for the journal, which holds what a reader wrote and cannot be re-derived.

What re-ingesting `raw/` rebuilds is tested for whether a number is right. These
ask whether writing SURVIVES an update that touches one field, a schema
migration, or a campaign regrouped by a later fill, because the failure mode of a
journal is not a wrong figure. It is a reader's own sentence quietly gone.
"""

from __future__ import annotations

from datetime import date

import pytest
from conftest import as_released, journal_of

from optjournal import journal
from optjournal.config import Refused
from optjournal.db import migrate
from optjournal.fills import JournalKey


def _save(conn, **values):
    return journal.save(conn, JournalKey("U1", "1241544513"), underlying_symbol="META",
        opened_on="2026-08-03", values=values,
    )


def test_the_close_review_does_not_blank_the_entry_plan(conn):
    """Two surfaces write one row, at two different moments.

    The plan is written before the trade; the review weeks later, from a
    different form. A whole-row write would mean the close review posts every
    field it does not show as empty and erases the plan it is reviewing, the
    failure a reader discovers exactly once, and never trusts the app again.
    """
    _save(conn, plan_target="take at 50%", plan_invalidation="strike breached")

    reviewed = _save(conn, followed_target="yes", exit_trigger="target",
                     lessons="sized right, exited early")

    assert reviewed is not None
    assert reviewed.values["plan_target"] == "take at 50%"
    assert reviewed.values["plan_invalidation"] == "strike breached"
    assert reviewed.values["followed_target"] == "yes"


def test_clearing_a_field_is_distinguishable_from_not_touching_it(conn):
    """A reader deleting a sentence must be able to delete it.

    So an empty value in a write CLEARS, while a key absent from the write is
    left alone. Both mean "no text" when read back, which is why the test writes
    one of each in the same call.
    """
    _save(conn, plan_target="take at 50%", lessons="held too long")

    updated = _save(conn, plan_target="")

    assert updated is not None
    assert updated.values["plan_target"] is None, "the cleared field survived"
    assert updated.values["lessons"] == "held too long", "an untouched field went"


def test_whitespace_only_text_is_stored_as_absent(conn):
    """One rule for absence, so an empty entry cannot depend on which surface wrote.

    A textarea a reader tabbed through posts a newline, and a row holding "\\n"
    would count as journalled while saying nothing.
    """
    saved = _save(conn, plan_target="   \n  ")
    assert saved is None, "a whitespace-only entry was stored as written"
    assert journal.entry_for(conn, JournalKey("U1", "1241544513")) is None


def test_created_at_survives_an_update(conn):
    """When the journal gained this entry is a fact about the journal.

    Same rule as `trades.first_seen_at`, and for the same reason: it is what lets
    "written since" be answerable at all. `updated_at` is the one that moves.
    """
    first = _save(conn, plan_target="take at 50%")
    assert first is not None

    conn.execute("UPDATE journal_entries SET created_at = '2026-08-03T14:00:00+00:00',"
               " updated_at = '2026-08-03T14:00:00+00:00'")
    conn.commit()

    later = _save(conn, lessons="exited early")
    assert later is not None
    assert later.created_at == "2026-08-03T14:00:00+00:00"
    assert later.updated_at != later.created_at, "the update stamp did not move"


@pytest.mark.parametrize("field", ["followed_target", "followed_invalidation"])
def test_an_adherence_answer_outside_the_three_is_refused(conn, field):
    """Three answers, and a caller sending a boolean has a bug.

    Coerced to None instead, the adherence count would read "not answered" for a
    trade that was answered, wrong in the reassuring direction, which is the
    direction nobody audits. So it raises.
    """
    with pytest.raises(Refused, match="not one of"):
        _save(conn, **{field: "true"})
    assert journal.entry_for(conn, JournalKey("U1", "1241544513")) is None, (
        "the refused write left a partial row"
    )


def test_na_is_a_real_adherence_answer(conn):
    """The reason the field is not a boolean.

    A trade taken off at target never reached its invalidation, so "there was no
    loss exit to follow" has to be storable. As False it would count a winner
    as discipline broken.
    """
    saved = _save(conn, followed_target="yes", followed_invalidation="na")
    assert saved is not None
    assert saved.values["followed_invalidation"] == "na"


def test_an_entry_counts_the_fields_it_holds_words_in_and_not_its_tap(conn):
    """What says a closed card is written up: a trigger is a tap, not a write-up,
    and an answer, a why and a lesson each are. An open card's form asks the
    trigger beside the rest, so what it fills counts the trigger too."""
    tapped = _save(conn, exit_trigger="time")
    assert tapped is not None
    assert (tapped.payload()["filled"], tapped.payload()["written"]) == (1, 0)
    reviewed = _save(conn, followed_target="no", why_not_target="froze", lessons="size")
    assert reviewed is not None
    assert (reviewed.payload()["filled"], reviewed.payload()["written"]) == (4, 3)


def test_an_unknown_exit_trigger_is_refused(conn):
    with pytest.raises(Refused, match="exit_trigger"):
        _save(conn, exit_trigger="felt_wrong")


def test_every_trigger_in_the_list_is_accepted(conn):
    """The enum and its validator cannot drift apart: one is built from the other.

    Worth asserting anyway, because the page renders `TRIGGERS` as its options,
    so a value the form can produce and the writer rejects is a button that
    silently fails.
    """
    for key in journal.TRIGGERS:
        assert _save(conn, exit_trigger=key) is not None


def test_the_key_columns_are_not_writable_through_values(conn):
    """A request may not re-point an entry at another decision.

    `anchor_order_id`, `account_id` and `broker` come from the campaign the
    reader had open, never from the form, so they are absent from `FIELDS` and a
    write naming them is refused like any other unknown field.
    """
    for key in ("anchor_order_id", "account_id", "broker"):
        with pytest.raises(Refused, match="not journal fields"):
            _save(conn, **{key: "elsewhere"})


def test_a_position_with_no_fills_cannot_be_journalled(conn):
    """A snapshot-only campaign has no fill to key on.

    Refused with a reason rather than filed under a placeholder: the next such
    campaign would collide with it, and two decisions sharing one journal entry
    is worse than a decision having none.
    """
    with pytest.raises(Refused, match="no fills .* so there is no fill to file a journal"
                                      " entry under"):
        journal.save(conn, None, values={"plan_target": "hold"},
                     underlying_symbol=None, opened_on=None)


def test_two_accounts_journal_the_same_order_id_independently(conn):
    """One order allocated to two accounts is an order in each, so the journal's
    key carries the account: without it, one account's private notes would show
    on the other's trade."""
    journal.save(conn, JournalKey("U1", "1"), values={"plan_target": "mine"},
                 underlying_symbol=None, opened_on=None)
    journal.save(conn, JournalKey("U2", "1"), values={"plan_target": "theirs"},
                 underlying_symbol=None, opened_on=None)

    assert journal.entry_for(conn, JournalKey("U1", "1")).values["plan_target"] == "mine"
    assert journal.entry_for(conn, JournalKey("U2", "1")).values["plan_target"] == "theirs"
    assert len(journal.entries(conn)) == 2


def test_the_payload_names_every_writable_field(conn):
    """The page binds to these keys, so a field the payload omits is a field the
    reader can write and never see again."""
    saved = _save(conn, plan_target="take at 50%")
    payload = saved.payload()
    for name in journal.FIELDS:
        assert name in payload, f"{name} is writable but absent from the payload"
    assert set(payload) == journal.EntryData.__required_keys__, (
        "the payload and its type name different keys")
    assert (payload["key"], payload["fill"], payload["order"]) == (
        ["U1", "1241544513"], None, "1241544513")


def test_a_link_has_one_spelling_and_round_trips(conn):
    """Lower id first, by number: '999' before '1000', which string order gets
    wrong. Linking twice is one row."""
    journal.link(conn, "1000", "999")
    journal.link(conn, "999", "1000")
    assert journal.links(conn) == [("999", "1000")]
    assert journal.unlink(conn, "1000", "999") is True
    assert journal.links(conn) == []
    assert journal.unlink(conn, "1000", "999") is False


# ------------------------------------------------------------------- anchors
#
# What an entry or a hand link is filed under. A card answers to the lowest of its
# own orders, which nothing but its own fills decides. A journal the 0.2.0 release
# wrote holds entries and links filed under that release's rule, which is frozen
# below as the oracle the cases are checked against.


def _released_cards(conn) -> list[tuple[str | None, frozenset[str]]]:
    """The cards the 0.2.0 release draws over this journal, as `(anchor, trade
    ids)`, by that release's rule.

    Every order of a 90-second window joins every episode it touches, IBKR's own
    orders included; a card's anchor is the lowest order of its fills' window
    groups. It reads today's episodes, which match the released ones for the plain
    opening and closing fills these cases use.
    """
    from datetime import datetime

    from optjournal.history import build_history

    episodes = build_history(conn, asset_category="OPT").episodes
    order_of_trade: dict[str, str] = {}
    first: dict[str, tuple[str, str | None]] = {}
    for row in conn.execute(
        "SELECT trade_id, ib_order_id, date_time, trade_date, underlying_symbol,"
        " symbol FROM trades WHERE asset_category = 'OPT' AND ib_order_id IS NOT NULL"
    ):
        oid = str(row["ib_order_id"])
        order_of_trade[str(row["trade_id"])] = oid
        at = str(row["date_time"] or row["trade_date"] or "")
        under = row["underlying_symbol"] or row["symbol"]
        if oid not in first or at < first[oid][0]:
            first[oid] = (at, under)

    def lowest(ids):
        def key(oid):
            try:
                return (0, float(oid)), oid
            except ValueError:
                return (1, float("inf")), oid
        return min(ids, key=key, default=None)

    rows = sorted(((oid, datetime.fromisoformat(at) if at else None, under)
                   for oid, (at, under) in first.items()),
                  key=lambda r: (r[2] or f"￿{r[0]}", str(r[1] or ""), r[0]))
    groups: list[list[tuple]] = []
    for row in rows:
        last = groups[-1][-1] if groups else None
        if (last is not None and row[2] is not None and row[2] == last[2]
                and row[1] is not None and last[1] is not None
                and abs((row[1] - last[1]).total_seconds()) <= 90):
            groups[-1].append(row)
        else:
            groups.append([row])
    group_of = {r[0]: g for g, members in enumerate(groups) for r in members}
    parent = list(range(len(episodes)))

    def find(i):
        while parent[i] != i:
            i = parent[i]
        return i

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    first_in_group: dict[int, int] = {}
    orders_of: dict[int, set[str]] = {}
    for i, episode in enumerate(episodes):
        for tid in episode.fill_parts:
            oid = order_of_trade.get(str(tid))
            if oid is None:
                continue
            orders_of.setdefault(i, set()).add(oid)
            g = group_of.get(oid)
            if g is None:
                continue
            orders_of[i].update(o for o, gg in group_of.items() if gg == g)
            union(first_in_group.setdefault(g, i), i)
    cards: dict[int, list[int]] = {}
    for i in range(len(episodes)):
        cards.setdefault(find(i), []).append(i)
    return sorted(
        (lowest({o for i in idxs for o in orders_of.get(i, ())}),
         frozenset(t for i in idxs for t in episodes[i].fill_parts))
        for idxs in cards.values())


def _cards(conn) -> list[tuple[str | None, frozenset[str]]]:
    """Today's option cards as `(anchor, trade ids)`."""
    from optjournal.cards import Books

    return sorted((c.anchor, frozenset(t for e in c.episodes for t in e.fill_parts))
                  for c in Books(conn)["OPT"].campaigns)


def _reordered(monkeypatch) -> None:
    """`build_history` lists its episodes the other way round from here on, as a
    later statement can reorder them."""
    from dataclasses import replace

    from optjournal import cards

    listed = cards.build_history
    monkeypatch.setattr(cards, "build_history", lambda *a, **k: replace(
        report := listed(*a, **k), episodes=report.episodes[::-1]))


def _note(conn, anchor: str) -> None:
    """An entry under `anchor`, as a journal written before v0.3.0 holds one: under
    the account of the order's earliest fill. `migrate` refiles it under that
    fill when it opens such a journal."""
    row = conn.execute("SELECT account_id, MIN(trade_date) FROM trades"
                     " WHERE ib_order_id = ?", (anchor,)).fetchone()
    journal.save(conn, JournalKey(row["account_id"], anchor),
                 values={"entry_note": f"note {anchor}"}, underlying_symbol=None, opened_on=None)


def _write(conn, anchor: str) -> None:
    """An entry on today's card `anchor`, filed under that card's key, which is
    what `web._journal_write` files it under."""
    from optjournal.cards import Books, journal_cards

    (key,) = [c.key for c in journal_cards(Books(conn)) if c.anchor == anchor]
    journal.save(conn, key,
                 values={"entry_note": f"note {anchor}"},
                 underlying_symbol=None, opened_on=None)


def _shown(conn) -> tuple[dict[frozenset[str], str | None], list[str]]:
    """The note each card shows, by its trade ids, and the orphans' anchors."""
    from optjournal.cards import Books, shown
    from optjournal.strategies import journal_data

    data = journal_data(conn, shown(conn, Books(conn)), cards=[], today=date(2026, 9, 3))
    return ({tids: (data["entries"].get(str(anchor)) or {}).get("entry_note")
             for anchor, tids in _cards(conn)},
            sorted(e["key"][1] for e in data["orphans"]))


def _scalps(n: int) -> list[tuple]:
    """`n` round trips in one contract, each order 40 seconds after the last."""
    out = []
    for k in range(2 * n):
        at = 10 * 3600 + k * 40
        out.append((f"t{k}", "U1", str(7000 + k),
                    f"2026-09-10 {at // 3600:02d}:{at % 3600 // 60:02d}:{at % 60:02d}",
                    1 if k % 2 == 0 else -1, "O" if k % 2 == 0 else "C",
                    None if k % 2 == 0 else 5.0))
    return out


#: A opened by 50 and closed by 100; B re-opened by 101 thirty seconds later and
#: closed by 150; C a later position opened by 200 and closed by 250.
_REENTRY = [
    ("t1", "U1", "50", "2026-09-01 10:00:00", 1, "O", None),
    ("t2", "U1", "100", "2026-09-02 10:00:00", -1, "C", 10.0),
    ("t3", "U1", "101", "2026-09-02 10:00:30", 1, "O", None),
    ("t4", "U1", "150", "2026-09-03 10:00:00", -1, "C", 20.0),
    ("t5", "U1", "200", "2026-09-04 10:00:00", 1, "O", None),
    ("t6", "U1", "250", "2026-09-05 10:00:00", -1, "C", 30.0),
]
#: A holding from before the archive closed by 100, re-entered by 101 thirty
#: seconds later, and still open.
_PRE_OPEN = [
    ("t2", "U1", "100", "2026-09-02 10:00:00", -1, "C", 10.0),
    ("t3", "U1", "101", "2026-09-02 10:00:30", 1, "O", None),
]
#: One order allocated to two accounts, each closed on its own day.
_ALLOCATED = [
    ("t1", "U1", "100", "2026-09-01 10:00:00", -1, "O", None),
    ("t2", "U2", "100", "2026-09-01 10:00:00", -1, "O", None),
    ("t3", "U2", "200", "2026-09-03 10:00:00", 1, "C", 20.0),
    ("t4", "U1", "300", "2026-09-05 10:00:00", 1, "C", 30.0),
]
#: The same put sold in two accounts 30 seconds apart, U2 closing first.
_TWO_ACCOUNTS = [
    ("t1", "U1", "100", "2026-09-01 10:00:00", -1, "O", None),
    ("t2", "U2", "101", "2026-09-01 10:00:30", -1, "O", None),
    ("t3", "U2", "150", "2026-09-02 10:00:00", 1, "C", 20.0),
    ("t4", "U1", "200", "2026-09-03 10:00:00", 1, "C", 30.0),
]


def test_every_card_with_a_fill_answers_to_its_own_lowest_order(conn):
    """Six round trips in one 0DTE contract, each order 40 seconds after the
    last, are one window chain and six cards, and each card has its own anchor,
    so each can be journalled and linked."""
    journal_of(conn, _scalps(6))
    assert [anchor for anchor, _ in _cards(conn)] == [
        "7000", "7002", "7004", "7006", "7008", "7010"]


def test_an_open_re_entry_has_an_anchor_while_it_is_open(conn):
    """A holding from before the archive closed by 100 and re-entered by 101
    thirty seconds later. The re-entry has an anchor while it is still open."""
    journal_of(conn, _PRE_OPEN)
    assert [anchor for anchor, _ in _cards(conn)] == ["100", "101"]


@pytest.mark.parametrize("fills", [_REENTRY, _PRE_OPEN, _ALLOCATED, _TWO_ACCOUNTS,
                                   _scalps(6)],
                         ids=["re-entry", "open re-entry", "allocated", "two accounts",
                              "scalps"])
def test_no_anchor_reads_the_order_of_the_episode_list(conn, fills, monkeypatch):
    """`build_history` sorts episodes by when they closed, open ones last, so a
    later statement reorders them. An anchor, and the card a link finds, chosen
    by position in that list would move with it."""
    journal_of(conn, fills)
    journal.link(conn, fills[0][2], fills[-1][2])
    built = _cards(conn)
    _reordered(monkeypatch)
    assert _cards(conn) == built


@pytest.mark.parametrize("fills, cut", [
    (_TWO_ACCOUNTS, 3), (_ALLOCATED, 2), (_ALLOCATED, 3), (_PRE_OPEN + [
        ("t4", "U1", "415", "2026-09-03 10:41:18", 1, "O", None),
        ("t5", "U1", "417", "2026-09-04 10:25:43", -2, "C", 30.0)], 2),
    (_scalps(3) + [("t9", "U1", "7100", "2026-09-11 10:00:00", 1, "O", None)], 5),
], ids=["two accounts", "allocated, both open", "allocated, one closed",
        "open re-entry scaled in and closed", "scalps, then the last one closes"])
def test_a_later_statement_moves_no_anchor_and_no_entry(conn, fills, cut):
    """Entries written on every card, then the rest of the fills ingested: each
    card keeps its anchor and its note, and no note lands on another card."""
    journal_of(conn, fills[:cut])
    before = _cards(conn)
    for anchor, _ in before:
        _write(conn, anchor)
    journal_of(conn, fills[cut:], statement=False)
    after = _cards(conn)
    shown, orphans = _shown(conn)
    for anchor, tids in before:
        (grown,) = [(a, t) for a, t in after if tids <= t]
        assert grown[0] == anchor, (anchor, grown)
        assert shown[grown[1]] == f"note {anchor}"
    assert orphans == []


@pytest.mark.parametrize("fills", [_REENTRY, _PRE_OPEN, _ALLOCATED, _TWO_ACCOUNTS,
                                   _scalps(6)],
                         ids=["re-entry", "open re-entry", "allocated", "two accounts",
                              "scalps"])
def test_an_entry_the_released_code_filed_shows_on_a_card_it_was_shown_on(conn, fills):
    """Written under every anchor the released code drew, each entry shows on a
    card holding fills of the card it was written on, and on no other."""
    journal_of(conn, fills)
    released = _released_cards(conn)
    for anchor, _ in released:
        _note(conn, anchor)
    migrate(as_released(conn))
    shown, orphans = _shown(conn)
    assert orphans == []
    for anchor, tids in released:
        on = [t for t, note in shown.items() if note == f"note {anchor}"]
        assert on, f"note {anchor} is on no card"
        assert all(t <= tids for t in on), f"note {anchor} is on a card it was not on"


def test_a_link_the_released_code_stored_joins_what_it_joined(conn):
    """A link between two cards' anchors as the released code drew them: A and B
    were one card there (anchor 50), C another (200). It joins A, the part of
    that card holding 50, with C, and leaves B, a decision of its own now."""
    journal_of(conn, _REENTRY)
    released = dict(_released_cards(conn))
    journal.link(conn, "50", "200")
    migrate(as_released(conn))
    (joined,) = [tids for anchor, tids in _cards(conn) if anchor == "50"]
    assert joined <= released["50"] | released["200"]
    assert joined & released["50"] and joined & released["200"]
    assert joined == {"t1", "t2", "t5", "t6"}


def test_a_link_finds_the_card_whose_anchor_it_names(conn, monkeypatch):
    """A after B (order 101 inside A's window): a link from B's card posts 101,
    which B answers to, so it joins B with C whatever order the list is in."""
    journal_of(conn, _REENTRY)
    journal.link(conn, "101", "200")
    migrate(as_released(conn))
    assert ("101", frozenset({"t3", "t4", "t5", "t6"})) in _cards(conn)
    _reordered(monkeypatch)
    assert ("101", frozenset({"t3", "t4", "t5", "t6"})) in _cards(conn)


def test_an_entry_under_an_order_no_card_answers_to_shows_on_the_card_that_filled_it(conn):
    """A position opened by 100 gets a later fill of a lower order, 90: its
    anchor moves to 90. A journal written before v0.3.0 holds a note under 100,
    then the next under 90. Once the journal is opened each is under the fill its order
    id named, so both are on the card: it shows the one under the earlier fill,
    as any card two rows reach does, and the other is listed with the orphans,
    not lost."""
    journal_of(conn, [("t1", "U1", "100", "2026-09-02 10:00:00", 1, "O", None)])
    _note(conn, "100")
    journal_of(conn, [("t2", "U1", "90", "2026-09-02 11:00:00", 1, "O", None)],
                statement=False)
    assert [anchor for anchor, _ in _cards(conn)] == ["90"]
    _note(conn, "90")
    migrate(as_released(conn))
    assert _shown(conn) == ({frozenset({"t1", "t2"}): "note 100"}, ["t:t2"])


#: N long from 50, closed by 100 through zero, which opens K short; M opened by
#: 20 on another contract; P opened by 300 on a third. Then K and M are closed
#: by two orders thirty seconds apart, which joins them into one card.
_MERGE = [
    ("t1", "U1", "50", "2026-09-01 10:00:00", 1, "O", None, "1"),
    ("t2", "U1", "100", "2026-09-02 10:00:00", -2, "C;O", 10.0, "1"),
    ("t3", "U1", "20", "2026-09-03 10:00:00", 1, "O", None, "2"),
    ("t4", "U1", "300", "2026-09-04 10:00:00", 1, "O", None, "3"),
    ("t5", "U1", "500", "2026-09-05 10:00:00", 1, "C", 5.0, "1"),
    ("t6", "U1", "501", "2026-09-05 10:00:30", -1, "C", 5.0, "2"),
]
#: A long from 10 and 15, closed by 30 through zero, which opens B short; C
#: opened by 400 on another contract. Then B sells more through order 20.
_LOWER = [
    ("t1", "U1", "10", "2026-09-01 10:00:00", 1, "O", None, "1"),
    ("t2", "U1", "15", "2026-09-01 11:00:00", 1, "O", None, "1"),
    ("t3", "U1", "30", "2026-09-02 10:00:00", -3, "C;O", 10.0, "1"),
    ("t4", "U1", "400", "2026-09-04 10:00:00", 1, "O", None, "3"),
    ("t5", "U1", "20", "2026-09-05 10:00:00", -1, "O", None, "1"),
]


@pytest.mark.parametrize("fills, before, after", [
    (_MERGE, [("100", {"t2"}), ("20", {"t3"}), ("300", {"t4"}), ("50", {"t1", "t2"})],
     [("20", {"t2", "t3", "t5", "t6"}), ("300", {"t4"}), ("50", {"t1", "t2"})]),
    (_LOWER, [("10", {"t1", "t2", "t3"}), ("30", {"t3"}), ("400", {"t4"})],
     [("10", {"t1", "t2", "t3"}), ("20", {"t3", "t5"}), ("400", {"t4"})]),
], ids=["merge", "lower order"])
def test_the_cards_a_merge_and_a_lower_order_build(conn, fills, before, after):
    """What the cases below start from, and what the later statement makes."""
    journal_of(conn, fills[:4])
    assert _cards(conn) == [(a, frozenset(t)) for a, t in before]
    journal_of(conn, fills[4:], statement=False)
    assert _cards(conn) == [(a, frozenset(t)) for a, t in after]


def test_a_link_to_a_card_that_merged_since_joins_the_card_it_merged_into(conn):
    """K, linked to P under its anchor 100, is joined with M by a later
    statement and answers to 20. N filled 100 too (its closing half), and took
    it first, but the link was made on K's card, so it joins K's card with P."""
    journal_of(conn, _MERGE[:4])
    journal.link(conn, "100", "300")
    migrate(as_released(conn))
    journal_of(conn, _MERGE[4:], statement=False)
    assert ("20", frozenset({"t2", "t3", "t4", "t5", "t6"})) in _cards(conn)
    assert ("50", frozenset({"t1", "t2"})) in _cards(conn)


def test_an_entry_on_a_card_that_merged_since_shows_on_the_card_it_merged_into(conn):
    """The note written on K's card shows on the card K merged into, and not on
    N's, which also filled 100."""
    journal_of(conn, _MERGE[:4])
    _note(conn, "100")
    migrate(as_released(conn))
    journal_of(conn, _MERGE[4:], statement=False)
    shown, orphans = _shown(conn)
    assert {tids: note for tids, note in shown.items() if note} == {
        frozenset({"t2", "t3", "t5", "t6"}): "note 100"}
    assert orphans == []


def test_a_card_a_lower_order_moved_keeps_its_link_and_its_entry(conn):
    """B answers to 30 until order 20 adds to it. A also filled 30, closing
    with it, and took it first; but 30 is the next order up on B and the third
    on A, so a link and a note filed under it stay with B."""
    journal_of(conn, _LOWER[:4])
    journal.link(conn, "30", "400")
    _note(conn, "30")
    migrate(as_released(conn))
    journal_of(conn, _LOWER[4:], statement=False)
    assert ("20", frozenset({"t3", "t4", "t5"})) in _cards(conn)
    shown, orphans = _shown(conn)
    assert {tids: note for tids, note in shown.items() if note} == {
        frozenset({"t3", "t4", "t5"}): "note 30"}
    assert orphans == []


def test_one_order_allocated_to_two_positions_leaves_each_its_own_note(
        conn, monkeypatch):
    """Y (U2, from 200) and X (U1, from 300) each have a note; then order 100,
    allocated to both accounts, adds to both. X, whose fill of 100 was taken
    first, answers to 100 and Y to its own first fill, so each shows its own
    note, whichever card comes first in the episode list."""
    from optjournal import cards, strategies

    journal_of(conn, [("t1", "U2", "200", "2026-09-01 10:00:00", -1, "O", None),
                     ("t2", "U1", "300", "2026-09-02 10:00:00", -1, "O", None)])
    _write(conn, "200")
    _write(conn, "300")
    journal_of(conn, [("t3", "U1", "100", "2026-09-03 10:00:00", -1, "O", None),
                     ("t4", "U2", "100", "2026-09-03 10:00:00", -1, "O", None)],
                statement=False)
    assert [a for a, _ in _cards(conn)] == ["100", "t:t1"]
    as_built = strategies.journal_data(conn, cards.shown(conn, cards.Books(conn)),
                                      cards=[], today=date(2026, 9, 3))
    _reordered(monkeypatch)
    assert strategies.journal_data(conn, cards.shown(conn, cards.Books(conn)),
                                  cards=[], today=date(2026, 9, 3)) == as_built
    assert {a: e["entry_note"] for a, e in as_built["entries"].items()} == {
        "100": "note 300", "t:t1": "note 200"}
    assert as_built["orphans"] == []


def _matching_seconds(n: int) -> float:
    """The best of five runs of matching `n` written entries to `n` cards."""
    import time

    from optjournal.campaigns import Campaign
    from optjournal.cards import journal_shown

    cards = [Campaign(episodes=(),
                      anchor=str(10_000 + k), key=JournalKey("U1", f"t:x{k}"),
                      parts={f"t:x{k}": (False, f"2026-09-01 {k}")})
             for k in range(n)]
    written = {JournalKey("U1", f"t:x{k}"): journal.Entry(
        key=JournalKey("U1", f"t:x{k}"),
        underlying_symbol=None, opened_on=None, created_at="", updated_at="",
        values={"entry_note": "n"}) for k in range(n)}
    assert len(journal_shown(written, cards)) == n, "every entry is on its card"
    best = float("inf")
    for _ in range(5):
        start = time.perf_counter()
        journal_shown(written, cards)
        best = min(best, time.perf_counter() - start)
    return best


def test_matching_entries_to_cards_costs_their_number_not_its_square():
    """Working out the entries filed under no card's anchor again for every card
    builds a set the size of the journal each time, which grows with the square
    of the cards. That work is in C, out of a line count's sight, so this one is
    timed. Four times the cards is about four times the time, not sixteen."""
    small, large = _matching_seconds(1000), _matching_seconds(4000)
    assert large < 8 * small, (small, large)
