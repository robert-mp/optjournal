"""tastytrade's IV rank: the credential, the access token, and reading the reply.

Nothing here touches the network or the OS keyring. `urlopen` is a stand-in
tastytrade under `net`'s one request, `tasty.keyring` a dict, and every secret is
a made-up word, so a message that quotes one is caught by name.

The reply shape is tastytrade's published OpenAPI definition for
`GET /market-metrics` (`MarketMetricInfo`), read on 2026-12-10: decimals arrive
as JSON strings, a rank of 45.67% as "0.4567".
"""

from __future__ import annotations

import io
import json
import threading
import urllib.error

import pytest
from keyring.errors import KeyringError, NoKeyringError, PasswordSetError
from test_keychain import _drain

from optjournal import config, keychain, net, tasty
from optjournal.config import Refused
from optjournal.net import FetchError, Malformed
from optjournal.tasty import (
    Credentials,
    CredentialsMissing,
    CredentialsRefused,
    CredentialsUnreadable,
    IvRank,
    fetch_ranks,
    parse_ranks,
    read_credentials,
    write_credentials,
)

SECRET = "sekrit-client-secret"
REFRESH = "refresh-token-that-never-expires"

METRICS = {
    "data": {"items": [
        {"symbol": "SPY", "implied-volatility-index": "0.1824",
         "implied-volatility-index-rank": "0.4567",
         "tos-implied-volatility-index-rank": "0.4567",
         "tw-implied-volatility-index-rank": "0.4021",
         "implied-volatility-index-rank-source": "tos",
         "implied-volatility-updated-at": "2026-12-10T14:48:43.831Z"},
        {"symbol": "BRK/B", "implied-volatility-index": "0.2101",
         "implied-volatility-index-rank": "0.0912",
         "implied-volatility-updated-at": "2026-12-10T14:48:43.831Z"},
        # No rank: tastytrade knows the symbol and has no figure for it.
        {"symbol": "SPCX", "implied-volatility-index": "0.5"},
    ]},
    "context": "/market-metrics",
}


class _Ring:
    """A keyring that is a dict, counting what it was asked."""

    def __init__(self) -> None:
        self.held: dict[tuple[str, str], str] = {}
        self.reads = 0

    def get_password(self, service: str, account: str) -> str | None:
        self.reads += 1
        return self.held.get((service, account))

    def set_password(self, service: str, account: str, value: str) -> None:
        self.held[(service, account)] = value


@pytest.fixture(autouse=True)
def _a_session_per_test():
    """No test's access token or remembered refusal reaches the next."""
    tasty.forget_session()
    yield
    tasty.forget_session()


@pytest.fixture
def ring(monkeypatch):
    """The keyring calls `keychain` makes, over a dict, filed under one account.
    Through the fake's own methods at each call, so a test can replace one."""
    fake = _Ring()
    monkeypatch.setattr(keychain.keyring, "get_password",
                        lambda service, account: fake.get_password(service, account))
    monkeypatch.setattr(keychain.keyring, "set_password",
                        lambda service, account, value: fake.set_password(
                            service, account, value))
    monkeypatch.setattr(keychain, "keyring_account", lambda: "me")
    return fake


class _Tastytrade:
    """`urlopen`, answering as tastytrade does and recording each request."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, str, dict | None, str | None, str | None]] = []
        #: Statuses to answer the next token exchanges and metrics requests with.
        self.token_status: list[int] = []
        self.metrics_status: list[int] = []
        self.issued = 0

    def __call__(self, request, timeout=None):
        body = json.loads(request.data) if request.data else None
        self.seen.append((request.get_method(), request.full_url, body,
                          request.get_header("Authorization"),
                          request.get_header("User-agent")))
        if request.full_url.endswith("/oauth/token"):
            status = self.token_status.pop(0) if self.token_status else 200
            if status != 200:
                raise self._refusal(request.full_url, status)
            self.issued += 1
            return io.BytesIO(json.dumps(
                {"access_token": f"access-{self.issued}", "expires_in": 900}).encode())
        status = self.metrics_status.pop(0) if self.metrics_status else 200
        if status != 200:
            raise self._refusal(request.full_url, status)
        return io.BytesIO(json.dumps(METRICS).encode())

    @staticmethod
    def _refusal(url: str, status: int) -> urllib.error.HTTPError:
        # A body that quotes what it was sent, as an error page may.
        return urllib.error.HTTPError(
            url, status, "refused", {},  # type: ignore[arg-type]
            io.BytesIO(f"bad secret {SECRET}".encode()))

    def exchanges(self) -> int:
        return sum(1 for _m, url, *_ in self.seen if url.endswith("/oauth/token"))

    def asks(self) -> list[str]:
        return [url for _m, url, *_ in self.seen if "/market-metrics" in url]


@pytest.fixture
def tastytrade(monkeypatch):
    fake = _Tastytrade()
    monkeypatch.setattr(net.urllib.request, "urlopen", fake)
    return fake


# --- reading the reply ---------------------------------------------------------


def test_the_rank_is_tastytrades_figure_in_percent_under_the_watchlists_spelling():
    """`implied-volatility-index-rank` is the rank their service designates, as a
    decimal string. It is passed on in percent with the level it places and their
    own stamp, keyed as the watchlist spells the symbol."""
    got = parse_ranks(METRICS, {"SPY": ["SPY"], "BRK/B": ["BRK.B"], "SPCX": ["SPCX"]})
    assert sorted(got) == ["BRK.B", "SPY"], "a symbol with no rank is left out"
    spy = got["SPY"]
    assert (spy.rank, spy.iv_index) == (pytest.approx(45.67), pytest.approx(18.24))
    assert spy.as_of == 1796914123, "2026-12-10T14:48:43Z, theirs, as an epoch"
    assert got["BRK.B"].rank == pytest.approx(9.12)


def test_a_rank_past_a_hundred_is_passed_on_as_sent():
    """The CBOE-derived rank was clamped, because it was this journal's division
    over bounds that lagged. This one is tastytrade's own figure, and the point
    of reading it is to show what their platform shows."""
    payload = {"data": {"items": [
        {"symbol": "MU", "implied-volatility-index-rank": "1.0431"},
        {"symbol": "QQQ", "implied-volatility-index-rank": 0},
    ]}}
    got = parse_ranks(payload, {"MU": ["MU"], "QQQ": ["QQQ"]})
    assert got["MU"].rank == pytest.approx(104.31)
    assert (got["MU"].iv_index, got["MU"].as_of) == (None, None)
    assert got["QQQ"].rank == 0.0, "a rank of zero is a rank, not an absence"


@pytest.mark.parametrize("value", [None, "", "n/a", True, "nan", "inf", [], {}])
def test_a_rank_that_is_not_a_number_is_no_rank(value):
    payload = {"data": {"items": [
        {"symbol": "SPY", "implied-volatility-index-rank": value}]}}
    assert parse_ranks(payload, {"SPY": ["SPY"]}) == {}


@pytest.mark.parametrize("payload", [
    "not an object", 42, None, {}, {"data": "nope"}, {"data": {}},
    {"data": {"items": "nope"}},
])
def test_a_reply_with_no_items_is_a_failure_and_not_a_watchlist_with_no_ranks(payload):
    """An error page parsed as "nothing is ranked" would cache that answer for
    every symbol for a quarter of an hour."""
    with pytest.raises(Malformed):
        parse_ranks(payload, {"SPY": ["SPY"]})


# --- the earnings report in the same reply --------------------------------------


def _reports(**earnings) -> dict:
    return {"data": {"items": [{"symbol": symbol, **({"earnings": report}
                                                     if report is not None else {})}
                               for symbol, report in earnings.items()]}}


def test_an_earnings_report_is_read_with_its_date_and_its_release_time():
    """The date, and when in the day the report is released where tastytrade says,
    in the words the watchlist prints, keyed as the watchlist spells the symbol.
    The shapes are the live reply's, 2026-12-10: an announced report carries a
    `time-of-day`, a projected one does not, and `estimated` is false on both, so
    it is not read."""
    payload = {"data": {"items": [
        {"symbol": "ORCL", "earnings": {
            "visible": True, "expected-report-date": "2026-12-14",
            "estimated": False, "time-of-day": "AMC", "late-flag": 0,
            "quarter-end-date": "2026-11-01", "actual-eps": "1.95"}},
        {"symbol": "BRK/B", "earnings": {
            "visible": True, "expected-report-date": "2027-02-27",
            "estimated": False, "late-flag": 0}},
        {"symbol": "MU", "earnings": {
            "visible": True, "expected-report-date": "2026-12-17",
            "estimated": False, "time-of-day": "DMT"}},
        {"symbol": "AMD", "earnings": {
            "visible": True, "expected-report-date": "2027-01-28",
            "time-of-day": "BTO"}},
    ]}}
    got = tasty.parse_reports(payload, {
        "ORCL": ["ORCL"], "BRK/B": ["BRK.B"], "MU": ["MU"], "AMD": ["AMD"]})
    assert got["ORCL"] == tasty.EarningsReport(day="2026-12-14", timing="after close")
    assert got["BRK.B"] == tasty.EarningsReport(day="2027-02-27", timing=None)
    assert (got["MU"].timing, got["AMD"].timing) == ("during market hours", "before open")


@pytest.mark.parametrize("report", [
    None,                                              # no report object at all
    {},                                                # a report with no date
    {"expected-report-date": None},
    {"expected-report-date": "soon"},
    {"expected-report-date": 20261214},
    # Days `date.fromisoformat` reads and the watchlist cannot count down to.
    {"expected-report-date": "20261214"},
    {"expected-report-date": "2026-W51-1"},
    # A fund, as the live reply sends SPY.
    {"estimated": False, "late-flag": 0, "visible": False},
    # tastytrade's own word for a report it does not show.
    {"visible": False, "expected-report-date": "2026-12-14"},
])
def test_a_report_with_no_usable_date_is_no_report(report):
    assert tasty.parse_reports(_reports(SPY=report), {"SPY": ["SPY"]}) == {}


def test_a_release_time_code_nobody_knows_is_no_release_time():
    got = tasty.parse_reports(
        _reports(AMD={"expected-report-date": "2027-01-28", "time-of-day": "???"}),
        {"AMD": ["AMD"]})
    assert got["AMD"].timing is None


def test_the_earnings_are_asked_with_the_token_the_ranks_were(
        stored, tastytrade, monkeypatch):
    """One `/market-metrics` request per ask, with the token already in hand."""
    fetch_ranks(["SPY"])
    monkeypatch.setattr(tasty, "parse_reports", lambda payload, asked: {"SPY": "read"})
    assert tasty.fetch_reports(["SPY"]) == {"SPY": "read"}
    assert (tastytrade.exchanges(), len(tastytrade.asks())) == (1, 2)


# --- the fetch -----------------------------------------------------------------


@pytest.fixture
def stored(ring):
    """A machine with the pair saved under the current user."""
    write_credentials(Credentials(SECRET, REFRESH), timeout_s=1)
    return ring


def test_one_request_ranks_the_whole_watchlist_with_a_token_from_the_stored_pair(
        stored, tastytrade):
    """The keyring's pair is exchanged for an access token, which is sent as a
    bearer on one request for every symbol. A share class is asked for in
    tastytrade's spelling, with its slash percent-encoded as their docs show."""
    got = fetch_ranks(["SPY", "BRK.B", "SPCX"])
    assert sorted(got) == ["BRK.B", "SPY"]
    (method, url, body, _auth, agent), (_m, asked, _b, auth, agent2) = tastytrade.seen
    assert (method, url) == ("POST", "https://api.tastyworks.com/oauth/token")
    assert body == {"grant_type": "refresh_token", "refresh_token": REFRESH,
                    "client_secret": SECRET}
    assert asked == "https://api.tastyworks.com/market-metrics?symbols=BRK%2FB,SPCX,SPY"
    assert auth == "Bearer access-1"
    assert agent == agent2 == f"optjournal/{config.current_version()}", (
        "tastytrade rejects a request without one, and asks for the product's version")
    assert got["SPY"] == IvRank(rank=pytest.approx(45.67), iv_index=pytest.approx(18.24),
                                as_of=1796914123)


def test_an_access_token_is_reused_until_it_nears_its_expiry(stored, tastytrade,
                                                            monkeypatch):
    """Fifteen minutes, per tastytrade. One exchange serves every refresh inside
    that, and the keyring is not woken for them either."""
    fetch_ranks(["SPY"])
    reads = stored.reads
    fetch_ranks(["SPY"])
    assert (tastytrade.exchanges(), stored.reads) == (1, reads)
    # 900s less the margin: past it, a new one.
    clock = tasty.time.monotonic()
    monkeypatch.setattr(tasty.time, "monotonic", lambda: clock + 841)
    fetch_ranks(["SPY"])
    assert tastytrade.exchanges() == 2


def test_a_token_tastytrade_no_longer_accepts_is_replaced_once(stored, tastytrade):
    """A 401 on the figures is an access token that expired early or was revoked.
    One new exchange and one more ask; a second 401 is a failure, not a loop."""
    fetch_ranks(["SPY"])
    tastytrade.metrics_status = [401]
    assert "SPY" in fetch_ranks(["SPY"])
    assert tastytrade.exchanges() == 2
    assert tastytrade.seen[-1][3] == "Bearer access-2"
    tastytrade.metrics_status = [401, 401]
    with pytest.raises(FetchError) as failed:
        fetch_ranks(["SPY"])
    assert not isinstance(failed.value, CredentialsRefused)
    assert tastytrade.exchanges() == 3


@pytest.mark.parametrize("status", [400, 401, 403])
def test_a_refused_pair_is_remembered_until_new_ones_are_saved(
        stored, tastytrade, status):
    """A regenerated secret or a deleted grant: no retry fixes it, and the
    watchlist refreshes on a timer, so the refusal is not asked for again on each
    one. Saving a new pair asks at once."""
    tastytrade.token_status = [status]
    with pytest.raises(CredentialsRefused) as refused:
        fetch_ranks(["SPY"])
    assert "refused the saved credentials" in str(refused.value), (
        "the first refresh after the refusal names another cause")
    assert SECRET not in str(refused.value), "the reply's body reached the message"
    with pytest.raises(CredentialsRefused):
        fetch_ranks(["SPY"])
    assert tastytrade.exchanges() == 1, "the refused pair was sent again"
    write_credentials(Credentials("a-new-secret", "a-new-refresh-token"), timeout_s=1)
    assert "SPY" in fetch_ranks(["SPY"])
    assert tastytrade.seen[-2][2]["client_secret"] == "a-new-secret"


def test_no_stored_pair_is_remembered_until_one_is_saved(ring, tastytrade):
    """A reader with no tastytrade account refreshes the watchlist all day. The
    keychain is asked once, not on every refresh, and nothing is sent."""
    for _ in range(3):
        with pytest.raises(CredentialsMissing) as missing:
            fetch_ranks(["SPY"])
    assert "Settings" in str(missing.value)
    assert (ring.reads, tastytrade.seen) == (1, [])
    write_credentials(Credentials(SECRET, REFRESH), timeout_s=1)
    assert "SPY" in fetch_ranks(["SPY"])


@pytest.mark.parametrize("status", [500, 429])
def test_a_token_exchange_that_failed_is_not_a_refusal(stored, tastytrade, status):
    """tastytrade having a bad minute must not tell the reader to make a new
    grant, and must be asked again on the next refresh."""
    tastytrade.token_status = [status]
    with pytest.raises(FetchError) as failed:
        fetch_ranks(["SPY"])
    assert not isinstance(failed.value, CredentialsRefused)
    assert "SPY" in fetch_ranks(["SPY"]), "a failure was remembered as a refusal"


def test_a_grant_without_the_read_scope_says_so(stored, tastytrade):
    tastytrade.metrics_status = [403]
    with pytest.raises(CredentialsRefused) as refused:
        fetch_ranks(["SPY"])
    assert "read scope" in str(refused.value)


def test_no_symbols_asks_nothing(stored, tastytrade):
    assert fetch_ranks([]) == {}
    assert tastytrade.seen == []


def test_a_share_class_is_ranked_whichever_way_the_watchlist_spells_it(stored, tastytrade):
    """tastytrade spells a share class `BRK/B`, where the watchlist holds `BRK.B`
    or `BRK-B`: one symbol, asked once, answered under each spelling."""
    got = fetch_ranks(["BRK-B", "BRK.B"])
    assert sorted(got) == ["BRK-B", "BRK.B"]
    assert tastytrade.asks() == ["https://api.tastyworks.com/market-metrics?symbols=BRK%2FB"]


def test_a_long_watchlist_is_asked_in_requests_of_fifty_each_symbol_once(
        stored, tastytrade):
    names = [f"S{n:02d}" for n in range(61)]
    fetch_ranks(names)
    asked = [url.split("symbols=")[1].split(",") for url in tastytrade.asks()]
    assert [len(part) for part in asked] == [50, 11]
    assert sorted(sum(asked, [])) == names


# --- the credential ------------------------------------------------------------


def test_both_secrets_are_one_keyring_entry_and_read_back_whole(ring):
    """One entry, so the keychain asks once."""
    assert write_credentials(Credentials(SECRET, REFRESH), timeout_s=1) == "me"
    assert list(ring.held) == [("tastytrade-oauth", "me")]
    got = read_credentials(timeout_s=1)
    assert (got.client_secret, got.refresh_token) == (SECRET, REFRESH)


def test_the_credentials_object_never_prints_a_secret():
    """It is passed around and can end up in a traceback or a log line."""
    shown = repr(Credentials(SECRET, REFRESH))
    assert SECRET not in shown and REFRESH not in shown


@pytest.mark.parametrize(("value", "why"), [
    ("", "there is no client secret"),
    ("two words", "a space or line break"),
    ("line\nbreak", "a space or line break"),
    ("x" * 2049, "2049 characters"),
])
def test_a_value_that_cannot_be_a_secret_is_named_and_never_quoted(value, why):
    """What the settings route refuses a save with, before anything is asked or
    stored. The sentence names the field and not what was pasted."""
    problem = tasty.secret_problem(value, "client secret")
    assert problem and why in problem and "client secret" in problem
    assert not value or value not in problem, "the sentence quotes the value"
    assert tasty.secret_problem(SECRET, "client secret") is None


@pytest.mark.parametrize("held", [None, "", "not json", "[1, 2]", '{"client_secret": "x"}',
                                  '{"client_secret": "", "refresh_token": "y"}'])
def test_an_entry_this_journal_did_not_write_reads_as_missing(ring, held):
    if held is not None:
        ring.held[("tastytrade-oauth", "me")] = held
    with pytest.raises(CredentialsMissing):
        read_credentials(timeout_s=1)


def test_a_keychain_that_never_answers_costs_one_thread_and_a_deadline(ring, monkeypatch):
    """A keychain waiting on an unlock prompt does not return (measured for the
    Flex token). The read gives up at its deadline, and the next one waits for
    the stuck call rather than starting a second thread behind it."""
    release = threading.Event()
    started: list[int] = []

    def stuck(service, account):
        started.append(1)
        release.wait(10)

    monkeypatch.setattr(ring, "get_password", stuck)
    try:
        for _ in range(2):
            with pytest.raises(CredentialsUnreadable, match="did not answer"):
                read_credentials(timeout_s=0.2)
        assert started == [1], "a second keyring call was started behind a stuck one"
    finally:
        _drain(release)
    with pytest.raises(CredentialsMissing):
        read_credentials(timeout_s=1)


def test_a_keyring_that_refuses_a_write_does_not_quote_what_it_was_handed(
        ring, monkeypatch):
    """A backend that echoes its input into its exception would put the secret
    in the reply and the log. Its own words are kept, the values withheld."""
    def echo(service, account, value):
        raise RuntimeError(f"cannot store {value}")

    monkeypatch.setattr(keychain.keyring, "set_password", echo)
    with pytest.raises(Refused) as refused:
        write_credentials(Credentials(SECRET, REFRESH), timeout_s=2)
    message = str(refused.value)
    assert (refused.value.kind, message.count("cannot store")) == ("keyring", 1), message
    assert SECRET not in message and REFRESH not in message, message
    assert refused.value.__cause__ is None, "the backend's message rides the traceback"


# --- the keyring's states, answered as the Flex token's are ---------------------


def _raising(exc: Exception):
    def call(*_args):
        raise exc

    return call


def _macos(cls: type[Exception], text: str, status: int) -> Exception:
    """A keyring error as `keyring.backends.macOS` raises it, from the
    `api.Error` that carries the keychain's status."""
    error = cls(text)
    error.__cause__ = Exception(status, "Unknown Error")
    return error


def test_an_entry_another_program_made_names_the_one_command_that_frees_it(monkeypatch):
    """macOS will not let this program replace an item another program created
    (errSecInvalidOwnerEdit), and its error names neither that nor the remedy."""
    monkeypatch.setattr(keychain.keyring, "set_password", _raising(
        _macos(PasswordSetError, "Can't store password on keychain", -25244)))
    with pytest.raises(Refused) as refused:
        write_credentials(Credentials(SECRET, REFRESH), timeout_s=2)
    message = str(refused.value)
    assert refused.value.kind == "keyring"
    assert "errSecInvalidOwnerEdit" in message, message
    assert (f"security delete-generic-password -s tastytrade-oauth "
            f"-a {keychain.keyring_account()}") in message, message


def test_a_keyring_with_no_backend_says_so_in_its_own_words(monkeypatch):
    """keyring's own message says what to install, so it is passed on, and a read
    says nothing was sent rather than that nothing is stored."""
    hint = "No recommended backend was available. Install the keyrings.alt package"
    monkeypatch.setattr(keychain.keyring, "set_password", _raising(NoKeyringError(hint)))
    monkeypatch.setattr(keychain.keyring, "get_password", _raising(NoKeyringError(hint)))
    with pytest.raises(Refused, match="keyrings.alt"):
        write_credentials(Credentials(SECRET, REFRESH), timeout_s=2)
    with pytest.raises(CredentialsUnreadable) as unread:
        read_credentials(timeout_s=2)
    message = str(unread.value)
    assert "could not be reached" in message and "keyrings.alt" in message, message
    assert "nothing was sent to tastytrade" in message, message


def test_a_dark_wake_is_the_keychain_asleep(monkeypatch):
    """macOS refuses every keychain read in a dark wake (errSecInDarkWake), and
    nothing is wrong with what is stored."""
    monkeypatch.setattr(keychain.keyring, "get_password", _raising(
        _macos(KeyringError, "Can't get password from keychain", -25320)))
    with pytest.raises(CredentialsUnreadable, match="while the Mac sleeps"):
        read_credentials(timeout_s=2)


def test_a_save_behind_a_stuck_read_is_stored_and_read_back_at_once(monkeypatch):
    """A keychain stuck on one read does not refuse every save until it returns:
    a write waits only on writes, and once it lands the next read asks again."""
    release, calls = threading.Event(), []
    stored: dict[tuple[str, str], str] = {}

    def get_password(service, account):
        calls.append(1)
        if len(calls) == 1:
            release.wait(10)
        return stored.get((service, account))

    monkeypatch.setattr(keychain.keyring, "get_password", get_password)
    monkeypatch.setattr(keychain.keyring, "set_password",
                        lambda service, account, value: stored.__setitem__(
                            (service, account), value))
    try:
        with pytest.raises(CredentialsUnreadable, match="did not answer"):
            read_credentials(timeout_s=0.1)
        write_credentials(Credentials(SECRET, REFRESH), timeout_s=0.5)
        got = read_credentials(timeout_s=1)
    finally:
        _drain(release)
    assert (got.client_secret, got.refresh_token) == (SECRET, REFRESH)


_PART_SECRET, _PART_REFRESH = "client-secret-abcdefghij", "refresh-token-klmnopqrst"


def _no_run_of(secret: str, said: str) -> bool:
    return not any(secret[at:at + 8] in said for at in range(len(secret) - 7))


@pytest.mark.parametrize("echo", [lambda v: v[:30] + "...", lambda v: "..." + v[-15:]],
                         ids=["head", "tail"])
def test_a_refused_write_quotes_no_part_of_a_secret(monkeypatch, echo):
    """A backend's refusal may quote what it was handed cut short or escaped, which
    taking out the exact values does not catch: then its words are not passed on."""
    def refuse(service, account, value):
        raise RuntimeError(f"cannot store {echo(value)}")

    monkeypatch.setattr(keychain.keyring, "set_password", refuse)
    with pytest.raises(Refused) as caught:
        tasty.write_credentials(tasty.Credentials(_PART_SECRET, _PART_REFRESH), timeout_s=2)
    said = str(caught.value)
    assert _no_run_of(_PART_SECRET, said) and _no_run_of(_PART_REFRESH, said), said


def test_a_refused_read_names_the_error_and_none_of_its_words(monkeypatch):
    """A read the backend refuses in its own words reaches every quotes reply
    (`ranks_setup`), and those words may quote what the entry holds."""
    def refuse(service, account):
        raise RuntimeError(f"cannot decode {_PART_SECRET}")

    monkeypatch.setattr(keychain.keyring, "get_password", refuse)
    with pytest.raises(tasty.CredentialsUnreadable) as caught:
        tasty.read_credentials(timeout_s=2)
    said = str(caught.value)
    assert "RuntimeError" in said and _no_run_of(_PART_SECRET, said), said


def test_a_save_landing_while_the_ranks_are_asked_leaves_the_refresh_whole(tmp_path):
    """A save empties the held ranks so they are asked again with the new pair. A
    refresh whose request is out then still answers for the symbols it held."""
    from dataclasses import replace

    from optjournal import watchlist
    from optjournal.db import open_journal
    from optjournal.feeds import Feeds

    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        conn.execute("INSERT INTO watchlist (symbol, added_at) VALUES ('SPY', 'x')")
        conn.commit()
    feeds = Feeds.offline()
    asked: list[list[str]] = []

    def ranks(symbols):
        asked.append(sorted(symbols))
        if len(asked) == 2:
            feeds.iv_ranks.clear()
        return {name: tasty.IvRank(rank=40.0, iv_index=20.0, as_of=None) for name in symbols}

    feeds = replace(feeds, ranks=ranks)
    watchlist.quotes(db, feeds)
    with open_journal(db) as conn:
        conn.execute("INSERT INTO watchlist (symbol, added_at) VALUES ('AAA', 'x')")
        conn.commit()
    reply = watchlist.quotes(db, feeds)
    assert (asked, sorted(reply["ranks"])) == ([["SPY"], ["AAA"]], ["AAA", "SPY"])
