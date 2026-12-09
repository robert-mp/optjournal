"""The broker-neutral shapes a statement reduces to.

This is the seam between a broker's statement and the journal's database.
`statement.py` turns what IBKR sends (Flex XML with its camelCase attributes)
into these, and `ingest.py` writes them without reading a broker's own
vocabulary.

Five shapes, one per statement section the journal stores: a fill, a cash
transaction, a position snapshot, a contract definition and a daily NAV row.
They are separate types rather than one union because they answer different
questions and have different identities -- a fill is an event, a snapshot is a
point-in-time observation, a contract is a definition that outlives both.

Each field is named by the column it is stored in: an IBKR attribute is spelled
once, in the reader's row map, and the column's name everywhere after, so
`ingest` writes a shape as the row it names and a second broker's reader fills
the same columns from its own vocabulary. A field whose type does not allow None
is one its table requires: the reader leaves out, and counts, a row with no value
for it.

A leaf, like `money.py`: it imports nothing internal but `clock`, so both the
readers that produce these and the ingest that consumes them can hold one without
a dependency direction between them.

The journal's identities are here for the same reason: a fill part
(`fill_key`, `fill_of`), an order (`OrderId`, `order_of`), a position (`Position`)
and what a card and a journal row are filed under (`JournalKey`), each spelled once, since
`journal.py` may reach nothing past `db`. None carries
the broker: every row stores IBKR's, the `broker` column's default. So are the
rules every layer reads a stored row by: when a fill happened and the day it is
booked on (`happened`, `booked_on`), which of an order's fills was taken first
(`taken_first`), what a row is written on (`underlying`), and how IBKR's
numeric-string ids sort (`id_order`).

Deliberately NOT normalised: the amounts are as the broker stated them. Base
conversions (`proceeds * rate`, the commission-currency rule) are the journal's
arithmetic, so `ingest` computes them -- a broker reports what it charged, not how
this journal chooses to translate it. `raw` carries the source's own dict for the
`raw` column, so a field can be promoted to a real column later without a refetch.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from optjournal.clock import day_of


@dataclass(frozen=True, slots=True)
class NormalisedFill:
    """One executed fill, in broker-neutral terms.

    Every field a `trades` row needs except the ones the journal adds itself
    (`broker`, `source_file`, `first_seen_at`, `source_kind` and the two estimate
    flags) and the `_base` translations it derives. Frozen, so a source cannot
    hand back a half-built fill that a later line mutates -- the same guarantee
    `Money` gives.
    """

    #: The broker's own identifier for this execution and the order it belonged
    #: to. Unique only WITHIN the broker -- identity in the database is
    #: `(broker, trade_id)`, db's `trades` key.
    trade_id: str
    # Some IBKR executions legitimately omit ibExecID. The trade id remains the
    # row identity; the execution id is an optional secondary dedupe key.
    ib_exec_id: str | None
    #: IBKR's settled-record id. Optional because a Trade Confirmation carries no
    #: `transactionID` -- verified against a real payload -- and a same-session
    #: fill is exactly the case where it does not exist yet. Not an identity here
    #: either way: that is `(broker, trade_id)`. `cash_transactions` keys on its
    #: own transaction id and is unaffected.
    transaction_id: str | None
    ib_order_id: str | None

    account_id: str
    trade_date: str
    date_time: str | None

    asset_category: str
    symbol: str
    conid: str | None
    underlying_symbol: str | None
    underlying_conid: str | None

    put_call: str | None
    strike: float | None
    expiry: str | None
    multiplier: float | None

    buy_sell: str | None
    open_close: str | None
    notes: str | None
    level_of_detail: str | None

    quantity: int | float
    trade_price: float | None
    currency: str
    #: None where the reply states no rate, which a Trade Confirmation never
    #: does: the journal estimates one before it writes the fill, or stores it
    #: unconverted where it has none.
    fx_rate_to_base: float | None

    proceeds: float | None
    ib_commission: float | None
    #: The currency the commission was billed in, which need not be the
    #: instrument's. The journal checks the two agree before converting; see
    #: ingest._commission_base.
    ib_commission_currency: str | None
    taxes: float | None
    fifo_pnl_realized: float | None
    mtm_pnl: float | None

    #: The source's own representation, stored verbatim in the `raw` column.
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class NormalisedCash:
    """One cash transaction: a fee, a dividend, a withholding, an interest line.

    Identity is `(broker, transaction_id)`: the broker's own id, unique only
    within it.

    `type` is the transaction type, and it is the field a second broker is most
    likely to spell differently. Readers classify it by the words it holds
    (`ibkr.cash_kind`), which is why the source hands over the type as stated.
    """

    transaction_id: str
    account_id: str
    type: str
    date_time: str
    settle_date: str | None
    description: str | None
    symbol: str | None
    conid: str | None

    amount: float
    currency: str
    fx_rate_to_base: float

    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class NormalisedPosition:
    """One contract held, as of one statement date.

    Identity is `(broker, account_id, report_date, conid)` -- an observation, not
    an event, so a re-fetch of the same day CORRECTS the row rather than adding one.

    Load-bearing beyond the position list: `cost_basis_money` is the only trace of a
    position opened before the earliest archived statement, and `history` resolves
    open-versus-closed against each account's newest snapshot. A source that
    returns nothing here does not merely leave a table empty; it makes every one
    of that broker's episodes look closed.
    """

    conid: str
    account_id: str
    #: The statement date this observation belongs to.
    report_date: str
    symbol: str
    asset_category: str

    underlying_symbol: str | None
    put_call: str | None
    strike: float | None
    expiry: str | None
    multiplier: float | None

    position: int | float
    mark_price: float | None
    position_value: float | None
    cost_basis_money: float | None
    cost_basis_price: float | None
    fifo_pnl_unrealized: float | None
    side: str | None
    open_date_time: str | None

    currency: str
    fx_rate_to_base: float

    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class NormalisedSecurity:
    """One contract DEFINITION: what an id means, independent of any holding.

    Identity is `(broker, conid)`. A definition rather than an observation,
    so it upserts: the same contract restated by a later statement refreshes the
    row.

    Why it needs the broker in its key even though a contract is a contract: the
    id is the BROKER's numbering, not the exchange's. Two brokers can both call
    something 12345, and keyed on the id alone the second one's row silently
    overwrites the first's -- turning one broker's TSLA option into another's
    entirely different contract, with the journal reporting no error at all.
    """

    conid: str
    symbol: str
    description: str | None
    asset_category: str | None
    sub_category: str | None
    currency: str | None
    multiplier: float | None
    strike: float | None
    expiry: str | None
    put_call: str | None
    underlying_conid: str | None
    underlying_symbol: str | None
    isin: str | None
    listing_exchange: str | None

    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class NormalisedNav:
    """One day's account value: the figure a trade ledger cannot reconstruct.

    Identity is `(broker, account_id, report_date)`. Deriving cash from fills needs a
    starting balance no Activity statement carries, so this is reported data, not
    derived -- and it is the denominator behind "gain as % of net liquidation".

    Amounts are already in the account's base currency (IBKR calls the section
    EquitySummaryInBase), so unlike every other shape here there is no rate: a
    source that reports NAV per currency must convert before handing it over,
    because the journal has no rate of its own to apply.

    The cash, stock and options figures are optional because IBKR splits them into
    long/short pairs in some deployments and reports a single figure in others.
    The total is not optional: a NAV row without a NAV is noise.
    """

    report_date: str
    account_id: str
    currency: str
    total_base: float
    cash_base: float | None = None
    stock_base: float | None = None
    options_base: float | None = None

    raw: dict[str, Any] = field(default_factory=dict)


class OrderId(NamedTuple):
    """An order: an order id in the account it filled in. One order allocated to
    two accounts is an order in each (`db.trade_orders`)."""

    account_id: str
    order_id: str


class Position(NamedTuple):
    """A position: one contract held in one account, so one contract held in two
    accounts is two positions."""

    account_id: str
    conid: str


def position_key(position: Position) -> str:
    """A position as the one string a payload keys it by: `U1|C1`."""
    return "|".join(position)


class JournalKey(NamedTuple):
    """What a write-up is filed under, and so what names a card
    (`campaigns.Campaign.key`): an account, and a fill part's `fill_key` or, on
    a row the pre-v0.3.0 code wrote, an order id. `journal_entries`' key but for
    the broker, which every row shares."""

    account_id: str
    filed: str


def fill_key(trade_id: str, *, closing: bool = False) -> str:
    """What a write-up or hand link on the card holding this fill is filed under
    (`campaigns.Campaign.key`): `t:` and the trade id, and `~C` for the closing
    half of a fill through zero. See the `campaigns` module docstring."""
    return f"t:{trade_id}~C" if closing else f"t:{trade_id}"


def order_of(account_id: str, ib_order_id: str | None, trade_id: str) -> OrderId:
    """The order a fill is in: its order id in its account, or for a fill the
    statement gave none, an order of its own, named by its `fill_key`, which no
    order id IBKR issues can be."""
    return OrderId(account_id, fill_key(trade_id) if ib_order_id is None else ib_order_id)


def fill_of(filed: str) -> str | None:
    """The trade id of the fill a stored key names (`fill_key`), or None where
    `filed` is an order id."""
    return filed[2:].partition("~")[0] if filed.startswith("t:") else None


def id_order(value: str) -> tuple[bool, int, str]:
    """How one of IBKR's numeric-string ids sorts: as a number, which for the digit
    strings IBKR issues is by length and then as text, and an id that is not one
    after every number, by the same."""
    return re.fullmatch("[0-9]*", value) is None, len(value), value


#: `id_order` over a column, for an ORDER BY.
ID_ORDER_SQL = "{0} GLOB '*[^0-9]*', LENGTH({0}), {0}"


def happened(date_time: str | None, trade_date: str) -> str:
    """When a fill happened: its execution stamp, or where the statement gives
    none, the day IBKR booked it on."""
    return date_time or trade_date


#: `happened` over the `trades` columns.
HAPPENED_SQL = "COALESCE(date_time, trade_date)"

#: The order fills happened in, over the `trades` columns: by `happened`, and on
#: one instant in the order IBKR numbered its executions (`id_order`). What the
#: episode walk folds and the same-session estimate's lot matching replays.
IN_ORDER_SQL = f"{HAPPENED_SQL}, {ID_ORDER_SQL.format('trade_id')}"


def booked_on(trade_date: str, date_time: str | None) -> str | None:
    """The day a fill's P&L is booked on: IBKR's trade date, which is not the
    execution's day for an evening fill, or the execution's day where no trade
    date is stored."""
    return day_of(trade_date or date_time)


def taken_first(date_time: str | None, trade_id: str) -> tuple[bool, str, tuple[bool, int, str]]:
    """Orders one order's fills by when they were taken: by time, an undated one
    last, and on one instant in the order IBKR numbered its executions
    (`id_order`). The two halves of an execution split through zero tie, and
    each reader says which half it takes first."""
    return not date_time, date_time or "", id_order(trade_id)


def underlying(underlying_symbol: str | None, symbol: str) -> str:
    """What a row is written on: its underlying, or where the row names none, its
    own symbol, as a stock is its own underlying."""
    return underlying_symbol or symbol


#: `underlying` over a table's columns.
UNDERLYING_SQL = "COALESCE(underlying_symbol, symbol)"
