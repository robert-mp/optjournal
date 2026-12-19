"""Trader-designated opening collateral. Share links refer to the stock contract in the
same broker account. A cash designation records intent, not an inferred cash balance.
"""

from __future__ import annotations

import sqlite3
from bisect import bisect_left, bisect_right
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import replace

from optjournal import ibkr
from optjournal.cards import Books
from optjournal.config import Refused
from optjournal.fills import JournalKey, Position, fill_key, id_order, order_of
from optjournal.stored import orders
from optjournal.strategies import Card, CollateralData, position_groups

COVERED = "covered_call"
SECURED = "cash_secured_put"
LABELS = {COVERED: "Covered call", SECURED: "Cash-secured put"}


# Equal execution timestamps are ordered by IBKR's trade id, as in the episode walk.
Instant = tuple[str, tuple[bool, int, str]]


def _instant(stamp: str | None, day: str, trade_id: str, *, late: bool) -> Instant:
    # Where only a day is known, shares bought become available at day's end and
    # shares sold leave at its start. Option cover uses the opposite convention.
    at = (stamp or day).replace("T", " ")
    if len(at) == 10:
        at += " 23:59:59.999999" if late else " 00:00:00"
    return at, id_order(trade_id)


class Shares:
    """Historic daily statement balances, advanced to an execution by stock fills."""

    def __init__(self, conn: sqlite3.Connection):
        self.symbols: dict[tuple[str, str, str], set[str]] = defaultdict(set)
        self.balances: dict[tuple[Position, str], float] = {}
        self.fills: dict[Position, list[tuple[Instant, float]]] = defaultdict(list)
        days: dict[str, set[str]] = defaultdict(set)
        for account, day in conn.execute(
            "SELECT DISTINCT account_id,report_date FROM position_snapshots WHERE broker='ibkr'"
            " UNION SELECT account_id,report_date FROM equity_summaries"
            " WHERE broker='ibkr' AND stock_base=0"
        ):
            days[account].add(day)
        self.days = {account: sorted(ds) for account, ds in days.items()}
        for account, cid, sym, ccy, day, qty in conn.execute(
            "SELECT account_id,conid,symbol,currency,report_date,position FROM position_snapshots"
            " WHERE broker='ibkr' AND asset_category='STK'"
        ):
            self.symbols[account, sym, ccy].add(cid)
            self.balances[Position(account, cid), day] = qty
        for account, cid, sym, ccy, day, stamp, tid, qty in conn.execute(
            "SELECT account_id,conid,symbol,currency,trade_date,date_time,trade_id,quantity"
            " FROM trades WHERE broker='ibkr' AND asset_category='STK' AND conid IS NOT NULL"
        ):
            self.symbols[account, sym, ccy].add(cid)
            at = _instant(stamp, day, tid, late=qty > 0)
            self.fills[Position(account, cid)].append((at, qty))

    def at(self, pos: Position, when: Instant) -> float:
        days = self.days.get(pos.account_id, [])
        i = bisect_left(days, when[0][:10])
        before = days[i - 1] if i else ""
        return self.balances.get((pos, before), 0.0) + sum(
            qty for at, qty in self.fills[pos] if before < at[0][:10] and at <= when)


def _opening_keys(card: Card) -> set[str]:
    placed = {o.key for o in card.opening.orders}
    return {fill_key(f.trade_id) for ep in card.episodes for f in ep.fill_parts.values()
            if ibkr.opens(f.open_close) and order_of(f.account_id, f.ib_order_id, f.trade_id)
            in placed}


class CallExposure:
    """Shares needed at each execution of a short call, including scale-ins and rolls."""

    def __init__(self, card: Card):
        mult = {leg.conid: leg.multiplier for leg in card.legs if leg.put_call == "C"}
        changes: dict[Instant, float] = defaultdict(float)
        for ep in card.episodes:
            if ep.sold and ep.put_call == "C" and (size := mult.get(ep.conid)):
                for f in ep.fill_parts.values():
                    at = _instant(f.date_time, f.trade_date, f.trade_id, late=f.quantity > 0)
                    changes[at] -= f.quantity * size
        self.times = sorted(changes)
        self.openings = {at for at in self.times if changes[at] > 0}
        self.quantities = [0.0]
        for at in self.times:
            self.quantities.append(self.quantities[-1] + changes[at])

    def at(self, when: Instant) -> float:
        return self.quantities[bisect_right(self.times, when)]


class Collateral:
    def __init__(self, conn: sqlite3.Connection, options: Sequence[Card]):
        self.choices: dict[str, CollateralData] = {}
        self.keys: dict[str, JournalKey] = {}
        saved = {JournalKey(account, key): (kind, conid) for account, key, kind, conid
                 in conn.execute("SELECT account_id, anchor_fill, kind, share_conid"
                                 " FROM trade_collateral WHERE broker='ibkr'")}
        shares = Shares(conn) if any(c.opening.shape == "Short call" for c in options) else None
        # A stock with the same ticker on another exchange is a different holding.
        underliers: dict[str, set[str]] = defaultdict(set)
        if shares is not None:
            for option_id, stock_id in conn.execute(
                "SELECT conid, underlying_conid FROM trades WHERE broker='ibkr'"
                " AND asset_category='OPT' UNION SELECT conid, underlying_conid FROM securities"
                " WHERE broker='ibkr' AND asset_category='OPT'"
            ):
                if option_id and stock_id:
                    underliers[option_id].add(stock_id)

        calls: dict[Position, list[Card]] = defaultdict(list)
        for card in options:
            if card.opening.shape not in ("Short call", "Short put") or card.opening.kind != "open":
                continue
            leg = card.opening.legs[0]
            if not card.campaign.key or not leg.multiplier or leg.strike is None:
                continue
            kind = COVERED if leg.put_call == "C" else SECURED
            keys = _opening_keys(card) & card.campaign.parts.keys()
            if not keys:
                continue
            # Earlier partial executions may arrive in a later statement. A designation
            # remains attached to its opening order through its original fill.
            candidates = [JournalKey(leg.account_id, f)
                          for f in sorted(keys, key=card.campaign.parts.__getitem__)]
            key = next((k for k in candidates if k in saved), candidates[0])
            selected = key in saved and saved[key][0] == kind
            self.keys[card.anchor] = key
            units = sum(abs(part.quantity) for part in card.opening.legs) * leg.multiplier
            stock_id = None
            if kind == COVERED and shares is not None:
                found = underliers.get(leg.conid or "") or shares.symbols.get(
                    (leg.account_id, card.opening.underlying or "", leg.currency), set())
                if selected:
                    stock_id = saved[key][1]
                elif len(found) == 1:
                    stock_id = next(iter(found))
                if stock_id:
                    calls[Position(leg.account_id, stock_id)].append(card)
            self.choices[card.anchor] = {
                "label": LABELS[kind], "kind": kind, "selected": selected,
                "quantity": units if kind == COVERED else units * leg.strike,
                "currency": leg.currency, "share_conid": stock_id,
                "unavailable": ("No matching share holding was found for this account."
                                if kind == COVERED and not stock_id else None),
            }
        if shares is not None:
            for pos, group in calls.items():
                self._check_calls(pos, group, shares)

    def _check_calls(self, pos: Position, group: Sequence[Card], shares: Shares) -> None:
        exposure = {card.anchor: CallExposure(card) for card in group}
        linked = [exp for a, exp in exposure.items() if self.choices[a]["selected"]]
        # A backdated link must respect calls already designated on later dates.
        # Inspect each opening fill of each overlapping call, in execution order.
        checks = {when for exp in linked for when in exp.openings}
        for anchor, exp in exposure.items():
            choice = self.choices[anchor]
            if choice["selected"]:
                continue
            for when in checks | exp.openings:
                required = exp.at(when)
                if required <= 0:
                    continue
                free = shares.at(pos, when) - sum(link.at(when) for link in linked)
                if required > free:
                    choice["unavailable"] = "Too few uncommitted shares at a call opening."
                    break

    def apply(self, cards: Sequence[Card]) -> list[Card]:
        # A scope may show just one leg of a spread. Only whole opening decisions
        # qualify for a new classification.
        result = []
        for card in cards:
            choice = self.choices.get(card.anchor)
            if choice and self.keys[card.anchor].filed in _opening_keys(card):
                card = replace(card, collateral=choice)
            result.append(card)
        return result


def save(conn: sqlite3.Connection, anchor: str, filed: str, kind: str, enabled: bool) -> None:
    books = Books(conn)
    options = position_groups(books[ibkr.OPT].campaigns, orders(conn, ibkr.OPT), marks={})
    available = Collateral(conn, options)
    choice, key = available.choices.get(anchor), available.keys.get(anchor)
    card = next((c for c in options if c.anchor == anchor), None)
    if (not choice or not key or not card or not card.campaign.key
            or card.campaign.key.filed != filed or choice["kind"] != kind):
        raise Refused("stale", "This option opening changed. Reload its trade card.")
    if choice["selected"] == enabled:
        return
    if enabled:
        if choice["unavailable"]:
            raise Refused("link", choice["unavailable"])
        conn.execute("INSERT INTO trade_collateral (account_id,anchor_fill,kind,share_conid)"
                     " VALUES (?,?,?,?) ON CONFLICT(broker,account_id,anchor_fill) DO UPDATE"
                     " SET kind=excluded.kind, share_conid=excluded.share_conid",
                     (*key, kind, choice["share_conid"]))
    else:
        conn.execute("DELETE FROM trade_collateral WHERE broker='ibkr' AND account_id=?"
                     " AND anchor_fill=?", key)
