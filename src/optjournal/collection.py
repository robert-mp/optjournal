"""Whether the journal is being fed: what the scheduler has done and whether it
is alive at all (`jobs_data`, and each run as `run_data`), and the one answer the
header and its banner give (`collection_status`), in the page's words for what
only the reader can clear (`READER_FIXES`).

Above runtime, because it reads the ledger's typed runs, the registry, the
runner's backoff and the scheduler's heartbeat limit together.
"""

from __future__ import annotations

import enum
import sqlite3
from datetime import date, datetime, timedelta
from typing import Literal, NotRequired, TypedDict

from optjournal import clock, ibkr, jobs
from optjournal.config import Home
from optjournal.db import accounts
from optjournal.flex import fetch_log_damage
from optjournal.jobs import Role
from optjournal.ledger import (
    NEVER_RAN,
    Fault,
    Run,
    as_found,
    degraded,
    fold,
    heartbeat_at,
    is_backed_off,
)
from optjournal.outcome import Cause, RunStatus, Tone, sentence, tone_of
from optjournal.runner import backoff_says, declined
from optjournal.scheduler import STALLED_AFTER_S
from optjournal.synthetic import DEMO_REFUSAL


class RunData(TypedDict):
    """One run as the page reads it (`run_data`)."""

    status: RunStatus
    detail: str | None
    cause: Cause | None
    started: int | None
    ended: int | None
    in_flight: bool
    tone: Tone | None


class JobRow(TypedDict):
    """One job of the registry, or a retired one the ledger still holds, with its
    newest run (`jobs_data`)."""

    job: str
    last_status: RunStatus | None
    consecutive_failures: int
    backed_off: bool
    last_run: RunData | None
    spends_request: bool
    role: Role | None
    label: str
    schedule: str | None
    backoff: str | None
    why_not: str | None
    retired: NotRequired[bool]


class DegradedData(TypedDict):
    fact: Fault
    detail: str


class SchedulerData(TypedDict):
    """What the scheduler has done, and whether it is alive (`jobs_data`)."""

    jobs: list[JobRow]
    #: Whether this server runs a scheduler at all (`serve --no-scheduler` and the
    #: demo run none): the header, the scheduler pill and every empty state that
    #: waits for a job say whether anything runs by itself from it.
    scheduled: bool
    heartbeat_age_s: int | None
    running: bool
    ever_ran: bool
    stale_after_s: int
    degraded: list[DegradedData]


def jobs_data(conn: sqlite3.Connection, *, now: datetime, home: Home,
              scheduled: bool) -> SchedulerData:
    """What the scheduler has done, and whether it is alive at all, on a server
    that runs one or none (`scheduled`).

    TWO SEPARATE QUESTIONS. "Did the last run succeed" is `last_status`; "is
    anything running the schedule" is the heartbeat. A row can be green on
    outcome and red on freshness at the same time, and the page must be able to
    say so.

    Reads only. Writing is the runner's job; this is what the page renders.
    The registry is read as `jobs.JOBS` per call, so a replaced one is what lists.
    Each row says why it cannot be run from the page (`why_not`): as the
    runner declines it (`runner.declined`), and any job while a run of it is
    in flight, which a press would only follow. Each job's runs are read as the
    ledger will record them (`ledger.as_found`).
    """
    ledger = fold(conn)
    named = accounts(conn)

    def row(name: str, spec: jobs.Job | None) -> JobRow:
        history = as_found(home, ledger.get(name, NEVER_RAN))
        failures, newest = history.failures, history.newest
        out: JobRow = {
            "job": name,
            "last_status": None if newest is None else newest.status,
            "consecutive_failures": failures,
            #: Past `ledger.FAILURE_BACKOFF` on a server that runs a scheduler, the
            #: one thing that holds a job back; `backoff` says what that means for
            #: this job. Decided by `ledger`, so the page holds no copy of the limit.
            "backed_off": scheduled and spec is not None and is_backed_off(failures),
            "last_run": None if newest is None else run_data(newest),
            #: Whether running this spends one of IBKR's rate-limited requests.
            #: Decided by the registry, so the page holds no copy of which jobs
            #: touch the broker -- the same rule that keeps "USD high-impact" out
            #: of the calendar's markup.
            "spends_request": spec is not None and spec.spends_broker_request,
            #: What it is for, which the page finds a job by, what a reader calls
            #: it and when it runs: the Settings list and every empty state that
            #: waits for it print these.
            "role": None if spec is None else spec.role,
            "label": name if spec is None else spec.label,
            "schedule": None if spec is None else jobs.schedule_says(spec),
            #: What being backed off means for this job, which the page prints.
            "backoff": None if spec is None or not scheduled else backoff_says(spec),
            "why_not": (DEMO_SAYS if spec is not None and declined(spec, named)
                        else _IN_FLIGHT_SAYS if newest is not None and newest.in_flight
                        else None),
        }
        if spec is None:
            out["retired"] = True
        return out

    # EVERY REGISTERED JOB, not only those that ran. Listing the ledger alone
    # would leave a job that never ran with no row, no Run button and no way to
    # start it from the page. The registry is the list of what EXISTS; the ledger
    # only says what has happened.
    listed = [row(spec.name, spec) for spec in jobs.JOBS]
    # Runs of a job no longer in the registry: kept, and marked, so a renamed
    # job's history does not silently vanish from the page that reports on
    # collection health. Unregistered, so nothing schedules it, the page cannot
    # run it, and it cannot spend anything.
    registered = {spec.name for spec in jobs.JOBS}
    listed += [row(name, None) for name in sorted(set(ledger) - registered)]

    # Absent entirely means the scheduler has never run here, which is NOT the
    # same as dead and must not render as an alarm on a journal that has only
    # ever used the CLI.
    beat = heartbeat_at(conn)
    age = None if beat is None else int(now.timestamp()) - beat
    # A fetch log `flex` cannot read is read from the archive itself, so whatever
    # fetch writes it again mends it.
    faults: list[DegradedData] = [{"fact": d.fact, "detail": d.detail} for d in degraded(conn)]
    if (damage := fetch_log_damage(home.archive)) is not None:
        faults.append({"fact": Fault.FETCH_LOG, "detail": damage})
    return {
        "jobs": listed,
        "scheduled": scheduled,
        "heartbeat_age_s": age,
        "running": age is not None and age <= STALLED_AFTER_S,
        #: False when no scheduler has ever written a heartbeat. The page says
        #: "not running" rather than "stale", because they need different actions.
        "ever_ran": beat is not None,
        "stale_after_s": STALLED_AFTER_S,
        #: The ledger writes that failed and have not landed since, newest first,
        #: then a damaged fetch log.
        "degraded": faults,
    }


def run_data(run: Run) -> RunData:
    """One run as the page's job rows read it: epochs for the stamps, and the
    page's mark for how it ended (`tone_of`), so the page spells none of the
    ledger's words."""
    return {"status": run.status, "detail": run.detail,
            "cause": run.cause, "started": run.started, "ended": run.ended,
            "in_flight": run.in_flight, "tone": tone_of(run.status, run.cause)}


#: What the page asks of the reader for each cause only they can clear
#: (`Cause.needs_reader`): the page's one wording of each, which the header and
#: a Sync's reply both show (`reader_fix`), with the restart said as this server
#: is restarted. Short and in the page's words: the full message stays in the
#: run's detail.
READER_FIXES: dict[Cause, str] = {
    Cause.TOKEN_MISSING: "No IBKR Flex token is stored. Paste yours in Settings.",
    Cause.TOKEN_REJECTED: "IBKR rejected the Flex token, usually because it expired, "
                          "or the keychain holds a value that cannot be a token. "
                          f"Generate a new one in {ibkr.TOKEN_PAGE}, then paste it in "
                          "Settings.",
    Cause.TOKEN_UNREADABLE: "Bitácora could not read your token: the keychain did not "
                            "answer, or this computer has none. Unlock it if it is "
                            "asking, or restart Bitácora. {remedy}",
}


def reader_fix(cause: Cause, remedy: str) -> str:
    """`READER_FIXES`' sentence for `cause`, a restart in it said as `remedy`
    (`install.remedy`)."""
    return READER_FIXES[cause].format(remedy=remedy)


#: What the collection status says of each fault the runner keeps
#: (`ledger.Fault`), before the error it met.
DEGRADED_SAYS: dict[Fault, str] = {
    Fault.FINISH: "could not record how a run ended",
    Fault.HEARTBEAT: "could not record that background collection is alive",
    Fault.ABANDONED: "could not mark a run whose process died",
    Fault.CLAIM: "could not start a job",
    Fault.FETCH_LOG: "could not read its record of IBKR fetches, so their cooldown is off",
}


class CollectionState(enum.StrEnum):
    """What `collection_status` answers, with what the header does with each:
    whether it raises the banner, the tone of the Sync button's dot (None for no
    dot), whether Sync is busy, and why Sync is held back (`SYNC_HELD`). The
    banner is for the states that ask something of the reader, or have gone on
    long enough to tell them."""

    banner: bool
    tone: str | None
    busy: bool

    def __new__(cls, value: str, banner: bool = False, tone: str | None = None,
                busy: bool = False) -> CollectionState:
        member = str.__new__(cls, value)
        member._value_ = value
        member.banner, member.tone, member.busy = banner, tone, busy
        return member

    DEMO = "demo"
    SETUP = "setup", True, "need"
    RUNNING = "running", False, None, True
    ATTENTION = "attention", True, "need"
    STALLED = "stalled", True, "need"
    OFF = "off"
    STARTING = "starting"
    WAITING = "waiting"
    BEHIND = "behind", True, "behind"
    OK = "ok", False, "ok"

    def says(self, message: str, fix: Fix, through: str | None,
             requested: bool) -> CollectionData:
        """The status in this state, as the header and its banner read it, its
        message a sentence (`sentence`) whatever error it repeats."""
        said = sentence(message)
        return {"state": self, "message": said, "fix": fix, "through": through,
                "banner": self.banner, "tone": self.tone, "busy": self.busy,
                "sync_held": (SYNC_HELD[self] or said) if self in SYNC_HELD else None,
                "requested": requested}


#: Where the reader acts to clear a state, when they must.
Fix = Literal["settings"] | None


class CollectionData(TypedDict):
    """One answer to "is this journal being fed" (`collection_status`)."""

    state: CollectionState
    message: str
    fix: Fix
    through: str | None
    banner: bool
    tone: str | None
    busy: bool
    sync_held: str | None
    requested: bool


#: `DEMO_REFUSAL` where it is a sentence of its own and no refusal leads into it.
DEMO_SAYS = DEMO_REFUSAL[:1].upper() + DEMO_REFUSAL[1:]

#: Why a job's button is held while a run is in flight, Sync's and each job's.
_IN_FLIGHT_SAYS = "Wait for the run in progress to finish."

#: Why Sync cannot be pressed in each state that holds it back, as its tooltip
#: says it: None where the state's own message is why, so it is said once.
SYNC_HELD: dict[CollectionState, str | None] = {
    CollectionState.DEMO: None,
    CollectionState.SETUP: None,
    CollectionState.RUNNING: _IN_FLIGHT_SAYS,
}


#: Syncs owed (`_syncs_owed`) before the page says the journal is behind. Three,
#: so a holiday or a morning before the day's sync is not reported as a problem,
#: and a sync failing for two days still is.
BEHIND_SYNCS = 3


def set_up_then(scheduled: bool) -> str:
    """What follows once the Flex token and the statement query id are both saved,
    on a server that runs a scheduler or none (`serve --no-scheduler`), as the
    clause that ends a sentence asking for them: the setup state's and a token
    saved first's."""
    return ", and collection starts by itself" if scheduled else (
        "; this server collects nothing by itself")


def _syncs_owed(newest: date, today: date) -> int:
    """The sessions strictly between the newest statement's end and `today` that
    a scheduled sync has been due to fetch: those followed by one of the `sync`
    job's weekdays, since a sync fetches the session before it."""
    schedule = jobs.job_for(jobs.Role.SYNC).schedule
    assert isinstance(schedule, jobs.Daily)
    days = (newest + timedelta(days=n) for n in range(1, (today - newest).days))
    return sum(1 for day in days if clock.is_trading_day(day)
               and (day + timedelta(days=1)).isoweekday() in schedule.weekdays)


def _reader_cause(runs: dict[str, RunData], saved: int | None) -> Cause | None:
    """What only the reader can clear (`Cause.needs_reader`) that the jobs sending
    the token last met: the newest of their newest runs that failed for it,
    unless a token was stored since (`saved`), the reader's answer, or one of
    their newest runs ended since with proof the token works. Proof is a run that
    brought something, or a sync that ended with nothing and no cause but
    warnings: a sync runs only once configured, so it fetched, or stopped in the
    cooldown a landed fetch stamped. Another run that
    ended with nothing is no answer: the confirm poll with no query configured
    ends so on every poll, having asked nothing. Asked only once no run is in
    flight (`collection_status`)."""
    sent = [(job, run) for job in jobs.JOBS if job.spends_broker_request
            and (run := runs.get(job.name)) is not None]
    answered = [run["ended"] or 0 for job, run in sent if run["status"] == RunStatus.OK
                or (job.role is Role.SYNC and run["status"] == RunStatus.NOTHING
                    and run["cause"] in (None, Cause.WARNINGS))]
    since = max([*answered, *([] if saved is None else [saved])], default=None)
    refused = [run for _, run in sent if run["status"] == RunStatus.FAILED
               and run["cause"] is not None and run["cause"].needs_reader
               and (since is None or (run["ended"] or 0) > since)]
    return max(refused, key=lambda run: run["ended"] or 0)["cause"] if refused else None


def collection_status(
    scheduler: SchedulerData, *, configured: bool, demo: bool, newest: date | None,
    today: date, requested: bool, remedy: str, token_saved: int | None,
) -> CollectionData:
    """One answer to "is this journal being fed", for the header and its banner.

    A reader should not have to read the job rows to learn that everything is
    fine, or that one thing needs them.
    `state` is a `CollectionState`, with what the header does with it, and
    `attention` also says a ledger write failed (`ledger.Fault`); `fix` is
    "settings" when the reader has to act there; `message` is the sentence to
    show. Whether this server runs a scheduler at all is the jobs block's
    (`SchedulerData.scheduled`), and `requested` whether it holds a run
    asked for and not yet ended (`Scheduler.requested`), which the status
    carries while the loop is alive to take it. `remedy` is how the reader
    restarts this server (`install.remedy`), where restarting is what clears it,
    and `token_saved` when a Flex token was last stored (`settings.token_stored`).

    Only `attention`, `setup` and `stalled` ask anything of the reader. A failure that
    clears by itself (no network, IBKR busy, the keychain asleep) is the
    schedule's to retry, so it shows only once the journal falls
    `BEHIND_SYNCS` behind, and then says the app is still trying.
    """
    runs = {j["job"]: j["last_run"] for j in scheduler["jobs"] if j["last_run"]}
    running = {name for name, run in runs.items() if run["in_flight"]}
    sync, history = jobs.job_for(jobs.Role.SYNC).name, jobs.job_for(jobs.Role.HISTORY).name
    sync_run = runs.get(sync)
    failed = (sync_run["detail"] or ""
              if sync_run and sync_run["status"] == RunStatus.FAILED else "")
    cause = sync_run["cause"] if sync_run and failed else None
    through = newest.isoformat() if newest else None

    pending = requested and scheduler["running"]
    scheduled = scheduler["scheduled"]

    def say(state: CollectionState, message: str, fix: Fix = None) -> CollectionData:
        said = state.says(message, fix, through, pending)
        # Sync's own run holds it in any state, a ledger fault's included.
        if sync in running:
            said["sync_held"] = _IN_FLIGHT_SAYS
        return said

    if demo:
        return say(CollectionState.DEMO, DEMO_SAYS)
    if not configured:
        return say(CollectionState.SETUP, "Add your IBKR Flex token and query id in Settings"
                                          f"{set_up_then(scheduled)}.", "settings")
    # Before the runs: until a lost end is recorded, its run reads as that end here,
    # and as in flight in another process, since the end keeps its job's lock.
    if scheduler["degraded"]:
        fault = scheduler["degraded"][0]
        return say(CollectionState.ATTENTION, f"Bitácora {DEGRADED_SAYS[fault['fact']]}: "
                                              f"{fault['detail'][:160]}")
    # ANY job in flight, and before the heartbeat is read: a run says more than
    # the loop's state, and a person's `optjournal sync` runs whether or not this
    # server runs a scheduler.
    if sync in running:
        return say(CollectionState.RUNNING, "Fetching from IBKR…" if newest
                   else "Fetching your first year from IBKR…")
    if history in running:
        return say(CollectionState.RUNNING, "Importing your earlier years from IBKR…")
    if running:
        return say(CollectionState.RUNNING, "Collecting in the background…")
    if (reader := _reader_cause(runs, token_saved)) is not None:
        return say(CollectionState.ATTENTION, reader_fix(reader, remedy), "settings")
    # A first sync refused for a reason no retry changes (IBKR's 1014, "Query is
    # invalid", for a mistyped id) would otherwise read "waiting" for ever. One
    # the schedule retries the same day clears by itself, and one only the reader
    # can clear is the reader cause's above until a token is stored.
    if newest is None and failed and not (
            cause is not None and (cause.gives_back or cause.needs_reader)):
        ibkr = cause is Cause.REFUSED
        return say(CollectionState.ATTENTION, f"The first sync failed: {sentence(failed[:160])}"
                   + (" Check the query id in Settings." if ibkr else ""),
                   "settings" if ibkr else None)
    if not scheduled:
        return say(CollectionState.OFF, "Background collection is off in this server; Sync "
                                        "fetches by hand.")
    if not scheduler["running"]:
        if scheduler["ever_ran"]:
            return say(CollectionState.STALLED, "Background collection stopped answering, so "
                                                f"restart Bitácora. {remedy}")
        return say(CollectionState.STARTING, "This server runs a scheduler, which has written "
                                             "no heartbeat in this journal yet.")
    if newest is None:
        return say(CollectionState.WAITING, "Waiting for the first statement from IBKR.")
    if _syncs_owed(newest, today) >= BEHIND_SYNCS:
        return say(CollectionState.BEHIND, f"Statements end {through}. Bitácora keeps trying"
                   + (f"; the last attempt said: {failed[:160]}" if failed else "."))
    return say(CollectionState.OK, f"Up to date: statements through {through}.")


