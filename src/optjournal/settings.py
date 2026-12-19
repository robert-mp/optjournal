"""Preferences that outlive a process, and the one rule for reading them.

A journal has three kinds of configuration and only this module's kind is
persisted here:

* the SECRET (the Flex token) lives in the OS keyring, never on disk in this
  tree -- see `keychain.read_token`. This file keeps only when one was last
  stored (`token_stored`);
* the LAYOUT (where the database and archive are) is policy, not preference,
  and lives in `config.py`;
* everything else is a CHOICE a person made once and should not have to make
  again -- the Flex query id, the dashboard's tiles. That is this file.

Why a file at all, beside two other channels for the query id. `--query-id`
serves one command and `OPTJOURNAL_QUERY_ID` serves a shell that exported it,
and neither survives the case this exists for: someone who installed the
journal, entered their id once, and closed the terminal.

FAILS OPEN, ALWAYS. A damaged or unreadable settings file must never stop the
journal reading itself: every value here has a working default, the data is in
SQLite and `raw/`, and a preference file is a convenience. `read` therefore
treats any damage as absence -- the same rule `flex._read_state` follows for
the fetch sidecar, and for the same reason. A save does not: `update` merges
into what is stored, so it refuses to replace a file it cannot parse rather than
drop every preference a typo hid.

That is not in tension with the dev flag failing CLOSED. Failing open means
"fall back to the default", and the default for `dev` is off -- so a damaged
file reads as no preferences, `dev` finds no key, and the answer is False. One
rule, two safe outcomes: a missing query id is absence, and missing dev mode is
the shipped app.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, TypedDict

from optjournal import clock, ibkr
from optjournal.config import (
    CONFIRM_QUERY_ID_ENV,
    DEV_ENV,
    QUERY_ID_ENV,
    Home,
    RefusalKind,
    Refused,
)
from optjournal.locks import LockTimeout, locked, write_atomic

log = logging.getLogger(__name__)

#: The keys the settings page may write, in the order a save checks them.
#:
#: `dev` is not one of them. It is writable to the FILE (a hand edit, or
#: `update(dev=True)`), but `web._settings` reads these keys from a save's body
#: and nothing else, so the unauthenticated HTTP surface cannot turn dev mode on:
#: it is set out-of-band (`Settings.dev`).
PAGE_KEYS = ("query_id", "confirm_query_id", "tiles", "journal_prompts")

#: The variable each query id is read from, the precedence's environment step.
_ENVS = {"query_id": QUERY_ID_ENV, "confirm_query_id": CONFIRM_QUERY_ID_ENV}

#: Keys this module will write. A fixed set rather than a free-form dict, so a
#: typo becomes an error at the call site instead of a preference that silently
#: never applies -- the failure mode a settings file invites.
_KEYS = frozenset({*PAGE_KEYS, "dev", "token_saved"})

#: How many digits a Flex query id may have, which the page's field is sent.
QUERY_ID_LENGTH = 32
#: A Flex query id as Client Portal shows it: ASCII digits, and not many.
#: Spelled `[0-9]` rather than `\d` or `str.isdigit()`, both of which also
#: accept superscripts and other scripts' digits ("²³", "١٢٣") that IBKR can
#: only refuse.
_QUERY_ID_OK = re.compile(rf"[0-9]{{1,{QUERY_ID_LENGTH}}}")

#: The dashboard's tiles, in default order. The page is sent them with the step
#: and the default (`Settings.state_data`) and keeps only a label and a renderer per
#: key, which tests/test_web.py holds to this list.
DASHBOARD_TILES = (
    "net_pnl", "trades", "win_rate", "profit_factor",
    "wins", "losses", "avg_win", "avg_loss",
    "commissions", "avg_pnl", "gain", "open_premium",
    "open_positions", "green_days", "red_days", "orders",
    "best_strategy", "worst_strategy", "largest_win", "largest_loss",
)
#: The visible count must be a multiple of this, because `.stats` runs 4, 2 and 1
#: columns and any other count leaves an empty cell. Those columns are the one
#: other copy, in app.css, which cannot read it: tests/test_web.py holds the two
#: together.
TILE_STEP = 4
#: What the page shows when nothing is stored. A stored copy of it is stored as
#: absence instead, so a later change to the default reaches every reader who
#: never chose.
TILE_DEFAULT = DASHBOARD_TILES[:12]


#: The same guard inside one process. `locks.locked` would serialise threads as
#: well, by polling; this makes two saves from one server wait on each other
#: directly.
_WRITE_LOCK = threading.Lock()


class Source(StrEnum):
    """Which step of the precedence supplies a value (`read`)."""

    ARGUMENT = "argument"          # given on the command line
    ENVIRONMENT = "environment"    # an exported variable
    STORED = "stored"              # the settings file
    UNSET = "unset"                # none of them


@dataclass(frozen=True)
class Resolved:
    """A value in force, and the step of the precedence that supplied it."""

    value: str | None
    source: Source

    @property
    def outranks_stored(self) -> bool:
        """Whether a step above the settings file supplies it, so saving one there
        would not take effect."""
        return self.source in (Source.ARGUMENT, Source.ENVIRONMENT)


def _outranked(key: str, resolved: Resolved) -> str | None:
    """Why the query id `key`, in force as `resolved`, cannot be saved from the
    page, or None when it can: the field's note, and the refusal of a save."""
    if not resolved.outranks_stored:
        return None
    where, then = (("the flag in `optjournal serve --query-id ID`", "Drop the flag")
                   if resolved.source is Source.ARGUMENT else
                   (f"${_ENVS[key]}", "Unset the variable"))
    return (f"This id comes from {where}, which outranks the one saved in Settings, so a "
            f"value saved here would not take effect. {then} to edit it from this page.")


class StateSettings(TypedDict):
    """`/api/state`'s `settings` block (`Settings.state_data`)."""

    query_id: str | None
    query_id_writable: bool
    #: Why the field is read-only (`_outranked`), None while it is writable.
    query_id_note: str | None
    confirm_query_id: str | None
    confirm_query_id_writable: bool
    confirm_query_id_note: str | None
    query_id_length: int
    tiles: list[str] | None
    journal_prompts: bool
    tile_keys: list[str]
    tile_step: int
    tile_default: list[str]
    token_page: str
    query_page: str


@dataclass(frozen=True)
class Settings:
    """Every preference of one journal, read once and resolved (`read`)."""

    #: The file's object as read: empty when there is no file or it is damaged.
    stored: Mapping[str, Any]
    #: The Activity Statement query's id.
    query_id: Resolved
    #: The Trade Confirmation query's id. Absent is a SUPPORTED state, and the
    #: common one: a journal with no confirm query configured simply has no
    #: intraday feed, and the job that polls it stays idle rather than failing.
    #: A second id rather than a mode on the first, because they are two saved
    #: queries returning two schemas: the Activity Statement is T+1 and settled,
    #: a confirm is same-session and provisional, and `ingest.SOURCE_RANK`
    #: decides which wins per fill.
    confirm_query_id: Resolved
    #: The dashboard tiles the reader chose to show, in order, or None for the
    #: default arrangement, which is stored as absence so a change to the default
    #: reaches everyone who never chose. Held to `update`'s rule as it is read,
    #: so the page is never handed a list it cannot draw.
    tiles: list[str] | None
    #: Whether developer-only surfaces are shown (`_dev`).
    dev: bool
    #: When a Flex token was last stored for this journal (`token_stored`), as an
    #: epoch: the reader's answer to a run refused over one before it.
    token_saved: int | None

    @property
    def journal_prompts(self) -> bool:
        return self.stored.get("journal_prompts") is True

    @property
    def collection_configured(self) -> bool:
        """Whether a statement query id is in force: what a sync needs before it
        can ask IBKR for anything."""
        return self.query_id.value is not None

    def refuse_outranked(self, keys: Collection[str]) -> None:
        """Refuse saving any of `keys` from the page that the command line or the
        environment supplies, which outranks a saved value, so the save would not
        take effect. The kind is the key, the field the page points at."""
        ids: dict[RefusalKind, Resolved] = {"query_id": self.query_id,
                                            "confirm_query_id": self.confirm_query_id}
        for key, resolved in ids.items():
            if key in keys and (why := _outranked(key, resolved)) is not None:
                raise Refused(key, f"{why} Nothing was saved.")

    def state_data(self) -> StateSettings:
        """`/api/state`'s `settings` block: what the page is told of the settings,
        with the vocabulary and the limits its fields need, so it holds no copy of
        a rule `update` keeps, and the token as unknown.

        Whether the page may write each effective id travels with it, and, where
        it may not, why, so the settings page offers to edit it only when editing
        would actually take effect. A `--query-id` flag or an exported variable
        outranks the stored setting (`read`), and a form that saved into a value
        something else overrides is a form that lies about having worked, so the
        save is refused too, in the same words (`refuse_outranked`).
        """
        # Deliberately NOT a keyring lookup. `keychain.read_token` reaches the OS
        # credential store, which is slow and blocks the call while it waits on an
        # unlock (measured in `keychain`) -- once per page load, on every tab. The
        # page asks `GET /api/settings/token` from a button instead, so the cost is
        # paid by someone who wants the answer. Where in IBKR the reader gets the
        # token and the query is IBKR's to name.
        return {"query_id": self.query_id.value,
                "query_id_writable": not self.query_id.outranks_stored,
                "query_id_note": _outranked("query_id", self.query_id),
                "confirm_query_id": self.confirm_query_id.value,
                "confirm_query_id_writable": not self.confirm_query_id.outranks_stored,
                "confirm_query_id_note": _outranked("confirm_query_id",
                                                    self.confirm_query_id),
                "query_id_length": QUERY_ID_LENGTH,
                "tiles": self.tiles, "tile_keys": list(DASHBOARD_TILES),
                "journal_prompts": self.journal_prompts,
                "tile_step": TILE_STEP, "tile_default": list(TILE_DEFAULT),
                "token_page": ibkr.TOKEN_PAGE, "query_page": ibkr.QUERY_PAGE}


def read(home: Home, *, query_id: str | None = None,
         confirm_query_id: str | None = None) -> Settings:
    """Every preference of the journal in `home` (`Home.settings`), resolved. A
    server reads it once per request and per job run, so one payload never mixes
    two saves and an id saved from the settings page takes effect without a
    restart. `query_id` and `confirm_query_id` are the ids given on the command
    line, the first step of the precedence (`_resolve`).

    Absent, empty, malformed and not-an-object all answer the same way, because
    the caller's next move is identical in every case: use the default.

    `utf-8-sig` so a byte order mark is read past rather than read as damage:
    Windows Notepad writes one, and treating a hand-edited file as empty would
    show every setting as unset.
    """
    stored = _parsed(home) or {}
    return Settings(
        stored=stored,
        query_id=_resolve(query_id, _ENVS["query_id"], stored.get("query_id")),
        confirm_query_id=_resolve(confirm_query_id, _ENVS["confirm_query_id"],
                                  stored.get("confirm_query_id")),
        tiles=_tiles(stored.get("tiles")),
        dev=_dev(stored),
        token_saved=_saved(stored),
    )


def _saved(stored: Mapping[str, Any]) -> int | None:
    """`token_saved` as an epoch, or None where it is absent or not a stamp."""
    saved = clock.parse_stamp(str(stored.get("token_saved") or ""))
    return None if saved is None else int(saved.timestamp())


def token_stored(home: Home) -> None:
    """Record that a Flex token was stored for the journal in `home` just now
    (`Settings.token_saved`), as the page's Save and `optjournal setup` do. A file
    this cannot write, or that another holds past the lock's wait, leaves the
    collection status asking for a token until a run shows the stored one works,
    which is all it costs, so the store stands."""
    try:
        update(home, token_saved=clock.stamp())
    except (OSError, Refused, LockTimeout) as exc:
        log.warning("could not record that a token was stored: %s", exc)


def _parsed(home: Home) -> dict[str, Any] | None:
    """The settings file's object, empty when there is no file, or None when
    there is one that cannot be read as an object."""
    try:
        loaded = json.loads(home.settings.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return loaded if isinstance(loaded, dict) else None


def _tiles_problem(tiles: Any) -> str | None:
    """Why a tile list cannot be stored, or None when it can.

    A reason rather than a bool, because the page shows the server's message
    rather than guessing one -- the same arrangement as the query-id check. Every
    rule is one the grid or the page depends on: a known key renders, a repeated
    one would render twice, and a count off the step leaves a hole.
    """
    if not isinstance(tiles, list) or not all(isinstance(k, str) for k in tiles):
        return "tiles must be a list of tile names"
    unknown = sorted(set(tiles) - set(DASHBOARD_TILES))
    if unknown:
        return f"unknown tile(s): {', '.join(unknown)}"
    if len(set(tiles)) != len(tiles):
        return "a tile is listed twice"
    if len(tiles) % TILE_STEP:
        return (f"{len(tiles)} tiles leaves an empty cell in the grid; "
                f"show a multiple of {TILE_STEP}")
    return None


def _stored(key: str, value: Any) -> Any:
    """`value` as `update` stores it under `key`, None for absence, or a
    `Refused` whose kind is the key, the field the page points at.

    A query id is stripped and shape-checked, not verified: only IBKR can say
    whether a well-formed id exists, and one that does not simply fails the next
    fetch with a message that says so. Blank is absence, a real choice for the
    confirm query, whose absence turns the intraday poll off. An empty tile list
    is the reset, and the default arrangement is stored as absence too.
    """
    if key in ("query_id", "confirm_query_id"):
        text = str(value or "").strip()
        if text and not _QUERY_ID_OK.fullmatch(text):
            raise Refused("query_id" if key == "query_id" else "confirm_query_id",
                          f"{text!r} is not a Flex query id: Client Portal shows it as "
                          f"digits.")
        return text or None
    if key == "journal_prompts":
        if value is not None and not isinstance(value, bool):
            raise Refused("settings", "The new-trade journal prompt must be true or false.")
        return value or None
    if key == "tiles":
        if value in (None, []):
            return None
        problem = _tiles_problem(value)
        if problem:
            raise Refused("tiles", problem)
        return None if tuple(value) == TILE_DEFAULT else list(value)
    return value


def update(home: Home, **values: Any) -> None:
    """Merge `values` into the settings stored for `home`.

    MERGES rather than replaces, so writing one preference cannot drop another
    -- a settings page that saves the query id must not silently reset the
    dashboard tiles it was not asked about.

    A `None` value DELETES its key, which is how "back to the default" is
    spelled. Storing null instead would make every reader distinguish "chosen
    as empty" from "never chosen", and no caller wants that distinction.

    Each value is held to the rule the page holds it to (`_stored`), and a
    refusal stores nothing, so `optjournal setup` cannot save what the
    settings page would refuse. A file that is there but does not parse is
    refused too, and left as it is.

    The folder is created if it is missing: on a fresh machine the per-user
    home does not exist until something writes to it, and `optjournal setup`
    is usually that first write.

    The read, the merge and the write happen under one lock, a threading lock
    for this process and `locks.locked` for the others. The settings page saves
    each field on its own request, so two saves can overlap, and without the
    lock the second would merge into a copy read before the first had landed
    and drop its value.
    """
    unknown = sorted(set(values) - _KEYS)
    if unknown:
        raise ValueError(
            f"not settings this journal stores: {unknown}. Known keys: "
            f"{sorted(_KEYS)}"
        )
    values = {key: _stored(key, value) for key, value in values.items()}
    target = home.settings
    target.parent.mkdir(parents=True, exist_ok=True)
    with _WRITE_LOCK, locked(home.settings_lock):
        merged = _parsed(home)
        if merged is None:
            raise Refused("settings", f"{target} cannot be read as settings, so saving would "
                                      f"replace every preference in it. Fix or delete it, "
                                      f"then save again.")
        for key, value in values.items():
            if value is None:
                merged.pop(key, None)
            else:
                merged[key] = value
        # Whole or not at all: `read` would fail open on a torn file, so the
        # failure would be SILENT, every preference reset.
        write_atomic(target, (json.dumps(merged, indent=2, sort_keys=True) + "\n").encode())


def fallback(env: str) -> str:
    """What a query id argument falls back to (`_resolve`), as help text says it."""
    return f"falls back to ${env}, then to the one saved in Settings"


def _resolve(argument: Any, env: str, stored: Any) -> Resolved:
    """THE PRECEDENCE RULE, once: the argument, then `$env`, then the stored
    value, and the first that is not blank.

    That order is deliberate and each step earns its place. An ARGUMENT is what
    the person typed just now, so it wins. The ENVIRONMENT is what a cron or a
    shell session set for a reason, so it beats a file written weeks ago.
    The STORED setting is the fallback that makes the journal work at all after
    a terminal is closed -- and, being a file, it is the only one of the three a
    launchd agent can see.

    Blank at any level is absence, not a choice: `--query-id ''` and an
    exported-but-empty variable both mean "not set", and treating either as a
    real id would send IBKR a request for a query that cannot exist.

    The source names the step even when another holds the same value: saving a
    different id would not take effect, which is what the settings page needs to
    know before it offers the field.
    """
    for source, candidate in ((Source.ARGUMENT, argument),
                              (Source.ENVIRONMENT, os.environ.get(env)),
                              (Source.STORED, stored)):
        if candidate and str(candidate).strip():
            return Resolved(str(candidate).strip(), source)
    return Resolved(None, Source.UNSET)


def _truthy(value: Any) -> bool:
    """Only an explicit, recognised yes is True; everything else is False.

    This is the whole safety property of the dev flag. Absent, empty, a stray
    "0", a typo, a file a crash truncated -- every one of them reads as NOT dev,
    so a friend who never set it and a config that got damaged both get the
    shipped app rather than a half-built surface.
    """
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _dev(stored: Mapping[str, Any]) -> bool:
    """Whether developer-only surfaces are shown. OFF unless explicitly turned on.

    Precedence is the query id's minus the argument step: the ENVIRONMENT
    (`OPTJOURNAL_DEV=1`, a per-session choice) beats the STORED setting (a
    persisted one). No argument step, because nothing takes dev mode as a command
    argument -- it is a property of who is running the journal, not of one
    invocation. An empty or whitespace env value is absence, not "off", matching
    the query id: an exported-but-blank variable falls through to the file.

    NOT reachable through the web API, and that is the point rather than an
    omission: it is not one of `PAGE_KEYS`, so a page open in another tab cannot
    flip dev mode over the unauthenticated HTTP surface. The privileged flag is
    set out-of-band -- a shell export or the hand-editable file -- never by the
    untrusted caller. Fails closed: the default, and the answer to any damage,
    is False.
    """
    return _truthy(_resolve(None, DEV_ENV, stored.get("dev")).value)


def _tiles(chosen: Any) -> list[str] | None:
    """The stored tile list if `update` would store it, or None: a hand-edited
    list, or one holding a tile retired since, fails open like `read` and reads
    as the default arrangement."""
    return None if _tiles_problem(chosen) else chosen or None
