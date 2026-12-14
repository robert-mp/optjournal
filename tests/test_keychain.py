"""The Flex token in the OS keyring: the writer, the bounded reader, the rule.

`keyring.set_password` and `keyring.get_password` are patched in every test that
reaches them, because the suite must never touch the developer's own credential
store.
"""

from __future__ import annotations

import threading

import pytest

from optjournal import jobs, keychain, runner
from optjournal.config import Home, Refused


def test_a_test_that_forgets_its_fake_meets_a_keyring_that_refuses():
    """conftest's guard, in this process and in a command a test runs: the
    backend is the one that refuses every call, never the OS keyring. Asked
    without a keyring call, so a broken guard fails here without reaching it."""
    import subprocess
    import sys

    import keyring

    asked = "import keyring; print(type(keyring.get_keyring()).__module__)"
    run = subprocess.run([sys.executable, "-c", asked], capture_output=True, text=True,
                         encoding="utf-8", check=True, timeout=60)
    assert {type(keyring.get_keyring()).__module__, run.stdout.strip()} == {
        "keyring.backends.fail"}


# --------------------------------------------------------------------------
# write_token, the one writer of the keyring entry.
#
# `keyring.set_password` is patched throughout. A test that stored a fake token
# in the developer's real credential store would break the journal it was run
# from.
# --------------------------------------------------------------------------

def _captured_keyring(monkeypatch) -> list[tuple[str, str, str]]:
    wrote: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        keychain.keyring, "set_password",
        lambda service, account, token: wrote.append((service, account, token)),
    )
    return wrote


@pytest.mark.parametrize("bad", ["123456789012 345678901234", "123456\t789012",
                                 "123456\n789012"])
def test_write_token_refuses_a_token_with_whitespace_inside(monkeypatch, bad):
    """The token goes into the request URL as typed, so a space inside one makes
    a URL no request can be sent with. Refused with what to do, nothing stored."""
    wrote = _captured_keyring(monkeypatch)
    with pytest.raises(Refused, match="inside"):
        keychain.write_token(bad)
    assert wrote == []


def test_a_keychain_that_refuses_to_replace_an_entry_says_how_to_fix_it(monkeypatch):
    """The failure with the least guessable remedy.

    `keyring` writes on macOS by DELETING the existing item and adding a fresh
    one, and an item created by a different program refuses the delete with
    errSecInvalidOwnerEdit. So an entry that reads back perfectly cannot be
    replaced, and the raw error says only `(-25244, 'Unknown Error')`, which
    names neither the cause nor the one command that fixes it.

    The status is read off the exception CHAIN, the way the macOS backend reports
    it, rather than scraped out of the rendered message.
    """
    cause = Exception(-25244, "Unknown Error")

    def refuse(service, account, token):
        raise RuntimeError("Can't store password on keychain") from cause

    monkeypatch.setattr(keychain.keyring, "set_password", refuse)
    with pytest.raises(Refused) as caught:
        keychain.write_token("123456789012345")
    message = str(caught.value)
    assert message.startswith("the OS keyring refused the write: "), message
    assert "errSecInvalidOwnerEdit" in message, "the status is not named"
    assert "security delete-generic-password" in message, "no remedy is offered"
    assert keychain.KEYRING_SERVICE in message
    assert f"-a {keychain.keyring_account()}" in message, "the remedy does not name the account"


def test_an_unrecognised_keyring_failure_is_passed_through_not_guessed_at(
    monkeypatch,
):
    """Advice invented for a status this does not know would be worse than the
    original error. Only the two ownership refusals get a remedy; everything else
    keeps its own text, and still arrives as a `keyring` refusal so callers have
    one thing to catch."""
    def refuse(service, account, token):
        raise RuntimeError("the keychain is on fire")

    monkeypatch.setattr(keychain.keyring, "set_password", refuse)
    with pytest.raises(Refused, match="on fire") as caught:
        keychain.write_token("123456789012345")
    assert caught.value.kind == "keyring"
    assert "security delete-generic-password" not in str(caught.value), (
        "a remedy was offered for a status whose remedy is unknown"
    )


def test_a_keyring_that_echoes_what_it_was_handed_does_not_quote_the_token(monkeypatch):
    """A backend's own words are passed on, and a backend that puts the value it
    was handed into them would put the token in the reply and the log. So the
    value is withheld from the words, and the backend's error is not chained,
    where a traceback would print it whole."""
    token = "123456789012345"

    def echo(service, account, value):
        raise RuntimeError(f"cannot store {value!r}")

    monkeypatch.setattr(keychain.keyring, "set_password", echo)
    with pytest.raises(Refused) as caught:
        keychain.write_token(token)
    message = str(caught.value)
    assert "cannot store" in message and token not in message, message
    assert caught.value.__cause__ is None, "the backend's message rides the traceback"


# --------------------------------------------------------------------------
# A keychain that never answers is a failure with a cause, not a hang.
# --------------------------------------------------------------------------

def _drain(release: threading.Event) -> None:
    """Answer every stuck keyring call and wait for it to return.

    The pending calls are shared by every reader in the process, so one still
    pending when the next test starts would count against that test's cap and
    hold its reads, and a write finishing late would count as a save made during
    it.
    """
    import time

    release.set()
    deadline = time.monotonic() + 5
    while (any(t.name.startswith("keyring-") for t in threading.enumerate())
           and time.monotonic() < deadline):
        time.sleep(0.01)
    assert not any(t.name.startswith("keyring-") for t in threading.enumerate()), (
        "a keyring call outlived its test")


def _stuck(release: threading.Event, calls: list[int], *, then: str | None):
    """A `get_password` whose first call blocks until `release`; with `then`,
    every later call answers it at once, as a keychain unlocked since."""
    def get_password(service, account):
        calls.append(1)
        if then is None or len(calls) == 1:
            release.wait(30)
            return "tok"
        return then

    return get_password


def _keyring_threads() -> int:
    return sum(t.name == "keyring-read" for t in threading.enumerate())


def test_one_keychain_call_that_never_returns_does_not_block_reads_for_good(
    monkeypatch,
):
    """If every later read waited on the one stuck call, which never returns, the
    process could not read the token again until restarted. Every fetch would
    fail as unreadable and the confirm poll would back off. So a call pending for
    `KEYRING_STUCK_AFTER_DEADLINES` deadlines is given up on, and the next read
    asks afresh. Until then a read says what is wrong and what clears it."""
    import time

    release, calls = threading.Event(), []
    monkeypatch.setattr(keychain.keyring, "get_password",
                        _stuck(release, calls, then="fresh"))
    monkeypatch.setattr(keychain, "KEYRING_TIMEOUT_S", 0.1)
    before = _keyring_threads()
    try:
        with pytest.raises(keychain.TokenUnreadable, match="did not answer"):
            keychain.read_token()
        time.sleep(0.05)
        with pytest.raises(keychain.TokenUnreadable, match="a restart clears") as caught:
            keychain.read_token()
        assert "setup" not in str(caught.value), "setup runs elsewhere, fixing nothing"
        assert len(calls) == 1, "a read inside the deadlines started a second call"
        time.sleep(keychain.KEYRING_STUCK_AFTER_DEADLINES * keychain.KEYRING_TIMEOUT_S)
        assert keychain.read_token() == "fresh"
        assert keychain.read_token() == "fresh"
        assert _keyring_threads() - before <= 1, "only the stuck call is left"
    finally:
        _drain(release)


def test_a_keychain_that_never_answers_costs_a_bounded_number_of_threads(monkeypatch):
    """Unbounded, each read that times out leaves its thread stuck and the next
    starts another, one per fetch attempt and token check for the life of the
    process. So a fresh call starts at most once per
    `KEYRING_STUCK_AFTER_DEADLINES` deadlines, never more than
    `KEYRING_MAX_PENDING` at once, and past that a read says a restart clears it."""
    import time

    release, calls = threading.Event(), []
    monkeypatch.setattr(keychain.keyring, "get_password", _stuck(release, calls, then=None))
    monkeypatch.setattr(keychain, "KEYRING_TIMEOUT_S", 0.05)
    before = _keyring_threads()
    try:
        for _ in range(40):
            with pytest.raises(keychain.TokenUnreadable) as caught:
                keychain.read_token()
            time.sleep(0.02)
        assert len(calls) == keychain.KEYRING_MAX_PENDING, f"{len(calls)} keyring calls"
        assert _keyring_threads() - before <= keychain.KEYRING_MAX_PENDING
        assert "a restart clears" in str(caught.value)
    finally:
        _drain(release)
    assert keychain.read_token() == "tok", "unreadable after the calls returned"


def test_a_token_stored_behind_a_stuck_call_is_read_at_once(monkeypatch):
    """A save answered, so the keychain is answering, and a read after it does
    not wait out the stuck call's deadlines. Otherwise the page's Save says
    "press Sync" while no read can see the token it just stored."""
    release, calls = threading.Event(), []
    store: dict[tuple[str, str], str] = {}

    def get_password(service, account):
        calls.append(1)
        if len(calls) == 1:
            release.wait(30)
        return store.get((service, account))

    monkeypatch.setattr(keychain.keyring, "get_password", get_password)
    monkeypatch.setattr(keychain.keyring, "set_password",
                        lambda s, a, t: store.__setitem__((s, a), t))
    monkeypatch.setattr(keychain, "KEYRING_TIMEOUT_S", 0.1)
    try:
        with pytest.raises(keychain.TokenUnreadable):
            keychain.read_token()
        keychain.write_token("123456789012")
        assert keychain.read_token() == "123456789012"
    finally:
        _drain(release)


def test_a_token_saved_with_every_call_stuck_is_still_read(monkeypatch):
    """At `KEYRING_MAX_PENDING` stuck calls a read starts no more. A successful
    save may start one call past the cap, so the token it stored is read, and
    the threads stay bounded at `KEYRING_MAX_PENDING + 1` whatever is saved.
    Without that, the page says "press Sync" and the next Check and fetch are
    refused as "3 reads ... restart"."""
    import time

    release, calls = threading.Event(), []
    store: dict[tuple[str, str], str] = {}

    def get_password(service, account):
        calls.append(1)
        if len(calls) <= keychain.KEYRING_MAX_PENDING:
            release.wait(30)                 # stuck until the test ends
        return store.get((service, account))

    monkeypatch.setattr(keychain.keyring, "get_password", get_password)
    monkeypatch.setattr(keychain.keyring, "set_password",
                        lambda s, a, t: store.__setitem__((s, a), t))
    monkeypatch.setattr(keychain, "KEYRING_TIMEOUT_S", 0.05)
    try:
        for _ in range(100):
            with pytest.raises(keychain.TokenUnreadable) as caught:
                keychain.read_token()
            if len(calls) == keychain.KEYRING_MAX_PENDING and "no more" in str(caught.value):
                break
            time.sleep(0.02)
        else:
            pytest.fail("the reads never reached the cap")
        keychain.write_token("123456789012")
        assert keychain.read_token() == "123456789012"
        assert _keyring_threads() <= keychain.KEYRING_MAX_PENDING + 1
    finally:
        _drain(release)


def test_a_refused_save_does_not_count_as_one(monkeypatch):
    """Only a write the keychain accepts counts as a save. Counting a refused one
    would let each refused Save make the next read give up on the pending call
    and start another, reaching the cap in a fraction of the two stuck periods
    it takes."""
    release, calls = threading.Event(), []
    monkeypatch.setattr(keychain.keyring, "get_password", _stuck(release, calls, then=None))

    def refused(service, account, token):
        raise RuntimeError("(-25244, 'Unknown Error')")

    monkeypatch.setattr(keychain.keyring, "set_password", refused)
    monkeypatch.setattr(keychain, "KEYRING_TIMEOUT_S", 0.2)   # stuck after 0.6s
    try:
        for _ in range(3):
            with pytest.raises(keychain.TokenUnreadable):
                keychain.read_token(timeout_s=0.05)
            with pytest.raises(Refused):
                keychain.write_token("123456789012")
        assert len(calls) == 1, f"{len(calls)} keyring calls after refused saves"
    finally:
        _drain(release)


@pytest.mark.parametrize("clock", ["fine", "coarse"])
def test_a_read_never_returns_an_answer_asked_for_before_it_began(monkeypatch, clock):
    """A token rotated by ANOTHER process (`optjournal setup` in a terminal)
    moves nothing in this one. A read begun after the rotation that joined a call
    begun before it would return the OLD token, and a Sync would spend an IBKR
    request on it. So a read waits for such a call to finish and asks itself."""
    import time

    entry = (keychain.KEYRING_SERVICE, keychain.keyring_account())
    store = {entry: "OLD-TOKEN-1111"}
    looked_up = threading.Event()

    def slow(service, account):
        value = store[service, account]       # looked up at once...
        looked_up.set()
        time.sleep(0.3)                       # ...answered 0.3s later
        return value

    monkeypatch.setattr(keychain.keyring, "get_password", slow)
    monkeypatch.setattr(keychain, "KEYRING_TIMEOUT_S", 2.0)
    if clock == "coarse":
        # Windows' monotonic clock ticks about every 16ms, so the earlier call and
        # this read can carry one timestamp.
        fine = time.monotonic
        monkeypatch.setattr(keychain.time, "monotonic", lambda: fine() // 1.0)
    first: dict[str, str] = {}
    earlier = threading.Thread(
        target=lambda: first.setdefault("token", keychain.read_token()))
    earlier.start()
    # On the event, not a sleep, because a Windows runner can take over 50ms to
    # start the thread, and then the "earlier" read looks up the NEW token.
    assert looked_up.wait(5), "premise: the earlier read reached the keyring"
    store[entry] = "NEW-TOKEN-2222"                            # written by another process
    try:
        assert keychain.read_token() == "NEW-TOKEN-2222"
    finally:
        earlier.join()
    assert first["token"] == "OLD-TOKEN-1111"


def _slow(seconds: float, store: dict[tuple[str, str], str],
          asked: threading.Event | None = None):
    """A `get_password` that answers every call, `seconds` after it is asked, and
    sets `asked` when a call arrives."""
    import time

    def get_password(service, account):
        if asked is not None:
            asked.set()
        time.sleep(seconds)
        return store.get((service, account))

    return get_password


def test_a_read_behind_a_slow_answer_says_the_keychain_is_slow(monkeypatch):
    """Two overlapping reads cost two round trips, so the later one can run out
    of time against a keychain that answers every call. Its message says the
    keychain is slow and how long the read before it took, not "waiting for you
    to unlock it", which nothing is."""

    asked = threading.Event()
    monkeypatch.setattr(keychain.keyring, "get_password",
                        _slow(0.3, {(keychain.KEYRING_SERVICE, keychain.keyring_account()):
                                    "tok"}, asked))
    first = threading.Thread(target=lambda: keychain.read_token(timeout_s=2.0))
    first.start()
    assert asked.wait(5), "premise: the first read is in the keyring"
    try:
        with pytest.raises(keychain.TokenUnreadable) as caught:
            keychain.read_token(timeout_s=0.4)
    finally:
        first.join()
        _drain(threading.Event())
    message = str(caught.value)
    assert "slow" in message and "the read before this one" in message, message
    assert "unlock" not in message, message
    assert "Always Allow" in message, "a per-read macOS prompt looks the same"


def test_a_burst_of_saves_against_a_working_keychain_is_never_refused(monkeypatch):
    """Each successful save lets the next read start a call, so a few saves made
    while reads are pending fill the cap against a keychain that answers every
    call in a fraction of a second. So at the cap a read waits on a call that is
    merely pending, and only calls stuck for good refuse it."""
    import time

    store: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(keychain.keyring, "get_password", _slow(0.3, store))
    monkeypatch.setattr(keychain.keyring, "set_password",
                        lambda s, a, t: store.__setitem__((s, a), t))
    readers = []
    try:
        for i in range(4):
            reader = threading.Thread(
                target=lambda: keychain.read_token(timeout_s=2.0))
            reader.start()
            readers.append(reader)
            time.sleep(0.01)
            keychain.write_token(f"12345678{i}")
            time.sleep(0.01)
        assert keychain.read_token(timeout_s=2.0) == "123456783"
        assert _keyring_threads() <= keychain.KEYRING_MAX_PENDING + 1
    finally:
        for reader in readers:
            reader.join()
        _drain(threading.Event())


def test_saves_never_take_the_reads_past_one_call_over_the_cap(monkeypatch):
    """Each save may start one call past the cap, never more, so a keychain whose
    reads never return keeps at most `KEYRING_MAX_PENDING + 1` threads through
    any number of saves."""
    release, calls = threading.Event(), []
    monkeypatch.setattr(keychain.keyring, "get_password", _stuck(release, calls, then=None))
    monkeypatch.setattr(keychain.keyring, "set_password",
                        lambda service, account, token: None)
    monkeypatch.setattr(keychain, "KEYRING_TIMEOUT_S", 0.05)
    try:
        for i in range(8):
            keychain.write_token(f"12345678{i}")
            with pytest.raises(keychain.TokenUnreadable):
                keychain.read_token(timeout_s=0.02)
            assert _keyring_threads() <= keychain.KEYRING_MAX_PENDING + 1, (
                f"{_keyring_threads()} keyring threads after save {i + 1}")
    finally:
        _drain(release)


def test_a_read_waiting_on_an_older_call_asks_itself_once_that_call_is_stuck(
    monkeypatch,
):
    """A read never takes an older call's answer, so it waits for that call to
    finish. One that never finishes must not hold the read to its deadline: once
    the call counts as stuck the read starts its own, and gets the answer."""
    import time

    release, calls = threading.Event(), []
    monkeypatch.setattr(keychain.keyring, "get_password",
                        _stuck(release, calls, then="fresh"))
    monkeypatch.setattr(keychain, "KEYRING_TIMEOUT_S", 0.1)    # stuck after 0.3s
    try:
        with pytest.raises(keychain.TokenUnreadable):
            keychain.read_token(timeout_s=0.05)
        started = time.monotonic()
        assert keychain.read_token(timeout_s=2.0) == "fresh"
        assert time.monotonic() - started < 1.0, "it waited out its whole deadline"
    finally:
        _drain(release)


def test_the_cap_message_counts_the_calls_really_pending(monkeypatch):
    """A save may take the pending calls one past `KEYRING_MAX_PENDING`, so a
    message naming the constant would understate them."""
    import time

    release, calls = threading.Event(), []
    monkeypatch.setattr(keychain.keyring, "get_password", _stuck(release, calls, then=None))
    monkeypatch.setattr(keychain.keyring, "set_password",
                        lambda service, account, token: None)
    monkeypatch.setattr(keychain, "KEYRING_TIMEOUT_S", 0.05)    # stuck after 0.15s
    stuck_s = keychain.KEYRING_STUCK_AFTER_DEADLINES * keychain.KEYRING_TIMEOUT_S
    try:
        for _ in range(100):
            with pytest.raises(keychain.TokenUnreadable) as caught:
                keychain.read_token()
            if "no more" in str(caught.value):
                break
            time.sleep(0.02)
        keychain.write_token("123456789012")
        with pytest.raises(keychain.TokenUnreadable):
            keychain.read_token()             # the one call past the cap
        time.sleep(stuck_s + 0.05)
        with pytest.raises(keychain.TokenUnreadable) as caught:
            keychain.read_token()
        assert len(calls) == keychain.KEYRING_MAX_PENDING + 1
        assert f"{keychain.KEYRING_MAX_PENDING + 1} reads of the OS keyring" in str(caught.value)
    finally:
        _drain(release)


def _the_pages_check(tmp_path, monkeypatch, capsys) -> str:
    from test_web import _get

    from optjournal import web

    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        return _get(base, "/api/settings/token")[1]["message"]


def _the_pages_save(tmp_path, monkeypatch, capsys) -> str:
    from test_web import _post

    from optjournal import web

    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        return _post(base, "/api/settings/token", {"token": "123456789012"})[1]["message"]


def _a_job(tmp_path, monkeypatch, capsys) -> str:


    ctx = jobs.Context(Home(tmp_path / "j.db", tmp_path), query_id="7000001")
    return runner.run_job(jobs.job_by_name("sync"), ctx=ctx).detail


def _optjournal_setup(tmp_path, monkeypatch, capsys) -> str:
    from test_cli import _setup

    _setup(monkeypatch, tmp_path)
    return capsys.readouterr().err


def _optjournal_setup_storing(tmp_path, monkeypatch, capsys) -> str:
    monkeypatch.setattr(keychain.keyring, "get_password", lambda service, account: None)
    return _optjournal_setup(tmp_path, monkeypatch, capsys)


def _the_pages_tastytrade_check(tmp_path, monkeypatch, capsys) -> str:
    from test_web import _get

    from optjournal import web

    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        return _get(base, "/api/settings/tastytrade")[1]["message"]


def _the_pages_tastytrade_save(tmp_path, monkeypatch, capsys) -> str:
    from test_web import _post

    from optjournal import web

    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        return _post(base, "/api/settings/tastytrade",
                     {"client_secret": "a-secret", "refresh_token": "a-token"})[1]["message"]


def _the_watchlists_refresh(tmp_path, monkeypatch, capsys) -> str:
    from optjournal import tasty

    tasty.forget_session()
    with pytest.raises(tasty.CredentialsUnreadable) as caught:
        tasty.fetch_ranks(["SPY"])
    return str(caught.value)


@pytest.mark.parametrize(("path", "deadline"), [
    (_the_pages_check, "KEYRING_CHECK_TIMEOUT_S"),
    (_the_pages_save, "KEYRING_SAVE_TIMEOUT_S"),
    (_a_job, "KEYRING_TIMEOUT_S"),
    (_optjournal_setup, "KEYRING_TIMEOUT_S"),
    (_optjournal_setup_storing, "KEYRING_TIMEOUT_S"),
    (_the_pages_tastytrade_check, "KEYRING_CHECK_TIMEOUT_S"),
    (_the_pages_tastytrade_save, "KEYRING_SAVE_TIMEOUT_S"),
    (_the_watchlists_refresh, "KEYRING_REFRESH_TIMEOUT_S"),
], ids=["check", "save", "job", "setup-read", "setup-write", "tastytrade-check",
        "tastytrade-save", "watchlist-refresh"])
def test_each_caller_waits_the_deadline_named_for_it(
    tmp_path, monkeypatch, capsys, path, deadline,
):
    """Every keyring deadline is named once, beside the measurement behind it,
    and each caller passes the one for who is waiting: the page's two buttons
    their own, for either credential, a job and `optjournal setup` the one for a
    caller that can wait, and the Watchlist's refresh its own. With the deadlines
    set apart and a keychain that answers nothing, each path's message names its
    own."""
    from optjournal import web

    seconds = {"KEYRING_TIMEOUT_S": 0.15, "KEYRING_CHECK_TIMEOUT_S": 0.1,
               "KEYRING_SAVE_TIMEOUT_S": 0.05, "KEYRING_REFRESH_TIMEOUT_S": 0.2}
    for name, value in seconds.items():
        for module in (keychain, web):
            if hasattr(module, name):
                monkeypatch.setattr(module, name, value)
    release = threading.Event()
    monkeypatch.setattr(keychain.keyring, "get_password",
                        lambda service, account: release.wait(5) and None)
    monkeypatch.setattr(keychain.keyring, "set_password",
                        lambda service, account, token: release.wait(5))
    try:
        said = path(tmp_path, monkeypatch, capsys)
    finally:
        _drain(release)
    assert f"did not answer within {seconds[deadline]:g}s" in said, said


def test_a_keychain_error_is_still_raised_as_itself(monkeypatch):
    """The deadline must not swallow what the backend actually said."""
    def broken(service, account):
        raise RuntimeError("(-25293, 'Unknown Error')")

    monkeypatch.setattr(keychain.keyring, "get_password", broken)
    with pytest.raises(RuntimeError, match="-25293") as caught:
        keychain.read_token()
    assert type(caught.value) is RuntimeError


@pytest.mark.parametrize("says", [
    "Can't get password from keychain: (-25320, 'Unknown Error')",
    "Can't get password from keychain",
], ids=["as-macos-words-it", "worded-otherwise"])
def test_a_dark_wake_refusal_is_keychain_asleep_with_the_cause_kept(monkeypatch, says):
    """macOS refuses every keychain read in a dark wake (errSecInDarkWake). Its
    own type, so the scheduler retries shortly rather than counting a failure,
    and the backend's own error is kept as the cause. The status is read where
    `keyring.backends.macOS` puts it, on the `api.Error` its `KeyringError` is
    raised from, the way a write's is, so the message's wording does not matter."""
    from keyring.errors import KeyringError

    def asleep(service, account):
        raise KeyringError(says) from Exception(-25320, "Unknown Error")

    monkeypatch.setattr(keychain.keyring, "get_password", asleep)
    with pytest.raises(keychain.KeychainAsleep, match="while the Mac sleeps") as caught:
        keychain.read_token()
    assert isinstance(caught.value.__cause__, KeyringError)




@pytest.mark.parametrize("echo", [lambda v: v[:10] + "...", lambda v: "..." + v[-10:]],
                         ids=["head", "tail"])
def test_a_refused_write_quotes_no_part_of_the_token(monkeypatch, echo):
    """A backend's refusal may quote the token cut short, which taking out the exact
    value does not catch: then its words are not passed on."""
    token = "123456789012345"

    def refuse(service, account, value):
        raise RuntimeError(f"cannot store {echo(value)}")

    monkeypatch.setattr(keychain.keyring, "set_password", refuse)
    with pytest.raises(Refused) as caught:
        keychain.write_token(token, timeout_s=2)
    said = str(caught.value)
    assert not any(token[at:at + 8] in said for at in range(len(token) - 7)), said
