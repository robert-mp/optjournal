"""Local web UI for the options journal.

Deliberately a stdlib HTTP server and files served as they sit on disk:
`page.html`, `companion.html` and what `static/` holds. A single-user journal
over one SQLite file does not justify a web framework, a build step or a
node_modules.

SECURITY. This binds to 127.0.0.1 only and has no authentication. That is a
deliberate pair: the page exposes an entire brokerage account -- positions,
realised P&L, account costs -- and one endpoint spends real IBKR requests, so
it must never be reachable off-host: `serve()` binds `envelope.HOST` and takes
no address to bind instead. Do not put this behind a reverse proxy without
adding auth first.

TWO different attackers, and the loopback bind only stops one. It keeps the
journal off the NETWORK; it does nothing about YOUR OWN BROWSER, which will POST
here on behalf of any page you have open. With no auth and a request-spending
endpoint, that means a site in another tab could push you toward an IBKR lockout
while the journal runs. So every API request's origin is checked BEFORE its
route is looked up, which is what makes an endpoint added later safe by default
instead of safe by remembering. The check compares scheme, host AND port, since
every local port is its own origin. See `_origin_is_same`.

The Origin check does nothing about a third attacker, who reads. A page on a
domain it controls can re-point that name at 127.0.0.1 (DNS rebinding), and its
requests are then same-origin to the browser, so every reply is readable.
What such a request cannot change is its `Host` header, so every route checks
that `Host` names this server before anything else. See `_host_is_self`.

The routes are two tables of exact paths (`GET_ROUTES`, `POST_ROUTES`), and the
page's payload is `state.py`'s.
"""

from __future__ import annotations

import contextlib
import http.server
import json
import logging
import signal
import socket
import sqlite3
import sys
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from types import EllipsisType
from typing import Any, Literal, NotRequired, TypedDict

from optjournal import cards, clock, config, install, journal, tasty, updates, watchlist
from optjournal import settings as prefs
from optjournal.barplan import fetch_requests, fetch_watch_bars
from optjournal.collateral import save as save_collateral
from optjournal.collection import reader_fix, set_up_then
from optjournal.config import (
    QUERY_ID_ENV,
    Home,
    RefusalKind,
    Refused,
    cannot_relaunch,
    cannot_restart,
)
from optjournal.db import is_busy, open_journal, probe_accounts, write
from optjournal.envelope import APP, HOST, PROBE_PATH, READY_LINE
from optjournal.feeds import Feeds
from optjournal.fills import JournalKey
from optjournal.jobs import (
    FIRST_COLLECTION,
    Job,
    Role,
    Runs,
    UnknownJob,
    cause_of,
    job_by_name,
    job_for,
)
from optjournal.jobs import (
    Context as JobContext,
)
from optjournal.journal import EntryData
from optjournal.keychain import (
    KEYRING_CHECK_TIMEOUT_S,
    KEYRING_SAVE_TIMEOUT_S,
    keyring_account,
    read_token,
    write_token,
)
from optjournal.ledger import interrupted_runs, kept, land, run_by_id
from optjournal.marketdata import context_requests
from optjournal.odte import OdteContext, odte_context_data
from optjournal.outcome import Cause, RunStatus, Tone, sentence, tone_of
from optjournal.runner import JobBusy, declined, first_collection_wanted, run_job
from optjournal.scheduler import STOP_WAIT_S, Scheduler
from optjournal.scope import ALL_TIME, trade_type
from optjournal.state import Pulse, ServeConfig, State, build_state, pulse_state
from optjournal.stored import orders
from optjournal.strategies import journal_events, position_groups
from optjournal.synthetic import DEMO_REFUSAL, is_demo
from optjournal.watchlist import QuoteReply

log = logging.getLogger(__name__)

#: How large a journal entry POST may be. Eight times `Route`'s default, because
#: its free-text fields -- two exit plans, two "why not", lessons, notes -- run
#: past 8KB for a reader who writes properly.
JOURNAL_BODY_LIMIT = 65536

#: How long a body answered unread (refused for its length, its route or its
#: origin) is read and dropped once the answer is sent (`_Handler.finish`). A
#: reply closed over unread bytes is reset, and a client still sending, as a
#: browser posts a whole body before it reads, loses the answer to the reset.
#: Bounded, so a client that never stops sending cannot keep the thread.
DRAIN_S = 2.0

#: The keys `/api/journal` reads for itself. Everything else in the body is a
#: journal field, and `journal.FIELDS` is what judges it -- see `_journal_write`
#: on why this endpoint must not do its own filtering.
_JOURNAL_CONTROL = frozenset({"anchor", "shows"})


#: What a refused journal write tells the reader to do. Not to reload: the
#: editor does not survive a reload, so that loses what they typed.
_KEEP_TEXT = ("Copy what you typed before you reload the page, since reloading "
              "closes this editor. Nothing was saved.")

_LINK_REMEDY: dict[RefusalKind, str] = {
    "stale": " Reload the page and link again. Nothing was linked.",
    "written": " Copy what you need into one and clear the other first. Nothing was linked.",
}

#: The loopback names a client may use for this server besides the bound
#: address, in `Host` and in `Origin`.
_HOST_NAMES = ("localhost",)


def _origin_is_same(origin: str | None, *, host: str, port: int) -> bool:
    """Whether a POST's `Origin` is THIS server, port included.

    THE PORT IS PART OF THE ORIGIN. Checking only that the hostname is loopback
    would let a page served by ANY local process through: an attacker page on
    `http://127.0.0.1:8799` could POST to the journal on 8765. Anything that can
    serve one file on a high port -- a dev server, a `python -m http.server` in a
    downloads folder, another tool's UI -- could then spend the request budget.
    Same-origin means scheme, host AND port; two ports on one machine are two
    origins, which is exactly what the browser's own rules say.

    `None` is allowed, and that is the load-bearing decision. A browser ALWAYS
    sends `Origin` on a fetch POST -- verified in a real browser against a probe
    server, which reported `Origin: http://127.0.0.1:<port>` plus
    `Sec-Fetch-Site: same-origin` -- so a missing header means the caller is not a
    browser. curl and urllib are not the threat model; a page in a tab is.
    Refusing `None` would break the former and stop nothing.

    THE BOUND ADDRESS OR `localhost`, and nothing else on loopback. A journal
    served on `127.0.0.1` accepts its own page loaded as `localhost`, the same
    server under the name a reader may type. Not any loopback host: the listener
    is IPv4 on one address, so a page from `http://[::1]:8765` or
    `http://127.0.0.2:8765` comes from a DIFFERENT process that bound the same
    port number on another address, which is the same hole the port check
    closes. Compared as exact strings, so `http://127.0.0.1.evil.com` and a
    trailing path both fail.
    """
    if origin is None:
        return True
    return origin.strip().lower() in {
        f"http://{authority}" for authority in _authorities(host, port, *_HOST_NAMES)
    }


def _authorities(host: str, port: int, *names: str) -> set[str]:
    """`name:port` for the bound host and each of `names`, lower-cased.

    The bare name is included only on port 80, the one port a browser leaves
    out of a URL's authority. The bound host is an IPv4 address (`_Server`), so it
    needs no brackets.
    """
    every = {host.lower(), *names}
    return {f"{name}:{port}" for name in every} | (every if port == 80 else set())


def _host_is_self(header: str | None, *, host: str, port: int) -> bool:
    """Whether a request's `Host` names THIS server, port included.

    DNS REBINDING is what this stops. A page on `attacker.example` re-points
    that name at 127.0.0.1 once it has loaded, and its script then fetches
    `http://attacker.example:8765/api/state`: to the browser that is the page's
    own origin, so the Origin guard never sees it and the reply, the whole
    account, is readable. The one thing such a request cannot fake is `Host`,
    which names the attacker's domain, so every route, GET or POST, refuses a
    Host that is not this server's address or a loopback name on the bound port.

    A missing header is refused too. Unlike `Origin`, every client sends
    `Host` (HTTP/1.1 requires it, and urllib and curl always do), so its absence
    is not a way to tell a tool from a browser.
    """
    if header is None:
        return False
    return header.strip().lower() in _authorities(host, port, *_HOST_NAMES)


def _database_refusal(exc: sqlite3.OperationalError, verb: str,
                      path: str) -> tuple[int, Refusal]:
    """What a route whose journal raised answers.

    A journal another writer holds raises after one `BUSY_TIMEOUT_MS`, and
    `_failed`'s 500 would name neither the cause nor the fact that waiting
    fixes it. Answered around every route's call, for the same reason as the
    `Origin` check: every endpoint added later inherits it instead of
    remembering.

    Only a busy journal is "locked, try again". A read-only file, a full disk or
    a damaged database will not change by waiting, so the reply carries SQLite's
    own words instead.
    """
    if is_busy(exc):
        log.warning("%s %s hit a locked database: %s", verb, path, exc)
        return refuse("locked", "the journal is locked by another writer; try "
                                "again in a moment.")
    log.warning("%s %s hit a database error: %s", verb, path, exc)
    done = "written" if verb == "POST" else "read"
    return refuse("database", f"the journal could not be {done}: {exc}")


def _not_served(path: str) -> tuple[int, Refusal]:
    return refuse("missing", f"nothing is served at {path}")


#: A JSON reply: the HTTP status and the body, a TypedDict of the route's.
Reply = tuple[int, Mapping[str, object]]

#: The kinds this server answers a failure with besides a refusal's
#: (`config.RefusalKind`), which the page tells failures apart by.
Kind = Literal[
    "action", "busy", "database", "download", "empty", "id", "internal",
    "locked", "malformed", "missing", "origin", "too-long", "unknown", "unreadable",
]


class Refusal(TypedDict):
    """The one shape every refusal and failure is answered in: `ok` false, the
    `kind` the page tells it by and the `message` it shows the reader."""

    ok: Literal[False]
    kind: Kind | RefusalKind
    message: str


class BusyRefusal(Refusal):
    """A run asked for while one of its job is in flight: the run to follow, in
    the tone a busy run reads in."""

    tone: Tone | None
    run_id: int | None


#: The one HTTP status each kind of refusal or failure answers with, whichever
#: route meets it.
_STATUS: dict[Kind | RefusalKind, int] = {
    "action": 400, "busy": 409, "database": 500, "download": 502,
    "empty": 400, "id": 400, "internal": 500, "locked": 503, "malformed": 400,
    "missing": 404, "origin": 403, "too-long": 413, "unknown": 400,
    # A keyring that did not answer: the route answered, and read nothing.
    "unreadable": 200,
    "alert": 400, "confirm_query_id": 400, "current": 409, "date": 400, "demo": 400,
    "host": 403, "journal": 400, "keyring": 503, "link": 400, "newer": 500,
    "older": 500, "period": 400, "query_id": 400, "refused": 409, "relocate": 400, "settings": 409,
    "stale": 409, "stopping": 503, "symbol": 400, "tastytrade": 400, "tiles": 400,
    "token": 400, "written": 409,
}


def refuse(kind: Kind | RefusalKind, message: str) -> tuple[int, Refusal]:
    """A refusal or failure (`Refusal`) with its kind's one status, its message
    a sentence (`sentence`) whatever error it repeats."""
    return _STATUS[kind], {"ok": False, "kind": kind, "message": sentence(message)}


class Replies:
    """The requests a server is answering, which its stop waits for once it no
    longer listens (`serve`): a handler thread is a daemon, so a reply still
    being written when the process exits is lost, a run's reply after the run's
    own end among them."""

    def __init__(self) -> None:
        self._open = 0
        self._sent = threading.Condition()

    @contextmanager
    def answering(self) -> Iterator[None]:
        with self._sent:
            self._open += 1
        try:
            yield
        finally:
            with self._sent:
                self._open -= 1
                self._sent.notify_all()

    def wait(self, timeout_s: float) -> None:
        with self._sent:
            self._sent.wait_for(lambda: self._open == 0, timeout_s)


class Stopping:
    """Why this server stops, once anything has asked it to: its one stop
    reason, which `serve`'s wait, its exit and the routes that restart or run a
    job read.

    A signal (`signals`) is the reader's stop: Ctrl+C, the window closed,
    launchd's stop. It wins whenever it comes, so a stop during a restart's wait
    ends optjournal rather than having the launcher start it again. A restart
    (`restart`, once a restarting route's ok reply is out) begins a stop only
    where none has begun, and a route that restarts is refused once one has,
    or once a signal lands while it works (`_Handler._dispatch`), as a run is
    once one has (`_job_run`).
    """

    def __init__(self) -> None:
        #: The signals that arrived, in order. Appended to by `serve`'s handler,
        #: which may take no lock.
        self.signals: list[int] = []
        self._restart = False

    def restart(self) -> None:
        self._restart = True

    @property
    def reason(self) -> Literal["signal", "restart"] | None:
        if self.signals:
            return "signal"
        return "restart" if self._restart else None


#: Why a route that restarts or runs a job is refused once a stop has begun, by
#: its reason.
_REFUSED_WHILE = {"signal": "the server is stopping, so nothing more starts.",
                  "restart": "the server is restarting, so nothing more starts until it is back."}


@dataclass(frozen=True)
class WebConfig(ServeConfig):
    """How this server serves its journal: what the payload needs
    (`state.ServeConfig`), and what only the server holds."""

    #: Why it stops (`Stopping`): `serve` exits 0 for a signal, and for an
    #: update, a journal import or the page's Restart now starts again: under the
    #: launcher it exits with the code the launcher starts it again on
    #: (`envelope.RESTART`), and a `serve` run without the launcher replaces
    #: itself (`cli._start_again`).
    stopping: Stopping = field(default_factory=Stopping)
    #: The public feeds this server and the jobs it runs ask, with what they keep
    #: between asks.
    feeds: Feeds = field(default_factory=Feeds)
    #: GitHub's last answer about the newest release (`updates.check`).
    releases: updates.Checked = field(default_factory=updates.Checked)
    #: The runs this server starts, its scheduler's and the page's, which its
    #: stop waits for (`serve`).
    runs: Runs = field(default_factory=Runs)
    #: The requests it is answering, which its stop waits for too (`serve`).
    replies: Replies = field(default_factory=Replies)
    #: This server's own id, which its successor does not share, so a restart
    #: onto the same version is still seen to have happened (`_ping`).
    boot: str = field(default_factory=lambda: uuid.uuid4().hex)


@dataclass(frozen=True, slots=True)
class Request[B]:
    """One API request as its handler reads it: this server's configuration,
    the query string and the body its route parsed (`Route.parse`)."""

    cfg: WebConfig
    params: dict[str, list[str]]
    body: B


@dataclass(frozen=True, slots=True)
class Route[B]:
    """One API endpoint: what answers it, how its body is read, and what the
    server checks first."""

    handler: Callable[[Request[B]], Reply]
    #: The body as the handler takes it, from the JSON object sent (`{}` for
    #: none), or `BadBody`.
    parse: Callable[[dict[str, Any]], B]
    #: The largest body read, in bytes; a longer one is refused 413. 8KB is far
    #: more than any body but a journal entry needs.
    limit: int = 8192
    #: Whether an answer `ok` restarts this server once it is sent. Refused before
    #: the handler runs where nothing would start it again (`cannot_restart`).
    restarts: bool = False
    #: Whether that restart has to be the launcher's, which swaps files in between
    #: two runs: an update and a journal import (`cannot_relaunch`).
    relaunches: bool = False


class BadBody(Exception):
    """A body its route cannot read as what the route takes: refused as its `kind`
    says, before the handler runs, so no handler reads a body as empty."""

    def __init__(self, kind: Kind | RefusalKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def _nothing(_body: dict[str, Any]) -> None:
    """The parse of a route that reads no body."""


def _text(body: dict[str, Any], key: str) -> str:
    """`key`'s string, empty when the body leaves it out or null. A body that sends
    it as anything but a string is malformed rather than read as one."""
    said = body.get(key)
    if said is None:
        return ""
    if not isinstance(said, str):
        raise BadBody("malformed", f"`{key}` must be a string. Nothing was saved.")
    return said


def _names(body: dict[str, Any], key: str) -> list[str] | None:
    """`key`'s list of strings, None when the body leaves it out or null."""
    said = body.get(key)
    if said is None or isinstance(said, list) and all(isinstance(x, str) for x in said):
        return said
    raise BadBody("malformed", f"`{key}` must be a list of names. Nothing was saved.")


def _flag(body: dict[str, Any], key: str) -> bool:
    """`key`'s boolean, false when the body leaves it out or null."""
    said = body.get(key)
    if said is None:
        return False
    if not isinstance(said, bool):
        raise BadBody("malformed", f"`{key}` must be true or false. Nothing was saved.")
    return said


class Quotes(QuoteReply):
    """`GET /api/quotes`."""

    ok: Literal[True]


def _quotes(req: Request[None]) -> tuple[int, Quotes]:
    """Last-trade prices for the watched symbols, fetched on demand.

    A GET because it reads, but it is NOT free: every call asks public feeds
    about every watched symbol. That is exactly why it is a separate route
    rather than part of `/api/state` -- putting it there would spend those
    requests on every page load, every tab switch and every month filter, for
    a column only one tab shows.

    The fan-out, the reuse windows and the earnings writes are the watchlist's
    (`watchlist.quotes`), through this server's feeds.
    """
    return 200, {"ok": True, **watchlist.quotes(req.cfg.home.journal, req.cfg.feeds)}


class TokenStatus(TypedDict):
    """Whether a Flex token is stored, never the token (`GET` and `POST
    /api/settings/token`)."""

    ok: Literal[True]
    present: bool
    usable: NotRequired[bool]
    account: str
    message: str


def _token_status(req: Request[None]) -> tuple[int, TokenStatus | Refusal]:
    """Whether a Flex token is in the OS keyring. On demand, and bounded.

    Its own endpoint because the credential store is SLOW, and worse than
    slow: a keychain waiting on an unlock the caller cannot answer does not
    return at all (`keychain` has the measurement). On `/api/state` that would
    hold the whole page hostage to a system dialog; here a button asks and a
    page load never does.

    A timeout is reported as a refusal of kind `unreadable`, with no `present`
    at all, which is a different answer from missing. Telling someone their stored token is gone
    because a dialog was pending would send them to re-enter a credential
    that is already there. A stored value that cannot be a token at all is
    `present: true` with `usable: false`: there is one to replace.

    Reports PRESENCE, never the value, and never whether IBKR accepts it:
    only a real fetch can answer that, and that costs a request.
    """
    account = keyring_account()
    try:
        read_token(timeout_s=KEYRING_CHECK_TIMEOUT_S)
    except Exception as exc:  # every way a read fails is an answer here
        cause = cause_of(exc)
        if cause is Cause.TOKEN_MISSING:
            return 200, {"ok": True, "present": False,
                         "account": account, "message": str(exc)}
        if cause is Cause.TOKEN_REJECTED:
            return 200, {"ok": True, "present": True, "usable": False,
                         "account": account, "message": str(exc)}
        # Unanswered, asleep or a backend failure: nothing was read.
        log.warning("keyring unreadable: %s", exc)
        return refuse("unreadable", str(exc))
    return 200, {"ok": True, "present": True,
                 "account": account,
                 "message": "a token is stored for this account"}


def _token(body: dict[str, Any]) -> str:
    """`POST /api/settings/token`'s body: the token, stripped."""
    return _text(body, "token").strip()


def _token_write(req: Request[str]) -> tuple[int, TokenStatus | Refusal]:
    """Store a new Flex token from the settings page.

    A brokerage credential in an HTTP body, on a server with no
    authentication. What makes that acceptable:

    1. NO AUTHENTICATION, but not no guard. `do_POST` checks `Origin` against
       the socket this server bound before it routes anything, so a page you
       have open cannot post here. A local process can, and a local process
       running as you can read the keyring directly anyway; what it still
       cannot do is READ the token back, because no endpoint returns it.
    2. FORM STATE: the field is `type=password`, `autocomplete=off`, and the
       page clears it on success, so the value is not sitting in a tab hours
       later.
    3. DEVTOOLS HISTORY is unfixable for anything a browser submits, and is
       local to the machine that already stores the token.

    What it buys: rotating an expired token is a paste into the page, not a
    terminal command, and `optjournal setup` is a poor answer to hand somebody
    you gave a trading journal to.

    Storing is not verifying, and the save does not fetch. It ASKS this
    server's scheduler for the first collection (`Scheduler.request`,
    `jobs.FIRST_COLLECTION`), whose sync runs as the schedule's does: under the
    fetch lock and the statement cooldown, so saving twice in a minute costs one
    request, not two. With no scheduler (`--no-scheduler`) a reply whose query id
    is set says to press Sync. The demo journal runs no scheduler and holds Sync
    back (`runner.declined`), so its reply says it never tries the token.
    """
    account, token = keyring_account(), req.body
    try:
        write_token(token, timeout_s=KEYRING_SAVE_TIMEOUT_S)
    except Refused as exc:
        # Nothing was written, so the previous token is untouched and this
        # endpoint has learned nothing about it.
        log.warning("the token was not stored: %s", exc)
        return refuse(exc.kind, str(exc))
    log.info("stored a new Flex token for account %s", account)
    prefs.token_stored(req.cfg.home)
    if _collect_now(req.cfg):
        then = f", and {_COLLECTING}."
    elif declined(job_for(Role.SYNC), probe_accounts(req.cfg.home.journal)):
        then = f", but {DEMO_REFUSAL}"
    elif not req.cfg.settings().collection_configured:
        then = f". Save the query id too{set_up_then(req.cfg.collector is not None)}."
    else:
        then = (". Press Sync to try it against IBKR, which is the only thing that can "
                "confirm it works.")
    return 200, {"ok": True, "present": True, "account": account,
                 "message": f"Token stored in the OS keyring{then}"}


class TastyStatus(TypedDict):
    """Whether tastytrade credentials are stored, never either value (`GET` and
    `POST /api/settings/tastytrade`)."""

    ok: Literal[True]
    present: bool
    usable: NotRequired[bool]
    account: str
    message: str


def _tasty_status(req: Request[None]) -> tuple[int, TastyStatus | Refusal]:
    """Whether tastytrade credentials are in the OS keyring. On demand, bounded.

    `_token_status`'s answers: stored, missing, stored and unusable for an entry
    this journal did not write, or a refusal of kind `unreadable` where the keyring
    could not be read, which is not "missing". Presence only:
    neither value is returned by any endpoint, and whether tastytrade still
    accepts them is answered by the Watchlist's next refresh.
    """
    account = keyring_account()
    try:
        tasty.read_credentials(timeout_s=KEYRING_CHECK_TIMEOUT_S)
    except tasty.CredentialsUnusable as exc:
        return 200, {"ok": True, "present": True, "usable": False, "account": account,
                     "message": str(exc)}
    except tasty.CredentialsMissing as exc:
        return 200, {"ok": True, "present": False, "account": account,
                     "message": str(exc)}
    except tasty.CredentialsUnreadable as exc:
        log.warning("keyring unreadable: %s", exc)
        return refuse("unreadable", str(exc))
    return 200, {"ok": True, "present": True, "account": account,
                 "message": "credentials are stored for this account"}


def _tasty_pair(body: dict[str, Any]) -> tasty.Credentials:
    """`POST /api/settings/tastytrade`'s body: the client secret and the refresh
    token, stripped, each one that can be stored (`tasty.secret_problem`)."""
    pair = {}
    for key, what in (("client_secret", "client secret"),
                      ("refresh_token", "refresh token")):
        pair[key] = _text(body, key).strip()
        if problem := tasty.secret_problem(pair[key], what):
            raise BadBody("tastytrade", f"{problem}. Nothing was stored.")
    return tasty.Credentials(**pair)


def _tasty_write(req: Request[tasty.Credentials]) -> tuple[int, TastyStatus | Refusal]:
    """Store tastytrade's client secret and refresh token from the settings page.

    `_token_write`'s trade, for the same reasons: `Origin` is checked before any
    route, the fields are `type=password` and cleared on success, and no endpoint
    returns either value. Neither is logged, and no message here quotes one.

    CHECKED BEFORE IT IS STORED, which the Flex token cannot be: exchanging the
    pair for an access token costs nothing and spends no budget. A pair
    tastytrade refuses is not stored, so a bad paste cannot replace a working
    one. A pair it could not be asked about (offline) is stored, and the reply
    says it is unchecked.
    """
    feeds, creds = req.cfg.feeds, req.body
    checked = True
    try:
        feeds.tasty_exchange(creds)
    except tasty.CredentialsRefused:
        return refuse("tastytrade",
                      "tastytrade refused that client secret and refresh token, so "
                      "nothing was stored. Copy both again: the secret from the "
                      "OAuth client, the refresh token from its grant.")
    except tasty.FetchError as exc:
        log.warning("could not check tastytrade credentials: %s", exc)
        checked = False
    try:
        account = tasty.write_credentials(creds, timeout_s=KEYRING_SAVE_TIMEOUT_S)
    except Refused as exc:
        log.warning("the tastytrade credentials were not stored: %s", exc)
        return refuse(exc.kind, str(exc))
    # Answers held from before these credentials, tastytrade's none among them,
    # are asked again on the next refresh, its earnings dates as its ranks.
    feeds.iv_ranks.clear()
    watchlist.ask_undated_again(req.cfg.home.journal)
    log.info("stored tastytrade credentials for account %s", account)
    return 200, {"ok": True, "present": True, "account": account,
                 "message": ("tastytrade accepted them, and they are in the OS keyring."
                             if checked else
                             "Stored in the OS keyring, but tastytrade could not be "
                             "reached to check them: the Watchlist's next refresh will.")}


#: What a save that asked for the first collection (`_collect_now`) started.
_COLLECTING = "fetching from IBKR now, which is the only thing that can confirm it works"


def _collect_now(cfg: WebConfig) -> bool:
    """Ask this server's scheduler for the first collection, when the journal
    wants it (`runner.first_collection_wanted`). False with no scheduler
    (`--no-scheduler`, or the demo journal) and once a stop has begun, which
    starts no run (`_job_run`), when the reader has to press Sync."""
    clock = cfg.collector
    if (clock is None or cfg.stopping.reason is not None
            or not first_collection_wanted(_job_context(cfg))):
        return False
    clock.request(*FIRST_COLLECTION)
    return True


class SettingsWrite(TypedDict):
    """`POST /api/settings`: whether the save started collection, and when it did,
    what it says it started. What was stored is the next payload's to say."""

    ok: Literal[True]
    collecting: bool
    message: NotRequired[str]


def _settings(body: dict[str, Any]) -> dict[str, str | list[str] | bool | None]:
    """`POST /api/settings`'s body: the settings the page may write that it names,
    the tiles a list of names and the query ids strings, each held to its rule by
    `settings.update`."""
    changes: dict[str, str | list[str] | bool | None] = {}
    for key in prefs.PAGE_KEYS:
        if key in body:
            changes[key] = (_names(body, key) if key == "tiles" else
                            _flag(body, key) if key == "journal_prompts" else _text(body, key))
    if not changes:
        raise BadBody("empty", "no known setting in the request")
    return changes


def _settings_write(req: Request[dict[str, str | list[str] | bool | None]]
                    ) -> tuple[int, SettingsWrite]:
    """Save preferences from the settings page, through `settings.update`,
    which refuses a value it would not store and says why.

    The token is not settable here: it goes to the OS keyring instead of
    `.optjournal.json`, the call needs a deadline, and the reply is a token
    status. `POST /api/settings/token` does it.
    """
    changes = req.body
    req.cfg.settings().refuse_outranked(changes)
    if "journal_prompts" in changes:
        # Serialize toggles with sync/confirm writes. Turning the prompt off
        # clears this queue so the next opt-in starts with future trades.
        with write(req.cfg.home.journal) as conn:
            prefs.update(req.cfg.home, **changes)
            if not changes["journal_prompts"]:
                conn.execute("DELETE FROM journal_prompt_fills")
    else:
        prefs.update(req.cfg.home, **changes)
    # A statement id saved is setup finished, so collection starts now; see
    # `_token_write` for why a save may ask for it.
    collecting = "query_id" in changes and _collect_now(req.cfg)
    saved: SettingsWrite = {"ok": True, "collecting": collecting}
    if collecting:
        saved["message"] = f"Saved, and {_COLLECTING}."
    return 200, saved


class WatchWrite(TypedDict):
    """`POST /api/watchlist`."""

    ok: Literal[True]
    action: Literal["add", "remove"]
    symbol: str
    changed: int
    fetch_error: str | None


@dataclass(frozen=True, slots=True)
class WatchAsk:
    """`POST /api/watchlist`'s body: one symbol, what to do with it, and the
    fields to store (`watchlist.fields`)."""

    action: Literal["add", "remove"]
    symbol: str
    fields: dict[str, str | float | None]


def _watch_ask(body: dict[str, Any]) -> WatchAsk:
    if unknown := sorted(set(body) - {"symbol", "action", *watchlist.FIELDS}):
        raise BadBody("malformed", f"the watchlist has no {', '.join(map(repr, unknown))}: "
                                   f"a write names `symbol`, `action` and the fields "
                                   f"{', '.join(watchlist.FIELDS)}. Nothing was saved.")
    said = _text(body, "action")
    symbol = watchlist.symbol(_text(body, "symbol"))
    if not said:
        raise BadBody("action", "a watchlist write names its action, `add` or `remove`. "
                                "Nothing was saved.")
    if said not in ("add", "remove"):
        raise BadBody("action", f"unknown action {said!r}")
    # A body is checked whole, whatever its action.
    return WatchAsk("remove" if said == "remove" else "add", symbol, watchlist.fields(
        {key: _text(body, key) for key in watchlist.FIELDS if key in body}))


def _watchlist_write(req: Request[WatchAsk]) -> tuple[int, WatchWrite]:
    """Add or remove one watched symbol, and write the fields the body carries,
    through `watchlist`, the writer `optjournal watch` shares.

    One symbol per request rather than a submitted list, because the UI edits
    one row at a time and a list would need a merge rule (is an absent symbol
    a removal?) that nothing asks for. A field absent from the body is left
    alone and one present and empty is cleared (`watchlist`'s docstring).
    """
    action, symbol = req.body.action, req.body.symbol
    inserted = False
    with write(req.cfg.home.journal) as conn:
        if action == "remove":
            changed = watchlist.remove(conn, symbol)
        else:
            inserted, stored = watchlist.write(conn, symbol, req.body.fields)
            changed = int(stored)
    # A new watch: fetch its bars and its earnings date now, so the row arrives
    # with its figures rather than dashes until the next job. A bars failure is
    # reported rather than refused -- the symbol is watched either way and the
    # job will fill it in. A re-add fetches nothing: its row is already there.
    fetched = None
    if action == "add" and inserted:
        feeds = req.cfg.feeds
        fetched = "; ".join(fetch_watch_bars(req.cfg.home.journal, symbol, fetch=feeds.bars,
                                             now=clock.now()).failures) or None
        watchlist.refresh_earnings(req.cfg.home.journal, [symbol], feeds)
    return 200, {"ok": True, "action": action,
                 "symbol": symbol, "changed": changed, "fetch_error": fetched}


class JournalWrite(TypedDict):
    """`POST /api/journal`: the entry as written, None when the write emptied it."""

    ok: Literal[True]
    entry: EntryData | None


@dataclass(frozen=True, slots=True)
class EventWrite:
    anchor: str
    trade_type: str
    event: str
    reasons: dict[str, str]
    deltas: dict[str, tuple[str, str]]


def _event_ask(body: dict[str, Any]) -> EventWrite:
    if set(body) - {"anchor", "trade_type", "event", "reasons", "deltas"}:
        raise BadBody("malformed", "Unknown event journal field.")
    reasons, deltas = body.get("reasons", {}), body.get("deltas", {})
    if not isinstance(reasons, dict) or not isinstance(deltas, dict):
        raise BadBody("malformed", "Event notes must name their fills.")
    pairs = {}
    for fill, pair in deltas.items():
        if not isinstance(pair, dict) or set(pair) != {"delta", "observed_at"}:
            raise BadBody("malformed", "A broker reading needs both delta and observed_at.")
        pairs[fill] = (_text(pair, "delta"), _text(pair, "observed_at"))
    return EventWrite(_text(body, "anchor"), _text(body, "trade_type"), _text(body, "event"),
                      {fill: _text(reasons, fill) for fill in reasons}, pairs)


def _event_write(req: Request[EventWrite]) -> tuple[int, dict[str, bool]]:
    """Resolve the event again in its original trade-type scope under the write lock."""
    ask = req.body
    scope = trade_type(ask.trade_type)
    with write(req.cfg.home.journal) as conn:
        book = cards.Books(conn)[scope.category]
        campaign = cards.the_card(conn, book.campaigns, ask.anchor)
        drawn = position_groups([campaign], orders(conn, scope.category), marks={},
                                in_scope=scope.keeps)
        events = journal_events(drawn[0], journal.event_notes(conn)) if drawn else []
        event = next((e for e in events if e["fill"] == ask.event), None)
        if event is None or ask.reasons.keys() - {r["fill"] for r in event["reasons"]}:
            raise Refused("stale", "This roll or event changed. Reload its card before saving.")
        legs = {leg["fill"]: leg for leg in event["legs"]}
        if ask.deltas.keys() - legs.keys():
            raise Refused("stale", "This leg changed. Reload its card before saving.")
        assert campaign.key is not None  # Snapshot-only campaigns cannot have a journal event.
        account = campaign.key.account_id
        for fill, reason in ask.reasons.items():
            journal.record_reason(conn, account, fill, reason)
        for fill, (value, observed_at) in ask.deltas.items():
            journal.record_delta(conn, account, fill, legs[fill]["put_call"], value, observed_at)
    return 200, {"ok": True}


def _prompt_fills(body: dict[str, Any]) -> list[str]:
    fills = _names(body, "fills")
    if set(body) != {"fills"} or not fills:
        raise BadBody("journal", "Choose a queued trade.")
    return fills


def _dismiss_prompt(req: Request[list[str]]) -> tuple[int, dict[str, bool]]:
    with write(req.cfg.home.journal) as conn:
        journal.dismiss_prompts(conn, req.body)
    return 200, {"ok": True}


@dataclass(frozen=True, slots=True)
class JournalAsk:
    """`POST /api/journal`'s body: the anchor of the decision written up, the row
    the page says its card shows, and the fields as sent."""

    anchor: str
    #: By the key its entry was sent with (`journal.Entry.payload`), None for
    #: none, and `...` where the body does not say (`cards.file`).
    shows: JournalKey | None | EllipsisType
    #: Everything but `anchor` and `shows`, each a string, passed through: see
    #: `_journal_write`.
    values: dict[str, str]


def _journal_ask(body: dict[str, Any]) -> JournalAsk:
    anchor = _text(body, "anchor").strip()
    if not anchor:
        raise BadBody("journal", f"{journal.UNFILED} Nothing was saved.")
    shows: JournalKey | None | EllipsisType = ...
    if "shows" in body:
        said = body["shows"]
        if said is not None and not (isinstance(said, list) and len(said) == 2
                                     and all(isinstance(x, str) for x in said)):
            raise BadBody("journal", "`shows` must be null or the key of the entry the "
                                     "card shows. Nothing was saved.")
        shows = None if said is None else JournalKey(*said)
    return JournalAsk(anchor, shows, {k: _text(body, k) for k in body
                                      if k not in _JOURNAL_CONTROL})


def _journal_write(req: Request[JournalAsk]) -> tuple[int, JournalWrite | Refusal]:
    """Write one decision's journal entry.

    The request carries the ANCHOR and the text, and nothing else. Which
    account the decision belongs to, which underlying, and when it opened are
    read here from the fills the anchor named -- broker facts, so a form has
    no business sending them and no way to send them wrong. It also means an
    anchor no fill matches is refused: the journal cannot hold writing about a
    decision this journal has never seen, and a row keyed on a typo would be
    invisible from every surface afterwards.

    KEY-PRESENT SEMANTICS, matching `watchlist.write` and for the same
    reason: a field absent from the body is left alone, a field present and
    empty is cleared. That is what lets the entry form and the close review be
    two surfaces without either erasing the other's fields -- a whole-row
    write would mean the review blanks the plan it is reviewing.
    """
    # The fields are PASSED THROUGH rather than filtered to `journal.FIELDS`.
    # Filtering would drop a name the journal does not declare and answer `ok` --
    # so a typo in the page's form would post successfully and the text would
    # never be seen again, which for this table means gone, since nothing can
    # re-derive it. `journal.save` decides what is writable, in one place, and
    # refuses the rest loudly.
    anchor, told, values = req.body.anchor, req.body.shows, req.body.values
    # One unit for the check and the write, so no other write lands between them.
    # A unit that raises is rolled back whole, so nothing of this write was saved.
    try:
        with write(req.cfg.home.journal) as conn:
            entry = cards.file(conn, anchor, values, shows=told)
    except Refused as exc:
        return refuse(exc.kind, f"{exc} {_KEEP_TEXT}" if exc.kind == "stale"
                      else f"{exc} Nothing was saved.")
    except sqlite3.OperationalError as exc:
        status, reply = _database_refusal(exc, "POST", "/api/journal")
        reply["message"] += " Nothing was saved."
        return status, reply
    return 200, {
        "ok": True,
        # None when the write emptied the entry, which the page renders as an
        # un-journalled card again rather than leaving a stale badge on it.
        "entry": entry.payload() if entry else None,
    }


@dataclass(frozen=True, slots=True)
class CollateralAsk:
    anchor: str
    filed: str
    kind: str
    enabled: bool


def _collateral_ask(body: dict[str, Any]) -> CollateralAsk:
    if not isinstance(body.get("enabled"), bool):
        raise BadBody("malformed", "Choose whether to record or remove the collateral.")
    return CollateralAsk(_text(body, "anchor"), _text(body, "filed"), _text(body, "kind"),
                         body["enabled"])


def _collateral_write(req: Request[CollateralAsk]) -> tuple[int, LinkWrite | Refusal]:
    ask = req.body
    try:
        with write(req.cfg.home.journal) as conn:
            save_collateral(conn, ask.anchor, ask.filed, ask.kind, ask.enabled)
    except Refused as exc:
        return refuse(exc.kind, str(exc))
    return 200, {"ok": True}


class OdteRefresh(TypedDict):
    """`POST /api/odte/refresh`: the calculator's reading after the fetch, and
    what the fetch met (`error`), which leaves the reading answered."""

    ok: Literal[True]
    error: str | None
    context: OdteContext | None


def _odte_refresh(req: Request[None]) -> tuple[int, OdteRefresh]:
    """Fetch the S&P and VIX now and answer the calculator's reading.

    What the 0DTE tab calls on open and on a timer while open. A fetch that
    fails still answers 200 with the stored reading and its verdict, because
    the reading's own `fresh` flag is what the page acts on: a failed network
    call is one reason a reading can be stale, not a different kind of reply.
    """
    now = clock.now()
    failures = fetch_requests(req.cfg.home.journal, context_requests(now),
                              fetch=req.cfg.feeds.bars, now=now).failures
    error = sentence("; ".join(failures)) if failures else None
    with open_journal(req.cfg.home.journal) as conn:
        context = odte_context_data(conn, now=now)
    return 200, {"ok": True, "error": error, "context": context}


class LinkWrite(TypedDict):
    """`POST /api/links`: the link was made. The page names it by the pair it
    sent, and reads the pair as stored off the payload (`LifecycleData.links`)."""

    ok: Literal[True]


class Unlinked(TypedDict):
    """`POST /api/links` with `unlink`: whether a stored link went."""

    ok: Literal[True]
    removed: bool


@dataclass(frozen=True, slots=True)
class LinkAsk:
    """`POST /api/links`'s body: the pair a link is named by, and whether to undo
    it."""

    pair: tuple[str, str]
    unlink: bool
    split: bool


def _link_ask(body: dict[str, Any]) -> LinkAsk:
    pair = body.get("pair")
    a, b = ([end.strip() if isinstance(end, str) else "" for end in pair]
            if isinstance(pair, list) and len(pair) == 2 else ("", ""))
    if not a or not b:
        raise BadBody("link", "a link needs two positions to join.")
    return LinkAsk((a, b), _flag(body, "unlink"), _flag(body, "split"))


def _link_write(req: Request[LinkAsk]) -> tuple[int, LinkWrite | Unlinked | Refusal]:
    """Join two decisions by hand, or undo a join.

    The body names the link by its `pair`, the two keys it is stored under: to
    make it, the two cards' own (`LifecycleData.filed`), and to remove it, with
    `unlink: true`, the pair as stored (`LifecycleData.links`), which is the same
    pair. So a link has one name, and the body that made it undoes it.
    `cards.link` says what it refuses.
    """
    a, b = req.body.pair
    with write(req.cfg.home.journal) as conn:
        if req.body.split:
            try:
                cards.correct_roll(conn, (a, b), restore=req.body.unlink)
            except Refused as exc:
                return refuse(exc.kind, str(exc))
            return 200, {"ok": True}
        if req.body.unlink:
            return 200, {"ok": True, "removed": journal.unlink(conn, a, b)}
        try:
            cards.link(conn, a, b)
        except Refused as exc:
            return refuse(exc.kind, f"{exc}{_LINK_REMEDY.get(exc.kind, '')}")
    return 200, {"ok": True}


#: How long the page waits for this server's successor to answer the probe. The
#: old one answers until its runs stop, which waits out a run's fetch
#: (`scheduler.STOP_WAIT_S`), and then the successor starts: three minutes for the
#: first start after an update, which installs dependencies before it answers.
RESTART_WAIT_S = STOP_WAIT_S + 180


class Restarting(TypedDict):
    """The answer of a route that restarts this server (`Route.restarts`), with
    what the page waits for: the probe answering a boot other than this one's,
    within `wait_s`, and for an update the version it restarts onto."""

    ok: Literal[True]
    boot: str
    wait_s: int
    version: NotRequired[str]


def _restarting(req: Request[Any]) -> tuple[int, Restarting]:
    """Restart onto the code on disk once the reply is out: the restart banner's
    Restart now, and how an update and an import end."""
    return 202, {"ok": True, "boot": req.cfg.boot,
                 "wait_s": RESTART_WAIT_S}


def _update_apply(req: Request[None]) -> tuple[int, Restarting | Refusal]:
    """Download and stage the latest release, then restart to swap it in."""
    try:
        release = req.cfg.releases.latest()
        updates.stage(release)
    except updates.UpdateFailed as exc:
        return refuse("download", str(exc))
    status, reply = _restarting(req)
    reply["version"] = release.version
    return status, reply


class PreviousJournals(TypedDict):
    """`GET /api/install/import`."""

    ok: Literal[True]
    previous: list[str]


def _previous_journals(req: Request[None]) -> tuple[int, PreviousJournals]:
    """The journals other downloads left that this one could adopt
    (`install.previous_journals`), for the page's offer."""
    return 200, {"ok": True, "previous": [
        str(found) for found in install.previous_journals(req.cfg.home)]}


def _source(body: dict[str, Any]) -> Path:
    """`POST /api/install/import`'s body: the journal to adopt."""
    return Path(_text(body, "source"))


def _import_journal(req: Request[Path]) -> tuple[int, Restarting]:
    """Adopt a journal another download left, then restart to move it.

    The source must be one `install.previous_journals` found: `choose_import`
    checks that, so this endpoint cannot move an arbitrary folder.
    """
    install.choose_import(req.body, req.cfg.home)
    return _restarting(req)


#: The page's words for the stops a Flex fetch can meet whose own message, its
#: row's detail, is not the whole sentence (`jobs.cause_of`), whichever job met
#: them; any other stop reads as the run's own words (`_says`), and those only
#: the reader can clear as the header's (`reader_fix`).
_STOPS: dict[Cause, str] = {
    Cause.TRANSIENT: "IBKR could not be reached or asked to wait; try again later: {detail}",
    Cause.THROTTLED: "IBKR asked for a pause: {detail}",
    Cause.REFUSED: "the Flex request failed: {detail}",
    Cause.NOT_CONFIGURED: "No Flex query ID configured. Set one in Settings, or run "
                          "`optjournal setup`.",
}

#: The jobs whose row's detail is the page's own sentence for how the run went,
#: as the job wrote it (`jobs._synced`, `jobs._refreshed`, `sync.import_history`).
_WORDED = frozenset({Role.SYNC, Role.CALENDAR, Role.HISTORY})


def _says(name: str, status: RunStatus, cause: Cause | None,
          detail: str | None) -> tuple[str, Tone | None]:
    """What the page says of an ended run of the job `name` by what its ledger
    row holds, as a sentence (`sentence`) in the run's tone (`tone_of`): a stop
    that ended it short in the page's words for the stop, whatever the job; the
    job's own sentence, where it writes one (`_WORDED`), for a run that finished or
    that has a cause, so not for one that failed or was interrupted with none;
    else the job, how it ended and its detail. The one wording of an ended run,
    which its own reply (`_job_run`) and a poll of its row (`_job_status`) both
    give, so they cannot differ."""
    try:
        job: Job | None = job_by_name(name)
    except UnknownJob:
        job = None
    role = job.role if job else None
    said = None
    if cause is not None and cause.needs_reader:
        # The header's own words, so a run and the header say one thing.
        said = reader_fix(cause, install.remedy())
    elif cause in _STOPS and detail and status is not RunStatus.OK:
        # Not a history import that brought years before IBKR refused an older
        # one, which reads as the run it was.
        said = _STOPS[cause].format(detail=detail)
    elif role in _WORDED and (cause is not None or status in (RunStatus.OK, RunStatus.NOTHING)):
        said = detail
    return sentence(said or f"{job.label if job else name} {status}"
                    + (f" — {detail}" if detail else "")), tone_of(status, cause)


class RunReply(TypedDict):
    """How a run asked for now ended (`_job_run`)."""

    ok: Literal[True]
    message: str
    tone: Tone | None


def _job(body: dict[str, Any]) -> Job:
    """`POST /api/jobs/run`'s body: the registered job its `job` names."""
    name = _text(body, "job").strip()
    try:
        return job_by_name(name)
    except UnknownJob:
        raise BadBody("unknown", f"no job named {name or '(empty)'}") from None


def _job_run(req: Request[Job]) -> tuple[int, RunReply | BusyRefusal]:
    """Run one registered job now, inline, by its name in the body, for the page's
    Sync, the calendar's Refresh and the history import, and answer how it ended
    in one shape whatever the job: the note the page shows (`message` and its
    `tone`). Busy (409) only while a run of it is in flight, with that run's id,
    which the page follows (`_job_status`).

    The target is in the request BODY, not the path, matching `/api/watchlist`.
    That is what keeps the routes a table of exact paths (`POST_ROUTES`), which a
    prefix match would end: a path like `/api/jobs/run/sync` would need one, and
    a prefix match is where an unguarded route hides.
    """
    job = req.body
    if (stop := req.cfg.stopping.reason) is not None:
        # Started now, it would only hold the stop up.
        raise Refused("stopping", _REFUSED_WHILE[stop])
    try:
        outcome = run_job(job, ctx=_job_context(req.cfg))
    except JobBusy as exc:
        status, refusal = refuse("busy", f"The {job.label} is already running; this "
                                         "follows that run.")
        return status, {**refusal, "tone": tone_of(Cause.BUSY.status, Cause.BUSY),
                        "run_id": exc.run_id}
    except Refused as exc:
        if exc.kind != "stopping":
            raise
        # A stop that began after the check above; one with no reason ends the server.
        raise Refused("stopping", _REFUSED_WHILE[req.cfg.stopping.reason or "signal"]) from None
    message, tone = _says(job.name, outcome.status, outcome.cause, kept(outcome.detail))
    ran: RunReply = {"ok": True, "message": message, "tone": tone}
    return 200, ran


def _job_context(cfg: WebConfig) -> JobContext:
    """What a job run from this server needs: its feeds, and the query id as the
    override only, like the scheduler's: the job resolves the stored id per run,
    so one saved in Settings since startup is the one a run uses."""
    return JobContext(cfg.home, query_id=cfg.query_id, feeds=cfg.feeds, runs=cfg.runs)


class RunStatusReply(TypedDict):
    """`GET /api/jobs/run`: what the page says of one ledger row once its run has
    ended, in its tone, and neither while it is in flight."""

    ok: Literal[True]
    tone: Tone | None
    message: str | None


def _job_status(req: Request[None]) -> tuple[int, RunStatusReply | Refusal]:
    """What the page says of one run, by its id: its note's tone and sentence
    once it has ended, and neither while it runs, which the page polls while a
    run it found in flight is still running. In flight only while its job's lock
    is held, so a row whose process died is resolved first
    (`ledger.interrupted_runs`) and read as the interrupted run it is."""
    try:
        run_id = int((req.params.get("id") or ["0"])[0])
    except ValueError:
        return refuse("id", "id must be an integer")
    if not 0 < run_id < 2**63:
        # No run has it, and SQLite cannot bind an integer past 64 bits
        # (OverflowError), so this is answered before asking.
        return refuse("missing", f"no run {run_id}")
    interrupted_runs(req.cfg.home)
    with open_journal(req.cfg.home.journal) as conn:
        run = run_by_id(conn, run_id)
    if run is None:
        return refuse("missing", f"no run {run_id}")
    message, tone = (None, None) if run.in_flight else _says(run.job, run.status, run.cause,
                                                             run.detail)
    return 200, {"ok": True, "tone": tone, "message": message}


def _state(req: Request[None]) -> tuple[int, State | Refusal]:
    """The page's payload (`state.build_state`) for the query the page sends."""
    if unknown := sorted(set(req.params) - {"month", "type", "cost"}):
        return refuse("malformed", f"the payload is asked for by `month`, `type` and "
                                   f"`cost`, not {', '.join(map(repr, unknown))}.")
    month, trade_type = req.params.get("month"), req.params.get("type")
    return 200, build_state(
        req.cfg,
        month=month[0] if month else ALL_TIME,
        trade_type=trade_type[0] if trade_type else None,
        # Repeatable, so `?cost=OPT&cost=CASH` is a multi-select
        # rather than a delimiter this layer has to invent and the
        # page has to match. parse_qs already hands us the list.
        cost_scope=req.params.get("cost"),
    )


def _pulse(req: Request[None]) -> tuple[int, Pulse]:
    """What an open page checks every minute (`state.pulse_state`)."""
    return 200, pulse_state(req.cfg)


def _update_check(req: Request[None]) -> tuple[int, updates.UpdateCheck]:
    """Whether a newer release is out. A GET that may reach GitHub, once per
    `updates.CHECK_EVERY_S`. Its own route rather than a key on /api/state, so a
    slow or absent network never delays the page itself."""
    return 200, updates.check(req.cfg.releases)


class Ping(TypedDict):
    """`GET` of the probe path: who answers on this port."""

    app: str
    boot: str
    stopping: bool


def _ping(req: Request[None]) -> tuple[int, Ping]:
    """Who answers on this port: the app, which the launcher and `optjournal
    update` ask, and this server's boot, which the page's wait across a restart
    tells two servers apart by, on one version or two. Opens nothing, so it
    answers while the journal is busy.

    `stopping` once a signal has begun this server's stop: it answers until its
    runs have ended, then exits for good, so a Start file opened meanwhile waits
    for the port rather than opening a page about to go. Not a restart's stop,
    since its launcher starts it again on this port."""
    return 200, {"app": APP, "boot": req.cfg.boot,
                 "stopping": req.cfg.stopping.reason == "signal"}


#: Every API route, by exact path. The guards in `_Handler` run before a route
#: is looked up, so an entry added here is guarded the moment it exists.
GET_ROUTES: dict[str, Route[Any]] = {
    "/api/state": Route(_state, _nothing),
    "/api/pulse": Route(_pulse, _nothing),
    "/api/settings/token": Route(_token_status, _nothing),
    "/api/settings/tastytrade": Route(_tasty_status, _nothing),
    "/api/quotes": Route(_quotes, _nothing),
    "/api/jobs/run": Route(_job_status, _nothing),
    "/api/update": Route(_update_check, _nothing),
    "/api/install/import": Route(_previous_journals, _nothing),
    PROBE_PATH: Route(_ping, _nothing),
}
POST_ROUTES: dict[str, Route[Any]] = {
    "/api/collateral": Route(_collateral_write, _collateral_ask),
    "/api/watchlist": Route(_watchlist_write, _watch_ask),
    "/api/journal": Route(_journal_write, _journal_ask, limit=JOURNAL_BODY_LIMIT),
    "/api/journal/event": Route(_event_write, _event_ask, limit=JOURNAL_BODY_LIMIT),
    "/api/journal/prompts/dismiss": Route(_dismiss_prompt, _prompt_fills,
                                          limit=JOURNAL_BODY_LIMIT),
    "/api/jobs/run": Route(_job_run, _job),
    "/api/links": Route(_link_write, _link_ask),
    "/api/odte/refresh": Route(_odte_refresh, _nothing),
    "/api/settings": Route(_settings_write, _settings),
    "/api/settings/token": Route(_token_write, _token),
    "/api/settings/tastytrade": Route(_tasty_write, _tasty_pair),
    "/api/update": Route(_update_apply, _nothing, restarts=True, relaunches=True),
    "/api/install/import": Route(_import_journal, _source, restarts=True, relaunches=True),
    "/api/restart": Route(_restarting, _nothing, restarts=True),
}


class _Handler(http.server.BaseHTTPRequestHandler):
    server_version = f"optjournal/{config.current_version()}"

    def __init__(self, cfg: WebConfig, *args: Any, **kwargs: Any) -> None:
        # Assigned before super().__init__, which handles the request inside
        # the constructor -- stdlib quirk, not a style choice.
        self.cfg = cfg
        #: Whether a status line has gone out, so `_failed` never sends a
        #: second response into one that is already half written.
        self._replied = False
        #: Whether this request's answer restarts the server (`Route.restarts`),
        #: which `finish` does once the answer is flushed.
        self._restarts = False
        #: Whether the request names a body `_body` has not read, which `finish`
        #: drops, whatever answered it.
        self._unread = False
        super().__init__(*args, **kwargs)

    def parse_request(self) -> bool:
        parsed = super().parse_request()
        self._unread = parsed and (self.headers.get("Content-Length") or "0").strip() != "0"
        return parsed

    def finish(self) -> None:
        super().finish()
        if self._unread:
            self._drop()
        if self._restarts:
            self.cfg.stopping.restart()

    def _drop(self) -> None:
        """Read and drop what the client still sends until it closes or `DRAIN_S`
        passes, the write side shut first, so a client waiting for the reply to
        end sees it end."""
        deadline = time.monotonic() + DRAIN_S
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_WR)
            while (wait := deadline - time.monotonic()) > 0:
                self.connection.settimeout(wait)
                if not self.connection.recv(65536):
                    break

    def log_message(self, fmt: str, *args: Any) -> None:
        log.debug("%s - %s", self.address_string(), fmt % args)

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self._replied = True
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # No external resources are loaded, so lock that down rather than relying on
        # the page never gaining a <script src>. Nothing inline runs either, script
        # or style: both documents import their code from /static/, and the page
        # writes no `style="..."` and no `.style.x =` -- pinned by the inline-style
        # and CSP tests in tests/test_web.py.
        #
        # NOTHING HERE MAY BE FRAMED, not even by this server's own pages: a page
        # in another tab could load the journal in an invisible frame and have
        # you click Update or "Use this journal", and the framed page's POSTs
        # carry its own Origin, so the Origin guard lets them through.
        # `frame-ancestors` is the CSP spelling and `X-Frame-Options` the older
        # one. The Broker Companion is a `window.open` window, not a frame.
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; frame-ancestors 'none'",
        )
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        # NOTHING HERE IS CACHEABLE. The page is read from disk per request and the
        # payload is a live brokerage account, so a cached copy is a stale copy in
        # both cases. With no headers at all a browser may reuse the page
        # indefinitely, and an edit to page.html then appears to have no effect,
        # the server serving new code to a tab still running the old. Everything
        # is loopback, so there is no bandwidth to save.
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, payload: Any) -> None:
        self._send(code, json.dumps(payload).encode(), "application/json")

    def _failed(self, exc: Exception) -> None:
        """The last resort: an exception no route caught still gets a JSON 500.

        `BaseHTTPRequestHandler` has no error handler of its own. An exception
        that escapes a handler closes the connection with no reply at all, which
        the page can only show as "Failed to fetch", naming neither the route nor
        the cause. Each shape known to raise is answered where it happens; this is
        for the rest. Called from an `except` block, so the log line carries the
        traceback.
        """
        log.exception("%s %s failed", self.command, self.path.partition("?")[0])
        if not self._replied:
            self._json(*refuse("internal", f"{type(exc).__name__}: {exc}"))

    def do_GET(self) -> None:
        with self.cfg.replies.answering():
            if not self._addressed_here():
                return
            path, _, query = self.path.partition("?")
            try:
                # The page, its assets and the companion stay reachable from a link.
                # Everything under /api/ is guarded like a write, because several
                # reads do work a page elsewhere could trigger with an `<img src>`:
                # /api/quotes spends Yahoo, tastytrade and Nasdaq requests and writes
                # the journal, the two settings checks wake the keyring, /api/update
                # reaches GitHub.
                if not path.startswith("/api/"):
                    self._document(path)
                elif self._from_this_site():
                    self._dispatch(GET_ROUTES, path, query)
            except Exception as exc:  # the last resort, see `_failed`
                self._failed(exc)

    def _document(self, path: str) -> None:
        """The page, the Broker Companion, or a file shipped beside them."""
        if (read := DOCUMENTS.get(path)) is not None:
            self._send(200, read().encode(), "text/html; charset=utf-8")
            return
        # Same-origin only, and only the files shipped beside the page: the
        # CSP is `default-src 'self'`, and a path that could escape this
        # directory would turn a local journal viewer into a file server.
        name = path.removeprefix("/static/")
        # `Path.resolve` raises on a NUL rather than answering False.
        if name and name != path and "\0" not in name:
            asset = (Path(__file__).parent / "static" / name).resolve()
            root = (Path(__file__).parent / "static").resolve()
            ctype = STATIC_TYPES.get(asset.suffix)
            if ctype and root in asset.parents and asset.is_file():
                self._send(200, asset.read_bytes(), ctype)
                return
        self._json(*_not_served(path))

    def _dispatch(self, routes: Mapping[str, Route[Any]], path: str, query: str) -> None:
        """Answer `path` from `routes`, the one lookup both verbs make.

        Exact paths only, by construction: a dict cannot prefix-match, so a
        route is reached by its own path or not at all.
        """
        route = routes.get(path)
        if route is None:
            self._json(*_not_served(path))
            return
        body = self._body(route.limit) if self.command == "POST" else {}
        if not isinstance(body, dict):
            self._json(*body)
            return
        try:
            if route.restarts and (why := (cannot_relaunch() if route.relaunches
                                           else cannot_restart())) is not None:
                raise Refused("refused", why)
            if route.restarts and (stop := self.cfg.stopping.reason) is not None:
                raise Refused("stopping", _REFUSED_WHILE[stop])
            # After the Host and Origin checks (`do_GET`, `do_POST`), so nothing
            # from another site's page is read at all.
            request = Request(cfg=self.cfg, params=urllib.parse.parse_qs(query),
                              body=route.parse(body))
            status, reply = route.handler(request)
            if route.restarts and reply.get("ok") is True and self.cfg.stopping.signals:
                # Signalled while the handler worked: no restart follows this stop.
                raise Refused("stopping", _REFUSED_WHILE["signal"])
            self._json(status, reply)
            self._restarts = route.restarts and reply.get("ok") is True
        except BadBody as exc:
            self._json(*refuse(exc.kind, str(exc)))
        except Refused as exc:
            self._json(*refuse(exc.kind, str(exc)))
        except sqlite3.OperationalError as exc:
            self._json(*_database_refusal(exc, self.command, path))

    def _bound(self) -> tuple[str, int]:
        """The address and port the listening socket really bound.

        From `server_address`, not the `Host` header: the socket is what the
        process is really listening on, while `Host` is client-supplied and so
        cannot be trusted to decide whether a client is trusted.
        """
        address = self.server.server_address
        if not isinstance(address, tuple):
            return "", 0
        return str(address[0]), int(address[1])

    def _from_this_site(self) -> bool:
        """Whether this request comes from this server's own page or from a
        client that is not a browser. Answers the refusal itself when not.

        Two headers the browser sets and a page's script cannot change.
        `Origin` against the socket this server actually bound
        (`_origin_is_same`). `Sec-Fetch-Site`: `same-origin` is this server's own
        page and `none` a typed URL or a bookmark; `same-site` and `cross-site`
        are someone else's page, and `same-site` includes another port on
        127.0.0.1. A missing header is a client that is not a browser (curl,
        urllib, the CLI), the same reading `_origin_is_same` gives a missing
        `Origin`.
        """
        host, port = self._bound()
        site = (self.headers.get("Sec-Fetch-Site") or "none").strip().lower()
        if (_origin_is_same(self.headers.get("Origin"), host=host, port=port)
                and site in ("same-origin", "none")):
            return True
        self._json(*refuse("origin", "requests from another site's page are refused: this "
                                     "journal has no authentication, so a page you have open "
                                     "could otherwise read your account or spend your IBKR "
                                     "request budget."))
        return False

    def _addressed_here(self) -> bool:
        """Whether this request's `Host` names this server. See `_host_is_self`.

        Answers the refusal itself when it does not, so each verb's first line
        can be `if not self._addressed_here(): return`.
        """
        host, port = self._bound()
        if _host_is_self(self.headers.get("Host"), host=host, port=port):
            return True
        self._json(*refuse("host", f"this journal answers only to its own address on "
                                   f"port {port} ({' or '.join((host, *_HOST_NAMES))}). A "
                                   f"request naming another host is how a web page reads a "
                                   f"local server, so it is refused."))
        return False

    def _body(self, limit: int) -> dict[str, Any] | Reply:
        """The request's JSON object, `{}` for no body, or the refusal of a body
        no route reads: one past `limit` (413), or one that is not a JSON object
        (400). Refused here rather than read as `{}`, which a route takes for a
        body with every field absent: a journal entry run past its limit would
        read as one emptied of every field, which deletes it.

        Length-capped because `rfile.read` on a Content-Length the client chose is
        an unbounded allocation, and this server has no framework to do it for us:
        a refused body is read only to drop it, after the refusal (`DRAIN_S`).
        """
        malformed = refuse("malformed", "the request's body is not a JSON object. "
                                        "Nothing was saved.")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return malformed
        if length == 0:
            return {}
        if length < 0:
            return malformed
        if length > limit:
            return refuse("too-long", f"the request is {length:,} bytes, over the "
                                      f"{limit:,} this endpoint accepts. Nothing was "
                                      f"saved and nothing was changed.")
        self._unread = False
        try:
            parsed = json.loads(self.rfile.read(length))
        except (ValueError, OSError, RecursionError):
            # RecursionError is what deeply nested JSON raises ("[" repeated
            # 60,000 times fits the journal endpoint's cap), and it is not a
            # ValueError.
            return malformed
        return parsed if isinstance(parsed, dict) else malformed

    def do_POST(self) -> None:
        with self.cfg.replies.answering():
            # Before the route lookup, so a write endpoint added later is guarded by default.
            if not (self._addressed_here() and self._from_this_site()):
                return
            path, _, query = self.path.partition("?")
            try:
                self._dispatch(POST_ROUTES, path, query)
            except Exception as exc:  # the last resort, see `_failed`
                self._failed(exc)


class _Server(http.server.ThreadingHTTPServer):
    """The listener `serve` and `serve_ephemeral` both run."""

    daemon_threads = True
    address_family = socket.AF_INET
    # `http.server` turns SO_REUSEADDR on, which lets a restart bind past the
    # last run's TIME_WAIT on POSIX. On Windows it lets a second socket bind a
    # port another is listening on, so two Start files opened at once would run
    # two servers and two schedulers on one journal. asyncio makes the same choice.
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        # Set once `serve_forever()` runs. The constructor binds and listens, so
        # a supervisor can see the port and signal a stop while socketserver's
        # private shutdown event is still unset, and `shutdown()` in that
        # interval waits forever. `service_actions()` is first called after
        # `serve_forever()` has cleared that event and entered its loop.
        self.serving = threading.Event()
        super().__init__(*args, **kwargs)

    def service_actions(self) -> None:
        self.serving.set()


class BindFailed(Exception):
    """`serve` could not listen on the address it was given: the one failure
    `optjournal serve` reports as a bind failure."""


def serve(
    *,
    db_path: Path,
    archive_dir: Path,
    query_id: str | None,
    port: int,
    scheduler: bool,
) -> bool:
    """Serve the UI until interrupted. Loopback only, by construction.

    Returns True when it stopped for a restart (an update or a journal import
    is waiting for the launcher, or the page asked), False when it was asked to
    stop.

    `scheduler=True` starts the reconciler (`scheduler.Scheduler`) in this
    process, which is what makes `serve` the application rather than a viewer;
    never for the demo journal, which collects nothing. In this process so a
    settings or token save can ask it to collect now (`_collect_now`).
    """
    # Each document read once here and discarded. They are read per request, so
    # without this a missing or unreadable one would not surface until someone
    # loaded it in the browser and got a 500.
    for document in set(DOCUMENTS.values()):
        document()

    home = Home(db_path, archive_dir)
    demo = is_demo(probe_accounts(home.journal))
    cfg = WebConfig(home=home, query_id=query_id)
    if scheduler and not demo:
        cfg = replace(cfg, collector=Scheduler(ctx=_job_context(cfg)))
    clock = cfg.collector

    # Install stop handlers BEFORE binding the listener. A parent process can
    # observe the bound socket immediately, and the shutdown tests do exactly
    # that; handlers installed after `_Server(...)` would leave an interval where
    # a stop signal takes its default action or is missed.
    #
    # A LIST THE HANDLER APPENDS TO, not an Event it sets, and not a print.
    # CPython runs the handler on the main thread between two bytecodes, and that
    # can be inside `Event.wait` just as it re-acquires the event's lock: `set()`
    # then waits for a lock its own thread holds, for ever, and every later
    # signal lands in the same wait. Observed once on a real `serve` after
    # SIGTERM. `print` has the same shape through the stdout buffer's lock. An
    # append takes no lock, and the main loop below polls for it.
    stopping = cfg.stopping

    def _bye(signum: int, _frame: Any) -> None:
        stopping.signals.append(signum)

    # Installed only when this is the main thread. `signal.signal` raises
    # ValueError elsewhere, and `serve` is importable and callable from a test.
    stop_signals = [signal.SIGTERM, signal.SIGINT]
    if hasattr(signal, "SIGHUP") and signal.getsignal(signal.SIGHUP) is not signal.SIG_IGN:
        # The Terminal window closing, which is how the Start file says to stop.
        # Not where it came ignored (`nohup`), which asks to outlive the terminal.
        stop_signals.append(signal.SIGHUP)
    if hasattr(signal, "SIGBREAK"):
        # Ctrl+Break is the Windows console event a parent process can send
        # to a new process group. Ctrl+C still arrives as SIGINT.
        stop_signals.append(signal.SIGBREAK)
    for sig in stop_signals:
        with contextlib.suppress(ValueError):
            signal.signal(sig, _bye)

    try:
        listener = _Server((HOST, port), partial(_Handler, cfg))
    except OSError as exc:
        raise BindFailed(f"Could not bind {HOST}:{port}: {exc}") from exc
    with listener as httpd:
        actual = httpd.socket.getsockname()[1]
        updates.note_serving(home, actual)
        print(f"{READY_LINE}http://{HOST}:{actual}", flush=True)
        print("  loopback only, no authentication -- do not expose this port")
        if not demo and not prefs.read(home, query_id=query_id).collection_configured:
            # NAMES THE SCHEDULER, not just the button. The button being disabled is
            # visible in the page; the sync JOB failing on every due tick is only
            # visible to someone who opens the ledger.
            print(f"  no query id (Settings, `optjournal serve --query-id ID` or ${QUERY_ID_ENV}):"
                  " Sync is disabled until one is set")
            if scheduler:
                print("  and the scheduled sync job fails until then")
        if clock is None:
            why = "the demo journal" if demo else "--no-scheduler"
            print(f"  scheduler OFF ({why}): nothing runs unless you press it")
        else:
            clock.start()
            print(f"  scheduler on, {clock.tick_s}s tick; Settings > Advanced shows "
                  f"what each job did")

        # SERVE_FOREVER ON A THREAD, and this shape is forced rather than
        # stylistic.
        #
        # The natural reading -- `serve_forever()` on the main thread plus a
        # `SIGTERM` handler calling `httpd.shutdown()` -- DEADLOCKS. Reproduced from
        # first principles with the bare stdlib:
        #
        #     serve_forever on the MAIN thread:  HANDLER ENTERED, then still alive
        #                                        3s later; shutdown() never returned
        #     serve_forever on a THREAD:         SHUTDOWN RETURNED, exited in 1.0s
        #
        # CPython delivers signals on the main thread, so the handler interrupts
        # `serve_forever` and then calls `shutdown()`, which waits on an event only
        # `serve_forever` can set. `socketserver`'s own docstring says it: "This must
        # be called while serve_forever() is running in another thread, or it will
        # deadlock."
        #
        # The consequence is worse than a slow exit BECAUSE this process holds a
        # scheduler: `clock.stop()` below would never run, so the heartbeat would
        # keep advancing while the listener was dead, saying the app is alive when
        # it is not. The port would also stay LISTEN-bound, so launchd's respawn
        # fails with Errno 48 and its `ExitTimeOut` eventually SIGKILLs, orphaning
        # the in-flight run's `running` row on every NORMAL stop.
        server_thread = threading.Thread(
            target=httpd.serve_forever,
            name="optjournal-http",
            daemon=True,
        )
        server_thread.start()
        while not httpd.serving.wait(0.1):
            if not server_thread.is_alive():
                raise RuntimeError("HTTP serving thread exited during startup")
        try:
            # POLLED ON A SHORT SLEEP, like the `serving` barrier above: a bare
            # `Event.wait()` parks the main thread in a lock acquire that Windows
            # does not interrupt, so CPython (which runs signal and console-control
            # handlers on the main thread only) cannot run `_bye` until the wait
            # returns. Whether that deadlocks depends on whether Ctrl+Break arrives
            # before or after the main thread enters the wait, so it shows as
            # flakiness in `tests/test_shutdown.py` on Windows. A sleep holds no
            # lock the handler could want, and waking five times a second costs
            # nothing measurable.
            while stopping.reason is None:
                time.sleep(0.2)
            if stopping.signals:
                print(f"\nsignal {stopping.signals[0]}, stopping")
        finally:
            # ORDER MATTERS: every run this server started, the scheduler's and the
            # page's, ends at its next checkpoint and is waited for, then the
            # scheduler stops, so no run is mid-write when the listener goes away
            # -- a run writing to a journal the caller is about to move is the
            # kind of race that shows up once. A run's end the journal refused is
            # asked once more, since it is lost with the process. Then the listener
            # goes and the replies still being written are waited for. One deadline
            # for every wait, so a run that never ends holds the stop for the one
            # bound the page's restart wait is sized by (`RESTART_WAIT_S`).
            deadline = time.monotonic() + STOP_WAIT_S
            cfg.runs.stop_all(STOP_WAIT_S)
            if clock is not None:
                clock.stop(max(0.0, deadline - time.monotonic()))
            land(cfg.home.journal)
            httpd.shutdown()
            cfg.replies.wait(max(0.0, deadline - time.monotonic()))
    return stopping.reason == "restart"


@contextmanager
def serve_ephemeral(
    *,
    db_path: Path,
    archive_dir: Path,
    query_id: str | None = None,
    collector: Scheduler | None = None,
    feeds: Feeds | None = None,
    releases: updates.Checked | None = None,
) -> Iterator[str]:
    """A real server on an OS-picked port, for the duration of the block.

    Yields the base URL. Wired through the same `WebConfig` and `_Handler` as
    `serve()`, so a caller exercises the production request path rather than a
    lookalike. Port 0, so it never collides with a journal already serving on
    8765.

    Unlike `serve()` this does not print and does not block. It binds `HOST`,
    as `serve()` does.

    IT NEVER STARTS THE SCHEDULER, and that is a safety property rather than a
    convenience. A scheduler started by default would let the test
    suite fire real IBKR fetches against the real archive and the real
    `.fetch-state.json`, spending a rate-limited budget on a `pytest` run. There is
    deliberately no parameter to turn it on: a test that wants the loop constructs
    `scheduler.Scheduler` directly against a scratch database, which is explicit at the
    call site and cannot be defaulted wrong. Such a test may hand it in as
    `collector`, so a settings save reaches it; it is never started here.

    OFFLINE UNLESS HANDED `feeds` and `releases`, for the same reason: a page
    served for a test or a check reaches no public feed, writes no fetched bar
    into the journal it serves and asks GitHub nothing (`Feeds.offline`,
    `updates.Checked.offline`).
    """
    cfg = WebConfig(home=Home(db_path, archive_dir), query_id=query_id,
                    collector=collector, feeds=feeds or Feeds.offline(),
                    releases=releases or updates.Checked.offline())

    httpd = _Server((HOST, 0), partial(_Handler, cfg))
    port = httpd.socket.getsockname()[1]
    # A twentieth of a second between polls rather than the default half:
    # `shutdown()` waits out one poll, and most tests open one of these.
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05},
                     daemon=True).start()
    try:
        yield f"http://{HOST}:{port}"
    finally:
        httpd.shutdown()


PAGE_PATH = Path(__file__).resolve().parent / "page.html"

#: The 0DTE tab's Broker Companion. Why it is a second document is in its own
#: header.
COMPANION_PATH = Path(__file__).resolve().parent / "companion.html"

#: What `/static/` will serve, by extension. An allowlist rather than a lookup
#: through `mimetypes`: an extension absent here is not served at all, and
#: `nosniff` is set, so a file answered with the wrong type is refused by the
#: browser rather than guessed at. Adding a type is a deliberate act, which is
#: the point.
STATIC_TYPES = {
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".css": "text/css; charset=utf-8",
    # Geist and Geist Mono, self-hosted under static/fonts/ with their license.
    # Same-origin like everything else here, so `default-src 'self'` covers
    # them with no CSP change; the license beside them is .txt, which is absent
    # from this table and therefore not served.
    ".woff2": "font/woff2",
}


def page_html() -> str:
    """The page markup, read fresh on every call.

    Deliberately not cached at import: a server left running from an earlier
    session would keep serving the page as it was then, and a UI change checked
    against it would look like a change that does not work rather than a stale
    process.

    Re-reading comes from the page cache on a loopback-only, single-user tool
    where the page is fetched once per load. That is far cheaper than the
    failure mode it removes, and it means editing the file is enough: reload
    the browser and the edit is there.
    """
    return PAGE_PATH.read_text(encoding="utf-8")


def companion_html() -> str:
    """The Broker Companion's markup, read fresh on every call, like the page."""
    return COMPANION_PATH.read_text(encoding="utf-8")


#: What a link reaches outside /api/, by exact path.
DOCUMENTS: dict[str, Callable[[], str]] = {
    "/": page_html, "/companion": companion_html,
}
