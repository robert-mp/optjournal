"""What the trader intended, which no statement records.

Everything else in this database is re-derivable. Delete `journal.db`, re-ingest
`raw/`, and the trades, the positions, the episodes, the campaigns and every
statistic come back identical -- that is the whole design, and it is why nothing
here caches a derived figure. A PLAN is different: it existed for a few seconds
in someone's head before an order went out, and no Flex query has ever carried
it. These rows are the only ones a lost file actually loses.

An optional broker delta records what the trader saw on a specific option leg
and when. A replay computes its own model delta independently. A reason for a
roll belongs to that event and follows a fill from the event through regrouping.

KEYED ON A FILL. The unit a reader journals is the DECISION (a strangle is one
entry, and a roll continues it rather than starting a second), and that is
`campaigns.Campaign`. But a campaign is rebuilt on every ingest from a 90-second
clustering heuristic, and so are the episodes it holds, so keying notes on any
of that would lose them the first time a
roll changed a grouping. A new row is filed under `t:` and the card's first fill
(`Campaign.key`): a fill is in exactly one card, so the row stays with the
decision it was written about while cards merge, split and gain fills. A row
stored under an ORDER id is filed under the fill that id named when the journal
is opened (`db._rekey_released`). `campaigns`' docstring states the rule.

A row can still match no card, where a later statement or a history import
regrouped the fills it was filed under; so an entry also records the
underlying and the open date it was written against, and `cards.shown` lists any
row no card shows. The row then reads as "the META decision opened 2026-08-03".
Losing a reader's own writing silently is the one failure this table may not
have.

The one other thing here is a LINK: the reader saying two cards were one
decision when the 90-second window could not see it, a roll closed one day and
reopened the next. It is intent for the same reason a plan is. No statement
records that the second trade continued the first.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, NamedTuple, TypedDict, cast

from optjournal import clock
from optjournal.config import Refused
from optjournal.db import upsert
from optjournal.fills import JournalKey, fill_of, id_order

#: Answers to "did you follow the plan", each with the label every surface names
#: it by. THREE values, not a boolean: a trade taken off at target never reached
#: its invalidation, so "there was no loss exit to follow" is a real answer and
#: storing it as False would count a winner as discipline broken -- which is the
#: exact statistic this table exists to make trustworthy.
ADHERENCE: dict[str, str] = {"yes": "yes", "no": "no", "na": "N/A"}

#: The answer that breaks a plan, from either half, and the one that holds it
#: where neither half broke it. Anything else leaves the plan unreviewed, which is
#: not the same as held.
BREAKS, HOLDS = "no", "yes"


class Trigger(NamedTuple):
    """One exit trigger's words: its label, and the short form a closed card's tap
    shows in a row of chips."""

    label: str
    tap: str


#: Why the trade actually came off. A FIXED LIST because the question a journal
#: exists to answer is "how often do I close on a time stop rather than at
#: target", and free text cannot be grouped. `other` carries its own text field
#: so the list can stay short without forcing a wrong choice.
#:
#: Each name is the reason a desk would give, not a price movement: "the position
#: went against me" is not a trigger, it is what a trigger reacts to.
TRIGGERS: dict[str, Trigger] = {
    "target": Trigger("Hit the profit target", "target"),
    "time": Trigger("Time-based (approaching expiry)", "time"),
    "max_loss": Trigger("Hit the maximum loss", "max loss"),
    "tested": Trigger("Tested side went in the money", "tested"),
    "external": Trigger("External (earnings, news, macro)", "external news"),
    "assigned": Trigger("Assigned or expired, not closed by me", "assigned or expired"),
    "other": Trigger("Other", "other"),
}


@dataclass(frozen=True, slots=True)
class Field:
    """One writable field, as the write-up form asks it."""

    name: str
    #: The moment it belongs to: `entry`, written before the outcome is known, or
    #: `close`, the review.
    at: Literal["entry", "close"]
    label: str
    #: How it is answered: free `text`, one of `ADHERENCE` (`choice`), or one of
    #: `TRIGGERS` (`trigger`), which a closed card's tap answers.
    kind: Literal["text", "choice", "trigger"]
    hint: str = ""


#: Every writable field, in the order the form asks them, each why-not beside the
#: answer it explains.
FORM: tuple[Field, ...] = (
    Field("plan_target", "entry", "Exit plan — target", "text",
          "Where this comes off in profit. Written before the trade, so the version "
          "you can trust."),
    Field("plan_invalidation", "entry", "Exit plan — invalidation", "text",
          "What would say the idea was wrong. Not a price you fear: a condition you "
          "would act on."),
    Field("entry_note", "entry", "Why this trade", "text"),
    Field("followed_target", "close", "Followed the target plan?", "choice"),
    Field("why_not_target", "close", "If not, why", "text"),
    Field("followed_invalidation", "close", "Followed the invalidation plan?", "choice",
          "N/A is a real answer: a trade taken off at target never reached it."),
    Field("why_not_invalidation", "close", "If not, why", "text"),
    Field("exit_trigger", "close", "What actually took it off", "trigger"),
    Field("exit_trigger_other", "close", "Other — what", "text"),
    Field("lessons", "close", "Key lessons", "text"),
    Field("close_note", "close", "Closing notes", "text"),
)

#: Columns a caller may write. The key columns are absent on purpose: they come
#: from the campaign, not from the form, so a request cannot silently re-point an
#: entry at another decision.
FIELDS: tuple[str, ...] = tuple(f.name for f in FORM)

#: Why a position held only as a snapshot cannot be written up: an entry is filed
#: under a fill, and it has none. What `save` and the journal write refuse with.
UNFILED = ("this position has no fills in the archive, only a snapshot, so there is "
           "no fill to file a journal entry under.")


class EntryData(TypedDict):
    """One decision's journal row on the wire (`Entry.payload`): what it is filed
    under, when it was written, and every field of `FORM` by its name."""

    key: list[str]
    fill: str | None
    order: str | None
    underlying: str | None
    opened_on: str | None
    updated_ts: int | None
    filled: int
    written: int
    plan_target: str | None
    plan_invalidation: str | None
    entry_note: str | None
    followed_target: str | None
    why_not_target: str | None
    followed_invalidation: str | None
    why_not_invalidation: str | None
    exit_trigger: str | None
    exit_trigger_other: str | None
    lessons: str | None
    close_note: str | None


@dataclass(frozen=True, slots=True)
class Entry:
    """One decision's journal row, as stored."""

    key: JournalKey
    underlying_symbol: str | None
    opened_on: str | None
    created_at: str
    updated_at: str
    #: The written fields, `FIELDS` keys to text. Absent keys were never written;
    #: a present key holding None was cleared.
    values: dict[str, Any]

    def payload(self) -> EntryData:
        updated = clock.parse_stamp(self.updated_at)
        fill = fill_of(self.key.filed)
        # The form's fields are `FORM`'s, which `EntryData` lists by name.
        return cast(EntryData, {
            # What the page names this row by when it writes to the card showing it.
            "key": list(self.key),
            # What the row is filed under, read here once: the fill, or the order
            # id a row keeps where `db._rekey_released` found no fill on record.
            "fill": fill,
            "order": None if fill is not None else self.key.filed,
            "underlying": self.underlying_symbol,
            "opened_on": self.opened_on,
            "updated_ts": None if updated is None else int(updated.timestamp()),
            "filled": filled(self.values),
            "written": written(self.values),
            **{k: self.values.get(k) for k in FIELDS},
        })


def filled(values: Mapping[str, Any]) -> int:
    """How many fields `values` holds words in, the trigger among them: what says
    an open card is written up, whose form asks the trigger beside the rest."""
    return sum(values.get(f.name) not in (None, "") for f in FORM)


def written(values: Mapping[str, Any]) -> int:
    """How many fields `values` holds words in: every field but the trigger, which a
    closed card's tap answers. What says a closed card is written up, on its badge
    and in the review."""
    return sum(f.kind != "trigger" and values.get(f.name) not in (None, "") for f in FORM)


def _clean(value: Any) -> str | None:
    """Text as stored: stripped, and empty becomes None.

    One rule for every field, so a cleared textarea and an untouched one are the
    same absence. `''` and `None` would otherwise both mean "nothing written"
    while comparing unequal, and whether `save` deletes an emptied entry would
    then depend on which surface did the writing.
    """
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _validated(values: dict[str, Any]) -> dict[str, str | None]:
    """The writable fields, cleaned, with the two enumerations checked.

    Raises rather than coercing an unknown enum value to None: a caller sending
    `followed_target='true'` has a bug, and quietly storing "not answered"
    would make the adherence count wrong in the reassuring direction, which is
    the direction nobody audits.
    """
    unknown = sorted(set(values) - set(FIELDS))
    if unknown:
        raise Refused("journal", f"not journal fields: {unknown}. Writable: "
                                 f"{sorted(FIELDS)}.")

    out = {k: _clean(v) for k, v in values.items()}
    for f in FORM:
        answer = out.get(f.name)
        if answer is None:
            continue
        if f.kind == "choice" and answer not in ADHERENCE:
            raise Refused("journal", f"{f.name}={answer!r} is not one of {list(ADHERENCE)}.")
        if f.kind == "trigger" and answer not in TRIGGERS:
            raise Refused("journal", f"{f.name}={answer!r} is not one of "
                                     f"{sorted(TRIGGERS)}.")
    return out


def _row_to_entry(row: sqlite3.Row) -> Entry:
    return Entry(
        key=JournalKey(row["account_id"], str(row["anchor_order_id"])),
        underlying_symbol=row["underlying_symbol"],
        opened_on=row["opened_on"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        values={k: row[k] for k in FIELDS},
    )


def entry_for(conn: sqlite3.Connection, key: JournalKey) -> Entry | None:
    """The entry filed under `key`, or None."""
    row = conn.execute(
        "SELECT * FROM journal_entries WHERE account_id = ? AND anchor_order_id = ?",
        key).fetchone()
    return None if row is None else _row_to_entry(row)


def entries(conn: sqlite3.Connection) -> dict[JournalKey, Entry]:
    """Every entry, by its key.

    A dict rather than a list because every caller is answering "does THIS
    decision have an entry" for a page full of decisions, and one query plus a
    lookup is what keeps that off the N+1 path the Trades tab would otherwise
    take.
    """
    out = {}
    for row in conn.execute("SELECT * FROM journal_entries"):
        entry = _row_to_entry(row)
        out[entry.key] = entry
    return out


class BrokerDelta(NamedTuple):
    """The broker's long-contract delta and the UTC instant at which it was seen."""

    delta: float
    observed_at: str


@dataclass(frozen=True, slots=True)
class EventNotes:
    reasons: dict[tuple[str, str], str]
    deltas: dict[tuple[str, str], BrokerDelta]


def event_notes(conn: sqlite3.Connection) -> EventNotes:
    """User observations indexed by account and execution, independent of card grouping."""
    return EventNotes(
        {(a, t): reason for a, t, reason in conn.execute(
            "SELECT account_id, trade_id, reason FROM journal_roll_reasons")},
        {(a, t): BrokerDelta(delta, at) for a, t, delta, at in conn.execute(
            "SELECT account_id, trade_id, delta, observed_at FROM journal_leg_deltas")},
    )


def queue_prompts(conn: sqlite3.Connection, fill_ids: Iterable[str]) -> None:
    """Queue opening option executions newly inserted by a live collection."""
    conn.executemany(
        "INSERT OR IGNORE INTO journal_prompt_fills (broker, trade_id)"
        " SELECT broker, trade_id FROM trades WHERE trade_id=? AND asset_category='OPT'"
        " AND instr(';' || open_close || ';', ';O;') > 0", ((fill,) for fill in fill_ids))


def dismiss_prompts(conn: sqlite3.Connection, fill_ids: Iterable[str]) -> None:
    conn.executemany("DELETE FROM journal_prompt_fills WHERE trade_id=?",
                     ((fill,) for fill in fill_ids))


def record_reason(conn: sqlite3.Connection, account: str, fill: str, reason: str) -> None:
    if reason := reason.strip():
        upsert(conn, "journal_roll_reasons",
               {"account_id": account, "trade_id": fill, "reason": reason},
               key=("broker", "account_id", "trade_id"), update=("reason",))
    else:
        conn.execute("DELETE FROM journal_roll_reasons WHERE account_id=? AND trade_id=?",
                     (account, fill))


def record_delta(conn: sqlite3.Connection, account: str, fill: str, right: str,
                 value: str, observed_at: str) -> None:
    """Set or clear the number and its observation time together."""
    if not value.strip() and not observed_at.strip():
        conn.execute("DELETE FROM journal_leg_deltas WHERE account_id=? AND trade_id=?",
                     (account, fill))
        return
    low, high = (0, 1) if right == "C" else (-1, 0)
    try:
        delta = float(value)
    except ValueError:
        delta = float("nan")
    if not low <= delta <= high:
        raise Refused("journal", f"Enter the broker's per-contract delta between {low} and {high}.")
    instant = clock.parse_stored(observed_at.strip())
    if instant is None or instant.tzinfo is None:
        raise Refused("journal", "Enter the date, time and time zone of the broker observation.")
    try:
        stamp = clock.stamp(instant)
    except OverflowError as exc:
        raise Refused("journal", "The observation time is outside the supported range.") from exc
    upsert(conn, "journal_leg_deltas",
           {"account_id": account, "trade_id": fill, "delta": delta, "observed_at": stamp},
           key=("broker", "account_id", "trade_id"), update=("delta", "observed_at"))


def save(
    conn: sqlite3.Connection,
    key: JournalKey | None,
    *,
    values: dict[str, Any],
    underlying_symbol: str | None,
    opened_on: str | None,
) -> Entry | None:
    """Write one decision's entry, or delete it when nothing is left.

    Returns the stored entry, or None when the write emptied it. Saving an entry
    with every field blank DELETES rather than storing a row of nulls: an empty
    entry is indistinguishable from no entry to a reader, but would count as
    "journalled" in any completeness tally.

    `key=None` is the snapshot-only campaign -- no fills, so nothing to file
    under -- and raises rather than storing under a placeholder, because a
    placeholder would collide with the next such campaign.

    Merges into an existing row: only the keys present in `values` are touched,
    so the entry form and the close-review form can be separate surfaces without
    either blanking the other's fields. Passing a key with an empty value clears
    it, which is how a reader deletes a sentence they no longer stand behind.

    COLUMN-SCOPED: only the fields `values` carries are assigned on conflict, so
    a save never writes back a field it did not carry. Two saves of one entry at
    once (the server answers each request on its own thread) run one after the
    other, as every write unit does (`db.write`).

    `created_at` survives an update for the same reason `trades.first_seen_at`
    does: when the journal first gained this entry is a fact about the journal.
    """
    if key is None:
        raise Refused("journal", UNFILED)
    fields = _validated(values)
    stamp = clock.stamp()
    # `underlying_symbol` and `opened_on` ARE refreshed, since they describe
    # which decision the anchor currently belongs to and a corrected symbol
    # should reach the row that quotes it back.
    upsert(conn, "journal_entries", {
        "account_id": key.account_id, "anchor_order_id": key.filed,
        "underlying_symbol": underlying_symbol, "opened_on": opened_on,
        **{k: fields.get(k) for k in FIELDS}, "created_at": stamp, "updated_at": stamp,
    }, key=("broker", "account_id", "anchor_order_id"),
       update=("underlying_symbol", "opened_on", *fields, "updated_at"))
    empty = " AND ".join(f"COALESCE({k}, '') = ''" for k in FIELDS)
    conn.execute("DELETE FROM journal_entries WHERE account_id = ?"
                 f" AND anchor_order_id = ? AND {empty}", key)
    return entry_for(conn, key)


def splits(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """The close and open fill parts the trader marked as independent."""
    return [(row[0], row[1]) for row in conn.execute(
        "SELECT closed_fill, opened_fill FROM campaign_splits WHERE broker = 'ibkr'"
        " ORDER BY closed_fill, opened_fill")]


def links(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Every hand-made link, as `campaigns.link` takes them."""
    return [
        (row["order_id"], row["joins_order_id"])
        for row in conn.execute(
            "SELECT order_id, joins_order_id FROM campaign_links"
            " ORDER BY order_id, joins_order_id")
    ]


def link_pair(a: str, b: str) -> tuple[str, str]:
    """A hand link's one spelling, lower key first (`fills.id_order`)."""
    first, second = sorted((a, b), key=id_order)
    return first, second


def link(conn: sqlite3.Connection, a: str, b: str) -> None:
    """Record that the cards filed under `a` and `b` (`campaigns.Campaign.key`)
    were one decision. Idempotent."""
    pair = link_pair(a, b)
    upsert(conn, "campaign_links", {"order_id": pair[0], "joins_order_id": pair[1],
                                    "created_at": clock.stamp()},
           key=("broker", "order_id", "joins_order_id"))


def unlink(conn: sqlite3.Connection, a: str, b: str) -> bool:
    """Remove a link. True if a row went."""
    cur = conn.execute(
        "DELETE FROM campaign_links WHERE order_id = ? AND joins_order_id = ?",
        link_pair(a, b))
    return bool(cur.rowcount)
