"""The OS keyring's bounded calls, and the Flex token's one reader, writer and rule.

The token grants read access to the entire account, so it lives in the OS
keyring, never in argv, env or a file. Nothing here is about Flex beyond the
token's shape (`token_problem`), the Client Portal page a refused one is got
again from (`ibkr.TOKEN_PAGE`) and its entry (`FLEX`): the rest is a bounded,
deadline-aware reader and writer of one OS credential's entry (`read`, `write`),
which the tastytrade credentials go through too (`tasty`), because a keychain
waiting on an unlock prompt nobody answers blocks the call that asked, and Python
cannot interrupt a thread blocked in the OS.
"""

from __future__ import annotations

import getpass
import threading
import time
from collections.abc import Callable, Iterable

import keyring
from keyring.errors import NoKeyringError

from optjournal import ibkr
from optjournal.config import Refused
from optjournal.outcome import Cause

KEYRING_SERVICE = "ibkr-flex-token"


def keyring_account() -> str:
    """The account every entry is filed under: the OS user, as
    `security add-generic-password -a "$USER"` files it."""
    return getpass.getuser()


# How long a call to the keyring waits, by who is waiting. Measured on this
# machine: a read took 8.2s, and while the keychain waited on an unlock nobody
# answered, `get_password` returned nothing at all within 10s.

#: A caller that can wait: a fetch, which reads the token under the fetch lock,
#: and `optjournal setup`, whose reader may be answering an unlock prompt and
#: whose write ends with the process if it gives up. Well above the measured read,
#: because the bound is for the call that NEVER returns, which would hold the
#: fetch lock, and every fetch behind it, for good.
KEYRING_TIMEOUT_S = 30.0

#: The page's Save: long enough that a keychain which merely needs a moment
#: still answers, short enough that the button does not look stuck.
KEYRING_SAVE_TIMEOUT_S = 4.0

#: The page's Check: two Saves' worth, because a read never takes an answer
#: asked for before it began, so behind a fetch's read it waits for that one and
#: then asks, two round trips where a write makes one.
KEYRING_CHECK_TIMEOUT_S = 2 * KEYRING_SAVE_TIMEOUT_S

#: The Watchlist's refresh, which reads the tastytrade credentials while the
#: quotes it answers with wait: above the measured read, a third of a caller that
#: can wait.
KEYRING_REFRESH_TIMEOUT_S = 10.0

#: A keyring call pending for this many `KEYRING_TIMEOUT_S` is taken to be stuck
#: for good (a keychain waiting on an unlock prompt nobody will answer), and the
#: next read starts a fresh call instead of waiting for it to finish. So a stuck
#: call costs one more thread per this many deadlines.
KEYRING_STUCK_AFTER_DEADLINES = 3

#: The most keyring reads of one entry pending at once. A keychain that answers
#: nothing costs this many threads an entry, and then reads stop starting calls:
#: they say the keyring is wedged and that a restart clears it. A value saved in
#: this process may take ONE call past it, so the next read can see it: at most
#: this plus one threads, however many saves there are.
KEYRING_MAX_PENDING = 3


class TokenMissing(RuntimeError):
    """No usable Flex token in the OS keyring."""

    cause = Cause.TOKEN_MISSING


class TokenRejected(RuntimeError):
    """The TOKEN is no good, rather than the request made with it: IBKR refused
    it, or the one stored cannot be a token at all (`token_problem`).

    Its own type because the remedy is different in kind: nothing about the
    journal, the query or the network will fix it, and no retry will either --
    somebody has to store a good token. Like a missing one, it is the reader's to
    clear (`Cause.needs_reader`), and the collection status says so.
    """

    cause = Cause.TOKEN_REJECTED


class TokenUnreadable(RuntimeError):
    """The OS keyring did not answer in time, a call to it is stuck, or it has no
    backend to reach.

    The message says which, and for a stuck call that a restart clears it.
    Every caller reads it by its own cause (`jobs.cause_of`), whose remedy is not
    a missing token's: the token is probably stored, and the keychain cannot be
    reached, usually because it is waiting for an unlock nobody is there to give.
    A read of any entry raises it (`read`); `tasty` answers it as its own.
    """

    cause = Cause.TOKEN_UNREADABLE


#: macOS `errSecInDarkWake`: the keychain refuses every read while the Mac is in
#: a dark wake (awake for maintenance with the display off). The scheduler's tick
#: often lands in one, and nothing is wrong with the token.
DARK_WAKE_STATUS = -25320


class KeychainAsleep(RuntimeError):
    """The keychain refused the read because the Mac is in a dark wake.

    Raised before any request, so nothing was asked of IBKR. Its own type so the
    scheduler can treat it like a held lock, retrying shortly without counting a
    failure toward the backoff.
    """

    cause = Cause.BUSY


#: macOS keychain statuses that mean "an entry is here and this program may not
#: replace it", as opposed to "the store is broken". Both are refusals to change
#: an item's OWNERSHIP rather than to write at all -- adding a brand new entry
#: from the same process succeeds, which is what makes the distinction worth
#: drawing. Named from Security/SecBase.h, because a bare -25244 in a log is a
#: number nobody can look up from memory.
_KEYCHAIN_NOT_OURS = {
    -25244: "errSecInvalidOwnerEdit",
    -25243: "errSecNoAccessForItem",
}


class _KeyringCall:
    """One keyring call on a daemon thread, whose answer any caller may wait for.

    A DAEMON thread, so a call still blocked in the OS cannot keep the process
    alive. Python cannot interrupt a thread blocked in a syscall, so a deadline
    has to be a wait on another thread rather than a timeout on the call.
    """

    def __init__(self, ask: Callable[[], object], seq: int = 0) -> None:
        self.ask = ask
        #: Its place in the order calls were started, which `next_call` compares
        #: rather than `started`: Windows' monotonic clock ticks every ~16ms, so a
        #: call begun just before a read could carry the read's own timestamp.
        self.seq = seq
        self.started = time.monotonic()
        self.finished = self.started
        self.done = threading.Event()
        self.answer: object = None

    def start(self, name: str) -> None:
        threading.Thread(target=self.run, name=name, daemon=True).start()

    def run(self) -> None:
        try:
            self.answer = self.ask()
        except Exception as exc:  # handed to every caller
            self.answer = exc
        finally:
            self.finished = time.monotonic()
            self.done.set()


class _Keyring:
    """The keyring reads of one entry pending in this process.

    A READ NEVER TAKES AN ANSWER ASKED FOR BEFORE IT BEGAN. It shares a call
    only if the call started after the read did; a call already pending from
    before, it waits to finish and then asks again. So a token another process
    stored (`optjournal setup` in a terminal) is read by any read that begins
    after it, and calls run one at a time but for the two bypasses below.
    Joining an older call would return the old token, which a Sync would
    then spend a request on.

    BOUNDED: one call per read would leak a stuck thread per fetch attempt and
    per token check while a keychain waits on an unlock, and a single call that
    never returns must not block every read until a restart. So a call pending
    `KEYRING_STUCK_AFTER_DEADLINES` deadlines is given up on, at most
    `KEYRING_MAX_PENDING` are pending, and a successful save lets the next read
    ask at once, one call past that cap (see `saved`).
    """

    def __init__(self, service: str) -> None:
        self.service = service
        self.lock = threading.Lock()
        self.pending: list[_KeyringCall] = []
        #: How many calls this process has started, so a read can tell a call that
        #: began after it from one that began before.
        self.issued = 0
        #: When a token was last stored by this process. The keychain has
        #: answered since, so a call pending from before then is not waited on.
        self.saved_at = float("-inf")

    def saved(self) -> None:
        with self.lock:
            self.saved_at = time.monotonic()

    def ticket(self) -> int:
        """A read's place in the order calls start: later calls are numbered above."""
        with self.lock:
            return self.issued

    def next_call(self, ticket: int) -> tuple[bool, _KeyringCall | None]:
        """For a read holding `ticket`: (answers it, the call to wait on).

        `(True, call)`: the call's answer is the read's, because it started after
        the read began. `(False, call)`: an older call, to wait on until it
        finishes or is stuck, then ask here again. `(False, None)`: every call
        allowed is pending, and no more may start.
        """
        now = time.monotonic()
        with self.lock:
            self.pending = [c for c in self.pending if not c.done.is_set()]
            newest = self.pending[-1] if self.pending else None
            if newest is not None and newest.seq > ticket:
                return True, newest
            since_save = newest is not None and newest.started < self.saved_at
            if (newest is not None and not since_save
                    and now - newest.started < _stuck_after()):
                return False, newest
            if len(self.pending) >= KEYRING_MAX_PENDING + int(since_save):
                # At the cap. A call merely pending is waited on, then asked
                # after, like any older call: saves made while reads were in
                # flight fill the cap against a keychain that answers. Only
                # calls stuck for good refuse a read.
                live = [c for c in self.pending if now - c.started < _stuck_after()]
                return False, (live[-1] if live else None)
            self.issued += 1
            service = self.service
            call = _KeyringCall(
                lambda: keyring.get_password(service, keyring_account()), self.issued)
            self.pending.append(call)
        call.start("keyring-read")
        return True, call

    def wedged(self, now: float) -> tuple[int, float]:
        """How many calls are pending, and the oldest one's age."""
        with self.lock:
            ages = [now - c.started for c in self.pending if not c.done.is_set()]
        return len(ages), max(ages, default=0.0)


def _stuck_after() -> float:
    return KEYRING_STUCK_AFTER_DEADLINES * KEYRING_TIMEOUT_S


class Entry:
    """One credential's keyring entry: its service name, how a message names the
    credential and whom it is sent to, and the calls pending on it.

    Each has its own reads and its own write lock, so a call stuck on one entry
    never holds the other's.
    """

    def __init__(self, service: str, *, what: str, noun: str, asked: str) -> None:
        self.service = service
        #: The credential, as a sentence names it: "the Flex token".
        self.what = what
        #: The credential after "the new" or "the ... you are replacing": "token".
        self.noun = noun
        #: Who a read that fails has sent nothing to: "IBKR".
        self.asked = asked
        self.reads = _Keyring(service)
        #: Held from a write's start until the keychain answers it. A keychain
        #: waiting on an unlock never lets a write finish, so a write behind one
        #: still in flight waits for it, inside its own deadline, rather than
        #: start a thread that would be stuck too. Apart from the reads, so a
        #: read stuck on an unlock prompt does not hold a save.
        self.writing = threading.Lock()


FLEX = Entry(KEYRING_SERVICE, what="the Flex token", noun="token", asked="IBKR")


def _unreadable(
    entry: Entry, call: _KeyringCall | None, arrived: float, wait_s: float,
    behind: _KeyringCall | None = None,
) -> str:
    """Why a read got no answer, and what clears it.

    `behind` is an older call this read waited for, which answered during it.
    """
    now = time.monotonic()
    if call is None:
        count, oldest = entry.reads.wedged(now)
        return (
            f"{count} reads of the OS keyring have not returned, the "
            f"oldest after {oldest:.0f}s, so no more are started. "
            f"Nothing was sent to {entry.asked}. The keychain is usually waiting on a "
            f"prompt nobody answered: unlock it if one is showing, and if none is, "
            f"a restart clears them."
        )
    if arrived - call.started >= KEYRING_TIMEOUT_S:
        return (
            f"a read of the OS keyring has not returned after "
            f"{now - call.started:.0f}s, usually a keychain waiting on an unlock "
            f"prompt nobody answered. Nothing was sent to {entry.asked}. Unlock the "
            f"keychain if a prompt is showing; if none is, a restart clears it."
        )
    if behind is not None:
        # The keychain answered the call before this one, so it is not waiting
        # on an unlock. It is slow, or it asked again (see `read`).
        return (
            f"the OS keyring is slow or asking again: it took "
            f"{behind.finished - behind.started:.1f}s to answer the read before this "
            f"one, and this one got no answer within {wait_s:g}s. Nothing was sent "
            f"to {entry.asked}. If macOS asks for permission on every read, choose "
            f"Always Allow so it stops; otherwise try again."
        )
    return (
        f"the OS keyring did not answer within {wait_s:g}s, usually because it is "
        f"waiting for you to unlock it. Nothing was sent to {entry.asked}. Check for "
        f"a system prompt, then try again."
    )


def read(entry: Entry, *, timeout_s: float) -> str | None:
    """`entry`'s value under `keyring_account()`, or None where none is stored.

    Waits `timeout_s` and raises `TokenUnreadable` past it, saying whether the
    keychain is slow to answer or a call is stuck. A call already pending from
    before the read began is waited for and then asked again, never taken (see
    `_Keyring`). An error the keyring backend raises is raised as itself, except
    macOS's dark-wake refusal, which is `KeychainAsleep`, and a keyring with no
    backend to reach, which says nothing of whether a value is stored:
    `TokenUnreadable`.

    THE COST OF ASKING AGAIN, accepted rather than fixed. A read behind another
    pays two round trips, so against a slow keychain the later one can run out
    of time; the message says the keychain is slow. And on macOS, a prompt
    answered with "Allow" grants ONE read: the read waiting behind it then asks
    again, the keychain shows a second prompt, and that read fails if nobody
    answers it. Taking the first call's answer instead would avoid both, and
    would let a read return a token replaced before it began. So the
    message on that path, and the README, say to choose "Always Allow".
    """
    arrived = time.monotonic()
    ticket = entry.reads.ticket()
    deadline = arrived + timeout_s
    behind: _KeyringCall | None = None
    while True:
        answers, call = entry.reads.next_call(ticket)
        if call is None:
            raise TokenUnreadable(_unreadable(entry, None, arrived, timeout_s))
        # An older call is waited on only until it counts as stuck, when the next
        # pass starts a fresh one instead.
        until = deadline if answers else min(deadline, call.started + _stuck_after())
        finished = call.done.wait(max(0.0, until - time.monotonic()))
        if finished and answers:
            break
        if finished:
            behind = call
        elif time.monotonic() >= deadline:
            raise TokenUnreadable(_unreadable(entry, call, arrived, timeout_s, behind))
    answer = call.answer
    if isinstance(answer, Exception):
        if _status(answer) == DARK_WAKE_STATUS:
            raise KeychainAsleep(
                f"the keychain is unavailable while the Mac sleeps ({answer})") from answer
        if isinstance(answer, NoKeyringError):
            raise TokenUnreadable(f"the OS keyring could not be reached, so {entry.what} "
                                  f"could not be read, and nothing was sent to "
                                  f"{entry.asked}: {answer}") from answer
        raise answer
    return answer if isinstance(answer, str) else None


def read_token(*, timeout_s: float | None = None) -> str:
    """Return the Flex token from the OS keyring, under `keyring_account()`.

    Waits `timeout_s` (default `KEYRING_TIMEOUT_S`), and fails as `read` does. A
    token that is not there is `TokenMissing`, and one that cannot be a token at
    all `TokenRejected`.
    """
    stored = read(FLEX, timeout_s=KEYRING_TIMEOUT_S if timeout_s is None else timeout_s)
    token = (stored or "").strip()
    if not token:
        raise TokenMissing(f"No keyring entry {KEYRING_SERVICE!r} for account "
                           f"{keyring_account()!r}.")
    if problem := token_problem(token):
        raise TokenRejected(
            f"The Flex token in the OS keyring cannot be one: {problem}. Nothing "
            f"was sent to IBKR.")
    return token


#: Longest token this will store. IBKR's tokens are short numeric strings, but
#: the FORMAT is not documented, so this bounds the write without asserting a
#: shape: a length rule cannot reject a valid token IBKR decides to lengthen,
#: where an `isdigit` rule could. A paste that is not a token fails at IBKR with
#: a message that says so, which is a better teacher than a guess here.
TOKEN_MAX_LEN = 128


def token_problem(token: str) -> str | None:
    """Why `token`, already stripped, cannot be a Flex token, or None.

    Whitespace INSIDE is a problem because the token goes into the request URL
    as typed, where a space makes a URL no request can be sent with. The one rule
    for every place a token crosses in: the keychain write, the read, and the
    settings page.
    """
    if not token:
        return "it is empty"
    if any(c.isspace() for c in token):
        return "it has a space or line break inside it, which no request can carry"
    if len(token) > TOKEN_MAX_LEN:
        return f"it is {len(token)} characters, and IBKR's tokens are under {TOKEN_MAX_LEN}"
    return None


def write_token(token: str, *, timeout_s: float | None = None) -> None:
    """Store the Flex token in the OS keyring, under `keyring_account()`.

    One place writes the credential, for the same reason one place reads it: the
    service name and the account rule have to agree between `optjournal setup`
    and the settings page. A second spelling of either is an entry nothing can
    find.

    Whitespace-stripped because the value arrives PASTED -- from Client Portal,
    through a terminal prompt or a browser field, all three of which pick up a
    trailing newline or a leading space that IBKR then rejects as an invalid
    token. Anything `token_problem` names is refused, with where a good one comes
    from, in the one sentence the settings page and `optjournal setup` print.

    Waits `timeout_s` (default `KEYRING_TIMEOUT_S`), and fails as `write` does.
    """
    token = token.strip()
    if problem := token_problem(token):
        raise Refused("token", f"refusing to store this Flex token: {problem}. Copy it "
                               f"again from {ibkr.TOKEN_PAGE}.")
    write(FLEX, token, timeout_s=KEYRING_TIMEOUT_S if timeout_s is None else timeout_s)


def write(entry: Entry, value: str, *, timeout_s: float, withheld: Iterable[str] = ()) -> None:
    """Store `value` as `entry`'s, under `keyring_account()`.

    Waits `timeout_s`, behind any write of the entry still in flight. A store
    that says no, or does not answer by then, is a `keyring` refusal: the caller
    cannot say the value is stored, and only the reader can act on it. A write
    that lands later is still stored, and storing is idempotent, so trying again
    costs nothing.

    Nothing here echoes, logs or returns the value. A refusal passes on the
    backend's own words with `value` and each of `withheld` taken out of them,
    and does not chain the backend's error, whose traceback would print them
    whole: a backend that quotes what it was handed would put the secret in the
    reply and the log.
    """
    account = keyring_account()
    deadline = time.monotonic() + timeout_s
    if entry.writing.acquire(timeout=timeout_s):
        call = _KeyringCall(lambda: _store(entry, value, account))
        call.start("keyring-write")
        if call.done.wait(max(0.0, deadline - time.monotonic())):
            if isinstance(call.answer, Exception):
                why = _withheld(_write_refusal(call.answer, entry, account),
                                (value, *withheld), call.answer)
                raise Refused("keyring", f"the OS keyring refused the write: {why}"
                              ) from None
            return
    raise Refused(
        "keyring", f"the OS keyring did not answer within {timeout_s}s, usually because "
                   f"it is waiting for you to unlock it. Nothing was stored. Check for "
                   f"a system prompt and try again.")


def _store(entry: Entry, value: str, account: str) -> None:
    """The write, on its worker, which records the save and frees the next write
    itself: a write that lands after its caller stopped waiting is still stored."""
    try:
        keyring.set_password(entry.service, account, value)
        # STORED, and only then: the keychain answered, so the next read asks at
        # once rather than wait out a call pending from before, which may be
        # stuck and cannot hold this value anyway. A refused write proves neither.
        entry.reads.saved()
    finally:
        entry.writing.release()


def _withheld(text: str, values: Iterable[str], exc: Exception) -> str:
    """`text` with each of `values` taken out, the longest first, so a value that
    holds another goes whole. Words still holding eight characters of one, a value
    cut short or escaped, are not passed on: only the error's type is."""
    values = sorted({value for value in values if value}, key=len, reverse=True)
    for value in values:
        text = text.replace(value, "[withheld]")
    if any(value[at:at + 8] in text for value in values for at in range(len(value) - 7)):
        return type(exc).__name__
    return text


def _write_refusal(exc: Exception, entry: Entry, account: str) -> str:
    """Why the credential store said no, and what to do about it.

    THE MESSAGE IS THE FEATURE. Replacing a token that `security
    add-generic-password` created fails with `Can't store password on keychain:
    (-25244, 'Unknown Error')`, which does not say that the remedy is one
    command. `keyring` writes on macOS
    by DELETING the existing item and adding a fresh one, and the delete is what
    an item created by another program refuses -- so an entry that reads back
    perfectly cannot be replaced, which is the least guessable failure here.

    Anything else is passed through with its own text. A guess dressed as advice
    is worse than the original error, and this only knows about two statuses.
    """
    status = _status(exc)
    if status in _KEYCHAIN_NOT_OURS:
        return (
            f"the keychain will not let this program replace the existing "
            f"{entry.service!r} entry ({_KEYCHAIN_NOT_OURS[status]}, {status}): "
            f"it was created by a different program, and macOS refuses to change "
            f"an item's owner. Delete it once and store the new {entry.noun}:\n"
            f"  security delete-generic-password -s {entry.service} "
            f"-a {account}\n"
            f"Nothing else is lost -- the entry holds only the {entry.noun} you are "
            f"replacing."
        )
    return str(exc)


def _status(exc: BaseException) -> int | None:
    """The macOS keychain status a keyring error carries, or None.

    Read off the CAUSE rather than parsed out of the message text:
    `keyring.backends.macOS` raises `KeyringError(...)` on a read and
    `PasswordSetError(...)` on a write `from api.Error(status, ...)`, so the
    number is a real attribute one link down the chain, and matching on the
    rendered string would break on a wording change.
    """
    cause = exc.__cause__
    if cause is not None and cause.args and isinstance(cause.args[0], int):
        return cause.args[0]
    return None
