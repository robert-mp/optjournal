"""Which episodes were one decision.

An episode (`history.py`) is one round trip in ONE contract. Its realised P&L is
the sum of its fills', each booked on its own trade date, which is what ties the
money to the broker statement (`stats.py`). The scoreboard counts closes there,
so nothing here decides a win. A campaign is the POSITION a trader thinks in: an
opening trade plus every roll of it, or a spread's legs placed together. It is
what the Trades tab draws as one card, what a journal write-up is shown on,
what the open-position count counts, whose opening shape the strategy ranking
files each close under, and what the Review tab reviews.

A campaign is DECIDED only when every episode in it is closed, because a roll
is a continuation. Its card's realised P&L is the SUM of its fills': roll a
short put down 1200 and scratch the final leg at +50, and the position reads
-1150, where its last leg alone would read +50.

Two levels of linkage, and both are needed. Verified against the real journal,
where every multi-leg event arrives as SEPARATE order ids filled in the same
second:

    2026-08-03 11:11:19  META strangle  orders 1241544513, 1241544750
    2026-08-04 11:24:00  GOOG strangle  orders 1243007507, 1243007533
    2026-08-07 11:06:03  GOOG roll      orders 1247248833, 1247248883  (O, C)

So order-id union alone finds nothing on real data. `cluster_orders` is what
bridges that. The consequence is worth stating plainly: which fills share a card
depends on a 90-second heuristic. No euro and no win on the scoreboard depends
on it, since the money counts fills and the scoreboard counts closes. The
strategy ranking does, since it files each close under its card's opening shape.

Why a module of its own, rather than a helper inside `strategies.py`:
`cards.py` builds the campaigns from the journal (`cards.Books`), and
`strategies.py`, which draws them, imports `cards`, so a rule living there
would be out of `cards`' reach (the import graph is acyclic). This opens no
database, so every case below is testable against literals.

WHAT A WRITE-UP IS FILED UNDER. A journal row is keyed by its account and what
it is filed under (`fills.JournalKey`), and what it is filed under has to stay
with the decision it was written about while cards merge, split and gain fills. An ORDER cannot do
that: a GTC order that fills again after its first position closed, one order
allocated to two accounts, or an order that reverses a position through zero
belongs to two cards, and a history import can add a card to an order already
on record. A FILL can, since it is in exactly one card. So a new write-up, and a
new hand link, is filed under `t:{part}` (`Campaign.key`), the card's own
earliest fill part: its trade id, or for the closing half of a fill through
zero (IBKR's `C;O`) the trade id and `~C`, since the two halves open and close
two cards. `t:` and `~` cannot occur in an IBKR order id, which is digits. A
stored `t:` key names the card holding that part, wherever the fill is now,
and no two cards hold one part.

A card's ANCHOR is the handle the page finds it by, unique among the current
cards: its lowest own order id where it holds that order's first fill, and
otherwise its `t:` key. Where a fill through zero is an order's first, the card
it OPENED holds it: the opening half always makes a position, while the closing
half makes one only when the holding it closed is on record, which a history
import can change.
Unique across one `link` call's cards; across the two asset categories it rests
on IBKR never giving one order id to both (`db.trade_orders`), and
`cards.journal_shown` and the write handlers refuse an anchor two cards share
rather than pick one.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from optjournal import ibkr
from optjournal.clock import parse_stored
from optjournal.fills import (
    JournalKey,
    OrderId,
    fill_key,
    id_order,
    order_of,
    taken_first,
    underlying,
)
from optjournal.history import Episode, Verdict
from optjournal.stored import Fill

#: Orders on the same underlying whose first fills land inside this window are
#: one decision. Same-second for the real strangles and the real roll above;
#: 90s tolerates a combo split into legs that fill as the market moves, without
#: swallowing a deliberate second trade placed minutes later.
WINDOW_S = 90


@dataclass(frozen=True, slots=True)
class Campaign:
    """One continuing decision, and the episodes that carried it out."""

    #: Its episodes, in the order of the sequence handed to `link`. Not in the
    #: hash, since an `Episode` is mutable and so has none.
    episodes: tuple[Episode, ...] = field(hash=False)
    #: The hand-made links (`link`'s `links`) that joined episodes into this
    #: campaign, as stored. Empty for a campaign the window alone built, which is
    #: how the Trades tab knows which cards it may offer to unlink.
    links: tuple[tuple[str, str], ...] = ()
    #: The close/open fills that identify each inferred roll, by its orders.
    inferred_rolls: Mapping[frozenset[OrderId], tuple[str, str]] = field(
        default_factory=dict, hash=False)
    #: Saved splits touching this card, so either side can restore the grouping.
    splits: tuple[tuple[str, str], ...] = ()
    #: The handle the page finds this card by (see the module docstring). None
    #: for a card built only from position snapshots, which has no fill to file
    #: writing under.
    anchor: str | None = None
    #: What a new write-up or hand link on this card is filed under: its account
    #: and the `fill_key` of its own earliest fill part. The card's identity.
    #: None as `anchor`.
    key: JournalKey | None = None
    #: Every fill part it holds, by `fill_key`: a trade id, or for the closing
    #: half of a fill through zero the trade id with `closing`. How a stored key
    #: finds the card again (`named`). Each maps to when its fill was taken, which
    #: is how a card two rows reach picks the one it shows. A mapping is not
    #: hashable, so it is left out of the hash.
    parts: Mapping[str, tuple[Any, ...]] = field(default_factory=dict, hash=False)
    #: The orders of its episodes' own fills, in the window's groups
    #: (`cluster_orders`): the orders it placed together, each group an event on
    #: its card. One order is in two campaigns when its fills ended one position
    #: and began the next; `took` says what each took of it.
    events: tuple[tuple[OrderId, ...], ...] = ()


def took(episodes: Iterable[Episode]) -> dict[OrderId, dict[str | None, list[Fill]]]:
    """What `episodes` took of each order, by contract: their fill parts, the whole
    fill or a reversal's half (`history.Episode.fill_parts`), in fill order."""
    out: dict[OrderId, dict[str | None, list[Fill]]] = {}
    for episode in episodes:
        for part in episode.fill_parts.values():
            order = order_of(part.account_id, part.ib_order_id, part.trade_id)
            out.setdefault(order, {}).setdefault(part.conid, []).append(part)
    return out


def first_opened(episodes: Iterable[Episode]) -> Episode | None:
    """The episode a card of `episodes` opened with, the first opened, or None
    where one opened before the archive, which leaves when the card opened
    unknown (`history.Episode.opened_at`)."""
    held = list(episodes)
    if any(e.verdict is not Verdict.FILLS for e in held):
        return None
    return min(held, key=lambda e: str(e.opened_at), default=None)


def cluster_orders(
    items: Iterable[tuple[OrderId, str | None, str | None]],
    *,
    standalone: Iterable[OrderId],
) -> list[tuple[OrderId, ...]]:
    """Orders grouped into the decisions they were placed as.

    Each item is `(order, first_fill_at, underlying)`. Orders on one
    underlying whose first fills fall within `WINDOW_S` of each other are one
    decision; an order with no underlying (IBKR can report a combo exercise
    spanning several) or no parseable time is never merged, because the
    heuristic only trusts itself where it can see both.

    `standalone` names the orders IBKR generated (`ibkr.placed_by_broker`), which
    are grouped only with each other. Nobody placed an expiration, so it was
    never one placement with an order someone placed, and two expiring at one
    instant are one event on a card whose position held both, while `link` joins
    no positions through them: two positions expiring on the same afternoon
    share IBKR's timestamp and nothing else.

    Returned as tuples of orders in fill order, ties broken on the order id.
    """
    alone = set(standalone)
    rows = [(order, parse_stored(at), under or None, order in alone)
            for order, at, under in items]
    # An order with no underlying sorts after the rest, since it joins nothing.
    rows.sort(key=lambda r: (r[2] is None, r[2] or "", r[3], str(r[1] or ""),
                             id_order(r[0].order_id), r[0].account_id))

    groups: list[list[tuple[OrderId, datetime | None, str | None, bool]]] = []
    for row in rows:
        last = groups[-1][-1] if groups else None
        same = (
            last is not None
            and row[2] is not None
            and row[2] == last[2]
            and row[3] == last[3]
            and row[1] is not None
            and last[1] is not None
            and abs((row[1] - last[1]).total_seconds()) <= WINDOW_S
        )
        if same:
            groups[-1].append(row)
        else:
            groups.append([row])
    return [tuple(r[0] for r in g) for g in groups]


GroupFill = tuple[int, OrderId, str, str | None]  # episode, order, fill key, open/close


def _roll_sides(fills: list[GroupFill]) -> tuple[list[GroupFill], list[GroupFill]] | None:
    """The closing and opening orders that can be separated within a window.

    An order containing both actions is a single instruction from the broker.
    A reversal through zero contains both sides in the same fill. Neither was
    joined by the time-window heuristic.
    """
    closed = [row for row in fills if row[3] == ibkr.CLOSE]
    opened = [row for row in fills if row[3] == ibkr.OPEN]
    if not closed or not opened or len(closed) + len(opened) != len(fills):
        return None
    closing_orders = {order for _, order, _, _ in closed}
    if any(order in closing_orders for _, order, _, _ in opened):
        return None
    return closed, opened


def link(
    episodes: Sequence[Episode],
    *,
    order_groups: Iterable[Iterable[OrderId]],
    order_of_trade: Mapping[str, OrderId],
    standalone: Iterable[OrderId],
    links: Iterable[tuple[str, str]],
    splits: Iterable[tuple[str, str]] = (),
) -> list[Campaign]:
    """Episodes unioned into campaigns by the orders that filled them.

    Two episodes are one campaign when one order group touched both: that is a
    roll (the group's order closed one expiry and opened the next) or a spread
    (its legs are separate contracts filled together). A group that touched only
    ONE contract joins nothing: that is a fill through zero, a reversal rather
    than a continuation, and its two sides are two decisions. `order_of_trade` maps a
    fill id to its order, which is how an episode -- which knows only its trade
    ids -- reaches the group.

    Union-find, because the relation is transitive: a vertical opened as one
    order and closed by two separate orders on separate days is one campaign,
    where a first-match sweep would leave two cards sharing a contract and
    count the position's P&L on both.

    An order IBKR generated (`standalone`, which `cluster_orders` groups only
    with others IBKR generated) joins only the contracts it filled itself.

    An episode no order group claims is its own campaign. Not an edge case: a
    contract held from before the archive has no fills at all (this journal's
    LEAP), and it is still a position.

    `links` are pairs the reader joined by hand: a roll whose two halves were
    placed further apart than `WINDOW_S`. The handler files a link under the two
    cards' `t:` keys, so each end is the episode holding that fill part,
    wherever it is now. A pair naming a fill no episode holds (another category,
    or an order id whose fill is gone) is skipped rather than raised, because the
    row is the reader's and the page still has to render.
    """
    parent = list(range(len(episodes)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    # Each order's place in its group is kept for the events.
    place_of_order = {order: (index, at) for index, placed in enumerate(order_groups)
                      for at, order in enumerate(placed)}
    alone = set(standalone)

    # Every fill part each episode took, and the first fill under every order id:
    # what a card's key and anchor are read from (see the module docstring). By
    # the id alone, since an anchor is one, in whichever account. The two halves
    # of a fill through zero sort together, the opening half first.
    halves: dict[str, int] = {}
    for episode in episodes:
        for tid in episode.fill_parts:
            halves[tid] = halves.get(tid, 0) + 1
    held: list[list[tuple[tuple[Any, ...], OrderId, str]]] = []
    first: dict[str, tuple[tuple[Any, ...], int]] = {}
    holder: dict[str, int] = {}
    # Each account's orders are independent. A broker-generated order is a
    # unit of its own, even where several expirations share a timestamp.
    grouped: dict[tuple[int, str] | OrderId, list[GroupFill]] = {}
    for i, episode in enumerate(episodes):
        mine = []
        for tid, part in episode.fill_parts.items():
            order = order_of_trade.get(tid)
            if order is None:
                continue
            closing = halves[tid] > 1 and ibkr.closes(part.open_close)
            name = fill_key(tid, closing=closing)
            when = (*taken_first(part.date_time, tid), closing)
            mine.append((when, order, name))
            holder[name] = i
            if (place := place_of_order.get(order)) is not None:
                unit = order if order in alone else (place[0], episode.account_id)
                grouped.setdefault(unit, []).append((i, order, name, part.open_close))
            if order.order_id not in first or when < first[order.order_id][0]:
                first[order.order_id] = (when, i)
        held.append(mine)

    saved = set(splits)
    saved_by_close: dict[str, set[str]] = {}
    for a, b in saved:
        saved_by_close.setdefault(a, set()).add(b)
    split_open_orders: set[OrderId] = set()
    inferred: dict[int, dict[frozenset[OrderId], tuple[str, str]]] = {}
    for fills in grouped.values():
        touched = [i for i, *_ in fills]
        if len({episodes[i].conid for i in touched}) < 2:
            continue  # A reversal of the same contract is already two positions.
        sides = _roll_sides(fills)
        if sides:
            closed, opened = sides
            closed_keys = {key for _, _, key, _ in closed}
            opened_keys = {key for _, _, key, _ in opened}
            if any(not opened_keys.isdisjoint(saved_by_close.get(a, ())) for a in closed_keys):
                # Either side can be a spread. Keep both events distinct even
                # if a later trade connects their campaigns elsewhere.
                for side in sides:
                    for i, _, _, _ in side:
                        union(side[0][0], i)
                split_open_orders.update(order for _, order, _, _ in opened)
                continue
            closing_contracts = {episodes[i].conid for i, _, _, _ in closed}
            opening_contracts = {episodes[i].conid for i, _, _, _ in opened}
            if closing_contracts - opening_contracts and opening_contracts - closing_contracts:
                pair = (min(closed_keys), min(opened_keys))
                orders = frozenset(order for _, order, _, _ in fills)
                inferred.setdefault(touched[0], {})[orders] = pair
        for i in touched:
            union(touched[0], i)

    applied: list[tuple[int, tuple[str, str]]] = []
    for a, b in links:
        ia, ib = holder.get(a), holder.get(b)
        if ia is not None and ib is not None:
            union(ia, ib)
            applied.append((ia, (a, b)))

    members = _members(find, len(episodes))
    splits_of_root: dict[int, set[tuple[str, str]]] = {}
    for pair in saved:
        for end in pair:
            if end in holder:
                splits_of_root.setdefault(find(holder[end]), set()).add(pair)
    links_of_root: dict[int, list[tuple[str, str]]] = {}
    for i, pair in applied:
        links_of_root.setdefault(find(i), []).append(pair)

    def filed(idxs: list[int]) -> tuple[str | None, JournalKey | None]:
        """A card's anchor and key: see the module docstring."""
        own = [(when, name, i, order) for i in idxs for when, order, name in held[i]]
        if not own:
            return None, None
        _when, name, i, _order = min(own)
        key = JournalKey(episodes[i].account_id, name)
        lowest = _lowest({order.order_id for *_rest, order in own})
        plain = lowest is not None and find(first[lowest][1]) == find(i)
        return (lowest if plain else key.filed), key

    out: list[Campaign] = []
    for root in sorted(members):
        idxs = members[root]
        eps = [episodes[i] for i in idxs]
        placed: dict[tuple[int, bool], list[tuple[int, OrderId]]] = {}
        for order in {order for i in idxs for _, order, _ in held[i]}:
            if (place := place_of_order.get(order)) is not None:
                group = (place[0], order in split_open_orders)
                placed.setdefault(group, []).append((place[1], order))
        anchor, filed_as = filed(idxs)
        out.append(Campaign(
            episodes=tuple(eps),
            events=tuple(tuple(order for _at, order in sorted(placed[group]))
                         for group in sorted(placed)),
            anchor=anchor,
            key=filed_as,
            parts={name: when for i in idxs for when, _o, name in held[i]},
            links=tuple(sorted(links_of_root.get(root, ()))),
            inferred_rolls={orders: pair for i in idxs
                            for orders, pair in inferred.get(i, {}).items()},
            splits=tuple(sorted(splits_of_root.get(root, ()))),
        ))
    return out


def _members(find: Callable[[int], int], count: int) -> dict[int, list[int]]:
    """Positions in `link`'s sequence by the root `find` puts them under, each
    list ascending."""
    members: dict[int, list[int]] = {}
    for i in range(count):
        members.setdefault(find(i), []).append(i)
    return members


Named = tuple[Campaign, tuple[Any, ...]]


def named(cards: Iterable[Campaign]) -> Callable[[str], Named | None]:
    """The card a stored key names (`fills.JournalKey.filed`), the one holding
    that fill part, and when the fill was taken; None for no card.

    The time is how a card two rows reach picks between them
    (`cards.journal_shown`): a fill joining the card later, however early,
    moves neither row's fill, so it does not change which one the card shows.
    """
    by_part: dict[str, Named] = {}
    for card in cards:
        by_part.update((at, (card, when)) for at, when in card.parts.items())
    return by_part.get


def _lowest(order_ids: Iterable[str]) -> str | None:
    """The lowest order id (`fills.id_order`), or None for none (`Campaign.anchor`)."""
    return min(order_ids, key=id_order, default=None)


def open_by_underlying(campaigns: Sequence[Campaign]) -> dict[str, list[Episode]]:
    """The open positions by the name they are written on, the names nearest expiry
    first and each name's contracts in symbol order.

    What the header's dateline says the journal is carrying and what the Watchlist
    marks held. Read off the campaigns the Trades tab draws its open rows from, so
    a position opened since the newest statement is named the day its fill lands,
    and one closed since is not, which the statement's position snapshot cannot do.
    The soonest expiry leads because that position needs a decision first.
    """
    held: dict[str, list[Episode]] = {}
    for campaign in campaigns:
        for episode in campaign.episodes:
            if not episode.is_closed:
                held.setdefault(underlying(episode.underlying_symbol, episode.symbol),
                                []).append(episode)

    def soonest(name: str) -> tuple[str, str]:
        return min(e.expiry or "" for e in held[name]) or "9", name

    return {name: sorted(held[name], key=lambda e: e.symbol)
            for name in sorted(held, key=soonest)}


def position_count(
    campaigns: Sequence[Campaign],
    *,
    in_scope: Callable[[Episode], bool],
) -> int:
    """How many POSITIONS the open episodes of `campaigns` form.

    An episode is per CONTRACT, so a strangle is two of them: a count of open
    episodes counts contracts, where the Trades tab draws the position as one
    card.

    `in_scope` filters the episodes a trade-type scope excludes.
    """
    return sum(
        any(not episode.is_closed and in_scope(episode)
            for episode in campaign.episodes)
        for campaign in campaigns)
