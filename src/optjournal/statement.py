"""A Flex reply read once: an Activity Statement or a Trade Confirmation.

IBKR serves the same fill through two Flex queries, and both replies are one
document shape: a `FlexQueryResponse` holding a `FlexStatement` block per
account. One reader core reads either: the root check, each block's header, and
one rule each for an attribute's text, a number, a day and an instant. Two row
maps sit over it, because the two replies spell their attributes differently
(see `_confirm_fill`). Every section the journal stores comes out as the
broker-neutral shapes in `fills.py`, which `ingest.py` writes without reading a
word of IBKR's vocabulary: IBKR's camelCase names are read here and, outside a
migration step, nowhere else.

Every row is read as its attribute dict, as IBKR wrote it, and `raw` keeps that
dict whole. One failure policy: an empty attribute is absent, and a value the
journal reads and cannot parse refuses the whole reply (`StatementUnreadable`),
so no row is half-read. A row missing a field its table requires (a field its
`fills.py` shape does not allow to be None) is left out and counted in the
reply's warnings, naming the field; a block missing its account or period has
nothing to file its rows under, and refuses the reply.

EVERY statement block is read. A Flex file holds one FlexStatement per account,
and a reply reads into one `Block` per FlexStatement, holding what the block says
about itself and its own rows, so no reader of a reply regroups rows by account.
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import cache
from pathlib import Path
from typing import Any, TypedDict, get_args, get_type_hints

from optjournal import clock, ibkr
from optjournal.fills import (
    NormalisedCash,
    NormalisedFill,
    NormalisedNav,
    NormalisedPosition,
    NormalisedSecurity,
    underlying,
)
from optjournal.outcome import Cause


class FlexError(Exception):
    """A Flex request IBKR refused, or a reply this journal cannot use.

    The base every Flex failure shares, here beside the reader so a reply it
    refuses is one. A caller reads the stop by its `cause` (`jobs.cause_of`),
    not by this type, so a subclass that is a different stop names its own.
    """

    cause = Cause.REFUSED


class StatementUnreadable(FlexError):
    """A response body or an archived file that is not a reply we can read.

    A `FlexError`, so a run that meets it reads it as a refusal. Raised by
    `read_header` and by `read_reply`, which the fetch runs BEFORE the body is
    archived or the cooldown stamped (archived, a reply the ingest refuses would
    halt `optjournal ingest` at that file on every run), and the ingest runs for a
    file already on disk, so a caller can skip it with one line rather than a
    parser traceback.
    """


@dataclass(frozen=True, slots=True)
class StatementMeta:
    """What one statement block says about itself: the provenance of its rows.

    Not a section, and not data the journal reports on -- it is the audit trail
    that answers "where did this row come from": `ingest` stores one `statements`
    row per block. The archive names, orders and finds its files by the first
    block's (`read_header`).

    The digest, the asset filter and the base currency are the JOURNAL's facts
    about the file, not the block's, so they are not here: `ingest` hashes the
    bytes it read, stores every category, and takes the base currency the
    statement states or, for a confirm that states none, its own.
    """

    #: Which of the two replies the block is in.
    kind: ibkr.ReplyKind
    account_id: str
    from_date: str
    to_date: str
    #: When the broker generated the file, if it says. IBKR does; it is what makes
    #: "this statement is a day stale" answerable without refetching.
    when_generated: str | None
    #: The day the account was opened, which an Activity Statement's
    #: AccountInformation states and a confirm does not.
    date_opened: str | None


@dataclass(frozen=True, slots=True)
class Block:
    """One FlexStatement: what it says about itself, and its rows in document order.

    A fill and a cash row carry the block's account, a position and a NAV row
    their own, and a contract definition none. A Trade Confirmation's blocks hold
    fills only.
    """

    meta: StatementMeta
    fills: tuple[NormalisedFill, ...]
    cash: tuple[NormalisedCash, ...] = ()
    positions: tuple[NormalisedPosition, ...] = ()
    securities: tuple[NormalisedSecurity, ...] = ()
    navs: tuple[NormalisedNav, ...] = ()


@dataclass(frozen=True, slots=True)
class Statement:
    """One Flex reply: every section the journal stores from it, block by block."""

    #: The account's base currency as an Activity Statement states it. A Trade
    #: Confirmation states none: the journal supplies its own.
    base_currency: str | None
    blocks: tuple[Block, ...]
    #: How many rows each section holds, by tag, over every block.
    sections: dict[str, int]
    #: The rows left out for a field their table requires, one line per field.
    warnings: tuple[str, ...]


def read_statement(path: Path) -> Statement:
    """The Activity Statement archived at `path`. See `read_reply`."""
    return read_reply(read_archived(path), expect=ibkr.ACTIVITY, source=path.name)


def read_archived(path: Path) -> bytes:
    """The bytes archived at `path`. Raises `StatementUnreadable`, naming the file,
    when they cannot be read."""
    try:
        return path.read_bytes()
    except OSError as exc:
        raise StatementUnreadable(f"{path.name} cannot be read: {exc}") from exc


#: What the parser raises for bytes it cannot read as XML: malformed markup, and a
#: declared encoding it has no codec for (LookupError) or does not support (a
#: multi-byte one, ValueError).
_NOT_XML = (ET.ParseError, LookupError, ValueError)


def read_header(path: Path) -> StatementMeta:
    """The first block's header of the reply archived at `path`, read no further:
    the reply's kind and the block's account, period and opening day.

    Raises `StatementUnreadable`, naming the file, when the file cannot be read or
    its header is not one `read_reply` would accept.
    """
    root = block = info = None
    try:
        for event, element in _events(path):
            if root is None:
                root = element
            elif block is None:
                block = element if element.tag == "FlexStatement" else None
            elif event == "start" and element.tag == "AccountInformation":
                info = element
                break
            elif element is block:
                break
    except OSError as exc:
        raise StatementUnreadable(f"{path.name} cannot be read: {exc}") from exc
    except _NOT_XML as exc:
        raise StatementUnreadable(f"{path.name} is not readable XML: {exc}") from exc
    assert root is not None  # the parser raises on a document with no element
    stated = _stated_type(root, path.name)
    if (kind := _KINDS.get(stated)) is None:
        raise StatementUnreadable(f"{path.name} is a {stated!r} payload, not a Flex reply")
    if block is None:
        raise StatementUnreadable(f"{path.name} holds no FlexStatement")
    try:
        return _meta(block, kind, info)
    except ValueError as exc:
        raise StatementUnreadable(f"{path.name} could not be parsed: {exc}") from exc


def _events(path: Path) -> Iterator[tuple[Any, ...]]:
    """`path`'s parse events, read a kilobyte at a time: a header sits in a file's
    first kilobyte, and `archive.newest_statement` reads every statement's."""
    parser: ET.XMLPullParser[ET.Element] = ET.XMLPullParser(events=("start", "end"))
    with path.open("rb") as fh:
        while chunk := fh.read(1024):
            parser.feed(chunk)
            yield from parser.read_events()
    parser.close()
    yield from parser.read_events()


def read_reply(raw: bytes, *, expect: ibkr.ReplyKind, source: str) -> Statement:
    """`raw` read whole as a reply of kind `expect`, making no network request.

    The one validator: the fetch runs it on a reply before archiving it, and every
    read of an archived file runs it again. Raises `StatementUnreadable`, naming
    `source`, for anything that is not a reply of that kind the journal can store:
    malformed XML, another root, a type other than `expect` or none, no statement
    block, and for an Activity Statement no stated base currency or a row in
    another currency with no rate, or a value present that does not parse.
    """
    try:
        root = ET.fromstring(raw)
    except _NOT_XML as exc:
        raise StatementUnreadable(f"{source} is not readable XML: {exc}") from exc
    _check_root(root, expect=expect, source=source)
    elements = root.findall("FlexStatements/FlexStatement")
    base = _base(elements, source) if expect is ibkr.ACTIVITY else None
    gaps = _Gaps()
    try:
        blocks = tuple(_activity_block(element, base, gaps) if base
                       else _confirm_block(element, gaps) for element in elements)
    except ValueError as exc:
        raise StatementUnreadable(f"{source} could not be parsed: {exc}") from exc
    if gaps.unrated:
        raise StatementUnreadable(
            f"{source} has rows in {', '.join(gaps.unrated)} in a currency other than "
            f"the base {base}, with no fxRateToBase to convert them. Enable FX "
            f"Rate To Base in those sections of the Activity Flex query "
            f"({ibkr.QUERY_PAGE}; Select All includes it), then "
            f"fetch again.")
    sections: Counter[str] = Counter()
    for element in elements:
        for child in element:
            sections[child.tag] += len(child)
    warnings = tuple(f"{n} {tag} row{'s' * (n > 1)} without {', '.join(absent)}: not stored"
                     for (tag, absent), n in gaps.dropped.items())
    return Statement(base, blocks, dict(sections), warnings)


#: The sections the reader models: it reads a block's header from
#: AccountInformation, the base currency from it or EquitySummaryInBase, and
#: stores the rows of the rest. Any other section a
#: reply holds is counted in `Statement.sections` and read no further.
SECTIONS = frozenset({"AccountInformation", "Trades", "CashTransactions", "OpenPositions",
                      "SecuritiesInfo", "EquitySummaryInBase", "TradeConfirms"})

#: The two replies by the type their root states.
_KINDS = {kind.query_type: kind for kind in (ibkr.ACTIVITY, ibkr.CONFIRM)}

#: Each query type as a refusal names it: (with an article, without).
_QUERY_NAMES = {
    ibkr.ACTIVITY.query_type: ("an Activity Statement", "Activity Statement"),
    ibkr.CONFIRM.query_type: ("a Trade Confirmation", "Trade Confirmation"),
}


def _stated_type(root: ET.Element, source: str) -> str:
    """The type a Flex document's root states, or `StatementUnreadable`.

    The type is required: every payload IBKR has sent carries one, and one
    without it is not known to be either reply.
    """
    if root.tag != "FlexQueryResponse":
        raise StatementUnreadable(
            f"{source} is a <{root.tag}> document, not a Flex statement")
    kind = _text(root.attrib, "type")
    if kind is None:
        raise StatementUnreadable(
            f"{source} states no type, so it is not known to be a Flex reply")
    return kind


def _check_root(root: ET.Element, *, expect: ibkr.ReplyKind, source: str) -> None:
    """Refuse a Flex document that is not a statement of the `expect` kind.

    A Trade Confirmation under the Activity query id would otherwise be archived
    and read as the newest statement.
    """
    want, want_bare = _QUERY_NAMES[expect.query_type]
    kind = _stated_type(root, source)
    if kind != expect.query_type:
        got, got_bare = _QUERY_NAMES.get(kind, (f"a {kind!r} payload", repr(kind)))
        raise StatementUnreadable(
            f"{source} is {got} (type {kind!r}), not {want} (type {expect.query_type!r}). "
            f"The query id looks like your {got_bare} query; this needs the "
            f"{want_bare} query's id."
        )
    if root.find("FlexStatements/FlexStatement") is None:
        raise StatementUnreadable(f"{source} holds no FlexStatement")


def _base(blocks: list[ET.Element], source: str) -> str:
    """The base currency `blocks` state, or `StatementUnreadable` naming what to enable.

    AccountInformation is where IBKR states it. EquitySummaryInBase rows carry the
    same code (every real statement agrees), so they answer when a query leaves
    AccountInformation out. With neither, the statement is refused rather than read
    in an assumed currency.
    """
    base = _stated_base(blocks)
    if not base:
        raise StatementUnreadable(
            f"{source} does not state the account's base currency: it has no "
            f"AccountInformation section. Enable Account Information in the "
            f"Activity Flex query ({ibkr.QUERY_PAGE}), "
            f"then fetch again.")
    return base


def _stated_base(blocks: list[ET.Element]) -> str | None:
    for name in ("AccountInformation", "EquitySummaryInBase"):
        for block in blocks:
            for child in (c for c in block if c.tag == name):
                rows = [child] if name == "AccountInformation" else list(child)
                for row in rows:
                    code = _code(row.attrib, "currency")
                    if code:
                        return code
    return None


def _meta(block: ET.Element, kind: ibkr.ReplyKind,
          info: ET.Element | None) -> StatementMeta:
    """What a statement block says about itself, `info` being its AccountInformation."""
    values: dict[str, Any] = {
        "kind": kind,
        "account_id": _text(block.attrib, "accountId"),
        "from_date": _day(block.attrib, "fromDate"),
        "to_date": _day(block.attrib, "toDate"),
        "when_generated": _stamp(block.attrib, "whenGenerated"),
        "date_opened": None if info is None else _day(info.attrib, "dateOpened"),
    }
    if absent := _absent(StatementMeta, values):
        raise ValueError(f"a FlexStatement without {', '.join(absent)}")
    return StatementMeta(**values)


def _activity_block(element: ET.Element, base: str, gaps: _Gaps) -> Block:
    """One FlexStatement of an Activity Statement."""
    meta = _meta(element, ibkr.ACTIVITY, element.find("AccountInformation"))
    return Block(
        meta,
        fills=_rows(element, "Trades/Trade", NormalisedFill,
                    lambda attrs: _fill(attrs, meta.account_id, base), gaps),
        cash=_rows(element, "CashTransactions/CashTransaction", NormalisedCash,
                   lambda attrs: _cash(attrs, meta.account_id, base), gaps),
        positions=_rows(element, "OpenPositions/*", NormalisedPosition,
                        lambda attrs: _position(attrs, base), gaps),
        securities=_rows(element, "SecuritiesInfo/*", NormalisedSecurity, _security, gaps),
        navs=_rows(element, "EquitySummaryInBase/*", NormalisedNav,
                   lambda attrs: _nav(attrs, base), gaps),
    )


@dataclass(slots=True)
class _Gaps:
    """What one reply's rows lacked, over every block."""

    #: How many rows of each tag were left out, by the fields they had no value for.
    dropped: Counter[tuple[str, tuple[str, ...]]] = field(default_factory=Counter)
    #: The sections, in order, holding a row in another currency with no rate.
    unrated: list[str] = field(default_factory=list)


def _rows[S](element: ET.Element, path: str, shape: type[S],
             read: Callable[[dict[str, str]], dict[str, Any] | None],
             gaps: _Gaps) -> tuple[S, ...]:
    """Each row at `path` that `read` maps into `shape`. `read` gives None for a
    row that is not one of these. A row missing a field `shape` requires is left
    out and counted, and one with no rate marks its section, in `gaps`."""
    shaped = []
    for row in element.iterfind(path):
        try:
            values = read(row.attrib)
        except _NoRate:
            section = path.partition("/")[0]
            if section not in gaps.unrated:
                gaps.unrated.append(section)
            continue
        if values is None:
            continue
        if absent := _absent(shape, values):
            gaps.dropped[row.tag, absent] += 1
        else:
            shaped.append(shape(**values))
    return tuple(shaped)


def _absent(shape: type, values: dict[str, Any]) -> tuple[str, ...]:
    """The fields `shape` requires that `values` holds no value for."""
    return tuple(name for name in _required(shape) if values[name] is None)


@cache
def _required(shape: type) -> tuple[str, ...]:
    """The fields `shape` is typed to hold a value in, which its table requires."""
    return tuple(name for name, hint in get_type_hints(shape).items()
                 if type(None) not in get_args(hint))


# --- one attribute, as the journal stores it ---------------------------------


def _text(attrs: dict[str, str], name: str) -> str | None:
    """The attribute's text without the spaces around it, or None when it has none."""
    return (attrs.get(name) or "").strip() or None


def _code(attrs: dict[str, str], name: str) -> str | None:
    """One of IBKR's codes (a category, a currency, a right, a side) in upper case,
    as IBKR writes them, since the journal compares each exactly."""
    text = _text(attrs, name)
    return None if text is None else text.upper()


#: A decimal as IBKR writes one, once its thousands commas are gone. `float`
#: alone would also take `nan`, `inf` and `1_0`.
_DECIMAL = re.compile(r"[+-]?(\d+\.?\d*|\.\d+)")


def _number(attrs: dict[str, str], name: str) -> float | None:
    """The figure `attrs` states under `name`, None when it states none.

    A value present that is not a finite decimal raises `ValueError` naming the
    attribute, which `read_reply` turns into its refusal.
    """
    text = _text(attrs, name)
    if text is None or text == "N/A":
        return None
    plain = text.replace(",", "")
    if _DECIMAL.fullmatch(plain) and math.isfinite(value := float(plain)):
        return value
    raise ValueError(f"{name}={text!r} is not a number")


class _NoRate(Exception):
    """A row in a currency other than the base, stating no rate to it."""


def _rate(attrs: dict[str, str], base: str) -> float:
    """The rate IBKR states from the row's currency to the base. A row in the base
    may state none, its rate being 1; any other row without one raises `_NoRate`,
    since read at 1 it would book one currency's amounts as another's."""
    rate = _number(attrs, "fxRateToBase")
    if rate is None and _code(attrs, "currency") != base:
        raise _NoRate
    return rate or 1.0


def exact_quantity(value: float | None) -> int | float | None:
    """A count as the seam carries it: whole as `int`, a fraction as it is.

    One rule for every row that reads a count, so a 0.0007-share fill is never
    stored as 0 and a whole one is an exact integer.
    """
    if value is None:
        return None
    whole = int(round(value))
    return whole if abs(value - whole) < 1e-9 else value


def _day(attrs: dict[str, str], name: str) -> str | None:
    """`20260924` as `2026-09-24`."""
    return _when(attrs, name, clock.read_flex_day)


def _stamp(attrs: dict[str, str], name: str) -> str | None:
    """`20260924;101659` as `2026-09-24 10:16:59`."""
    return _when(attrs, name, clock.read_flex_stamp)


def _when(attrs: dict[str, str], name: str,
          parse: Callable[[str], date | datetime]) -> str | None:
    text = _text(attrs, name)
    if text is None or text in _NO_DAY:
        return None
    try:
        return str(parse(text))
    except ValueError:
        raise ValueError(f"{name}={text!r} is not a date") from None


#: What IBKR writes in a date it has none for.
_NO_DAY = ("0", "N/A")


def _codes(text: str | None) -> list[str]:
    """The codes in IBKR's code list, `AFx;P` or comma-separated."""
    return [code for code in (part.strip() for part in re.split("[;,]", text or "")) if code]


# --- an Activity Statement's rows ---------------------------------------------


def _fill(attrs: dict[str, str], account_id: str, base: str) -> dict[str, Any]:
    return dict(
        trade_id=_text(attrs, "tradeID"),
        ib_exec_id=_text(attrs, "ibExecID"),
        transaction_id=_text(attrs, "transactionID"),
        ib_order_id=_text(attrs, "ibOrderID"),
        account_id=account_id,
        trade_date=_day(attrs, "tradeDate"),
        date_time=_stamp(attrs, "dateTime"),
        asset_category=_code(attrs, "assetCategory"),
        symbol=_text(attrs, "symbol"),
        conid=_text(attrs, "conid"),
        underlying_symbol=_text(attrs, "underlyingSymbol"),
        underlying_conid=_text(attrs, "underlyingConid"),
        put_call=_code(attrs, "putCall"),
        strike=_number(attrs, "strike"),
        expiry=_day(attrs, "expiry"),
        multiplier=_number(attrs, "multiplier"),
        buy_sell=_code(attrs, "buySell"),
        open_close=_split_code(_text(attrs, "openCloseIndicator"))[0],
        notes=ibkr.join_codes(_codes(_text(attrs, "notes"))),
        level_of_detail=_text(attrs, "levelOfDetail"),
        quantity=exact_quantity(_number(attrs, "quantity")),
        trade_price=_number(attrs, "tradePrice"),
        currency=_code(attrs, "currency"),
        fx_rate_to_base=_rate(attrs, base),
        proceeds=_number(attrs, "proceeds"),
        ib_commission=_number(attrs, "ibCommission"),
        ib_commission_currency=_code(attrs, "ibCommissionCurrency"),
        taxes=_number(attrs, "taxes"),
        fifo_pnl_realized=_number(attrs, "fifoPnlRealized"),
        mtm_pnl=_number(attrs, "mtmPnl"),
        raw=dict(attrs),
    )


def _cash(attrs: dict[str, str], account_id: str, base: str) -> dict[str, Any]:
    kind = _text(attrs, "type")
    return dict(
        transaction_id=_text(attrs, "transactionID"),
        account_id=account_id,
        type=ibkr.CASH_TYPE_SPELLINGS.get(kind, kind) if kind else None,
        date_time=_stamp(attrs, "dateTime"),
        settle_date=_day(attrs, "settleDate"),
        description=_text(attrs, "description"),
        symbol=_text(attrs, "symbol"),
        conid=_text(attrs, "conid"),
        amount=_number(attrs, "amount"),
        currency=_code(attrs, "currency"),
        fx_rate_to_base=_rate(attrs, base),
        raw=dict(attrs),
    )


def _position(row: dict[str, str], base: str) -> dict[str, Any] | None:
    # The query's Lot option adds a LOT row per opening under the SUMMARY row's
    # key, and read, the last lot would overwrite the position.
    if (_text(row, "levelOfDetail") or "SUMMARY") != "SUMMARY":
        return None
    return dict(
        conid=_text(row, "conid"),
        account_id=_text(row, "accountId"),
        report_date=_day(row, "reportDate"),
        symbol=_text(row, "symbol"),
        asset_category=_code(row, "assetCategory"),
        underlying_symbol=_text(row, "underlyingSymbol"),
        put_call=_code(row, "putCall"),
        strike=_number(row, "strike"),
        expiry=_day(row, "expiry"),
        multiplier=_number(row, "multiplier"),
        position=exact_quantity(_number(row, "position")),
        mark_price=_number(row, "markPrice"),
        position_value=_number(row, "positionValue"),
        cost_basis_money=_number(row, "costBasisMoney"),
        cost_basis_price=_number(row, "costBasisPrice"),
        fifo_pnl_unrealized=_number(row, "fifoPnlUnrealized"),
        side=_text(row, "side"),
        open_date_time=_stamp(row, "openDateTime"),
        currency=_code(row, "currency"),
        fx_rate_to_base=_rate(row, base),
        raw=dict(row),
    )


def _security(row: dict[str, str]) -> dict[str, Any]:
    return dict(
        conid=_text(row, "conid"),
        symbol=_text(row, "symbol"),
        description=_text(row, "description"),
        asset_category=_code(row, "assetCategory"),
        sub_category=_text(row, "subCategory"),
        currency=_code(row, "currency"),
        multiplier=_number(row, "multiplier"),
        strike=_number(row, "strike"),
        expiry=_day(row, "expiry"),
        put_call=_code(row, "putCall"),
        underlying_conid=_text(row, "underlyingConid"),
        underlying_symbol=_text(row, "underlyingSymbol"),
        isin=_text(row, "isin"),
        listing_exchange=_text(row, "listingExchange"),
        raw=dict(row),
    )


def _nav(row: dict[str, str], base: str) -> dict[str, Any]:
    return dict(
        report_date=_day(row, "reportDate"),
        account_id=_text(row, "accountId"),
        currency=base,
        total_base=_combined(row, "total"),
        cash_base=_combined(row, "cash"),
        stock_base=_combined(row, "stock"),
        options_base=_combined(row, "options"),
        raw=dict(row),
    )


def _combined(row: dict[str, str], name: str) -> float | None:
    """A figure IBKR reports either whole or split into long/short halves.

    Some Flex deployments emit `cash`, others `cashLong`/`cashShort`. Both are
    accepted, and a row carrying neither yields None rather than 0.0 -- absent and
    zero are different claims about an account.
    """
    whole = _number(row, name)
    if whole is not None:
        return whole
    long_, short = _number(row, f"{name}Long"), _number(row, f"{name}Short")
    if long_ is None and short is None:
        return None
    return (long_ or 0.0) + (short or 0.0)


# --- a Trade Confirmation's rows ----------------------------------------------
#
# Verified against a real payload (82 attributes, 2026-09-24) rather than inferred
# from documentation: a confirm carries no `fxRateToBase`, so its fills come out
# with no rate and the journal estimates one (`estimate.py`); no
# `transactionID`, IBKR's settled-record id, which a same-session fill does not
# have yet; and no realised P&L, MTM or cost basis, which is why the Activity
# Statement outranks it. `proceeds`, `accountId`, `currency` and `assetCategory`
# use the Activity Statement's own names.

#: The only `levelOfDetail` the confirm map reads.
#:
#: `<TradeConfirms>` can hold four row element types -- `TradeConfirm`, `Order`,
#: `SymbolSummary`, `AssetSummary` -- and in a real payload the `Order` rows carry
#: the SAME attributes as the executions and differ only in this field. Filtering
#: on the element name would therefore double-count every fill whose query has
#: order-level detail enabled. Filtering on the level cannot.
_EXECUTION_DETAIL = "EXECUTION"


def _confirm_block(element: ET.Element, gaps: _Gaps) -> Block:
    """One FlexStatement of a Trade Confirmation: its executions."""
    meta = _meta(element, ibkr.CONFIRM, None)
    return Block(meta, _rows(element, "TradeConfirms/*", NormalisedFill,
                             lambda attrs: _confirm_fill(attrs, meta.account_id), gaps))


def _confirm_fill(attrs: dict[str, str], account_id: str) -> dict[str, Any] | None:
    """One `<TradeConfirm>` execution, or None for a row that is not one.

    The attribute names are the confirm's own, which diverge from the Activity
    statement's -- `price` not `tradePrice`, `commission` not `ibCommission`,
    `commissionCurrency` not `ibCommissionCurrency`, `tax` not `taxes`, `code` not
    `notes`, `execID` not `ibExecID`, `orderID` not `ibOrderID`, and no
    `openCloseIndicator` at all -- each confirmed against a real payload.
    """
    if _text(attrs, "levelOfDetail") != _EXECUTION_DETAIL:
        return None
    open_close, notes = _split_code(_text(attrs, "code"))
    return dict(
        trade_id=_text(attrs, "tradeID"),
        ib_exec_id=_text(attrs, "execID"),
        transaction_id=None,
        ib_order_id=_text(attrs, "orderID"),
        account_id=account_id,
        trade_date=_day(attrs, "tradeDate"),
        date_time=_stamp(attrs, "dateTime"),
        asset_category=_code(attrs, "assetCategory"),
        symbol=_text(attrs, "symbol"),
        conid=_text(attrs, "conid"),
        underlying_symbol=_text(attrs, "underlyingSymbol"),
        underlying_conid=_text(attrs, "underlyingConid"),
        put_call=_code(attrs, "putCall"),
        strike=_number(attrs, "strike"),
        expiry=_day(attrs, "expiry"),
        multiplier=_number(attrs, "multiplier"),
        buy_sell=_code(attrs, "buySell"),
        open_close=open_close,
        notes=notes,
        level_of_detail=_text(attrs, "levelOfDetail"),
        quantity=exact_quantity(_number(attrs, "quantity")),
        trade_price=_number(attrs, "price"),
        currency=_code(attrs, "currency"),
        fx_rate_to_base=None,
        proceeds=_number(attrs, "proceeds"),
        ib_commission=_number(attrs, "commission"),
        ib_commission_currency=_code(attrs, "commissionCurrency"),
        taxes=_number(attrs, "tax"),
        fifo_pnl_realized=None,
        mtm_pnl=None,
        raw=dict(attrs),
    )


def _split_code(code: str | None) -> tuple[str | None, str | None]:
    """IBKR's codes as (open_close, notes): the open/close marker, read as a code
    in upper case (`_code`), and the note codes as stated. A confirm states both in
    `code`, and the Activity Statement the marker alone, in `openCloseIndicator`.

    Two columns rather than one string because that is what the rest of this
    journal reads: `history.py` tests `open_close`, and a reader filtering on
    notes='O' would find nothing on an activity row. A fill through zero carries
    both markers, stored as "C;O" as the Activity Statement states it.
    """
    parts = _codes(code)
    markers = [p for p in parts if p.upper() in (ibkr.OPEN, ibkr.CLOSE)]
    return (ibkr.join_codes(p.upper() for p in markers),
            ibkr.join_codes(p for p in parts if p not in markers))


class BlockSummary(TypedDict):
    """One account block of a statement, counted (`summary_data`)."""

    account_id: str
    from_date: str
    to_date: str
    trades: int
    by_asset: dict[str, int]
    by_open_close: dict[str, int]
    by_buy_sell: dict[str, int]
    distinct_orders: int
    underlyings: int
    cash_transactions: int
    cash_by_type: dict[str, int]


class StatementSummary(TypedDict):
    """A parsed statement's structure, as `show` and `fetch` report it."""

    statements: list[BlockSummary]
    unmodelled_sections: dict[str, int]


def summary_data(stmt: Statement) -> StatementSummary:
    """Structural summary of a parsed statement, as `show` and `fetch` report it.
    No monetary values."""
    statements: list[BlockSummary] = []
    for block in stmt.blocks:
        meta, trades, cash = block.meta, block.fills, block.cash
        statements.append(
            {
                "account_id": meta.account_id,
                "from_date": meta.from_date,
                "to_date": meta.to_date,
                "trades": len(trades),
                "by_asset": dict(Counter(t.asset_category for t in trades)),
                "by_open_close": dict(Counter(t.open_close or "-" for t in trades)),
                "by_buy_sell": dict(Counter(t.buy_sell or "-" for t in trades)),
                "distinct_orders": len({t.ib_order_id for t in trades if t.ib_order_id}),
                "underlyings": len({underlying(t.underlying_symbol, t.symbol)
                                    for t in trades}),
                "cash_transactions": len(cash),
                "cash_by_type": dict(Counter(c.type for c in cash)),
            }
        )
    return {"statements": statements, "unmodelled_sections": {
        tag: n for tag, n in stmt.sections.items() if n and tag not in SECTIONS}}
