"""Naming the shape a position's orders form, and drawing its card.

The window groups orders into the decisions they were placed as
(`campaigns.cluster_orders`), once, and each card's events are its own orders
in those groups (`campaigns.Campaign.events`). What lives here is naming the
shape each event's legs form, and drawing the cards and the Calendar's list
from the campaigns.

What an event did is decided apart from its shape, once (`kind`): legs that
close one contract and open another are a roll (one leg closes an expiry,
another opens the next), which is a statement about the *fills*: the lineage is
`campaigns.link`'s, which joins the episode a roll ends to the one it starts.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from typing import Any, Literal, NotRequired, TypedDict

from optjournal import campaigns, ibkr, journal
from optjournal.cards import Shown
from optjournal.clock import epoch_et
from optjournal.fills import (
    OrderId,
    Position,
    booked_on,
    fill_of,
    order_of,
    taken_first,
    underlying,
)
from optjournal.history import Episode, days_held, win_rate
from optjournal.journal import EntryData
from optjournal.money import FillMoney, Money, MoneyData, fill_money, payload_of
from optjournal.stored import (
    Fill,
    Order,
    OrderData,
    OrderLeg,
    ProvisionalSays,
    Snapshot,
    order_data,
    position_of,
    provisional,
)


def _underlying(order: Order) -> str | None:
    """The order's single underlying (`fills.underlying`), or None when it has none
    or several."""
    names = {underlying(leg.underlying_symbol, leg.symbol) for leg in order.legs} - {""}
    return names.pop() if len(names) == 1 else None


#: What an event did: opened a position, closed one, or both at once, a roll.
Kind = Literal["open", "close", "roll"]

#: How a Trades card stands: still open, or decided (`Card.is_decided`).
LifecycleStatus = Literal["open", "closed"]


def kind(legs: Sequence[OrderLeg]) -> Kind:
    """What the legs did, read from their open/close markers: a roll where some
    contract closed that the event did not open and another opened that it did not
    close, else a close where any closed."""
    closing = {leg.conid for leg in legs if ibkr.closes(leg.open_close)}
    opening = {leg.conid for leg in legs if not ibkr.closes(leg.open_close)}
    return ("roll" if closing - opening and opening - closing
            else "close" if closing else "open")


def classify(legs: Sequence[OrderLeg]) -> str:
    """Name the shape the combined legs form, whatever they did (`kind`).

    Derived, not assumed: the same rules apply whether the legs arrived as
    one combo order or as several single-leg orders grouped by time. Named over
    the contracts they hold, a leg each, so one contract filled through several
    orders (a scale-in, a resubmit after a partial fill) is one leg of the shape,
    read off its first.
    """
    first: dict[str | None, OrderLeg] = {}
    for leg in legs:
        first.setdefault(leg.conid, leg)
    legs = list(first.values())
    if len(legs) == 1:
        # Named from the leg itself, like every other shape here -- IBKR
        # sends no strategy field to read (verified against the raw
        # statements: origOrderID/origTradeID/relatedTradeID/
        # volatilityOrderLink are all empty on option trades, and no
        # combo/strategy vocabulary exists anywhere in a statement).
        # Direction is the POSITION'S, not the fill's: a BUY that closes
        # closes a short, so the buyback of a short put is a "Short put",
        # never a "Long put". A leg without a right (a stock leg in the
        # equities view) or without an open/close marker keeps the generic
        # name rather than guessing a direction; whether it closed is its
        # kind, known from open_close alone.
        leg = legs[0]
        right = {"P": "put", "C": "call"}.get(leg.put_call or "")
        side = leg.buy_sell or ""
        marker = leg.open_close
        if right is None or side not in ("BUY", "SELL") or not (
                ibkr.closes(marker) or ibkr.opens(marker)):
            return "Single leg"
        opened_long = (side == "BUY") != ibkr.closes(marker)
        return f"{'Long' if opened_long else 'Short'} {right}"

    rights = {leg.put_call or "" for leg in legs}
    strikes = {leg.strike for leg in legs}
    expiries = {leg.expiry for leg in legs}
    sides = {leg.buy_sell or "" for leg in legs}

    if len(legs) == 2:
        if rights == {"P", "C"} and len(sides) == 1 and len(expiries) == 1:
            return "Straddle" if len(strikes) == 1 else "Strangle"
        if len(rights) == 1 and len(expiries) == 1 and len(strikes) == 2:
            name = "Put" if rights == {"P"} else "Call"
            return f"{name} vertical"
        if len(rights) == 1 and len(expiries) == 2:
            spread = "calendar" if len(strikes) == 1 else "diagonal"
            name = "Put" if rights == {"P"} else "Call"
            return f"{name} {spread}"
    if len(legs) == 4 and rights == {"P", "C"}:
        return "Iron butterfly" if len(strikes) == 3 else "Iron condor"
    return f"{len(legs)}-leg combo"


@dataclass(frozen=True, slots=True)
class Event:
    """Orders one position placed together (`campaigns.Campaign.events`), as the
    position took them, the shape their legs form and what they did."""

    shape: str
    kind: Kind
    orders: tuple[Order, ...]

    @property
    def label(self) -> str:
        """The event as a reader is told it: a roll as one, a close as the shape
        it closed."""
        if self.kind == "roll":
            return "Roll"
        return f"{self.shape} close" if self.kind == "close" else self.shape

    @property
    def legs(self) -> list[OrderLeg]:
        return [leg for order in self.orders for leg in order.legs]

    @property
    def underlying(self) -> str | None:
        """What it is written on, read off the first order: the window joins
        orders on one underlying only (`campaigns.cluster_orders`). An order whose
        legs are written on several reads as its `underlyings`, which lists them."""
        return _underlying(self.orders[0]) or self.orders[0].underlyings

    @property
    def first_fill_at(self) -> str:
        return min(order.first_fill_at or "" for order in self.orders)

    @property
    def money(self) -> FillMoney:
        """Charged from the legs, not summed from the orders' figures
        (`money.fill_money` says why)."""
        return fill_money(self.legs)

    @property
    def realized_pnl(self) -> Money | None:
        """What IBKR booked on its fills, or None for an opening, which realises
        nothing: "realised 0.00" beside an opening credit reads as a trade that
        made nothing rather than one that has not finished."""
        return None if self.kind == "open" else self.money.realized_pnl

    @property
    def return_pct(self) -> float | None:
        """What its closes booked, as a percentage of what the contracts they
        closed were opened for (`_closed_return`); None for an opening."""
        return None if self.kind == "open" else _closed_return(self.legs)


def _closed_return(legs: Sequence[OrderLeg]) -> float | None:
    """What closing `legs` booked, as a percentage of what the contracts they
    closed were opened for, or None where they close nothing or state no P&L.

    The opening amount is read back off IBKR's own figures rather than matched
    to an earlier fill: a close's realised P&L is its proceeds, less its
    commission, plus what the lots it closed were opened for, net of their own
    commission. So it is exact for IBKR's FIFO lots, a partial close and a
    contract opened before the archive began included. As charged when every
    figure is in one currency; IBKR's base translation otherwise.
    """
    closing = [leg for leg in legs if ibkr.closes(leg.open_close)
               and leg.realized_pnl is not None and leg.proceeds is not None]
    if not closing:
        return None

    def parts(leg: OrderLeg) -> list[Money]:
        return [m for m in (leg.realized_pnl, leg.proceeds, leg.commission) if m is not None]

    currencies = {m.currency for leg in closing for m in parts(leg)}
    native = len(currencies) == 1 and None not in currencies

    def amount(m: Money | None) -> float:
        return 0.0 if m is None else (m.native or 0.0) if native else m.base

    pnl = sum(amount(leg.realized_pnl) for leg in closing)
    opened = sum(amount(leg.realized_pnl) - amount(leg.proceeds) + amount(leg.commission)
                 for leg in closing)
    return None if abs(opened) < 0.005 else 100 * pnl / abs(opened)


def _cash(leg: OrderLeg) -> tuple[Money | None, Money | None]:
    """What a leg moved in cash: its proceeds, and its commission as money paid out."""
    cost = leg.commission
    return leg.proceeds, None if cost is None else Money(
        base=-cost.base, native=None if cost.native is None else -cost.native,
        currency=cost.currency)


def _read(figures: Iterable[Money | None]) -> float:
    """What `figures` add up to on the reading a return divides by: as charged
    where one currency states every one, IBKR's base translation where they mix
    (`Card.return_pct`). So the sign of a USD premium is the dollars', whatever
    rates the days it was taken in converted it at."""
    held = [figure for figure in figures if figure is not None]
    currencies = {figure.currency for figure in held}
    if len(currencies) == 1 and None not in currencies:
        return sum(figure.native or 0.0 for figure in held)
    return sum(figure.base for figure in held)


def _event(orders: Sequence[Order]) -> Event:
    legs = [leg for order in orders for leg in order.legs]
    return Event(classify(legs), kind(legs), tuple(orders))


class CollateralData(TypedDict):
    """Opening collateral recorded by the trader, and the amount at that opening."""

    label: str
    kind: str
    selected: bool
    quantity: float
    currency: str
    share_conid: str | None
    unavailable: str | None


@dataclass(frozen=True, slots=True)
class Card:
    """One position's card: its campaign, the events it draws, and the state of
    the episodes a trade type keeps of it (`position_groups`)."""

    campaign: campaigns.Campaign
    #: The episodes of its campaign a trade type keeps (`position_groups`), every
    #: one where it keeps them all: what its events, dates and positions read.
    episodes: tuple[Episode, ...]
    #: Its campaign's anchor (`campaigns.Campaign.anchor`), which every card has:
    #: a campaign with no fill of its own has no event either.
    anchor: str
    #: Oldest first, so the first opened it.
    events: tuple[Event, ...]
    is_decided: bool
    #: When its first kept episode opened, None when that was before the archive
    #: began, as the episode's own is (`history.Episode.opened_at`).
    opened_at: str | None
    #: When the last kept episode closed; None while undecided.
    closed_at: str | None
    #: See `_unrealized`. None on a decided card.
    unrealized: Money | None
    #: The report date of the statement `unrealized` is marked at, the oldest of
    #: its rows' where they differ; None whenever `unrealized` is.
    marked_on: str | None = None
    collateral: CollateralData | None = None

    @property
    def strategy(self) -> str:
        if self.collateral and self.collateral["selected"]:
            return self.collateral["label"]
        return self.opening.shape

    @property
    def opening(self) -> Event:
        """The event it opened with, or for a position opened before the archive
        began, its first on record. Its shape names the position; later events
        (closes, rolls) are its history, not its identity."""
        return self.events[0]

    @property
    def legs(self) -> list[OrderLeg]:
        return [leg for event in self.events for leg in event.legs]

    @property
    def rolls(self) -> int:
        """How many times the position was rolled: its roll events, and each hand
        link, which is a roll placed too far apart for the window to read as one
        (`campaigns.Campaign.links`)."""
        return (sum(event.kind == "roll" for event in self.events)
                + len(self.campaign.links))

    @property
    def money(self) -> FillMoney:
        """Charged from the same leaf rows again, through every event's orders."""
        return fill_money(self.legs)

    @property
    def realized_pnl(self) -> Money | None:
        """What IBKR booked on its fills, or None while no leg has closed anything."""
        if not any(ibkr.closes(leg.open_close) for leg in self.legs):
            return None
        return self.money.realized_pnl

    @property
    def premium(self) -> Money | None:
        """The net credit it took in, or the net debit it paid: its openings'
        cash plus each roll's whole cash, the buyback with the new sale. So a
        roll adds only what it netted, and the credit that paid for its buyback
        is not counted as premium twice. Positive for a credit, negative for a
        debit; net of the commission those fills paid, as the P&L is, so a
        position opened and closed once returns on its row what its close returns
        (`_closed_return`).

        None when its opening fill is not on record (a position opened before the
        archive began), or when the rolls netted it to nothing or past zero against
        its opening, read as the return divides it (`_read`): then no credit, or no
        debit, is left to measure against. A fill that went through zero needs no
        exception, since a card's legs carry only their own half of it
        (`position_groups`).
        """
        if self.opened_at is None:
            return None
        cash = [figure for event in self.events if event.kind != "close"
                for leg in event.legs for figure in _cash(leg)]
        net = Money.charged(cash)
        left = _read(cash)
        # Under half a cent is nothing: cent amounts that net to zero rarely add
        # to 0.0 as floats.
        if not cash or abs(left) < 0.005 or left * _read(
                figure for leg in self.opening.legs for figure in _cash(leg)) <= 0:
            return None
        return net

    @property
    def return_pct(self) -> float | None:
        """Its P&L as a percentage of its premium (`premium`). On a decided card,
        what it realised. On an open one, what it has made so far: what its
        closes and rolls realised plus the mark on what it still holds
        (`unrealized`, as of `marked_on`), so a roll's booked gain is not read
        apart from the loss on the contract it sold in its place.

        As charged when the P&L and the premium are both in the one currency, so
        a USD trade's return does not move with the EUR rate; IBKR's base
        translation otherwise. None where either is not stated (an open card the
        newest statement holds no mark for, or one traded since that statement:
        its mark still holds what a close since then took, which the realised P&L
        counts too), or the premium nets to nothing (a zero-cost spread has no
        base to measure against).
        """
        premium = self.premium
        if self.is_decided:
            pnl = self.realized_pnl
        elif self.unrealized is None or self.marked_on is None or any(
                leg.last_trade_date > self.marked_on for leg in self.legs):
            pnl = None
        else:
            pnl = Money.summed([self.realized_pnl or Money.restated(0.0), self.unrealized])
        if pnl is None or premium is None:
            return None
        if pnl.native is not None and premium.native and pnl.currency == premium.currency:
            return 100 * pnl.native / abs(premium.native)
        if abs(premium.base) < 0.005:
            return None
        return 100 * pnl.base / abs(premium.base)

    @property
    def fill_ids(self) -> set[str]:
        """The trade ids of the fills its legs are made of: those its kept episodes
        took, every one of which its events draw (`position_groups`)."""
        return {part.trade_id for episode in self.episodes
                for part in episode.fill_parts.values()}


def _share(order: Order, took: Mapping[str | None, Sequence[Fill]]) -> Order:
    """`order` as one position took it: the legs it took fills of, each as those
    fills make it (`stored.OrderLeg.over`), so its count, its first fill and its
    figures are its own. The whole order where only one position took it."""
    legs = tuple(leg.over(took[leg.conid]) for leg in order.legs if leg.conid in took)
    times = [leg.first_fill_at for leg in legs if leg.first_fill_at]
    ends = [leg.last_fill_at for leg in legs if leg.last_fill_at]
    return replace(order, legs=legs, fills=sum(leg.fills for leg in legs),
                   first_fill_at=min(times, default=order.first_fill_at),
                   last_fill_at=max(ends, default=order.last_fill_at))


def _by_day(order: Order, of_leg: Mapping[tuple[OrderId, str | None], Sequence[Fill]]) -> Order:
    """`order`, each leg a row per trade date: the fills of it in `of_leg` booked
    on that day (`fills.booked_on`), as the day's cell books their money."""
    legs: list[OrderLeg] = []
    for leg in order.legs:
        days: dict[str | None, list[Fill]] = {}
        for fill in of_leg.get((order.key, leg.conid), ()):
            days.setdefault(booked_on(fill.trade_date, fill.date_time), []).append(fill)
        legs.extend(leg.over(days[day]) for day in sorted(days, key=str))
    return replace(order, legs=tuple(legs))


def _listed(order: Order, of_leg: Mapping[tuple[OrderId, str | None], Sequence[Fill]]) -> Order:
    """`order` with the legs it holds fills of in `of_leg`, each over those fills."""
    return replace(order, legs=tuple(leg.over(of_leg[order.key, leg.conid])
                                     for leg in order.legs if (order.key, leg.conid) in of_leg))


def calendar_events(
    campaign_list: Sequence[campaigns.Campaign],
    orders: Sequence[Order],
    fills: Sequence[Fill],
) -> list[Event]:
    """The events the Calendar's day detail lists, newest first.

    The Trades cards' events, with two differences, both because the day detail
    lists the day's executions. An order two positions divided is listed once
    and whole, in the card that took its first execution, since a reversal is
    one execution; it is taken by both, so the tie goes to the position it
    closed. And each leg is listed as a row per trade date (`_by_day`), from
    `fills`, the ones the view keeps as it keeps them (`scope.Scope.read`), so a day
    lists the fills its cell counts: an order holding none is not listed. Each
    event is named from the legs it lists, as a card's is from those it draws, so
    under a trade type the leg a roll kept is named for what it did.
    """
    by_id = {order.key: order for order in orders}
    of_leg: dict[tuple[OrderId, str | None], list[Fill]] = {}
    for fill in fills:
        of_leg.setdefault((order_of(fill.account_id, fill.ib_order_id, fill.trade_id),
                           fill.conid), []).append(fill)
    kept = {order for order, _ in of_leg}
    first: dict[OrderId, tuple[tuple[Any, ...], int]] = {}
    for index, camp in enumerate(campaign_list):
        for order, by_contract in campaigns.took(camp.episodes).items():
            when = (min((*taken_first(part.date_time, part.trade_id),
                         not ibkr.closes(part.open_close))
                        for parts in by_contract.values() for part in parts), index)
            if order not in first or when < first[order]:
                first[order] = when
    out = [replace(_event([_listed(order, of_leg) for order in listed]),
                   orders=tuple(_by_day(order, of_leg) for order in listed))
           for index, camp in enumerate(campaign_list) for group in camp.events
           if (listed := [by_id[order] for order in group
                          if first[order][1] == index and order in kept])]
    out.sort(key=lambda event: event.first_fill_at, reverse=True)
    return out


def position_groups(
    campaign_list: Sequence[campaigns.Campaign],
    orders: Sequence[Order],
    *,
    marks: Mapping[Position, Snapshot],
    in_scope: Callable[[Episode], bool] | None = None,
) -> list[Card]:
    """Each campaign's card, newest first.

    An opened-then-closed single leg is one position, not two trades:
    `history.py` walks each position from flat to flat, so the open and the
    close share an episode.

    The union itself is `campaigns.link`'s, handed in rather than recomputed, so
    this card and the open-position count read the same positions.

    Each event is the card's own orders in one of the window's groups, each as
    its position took it (`_share`): an order whose fills ended one position and
    began the next is drawn in both cards, each with its own share, so every
    fill's quantity and money is drawn once across the cards. Each order's
    `fills` counts every execution its card draws, so a split `C;O` one counts in
    both of its cards: no total adds cards' fills up, and the ones that count
    executions across cards (the Dashboard's, the Calendar's) count each once.

    Realised P&L is what IBKR booked on the card's fills, the money rule in
    `stats.py`, so a partial close or a roll's closed leg shows on the open card
    the day the Calendar books it, and on the event that holds the fill (each
    event's own `realized_pnl`).

    Unrealised P&L is the newest statement's on each position still held: `marks`
    maps a `Position` to its row there. See `_unrealized` for why it is all or
    nothing.

    `in_scope` is what a trade type keeps of each episode (`scope.Scope`): a
    card's status, positions and unrealised read only the episodes it keeps, as
    the open count does, its events only their fills, so an order whose legs the
    type keeps one of is drawn with that leg alone, and a card keeping none is
    not drawn.
    """
    by_id = {order.key: order for order in orders}
    out: list[Card] = []
    for camp in campaign_list:
        eps = tuple(e for e in camp.episodes if in_scope is None or in_scope(e))
        took = campaigns.took(eps)
        events = sorted(
            (_event([_share(by_id[order], took[order]) for order in shown])
             for group in camp.events if (shown := [order for order in group if order in took])),
            key=lambda event: event.first_fill_at)
        if not events or camp.anchor is None:
            continue
        decided = all(e.is_closed for e in eps)
        held = tuple(e.position for e in eps if not e.is_closed)
        out.append(Card(
            campaign=camp,
            episodes=eps,
            anchor=camp.anchor,
            events=tuple(events),
            is_decided=decided,
            opened_at=None if (first := campaigns.first_opened(eps)) is None
            else first.opened_at,
            closed_at=max((e.closed_at for e in eps if e.closed_at),
                          default=None) if decided else None,
            unrealized=(uz := None if decided else _unrealized(held, marks)),
            marked_on=None if uz is None else min(marks[p].report_date for p in held),
        ))
    out.sort(key=lambda card: card.opening.first_fill_at, reverse=True)
    return out


def fill_shapes(cards: Sequence[Card]) -> dict[str, str]:
    """The shape each closing fill's card was opened as, by trade id.

    What `stats.strategy_ranking` ranks under. A fill through zero (`C;O`) is in
    two cards, and its P&L is the closing half's, so it takes the shape of the
    card it closed.
    """
    return {trade_id: card.strategy for card in cards
            for episode in card.campaign.episodes
            for trade_id, part in episode.fill_parts.items() if ibkr.closes(part.open_close)}


def _unrealized(held: Sequence[Position], marks: Mapping[Position, Snapshot]) -> Money | None:
    """The summed mark on the contracts still held, or None unless each has one.

    All or nothing because a position opened since the newest statement has no
    row in it: summing the legs that do have one would print a partial figure as
    the position's, and a position with no row at all would read as flat, €0.00,
    when the journal simply has no price for it yet.
    """
    known = [row.unrealized for row in map(marks.get, held)
             if row is not None and row.unrealized is not None]
    if not held or len(known) < len(held):
        return None
    return Money.charged(known)


class EventData(TypedDict):
    """One event of a card, or of the Calendar's list (`event_data`)."""

    label: str
    kind: Kind
    shape: str
    order_ids: list[str]
    split_pair: NotRequired[list[str]]
    first_fill_at: str
    realized_pnl: MoneyData | None
    pnl_estimated: bool
    return_pct: float | None
    orders: list[OrderData]


class LifecycleData(TypedDict):
    """One Trades card (`lifecycle_data`)."""

    underlying: str | None
    dispositions: list[str]
    leaps: bool
    collateral: CollateralData | None
    label: str
    status: LifecycleStatus
    opened_at: str | None
    closed_at: str | None
    holding_days: int | None
    anchor: str
    filed: str | None
    links: list[list[str]]
    splits: list[list[str]]
    link_candidates: list[str]
    rolls: int
    realized_pnl: MoneyData | None
    pnl_estimated: bool
    return_pct: float | None
    unrealized: MoneyData | None
    marked_on: str | None
    events: list[EventData]


def event_data(event: Event) -> EventData:
    """One event of a card, or of the Calendar's list (`strategies.Event`)."""
    money = event.money
    return {
        "label": event.label,
        # What it did, decided once, so no reader parses it out of the label.
        "kind": event.kind,
        "shape": event.shape,
        "order_ids": [order.ib_order_id for order in event.orders
                      if order.ib_order_id is not None],
        "first_fill_at": event.first_fill_at,
        "realized_pnl": payload_of(event.realized_pnl),
        # Whether `realized_pnl` holds a close the journal priced from the fills,
        # which the next statement replaces with IBKR's.
        "pnl_estimated": money.realized_pnl.estimated,
        # What its closes booked over what the contracts they closed were opened
        # for, in percent (`Event.return_pct`); null for an opening.
        "return_pct": event.return_pct,
        "orders": [order_data(order) for order in event.orders],
    }


def lifecycle_data(card: Card, candidates: Mapping[str, list[str]], *,
                   today: date) -> LifecycleData:
    """One Trades card (`strategies.Card`), with the cards it may be linked with
    (`cards.link_candidates`), and the days it was held, to `today` while open."""
    camp, opening = card.campaign, card.opening
    return {
        "underlying": opening.underlying,
        "dispositions": sorted({d for ep in card.episodes for code in ep.notes
                                if (d := ibkr.NOTE_CODES.get(code)) and ep.close_fills}),
        # Long-dated when acquired, independent of how long the position was held.
        "leaps": any((days_held(ep.opened_at, ep.expiry) or 0) > 365 for ep in card.episodes),
        "label": card.strategy,
        "collateral": card.collateral,
        "status": "closed" if card.is_decided else "open",
        "opened_at": card.opened_at,
        "closed_at": card.closed_at,
        "holding_days": days_held(card.opened_at,
                                  card.closed_at if card.is_decided else today.isoformat()),
        # The handle the journal entry, the replay and the Trades row find this
        # card by (`campaigns.Campaign.anchor`).
        "anchor": card.anchor,
        # What a hand link names this card by, its key's fill: a link is
        # stored as its two cards' pair, and named by it to undo it as well.
        "filed": camp.key.filed if camp.key else None,
        # Hand-made links that built this card, so the page can offer to undo
        # exactly those and nothing the window decided.
        "links": [list(pair) for pair in camp.links],
        "splits": [list(pair) for pair in camp.splits],
        # The anchors of the cards a link from this one would be accepted with.
        "link_candidates": candidates.get(card.anchor, []),
        # How many times it was rolled, so the Trades row says so without the
        # card being opened (`Card.rolls`).
        "rolls": card.rolls,
        "realized_pnl": payload_of(card.realized_pnl),
        "pnl_estimated": card.money.realized_pnl.estimated,
        # P&L over the net credit, in percent (`Card.return_pct`): realised on a
        # closed card, realised plus the mark so far on an open one.
        "return_pct": card.return_pct,
        "unrealized": payload_of(card.unrealized),
        "marked_on": card.marked_on,
        "events": [_trade_event(event, camp) for event in card.events],
    }


def _trade_event(event: Event, camp: campaigns.Campaign) -> EventData:
    data = event_data(event)
    if event.kind == "roll":
        pair = camp.inferred_rolls.get(frozenset(order.key for order in event.orders))
        if pair:
            data["split_pair"] = list(pair)
    return data


class Tally(TypedDict):
    """A count of closed cards and what they booked (`journal_review`)."""

    count: int
    win_rate: float | None
    pnl: float


class TriggerTally(Tally):
    label: str


class PlanTallies(TypedDict):
    held: Tally
    broken: Tally
    unreviewed: Tally


class JournalReview(TypedDict):
    """What the write-ups say, counted (`journal_review`)."""

    closed: int
    written: int
    planned: int
    reviewed: int
    next_anchor: str | None
    adherence: dict[str, dict[str, int]]
    plan: PlanTallies
    breaks: str
    holds: str
    triggers: list[TriggerTally]
    untriggered: Tally
    #: Over the closed cards' fills.
    same_session: ProvisionalSays | None


def journal_review(conn: sqlite3.Connection, cards: Sequence[Card],
                   entries: Mapping[str, EntryData], *, today: date) -> JournalReview:
    """What the write-ups say, counted: the reason the journal exists.

    `journal.TRIGGERS` is a fixed list so "how often do I close on a time stop"
    can be answered, and `followed_*` has three answers so the adherence count
    is honest. This is the count. Over CLOSED cards only, because a review is
    written at the close and an open position has no outcome to set a plan
    against.

    A plan HELD when neither half was answered `no` and at least one was
    answered `yes`; BROKEN when either was `no`. Everything else is unreviewed,
    which is not the same as held: counting silence as discipline is the error
    the three-valued answer was built to avoid.

    Read from the cards the Trades tab draws rather than the database, so the
    review is the same reading of the same cards, trade-type scope included. The
    provisional sentence is `stored.provisional` over the closed cards' fills.
    """
    closed = [card for card in cards if card.is_decided]

    def pnl(card: Card) -> float:
        return card.realized_pnl.base if card.realized_pnl else 0.0

    def tally(group: list[Card]) -> Tally:
        values = [pnl(card) for card in group]
        wins, losses = sum(v > 0 for v in values), sum(v < 0 for v in values)
        return {"count": len(group), "win_rate": win_rate(wins, losses), "pnl": sum(values)}

    written, planned, reviewed = [], [], []
    remaining: list[Card] = []
    held, broken, unreviewed = [], [], []
    by_trigger: dict[str, list[Card]] = {}
    answers: dict[str, Counter[str]] = {"target": Counter(), "invalidation": Counter()}
    # Each row is read once: `entries` holds the one row each card shows, and
    # a card's anchor is unique (`cards.journal_shown`).
    for lc in closed:
        je = entries.get(lc.anchor)
        target = invalid = trigger = None
        if je is not None:
            if je["written"]:
                written.append(lc)
            if je["plan_target"] or je["plan_invalidation"]:
                planned.append(lc)
            target, invalid = je["followed_target"], je["followed_invalidation"]
            trigger = je["exit_trigger"]
        for half, answer in (("target", target), ("invalidation", invalid)):
            if answer:
                answers[half][answer] += 1
        if target or invalid or trigger:
            reviewed.append(lc)
        else:
            remaining.append(lc)
        if journal.BREAKS in (target, invalid):
            broken.append(lc)
        elif journal.HOLDS in (target, invalid):
            held.append(lc)
        else:
            unreviewed.append(lc)
        by_trigger.setdefault(trigger or "", []).append(lc)
    newest = max(remaining, key=lambda card: (card.closed_at or "", card.anchor), default=None)
    return {
        "closed": len(closed),
        "written": len(written),
        "planned": len(planned),
        "reviewed": len(reviewed),
        "next_anchor": newest.anchor if newest else None,
        "adherence": {half: {a: answers[half][a] for a in journal.ADHERENCE}
                      for half in answers},
        "plan": {"held": tally(held), "broken": tally(broken),
                 "unreviewed": tally(unreviewed)},
        # The answers the rule above reads, by their labels, for the sentence that
        # states it.
        "breaks": journal.ADHERENCE[journal.BREAKS],
        "holds": journal.ADHERENCE[journal.HOLDS],
        # In `TRIGGERS` order, and only the ones used: an empty row per unused
        # trigger is a table of zeroes that hides the two that matter.
        "triggers": [
            {"label": trigger.label, **tally(by_trigger[key])}
            for key, trigger in journal.TRIGGERS.items() if key in by_trigger
        ],
        # The rest, so the trigger rows and this one add up to `closed`.
        "untriggered": tally(by_trigger.get("", [])),
        "same_session": provisional(conn, today=today,
                                    ids={i for card in closed for i in card.fill_ids})["says"],
    }


class OrphanLink(TypedDict):
    """A hand link no card holds, with the fills its ends name."""

    pair: list[str]
    fills: list[str | None]


class FieldData(TypedDict):
    """One field of the write-up form (`journal.Field`)."""

    name: str
    at: Literal["entry", "close"]
    label: str
    kind: Literal["text", "choice", "trigger"]
    hint: str


class TriggerData(TypedDict):
    key: str
    label: str
    tap: str


class AnswerData(TypedDict):
    key: str
    label: str


class LegObservation(TypedDict):
    fill: str
    conid: str | None
    symbol: str
    put_call: str
    action: ibkr.Action | None
    delta: float | None
    observed_at: str | None


class RollReason(TypedDict):
    fill: str
    reason: str | None


class JournalEvent(TypedDict):
    fill: str
    first_fill_at: str
    ts: int | None
    kind: Kind
    reason: str | None
    reasons: list[RollReason]
    legs: list[LegObservation]
    prompt_fills: NotRequired[list[str]]


def journal_events(card: Card, notes: journal.EventNotes,
                   pending: set[str] | None = None) -> list[JournalEvent]:
    """File observations under executions. A later partial fill or a regrouped
    order still displays every previously recorded observation on the leg."""
    taken = campaigns.took(card.episodes)
    by_event = [[taken[order.key][leg.conid] for order in event.orders for leg in order.legs]
                for event in card.events]
    event_of = {part.trade_id: i for i, groups in enumerate(by_event)
                for parts in groups for part in parts}
    # A hand-linked roll can span two dates. Its reason goes with the continuation.
    continuations = {max(event_of[a], event_of[b]) for left, right in card.campaign.links
                     if (a := fill_of(left)) in event_of and (b := fill_of(right)) in event_of}
    events: list[JournalEvent] = []
    for i, (event, groups) in enumerate(zip(card.events, by_event, strict=True)):
        all_parts = sorted((p for parts in groups for p in parts),
                           key=lambda p: taken_first(p.date_time, p.trade_id))
        first = all_parts[0]
        reasons: list[RollReason] = [
            {"fill": p.trade_id, "reason": reason} for p in all_parts
            if (reason := notes.reasons.get((p.account_id, p.trade_id))) is not None]
        if not reasons and (event.kind == "roll" or i in continuations):
            reasons.append({"fill": first.trade_id, "reason": None})
        legs: list[LegObservation] = []
        for leg, parts in zip(event.legs, groups, strict=True):
            if leg.put_call not in ("C", "P"):
                continue
            ordered = sorted(parts, key=lambda p: taken_first(p.date_time, p.trade_id))
            saved = [p for p in ordered if (p.account_id, p.trade_id) in notes.deltas]
            for p in saved or ordered[:1]:
                reading = notes.deltas.get((p.account_id, p.trade_id))
                legs.append({"fill": p.trade_id, "conid": leg.conid, "symbol": leg.symbol,
                             "put_call": leg.put_call, "action": ibkr.action(leg.open_close),
                             "delta": reading.delta if reading else None,
                             "observed_at": reading.observed_at if reading else None})
        events.append({"fill": first.trade_id, "first_fill_at": event.first_fill_at,
                       "ts": epoch_et(event.first_fill_at), "kind": event.kind,
                       "reason": " · ".join(r["reason"] for r in reasons if r["reason"]) or None,
                       "reasons": reasons, "legs": legs})
        if pending and event.kind != "close" and (queued := sorted({
                p.trade_id for p in all_parts if p.trade_id in pending})):
            events[-1]["prompt_fills"] = queued
    return events


class JournalData(TypedDict):
    """What the reader wrote and the vocabulary the form writes it in
    (`journal_data`)."""

    entries: dict[str, EntryData]
    events: dict[str, list[JournalEvent]]
    orphans: list[EntryData]
    orphan_links: list[OrphanLink]
    fields: list[FieldData]
    triggers: list[TriggerData]
    adherence: list[AnswerData]
    review: JournalReview


class HoldingCard(TypedDict):
    """The card a Holdings row names, and its subtotal (`holdings_data`)."""

    anchor: str
    underlying: str | None
    label: str
    opened_at: str | None
    #: Whether it still holds a position, or the fills have closed since the
    #: snapshot every one its rows are.
    held: bool
    value: MoneyData


def journal_data(conn: sqlite3.Connection, shown: Shown, *, cards: Sequence[Card],
                 today: date, prompts: bool = False) -> JournalData:
    """What the reader wrote, the vocabulary the form must write it in, and what
    the write-ups say about `cards`, the ones the Trades tab draws
    (`journal_review`).

    The form's field table and its two ENUMERATIONS travel with the entries
    rather than being re-typed in the page. The form renders `fields`, and
    `triggers` and `adherence` as their options, so a label spelled twice is a
    label that will disagree, and a VALUE spelled twice is a button whose write
    the server refuses -- with the reader's text in it. Lists, not mappings,
    because the render order is part of the answer: the triggers read from "went
    to plan" to "taken out of my hands", and a reader scanning them should meet
    them in that order.

    Entries are keyed by the anchor of the card that shows them. A card's anchor
    is unique among the current cards, in every account
    (`campaigns.Campaign.anchor`), so the page can look an entry up from a
    lifecycle card, and post a write from it, without carrying an account it
    would only be able to get wrong.

    The whole map in one payload, rather than a lookup per card. The Trades tab
    asks "has this decision been written up" for every card it draws, and a
    request each would put a network round trip inside a render loop.

    Each row shows on the one card its key names (`campaigns.named`): the card
    holding the fill a `t:` key names. A card shows one row, `orphans` are the
    rows no card shows and `orphan_links` the hand links no card holds, each
    with the fills it names (`fills.fill_of`), all as `cards.shown` decided over
    every card the Trades tab can draw, options and equities.
    """
    entries = {anchor: entry.payload() for anchor, entry in shown.entries.items()}
    notes = journal.event_notes(conn)
    pending = ({r[0] for r in conn.execute("SELECT trade_id FROM journal_prompt_fills")}
               if prompts else None)
    return {
        "entries": entries,
        "events": {card.anchor: journal_events(card, notes, pending) for card in cards},
        "orphans": [entry.payload() for entry in shown.orphans],
        "orphan_links": [{"pair": list(pair), "fills": [fill_of(end) for end in pair]}
                         for pair in shown.orphan_links],
        "fields": [{"name": f.name, "at": f.at, "label": f.label, "kind": f.kind,
                    "hint": f.hint} for f in journal.FORM],
        "triggers": [{"key": key, "label": trigger.label, "tap": trigger.tap}
                     for key, trigger in journal.TRIGGERS.items()],
        "adherence": [{"key": key, "label": label} for key, label in journal.ADHERENCE.items()],
        "review": journal_review(conn, cards, entries, today=today),
    }


def book_cards(cards: Sequence[Card], newest: Mapping[Position, Episode]) -> dict[Position, Card]:
    """The card each position's newest episode is on (`history.HistoryReport.newest`),
    of the positions `newest` names: the card a Holdings row of it is grouped under
    and opens, whether it still holds the position or fills have closed it since
    the snapshot. A position no card holds, a contract with no fill on record, is
    in none. Matched by `history.Episode.key`, so `newest` may come from another
    walk of the journal than `cards`."""
    on = {episode.key: card for card in cards for episode in card.episodes}
    return {position: on[e.key] for position, e in newest.items() if e.key in on}


def holdings_data(held: Sequence[Card], claims: Mapping[Position, Card],
                  book: Sequence[Snapshot]) -> list[HoldingCard]:
    """The card each Holdings row's key names, and its subtotal: of each of the
    home category's cards Holdings names, the open ones and those `claims` groups
    a row of `book` under (`book_cards`), the `lifecycle_data` keys a Holdings
    group reads, and what the newest statement valued the rows it groups at."""
    return [{"anchor": card.anchor, "underlying": card.opening.underlying,
             "label": card.strategy, "opened_at": card.opened_at,
             "held": not card.is_decided,
             "value": Money.charged(row.value for row in book if (
                 on := claims.get(position_of(row))) is not None and on.anchor == card.anchor
             ).payload()} for card in held]
