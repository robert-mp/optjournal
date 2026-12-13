"""Why a run stopped short (`Cause`) and how it ended (`RunStatus`), with the
facts their readers decide by.

A leaf, so every layer reads one vocabulary. An exception at any layer names the
stop it is as a class attribute, `cause`, which `jobs.cause_of` reads; the runner
writes these words into `job_runs`, the ledger folds them, and the page is sent
each run's tone (`tone_of`) rather than spelling the words itself.
"""

from __future__ import annotations

import enum
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

#: A note's kind on the page, which colours it.
Tone = Literal["ok", "warn", "bad"]


def sentence(text: str) -> str:
    """`text` as a sentence the reader is shown: ended with its own stop, which
    is added only where it has none, so a stop is never doubled."""
    return text if text.endswith((".", "!", "?", "…")) else f"{text}."


def plural(n: int, word: str) -> str:
    """`n` and `word`, its plural when `n` is not one, as a run's sentence counts."""
    return f"{n} {word if n == 1 else word + 's'}"


def warned(said: str, warnings: Iterable[str]) -> str:
    """A run's sentence `said`, then the warnings the run met, as every run's
    detail lists them."""
    listed = " · ".join(warnings)
    return f"{sentence(said)} {listed}" if listed else said


class RunStatus(enum.StrEnum):
    """A run's status, as `job_runs.status` stores it."""

    #: How the page marks a run that ended this way, or None for one still in
    #: flight.
    tone: Tone | None

    def __new__(cls, value: str, tone: Tone | None = None) -> RunStatus:
        member = str.__new__(cls, value)
        member._value_ = value
        member.tone = tone
        return member

    #: Claimed and working. Committed before the work starts, so a killed process
    #: leaves evidence rather than an unclaimed slot.
    RUNNING = "running"
    #: Finished, and something changed worth reporting.
    OK = "ok", "ok"
    #: Finished with nothing to do: healthy, and not a success either, but
    #: nothing to warn of.
    NOTHING = "nothing", "ok"
    #: Raised, or met a stop the ledger records.
    FAILED = "failed", "bad"
    #: A `running` row whose process is gone (`ledger.interrupted_runs`).
    INTERRUPTED = "interrupted", "bad"


@dataclass(frozen=True)
class _Facts:
    """What a run that stopped for one cause means, beside the cause itself."""

    status: RunStatus = RunStatus.FAILED
    counts: bool = True
    attempt: bool = True
    gives_back: bool = False
    needs_reader: bool = False
    #: How the page marks a run that met it, where not as the run's status.
    tone: Tone | None = None


class Cause(enum.StrEnum):
    """Why a run stopped short, when what stopped it is a stop rather than a bug,
    or what a run that did its work met that its reader should see (`WARNINGS`).

    ONE CLASSIFICATION, read by every vocabulary: the ledger's status, the page's
    reply and the exit code, so a keychain in a dark wake is busy to all three.

    Each carries the facts every reader decides by. What a surface SAYS about a
    cause is that surface's own, one table each, which a test holds to this list.
    """

    #: The status a run that stopped for it records.
    status: RunStatus
    #: Whether it takes part in the backoff count: a failed run adds one and any
    #: other resets it. One that does not count leaves the count as it was.
    counts: bool
    #: Whether the run counts as an attempt, which the job's next one is spaced
    #: from (`ledger.History.attempts`).
    attempt: bool
    #: Whether the run gives its instant back whatever job it is, so the schedule
    #: retries it the same day (`runner._gives_back`).
    gives_back: bool
    #: Whether only the reader can clear it.
    needs_reader: bool
    #: How the page marks a run that met it, whatever the run's status, on every
    #: surface that shows one (`tone_of`); None where the run reads as its status.
    tone: Tone | None

    def __new__(cls, value: str, facts: _Facts | None = None) -> Cause:
        facts = facts or _Facts()
        member = str.__new__(cls, value)
        member._value_ = value
        member.status, member.counts, member.attempt = facts.status, facts.counts, facts.attempt
        member.gives_back, member.needs_reader = facts.gives_back, facts.needs_reader
        member.tone = facts.tone
        return member

    #: Declined here before anything was asked: a request this journal will not
    #: send, such as a period IBKR would refuse. Neither a failure nor a recovery,
    #: and no attempt, so the instant the run claimed is still the schedule's.
    DECLINED = "declined", _Facts(RunStatus.NOTHING, counts=False, attempt=False,
                                  gives_back=True, tone="warn")
    #: Refused here: the same query ran too recently. Nothing was asked, and the
    #: counter means consecutive failures: being told to wait is not one, and a
    #: cooldown is the system working, so it clears a backoff deliberately.
    COOLDOWN = "cooldown", _Facts(RunStatus.NOTHING, tone="warn")
    #: Another runner or fetch held the lock, or the keychain was in a dark wake.
    #: Nothing was asked, so the run gives its instant back and is neither a
    #: failure nor a recovery.
    BUSY = "busy", _Facts(RunStatus.NOTHING, counts=False, attempt=False, gives_back=True,
                          tone="warn")
    #: The server stopped (`jobs.Runs.stop`) before the run asked IBKR anything
    #: more: what it had done stands, and like a busy run it gives its instant back.
    STOPPED = "stopped", _Facts(RunStatus.NOTHING, counts=False, attempt=False,
                                gives_back=True, tone="warn")
    #: IBKR could not be reached, or asked to try again shortly. Clears by
    #: itself, so even a job that spends a request retries the same day.
    TRANSIENT = "transient", _Facts(gives_back=True)
    #: IBKR's rate limit or lockout: a failure, which backs the job off, read as a
    #: wait, since IBKR asked the journal to wait and nothing on the reader's side
    #: failed.
    THROTTLED = "throttled", _Facts(tone="warn")
    #: IBKR refused the request.
    REFUSED = "refused"
    #: A job that needs the Flex query id ran with none configured. A failure,
    #: but not one that counts: a server started before setup records one per
    #: scheduled day, and backing off on them would hold back the first
    #: collection once the id is set.
    NOT_CONFIGURED = "not_configured", _Facts(counts=False)
    #: Only the reader can fix these: the token.
    TOKEN_MISSING = "token_missing", _Facts(needs_reader=True)
    TOKEN_UNREADABLE = "token_unreadable", _Facts(needs_reader=True)
    TOKEN_REJECTED = "token_rejected", _Facts(needs_reader=True)
    #: A public feed asked to be asked later (HTTP 429). Clears by itself, and
    #: nothing was lost, so it is not a failure: counting it would back off a job
    #: that was never broken.
    RATE_LIMITED = "rate_limited", _Facts(RunStatus.NOTHING, tone="warn")
    #: A public feed could not be reached, or answered with what its reader
    #: cannot read.
    FEED = "feed"
    #: Not a stop: the run did its work, and its detail names what it met that
    #: its reader should see (a sync's warnings, the calendar's days ahead left
    #: as they were), so it reads as a note to look at.
    WARNINGS = "warnings", _Facts(RunStatus.OK, tone="warn")


def tone_of(status: RunStatus, cause: Cause | None) -> Tone | None:
    """How the page marks a run that ended `status`: as the cause it met reads,
    where that cause has a tone of its own (a wait, warnings), else as its status
    does, so bars that stored some windows read as the run they were."""
    return cause.tone if cause is not None and cause.tone is not None else status.tone


def stored_cause(value: str | None) -> Cause | None:
    """The cause a ledger row stores, or None for none or one this code does not
    know, which reads as a run that stopped for no named cause."""
    try:
        return Cause(value) if value else None
    except ValueError:
        return None
