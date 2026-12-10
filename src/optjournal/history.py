"""Position history, reconstructed as episodes, open and closed.

An *episode* is one round trip in a single contract: the span from the
position leaving flat to returning to flat. Episodes, not contracts, are the
right unit: the real account bought SIVE twice, sold it all, then bought it
again three days later, and grouping by conid alone would fuse that closed
round trip with the still-open re-entry and report a single incoherent row.

Three properties of IBKR's data drive the design:

* `fifoPnlRealized` is already net of both opening and closing commission.
  Verified arithmetically: cost 62,642.46 (= 62,592.00 price basis + 50.46
  opening commission) against netCash 131,326.14 (= 131,400 proceeds - 73.86
  closing commission) gives exactly IBKR's reported 68,683.68. So commission
  must never be subtracted from realized P&L again -- it is reported here for
  visibility only.

* Option quantities are integral, so their flat test is exact. Stock lots
  are legitimately fractional (dividend reinvestment buys 1.79 shares), so
  the flat test is `_flat`: exact zero for integer quantities, a dust
  epsilon for fractional ones -- a residual under a millionth of a share is
  a rounding artefact, not a position.

* A position opened before the earliest statement has no opening fill on
  record, so its episode can never balance to zero from trades alone. Its
  `Verdict` says so, and how its status was reached. The position snapshots say
  how much each account holds, so a gap between one and the fills up to its date
  is quantity the archive cannot account for; a gap that is the SAME on every
  snapshot date is a holding from before the archive (`_pre_archive`), and the
  walk starts from it. A gap that appears part way through is a change no trade
  made (a split, a transfer), and those keep the close-only reading: a run whose
  open/closed verdict is the book's, or a re-entry's.

Note codes are read through `ibkr.py`, which owns their rule. 'SL' is a tax
lot-matching method, not a closure type.
"""

from __future__ import annotations

import enum
import sqlite3
from dataclasses import dataclass, field, replace
from typing import Final, Literal, TypedDict

from optjournal import ibkr
from optjournal.clock import parse_stored
from optjournal.fills import Position, booked_on, happened
from optjournal.money import Money, MoneyData, payload_of
from optjournal.stored import (
    Fill,
    Snapshot,
    book,
    book_dates,
    fills,
    journal_base_currency,
    position_of,
    snapshots,
)

#: How an episode stands: open, closed by a fill, or ended as a note code says.
EpisodeStatus = Literal["OPEN", "CLOSED", ibkr.Disposition]

#: What a position whose record (`Verdict.record`) is short of complete is, said
#: after "A position marked <record>" once per record a table shows.
RECORD_MEANS: Final[dict[str, str]] = {
    "snapshot only": (
        "was opened before the earliest archived statement, so no opening fill exists "
        "anywhere and its entry price and holding period are unknown. The cost basis "
        "shown comes from the snapshot."),
    "entry missing": (
        "was opened before the earliest archived statement, so its opening fill is not "
        "on record and its entry price and holding period are unknown."),
}

STATUS_OPEN: Final = "OPEN"
STATUS_CLOSED: Final = "CLOSED"

#: Fractional stock lots leave float dust when summed, so a float quantity this
#: close to zero counts as flat.
_FLAT_EPS = 1e-6


def _flat(qty: int | float) -> bool:
    return qty == 0 if isinstance(qty, int) else abs(qty) < _FLAT_EPS


class Verdict(enum.StrEnum):
    """How the walk came to know an episode's size and status, with the record
    Holdings and `optjournal history` print for it."""

    record: str
    #: Whether its fills decide when it is flat, so trades alone prove it closed.
    sized: bool

    def __new__(cls, value: str, record: str, sized: bool) -> Verdict:
        member = str.__new__(cls, value)
        member._value_ = value
        member.record, member.sized = record, sized
        return member

    #: Its opening fill is on record.
    FILLS = "fills", "complete", True
    #: Opened before the archive, and sized: by the gap between the snapshots and
    #: the fills (`_pre_archive`), or by a bare close past flat.
    SEEDED = "seeded", "entry missing", True
    #: Opened before the archive, and nothing sized it. Only while the walk is in
    #: it: its end decides it (`_decide`).
    UNSIZED = "unsized", "entry missing", False
    #: Unsized, and its account's newest book said whether it is still held.
    BOOK = "book", "entry missing", False
    #: Unsized, and a fresh opening fill after it proved it went flat.
    REENTRY = "reentry", "entry missing", False
    #: Unsized, in an account with no book to hold it, so it is closed.
    NO_BOOK = "no_book", "entry missing", False
    #: No fill of it on record at all, only the book (`_from_snapshot`).
    SNAPSHOT_ONLY = "snapshot_only", "snapshot only", False


#: What an episode can start as, which its first row says: an opening fill, a
#: holding the snapshots size, a close nothing sized, or a book row with no fill.
#: The rest are reached by a move.
_STARTS: Final = frozenset({Verdict.FILLS, Verdict.SEEDED, Verdict.UNSIZED,
                            Verdict.SNAPSHOT_ONLY})

#: The moves the walk makes, from a verdict to those it may become: a bare close
#: past flat sizes a position whose opening fill is on record, and an unsized
#: one's end decides it. Every other verdict is where an episode stays.
_MOVES: Final[dict[Verdict, frozenset[Verdict]]] = {
    Verdict.FILLS: frozenset({Verdict.SEEDED}),
    Verdict.UNSIZED: frozenset({Verdict.REENTRY, Verdict.BOOK, Verdict.NO_BOOK}),
}


@dataclass(slots=True)
class Episode:
    """One round trip in a single contract."""

    conid: str
    symbol: str
    asset_category: str
    currency: str
    #: Which account this position belongs to. Part of the episode's identity,
    #: since the same contract held in two accounts is two positions.
    account_id: str
    underlying_symbol: str | None = None
    put_call: str | None = None
    strike: float | None = None
    expiry: str | None = None

    status: EpisodeStatus = STATUS_OPEN
    #: How its size and status were reached, set and moved only by the walk
    #: (`_move`).
    verdict: Verdict = Verdict.FILLS
    #: What was held before the first fill on record: when the position snapshot
    #: says, the snapshot's quantity less the fills up to its date, so trades
    #: decide when it goes flat, all of it for one with no fill; and for one closed
    #: that no snapshot sized, what its closes took flat. Zero on one whose opening
    #: fill is on record, and on one still held that the archive cannot size.
    pre_archive_qty: float = 0
    #: What acquiring `pre_archive_qty` cost, as IBKR signs a cost basis (a credit
    #: negative), or None where unknown. See `_pre_archive_cost`.
    pre_archive_cost: Money | None = None
    #: Whether its fills show the position opened short: sold to open, or held
    #: short from before the archive, which a close-only run's first fill closes.
    sold: bool = False

    opened_at: str | None = None
    closed_at: str | None = None

    open_fills: int = 0
    close_fills: int = 0
    net_qty: float = 0
    #: The largest absolute net quantity the position reached. What `contracts`
    #: reports, and not derivable from what was opened and closed: short 2, buy 1
    #: back, sell 1 again, buy 2 back opens 3 and closes 3 while never holding
    #: more than 2.
    peak_qty: float = 0

    #: IBKR's realized P&L, already net of opening and closing commission. Each
    #: figure is its fills' summed: one contract, so one currency and no gate.
    realized_pnl: Money = field(kw_only=True)
    #: Reported for visibility. Already inside realized_pnl -- do not subtract.
    commission: Money = field(kw_only=True)
    proceeds: Money = field(kw_only=True)
    #: Snapshot-sourced, so only populated for a `SNAPSHOT_ONLY` episode. For
    #: trade-driven episodes the basis is implied by the opening fills.
    cost_basis: Money | None = None
    notes: list[str] = field(default_factory=list)
    #: What this episode took of each of its fills, keyed by trade id, in fill
    #: order: the fill as stored, or the half of a reversal `_through_zero` gave
    #: it. Carried because an order LEG is per (order, contract), and one order's
    #: fills can end one position and begin the next, so a card draws each leg
    #: as the fills of it its position took (`stored.OrderLeg.over`).
    fill_parts: dict[str, Fill] = field(default_factory=dict)

    @property
    def position(self) -> Position:
        return Position(self.account_id, self.conid)

    @property
    def key(self) -> tuple[Position, str | None, str | None]:
        """Which episode it is, the same in every walk of one journal: its position
        and its first fill part, by trade id and marker, which tell the two halves
        of a fill through zero apart. None and None for one with no fill."""
        first = next(iter(self.fill_parts.values()), None)
        if first is None:
            return self.position, None, None
        return self.position, first.trade_id, first.open_close

    @property
    def is_closed(self) -> bool:
        return self.status != STATUS_OPEN

    @property
    def opened_on(self) -> str | None:
        """The day its first fill on record is booked on (`fills.booked_on`): its
        opening fill's where that is on record (`campaigns.first_opened`)."""
        first = next(iter(self.fill_parts.values()), None)
        return None if first is None else booked_on(first.trade_date, first.date_time)

    @property
    def holding_days(self) -> int | None:
        """Calendar days from first open fill to last close fill."""
        return days_held(self.opened_at, self.closed_at)

    @property
    def is_odte(self) -> bool:
        """Whether the contract had zero days to expiration when it was opened.

        Deliberately *not* `holding_days == 0`. That is a day trade, which is a
        different thing: a 45-day option bought and sold in one afternoon is a
        day trade at 45 DTE, and a 0DTE contract held from the open to the bell
        is 0DTE with a holding period of zero -- the two coincide often enough
        to be mistaken for one definition. What makes 0DTE its own category is
        the expiry, not the holding period: gamma and time decay behave unlike
        anything else on the day a contract dies, which is the whole reason to
        look at these trades separately.

        Compares parsed dates, not strings. `opened_at` carries a time of day
        while `expiry` does not, so `opened_at == expiry` is False even on a
        genuine 0DTE trade.

        False when the contract has no expiry (a stock has no DTE) or either date
        is unknown: a round trip with no known open on its expiry day is not one
        the 0DTE scope can claim.
        """
        opened, expires = parse_stored(self.opened_at), parse_stored(self.expiry)
        return opened is not None and expires is not None and opened.date() == expires.date()

    @property
    def held_cost_unknown(self) -> bool:
        """Whether what it held from before the archive cost is unknown: no cost is
        on record for a holding it sized, or nothing sized it."""
        return self.pre_archive_cost is None and bool(self.pre_archive_qty
                                                      or not self.verdict.sized)

    @property
    def premium(self) -> Money | None:
        """The cash its position moved that IBKR has not realised: the proceeds of
        the fills on record net of commission, less what the closes booked, and what
        a holding from before the archive was sold or bought for, its cost negated.
        None where that cost is unknown (`held_cost_unknown`), since counted as
        nothing the buyback of a short held from before the archive reads as
        premium paid."""
        if self.held_cost_unknown:
            return None
        cost = self.pre_archive_cost
        base = self.proceeds.base - self.commission.base - self.realized_pnl.base
        native = ((self.proceeds.native or 0.0) - (self.commission.native or 0.0)
                  - (self.realized_pnl.native or 0.0))
        if cost is not None:
            base, native = base - cost.base, native - (cost.native or 0.0)
        return Money(base=base, native=native, currency=self.currency,
                     estimated=self.realized_pnl.estimated)

    @property
    def contracts(self) -> int | float:
        """Position size at its largest, in contracts or shares."""
        size = self.peak_qty
        return int(size) if float(size).is_integer() else size


@dataclass(slots=True)
class HistoryReport:
    asset_category: str
    #: Empty until a statement lands; see `journal_base_currency`.
    base_currency: str
    episodes: list[Episode]
    snapshot_date: str | None

    @property
    def partial_record(self) -> int:
        """Closed episodes whose opening fill predates the archive, so entry data is
        absent. An open one says so by its record (`Verdict.record`)."""
        return sum(e.is_closed and e.verdict is not Verdict.FILLS for e in self.episodes)

    @property
    def snapshot_decided(self) -> int:
        """Those of them a book decided closed (`Verdict.BOOK`)."""
        return sum(e.is_closed and e.verdict is Verdict.BOOK for e in self.episodes)

    @property
    def closed(self) -> list[Episode]:
        return [e for e in self.episodes if e.is_closed]

    @property
    def open(self) -> list[Episode]:
        return [e for e in self.episodes if not e.is_closed]

    def newest(self) -> dict[Position, Episode]:
        """Each position's newest episode: its open one while it is still held, else
        the one closed last, as for a snapshot's row that fills have closed since."""
        return {e.position: e for e in sorted(
            self.episodes, key=lambda e: (not e.is_closed, e.closed_at or ""))}


def days_held(opened_at: str | None, closed_at: str | None) -> int | None:
    """Calendar days between the days two stored stamps fall on, so a day trade
    is 0, or None while either is unknown."""
    start, end = parse_stored(opened_at), parse_stored(closed_at)
    if start is None or end is None:
        return None
    return (end.date() - start.date()).days


def win_rate(wins: int, losses: int) -> float | None:
    """Percentage of decided outcomes that won, or None when none were decided.

    A scratch is neither a win nor a loss, so it is not in the denominator.
    ``None`` rather than ``0.0``, which is the whole reason this is a named
    function: a win rate of zero means "everything lost", and a scope with
    nothing decided has not lost anything. The display shows an em dash for
    the first and "0.0%" for the second, so collapsing them would report a
    flawless month as a total failure.
    """
    decided = wins + losses
    return None if not decided else wins / decided * 100.0


class EpisodeData(TypedDict):
    """One episode as the history block carries it (`episode_data`)."""

    symbol: str
    conid: str
    underlying_symbol: str | None
    put_call: str | None
    strike: float | None
    expiry: str | None
    status: EpisodeStatus
    entry_outside_window: bool
    snapshot_only: bool
    record: str
    cost_basis: MoneyData | None
    opened_at: str | None
    closed_at: str | None
    holding_days: int | None
    contracts: int | float
    open_fills: int
    close_fills: int
    net_qty: float
    realized_pnl: MoneyData
    realized_is_net_of_commission: bool
    commission: MoneyData
    proceeds: MoneyData
    currency: str
    notes: list[str]


def episode_data(e: Episode) -> EpisodeData:
    """One episode as the history block carries it."""
    return {
        "symbol": e.symbol,
        "conid": e.conid,
        "underlying_symbol": e.underlying_symbol,
        "put_call": e.put_call,
        "strike": e.strike,
        "expiry": e.expiry,
        "status": e.status,
        "entry_outside_window": e.verdict is not Verdict.FILLS,
        "snapshot_only": e.verdict is Verdict.SNAPSHOT_ONLY,
        "record": e.verdict.record,
        "cost_basis": payload_of(e.cost_basis),
        "opened_at": e.opened_at,
        "closed_at": e.closed_at,
        "holding_days": e.holding_days,
        "contracts": e.contracts,
        "open_fills": e.open_fills,
        "close_fills": e.close_fills,
        "net_qty": e.net_qty,
        "realized_pnl": e.realized_pnl.payload(),
        # IBKR's fifoPnlRealized always nets both commissions (the module docstring).
        "realized_is_net_of_commission": True,
        "commission": e.commission.payload(),
        "proceeds": e.proceeds.payload(),
        "currency": e.currency,
        "notes": e.notes,
    }


def _new_episode(row: Fill | Snapshot, verdict: Verdict) -> Episode:
    """The one place an episode is made, as one of the verdicts `_STARTS` lists."""
    if verdict not in _STARTS:
        raise ValueError(f"an episode cannot start as {verdict}")
    nothing = Money(base=0.0, native=0.0, currency=row.currency)
    return Episode(
        conid=str(row.conid or ""),
        symbol=row.symbol,
        account_id=row.account_id,
        asset_category=row.asset_category,
        currency=row.currency,
        underlying_symbol=row.underlying_symbol,
        put_call=row.put_call,
        strike=row.strike,
        expiry=row.expiry,
        verdict=verdict,
        realized_pnl=nothing,
        commission=nothing,
        proceeds=nothing,
    )


def _move(ep: Episode, to: Verdict) -> None:
    """The one place an episode's verdict changes, by a move `_MOVES` lists."""
    if to not in _MOVES.get(ep.verdict, frozenset()):
        raise ValueError(f"an episode's verdict cannot move from {ep.verdict} to {to}")
    ep.verdict = to


def _past_flat(ep: Episode | None, fill: Fill) -> bool:
    """Whether this closing fill takes the position beyond flat.

    Only for an episode whose quantity is known (`Verdict.sized`): one whose entry
    predates the archive with nothing saying how large it was has no zero to
    pass.
    """
    if ep is None or not ep.verdict.sized or _flat(ep.net_qty):
        return False
    qty = fill.quantity
    if not ibkr.closes(fill.open_close) or (qty > 0) == (ep.net_qty > 0):
        return False
    return abs(qty) > abs(ep.net_qty) and not _flat(abs(qty) - abs(ep.net_qty))


def _split(figure: Money | None, share: float) -> tuple[Money | None, Money | None]:
    """A fill's figure as the part `share` of it and the rest."""
    if figure is None:
        return None, None
    native, base = (figure.native or 0.0) * share, figure.base * share
    return (Money(base=base, native=native, currency=figure.currency),
            Money(base=figure.base - base, native=(figure.native or 0.0) - native,
                  currency=figure.currency))


def _through_zero(ep: Episode, fill: Fill) -> tuple[Fill, Fill]:
    """A reversing fill past flat, split at zero. See `_past_flat`, which gates it.

    Long 2 calls then SELL 3 in one fill (IBKR marks it `C;O`): the first 2
    close the long and the last 1 opens a short. Returned as the closing part
    and the opening part.

    The closing part takes all of IBKR's realised P&L, which is what it is: the
    opening part realises nothing. Commission, taxes and proceeds divide by
    quantity.
    """
    qty = fill.quantity
    closing = -ep.net_qty
    share = closing / qty
    close_commission, open_commission = _split(fill.commission, share)
    close_taxes, open_taxes = _split(fill.taxes, share)
    close_proceeds, open_proceeds = _split(fill.proceeds, share)
    return (replace(fill, quantity=closing, open_close=ibkr.CLOSE,
                    commission=close_commission, taxes=close_taxes, proceeds=close_proceeds),
            replace(fill, quantity=qty - closing, open_close=ibkr.OPEN,
                    commission=open_commission, taxes=open_taxes, proceeds=open_proceeds,
                    realized_pnl=Money(base=0.0, native=0.0, currency=fill.currency)))


def _plus(total: Money, figure: Money | None) -> Money:
    """An episode's figure with one of its fills' added: one contract's fills
    state one currency, so the as-charged amounts add."""
    if figure is None:
        return total
    return Money(base=total.base + figure.base,
                 native=(total.native or 0.0) + (figure.native or 0.0),
                 currency=figure.currency, estimated=total.estimated or figure.estimated)


def _absorb(ep: Episode, fill: Fill) -> None:
    qty = fill.quantity
    closing = ibkr.closes(fill.open_close)

    if not ep.fill_parts:
        # A close is of a position on the other side of it.
        ep.sold = (-qty if closing else qty) < 0
    if closing:
        ep.close_fills += 1
        ep.closed_at = happened(fill.date_time, fill.trade_date)
    else:
        ep.open_fills += 1
        # An entry before the archive has no opening fill on record, so a later
        # add-on is not when the position opened.
        if ep.opened_at is None and ep.verdict is Verdict.FILLS:
            ep.opened_at = happened(fill.date_time, fill.trade_date)

    ep.net_qty += qty
    ep.peak_qty = max(ep.peak_qty, abs(ep.net_qty))
    ep.realized_pnl = _plus(ep.realized_pnl, fill.realized_pnl)
    ep.commission = _plus(ep.commission, fill.commission)
    ep.proceeds = _plus(ep.proceeds, fill.proceeds)
    ep.fill_parts[fill.trade_id] = fill
    for tok in ibkr.split_codes(fill.notes):
        if tok not in ep.notes:
            ep.notes.append(tok)


def _decide(ep: Episode, *, reentry: bool, booked: bool, still_held: bool) -> None:
    """The one place an episode's status is set, and an unsized one's verdict with it.

    A sized one's fills decide it: flat after a close is closed. An unsized one has
    no zero to reach, so what decides it is a fresh opening fill after it
    (`reentry`), which proves it went flat, or else the book: `still_held` is
    whether its account's newest book holds the position, and with no book
    (`booked`) nothing holds it.
    """
    if ep.verdict is Verdict.UNSIZED:
        _move(ep, Verdict.REENTRY if reentry else Verdict.BOOK if booked else Verdict.NO_BOOK)
        closed = reentry or not still_held
    else:
        closed = _flat(ep.net_qty) and bool(ep.close_fills)
    disposition = ibkr.disposition(ep.notes) if ep.close_fills else None
    ep.status = (disposition or STATUS_CLOSED) if closed else STATUS_OPEN


def _held(
    conn: sqlite3.Connection, asset_category: str
) -> tuple[dict[Position, Snapshot], dict[str, str]]:
    """Open positions in each account's current book, and each account's book date.

    Keyed by `Position`, the identity the episode walk uses: a conid-only key
    would let one account's holding answer the open/closed question for
    another's.

    "Current" is `stored.book`, for this scope and per account. This dict
    decides open versus closed, so a stale book here is not cosmetic: a contract
    read from an older date than its account's newest is judged still held after
    it was sold.

    An account's date is returned even when nothing in `asset_category` is held:
    a flat book is still a book as of that day. One with no date has no book, so
    nothing it held is known.
    """
    held = {position_of(snapshot): snapshot
            for snapshot in book(conn, asset_category, held=True)}
    return held, book_dates(conn, asset_category)


def _from_snapshot(snapshot: Snapshot) -> Episode:
    """An open position with no fills on record at all (`Verdict.SNAPSHOT_ONLY`).

    Distinct from an entry missing before a closing fill: here the archive
    contains nothing about the contract except the snapshot, as for a contract
    opened before the earliest statement and not traded since, whose only trace
    is `cost_basis_money` in the snapshot (the demo's long SPY call). Without
    this, `history` would under-report the open book against `positions`.
    """
    ep = _new_episode(snapshot, Verdict.SNAPSHOT_ONLY)
    ep.opened_at = snapshot.open_date_time or None
    ep.net_qty = ep.pre_archive_qty = snapshot.position
    ep.peak_qty = abs(ep.net_qty)
    ep.cost_basis = ep.pre_archive_cost = snapshot.cost_basis
    return ep


def _pre_archive_cost(ep: Episode, held: Snapshot | None) -> Money | None:
    """What acquiring `ep.pre_archive_qty` cost, from IBKR's figures, which hold
    it though no fill of it is on record.

    IBKR realises a close against what the units it closes cost, so the cash the
    fills on record moved less what IBKR realised, plus the cost basis of what is
    still held, which the snapshot states, is what the holding from before the
    archive cost: over the fills booked by the snapshot's day, since a later one (a
    confirm's) is in no cost basis yet. For a closed episode, over all its fills,
    with nothing still held. None for one still held whose snapshot states no cost.
    """
    if ep.is_closed:
        until, still = None, Money(base=0.0, native=0.0, currency=ep.currency)
    elif held is None or held.cost_basis is None:
        return None
    else:
        until, still = held.report_date, held.cost_basis
    parts = [f for f in ep.fill_parts.values()
             if until is None or (booked_on(f.trade_date, f.date_time) or "") <= until]
    return Money(
        base=still.base + sum(
            _base(f.proceeds) - _base(f.commission) - _base(f.realized_pnl) for f in parts),
        native=(still.native or 0.0) + sum(
            _native(f.proceeds) - _native(f.commission) - _native(f.realized_pnl)
            for f in parts),
        currency=ep.currency)


def _base(figure: Money | None) -> float:
    return 0.0 if figure is None else figure.base


def _native(figure: Money | None) -> float:
    return 0.0 if figure is None else figure.native or 0.0


def _pre_archive(
    rows: list[Fill],
    conn: sqlite3.Connection,
) -> dict[Position, float]:
    """What each contract held before its first fill on record, per the snapshots.

    A gap between what a snapshot says an account holds and what its fills up to
    that date add up to is quantity the archive cannot account for. It is seeded
    as a pre-archive holding only when it is the SAME on every snapshot date the
    account has, which is the property a real one has: every later change to a
    pre-archive holding is a trade, the sale of the pre-archive shares included,
    so the gap never moves. A gap that appears part way through is a quantity
    change no trade made -- a share split, which arrives as a corporate action, or
    a transfer between brokers -- and seeding one would start the walk with shares
    nothing bought: the closed round trip before it would fuse with the position
    after it into a single open episode, and its realised P&L would leave the
    closed totals. Those keep the close-only reading.

    Only fills up to each date, because a Trade Confirmation fill from today
    postdates the newest statement and no snapshot can know it. Nothing for an
    account with no snapshot at all, since there is then no book to reconcile
    against.
    """
    days: dict[str, set[str]] = {}
    positions: dict[Position, dict[str, float]] = {}
    for reported in snapshots(conn):
        key = position_of(reported)
        day = reported.report_date
        days.setdefault(key.account_id, set()).add(day)
        positions.setdefault(key, {})[day] = reported.position
    dates = {account: sorted(seen) for account, seen in days.items()}

    traded: dict[Position, list[tuple[str, float]]] = {}
    for row in rows:
        key = position_of(row)
        if key.account_id in dates:
            traded.setdefault(key, []).append(
                (booked_on(row.trade_date, row.date_time) or "", row.quantity))

    out: dict[Position, float] = {}
    for key, entries in traded.items():
        snapshot = positions.get(key, {})
        entries.sort()
        before: float | None = None
        net: float = 0
        index = 0
        for day in dates[key.account_id]:
            while index < len(entries) and entries[index][0] <= day:
                net += entries[index][1]
                index += 1
            gap = (snapshot.get(day) or 0) - net
            if before is None:
                before = gap
            # Settled by the first date whose gap is flat, or the first that moves
            # off it: walking on to the end would make this contracts times dates,
            # and nearly every contract is decided on the first date.
            if _flat(before) or not _flat(gap - before):
                break
        else:
            if before is not None:
                out[key] = before
    return out


def build_history(
    conn: sqlite3.Connection,
    *,
    asset_category: str,
) -> HistoryReport:
    """Reconstruct `asset_category`'s position episodes, one of
    `ibkr.POSITION_CATEGORIES`, from the accumulated trade ledger."""
    held, books = _held(conn, asset_category)

    # Grouped by `Position`, not by conid alone: one contract held in two accounts
    # is two positions, and walked as one their fills would net against each other.
    rows = fills(conn, categories=[asset_category], by="position")

    pre_archive = _pre_archive(rows, conn)

    episodes: list[Episode] = []
    current: Episode | None = None
    current_key: Position | None = None

    def flush(*, reentry: bool = False) -> None:
        """Decide and store the episode in progress.

        `reentry` is the case the book cannot decide. The book is keyed by
        position, not by episode, so a contract that was opened before the
        archive, closed inside it, and then re-entered appears held -- because of
        the *re-entry*. Consulting it there would mark the completed round trip
        OPEN, drop its realised P&L from the totals, and count the contract twice
        in the open book. The re-entry itself is the proof the earlier position
        went flat, so it overrides.
        """
        nonlocal current
        if current is not None:
            _decide(current, reentry=reentry, booked=current.account_id in books,
                    still_held=current.position in held)
            if not current.verdict.sized and current.is_closed:
                current.pre_archive_qty = -current.net_qty
            if current.pre_archive_qty:
                current.pre_archive_cost = _pre_archive_cost(current, held.get(current.position))
            episodes.append(current)
            current = None

    for row in rows:
        key = position_of(row)
        closing = ibkr.closes(row.open_close)

        if key != current_key:
            flush()
            current_key = key

        if current is None:
            before = pre_archive.pop(key, 0)
            # No opening fill on record means the entry predates the archive.
            current = _new_episode(row, Verdict.SEEDED if before
                                   else Verdict.UNSIZED if closing else Verdict.FILLS)
            if before:
                # The snapshot says what was held before this first fill, so the
                # walk starts there and the fills alone decide when it is flat.
                # Walked from zero instead, scaling in or out before closing would
                # go flat too early, or never (a phantom open episode).
                current.pre_archive_qty = before
                current.net_qty = before
                current.peak_qty = abs(before)
        elif not current.verdict.sized and not closing:
            # An opening fill after a close-only run is a fresh entry, so the
            # unresolvable episode ends here and a clean one begins.
            flush(reentry=True)
            current = _new_episode(row, Verdict.FILLS)

        past_flat = _past_flat(current, row)
        if past_flat and ibkr.reverses(row.open_close):
            # The fill finished one position and began the opposite one, so it
            # belongs to both episodes: the closing part ends this one, the
            # leftover opens the next. Each records its own half (`fill_parts`).
            close_part, open_part = _through_zero(current, row)
            _absorb(current, close_part)
            flush()
            current = _new_episode(row, Verdict.FILLS)
            _absorb(current, open_part)
            continue

        peak = current.peak_qty
        _absorb(current, row)

        if past_flat:
            # A bare `C` opens nothing, so closing more than the walk knew was
            # held says the rest was held before the archive began rather than
            # that a position opened. The close took it flat, and its size is now
            # known: the whole fill went out of it. Held all along, so every
            # reading the walk took was short of it, the largest included, and
            # the position opened before the archive rather than at the first
            # fill the walk saw.
            unseen = -current.net_qty
            current.pre_archive_qty += unseen
            if current.verdict is Verdict.FILLS:
                _move(current, Verdict.SEEDED)
            current.peak_qty = peak + abs(unseen)
            current.opened_at = None
            current.net_qty = 0

        if current.verdict.sized and _flat(current.net_qty):
            flush()

    flush()

    # A held contract with no fills anywhere in the archive produces no
    # episode above, so it would silently vanish from the open book.
    seen = {e.position for e in episodes}
    episodes.extend(_from_snapshot(row) for key, row in held.items() if key not in seen)

    return HistoryReport(
        asset_category=asset_category,
        base_currency=journal_base_currency(conn) or "",
        episodes=_newest_first(episodes),
        snapshot_date=max(books.values(), default=None),
    )


def _newest_first(episodes: list[Episode]) -> list[Episode]:
    return sorted(episodes, key=lambda e: (e.closed_at or "", e.opened_at or ""),
                  reverse=True)


def combined(reports: list[HistoryReport]) -> HistoryReport:
    """Several categories' histories as one, for a reader asking for every one."""
    dates = [r.snapshot_date for r in reports if r.snapshot_date]
    return HistoryReport(
        asset_category="ALL",
        base_currency=reports[0].base_currency,
        episodes=_newest_first([e for r in reports for e in r.episodes]),
        snapshot_date=max(dates, default=None),
    )
