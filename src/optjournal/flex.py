"""IBKR Flex Web Service access for optjournal.

The Flex protocol is two GETs through `net`'s one transport (`_download`): ask
for a statement (`SendRequest`) and redeem the reference code IBKR answers with
(`GetStatement`), each stage polled while IBKR says to wait. IBKR's failures
read as this module's errors: unreachable, busy, or a token it rejects, by the
error code in the reply's own element.

What one fetch of either query type runs through (`_fetch_archived`):

1. Request-budget protection. A cooldown per query ID, because IBKR cannot know
   whether *you* already asked a minute ago. Observed in practice: three
   identical statements fetched inside 60 seconds by a second process, all
   byte-identical, three requests spent for nothing.
2. Raw archiving. Every reply the reader can read whole as the statement asked
   for is written to disk (`archive.store`) before a row is stored from it. IBKR
   locks out clients that request too often, so re-parsing must never require
   re-requesting: `statement.read_statement` reads the archive.

The token itself is `keychain.py`'s.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from time import sleep
from typing import TypedDict

from optjournal import clock, ibkr
from optjournal.archive import store
from optjournal.config import FETCH_LOCK, FETCH_STATE, Refused, current_version
from optjournal.keychain import KEYRING_TIMEOUT_S, TokenRejected, read_token
from optjournal.locks import DEFAULT_TIMEOUT_S, LockTimeout, locked, write_atomic
from optjournal.net import FetchError, RateLimited, get
from optjournal.outcome import Cause
from optjournal.statement import NOT_XML, FlexError, read_reply

log = logging.getLogger(__name__)

USER_AGENT = f"optjournal/{current_version()}"


class FetchLockTimeout(LockTimeout):
    """Another fetch held `FETCH_LOCK` for longer than this one would wait.

    Nothing was sent, so nothing was spent: "busy, try later", which is how the
    CLI (EXIT_THROTTLED), the page (a warning) and the job ledger (`busy`) read
    it, by its cause. Its own type because every OTHER `LockTimeout` means
    something is wedged: the migration lock and the settings lock both wait two
    minutes for work that takes milliseconds.
    """

    cause = Cause.BUSY

    def __init__(self) -> None:
        super().__init__("another IBKR fetch is running, so this one sent nothing; "
                         "try again when it ends")


@contextlib.contextmanager
def _fetch_lock(archive_dir: Path, timeout_s: float) -> Iterator[None]:
    """Hold `FETCH_LOCK` for the block, its wait raising `FetchLockTimeout`: the
    whole check-download-record sequence, in the archive, so one journal's
    fetches do not serialise against another's.

    Only the WAIT is translated: the block runs outside the `try`, so a lock
    timeout from anything it calls keeps its own type.
    """
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(locked(archive_dir / FETCH_LOCK, timeout_s=timeout_s))
        except LockTimeout:
            raise FetchLockTimeout() from None
        yield


class FetchCooldown(RuntimeError):
    """A fetch was refused locally because the same query ran too recently.

    Deliberately not a `FlexError`: nothing was sent, so no request was spent.
    Callers should treat it the way they treat IBKR throttling -- back off
    quietly, retry later -- but the distinction matters when diagnosing,
    because one means IBKR pushed back and the other means we never asked.
    """

    cause = Cause.COOLDOWN

    def __init__(self, query_id: str, last_fetch: datetime, retry_after_s: int):
        super().__init__(
            f"query {query_id} was fetched at "
            f"{last_fetch.isoformat(timespec='seconds')}; retry in {retry_after_s}s"
        )

#: The poll for one statement. Each stage is asked up to MAX_RETRIES times while
#: IBKR answers that it is not done (`_poll`), sleeping
#: ``min(RETRY_INTERVAL * 2**i, MAX_RETRY_INTERVAL)`` between two asks, so
#: MAX_RETRIES - 1 sleeps a stage and the last answer stands:
#:
#:     MAX_RETRIES=4  ->  [30, 60, 120] = 210s a stage  ->  420s for both
#:
#: Patience beyond a few minutes buys nothing: an Activity statement is
#: regenerated once a day, so one that is not ready in five minutes is still
#: there at the next scheduled sync. This ladder is a part of
#: `FETCH_WORST_CASE_S`, which a person's wait for the lock is sized from.
MAX_RETRIES = 4
RETRY_INTERVAL = 30
MAX_RETRY_INTERVAL = 120

#: Worst-case time `fetch` spends SLEEPING between polls, derived from the
#: constants above and measured against `_download`'s own loop in a test.
POLL_WORST_CASE_S = 2 * sum(
    min(RETRY_INTERVAL * (2**i), MAX_RETRY_INTERVAL) for i in range(MAX_RETRIES - 1)
)


#: The most silence a Flex request waits through, its socket's timeout: a reply
#: that sends nothing for a minute is a stall, not slowness, and the poll handles
#: a slow GENERATION. Passed to each request rather than set process-wide, which
#: would also bound the web server's own sockets.
FETCH_SOCKET_TIMEOUT_S = 60

#: The bound on each Flex request, from the lookup of IBKR's name to the reply's
#: last byte (`net.get`), which the socket's timeout does not bound: a reply
#: trickled faster than it, or a lookup that does not return, would hold a job
#: thread, its file lock and its `running` row. Not a budget for the whole fetch:
#: `_download` polls, so the wall-clock ceiling is `FETCH_WORST_CASE_S` and this
#: bounds each request inside it.
#:
#: The largest real statement measured is a year's, 1,040,077 bytes (2025-08-10
#: to 2026-08-03, measured 2026-12-03). Twice that, for a busier year, arrives in
#: 120s at 17 KB/s, about 140 kbit/s, and a link slower than that is one no fetch
#: should hold the lock over.
FETCH_REQUEST_S = 120

#: Worst-case wall time of one fetch, from taking the lock to stamping the
#: cooldown: the keyring read, the polling sleeps, every request of both stages
#: running to its bound, and the wait for the archive's own lock, which `store`
#: waits for as long as a lock waits by default (`locks.DEFAULT_TIMEOUT_S`).
#: 30 + 420 + 960 + 120 = 1530s.
FETCH_WORST_CASE_S = int(
    KEYRING_TIMEOUT_S + POLL_WORST_CASE_S
    + 2 * MAX_RETRIES * FETCH_REQUEST_S + DEFAULT_TIMEOUT_S
)

#: How long a person's fetch (`interactive`) waits for another fetch to release
#: `FETCH_LOCK`: LONGER THAN THE FETCH IT WAITS FOR, with a minute to spare, so
#: `optjournal sync` run beside the app waits its turn rather than failing.
FETCH_LOCK_TIMEOUT_S = FETCH_WORST_CASE_S + 60

#: How long the APP's fetches wait for it: the scheduler's jobs and the page's
#: Sync. Short, because both read its timeout (`FetchLockTimeout`) as "busy, try
#: later" (the job gives its instant back, the page shows a warning), and a long
#: wait holds the scheduler's one job thread, so every other due job waits behind
#: a statement generating elsewhere.
FETCH_LOCK_WAIT_S = 30


#: Where IBKR serves the Flex Web Service.
BASE_URL = "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService"

#: The token in a Flex request URL. It travels there as typed, so an error that
#: quotes the URL quotes the token, and each masked error below is raised
#: `from None` so the unmasked one is not printed as its cause.
_URL_TOKEN = re.compile(r"([?&]t=)[^&]+")


def _masked(message: str) -> str:
    return _URL_TOKEN.sub(r"\1***", message)


#: The roots of IBKR's Flex replies: a request's answer or either stage's error
#: (`FlexStatementResponse`), and the statement itself (`FlexQueryResponse`).
_FLEX_ROOTS = frozenset({"FlexStatementResponse", "FlexQueryResponse"})


class FlexUnreachable(FlexError):
    """IBKR could not be reached, or failed on its side: no network yet after a
    wake, DNS, a timeout, a dropped connection, a 5xx, a reply that is not a Flex
    document (its maintenance page).

    Transient (`cause`), so the scheduler retries it the same day
    (`runner._gives_back`): nothing about the token, the query or the journal is
    wrong.
    """

    cause = Cause.TRANSIENT


class FlexBusy(FlexError):
    """IBKR could not answer now, for a reason that clears by itself.

    IBKR documents these codes with "Please try again shortly": a server under
    heavy load (1009), P&L data not ready (1008 and its siblings), too many
    requests (1018), generation still in progress (1019). Its web tier's HTTP 429
    says the same. Nothing about the token, the query or the journal is wrong,
    and the remedy is to wait.
    """

    cause = Cause.TRANSIENT


class FlexLockout(FlexError):
    """IBKR locked the token out after too many requests (1025). Asking again
    deepens it, so nothing retries it inside the run."""

    cause = Cause.THROTTLED


@dataclass(frozen=True, slots=True)
class FetchResult:
    """An archived Flex reply, unparsed: `statement.read_reply` reads it."""

    raw_path: Path
    raw_bytes: int
    #: Set when the download was byte-identical to a file already archived,
    #: in which case `raw_path` points at that pre-existing file and nothing
    #: new was written.
    duplicate_of: Path | None = None

    @property
    def is_duplicate(self) -> bool:
        return self.duplicate_of is not None


#: IBKR error codes that mean "this token is no good", with what each one is
#: actually telling you. Measured against the live endpoint on 2026-09-24: a token
#: past its lifetime answered 1012, and the same token after being regenerated in
#: Client Portal answered 1015 -- so the pair is how you tell "it aged out" from
#: "it was replaced", which is worth keeping distinct in the message. These are
#: the only two codes IBKR's error table describes as a token problem.
_TOKEN_CODES = {
    "1012": "expired",
    "1015": "invalid, which is also what a token reads as once it has been "
            "regenerated in Client Portal",
}

#: IBKR error codes whose documented message ends "Please try again shortly",
#: 1009 ("The server is under heavy load") among them, so none of them sends the
#: reader to replace a token that works. See `FlexBusy`.
_TRANSIENT_CODES = frozenset({
    "1001", "1004", "1005", "1006", "1007", "1008", "1009", "1018", "1019", "1021",
})

_LOCKOUT_CODE = "1025"

#: The codes each stage is asked again for: another statement is generating
#: (1019), and, once asked, this one is not ready yet (1003).
_SEND_AGAIN = frozenset({"1019"})
_GET_AGAIN = frozenset({"1003", "1019"})


def _refusal(code: str | None, message: str | None) -> Exception:
    """The error IBKR's `code` is, carrying what IBKR said."""
    said = f"Flex API Error {code}: {message}"
    if code in _TRANSIENT_CODES:
        return FlexBusy(
            f"IBKR could not answer just now (error {code}); nothing is wrong "
            f"with the token or the query, try again later.\n  IBKR said: {said}")
    if code in _TOKEN_CODES:
        return TokenRejected(
            f"IBKR says the Flex token it was sent is {_TOKEN_CODES[code]}. Nothing "
            f"here can retry past that.\n  IBKR said: {said}")
    if code == _LOCKOUT_CODE:
        return FlexLockout(said)
    return FlexError(said)


def _ask(url: str) -> tuple[bytes, ET.Element]:
    """IBKR's reply to `url` and its root, which is a Flex document's. Every way
    the request fails is a `FlexError` with the token masked."""
    try:
        body = get(url, what="IBKR", headers={"User-Agent": USER_AGENT},
                   timeout_s=FETCH_SOCKET_TIMEOUT_S, within_s=FETCH_REQUEST_S)
    except FetchError as exc:
        # A 429 is IBKR asking to be asked later, and a 5xx and every failure to
        # get a whole reply clear by themselves; any other 4xx is this request
        # being wrong, which a retry would only repeat.
        said = _masked(str(exc))
        if isinstance(exc, RateLimited):
            raise FlexBusy(f"IBKR could not answer just now ({said}); nothing is wrong "
                           f"with the token or the query, try again later") from None
        failed = exc.status is not None and exc.status < 500
        raise (FlexError if failed else FlexUnreachable)(said) from None
    # A page from IBKR's web tier or a captive portal, well-formed or not,
    # and a reply cut short are all IBKR not answering: try later.
    try:
        root: ET.Element | None = ET.fromstring(body)
    except NOT_XML:
        root = None
    if root is None or root.tag not in _FLEX_ROOTS:
        start = body[:60].decode("utf-8", "replace").strip() or "(empty)"
        raise FlexUnreachable(
            f"IBKR's reply is not a whole Flex document; it starts {start!r}. "
            f"IBKR answers like this while it is down: try again later")
    return body, root


def _poll(url: str, *, again: frozenset[str]) -> tuple[bytes, ET.Element]:
    """IBKR's answer to `url`, asked again while it answers an error in `again`,
    up to MAX_RETRIES asks; any other error, or the last ask's, is raised."""
    attempt = 0
    while True:
        body, root = _ask(url)
        if root.tag != "FlexStatementResponse" or root.findtext("Status") == "Success":
            return body, root
        code = root.findtext("ErrorCode")
        if code not in again or attempt == MAX_RETRIES - 1:
            raise _refusal(code, root.findtext("ErrorMessage"))
        wait = min(RETRY_INTERVAL * 2**attempt, MAX_RETRY_INTERVAL)
        attempt += 1
        log.info("IBKR answered %s; asking again in %ds (attempt %d/%d)",
                 code, wait, attempt, MAX_RETRIES)
        sleep(wait)


def _state_path(archive_dir: Path) -> Path:
    """The last fetch per query id, beside the archive rather than in the
    database, so `fetch` stays usable with no database and the guard survives a
    rebuild."""
    return archive_dir / FETCH_STATE


def _load_state(archive_dir: Path) -> tuple[dict[str, dict[str, str]], str | None]:
    """The per-query fetch log, and what is wrong with it: None when it reads,
    or does not exist yet."""
    path = _state_path(archive_dir)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError) as exc:
        return {}, f"{path.name}: {exc}"
    if not isinstance(data, dict):
        return {}, f"{path.name} holds no record of fetches"
    unread = sorted(query for query, entry in data.items() if _stamped(entry) is None)
    return data, (f"{path.name}: no time it can read for query {', '.join(unread)}"
                  if unread else None)


def _stamped(entry: object) -> str | None:
    """An entry's last fetch when it reads as a time, else None: what every
    reader of the fetch log takes for a damaged entry."""
    text = entry.get("last_fetch") if isinstance(entry, dict) else None
    return text if isinstance(text, str) and clock.parse_stamp(text) else None


def _read_state(archive_dir: Path) -> dict[str, dict[str, str]]:
    """Load the per-query fetch log, treating any damage as absent.

    A corrupt sidecar must not block fetching -- the guard is a courtesy to
    the request budget, not a correctness invariant, so it fails open, and the
    collection status says so (`fetch_log_damage`).
    """
    return _load_state(archive_dir)[0]


def fetch_log_damage(archive_dir: Path) -> str | None:
    """What a fetch log that fails open has wrong, or None when it reads: the
    cooldown it guards is off while it is damaged, until a fetch writes it again,
    which the collection status says (`ledger.Fault.FETCH_LOG`)."""
    return _load_state(archive_dir)[1]


def _write_state(archive_dir: Path, state: dict[str, dict[str, str]]) -> None:
    archive_dir.mkdir(parents=True, exist_ok=True)
    write_atomic(_state_path(archive_dir), json.dumps(state, indent=2, sort_keys=True).encode())


def _check_cooldown(archive_dir: Path, query_id: str, cooldown_s: int) -> None:
    last = clock.parse_stamp(last_fetch(archive_dir, query_id))
    if last is None:
        return
    elapsed = clock.now() - last
    if elapsed < timedelta(seconds=cooldown_s):
        raise FetchCooldown(
            query_id=query_id,
            last_fetch=last,
            retry_after_s=int((timedelta(seconds=cooldown_s) - elapsed).total_seconds()),
        )


def cooldown_ends(archive_dir: Path, query_id: str) -> int | None:
    """The epoch second `query_id`'s Activity Statement cooldown ends, past or
    to come, or None for a query never fetched: what the page counts the
    cooldown down from with the clock alone."""
    last = clock.parse_stamp(last_fetch(archive_dir, query_id))
    return None if last is None else int(last.timestamp()) + ibkr.ACTIVITY.cooldown_s


def last_fetch(archive_dir: Path, query_id: str) -> str | None:
    """ISO timestamp of the last fetch of `query_id`, or None if never or its
    entry is damaged (`_stamped`)."""
    return _stamped(_read_state(archive_dir).get(query_id))


def _record_fetch(archive_dir: Path, query_id: str, digest: str, path: Path) -> None:
    state = {query: entry for query, entry in _read_state(archive_dir).items()
             if _stamped(entry)}
    state[query_id] = {
        "last_fetch": clock.stamp(),
        "sha256": digest,
        "archive": path.name,
    }
    _write_state(archive_dir, state)


def _download(token: str, query_id: str, from_date: str | None,
              to_date: str | None) -> bytes:
    """IBKR's statement for `query_id` over the period, if one is given."""
    url = f"{BASE_URL}/SendRequest?t={token}&q={query_id}&v=3"
    if from_date:
        url += f"&fd={from_date}"
    if to_date:
        url += f"&td={to_date}"
    _, answer = _poll(url, again=_SEND_AGAIN)
    reference = answer.findtext("ReferenceCode")
    if not reference:
        raise FlexError("ReferenceCode missing in success response")
    body, _ = _poll(f"{BASE_URL}/GetStatement?t={token}&q={reference}&v=3",
                    again=_GET_AGAIN)
    return body


def fetch_confirms(
    query_id: str,
    *,
    archive_dir: Path,
    from_date: str | None,
    to_date: str | None,
    force: bool,
    interactive: bool,
) -> FetchResult:
    """Download a Trade Confirmation query, check that it reads, and archive it.

    Everything `fetch` protects is protected here too, and by the same code: the
    cross-process lock, the per-query cooldown, the content dedupe and the state
    stamp. The cooldown is keyed by QUERY ID, so the confirm query gets its own
    budget rather than sharing the statement's -- which is what makes polling this
    through the session (`ibkr.CONFIRM`) compatible with a daily statement sync.

    Its cooldown is shorter than the statement's: confirms change through the
    session, where an Activity Statement is regenerated once a day. See
    `ibkr.CONFIRM`.

    A period override must have both ends and end no later than today: a confirm
    is same-session, so today is the day it is for.
    """
    period = _check_period(from_date, to_date, latest=clock.today(),
                           weekdays_only=False)
    return _fetch_archived(
        query_id, period, expect=ibkr.CONFIRM, archive_dir=archive_dir,
        force=force, interactive=interactive)


def _norm_date(value: str | None) -> str | None:
    """Normalise a period-override date to the YYYYMMDD Flex expects.

    Accepts YYYY-MM-DD too, since that is the more natural thing to type and
    a rejected request still costs us one against IBKR's lockout budget.
    """
    if value is None:
        return None
    compact = value.replace("-", "").strip()
    if len(compact) != 8 or not compact.isdigit():
        raise Refused("period", f"date {value!r} is not YYYYMMDD or YYYY-MM-DD")
    return compact


#: The longest period IBKR serves per Flex request, as an inclusive span. The
#: two full-year statements in `raw/` are 20250801-20260731 and
#: 20250810-20260803, both accepted.
SPAN_DAYS = 365

#: How far behind the newest statement may fall before a sync asks for the whole
#: gap instead of the query's own `Last30CalendarDays`. Two days short of thirty,
#: so the oldest missing day is never lost to where in the day the sync runs.
GAP_DAYS = 28

#: Calendar years IBKR keeps before the current one: any saved Flex query serves
#: four previous calendar years plus the current one.
HISTORY_YEARS_KEPT = 4

#: Seconds between two requests of one token that a caller makes back to back,
#: as a history import's chunks are. IBKR's published pacing is 10 requests a
#: minute per token, and one fetch is at least two (SendRequest, GetStatement).
#: Thirty seconds keeps five chunks near four a minute when every statement is
#: ready at once, which is the case that would otherwise burst.
PAUSE_S = 30


def _weekday(day: date, step: int) -> date:
    """`day`, or the nearest weekday walking `step` days at a time from it."""
    while day.weekday() >= 5:
        day += timedelta(days=step)
    return day


def _period(start: date, end: date) -> tuple[str, str]:
    return start.strftime("%Y%m%d"), end.strftime("%Y%m%d")


def first_sync_window(today: date) -> tuple[str, str]:
    """The `fd`/`td` pair for a journal's first sync: the last year, as YYYYMMDD.

    WHY A NEW JOURNAL NEEDS ONE: the saved query is `Last30CalendarDays`, so
    without an override a new user's first sync returns a month and the older
    eleven are never asked for.

    IBKR's rules shape it, and each broken one costs a request against the
    lockout budget: `td` no later than yesterday, and no weekend dates. So the
    end rolls BACK to a weekday; the start needs no roll, because 364 days is
    exactly 52 weeks and it lands on the end's own weekday.
    """
    to = _weekday(today - timedelta(days=1), -1)
    return _period(to - timedelta(days=SPAN_DAYS - 1), to)


def gap_window(last: date | None, today: date) -> tuple[str, str] | None:
    """The `fd`/`td` pair from `last`, the newest activity statement's end, to
    yesterday, when that is more than `GAP_DAYS`; None when the query's 30 days
    cover it, or there is no statement.

    WHY: a laptop shut for five weeks would sync only the query's last 30 days
    on waking, and the days before them would never be asked for. The gap starts on the statement's
    last day (re-ingesting one day is a no-op) and is capped at the `SPAN_DAYS`
    IBKR serves per request, under the same weekday rules as `first_sync_window`.
    """
    if last is None:
        return None
    to = _weekday(today - timedelta(days=1), -1)
    if (to - last).days <= GAP_DAYS:
        return None
    return _period(_weekday(max(last, to - timedelta(days=SPAN_DAYS - 1)), 1), to)


def history_floor(opened: date | None, today: date) -> date:
    """The oldest day a history import asks for: the later of IBKR's retention
    (1 January, `HISTORY_YEARS_KEPT` years back) and the account's opening day."""
    floor = date(today.year - HISTORY_YEARS_KEPT, 1, 1)
    return floor if opened is None else max(floor, opened)


def history_chunks(
    covered_from: date, opened: date | None, today: date,
) -> list[tuple[str, str]]:
    """The requests a history import makes, NEWEST FIRST, as (fd, td) YYYYMMDD.

    It walks back from the oldest statement the journal holds, so a second
    import asks only for what the first did not reach, and an import that already
    reached the floor asks for nothing. Gaps between statements are not this
    function's to fill: the daily sync's 30-day overlap keeps the recent past
    whole.

    It reaches back to `history_floor`. Each chunk holds IBKR's rules the way
    `first_sync_window` does: at most `SPAN_DAYS` inclusive, no weekend dates,
    and nothing later than yesterday.

    ADJACENT CHUNKS SHARE A DAY, and so does the first chunk with the oldest
    statement. Ending a chunk the day before the next one starts leaves a hole
    whenever that start is a Monday: the day before is a Sunday, which rolls back
    to Friday, and a cash row dated that weekend is in neither request. Ingest is
    an idempotent upsert, so the shared day costs nothing.
    """
    floor = history_floor(opened, today)
    if covered_from <= floor:
        return []
    end = covered_from
    chunks: list[tuple[str, str]] = []
    while True:
        end = _weekday(end, -1)
        reach = end - timedelta(days=SPAN_DAYS - 1)
        start = _weekday(max(reach, floor), 1)
        if end < floor or start > end:
            return chunks
        chunks.append(_period(start, end))
        if reach <= floor:
            return chunks
        end = start


def _check_period(
    from_date: str | None, to_date: str | None, *, latest: date,
    weekdays_only: bool,
) -> tuple[str | None, str | None]:
    """The `fd`/`td` pair as YYYYMMDD, or ValueError for one IBKR would refuse.

    Checked HERE, before the lock, the cooldown or the keyring, because a refused
    request still counts against IBKR's lockout allowance. The rules are the ones
    `first_sync_window` keeps: both ends or neither, the end no later than
    `latest`, at most `SPAN_DAYS` inclusive, and (for an Activity Statement) no
    weekend dates. Refused rather than snapped to a weekday, so what is asked
    for is what was typed.
    """
    fd, td = _norm_date(from_date), _norm_date(to_date)
    if (fd is None) != (td is None):
        raise Refused(
            "period", "a period override needs both ends: IBKR refuses one without the "
                      "other, and the refusal costs a request")
    if fd is None or td is None:
        return None, None
    try:
        start = datetime.strptime(fd, "%Y%m%d").date()
        end = datetime.strptime(td, "%Y%m%d").date()
    except ValueError as exc:
        raise Refused("period", f"not a calendar date: {exc}") from None
    if start > end:
        raise Refused("period", f"the period starts {fd}, after its end {td}")
    if end > latest:
        raise Refused(
            "period", f"the period ends {td}, later than {latest:%Y%m%d}, the last day "
                      f"IBKR can report for this query")
    if (span := (end - start).days + 1) > SPAN_DAYS:
        raise Refused(
            "period", f"the period runs {span} days, from {fd} to {td}, and IBKR serves "
                      f"at most {SPAN_DAYS}")
    if weekdays_only:
        for edge, day, step in (("starts", start, 1), ("ends", end, -1)):
            if (nearest := _weekday(day, step)) != day:
                raise Refused(
                    "period", f"the period {edge} {day:%Y%m%d}, a {day:%A}, and IBKR "
                              f"refuses weekend dates; use {nearest:%Y%m%d}")
    return fd, td


def fetch(
    query_id: str,
    *,
    archive_dir: Path,
    from_date: str | None = None,
    to_date: str | None = None,
    force: bool = False,
    interactive: bool = False,
    token: str | None = None,
) -> FetchResult:
    """Download an Activity Statement query, check that it reads, and archive it.

    `from_date`/`to_date` accept YYYYMMDD or YYYY-MM-DD and ask IBKR to
    override the period baked into the query template, sent as the `fd`/`td`
    parameters. Support is not guaranteed for every query type; when ignored,
    the template's own period applies.

    Two independent protections apply, addressing different costs:

    * Before the request, a local cooldown per query ID. An Activity
      Statement is regenerated once a day, so a second fetch inside the
      window cannot return new information and can only spend a request
      against IBKR's lockout allowance. Raises `FetchCooldown` without
      sending anything. `force=True` bypasses it.
    * After the request, content dedupe. If the bytes match a file already
      archived, no second copy is written. The request is already spent by
      then, so this protects the archive rather than the budget.

    The reply is read whole by the ingest's own reader before it is archived, so
    every archived statement is one the ingest can read. One that is not a whole
    Flex document raises `FlexUnreachable` (IBKR down, try later); one the reader
    refuses (a Trade Confirmation, no FlexStatement, a value that does not parse)
    raises `StatementUnreadable`. Neither is archived or stamped.

    HELD UNDER A CROSS-PROCESS LOCK FROM THE CHECK TO THE STAMP, because the
    cooldown is otherwise check-then-act and the budget it guards is real. The
    stamp is written only after a SUCCESSFUL download (so a transient failure does
    not lock out a retry), which means the window between "cooldown cleared" and
    "cooldown recorded" spans the whole request. That window is wide, not
    theoretical: `read_token` alone takes seconds (measured in `keychain`), and the
    download retries while IBKR generates the statement. Losing that race spends
    two requests against a lockout allowance.

    A `threading.Lock` would not do: the page's Sync and the scheduler run in the
    server, while `optjournal fetch`, `sync` and `confirms` each run in a process
    of their own. The `sync` job's own lock (`runner.run_job`) is not redundant --
    it fails FAST for a second browser tab or a scheduled sync with "a sync is
    already running", which is a better answer than making someone wait. This
    lock is the correctness floor underneath it.

    The lock covers `force=True` too. Forcing skips the COOLDOWN, which is a
    judgement about whether new data can exist; it does not make two simultaneous
    downloads writing one archive directory a good idea.

    A period override IBKR would refuse (one end only, a weekend, an end of today
    or later, longer than `SPAN_DAYS`) raises ValueError before any of that, so it
    spends nothing.

    How long it waits for another fetch to finish follows from who asked: a
    person at a terminal (`interactive`) waits its turn (`FETCH_LOCK_TIMEOUT_S`),
    and the app, whose callers read the timeout as busy, waits briefly
    (`FETCH_LOCK_WAIT_S`).

    `token` is one the caller has just read (`optjournal setup`), which the fetch
    uses rather than ask the keychain again: on macOS each read can be a prompt.
    """
    period = _check_period(from_date, to_date,
                           latest=clock.today() - timedelta(days=1),
                           weekdays_only=True)
    return _fetch_archived(
        query_id, period, expect=ibkr.ACTIVITY, archive_dir=archive_dir,
        force=force, interactive=interactive, token=token)


def _fetch_archived(
    query_id: str,
    period: tuple[str | None, str | None],
    *,
    expect: ibkr.ReplyKind,
    archive_dir: Path,
    force: bool,
    interactive: bool,
    token: str | None = None,
) -> FetchResult:
    """The one fetch both query types run, under the lock from check to stamp.

    `period` is already checked, and `expect` is the kind the reply must be,
    which also names the file it is archived under and the cooldown its query
    waits.
    """
    with _fetch_lock(archive_dir,
                     FETCH_LOCK_TIMEOUT_S if interactive else FETCH_LOCK_WAIT_S):
        if not force:
            _check_cooldown(archive_dir, query_id, expect.cooldown_s)
        token = token or read_token()
        log.info("requesting Flex query %s", query_id)
        raw = _download(token, query_id, *period)
        # Read BEFORE archiving and before the stamp. The request is spent either
        # way, but a reply the ingest would refuse must not be archived, where
        # every later ingest would trip over it, and must not start a cooldown
        # that makes the retry wait for nothing.
        stmt = read_reply(raw, expect=expect, source=f"IBKR's reply to query {query_id}")
        path, duplicate_of = store(raw, stmt.blocks[0].meta, archive_dir)
        if duplicate_of is not None:
            log.info("reply identical to %s; not archiving a second copy", path.name)
        else:
            log.info("archived %d bytes to %s", len(raw), path)
        # A forced fetch of another period is not the reply the cooldown guards,
        # so it leaves the next scheduled fetch free.
        if not (force and period != (None, None)):
            _record_fetch(archive_dir, query_id, hashlib.sha256(raw).hexdigest(), path)
        return FetchResult(raw_path=path, raw_bytes=len(raw), duplicate_of=duplicate_of)


class SyncData(TypedDict):
    """The Sync button's block (`sync_data`)."""

    last_fetch: str | None
    cooldown_s: int
    cooldown_ends: int | None


def sync_data(archive_dir: Path, query_id: str | None) -> SyncData:
    """The Sync button's block: the statement query's last fetch and cooldown,
    read from `archive_dir`'s fetch log for `query_id`, the id in force."""
    return {
        "last_fetch": last_fetch(archive_dir, query_id) if query_id else None,
        "cooldown_s": ibkr.ACTIVITY.cooldown_s,
        "cooldown_ends": cooldown_ends(archive_dir, query_id) if query_id else None,
    }
