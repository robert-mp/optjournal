"""The Flex fetch, and the reader's contract over the demo's statement."""

from __future__ import annotations

import threading
import traceback
from datetime import UTC, datetime, timedelta
from pathlib import Path

import conftest
import pytest
from conftest import DEMO_STATEMENT, flex_error

from optjournal import flex, ibkr, keychain
from optjournal.config import FETCH_LOCK, Refused
from optjournal.outcome import Cause
from optjournal.statement import StatementUnreadable, read_statement

# --- retry budget -------------------------------------------------------------
#
# The polling ceiling is not a free parameter, because the fetch lock's timeout
# is sized from it. These pin the arithmetic.


def test_the_poll_worst_case_is_what_the_loop_sleeps(ibkr, tmp_path):
    """MEASURED against the loop, not recomputed from a formula.

    The worst case is driven here: SendRequest answers "in progress" until its
    last ask, then GetStatement answers "not ready" to every ask, and the last
    answer is the one raised. Two stages of MAX_RETRIES asks each, and a pause
    between two asks of one stage only.
    """
    def answer(stage, _query):
        sends = sum(1 for asked in ibkr.asked if asked[0] == "SendRequest")
        if stage == "SendRequest":
            return conftest.FLEX_ACCEPTED if sends == flex.MAX_RETRIES else flex_error("1019")
        return flex_error("1003", "Statement is not available.")

    ibkr.answer = answer
    with pytest.raises(flex.FlexError, match="1003") as caught:
        flex.fetch("7000001", archive_dir=tmp_path, force=True)
    assert not isinstance(caught.value, flex.FlexBusy)
    assert sum(ibkr.slept) == flex.POLL_WORST_CASE_S
    assert [stage for stage, *_ in ibkr.asked] == (
        ["SendRequest"] * flex.MAX_RETRIES + ["GetStatement"] * flex.MAX_RETRIES)


def test_a_fetch_whose_every_wait_runs_to_its_bound_ends_within_its_worst_case(
        monkeypatch, tmp_path):
    """A person's wait for the fetch lock and the server's wait for a stopping run
    are sized from `FETCH_WORST_CASE_S`, so it is measured against a fetch whose
    every wait runs to its bound, on a clock the waits move: the keyring read,
    each ask of both stages, the pauses between them and the archive's lock. A
    worst case shorter than that fetch gives up on one that still works, and one
    longer than a second over it waits for nothing."""
    from contextlib import contextmanager

    from optjournal import archive, locks

    waited = [0.0]
    asks = {"SendRequest": 0, "GetStatement": 0}

    def wait(seconds: float) -> None:
        waited[0] += seconds

    def token() -> str:
        wait(keychain.KEYRING_TIMEOUT_S)
        return "tok"

    def get(url: str, *, timeout_s: float, within_s: float | None = None, **_) -> bytes:
        wait(timeout_s if within_s is None else within_s)
        stage = url.split("?")[0].rsplit("/", 1)[-1]
        asks[stage] += 1
        if asks[stage] < flex.MAX_RETRIES:
            return flex_error("1019")
        return (conftest.FLEX_ACCEPTED if stage == "SendRequest"
                else DEMO_STATEMENT.read_bytes())

    @contextmanager
    def locked(_path: Path, *, timeout_s: float = locks.DEFAULT_TIMEOUT_S):
        wait(timeout_s)
        yield

    monkeypatch.setattr(flex, "read_token", token)
    monkeypatch.setattr(flex, "get", get)
    monkeypatch.setattr(flex, "sleep", wait)
    monkeypatch.setattr(archive, "locked", locked)
    flex.fetch("7000001", archive_dir=tmp_path, force=True)
    assert asks == {"SendRequest": flex.MAX_RETRIES, "GetStatement": flex.MAX_RETRIES}
    assert waited[0] <= flex.FETCH_WORST_CASE_S < waited[0] + 1, (
        waited[0], flex.FETCH_WORST_CASE_S)


def _hold_the_fetch_lock(archive: Path, seconds: float) -> threading.Thread:
    from optjournal.locks import locked

    held = threading.Event()

    def hold() -> None:
        with locked(archive / FETCH_LOCK):
            held.set()
            threading.Event().wait(seconds)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    held.wait(5)
    return holder


def test_only_the_fetch_locks_own_wait_is_a_fetch_lock_timeout(tmp_path, monkeypatch):
    """The CLI reads `FetchLockTimeout` as "another fetch is running" and any other
    `LockTimeout` as an error, so the type must say which lock ran out: both
    fetches raise it for the fetch lock, and a lock timeout from the work under
    the lock is passed on as itself."""
    from optjournal.locks import LockTimeout

    monkeypatch.setattr(flex, "FETCH_LOCK_WAIT_S", 0.1)
    holder = _hold_the_fetch_lock(tmp_path, 1.0)
    with pytest.raises(flex.FetchLockTimeout):
        flex.fetch("7000001", archive_dir=tmp_path, force=True)
    with pytest.raises(flex.FetchLockTimeout):
        flex.fetch_confirms("7000002", archive_dir=tmp_path,
                            from_date=None, to_date=None, force=True, interactive=False)
    holder.join()

    def wedged(*_a, **_k):
        raise LockTimeout("another process held some.lock for more than 120s.")

    monkeypatch.setattr(flex, "read_token", wedged)
    with pytest.raises(LockTimeout) as caught:
        flex.fetch("7000001", archive_dir=tmp_path, force=True)
    assert not isinstance(caught.value, flex.FetchLockTimeout)


# --- request-budget guard -----------------------------------------------------
#
# Every fetch spends one request against an IBKR allowance that locks the token
# out when exhausted, and a statement is regenerated once a day, so a second
# fetch inside the window cannot return new information and can only cost. The
# cooldown is the only thing standing between a retry loop and a lockout.
#
# What makes it fragile is ORDERING rather than arithmetic. The guard has to fire
# before anything with a side effect, and a fetch with no check, or with it after
# `read_token` or the download, still behaves correctly on every happy path.


def _record(archive_dir, query_id, when):
    """Write the fetch-state file the cooldown reads, as `_record_fetch` does."""
    flex._write_state(archive_dir, {
        str(query_id): {"last_fetch": when.isoformat(timespec="seconds"),
                        "sha256": "x" * 64, "archive": "activity-x.xml"},
    })


def test_a_recent_fetch_is_refused_before_anything_is_spent(tmp_path, monkeypatch):
    """The guard runs before the keyring, let alone before the network.

    Asserted by making both fail loudly: if `fetch` reaches either one, this test
    errors with that call's message instead of raising FetchCooldown, which names
    the ordering regression precisely. A test that only asserted FetchCooldown
    would still pass if the guard had drifted after the download.
    """
    def no(*_a, **_k):
        raise AssertionError("a request was spent before the cooldown was checked")

    monkeypatch.setattr(flex, "read_token", no)
    monkeypatch.setattr(flex, "_download", no)

    _record(tmp_path, "7000001", datetime.now(UTC) - timedelta(seconds=60))
    with pytest.raises(flex.FetchCooldown):
        flex.fetch("7000001", archive_dir=tmp_path)


def test_each_reply_kind_waits_out_its_own_cooldown(tmp_path, monkeypatch):
    """A confirm is polled through the session, so its query waits its own
    shorter cooldown (`ibkr.CONFIRM`), and a statement's waits the statement's:
    fetched between the two ago, the confirm reaches the keyring and the
    statement is refused."""
    def no_token(*_a, **_k):
        raise keychain.TokenMissing("reached the keyring")

    monkeypatch.setattr(flex, "read_token", no_token)
    ago = (ibkr.CONFIRM.cooldown_s + ibkr.ACTIVITY.cooldown_s) // 2
    when = (datetime.now(UTC) - timedelta(seconds=ago)).isoformat(timespec="seconds")
    flex._write_state(tmp_path, {query_id: {"last_fetch": when} for query_id in
                                 ("7000001", "7000002")})
    with pytest.raises(keychain.TokenMissing):
        flex.fetch_confirms("7000002", archive_dir=tmp_path,
                            from_date=None, to_date=None, force=False, interactive=False)
    with pytest.raises(flex.FetchCooldown):
        flex.fetch("7000001", archive_dir=tmp_path)


def test_force_bypasses_the_cooldown_deliberately(tmp_path, monkeypatch):
    """`force=True` is the documented override, so it must reach the token.

    Proven by asserting it gets PAST the guard: TokenMissing here means the
    cooldown let it through, which is the whole claim. Stopping at the keyring
    keeps this test off the network.
    """
    def no_token(*_a, **_k):
        raise keychain.TokenMissing("reached the keyring")

    monkeypatch.setattr(flex, "read_token", no_token)
    _record(tmp_path, "7000001", datetime.now(UTC) - timedelta(seconds=60))
    with pytest.raises(keychain.TokenMissing):
        flex.fetch("7000001", archive_dir=tmp_path, force=True)


@pytest.mark.parametrize("entry", ["2026-10-21T17:59:00", {"last_fetch": 5}, ["x"],
                                   {"last_fetch": "not-a-timestamp"}],
                         ids=["string", "number", "list", "unparseable"])
def test_a_damaged_entry_is_damage_to_every_reader_of_the_fetch_log(tmp_path, monkeypatch,
                                                                    entry):
    """The fetch log's readers agree on what a damaged entry is: the collection
    status names it, the Sync button reads no fetch, and the fetch fails open past
    it. The log is ours, so damage means something went wrong here: failing open
    costs one request, where failing closed would lock the archive out for good
    with no way to tell why."""
    import json

    def no_token(*_a, **_k):
        raise keychain.TokenMissing("reached the keyring")

    monkeypatch.setattr(flex, "read_token", no_token)
    (tmp_path / ".fetch-state.json").write_text(json.dumps({"7000001": entry}),
                                                encoding="utf-8")
    assert "7000001" in (flex.fetch_log_damage(tmp_path) or "")
    assert flex.sync_data(tmp_path, "7000001") == {
        "last_fetch": None, "cooldown_s": ibkr.ACTIVITY.cooldown_s, "cooldown_ends": None}
    with pytest.raises(keychain.TokenMissing):
        flex.fetch("7000001", archive_dir=tmp_path)


@pytest.mark.parametrize("body", [b"{not json", b'{"7000001": {"last_fetch": "\xff"}}'],
                         ids=["not json", "not utf-8"])
def test_a_fetch_log_that_does_not_read_is_damage_to_every_reader(tmp_path, monkeypatch,
                                                                  body):
    """A fetch log damaged whole, down to bytes that are not text, fails open as a
    damaged entry does: the collection status names it, the Sync button reads no
    fetch, and the fetch goes on past it."""
    def no_token(*_a, **_k):
        raise keychain.TokenMissing("reached the keyring")

    monkeypatch.setattr(flex, "read_token", no_token)
    (tmp_path / ".fetch-state.json").write_bytes(body)
    assert ".fetch-state.json" in (flex.fetch_log_damage(tmp_path) or "")
    assert flex.sync_data(tmp_path, "7000001") == {
        "last_fetch": None, "cooldown_s": ibkr.ACTIVITY.cooldown_s, "cooldown_ends": None}
    with pytest.raises(keychain.TokenMissing):
        flex.fetch("7000001", archive_dir=tmp_path)


def test_a_fetch_stamped_without_an_offset_is_read_as_utc(tmp_path):
    """The sidecar is written in UTC, so a stamp with no offset is UTC, and the
    cooldown ends one cooldown after it, wherever the reader is."""
    flex._write_state(tmp_path, {"7000001": {"last_fetch": "2026-10-21T17:59:00"}})
    assert flex.cooldown_ends(tmp_path, "7000001") == int(
        datetime(2026, 10, 21, 17, 59, tzinfo=UTC).timestamp()) + ibkr.ACTIVITY.cooldown_s


# --------------------------------------------------------------------------
# A request's two bounds: the most silence it waits through (the socket's
# timeout) and the whole request's. A request neither bounds would hold a job
# thread, its file lock and its `running` row.
# --------------------------------------------------------------------------


def test_a_stalled_response_times_out_instead_of_hanging_forever(tmp_path, monkeypatch):
    """Against a REAL server that accepts and then says nothing.

    The whole point is behaviour under a stall, which no assertion about an
    attribute can show. A one-second timeout against a server that never replies
    is the smallest honest reproduction.
    """
    import socket
    import time

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    held: list[socket.socket] = []

    def stall() -> None:
        # Accept, then never write a response. The client is left waiting on recv,
        # which is exactly the failure mode being bounded.
        conn, _ = listener.accept()
        held.append(conn)

    thread = threading.Thread(target=stall, daemon=True)
    thread.start()
    try:
        monkeypatch.setattr(flex, "FETCH_SOCKET_TIMEOUT_S", 1)
        monkeypatch.setattr(flex, "BASE_URL", f"http://127.0.0.1:{port}/stalls")
        monkeypatch.setattr(flex, "read_token", lambda: "tok")
        started = time.monotonic()
        with pytest.raises(flex.FlexUnreachable) as caught:
            flex.fetch("7000001", archive_dir=tmp_path, force=True)
        elapsed = time.monotonic() - started
    finally:
        for conn in held:
            conn.close()
        listener.close()

    assert elapsed < 10, (
        f"the request took {elapsed:.1f}s against a 1s timeout, so the timeout is "
        "not reaching the socket -- a stalled Flex fetch would hold a job thread, "
        "its file lock and its `running` row forever"
    )
    assert "timed out" in str(caught.value).lower(), (
        f"the timeout surfaced as {caught.value!r}, not a recognisable timeout"
    )


def test_a_reply_that_keeps_arriving_is_read_whole_past_the_silence_it_is_cut_at(
        ibkr, tmp_path, monkeypatch):
    """`FETCH_SOCKET_TIMEOUT_S` is the most silence a request waits through, not
    the time its reply may take: a reply that keeps arriving, as a year's
    statement does over a slow link, is read whole within `FETCH_REQUEST_S`."""
    monkeypatch.setattr(flex, "FETCH_SOCKET_TIMEOUT_S", 1)
    ibkr.trickle["SendRequest"] = 0.03
    result = flex.fetch("7000001", archive_dir=tmp_path, force=True)
    assert result.raw_path.read_bytes() == conftest.DEMO_STATEMENT.read_bytes()


def test_a_fetch_installs_no_process_wide_timeout(ibkr, tmp_path):
    """`socket.setdefaulttimeout()` is PROCESS-GLOBAL, so a request that set it
    would also bound the web server's own accept and read sockets. A fetch passes
    its timeout to its own requests and leaves the process's default as it was."""
    import socket

    assert socket.getdefaulttimeout() is None, "premise: no default to begin with"
    flex.fetch("7000001", archive_dir=tmp_path, force=True)
    assert socket.getdefaulttimeout() is None, (
        "a fetch set a process-wide socket timeout, which now bounds the web "
        "server's sockets too")


# --------------------------------------------------------------------------
# What IBKR is asked, and which answers are asked again.
# --------------------------------------------------------------------------

def test_what_ibkr_is_asked(ibkr, tmp_path):
    """Both stages' URLs and parameters: the query and its period, then the
    reference code IBKR answered, each with the token and version 3."""
    flex.fetch("7000001", archive_dir=tmp_path, force=True,
               from_date="2025-01-06", to_date="20250110")
    assert [(stage, query) for stage, query, _ in ibkr.asked] == [
        ("SendRequest", {"t": "tok", "q": "7000001", "v": "3",
                         "fd": "20250106", "td": "20250110"}),
        ("GetStatement", {"t": "tok", "q": "REF", "v": "3"}),
    ]


@pytest.mark.parametrize(("stage", "code", "asks"), [
    ("SendRequest", "1019", 2), ("GetStatement", "1019", 2), ("GetStatement", "1003", 2),
    ("SendRequest", "1003", 1),
])
def test_only_the_codes_that_say_wait_are_asked_again(ibkr, tmp_path, stage, code, asks):
    """SendRequest is asked again while another statement generates (1019), and
    GetStatement while this one is not ready (1003) or generating (1019). Any
    other answer is the answer."""
    def answer(asked_stage, query):
        if asked_stage == stage and not any(a[0] == stage for a in ibkr.asked[:-1]):
            return flex_error(code)
        return conftest.FLEX_ACCEPTED if asked_stage == "SendRequest" else (
            DEMO_STATEMENT.read_bytes())

    ibkr.answer = answer
    if asks == 1:
        with pytest.raises(flex.FlexError, match=code):
            flex.fetch("7000001", archive_dir=tmp_path, force=True)
    else:
        flex.fetch("7000001", archive_dir=tmp_path, force=True)
        assert ibkr.slept == [flex.RETRY_INTERVAL]
    assert sum(a[0] == stage for a in ibkr.asked) == asks


# --------------------------------------------------------------------------
# A token IBKR refuses, told apart from a request it refuses.
# --------------------------------------------------------------------------

@pytest.mark.parametrize(("code", "message", "reads_as"), [
    ("1012", "Token has expired.", "expired"),
    ("1015", "Token is invalid.", "regenerated"),
])
def test_a_token_ibkr_refuses_is_rejected_by_its_code(ibkr, tmp_path, code, message,
                                                       reads_as):
    """1012 is a token past its lifetime and 1015 one regenerated in Client
    Portal, measured against the live endpoint. The message says which, and what
    IBKR said."""
    ibkr.answer = lambda stage, _query: flex_error(code, message)
    with pytest.raises(keychain.TokenRejected, match=reads_as) as caught:
        flex.fetch("7000001", archive_dir=tmp_path, force=True)
    assert "it was sent" in str(caught.value) and message in str(caught.value)


@pytest.mark.parametrize(("code", "cause"), [
    ("1003", Cause.REFUSED), ("1019", Cause.TRANSIENT), ("1025", Cause.THROTTLED),
    ("1020", Cause.REFUSED),
])
def test_every_other_code_is_the_stop_it_means(ibkr, tmp_path, code, cause):
    """Statement-not-ready once the asks run out, generation still running, the
    lockout and a code this journal has no reading for. None is a token problem,
    and each is the stop the runner records for it."""
    from optjournal.jobs import cause_of

    ibkr.answer = lambda stage, _query: flex_error(code, "IBKR's words.")
    with pytest.raises(flex.FlexError) as caught:
        flex.fetch("7000001", archive_dir=tmp_path, force=True)
    assert cause_of(caught.value) is cause
    assert f"{code}: IBKR's words." in str(caught.value)


# --------------------------------------------------------------------------
# A response body that is not a statement is refused before it is archived.
# --------------------------------------------------------------------------

_NO_STATEMENTS = (b'<FlexQueryResponse queryName="q" type="AF">'
                  b'<FlexStatements count="0"></FlexStatements></FlexQueryResponse>')
_TCF = (b'<FlexQueryResponse queryName="Confirms" type="TCF">'
        b'<FlexStatements count="1"><FlexStatement accountId="U1" fromDate="20260924"'
        b' toDate="20260924" whenGenerated="20260924;111200"><TradeConfirms/>'
        b'</FlexStatement></FlexStatements></FlexQueryResponse>')


def _serve(monkeypatch, body: bytes) -> None:
    """IBKR answering `body`, through the seam the payload harness replaces."""
    monkeypatch.setattr(flex, "read_token", lambda: "tok")
    monkeypatch.setattr(flex, "_download", lambda *_a: body)


#: What IBKR's web tier answers while the Flex service is down, well-formed or
#: not, a statement cut short, and pages declaring an encoding the parser cannot
#: read: one it does not support (a multi-byte one) and one it has no codec for.
_NOT_FLEX = {
    "html": b"<html><body>Scheduled maintenance</body></html>\n",
    "malformed": (b"<!DOCTYPE html><html><head><meta charset=utf-8><title>Maintenance"
                  b"</title></head><body>Scheduled maintenance</body></html>"),
    "empty": b"",
    "truncated": b'<FlexQueryResponse queryName="q" type="AF"><FlexStatements count="1">',
    "multi-byte": (b'<?xml version="1.0" encoding="Shift_JIS"?>'
                   b"<html><body>Scheduled maintenance</body></html>"),
    "no codec": (b'<?xml version="1.0" encoding="x-portal"?>'
                 b"<html><body>Sign in to continue</body></html>"),
}


@pytest.mark.parametrize("entry", [flex.fetch, flex.fetch_confirms],
                         ids=["fetch", "fetch_confirms"])
@pytest.mark.parametrize("stage", ["SendRequest", "GetStatement"])
@pytest.mark.parametrize("page", sorted(_NOT_FLEX))
def test_a_reply_that_is_not_a_flex_document_is_unreachable_try_later(
    ibkr, tmp_path, entry, stage, page,
):
    """IBKR down for maintenance is IBKR failing on its side, which clears by
    itself, whatever the page's markup and at either stage. It is the error every
    caller reads as "try again later", with nothing archived and no cooldown
    started."""
    ibkr.answer = lambda asked, _query: (
        _NOT_FLEX[page] if asked == stage else conftest.FLEX_ACCEPTED)
    with pytest.raises(flex.FlexUnreachable, match="not a whole Flex document"):
        entry("7000001", archive_dir=tmp_path, from_date=None, to_date=None, force=True,
              interactive=False)
    assert not list(tmp_path.glob("*.xml"))
    assert flex.cooldown_ends(tmp_path, "7000001") is None


@pytest.mark.parametrize("entry", [flex.fetch, flex.fetch_confirms],
                         ids=["fetch", "fetch_confirms"])
def test_a_reply_the_reader_cannot_parse_is_neither_archived_nor_stamped(
    tmp_path, monkeypatch, entry,
):
    """The reader runs before the archive. A reply holding a value it cannot read
    is refused there, naming the value, rather than archived, stamped, and refused
    by every ingest after it."""
    from test_confirms import CONFIRM_XML

    whole = (DEMO_STATEMENT.read_bytes() if entry is flex.fetch
             else CONFIRM_XML.encode())
    broken = whole.replace(b'dateTime="', b'dateTime="MULTI', 1)
    _serve(monkeypatch, broken)
    with pytest.raises(StatementUnreadable, match="could not be parsed: dateTime='MULTI"):
        entry("7000001", archive_dir=tmp_path, from_date=None, to_date=None, force=True,
              interactive=False)
    assert not list(tmp_path.glob("*.xml"))
    assert flex.cooldown_ends(tmp_path, "7000001") is None


@pytest.mark.parametrize("entry", [flex.fetch, flex.fetch_confirms],
                         ids=["fetch", "fetch_confirms"])
def test_a_reply_that_states_no_type_is_neither_archived_nor_stamped(tmp_path, monkeypatch,
                                                                    entry):
    """Every reply IBKR sends states its type. One that does not is not known to be
    the statement asked for, so it is refused before it is archived, where the
    confirm's own reader would refuse it on every poll."""
    _serve(monkeypatch, _TCF.replace(b' type="TCF"', b""))
    with pytest.raises(StatementUnreadable, match="states no type"):
        entry("7000001", archive_dir=tmp_path, from_date=None, to_date=None, force=True,
              interactive=False)
    assert not list(tmp_path.glob("*.xml"))
    assert flex.cooldown_ends(tmp_path, "7000001") is None


def test_a_trade_confirmation_in_the_archive_is_refused_by_the_ingest(tmp_path, conn):
    """A confirmation already archived under an activity name writes nothing."""

    from optjournal.ingest import ingest_file

    path = tmp_path / "activity-20260924T111200Z.xml"
    path.write_bytes(_TCF)
    with pytest.raises(StatementUnreadable, match="Trade Confirmation"):
        ingest_file(conn, path)
    assert conn.execute("SELECT COUNT(*) FROM statements").fetchone()[0] == 0


@pytest.mark.parametrize("body", [b"", b"<FlexQueryResponse", _NO_STATEMENTS],
                         ids=["empty", "malformed", "no-statements"])
def test_loading_an_unreadable_file_raises_the_typed_error(tmp_path, body):
    """So the CLI can print one line about it instead of a ParseError traceback."""
    path = tmp_path / "activity-bad.xml"
    path.write_bytes(body)
    with pytest.raises(StatementUnreadable, match="activity-bad.xml"):
        read_statement(path)


# --------------------------------------------------------------------------
# A busy server is not a rejected token.
# --------------------------------------------------------------------------

@pytest.mark.parametrize(("code", "message"), [
    ("1009", "The server is under heavy load. Statement could not be generated "
             "at this time. Please try again shortly."),
    ("1008", "MTM and FIFO P/L data is not ready at this time. Please try again "
             "shortly."),
    ("1018", "Too many requests have been made from this token. Please try again "
             "shortly."),
    ("1001", "Statement could not be generated at this time. Please try again "
             "shortly."),
])
def test_a_busy_server_is_a_retry_later_not_a_rejected_token(
    ibkr, tmp_path, code, message,
):
    """Only the CODE tells a busy server from an expired token. The remedy for one
    is waiting and for the other Client Portal, and sending someone to Client
    Portal because IBKR is busy is wrong."""
    ibkr.answer = lambda stage, _query: flex_error(code, message)
    with pytest.raises(flex.FlexBusy) as caught:
        flex.fetch("7000001", archive_dir=tmp_path, force=True)
    assert not isinstance(caught.value, keychain.TokenRejected)
    assert f"error {code}" in str(caught.value)
    assert "try again later" in str(caught.value)
    assert "Client Portal" not in str(caught.value)


@pytest.mark.parametrize(("status", "cause"), [
    (503, Cause.TRANSIENT), (429, Cause.TRANSIENT), (404, Cause.REFUSED),
])
def test_only_an_http_error_that_clears_by_itself_is_transient(ibkr, tmp_path, status,
                                                               cause):
    """A transient stop is what lets the scheduler retry `sync` the same day, so it
    names only what a retry can fix: IBKR's own 5xx, and a 429, IBKR asking to be
    asked later. Any other 4xx is this request being wrong, and a retry would only
    repeat it."""
    from optjournal.jobs import cause_of

    ibkr.answer = lambda stage, _query: (status, b"")
    with pytest.raises(flex.FlexError, match=f"HTTP {status}") as caught:
        flex.fetch("7000001", archive_dir=tmp_path, force=True)
    assert cause_of(caught.value) is cause


def test_no_network_is_unreachable(tmp_path, monkeypatch):
    """Nothing listening, as after a wake before the network is back."""
    monkeypatch.setattr(flex, "read_token", lambda: "tok")
    monkeypatch.setattr(flex, "BASE_URL", "http://127.0.0.1:9/Flex")
    with pytest.raises(flex.FlexUnreachable, match="IBKR: URLError"):
        flex.fetch("7000001", archive_dir=tmp_path, force=True)


def test_a_token_with_a_space_inside_never_reaches_the_error_message(tmp_path,
                                                                    monkeypatch):
    """The token travels in the URL, and a failed request's message can quote the
    URL. That message is what the run ledger, the Sync reply and the command line
    show, every retry, so the token must not be in it."""
    token = "123456789012 345678901234"
    monkeypatch.setattr(flex, "read_token", lambda: token)
    monkeypatch.setattr(flex, "BASE_URL", "http://127.0.0.1:9/FlexWebService")
    with pytest.raises(flex.FlexUnreachable) as caught:
        flex.fetch("7000001", archive_dir=tmp_path, force=True)
    assert "SendRequest?t=***&q=7000001" in str(caught.value)
    # The whole traceback, as a log prints it, and not the message alone, because
    # the cause would quote the URL the message masked.
    shown = "".join(traceback.format_exception(caught.value))
    for part in token.split():
        assert part not in shown


@pytest.mark.parametrize("stored", ["123456789012 345678901234", "1" * 129])
def test_a_stored_token_that_cannot_be_one_is_a_credentials_failure(
    tmp_path, monkeypatch, stored,
):
    """A token put in the keychain by hand, past `write_token`'s check, still
    reaches the read. Sent as typed it would make a URL no request can carry,
    which reads as IBKR down and is retried every day. It is the token, so it is
    `TokenRejected`, nothing is sent, and no line of the traceback carries it."""
    monkeypatch.setattr(keychain.keyring, "get_password", lambda service, account: stored)

    def no_request(*_a):
        raise AssertionError("a request was built with a token that cannot be one")

    monkeypatch.setattr(flex, "_download", no_request)
    with pytest.raises(keychain.TokenRejected, match="Nothing was sent") as caught:
        flex.fetch("7000001", archive_dir=tmp_path, force=True)
    shown = "".join(traceback.format_exception(caught.value))
    assert stored.split()[0] not in shown


# --------------------------------------------------------------------------
# A period override IBKR would refuse is refused here, for free.
# --------------------------------------------------------------------------

def _no_request_allowed(monkeypatch) -> None:
    def spent():
        raise AssertionError("reached the keyring, so a request was about to be spent")

    monkeypatch.setattr(flex, "read_token", spent)


def _weekday_before(day, weekday: int):
    while day.weekday() != weekday:
        day -= timedelta(days=1)
    return day


def _market_today():
    from optjournal import clock

    return clock.today()


@pytest.mark.parametrize(("from_date", "to_date"), [
    ("20260105", None),
    (None, "20260105"),
], ids=["from-only", "to-only"])
def test_one_end_of_a_period_is_refused_before_anything_is_spent(
    tmp_path, monkeypatch, from_date, to_date,
):
    _no_request_allowed(monkeypatch)
    with pytest.raises(Refused, match="both"):
        flex.fetch("7000001", archive_dir=tmp_path, from_date=from_date,
                   to_date=to_date, force=True)


def test_a_period_is_at_most_a_year_counting_both_ends(tmp_path, monkeypatch):
    """IBKR serves 365 days with both ends counted: 20250102 to 20260101 goes,
    and the one day more, to 20260102, is refused before anything is spent."""
    asked: list[tuple[str | None, str | None]] = []

    def download(_token, _query_id, from_date, to_date):
        asked.append((from_date, to_date))
        return DEMO_STATEMENT.read_bytes()

    monkeypatch.setattr(flex, "read_token", lambda: "tok")
    monkeypatch.setattr(flex, "_download", download)
    flex.fetch("7000001", archive_dir=tmp_path, force=True,
               from_date="20250102", to_date="20260101")
    assert asked == [("20250102", "20260101")]
    _no_request_allowed(monkeypatch)
    with pytest.raises(Refused, match="366 days"):
        flex.fetch("7000001", archive_dir=tmp_path, force=True,
                   from_date="20250102", to_date="20260102")


def test_a_statement_period_ending_today_or_later_is_refused(tmp_path, monkeypatch):
    """An Activity Statement ends at the previous day; IBKR refuses a later `td`."""
    _no_request_allowed(monkeypatch)
    today = _market_today()
    with pytest.raises(Refused, match="later than"):
        flex.fetch("7000001", archive_dir=tmp_path,
                   from_date=(today - timedelta(days=30)).strftime("%Y%m%d"),
                   to_date=today.strftime("%Y%m%d"), force=True)


def test_a_valid_period_and_a_same_day_confirm_still_go_through(tmp_path,
                                                                 monkeypatch):
    """The checks must not refuse what IBKR accepts: a weekday period ending
    yesterday or earlier, and a confirm covering today (it is same-session)."""
    friday = _weekday_before(_market_today() - timedelta(days=1), 4)
    asked: list[str | None] = []

    def download(_token, _query_id, _from_date, to_date):
        asked.append(to_date)
        return _TCF if to_date == today else DEMO_STATEMENT.read_bytes()

    today = _market_today().strftime("%Y%m%d")
    monkeypatch.setattr(flex, "read_token", lambda: "tok")
    monkeypatch.setattr(flex, "_download", download)
    flex.fetch("7000001", archive_dir=tmp_path, force=True,
               from_date=(friday - timedelta(days=4)).strftime("%Y%m%d"),
               to_date=friday.strftime("%Y-%m-%d"))
    flex.fetch_confirms("7000002", archive_dir=tmp_path,
                        from_date=today, to_date=today, force=True, interactive=False)
    assert asked == [friday.strftime("%Y%m%d"), today]


def test_the_user_agent_names_the_running_version(ibkr, tmp_path):
    """IBKR is told which optjournal asks: the version this code is."""
    from optjournal.config import current_version

    flex.fetch("7000001", archive_dir=tmp_path, force=True)
    assert {headers["User-Agent"] for _stage, _query, headers in ibkr.asked} == {
        f"optjournal/{current_version()}"}


def test_a_forced_fetch_of_another_period_leaves_the_scheduled_sync_free(tmp_path,
                                                                         monkeypatch):
    """A history chunk or a `--from/--to --force` asks for a period the scheduled
    sync never asks for, so it is not today's statement fetched. The next sync may
    still ask, and the sync's own fetch still starts the cooldown."""
    _serve(monkeypatch, DEMO_STATEMENT.read_bytes())
    flex.fetch("7000001", archive_dir=tmp_path, force=True,
               from_date="20250106", to_date="20250110")
    flex.fetch("7000001", archive_dir=tmp_path)
    with pytest.raises(flex.FetchCooldown):
        flex.fetch("7000001", archive_dir=tmp_path)


def test_a_forced_fetch_of_the_querys_own_period_still_starts_the_cooldown(tmp_path,
                                                                             monkeypatch):
    """`sync --force` with no period fetches the very statement the cooldown
    guards, so the next scheduled sync waits it out rather than spend a second
    request on it."""
    _serve(monkeypatch, DEMO_STATEMENT.read_bytes())
    flex.fetch("7000001", archive_dir=tmp_path, force=True)
    with pytest.raises(flex.FetchCooldown):
        flex.fetch("7000001", archive_dir=tmp_path)


def test_any_fetch_that_lands_mends_a_damaged_entry_of_another_query(tmp_path,
                                                                     monkeypatch):
    """An entry damaged under a query no longer in force (an old id, a confirm id
    since cleared) is mended by the next fetch of any query, so the collection
    status stops saying the cooldown is off. Another query's entry that reads is
    kept: its cooldown still holds."""
    import json

    _serve(monkeypatch, DEMO_STATEMENT.read_bytes())
    (tmp_path / ".fetch-state.json").write_text(
        json.dumps({"7000002": {"last_fetch": "not-a-timestamp"}}), encoding="utf-8")
    flex.fetch("7000001", archive_dir=tmp_path)
    assert flex.fetch_log_damage(tmp_path) is None
    flex.fetch("7000002", archive_dir=tmp_path, force=True)
    flex.fetch("7000001", archive_dir=tmp_path, force=True)
    with pytest.raises(flex.FetchCooldown):
        flex.fetch("7000002", archive_dir=tmp_path)
