"""One GET for the public feeds and the updater, and the one family of ways it
fails.

Yahoo, tastytrade, Nasdaq and ForexFactory are asked through `get_json`, and
GitHub and IBKR's Flex Web Service through `get`, so the timeout, the headers and
the list of transport failures are written once. tastytrade's token exchange is
the one POST (`post_json`), over the same request. Every caller fails with a
`FetchError`, which carries the HTTP status for a caller to read its provider's
own (a 401 for an access token tastytrade no longer takes), and two statuses that every feed
means the same way have a name: `NotFound` and `RateLimited`. A reply a feed's
reader cannot read is `Malformed`. So a caller catches one type.
"""

from __future__ import annotations

import http.client
import json
import math
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any

from optjournal.config import current_version
from optjournal.locks import HELD
from optjournal.outcome import Cause

TIMEOUT_S = 15

#: The most of a body one read asks for.
_CHUNK = 64 * 1024

#: Every feed is asked under optjournal's own name and a JSON accept header, never
#: a browser's. Measured on 2026-12-18: to a Chrome user agent, and to Python's
#: default one, Yahoo answered 429 and Nasdaq sent nothing until the timeout;
#: to `optjournal/<version>` both answered 200. Nasdaq wants the version too:
#: a bare `optjournal` timed out.
HEADERS = {
    "User-Agent": f"optjournal/{current_version()}",
    "Accept": "application/json",
}


class FetchError(RuntimeError):
    """A GET that brought back no reply, or one its reader could not use.

    `status` is the HTTP status when the server answered with an error, and None
    for everything else. `retry_after` is the server's own header, verbatim.
    """

    cause = Cause.FEED

    def __init__(self, reason: str, *, status: int | None = None,
                 retry_after: str | None = None) -> None:
        super().__init__(reason)
        self.status = status
        self.retry_after = retry_after


class NotFound(FetchError):
    """The server answered 404: it has nothing at that address."""


class RateLimited(FetchError):
    """The server answered 429: it asks to be asked later, after `retry_after`."""

    cause = Cause.RATE_LIMITED


class Malformed(FetchError):
    """A reply came back, and its reader cannot read it as the feed."""


#: The statuses every feed means the same way, by the name each is raised as.
_NAMED = {404: NotFound, 429: RateLimited}


def nasdaq_code(payload: dict[str, Any]) -> str | None:
    """The answer code a Nasdaq reply states, `status.rCode`, or None where it
    states none. Nasdaq sends HTTP 200 for a refusal too, so this says what a
    reply is: "200" is an answer, and a reader takes nothing else as one."""
    status = payload.get("status")
    code = status.get("rCode") if isinstance(status, dict) else None
    return None if code is None else str(code)


def number(value: Any) -> float | None:
    """A JSON number as a finite float, or None for anything else: a null, a
    string, a boolean, which Python counts as an int and no feed means as a
    figure, and the NaN and Infinity Python's `json` reads and no JSON is."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value) if math.isfinite(value) else None


def get(url: str, *, what: str, headers: Mapping[str, str] = HEADERS,
        limit: int | None = None, timeout_s: float = TIMEOUT_S,
        within_s: float | None = None) -> bytes:
    """`url`'s body. Every failure is a `FetchError` whose message starts `what: `:
    a body of more than `limit` bytes, a read that waits `timeout_s` with nothing
    arriving, and a request without its whole reply `within_s` (`timeout_s`
    unless given) after it began.

    `within_s` BOUNDS THE WHOLE REQUEST, so every wait derived from it holds
    (`flex.FETCH_WORST_CASE_S`). The socket's timeout bounds each read, which a
    reply trickled faster never trips, and nothing bounds the lookup of the
    host's name, which Python cannot interrupt. So the request runs on a daemon
    thread, which stops reading at the deadline, and the caller stops waiting for
    it there.

    Refused (a `RuntimeError`, the bug it is, and no `FetchError` a caller would
    read as the feed failing) inside a block that holds what no request may
    wait under (`locks.holding`).
    """
    return _ask(urllib.request.Request(url, headers=dict(headers)), what=what,
                limit=limit, timeout_s=timeout_s, within_s=within_s)


def post_json(url: str, payload: Mapping[str, Any], *, what: str,
              headers: Mapping[str, str]) -> Any:
    """The JSON `url` answers `payload` with, sent as JSON. `get`'s bounds and
    its one family of failures, so a caller that reads a provider's own status
    (a 400 for credentials it refuses) reads it off the same `FetchError`. The
    body sent is in no message."""
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(), method="POST",
        headers={**headers, "Content-Type": "application/json"})
    body = _ask(request, what=what, limit=None, timeout_s=TIMEOUT_S, within_s=None)
    try:
        return json.loads(body)
    except ValueError as exc:
        raise FetchError(f"{what}: {type(exc).__name__}: {exc}") from exc


def _ask(request: urllib.request.Request, *, what: str, limit: int | None,
         timeout_s: float, within_s: float | None) -> bytes:
    """`request`'s body, as `get` bounds it and fails."""
    if (held := HELD.get()) is not None:
        raise RuntimeError(f"{what}: a request made while holding {held}, which it "
                           "would hold for as long as it takes")
    within = timeout_s if within_s is None else within_s
    answer: list[bytes | Exception] = []
    asking = threading.Thread(target=_read, args=(request, limit, timeout_s, within, answer),
                              name=f"get {what}", daemon=True)
    asking.start()
    asking.join(within)
    try:
        if not answer:
            # Worded as a socket's own timeout is, which the deadline may beat.
            raise TimeoutError("timed out")
        if isinstance(answer[0], Exception):
            raise answer[0]
        body = answer[0]
    except urllib.error.HTTPError as exc:
        raise _NAMED.get(exc.code, FetchError)(
            f"{what}: HTTP {exc.code}", status=exc.code,
            retry_after=exc.headers.get("retry-after") if exc.headers else None,
        ) from exc
    except (urllib.error.URLError, OSError, ValueError,
            http.client.HTTPException) as exc:
        # `HTTPException` for a body cut short (IncompleteRead), which is neither
        # an `OSError` nor a `URLError`.
        raise FetchError(f"{what}: {type(exc).__name__}: {exc}") from exc
    if limit is not None and len(body) > limit:
        raise FetchError(f"{what}: sent more than {limit} bytes")
    return body


def _read(request: urllib.request.Request, limit: int | None, timeout_s: float,
          within_s: float, answer: list[bytes | Exception]) -> None:
    """`request`'s body, up to `limit` bytes and one more, or what stopped it,
    into `answer`. It stops reading at the deadline, so a request its caller has
    stopped waiting for does not go on reading a reply trickled to it."""
    deadline = time.monotonic() + within_s
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            body = bytearray()
            while limit is None or len(body) <= limit:
                if time.monotonic() >= deadline:
                    raise TimeoutError("timed out")
                if not (chunk := response.read1(_CHUNK if limit is None
                                                else limit + 1 - len(body))):
                    # `read1` reads a body cut short as its end.
                    if getattr(response, "length", None):
                        raise http.client.IncompleteRead(bytes(body), response.length)
                    break
                body += chunk
            answer.append(bytes(body))
    except Exception as exc:  # handed to the caller, which says what it was
        answer.append(exc)


def get_json(url: str, *, what: str, headers: Mapping[str, str] = HEADERS) -> Any:
    """`url`'s JSON. Every failure is a `FetchError` whose message starts `what: `."""
    body = get(url, what=what, headers=headers)
    try:
        return json.loads(body)
    except ValueError as exc:
        raise FetchError(f"{what}: {type(exc).__name__}: {exc}") from exc
