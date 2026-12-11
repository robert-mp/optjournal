"""tastytrade's own IV rank, read from the reader's tastytrade account.

A leaf over `net`, like ``marketdata``: it knows how to ask tastytrade for the
volatility figures it publishes per underlying, and how to read the answer. No
database, no journal shapes, no page.

WHY THEIRS AND NOT A RANK COMPUTED HERE. The watchlist's rank is read against
tastytrade's platform, so the figure wanted is the one that platform shows. This
journal used to divide CBOE's 30-day implied vol by CBOE's trailing-year range,
tastytrade's published formula over another series, which came within 15 points
of theirs on ten symbols, until CBOE began refusing the request (a Cloudflare
block, measured 2026-12-10). tastytrade's API returns the figure itself, so
nothing is computed here at all: ``implied-volatility-index-rank`` is the rank
their service designates, already resolved between the two it carries (its
``implied-volatility-index-rank-source`` names which), and it is passed on as
sent. Not clamped either: a reading outside 0 to 100 is theirs to publish.

It still solves nothing, so ``blackscholes`` stays out of the watchlist path and
only ``replay`` and ``demo`` import it.

WHAT IT COSTS IS A CREDENTIAL. The endpoint answers only an OAuth2 access token
for the reader's own tastytrade account: a personal OAuth client's secret and a
grant's refresh token, exchanged for a token that lives fifteen minutes. The
refresh token does not expire, so the pair is held like the Flex token: in the OS
keyring, in one entry, never in a file, an argument, a log line or the page's
payload. A grant with the ``read`` scope is all this needs, and all it should be
given. Production only: tastytrade's sandbox answers 502 for this endpoint.

ONE REQUEST FOR THE WHOLE WATCHLIST, where CBOE took two per symbol.

THE SAME REPLY CARRIES EACH UNDERLYING'S EARNINGS REPORT: its expected date and,
for some, when in the day it is released. Read here too (`fetch_reports`), as the
watchlist's second source for an earnings date, behind Nasdaq. Second, because of
what the live reply showed for 17 watched symbols on 2026-12-10:

* Where both listed an upcoming date (9 symbols) the dates were identical.
* tastytrade lists the next report OR the most recent one. Seven symbols that
  had reported in the last seven weeks still carried that past date.
* Its `estimated` flag was false on every row, a fund with no report included,
  so it does not tell an announced date from a projected one. What did differ:
  the two dates Nasdaq called announced carried a `time-of-day`, and the six it
  called estimates carried none.
"""

from __future__ import annotations

import getpass
import json
import math
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

import keyring

from optjournal.net import FetchError, Malformed, get_json, post_json

BASE_URL = "https://api.tastyworks.com"

#: The keyring entry holding both halves of the credential, as one JSON object.
#: One entry, so the keychain asks once.
KEYRING_SERVICE = "tastytrade-oauth"

#: tastytrade rejects a request with no `User-Agent`, and asks for
#: `product/version`, saying the two can be anything.
_HEADERS = {"User-Agent": "optjournal/1.0", "Accept": "application/json"}

#: How long a keyring call may take. A keychain waiting on an unlock prompt does
#: not answer at all (`keychain` has the measurement), and the watchlist's
#: refresh waits on this.
KEYRING_TIMEOUT_S = 10.0

#: Longest client secret or refresh token this stores. tastytrade documents no
#: format for either, so this bounds the write without asserting a shape.
SECRET_MAX_LEN = 2048

#: How long "no credentials" and "tastytrade refused them" are remembered before
#: the keyring and tastytrade are asked again. The watchlist refreshes on a timer,
#: and without this each refresh would wake the keychain, or spend a refused
#: token exchange, for an answer that changes only when the reader saves new
#: ones, which forgets it at once (`forget_session`).
SETUP_RECHECK_S = 15 * 60

#: Refreshed this long before tastytrade's own expiry, so a token is never sent
#: in its last seconds.
_EXPIRY_MARGIN_S = 60

#: An access token's lifetime where the exchange does not state one.
_ACCESS_TOKEN_S = 15 * 60

#: Symbols per request. tastytrade states no limit for this endpoint; its quote
#: endpoint takes 100, and this keeps the URL short.
_SYMBOLS_PER_REQUEST = 50

#: The statuses tastytrade refuses a client secret and refresh token with.
_REFUSED = (400, 401, 403)

_MISSING = ("no tastytrade credentials are stored: add the client secret and the "
            "refresh token in Settings")


class CredentialsMissing(FetchError):
    """No usable tastytrade credentials in the OS keyring. The reader's to
    clear, in Settings, and no retry does."""


class CredentialsUnreadable(FetchError):
    """The OS keyring did not answer in time, or refused the call."""


class CredentialsRefused(FetchError):
    """tastytrade refused the credentials, rather than the request made with
    them. The reader's to clear, as a missing pair is."""


@dataclass(frozen=True)
class Credentials:
    """The two secrets. Neither is in the `repr`, so neither reaches a log line
    or a traceback through this object."""

    client_secret: str = field(repr=False)
    refresh_token: str = field(repr=False)


@dataclass(frozen=True)
class IvRank:
    """One symbol's IV rank as tastytrade publishes it."""

    #: tastytrade's rank in percent (45.67, not 0.4567), as sent.
    rank: float
    #: Their implied-volatility index, the level the rank places, in percent.
    #: None when they sent a rank without one.
    iv_index: float | None
    #: When tastytrade last updated its implied-vol figures, as an epoch. Theirs,
    #: not the moment of the fetch. None when they sent no stamp.
    as_of: int | None


#: tastytrade's `time-of-day` codes, in the words the watchlist prints for a
#: release's timing (`earnings.Earnings.timing`).
_TIME_OF_DAY = {"BTO": "before open", "DMT": "during market hours",
                "AMC": "after close"}


@dataclass(frozen=True)
class EarningsReport:
    """One symbol's earnings report as tastytrade lists it."""

    #: The expected report date, an ISO day. tastytrade lists the NEXT report or
    #: the most recent one, so this can be in the past: the caller, which knows
    #: what today is, decides whether it is still a date to show.
    day: str
    #: "before open", "during market hours", "after close", or None when
    #: tastytrade does not say. The only sign in the reply of how firm the date
    #: is: see the module docstring. Its `estimated` flag is not carried, because
    #: it was false on every row measured.
    timing: str | None


# --- the credential ------------------------------------------------------------

#: Held by the one keyring call allowed at a time, until it returns. A keychain
#: waiting on a prompt nobody answers never lets its call finish, so a thread per
#: call would leak one per watchlist refresh; this way a stuck call costs one
#: thread, and every later call waits its deadline out and says so.
_KEYRING_BUSY = threading.Lock()


def keyring_account() -> str:
    """The account the entry is filed under: the OS user, as the Flex token's is
    (`keychain.keyring_account`)."""
    return getpass.getuser()


def _keyring_call[T](work: Callable[[], T], timeout_s: float, *, detail: bool) -> T:
    """Run one keyring call with a deadline, on a daemon thread.

    A daemon, so a call still blocked in the OS cannot keep the process alive:
    Python cannot interrupt a thread blocked in a syscall, so the deadline has to
    be a wait on another thread.

    `detail` adds the backend's own message to a refusal. Off for a write: a
    backend that echoes what it was handed would put the secret in the message.
    """
    deadline = time.monotonic() + timeout_s
    stuck = (f"the OS keyring did not answer within {timeout_s:g}s, usually because "
             f"it is waiting for you to unlock it. Check for a system prompt and try "
             f"again; if none is showing, a restart clears it")
    if not _KEYRING_BUSY.acquire(timeout=timeout_s):
        raise CredentialsUnreadable(stuck)
    outcome: list[tuple[bool, Any]] = []

    def run() -> None:
        try:
            outcome.append((True, work()))
        except Exception as exc:  # handed to the caller below
            outcome.append((False, exc))
        finally:
            _KEYRING_BUSY.release()

    worker = threading.Thread(target=run, name="tastytrade-keyring", daemon=True)
    worker.start()
    worker.join(max(0.0, deadline - time.monotonic()))
    if not outcome:
        raise CredentialsUnreadable(stuck)
    answered, value = outcome[0]
    if not answered:
        why = f"{type(value).__name__}: {value}" if detail else type(value).__name__
        raise CredentialsUnreadable(f"the OS keyring refused the call ({why})") from None
    return value


def read_credentials(*, timeout_s: float = KEYRING_TIMEOUT_S) -> Credentials:
    """The stored client secret and refresh token, under `keyring_account()`.

    Raises `CredentialsMissing` when nothing usable is stored and
    `CredentialsUnreadable` when the keyring did not answer.
    """
    account = keyring_account()
    stored = _keyring_call(
        lambda: keyring.get_password(KEYRING_SERVICE, account), timeout_s, detail=True)
    if not stored:
        raise CredentialsMissing(_MISSING)
    try:
        parsed = json.loads(stored)
    except ValueError:
        parsed = None
    secret = parsed.get("client_secret") if isinstance(parsed, dict) else None
    token = parsed.get("refresh_token") if isinstance(parsed, dict) else None
    if not (isinstance(secret, str) and secret and isinstance(token, str) and token):
        raise CredentialsMissing(
            "the keyring's tastytrade entry is not one this journal wrote: save "
            "the client secret and the refresh token again in Settings")
    return Credentials(client_secret=secret, refresh_token=token)


def secret_problem(value: str, what: str) -> str | None:
    """Why `value`, already stripped, cannot be stored as `what`, or None.

    Whitespace inside is a problem: neither value has any, so it is a paste of
    something else. The sentence names the field and never the value.
    """
    if not value:
        return f"there is no {what}: paste the one tastytrade showed you"
    if any(c.isspace() for c in value):
        return (f"the {what} has a space or line break inside it: copy it again "
                f"from tastytrade")
    if len(value) > SECRET_MAX_LEN:
        return (f"the {what} is {len(value)} characters, over the {SECRET_MAX_LEN} "
                f"this stores, so it is not one")
    return None


def write_credentials(creds: Credentials, *, timeout_s: float = KEYRING_TIMEOUT_S) -> str:
    """Store both secrets in the OS keyring. Returns the account they are under.

    Nothing here echoes, logs or returns either value. A session built on the
    previous pair is forgotten, so the next request uses these. Raises
    `CredentialsUnreadable` when the keyring refused the write or did not answer.
    """
    stored = json.dumps({"client_secret": creds.client_secret,
                         "refresh_token": creds.refresh_token})
    account = keyring_account()
    _keyring_call(
        lambda: keyring.set_password(KEYRING_SERVICE, account, stored),
        timeout_s, detail=False)
    forget_session()
    return account


# --- the session ---------------------------------------------------------------


class _Session:
    """The access token in use, and a setup problem recently found.

    The lock guards these fields only and is never held across a request or a
    keyring call, so a save is not kept waiting behind a slow exchange. Two
    refreshes at once each exchange; both tokens work.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.token: str | None = None
        self.expires = 0.0
        #: (when, which error, its message) for missing or refused credentials.
        self.setup: tuple[float, type[FetchError], str] | None = None


_SESSION = _Session()


def forget_session() -> None:
    """Drop the access token and any remembered setup problem."""
    with _SESSION.lock:
        _SESSION.token = None
        _SESSION.setup = None


def _access_token(*, fresh: bool = False) -> str:
    """A usable access token: the one held, or a new one from the keyring's pair.

    `fresh` skips the one held, for a request tastytrade answered 401 to.
    """
    now = time.monotonic()
    with _SESSION.lock:
        if not fresh and _SESSION.token and now < _SESSION.expires:
            return _SESSION.token
        if _SESSION.setup and now - _SESSION.setup[0] < SETUP_RECHECK_S:
            _when, error, message = _SESSION.setup
            raise error(message)
    try:
        token, lifetime_s = exchange(read_credentials())
    except (CredentialsMissing, CredentialsRefused) as exc:
        with _SESSION.lock:
            _SESSION.token = None
            _SESSION.setup = (now, type(exc), str(exc))
        raise
    with _SESSION.lock:
        _SESSION.token = token
        _SESSION.expires = time.monotonic() + max(0.0, lifetime_s - _EXPIRY_MARGIN_S)
        _SESSION.setup = None
    return token


def exchange(creds: Credentials) -> tuple[str, float]:
    """A new access token for `creds`, and how many seconds it lives.

    `CredentialsRefused` when tastytrade refuses the pair (HTTP 400, 401 or 403),
    which no retry fixes; a plain `FetchError` for anything else. The reply's
    body is never put in a message: only the status.
    """
    try:
        payload = post_json(f"{BASE_URL}/oauth/token", {
            "grant_type": "refresh_token",
            "refresh_token": creds.refresh_token,
            "client_secret": creds.client_secret,
        }, what="tastytrade token", headers=_HEADERS)
    except FetchError as exc:
        if exc.status in _REFUSED:
            raise CredentialsRefused(
                f"tastytrade refused the saved credentials (HTTP {exc.status}): the "
                f"client secret was regenerated or the grant was deleted. Create a "
                f"grant again and save both in Settings", status=exc.status) from None
        raise
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token:
        raise Malformed("tastytrade token: the reply carried no access token")
    lifetime = _number(payload.get("expires_in"))
    return token, lifetime if lifetime and lifetime > 0 else _ACCESS_TOKEN_S


# --- the figures ---------------------------------------------------------------


def _theirs(symbol: str) -> str:
    """A watchlist symbol in tastytrade's symbology: a share class is `BRK/B`
    there, where the watchlist holds `BRK.B` or `BRK-B`."""
    return symbol.strip().upper().replace(".", "/").replace("-", "/")


def _number(value: Any) -> float | None:
    """A finite float, or None. tastytrade sends its decimals as JSON strings,
    which `net.number` does not read. Booleans are not numbers here, for `bool`
    being an `int`."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _epoch(value: Any) -> int | None:
    """An ISO-8601 stamp as an epoch, or None. One with no offset is UTC, which
    is what tastytrade sends."""
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return int((at if at.tzinfo else at.replace(tzinfo=UTC)).timestamp())


def _items(payload: Any) -> list[dict[str, Any]]:
    """The per-underlying objects of a `/market-metrics` reply, or `Malformed`.

    A reply with no item list is a failure and not "nothing to report": an error
    page read as an empty answer would be kept as one.
    """
    data = payload.get("data") if isinstance(payload, dict) else None
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise Malformed("tastytrade market-metrics: the reply carried no items")
    return [item for item in items if isinstance(item, dict)]


def _ours(item: Mapping[str, Any], asked: Mapping[str, Iterable[str]]) -> Iterable[str]:
    """The watchlist's spellings of the symbol an item is for."""
    return asked.get(str(item.get("symbol") or "").upper(), ())


def parse_ranks(payload: Any, asked: Mapping[str, Iterable[str]]) -> dict[str, IvRank]:
    """Read the ranks out of a `/market-metrics` reply.

    `asked` maps tastytrade's spelling of each symbol to the watchlist's, and
    the result is keyed by the watchlist's. A symbol tastytrade returned no rank
    for is left out: that is an answer, and the caller reports it as unranked.

    Separate from the fetch for `marketdata.parse_chart`'s reason: the suite
    exercises it against a literal and never touches the network.
    """
    out: dict[str, IvRank] = {}
    for item in _items(payload):
        rank = _number(item.get("implied-volatility-index-rank"))
        if rank is None:
            continue
        level = _number(item.get("implied-volatility-index"))
        as_of = _epoch(item.get("implied-volatility-updated-at"))
        for symbol in _ours(item, asked):
            out[symbol] = IvRank(rank=rank * 100,
                                 iv_index=None if level is None else level * 100,
                                 as_of=as_of)
    return out


def parse_reports(payload: Any,
                  asked: Mapping[str, Iterable[str]]) -> dict[str, EarningsReport]:
    """Read each underlying's earnings report out of a `/market-metrics` reply.

    Keyed like `parse_ranks`. A symbol is left out when tastytrade lists no
    report for it (a fund), no readable date, or marks the report not `visible`,
    which is its own word for one it does not show.
    """
    out: dict[str, EarningsReport] = {}
    for item in _items(payload):
        report = item.get("earnings")
        if not isinstance(report, dict) or report.get("visible") is False:
            continue
        day = report.get("expected-report-date")
        if not isinstance(day, str):
            continue
        try:
            date.fromisoformat(day)
        except ValueError:
            continue
        timing = _TIME_OF_DAY.get(str(report.get("time-of-day") or "").upper())
        for symbol in _ours(item, asked):
            out[symbol] = EarningsReport(day=day, timing=timing)
    return out


def _metrics(names: list[str]) -> Any:
    """One `/market-metrics` request for `names`, in tastytrade's spelling."""
    # Their documented form: commas as they are, a slash percent-encoded.
    url = (f"{BASE_URL}/market-metrics?symbols="
           f"{urllib.parse.quote(','.join(names), safe=',')}")

    def ask(token: str) -> Any:
        return get_json(url, what="tastytrade market-metrics",
                        headers={**_HEADERS, "Authorization": f"Bearer {token}"})

    try:
        try:
            return ask(_access_token())
        except FetchError as exc:
            if exc.status != 401:
                raise
        # 401 is an access token that expired early or was revoked: one new
        # exchange, then the answer stands.
        return ask(_access_token(fresh=True))
    except FetchError as exc:
        if exc.status == 403:
            raise CredentialsRefused(
                "tastytrade answered that this grant may not read market metrics "
                "(HTTP 403): the OAuth client needs the read scope. Create a grant "
                "with it and save both in Settings", status=403) from None
        raise


def _fetch[T](
    symbols: Iterable[str],
    parse: Callable[[Any, Mapping[str, Iterable[str]]], dict[str, T]],
) -> dict[str, T]:
    """`parse` over one request per `_SYMBOLS_PER_REQUEST` of `symbols`."""
    asked: dict[str, list[str]] = {}
    for symbol in symbols:
        asked.setdefault(_theirs(symbol), []).append(symbol)
    names = sorted(asked)
    out: dict[str, T] = {}
    for start in range(0, len(names), _SYMBOLS_PER_REQUEST):
        out.update(parse(_metrics(names[start:start + _SYMBOLS_PER_REQUEST]), asked))
    return out


def fetch_ranks(symbols: Iterable[str]) -> dict[str, IvRank]:
    """tastytrade's IV rank for each of `symbols` that has one.

    One request per `_SYMBOLS_PER_REQUEST` symbols. A symbol missing from the
    result has no rank at tastytrade. Raises `CredentialsMissing` or
    `CredentialsRefused` when the reader has to save credentials first, and any
    other `FetchError` when the request failed and is worth making again.
    """
    return _fetch(symbols, parse_ranks)


def fetch_reports(symbols: Iterable[str]) -> dict[str, EarningsReport]:
    """tastytrade's earnings report for each of `symbols` that has one listed.

    The same request as `fetch_ranks`, and the same errors.
    """
    return _fetch(symbols, parse_reports)
