"""The cards of each category (`Books`), and which card a journal row is filed on:
the binding between `journal.py`'s rows and the cards `campaigns` builds.

`journal.py` holds only `db` and the primitives, because the one table a
re-ingest cannot rebuild must not depend on the layers that rebuild the rest.
So which card shows which row, which card an anchor names,
what a write-up filed on a card records about the decision, and which two cards
a hand link may join live here. The page's endpoints and the demo builder call
this, so a seeded write-up is filed the way a typed one is.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Container, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from types import EllipsisType
from typing import Any, TypedDict

from optjournal import campaigns, ibkr, journal
from optjournal.campaigns import Campaign, cluster_orders, named
from optjournal.config import Refused
from optjournal.fills import JournalKey, OrderId, fill_of, happened, order_of, underlying
from optjournal.history import Episode, HistoryReport, build_history
from optjournal.stored import Fill, fills, first_activity, has_fill


@dataclass(frozen=True, slots=True)
class Book:
    """One category's history, the cards over it, and its fills as stored."""

    report: HistoryReport
    campaigns: list[Campaign]
    #: Each fill whole, as the Calendar lists a day's executions
    #: (`strategies.calendar_events`), where an episode holds a reversal's half.
    fills: list[Fill]


def _campaigns_for(
    conn: sqlite3.Connection,
    episodes: list[Episode],
    taken: list[Fill],
) -> list[Campaign]:
    """The cards of one category: the campaign linkage of its episodes.

    Reads the fill-to-order map and each order's first fill from the category's
    fills, `taken`, and the hand links from the journal, which is the reading the
    linkage needs and the reason it is here rather than in `campaigns.py`, which
    opens no database.
    """
    order_of_trade: dict[str, OrderId] = {}
    first_fill: dict[OrderId, tuple[str, str | None]] = {}
    by_broker: set[OrderId] = set()
    for fill in taken:
        order = order_of(fill.account_id, fill.ib_order_id, fill.trade_id)
        order_of_trade[fill.trade_id] = order
        at = happened(fill.date_time, fill.trade_date)
        under = underlying(fill.underlying_symbol, fill.symbol)
        if order not in first_fill or at < first_fill[order][0]:
            first_fill[order] = (at, under)
        if ibkr.placed_by_broker(fill.notes):
            by_broker.add(order)
    return campaigns.link(
        episodes,
        order_groups=cluster_orders(
            ((order, at, under) for order, (at, under) in first_fill.items()),
            standalone=by_broker,
        ),
        order_of_trade=order_of_trade,
        standalone=by_broker,
        links=journal.links(conn),
        splits=journal.splits(conn),
    )


class Books(dict[str, Book]):
    """Each category's book, built the first time it is read and then kept, so
    everything one request draws reads one derivation of each category, and a
    category nothing reads is never built."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        super().__init__()
        self._conn = conn

    def __missing__(self, category: str) -> Book:
        report = build_history(self._conn, asset_category=category)
        taken = fills(self._conn, categories=[category])
        book = self[category] = Book(
            report, _campaigns_for(self._conn, report.episodes, taken), taken)
        return book

    def report(self, category: str) -> HistoryReport:
        return self[category].report


def journal_cards(books: Mapping[str, Book]) -> list[Campaign]:
    """Every current card a journal row can be filed on: the position categories'
    (`ibkr.POSITION_CATEGORIES`), the ones the Trades tab draws."""
    return [c for category in ibkr.POSITION_CATEGORIES for c in books[category].campaigns]


def journal_shown(
    written: dict[JournalKey, journal.Entry], cards: list[Campaign],
) -> dict[str, journal.Entry]:
    """The entry each card shows, by the card's anchor.

    Each row goes to the card its key names (`campaigns.named`), and each card
    shows one, picked by facts about the rows alone, never the card's anchor or
    key, which move as fills and links join it, so the row a card shows changes
    only when another row comes to reach it: the row filed under the earliest
    fill. Two rows reach one card where two written cards have since become
    one. An anchor two cards share (an order in two asset categories, which IBKR
    does not issue) shows nothing, and its rows are among `shown`'s orphans,
    rather than one row on both.
    """
    find = named(cards)
    twice = {anchor for anchor, n in Counter(c.anchor for c in cards).items() if n > 1}
    claims: dict[str, list[tuple[Any, ...]]] = {}
    for key, entry in written.items():
        hit = find(key.filed)
        if hit is None:
            continue
        card, when = hit
        if card.anchor is not None and card.anchor not in twice:
            claims.setdefault(card.anchor, []).append((when, key, entry))
    return {anchor: min(rows, key=lambda row: row[:2])[-1]
            for anchor, rows in claims.items()}


@dataclass(frozen=True, slots=True)
class Shown:
    """What the journal shows on the current cards, and what it holds that no
    card shows (`shown`)."""

    #: The row each card shows, by the card's anchor (`journal_shown`).
    entries: dict[str, journal.Entry]
    #: The rows no card shows, by key. Listed so the reader still sees the
    #: writing and what it was about.
    orphans: list[journal.Entry]
    #: The hand links no card holds, as stored: a pair whose ends no one card's
    #: episodes hold (`campaigns.link` skips it), which joins nothing until a
    #: statement brings both ends back to one card. Listed so it can be undone.
    orphan_links: list[tuple[str, str]]


def shown(conn: sqlite3.Connection, books: Mapping[str, Book]) -> Shown:
    """The journal's rows and links over every card a row can be filed on
    (`journal_cards`): which row each card shows, and the rows and links no card
    holds."""
    written, links = journal.entries(conn), journal.links(conn)
    current = journal_cards(books) if written or links else []
    entries = journal_shown(written, current)
    on_cards = {entry.key for entry in entries.values()}
    held = {pair for card in current for pair in card.links}
    return Shown(entries,
                 [entry for key, entry in sorted(written.items()) if key not in on_cards],
                 [pair for pair in links if pair not in held])


def the_card(conn: sqlite3.Connection, cards: list[Campaign], anchor: str) -> Campaign:
    """The one current card `anchor` names, refused as stale where none does.

    An anchor names one card, or none where the statements since the page loaded
    regrouped the card it was drawn on (`_regrouped`). One that two cards share
    is refused rather than picked (`campaigns.Campaign.anchor`).
    """
    cards = [c for c in cards if c.anchor == anchor]
    if len(cards) == 1:
        return cards[0]
    if not cards:
        raise _regrouped(conn, anchor)
    raise Refused("stale", f"{anchor} names {len(cards)} current positions, so there "
                           f"is no telling which one this is about.")


def _regrouped(conn: sqlite3.Connection, anchor: str) -> Refused:
    """The refusal of `anchor`, which no current card is filed under: a card the
    statements since the page loaded regrouped, or a key no fill in this journal
    is, the fill of a `t:` key or of an order id, as a page left open over a
    rebuilt journal sends."""
    trade = fill_of(anchor)
    if has_fill(conn, order_id=anchor) if trade is None else has_fill(conn, trade_id=trade):
        return Refused("stale", f"no current position is filed under {anchor}: a statement "
                                f"since this page loaded has regrouped it.")
    return Refused("stale", f"no fill in this journal is {anchor}, so no position is filed "
                            f"under it.")


def openings(conn: sqlite3.Connection,
             cards: Sequence[Campaign]) -> list[tuple[str | None, str | None]]:
    """The underlying each card is on and the trade date it opened, in order: what
    a write-up records so a row no card shows still reads as "the META decision
    opened 2026-08-03" (`journal`'s docstring), and the underlying a hand link
    holds equal. The date is its first episode's (`campaigns.first_opened`), none
    for a card opened before the archive, as the card reads it. The underlying is
    its first fill's, read from their fills in one read: the earliest booked, the
    first read among those booked on one day."""
    trades = [{t for key in card.parts if (t := fill_of(key)) is not None} for card in cards]
    taken = fills(conn, ids=set().union(*trades))
    read = {fill.trade_id: (n, fill) for n, fill in enumerate(taken)}
    out: list[tuple[str | None, str | None]] = []
    for card, ids in zip(cards, trades, strict=True):
        mine = [read[t] for t in ids if t in read]
        if not mine:
            out.append((None, None))
            continue
        _n, first = min(mine, key=lambda row: (row[1].trade_date, row[0]))
        opened = campaigns.first_opened(card.episodes)
        out.append((underlying(first.underlying_symbol, first.symbol),
                    None if opened is None else opened.opened_on))
    return out


def _refusal(ends: tuple[Campaign, Campaign], unders: tuple[str | None, str | None],
             written: Container[str]) -> Refused | None:
    """Why `link` refuses to join two current cards on the underlyings `unders`,
    or None: one card twice, which is one position, not two decisions; cards of
    two asset categories, which no one category's cards hold both of
    (`Shown.orphan_links`); different underlyings, since a roll continues a
    position and joining two symbols would merge two decisions the reader can
    then only see as one; or both showing a write-up (`written`, by anchor),
    whatever each was filed under, since the joined card shows one and the
    other, still stored, would show on no card, which for the one table a
    re-ingest cannot rebuild reads as lost."""
    if ends[0] is ends[1]:
        return Refused("link", "a position cannot be linked to itself.")
    if set(ends[0].splits).intersection(ends[1].splits):
        return Refused("link", "these positions were marked as separate. Restore the inferred "
                               "roll on either trade before linking them.")
    categories = [card.episodes[0].asset_category for card in ends]
    if categories[0] != categories[1]:
        return Refused("link", f"{categories[0]} and {categories[1]} are different asset "
                               f"categories, so they cannot be one position.")
    if unders[0] != unders[1]:
        return Refused("link", f"{unders[0]} and {unders[1]} are different underlyings, "
                               f"so they cannot be one position.")
    if all(card.anchor in written for card in ends):
        return Refused("written", "both positions have a write-up, and the joined card "
                                  "shows one, so the other would stop showing.")
    return None


def link_candidates(conn: sqlite3.Connection, cards: Sequence[Campaign],
                    written: Container[str]) -> dict[str, list[str]]:
    """The cards each current card of one category may be joined to by hand, by
    anchor: the ones `link` accepts, by its rules (`_refusal`), so the page offers
    no link the server refuses. Of one category, since a hand link joins two
    cards only where one category's cards hold both ends (`Shown.orphan_links`).
    `written` is the anchors of the cards that show a write-up."""
    named = [(card.anchor, card) for card in cards
             if card.anchor is not None]
    # Only cards on one underlying can be one position, so only those are compared.
    on: dict[str | None, list[tuple[str, Campaign]]] = {}
    for (anchor, card), (under, _opened) in zip(named, openings(conn, [c for _a, c in named]),
                                                strict=True):
        on.setdefault(under, []).append((anchor, card))
    out: dict[str, list[str]] = {}
    for under, group in on.items():
        for anchor, card in group:
            out[anchor] = [name for name, other in group
                           if _refusal((card, other), (under, under), written) is None]
    return out


def file(conn: sqlite3.Connection, anchor: str, values: dict[str, Any], *,
         shows: JournalKey | None | EllipsisType) -> journal.Entry | None:
    """Write `values` on the one current card `anchor` names (`the_card`), into
    the row it shows (`file_entry`).

    `shows` is the row the page says the card shows, by its key, or None for
    none, and the write is refused as stale where that is no longer the row the
    card shows, since it could only edit the wrong text. Left unsaid (`...`),
    the write may edit only a row filed under the card's own key.
    """
    books = Books(conn)
    card = the_card(conn, journal_cards(books), anchor)
    showing = shown(conn, books).entries.get(anchor)
    said = None if showing is None else showing.key
    if said not in ((None, card.key) if shows is ... else (shows,)):
        raise Refused("stale", "this position's write-up has changed since the page "
                               "loaded, so saving here could overwrite other text.")
    return file_entry(conn, card, values, shown=showing)


def link(conn: sqlite3.Connection, a: str, b: str) -> None:
    """Join by hand the two current cards filed under `a` and `b`
    (`Campaign.key`), stored as one pair (`journal.link`): the one name of the
    link, which reads it back and undoes it.

    Refused as stale where either is no current card's key, which the statements
    since the page loaded can make it, and by `_refusal`'s rules, which
    `link_candidates` offers by too.
    """
    books = Books(conn)
    keyed = {card.key.filed: card for card in journal_cards(books) if card.key is not None}
    for end in (a, b):
        if end not in keyed:
            raise _regrouped(conn, end)
    ends = (keyed[a], keyed[b])
    (under_a, _), (under_b, _) = openings(conn, ends)
    refusal = _refusal(ends, (under_a, under_b), shown(conn, books).entries)
    if refusal is not None:
        raise refusal
    journal.link(conn, a, b)


def correct_roll(conn: sqlite3.Connection, pair: tuple[str, str], *, restore: bool) -> None:
    """Split a current inferred roll, or restore its original grouping.

    Validate against freshly rebuilt cards in the caller's write transaction.
    Restoring can join two cards with separate write-ups; apply the same
    protection as a manual join before the correction is removed.
    """
    saved = pair in journal.splits(conn)
    if saved == (not restore):
        return  # Retrying a completed write has the same outcome.
    books = Books(conn)
    current = journal_cards(books)
    if restore:
        lookup = named(current)
        ends = [found[0] for end in pair if (found := lookup(end)) is not None]
        written = shown(conn, books).entries
        if len(ends) == 2 and ends[0] is not ends[1] and all(
                card.anchor in written for card in ends):
            raise Refused("written", "both trades have journal entries. Keep the writing on one "
                                     "trade and clear the other before restoring this roll.")
        conn.execute("DELETE FROM campaign_splits WHERE broker = 'ibkr'"
                     " AND closed_fill = ? AND opened_fill = ?", pair)
    else:
        if not any(pair in card.inferred_rolls.values() for card in current):
            raise Refused("stale", "this close and open no longer form an inferred roll. "
                                   "Reload the trade to see its current grouping.")
        conn.execute("INSERT INTO campaign_splits (closed_fill, opened_fill) VALUES (?, ?)", pair)


def file_entry(conn: sqlite3.Connection, card: Campaign, values: dict[str, Any], *,
               shown: journal.Entry | None = None) -> journal.Entry | None:
    """Write `values` on `card` (`journal.save`), recording where and when the
    card says the decision opened: into the row it shows, in place under that
    row's own key, or for a card showing none into a new row under its `key`, its
    first fill.

    In place because a key names a fill, which stays with its card, so the row
    stays on the card it was written on whatever links and later statements do.
    """
    ((underlying, opened_on),) = openings(conn, [card])
    # A card built only from snapshots has no key, and `save` refuses it.
    return journal.save(conn, card.key if shown is None else shown.key, values=values,
                        underlying_symbol=underlying, opened_on=opened_on)


class Logbook(TypedDict):
    """The header's dateline (`logbook_data`)."""

    opened: str | None
    day: int | None
    carrying: list[str]


def logbook_data(conn: sqlite3.Connection, *, today: date, carrying: list[str]) -> Logbook:
    """The header's dateline: how long this log has been kept, since when, and
    what the journal is carrying.

    A *bitácora* is a ship's log, a dated, sequential record, so the header reads
    as day N of a log opened on a specific date.

    No count of open positions travels with it: an episode is per CONTRACT, so a
    strangle is two of them (`campaigns.position_count`). The header names
    underlyings instead: `carrying`, the names `campaigns.open_by_underlying` reads
    off the home category's cards, which the caller builds.
    """
    opened = first_activity(conn)
    if not opened:
        # An account that has not started is on no day of its log, not day 1.
        return {"opened": None, "day": None, "carrying": carrying}
    try:
        start = date.fromisoformat(opened)
    except ValueError:  # pragma: no cover - defensive
        # `clock.day_of` passes only the ISO day every writer stores, so this is
        # unreachable for data this package wrote. It must not blank the page if
        # a hand-edited row ever gets past it.
        return {"opened": None, "day": None, "carrying": carrying}
    return {
        "opened": opened,
        #: Inclusive, so the opening day is day 1. Clamped at 1 because a
        #: statement timestamped ahead of the clock (a laptop with a wrong date)
        #: would otherwise render day 0 or a negative day -- nonsense a reader
        #: cannot interpret, where "day 1" is merely uninteresting.
        "day": max(1, (today - start).days + 1),
        "carrying": carrying,
    }
