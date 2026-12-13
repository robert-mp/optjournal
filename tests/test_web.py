"""Tests for the local web UI.

The interesting failure mode here is not a crash, it is a page that renders
blank cells because the JavaScript reads a key the API never sends. That
happened four times while building this -- `total_friction_base` (a property,
so `asdict` dropped it), `o.fill_count` (really `fills`), `o.symbol` (really
`underlyings`), `t.size` (really `bytes`) and `l.trade_price` (really
`avg_price`) -- and none of it would have failed a conventional test, because
JavaScript reading a missing property yields `undefined` rather than raising.

So the main test here parses the property reads out of the embedded script and
asserts every one resolves against a real payload. It is crude, and it is the
only thing that would have caught any of those five.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
from conftest import RAW_DIR, ROOT, code_only

from optjournal import ahead, web
from optjournal import replay as replay_mod
from optjournal.clock import epoch_et
from optjournal.config import (
    DEFAULT_ARCHIVE,
    DEFAULT_DB,
    DEFAULT_DEMO_DB,
    DEFAULT_DEMO_DIR,
)
from optjournal.db import connect, migrate, open_journal
from optjournal.history import build_history
from optjournal.stats import campaigns_for
from optjournal.web import (
    _host_is_self,
    _origin_is_same,
    build_state,
    companion_html,
    page_html,
    serve,
)


@pytest.fixture
def populated(populated_db) -> Path:
    """A journal with every archived statement ingested.

    An alias for the shared `populated_db`, kept because this module names it
    forty times and the indirection costs nothing.
    """
    return populated_db


@pytest.fixture
def state(populated) -> dict:
    """The payload, with a calendar stored.

    Events are seeded rather than fetched -- no test here touches the network --
    but they ARE stored, because the contract guard anchors `MarketEvent` to a
    real payload row and an empty list would quietly exempt that shape.

    Dated relative to now, so the events land inside the week `market_data`
    derives. A fixed date would fall out of the window and stop anchoring the
    shape the moment the calendar rolled over -- the same trap a hard-coded row
    count is, one layer up.

    The watchlist is seeded for the same reason, and with the UNDERLYING of a
    contract the archive actually holds -- otherwise `WatchOption` anchors to
    nothing and the drift test quietly stops covering it. TSLA is a real open
    position in this journal (the LEAP), which is what makes the "your options"
    column non-empty.
    """
    from datetime import UTC, datetime, timedelta

    from optjournal import journal
    from optjournal.clock import MARKET_TZ
    from optjournal.db import connect
    from optjournal.events import parse_events, store_events

    # MARKET_TZ, not UTC. `market_data` anchors its week in market time, so a
    # fixture dating "today" in UTC seeds an event outside the window for the
    # hours when the two calendars disagree -- every day between UTC midnight and
    # market midnight. The shape then had no sample and the contract guard failed,
    # on a clock rather than on a change. Same timeline as the code under test.
    today = datetime.now(MARKET_TZ).date()
    conn = connect(populated)
    store_events(conn, parse_events([
        {"title": "Non-Farm Employment Change", "country": "USD",
         "date": f"{today}T08:30:00-04:00", "impact": "High",
         "forecast": "85K", "previous": "57K"},
        {"title": "Bank Holiday", "country": "AUD",
         "date": f"{today + timedelta(days=1)}T17:00:00-04:00",
         "impact": "Holiday", "forecast": "", "previous": ""},
    ]))
    conn.execute(
        "INSERT OR IGNORE INTO watchlist (symbol, note, added_at) VALUES"
        " ('TSLA', 'held: the LEAP', ?), ('SPY', NULL, ?)",
        (str(today), str(today)),
    )
    # A job_state row and its run, for the same reason the events are seeded: the
    # contract guard anchors `JobRow` to a real payload row, and on a journal where
    # no job has ever run -- every fresh one -- the list is empty and the shape
    # would be quietly exempted from the guard rather than checked by it.
    fired = int(datetime.now(UTC).timestamp()) - 3600
    conn.execute(
        "INSERT OR REPLACE INTO job_state"
        " (job, last_fired_for, last_status, consecutive_failures, heartbeat_at)"
        " VALUES ('sync', ?, 'ok', 0, ?)",
        (fired, int(datetime.now(UTC).timestamp())),
    )
    conn.execute(
        "INSERT INTO job_runs (job, fired_for, started_at, finished_at, status,"
        " detail, done, total) VALUES ('sync', ?, ?, ?, 'ok', '2 new trades', 1, 1)",
        (fired, str(today), str(today)),
    )
    conn.commit()
    # A journal entry, seeded for the same reason as the events and the job row:
    # the contract guard anchors `JournalEntry` to a real payload row, and every
    # fresh journal has none -- so the shape would be quietly exempted rather than
    # checked. Written against a REAL order id through the module's own writer, so
    # the row is one the endpoint could have produced and it attaches to a
    # lifecycle card the Trades tab actually draws.
    target = conn.execute(
        "SELECT ib_order_id, account_id, COALESCE(underlying_symbol, symbol) AS u,"
        " MIN(trade_date) AS opened FROM trades WHERE ib_order_id IS NOT NULL"
    ).fetchone()
    if target:
        journal.save(
            conn, target["ib_order_id"], account_id=target["account_id"],
            underlying_symbol=target["u"], opened_on=target["opened"],
            values={"plan_target": "take at 50% of credit",
                    "plan_invalidation": "short strike tested",
                    "followed_target": "yes", "exit_trigger": "target",
                    "lessons": "sized right, closed a week early"},
        )
    conn.close()
    return build_state(db_path=populated, archive_dir=RAW_DIR, query_id="1591754")


@pytest.fixture
def widest_costs(populated) -> dict:
    """The cost payload under the widest possible scope.

    The Costs tab defaults to options only, so `state["broker_costs"]` carries no
    conversion pair, no fee group and no withholding line -- and the contract guard
    anchors those shapes to real rows, so sampling the default alone would leave
    four of them unanchored and quietly exempt from the drift test.

    A separate fixture rather than a second payload key: the page never asks for
    two scopes at once, so the payload should not carry two. This is the same
    serializer the page gets, just asked a wider question.
    """
    return build_state(
        db_path=populated, archive_dir=RAW_DIR, query_id=None,
        cost_scope=["OPT", "STK", "CASH"],
    )["broker_costs"]


def _js() -> str:
    """The page's inline script, whatever attributes its tag carries.

    Tolerant of attributes because the tag became `<script type="module">` when
    the chart's arithmetic moved to /static/replay.js. That module is NOT scanned
    here and does not need to be: it receives plain arrays and numbers, never the
    payload, so every payload read this contract polices still happens in the
    page. A read moving into the module would show up as a property read on an
    undeclared binding, which is the same failure this guard already raises.

    HTML COMMENTS ARE STRIPPED FIRST, and that is not tidiness. This split used to
    run on the raw page, so the first literal `<script` won -- and a comment in
    <head> that mentions the inline `<script` in prose is enough to win it. One did,
    while documenting the CSP's script-src exemption, and the helper then returned
    the entire head and body AS the script: `app.css`, `mark.svg` and `replay.js`
    all surfaced as undeclared property reads on bindings called `app`, `mark` and
    `replay`. The contract guard failed for a reason that had nothing to do with the
    contract. A helper this much of the file depends on should not be defeatable by
    a sentence.
    """
    page = re.sub(r"<!--.*?-->", "", page_html(), flags=re.S)
    body = page.split("<script", 1)[1]
    script = body.split(">", 1)[1].split("</script>")[0]
    return _IMPORT.sub("", script)


#: The ES module imports, ALL of them. Dropped from the scanned script rather than
#: stripped by `code_only`, because each quoted path parses as a property read on a
#: binding named after the file (`replay`, `watch`) that exists nowhere -- and
#: stripping ALL string literals broke the tests that legitimately assert on them.
#: It was `count=1` while there was one module, which reported `watch` as an
#: undeclared binding the moment the second one landed.
_IMPORT = re.compile(r"^\s*import\s*\{[^}]*\}\s*from\s*['\"][^'\"]+['\"];?", re.M)

#: Shared with test_frontend, which needs the same stripping over replay.js. The
#: guards below look for `ident.attr`, and a comment mentioning a dotted
#: expression in passing -- "this used to read from history.open" -- is
#: indistinguishable from a real property access.
_code_only = code_only


def test_code_only_strips_comments_and_keeps_code():
    js = """
    /* prose mentioning history.open and pos.bogus_key */
    const a = real.value;
    // a line comment about foo.bar
    const u = "https://example.com/x";
    """
    out = _code_only(js)
    assert "history.open" not in out
    assert "pos.bogus_key" not in out
    assert "foo.bar" not in out, "line comments must be stripped too"
    assert "real.value" in out, "real code must survive"


def test_page_comments_are_balanced():
    """The regex stripper assumes balanced block comments; assert that holds.

    Deliberately reads the raw script: counting markers after stripping them
    would compare 0 to 0 and pass no matter what the file contained.
    """
    js = _js()
    assert js.count("/*") == js.count("*/"), "unbalanced block comments in page.html"


def test_state_is_pure_json(state):
    """No default=str crutch: the payload must serialise on its own, so a
    Decimal or a datetime.date that reaches it fails here."""
    json.dumps(state)


def test_state_has_every_panel(state):
    for key in ("positions", "orders", "history", "statements", "broker_costs", "sync"):
        assert key in state, f"panel data {key!r} missing"


#: Matches `ident.attr` where `ident` is not itself part of a property access,
#: so `S.state.positions` yields only `S.state`.
_PROPERTY_READ = re.compile(r"(?<![\w.$])([A-Za-z_$][\w$]*)\.([a-z_][a-z0-9_]*)\b")

# ------------------------------------------------------------ the contract
#
# The payload contract lives IN THE PAGE: @typedef blocks and a bindings
# table at the top of its script declare every shape the page reads and
# which binding holds which shape. This section PARSES that contract and
# enforces it, so the suite owns no registry of its own. It used to: an
# ~80-entry hand-maintained map here taxed every new template variable with
# a classification edit 500 lines from the code that introduced it -- paid
# four times in one afternoon -- and still drifted (three entries survived
# the render functions that used them). Now declaring a binding is one
# token in page.html, in the same diff as the code, and both a MISSING and
# a STALE declaration are red tests.
#
# The enforcement chain: reads resolve against the typedefs (guard one),
# the typedefs are held to a real payload in both directions (drift test),
# and every binding must be classified with none stale (guard two). The
# contract lives in comments and the reads live in code, which is exactly
# the line _code_only already draws -- the two scanners cannot confuse one
# another's territory.

_TYPEDEF = re.compile(r"/\*\*\s*@typedef\s+\{Object\}\s+(\w+)(.*?)\*/", re.S)
_TYPEDEF_PROP = re.compile(r"@property\s+\{([^}]+)\}\s+(\[)?([a-z_][a-z0-9_]*)")
_BINDING_ROW = re.compile(r"@(payload|local)\s+([^\n]+)")


def _parse_contract(js: str) -> tuple[dict[str, dict[str, bool]], dict[str, str], set[str]]:
    """(shapes, bindings, locals) parsed from RAW script text.

    shapes:   {shape name: {key: is_optional}} -- `[key]` brackets mark keys
              the API sends only sometimes (the sync reply's branch-dependent
              fields); required keys must always be sent.
    bindings: {binding name: shape name} from the @payload rows.
    locals:   names declared page machinery (DOM nodes, builtins, local
              collections) from the @local rows.

    Deliberately parses the raw script, not _code_only's output: the
    contract lives in comments, which is exactly what _code_only strips.
    """
    shapes: dict[str, dict[str, bool]] = {}
    for block in _TYPEDEF.finditer(js):
        name, body = block.group(1), block.group(2)
        shapes[name] = {
            prop.group(3): prop.group(2) == "["
            for prop in _TYPEDEF_PROP.finditer(body)
        }
    bindings: dict[str, str] = {}
    locals_: set[str] = set()
    for row in _BINDING_ROW.finditer(js):
        kind, tokens = row.group(1), row.group(2).split()
        if kind == "local":
            locals_.update(tokens)
        else:
            for token in tokens:
                var, _, shape = token.partition(":")
                bindings[var] = shape
    return shapes, bindings, locals_


def test_contract_parser_is_correct():
    """The parser is new load-bearing code, so it is tested directly rather
    than trusted -- the same policy _code_only gets. A parser that silently
    dropped keys would not make the guards pass vacuously (the both-ways
    drift test would report the dropped keys as undeclared), but it would
    make the failure message point at the wrong culprit."""
    doc = (
        "/** @typedef {Object} Thing -- header prose is ignored\n"
        " * @property {string} name\n"
        " * @property {number|null} maybe -- nullability is prose, presence is law\n"
        " * @property {string} [rare] -- optional: not always sent\n"
        " */\n"
        "/** the tables\n"
        " * @payload t:Thing u:Thing\n"
        " * @local foo bar\n"
        " * @local baz\n"
        " */\n"
    )
    shapes, bindings, locals_ = _parse_contract(doc)
    assert shapes == {"Thing": {"name": False, "maybe": False, "rare": True}}
    assert bindings == {"t": "Thing", "u": "Thing"}
    assert locals_ == {"foo", "bar", "baz"}


#: Shapes with no /api/state sample to check against: two page-side
#: constructs (chart points and Positions-tab buckets are built by the page,
#: not sent by the API) and the replies of the four endpoints that are NOT
#: /api/state. Those four are pinned against their handlers' source instead --
#: see test_endpoint_reply_shapes_match_what_the_page_reads -- because building a
#: real sample would spend an IBKR request, hit a rate-limited feed, or make one
#: HTTP call per watched symbol.
_UNSAMPLED = frozenset({
    "ChartPoint", "Bucket", "SyncResponse",
    # Page-side: the fields `contractChips` reads off a Leg or a Position row,
    # both of which are sampled.
    "Contract",
    # `JField` is page-side, like `Bucket`: the journal form's own field table,
    # never sent by the server. `JournalWrite` is the `/api/journal` reply, off
    # the state payload like every other write reply here. `LinkWrite` is the
    # `/api/links` reply, for the same reason.
    "JField", "JournalWrite", "LinkWrite",
    # The `/api/odte/refresh` reply, off the state payload like the other writes.
    "OdteRefresh",
    # A used exit trigger needs a written review, and the fixture archive has no
    # journal rows. Exercised directly in test_serialize.
    "TriggerTally",
    # The demo account opened the day its only statement starts, so its history
    # plan is rightly empty. Exercised directly in test_sync.
    "HistoryChunk",
    # Off the state payload, like the other replies: `/api/update` answers from
    # GitHub, which the fixture must never reach.
    "UpdateCheck", "UpdateReply",
    "MarketFetch", "WatchWrite", "QuoteReply", "Quote",
    # Reached only through `QuoteReply.ranks`, the `/api/quotes` reply, not the
    # state payload -- so no `/api/state` sample can carry it, exactly like
    # `Quote` and `QuoteReply` above. The branch that added it never saw this:
    # the coherence test skips without the `raw/` archive, which the watchlist
    # worktree lacked, so it first ran here on the real checkout.
    "IvRank",
    # The 0DTE calculator's payload shapes. `OdteBlock.context` is null until a
    # `bars` fetch has landed the S&P and VIX daily closes, and the archive-only
    # fixture has ingested statements but no index bars -- so the nested context
    # never materialises here. Exempt for the same reason as the quote shapes
    # above, and exercised directly against inserted bars in test_serialize.py.
    "OdteContext", "OdteEvent",
    # And its PAGE-SIDE shapes, like `ChartPoint` and `Bucket`: a ladder row, a
    # row's scratch-line marks, a sold level read against the close, and the
    # session's expected move are all built in `static/zdte.js` from two typed
    # numbers, so no `/api/state` sample can carry them. Their keys are pinned by
    # tests/frontend/zdte.test.mjs, which runs the module that produces them.
    "StrikeRow", "ScratchLine", "Scratch", "Move", "SessionEvent",
    # `OdteSession` is server-built but empty for the same reason `OdteContext` is
    # null: scoring needs TWO sessions of index bars and this fixture has none.
    # `RailScore` and `ScoredSession` are page-side, out of `zdte.railScores`, so
    # no `/api/state` sample can carry them either. All three are exercised
    # directly -- the first against inserted bars in test_serialize.py, the other
    # two in tests/frontend/zdte.test.mjs.
    "OdteSession", "RailScore", "ScoredSession",
    # `GET /api/settings/token`. Deliberately off the state payload -- the
    # keyring has been measured at 8.2s with a locked keychain, so presence is
    # fetched by a button rather than on every page load, and no `/api/state`
    # sample can carry it.
    "TokenStatus",
    # `/api/jobs/run`, both verbs. Exempt for the same reason as the rest and one
    # more: its keys are CONDITIONAL on the HTTP status (`jobs` only on 400,
    # `run_id` on 202 and 409, `status` only on the GET), so no single reply
    # carries them all and a sampled one would make four of them look absent.
    # Pinned against the handlers' source below instead.
    "JobReply",
    # `POST /api/settings`: a write's reply, never on `/api/state`, and its keys
    # are conditional too (`message` on a refusal, `collecting` on a saved id).
    "SettingsWrite",
    # `GET /api/pulse`: its own endpoint, pinned against a real reply by
    # `test_the_pulse_moves_only_when_a_run_wrote_something`.
    "Pulse",
})


def _shape_samples(state: dict, widest: dict) -> dict[str, dict]:
    """One real instance of every sampled shape, from the live payload.

    Keyed per SHAPE, not per binding: this map changes when a new payload
    panel is born (rare), where the old registry changed on every new
    template variable (constant). It is the fixture-side anchor of the
    contract -- the thing that stops the typedefs agreeing with themselves.
    """

    def first(rows):
        return rows[0] if rows else None

    # The cost payload under the WIDEST scope. The tab defaults to options only,
    # so a conversion pair, a fee group and a withholding line do not appear in
    # `state["broker_costs"]` -- and sampling only that would leave those shapes
    # unanchored, which silently exempts them from the drift test. Built here from
    # the same serializer rather than added to the payload: the page never asks for
    # two scopes at once, so the payload should not carry two.
    orders = state["orders"]
    history = state["history"]
    replays = list(state["replays"].values())
    # A replay whose contract has strikes -- an empty strikes list would leave
    # the Strike shape unanchored and quietly exempt it from the contract.
    striped = first([r for r in replays if r["strikes"]])
    # Likewise for events: a snapshot-only replay has none, so sampling the
    # first replay would anchor Annotation to nothing and exempt it.
    evented = first([r for r in replays if r["events"]])
    samples = {
        "State": state,
        "Stats": state["stats"],
        # The fixture selects no month, so `stats` spans all time: a single month
        # can hold no decided position and leave the shape null, which would
        # exempt it.
        "StrategyRank": state["stats"]["best_strategy"],
        # Anchors the nested money shape to a real figure, so the Money
        # typedef cannot drift from what the serializer actually sends.
        "Money": state["stats"]["commissions"],
        "Day": first(state["stats"]["days"]),
        "Position": first(state["positions"]),
        "Allocation": state["allocation"],
        "JournalReview": state["journal"]["review"],
        "Tally": state["journal"]["review"]["plan"]["held"],
        "AllocationRow": first(state["allocation"]["rows"]),
        "Portfolio": state["portfolio"],
        "PortfolioDay": first(state["portfolio"]["days"]),
        "PortfolioMonth": first(state["portfolio"]["months"]),
        "PortfolioTotal": state["portfolio"]["total"],
        "Order": first(orders),
        "Install": state["install"],
        "Leg": first(orders[0]["legs"]) if orders else None,
        "LegMoney": first(orders[0]["legs"])["money"] if orders else None,
        "Episode": first(history["closed"] + history["open"]),
        "History": history,
        "Statement": first(state["statements"]),
        # Always present and always four keys, even on a journal with no confirms
        # -- so it anchors properly rather than needing an exemption. The counts
        # being zero is the steady state, not an absent shape.
        "Provisional": state["provisional"],
        # This week, which the fixture's events fall in; next week has the
        # same shape and is read through the same binding.
        "Market": state["market"][0],
        # The strip is always seven days, so [0] is always real. The event list
        # is empty until the calendar has been fetched, which is why the sampler
        # tolerates None here -- but the fixture DOES store events (see the
        # `market` fixture), so in practice this anchors a real row.
        "MarketDay": first(state["market"][0]["week"]),
        "MarketEvent": first(state["market"][0]["events"]),
        # One filter chip. Sampled from `impacts` rather than `countries` because
        # both axes carry the SAME shape, and the impact axis is the one whose
        # order is asserted elsewhere -- so a drift in either is caught here once.
        # Non-empty for the same reason MarketEvent is: the fixture stores events,
        # and a facet list is built from what those events carry.
        "MarketFacet": first(state["market"][0]["impacts"]),
        "Watch": first(state["watchlist"]),
        # A watched symbol that actually HOLDS an option, so WatchOption is
        # anchored to a real row. Sampling the first watch row would anchor it to
        # nothing whenever the first symbol alphabetically happens to be unheld.
        "WatchOption": first([
            option for row in state["watchlist"] for option in row["options"]
        ]),
        # The reader's own writing, anchored to the entry the `state` fixture
        # seeds. Not exempted: every key here is one the modal binds to, and an
        # unsampled shape is a shape the drift guard stops covering.
        "Journal": state["journal"],
        "Trigger": first(state["journal"]["triggers"]),
        "JournalEntry": first(list(state["journal"]["entries"].values())),
        "Scheduler": state["scheduler"],
        "Collection": state["collection"],
        # Sampled from the real payload, and the `scheduler` fixture seeds a
        # job_state row so this anchors something rather than being None on a
        # journal where no job has ever run -- which is every fresh journal, and
        # would quietly exempt the shape.
        "JobRow": first(state["scheduler"]["jobs"]),
        # The nested ledger row. Anchored to a REAL run rather than exempted,
        # because the strip reads four of its keys and an untyped `Object` (what
        # `last_run` was) exempts every one of them -- so a rename in `job_runs`
        # would blank the cells silently. The fixture's job_state row has a
        # matching job_runs row for exactly this.
        "JobRun": first([
            row["last_run"] for row in state["scheduler"]["jobs"] if row["last_run"]
        ]),
        # The DB-backed cost report. Every shape is anchored to a real row rather
        # than exempted, and the default scope is options-only -- so the samples
        # that only exist under a WIDER scope (a conversion pair, a fee group) are
        # taken from an account-wide report built alongside. Sampling only the
        # default would leave four shapes unanchored and quietly exempt from the
        # drift test, which is the failure this map exists to prevent.
        "BrokerCosts": state["broker_costs"],
        "CostSelection": state["broker_costs"]["scope"],
        "CostTotals": state["broker_costs"]["totals"],
        "AutoFx": state["broker_costs"]["totals"]["autofx"],
        "FrictionTotals": state["broker_costs"]["totals"]["friction"],
        # The ledger-carrying money shape, anchored to a figure that HAS a ledger.
        "Charge": state["broker_costs"]["totals"]["attributable"],
        "CategoryCost": first(widest["by_category"]),
        "FxPairCost": first(widest["fx"]),
        "FxLeg": first(widest["fx"])["auto"],
        "FxLegManual": first(widest["fx"])["manual"],
        "FeeGroup": first(widest["fees"]),
        "Withholding": first(widest["withholding"]),
        # The header dateline. Anchored to the real payload rather than exempted,
        # even though it is two keys: the page slices `opened` apart to format a
        # date, so a rename there renders the header's most prominent line wrong
        # rather than merely blank.
        "Logbook": state["logbook"],
        "FxBlock": state["fx"],
        "FxQuote": first(state["fx"]["quotes"]),
        "OdteBlock": state["odte"],
        "Cohort": state["odte"]["cohort"],
        "StrategyGroup": first(state["strategies"]),
        "Lifecycle": first(state["lifecycles"]),
        "Replay": striped,
        "Strike": first(striped["strikes"]) if striped else None,
        "Annotation": first(evented["events"]) if evented else None,
        "Sync": state["sync"],
        "Settings": state["settings"],
    }
    missing = sorted(k for k, v in samples.items() if v is None)
    assert not missing, (
        f"the fixture no longer produces a sample for {missing} -- the drift "
        "test would silently stop covering those shapes, so this fails instead"
    )
    return samples


def test_contract_is_coherent(state, widest_costs):
    """Meta-guard: a typo anywhere in the contract machinery is itself red.

    Every binding must name a declared shape, no name may be both payload
    and local, the sample map may only name declared shapes, and every
    declared shape must either have a sample or an explicit exemption --
    so a new payload shape cannot silently skip the drift test.
    """
    shapes, bindings, locals_ = _parse_contract(_js())
    assert shapes and bindings and locals_, "the page lost its contract blocks"

    unknown = sorted(f"{v}:{s}" for v, s in bindings.items() if s not in shapes)
    assert not unknown, f"bindings bound to undeclared shapes: {unknown}"

    both = sorted(set(bindings) & locals_)
    assert not both, f"declared both @payload and @local: {both}"

    samples = _shape_samples(state, widest_costs)
    assert set(samples) <= set(shapes), (
        f"sample map names undeclared shapes: {sorted(set(samples) - set(shapes))}"
    )
    unanchored = sorted(set(shapes) - set(samples) - _UNSAMPLED)
    assert not unanchored, (
        f"shapes with neither a payload sample nor an exemption: {unanchored} "
        "-- add an extractor to _shape_samples or, for a page-side shape, "
        "an entry in _UNSAMPLED"
    )
    assert not _UNSAMPLED & set(samples), "an exempted shape has a sample after all"


def test_contract_matches_the_payload_both_ways(state, widest_costs):
    """The typedefs in page.html are held to a real payload in BOTH
    directions: a required key the API stopped sending fails (the contract
    cannot rot optimistic), and a key the API sends that the contract omits
    fails (the server cannot outrun its documentation). Optional keys --
    `[bracketed]` in the typedef -- are exempt from the first direction
    only."""
    shapes, _, _ = _parse_contract(_js())
    problems = []
    for name, sample in _shape_samples(state, widest_costs).items():
        declared = shapes[name]
        sent = set(sample)
        required = {key for key, optional in declared.items() if not optional}
        problems += [
            f"{name}.{key}: declared required, not sent -- fix the typedef "
            "or the serializer" for key in sorted(required - sent)
        ]
        problems += [
            f"{name}.{key}: sent but undeclared -- add one @property line "
            "to page.html" for key in sorted(sent - set(declared))
        ]
    assert not problems, "\n".join(problems)


def test_the_stale_server_guard_names_keys_that_exist(state):
    """The runtime guard must check keys the payload really has.

    `STATE_KEYS_REQUIRED` is the page's own list of state keys whose absence
    means the server process predates the markup. A name that stops existing --
    renamed, or dropped from the serializer -- would leave the guard passing
    unconditionally: it would look like protection while checking nothing, which
    is the same silent-no-op failure `test_every_mutant_pattern_still_matches`
    exists for.

    Both directions matter, so this asserts the names are declared in the State
    typedef AND present in a real payload.
    """
    js = _js()
    shapes, _, _ = _parse_contract(js)
    match = re.search(r"const STATE_KEYS_REQUIRED=\[([^\]]*)\]", js)
    assert match, "the stale-server guard's key list is gone"
    keys = re.findall(r"'([a-z_]+)'", match.group(1))
    assert keys, "the guard checks nothing, so it can never fire"
    undeclared = sorted(set(keys) - set(shapes["State"]))
    assert not undeclared, (
        f"the guard watches State.{undeclared}, which the typedef does not "
        "declare"
    )
    absent = sorted(k for k in keys if k not in state)
    assert not absent, (
        f"the guard watches {absent}, absent from a real payload -- the "
        "banner would fire on every load"
    )


def test_the_stale_server_guard_runs_before_anything_renders(state):
    """It must be called where the payload ARRIVES, not from a render path.

    Called from `draw()` it would fire once per redraw and be re-armed by every
    tab click; called after `draw()` the undefined figures would already be on
    screen when the explanation appeared. `load()` right after the assignment to
    `S.state` is the one place it sees each payload exactly once, before a single
    card is built.
    """
    js = _js()
    assign = js.index("S.state=st;")
    check = js.index("staleServerCheck(S.state);")
    drawn = js.index("draw();", assign)
    assert assign < check < drawn, (
        "the guard must run after the payload lands and before the first draw"
    )


def test_a_server_says_when_its_code_changed_under_it(populated, tmp_path,
                                                       monkeypatch):
    """The page is re-read per request but the Python is loaded once, so a process
    left running across a merge served the new page against the old payload, with
    wrong P&L and no warning, for two days. The server compares its code on disk
    against what it imported. A copy stands in for the package, so no real source
    file is touched."""
    module = tmp_path / "stats.py"
    module.write_text("", encoding="utf-8")
    monkeypatch.setattr(web, "_PACKAGE", tmp_path)
    monkeypatch.setattr(web, "_CODE_MTIME", web._code_mtime())

    def restart_needed() -> object:
        return build_state(db_path=populated, archive_dir=RAW_DIR,
                           query_id=None)["restart_needed"]

    assert restart_needed() is False
    later = module.stat().st_mtime + 60
    os.utime(module, (later, later))
    assert restart_needed() is True


def test_the_restart_banner_is_drawn_from_the_payload():
    """The page's own `staleServerCheck`, run under node: quiet on a current
    server, and one 'bad' banner in the reader's words when the server says its
    code changed under it."""
    out = _node_run([
        "const notes=[]; function note(text,kind){notes.push({text,kind});}",
        _page_const("STATE_KEYS_REQUIRED"),
        *_page_fns("staleServerCheck"),
        "const current={stats:{},journal:{}};",
        "staleServerCheck({...current,restart_needed:false});",
        "const quiet=notes.length;",
        "staleServerCheck({...current,restart_needed:true});",
        "console.log(JSON.stringify({quiet,notes}));",
    ])
    assert out["quiet"] == 0, "a current server must draw no banner"
    assert [n["kind"] for n in out["notes"]] == ["bad"]
    assert "Start optjournal" in out["notes"][0]["text"]


@pytest.mark.parametrize(("supervised", "system", "by"), [
    (True, "posix", "launcher"), (True, "nt", "launcher"),
    (False, "posix", "self"), (False, "nt", None),
])
def test_what_restarts_serve_is_the_launcher_or_serve_itself(
        monkeypatch, supervised, system, by):
    """Restart now was refused for any `serve` the Start file's launcher did not
    run, so a journal run from a shell or under launchd could only say "restart
    me". There `serve` replaces itself with the same command, which Windows
    cannot do under a console, so by hand there it still has nothing to do it."""
    from types import SimpleNamespace  # noqa: PLC0415 - local to this test

    monkeypatch.setattr(web, "os", SimpleNamespace(
        name=system, environ={"OPTJOURNAL_SUPERVISED": "1"} if supervised else {}))
    assert web.restart_by() == by


@pytest.mark.parametrize("by", ["launcher", "self", None])
def test_restart_now_is_offered_exactly_where_it_restarts(populated, monkeypatch, by):
    """The page offers Restart now on `restartable`, so it must be true exactly
    where `/api/restart` restarts rather than refuses. `supervised` stays the
    launcher's alone: an update and a journal import need the launcher itself."""
    monkeypatch.delenv("OPTJOURNAL_SUPERVISED", raising=False)
    monkeypatch.setattr(web, "restart_by", lambda: by)
    install = build_state(db_path=populated, archive_dir=RAW_DIR,
                          query_id=None)["install"]
    assert (install["restartable"], install["supervised"]) == (by is not None, False)
    asked = []
    monkeypatch.setattr(web._Handler, "_restart_soon", lambda self: asked.append(1))
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, reply = _post(base, "/api/restart")
    assert (status, reply["kind"], len(asked)) == (
        (202, "restarting", 1) if by else (409, "refused", 0))


def test_the_update_poll_names_the_process_that_answered(populated):
    """A server restarting itself in place is back inside a second, on the same
    version, so the page waiting for it could see nothing change and sat out its
    whole twenty seconds. The poll carries when its process started."""
    import urllib.request  # noqa: PLC0415 - local to this test

    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base, \
            urllib.request.urlopen(f"{base}/api/update", timeout=10) as response:  # noqa: S310
        reply = json.loads(response.read())
    assert reply["started"] == web._STARTED
    assert "current" in reply


def test_restart_now_is_offered_only_by_a_server_that_has_it():
    """The page's own `staleServerCheck` and `bannerPost`, run under node. The
    button is drawn and posts `/api/restart` only when the server sends
    `restartable`. A server without the key predates the endpoint, and so does
    any server the two older-server checks catch, so those stay text alone."""
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "let notes=[], wired=[];",
        "const fetched=[]; let restarts=0;",
        "function note(text,kind){notes.push({text,kind});}",
        "const $=sel=>{",
        "  if(sel!=='#restartgo'||!notes.at(-1).text.includes('id=\"restartgo\"'))",
        "    return null;",
        "  const b={id:'restartgo',textContent:'Restart now',disabled:false,",
        "    classList:{add(){},remove(){}}};",
        "  wired.push(b); return b;};",
        "async function fetch(path,opts){fetched.push([path,opts.method]);",
        "  return {json:async()=>({ok:true,kind:'restarting'})};}",
        "async function awaitRestart(){restarts++;}",
        _page_const("STATE_KEYS_REQUIRED"),
        *_page_fns("staleServerCheck", "bannerPost"),
        "const drawn=state=>{notes=[]; wired=[]; staleServerCheck(state);",
        "  return [notes.map(n=>n.kind).join(),",
        "    notes[0].text.includes('Restart now'), wired.some(b=>b.onclick),",
        "    notes[0].text.includes('Start optjournal')];};",
        "const stale={stats:{},journal:{},restart_needed:true};",
        "const out={",
        "  older:drawn({...stale,install:{supervised:true}}),",
        "  unsupervised:drawn({...stale,install:{supervised:false,restartable:false}}),",
        "  missing_keys:drawn({stats:{},install:{restartable:true}}),",
        "  no_stats:drawn({journal:{},install:{restartable:true}}),",
        "  restartable:drawn({...stale,install:{supervised:true,restartable:true}}),",
        "};",
        "await wired[0]?.onclick?.();",
        "Object.assign(out,{fetched,restarts,last:notes.at(-1)});",
        "console.log(JSON.stringify(out));",
    ])
    for case in ("older", "unsupervised", "missing_keys", "no_stats"):
        assert out[case] == ["bad", False, False, True], case
    # The button is the whole instruction: no "close its window and open the
    # Start file" beside a button that does it.
    assert out["restartable"] == ["bad", True, True, False]
    assert (out["fetched"], out["restarts"]) == ([["/api/restart", "POST"]], 1)
    assert out["last"]["kind"] == "ok"


def test_a_server_too_old_to_send_restart_needed_gets_the_restart_banner():
    """A 0.4.0 process left running under 0.4.1 code sends `stats` and `journal`
    but no `restart_needed`, so it cannot say it is stale, and the Trades tile
    read "undefined" under no banner. The missing key is the signal."""
    out = _node_run([
        "const notes=[]; function note(text,kind){notes.push({text,kind});}",
        _page_const("STATE_KEYS_REQUIRED"),
        *_page_fns("staleServerCheck"),
        "staleServerCheck({stats:{},journal:{}});",
        "console.log(JSON.stringify(notes));",
    ])
    assert [n["kind"] for n in out] == ["bad"], (
        "a server older than the page must be flagged"
    )
    assert "Start optjournal" in out[0]["text"]


def test_every_js_property_read_resolves():
    """Guard one: a read on a payload binding must be a key its declared
    shape carries. Catches a wrong KEY on a known binding -- `o.symbol` when
    the field is really `underlyings`. The typedef consulted here is itself
    held to the real payload by test_contract_matches_the_payload_both_ways,
    so the chain read -> typedef -> payload is closed without this test
    touching a fixture."""
    shapes, bindings, _ = _parse_contract(_js())
    js = _code_only(_js())
    # No suppression list. There used to be one -- 39 DOM, promise and builtin
    # attribute names -- left over from before the contract moved into the page.
    # It suppressed nothing: the `@payload`/`@local` table now decides which
    # bindings are scanned at all, so a DOM node's binding is classified `@local`
    # and never reaches this loop. Keeping it was actively unsafe, because `ok`
    # and `status` are BOTH in that list and real declared payload keys, so a
    # typo on either would have passed silently -- exactly the bug class this
    # test exists to catch.
    missing = []
    for var, shape in bindings.items():
        declared = shapes.get(shape, {})
        for match in re.finditer(rf"(?<![\w.]){re.escape(var)}\.([a-z_][a-z0-9_]*)\b", js):
            attr = match.group(1)
            if attr not in declared:
                missing.append(f"{var}.{attr} (shape {shape})")

    assert not missing, (
        "the page reads keys its contract does not declare, so those cells "
        "render blank rather than failing -- either the read is a typo or "
        f"the typedef in page.html is missing a line: {sorted(set(missing))}"
    )


def test_every_binding_is_classified_and_none_is_stale():
    """Guard two: every binding read in the page must be declared, and every
    declaration must still be read.

    The first direction closes the hole that let a blank Positions panel
    ship: an unregistered binding is invisible to guard one, so a stale
    rename renders blank instead of failing. The second direction is new,
    and earned: when the registry lived in this file, three entries
    (morders, olegs, orders) survived the render functions that used them
    by two rewrites -- nothing noticed, because nothing checked. A table
    that cannot outlive its code stays trustworthy.
    """
    _, bindings, locals_ = _parse_contract(_js())
    used = {m.group(1) for m in _PROPERTY_READ.finditer(_code_only(_js()))}
    declared = set(bindings) | locals_

    unclassified = sorted(used - declared)
    assert not unclassified, (
        f"read in the page but declared nowhere: {unclassified}. Add each to "
        "the tables at the top of page.html's script -- `name:Shape` on a "
        "@payload row if it holds API data, or to a @local row if it is a "
        "DOM node, builtin, or local collection."
    )

    stale = sorted(declared - used)
    assert not stale, (
        f"declared in page.html's tables but no longer read anywhere: {stale}. "
        "Remove the token -- a stale entry is exactly how the old registry "
        "rotted."
    )


def test_stats_panel_keys_present(state):
    """The dashboard's ten stat cards each need a real key."""
    s = state["stats"]
    for key in (
        "total_trades", "orders", "net_pnl", "commissions",
        "wins", "losses", "win_rate", "avg_win", "avg_loss",
        "closes", "open_episodes",
        "green_days", "red_days", "days",
        "net_liq_base", "gain_pct_of_net_liq",
    ):
        assert key in s, f"stats.{key} missing"


def test_net_liq_is_absent_not_zero_without_equity_summaries(tmp_path):
    """No equity_summaries rows -> None, never 0.

    Reporting 0 would render 'Gain % of Net Liq: 0.0%', a wrong answer rather
    than an absent one. Pinned against an empty database on purpose: the real
    archive gained EquitySummaryInBase rows on 2026-08-03, so asserting this
    against ingested statements would pin the archive's contents, not the rule.
    """
    db = tmp_path / "no-nav.db"
    conn = connect(db)
    migrate(conn)
    conn.close()
    state = build_state(db_path=db, archive_dir=RAW_DIR, query_id=None)
    assert state["stats"]["net_liq_base"] is None
    assert state["stats"]["gain_pct_of_net_liq"] is None


def test_net_liq_populates_once_equity_summaries_exist(state):
    """The other half of the rule: rows present -> a dated, positive NAV."""
    if state["stats"]["net_liq_base"] is None:
        pytest.skip("archive carries no EquitySummaryInBase statement")
    assert state["stats"]["net_liq_base"] > 0
    assert state["stats"]["net_liq_date"]


def test_month_range_spans_account_life_and_contains_months(state):
    """`month_range` walks first activity to now; `months` is a subset of it.

    The range is what the calendar chevrons and the dropdown walk. It must be
    contiguous and newest-first, or prev/next would jump or reverse.
    """
    rng, months = state["month_range"], state["months"]
    assert set(months) <= set(rng)
    assert rng == sorted(rng, reverse=True)
    # contiguous: every consecutive pair is exactly one month apart
    for newer, older in zip(rng, rng[1:], strict=False):
        y, m = int(newer[:4]), int(newer[5:7])
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        assert older == f"{y:04d}-{m:02d}", f"gap between {newer} and {older}"


def test_the_browsable_range_survives_a_compact_ibkr_date(conn):
    """A journal whose earliest row is stored compact browses from the right month.

    `trades.trade_date` mixes ISO `2025-01-14 14:30:05` with IBKR's compact
    `20250114`. `month_range` used to slice the raw value to seven characters,
    which turns the compact form into `2025011` -- and that is the trap, because
    it does NOT fail the length check. It parses as month ELEVEN, so an account
    whose first fill was in January silently began browsing in November, and the
    calendar walked ten months the account never lived. Measured on the old
    implementation, which returned `2025-11` as its oldest month.

    Both readings now go through `_day_of`, shared with `logbook_data` so the
    header counts days from the same instant the calendar starts at, and the
    stored form cannot change either answer.
    """
    columns = ["broker", "trade_id", "ib_exec_id", "transaction_id", "account_id",
               "trade_date", "asset_category", "symbol", "quantity", "currency",
               "fx_rate_to_base", "raw", "source_file", "first_seen_at"]
    values = ["IBKR", "t1", "e1", "x1", "U1", "20250114", "OPT", "SPY", 1,
              "USD", 1.0, "{}", "f.xml", "2025-01-14T00:00:00Z"]
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute(
        f"INSERT INTO trades ({','.join(columns)})"  # noqa: S608 - fixed names
        f" VALUES ({','.join('?' * len(columns))})",
        values,
    )
    conn.commit()
    from optjournal.stats import first_activity, month_range

    assert first_activity(conn) == "2025-01-14"
    months = month_range(conn)
    assert months, "a compact earliest date left the account with no months"
    assert months[-1] == "2025-01"


def test_an_estimated_close_is_flagged_on_its_day_its_event_and_its_card(populated):
    """P&L the journal priced from the fills (`pnl_estimated`) read as final on
    the Calendar and on Trades: only the Dashboard's banner said otherwise. The
    day, the event holding the fill and its card now carry the flag, and nothing
    else does."""
    conn = connect(populated)
    fill = conn.execute(
        "SELECT broker, trade_id, trade_date, ib_order_id, conid FROM trades"
        " WHERE asset_category = 'OPT' AND open_close LIKE '%C%'"
        " AND fifo_pnl_realized IS NOT NULL ORDER BY trade_date DESC LIMIT 1").fetchone()
    conn.execute("UPDATE trades SET pnl_estimated = 1 WHERE broker = ? AND trade_id = ?",
                 (fill["broker"], fill["trade_id"]))
    conn.commit()
    conn.close()
    st = build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None)

    day = str(fill["trade_date"]).replace("-", "")
    assert [d["day"].replace("-", "") for d in st["stats"]["days"]
            if d["pnl_estimated"]] == [day]

    def holds(event) -> bool:
        return any(str(o["ib_order_id"]) == str(fill["ib_order_id"])
                   and str(leg["conid"]) == str(fill["conid"])
                   for o in event["orders"] for leg in o["legs"])

    events = [e for lc in st["lifecycles"] for e in lc["events"]]
    assert [holds(e) for e in events if e["pnl_estimated"]] == [True]
    assert [any(map(holds, lc["events"])) for lc in st["lifecycles"]
            if lc["pnl_estimated"]] == [True]


def test_the_estimate_mark_has_a_class_of_its_own():
    """The mark first used `.est`, which already named the Costs headline's
    estimate (`.hero .fig.est`), so its rule turned that whole figure amber with
    a help cursor. The mark's class is now used by the mark alone."""
    js = _code_only(_js())
    mark = re.search(r'const estMark=.*?class="([\w-]+)"', js).group(1)
    assert len(re.findall(rf'[" ]{mark}[" ]', js)) == 1, f"{mark} is used outside the mark"
    rules = [sel.strip() for sel, _body in _css_rules() if re.search(rf"\.{mark}\b", sel)]
    assert rules == [f".{mark}"], rules


def test_a_fill_free_month_is_an_honest_zero_not_all_time(populated):
    """Selecting an in-range month with no option fills must not silently show
    the all-time figures -- that was the 'month selector does nothing' bug."""
    everything = build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    empty = [m for m in everything["month_range"] if m not in everything["months"]]
    if not empty:
        pytest.skip("every month in range has option fills")
    chosen = empty[0]
    st = build_state(
        db_path=populated, archive_dir=RAW_DIR, query_id=None, month=chosen
    )
    assert st["selected_month"] == chosen, "in-range month must be honoured"
    assert st["stats"]["total_trades"] == 0
    assert st["stats"]["net_pnl"]["base"] in (0, 0.0, None)


def test_a_trade_counts_only_in_the_month_it_closed(populated):
    """A round trip opened in one month and closed in the next belongs, as a
    trade and a win or loss, to the close month alone. The open month gets fills
    (activity) and what IBKR booked on them, but no outcome. Verified against a
    real spanning episode rather than asserted in the abstract, with an
    independent recount of the closes as the oracle so other trades in either
    month cannot mask a leak.
    """
    conn = connect(populated)
    try:
        report = build_history(conn, asset_category="OPT")
        booked = {
            row[0]: (row[1], row[2]) for row in conn.execute(
                "SELECT substr(trade_date, 1, 7), SUM(fifo_pnl_realized_base),"
                " SUM(ib_commission_base) FROM trades WHERE asset_category = 'OPT'"
                " GROUP BY 1")
        }
        closes = conn.execute(
            "SELECT substr(trade_date, 1, 7) AS month,"
            " SUM(COALESCE(fifo_pnl_realized_base, 0)) AS base FROM trades"
            " WHERE asset_category = 'OPT' AND open_close LIKE '%C%'"
            " GROUP BY broker, account_id, conid, ib_order_id, trade_date").fetchall()
    finally:
        conn.close()
    spanning = [
        e for e in report.closed
        if e.opened_at and e.closed_at and e.opened_at[:7] != e.closed_at[:7]
    ]
    if not spanning:
        pytest.skip("archive has no closed round trip spanning two months")
    ep = spanning[0]
    open_month, close_month = ep.opened_at[:7], ep.closed_at[:7]

    def closed_in(month: str) -> list[float]:
        return [c["base"] for c in closes if c["month"] == month]

    opened = build_state(
        db_path=populated, archive_dir=RAW_DIR, query_id=None, month=open_month
    )["stats"]
    closed = build_state(
        db_path=populated, archive_dir=RAW_DIR, query_id=None, month=close_month
    )["stats"]

    # The open month has the fills but only the outcomes that closed IN it.
    assert opened["total_trades"] > 0, "the opening fills are that month's activity"
    assert opened["closes"] == len(closed_in(open_month))
    assert (opened["wins"], opened["losses"]) == (
        sum(c > 0 for c in closed_in(open_month)),
        sum(c < 0 for c in closed_in(open_month)))
    # The money is what IBKR booked on each month's own fills: the opening fills'
    # commission in the month that opened it, the buyback's P&L in the month
    # that closed it.
    for stats, month in ((opened, open_month), (closed, close_month)):
        assert (stats["net_pnl"]["base"], stats["commissions"]["base"]) == (
            pytest.approx(booked[month][0]), pytest.approx(booked[month][1])), month

    # The close month carries the outcome, spanning episode included.
    assert closed["closes"] == len(closed_in(close_month)) >= 1


def test_options_commission_reconciles_with_the_fills(populated):
    """Monthly commissions sum to the all-time figure, and that is every option
    fill's commission, still-open positions' opening fills included."""
    conn = connect(populated)
    try:
        billed = conn.execute(
            "SELECT SUM(ib_commission_base) FROM trades WHERE asset_category = 'OPT'"
        ).fetchone()[0]
    finally:
        conn.close()
    everything = build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    monthly_sum = sum(
        build_state(
            db_path=populated, archive_dir=RAW_DIR, query_id=None, month=m
        )["stats"]["commissions"]["base"]
        for m in everything["month_range"]
    )
    assert monthly_sum == pytest.approx(billed)
    assert everything["stats"]["commissions"]["base"] == pytest.approx(billed)


def test_calendar_day_drilldown_is_wired():
    """A day with fills is clickable and toggles a detail panel drawn from the
    strategies payload already in hand -- a redraw, not a refetch."""
    js = _js()
    assert "data-calday=" in js, "day cells with activity carry the target"
    assert "S.calday=S.calday===k?null:k;draw();" in js.replace(" ", "").replace(
        "\n", ""
    ) or "S.calday===k?null:k" in js, "clicking the selected day clears it"
    assert "[data-calday]" in js and "[data-calday-clear]" in js
    assert "function dayDetail" in js
    # The drill-down redraws; only month navigation refetches.
    handler = js.split("[data-calday]")[1].split("forEach")[1][:200]
    assert "load()" not in handler, "day selection must not spend a request"


def test_a_calendar_day_lists_the_legs_booked_on_it(tmp_path):
    """The cells are keyed by IBKR's trade date and the day detail matched the date
    of a leg's first fill, so an evening fill (SPCX: traded 11 Jun 20:25, booked
    12 Jun) and the second day of an order filled over two showed "No leg detail",
    and the header counted legs as fills. The view's trade dates, through the
    page's own `dayDetail`.
    """
    from conftest import add_statement, connect_migrated  # noqa: PLC0415

    from optjournal.serialize import orders_data  # noqa: PLC0415

    conn = connect_migrated(tmp_path / "journal.db")
    add_statement(conn)
    for tid, order, cat, conid, day, at in (
        ("1", "100", "STK", "S1", "2026-06-12", "2026-06-11 20:25:00"),
        ("2", "100", "STK", "S1", "2026-06-12", "2026-06-12 09:31:00"),
        ("3", "200", "STK", "S2", "2026-06-15", "2026-06-15 15:59:00"),
        ("4", "200", "STK", "S2", "2026-06-16", "2026-06-16 09:30:00"),
    ):
        conn.execute(
            "INSERT INTO trades (trade_id, ib_exec_id, transaction_id, ib_order_id,"
            " account_id, trade_date, date_time, asset_category, symbol, conid,"
            " underlying_symbol, open_close, quantity, currency, fx_rate_to_base,"
            " raw, source_file, first_seen_at) VALUES (?,?,?,?,'U1',?,?,?,?,?,"
            " NULL,'O',1,'USD',1.0,'{}','t.xml','now')",
            (tid, tid, tid, order, day, at, cat, conid, conid),
        )
    orders = orders_data(conn, asset_category="STK")
    conn.close()
    legs = {lg["conid"]: lg for o in orders for lg in o["legs"]}
    assert (legs["S1"]["trade_date"], legs["S1"]["last_trade_date"]) == (
        "2026-06-12", "2026-06-12")
    assert (legs["S2"]["trade_date"], legs["S2"]["last_trade_date"]) == (
        "2026-06-15", "2026-06-16")

    out = _node_run([
        f"import {{esc,plural}} from '{_static('format.js')}';",
        "const shortDay=d=>d; function legRow(l){return `<leg ${l.conid}>`;}",
        "const S={calday:null,state:{strategies:"
        + json.dumps([{"label": "x", "orders": orders}]) + "}};",
        "const days=['2026-06-12','2026-06-15','2026-06-16'];",
        *_page_fns("dayDetail"),
        "const by=Object.fromEntries(days.map(d=>[d,{}]));",
        "console.log(JSON.stringify(days.map(d=>{S.calday=d; return dayDetail(by);})));",
    ])
    overnight, first, second = out
    assert "<leg S1>" in overnight and "2026-06-12 · 2 fills" in overnight, overnight
    assert "<leg S2>" in first and "<leg S2>" in second, (first, second)
    assert "<leg S1>" not in first + second


def test_the_month_and_the_running_total_add_up_what_the_days_show():
    """With a EUR base and the USD switch on, each +$100 day read "$100.00" (its
    native, by `moneyOf`) and the Month P/L pill read "$201.25": it summed the
    days' base and restated it at the display rate. The chart's dot tooltip did the
    same. Both through the page's own `calendar` and `chart`, in USD.
    """
    out = _node_run([
        f"import {{esc,money,cls,compact,dayLabel,monthLabel,plural,sumMoney}} "
        f"from '{_static('format.js')}';",
        f"import {{niceTicks}} from '{_static('replay.js')}';",
        "const DISP=()=>'USD', conv=v=>v==null?null:Number(v)*1.0125,",
        "  unconv=v=>v==null?null:Number(v)/1.0125;",
        "const cash=(v,d)=>money(conv(v),DISP(),d);",
        *(_page_stmt(n) for n in ("isNativeCharge", "moneyOf", "amountOf", "EST_WHY",
                                  "estMark")),
        "function scopeNote(){return '';} function infoTip(){return '';}",
        "function dayDetail(){return '';}",
        "const day=d=>({day:d,trades:1,pnl_estimated:false,",
        "  realized:{base:99.3827,native:100,ccy:'USD'}});",
        "const days=[day('2026-09-01'),day('2026-09-02')];",
        "const S={calday:null,state:{stats:{month:'2026-09',days},month_range:['2026-09']}};",
        *_page_fns("calendar", "yTicks", "chart"),
        "const pill=calendar().match(/Month P\\/L <b[^>]*>([^<]*)</)[1];",
        "const tips=[...chart(days).matchAll(/<title>([^<]*)<\\/title>/g)].map(t=>t[1]);",
        "console.log(JSON.stringify({pill,last:tips.at(-1)}));",
    ])
    assert out["pill"] == "$200.00", out
    assert "total $200.00" in out["last"], out


def test_a_drill_down_opens_from_the_keyboard():
    """M31, the handler half (test_rendered checks the tab stops): a calendar day
    and a replay row answered a click and nothing else. They now go through
    `pressable`, as the Market strip's days do, so Enter and Space open them and
    a key pressed inside one does not.
    """
    out = _node_run([
        *_page_fns("pressable"),
        "const el={}; let n=0; pressable(el,()=>n++);",
        "const key=(k,t=el)=>{let held=false;",
        "  el.onkeydown({key:k,target:t,preventDefault(){held=true;}}); return held;};",
        "const r=[key('Enter'),key(' '),key('a'),key('Enter',{})];",
        "el.onclick();",
        "console.log(JSON.stringify({n,r}));",
    ])
    assert out == {"n": 3, "r": [True, True, False, False]}
    js = _code_only(_js())
    for sel in ("[data-calday]", "[data-replay]", "[data-marketday]"):
        binder = js.split(f"querySelectorAll('{sel}')")[1][:80]
        assert "pressable(el," in binder, f"{sel} is not bound for the keyboard"


def test_trades_view_renders_strategy_groups():
    """One card per strategy, member orders visible beneath -- the strangle
    sold as two same-second orders is the case order-grouping cannot show."""
    js = _js()
    assert "S.state.strategies" in js
    assert "g.orders" in js and "g.label" in js and "g.order_ids" in js


def test_trades_view_renders_lifecycles_and_positions_group_by_them():
    """The Trades tab is one card per position lifecycle (open->close is one
    position, not two trades); the Positions tab buckets snapshot rows by the
    open lifecycle that owns their conids."""
    js = _js()
    assert "S.state.lifecycles" in js
    assert "lc.events" in js and "lc.status" in js and "lc.conids" in js


def test_a_lifecycle_spans_open_and_close_and_matches_the_dashboard(populated):
    """The real naked put: opened July, bought back August -- ONE closed
    lifecycle whose P&L equals the episode accounting the Dashboard uses."""
    conn = connect(populated)
    try:
        report = build_history(conn, asset_category="OPT")
    finally:
        conn.close()
    spanning = [e for e in report.closed
                if e.opened_at and e.closed_at
                and e.opened_at[:7] != e.closed_at[:7]]
    if not spanning:
        pytest.skip("archive has no closed round trip spanning two months")
    st = build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    candidates = []
    for episode in spanning:
        owners = [
            lifecycle
            for lifecycle in st["lifecycles"]
            if str(episode.conid) in lifecycle["conids"]
        ]
        if len(owners) == 1 and len(owners[0]["conids"]) == 1:
            candidates.append((episode, owners[0]))
    if not candidates:
        pytest.skip("fixture has no single-contract lifecycle spanning two months")
    ep, lc = candidates[0]
    owning = [lc]
    assert len(owning) == 1, "exactly one lifecycle owns the contract"
    assert lc["status"] == "closed"
    assert len(lc["events"]) >= 2, "the open and the close are both present"
    assert lc["opened_at"][:10] == ep.opened_at[:10]
    assert lc["closed_at"][:10] == ep.closed_at[:10]
    assert lc["realized_pnl"]["base"] == pytest.approx(ep.realized_pnl_base)
    # Every card keeps the Dashboard's rule, open ones too: each carries what
    # IBKR booked on its fills, a partial close included, so the cards add up to
    # the all-time Net P&L.
    assert any(x["status"] == "open" and x["realized_pnl"] for x in st["lifecycles"]), (
        "precondition: an open card has booked P&L")
    assert sum(x["realized_pnl"]["base"] for x in st["lifecycles"]
               if x["realized_pnl"]) == pytest.approx(st["stats"]["net_pnl"]["base"])


def test_dashboard_headline_counts_closes_for_options():
    """'Total Trades' as a fill count let a month claim trades whose outcome
    belonged to a later month -- open in July, close in August, and July's card
    said '3 trades' while its P&L, wins and losses all correctly read zero. For
    options the headline is CLOSES, the same population the P&L, wins, losses and
    averages measure. Fills survive in the sub-note, named as what they are."""
    js = _js()
    assert "statCard('Closes', s.closes," in js, (
        "the headline names its unit, which is the money's: net P&L is "
        "attributed by it"
    )
    assert "plural(s.total_trades,'fill')}, ${plural(s.orders,'order')}" in js, (
        "fills stay visible as activity")
    # The fill-count headline remains only as the non-options branch.
    assert js.count("statCard('Total Trades', s.total_trades,") == 1


def test_fx_quotes_offer_only_option_trade_currencies(populated):
    """The toggle restates an options journal; SEK/KRW from stock positions are
    rate-quotable but not information. Codes must be a subset of currencies
    that appear on OPT trades."""
    conn = connect(populated)
    opt_codes = {
        str(r["currency"]).upper()
        for r in conn.execute(
            "SELECT DISTINCT currency FROM trades WHERE asset_category='OPT'"
        )
    }
    snapshot_codes = {
        str(r["currency"]).upper()
        for r in conn.execute("SELECT DISTINCT currency FROM position_snapshots")
    }
    conn.close()
    state = build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    offered = {q["code"] for q in state["fx"]["quotes"]}
    assert offered <= opt_codes, f"non-option currencies offered: {offered - opt_codes}"
    if snapshot_codes - opt_codes - {state["fx"]["base"]}:
        # The restriction is only proven when there was something to exclude.
        assert offered < snapshot_codes


def test_month_filter_narrows_the_payload(populated):
    from optjournal.db import connect
    from optjournal.stats import available_months

    conn = connect(populated)
    months = available_months(conn)
    conn.close()
    if not months:
        pytest.skip("no months with trades")

    scoped = build_state(
        db_path=populated, archive_dir=RAW_DIR, query_id=None, month=months[0]
    )
    assert scoped["selected_month"] == months[0]
    for day in scoped["stats"]["days"]:
        assert day["day"].startswith(months[0])


def test_the_year_scorecard_is_the_selected_months_whole_year(populated):
    """The Dashboard's year scorecard is the selected month's year, and only it.

    It counts every day the month does, so the two agree on the month they share;
    under All time there is no year to score.
    """
    from optjournal.db import connect
    from optjournal.stats import available_months

    conn = connect(populated)
    months = available_months(conn)
    conn.close()
    if not months:
        pytest.skip("no months with trades")

    state = build_state(
        db_path=populated, archive_dir=RAW_DIR, query_id=None, month=months[0]
    )
    year = state["year"]
    assert year["month"] == months[0][:4]
    days = [d["day"] for d in year["days"]]
    assert days and all(day.startswith(months[0][:4]) for day in days)
    assert set(d["day"] for d in state["stats"]["days"]) <= set(days)
    assert year["closes"] >= state["stats"]["closes"]
    assert build_state(db_path=populated, archive_dir=RAW_DIR,
                       query_id=None)["year"] is None


def test_a_month_outside_the_account_life_falls_back_to_all_time(populated):
    """A hand-edited `#month=1999-01` must not render a calendar of nothing.

    Distinct from `test_a_fill_free_month_is_an_honest_zero`: a month INSIDE the
    account's life with no fills is selectable and shows zeros, while one outside
    it heals to all-time. Both directions of `month_range` matter, which is why
    each has a test.
    """
    state = build_state(
        db_path=populated, archive_dir=RAW_DIR, query_id=None, month="1999-01"
    )
    assert state["selected_month"] is None
    assert state["stats"]["month"] == "ALL"


def test_sync_response_shape_matches_what_the_page_reads():
    """Pin the /api/sync contract, which has no fixture to check against.

    Reads BOTH functions on the path, because the reply is assembled by two: the
    success keys come from `sync_journal` (the one sync path, shared with
    `optjournal sync` and the `sync` job) and the refusal shapes from `_do_sync`
    and `_sync_refusal`, which exist precisely to turn its typed exceptions into
    an HTTP body. Reading only the endpoint stopped covering the success keys the
    moment they moved (caught here), which is the whole reason all are named.
    """
    import inspect

    from optjournal.web import (  # noqa: PLC0415 - private by design
        _do_sync,
        _sync_refusal,
        sync_journal,
    )
    endpoint = inspect.getsource(_do_sync) + inspect.getsource(_sync_refusal)
    src = inspect.getsource(sync_journal) + endpoint
    for key in ("new_trades", "new_cash", "reused_archive", "warnings", "kind", "ok"):
        assert f'"{key}"' in src, f"/api/sync no longer returns {key!r}"
    # The refusal shapes are the endpoint's own, and the page renders a countdown
    # off `retry_after_s` as a number.
    for key in ("cooldown", "retry_after_s", "config"):
        assert f'"{key}"' in endpoint, (
            f"/api/sync no longer distinguishes {key!r}, so the page cannot tell a "
            "cooldown from a real failure"
        )


def test_endpoint_reply_shapes_match_what_the_page_reads():
    """The same pin, for the endpoints that are not /api/state.

    These have no payload sample for a reason rather than by neglect: refreshing
    the calendar hits a feed that answers 429, and a quote costs one HTTP request
    per watched symbol. So the keys are checked against the handlers' SOURCE,
    which is what `_UNSAMPLED` trades away the fixture for.

    Crude, and it catches the failure that matters: a handler renaming a key while
    the page keeps reading the old one renders a blank toast rather than raising,
    because JavaScript reading a missing property yields undefined. That is the
    exact defect this whole contract exists for.
    """
    import inspect

    from optjournal.web import _Handler  # noqa: PLC0415 - private by design

    expected = {
        _Handler._market_fetch: ("ok", "kind", "fetched", "stored", "message"),
        _Handler._watchlist_write: ("ok", "kind", "action", "symbol", "changed",
                                    "message"),
        _Handler._quotes: ("ok", "quotes", "failed", "asked_at",
                           # one Quote entry, read per row in the watchlist. `name`
                           # rides here rather than on /api/state because it is
                           # already inside the reply this request pays for, so it
                           # costs no second per-symbol call
                           "price", "at", "previous_close", "currency", "name"),
        # Both verbs of /api/jobs/run. Its keys are conditional on the status --
        # `jobs` only on 400, `run_id` on 202 and 409 -- so a sampled reply would
        # make four of them look absent, which is why it is source-pinned.
        _Handler._job_run: ("ok", "kind", "message", "jobs", "run_id", "job"),
        _Handler._job_status: ("ok", "kind", "message"),
        # Both verbs of /api/settings/token, which answer in ONE shape on purpose:
        # a save's reply is a token status, so the page assigns it exactly where
        # the check button's answer goes. Pinning both against the same key list is
        # what stops one of them drifting out of that arrangement.
        _Handler._token_status: ("ok", "kind", "present", "account", "message"),
        _Handler._token_write: ("ok", "kind", "present", "account", "message"),
    }
    for handler, keys in expected.items():
        src = inspect.getsource(handler)
        for key in keys:
            assert f'"{key}"' in src, (
                f"{handler.__name__} no longer returns {key!r}, which the page "
                f"reads -- the cell or toast would render blank"
            )


def test_page_loads_no_external_resources():
    """Offline by construction, and the CSP header assumes it.

    "No external resources" has always meant NOTHING OFF-ORIGIN rather than
    nothing linked -- the favicon `<link>` predates the stylesheet and passes this
    unchanged. Same-origin `/static/` assets are exactly what the CSP's
    `default-src 'self'` permits.
    """
    page = page_html()
    assert not re.search(r'(src|href)="https?://', page)
    assert "cdn." not in page
    # Every local reference must be root-relative, so the page cannot depend on
    # which URL it was loaded from.
    for ref in re.findall(r'(?:src|href)="([^"]+)"', page):
        assert ref.startswith("/"), f"{ref} is not a root-relative local path"


@pytest.mark.parametrize("ref", ["/static/app.css", "/static/mark.svg"])
def test_every_asset_the_page_links_is_actually_servable(ref):
    """A `<link>` the server will not serve renders an unstyled page, silently.

    Nothing covered `/static/` before this: the CSS lived inline, the favicon was
    the only asset, and `STATIC_TYPES` is an ALLOWLIST -- so an extension missing
    from it 404s rather than being guessed. Extracting the stylesheet made that a
    live hazard, because `nosniff` means a wrong or absent Content-Type has the
    browser drop the file rather than sniff it, and the page then loads with no
    rules at all while every Python test still passes.

    Checks three things that can each break independently: the page references it,
    the file exists on disk, and its extension is one the handler will answer for.
    """
    from optjournal.web import STATIC_TYPES  # noqa: PLC0415 - local to this test

    assert ref in page_html(), f"the page no longer links {ref}"
    asset = ROOT / "src" / "optjournal" / ref.removeprefix("/")
    assert asset.is_file(), f"{ref} is linked but not on disk"
    assert asset.suffix in STATIC_TYPES, (
        f"{asset.suffix} is not in STATIC_TYPES, so /static/ will 404 it"
    )


def test_the_stylesheet_is_served_and_its_rules_reach_the_page():
    """End to end through a real server, because the Python half cannot see this.

    Every layout assertion in this file reads `static/app.css` off disk. That
    proves the RULES are right and says nothing about whether the browser ever
    receives them -- a missing STATIC_TYPES entry, a typo'd href or a stray
    `<style>` left behind would all leave those tests green.

    Verified in a real browser when the extraction shipped: 222 rules in the
    CSSOM, zero `<style>` tags, and computed styles applied (body background
    rgb(10, 8, 6), card radius 14px). This is the automated half of that.
    """
    import urllib.request  # noqa: PLC0415 - local to this test

    with web.serve_ephemeral(db_path=DEFAULT_DEMO_DB, archive_dir=DEFAULT_DEMO_DIR) as base:
        with urllib.request.urlopen(f"{base}/static/app.css", timeout=10) as resp:  # noqa: S310
            assert resp.status == 200
            assert resp.headers["Content-Type"].startswith("text/css"), (
                "a wrong Content-Type plus nosniff means the browser drops it"
            )
            body = resp.read().decode()

    assert ".card{" in body.replace(" ", ""), "the served file is not the stylesheet"
    assert "<style>" not in page_html(), "a stylesheet was left embedded in the page"


def test_the_companion_window_is_served_as_a_document_of_its_own():
    """`window.open('/companion')` has to answer with markup, not with a 404 JSON.

    The one route the page opens in a SECOND window, so nothing about it is
    exercised by loading the dashboard: a missing branch in `do_GET` would leave
    the 0DTE tab's Broker Companion button opening a window containing
    `{"error": "not found"}`, and every other test in this file green.

    Checked over a real server rather than by reading `do_GET`, because the failure
    is the response -- its status, its type, and that the body is the companion and
    not the page.
    """
    import urllib.request  # noqa: PLC0415 - local to this test

    with web.serve_ephemeral(db_path=DEFAULT_DEMO_DB, archive_dir=DEFAULT_DEMO_DIR) as base:
        with urllib.request.urlopen(f"{base}/companion", timeout=10) as resp:  # noqa: S310
            assert resp.status == 200
            assert resp.headers["Content-Type"].startswith("text/html")
            body = resp.read().decode()

    assert "Broker Companion" in body
    assert "/static/zdte.js" in body, "it must share the calculator's arithmetic"
    # `fetch(` rather than a path, because the prose in this document names
    # /api/state to explain why it does NOT ask for it.
    assert "fetch(" not in body, (
        "the companion takes its three numbers from its own hash; a payload fetch "
        "here would put a brokerage account behind a 330px window that needs none"
    )


def test_no_element_carries_two_class_attributes():
    """HTML keeps the FIRST `class` and silently drops the rest.

    Written because I did exactly this while converting the 20 `style="..."`
    attributes to classes: an element that already had `class="v mono ${...}"`
    gained a second `class="big"`, so the 22px headline figure quietly rendered at
    the inherited size. The suite passed, the page looked almost right, and only a
    computed-style check in a browser found it.

    The failure mode is the dangerous kind -- no error, no warning, just a rule
    that never applies. One regex is cheaper than noticing by eye.
    """
    duplicates = [
        tag.group(0).replace("\n", " ")[:90]
        for tag in re.finditer(r"<[a-zA-Z][^>]*>", page_html(), re.S)
        if tag.group(0).count("class=") > 1
    ]
    assert not duplicates, (
        f"these elements declare `class` twice, so all but the first are ignored: "
        f"{duplicates}"
    )


def test_styling_lives_in_the_stylesheet_not_in_the_markup():
    """No `style="..."` attributes, so every rule is somewhere a test can read it.

    The layout assertions in this file reach CSS through `_css()`, which reads
    `static/app.css`. An inline attribute is invisible to them -- and four real
    layout defects have already shipped in CSS that nothing looked at, which is why
    that section exists at all.

    All 20 attributes were converted. Four were DEAD: `.stats` is `display:flex`
    (app.css), so `grid-template-columns` on it never did anything -- confirmed in a
    browser, `INERT: true` on the computed value. Those were deleted rather than
    translated, including the one dynamic declaration
    (`repeat(${jrows.length},1fr)`), which means nothing here needs an escape
    hatch for a computed value today. If one is ever genuinely needed, add it with
    a comment saying why and this test will need an allowlist -- deliberately not
    pre-built, because an unused exemption invites use.
    """
    attrs = [a for markup in _dressed() for a in re.findall(r'style="([^"]*)"', markup)]
    assert not attrs, (
        f"styling belongs in static/app.css, where the layout tests can see it: "
        f"{attrs}"
    )


#: Words of visible prose one `.note` or `.sub` may carry. A BUDGET, not a style
#: rule: the page is at 32 and the cap is what stops the next explanation being
#: written where it is cheap rather than where it belongs.
PROSE_BUDGET = 40


def test_no_caption_carries_more_prose_than_a_reader_will_read():
    """897 WORDS OF STANDING PROSE, across nine tabs, on every single load.

    Measured in a browser before this was cut, and it is what "the app does not feel
    polished" turned out to mean. The dashboard alone carried 280 — including one
    98-word note, one of 80, and a caption that opened with "Amounts in EUR, the
    account base currency" on a page where every figure already shows a €.

    The cause was mechanical, not editorial. The `i` affordance existed but had no
    helper, so it was written out by hand at four sites; adding a paragraph to a
    `.sub` was one line and adding it to a tip was six. Prose went where it was
    cheap. `infoTip()` closed that gap, and this budget is what keeps it closed —
    without it the next explanation goes back into the caption for the same reason.

    The split the cull applied, which is the rule this enforces the edge of:

    - A fact the reader can SEE stays visible. Two counts that disagree has to be
      named or the figures look wrong.
    - Reference — why they disagree, what a column counts, how a figure is modelled
      — goes behind an `i`. Wanted once, and nobody re-reads it on the ninth visit.
    - A caption that says the same thing on every load says nothing. `ccyNote`
      returns '' in the base case now for exactly that reason.

    Conditional notices are exempt from the spirit but not the letter: an empty state
    or a warning that appears only when something is true is information, and several
    sit in the 20-40 range legitimately. The cap is set above them and below the
    paragraphs, which is where a budget belongs.

    Counted on the TEMPLATE, so it holds for data this demo journal cannot produce —
    the 97-word replay legend rendered only with a replay expanded and was invisible
    to the browser sweep that found the others.
    """
    code = re.sub(r"/\*.*?\*/", "", _js(), flags=re.S)
    over = []
    for found in re.finditer(r'class="(?:note|sub)[^"]*">(.*?)</div>', code, flags=re.S):
        body = found.group(1)
        # An `i`'s contents are not visible prose -- that is the whole point of it.
        body = re.sub(r"\$\{infoTip\(.*?\)\}", "", body, flags=re.S)
        # An interpolation renders as one figure or short phrase, not as prose.
        body = re.sub(r"\$\{.*?\}", " X ", body, flags=re.S)
        text = " ".join(re.sub(r"<[^>]+>", " ", body).split())
        # A table's own header markup matches this shape; it is not a caption.
        if "</th>" in body or "</tr>" in body:
            continue
        if len(text.split()) > PROSE_BUDGET:
            over.append(f"{len(text.split())}w: {text[:90]}")
    assert not over, (
        f"these captions are over the {PROSE_BUDGET}-word budget:\n  "
        + "\n  ".join(over)
        + "\n\nMove the reference half behind `infoTip(...)` and leave the fact the "
        "reader needs on sight. If it is genuinely all needed on sight, raise "
        "PROSE_BUDGET deliberately and say why here."
    )


def test_the_csp_exempts_inline_script_only_and_nothing_needs_more():
    """`'unsafe-inline'` IS THE WHOLE POLICY'S WEAK POINT, so it is scoped and pinned.

    It used to sit on `default-src`, where one token licensed inline script AND
    inline style -- and inline style is the easiest thing for an injected broker
    string to reach and the hardest to spot. Nothing in this project needs it:
    `test_styling_lives_in_the_stylesheet_not_in_the_markup` above forbids
    `style="..."`, `app.css` is an external stylesheet, and there are no `.style.x =`
    assignments in the page. So the exemption now names `script-src` alone and style
    falls back to a strict `default-src 'self'`.

    This test and that one hold the property jointly: the strict `style-src` is only
    safe while nothing has quietly started setting styles from JavaScript, which the
    regex below is what checks. No CSP test existed before, so the header had drifted
    from the two comments describing it -- both quoted `default-src 'self'` and
    omitted the exemption entirely.
    """
    header = (ROOT / "src" / "optjournal" / "web.py").read_text()
    policy = re.search(
        r'"Content-Security-Policy",\s*\n?\s*"([^"]*)"', header
    ) or re.search(r'"Content-Security-Policy",\s*"([^"]*)"', header)
    assert policy, "no Content-Security-Policy header is being sent at all"
    value = policy.group(1)

    assert "default-src 'self'" in value, "the same-origin default is gone"
    assert "script-src 'self' 'unsafe-inline'" in value, (
        f"the inline-script exemption is not scoped to script-src: {value!r}. The "
        f"page's one inline <script> needs it; inline STYLE must not get it too."
    )
    # The directive the exemption must never reappear on.
    default = value.split(";")[0]
    assert "unsafe-inline" not in default, (
        f"`'unsafe-inline'` is back on default-src ({default!r}), which silently "
        f"re-licenses every inline style attribute an injected value could carry"
    )
    assert "unsafe-eval" not in value, "unsafe-eval is never needed here"

    # What makes the strict style-src safe, checked directly rather than assumed.
    js = _code_only(_js())
    styled = re.findall(r"\.style\.[A-Za-z]", js)
    assert not styled, (
        f"the page sets styles from JavaScript ({sorted(set(styled))}), which the "
        f"strict style-src now blocks. Move it to a class, or the policy has to "
        f"loosen again."
    )


# --------------------------------------------------------------------------
# The class contract: the page and the stylesheet name the same things.
#
# Extracting the CSS into its own file bought reachability -- the layout tests
# can read every rule -- and cost co-location. A class and its rules now live in
# two files that nothing checks against each other, which is the same shape as
# the payload contract below, and the same shape as the defect that prompted
# this: `.stats` was `display:grid` with four inline `grid-template-columns`
# overrides, commit 01b34ff changed it to `display:flex` and left the overrides
# behind, and they were inert from that moment with the whole suite green.
#
# Two directions, both strict. Measured before writing them: 168 classes in
# app.css, 148 literal in page.html, exactly ONE used-but-undefined (`tbl`, on
# the watchlist table, since deleted) and ZERO unreachable rules. Neither
# direction needs an allowlist today, so neither has one.
# --------------------------------------------------------------------------


def _css_classes() -> set[str]:
    """Every class named by a selector in the stylesheet, comments stripped.

    Comments matter: app.css explains its own layout decisions, and prose about
    `.stats` would otherwise read as a definition of it.

    SELECTORS ONLY, which is what the name always claimed and the regex did not
    do: it scanned the whole file, declaration values included, and so read
    `url(/static/fonts/Geist-Variable.woff2)` as defining a class `.woff2`. No
    value had ever held a dot followed by a letter until the stylesheet gained a
    font file, so the gap was invisible until then. `_css_rules` already splits
    selector from body, so this reads the one half a class can live in.
    """
    return set(re.findall(r"\.([A-Za-z][A-Za-z0-9_-]*)",
                          " ".join(sel for sel, _ in _css_rules())))


def _dressed() -> list[str]:
    """Every document `app.css` styles.

    TWO of them since the 0DTE calculator shipped: the page, and the Broker
    Companion window it opens. Both directions of the class contract below run
    over this list rather than over the page alone -- the companion reuses the
    calculator's own classes, so checking only the page would report a live rule
    as dead the moment a class was used by the smaller document only.
    """
    return [page_html(), companion_html()]


def _literal_page_classes() -> set[str]:
    """Class tokens the documents state outright, with `${...}` blanked out.

    Blanked rather than parsed: an interpolation is a JS expression whose value
    this cannot know, so a token that only ever arrives through one is checked by
    the other direction instead. What is left is every class written down as
    text, which is where a typo lands.
    """
    tokens: set[str] = set()
    for markup in _dressed():
        for attr in re.finditer(r'class="([^"]*)"', markup):
            plain = re.sub(r"\$\{[^{}]*\}", " ", attr.group(1))
            tokens |= set(plain.split())
    return tokens


def test_every_class_the_page_writes_down_has_rules():
    """A class with no rules is a silent no-op, and one had already shipped.

    `<table class="tbl">` on the watchlist carried a class app.css never defined
    -- zero `.tbl` rules -- and rendered acceptably only because the bare `table`
    rule covers it. Nothing noticed for a week. The class is deleted now; this
    stops the next one.

    Not merely a typo check. It is what makes a RENAME safe: change a selector in
    app.css and this names every element still asking for the old one, which is
    precisely the step commit 01b34ff skipped.
    """
    orphans = sorted(_literal_page_classes() - _css_classes())
    assert not orphans, (
        f"the page asks for these classes and static/app.css defines none of them, "
        f"so they style nothing: {orphans}"
    )


def test_every_rule_in_the_stylesheet_is_reachable_from_the_page():
    """The other direction, so deleting an element cannot leave rules behind.

    Dead rules are not merely clutter: they are what a reader trusts when
    deciding what a class does, and they hide the fact that the element is gone.

    Reachability, not literal use -- roughly a fifth of the classes are assembled
    in JS (`'sm '+cls(x)`, `classList.add('busy')`, `${shown?' open':''}`), so a
    literal-only check would fail on 21 rules that are all live. Whole-word match
    anywhere in the page is the weakest rule that admits those, and it is
    deliberately weak: it proves the NAME is written somewhere, not that the code
    path runs. It still caught what it needed to -- with word boundaries off,
    `.g`/`.lo`/`.hi` matched inside `logo` and `hidden` and the check was
    vacuous.
    """
    markup = "\n".join(_dressed())
    unreachable = sorted(
        cls for cls in _css_classes()
        if not re.search(rf"(?<![A-Za-z0-9_-]){re.escape(cls)}(?![A-Za-z0-9_-])", markup)
    )
    assert not unreachable, (
        f"static/app.css defines these and neither document names them, so they "
        f"are dead: {unreachable}"
    )


def _css_rules() -> list[tuple[str, str]]:
    """(selector, body) for every rule, comments stripped, at-rules flattened.

    `@media(...){.stats{...}}` yields the inner rule, which is what wants
    checking -- a responsive override is exactly where a stale property hides.
    """
    return re.findall(r"([^{}]+)\{([^{}]*)\}",
                      re.sub(r"/\*.*?\*/", "", _css(), flags=re.S))


def test_no_rule_sets_a_layout_property_its_display_mode_cannot_use():
    """THE mechanism behind the dead-CSS finding, checked directly.

    `grid-template-columns` on a `display:flex` box is not an error, not a
    warning, and not visible: the property parses, sits in the CSSOM, and does
    nothing. That is how commit 01b34ff shipped four inert declarations -- it
    changed `.stats` from `display:grid;grid-template-columns:repeat(5,1fr)` to
    `display:flex;flex-wrap:wrap;--sw:18%` and left four inline
    `grid-template-columns` overrides pointing at a box that had stopped being a
    grid. The suite was green, the page looked right, and the overrides were dead
    from that commit until a browser check found them a day later.

    Ablated by re-creating that exact rule (`.stats.s4{grid-template-columns:
    repeat(4,1fr)}` beside the flex `.stats`): this reports it, and names `flex`
    as the mode the element actually has.

    Deliberately narrow. Only properties with NO meaning outside their mode are
    listed -- `gap`, `align-items` and `justify-content` work in both and are
    absent on purpose. A selector's display mode may be set by any rule sharing
    one of its classes, because that is how `.filters` and `.leg.ctx`
    legitimately set grid properties: their base rules declare `display:grid` in
    this same file, which is the co-location the inline overrides lacked.

    CONTAINER properties only. `grid-area`, `grid-column` and `grid-row` were in
    this list and had to come out, because they are grid ITEM properties: they are
    set on the CHILDREN of a grid, whose own `display` is irrelevant and is
    usually `block`. Listing them made the check demand `display:grid` on the
    wrong element -- it flagged `.brandhead`, `.tabs`, `.hdr-actions` and
    `.stat.lead`, every one of them a correct child of a correct grid, while
    `.brand` and `.stats` declared the grid a line or two above. A rule that
    reports four false positives is a rule that gets deleted, so the honest fix is
    for it to check only what it can actually know from one selector.

    The item-property case is not unchecked, it is checked by arithmetic instead:
    `test_the_scoreboard_is_a_grid_whose_columns_every_tile_count_divides` reads
    the real column counts and tile counts, which is the thing that can actually
    go wrong with a grid item.
    """
    grid_only = ("grid-template-columns", "grid-template-rows", "grid-template-areas",
                 "grid-auto-flow")
    flex_only = ("flex-wrap", "flex-direction", "flex-basis", "flex-grow", "flex-shrink")

    def classes(sel: str) -> set[str]:
        return set(re.findall(r"\.([A-Za-z][A-Za-z0-9_-]*)", sel))

    rules = _css_rules()
    modes: dict[str, set[frozenset[str]]] = {"grid": set(), "flex": set()}
    for sel, body in rules:
        found = re.search(r"display:\s*([a-z-]+)", body)
        if not found:
            continue
        for mode in modes:
            if mode in found.group(1):
                modes[mode] |= {frozenset(classes(s)) for s in sel.split(",")}

    def has_mode(sel: str, mode: str) -> bool:
        want = classes(sel)
        # An element or id selector carries no class to match on; not checked.
        return not want or any(want & set(m) for m in modes[mode])

    orphans = []
    for sel, body in rules:
        for one in (s.strip() for s in sel.split(",")):
            for mode, props in (("grid", grid_only), ("flex", flex_only)):
                used = [p for p in props if re.search(rf"(?<![-a-z]){p}\s*:", body)]
                if used and not has_mode(one, mode):
                    actual = next(
                        (m for m in modes if m != mode and has_mode(one, m)), "neither"
                    )
                    orphans.append(f"{one} sets {used} but is {actual}, not {mode}")

    assert not orphans, (
        "these declarations are inert -- the property means nothing in the display "
        f"mode the element actually has: {orphans}"
    )


def test_page_escapes_interpolated_values():
    """Statement filenames and symbols come from IBKR, so they are untrusted.

    Checks the invariant rather than a literal spelling: every template
    interpolation mentioning one of these fields must route through esc().
    An earlier version looked for the exact string `esc(l.symbol)` and broke
    on `esc(l.underlying_symbol||'')`, which is correct code.
    """
    js = _code_only(_js())
    formatter = (
        ROOT / "src" / "optjournal" / "static" / "format.js"
    ).read_text(encoding="utf-8")
    assert "export const esc" in formatter, "no escaping helper defined"

    untrusted = ("pos.symbol", "stm.file", "l.underlying_symbol", "l.expiry",
                 "o.underlyings", "o.ib_order_id")
    unescaped = []
    for expr in re.finditer(r"\$\{([^{}]*)\}", js):
        body = expr.group(1)
        for field in untrusted:
            if field in body and "esc(" not in body:
                unescaped.append(f"${{{body.strip()[:60]}}}")
    assert not unescaped, f"untrusted values interpolated without esc(): {unescaped}"


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.10", "example.com"])
def test_serve_refuses_non_loopback(host, tmp_path, monkeypatch):
    """The page has no auth and exposes an entire account. Loopback or nothing.

    FAILS FAST, and that is the whole design of this test rather than a detail. If
    the guard is ever removed, `serve` gets past the raise and BINDS, and a test
    that expected an exception instead serves forever: it does not fail, it hangs.
    A hanging sentinel is worse than a missing one, because the suite reports
    nothing rather than something -- the mutation survey called this exact guard
    `UNCAUGHT` for that reason, so the one test standing between an unauthenticated
    brokerage dashboard and a public interface read as untested.

    So the bind is made impossible instead of merely cheap: `socket.socket` is
    replaced for the duration, and reaching it is itself the failure. `port=0` is
    kept as the second layer -- if some future path binds without going through
    this name, the OS picks an ephemeral port rather than 8765, the port a
    developer is about to use. (Found the honest way: a leftover pytest from a
    survey was still holding 8765 a day later.) `mutate` now reports a killed
    suite as `hung` rather than as a measured zero, which is the third layer.
    """
    def _refuse(*a, **k):
        raise AssertionError(
            "serve() tried to open a socket for a non-loopback host: the guard "
            "did not refuse, so this would have bound a public interface"
        )

    monkeypatch.setattr(socket, "socket", _refuse)
    with pytest.raises(ValueError, match="Loopback only"):
        serve(db_path=tmp_path / "x.db", archive_dir=tmp_path, host=host, port=0)


# --- cross-origin writes --------------------------------------------------


@pytest.mark.parametrize("origin", [
    "https://evil.example",
    "http://evil.example:8765",
    # A prefix comparison would pass this. The hostname is `127.0.0.1.evil.com`,
    # which resolves to whatever that domain's owner wants.
    "http://127.0.0.1.evil.com",
    "http://localhost.evil.com",
    "null",                       # a sandboxed iframe or a file:// page
    # THE PORT. These were the hole in the first version of the guard, which
    # compared only the hostname -- see the docstring below.
    "http://127.0.0.1:8799",
    "http://localhost:8799",
    "http://127.0.0.1",           # port 80: a different origin from 8765
    # L26: OTHER LOOPBACK ADDRESSES on the same port. This server binds IPv4
    # 127.0.0.1, so a page from `[::1]:8765` or `127.0.0.2:8765` was served by a
    # different process that bound the same port number there.
    "http://[::1]:8765",
    "http://127.0.0.2:8765",
    "https://127.0.0.1:8765",     # this server speaks http only
])
def test_a_cross_origin_post_is_refused(origin):
    """Binding loopback stops the network, not your own browser.

    The journal has no authentication, and its POST endpoint SPENDS AN IBKR
    REQUEST against a lockout budget. So any page open in a tab could push you
    toward a lockout while the journal is running. Not theorised: a POST carrying
    `Origin: https://evil.example` ran a real sync against the live server and
    moved `last_fetch`, which is how this was found.

    THE PORT CASES ARE THE INTERESTING ONES, and they exist because the first
    version of this guard let them through. It checked that the origin's hostname
    was loopback, which sounds right and is not: an attacker page served on
    `http://127.0.0.1:8799` POSTed to the journal on another port and got past it,
    demonstrated in a real browser. Anything able to serve one file locally -- a
    dev server, `python -m http.server` in a downloads folder, another tool's UI
    -- could then spend the request budget. Two ports are two origins, which is
    what the browser's own same-origin rule says, and the reasoning that skipped
    the port is exactly the reasoning a reviewer would nod along with.

    Parametrised over every shape a plausible-but-wrong implementation would
    accept, rather than one hostile origin: `127.0.0.1.evil.com` defeats a prefix
    test, and `127.0.0.1:8799` defeats a hostname-only test.
    """
    assert not _origin_is_same(origin, host="127.0.0.1", port=8765), (
        f"{origin} may not write to this journal"
    )


@pytest.mark.parametrize("origin", [
    "http://127.0.0.1:8765",
    # The SAME server under the name a reader may type instead. A browser sends
    # whichever was typed, so equality against the bound host alone would refuse
    # the page its own journal served.
    "http://localhost:8765",
    "HTTP://LOCALHOST:8765",
    None,        # curl, the CLI: not a browser, so not the threat model
])
def test_the_pages_own_origin_may_write(origin):
    """The other direction, and the reason `None` is allowed.

    A guard that refuses the page's own POSTs would break the Sync button, which
    is worse than useless -- it would be a security fix that removes a feature and
    teaches you to disable it. Verified in a real browser before relying on it: a
    same-origin `fetch(..., {method:'POST'})` sends `Origin: http://127.0.0.1:<port>`
    and `Sec-Fetch-Site: same-origin`, so a MISSING Origin means the caller is not
    a browser at all. Confirmed end to end afterwards: the real page's Sync POST
    returned 400 (no query id configured), not 403, so it passed the guard.
    """
    assert _origin_is_same(origin, host="127.0.0.1", port=8765)


def test_a_journal_bound_elsewhere_on_loopback_accepts_its_own_origin():
    """`serve --host 127.0.0.2` serves pages whose origin is that address."""
    assert _origin_is_same("http://127.0.0.2:8765", host="127.0.0.2", port=8765)
    assert not _origin_is_same("http://127.0.0.1:8765", host="127.0.0.2", port=8765)


# --- the Host header (DNS rebinding) ----------------------------------------


@pytest.mark.parametrize("host", [
    "127.0.0.1:8765", "localhost:8765", "LOCALHOST:8765", "[::1]:8765",
])
def test_a_request_naming_this_server_is_served(host):
    assert _host_is_self(host, host="127.0.0.1", port=8765)


@pytest.mark.parametrize("host", [
    # DNS REBINDING: a name the attacker controls, re-pointed at 127.0.0.1 after
    # the page loaded. Same origin to the browser, so it reads every reply.
    "attacker.example:8765",
    "127.0.0.1.evil.com:8765",
    "localhost.evil.com:8765",
    "127.0.0.1:8799",
    "127.0.0.1",                  # port 80
    "evil@127.0.0.1:8765",
    "",
    None,
])
def test_a_request_naming_another_host_is_refused(host):
    """H5: the Origin guard covered POSTs, and nothing covered the Host, so a
    rebinding page read /api/state (the whole account) with a plain GET."""
    assert not _host_is_self(host, host="127.0.0.1", port=8765)


def test_a_journal_bound_elsewhere_on_loopback_answers_to_that_address():
    """`serve --host 127.0.0.2` is reached as 127.0.0.2, so that name is served."""
    assert _host_is_self("127.0.0.2:8765", host="127.0.0.2", port=8765)


def _raw(base: str, request: bytes) -> tuple[int, dict]:
    """Send one hand-written request, so the Host header is ours to choose."""
    import urllib.parse  # noqa: PLC0415 - local to this helper

    parts = urllib.parse.urlsplit(base)
    with socket.create_connection((parts.hostname, parts.port), timeout=10) as sock:
        sock.sendall(request)
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    return int(head.split()[1]), json.loads(body)


def test_a_rebinding_page_can_neither_read_nor_write(tmp_path):
    """H5 end to end: the Host is checked before any route, GET or POST."""
    db = tmp_path / "j.db"
    before = web.prefs.read()
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
        for request in (
            b"GET /api/state HTTP/1.1\r\nHost: attacker.example:8765\r\n"
            b"Connection: close\r\n\r\n",
            b"GET / HTTP/1.1\r\nHost: attacker.example\r\nConnection: close\r\n\r\n",
            b"POST /api/settings HTTP/1.1\r\nHost: attacker.example\r\n"
            b"Content-Type: application/json\r\nContent-Length: 22\r\n"
            b"Connection: close\r\n\r\n{\"query_id\":\"9999999\"}",
        ):
            status, reply = _raw(base, request)
            assert (status, reply["kind"]) == (403, "host"), request
        # The client every other test uses sends `Host: 127.0.0.1:<port>`.
        status, _state = _get(base, "/api/state")
    assert status == 200
    assert web.prefs.read() == before, "a refused POST was stored"


def test_the_origin_guard_runs_before_every_route_so_new_endpoints_inherit_it():
    """Ordering, asserted over the source: the check precedes EVERY route match.

    If the guard sat inside one branch, the next write endpoint would ship
    unguarded unless someone remembered -- and the person adding an endpoint is
    thinking about the feature, not about a page in another tab. Cheap to get
    right once; invisible when got wrong.

    Checks against the FIRST path comparison rather than against `/api/sync`
    specifically. The original version pinned `/api/sync`, and two endpoints were
    then added that route BEFORE it -- so the assertion still passed while proving
    nothing about them. A guard test that only covers the oldest route is the
    shape of test that rots silently as the file grows.
    """
    body = code_only(
        (ROOT / "src" / "optjournal" / "web.py").read_text(encoding="utf-8")
    )
    post = body[body.index("def do_POST"):]
    guard = post.index("_same_origin")
    routes = [m.start() for m in re.finditer(r'path (?:==|!=) "', post)]
    assert routes, "do_POST no longer compares a path; this test needs rewriting"
    assert guard < min(routes), (
        "the Origin check must come before the FIRST path comparison in do_POST, "
        "so every write endpoint -- including ones added later -- is covered by "
        "default rather than by remembering"
    )


def _post(base: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    """A POST through a real server, so the routing and guard are exercised."""
    import urllib.error  # noqa: PLC0415 - local to this helper
    import urllib.request  # noqa: PLC0415

    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        f"{base}{path}", method="POST", data=data,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


@pytest.mark.parametrize(("body", "kind"), [
    ({"symbol": "../etc/passwd"}, "symbol"),
    ({"symbol": ""}, "symbol"),
    ({"symbol": "A" * 25}, "symbol"),
    ({"symbol": "SPY DROP TABLE"}, "symbol"),
    ({"symbol": "SPY", "action": "drop"}, "action"),
    ({}, "symbol"),
    # The typed earnings date, refused by its own `kind` so the page can point at
    # the field rather than at the row. A format check only -- this journal cannot
    # know whether a company reports that day -- but the format is checked in both
    # halves: the SPELLING, because `date.fromisoformat` accepts `20260827` and
    # `2026-W35-1` on this interpreter and a column showing two spellings of one
    # date is a column nobody can sort, and the CALENDAR, because a countdown to
    # 2026-13-45 would be arithmetic over a day that does not exist.
    ({"symbol": "SPY", "earnings_on": "27/08/2026"}, "date"),
    ({"symbol": "SPY", "earnings_on": "2026-13-45"}, "date"),
    ({"symbol": "SPY", "earnings_on": "20260827"}, "date"),
    ({"symbol": "SPY", "earnings_on": "next thursday"}, "date"),
    # A price alert is a level above zero, or empty to clear it.
    ({"symbol": "SPY", "alert_above": "abc"}, "alert"),
    ({"symbol": "SPY", "alert_below": "-5"}, "alert"),
    ({"symbol": "SPY", "alert_above": "0"}, "alert"),
    ({"symbol": "SPY", "alert_above": "nan"}, "alert"),
    ({"symbol": "SPY", "alert_above": "inf"}, "alert"),
])
def test_the_watchlist_endpoint_refuses_a_bad_request(populated, body, kind):
    """A user-input table reached over HTTP, so the input is not trusted.

    `watchlist` is the only table in this journal written from typed input rather
    than from a broker statement, and now it is written from a browser. The pattern
    accepts letters, digits, dot and dash -- enough for BRK.B and a foreign
    listing, and not enough for a path, a space-separated injection or a quote.

    Deliberately NOT validated against a ticker universe: this journal has no such
    list, and inventing one would reject a legitimate listing. A symbol that does
    not exist stores a row with no bars, which the tab renders as a dash.
    """
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, payload = _post(base, "/api/watchlist", body)
    assert status == 400
    assert payload["kind"] == kind
    assert payload["ok"] is False


def test_the_watchlist_endpoint_round_trips_a_symbol(populated):
    """Add, re-add, remove, remove again -- through the real server.

    Four assertions in one test because they are one behaviour: the SEQUENCE is
    what matters. Re-adding must not blank a note (COALESCE, matching
    `optjournal watch`), and removing what is absent must report `changed: 0`
    rather than claiming a removal, so the page can say "was not on the list"
    instead of "stopped watching" something it never watched.
    """
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        # Lower case in, upper case stored: the page shows what the DB holds.
        status, added = _post(base, "/api/watchlist",
                              {"symbol": "amd", "note": "a note"})
        assert (status, added["symbol"], added["action"]) == (200, "AMD", "add")

        _, again = _post(base, "/api/watchlist", {"symbol": "AMD"})
        assert again["ok"] is True

        _, removed = _post(base, "/api/watchlist",
                           {"symbol": "AMD", "action": "remove"})
        assert removed["changed"] == 1

        _, absent = _post(base, "/api/watchlist",
                          {"symbol": "AMD", "action": "remove"})
        assert absent["changed"] == 0, (
            "removing an absent symbol must report 0 rather than claiming a "
            "removal, or the page reports one that did not happen"
        )

    conn = connect(populated)
    note = conn.execute(
        "SELECT note FROM watchlist WHERE symbol = 'AMD'").fetchone()
    conn.close()
    assert note is None, "the row should be gone"


def test_a_re_add_keeps_the_existing_note(populated):
    """COALESCE, asserted: a note is typed by hand and has no other source."""
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _post(base, "/api/watchlist", {"symbol": "AMD", "note": "keep me"})
        _post(base, "/api/watchlist", {"symbol": "AMD"})
        conn = connect(populated)
        note = conn.execute(
            "SELECT note FROM watchlist WHERE symbol = 'AMD'").fetchone()["note"]
        conn.close()
    assert note == "keep me", "a bare re-add blanked the note"


def _watch_row(db: Path, symbol: str = "AMD") -> dict:
    """The stored row for one watched symbol, as a plain dict."""
    conn = connect(db)
    try:
        row = conn.execute(
            "SELECT note, earnings_on FROM watchlist WHERE symbol = ?", (symbol,)
        ).fetchone()
    finally:
        conn.close()
    return {} if row is None else dict(row)


def test_a_typed_field_is_written_when_present_and_left_alone_when_absent(tmp_path):
    """Key-present semantics, in the SEQUENCE that made them necessary.

    Three requests that all look like "add AMD" and mean three different things:

    * `note` and `earnings_on` PRESENT -- write both.
    * both ABSENT (the add form's own body) -- leave both alone. This is the
      documented behaviour of a bare re-add, and it has to key off PRESENCE rather
      than emptiness, which is the whole reason the request shape decides.
    * `note` present and EMPTY -- write NULL. That was impossible before: the
      endpoint mapped "" to None and the upsert's `COALESCE(excluded.note, note)`
      read None as "keep the old value", so a note could be set and never cleared
      while the reply said `ok`.

    Over a SCRATCH journal rather than the `populated` fixture, deliberately: this
    rule needs no statement, and `populated` skips wherever the archive is absent
    (a fresh clone, a worktree, every `optjournal mutate` clone) -- which is exactly
    where a silent write regression would go unmeasured. The sibling assertion on
    `populated` stays as it is; this one runs everywhere.
    """
    db = tmp_path / "j.db"
    with open_journal(db):
        pass  # migrate a journal into existence; the endpoint needs no rows
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        _, added = _post(base, "/api/watchlist", {
            "symbol": "amd", "note": "a note", "earnings_on": "2026-08-27"})
        assert added["symbol"] == "AMD"
        assert _watch_row(db) == {"note": "a note", "earnings_on": "2026-08-27"}

        # The add form sends neither key, so neither is touched.
        _post(base, "/api/watchlist", {"symbol": "AMD"})
        assert _watch_row(db) == {"note": "a note", "earnings_on": "2026-08-27"}, (
            "a bare re-add blanked a typed field: absence must mean 'leave alone'"
        )

        _, cleared = _post(base, "/api/watchlist", {"symbol": "AMD", "note": ""})
        assert cleared["ok"] is True
        assert _watch_row(db)["note"] is None, (
            "an explicit empty note must clear it -- the endpoint answered ok and "
            "kept the old value, which is the hole this closes"
        )
        assert _watch_row(db)["earnings_on"] == "2026-08-27", (
            "clearing one field rewrote another the request never mentioned"
        )

        # And the date clears the same way, since the reader can un-record one.
        _post(base, "/api/watchlist", {"symbol": "AMD", "earnings_on": "   "})
        assert _watch_row(db)["earnings_on"] is None, (
            "whitespace is not a date: a field emptied in a text box has to clear "
            "rather than store spaces the reader cannot see or delete"
        )


def test_a_refused_date_writes_nothing_at_all(tmp_path):
    """A 400 leaves the row as it was, including the fields that WERE valid.

    One request is one edit. Writing the acceptable half of a refused body would
    leave the reader looking at a row that half-took, with an error message about
    the other half -- and no way to tell which half landed.
    """
    db = tmp_path / "j.db"
    with open_journal(db):
        pass
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        _post(base, "/api/watchlist", {"symbol": "AMD", "note": "keep me"})
        status, payload = _post(base, "/api/watchlist", {
            "symbol": "AMD", "note": "and this", "earnings_on": "27/08/2026"})
    assert (status, payload["kind"]) == (400, "date")
    assert _watch_row(db) == {"note": "keep me", "earnings_on": None}


def _alerts(db: Path, symbol: str = "AMD") -> tuple:
    """The stored alert levels and their SQLite storage classes."""
    conn = connect(db)
    try:
        return tuple(conn.execute(
            "SELECT alert_above, typeof(alert_above), alert_below,"
            " typeof(alert_below) FROM watchlist WHERE symbol = ?", (symbol,)
        ).fetchone())
    finally:
        conn.close()


@pytest.mark.parametrize("typed", ["1_000", "١٢٣", "１２３", "8٠0"])
def test_an_alert_level_is_refused_unless_it_is_ascii(tmp_path, typed):
    """L29: `float()` reads "1_000" and other scripts' digits, SQLite does not, so
    the level was stored as TEXT and the alert could never fire."""
    db = tmp_path / "j.db"
    with open_journal(db):
        pass
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        status, reply = _post(base, "/api/watchlist",
                              {"symbol": "AMD", "alert_above": typed})
    assert (status, reply["kind"]) == (400, "alert")
    assert _watch_row(db) == {}, "a refused level was stored anyway"


def test_an_alert_level_is_stored_as_a_number(tmp_path):
    """L29: what is stored is the parsed level, never the typed text."""
    db = tmp_path / "j.db"
    with open_journal(db):
        pass
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        status, _ = _post(base, "/api/watchlist",
                          {"symbol": "AMD", "alert_above": "1e3", "alert_below": "650.5"})
    assert status == 200
    assert _alerts(db) == (1000.0, "real", 650.5, "real")


@pytest.mark.parametrize(("first", "second"), [
    # Both sides in one request.
    ({}, {"alert_above": "100", "alert_below": "900"}),
    ({}, {"alert_above": "500", "alert_below": "500"}),
    # One side against the level already stored for the other.
    ({"alert_below": "900"}, {"alert_above": "100"}),
    ({"alert_above": "100"}, {"alert_below": "900"}),
])
def test_an_inverted_alert_pair_is_refused(tmp_path, first, second):
    """L30: above 100 and below 900 is crossed at every price, so the bell would
    ring forever. The pair is judged with whatever the other side already
    holds, because the page saves one row's two boxes together but a request
    may carry only one."""
    db = tmp_path / "j.db"
    with open_journal(db):
        pass
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        if first:
            assert _post(base, "/api/watchlist", {"symbol": "AMD", **first})[0] == 200
        before = _alerts(db) if first else None
        status, reply = _post(base, "/api/watchlist", {"symbol": "AMD", **second})
    assert (status, reply["kind"]) == (400, "alert")
    assert (_alerts(db) if first else _watch_row(db)) == (before if first else {})


def test_clearing_one_alert_side_is_never_refused_as_inverted(tmp_path):
    """The other direction: an empty box clears its side whatever the other
    holds, so an old inverted pair can always be undone."""
    db = tmp_path / "j.db"
    with open_journal(db):
        pass
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        _post(base, "/api/watchlist",
              {"symbol": "AMD", "alert_above": "900", "alert_below": "100"})
        status, _ = _post(base, "/api/watchlist", {"symbol": "AMD", "alert_above": ""})
    assert status == 200
    assert _alerts(db) == (None, "null", 100.0, "real")


def test_an_oversized_body_is_refused_rather_than_read(populated):
    """`rfile.read` on a client-chosen Content-Length is an unbounded allocation.

    No framework here does this for us, so the cap is explicit. 8KB is four orders
    of magnitude more than any body this server accepts.
    """
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, payload = _post(base, "/api/watchlist",
                                {"symbol": "SPY", "note": "x" * 9000})
    # The body is dropped, so the request looks empty and fails the symbol check.
    assert status == 400
    assert payload["kind"] == "symbol"


def test_a_render_preserves_what_the_user_was_typing():
    """The page re-renders by replacing innerHTML, which destroys live inputs.

    Verified in a real browser before the fix: typing `AAP` into the watchlist's
    add field and then triggering any redraw discarded the text, the focus AND the
    cursor position. The trigger is not exotic -- `loadQuotes()` calls `draw()` on
    its own when the tab opens, so a quote landing mid-keystroke ate the input.

    Asserted over the source because the behaviour is DOM-dependent: `node --test`
    cannot reach it (that is why replay.js is kept free of `document`), and the
    project has no browser test runner. So this pins the three things that make the
    fix work, and the browser check is recorded in the commit rather than automated:

    * the capture happens BEFORE innerHTML is replaced,
    * the restore happens AFTER,
    * and the helpers are generic over `#body input` rather than hard-coding
      `#wadd`, so the next input inherits the fix instead of rediscovering the bug.
    """
    js = code_only(_js())
    drawn = _fn("draw")
    capture = drawn.index("preserveInputs()")
    render = drawn.index("$('#body').innerHTML=")
    restore = drawn.index("restoreInputs(")
    assert capture < render < restore, (
        "the input capture must straddle the innerHTML replacement, or typing is "
        "lost on every redraw"
    )
    helper = js[js.index("function preserveInputs"):]
    assert "#body input" in helper, (
        "preserveInputs must scan every input, not one known id -- a fix that only "
        "covers #wadd leaves the next field broken"
    )
    assert "selectionStart" in helper and "setSelectionRange" in helper, (
        "the CURSOR has to survive too: restoring the value but not the caret "
        "jumps the cursor to the start mid-word"
    )


def test_a_redraw_hands_focus_back_to_the_control_that_had_it():
    """M32: every redraw replaced the pressed button, and focus fell to <body> --
    Enter on a cost chip, a sort header or the month stepper left a keyboard reader
    at the top of the page. `preserveInputs` only carried a text field.

    Pinned over the source for that test's reason (no DOM under node); checked in a
    browser on the rail, sub-view, cost chip, market day, sort header, watchlist
    row, month stepper, 0DTE toggles and journal button. The key is
    taken before ANY region is rewritten (the rail goes first) and answered after
    the body is written; an aria-label outranks the data attributes because the
    stepper's `data-month` moves with every step while its label does not.
    """
    draw = _fn("draw")
    assert draw.index("focusKey()") < draw.index("renderRail()"), (
        "the focus key has to be read before the first region is rewritten")
    assert draw.index("restoreFocus(") > draw.index("$('#body').innerHTML=html"), (
        "focus can only be handed back once the new markup exists")
    key = _fn("focusKey")
    assert key.index("aria-label") < key.index("data-"), (
        "a data value can move under a control; its label is the stabler name")
    assert "isConnected" in _fn("restoreFocus"), (
        "a control draw() did not rewrite never lost focus and must be left alone")
    assert re.search(r'<div id="msg" role="status" aria-live="polite">', page_html()), (
        "the message banner is not announced")


def _bind_replay(resume: bool, key: str = "lc:a") -> dict:
    """The page's own `bindReplayControls` on a panel parked at bar 3 of 10.

    `key` is the replay the panel shows, so the harness can also report which key
    the frame loop recorded itself against (`RPKEY`).
    """
    js = _code_only(_js())
    consts = [_page_const("REPLAY_SECONDS")] if "const REPLAY_SECONDS=" in js else []
    return _node_run([
        f"import {{barsPerMs, nextStop}} from '{_static('replay.js')}';",
        "let RGEO={points:Array.from({length:10},(_,i)=>[i,1]),events:[]}, RTIMER=null;",
        # A resume carries on from where the loop stood, which for this panel is
        # the bar it is parked at.
        "let RPKEY=null, RPOS=3;",
        f"const S={{replay:{json.dumps(key)}}};",
        "let frames=0; const requestAnimationFrame=()=>++frames;",
        "const cancelAnimationFrame=()=>{};",
        "const scrub={value:'3',max:'9'}, play={textContent:'▶ play'};",
        "const box={'#rscrub':scrub,'#rspeed':{value:'1'},'#rstops':{checked:true},",
        "  '#rloop':{checked:false}};",
        "const $=sel=>box[sel]||null;",
        "const document={querySelector:()=>play,querySelectorAll:()=>[]};",
        "function replaySeek(){} function replayFocus(){}",
        *consts, *_page_fns("replayStop", "bindReplayControls"),
        f"bindReplayControls({json.dumps(resume)});",
        "console.log(JSON.stringify({playing:RTIMER!==null,label:play.textContent,",
        "  at:scrub.value,key:RPKEY}));",
    ])


def _resume_decision(playing_for: str, opened: str) -> bool:
    """draw()'s own two lines: a loop is running for `playing_for` and the render
    about to happen is for `opened`. True means the new panel carries on playing.
    """
    draw = _fn("draw")
    capture = re.search(r"^\s*const replaying=.*?;$", draw, re.M)
    decide = re.search(r"bindReplayControls\(([^;]*)\);", draw)
    assert capture and decide, "draw() no longer decides whether to resume playback"
    return _node_run([
        f"const S={{replay:{json.dumps(opened)}}};",
        f"let RPKEY={json.dumps(playing_for)}, RTIMER=1;",
        capture.group(0),
        f"console.log(JSON.stringify({decide.group(1)}));",
    ])


def test_a_redraw_during_playback_keeps_the_replay_playing():
    """L49: a redraw while a replay played (a theme toggle, a late update banner)
    stopped it, since draw() must kill the frame loop before replacing the panel
    it drives. It still does, and now tells the new panel to carry on; the bar
    the scrubber held comes back through `preserveInputs`, which now also carries
    a checkbox's `checked`, so "stop on events" no longer comes back ticked.
    """
    started = _bind_replay(resume=True)
    assert started == {"playing": True, "label": "❚❚ pause", "at": "3", "key": "lc:a"}
    assert _bind_replay(resume=False)["playing"] is False, "a parked replay started"
    draw = _fn("draw")
    assert draw.index("RTIMER!==null?RPKEY:null") < draw.index("replayStop()"), (
        "whether it was playing has to be read before the loop is stopped")
    assert "bindReplayControls(replaying!==null&&replaying===S.replay)" in draw
    assert "el.checked=was.checked" in _fn("restoreInputs")


def _replay_resume(start: int, bars: int, stops: list[int], stop_on: bool,
                   interrupt: str) -> dict:
    """Play the page's real `bindReplayControls` on a clock, interrupt it, run on.

    The clock is a hand-driven `requestAnimationFrame`. Playback starts at `start`
    and runs until the scrubber READS the bar just short of where it halts (the
    stop, or the last bar), with the drawing still behind it; then either draw()'s
    own resume lines run (a redraw) or the speed changes, and playback carries on
    to wherever it halts. Reports where it halted, the card it raised, and the
    lowest bar drawn after the interruption.
    """
    draw = _fn("draw")
    capture = re.search(r"^\s*const replaying=.*?;$", draw, re.M)
    decide = re.search(r"bindReplayControls\(([^;]*)\);", draw)
    assert capture and decide, "draw() no longer decides whether to resume playback"
    js = _code_only(_js())
    consts = [_page_const("REPLAY_SECONDS")] if "const REPLAY_SECONDS=" in js else []
    target = stops[-1] if stop_on else bars - 1
    return _node_run([
        f"import {{barsPerMs, nextStop, indexOfTs}} from '{_static('replay.js')}';",
        f"let RGEO={{points:Array.from({{length:{bars}}},(_,i)=>[i*3600,1]),",
        f"  events:{json.dumps([{'ts': s * 3600} for s in stops])}}}, RTIMER=null;",
        "let RPKEY=null, RPOS=null;",
        "const S={replay:'lc:a'};",
        # A real cancel: the stopped loop's queued frame must not run again.
        "let queue=new Map(), ids=0, now=0;",
        "const requestAnimationFrame=cb=>{queue.set(++ids,cb);return ids;};",
        "const cancelAnimationFrame=h=>{queue.delete(h);};",
        "const frame=dt=>{now+=dt;const q=[...queue.values()];queue.clear();",
        "  q.forEach(cb=>cb(now));};",
        f"const scrub={{value:'{start}',max:'{bars - 1}'}}, play={{textContent:'▶ play'}};",
        "const speed={value:'1'};",
        f"const box={{'#rscrub':scrub,'#rspeed':speed,'#rstops':{{checked:{json.dumps(stop_on)}}},",
        "  '#rloop':{checked:false}};",
        "const $=sel=>box[sel]||null;",
        "const document={querySelector:()=>play,querySelectorAll:()=>[]};",
        "let drawn=[], card=null;",
        "function replaySeek(i){drawn.push(i);} function replayFocus(e){card=e;}",
        *consts, *_page_fns("replayStop", "bindReplayControls"),
        "bindReplayControls(false); play.onclick(); frame(0);",
        # Run until the scrubber reads the bar playback will halt on, while the
        # drawing is still short of it: the half bar the rounding covers.
        f"while(!(scrub.value==='{target}'&&drawn[drawn.length-1]<{target})) frame(10);",
        "const before=drawn[drawn.length-1]; drawn=[];",
        {"redraw": capture.group(0) + " replayStop(); bindReplayControls("
                   + decide.group(1) + ");",
         "speed": "speed.value='2'; speed.onchange();"}[interrupt],
        "for(let i=0;i<20000&&RTIMER!==null;i++) frame(10);",
        "console.log(JSON.stringify({before,halted:scrub.value,playing:RTIMER!==null,",
        "  card:card?card.ts/3600:null,lowest:Math.min(...drawn)}));",
    ])


@pytest.mark.parametrize("interrupt", ["redraw", "speed"])
def test_playback_resumes_from_where_it_stood_not_from_the_rounded_scrubber(interrupt):
    """A redraw during playback (the theme chip, the currency toggle, a load()
    landing, the update probe's answer) and a speed change both carry playback on,
    and both resumed from the SCRUBBER, which holds the nearest bar: up to half a
    bar ahead of the drawing. Reproduced in a browser on the real-journal copy, an
    18-bar replay with stops at 3 and 9: interrupted while the scrubber read 9, it
    ran to 17 and the "Short call close" card never showed (it halts at 9 when left
    alone); on a 9-bar replay with stops off, interrupted while the scrubber read
    the last bar, it jumped back to bar 0, because "play at the end" restarts.
    Playback now resumes from its own unrounded position.
    """
    stop = _replay_resume(start=4, bars=18, stops=[3, 9], stop_on=True,
                          interrupt=interrupt)
    assert 8.5 <= stop["before"] < 9
    assert (stop["halted"], stop["playing"], stop["card"]) == ("9", False, 9), (
        f"playback ran past the stop it had not reached yet: {stop}")
    end = _replay_resume(start=2, bars=9, stops=[], stop_on=False, interrupt=interrupt)
    assert (end["halted"], end["playing"]) == ("8", False)
    assert end["lowest"] >= end["before"], (
        f"playback went back to bar {end['lowest']} instead of finishing: {end}")


def test_a_second_replay_opened_over_a_playing_one_opens_paused():
    """L50: pressing play on one replay and then opening another started the SECOND
    one playing, from the first one's bar. The `[data-replay]` handler writes the new
    key into `S.replay` before it redraws, so draw() comparing "was playing" against
    `S.replay` was comparing the new key with itself and always found them equal.

    Playback now records the key it was started FOR, which is the question draw()
    was trying to ask, and the scrubber names the replay it belongs to so
    `restoreInputs` refuses to carry a bar index into a different trade. Driven in
    headless Chromium on the demo journal both ways round.
    """
    assert _resume_decision(playing_for="lc:a", opened="lc:a") is True, (
        "a redraw of the replay that is playing must carry on")
    assert _resume_decision(playing_for="lc:a", opened="lc:b") is False, (
        "opening a second replay while one plays must leave the new one paused")
    assert _resume_decision(playing_for="lc:a", opened="") is False, (
        "closing the panel that was playing must not resume anything")
    chart = _fn("replayChart")
    assert 'id="rscrub" data-subject="${esc(S.replay||\'\')}"' in chart, (
        "the scrubber does not name its replay, so the bar index of the one that "
        "was playing is restored onto the one just opened")


def test_nothing_this_server_sends_is_cacheable():
    """A cached page is a stale page, and a cached payload is a stale account.

    The page is read from disk per request precisely so an edit takes effect, and
    the payload is a live brokerage position list. Neither may be reused.

    Sent because the ABSENCE bit: with no cache headers at all, a browser may keep
    the old page indefinitely. That happened while fixing the input bug -- the
    server was serving corrected JS to a tab still running the previous copy, and
    the fix appeared not to work. Everything here is loopback and a few KB, so
    there is no bandwidth being saved by caching.
    """
    import inspect

    from optjournal.web import _Handler  # noqa: PLC0415 - private by design

    src = inspect.getsource(_Handler._send)
    assert "Cache-Control" in src, "responses no longer forbid caching"
    assert "no-store" in src


def test_no_response_of_this_server_can_be_framed(tmp_path):
    """M22: a page in another tab could load the journal in an invisible frame
    and click Update or "Use this journal" for you; the framed page's own POSTs
    carry its own Origin, so the Origin guard passes them. Refused by both the
    CSP directive and the older header, on every response."""
    import urllib.error  # noqa: PLC0415 - local to this test
    import urllib.request  # noqa: PLC0415

    db = tmp_path / "j.db"
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
        for path in ("/", "/companion", "/static/app.css", "/api/missing"):
            try:
                with urllib.request.urlopen(f"{base}{path}", timeout=10) as response:  # noqa: S310
                    headers = response.headers
            except urllib.error.HTTPError as exc:
                headers = exc.headers
            assert headers["X-Frame-Options"] == "DENY", path
            assert "frame-ancestors 'none'" in headers["Content-Security-Policy"], path


def test_the_companion_is_a_window_not_a_frame():
    """The other side of M22: `frame-ancestors 'none'` also refuses a frame of
    the journal's own, so the Broker Companion must stay a real window."""
    assert "window.open(companionUrl()" in _js().replace(" ", "")
    for doc in (page_html(), companion_html()):
        assert "<iframe" not in doc and "<frame" not in doc


def test_a_snapshot_leg_keeps_the_sign_of_the_position_it_seeds():
    """A short snapshot-only contract must seed a NEGATIVE quantity.

    Found by mutation: wrapping `seed_quantity` in `abs()` passed all 579 tests.
    Neither journal reaches it -- every short position they hold is claimed by an
    open lifecycle, so it never takes the `_snapshot_leg` path -- but the path is
    reachable the moment a short is held with no fills in the archive, which is
    exactly what the LEAP was before it was traded.

    The sign is the whole meaning of the row. It decides the strike's side (a
    level you are defending versus one you paid for) and it flips the modelled
    P&L: a short position gains as the option decays, so `abs()` would draw the
    curve upside down and label the strike 'long'.

    A dict rather than a database row because `_snapshot_leg` reads a mapping,
    and the property is about the sign, not about SQL.
    """
    from optjournal.replay import _snapshot_leg, _strikes_of

    short = {"conid": "C1", "strike": 270.0, "put_call": "P", "expiry": "20260904",
             "multiplier": 100.0, "position": -5, "cost_basis_price": 3.20}
    leg = _snapshot_leg(short)
    assert leg.seed_quantity == -5.0, "the short sign was discarded"
    assert _strikes_of([leg])[0]["side"] == "short"

    long_ = dict(short, position=2)
    assert _snapshot_leg(long_).seed_quantity == 2.0
    assert _strikes_of([_snapshot_leg(long_)])[0]["side"] == "long"


def test_a_closed_contract_takes_its_side_from_the_OPENING_fill():
    """A round trip holds the same strike twice, so which fill decides is the bug.

    Sold to open then bought to close: the closing fill is a BUY, so reading
    side off the last fill labels every short you sold as a long you bought --
    and the chart's whole point is that difference (a level you are defending
    versus one you paid for). Every closed position in a journal inverts at once,
    which paradoxically makes it harder to notice: nothing looks inconsistent.

    Two fills with opposite signs, because a single-fill leg cannot tell the two
    readings apart -- and that is why the existing snapshot test above, whose leg
    has no fills at all, does not cover this.
    """
    from optjournal.replay import ReplayLeg, _strikes_of

    sold_to_open = ReplayLeg(
        conid="C1", strike=105.0, right="P", expiry="20260904",
        fills=((1_000, -3.0, 2.50), (2_000, 3.0, 0.40)),
    )
    row = _strikes_of([sold_to_open])[0]
    assert row["side"] == "short", "side was read off the closing fill"
    # The window is the other half of the meaning: the segment must END where
    # the contract went flat, not run to the right edge as if still held.
    assert row["frm"] == 1_000 and row["to"] == 2_000

    bought_to_open = ReplayLeg(
        conid="C2", strike=580.0, right="C", expiry="20260904",
        fills=((1_000, 4.0, 1.10), (2_000, -4.0, 3.30)),
    )
    assert _strikes_of([bought_to_open])[0]["side"] == "long"


def test_the_segment_ends_where_the_position_goes_flat_not_at_the_last_fill():
    """A partial close leaves the contract held, so the segment stays open.

    The running position is what distinguishes the two: sold 3, bought back 1,
    and the contract is still short 2 -- so `to` must be None (drawn to the right
    edge) rather than the timestamp of that second fill. Reading the last fill
    instead would retire a live strike from the chart.
    """
    from optjournal.replay import ReplayLeg, _strikes_of

    partly_closed = ReplayLeg(
        conid="C3", strike=590.0, right="C", expiry="20260904",
        fills=((1_000, -3.0, 2.50), (2_000, 1.0, 1.20)),
    )
    row = _strikes_of([partly_closed])[0]
    assert row["side"] == "short"
    assert row["to"] is None, "a partial close retired a strike that is still held"


def test_every_position_carries_a_cost_basis(state):
    """The book table shows a cost basis per row, so every row must have one.

    It used to read this only from `history.open`, where `cost_basis` is set
    exclusively for snapshot-only episodes. The short put has fills on record,
    so its episode carried None and the cell rendered a dash -- while
    position_snapshots held -1569.907847 all along. A negative basis is
    correct for a short: it is premium received, not money paid.
    """
    for pos in state["positions"]:
        assert pos.get("cost_basis_money") is not None, pos["symbol"]


def test_the_basis_comes_from_the_position_row_and_needs_no_fallback(populated):
    """`positions_data` needs no help from `history`, and pinning that is the point.

    There used to be a `cost_basis_fallback` argument here -- a snapshot row
    without a basis borrowing the open episode's, matched on conid -- and it
    could never fire, because both sides read the SAME COLUMN of the same table
    for the same report_date. It was removed; this is the guard that keeps it
    removed, by asserting the property that made it dead rather than by trusting
    a comment.

    Read straight from the database with no history pass at all: if a row is ever
    genuinely missing a basis, this fails and says so, which is the signal that
    would justify a real fallback (from somewhere other than the same column).
    """
    from optjournal.db import connect
    from optjournal.serialize import positions_data

    conn = connect(populated)
    rows = conn.execute("SELECT * FROM current_option_positions").fetchall()
    assert rows, "the archive should hold open option positions"
    assert all(r["cost_basis_money"] is not None for r in rows), (
        "a snapshot row has no basis, so a fallback would now be earning its "
        "place -- but not from Episode.cost_basis, which reads this same column"
    )
    # And the payload is derived from it, not merely adjacent to it. Matched on
    # conid rather than by position, since positions_data sorts by expiry/strike.
    basis_of = {str(r["conid"]): r["cost_basis_money"] for r in rows}
    payload = positions_data(conn)
    assert len(payload) == len(rows)
    for pos in payload:
        assert pos["cost_basis"]["native"] == basis_of[str(pos["conid"])]


def test_a_position_the_statement_did_not_mark_has_no_unrealised_figure(populated):
    """A snapshot row with no unrealised P&L read as €0.00, a position at break-even,
    because `Money.at_rate(None)` is a zero. It is null now, on the row and on the
    Trades card that holds the contract, while the rows that carry one are kept."""
    from optjournal.db import connect

    before = build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    held = {str(c) for lc in before["lifecycles"] if lc["status"] == "open"
            for c in lc["conids"]}
    conid = next(str(pos["conid"]) for pos in before["positions"]
                 if str(pos["conid"]) in held)
    card = next(lc for lc in before["lifecycles"]
                if lc["status"] == "open" and conid in map(str, lc["conids"]))
    # Against the Positions tab's own rows, which reach the snapshot by another
    # path (`current_option_positions`), so a wrong book in the marks shows here.
    rows = [pos["unrealized"]["base"] for pos in before["positions"]
            if str(pos["conid"]) in map(str, card["conids"])]
    assert card["unrealized"]["base"] == pytest.approx(sum(rows)), (
        "the card does not carry what the Positions tab shows for its contracts")
    conn = connect(populated)
    conn.execute("UPDATE position_snapshots SET fifo_pnl_unrealized = NULL"
                 " WHERE conid = ?", (conid,))
    conn.commit()
    conn.close()
    state = build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    marks = {str(pos["conid"]): pos["unrealized"] for pos in state["positions"]}
    assert marks.pop(conid) is None, "a missing mark is still sent as a zero"
    assert marks and all(mark is not None for mark in marks.values())
    holding = [lc for lc in state["lifecycles"]
               if lc["status"] == "open" and conid in map(str, lc["conids"])]
    assert holding and all(lc["unrealized"] is None for lc in holding), (
        "the card holding the unmarked contract still sums a figure")


def test_each_account_holding_a_contract_is_marked_from_its_own_row(tmp_path):
    """The same contract held in two accounts is two positions, and each card
    carries its own account's mark: U1 is up 50 on a short SPY put, and U2 down
    30 on the same put sold an hour later."""
    from conftest import add_statement, connect_migrated

    path = tmp_path / "j.db"
    conn = connect_migrated(path)
    for order, account, at, unrealized in (("1", "U1", "10:00:00", 50.0),
                                           ("2", "U2", "11:00:00", -30.0)):
        source = f"{account}.xml"
        add_statement(conn, source_file=source, sha256=account, account_id=account)
        conn.execute(
            "INSERT INTO trades (trade_id, ib_exec_id, transaction_id, ib_order_id,"
            " account_id, trade_date, date_time, asset_category, symbol, conid,"
            " underlying_symbol, put_call, strike, expiry, multiplier, buy_sell,"
            " open_close, quantity, trade_price, currency, fx_rate_to_base, proceeds,"
            " proceeds_base, ib_commission, ib_commission_base, raw, source_file,"
            " first_seen_at) VALUES (?,?,?,?,?,'2026-09-01',?,'OPT','SPY 590P','C1',"
            " 'SPY','P',590,'2026-12-18',100,'SELL','O',-1,2.5,'USD',1.0,250,250,"
            " -1,-1,'{}',?,'now')",
            (f"t{order}", f"e{order}", f"x{order}", order, account,
             f"2026-09-01 {at}", source))
        conn.execute(
            "INSERT INTO position_snapshots (report_date, conid, account_id, symbol,"
            " asset_category, underlying_symbol, put_call, strike, expiry, multiplier,"
            " position, fifo_pnl_unrealized, currency, fx_rate_to_base, raw,"
            " source_file, ingested_at) VALUES ('2026-09-30','C1',?,'SPY 590P','OPT',"
            " 'SPY','P',590,'2026-12-18',100,-1,?,'USD',1.0,'{}',?,'now')",
            (account, unrealized, source))
    conn.commit()
    conn.close()
    state = build_state(db_path=path, archive_dir=tmp_path, query_id=None)
    assert {lc["opened_at"]: lc["unrealized"]["base"] for lc in state["lifecycles"]} == {
        "2026-09-01 10:00:00": 50.0, "2026-09-01 11:00:00": -30.0}


def test_a_position_with_no_basis_reads_unknown_not_free(populated):
    """The fallback that once covered a snapshot row with no cost basis is gone,
    and `Money.at_rate(None)` is a zero, so Holdings would print "€0.00" for it: a
    position that cost nothing. It is null now, as a missing unrealised figure is,
    which `moneyOf` prints as a dash; the rows that carry one are kept."""
    from optjournal.db import connect  # noqa: PLC0415

    conid = str(build_state(db_path=populated, archive_dir=RAW_DIR,
                            query_id=None)["positions"][0]["conid"])
    conn = connect(populated)
    conn.execute("UPDATE position_snapshots SET cost_basis_money = NULL"
                 " WHERE conid = ?", (conid,))
    conn.commit()
    conn.close()
    state = build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    basis = {str(pos["conid"]): pos["cost_basis"] for pos in state["positions"]}
    assert basis.pop(conid) is None, "a missing basis is still sent as a zero"
    assert basis and all(mo is not None for mo in basis.values())


def test_a_stock_card_is_marked_from_the_stock_book(populated):
    """Under Equities the cards are stock positions, and their unrealised figure was
    summed from the OPTION book, which never holds them: every one read €0.00. Each
    card is marked from its own category's book now, so it carries the newest
    stock snapshot's figure for its contract."""
    conn = connect(populated)
    newest = {str(r["conid"]): r["fifo_pnl_unrealized"] for r in conn.execute(
        "SELECT conid, fifo_pnl_unrealized FROM position_snapshots p"
        " WHERE asset_category = 'STK' AND report_date ="
        " (SELECT MAX(report_date) FROM position_snapshots WHERE asset_category = 'STK')")}
    conn.close()
    state = build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None,
                        trade_type="equities")
    held = [lc for lc in state["lifecycles"] if lc["status"] == "open"
            and len(lc["conids"]) == 1 and str(lc["conids"][0]) in newest]
    assert held, "the fixture holds no open stock position on its book"
    for lc in held:
        assert lc["unrealized"]["native"] == pytest.approx(
            newest[str(lc["conids"][0])]), lc["underlying"]


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "127.0.0.2"])
def test_loopback_addresses_accepted(host):
    from optjournal.web import _is_loopback

    assert _is_loopback(host)


def test_page_is_reread_per_call(tmp_path, monkeypatch):
    """An edit to page.html must show on reload, with no server restart.

    This used to be cached at import, and the stale copy was actively
    misleading: a server left running from an earlier session served a
    pre-edit page, so a screenshot taken to verify a UI change showed the old
    layout and looked like the change had failed.
    """
    page = tmp_path / "page.html"
    page.write_text("<html>first</html>", encoding="utf-8")
    monkeypatch.setattr(web, "PAGE_PATH", page)
    assert "first" in page_html()

    page.write_text("<html>second</html>", encoding="utf-8")
    assert "second" in page_html(), "edit not picked up -- the page is cached again"


def test_serve_fails_fast_when_the_page_is_missing(tmp_path, monkeypatch):
    """Reading per request must not defer a missing page to a browser 500."""
    monkeypatch.setattr(web, "PAGE_PATH", tmp_path / "absent.html")
    with pytest.raises(FileNotFoundError):
        serve(db_path=tmp_path / "x.db", archive_dir=tmp_path, host="127.0.0.1")


def test_sync_panel_reports_cooldown(state):
    sync = state["sync"]
    assert sync["configured"] is True
    assert sync["cooldown_s"] > 0
    assert sync["cooldown_remaining_s"] >= 0


def test_sync_panel_disabled_without_query_id(populated):
    state = build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    assert state["sync"]["configured"] is False
    assert state["sync"]["cooldown_remaining_s"] == 0


def test_build_state_opens_its_own_connection(populated):
    """sqlite3 handles cannot cross threads and the server is threaded."""
    first = build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    second = build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    assert first["positions"] == second["positions"]


def test_build_state_survives_an_empty_database(tmp_path):
    db = tmp_path / "empty.db"
    conn = connect(db)
    migrate(conn)
    conn.close()
    state = build_state(db_path=db, archive_dir=tmp_path, query_id=None)
    assert state["positions"] == []
    # A journal where nothing has happened has no first day, so there is no day
    # to be the Nth of. Null rather than 1: the header drops the dateline
    # entirely, which is honest, where "log day 1" would date a log that was
    # never opened.
    assert state["logbook"] == {"opened": None, "day": None, "carrying": []}
    json.dumps(state)


def test_the_header_carries_what_the_trades_tab_shows_open(populated):
    """One source for both, so a position on Trades is in the header too, and the
    header does not follow the trade type onto tabs it does not reach."""
    state = build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    shown = {lc["underlying"] for lc in state["lifecycles"]
             if lc["status"] == "open" and lc["anchor"]}
    assert shown and set(state["logbook"]["carrying"]) == shown
    stocks = build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None,
                         trade_type="equities")
    assert stocks["logbook"]["carrying"] == state["logbook"]["carrying"]


def test_the_logbook_dates_from_first_activity_counting_inclusively(populated):
    """The header's dateline, against the real archive.

    Two things are worth pinning. The opening day is day ONE, not day zero -- a
    log's first page is page one, and an off-by-one here is visible on the page's
    most prominent small line. And `opened` is normalised to ISO, because the
    stored columns mix `2025-01-14 14:30:05` with IBKR's compact `20250114` and
    the page slices it apart to format the date.
    """
    from datetime import date, timedelta

    from optjournal.serialize import logbook_data

    conn = connect(populated)
    try:
        opened = logbook_data(conn, today=date(2030, 1, 1))["opened"]
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", opened or ""), (
            f"opened is not an ISO day: {opened!r} -- the page splits it on '-' "
            f"to format the dateline, so a compact IBKR date renders as nonsense"
        )
        start = date.fromisoformat(opened)
        # Read on its own opening day, the log is on day 1.
        assert logbook_data(conn, today=start)["day"] == 1
        assert logbook_data(conn, today=start + timedelta(days=1))["day"] == 2
        # And a clock BEHIND the archive cannot produce day 0 or a negative day.
        # Not hypothetical: statements carry exchange-local timestamps, so a
        # reader west of the exchange can hold a fill dated tomorrow.
        assert logbook_data(conn, today=start - timedelta(days=5))["day"] == 1
    finally:
        conn.close()


def test_the_logbook_ignores_both_filters(populated, tmp_path):
    """How long the log has been kept is a fact about the JOURNAL.

    The header displays no filter bar, and a figure that moves with a control its
    own surface does not show leaves the reader nothing to explain the change
    with -- the defect the Annual total row was fixed for. So the dateline must be
    identical under a month selection and under a trade-type scope.
    """
    plain = build_state(db_path=populated, archive_dir=tmp_path, query_id=None)
    scoped = build_state(
        db_path=populated, archive_dir=tmp_path, query_id=None,
        month=plain["month_range"][0], trade_type="odte",
    )
    assert plain["logbook"] == scoped["logbook"], (
        "the header dateline moved with a filter the header does not display"
    )
    assert plain["logbook"]["day"] >= 1


# --- the Costs tab's scope selection -----------------------------------------
#
# Four peer options on the wire, two different kinds of narrowing underneath:
# OPT/STK/CASH are asset categories, 0DTE is a subset of options resolved to
# fills. `_broker_costs` is the seam that reconciles them, so these pin the
# translation rather than the arithmetic (which `test_costs.py` owns).


def _costs(populated, selection=None):
    return build_state(
        db_path=populated, archive_dir=RAW_DIR, query_id=None,
        cost_scope=selection,
    )["broker_costs"]


def test_costs_default_to_the_journals_own_category(populated):
    """So the tab opens agreeing with every other tab.

    The account-wide figure is roughly four times larger on this journal, and a
    tab that opened on it would look like the others were wrong.
    """
    for empty in (None, [], ["", "  "]):
        assert _costs(populated, empty)["scope"]["categories"] == ["OPT"], empty


def test_cost_dates_come_from_selected_journal_rows(populated):
    """The DB report dates describe rows in scope, not statement metadata."""
    costs = _costs(populated, ["OPT", "STK", "CASH"])
    conn = connect(populated)
    try:
        expected = conn.execute(
            "SELECT MIN(trade_date), MAX(trade_date) FROM trades"
            " WHERE asset_category IN ('OPT', 'STK', 'CASH')"
        ).fetchone()
        reported = conn.execute("SELECT MIN(from_date) FROM statements").fetchone()[0]
    finally:
        conn.close()
    assert costs["from_date"] == expected[0]
    assert costs["to_date"] == expected[1]

    # The statement's reporting period starts before its first trade, proving
    # the DB path did not copy that metadata.
    assert reported != costs["from_date"]


def test_a_repeated_parameter_is_a_multi_select(populated):
    """`?cost=OPT&cost=CASH`, so neither layer invents a delimiter."""
    costs = _costs(populated, ["OPT", "CASH"])
    assert costs["scope"]["categories"] == ["CASH", "OPT"]
    assert costs["totals"]["attributable"]["base"] > 0


def test_selected_categories_add_up(populated):
    """Disjoint categories, so a multi-select is a sum -- the property that makes
    ticking two boxes meaningful."""
    opt = _costs(populated, ["OPT"])["totals"]["attributable"]["base"]
    stk = _costs(populated, ["STK"])["totals"]["attributable"]["base"]
    both = _costs(populated, ["OPT", "STK"])["totals"]["attributable"]["base"]
    assert both == pytest.approx(opt + stk)


def test_a_mixed_selection_keeps_every_billing_currency(populated):
    """Widening the scope adds columns rather than deleting exactness."""
    charged = _costs(populated, ["OPT", "CASH"])["totals"]["attributable"]["charged"]
    assert len(charged) > 1, "a multi-currency scope reported one currency"
    assert _costs(populated, ["OPT"])["totals"]["attributable"]["ccy"] == "USD"


def test_the_case_of_a_selection_does_not_matter(populated):
    """A hand-edited `#cost=opt` is the same selection as `#cost=OPT`."""
    assert (_costs(populated, ["opt", "cash"])["scope"]["categories"]
            == _costs(populated, ["OPT", "CASH"])["scope"]["categories"])


def test_selecting_0dte_alone_implies_options(populated):
    """Asking for a subset of options is asking about options.

    A fill set with no category would also admit a stock fill that happened to
    share an id -- and 0DTE is defined only for contracts with an expiry.
    """
    scope = _costs(populated, ["0DTE"])["scope"]
    assert scope["categories"] == ["OPT"]
    assert scope["subset"] == "0DTE"
    assert scope["is_subset"] is True


def test_0dte_narrows_options_rather_than_widening_them(populated):
    """It is a subset, not a peer, so ticking both cannot exceed Options alone.

    This account has no 0DTE round trips, so the honest answer here is zero --
    `test_costs.py` asserts the proper-narrowing case against a journal that has
    some.
    """
    options = _costs(populated, ["OPT"])["totals"]
    odte = _costs(populated, ["OPT", "0DTE"])["totals"]
    assert odte["attributable"]["base"] <= options["attributable"]["base"]
    assert odte["fills"] <= options["fills"]


def test_account_fees_survive_every_selection(populated):
    """They carry no asset attribution, so no selection can narrow them -- and a
    total that hid them would measure less than the tab claims."""
    figures = {
        str(sel): _costs(populated, sel)["totals"]["unattributable"]["base"]
        for sel in (None, ["OPT"], ["STK"], ["CASH"], ["OPT", "0DTE"])
    }
    assert len(set(figures.values())) == 1, figures
    assert next(iter(figures.values())) > 0


def test_the_estimate_appears_only_when_conversions_are_selected(populated):
    """The markup is a cost of converting, so charging it to a contract scope
    would attribute a currency cost to an option."""
    assert not _costs(populated, ["OPT"])["totals"]["friction"]["is_estimated"]
    with_fx = _costs(populated, ["OPT", "CASH"])["totals"]["friction"]
    assert with_fx["is_estimated"]
    assert (with_fx["total_low_base"] < with_fx["total_mid_base"]
            < with_fx["total_high_base"])


def test_fx_offers_the_base_and_at_least_one_quote(state):
    """The toggle needs a base and something to switch to.

    Quotes are whatever currencies the option trades and IBKR's rates cover, not
    a hardcoded list. Pinning this to exactly ["USD"] would encode this one
    journal's currencies as if they were the only ones.
    """
    fx = state["fx"]
    assert fx["base"] == state["stats"]["base_currency"]
    assert fx["base"]
    codes = [q["code"] for q in fx["quotes"]]
    assert "USD" in codes
    assert len(codes) == len(set(codes)), "a currency must not be offered twice"


def test_fx_never_quotes_the_base_currency(state):
    """Offering EUR->EUR would imply a conversion that does not happen."""
    fx = state["fx"]
    assert fx["base"] not in [q["code"] for q in fx["quotes"]]


def test_the_base_currency_is_the_one_the_statement_states(populated):
    """A USD account's figures are labelled USD, and USD is not offered as a switch.

    Every figure is IBKR's own `*_base` column, so only the label could be wrong,
    and it was: the payload said EUR whatever the statement said, and the switch
    offered USD at the rate of a conversion that never happens.
    """
    with open_journal(populated) as conn:
        conn.execute("UPDATE statements SET base_currency = 'USD'")
        conn.commit()
    state = build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    assert state["fx"]["base"] == "USD"
    assert "USD" not in [q["code"] for q in state["fx"]["quotes"]]
    labels = {state[block]["base_currency"]
              for block in ("stats", "annual_total", "history", "broker_costs")}
    labels |= {row["base_currency"] for row in state["annual"] + state["monthly"]}
    assert labels == {"USD"}


def _usd_quote(state) -> dict:
    """The USD quote, selected by code -- index 0 is not guaranteed to be USD."""
    for quote in state["fx"]["quotes"]:
        if quote["code"] == "USD":
            return quote
    pytest.skip("needs a USD rate in the snapshot")


def test_fx_quote_inverts_the_stored_rate(state, populated):
    """`fx_rate_to_base` is native->base, so a base->native quote must invert it.

    Getting this backwards is silent: 0.867 and 1.153 are both plausible-looking
    EUR/USD rates, and the page would render totals 33% adrift with no error.
    """
    conn = sqlite3.connect(populated)
    stored = conn.execute(
        "SELECT fx_rate_to_base FROM position_snapshots WHERE currency = 'USD'"
        " ORDER BY report_date DESC LIMIT 1"
    ).fetchone()[0]
    conn.close()
    quote = _usd_quote(state)
    assert quote["per_base"] == pytest.approx(1.0 / stored, rel=1e-12)
    assert quote["per_base"] > 1.0 > stored


def test_fx_quote_carries_its_provenance(state):
    """A rate with no date or source is not auditable, so it must not ship bare."""
    quote = _usd_quote(state)
    assert quote["as_of"]
    assert quote["source"]


def test_fx_has_no_quotes_without_an_ibkr_rate(tmp_path):
    """No rate from IBKR, on a snapshot or a fill, means no toggle. The page must
    not invent one."""
    db = tmp_path / "empty.db"
    conn = connect(db)
    migrate(conn)
    conn.close()
    state = build_state(db_path=db, archive_dir=tmp_path, query_id=None)
    assert state["fx"]["quotes"] == []


def test_restating_positions_reproduces_ibkrs_own_native_figures(state):
    """The strongest available check that the rate is applied the right way up.

    Position values were converted by IBKR at this very snapshot's rate, so
    restating the base figures back into the native currency must reproduce the
    native figures exactly. It holds only because both sides share one rate and
    one date -- the cost report spans a year of conversions at many rates, so
    there the restatement is genuinely an approximation, which is why the page
    labels it rather than presenting it as IBKR's own.
    """
    usd = [p for p in state["positions"] if p["currency"] == "USD"]
    if not usd:
        pytest.skip("needs a USD position")
    per_base = _usd_quote(state)["per_base"]
    restated = sum(p["position_value_base"] for p in usd) * per_base
    native = sum(p["position_value"] for p in usd)
    assert restated == pytest.approx(native, rel=1e-9)


# --------------------------------------------------------- annual / 0DTE tabs


def test_annual_and_odte_are_in_the_payload(state):
    """Both tabs were disabled with hardcoded reasons; now they have data."""
    assert state["annual"], "the Annual tab renders from this"
    assert set(state["odte"]) == {"cohort", "rest", "selectable", "context", "history"}
    # A cohort in isolation says nothing, so the comparison set must be present.
    assert state["odte"]["rest"]["closes"] >= 0


def test_annual_rows_reconcile_with_the_all_time_row(state):
    """The Annual table shows a total row, so it must equal the sum of the years.

    `annual_total` is computed independently of the per-year rows, which is what
    makes this worth asserting: it is the same check a reader performs by eye.
    """
    years, everything = state["annual"], state["annual_total"]
    assert sum(y["total_trades"] for y in years) == everything["total_trades"]
    assert sum(y["closes"] for y in years) == everything["closes"]
    assert sum(y["net_pnl"]["base"] for y in years) == pytest.approx(
        everything["net_pnl"]["base"], abs=1e-9
    )


def test_every_episode_carries_an_odte_verdict(state):
    """The 0DTE tab filters on this flag, so it cannot be absent."""
    for ep in state["history"]["closed"] + state["history"]["open"]:
        assert "is_odte" in ep, ep["symbol"]
        assert ep["is_odte"] in (True, False, None)


def test_annual_and_odte_ignore_the_month_selector(populated):
    """Both are all-time by construction.

    A year-by-year table filtered to one month has a single row, and a 0DTE
    cohort of one month's trades is too small to compare against anything. The
    month selector stays wired to `stats` alone.
    """
    kw = dict(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    unfiltered = build_state(**kw)
    month = unfiltered["months"][0]
    filtered = build_state(**kw, month=month)
    assert filtered["selected_month"] == month, "precondition: the filter applied"
    assert filtered["stats"]["month"] == month
    assert filtered["annual"] == unfiltered["annual"]
    assert filtered["odte"] == unfiltered["odte"]


# ------------------------------------------- monthly breakdown / trade scope


def test_monthly_is_in_the_payload_and_reconciles_with_annual(state):
    """The Annual tab groups months under years, so the two must agree."""
    months, years = state["monthly"], state["annual"]
    assert months, "the Month by month table renders from this"
    by_year: dict[str, list] = {}
    for m in months:
        by_year.setdefault(str(m["month"])[:4], []).append(m)
    assert set(by_year) == {y["month"] for y in years}
    for y in years:
        rows = by_year[y["month"]]
        assert sum(m["total_trades"] for m in rows) == y["total_trades"]
        assert sum(m["net_pnl"]["base"] for m in rows) == pytest.approx(
            y["net_pnl"]["base"], abs=1e-9
        )


def test_trade_type_defaults_to_everything(state):
    assert state["trade_type"] == "all"
    assert state["trade_type_label"]
    assert "selectable" in state["odte"], "the page derives the button state from this"


def test_trade_type_scope_narrows_the_payload(populated):
    """Wired end to end: the parameter must reach the aggregations.

    Skips when the archive has no 0DTE round trip to filter to -- the real
    account does not, which is why the demo suite carries the arithmetic.
    """
    kw = dict(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    everything = build_state(**kw)
    if not everything["odte"]["selectable"]:
        pytest.skip("no 0DTE round trip in the archive to scope to")
    scoped = build_state(**kw, trade_type="odte")
    assert scoped["trade_type"] == "odte"
    assert scoped["stats"]["total_trades"] < everything["stats"]["total_trades"]
    assert len(scoped["orders"]) < len(everything["orders"])
    assert set(scoped["months"]) < set(everything["months"])


def test_an_unknown_trade_type_serves_the_whole_journal(populated):
    """The value comes from a query string, so it must fail open."""
    kw = dict(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    baseline = build_state(**kw)
    for bad in ("", "nonsense", "OPTIONS"):
        state = build_state(**kw, trade_type=bad)
        assert state["trade_type"] == "all", bad
        assert state["stats"]["total_trades"] == baseline["stats"]["total_trades"]


def test_scope_does_not_reach_the_tabs_without_a_filter_bar(populated):
    """Positions, Costs, Annual and the cohorts render no filter, so must not narrow.

    A tab whose numbers move with a control it does not display gives the
    reader no way to explain the change.
    """
    kw = dict(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    everything = build_state(**kw)
    scoped = build_state(**kw, trade_type="odte")
    assert scoped["positions"] == everything["positions"]
    assert scoped["broker_costs"] == everything["broker_costs"]
    assert scoped["annual"] == everything["annual"]
    assert scoped["monthly"] == everything["monthly"]
    assert scoped["odte"] == everything["odte"], (
        "the cohorts compare 0DTE against the rest, so scoping them to 0DTE "
        "would empty the other side of the comparison"
    )
    assert scoped["history"] == everything["history"]


# --------------------------------------------------------- view state in URL


def test_history_discipline_push_for_tabs_replace_for_the_rest():
    """Tab jumps are navigations; filter, month and currency changes are not.

    So the tab click is the one path allowed to push -- that is what makes the
    back button walk tabs -- while everything else mutates the current entry.
    Assigning location.hash would push indiscriminately, one entry per click.
    """
    js = _code_only(_js())
    assert "history.replaceState" in js
    assert "history.pushState" in js
    assert not re.search(r"location\.hash\s*=", js), (
        "assigning location.hash pushes history for every change"
    )
    # The push flag flows tab-click -> draw(true) -> syncHash(push); no other
    # caller passes it, so only tab jumps can mint history entries.
    assert "draw(true)" in js
    assert js.count("draw(true)") == 1, "only the tab click may push"
    assert re.search(r"function syncHash\(push\)", js)
    assert re.search(r"function draw\(push\)", js)


def test_hash_carries_every_piece_of_view_state():
    """Persisting only the filter restores a view that was never on screen.

    Reload would come back with the 0DTE scope applied but the month dropped
    and the tab reset to Dashboard. `calday` joined the set late: the
    drill-down selection was the one piece of view state the URL did not carry,
    so "that day" was unshareable and a reload dropped the panel while leaving
    the calendar looking untouched.
    """
    js = _code_only(_js())
    for key in ("'tab'", "'type'", "'month'", "'ccy'", "'calday'"):
        assert f"hs.set({key}," in js, f"{key} is not written to the hash"
        assert f"hs.get({key})" in js, f"{key} is not read back from the hash"


def test_a_calday_the_payload_cannot_show_heals_out_of_the_hash():
    """Validated in draw(), BEFORE syncHash writes the URL.

    dayDetail has its own guard, but it runs during render -- by which point the
    stale key is already in the address bar. A day from another month, or one
    the current filter excludes, must not survive in a URL describing nothing.
    The handler never names calday itself: it compares the query load() sends,
    so a day inside the month on screen redraws, and a day in another month
    (with no month pinned) refetches that month instead of healing away.
    """
    js = _code_only(_js()).replace(" ", "").replace("\n", "")
    assert "if(S.calday&&S.state&&!(((S.state.stats||{}).days)||[])" in js, \
        "calday is not healed against the payload"
    draw = _fn("draw").replace(" ", "").replace("\n", "")
    assert draw.index("S.calday=null") < draw.index("syncHash("), \
        "the heal must run before the hash is written"
    assert "calday" not in _code_only(_js()).split("window.onhashchange")[1], \
        "a calday change must not trigger a refetch"


def test_the_grid_shows_the_month_the_calday_names():
    """A calday from the URL outranks the month the dropdown would pick.

    The bug: #calday=2026-07-24 rendered AUGUST's grid with a panel captioned
    "2026-07-24 -- 1 fill" beneath it and no cell highlighted, because the month
    came from the dropdown while the panel came from the hash. Detail for a day
    that is not on screen.

    Safe precisely because draw() heals a calday the payload cannot show BEFORE
    the calendar runs (see the test above): anything reaching here is in
    `s.days`, so the month it names is inside the period and its grid cannot
    come back empty.

    Found by `optjournal sweep`, which asserts exactly one selected cell -- a
    state that was unreachable, and so uncheckable, until calday joined the
    hash.
    """
    js = _fn("calendar").replace(" ", "").replace("\n", "")
    assert "constmonth=S.calday?S.calday.slice(0,7)" in js, \
        "the calendar grid does not follow the calday from the URL"


def test_the_month_stepper_walks_the_range_through_load():
    """A step must mutate S.month and go through load(), never a bare redraw.

    The stats are aggregated server-side per period, so a step that only redrew
    would show a month the server never filtered for. This was pinned on the
    calendar's own chevrons, which the stepper replaced: they and the old month
    dropdown were two controls writing one state, and the guard was that both
    took the same path. There is one control now and it has to take that path.
    """
    js = _js()
    assert "data-month" in js
    binding = re.search(
        r"button\[data-month\].*?b\.onclick=\(\)=>\{.*?"
        r"const m=b\.dataset\.month\|\|null;\s*"
        r"S\.month=m===\(S\.state\.month_range\|\|\[\]\)\[0\]\?null:m;load\(\);",
        js, re.S)
    assert binding, "a step must set S.month from the button and call load()"
    # A step clears the calendar's day selection: a day from the old month
    # names nothing in the new one, and the chevrons it replaced did the same.
    assert re.search(r"button\[data-month\].*?S\.calday=null;", js, re.S)


def test_the_month_stepper_disables_at_the_ends_of_the_range():
    """At All time there is nowhere back to go, and at the current month
    nowhere forward; a live button that does nothing reads as broken.

    Walks month_range -- the account's life -- and not the fills-only months
    list: with one traded month that list has one stop, and an empty month is a
    real answer rendered as honest zeros. The walk is All time first, then oldest
    to newest, which is what makes a fresh page, whose default is the CURRENT
    month as in the reference app, open with the forward button disabled.
    """
    js = _fn("renderPeriod") + _fn("monthSteps")
    assert "const range=S.state.month_range||S.state.months||[];" in js
    assert "['all'].concat([...range].reverse())" in js, \
        "the walk must start at All time and run oldest to newest"
    assert re.search(r"data-month=\"\$\{prev\?\?''\}\"\s*\$\{prev===null\?'disabled':''\}", js)
    assert re.search(r"data-month=\"\$\{next\?\?''\}\"\s*\$\{next===null\?'disabled':''\}", js)


def test_the_period_controls_appear_only_on_the_tabs_they_drive():
    """The invariant in docs/design-notes.md, in the direction easiest to break.

    "A tab's numbers change only in response to a control that tab displays."
    Moving the month and the trade type into the header made it tempting to show
    them on every tab, the way the reference app does. But Positions, Costs,
    Annual and 0DTE ignore both, so there they would be controls that move
    nothing on screen. Trades lists every position whatever the month, so its
    stepper and month Net P&L looked like a filter on a list spanning July to
    October and were not one: it keeps the trade type and loses the month. One
    list per control names the tabs it drives, and the renderers read those.
    """
    js = _js()
    assert "const PERIOD_TABS=['dashboard','calendar'];" in js
    assert "const TYPE_TABS=['dashboard','calendar','trades','review'];" in js
    assert "if(!PERIOD_TABS.includes(S.tab)" in _fn("renderPeriod")
    view = _fn("renderViewOptions")
    assert "const onType=TYPE_TABS.includes(S.tab);" in view
    # The trade type is offered only where it applies; the currency, which
    # restates every money tab, is offered everywhere it has somewhere to go.
    assert re.search(r"onType\?`<div><div class=\"flabel\">Trade type", view)
    assert "+ccy" in view


def test_hash_is_applied_before_the_first_load():
    """Applied after loading would fetch the default view and then discard it."""
    js = _code_only(_js())
    assert re.search(r"applyHash\(\);\s*load\(\);", js), (
        "applyHash must run before the initial load"
    )


def test_a_tab_from_the_hash_is_validated_against_the_tabs_that_exist():
    """An unknown id in the URL must not render an empty tab.

    And an ABSENT key must reset to the default rather than leave the current
    tab standing: the back button lands on entries whose hash has no tab key,
    and keeping the old tab made syncHash rewrite it into the entry just
    navigated to -- the back button appeared to do nothing.
    """
    js = _code_only(_js())
    assert "HASH_TABS().includes(tab)" in js
    assert re.search(r"S\.tab=\(tab&&HASH_TABS\(\)\.includes\(tab\)\)\?tab:'dashboard'", js)
    # DERIVED from TABS, whatever the derivation -- that is the invariant, so the
    # list cannot drift from the tab bar as tabs are added. It used to be pinned
    # as `TABS.filter`, over a third "disabled reason" slot that was null in every
    # entry; pinning the spelling made removing the dead slot fail a test about
    # hash routing, which is not what this test is for.
    assert re.search(r"HASH_TABS\s*=\s*\(\)\s*=>\s*TABS\b", js), \
        "HASH_TABS must be derived from TABS, not restate the ids"
    # Every tab in the bar is reachable by hash, and nothing else is.
    tabs = re.search(r"const TABS=\[(.*?)\n\];", _js(), re.S)
    declared = re.findall(r"\['([a-z0-9]+)'", tabs.group(1))
    assert declared, "no tab ids parsed"
    assert len(declared) == len(set(declared)), "a duplicate tab id would shadow"


def test_hashchange_only_refetches_when_the_server_side_keys_moved():
    """The tab is drawn from state in hand; refetching for it wastes a request."""
    js = _code_only(_js())
    handler = js.split("onhashchange")[1]
    assert "load()" in handler and "draw()" in handler, (
        "the handler must choose between refetching and redrawing"
    )


def _page_const(name: str) -> str:
    """One top-level `const` declaration of the page, whole."""
    js = _code_only(_js())
    # One line first: the multi-line form on a one-line array runs on to the next
    # `\n];` in the file, pulling in every declaration in between.
    found = (re.search(rf"^const {name}=.*?;$", js, re.M)
             or re.search(rf"^const {name}=\[.*?\n\];", js, re.S | re.M))
    assert found, f"no top-level const {name} in the page"
    return found.group(0)


def _page_fns(*names: str) -> list[str]:
    """The page's own functions by name, skipping any this version lacks.

    `_fn` runs to the next plain `function`, which for the last one in the file
    is the page's whole top level, so each is cut at its own closing brace (every
    function here closes on a `}` in column 0): a harness declares its own
    stand-ins, and page code after the function would run against them. `_fn`
    also starts at `function`, so an async one gets its keyword back.
    """
    js = _code_only(_js())

    def whole(name: str) -> str:
        src = _fn(name)
        first = src.split("\n", 1)[0].rstrip()
        if first.endswith("}") and first.count("{") == first.count("}"):
            return first  # a one-line function
        return re.split(r"\n\}(?=\n|$)", src, maxsplit=1)[0] + "\n}"

    return [("async " if f"async function {name}(" in js else "") + whole(name)
            for name in names if f"function {name}(" in js]


def _static(name: str) -> str:
    return (ROOT / "src" / "optjournal" / "static" / name).as_uri()


def _node_run(lines: list[str]) -> Any:
    """Run page code under node as a module, and return what it printed as JSON.

    For the page's handlers, which read and write plain state and a handful of
    DOM nodes: the caller declares stand-ins for those, and every line of
    behaviour under test is the page's own source.

    The program goes in on stdin, not `-e`: a caller inlining enough of the
    page passes Windows' 32,767-character command line (WinError 206).
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("no node runtime")
    result = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [node, "--input-type=module"], input="\n".join(lines),
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    return json.loads(result.stdout)


def _run_hash_handler(steps: list[tuple[str, str]]) -> list[dict]:
    """Drive the page's real `applyHash` and `onhashchange` under node.

    Each step lands on its first hash, then moves to the second and fires the
    handler, reporting whether it asked for a refetch (`load`) or a redraw and
    which cost scope it parsed. Everything the two read is the page's own code;
    only `load`, `draw` and `location` are stand-ins.
    """
    js = _code_only(_js())
    handler = re.search(r"^window\.onhashchange=\(\)=>\{.*?\n\};", js, re.S | re.M)
    assert handler, "the hashchange handler moved"
    consts = [_page_const(name) for name in
              ("TABS", "HASH_TABS", "THEMES", "THEME_IDS", "COST_OPTIONS",
               "MKWEEK_KEY")]
    return _node_run([
        f"import {{sanitizeLevel}} from '{_static('zdte.js')}';",
        "const location={hash:''}, window={}, calls=[];",
        "const S={};",
        "function load(){calls.push('load');}",
        "function draw(){calls.push('draw');}",
        *consts, *_page_fns("applyHash", "stateQuery"), handler.group(0),
        f"const steps={json.dumps(steps)};",
        "const out=[];",
        "for(const [from,to] of steps){",
        "  location.hash=from; applyHash(); calls.length=0;",
        "  location.hash=to; window.onhashchange();",
        "  out.push({call:calls[0],cost:S.cost});",
        "}",
        "console.log(JSON.stringify(out));",
    ])


def test_a_hash_change_the_server_would_answer_differently_refetches():
    """M28: editing `cost` or a `calday` in the hash, typed or by the back and
    forward buttons, redrew the payload already in hand, so the Costs tab and the
    Calendar stayed on the previous scope. The handler compared the type and the
    month only; it now compares the query load() would send.
    """
    moves = _run_hash_handler([
        ("#tab=costs&cost=OPT", "#tab=costs&cost=STK"),
        ("#tab=calendar", "#tab=calendar&calday=2026-08-03"),
        ("#month=2026-09&type=odte", "#month=2026-09"),
        # Nothing the server reads moved, so no request is spent.
        ("#tab=calendar", "#tab=trades"),
        ("#tab=costs&cost=OPT", "#tab=costs&cost=OPT&theme=ledger"),
        ("#month=2026-08&calday=2026-08-03", "#month=2026-08&calday=2026-08-04"),
    ])
    assert [m["call"] for m in moves] == [
        "load", "load", "load", "draw", "draw", "draw"]


def _hash_harness(script: list[str]) -> Any:
    """The page's real `applyHash`, `stateQuery`, `load`, `syncHash` and hashchange
    handler against a stand-in server with build_state's month rule.

    The server's range is 2026-09 (current) and 2026-08, a month outside it is
    answered with all-time figures, and every month holds fills on its 3rd. `draw`
    is a stand-in that runs draw()'s own calday heal and whatever draw() calls after
    it before `syncHash` (see `_draw_heals`), then records what the page shows:
    `shown` (the figures' month), `hash` and `asks` (the next query). `fresh(hash)`
    loads a hash as a new page would; `typed(hash)` changes it as the address bar
    does and waits for any read the handler starts.
    """
    js = _code_only(_js())
    handler = re.search(r"^window\.onhashchange=\(\)=>\{.*?\n\};", js, re.S | re.M)
    assert handler, "the hashchange handler moved"
    consts = [_page_const(name) for name in
              ("TABS", "HASH_TABS", "THEMES", "THEME_IDS", "COST_OPTIONS",
               "SCOPE_KEYS", "MKWEEK_KEY")]
    return _node_run([
        f"import {{sanitizeLevel}} from '{_static('zdte.js')}';",
        "const location={hash:'',pathname:'/'}, window={};",
        "const history={replaceState:(a,b,u)=>{location.hash=u.slice(1);},",
        "  pushState:(a,b,u)=>{location.hash=u.slice(1);}};",
        "let S={}, LOADED={}, READ_NOTE=null, drawn=null;",
        "const $=()=>({innerHTML:'',className:''});",
        "const RANGE=['2026-09','2026-08'];",
        # The server's month rule, as build_state applies it.
        "async function fetch(url){",
        "  const m=new URLSearchParams(url.split('?')[1]||'').get('month');",
        "  const month=m==='current'?RANGE[0]:m;",
        "  const selected=RANGE.includes(month)?month:null;",
        "  const days=(selected?[selected]:RANGE).map(mo=>({day:mo+'-03'}));",
        "  return {ok:true,json:async()=>({month_range:RANGE,months:RANGE,",
        "    selected_month:selected,trade_type:'all',",
        "    stats:{month:selected||'ALL',days}})};",
        "}",
        "function note(){} function staleServerCheck(){}",
        f"function draw(){{{_draw_heals()} syncHash();drawn={{shown:S.state.stats.month,",
        "  hash:location.hash,asks:stateQuery()};}",
        *consts, *_page_fns("applyHash", "stateQuery", "syncHash", "load"),
        *_page_fns("pinDayMonth"),
        handler.group(0),
        "const flush=()=>new Promise(r=>setTimeout(r,0));",
        "async function fresh(hash){S={};location.hash=hash;applyHash();await load();",
        "  return drawn;}",
        "async function typed(hash){location.hash=hash;window.onhashchange();",
        "  await flush();await flush();return drawn;}",
        *script,
    ])


def _draw_heals() -> str:
    """draw()'s own calday heal and every statement after it up to the replay heal:
    the part of a redraw that decides which day and month the URL is written with.
    """
    draw = _code_only(_fn("draw"))
    start = draw.index("if(S.calday&&S.state&&")
    return draw[start:draw.index("if(S.replay&&S.state&&", start)]


def test_a_market_week_is_written_to_the_hash_and_read_back():
    """Each step of the Market tab's week stepper is a link: draw() writes the week
    into the hash, and applyHash reads the same week back from it."""
    out = _hash_harness([
        "await fresh('#tab=market'); const out={};",
        "for(const w of [1,2,0]){S.mkweek=w; draw(); out[w]=drawn.hash;}",
        "for(const w of [1,2]){S={}; location.hash=out[w]; applyHash();",
        "  out['read'+w]=S.mkweek;}",
        "console.log(JSON.stringify(out));",
    ])
    assert (out["1"], out["2"], out["0"]) == (
        "#tab=market&week=next", "#tab=market&week=after-next", "#tab=market"), out
    assert (out["read1"], out["read2"]) == (1, 2), out


def test_the_wire_spelling_of_the_current_month_is_the_current_month():
    """Follow-up review, finding 3. `current` is how the page asks the server for
    the default month, so `#month=current` is a real link (the request's own
    spelling). applyHash kept it as a month, the server resolved it to September,
    and the out-of-range heal then found `current` in no month_range and healed it
    to all: the header said "All time" over September's figures and card titles,
    the URL became `#month=all`, and the next control or a reload showed all time.
    It is read as the default now, on a fresh load and on a typed hash alike.
    """
    out = _hash_harness([
        "const out={fresh:await fresh('#month=current')};",
        "await fresh('#month=2026-08'); out.typed=await typed('#month=current');",
        "console.log(JSON.stringify(out));",
    ])
    for path in ("fresh", "typed"):
        assert out[path] == {"shown": "2026-09", "hash": "", "asks": "month=current"}, (
            f"{path}: #month=current did not land on the current month: {out[path]}")


def test_a_linked_days_month_is_kept_when_the_same_link_is_followed_again():
    """Follow-up review, finding 4. load() pins the month a linked day names
    (cdb3a43), but the hashchange handler only reloads when the query moves, and
    following the same old-format link again (`#tab=calendar&calday=2026-08-03`
    while it is open) asks for the same month: no read, applyHash put S.month back
    to null, and the redraw wrote the URL without its month. Clearing the day then
    left `#tab=calendar` over August's figures with "Aug 2026" in the header, and a
    reload or the next control opened the current month. The redraw now applies the
    same pin, after its own calday heal, so both paths keep the month.
    """
    out = _hash_harness([
        "const out={opened:await fresh('#tab=calendar&calday=2026-08-03')};",
        "out.again=await typed('#tab=calendar&calday=2026-08-03');",
        "S.calday=null; draw(); out.cleared=drawn;",
        "console.log(JSON.stringify(out));",
    ])
    kept = "#tab=calendar&month=2026-08&calday=2026-08-03"
    assert out["opened"]["hash"] == out["again"]["hash"] == kept, out
    assert out["cleared"] == {"shown": "2026-08", "hash": "#tab=calendar&month=2026-08",
                              "asks": "month=2026-08"}, (
        f"clearing the day left August's figures under the current month: {out}")
    draw = _code_only(_fn("draw"))
    assert (draw.index("if(S.calday&&S.state&&") < draw.index("pinDayMonth();")
            < draw.index("syncHash(push);")), (
        "the pin must follow the redraw's calday heal and precede the URL write")
    assert "pinDayMonth();" in _code_only(_fn("load"))


def test_a_month_outside_the_account_heals_to_the_all_time_it_shows_on_both_paths():
    """`#month=1999-01`, loaded fresh or typed into the address bar, is answered
    with all-time figures: `build_state` heals a month outside the account's life to
    all-time (`test_a_month_outside_the_account_life_falls_back_to_all_time`). The
    page drew those figures and then healed its own month to null, which since the
    current month became the default MEANS the current month: the URL lost its
    month, a reload of it (or the next Sync, or any type switch) showed September,
    and the header's stepper pointed at a month it was not showing. Now the heal
    records the scope the figures are for, `all`, so the screen, the stepper, the
    URL and a reload of that URL all say All time.

    Driven through the page's real `applyHash`, `stateQuery`, `load`, `syncHash`
    and hashchange handler, against a stand-in server that answers the way
    `build_state` does; only `fetch`, `draw` and `history` are stand-ins.
    """
    out = _hash_harness([
        "const out={};",
        "out.fresh=await fresh('#month=1999-01');",
        "await fresh('#month=2026-08');",
        "out.typed=await typed('#month=1999-01');",
        "out.reloaded=await fresh(out.fresh.hash);",
        "console.log(JSON.stringify(out));",
    ])
    assert out["fresh"] == out["typed"], "the two entry points disagree"
    assert out["fresh"]["shown"] == "ALL"
    assert out["reloaded"]["shown"] == "ALL", (
        f"the healed URL {out['fresh']['hash']!r} reloads {out['reloaded']['shown']}, "
        "not the all-time figures it was healed over")
    # And what the page would ask next describes the figures on screen, so a Sync
    # or a type switch does not silently jump to the current month.
    assert out["fresh"]["asks"] == ""


def _load_harness(real_note: bool = False) -> list[str]:
    """The page's real `stateQuery` and `load()` against a stand-in server.

    The server answers the month it is asked for (current = 2026-09) and fails
    with 503 while `down`. `draw` and the payload guard are stand-ins, and so is
    `note` unless `real_note`, which runs the page's own against a stand-in
    `#msg` (`msg`).
    """
    consts = [_page_const("SCOPE_KEYS")]
    banner = [
        "const msg={innerHTML:'',className:'',addEventListener(){}};",
        "msg.classList={contains:c=>msg.className.split(' ').includes(c),",
        "  add:c=>{msg.className+=' '+c;}};",
        "const $=sel=>sel==='#msg'?msg:null;",
        *(["const setTimeout=()=>0, clearTimeout=()=>{};",
           "let noteTimer=null;", _page_const("NOTE_MS"), *_page_fns("note")]
          if real_note else ["function note(){}"]),
    ]
    return [
        "let S={month:null,type:null,cost:null,calday:null}, LOADED={};",
        "let READ_NOTE=null;",
        "let down=false;",
        "async function fetch(url){",
        "  if(down) return {ok:false,status:503};",
        "  const qs=new URLSearchParams(url.split('?')[1]||'');",
        "  const m=qs.get('month');",
        "  return {ok:true,json:async()=>({month_range:['2026-09','2026-08','2026-01'],",
        "    months:['2026-09'],selected_month:m==='current'?'2026-09':m,trade_type:'all',",
        "    stats:{}})};",
        "}",
        *banner, "function staleServerCheck(){} function draw(){}",
        "function esc(s){return String(s);}",
        *consts,
        *_page_fns("stateQuery", "pinDayMonth", "load"),
    ]


def test_a_good_read_takes_down_the_banner_a_failed_read_raised():
    """Reviewer finding D1. "Could not read state: HTTP 503" is a `bad` note, which
    by design never dismisses itself, and nothing else took it down: after the
    server came back and the next control read fine, the banner still said the
    read failed, over figures that had just loaded. A good read now retires it, and
    only it: a newer note (a Sync's refusal, say) stays for its reader.
    """
    out = _node_run([
        *_load_harness(real_note=True),
        "const shown=()=>msg.className.split(' ').includes('show')?msg.innerHTML:null;",
        "down=true; await load(); const failed=shown();",
        "down=false; await load(); const recovered=shown();",
        "note('Sync failed: refused','bad'); await load(); const other=shown();",
        "down=true; await load(); note('Sync failed: later','bad');",
        "down=false; await load(); const newer=shown();",
        "console.log(JSON.stringify({failed,recovered,other,newer}));",
    ])
    assert out["failed"] == "Could not read state: HTTP 503"
    assert out["recovered"] is None, "the failure banner outlived a good read"
    assert out["other"] == "Sync failed: refused", "a good read took down another note"
    assert out["newer"] == "Sync failed: later", (
        "a good read took down a note raised after the failure it was retiring")


def test_a_month_named_only_by_the_linked_day_survives_the_day_and_a_failed_read():
    """Reviewer finding C. `#tab=calendar&calday=2026-01-16` has no month key, and
    stateQuery asks for the day's month, so January's figures load. The month
    lived nowhere else: press Previous period against a 503 and the rollback
    (LOADED, which recorded S.month as null) put back "the current month" over
    January's figures, so the URL became `#tab=calendar`, a reload opened the
    current month, and the next good control loaded it. On the real-journal copy it
    happens with no failure at all: January 2026 holds no fills, so draw() heals
    the day away on the first render and leaves January's figures under a URL
    that means the current month. The month a read was asked for is now pinned as
    S.month once its figures are in hand, so the day can go and the month stays.
    """
    out = _node_run([
        *_load_harness(),
        "S.calday='2026-01-16'; await load();",
        "const landed=stateQuery();",
        # The day heals away (no fills), or the reader clears it.
        "S.calday=null; const dayGone=stateQuery();",
        # Previous period, as its handler writes it, against a failed read.
        "S.calday='2026-01-16'; await load();",
        "S.calday=null; S.month='2025-12'; down=true; await load();",
        "const rolledBack=stateQuery();",
        # A day in the current month keeps the default spelling of that month.
        "down=false; S={month:null,type:null,cost:null,calday:'2026-09-18'};",
        "await load(); const current=S.month;",
        "console.log(JSON.stringify({landed,dayGone,rolledBack,current}));",
    ])
    assert out["landed"] == "month=2026-01"
    assert out["dayGone"] == "month=2026-01", (
        "without the day the page asks for the current month over January's figures")
    assert out["rolledBack"] == "month=2026-01", (
        "a failed read rolled the page back to a month it was not showing")
    assert out["current"] is None


def test_an_unknown_cost_key_in_the_hash_falls_back_to_the_default():
    """L42: `#cost=BOGUS` reached the server and rendered a scope with no chip lit.
    Validated like the tab and the theme: an unknown key is
    dropped, and a hash naming no known key means the server's default (null).
    """
    moves = _run_hash_handler([
        ("", "#tab=costs&cost=BOGUS"),
        ("", "#tab=costs&cost=opt&cost=BOGUS&cost=0DTE"),
        ("", "#tab=costs&cost=CASH"),
    ])
    assert [m["cost"] for m in moves] == [None, ["OPT", "0DTE"], ["CASH"]]


def test_serves_path_defaults_do_not_poison_other_subcommands():
    """serve's None-path defaults must stay on serve.

    Overriding the shared parent parsers' defaults with set_defaults mutates
    the shared action objects, so `serve` setting archive=None reached every
    subcommand built from the same parents: `optjournal ingest` -- and the
    nightly cron's `sync` -- crashed on `None.glob(...)`. Found by running
    the command, not by the suite, which never parses these subcommands
    without explicit paths. Now it does.
    """
    from optjournal.cli import build_parser

    ap = build_parser()
    assert ap.parse_args(["ingest"]).archive == DEFAULT_ARCHIVE
    assert ap.parse_args(["ingest"]).db == DEFAULT_DB
    assert ap.parse_args(["sync", "0"]).archive == DEFAULT_ARCHIVE
    assert ap.parse_args(["statements"]).db == DEFAULT_DB
    # And serve keeps its deliberate None, which is what --demo relies on.
    assert ap.parse_args(["serve"]).archive is None
    assert ap.parse_args(["serve"]).db is None


def test_positions_table_shows_the_side_column():
    """Long/Short straight from IBKR's snapshot `side` field -- explicit,
    not left to the reader inferring it from a signed quantity."""
    js = _code_only(_js())
    assert "<th>side</th>" in js, "side column header missing"
    assert "pos.side" in js, "side cell not bound to the snapshot field"


def test_lifecycle_event_labels_are_contextual_inside_their_card():
    """Within its own card, an event that merely repeats the card's shape is
    captioned Opened/Closed; an event carrying new information (a Roll, a
    different shape) keeps its full name. Presentation only -- g.label is
    unchanged in the payload, and the calendar drill-down (no card context)
    still shows the full name."""
    js = _code_only(_js())
    assert "g.label===lc.label?'Opened'" in js.replace(" ", "")
    assert "g.label===lc.label+'close'?'Closed':g.label" in js.replace(" ", "")


# ---------------------------------------------------------------- UI defect pins
#
# Eight rendering defects, each pinned by the narrowest assertion that would
# have failed before its fix. Four were invisible to the existing suite because
# they lived in CSS, which nothing here had ever read -- hence _css().


def _css() -> str:
    """The stylesheet, wherever it lives.

    Reads `static/app.css` now that the rules have moved out of page.html's
    `<style>` block. Deliberately still ONE helper: thirteen layout assertions call
    it, and they exist because four real defects lived in CSS that nothing had ever
    read -- so the extraction had to keep the rules reachable through a single seam
    rather than through thirteen splits on markup.
    """
    return (
        ROOT / "src" / "optjournal" / "static" / "app.css"
    ).read_text(encoding="utf-8")


def _fn(name: str) -> str:
    """One render function's source, so a pin cannot be satisfied elsewhere."""
    js = _code_only(_js())
    start = js.index(f"function {name}(")
    nxt = js.find("\nfunction ", start + 1)
    return js[start : nxt if nxt != -1 else len(js)]


def test_header_cluster_right_aligns_and_groups_its_icons():
    """`align-items` is pinned at BOTH levels, each against its own bug.

    `.hdr-actions` is a ROW: the view-options button and the two icon buttons
    side by side, sharing the header with the period, whose 26px figure sets the
    row's height. Under `stretch` the icons would grow to it; under `flex-end`
    they would sink to its baseline. `flex-start` pins them where the title is.
    (As a COLUMN this rule once wanted `flex-end`, for a different reason: the
    icons' explicit width opted out of `stretch` and landed them hard left. That
    layout is gone -- stacked, the groups set the header's height on their own
    and read as unrelated.)

    `#ccywrap` is pinned because `.ccytog` has no width, so under the default
    `stretch` it inflated to its container, leaving the rounded border running
    past the active button with dead space inside it. It used to be right-aligned
    under the header's actions and is now left-aligned in the view-options panel;
    the two values happen to match today, and the test says so rather than
    claiming a difference that no longer exists.
    """
    css = _css().replace(" ", "").replace("\n", "")
    actions = css.split(".hdr-actions{")[1].split("}")[0]
    assert "align-items:flex-start" in actions, (
        "the actions row is back to flex-end, so the icon buttons align with "
        ".ccynote and move whenever a restated total appears"
    )
    assert "flex-direction:column" not in actions, (
        "the actions are stacked again, which is the three-deep pile that set the "
        "header's height and read as three unrelated controls"
    )
    # Inside the view-options panel the toggle is left-aligned with the Trade
    # type control above it, so the value moved from flex-end to flex-start. What
    # the assertion protects did not move: `.ccytog` has no width, and under the
    # default `stretch` it inflates to its column with dead space inside the
    # border. Any explicit alignment prevents that; this one also lines it up.
    assert "align-items:flex-start" in css.split("#ccywrap{")[1].split("}")[0], \
        "the currency toggle will stretch to its column's width again"
    assert ".hdr-icons{display:flex" in css
    # Both icons in the row wrapper, or they stack again. Searched in the whole
    # page rather than after `</style>`: that split existed only to skip PAST the
    # embedded stylesheet, and the rules now live in static/app.css, so there is
    # no CSS left in here for a marker string to collide with.
    icons = page_html().split('class="hdr-icons"')[1].split("</div>")[0]
    assert 'id="sync"' in icons and 'id="cog"' in icons


def _page_stmt(name: str) -> str:
    """One top-level `const` of the page, however many lines its expression runs."""
    found = re.search(rf"^const {name}=.*?;$", _code_only(_js()), re.M | re.S)
    assert found, f"no top-level const {name} in the page"
    return found.group(0)


def test_a_fill_row_shows_its_cash_flow_signed_and_without_the_pnl_colours():
    """An STO row read "+€380.07" in green beside "Realised —": premium received
    looked like profit. A fill's cash flow keeps its sign and the text colour;
    green and red are left to P&L."""
    out = _node_run([
        f"import {{esc,money,cls,strike,dayLabel}} from '{_static('format.js')}';",
        # The base currency on screen, no restatement: `cash` is `money` in EUR.
        "const DISP=()=>'EUR', conv=v=>v==null?null:Number(v);",
        "const cash=(v,d)=>money(conv(v),DISP(),d);",
        *(_page_stmt(n) for n in ("isNativeCharge", "moneyOf", "amountOf")),
        _fn("actClass"), *_page_fns("actLabel", "contractChips", "legRow"),
        "const leg=(bs,oc,base)=>({buy_sell:bs,open_close:oc,underlying_symbol:'CRWD',",
        "  strike:220,expiry:'2026-11-20',put_call:'P',quantity:-1,avg_price:4.23,",
        "  currency:'USD',money:{proceeds:{base,native:null,ccy:null}}});",
        "const flow=html=>html.match(/<span ([^>]*)>([^<]*)<\\/span>\\s*<\\/div>$/);",
        "const [,sold,soldText]=flow(legRow(leg('SELL','O',380.07)).trim());",
        "const [,bought,boughtText]=flow(legRow(leg('BUY','C',-537.88)).trim());",
        "console.log(JSON.stringify({sold,soldText,bought,boughtText}));",
    ])
    assert (out["soldText"], out["boughtText"]) == ("+€380.07", "−€537.88")
    for attrs in (out["sold"], out["bought"]):
        assert not re.search(r"\b(pos|neg)\b", attrs), (
            f"a fill's cash flow is coloured as P&L: {attrs}")


def test_the_drilldown_leg_row_gets_a_sixth_grid_column():
    """legRow emits six children when `extra` is passed (the calendar
    drill-down wedges a strategy label in), and .leg declares five columns --
    so the sixth child, the proceeds figure, wrapped onto a second row and
    left-aligned under the 52px action column, away from the price it belongs
    beside. The variant carries the extra track so Trades rows keep exactly
    five and gain no stray gap.
    """
    css = _css().replace(" ", "").replace("\n", "")
    base = css.split(".leg{")[1].split("}")[0]
    assert base.count("auto") == 3, "base .leg should stay a five-column grid"
    ctx = css.split(".leg.ctx{")[1].split("}")[0]
    assert ctx.count("auto") == 4, "the drill-down variant needs a sixth track"
    # Compared against the space-stripped source, so the class literal's own
    # leading space is gone here too.
    assert '"leg${extra?\'ctx\':\'\'}"' in _fn("legRow").replace(" ", ""), \
        "legRow must tag the six-child variant or the CSS never applies"


def test_the_positions_side_cell_has_a_colour_rule_that_matches():
    """The only buy/sell rules were compound (.act.buy / .act.sell), so the
    bare <td class="sell"> the table emitted matched nothing and Long/Short
    both rendered default white -- colour coding the markup asked for and
    never got. Scoped to .side so the hue cannot leak onto other elements.
    """
    css = _css().replace(" ", "").replace("\n", "")
    assert ".side.buy{color:" in css and ".side.sell{color:" in css
    assert 'class="side${String(pos.side)' in _fn("positions").replace(" ", "")


def test_position_group_subtotal_sits_under_the_value_column():
    """The subtotal sums position_value_base, so it belongs in `value`. It used
    to ride a colspan=8 label into the last column, under `record`, four columns
    from the figures it totals.

    The arithmetic is DERIVED from the header row rather than hardcoded. The
    hardcoded form failed merely because a column was added (the `trend`
    miniature), which says nothing about whether the subtotal still lines up --
    the thing actually worth guarding. Now it fails only when the alignment
    genuinely breaks.
    """
    body = _fn("positions").replace(" ", "").replace("\n", "")
    headers = re.findall(r"<th[^>]*>(.*?)</th>", _fn("positions"))
    total = len(headers)
    value_at = next(i for i, h in enumerate(headers) if h.strip() == "value")
    grp = body.split('<trclass="grp">')[1].split("</tr>")[0]
    assert f'colspan="{value_at}"' in grp, (
        f"the label span must cover the {value_at} column(s) that precede `value`"
    )
    assert f'colspan="{total - value_at - 1}"' in grp, (
        "the trailing span must cover every column after `value`"
    )
    assert f'colspan="{total}"' not in grp, "the label must not span the whole row"


def test_the_chart_axis_follows_the_display_currency():
    """Tick values come from realized_base, so labelling them with num() left
    the axis in the base currency while the headline, the cards and every dot
    tooltip on the same chart restated -- the one figure on the page that
    ignored the toggle, and it carried no symbol to admit which currency it
    meant. Both money charts draw their axis through `yTicks`.
    """
    for drawn in ("chart", "navChart"):
        assert "yTicks(lo,hi,sy," in _fn(drawn), f"{drawn} draws its own axis"
    ticks = _fn("yTicks").replace(" ", "")
    assert "text-anchor=\"end\">${cash(v,0)}" in ticks, "axis ticks not restated"
    assert "${num(v,0)}" not in ticks


def test_dashboard_commission_reads_the_same_as_the_tables():
    """The same all-time figure read "-EUR26.25" on the Dashboard card and
    "EUR26.25" in the Annual and Month tables, so cross-checking one against
    the other required knowing each surface's sign convention.

    Agreement is now structural rather than coincidental: all three read one
    helper, so a change to the basis cannot land on one surface only. That is
    a stronger guarantee than the identical-expression assertion this replaced,
    which passed only while the three call sites happened to be spelled alike.

    The two tables reach it through `statsRow`, which is a further step in the
    same direction -- they no longer spell the row out at all, so they cannot
    spell it differently. What matters is that no surface computes the figure its
    own way, which is what the negative assertion below pins.
    """
    js = _code_only(_js()).replace(" ", "").replace("\n", "")
    assert "constchargeOf=(nat,ccy,base)=>isNativeCharge(nat,ccy)" in js, \
        "the shared charge helper is gone"
    # The Dashboard card reads the payload key directly; both tables render
    # through `statsRow`, which is the only place a stats row's cells exist.
    assert "chargeMo(s.commissions)" in _fn("tileRegistry").replace(" ", ""), \
        "the dashboard card does not use the shared helper"
    row = _fn("statsRow").replace(" ", "").replace("\n", "")
    assert "chargeMo(s.commissions)" in row, \
        "statsRow does not use the shared helper, so both tables bypass it"
    for fn in ("dashboard", "annual", "monthlyTable", "statsRow"):
        body = _fn(fn).replace(" ", "").replace("\n", "")
        assert "cash(Math.abs(s.commissions.base))" not in body, \
            f"{fn} bypasses the helper and can drift from the others"
    # Neither table may re-derive a commission cell of its own: one row renderer
    # is the whole point, and a second `<td>` carrying commission would be a
    # second answer.
    for fn in ("annual", "monthlyTable"):
        assert "commissions" not in _fn(fn), \
            f"{fn} reads commissions directly again instead of through statsRow"
    # Magnitude, not sign: the tint went with the sign it no longer shows.
    assert "cls(s.commissions.base)" not in _fn("tileRegistry").replace(" ", "")


def test_commission_shows_the_charge_when_the_reader_is_in_that_currency():
    """Commission is billed and debited in one currency -- IBKR takes dollars
    for a US option, never euros. `commissions_base` is an accounting
    translation, so restating it into a display currency round-trips a USD
    charge through two different rates (its own trade-date rate to EUR at
    ingest, one snapshot rate back out) and does not return: $6.9652 billed
    read $7.0021 on screen.

    The native figure is exact but unaddable, so it is used only when the
    display currency IS the currency charged; a scope spanning currencies
    serves null and the display falls back to the restatement.
    """
    js = _code_only(_js()).replace(" ", "").replace("\n", "")
    # The gate is currency identity, not merely presence of a native figure.
    assert "constisNativeCharge=(nat,ccy)=>nat!=null&&ccy===DISP()" in js
    # money(), not cash(): a native amount must NOT be passed through conv(),
    # which would reintroduce the round trip the native figure exists to avoid.
    assert "money(Math.abs(nat),ccy):cash(Math.abs(base))" in js
    assert "cash(Math.abs(nat)" not in js

    # One entry point now, not a wrapper per figure: `moneyOf` applies the rule
    # to any Money-shaped key, so a new gated figure needs no new helper and
    # cannot arrive with a subtly different rule of its own.
    assert "constchargeMo=mo=>mo==null?cash(null):chargeOf(mo.native,mo.ccy,mo.base);" in js
    assert "chargeMo(s.commissions)" in _fn("tileRegistry").replace(" ", "").replace("\n", "")


def test_net_pnl_is_shown_as_realised_not_restated(state):
    """The headline number took the same treatment as commission, and the error
    it was carrying was far larger.

    IBKR books each episode's realised P&L in the currency it settled in, and
    stores that native figure alongside the base translation. Restating the base
    sum into a display currency sends every episode on a round trip -- its own
    date's rate out, one snapshot rate back -- so the figure drifted by
    $1.62 on this account's Net P&L, against $0.03 on its commission. The
    dashboard leads with that number.
    """
    pnl = state["stats"]["net_pnl"]
    assert set(pnl) == {"base", "native", "ccy"}
    # Every closed option episode on this account settled in USD, so the gate
    # answers rather than withholding.
    assert pnl["ccy"] == "USD"
    assert pnl["native"] is not None
    # The two readings are close but NOT equal -- if they were, the conversion
    # would be a no-op and this test would prove nothing.
    assert pnl["native"] != pytest.approx(pnl["base"])

    # Averages divide both halves by the same count, so an average can never be
    # an exact numerator over a restated denominator.
    win = state["stats"]["avg_win"]
    if win is not None and win["native"] is not None:
        assert win["ccy"] == pnl["ccy"]

    # Daily rows carry it too, so the calendar and the chart agree with the card.
    days = [d for d in state["stats"]["days"] if d["realized"]["base"]]
    assert days, "fixture has no day with realised P&L"
    for day in days:
        assert set(day["realized"]) == {"base", "native", "ccy"}

    # And the page shows it through the one rule.
    js = _code_only(_js()).replace(" ", "").replace("\n", "")
    assert "moneyOf(s.net_pnl)" in js
    assert "cash(s.net_pnl" not in js, "a display site bypasses the rule"


def test_a_charge_is_displayed_through_the_one_money_rule():
    """`chargeFig` is the single display path for every `Charge` on the Costs tab,
    so it must go through `moneyOf`, or a cost is shown by a second rule that can
    disagree with every other cash figure on the page."""
    js = _code_only(_js()).replace(" ", "").replace("\n", "")
    assert "moneyOf(ch)" in js


def test_the_page_has_exactly_one_native_first_rule():
    """`natCash(v, rate)` was a second implementation of native-first display,
    surviving beside `chargeOf` for the Positions tab. Two hops rather than one:
    it multiplied the native by the row's rate to reach base, then applied the
    display rate -- so a USD figure shown under a USD toggle round-tripped
    through EUR. That is lossless only while the display rate happens to be the
    row's rate inverted, which holds on a single-snapshot single-currency
    account and stops holding the moment positions span report dates.

    Money.at_rate carries the native, so the display uses it verbatim. One
    concept, one implementation.
    """
    js = _code_only(_js()).replace(" ", "").replace("\n", "")
    assert "natCash" not in js, "a second native-first converter is back"
    for key in ("pos.value", "pos.cost_basis", "pos.unrealized"):
        assert f"moneyOf({key})" in js, f"{key} does not route through the rule"
    # The raw columns stay in the payload (the row IS the snapshot record) but
    # the page must not reach past the Money to reach them.
    for raw in ("pos.position_value_base", "pos.cost_basis_money",
                "pos.fifo_pnl_unrealized"):
        assert raw not in js, f"the page reads {raw} instead of its Money"


def test_the_calendar_pills_describe_the_month_on_the_grid():
    """Under "All time" the payload's days span the account while the grid can
    draw only one month, so the pills described a scope the grid could not
    account for -- on the demo journal, a blank August beside "Green days 7".
    The grid now lands on the newest month that HAS a day, and the pills are
    derived from the days actually on it, which for a specific month
    reproduces green_days/red_days exactly.
    """
    cal = _fn("calendar")
    assert "s.green_days" not in cal and "s.red_days" not in cal, \
        "pills read the period-wide counts again"
    flat = cal.replace(" ", "").replace("\n", "")
    assert "shown.filter(dy=>dy.realized.base>0).length" in flat
    assert "shown.filter(dy=>dy.realized.base<0).length" in flat
    # The fallback is the newest ACTIVE month, not the newest month of the
    # account's life -- month_range[0] is only the last resort.
    assert "active[active.length-1]" in flat


def test_strike_keeps_a_half_and_stays_bare_when_whole():
    """A strike is an identifier as much as a number: 267.5 and 268 are
    different contracts, and num(v,0) rounded one into the other. Latent on
    this account only because every strike it has held is whole -- which is
    also why whole strikes must keep rendering bare rather than being padded
    to two places for the rare half.
    """
    source = (
        ROOT / "src" / "optjournal" / "static" / "format.js"
    ).read_text(encoding="utf-8")
    assert "export function strike" in source, "the strike helper is gone"
    assert "Number.isInteger(amount)" in source
    leg = _fn("contractChips").replace(" ", "")
    assert "${strike(ctr.strike)}" in leg, "a contract no longer formats its strike"
    assert "num(ctr.strike,0)" not in leg, "the rounding call survives"


def test_a_leg_falls_back_to_its_own_symbol_for_display():
    """A stock leg's underlying is the stock, so a blank underlying_symbol must
    not blank the contract cell -- it rendered as empty space beside a real
    position on the synthetic journal.
    """
    leg = _fn("contractChips").replace(" ", "")
    assert "esc(ctr.underlying_symbol||ctr.symbol||'')" in leg


def test_proceeds_and_friction_follow_the_same_charge_rule_as_commission():
    """Premium and friction are cash in a contract's own currency, so they take
    the treatment commission takes: exact when one currency accounts for the
    figure, restated when mixed. Routed through the same chargeOf() so a change
    to the rule cannot reach one figure and miss another.
    """
    js = _code_only(_js()).replace(" ", "").replace("\n", "")
    # A leg is the one payload shape still carrying the triple flat, so it
    # reaches chargeOf directly rather than through moneyOf. Both paths ask the
    # SAME question -- `isNativeCharge` -- which is the property that stops a
    # change reaching one figure and missing another. moneyOf keeps the sign and
    # chargeOf drops it, which is the only difference between them.
    # There is now exactly ONE entry point. `legProceedsOf` existed only because
    # a leg carried its triple flat; the leaf now carries a Money too, so every
    # display site in the page goes through `moneyOf`.
    assert "legProceedsOf" not in js, "the second entry point is back"
    assert "constmoneyOf=mo=>mo==null?cash(null):isNativeCharge(mo.native,mo.ccy)" in js, \
        "moneyOf no longer asks the shared as-charged rule"
    card = _fn("tileRegistry").replace(" ", "").replace("\n", "")
    assert "moneyOf(s.open_premium)" in card
    assert "cash(s.open_premium.base)}</b>" not in card, "tile bypasses the rule"
    assert "moneyOf(l.money.proceeds)" in _fn("legRow").replace(" ", "")


# --------------------------------------------------------------------------
# event annotations
# --------------------------------------------------------------------------

def _event(label, *legs, at="2026-07-24 10:35:01", **money):
    """One lifecycle event in the shape strategies.py actually emits."""
    return {
        "label": label,
        "first_fill_at": at,
        "orders": [{"legs": list(legs)}],
        "proceeds": money.get("proceeds"),
        "commission": money.get("commission"),
        "realized_pnl": money.get("realized_pnl"),
    }


def _leg(strike, right, side, oc, qty, price):
    return {
        "strike": strike, "put_call": right, "buy_sell": side,
        "open_close": oc, "quantity": qty, "avg_price": price,
    }


def test_an_events_kind_comes_from_its_legs_not_its_label():
    """The label is prose meant for a human ("Short put close"), so matching on
    it would break the moment classify() rewords. A ROLL is the case that
    matters: it closes and opens in one act, so neither marker alone describes
    it, and colouring it as an open or a close would misreport which.
    """
    lifecycle = {"events": [
        _event("Short put", _leg(270, "P", "SELL", "O", -3, 5.24)),
        _event("Short put close", _leg(270, "P", "BUY", "C", 3, 2.60),
               at="2026-08-03 09:55:23"),
        _event("Roll", _leg(420, "C", "BUY", "C", 1, 1.10),
               _leg(410, "C", "SELL", "O", -1, 2.30), at="2026-08-10 11:00:00"),
    ]}
    kinds = [row["kind"] for row in replay_mod._annotations(lifecycle, [])]
    assert kinds == ["open", "close", "roll"]


def test_an_opening_event_reports_no_realised_pnl():
    """The episode layer reports 0.0 on an opening event, and a card reading
    "realised $0.00" beside an opening credit invites the reader to conclude the
    trade made nothing rather than that it has not finished.
    """
    zero = {"base": 0.0, "native": None, "ccy": None}
    lifecycle = {"events": [
        _event("Short put", _leg(270, "P", "SELL", "O", -3, 5.24),
               realized_pnl=zero),
    ]}
    assert replay_mod._annotations(lifecycle, [])[0]["realized"] is None

    closed = {"events": [
        _event("Short put close", _leg(270, "P", "BUY", "C", 3, 2.60),
               realized_pnl={"base": 684.59, "native": 787.86, "ccy": "USD"}),
    ]}
    got = replay_mod._annotations(closed, [])[0]["realized"]
    assert got is not None and got["native"] == 787.86, (
        "the control: a CLOSING event must keep its realised figure"
    )


def test_annotations_carry_the_delta_an_event_changed():
    """What a roll is judged by. The opening event reports None -> x because
    there was no position to have a delta.
    """
    lifecycle = {"events": [
        _event("Short put", _leg(270, "P", "SELL", "O", -3, 5.24)),
        _event("Short put close", _leg(270, "P", "BUY", "C", 3, 2.60),
               at="2026-08-03 09:55:23"),
    ]}
    # Hourly marks, keyed by each bar's close: the 10:30 bar, stamped 11:30,
    # holds the 10:35 sale, and the 09:30 bar of 08-03 (10:30) the 09:55 buyback.
    marks = [[epoch_et("2026-07-24 10:30:00"), 0.0, None],
             [epoch_et("2026-07-24 11:30:00"), 0.0, 0.52],
             [epoch_et("2026-07-31 16:00:00"), 700.0, 0.32],
             [epoch_et("2026-08-03 10:30:00"), 792.0, None]]
    rows = replay_mod._annotations(lifecycle, marks)
    assert (rows[0]["delta_before"], rows[0]["delta_after"]) == (None, 0.52)
    assert (rows[1]["delta_before"], rows[1]["delta_after"]) == (0.32, None)


def test_an_event_without_a_timestamp_is_dropped():
    """It could not be placed on the timeline, and defaulting it to the epoch
    would put it at the far left of every chart as if it happened first.
    """
    lifecycle = {"events": [
        _event("Short put", _leg(270, "P", "SELL", "O", -3, 5.24), at=None),
    ]}
    assert replay_mod._annotations(lifecycle, []) == []


def test_a_stat_cards_note_is_a_hoverable_element_not_a_title_attribute():
    """Two failures this excludes, and the second was shipped.

    A visible grey line under every figure is the clutter this removed -- the
    same six words ("closed round trips") appeared on five cards.

    But the first fix used a `title` attribute, and a native tooltip waits one
    to two seconds, is trivially missed and does not exist on a touch device --
    so the note was reported as simply gone. A real element appears instantly,
    stays in the DOM for a screen reader, and is markup this test can read.
    """
    card = _fn("statCard").replace(" ", "").replace("\n", "")
    assert '<divclass="tip">${esc(note)}</div>' in card, (
        "the note no longer reaches a hoverable element"
    )
    assert 'title=' not in card, (
        "back to a native title tooltip, which is the mechanism that failed to "
        "surface the note at all"
    )
    # The trigger clause alone, not the whole class attribute. Pinning the full
    # string made this fail the moment `statCard` grew a fifth parameter for a
    # card-level class (`.stat.lead`), which has nothing to do with tooltips --
    # the invariant here is that `tipped` is driven by `note` and by nothing else.
    assert "${note?'tipped':''}" in card, "no tooltip trigger class"
    assert 'class="stat' in card, "the tile is no longer a .stat"
    assert 'tabindex="0"' in card, (
        "not focusable, so the note is reachable by mouse only"
    )
    assert "class=\"k${note?'hint':''}\"" in card, (
        "no hint class, so a card with a tooltip looks identical to one without"
    )


def test_a_tooltip_is_hidden_until_hovered_or_focused():
    """The note lives in the DOM, so if the reveal rules ever go it renders as a
    visible block on every card -- worse than the clutter it replaced.
    """
    css = _css().replace(" ", "").replace("\n", "")
    assert "visibility:hidden" in css and ".tip{" in css, "the tip is not hidden"
    for trigger in (".tipped:hover>.tip", ".tipped:focus>.tip",
                    ".tipped:focus-within>.tip"):
        assert trigger.replace(" ", "") in css, f"no reveal on {trigger}"
    assert ".tip{position:absolute" in css, (
        "a static tip would change the card's height when shown and shift the grid"
    )


def test_commission_is_tinted_as_a_cost_and_sized_like_its_neighbours():
    """Two separate defects on one card. It is displayed as a magnitude, so an
    untinted figure among green ones reads as unfinished rather than neutral --
    commission is never a gain, so the tint is unconditional. The SIZE is not:
    an unconditional `sm` made it the only card permanently smaller than its
    neighbours, which reads as a different typeface. Long figures shrink, by the
    same length rule Net P&L uses.
    """
    dash = _fn("tileRegistry").replace(" ", "").replace("\n", "")
    assert "'neg'+(String(chargeMo(s.commissions)).length>10?'sm':'')" in dash, (
        "the Commissions card lost its cost tint or its conditional sizing"
    )
    assert "'smneg'" not in dash, "back to an unconditional small size"


def test_the_open_pill_counts_positions_not_contracts():
    """A strangle is one position holding two contracts. Reading open_episodes
    here made the Dashboard say 5 while the Positions tab showed 3 cards.
    """
    dash = _fn("dashboard").replace(" ", "").replace("\n", "")
    assert ">open<b>${s.open_positions}</b>" in dash, (
        "the open pill is not reading the position count"
    )
    assert ">open<b>${s.open_episodes}</b>" not in dash


def test_a_gain_carries_a_sign_glyph_and_not_only_a_hue():
    """Colour alone does not survive red-green colour blindness.

    Measured rather than assumed: --ok against --bad separates by ΔE 2.4 under
    deuteranopia, so a gain and a cost rendered in the two of them are the same
    colour to roughly 8% of men. Simulated over the real page, "Net P&L
    +€1,451.99" and "Commissions €9.72" came out an identical lilac, which is
    the whole reason the glyph exists.

    Pinned at the two places that must agree: `cls()` has to emit the marker,
    and the stylesheet has to turn it into a character.
    """
    formatter = (
        ROOT / "src" / "optjournal" / "static" / "format.js"
    ).read_text(encoding="utf-8")
    assert '"pos signed"' in formatter and '"neg signed"' in formatter, (
        "cls() no longer marks signed values, so no gain gets a + and the sign "
        "is carried by hue alone again"
    )
    css = _css().replace(" ", "").replace("\n", "")
    assert '.pos.signed::before{content:"+"}' in css, (
        "the + glyph is gone from the stylesheet"
    )


def test_a_cost_tint_is_never_given_a_minus_it_did_not_earn():
    """The counterpart, and the reason the glyph is not simply `.neg::before`.

    Commissions and Losing Trades are tinted --bad while holding a POSITIVE
    number: there the red means "this is a cost", not "this is below zero".
    A blanket rule over .neg would render €9.72 of commission as "−€9.72" and
    assert something false. money() already emits its own minus for genuinely
    negative values, so .neg must stay glyph-free on both counts.
    """
    css = _css().replace(" ", "").replace("\n", "")
    assert ".neg.signed::before" not in css and ".neg::before{content" not in css, (
        "a minus is being prefixed to .neg, which double-signs a real loss "
        "(money() already renders one) and mislabels the cost cards as negative"
    )
    stats = _fn("statsPanel") if "function statsPanel(" in _code_only(_js()) else _js()
    assert "'neg '+(String(chargeMo(s.commissions))" in stats.replace("\n", ""), (
        "the Commissions card no longer hardcodes its tint; if it now routes "
        "through cls() it will grow a + on a positive cost"
    )


def test_a_sign_tint_outranks_the_default_colour_of_the_element_it_lands_on():
    """A tint that loses the cascade is a silent no-op, and four had shipped.

    `.pill b{color:var(--fg)}` is specificity (0,1,1); `.pos`/`.neg` are (0,1,0).
    So every pill rendering `<b class="${cls(v)}">` came out --fg with no hue --
    open premium, Month P/L, book value and best month, all four of them.
    Measured in a browser rather than reasoned about: the `<b>` computed
    rgb(245,234,217) instead of rgb(79,209,160), while the `+` glyph from
    `.pos.signed::before` still appeared, so the number carried a sign with no
    colour beside unsigned neighbours.

    Same class of defect as the dead grid rules: a well-formed declaration under
    a selector that cannot reach the element. Nothing was broken enough to
    notice.

    The check is structural, not a hex comparison. For every element whose class
    is composed by `cls()`, find any rule that sets `color` on that element via a
    DESCENDANT selector, and require the stylesheet to qualify `.pos`/`.neg` at
    least as specifically. Only `color` matters -- `.pill b`'s font-weight is
    meant to be unconditional, and a tint should not change the weight.

    Does NOT use `_css().replace(" ","")`, the idiom the other layout tests use,
    and that is the point: stripping whitespace destroys the descendant
    combinator, so `.tab` and `.ta b` become one string. The first version of
    this test did exactly that and reported three rules that do not exist
    (`.ta b`, `.su b`, `.rscru b` -- slices of `.tab`, `.sub`, `.rscrub`) while
    it could not have seen a real `.pill b` either.
    """
    tags = {
        match.group(1)
        for match in re.finditer(r"<([a-z]+) class=\"\$\{cls\(", page_html())
    }
    assert tags, "no element composes its class from cls() any more"

    rules = _css_rules()
    problems = []
    for selector, body in rules:
        if not re.search(r"(?<![-a-z])color\s*:", body):
            continue
        for one in (s.strip() for s in selector.split(",")):
            # `.pill b` -- a class, whitespace, then a bare tag the page tints.
            ancestor = re.fullmatch(r"(\.[a-z0-9_-]+)\s+([a-z]+)", one)
            if not ancestor or ancestor.group(2) not in tags:
                continue
            parent, tag = ancestor.group(1), ancestor.group(2)
            for sign in ("pos", "neg"):
                qualified = rf"{re.escape(parent)}\s+{tag}\.{sign}\b"
                if not any(re.search(qualified, sel) for sel, _ in rules):
                    problems.append(
                        f"`{parent} {tag}` sets color, so `.{sign}` on that {tag} "
                        f"loses the cascade -- add `{parent} {tag}.{sign}`"
                    )
    assert not problems, (
        "these sign tints render with no hue at all: " + "; ".join(problems)
    )


def _themes() -> dict[str, dict[str, str]]:
    """Every theme block in the stylesheet, as {selector: {name: hex}}.

    Comments are stripped PER BLOCK, after splitting, and the closing brace is
    matched as `\\n}` rather than the first `}` -- both learned by getting it
    wrong. `--dim2` carries a long explanatory comment mid-block, so stripping
    comments first swallowed the declaration after it, and a `}` inside that
    comment truncated the block. Either way the key silently vanished and the
    contrast check passed by measuring nothing.
    """
    return {
        selector: {
            # Keyed WITHOUT the leading dashes, so a caller asks for "dim2".
            name.lstrip("-"): value
            for name, value in re.findall(
                r"(--[a-z0-9]+)\s*:\s*(#[0-9a-fA-F]{6})",
                re.sub(r"/\*.*?\*/", "", body, flags=re.S),
            )
        }
        for selector, body in re.findall(
            r"^(:root[^{\n]*|\[data-theme=\"[a-z]+\"\])\{(.*?)\n\}",
            _css(), flags=re.S | re.M,
        )
    }


def _lum(hex_colour: str) -> float:
    parts = [int(hex_colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    chan = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in parts]
    return 0.2126 * chan[0] + 0.7152 * chan[1] + 0.0722 * chan[2]


def _ratio(fg: str, bg: str) -> float:
    a, b = _lum(fg), _lum(bg)
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


def test_muted_text_meets_wcag_aa_in_every_theme_on_every_surface():
    """--dim2 measured 3.31:1 on --bg and 3.02:1 on --panel2, against the 4.5:1
    that 12px body text requires, and it dressed the footer and every
    explanatory caption -- the prose a newcomer reads first.

    Computed rather than pinned to a hex, so re-tuning a palette is free while
    regressing legibility is not -- and run over EVERY theme, because the moment
    a second palette existed this test's `re.search` was silently measuring only
    the first block in the file. A theme is a whole new set of these ratios, so a
    prettier ground that nobody can read must not be able to ship.
    """
    themes = _themes()
    assert len(themes) >= 2, (
        f"expected several theme blocks, found {sorted(themes)} -- the parser is "
        f"probably matching the wrong brace again"
    )
    for selector, palette in themes.items():
        for surface in ("bg", "panel", "panel2"):
            ratio = _ratio(palette["dim2"], palette[surface])
            assert ratio >= 4.5, (
                f"{selector}: --dim2 ({palette['dim2']}) is {ratio:.2f}:1 on "
                f"--{surface} ({palette[surface]}), below the 4.5:1 WCAG AA needs "
                f"for 12px text. Lighten --dim2 for that theme."
            )


def test_text_on_an_accent_fill_is_readable_in_every_theme():
    """A label sitting ON a filled control, which is not the same question as
    text on a surface and had never been asked.

    Asking it found two real failures the moment the palette became measurable:
    --onaccent was 4.31:1 on Leather's --accentlit2 (a defect that predated the
    themes entirely) and 4.18:1 on Oxblood's. The currency toggle's active label
    is what wears that pair.

    The gradient's DARKER stop is the binding case, since the label has to hold
    up across the whole fill rather than at its lightest point.
    """
    for selector, palette in _themes().items():
        for fg, bg in (("accentfg", "accent"), ("onaccent", "accentlit2"),
                       ("edfg", "edbg")):
            ratio = _ratio(palette[fg], palette[bg])
            assert ratio >= 4.5, (
                f"{selector}: --{fg} ({palette[fg]}) is {ratio:.2f}:1 on --{bg} "
                f"({palette[bg]}), below 4.5:1 -- that label sits directly on "
                f"that fill"
            )


def test_the_selected_tab_separates_from_an_unselected_one_in_every_theme():
    """A rail where the current destination does not stand out is a navigation bar
    that has stopped saying where you are.

    `.tab` at rest is TRANSPARENT and `.tab.on` fills with --accent, so the
    separation is the ratio between --accent and the ground the rail sits on,
    --bg. It was --panel2 while the tabs were a horizontal strip of filled
    buttons; the rail draws no fill until hover, because seven stacked panels
    read as seven cards rather than one list.

    Found by SCREENSHOT, not by arithmetic: every text-contrast figure passed
    while Admiralty's selected tab sat at 2.42:1 against its neighbours and read
    as barely selected. Leather managed 3.12 against --panel2, so 2.8 became the
    bar. Against --bg every theme clears it by more (Leather 3.43, Admiralty
    3.71, Ledger 4.00), which is the one thing the transparent rest state bought
    besides the lighter look.

    2.8 rather than any of those exactly, because this is a floor for a
    decorative separation rather than a legibility threshold, and pinning a theme
    to another theme's precise number would make retuning Leather fail
    everything else.
    """
    for selector, palette in _themes().items():
        ratio = _ratio(palette["accent"], palette["bg"])
        assert ratio >= 2.8, (
            f"{selector}: --accent ({palette['accent']}) is only {ratio:.2f}:1 "
            f"against --bg ({palette['bg']}), so a selected rail item barely "
            f"differs from an unselected one. Lighten --accent -- but check "
            f"--accentfg still clears 4.5 on it, the two pull opposite ways"
        )


def _washes() -> dict[str, dict[str, tuple[float, float, float, float]]]:
    """Every theme's translucent names, as {selector: {name: (r, g, b, alpha)}}."""
    return {
        selector: {
            name.lstrip("-"): tuple(float(part) for part in value.split(","))
            for name, value in re.findall(
                r"(--[a-z0-9]+)\s*:\s*rgba\(([^)]*)\)",
                re.sub(r"/\*.*?\*/", "", body, flags=re.S),
            )
        }
        for selector, body in re.findall(
            r"^(:root[^{\n]*|\[data-theme=\"[a-z]+\"\])\{(.*?)\n\}",
            _css(), flags=re.S | re.M,
        )
    }


def _over(top: tuple[float, ...], alpha: float, ground: str) -> str:
    """`top` at `alpha` over the hex `ground`, as a hex."""
    below = [int(ground[i : i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(t * alpha + b * (1 - alpha)):02x}"
                         for t, b in zip(top, below, strict=False))


def _hex_rgb(colour: str) -> tuple[int, int, int]:
    return (int(colour[1:3], 16), int(colour[3:5], 16), int(colour[5:7], 16))


#: The rule that mutes a Daily reading. Keyed on the cell NOT holding the dash for
#: a missing reading, which is the distinction the column is drawing; `.signed` used
#: to stand in for it and let a reading of 0.0 through at full strength.
_DAILY_MUTED = ".wtab td.wdaily:not(:has(>.dim))"


def test_the_watchlists_muted_daily_figure_meets_aa_in_every_theme():
    """L43: the Daily column is muted with `opacity` unless the reading is
    strengthening, and at .62 a loss read 3.55 to 3.70:1 on its row, with the
    dash for a missing reading at 2.85:1. The opacity is read from the rule and
    recomputed for both signs, and for the plain foreground a reading of zero wears,
    on every surface a row can sit on: the card, the hover ground, and the open row's
    gradient stops.
    """
    rules = {sel.strip(): body.replace(" ", "") for sel, body in _toplevel_rules()}
    assert "opacity" not in rules.get(".wtab td.wdaily", ""), (
        "the whole cell is dimmed, including the --dim dash for a missing reading")
    muted = re.search(r"opacity:([0-9.]+)", rules.get(_DAILY_MUTED, ""))
    assert muted, "the muted daily figure has no opacity rule to check"
    alpha = float(muted.group(1))
    for selector, palette in _themes().items():
        for sign in ("ok", "bad", "fg"):
            for surface in ("panel", "bg2", "seg1", "seg2"):
                seen = _over(_hex_rgb(palette[sign]), alpha, palette[surface])
                ratio = _ratio(seen, palette[surface])
                assert ratio >= 4.5, (
                    f"{selector}: --{sign} at opacity {alpha} reads {ratio:.2f}:1 on "
                    f"--{surface}, below AA for the 13px Daily figure")


def test_a_daily_reading_of_zero_is_muted_like_every_other_reading():
    """L54: the muting keyed on `.signed`, which `cls()` withholds from a figure that
    prints as zero (deliberately, because the hue and the "+" are both claims about a
    sign it does not have). So a reading of 0.0 was the one number in the column at
    full strength, wearing the emphasis this column keeps for a strengthening one.

    The rule now says what it always meant: a cell holding a reading rather than the
    dash for a missing one. Measured in headless Chromium with a 0.0 reading injected
    into the payload: the cell computed opacity 1 beside 0.85 on its neighbours, and
    0.85 now, with the dash still at 1 and a strengthening reading still at 1.
    """
    rules = {sel.strip(): body.replace(" ", "") for sel, body in _toplevel_rules()}
    assert "opacity" in rules.get(_DAILY_MUTED, ""), (
        "the Daily column is no longer muted by whether the cell holds a reading")
    assert not any("opacity" in body for sel, body in rules.items()
                   if sel == ".wtab td.wdaily.signed"), (
        "the muting is back on `.signed`, which a reading of 0.0 does not carry")
    # The dash is the only thing left out, and it is a `.dim` span (page.html
    # `wdash`), which is what the selector above names.
    assert 'wdash=why=>`<span class="dim"' in _code_only(_js()), (
        "the missing-reading dash is not a `.dim` child any more, so the rule above "
        "either mutes it or mutes nothing")
    # And the strengthening reading still wins, which here is source order.
    css = re.sub(r"/\*.*?\*/", "", _css(), flags=re.S)
    assert css.index(_DAILY_MUTED) < css.index(".wtab td.wdaily.strong"), (
        "the two selectors tie on specificity, so the muting rule must come first")


def test_the_0dte_tile_labels_meet_aa_on_their_washes_in_every_theme():
    """L43: "Points from SPX" and its neighbours sit on the pad's call or put wash
    over --bg2, and in --dim they read 4.45:1 on Leather's call wash. Measured
    against the wash as it composites, for whichever name the rule uses."""
    body = next(b for s, b in _toplevel_rules() if s.strip() == ".zread .zk")
    name = re.search(r"color:var\(--([a-z0-9]+)\)", body.replace(" ", ""))
    assert name, "the tile label's colour is not a theme name"
    washes = _washes()
    for selector, palette in _themes().items():
        for wash in ("callwash", "putwash"):
            *rgb, alpha = washes[selector][wash]
            ground = _over(tuple(rgb), alpha, palette["bg2"])
            ratio = _ratio(palette[name.group(1)], ground)
            assert ratio >= 4.5, (
                f"{selector}: --{name.group(1)} is {ratio:.2f}:1 on --{wash} over "
                f"--bg2, below AA for a 10px label")


def test_every_theme_declares_the_same_palette():
    """A theme is a SWAP, not a patch.

    A block that declares only some of the names inherits the rest from `:root`,
    so a half-written theme renders one palette's chrome on another's ground --
    silently, and only on whichever panels happen to use the missing names. That
    is exactly the bug the promotion pass fixed at the literal level, and it
    would walk straight back in through an incomplete block.
    """
    themes = _themes()
    base_selector = next(s for s in themes if s.startswith(":root"))
    base = set(themes[base_selector])
    assert len(base) > 30, f"the base palette looks truncated: {len(base)} names"
    for selector, palette in themes.items():
        if selector == base_selector:
            continue
        missing = base - set(palette)
        assert not missing, (
            f"{selector} does not declare {sorted(missing)}, so those names fall "
            f"through to {base_selector} and this theme renders another theme's "
            f"colours for them"
        )


def test_each_theme_is_visibly_distinct_from_the_default():
    """A THEME CAN BE WIRED PERFECTLY AND STILL SAY NOTHING, which every other
    check here is blind to.

    Measured after the first release: the theme then called "Oxblood" moved ZERO
    of its 48 colours more than 24/255 per channel away from Leather's. Parity
    passed (it declared every name), contrast passed, no literal escaped -- and it
    looked like clicking the chip had done nothing. Admiralty had the same defect
    in the two places a reader looks first: `--logo*` (the mark) and
    `--accentlit*` (the currency pill) were within 22/255 of Leather's brown, so
    the plate and the toggle stayed brown on a blue-black page. Both reported from
    the running app.

    So distinctness is a measured property now. The threshold is per-channel
    distance rather than a perceptual metric on purpose: it is crude, it needs no
    colour-science dependency, and it is enough to separate "a different palette"
    from "the same palette with rounding on it".

    KEY NAMES, not just an average: a theme could shift its ground and leave every
    control alone, which is precisely what happened. The ones checked here are the
    ones a reader identifies a theme by.
    """
    themes = _themes()
    base_selector = next(s for s in themes if s.startswith(":root"))
    base = themes[base_selector]

    def apart(a: str, b: str) -> int:
        return max(abs(int(a[i : i + 2], 16) - int(b[i : i + 2], 16))
                   for i in (1, 3, 5))

    def channel_order(colour: str) -> tuple[int, ...]:
        """Which channel dominates, as a rank. This is the HUE question.

        Absolute distance is the wrong test for a near-black ground: every --bg
        here sits within a few points of zero, so Leather's brown `#0a0806` and
        Admiralty's blue `#060910` are 10/255 apart while being obviously
        different colours. What separates them is WHICH channel leads -- red for
        the brown, blue for the slate. Measured on the ordering, so a dark surface
        is judged by its cast rather than by a distance it cannot reach.
        """
        chans = [int(colour[i : i + 2], 16) for i in (1, 3, 5)]
        return tuple(sorted(range(3), key=lambda i: -chans[i]))

    def spread(colour: str) -> int:
        """How far the leading channel sits above the trailing one.

        The saturation question, needed because DISTANCE ALONE IS NOT ENOUGH and
        the first version of this test proved it: the old Admiralty `--logo1`
        (#d9a05b) is 47/255 from Leather's #b3714a and passed comfortably, while
        the reported complaint was that the logo plate still looked brown. Both
        are brown -- one is a brighter brown. So a landmark must differ in hue or
        in saturation, not merely in brightness.
        """
        chans = [int(colour[i : i + 2], 16) for i in (1, 3, 5)]
        return max(chans) - min(chans)

    # The landmarks a reader identifies a theme by. Each must differ in CAST --
    # which channel leads -- or in how saturated it is. `--logo1` is the plate
    # behind the mark, `--accentlit1` the currency pill, `--chartline` the one
    # line the eye follows on the Performance card. All three were reported as
    # unchanged after the first release.
    landmarks = ("logo1", "accentlit1", "accent", "chartline",
                 "bg", "panel", "panel2")
    for selector, palette in themes.items():
        if selector == base_selector:
            continue
        for name in landmarks:
            mine, theirs = palette[name], base[name]
            recast = channel_order(mine) != channel_order(theirs)
            resaturated = abs(spread(mine) - spread(theirs)) > 24
            assert recast or resaturated, (
                f"{selector}: --{name} ({mine}) has the same colour cast as "
                f"Leather's {theirs} and a similar saturation, so it reads as the "
                f"same colour at a different brightness. This is a landmark a "
                f"reader identifies the theme by -- distance alone is not enough, "
                f"which is how a brown logo plate shipped on a blue-black page"
            )
        # And the palette as a whole has to move, not only the landmarks.
        shared = [n for n in palette if n in base]
        moved = sum(1 for n in shared if apart(base[n], palette[n]) > 24)
        assert moved >= len(shared) // 3, (
            f"{selector}: only {moved} of {len(shared)} colours differ from "
            f"Leather by more than 24/255 -- this reads as Leather with noise on "
            f"it rather than as a separate theme"
        )


def test_no_colour_literal_lives_outside_a_theme_block():
    """The whole theme mechanism is "every colour is a variable", and 35 hex
    literals scattered through the rules is what made a theme swap leave brown
    chrome on a blue page: the logo facets, the edition pill, calendar day
    borders, put/call, the impact dots, and every `rgba(255,255,255,...)` wash --
    which is not a neutral hairline but a dark-theme assumption with no name.

    So the rule is mechanical and this test is what makes it hold.
    """
    css = _css()
    # Everything except the theme blocks themselves.
    rules = re.sub(
        r"^(?::root[^{\n]*|\[data-theme=\"[a-z]+\"\])\{.*?\n\}", "",
        css, flags=re.S | re.M,
    )
    rules = re.sub(r"/\*.*?\*/", "", rules, flags=re.S)
    strays = re.findall(r"#[0-9a-fA-F]{3,8}\b|rgba?\([0-9.,\s]*\)", rules)
    assert not strays, (
        f"colour literals outside the theme blocks: {sorted(set(strays))} -- each "
        f"one survives a theme swap unchanged. Give it a name in every theme "
        f"block and use var()."
    )


#: The properties the measurement scale owns. Each is a decision about SIZE or
#: SPACE, which is exactly the class of decision that wants a shared vocabulary --
#: unlike a border width (hairlines are 1px, always), a box-shadow offset (optical,
#: per surface), a width/height (content-driven), or a media-query breakpoint (a
#: device fact). Those keep their literals on purpose.
MEASURED_PROPERTIES = (
    "font-size", "border-radius", "gap", "row-gap", "column-gap",
    "padding", "padding-top", "padding-right", "padding-bottom", "padding-left",
    "margin", "margin-top", "margin-right", "margin-bottom", "margin-left",
    "font-weight", "letter-spacing",
)


def test_no_measurement_literal_lives_outside_the_token_block():
    """THE COLOUR RULE ABOVE, APPLIED TO SIZE AND SPACE -- and the asymmetry
    between the two is what "this does not look polished" turned out to be.

    Every colour on this page was already a named token with a test forbidding a
    literal. Measurement had neither, and the audit that prompted this found 17
    font sizes, 12 radii, 20 padding values, 15 margins, 15 gaps and 12 letter-
    spacings: 64 literals for a page with about a dozen kinds of thing on it. Nine
    of the type sizes were within half a pixel of another -- 9.5, 10.5, 11.5, 12.5
    -- which is the signature of tuning each element by itself. The values did not
    disagree about anything; they had simply never been asked to agree.

    That is a visual defect and not a tidiness one. A reader perceives rhythm from
    REPETITION, so a page on which no two elements share a measurement offers none
    to perceive: every box is individually defensible and the set reads as
    assembled rather than designed.

    No allowlist, deliberately. The conversion left exactly zero literals in these
    properties, so the check is absolute -- and an absolute check is the only kind
    that survives contact with a hurry. `padding:1px` on two badges was the last
    holdout and became `--s0` (2px), a difference no reader can see, in exchange
    for a rule with no exceptions in it.
    """
    css = _css()
    # The token block itself is where the literals are SUPPOSED to be.
    body = css.split("*{box-sizing:border-box}", 1)
    assert len(body) == 2, "the token block's anchor moved; this test cannot find it"
    rules = re.sub(r"/\*.*?\*/", "", body[1], flags=re.S)

    props = "|".join(re.escape(p) for p in MEASURED_PROPERTIES)
    strays = []
    for found in re.finditer(rf"(?<![-\w])({props})\s*:\s*([^;}}]+)", rules):
        prop, value = found.group(1), found.group(2).strip()
        # A bare unit-ed number, or a raw font-weight keyword number.
        if re.search(r"(?<![\w.-])\d+(?:\.\d+)?(px|em|rem)(?![\w-])", value) or (
            prop == "font-weight" and re.fullmatch(r"\d{3}", value)
        ):
            strays.append(f"{prop}:{value}")
    assert not strays, (
        f"measurement literals outside the token block: {sorted(set(strays))} -- "
        f"each one is a size nothing else on the page shares. Pick the step it "
        f"belongs to (--t*, --s*, --r*, --w-*, --tr-*) and use var()."
    )


def test_every_figure_face_rule_also_asks_for_tabular_figures():
    """MONOSPACE GAVE COLUMN ALIGNMENT FOR FREE. `--fig` does not.

    In a monospace font every glyph is one cell wide, so a column of numbers lines
    up whether or not anyone asked for it. `--fig` is the proportional UI sans, and
    there a `1` is 12.25px against a `0` at 16.63px -- so the same column goes
    ragged unless the rule also says `font-variant-numeric:tabular-nums`, which
    pins every digit to 16.401px.

    Not hypothetical: the swap left SIX rules without it, and two of them are grids
    where the misalignment would have been the first thing a reader saw -- the
    calendar's per-day P&L (`.day .dpl`, a 7-wide grid) and the performance chart's
    axis labels (`.chart .axis`, stacked vertically). `.wdelta`, `.tk`, `.wmend`
    and `.wshow` were the others. Every one of them had been correct while it was
    monospace and silently stopped being correct on the same line that improved it,
    which is the most expensive kind of change there is.

    Punctuation is deliberately NOT pinned: `tabular-nums` leaves the comma and the
    full stop narrow, and that is the entire reason the figures moved off the code
    face. See `--fig` in app.css.
    """
    css = re.sub(r"/\*.*?\*/", "", _css(), flags=re.S)
    ragged = [
        selector.strip()
        for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css)
        if "var(--fig)" in body
        and "font-family" in body
        and "tabular-nums" not in body
    ]
    assert not ragged, (
        f"these rules set the proportional figure face without asking for tabular "
        f"figures, so their digits are variable-width and any column of them goes "
        f"ragged: {ragged}. Monospace made this free; --fig does not."
    )


def test_the_two_faces_are_declared_once_and_mean_different_things():
    """`--mono` used to be declared THREE times -- once in every theme block --
    which said a typeface is part of a palette. It is not: all three themes carried
    the identical stack, so a palette swap changed nothing about it, and the only
    effect was that adding a second face meant editing three places or forgetting
    to. Both faces now sit in the token block beside the type scale, declared once.

    The two must also stay DISTINCT. Collapsing them is the tidy-up that undoes the
    whole distinction: `--fig` measures, `--mono` quotes, and if they resolve to the
    same stack then an order id and a price look identical again and nothing on the
    page says which is which.
    """
    css = _css()
    for token in ("--mono", "--fig"):
        declarations = re.findall(rf"^\s*{token}\s*:", css, flags=re.M)
        assert len(declarations) == 1, (
            f"{token} is declared {len(declarations)} times; both faces belong in "
            f"the `html` token block once, not in the theme blocks -- a typeface is "
            f"not part of a palette"
        )
    block = css.split("html{", 1)[1].split("\n}", 1)[0]
    mono = re.search(r"--mono:\s*([^;]+);", block)
    fig = re.search(r"--fig:\s*([^;]+);", block)
    assert mono and fig, "both faces must be declared in the token block"
    assert "monospace" in mono.group(1), (
        "--mono is no longer a monospace stack, so the identifiers it dresses "
        "(order ids, tickers, paths) have lost the fixed cell that makes them "
        "scannable character by character"
    )
    assert "monospace" not in fig.group(1), (
        "--fig resolves to a monospace stack, which reintroduces the defect it "
        "exists to fix: a monospace comma is a full digit wide, so it punches a "
        "hole in every thousands-separated figure on the page"
    )
    assert mono.group(1).strip() != fig.group(1).strip(), (
        "the two faces are the same stack, so nothing distinguishes a quantity "
        "from a literal any more"
    )


def test_a_numeric_table_cell_carries_the_figure_face_from_its_own_class():
    """42 markup sites depend on this one rule.

    They used to read `class="n mono"`, naming the face at every call site. `.n`
    already meant "numeric cell" -- it is why the rule right-aligns -- so the face
    belongs with the class, and carrying it here is what let all 42 drop the `mono`
    rather than swap it for a `fig`. If this rule loses the family, every numeric
    column on Positions, Costs and Annual silently falls back to the body font with
    proportional digits.
    """
    css = _css().replace(" ", "").replace("\n", "")
    rule = css.split("td.n,th.n{")[1].split("}")[0]
    assert "font-family:var(--fig)" in rule, (
        "numeric table cells no longer carry the figure face, and the markup no "
        "longer names it either -- so they inherit the body font"
    )
    assert "tabular-nums" in rule, "numeric columns will go ragged"
    assert "text-align:right" in rule, "numeric columns are no longer right-aligned"
    # And the markup must NOT have gone back to naming it per site.
    assert 'class="nmono"' not in page_html().replace(" ", ""), (
        "`class=\"n mono\"` is back, which puts the code face on quantities again"
    )


def test_every_heading_level_the_markup_uses_is_sized_by_the_stylesheet():
    """THE ONE WAY ONTO THE PAGE THE LITERAL CHECK CANNOT SEE: inherit it.

    A stylesheet with no size literals outside the token block still renders an
    off-scale size if an element is left unstyled, because the user agent has an
    opinion about headings. `h3` defaults to 1.17em -- 16.38px here -- plus 1em
    margins top and bottom, and none of that is a literal anywhere in this repo.

    Found twice, which is why it is pinned rather than fixed again. The Watchlist's
    title was a classless `<h3>` doing exactly this; the fix changed that one tag to
    `<h2>` and left the Market tab's two `<h3>`s untouched, so "Economic Calendar"
    went on rendering at 16.38px -- measured on the running page, the only size on
    any of the nine tabs that was not on the scale. Sizing the ELEMENT ends it;
    changing a tag moves it.
    """
    markup = page_html() + (
        ROOT / "src" / "optjournal" / "companion.html"
    ).read_text()
    # Templates build tags in JS too, so match the opening tag anywhere.
    used = {tag for tag in ("h1", "h2", "h3", "h4", "h5", "h6")
            if re.search(rf"<{tag}[\s>]", markup)}
    assert used, "no headings found at all; this test has lost its subject"

    # The rule must be BROAD: the bare element, or the element inside `.card`,
    # which is the wrapper every panel on this page uses. A narrowly scoped rule
    # does not count, and the first version of this test accepted one -- it asked
    # only whether SOME selector ended in the tag, which `.jsec h3` satisfied while
    # applying inside one editor pane. Ablating `.card h3` then left the test green
    # with the Market tab's headings back on the user agent's size, which is the
    # precise bug. Checked by ablation now.
    unsized = []
    for tag in sorted(used):
        sized = any(
            re.fullmatch(rf"(?:\.card\s+)?{tag}", one.strip()) and "font-size" in body
            for selector, body in _css_rules()
            for one in selector.split(",")
        )
        if not sized:
            unsized.append(tag)
    assert not unsized, (
        f"the markup uses {unsized} and no BROAD rule (`{unsized[0]}` or "
        f"`.card {unsized[0]}`) sets a font-size, so an unclassed one wears the "
        f"user agent's em-relative size and 1em margins -- an off-scale size that "
        f"no literal in this repo can be searched for. A rule scoped to one "
        f"container does not count; that is how this bug survived its first fix."
    )


def test_the_token_block_is_not_parsed_as_a_theme():
    """`html{}`, not a second `:root{}`, and the reason is this file's own tests.

    `_themes()` matches `^:root...{...}` and reads every block it finds as a
    palette. A second `:root` block would therefore be collected as a theme that
    declares none of the colour names, and
    `test_every_theme_declares_the_same_palette` would fail on it -- for a block
    that has nothing to do with colour. `html` IS the root element, so the cascade
    is identical and the colour tests stay about colour.

    Pinned because the edit that breaks it is a tidy-up: `:root` reads as more
    idiomatic than `html` and swapping them looks free.
    """
    css = _css()
    assert re.search(r"^html\{", css, flags=re.M), (
        "the measurement tokens are no longer declared on `html`; if they moved to "
        "a second `:root` block, `_themes()` now reads them as an empty palette"
    )
    assert "--t0:" in css.split("html{", 1)[1].split("\n}", 1)[0], (
        "the type scale is not inside the `html` block"
    )
    # The safety net for the above, stated as the thing that actually matters.
    assert all(pal for pal in _themes().values()), (
        f"a theme block parsed as empty, so the palette-parity check is measuring "
        f"nothing: {[sel for sel, pal in _themes().items() if not pal]}"
    )


def _toplevel_rules() -> list[tuple[str, str]]:
    """(selector, body) for rules OUTSIDE any at-rule, comments stripped.

    Nested at-rules are excluded rather than flattened, and BOTH kinds here have a
    legitimate reason to repeat a selector:

    - `@media` is a responsive override. `.stats` setting `grid-template-columns`
      in the base and again at 1180px is the mechanism working, not a collision.
    - `@keyframes` names its own steps. `sheen` and `spin` both have a `to` block
      setting `transform`, which are two unrelated animations rather than one
      overriding the other -- caught as a false positive on the first run of the
      duplicate check, which is why the strip is by at-rule rather than by `@media`.
    """
    css = re.sub(r"/\*.*?\*/", "", _css(), flags=re.S)
    # Any at-rule whose block contains nested rules, of any depth-1 shape.
    css = re.sub(r"@[a-z-]+[^{]*\{(?:[^{}]*\{[^{}]*\})*[^{}]*\}", "", css, flags=re.S)
    return re.findall(r"([^{}]+)\{([^{}]*)\}", css)


def test_no_two_rules_claim_the_same_selector_and_the_same_property():
    """THE `.jrow` COLLISION, and it shipped green because nothing here looked.

    Two features both named their row `.jrow`: the Collection strip (a six-column
    grid, app.css `the Jobs strip`) and the journal write-up row 550 lines below.
    Both rules were individually valid, so every other check passed -- including
    `test_no_rule_sets_a_layout_property_its_display_mode_cannot_use`, which reads
    one rule at a time and saw a `display:grid` sitting beside its own
    `grid-template-columns`.

    What it could not see is that the LATER rule set `display:flex`. So the strip
    computed flex, its six fixed columns were inert, and the status word landed at
    five different x-positions down the panel -- 314, 356, 375, 386, 409 at 1440px.
    Every row also took the journal rule's `border-top`, including the first, which
    is exactly the defect the comment above the grid claims to have fixed. A
    comment describing a layout the page does not have is worse than no comment.

    The invariant is the general one: if two rules at the same level share a
    selector AND a property, the earlier declaration is dead, and a dead
    declaration is either a bug or a line to delete. Augmenting a selector with
    DIFFERENT properties stays legal -- `.zlad th` does it twice, once for padding
    and once for type -- because nothing is silently lost.
    """
    seen: dict[str, dict[str, str]] = {}
    clashes = []
    for selector, body in _toplevel_rules():
        for one in (s.strip() for s in selector.split(",")):
            if not one:
                continue
            props = {
                m.group(1)
                for m in re.finditer(r"(?:^|;)\s*([-a-z]+)\s*:", body)
            }
            overlap = props & set(seen.get(one, {}))
            if overlap:
                clashes.append(
                    f"`{one}` sets {sorted(overlap)} twice; the first is dead"
                )
            seen.setdefault(one, {}).update(dict.fromkeys(props, body))
    assert not clashes, (
        "two rules claim the same selector and the same property, so the earlier "
        f"declaration never renders: {clashes}. This is the shape of the `.jrow` "
        f"bug -- if the two are different features, rename one."
    )


def test_the_stylesheet_has_no_text_loose_outside_a_rule():
    """A COMMENT THAT DOES NOT CLOSE TAKES THE REST OF THE FILE WITH IT, quietly.

    Found by making it: a paragraph was added to the scoreboard's explanation and
    landed one line BELOW the `*/` instead of above it. The browser then hit prose
    where a selector belonged, discarded declarations until it resynchronised, and
    `.stats` lost its `grid-template-columns` -- so the dashboard rendered as a
    single column at 1440px. No test failed. The stylesheet still parsed as a
    string, still contained every rule as text, and every assertion that searches
    it with `in` still passed, because the bytes were all present.

    This file is 1500 lines of prose and rules interleaved, which is a deliberate
    choice that earns its keep -- and it makes this failure mode routine rather
    than exotic, so it wants a check of its own.
    """
    css = _css()
    assert css.count("/*") == css.count("*/"), (
        f"unbalanced CSS comments: {css.count('/*')} openers, {css.count('*/')} "
        f"closers -- everything after the unclosed one is being parsed as prose"
    )
    stripped = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    # Whatever sits between one rule's `}` and the next rule's `{` is a selector,
    # and a selector cannot contain a full stop followed by a space, or a semicolon.
    for chunk in re.split(r"\}", stripped):
        head = chunk.split("{", 1)[0]
        if "{" not in chunk and not head.strip():
            continue
        assert ";" not in head, (
            f"a declaration is sitting outside any rule, which means a comment "
            f"above it did not close: {head.strip()[:120]!r}"
        )
        assert not re.search(r"\.\s|\bthe\b|\bbecause\b", head), (
            f"prose is sitting where a selector belongs, so a comment above it did "
            f"not close: {head.strip()[:120]!r}"
        )


def test_no_colour_literal_lives_in_the_page_either():
    """THE STYLESHEET IS NOT THE ONLY PLACE A COLOUR CAN HIDE, and checking only
    `app.css` is why three visible things sat out the first theme release.

    Reported from the running app, not found by a test: the performance chart
    never changed colour, and its dots were ringed in `#0a0806` -- Leather's own
    BACKGROUND, hardcoded into an SVG `stroke` attribute. `note()` set
    `style.background` and `style.color` from a literal table, and an inline style
    outranks every rule, so no theme could have repainted the banner even with the
    right variable in place.

    Both are invisible to the CSS check by construction: an SVG presentation
    attribute and a `style.foo =` assignment are colours the stylesheet cannot
    see. So the page is scanned too, and the fix in each case was to move the
    decision into a class.

    `url(#gpos)` and `fill="none"` are not colours and stay; the pattern only
    matches hex and rgb().
    """
    page = _code_only(page_html())
    strays = re.findall(r"#[0-9a-fA-F]{6}\b|rgba?\([0-9.,\s]+\)", page)
    assert not strays, (
        f"colour literals in page.html: {sorted(set(strays))} -- a hex in an SVG "
        f"attribute or an inline style cannot be themed, and an inline style "
        f"cannot even be overridden from app.css. Move it to a class."
    )


def test_every_control_has_a_visible_keyboard_focus_ring():
    """There was none: .tab and .icobtn both computed outline-style:none, so
    tabbing through the page left no way to see where you were, and <select>
    wore Chrome's default blue -- the only off-palette colour on the page.

    Declared once for `:focus-visible` rather than per control, so a button
    added later is reachable by default instead of by remembering.
    """
    css = _css().replace(" ", "").replace("\n", "")
    # --accent, formerly --leather1: the palette names say ROLE now that a theme
    # can repaint them, and a ring hardcoded to one theme's brown would be
    # invisible against another theme's ground.
    assert ":focus-visible{outline:2pxsolidvar(--accent)" in css, (
        "the global focus ring is gone, so keyboard users cannot see focus"
    )
    # :focus-visible, not :focus -- otherwise a mouse click leaves a ring that
    # reads as a stuck selection.
    assert ".tab:focus-visible,.icobtn:focus-visible{outline-offset:-2px}" in css, (
        "the inset offset is gone; these two sit flush to a panel edge, where "
        "an outset ring is clipped"
    )


#: Every `.stats` grid, as {modifier class or "" : the tile counts it can be
#: given}. The dashboard's is a SET because the reader chooses how many tiles to
#: show; the others are fixed. The divisibility check reads every count listed,
#: and the dashboard's set is pinned against the page's own `TILE_STEP` below.
STATS_GRIDS = {"": (4, 8, 12, 16, 20), "c3": (3,), "c2": (4, 2)}

#: Columns per modifier at each breakpoint, widest first. Read off the stylesheet
#: by the test rather than trusted, so a retune cannot drift from this table.
#: A modifier absent from a query keeps its wider count through it, which is why
#: these tuples differ in length: `c3` is deliberately not named at 1180px, since
#: three tiles in two columns is an orphan. Every tuple must still END at 1.
STATS_COLUMNS = {
    "": (4, 2, 1),
    "c3": (3, 1),
    "c2": (2, 1),
}


def test_the_scoreboard_is_a_grid_whose_columns_every_tile_count_divides():
    """THE ARITHMETIC THAT ONCE FORBADE A GRID, now satisfied instead of dodged.

    History, because the obvious edit here is a regression. `.stats` was
    `repeat(5,1fr)`, became `display:flex;flex-wrap:wrap;--sw:18%`, and the flex
    was CORRECT for its inputs: the dashboard emitted nine cards, nine divides
    evenly into none of 5/3/2, and every fixed grid orphaned a cell in the wide
    view. `flex:1 1 <basis>` let the last row absorb the remainder and end flush.

    What it could not fix is that wrapped flex rows size INDEPENDENTLY. Measured at
    1440px, the nine came out as five tiles of 260px above four of 329px, and not
    one column edge lined up down the panel. A flush right edge, bought with the
    interior alignment -- which is most of what read as unpolished on this tab.

    So the premise went instead. First Net P&L spanned the first row as a lead
    tile, leaving eight; then the header took over the headline and the tiles
    became peers the reader orders and chooses. What keeps the grid gapless now
    is the COUNT: a multiple of four, every one of which divides 4, 2 and 1, so the
    columns align at every breakpoint AND no cell is empty, which the flex row
    could not do at the same time.

    Checked as arithmetic over the real stylesheet, not as a spelling: the column
    counts are parsed out of the CSS, so retuning a breakpoint is free and
    introducing an orphan is not.
    """
    css = _css().replace(" ", "").replace("\n", "")
    assert ".stats{display:grid" in css, (
        "the scoreboard is a flex row again, so its wrapped rows will size "
        "independently and the columns will not line up"
    )
    assert ".stat.lead" not in css, (
        "a lead tile spans the first row again, so the reader's order has "
        "nowhere to start and the header's period figure has a duplicate"
    )

    for mod, cols in _stats_column_counts().items():
        name = f".stats{'.' + mod if mod else ''}"
        assert cols == STATS_COLUMNS[mod], (
            f"`{name}` now runs {cols} columns across the breakpoints, not "
            f"{STATS_COLUMNS[mod]}"
        )
        for tiles in STATS_GRIDS[mod]:
            for count in cols:
                assert tiles % count == 0, (
                    f"`{name}` can hold {tiles} tiles in {count} columns, which "
                    f"leaves {tiles % count} empty cell(s) -- the orphan the flex "
                    f"row existed to avoid"
                )
        assert cols[-1] == 1, (
            f"`{name}` never reaches one column, so on a phone its tiles stay "
            f"{cols[-1]} across and the figures inside them wrap"
        )


def _stats_column_counts() -> dict[str, tuple[int, ...]]:
    """Columns per `.stats` modifier, widest breakpoint first, read off the CSS.

    A bare `repeat(n,1fr)` is n columns and `1fr` is one. Media queries are taken
    in source order, which is how the stylesheet is written (widest first), and
    each one must name every modifier explicitly -- `.stats.c3` is specificity
    (0,2,0) and outranks a bare `.stats` whatever the query, so a rule that
    forgets to list it leaves a three-column strip three columns on a phone. That
    requirement is what makes this parse well defined.
    """
    css = _css()
    counts: dict[str, list[int]] = {mod: [] for mod in STATS_GRIDS}

    def columns(decl: str) -> int:
        found = re.search(r"repeat\((\d+),1fr\)", decl.replace(" ", ""))
        return int(found.group(1)) if found else 1

    # Base rules first, then each media block in order.
    blocks = [css.split("@media")[0]] + [
        "@media" + part for part in css.split("@media")[1:]
    ]
    for block in blocks:
        for mod in counts:
            selector = rf"\.stats{re.escape('.' + mod) if mod else ''}\b"
            # The selector may appear in a comma list; take the rule it belongs to.
            for sel, body in re.findall(r"([^{}]+)\{([^{}]*)\}",
                                        re.sub(r"/\*.*?\*/", "", block, flags=re.S)):
                if "grid-template-columns" not in body:
                    continue
                if any(re.fullmatch(selector, one.strip())
                       for one in sel.split(",")):
                    counts[mod].append(columns(body))
                    break
    return {mod: tuple(seen) for mod, seen in counts.items()}


def _tile_registry() -> tuple[list[str], list[str], int]:
    """(every tile key in TILES order, the renderer keys in dashboard(), TILE_STEP)."""
    js = _js()
    table = js.split("const TILES=[", 1)[1].split("];", 1)[0]
    keys = re.findall(r"\['([a-z_]+)','", table)
    renderers = re.findall(r"^\s{4}([a-z_]+):\(\)=>", _fn("tileRegistry"), re.M)
    step = int(re.search(r"const TILE_STEP=(\d+);", js).group(1))
    return keys, renderers, step


def test_every_tile_the_chooser_offers_has_a_renderer_and_none_is_orphaned():
    """TILES lists what Settings offers; `dashboard()` holds what can render.

    They are two tables because the chooser has no payload to render against, and
    two tables drift: a key offered with no renderer throws on the dashboard the
    moment a reader ticks it, and a renderer nothing offers is a tile no reader
    can ever see. Both directions, same as the payload guard.
    """
    keys, renderers, _ = _tile_registry()
    assert len(keys) == len(set(keys)), f"a tile key is listed twice: {keys}"
    assert sorted(keys) == sorted(renderers), (
        f"offered without a renderer: {sorted(set(keys) - set(renderers))}; "
        f"renderable but never offered: {sorted(set(renderers) - set(keys))}"
    )


def test_the_tile_counts_the_page_allows_are_the_ones_the_grid_divides():
    """The page's own step, the default and the full set, against STATS_GRIDS.

    `TILE_STEP` is what the chooser enforces and what the server validates, and
    every count it permits has to be a count the grid's columns divide. Read out
    of the page rather than restated, so changing the step without rechecking the
    grid fails here instead of shipping a hole. The default must be one of those
    counts, and so must showing everything, since "tick them all" is the first
    thing a reader tries.
    """
    keys, _, step = _tile_registry()
    allowed = tuple(range(step, len(keys) + 1, step))
    assert allowed == STATS_GRIDS[""], (
        f"the page permits {allowed} visible tiles but the grid is checked for "
        f"{STATS_GRIDS['']} -- update STATS_GRIDS and recheck the divisibility above"
    )
    default = int(re.search(r"const TILE_DEFAULT=TILES\.slice\(0,(\d+)\)", _js()).group(1))
    assert default in allowed, f"the default shows {default} tiles, not a multiple of {step}"
    assert len(keys) in allowed, (
        f"all {len(keys)} tiles shown leaves a hole; the full set must be a multiple "
        f"of {step} too"
    )


def test_a_zero_crossing_chart_marks_break_even_and_colours_the_loss_side():
    """Cumulative P&L above zero and below it mean opposite things, and the
    chart used to render both in the same warm brass with a zero line drawn at
    the same .055 opacity as the decorative gridlines either side of it. A
    drawdown therefore looked like ordinary variation.

    The fill is split WITHOUT cutting the geometry: one area path painted twice,
    each pass clipped to a half-plane at the zero line. No zero-crossing search,
    no interpolated junctions, and a series that dives and recovers repeatedly
    needs no extra code -- confirmed in a browser on a series that crosses
    twice, which produced three red dots and three brass ones.
    """
    chart = _fn("chart")
    assert 'clip-path="url(#cabove)"' in chart and 'clip-path="url(#cbelow)"' in chart, (
        "the fill is no longer clipped per side, so loss and gain share a colour"
    )
    assert 'id="gneg"' in chart and 'id="gpos"' in chart, (
        "the two sign gradients are gone"
    )
    # Both halves must be driven off the SAME area expression; two hand-built
    # paths would reintroduce the crossing arithmetic this avoids.
    assert chart.count('d="${area}"') == 2, (
        "the two fills no longer share one area path, which is what keeps the "
        "geometry free of zero-crossing special cases"
    )
    # NO break-even rule. It was a labelled dashed line at zero, removed by
    # request -- and the sign information it carried is stated twice over by the
    # things already on the card: the fill is clipped at zero and painted in the
    # loss colour below it, and a dot below zero takes that colour too. Asserted
    # as an absence so it cannot drift back in alongside those.
    assert "break even" not in chart, (
        "the break-even rule is back on the performance chart; the clipped fill "
        "and the per-dot sign colour already say which side of zero the series is"
    )
    assert 'class="zero"' not in chart, "the zero rule is back"


def test_the_performance_chart_scales_uniformly():
    """A non-uniform SVG scale stretches every GLYPH, and that is what made this
    axis look blurry.

    The chart was authored at `viewBox="0 0 1000 230"` with
    `preserveAspectRatio="none"` and `width:100%;height:230px`. The card is about
    1400px wide, so the box was scaled 1.40x horizontally and 1.00x vertically:
    measured, every digit came out 40% wider than tall, and strokes landed on
    fractional pixels. Not a font problem, a geometry one -- which is why no
    amount of font tuning would have fixed it.

    The replay panel next door always used `xMidYMid meet`, which is why its
    labels were crisp while these were not.
    """
    chart = _fn("chart")
    assert 'preserveAspectRatio="none"' not in chart, (
        "the performance chart is scaling non-uniformly again, which stretches "
        "its type -- the axis will look blurry at any card width but 1000px"
    )
    css = _css().replace(" ", "").replace("\n", "")
    assert "height:auto" in css.split(".chart{")[1].split("}")[0], (
        "`.chart` pins a height again; with width:100% that forces a non-uniform "
        "scale unless the viewBox happens to match the card exactly"
    )


def test_the_performance_axis_labels_round_numbers_in_display_currency():
    """Two decisions, and the ORDER of them is what makes it correct.

    The ticks were `[hi, (hi+lo)/2, lo]` -- the data's own padded extremes -- so
    the axis read "€1,626 / €726 / −€174": numbers nobody chose, moving on every
    fill, and never including zero. `niceTicks` (unit-tested in
    tests/frontend/replay.test.mjs) picks round multiples instead.

    AND THE ROUNDING HAPPENS IN DISPLAY SPACE. Choosing round BASE values and
    labelling them through `cash` would have rounded the wrong quantity: at 1.13
    USD per EUR a tidy €500 tick renders "$568.63", so under a non-base toggle
    the axis would have looked exactly as arbitrary as before. So the domain is
    converted, ticks are chosen there, and `unconv` maps them back to position.
    """
    chart = _fn("yTicks")
    assert "niceTicks(conv(lo),conv(hi))" in chart.replace(" ", ""), (
        "the axis no longer picks round ticks from the CONVERTED domain, so a "
        "round tick under one currency is an arbitrary one under another"
    )
    assert "unconv(" in chart, (
        "the display-space ticks are not mapped back to base, so they are "
        "positioned on the wrong scale"
    )
    js = _code_only(_js()).replace(" ", "")
    assert "constunconv=" in js, "the inverse of conv is gone"


def test_the_chart_axis_dates_are_short_and_unambiguous():
    """`2026-07-24` is ten characters, four of them punctuation and four a year
    the card's own title already establishes.

    Day-then-month rather than DD/MM/YY: a purely numeric date reads two ways
    (07/08 is August 7th to half the world), and the header dateline and month
    picker already spell the month, so this reuses the page's vocabulary instead
    of introducing a fourth date format.

    The year returns only when the span crosses one -- noise on a two-week chart,
    load-bearing on one running from December into January.
    """
    source = (
        ROOT / "src" / "optjournal" / "static" / "format.js"
    ).read_text(encoding="utf-8").replace(" ", "")
    assert "exportfunctiondayLabel" in source, "the short date formatter is gone"
    chart = _fn("chart").replace(" ", "")
    assert "dayLabel(pt.x,spansYears)" in chart, (
        "the axis is not using the short date formatter"
    )
    assert "spansYears=" in chart, (
        "the year is now unconditional -- either always noise or always missing, "
        "and one of those makes a December-to-January axis lie about its own order"
    )


def test_only_a_success_banner_dismisses_itself():
    """A success has been read the instant it appears; a failure has not.

    "market ok -- 74 fetched, 74 stored" used to sit above the calendar until the
    next note replaced it or the page reloaded, claiming the reader's attention
    forever for something already absorbed. Reported from the running app.

    THE ASYMMETRY IS THE POINT AND MUST NOT BE FLATTENED. An error that
    disappears on a timer is an error nobody saw -- the reader who looked away is
    exactly the reader who needed it -- so `bad` and `warn` stay until something
    replaces them.
    """
    note = _fn("note")
    assert "if(k!=='ok')return" in note.replace(" ", ""), (
        "every kind now self-dismisses, so a failure can vanish before it is "
        "read -- only `ok` may be on a timer"
    )
    # The timer is cleared on EVERY call, before the branch: an ok followed by a
    # bad inside the window would otherwise let the first note's timer fire and
    # hide the error mid-read.
    body = note.replace(" ", "").replace("\n", "")
    assert body.index("clearTimeout") < body.index("if(k!=='ok')return"), (
        "the pending timer is not cleared before the kind is checked, so an `ok` "
        "followed by a `bad` lets the stale timer hide the error"
    )
    css = _css().replace(" ", "").replace("\n", "")
    # The fade needs the element to STAY displayed while opacity animates.
    assert "#msg.show.fading{opacity:0}" in css, (
        "the fade-out state is gone; dropping `.show` instead sets display:none "
        "in the same frame and the transition never runs"
    )


def test_a_faded_success_note_leaves_the_layout_with_reduce_motion_on():
    """Reduce Motion sets `#msg{transition:none}`, so the `transitionend` the page
    waited on never fired: a faded success stayed `display:block` at opacity 0, a
    42px invisible band above the panels (measured in Chromium), with one more dead
    listener per note. The page's own `note`, every timer run, no transition event.
    """
    out = _node_run([
        "const timers=[]; const setTimeout=f=>{timers.push(f); return timers.length;};",
        "const clearTimeout=()=>{}; let listeners=0;",
        "const msg={innerHTML:'',className:'',addEventListener(){listeners++;}};",
        "msg.classList={contains:c=>msg.className.split(' ').includes(c),",
        "  add:c=>{msg.className+=' '+c;}};",
        "const $=sel=>sel==='#msg'?msg:null;",
        "const getComputedStyle=()=>({transitionDuration:'0s'});",
        "let noteTimer=null;", _page_const("NOTE_MS"), *_page_fns("note"),
        "note('Prices updated.','ok');",
        "while(timers.length) timers.shift()();",
        "console.log(JSON.stringify({cls:msg.className,listeners}));",
    ])
    assert out == {"cls": "", "listeners": 0}


def test_an_empty_loss_population_reads_as_a_fact_not_a_missing_number():
    """`—` on Avg Loss with zero losing trades reads as "failed to load". There
    have been no losses, which is information; the card should say so.

    Only when the population is genuinely empty AND something has closed, so a
    real average loss still renders as a number and a journal with nothing
    closed still shows the em-dash it should.
    """
    body = _fn("tileRegistry")
    assert "s.losses===0&&s.closes>0" in body.replace(" ", ""), (
        "the empty-population case is gone, so Avg Loss shows a bare em-dash "
        "again when there are no losses"
    )
    assert "none yet" in body, "the replacement text is gone"
    css = _css().replace(" ", "").replace("\n", "")
    assert ".stat.v.nil{" in css, (
        "the nil styling is gone, so prose renders at a figure's size and reads "
        "as a value"
    )


def test_the_kicker_carries_no_hardcoded_line():
    """The header's most prominent small slot must say something only THIS
    journal can say, and two static strings failed that in turn.

    `Cuaderno de Bitácora` restated the title directly beneath it. `Strikes ·
    Fills · Round trips` then named the journal's contents -- true, but identical
    for every reader on every load, and already said by the tab strip two lines
    down. It is now a dateline computed from the payload (`serialize.logbook_data`
    plus the open book), so the assertion is that the slot ships EMPTY: any text
    baked in here is either a placeholder that flashes before the real line, or a
    regression to a fixed string.
    """
    # The rendered element, not the whole file: the comment beside it names both
    # rejected strings on purpose, to say why each was rejected.
    match = re.search(r'<div class="kicker" id="kicker">([^<]*)</div>', page_html())
    assert match, "the header kicker slot is gone"
    assert not match.group(1).strip(), (
        f"the kicker ships with hardcoded text {match.group(1)!r}; it is filled "
        f"from the payload, and baked-in text either flashes before the real "
        f"line or is a fixed string nobody reads twice"
    )
    body = code_only(page_html()).replace(" ", "")
    assert "renderKicker()" in body, (
        "nothing fills the kicker slot, so the header's top line renders blank"
    )


def test_the_kicker_names_what_the_server_says_is_carried():
    """A count here would contradict the Positions tab, so the header names
    UNDERLYINGS, each once (`campaigns.open_underlyings`, tested where it lives).
    It used to derive them from the snapshot rows, which miss a position opened
    since the newest statement; this pins that the page reads the payload's list
    rather than rebuilding one from `state.positions`."""
    body = code_only(page_html())
    line = re.search(r"function logbookLine\(\)\{(.*?)\n\}", body, re.S)
    assert line, "logbookLine is gone"
    src = line.group(1)
    assert "lb.carrying" in src, "the header no longer reads what is carried"
    assert "positions" not in src, "the header names the snapshot's book again"


# --------------------------------------------------------------------------
# The collection strip.
#
# The one panel whose job is to say whether this journal is still being fed.
# Every assertion here exists because the FIRST version of this surface -- the
# MeshClaw crons -- answered that question wrongly for two days: `last_status`
# read `ok` for bars-live, bars-daily and bars-audit while `price_bars` gained
# nothing. So the tests are about which signal the page reads, not about layout.
# --------------------------------------------------------------------------


def test_a_journal_that_never_scheduled_is_not_shown_as_a_failure():
    """`ever_ran:false` (no scheduler has written a heartbeat here) is the NORMAL
    state of a CLI-driven journal, and the demo journal is in it. Tinting it red
    would make the page cry wolf on a first run, which is the noise that teaches a
    reader to ignore the panel -- and then it cannot do its job when something is
    really wrong.

    Verified in a browser: `scheduler not running` renders with no tinted `<b>`
    at all, while `stale` renders rgb(240,137,154).
    """
    strip = _fn("collection").replace(" ", "").replace("\n", "")
    assert "!sc.ever_ran" in strip, "the never-scheduled case is gone"
    # And the untinted branch may carry no tint class. Matched on the ELEMENT
    # in the raw source rather than searched for in a window of the space-stripped
    # text: stripping turns `<b class="neg">` into `<bclass="neg">`, so the first
    # version of this assertion could not have matched whatever the code said --
    # and the ablation proved it, passing with the pill tinted red.
    raw = _fn("collection")
    element = re.search(r"<b([^>]*)>not running</b>", raw)
    assert element, "the 'not running' pill is gone from the strip"
    assert "class" not in element.group(1), (
        f"the 'not running' pill carries {element.group(1).strip()!r}, tinting it "
        "as a failure -- it is the normal state of a CLI-driven journal"
    )


def test_the_job_status_word_is_rendered_not_collapsed_to_a_colour():
    """`ok` and `nothing` are BOTH healthy and must stay distinguishable.

    A run that fetched no bars is not a success and not a failure -- outside the
    session it is the normal outcome six times in seven. Collapsing the two is
    precisely what let three cron jobs report health while collecting nothing, so
    the status travels as a word. A hue can then add emphasis; it cannot be the
    only carrier, because it cannot say WHICH healthy outcome this was.
    """
    strip = _fn("collection")
    # NOT space-stripped, unlike most pins in this file: the fallback string holds
    # a space, and stripping turns `'never run'` into `'neverrun'`, so the
    # assertion could never match whatever the code said. `status` is
    # `last_status` unless the newest run is still in flight.
    assert "esc(status||'never run')" in strip, (
        "the status word is gone, so the row carries only a colour"
    )
    # `nothing` must not be tinted as either success or failure.
    tint = re.search(r"const tint=(.*?);", strip.replace("\n", " "), re.S)
    assert tint, "the row's tint expression is gone"
    assert "'nothing'" not in tint.group(1), (
        "`nothing` is being tinted, which makes an empty run look like an "
        "outcome rather than the normal state it is outside the session"
    )


def test_no_handler_is_bound_to_a_styling_class():
    """A CLASS IS A STYLING HOOK; AN ATTRIBUTE IS A BEHAVIOUR HOOK. Mixing them
    means a rename in the stylesheet can silently delete a feature.

    This is not a style preference, it is a bill that was paid. `bindJobRuns` read
    `document.querySelectorAll('button.jrun')` while the CSS class was renamed to
    `.jobrun` -- necessary, because `.jrow` was two different features sharing a
    name. The stylesheet, the markup and every layout assertion moved together and
    the whole suite stayed green, because nothing asserted on the SELECTOR. The
    Collection strip rendered perfectly and not one of its five run buttons did
    anything at all.

    Every other binder in this page already keys on a data attribute --
    `[data-replay]`, `[data-wsel]`, `[data-zstrike]`, `[data-calday]` and twenty
    more -- so this was the single exception, and it was the single thing the rename
    broke. Which is the argument: the convention was already right, it just was not
    enforced anywhere.

    Element and structural selectors are fine (`#body input`, `.seg button[data-
    type]` reaches its attribute). What is banned is a BARE class carrying the
    identity of the thing being wired.
    """
    js = _code_only(_js())
    offenders = []
    for call in re.finditer(r"querySelector(?:All)?\(\s*(['\"])(.*?)\1", js):
        selector = call.group(2)
        # Does any part of the selector reach a data attribute or an id?
        if "[data-" in selector or "#" in selector:
            continue
        # A bare class (possibly tag-qualified) with no attribute qualifier.
        if re.search(r"(?:^|[\s,>])[a-z]*\.[A-Za-z][\w-]*\s*$", selector):
            offenders.append(selector)
    assert not offenders, (
        f"these handlers are bound to a styling class, so renaming it in app.css "
        f"silently unbinds them: {offenders}. Bind on a `data-` attribute instead "
        f"-- that is what the other two dozen binders in this file do, and it is "
        f"why the `.jrun` -> `.jobrun` rename broke only this one."
    )


def test_collection_details_live_in_settings_and_run_nothing():
    """The Dashboard's Collection card asked the reader to run six jobs by hand,
    which is friction for something the app does by itself: the scheduler's clock,
    a save in Settings, and the first start all collect without a press. So the job
    table moved to Settings → Advanced as diagnosis, with no Run button per job.

    The history import keeps its own "Import now", with the request count in front
    of the reader, and a retired job stays visible and labelled, because a row that
    vanishes reads as "this never happened".
    """
    strip = _fn("collection")
    assert "<button" not in strip, (
        "the collection details offer a button again; every job runs by itself, "
        "and the one worth starting sooner has the history import's own"
    )
    assert "j.retired" in strip and ">retired</span>" in strip.replace(" ", "").replace(
        "\n", ""), "a retired job's row is no longer labelled"
    assert "${collection()}" not in _fn("dashboard"), (
        "the Collection card is back on the Dashboard")
    assert "${collection()}" in _fn("settingsPanel"), (
        "the collection details are gone, so a failing job has nowhere to be read")
    assert 'data-job="history"' in _fn("historyImport")


def _collection_rows(demo: bool) -> dict[str, str]:
    """The jobs strip rendered by the page's own `collection`, row by job name.

    `bars_daily` has a run in flight (the ledger's newest row says `running`) while
    its state row still holds the previous outcome, `ok`: that is the payload a
    page reads for the whole of a run. `sync` is idle and spends a request.
    """
    js = _code_only(_js())
    consts = [_page_const("DEMO_NO_IBKR")] if "const DEMO_NO_IBKR=" in js else []
    state = {
        "demo": demo,
        "scheduler": {"ever_ran": False, "jobs": [
            {"job": "bars_daily", "last_status": "ok", "consecutive_failures": 0,
             "spends_request": False, "requests": 1,
             "last_run": {"status": "running", "started_at": "2026-09-30T14:00:00",
                          "finished_at": None, "detail": None}},
            {"job": "sync", "last_status": "nothing", "consecutive_failures": 0,
             "spends_request": True, "requests": 1,
             "last_run": {"status": "nothing", "started_at": "2026-09-30T11:00:00",
                          "finished_at": "2026-09-30T11:00:04", "detail": None}},
        ]},
    }
    html = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        f"const S={{state:{json.dumps(state)}}};",
        *consts, *_page_fns("infoTip", "ago", "collection"),
        "console.log(JSON.stringify(collection()));",
    ])
    return dict(re.findall(r'<div class="jobrow">\s*<span class="jobname mono">([a-z_]+)'
                           r"</span>(.*?)</div>", html, re.S))


def test_a_jobs_time_reads_as_an_age_not_a_bare_utc_clock():
    """The jobs strip printed `slice(0,16)` of a UTC timestamp with no zone, so a
    run at 15:00 in Madrid read "13:00". It says how long ago, as its comment
    always promised, and "started" while the run is still going.
    """
    from datetime import UTC, datetime, timedelta  # noqa: PLC0415

    now = datetime.now(UTC)
    run = {"status": "ok", "started_at": (now - timedelta(minutes=4)).isoformat(),
           "finished_at": (now - timedelta(minutes=3)).isoformat(), "detail": None}
    live = {**run, "status": "running", "finished_at": None}
    state = {"demo": False,
             "scheduler": {"ever_ran": False, "jobs": [
                 {"job": job, "last_status": "ok", "consecutive_failures": 0,
                  "spends_request": False, "requests": 0, "last_run": last}
                 for job, last in (("market", run), ("bars_daily", live))]}}
    html = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        f"const S={{state:{json.dumps(state)}}};",
        _page_const("DEMO_NO_IBKR"), *_page_fns("infoTip", "ago", "collection"),
        "console.log(JSON.stringify(collection()));",
    ])
    when = dict(re.findall(r'jobname mono">([a-z_]+)</span>.*?jobwhen mono"[^>]*>([^<]*)<',
                           html, re.S))
    assert when == {"market": "3m ago", "bars_daily": "started 4m ago"}, when


def test_a_job_in_flight_reads_running():
    """L10: while a job ran, its row showed the PREVIOUS outcome, because
    `last_status` is written when a run finishes and so is never `running`. The
    newest run's own status is what says a run is in flight.
    """
    rows = _collection_rows(demo=False)
    assert '<span class="jobstat ">running</span>' in rows["bars_daily"], rows["bars_daily"]
    assert '<span class="jobstat ">nothing</span>' in rows["sync"], rows["sync"]


def test_the_demo_offers_nothing_that_would_reach_ibkr():
    """Under `serve --demo` the server refuses anything that spends an IBKR
    request. The Sync button and the history import are disabled there and say
    why, rather than asking the reader to confirm a spend first, and the confirm
    is skipped in the demo whatever a button's state.
    """
    assert _sync_button({"demo": True, "sync": {"configured": True},
                         "collection": {"state": "demo", "message": "x"}}) == {
        "disabled": True, "title": "The demo journal is synthetic data and never "
        "fetches from IBKR.", "classes": []}
    assert "&&!S.state.demo;" in _fn("bindJobRuns").replace(" ", "").replace("\n", "")
    assert "S.state.demo?" in _fn("historyImport"), (
        "the history import spends one request per year and is offered in the demo")


def _sync_button(state: dict, had: tuple[str, ...] = ()) -> dict:
    """The Sync button after the page's own `drawSync` read `state`, starting from
    a button that already wore the classes in `had`."""
    dots = re.search(r"^const COLLECT_DOT=\{.*?\};", _code_only(_js()), re.S | re.M)
    assert dots, "no COLLECT_DOT in the page"
    return _node_run([
        _page_const("DEMO_NO_IBKR"), dots.group(0),
        f"const cls=new Set({json.dumps(list(had))});",
        "const b={disabled:false,title:'',classList:{add:c=>cls.add(c),",
        "  remove:(...cs)=>cs.forEach(c=>cls.delete(c))}};",
        "const $=()=>b;",
        *_page_fns("drawSync"),
        f"drawSync({json.dumps(state)});",
        "console.log(JSON.stringify({disabled:b.disabled,title:b.title,",
        "  classes:[...cls].sort()}));",
    ])


@pytest.mark.parametrize(("collection", "sync", "disabled", "classes", "starts"), [
    # Up to date: a quiet green dot, and pressing it still fetches.
    ({"state": "ok", "message": "Up to date: statements through 2026-10-02."},
     {"configured": True, "cooldown_remaining_s": 0}, False, ["collect-ok"], "Up to date"),
    # The reader has to act: a red dot, and Sync stays pressable to try again.
    ({"state": "attention", "message": "IBKR refused the token."},
     {"configured": True, "cooldown_remaining_s": 0}, False, ["collect-need"], "IBKR"),
    # Behind: the warning hue, the reason first.
    ({"state": "behind", "message": "Statements end 2026-09-25."},
     {"configured": True, "cooldown_remaining_s": 0}, False, ["collect-behind"], "Statements"),
    # Running is busy and not pressable: a second fetch would only meet the lock.
    ({"state": "running", "message": "Fetching from IBKR…"},
     {"configured": True, "cooldown_remaining_s": 0}, True, ["busy"], "Fetching"),
    # Not set up: red, disabled, and the way out is Settings rather than a flag.
    ({"state": "setup", "message": "Add your IBKR Flex token and query id in Settings."},
     {"configured": False}, True, ["collect-need"], "Add your IBKR"),
    # Waiting and off say so in the tooltip and wear no dot.
    ({"state": "waiting", "message": "Waiting for the first statement from IBKR."},
     {"configured": True, "cooldown_remaining_s": 600}, True, [], "Waiting"),
])
def test_the_sync_button_carries_the_collection_state(collection, sync, disabled,
                                                      classes, starts):
    """The Dashboard's Collection card became one state on the Sync button, where
    a reader already looks to ask "is this up to date": a dot for the state, its
    sentence first in the tooltip, and what pressing it would do second. The dot
    from the PREVIOUS payload goes, so a journal that caught up does not stay red.
    """
    got = _sync_button({"demo": False, "sync": sync, "collection": collection},
                       had=("collect-need", "busy"))
    assert got["disabled"] is disabled, got
    assert got["classes"] == classes, got
    assert got["title"].startswith(starts), got
    assert "\n" in got["title"], "the tooltip no longer says what pressing it does"


def _banners(collection: dict, show_cog: bool = False) -> str:
    return _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        _page_const("COLLECT_BANNER"),
        f"const S={{showCog:{json.dumps(show_cog)},update:null,",
        f"  state:{{install:{{}},collection:{json.dumps(collection)}}}}};",
        *_page_fns("appBanners"),
        "console.log(JSON.stringify(appBanners()));",
    ])


@pytest.mark.parametrize(("state", "fix", "shown"), [
    ("setup", "settings", True), ("attention", "settings", True),
    ("behind", None, True), ("stalled", None, True),
    ("ok", None, False), ("running", None, False), ("waiting", None, False),
    ("off", None, False), ("demo", None, False),
])
def test_a_collection_banner_appears_only_when_the_reader_is_needed(state, fix, shown):
    """The banner is for the four states that ask something of the reader or have
    gone on long enough to tell them; everything else is the dot. "Open Settings"
    is offered only where the fix is there, and not over an open Settings panel.
    """
    html = _banners({"state": state, "message": "Something <b>happened</b>.",
                     "fix": fix, "through": None})
    assert ("Something &lt;b&gt;happened&lt;/b&gt;." in html) is shown, html
    assert ('id="collectfix"' in html) is (fix == "settings"), html
    if fix == "settings":
        assert 'id="collectfix"' not in _banners(
            {"state": state, "message": "m", "fix": fix}, show_cog=True)
    assert "$('#collectfix')" in _fn("bindAppBanners")


@pytest.mark.parametrize("collecting", [True, False])
def test_a_save_that_started_collecting_says_so_and_follows_it(collecting):
    """A saved query id the server answered with `collecting: true` started the
    first collection, so the page says so and keeps reloading for a while
    (COLLECT_FOLLOW_MS) rather than waiting for a reload by hand. A save that did
    not start anything (no scheduler) says only "saved".
    """
    out = _node_run([
        "const S={}; const notes=[]; const setTimeout=()=>0;",
        "const nodes={'#qid':{value:'1591754'},'#qidmsg':{textContent:''}};",
        "const $=sel=>nodes[sel]||null;",
        f"async function save(){{return {{ok:true,kind:'settings',"
        f"collecting:{json.dumps(collecting)}}};}}",
        "function load(){}",
        "function note(text,kind){notes.push(kind+': '+text);}",
        _page_const("HELD_MS"), _page_const("COLLECT_FOLLOW_MS"),
        *_page_fns("saveQueryId", "holdNote", "heldNote", "collectingNote"),
        "const before=Date.now(); await saveQueryId('query_id','qid');",
        "console.log(JSON.stringify({notes,",
        "  follows:(S.collectUntil||0)-before}));",
    ])
    if collecting:
        assert out["notes"] == ["ok: Saved. Collection starts now, and this page "
                                "updates by itself."]
        assert out["follows"] >= 20000 - 50
    else:
        assert out["notes"] == [] and out["follows"] <= 0, out


def test_a_slower_older_reply_does_not_land_over_a_newer_one():
    """The page reloads by itself every 5 s while collection runs. A poll that
    answered after the reader's own load (a month, a type) put the scope it had
    asked for back on screen, and `load()` resets the controls from the reply."""
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const S={state:null,month:null,type:null,cost:null,calday:null};",
        "let draws=0; function note(){} function draw(){draws++;} function staleServerCheck(){}",
        "let release; const slow=new Promise(r=>{release=r;});",
        "const replies=[slow.then(()=>({stats:{},trade_type:'odte'})),",
        "  Promise.resolve({stats:{},trade_type:'all'})];",
        "let calls=0; const fetch=async()=>{const body=await replies[calls++];",
        "  return {ok:true,status:200,json:async()=>body};};",
        _page_const("SCOPE_KEYS"), "let LOADED={}, READ_NOTE=null;",
        "const $=()=>({innerHTML:'',className:''});",
        *_page_fns("stateQuery", "pinDayMonth", "load"),
        "const older=load(); const newer=load(); await newer; release(); await older;",
        "console.log(JSON.stringify({type:S.state.trade_type,draws}));",
    ])
    assert out == {"type": "all", "draws": 1}, out


def test_settings_advanced_stays_open_across_a_redraw():
    """The redraw every 5 s while collection runs rebuilt Settings → Advanced
    closed, and the history import and the collection details are inside it."""
    panel = _fn("settingsPanel")
    assert 'id="adv"${st.dev||S.advOpen?' in panel
    binder = _code_only(_js())
    assert "adv.ontoggle=()=>{S.advOpen=adv.open;}" in binder.replace(" ", "")


def test_a_reload_keeps_the_token_status_already_in_hand():
    """The token's presence is never on `/api/state` (the keyring can take 8s), so
    every reload came back with `settings.token: null` and the panel said "not
    checked" under a token stored a moment before. With the page now reloading by
    itself while a collection runs, that happened within five seconds of a save.
    """
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const S={state:{settings:{token:{ok:true,present:true,account:'me'}}},",
        "  month:null,type:null,cost:null,calday:null};",
        "function note(){} function draw(){} function staleServerCheck(){}",
        "const fetch=async()=>({ok:true,status:200,json:async()=>(",
        "  {stats:{},settings:{token:null}})});",
        _page_const("SCOPE_KEYS"), "let LOADED={}, READ_NOTE=null;",
        "const $=()=>({innerHTML:'',className:''});",
        *_page_fns("stateQuery", "pinDayMonth", "load"),
        "await load();",
        "console.log(JSON.stringify(S.state.settings.token));",
    ])
    assert out == {"ok": True, "present": True, "account": "me"}


@pytest.mark.parametrize("reply", [
    "fetch=async()=>{throw new TypeError('Failed to fetch');};",
    "fetch=async()=>({ok:false,status:403,json:async()=>({ok:false,kind:'host'})});",
    "fetch=async()=>({ok:true,status:200,json:async()=>{throw new SyntaxError('<');}});",
])
def test_a_state_reply_that_cannot_be_read_still_hands_the_buttons_back(reply):
    """Every action button ends in `load()`, and the redraw is what replaces it. A
    state reply that could not be read returned (or threw) before drawing, so a
    Sync or a job's Run stayed disabled on "running". It now redraws from the
    payload already in hand and says why.
    """
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const S={state:{stats:{}},month:null,type:null,cost:null,calday:null};",
        "const notes=[]; let draws=0;",
        "function note(text,kind){notes.push(kind);}",
        "function draw(){draws++;}",
        "function staleServerCheck(){}",
        f"let fetch; {reply}",
        _page_const("SCOPE_KEYS"), "let LOADED={}, READ_NOTE=null;",
        "const $=()=>({innerHTML:'',className:''});",
        *_page_fns("stateQuery", "pinDayMonth", "load"),
        "try{ await load(); }catch(e){ notes.push('threw'); }",
        "console.log(JSON.stringify({draws,notes}));",
    ])
    assert out == {"draws": 1, "notes": ["bad"]}


def test_a_failed_state_read_leaves_the_controls_over_the_figures_in_hand():
    """L51: the page showed the NEW scope over the OLD figures. Press Previous
    period and pick Equities while `/api/state` answers 503 and the header said
    "Aug 2026", the view button said "Equities" and the URL said
    `month=2026-08&type=equities`, while Net P&L and the whole body were still
    September's all-options numbers, and every later redraw kept it that way until
    the next successful load.

    Each control writes into S and then calls load(), so the scope cannot be read
    back at the top of load(): what is remembered is the scope each payload ARRIVED
    with, and a failed read puts it back before redrawing. Driven in headless
    Chromium as well (month step, then a trade-type change, both against a 503).
    """
    payload = {"month_range": ["2026-08", "2026-09"], "trade_type": "all", "stats": {}}
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const S={state:null,month:'2026-09',type:null,cost:['OPT'],calday:null};",
        "const notes=[]; let draws=0;",
        "function note(text,kind){notes.push(kind);}",
        "function draw(){draws++;}",
        "function staleServerCheck(){}",
        f"const payload={json.dumps(payload)};",
        "let fetch=async()=>({ok:true,status:200,json:async()=>payload});",
        _page_const("SCOPE_KEYS"), "let LOADED={}, READ_NOTE=null;",
        "const $=()=>({innerHTML:'',className:''});",
        *_page_fns("stateQuery", "pinDayMonth", "load"),
        "await load();",
        # What the month stepper and the trade-type buttons do, then a read that fails.
        "S.month='2026-08';S.type='equities';S.cost=['OPT','STK'];",
        "fetch=async()=>({ok:false,status:503,json:async()=>({})});",
        "await load();",
        "console.log(JSON.stringify({month:S.month,type:S.type,cost:S.cost,",
        "  query:stateQuery(),draws,notes}));",
    ])
    assert out["notes"] == ["bad"], "the banner no longer says the read failed"
    assert out["draws"] == 2, "a failed read must still redraw and hand the buttons back"
    assert out["month"] == "2026-09", "the header still names a month the figures are not for"
    assert out["type"] is None, "the view button still names a scope the figures are not for"
    assert out["cost"] == ["OPT"], "the cost chips still name a scope the figures are not for"
    # The URL is written from the same keys, so agreeing here is agreeing there.
    assert out["query"] == "month=2026-09&cost=OPT"


def test_only_the_job_that_spends_a_broker_request_asks_for_confirmation():
    """The dialogue is about COST, not caution, and the payload decides.

    `sync` spends one of IBKR's rate-limited Flex requests against a lockout
    budget; the other three hit a public chart endpoint or a calendar feed where an
    extra call costs nothing. A confirm() on all four would train the reader to
    click through the one that matters -- the same argument that keeps `confirm`
    off the calendar's Refresh button.

    Read from `JobRow.spends_request`, which comes from the registry's
    `spends_broker_request`, so the page holds NO list of which jobs touch the
    broker. A second copy of that fact is a copy that drifts, exactly as a page-side
    copy of "USD high-impact" would.
    """
    runner = _fn("bindJobRuns").replace(" ", "").replace("\n", "")
    assert "j.spends_request" in runner, (
        "the page no longer asks the payload which jobs spend a request"
    )
    # The GUARD, not just the word: `if(spends&&!confirm(...))return;` -- a bare
    # search for "confirm(" survived an ablation that disabled it entirely
    # (`if(false&&!window.confirm(`), because the substring was still there.
    assert "if(spends&&!confirm(" in runner, (
        "the confirmation is no longer gated on spends_request and short-circuited "
        "to a return -- a decline must not post"
    )
    assert "return;" in runner, "declining the dialogue no longer aborts the run"
    for name in ("'sync'", '"sync"', "'market'", "'bars_daily'"):
        assert name not in runner, (
            f"the page names {name} directly, so it now holds its own copy of "
            "which jobs touch the broker -- read spends_request instead"
        )


def test_the_runner_renders_every_reply_the_endpoint_can_send():
    """409 and 503 are not failures, and rendering them as one is the defect.

    409 means the job is already running: a working system, so the page follows
    the run in flight rather than reporting an error. 503 means the journal is
    locked by another writer and waiting will fix it -- which is precisely what the
    browser could NOT say before the guard existed, because the connection was
    dropped after 16 seconds with no response at all.
    """
    runner = _fn("bindJobRuns")
    assert "409" in runner and "pollRun" in runner, (
        "a 409 no longer follows the run already in flight, so a working system "
        "reports a conflict"
    )
    assert "503" in runner and "locked" in runner, (
        "a 503 is not distinguished, so 'wait a moment' renders as a failure"
    )
    poll = _fn("pollRun")
    assert "'nothing'" in poll.replace('"', "'"), (
        "the poll does not distinguish `nothing` from `ok`, which is the exact "
        "conflation that let three cron jobs look healthy while collecting nothing"
    )
    # Bounded, or a `running` row whose process died spins here forever.
    assert "i<40" in poll.replace(" ", ""), "the poll loop is unbounded"


def test_the_strip_survives_a_payload_without_a_scheduler_block():
    """An older server, or a build_state that raised past those two keys.

    The panel is appended to the dashboard, which every other tab's data shares --
    so an exception here does not blank one card, it blanks the whole view. Two
    guarded reads are cheaper than that.
    """
    strip = _fn("collection").replace(" ", "").replace("\n", "")
    assert "if(!sc)return''" in strip, (
        "the strip no longer guards a missing scheduler block, so a payload "
        "without it throws and takes the entire dashboard down with it"
    )


def test_the_age_wording_matches_the_other_freshness_readout():
    """Two clocks on one page must not describe time differently.

    `quoteNote()` already says "just now" / "3m ago" / "5h ago" for quote age. A
    second vocabulary for heartbeat age would make the reader learn two, and the
    difference would read as significant when it is not.
    """
    ago = _fn("ago")
    quote = _fn("quoteNote")
    for phrase in ("just now", "m ago", "h ago"):
        assert phrase in ago, f"ago() lost the {phrase!r} wording"
        assert phrase in quote, f"quoteNote() no longer says {phrase!r}"
    assert "'never'" in ago.replace('"', "'"), (
        "a null age must read as `never`, not as `NaN ago`"
    )


# --------------------------------------------------------------------------
# The Watchlist panel: a list beside a detail pane.
#
# These are SOURCE assertions, and deliberately so: this panel's behaviour lives
# in page.html, which node cannot import and this project has no browser test
# runner for. Each one below was verified in a real browser first (demo journal,
# 1600x1200, three watched rows) and then pinned here at the narrowest point that
# would have caught the failure -- which is the same trade `test_a_render_preserves_
# what_the_user_was_typing` records, and the reason README's "the greps are the
# defence, not the smell" paragraph exists. What the browser showed: the hash
# carried the open row across a reload, Enter on a focused symbol cell selected it,
# every sort reversed on a second click with the barren row last in both
# directions, the note survived a redraw mid-sentence with its caret, and no cell
# rendered `undefined` or `NaN`.
# --------------------------------------------------------------------------


def test_the_row_and_the_panel_print_one_price():
    """Both surfaces derive the shown price through the SAME helper.

    This is the rule a measured defect produced: showing the fetched quote (773.26)
    beside a change computed from stored bars (-0.16%) put two DIFFERENT sessions in
    one row, because the bars ended Thursday and the quote was Friday's. A detail
    pane reading `w.last` while the row it was opened from reads `qs[sym].price`
    would be the same defect across two surfaces instead of two columns -- and
    nothing else in this suite would notice: `previous_close` appears here only as a
    payload key name, never as an assertion about how the change is derived.

    So the derivation is `shownPrice` in static/watch.js, where node tests execute
    every branch of it, and this pins that both call sites go through it.
    """
    for surface in ("watchTable", "watchDetail"):
        body = _fn(surface)
        assert "shownPrice(" in body, (
            f"{surface} no longer calls shownPrice, so the row and the panel can "
            "print a price from one session beside a change from another"
        )
    # And the page must not have grown its own copy of the fallback beside it.
    js = _code_only(_js())
    assert "previous_close" not in js, (
        "the 1d basis is being derived in the page again; it belongs in watch.js, "
        "where the quote-present, quote-without-a-previous-close and no-quote "
        "branches are each covered by an executed test"
    )
    # Both also render the price through one helper, so the stale marker and its
    # title cannot differ between the two.
    # The row prints the price, once, through the one helper; the drawer under it
    # does not repeat it, so the two cannot print the same price differently.
    assert _fn("watchTable").count("wprice(") == 1
    assert "wprice(" not in _fn("watchDetail")


def test_exactly_one_row_is_marked_current_for_a_selection():
    """The open row is marked twice over: a tint for the eye, `aria-current` for a
    screen reader, and both driven by one comparison against the chosen symbol.

    A tint alone says nothing to a screen reader, and `aria-current` alone is
    invisible -- so the test that matters is that they cannot disagree. One
    expression decides both.
    """
    body = _fn("watchTable")
    marked = body.replace(" ", "").replace("\n", "")
    assert "conston=w.symbol===open" in marked, (
        "the open row is no longer decided by one comparison, so the class, the "
        "ARIA state and the drawer can drift apart"
    )
    assert 'class="${on?\'wsel\':\'\'}"' in marked, "the open row lost its tint"
    assert "aria-expanded=\"${on?'true':'false'}\"" in marked, (
        "the row lost aria-expanded, so a screen reader cannot tell which row the "
        "drawer under it belongs to"
    )
    assert "${on?`<trclass=\"wdrawer\">" in marked, (
        "the drawer is no longer rendered from the same comparison as the tint"
    )


def test_the_selected_symbol_round_trips_through_the_hash():
    """`#wsym=DELL` is written, read back, and healed against the payload.

    Healed BEFORE syncHash, following `S.replay` and `S.calday`: this one has an
    edge neither of those has, because the reader can DELETE the row that is open.
    Stop watching DELL and the payload reloads without it, so an unhealed key would
    leave the address bar naming a symbol the journal no longer holds while the pane
    quietly showed a different one.
    """
    js = _code_only(_js())
    assert "hs.get('wsym')" in js, "the open row is not read back from the hash"
    assert "hs.set('wsym',S.wsym)" in js.replace(" ", ""), (
        "the open row is not written to the hash, so a reload loses it"
    )
    # Upper-cased on the way in, because that is how the endpoint stores a symbol
    # and how the payload sends it back.
    assert "(hs.get('wsym')||'').toUpperCase()" in js.replace(" ", "")
    draw = _fn("draw").replace(" ", "").replace("\n", "")
    assert "S.wsym=null" in draw, "wsym is not healed against the payload"
    assert draw.index("S.wsym=null") < draw.index("syncHash("), (
        "the heal must run before the hash is written, or the address bar carries a "
        "symbol the page cannot open"
    )
    # A selection is a redraw, never a refetch: every figure is already in hand.
    assert "wsym" not in _code_only(_js()).split("window.onhashchange")[1], (
        "opening a row must not trigger a payload refetch"
    )
    assert "draw()" in _fn("selectWatch")
    assert "load()" not in _fn("selectWatch")


def test_the_symbol_cell_is_a_real_control():
    """A `<button>`, not a click handler on a `<td>`.

    That is what brings the accessible name, the role, Enter and Space and the
    page's global `:focus-visible` ring without inventing any of them -- and a
    master-detail list whose master is mouse-only fails this page's own standard
    (`statCard` carries `tabindex` because "a tooltip reachable only by mouse is
    still hidden from anyone driving the page from the keyboard").

    The whole row carries the same `data-wsel` so a click anywhere selects, which
    means one handler serves both paths and neither can rot separately.
    """
    body = _fn("watchTable").replace("\n", " ")
    assert '<button class="wselb"' in body, (
        "the symbol cell is no longer a button, so the list is unreachable from "
        "the keyboard"
    )
    # The ROW carries the symbol and the one handler; the button's click bubbles to
    # it, so a button carrying data-wsel too would toggle the drawer twice.
    assert re.search(r'<tr class="[^"]*" data-wsel="\$\{esc\(w\.symbol\)\}"', body)
    # Its accessible name is the symbol, and the company name once one has arrived.
    assert "esc(w.symbol)}</b>" in body.replace(" ", "").replace("<b>", "<b>")
    # The full name must ride in the title, since the cell ellipses it. It reaches
    # there through `wselwhy` rather than inline: the same title also carries the held
    # marker's meaning, because that glyph is `aria-hidden` and a second nested `title`
    # would be a tooltip whose winner depends on where the pointer stopped. So the
    # pin is in two parts, and the fallback is the part that matters here.
    assert 'title="${esc(wselwhy(w,name))}"' in body, (
        "the symbol button's title is no longer wselwhy's sentence, so either the "
        "company name or the held fact has left the accessible name"
    )
    assert "constwhat=name||w.symbol" in _code_only(_js()).replace(" ", ""), (
        "wselwhy no longer falls back to the company name, so the title on an unheld "
        "row says nothing the ellipsed cell does not already show"
    )
    bind = _fn("bindWatchlist").replace(" ", "").replace("\n", "")
    assert "querySelectorAll('tr[data-wsel]')" in bind and (
        "el.onclick=()=>selectWatch(el.dataset.wsel)" in bind), (
        "one handler on the row must serve the mouse and the button's keyboard click"
    )
    # Re-clicking the open row closes its drawer: the table opens with none open,
    # and it must be able to return there.
    assert "S.wsym=symbol===S.wsym?null:symbol" in _fn("selectWatch").replace(" ", "")


def test_the_symbol_cell_carries_the_ellipsis_trio():
    """All three properties, because any one missing disables the other two.

    `min-width:0` (a flex/grid item refuses to shrink below min-content without
    it), `white-space:nowrap` (text-overflow only applies to a single line) and
    `text-overflow:ellipsis` with `overflow:hidden`. The idiom is `.mkdot`'s, and
    the reason is that "CrowdStrike Holdings, Inc." beside a symbol exceeds any
    share of a split card -- without the trio the pane widens instead.
    """
    css = _css().replace(" ", "").replace("\n", "")
    rule = css.split(".wselb{")[1].split("}")[0]
    for prop in ("min-width:0", "white-space:nowrap",
                 "overflow:hidden", "text-overflow:ellipsis"):
        assert prop in rule, (
            f".wselb lost {prop}, which silently disables the rest of the "
            f"truncation: the cell will widen the pane instead of ellipsing"
        )


def test_the_sort_reverses_on_a_second_click():
    """A click on the SORTED column flips its direction; a click on a new one
    starts descending for the derived columns and ascending for the symbol.

    A sort that only ever ascends passes any test that checks order once, which is
    why the reversal is pinned rather than the order. Verified in a browser over
    every column: `rvr` gave NVDA, SPY then SPY, NVDA on the second click, and
    `aria-sort` followed both times.
    """
    handler = _fn("bindWatchlist").replace(" ", "").replace("\n", "")
    assert "key===was[0]?key+':'+(was[1]==='desc'?'asc':'desc')" in handler, (
        "clicking the sorted column no longer reverses it"
    )
    assert "key+':'+(key==='symbol'?'asc':'desc')" in handler, (
        "a new column must open descending for a derived figure (the interesting "
        "end is the top) and ascending for the symbol (alphabetical)"
    )
    # The state that carries it, and its default: symbol-ascending, which is
    # `serialize.watchlist_data`'s own ORDER BY so the page and the CLI agree
    # about which row is first.
    js = _code_only(_js()).replace(" ", "").replace("\n", "")
    assert "wsort:'symbol:asc'" in js
    # aria-sort tracks the same two halves, or the glyph and the announcement
    # disagree.
    table = _fn("watchTable").replace(" ", "").replace("\n", "")
    assert "aria-sort=\"${col===key?(asc?'ascending':'descending'):'none'}\"" in table
    assert "col===key?(asc?'↑':'↓'):'⇅'" in table, (
        "the inactive double arrow is gone, so an unsorted column reads as "
        "unsortable"
    )


def test_nulls_sort_last_in_both_directions():
    """An absent figure is not a small one.

    A symbol holding no B-Xtrender has not stored enough sessions to have a
    reading, so it must never top an ascending sort, where it would read as the most
    extreme value in the column. Ties, the nulls among them, break on the symbol
    in both directions, so a block has a stable readable order rather than the
    payload's arrival order.
    """
    rows = [{"symbol": s, "bx_daily": v}
            for s, v in (("D", 12), ("C", None), ("F", 5), ("A", 5), ("E", None),
                         ("B", -3))]
    out = _node_run([
        "const S={quotes:{}};",
        *_page_fns("watchSort"),
        f"const rows={json.dumps(rows)};",
        "console.log(JSON.stringify(['asc','desc'].map(d=>{S.wsort='bxtrender:'+d;"
        " return watchSort(rows).map(w=>w.symbol).join('');})));",
    ])
    assert out == ["BAFDCE", "DAFBCE"]


def test_every_implied_vol_on_the_tab_is_attributed_to_whoever_measured_it():
    """This rule INVERTED when the source arrived, and the inversion is the point.

    What stood here before was an absence grep: the tab must never render the letters
    IV, because implied vol is not reachable for a symbol this journal does not hold.
    That premise was true of an implied vol this journal would COMPUTE, and it is
    still true -- nothing here computes one. It was never true of one this journal
    is TOLD. tastytrade publishes its own IV rank per underlying (`tasty.py`), so
    the tab carries a real one, and the rule that replaces the absence is the one
    that made the absence necessary in the first place:

        A FIGURE THIS JOURNAL DID NOT MEASURE MUST SAY WHOSE IT IS.

    That is `market_events.impact`'s rule, stored verbatim as "the FEED's judgement,
    not the journal's" and printed with that sentence beside it. So the assertions
    are all positive now. An absence grep would pass over a ring with no caption at
    all; naming the source is what cannot be faked.
    """
    watch = " ".join(_fn(name) for name in
                     ("watchTable", "watchDetail", "watchFilters", "wring"))
    labels = _code_only(watch)

    # The provenance sentence, spent at all three surfaces that show the figure: the
    # sortable header, the tile's caption, and the filter group's caption. One of the
    # three going missing is a rank on screen with nobody's name on it.
    assert labels.count("IVR_SOURCE") >= 3, (
        f"IVR_SOURCE is spent {labels.count('IVR_SOURCE')} times across the header, "
        f"the tile and the filter caption; every surface that prints tastytrade's "
        f"rank has to print whose rank it is"
    )
    # And that sentence actually names them, rather than being an empty slot.
    source = re.search(r'const IVR_SOURCE="([^"]*)"', _js())
    assert source, "IVR_SOURCE is gone, so nothing on the tab attributes the rank"
    for word in ("tastytrade's own", "52 weeks", "your tastytrade account"):
        assert word in source.group(1), (
            f"the attribution no longer says {word!r}: a reader cannot tell whose "
            f"figure this is, over what window, or how it got here"
        )

    # The level and the age travel WITH the rank. tastytrade sends its implied-vol
    # index and when it last updated it, and no year's low or high, so those two
    # are what the caption can state: the same rank on a modest level and on a
    # violent one are different trades, and a stale one must not read as current.
    detail = _fn("watchDetail")
    for part in ("ivr.iv_index", "ivr.as_of"):
        assert part in detail, (
            f"the rank's caption dropped {part}, so the figure no longer states the "
            f"level it is a position of or how old it is"
        )

    # The two ranks stay distinguishable on screen. Realised and implied are
    # different measurements, and the tab shows both -- an implied rank high while
    # the realised rank is low is the market charging more than the stock delivered,
    # which is only readable if the labels never blur.
    assert "realised vol" in labels or "realised vol" in detail, (
        "the realised figure lost its label, so two ranks share one vocabulary"
    )
    for part in ("rv_rank_low", "rv_rank_high", "rv_rank_windows"):
        assert part in detail, (
            f"the realised rank dropped {part}: it moved into the realised vol "
            f"tile's caption, it did not stop needing its own bounds"
        )


def test_the_attribution_sentence_survives_the_rewrite():
    """The footer sentences, and what each one is for.

    The first DISTINGUISHES the tab's two volatilities, and its wording had to change
    when the second one arrived. It used to end "implied vol needs an option chain
    this journal cannot reach", which was the honest sentence while the neighbouring
    rank was realised. With an IVR column two cells left it became a footer denying
    what the table above it shows -- caught by reading the rendered page, not by any
    assertion here, which is why this one now pins the CONTRAST rather than the
    denial.

    The second is the only instruction that turns this tab's dashes into numbers, so
    it names the symbols that are waiting.
    """
    body = _fn("watchlist") + _fn("watchTable")
    assert "realised vol is what the stock DID" in body
    assert "IVR is what the" in body and "market CHARGES" in body, (
        "the footer no longer contrasts the two volatilities, so a reader has no "
        "sentence telling them why the tab carries both"
    )
    assert "cannot reach" not in body, (
        "the footer is denying that implied vol is reachable while an IVR column is "
        "on screen two cells away"
    )
    assert "no stored history yet for ${\n      esc(thin.join(', '))}: the daily" in body, (
        "the footer no longer names the thin symbols, so a reader cannot tell "
        "which rows the daily price job will fill in"
    )
    # Collection runs by itself, so the page never sends a reader to a terminal.
    assert "optjournal bars" not in body
    # And the earnings column says whose dates it holds, in the order they win.
    assert "the one you recorded, " in body and "Nasdaq lists, else tastytrade" in body


def _submit_watch_search(typed: str, accepted: bool) -> dict:
    """Submit the Watchlist search box through the page's own `bindWatchlist`.

    `watchWrite` is the stand-in: it answers `accepted`, and records what the box
    and the filter held at the moment of the write. The box is `data-bound`, so a
    render writes the filter into it, and the stand-in `draw` does the same.
    """
    return _node_run([
        "const S={wsearch:" + json.dumps(typed) + "}; let seen=null, draws=0;",
        "const input={value:" + json.dumps(typed) + ",disabled:false,focused:false,",
        "  focus(){this.focused=true;},setSelectionRange(a){this.caret=a;}};",
        "const form={};",
        "const $=sel=>sel==='#waddf'?form:sel==='#wsearch'?input:null;",
        "const document={querySelectorAll:()=>[]};",
        "function draw(){draws++; input.value=S.wsearch;}",
        "async function loadQuotes(){}",
        "async function watchWrite(body){seen={body,value:input.value,",
        "  filter:S.wsearch,disabled:input.disabled};" + (
            " await 0; return true;}" if accepted else " return false;}"),
        *_page_fns("bindWatchlist"),
        "bindWatchlist();",
        "await form.onsubmit({preventDefault(){}});",
        "console.log(JSON.stringify({seen,value:input.value,disabled:input.disabled,",
        "  focused:input.focused,caret:input.caret,filter:S.wsearch,draws}));",
    ])


def test_a_refused_watchlist_symbol_can_be_corrected():
    """M30: the server refuses `BRK B`, and the search box stayed disabled with no
    way to fix the one character. It is live again, holds what was typed, keeps
    focus with the caret at the end, and the filter is the text in the box.
    """
    out = _submit_watch_search("BRK B", accepted=False)
    assert out["seen"]["body"] == {"symbol": "BRK B", "action": "add"}
    assert (out["disabled"], out["value"], out["focused"], out["filter"]) == (
        False, "BRK B", True, "BRK B")
    assert out["caret"] == len("BRK B"), "a correction would be typed at the start"


def test_a_watched_symbol_clears_the_search_box_and_its_filter_together():
    """L40: after a successful add the box kept the typed text while the filter it
    names was off, because `preserveInputs` put the text back over the empty
    render. Both are empty BEFORE the write's reload now, and the box is ready
    for the next symbol.
    """
    out = _submit_watch_search(" spy ", accepted=True)
    assert out["seen"]["body"] == {"symbol": "spy", "action": "add"}
    assert (out["seen"]["value"], out["seen"]["filter"]) == ("", ""), (
        "the reload after an add renders from a box and a filter still holding "
        "the symbol")
    assert (out["disabled"], out["focused"], out["value"]) == (False, True, "")


def _save_query_id(*saves: tuple[str, dict], redraw: bool = False) -> dict:
    """Save the Flex query id through the page's own `saveQueryId`, once per
    (typed, reply) pair, and report the field and its status span at the end.

    `redraw` stands in for the render a success triggers, and for any other one that
    lands while a status word is still held, doing what the real one does to this
    panel: the status span is rebuilt from `settingsPanel`'s markup, and the field
    keeps whatever `preserveInputs` read off the old one.
    """
    typed, replies = [t for t, _ in saves], [r for _, r in saves]
    return _node_run([
        "const S={}; const sent=[]; const setTimeout=()=>0;",
        "const nodes={'#qid':{value:''},'#qidmsg':{textContent:''}};",
        "const $=sel=>nodes[sel]||null;",
        f"const replies={json.dumps(replies)};",
        "async function save(body){sent.push(body); return replies[sent.length-1];}",
        "function redraw(){nodes['#qid']={value:nodes['#qid'].value};",
        "  nodes['#qidmsg']={textContent:heldNote('qidmsg')};}",
        "function load(){redraw();}",
        *([_page_const("HELD_MS")] if "const HELD_MS=" in _js() else []),
        *_page_fns("saveQueryId", "holdNote", "heldNote"),
        f"for(const t of {json.dumps(typed)})"
        "{nodes['#qid'].value=t; await saveQueryId('query_id','qid');}",
        # One more redraw (a theme chip, a landing load) INSIDE the hold, which is
        # where a stale "saved" comes back from.
        *(["redraw();"] if redraw else []),
        "console.log(JSON.stringify({sent,field:nodes['#qid'].value,",
        "  said:nodes['#qidmsg'].textContent}));",
    ])


def test_a_saved_query_id_says_so_after_the_redraw_and_shows_what_was_stored():
    """L41: "saved" was written into the status span and the reload that followed
    rebuilt the panel at once, so the confirmation vanished before it could be
    read; and the field kept "  123  " because `preserveInputs` put the typed text
    back over the stored, trimmed value.
    """
    out = _save_query_id(("  1591754  ", {"ok": True, "kind": "settings"}))
    assert out == {"sent": [{"query_id": "1591754"}], "field": "1591754",
                   "said": "saved"}
    panel = _fn("settingsPanel")
    for span in ("qidmsg", "cqidmsg"):
        assert f"heldNote('{span}')" in panel, f"#{span} is rebuilt empty"


def test_a_refused_query_id_shows_the_servers_reason_and_keeps_the_text():
    out = _save_query_id(("abc", {"ok": False, "kind": "query_id",
                                  "message": "'abc' is not a Flex query id"}))
    assert out == {"sent": [{"query_id": "abc"}], "field": "abc",
                   "said": "'abc' is not a Flex query id"}


def test_a_refusal_ends_the_saved_that_was_being_held():
    """L53: "saved" is held for four seconds so a reload cannot wipe it, and the
    refusal branch left that hold standing. Save a valid id, type `bad!`, save
    again within the four seconds, and the next redraw (the theme chip, a load, any
    of them) rebuilt the span from the hold and put "saved" back beside the value the
    server had just refused, while the stored id was still the previous one. Driven
    in headless Chromium on a copy of the real journal too.
    """
    refusal = "'bad!' is not a Flex query id"
    out = _save_query_id(
        ("1591754", {"ok": True, "kind": "settings"}),
        ("bad!", {"ok": False, "kind": "query_id", "message": refusal}),
        redraw=True,
    )
    assert out["sent"] == [{"query_id": "1591754"}, {"query_id": "bad!"}]
    assert out["field"] == "bad!", "the refused text is what the reader must correct"
    assert out["said"] == "", (
        f"a redraw after the refusal says {out['said']!r}: the held word outlived "
        "the claim it was making")


#: How the stand-in `/api/quotes` answers: never, or with a refused connection.
#: A failure stops after 50 asks, so a page that loops ends with a count to read.
_QUOTE_REPLIES = {
    "pending": "return new Promise(()=>{});",
    "failing": "if(asks>50) return new Promise(()=>{});"
               " throw new TypeError('Failed to fetch');",
}


@pytest.mark.parametrize("reply", sorted(_QUOTE_REPLIES))
def test_opening_the_watchlist_asks_for_quotes_once(reply):
    """Each ask costs the server three requests per symbol, and the latch was the
    REPLY's stamp: one open plus three redraws sent four asks while the first was
    out, and a failing ask redrew, found no stamp and asked again with no pause,
    146 times in 200ms. The page's own `quotesDue` and `loadQuotes`, with `draw`
    standing in as the trigger line the real one runs, and Refresh pressed during
    the ask.
    """
    assert "if(quotesDue()) loadQuotes(false);" in _fn("draw")
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const S={tab:'watchlist',state:{watchlist:[{symbol:'SPY'}]},wqat:0,",
        "  quoting:false};",
        "let asks=0; const $=()=>null; function note(){} async function load(){}",
        f"async function fetch(){{asks++; {_QUOTE_REPLIES[reply]}}}",
        *_page_fns("quotesDue", "loadQuotes"),
        "function draw(){if(quotesDue()) loadQuotes(false);}",
        "for(let i=0;i<4;i++) draw();",
        "loadQuotes(true);",
        "await new Promise(r=>setTimeout(r,50));",
        "console.log(JSON.stringify({asks}));",
    ])
    assert out["asks"] == 1, out


def test_a_refused_stop_watching_hands_its_button_back():
    """The same failure one button over: "stop watching" disabled itself and a
    refusal (any `!ok` reply, `busy` or `database` included) draws nothing, so
    the button stayed dead with the drawer still open under it.
    """
    out = _node_run([
        "const S={wsym:'SPY'};",
        "const b={dataset:{wrm:'SPY'},disabled:false};",
        "const $=()=>null;",
        "const document={querySelectorAll:sel=>sel==='[data-wrm]'?[b]:[]};",
        "const confirm=()=>true;",
        "function draw(){}",
        "async function loadQuotes(){}",
        "async function watchWrite(){return false;}",
        *_page_fns("bindWatchlist"),
        "bindWatchlist();",
        "await b.onclick();",
        "console.log(JSON.stringify({disabled:b.disabled,wsym:S.wsym}));",
    ])
    assert out == {"disabled": False, "wsym": "SPY"}


def test_the_typed_field_is_preserved_across_a_render_and_not_across_subjects():
    """`loadQuotes()` calls `draw()` on its own, so a redraw lands mid-typing.

    This guarded a note editor until the note panel went. The editor's textarea went
    with it and so did the `textarea` half of the selector -- a selector matching
    nothing is a mechanism no test can reach. Both halves are back, because the
    journal form brought eleven textareas and a select, and neither failure the
    guard was written for ever went away:

    Preserved across a render of the SAME row: a quote landing mid-sentence otherwise
    eats the text, the focus and the caret, exactly as it once ate the add field's.

    NOT preserved across subjects, which is the sharper bug. An id is unique per
    RENDER, not per subject, so `#wearn` is the earnings field whatever row is open:
    selecting another symbol restored the previous symbol's typed date under the new
    symbol's heading, and Save would have written it there. Verified in a browser
    both ways.
    """
    helper = _code_only(_js())
    keep = helper[helper.index("function preserveInputs"):]
    assert "#body input" in keep, (
        "preserveInputs no longer scans the panel's inputs, so the earnings date "
        "loses what was typed on every redraw"
    )
    assert "textarea" in keep and "select" in keep, (
        "the journal form's fields are textareas and a select, so a redraw "
        "mid-sentence discards writing this database cannot rebuild"
    )
    # The other half of the rule that once removed `textarea`: a selector may only
    # name what the page actually renders, or it is a mechanism no test can reach.
    assert "<textarea" in _fn("jfield") and "<select" in _fn("jfield"), (
        "the selector names textarea and select but the page renders neither -- "
        "either restore the fields or narrow the selector back"
    )
    assert "subject:el.dataset.subject" in keep.replace(" ", ""), (
        "the subject is not captured, so a date typed for one symbol can be "
        "restored under another"
    )
    # Every journal field carries the anchor it belongs to, for the same reason the
    # earnings date carries its symbol: opening another decision's editor with text
    # unsaved in this one would otherwise restore this decision's sentence under
    # that one's heading, and Save would file it there.
    assert 'data-subject="${esc(anchor)}"' in _fn("jfield"), (
        "the journal fields do not name the decision they belong to, so text typed "
        "for one write-up can be restored into another's"
    )
    # And the field it now protects actually carries a subject to be checked against.
    assert 'id="wearn" data-subject="${esc(w.symbol)}"' in _fn("watchDetail"), (
        "the earnings field lost its id or its subject, so preserveInputs either "
        "skips it or cannot tell which symbol the text belongs to"
    )
    restore = helper[helper.index("function restoreInputs"):]
    assert "!==was.subject)return" in restore.replace(" ", ""), (
        "a field whose subject changed under it must be dropped, not reconciled"
    )
    # It writes through the same endpoint, and an emptied box CLEARS -- which is what
    # web._watchlist_write's key-present semantics were built for. The field is the
    # earnings date now that the note editor has gone; `note` is still a writable
    # column, reachable from `optjournal watch --note`, so the SEMANTICS did not move
    # with the panel that used to exercise them.
    assert 'data-wfield="earnings_on"' in _fn("watchDetail")
    assert "body[wf.dataset.wfield]=el.value" in _fn("bindWatchlist").replace(" ", ""), (
        "the field's value must be sent unmodified, or an emptied box cannot clear "
        "a recorded date"
    )


def test_the_gate_counts_on_screen_match_the_python_constants():
    """A dash names the count it is waiting for, and 120 must be the real gate.

    The page holds its own copy of both gates because a count alone cannot explain
    a dash -- "43" means nothing without "of 120" -- and neither gate is on the wire
    (they are constants of the arithmetic, not facts about a symbol). A copy needs a
    test, or a retune in `trend.py` leaves the screen explaining a dash with a
    threshold that no longer applies, which is exactly the drift `PARAMS_CAPTION`
    and `BANDS_SOURCE` exist to prevent one level down.
    """
    from optjournal import trend, vol  # noqa: PLC0415 - local to this test

    js = _code_only(_js())
    assert f"const BX_SETTLED={trend.MIN_SETTLED};" in js, (
        f"the page explains a B-Xtrender dash against a gate that is not "
        f"trend.MIN_SETTLED ({trend.MIN_SETTLED})"
    )
    assert f"const RVR_WINDOWS={vol.RANK_MIN_WINDOWS};" in js, (
        f"the page explains a rank dash against a gate that is not "
        f"vol.RANK_MIN_WINDOWS ({vol.RANK_MIN_WINDOWS})"
    )
    # And the tile's caption is the leaf's own generated sentence, so a retune of
    # the periods cannot leave the screen claiming the old ones.
    assert trend.PARAMS_CAPTION in js, (
        "the B-Xtrender tile's caption no longer matches trend.PARAMS_CAPTION, so "
        "the periods on screen are not the periods that produced the figure"
    )
    # Each dash actually spends them, or the constants are decoration.
    assert "BX_SETTLED} sessions stored" in _fn("watchTable")
    assert "BX_SETTLED} ISO weeks stored" in _fn("watchDetail")
    # `wrankwhy` is an arrow const rather than a `function`, so it is read out of
    # the whole script: it is one sentence shared by the cell's title and the
    # tile's caption, which is the point of it existing at all.
    assert "RVR_WINDOWS} windows measured" in js


def test_the_held_marker_is_rendered_and_says_what_it_means():
    """`Watch.held` shipped on the wire with NO reader, and this is that gap closed.

    The defect shape is specific and worth naming, because it is invisible to every
    other check here: a payload key can be emitted by `serialize` (serialize.py:971),
    declared on the `Watch` typedef, pass the contract test that pairs those two, and
    still be read by nothing at all. The contract test asks whether the page DECLARES
    what the payload sends. It cannot ask whether the page SPENDS it. So the marker the
    tab needs most -- the one fact a quote screen cannot show, that you have positions
    open on this name -- was declared and never drawn, and the plan recorded it as
    built.

    Three assertions, because the marker fails in three separate ways. Unread: the
    row does not branch on `held`. Unexplained: the glyph is `aria-hidden`, so if the
    title does not carry the sentence then a screen reader gets a symbol and no fact,
    and a hover gets the company name only. Untheming: a hex here wears Leather's
    brass on Admiralty and Ledger, which is the defect the performance chart shipped
    once already with `#0a0806` hardcoded into a stroke.
    """
    row = _fn("watchTable")
    assert "w.held" in row, (
        "watchTable no longer branches on Watch.held, so the payload key is back to "
        "having no reader and the held marker is not drawn on any row"
    )
    assert 'class="whold"' in row, \
        "the held marker's class is gone, so nothing in the stylesheet can reach it"

    # The sentence, and the fact that it is spent. `wselwhy` is an arrow const, so it
    # is read out of the whole script like `wrankwhy` above.
    js = _code_only(_js())
    assert "you hold" in js and "plural(n,'option position')} on it" in js, (
        "the held marker's title no longer says what the mark means, and the glyph is "
        "aria-hidden -- so the row states a fact only in pixels"
    )
    assert "title=\"${esc(wselwhy(" in row, (
        "the symbol button's title is no longer wselwhy's sentence, so either the "
        "held fact is unreachable or it is in a second nested title attribute"
    )

    # Themed, not hardcoded. `--accent` is defined by :root and re-defined by both
    # other themes (app.css:53, :136, :203), which is what makes the marker travel.
    marker = re.search(r"\.whold\{([^}]*)\}", _css())
    assert marker, ".whold lost its rule, so the marker renders at body colour and size"
    assert "var(--accent)" in marker.group(1), (
        f"the held marker's colour is not a theme variable: {marker.group(1)!r} -- a "
        f"hex here is Leather's brass worn on Admiralty and Ledger"
    )


# --------------------------------------------------------------------------
# The filter row and the two gauges.
#
# Same trade as the section above, and one addition worth naming: the gauges'
# ARITHMETIC is not here at all. It is in static/watch.js under node tests, because
# an inverted knob or an arc scaled by the radius renders a well-formed picture that
# contains no `undefined` and no `NaN` -- nothing in this file, and nothing in the
# sweep, can see it. What is pinned here is the part Python can see and would
# otherwise drift: that the numbers on screen are the numbers the Python constants
# produced, and that a control which hides every row says so.
#
# Verified in a real browser first (demo journal, 1600x2400, three watched rows):
# company-name search narrowed to one row while the box kept its caret through four
# redraws, each bucket and each band narrowed and named itself when it emptied the
# table, the earnings chip enabled the moment a date was recorded and excluded the
# 14d row while keeping the 80d and the dateless ones, and Clear filters restored all
# three rows with the previously open row still open. One defect came out of that
# session and is fixed with its own assertion below.
# --------------------------------------------------------------------------


def test_the_meter_scale_is_fixed_at_the_indicators_own_bounds():
    """The literal -50 and +50 reach `meterKnob`, so the meter cannot auto-scale.

    B-Xtrender is an RSI minus 50, so [-50, +50] is a real statable bound rather than
    a preference -- and three years of TSLA used only [-35.6, +41.6] of it. Scaling to
    the visible rows instead would make one knob position mean a different reading on
    every refresh, and two symbols compared side by side would be read off two
    different scales.

    The bounds and the box travel as ONE object, which is the other half: the numbers
    printed at the ends of the scale and the knob's position between them are read from
    the same four fields, so a picture that disagrees with its own labels cannot be
    written. `meterKnob` clamps rather than extrapolating (a node test), so a value
    past the bound is pinned at the end instead of drawn off the track.
    """
    js = _code_only(_js()).replace(" ", "")
    assert "constWMETER={x:6,w:156,lo:-50,hi:50}" in js, (
        "the meter's domain is no longer the indicator's own [-50, +50] stated as "
        "literals beside its box"
    )
    meter = _fn("wmeter")
    assert "meterKnob(w.bx_daily,WMETER)" in meter.replace(" ", ""), (
        "the knob is not placed by the tested helper against the fixed box"
    )
    # The scale's ends are PRINTED, from the same object, and nothing near the meter
    # measures the data to find them.
    assert "WMETER.lo" in meter and "WMETER.hi" in meter, (
        "the scale ends are no longer read from the box the knob is placed against"
    )
    for measured in ("Math.min", "Math.max", "reduce("):
        assert measured not in meter, (
            f"{measured} in the meter means the scale is being derived from the rows "
            f"on screen, which is the auto-scaling this test exists to prevent"
        )


def test_the_band_caption_matches_the_constants_that_produced_it():
    """The bucket chips' numbers and their provenance sentence are `trend.py`'s.

    B-Xtrender publishes no oversold or overbought level at all -- no hline, no level
    inputs, only zero crossed with rising-or-falling -- so any band on screen is
    IMPORTED, and an imported threshold with no provenance is one its reader cannot
    audit. `BANDS_SOURCE` is the sentence that names the import and, in the same
    breath, refuses the convention's valuation words: "oversold" and "overbought" are
    claims about what a share is worth, and this is a statement about the shape of
    recent closes.

    Both halves are bound to Python, so a retune of the band cannot leave the row
    offering the old one with nothing on screen saying so.
    """
    from optjournal import trend  # noqa: PLC0415 - local to this test

    js = _code_only(_js())
    assert f"const BX_LO={int(trend.BX_OVERSOLD)};" in js, (
        f"the low band chip is not cut at trend.BX_OVERSOLD ({trend.BX_OVERSOLD})"
    )
    assert f"const BX_HI={int(trend.BX_OVERBOUGHT)};" in js, (
        f"the high band chip is not cut at trend.BX_OVERBOUGHT "
        f"({trend.BX_OVERBOUGHT})"
    )
    assert trend.BANDS_SOURCE in js, (
        "the band caption is no longer trend.BANDS_SOURCE, so the page can quote a "
        "provenance the constants no longer have"
    )
    # And each is actually SPENT: the labels are generated from the cut points, and
    # the sentence is rendered in the row's caption.
    labels = _code_only(_js()).replace(" ", "")
    assert "low:'below'+num(BX_LO,0)" in labels and "high:'above+'+num(BX_HI,0)" in labels, (
        "the chip labels are typed rather than generated, so one can read 'below -20' "
        "after the band has moved"
    )
    assert "BX_BANDS" in _fn("watchFilters"), "the provenance sentence is not rendered"
    # The band belongs to ONE arm, and the row says which: +/-20 cuts the outer ~10%
    # of the daily short arm and about a third of the long one, so a caption that did
    # not name the arm would be describing a bucket that holds a different share of
    # the sessions depending on which series you read it against.
    assert "daily short arm" in _fn("watchFilters")


def test_the_indicator_parameters_are_on_screen():
    """A figure headed BXTRENDER with no periods stated cannot be reproduced.

    B-Xtrender at 5/20/15 and B-Xtrender at other settings are different numbers, so
    the tile's caption is `trend.PARAMS_CAPTION` -- generated in Python from the
    constants themselves, which is what stops a retune leaving the screen claiming
    the old periods. The same gap `impact_source` closes for the calendar feed.
    """
    from optjournal import trend  # noqa: PLC0415 - local to this test

    assert trend.PARAMS_CAPTION in _code_only(_js())
    assert "title=\"${esc(PARAMS_CAPTION)}\"" in _fn("watchDetail").replace(" ", ""), (
        "the daily tile no longer captions itself with the generated sentence"
    )
    # The column header spends it too, so a reader scanning the table can reach the
    # periods without opening a row.
    assert "PARAMS_CAPTION" in _fn("watchTable")


def test_the_ivr_chips_and_the_ring_tick_read_one_constant():
    """The picture and the filter cannot disagree about where the cut point is.

    One page constant, bound to `iv.IVR_HIGH`, spent three times: the two chip labels
    and the ring's threshold tick. If the tick were drawn from its own literal, a
    retune would move the chips and leave the mark where it was -- a gauge whose
    reference line contradicts the control beside it, which is worse than having no
    mark at all.

    THIRTY IS THE READER'S LINE, and the caption has to say that rather than imply
    research put it there. tastytrade, whose formula this rank uses, publish 50 as the
    level premium selling leans on, 80 as extreme and 20 as depressed. 30 is none of
    those: it is a wider net, chosen by the person running the screen. A chip may cut
    wherever its reader wants; what it may not do is borrow someone else's authority
    for the choice. So the assertion is on both halves -- the number, and the sentence
    disclaiming whose number it is.
    """
    from optjournal import iv  # noqa: PLC0415 - local to this test

    js = _code_only(_js())
    assert f"const IVR_HIGH={int(iv.IVR_HIGH)};" in js, (
        f"the IVR chips are not cut at iv.IVR_HIGH ({iv.IVR_HIGH})"
    )
    bands = re.search(r'const IVR_BANDS="([^"]*)"', _js())
    assert bands, "IVR_BANDS is gone, so the cut point is on screen unexplained"
    for word in ("your own", "tastytrade"):
        assert word in bands.group(1), (
            f"the band caption no longer says {word!r}: 30 has to read as the "
            f"reader's own screening line and not as anyone's published level"
        )
    flat = js.replace(" ", "")
    assert ("upper:'IVR>'+num(IVR_HIGH,0)" in flat
            and "lower:'IVR<='+num(IVR_HIGH,0)" in flat), (
        "the chip labels no longer come from the constant, so they can name a cut "
        "point the filter does not use"
    )
    # The tick, from the SAME constant, as a fraction of a turn rather than a
    # percentage -- `ringPoint` takes a turn, and 30 would be thirty laps.
    tick = _fn("wring").replace(" ", "")
    assert tick.count("ringPoint(IVR_HIGH/100,") == 2, (
        "both ends of the tick must come from the same fraction as the chips, or the "
        "mark and the control point at two different numbers"
    )


def test_the_ring_caption_names_its_window_and_its_bounds():
    """A 0-to-100 arc in an options journal reads as IV rank to anyone who has one.

    So the tile states, in words, what it shows: the window (a trailing year, in
    the label), the figure, and the implied vol it is a position of. The year's
    low and high are not here: the rank is tastytrade's own, and their reply
    carries the rank and the level without the bounds it was placed between.

    NO VERDICT WORD. "Elevated" is a claim about a level against some normal, and
    nothing here establishes a normal; the slot prints the measurement instead.
    """
    ring = _fn("watchDetail")
    assert "ivr · iv rank, 1y" in ring, (
        "the tile no longer names what it ranks or over what window"
    )
    assert "ivr.iv_index" in ring, "the caption dropped the level the rank places"
    # The LEVEL beside the rank, which is the pair that makes a rank legible: 78.7 on
    # an implied vol of 33.6% and 78.7 on one of 90% are the same position and
    # completely different trades.
    assert "implied vol is" in ring, (
        "the caption no longer prints the implied vol the rank is a position of, so a "
        "high rank on a modest level is indistinguishable from one on a violent level"
    )
    # Absent, it is a dash whose title says WHICH absence -- not fetched, no
    # credentials, not ranked, or failed -- because those have different remedies.
    assert "wdash(ivrWhy(w.symbol))" in ring.replace(" ", "")
    # NO VERDICT WORD, even now that one would be attributable. tastytrade's "premium
    # selling favored" belongs to their 50, and this tab cuts at the reader's 30: a
    # verdict imported across a different threshold is advice the number does not
    # support. The measurement prints instead.
    for verdict in ("Elevated", "elevated", "favored", "favoured"):
        assert verdict not in ring, (
            f"the ring is passing a verdict ({verdict}): the tab cuts at 30 and that "
            f"word is calibrated on 50, so it would recommend on the strength of a "
            f"threshold nobody applied"
        )


def test_the_gradient_stops_carry_no_colour_attribute():
    """A presentation attribute cannot hold a `var()`, so a colour in one is a colour
    no theme can repaint.

    This is the defect the performance chart shipped with: its line and its dot halo
    were SVG attributes holding hexes, one of them Leather's own background, so on
    Admiralty the dots were ringed in a brown the page no longer contained. The
    stylesheet check cannot see an attribute, which is why that chart sat out the
    first theme release entirely.

    So the meter's gradient stops carry CLASSES and the colours live in app.css, where
    `test_no_colour_literal_lives_outside_a_theme_block` and the theme-parity check
    both reach them.
    """
    meter = _fn("wmeter")
    assert "<linearGradient" in meter, "the meter lost its gradient"
    stops = re.findall(r"<stop[^>]*>", meter)
    assert len(stops) == 3, f"expected three stops, found {stops}"
    for stop in stops:
        assert "stop-color" not in stop, (
            f"a stop carries a colour attribute ({stop}), which survives every theme "
            f"swap unchanged"
        )
        assert "class=" in stop, "a stop with no class cannot be coloured at all"
    css = _css().replace(" ", "").replace("\n", "")
    for name, var in (("lo", "--badfill1"), ("mid", "--bg2"), ("hi", "--okfill1")):
        assert f".wmeterstop.{name}{{stop-color:var({var})}}" in css, (
            f"the {name} stop has no themed colour in app.css"
        )
    # The knob likewise: it takes the page's own sign palette through currentColor
    # rather than naming a colour of its own.
    assert "fill:currentColor" in css.split(".wmknob{")[1].split("}")[0]
    assert "'pos'" in meter and "'neg'" in meter, (
        "the knob no longer carries a sign class, so it cannot be tinted at all"
    )


def test_an_unknown_earnings_date_is_not_excluded():
    """The earnings filter excludes only dates you RECORDED.

    Sparse nulls are the normal state of this column, not an edge: `earnings_on` is
    typed, so most rows carry none for a long time. Dropping them would present the
    filtered list as "nothing here reports within 28 days" when the truth is "nothing
    here reports within 28 days that you have told me about" -- a claim this journal
    has no source for, since nothing it can reach publishes an earnings date.

    The rule is `earningsSoon` in watch.js, where node tests run the mixed set (14
    days, 80 days, null, and the -1 past case) rather than reading it. It is a
    function and not an inline comparison for one measured reason: `null >= 0` is TRUE
    in JavaScript, so the obvious spelling hides every dateless row the moment the
    filter goes on, silently and only while the chip is pressed. Verified in a browser
    over a mixed set: NVDA at 14d dropped out, SPY at 80d and the dateless ZZZDEMO
    stayed.
    """
    rows = _fn("watchRows").replace(" ", "")
    assert "earningsSoon(w.earnings_in_days,WEARN_SOON)" in rows, (
        "the earnings filter is comparing days inline again; `null >= 0` is true in "
        "JavaScript, so that spelling hides every row with no date recorded"
    )
    assert "constsoon=w=>earningsSoon(w.earnings_in_days,WEARN_SOON)" in rows
    assert "!(S.wearn==='out'&&soon(w))" in rows, (
        "hiding must EXCLUDE the near ones rather than keep them, and only while the "
        "toggle is pressed"
    )
    assert "!(S.wearn==='in'&&!soon(w))" in rows, "the keep-only toggle is gone"
    # The chip says what it does, because both readings of it are defensible and they
    # differ by the whole table.
    chip = _fn("watchFilters")
    assert "Hiding keeps a row with no date" in chip, (
        "the toggle's tip no longer states that a row with no date is kept"
    )
    # And it is disabled, with its own reason, when no row carries a date at all --
    # rather than offered as a control that would hide nothing.
    flat = chip.replace(" ", "").replace("\n", "")
    assert flat.count("!dated)") == 2 and "${off?'disabled':''}" in flat, (
        "the chip is offered even when no date exists anywhere, where pressing it "
        "cannot change the list"
    )
    assert "no watched symbol carries an earnings date yet" in chip


def test_a_filter_matching_nothing_says_which_control_is_hiding_the_rows():
    """A non-empty watchlist with an empty filtered set has no first row.

    Which makes it a STATE, not an edge to be discovered at runtime: the likely
    accidental implementation is a blank `<tbody>` beside a detail pane reading from
    `undefined`, and `sweep.check_no_junk_bindings` fails on exactly that. Both panes
    are specified, and both name the CONTROL -- a reader who typed in the search box
    and then pressed a bucket chip cannot see which of the two emptied the table.

    One sentence, one function, spent by both panes, so they cannot describe two
    different situations.
    """
    said = _fn("wnorows")
    assert "plural(total,'watched symbol')} are hidden by" in said
    active = _fn("wactive")
    for control in ("the search box", "the BXTRENDER filter", "the IV rank filter",
                    "the EARNINGS filter"):
        assert control in active, f"an empty result cannot name {control}"
    # The search TERM is quoted back, because a typo is the likeliest cause.
    assert 'the search box ("${needle}")' in active
    # The table's colspan row, with the way out beside it.
    table = _fn("watchTable").replace(" ", "").replace("\n", "")
    assert "cols=ranked?7:6" in table
    assert '<tdcolspan="${cols}"class="empty">' in table, (
        "the empty row does not span the table's columns")
    assert "esc(wnorows())" in table and "data-wclear" in table
    assert "${body||none}" in table, (
        "the empty row is not rendered in place of an empty body, so the table shows "
        "a bare header and the reader is left guessing"
    )
    # With the drawer, an empty filtered set simply has no row to open; the table's
    # sentence is the whole state. The open symbol survives it, so clearing the
    # filter brings the drawer back.
    tab = _fn("watchlist").replace(" ", "").replace("\n", "")
    assert "S.wsym&&rows.some(w=>w.symbol===S.wsym)?S.wsym:''" in tab, (
        "the drawer can render from a row the filter is hiding"
    )
    assert "S.wsym=null" not in _fn("watchRows"), "the filter must not clear the choice"
    # Clearing empties the FIELD as well as the state. Caught in a browser: the
    # preserver restored "nvidnvidzzz" over the freshly rendered empty box, so the
    # table showed every row while the search box described a filter that was no
    # longer applied. The box is bound to `S.wsearch`, so the render's empty value
    # is the one that stays.
    bind = _fn("bindWatchlist").replace(" ", "").replace("\n", "")
    assert "S.wsearch='';S.wbx=null" in bind, "Clear filters leaves the search on"
    search = _fn("watchFilters")
    assert "data-bound" in search[search.index('id="wsearch"'):].split(">", 1)[0], (
        "the search box is not bound to its filter, so the preserver puts the old "
        "text back over a cleared search"
    )


def test_the_search_input_carries_an_id():
    """Or `preserveInputs` drops what the reader typed on the next redraw.

    The helper is keyed by `id` because that is what survives an innerHTML
    replacement, and this field redraws the whole tab on every keystroke -- so without
    an id the box would lose its text, its focus and its caret on the first character.
    That is exactly what happened to `#wadd`, which is why the helper exists at all.

    And it carries NO `data-subject`: a search box is not editing one symbol, so its
    text must survive a change of selection rather than being dropped with it.
    """
    filters = _fn("watchFilters")
    assert 'id="wsearch"' in filters, "the search box has no id, so a redraw eats it"
    box = filters[filters.index('id="wsearch"'):filters.index('id="wsearch"') + 400]
    assert "data-subject" not in box.split("</div>")[0], (
        "a data-subject on the search box would drop the reader's query whenever "
        "another row was opened"
    )
    # Its value is rendered FROM state, so the box and the filter agree after any
    # redraw, and the handler writes state on input.
    assert 'value="${esc(S.wsearch||\'\')}"' in filters
    assert "sb.oninput" in _fn("bindWatchlist"), "typing does not narrow the list"
    # The placeholder says whether company search is available yet, because the name
    # only exists after Refresh has run -- offering "symbol or company" before that
    # would silently match nothing.
    assert "Symbol or company" in filters and "company names arrive with" in filters
    assert "named" in filters, "the placeholder is not derived from what arrived"


# --------------------------------------------------------------------------
# POST /api/jobs/run, and the 503 guard that had to land with it.
#
# These use a SCRATCH archive rather than RAW_DIR, and that is not incidental:
# `market` reaches a rate-limited feed and `sync` spends an IBKR request against a
# lockout budget, so every test here targets a job whose work is stubbed or whose
# refusal happens before any work begins.
# --------------------------------------------------------------------------


def _get(base: str, path: str) -> tuple[int, dict]:
    """A GET through a real server, matching `_post`'s shape."""
    import urllib.error  # noqa: PLC0415 - local to this helper
    import urllib.request  # noqa: PLC0415

    try:
        with urllib.request.urlopen(f"{base}{path}", timeout=10) as response:  # noqa: S310
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_an_unknown_job_is_a_400_that_names_the_real_ones(populated, tmp_path):
    """400, not 500, and the reply lists what IS runnable.

    An endpoint that answers "unknown job" without saying which exist makes the
    caller guess -- and the names are underscore-separated here while MeshClaw's
    are hyphenated (`bars_daily` versus `optjournal-bars-daily`), which is exactly
    the typo a reader will make.
    """
    with web.serve_ephemeral(db_path=populated, archive_dir=tmp_path) as base:
        status, payload = _post(base, "/api/jobs/run", {"job": "bars-daily"})
    assert status == 400
    assert payload["kind"] == "unknown"
    assert "bars_daily" in payload["jobs"], (
        "the 400 does not name the jobs that exist, so a hyphen typo is a dead end"
    )


def test_a_job_run_is_recorded_and_its_status_is_readable_afterwards(
    populated, tmp_path, monkeypatch
):
    """The whole round trip: POST returns an id, GET returns that run's row.

    202 rather than 200 on the POST, because the outcome lives in the ledger and
    the page must read it from there -- there is no worker thread until step 6, but
    the contract is the one step 6 needs.
    """
    import dataclasses  # noqa: PLC0415 - local to this test

    from optjournal import jobs as mod  # noqa: PLC0415 - local to this test

    monkeypatch.setattr(mod, "JOBS", tuple(
        dataclasses.replace(job, run=lambda _c, _x: mod.Outcome("ok", "stubbed", 1, 1))
        if job.name == "market" else job
        for job in mod.JOBS
    ))
    with web.serve_ephemeral(db_path=populated, archive_dir=tmp_path) as base:
        status, started = _post(base, "/api/jobs/run", {"job": "market"})
        assert status == 202, f"expected 202, got {status}: {started}"
        assert started["run_id"] > 0
        code, run = _get(base, f"/api/jobs/run?id={started['run_id']}")

    assert code == 200
    assert (run["job"], run["status"], run["detail"]) == ("market", "ok", "stubbed")
    assert run["finished_at"], "the run was never stamped finished"


def test_asking_for_a_run_that_does_not_exist_is_a_404(populated, tmp_path):
    """So a stale id in a poll loop stops rather than reading someone else's row."""
    with web.serve_ephemeral(db_path=populated, archive_dir=tmp_path) as base:
        status, payload = _get(base, "/api/jobs/run?id=999999")
    assert status == 404
    assert payload["kind"] == "missing"


def test_a_non_numeric_run_id_is_refused(populated, tmp_path):
    """`?id=abc` must not become `id=0` and quietly 404 for the wrong reason."""
    with web.serve_ephemeral(db_path=populated, archive_dir=tmp_path) as base:
        status, payload = _get(base, "/api/jobs/run?id=abc")
    assert status == 400
    assert payload["kind"] == "id"


def test_the_run_endpoint_takes_its_target_in_the_body_not_the_path():
    """What keeps `do_POST`'s routing to exact string comparisons.

    That matters structurally rather than stylistically: the `Origin` guard sits
    ahead of the router, and `test_the_origin_check_precedes_the_route_check` pins
    it there by finding the FIRST path comparison. A route like
    `/api/jobs/run/<name>` would need prefix matching, and a prefix match is where
    an endpoint slips past a guard that checks exact paths.
    """
    import inspect  # noqa: PLC0415 - local to this test

    routing = inspect.getsource(web._Handler._route_post)
    assert '"/api/jobs/run"' in routing, "the run route is gone"
    assert "startswith" not in routing and "split" not in routing, (
        "do_POST's routing now does prefix matching, so a path can be routed "
        "without matching a literal the Origin guard's ordering test can see"
    )
    body = inspect.getsource(web._Handler._job_run)
    assert "_body()" in body, "the job target no longer comes from the request body"


def test_a_locked_database_answers_503_rather_than_dropping_the_connection(
    populated, tmp_path, monkeypatch
):
    """MEASURED, not assumed, and the measurement is why this guard exists.

    `do_POST` caught nothing and `BaseHTTPRequestHandler` has no error handler, so
    a `sqlite3.OperationalError` escaped the handler and the connection was
    dropped. Against a journal held by `BEGIN EXCLUSIVE`, a real request got:

        POST /api/watchlist  -> RemoteDisconnected: Remote end closed connection
                                without response, after 16.06s
        GET  /api/state      -> 200 in 0.03s

    16 seconds is one `BUSY_TIMEOUT_MS`, and the GET succeeds because WAL lets
    readers through. So the page showed a browser network error naming neither the
    cause nor the fact that waiting would fix it.

    Exercised through a REAL server against a REAL exclusive lock rather than by
    stubbing the error, because the thing under test is what reaches the socket.
    The server's wait is shortened to 0.3 s: what is measured is the reply after
    the wait, not the wait's length.
    """
    from optjournal import db  # noqa: PLC0415 - local to this test

    monkeypatch.setattr(db, "BUSY_TIMEOUT_MS", 300)
    conn = connect(populated)
    conn.execute("BEGIN EXCLUSIVE")
    conn.execute("INSERT OR IGNORE INTO watchlist (symbol, note, added_at)"
                 " VALUES ('LOCKHOLDER', NULL, '2026-08-09')")
    try:
        with web.serve_ephemeral(db_path=populated, archive_dir=tmp_path) as base:
            status, payload = _post(base, "/api/watchlist", {"symbol": "SPY"})
    finally:
        conn.rollback()
        conn.close()

    assert status == 503, (
        f"a locked database answered {status}; before the guard it answered "
        "nothing at all and the connection was dropped after 16s"
    )
    assert payload["kind"] == "busy"
    assert "locked" in payload["message"], (
        "the 503 must name the cause, or it is the same dead end as a dropped "
        "connection with a status code attached"
    )


def test_the_locked_database_guard_covers_every_post_route_not_just_one():
    """Guarded before routing, same as `Origin`, and for the same reason.

    A per-endpoint try/except is a thing each new route has to remember; this
    project has already shipped one endpoint (`/api/market/fetch`) after the guard
    it needed was written, and got it for free precisely because the guard sits
    ahead of the router.
    """
    import inspect  # noqa: PLC0415 - local to this test

    post = inspect.getsource(web._Handler.do_POST)
    assert "sqlite3.OperationalError" in post, (
        "the locked-database guard left do_POST, so a write to a locked journal "
        "drops the connection again"
    )
    assert "_route_post" in post, "do_POST no longer delegates its routing"
    # The routing body must NOT carry its own copy: two guards for one failure is
    # how they drift.
    assert "sqlite3.OperationalError" not in inspect.getsource(
        web._Handler._route_post
    ), "the guard is duplicated inside the router as well as around it"


def test_only_a_busy_database_is_reported_as_locked(tmp_path):
    """L28: every OperationalError used to answer 503 "locked, try again", so a
    journal on a read-only volume told the reader to wait for something that
    would never change. Only SQLITE_BUSY and SQLITE_LOCKED are "locked"; the
    rest are a 500 that carries SQLite's own words."""
    import os  # noqa: PLC0415 - local to this test

    db = tmp_path / "j.db"
    with open_journal(db):
        pass
    files = [db, *tmp_path.glob("j.db-*")]
    for path in files:
        os.chmod(path, 0o444)
    try:
        with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
            status, reply = _post(base, "/api/watchlist", {"symbol": "SPY", "note": "x"})
    finally:
        for path in files:
            os.chmod(path, 0o644)
    assert (status, reply["kind"]) == (500, "database")
    assert "readonly" in reply["message"]


def _raw_for(base: str, head: bytes, body: bytes = b"") -> tuple[int, dict]:
    """`_raw` with this server's own Host, for a request urllib will not send."""
    port = base.rsplit(":", 1)[1].encode()
    length = f"Content-Length: {len(body)}\r\n".encode() if body else b""
    return _raw(base, head + b"\r\nHost: 127.0.0.1:" + port + b"\r\n" + length
                + b"Connection: close\r\n\r\n" + body)


def _post_bytes(base: str, path: str, body: bytes) -> tuple[int, dict]:
    """A POST whose body is not JSON we built, so it can be malformed on purpose."""
    import urllib.error  # noqa: PLC0415 - local to this helper
    import urllib.request  # noqa: PLC0415

    request = urllib.request.Request(f"{base}{path}", method="POST", data=body,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_no_malformed_request_ends_with_an_empty_reply(tmp_path):
    """L27: each of these escaped its handler, and `BaseHTTPRequestHandler`
    then closes the connection with no reply at all."""
    db = tmp_path / "j.db"
    with open_journal(db):
        pass
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
        # 60,000 `[` fits the journal endpoint's larger cap, and json.loads
        # raises RecursionError on it, which is not a ValueError.
        status, reply = _post_bytes(base, "/api/journal", b"[" * 60000)
        assert (status, reply["kind"]) == (400, "anchor")
        # An integer SQLite cannot bind raises OverflowError, not ValueError.
        status, reply = _get(base, "/api/jobs/run?id=99999999999999999999")
        assert (status, reply["kind"]) == (404, "missing")
        # A NUL byte makes `Path.resolve` raise.
        status, reply = _raw_for(base, b"GET /static/app.css\x00.js HTTP/1.1")
        assert (status, reply["error"]) == (404, "not found")


@pytest.mark.parametrize("download", ["html", "truncated"])
def test_a_download_that_is_not_a_release_is_a_502(populated, monkeypatch, download):
    """L27: a non-zip body raises BadZipFile and a cut-off one IncompleteRead,
    neither an OSError, so the Update button got no reply."""
    import http.client  # noqa: PLC0415 - local to this test

    from optjournal import updates  # noqa: PLC0415

    def get(url, *, limit):
        if download == "truncated":
            raise http.client.IncompleteRead(b"PK\x03\x04")
        return b"<html>GitHub is having a bad day</html>"

    monkeypatch.setattr(updates, "latest_release", lambda: updates.Release(
        version="9.9.9", notes="", page_url="", zip_url="https://x/y.zip"))
    monkeypatch.setattr(updates, "cannot_apply", lambda root=None: None)
    monkeypatch.setattr(updates, "_get", get)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, reply = _post(base, "/api/update")
    assert (status, reply["kind"]) == (502, "download")


def test_an_unexpected_error_is_a_json_500_on_both_verbs(tmp_path, monkeypatch):
    """L27, the last resort: whatever a handler did not foresee still answers,
    so the page shows the cause instead of "Failed to fetch"."""
    def boom(*_a, **_k):
        raise RuntimeError("something nobody planned for")

    monkeypatch.setattr(web, "fetch_quote", boom)
    monkeypatch.setattr(web.tasty, "fetch_ranks", boom)
    monkeypatch.setattr(ahead, "fetch_events", boom)
    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        conn.execute("INSERT INTO watchlist (symbol, added_at) VALUES ('AMD', 'x')")
        conn.commit()
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
        for status, reply in (_get(base, "/api/quotes"),
                              _post(base, "/api/market/fetch")):
            assert (status, reply["ok"], reply["kind"]) == (500, False, "internal")
            assert "something nobody planned for" in reply["message"]


def test_serve_ephemeral_never_starts_a_scheduler():
    """A SAFETY PROPERTY, not a preference, and it is about this test suite.

    `tests/conftest.py` points `RAW_DIR` at the LIVE `raw/` directory, and six call
    sites pass it to `serve_ephemeral` -- four here, one in `test_rendered.py`, one
    in `sweep.py`. A scheduler started by default would let a `pytest` run fire real
    IBKR fetches against the real archive and the real `.fetch-state.json`, spending
    a rate-limited budget whose penalty is a lockout.

    There is deliberately no parameter to turn it on: a test that wants the loop
    constructs `jobs.Scheduler` directly against a scratch database, which is
    explicit at the call site and cannot be defaulted wrong. So this asserts on the
    SIGNATURE as well as the body -- adding the parameter is the mistake being
    prevented, and it would otherwise pass a body-only check.
    """
    import inspect  # noqa: PLC0415 - local to this test

    signature = inspect.signature(web.serve_ephemeral)
    assert "scheduler" not in signature.parameters, (
        "serve_ephemeral grew a `scheduler` parameter. The suite serves the LIVE "
        "raw/ directory, so a test could then spend real IBKR requests -- build a "
        "jobs.Scheduler against a scratch database instead."
    )
    body = inspect.getsource(web.serve_ephemeral)
    assert "Scheduler(" not in body, (
        "serve_ephemeral constructs a Scheduler, so every test that serves the "
        "live archive now has a reconciler pointed at it"
    )


def test_serve_starts_the_scheduler_by_default_and_stops_it_on_the_way_out():
    """The other direction: `serve` IS the application now.

    Off by default would mean the journal collects nothing unless a human presses a
    button, which is the arrangement this whole plan replaces. And it must be
    STOPPED on exit rather than abandoned: a tick mid-write against a journal the
    caller is about to move is the kind of race that shows up once.
    """
    import inspect  # noqa: PLC0415 - local to this test

    assert web.serve.__kwdefaults__["scheduler"] is True, (
        "the scheduler is off by default, so serve() is a viewer again"
    )
    body = inspect.getsource(web.serve)
    assert "clock.start()" in body and "clock.stop()" in body, (
        "the scheduler is started without being stopped, so shutdown races a tick"
    )
    assert body.index("clock.stop()") > body.index("serve_forever"), (
        "the scheduler is stopped before the server starts serving"
    )


def test_the_demo_never_gets_a_scheduler_whatever_the_flag_says():
    """`optjournal demo` must never write into the real archive, and a scheduler
    pointed at a synthetic one would spend a real IBKR request to fill it.

    Asserted on the CLI's wiring rather than by running the server, because the
    invariant is the conjunction: `--demo` wins over the scheduler flag.
    """
    import inspect  # noqa: PLC0415 - local to this test

    from optjournal.cli import cmd_serve  # noqa: PLC0415 - local to this test

    wiring = inspect.getsource(cmd_serve).replace(" ", "")
    assert "scheduler=bool(args.scheduler)andnotargs.demo" in wiring, (
        "the demo can now start a scheduler, which would fetch real data into a "
        "synthetic journal"
    )


def _an_anchor(db_path) -> tuple[str, str]:
    """A real order id from the archive, and the account that placed it.

    Real rather than invented, because `/api/journal` derives the account, the
    underlying and the open date from the fills the anchor names -- so an invented
    id is refused, which is behaviour with its own test below.
    """
    conn = connect(db_path)
    row = conn.execute(
        "SELECT ib_order_id, account_id FROM trades"
        " WHERE ib_order_id IS NOT NULL ORDER BY ib_order_id LIMIT 1"
    ).fetchone()
    conn.close()
    return str(row["ib_order_id"]), str(row["account_id"])


def test_the_journal_endpoint_round_trips_an_entry(populated):
    """Write a plan, then a review, then read the state back.

    One test for the sequence, because the sequence is the behaviour: the two are
    written weeks apart from different forms, and the second must not blank the
    first. A whole-row POST is how a review erases the plan it is reviewing.
    """
    anchor, _account = _an_anchor(populated)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, wrote = _post(base, "/api/journal", {
            "anchor": anchor,
            "plan_target": "take at 50% of credit",
            "plan_invalidation": "short strike tested",
        })
        assert (status, wrote["ok"]) == (200, True)
        assert wrote["entry"]["plan_target"] == "take at 50% of credit"

        _, reviewed = _post(base, "/api/journal", {
            "anchor": anchor, "followed_target": "yes",
            "exit_trigger": "target", "lessons": "closed a week early",
        })
        entry = reviewed["entry"]
        assert entry["plan_target"] == "take at 50% of credit", (
            "the close review blanked the plan it was reviewing"
        )
        assert (entry["followed_target"], entry["exit_trigger"]) == ("yes", "target")

        _, state = _get(base, "/api/state")
    assert state["journal"]["entries"][anchor]["lessons"] == "closed a week early"


def test_the_journal_endpoint_derives_the_decisions_identity_from_the_fills(populated):
    """The account, the underlying and the open date are BROKER facts.

    So the form does not send them and cannot send them wrong. The entry is keyed
    on the account IBKR says placed the order, which is also what makes the key
    resolvable from a card that carries only an anchor.
    """
    anchor, account = _an_anchor(populated)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _, wrote = _post(base, "/api/journal", {
            "anchor": anchor, "entry_note": "n",
            # Sent and ignored: these are not writable fields, and a request that
            # could set them could file an entry under an account it has no
            # business naming.
        })
    assert wrote["entry"]["account_id"] == account
    assert wrote["entry"]["underlying"], "no underlying was resolved from the fills"
    assert wrote["entry"]["opened_on"], "no open date was resolved from the fills"


def test_an_entry_against_an_order_this_journal_never_saw_is_refused(populated):
    """404, not a stored row.

    A row keyed on a typo would be invisible from every surface afterwards: no
    card carries that anchor, so nothing would ever render it back, and the reader
    would believe they had written something down.
    """
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, payload = _post(base, "/api/journal",
                                {"anchor": "9999999999", "lessons": "x"})
    assert status == 404
    assert payload["kind"] == "anchor"


def test_a_journal_write_with_no_anchor_is_refused(populated):
    """The snapshot-only position: a decision with no fills to attach writing to.

    Named as such in the message, because "no anchor" is not a thing a reader did
    wrong -- it is a position this journal holds only as a snapshot.
    """
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, payload = _post(base, "/api/journal", {"lessons": "x"})
    assert (status, payload["kind"]) == (400, "anchor")


@pytest.mark.parametrize(("field", "value"), [
    ("followed_target", "true"),
    ("followed_invalidation", "1"),
    ("exit_trigger", "felt_wrong"),
])
def test_the_journal_endpoint_refuses_a_value_outside_its_enumeration(
    populated, field, value
):
    """Coerced to null instead, the adherence and trigger counts would be wrong in
    the reassuring direction -- and those counts are the whole reason the two
    fields are enumerations rather than free text."""
    anchor, _account = _an_anchor(populated)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, payload = _post(base, "/api/journal",
                                {"anchor": anchor, field: value})
    assert (status, payload["kind"]) == (400, "journal")


def test_the_journal_endpoint_refuses_a_field_the_table_does_not_have(populated):
    """A typo in the page's form must fail loudly.

    Ignored instead, the request answers `ok` and the text is never seen again --
    which for this table means it is gone, since nothing can re-derive it.
    """
    anchor, _account = _an_anchor(populated)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, payload = _post(base, "/api/journal",
                                {"anchor": anchor, "plan": "take at 50%"})
    assert (status, payload["kind"]) == (400, "journal")


def test_emptying_an_entry_through_the_endpoint_removes_it_from_the_state(populated):
    """Clearing every field deletes, and the page must see that.

    A stored row of nulls would keep a "written up" badge on a card whose writing
    the reader just deleted.
    """
    anchor, _account = _an_anchor(populated)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _post(base, "/api/journal", {"anchor": anchor, "lessons": "x"})
        _, emptied = _post(base, "/api/journal", {"anchor": anchor, "lessons": ""})
        assert emptied["entry"] is None
        _, state = _get(base, "/api/state")
    assert anchor not in state["journal"]["entries"]


def test_an_over_long_entry_is_refused_rather_than_read_as_empty(populated):
    """The one place a size cap could DESTROY writing rather than reject it.

    `_body` answers `{}` for a body over its limit, which `journal.save` would
    read as an entry emptied of every field and delete. So the length is checked
    before the body is read, and the reply says nothing was saved -- for a table
    whose rows cannot be re-derived from anything.
    """
    anchor, _account = _an_anchor(populated)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _post(base, "/api/journal", {"anchor": anchor, "lessons": "worth keeping"})
        status, payload = _post(base, "/api/journal", {
            "anchor": anchor, "lessons": "x" * (web.JOURNAL_BODY_LIMIT + 1),
        })
        assert (status, payload["kind"]) == (413, "too-long")
        _, state = _get(base, "/api/state")
    assert state["journal"]["entries"][anchor]["lessons"] == "worth keeping", (
        "the refused write deleted the entry it was too long to replace"
    )


def test_a_tap_writes_the_exit_trigger_alone_and_leaves_the_rest(populated):
    """The one-tap row posts `exit_trigger` and nothing else. The endpoint stores
    it as an entry of its own, a later tap changes it, and the full form's text
    saved afterwards keeps it."""
    anchor, _account = _an_anchor(populated)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, tapped = _post(base, "/api/journal", {"anchor": anchor, "exit_trigger": "target"})
        assert status == 200 and tapped["entry"]["exit_trigger"] == "target", tapped
        shows = [tapped["entry"][k] for k in ("broker", "account_id", "anchor")]
        _post(base, "/api/journal", {"anchor": anchor, "shows": shows, "exit_trigger": "time"})
        _post(base, "/api/journal", {"anchor": anchor, "shows": shows, "lessons": "early"})
        _, state = _get(base, "/api/state")
    from optjournal.journal import FIELDS  # noqa: PLC0415
    entry = state["journal"]["entries"][anchor]
    assert (entry["exit_trigger"], entry["lessons"]) == ("time", "early")
    assert all(entry[k] is None for k in FIELDS
               if k not in ("exit_trigger", "lessons")), entry


def test_a_refused_journal_entry_says_nothing_was_saved_once(populated):
    """L46: the page appended "Nothing was saved, and your text is still on
    screen." to the server's reason, and the size refusal's reason already said
    "Nothing was saved and nothing was changed", followed by a double hyphen, so
    the banner said it twice. The real server's 413 reply is pressed through
    the page's own `bindJournal` here, and so is a refusal that does not say it.
    """
    anchor, _account = _an_anchor(populated)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _, too_long = _post(base, "/api/journal", {
            "anchor": anchor, "lessons": "x" * (web.JOURNAL_BODY_LIMIT + 1)})
    other = {"ok": False, "kind": "anchor", "message": "no decision named"}
    for reply in (too_long, other):
        said = _node_run([
            f"import {{esc}} from '{_static('format.js')}';",
            "const notes=[]; function note(text){notes.push(text);}",
            "const b={dataset:{jsave:'1'},disabled:false,",
            "  classList:{add(){},remove(){}}};",
            "const document={querySelectorAll:sel=>sel==='[data-jsave]'?[b]:[]};",
            "const $=()=>({value:''}); const S={state:{},jdraft:{}};",
            f"const fetch=async()=>({{json:async()=>({json.dumps(reply)})}});",
            _page_const("JFIELDS"), _page_const("JENTRY"),
            *_page_fns("bindJournal", "postJournal"),
            "bindJournal(); await b.onclick();",
            "console.log(JSON.stringify(notes));",
        ])
        assert len(said) == 1, said
        assert said[0].lower().count("nothing was saved") == 1, said[0]
        assert "--" not in said[0] and "still on screen" in said[0], said[0]


def test_the_lifecycle_cards_carry_the_anchor_the_journal_is_keyed_on(populated):
    """Without it the page has a journal it cannot attach to anything.

    Asserted against the state rather than against `position_groups` directly,
    because the payload is what the page reads and a key lost in serialization
    would pass a unit test on the grouping.
    """
    state = web.build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    lifecycles = state["lifecycles"]
    assert lifecycles, "the archive should form lifecycles"
    anchored = [lc for lc in lifecycles if lc["anchor"]]
    assert anchored, "no lifecycle carries an anchor, so nothing can be journalled"
    conn = connect(populated)
    known = {
        str(r["ib_order_id"]) for r in conn.execute(
            "SELECT DISTINCT ib_order_id FROM trades WHERE ib_order_id IS NOT NULL")
    }
    conn.close()
    unknown = sorted(lc["anchor"] for lc in anchored if lc["anchor"] not in known)
    assert not unknown, (
        f"these anchors name no fill in the journal: {unknown}. The endpoint "
        "resolves an entry's account from the fills, so it would refuse them"
    )


def test_the_journal_form_offers_exactly_the_fields_the_journal_stores():
    """The page's field table against `journal.FIELDS`, both directions.

    The two are separate lists in separate languages, and the endpoint refuses a
    name the journal does not declare -- so a field only the page knows about is a
    box whose text is rejected on Save, and a field only the journal knows about is
    a column no reader can ever fill.

    Names, not order: the page groups them into two moments and the table declares
    them in schema order, which is a presentation choice rather than drift.
    """
    from optjournal.journal import FIELDS

    js = _code_only(_js())
    table = js[js.index("const JFIELDS=["):js.index("];", js.index("const JFIELDS=["))]
    named = set(re.findall(r"name:'([a-z_]+)'", table))
    assert named == set(FIELDS), (
        f"the form and the table disagree. Only in the page: "
        f"{sorted(named - set(FIELDS))}; only in journal.FIELDS: "
        f"{sorted(set(FIELDS) - named)}"
    )


def test_every_journal_field_says_which_moment_it_belongs_to():
    """Two sections, and membership is DECLARED rather than sliced.

    The first version split the list by index (`slice(0,3)`), so inserting a field
    silently moved the boundary and a question meant for the close would appear at
    entry -- asking a reader to answer, before the trade, whether they followed a
    plan they had not written yet.
    """
    js = _code_only(_js())
    table = js[js.index("const JFIELDS=["):js.index("];", js.index("const JFIELDS=["))]
    rows = re.findall(r"name:'([a-z_]+)',at:'(entry|close)'", table)
    assert len(rows) == table.count("name:'"), (
        "a field in the table declares no moment, so it renders in neither section"
    )
    at_entry = {name for name, when in rows if when == "entry"}
    assert at_entry == {"plan_target", "plan_invalidation", "entry_note"}, (
        f"the entry section is {sorted(at_entry)}. Only what is known BEFORE the "
        "outcome belongs there -- that is what makes it worth reading afterwards"
    )


def test_the_form_reads_its_vocabulary_from_the_payload():
    """The trigger labels are not spelled twice.

    A label written in the page as well as in `journal.TRIGGERS` is a label that
    will disagree, and a VALUE written twice is an option whose write the server
    refuses -- with the reader's text in it. So the page renders `state.journal`'s
    own list, and the only vocabulary it hard-codes is the adherence fallback for a
    payload too old to carry one.
    """
    js = _code_only(_js())
    for label in ("Hit the profit target", "Time-based", "Tested side",
                  "Assigned or expired"):
        assert label not in js, (
            f"{label!r} is spelled in the page as well as in journal.TRIGGERS"
        )
    assert "JTRIGGERS()" in _fn("jfield"), "the options are not read from the payload"


def test_a_decision_with_no_anchor_says_so_instead_of_offering_a_button():
    """A snapshot-only position has no order to file writing under.

    A button that posts and fails would be worse than none: the reader would have
    typed a plan first. So the card explains, in the same place the button would
    be, that the archive holds no opening fills for this position.
    """
    src = _fn("journalRow")
    assert "if(!a)" in src.replace(" ", ""), "no guard for a card without an anchor"
    assert "only a snapshot" in src, (
        "the card offers no reason, so the missing button reads as a bug"
    )
    opens = src.index("data-jopen")
    assert src.index("only a snapshot") < opens, (
        "the guard must return before the button is rendered"
    )


def _trades_rows(lifecycles: list[dict], **view: Any) -> list[list[str]]:
    """The page's own `trades()` over `lifecycles`, on 15 Oct 2026, as the text of
    each position row's cells, or the empty row's sentence when no row matches.
    `view` sets the list's state (`tshow`, `tsearch`)."""
    state = {"tshow": "all", "tsearch": "", **view}
    out = _node_run([
        f"import {{esc,money,cls,dayLabel}} from '{_static('format.js')}';",
        "Date.now=()=>Date.parse('2026-10-15T15:00:00Z');",
        "const DISP=()=>'EUR', conv=v=>v==null?null:Number(v);",
        "const cash=(v,d)=>money(conv(v),DISP(),d);",
        *(_page_stmt(n) for n in ("isNativeCharge", "moneyOf", "MKT", "etday",
                                  "NO_PRICE", "NO_PRICE_WHY", "TSHOW", "EST_WHY",
                                  "estMark", "ROLL_ICON")),
        "function scopeNote(){return '';} function orphanNotes(){return '';}",
        f"const S=Object.assign({{topen:new Set(),state:{{lifecycles:{json.dumps(lifecycles)}}}}},",
        f"  {json.dumps(state)});",
        *_page_fns("shortDay", "tradeDates", "heldFor", "rollMark", "trades"),
        "const html=trades();",
        "const rows=[...html.matchAll(/<tr class=\"rk[^>]*>([\\s\\S]*?)<\\/tr>/g)]",
        "  .map(m=>[...m[1].matchAll(/<td[^>]*>([\\s\\S]*?)<\\/td>/g)]",
        "    .map(c=>c[1].replace(/<[^>]+>/g,'').replace(/\\s+/g,' ').trim()));",
        "const none=html.match(/<td colspan=\"7\" class=\"empty\">([\\s\\S]*?)<button/);",
        "console.log(JSON.stringify(none?[[none[1].replace(/\\s+/g,' ').trim()]]:rows));",
    ])
    return out


def _lc(sym: str, status: str, opened: str, closed: str | None = None,
        unrealized: dict | None = None) -> dict:
    money = {"base": 100.0, "native": None, "ccy": None}
    return {"underlying": sym, "label": "Short put", "status": status,
            "opened_at": opened + " 10:00:00",
            "closed_at": closed and closed + " 15:00:00",
            "realized_pnl": money if status == "closed" else None,
            "unrealized": unrealized, "replay_key": f"lc:{sym}@{opened}", "events": []}


_BOOK = [
    _lc("GOOG", "closed", "2026-09-24", "2026-10-09"),
    _lc("CRWD", "open", "2026-10-14"),
    _lc("SPX", "closed", "2026-09-28", "2026-09-28"),
    _lc("TSLA", "open", "2025-04-04", unrealized={"base": -50.0, "native": None, "ccy": None}),
    _lc("META", "closed", "2026-09-25", "2026-10-12"),
]


def test_the_trades_list_is_one_row_per_position_open_ones_first():
    """39 fully drawn cards ran to 21,700 pixels, in open-date order, so a position
    closed yesterday sat among July's. One row each now: open positions first,
    newest opened first, then closed ones by their close. The dates use the page's
    short style, with the year only off this year, and the days held count like
    `Episode.holding_days`. An open position with no mark says so."""
    rows = _trades_rows(_BOOK)
    assert [(r[0].lstrip("▸ "), r[2]) for r in rows] == [
        ("CRWD", "OPEN"), ("TSLA", "OPEN"),
        ("META", "CLOSED"), ("GOOG", "CLOSED"), ("SPX", "CLOSED")]
    by = {r[0].lstrip("▸ "): r for r in rows}
    assert by["CRWD"][3:] == ["since 14 Oct", "1 day", "—", "— no price yet"]
    assert by["TSLA"][3:5] == ["since 4 Apr '25", "559 days"]
    assert by["GOOG"][3:] == ["24 Sep to 9 Oct", "15 days", "€100.00", ""]
    assert by["SPX"][3:5] == ["28 Sep", "same day"]


def test_the_trades_list_filters_by_status_and_symbol():
    """All, Open or Closed, and a symbol search, together."""
    names = lambda rows: [r[0].lstrip("▸ ") for r in rows]  # noqa: E731
    assert names(_trades_rows(_BOOK, tshow="closed")) == ["META", "GOOG", "SPX"]
    assert names(_trades_rows(_BOOK, tshow="open", tsearch=" crw ")) == ["CRWD"]
    assert _trades_rows(_BOOK, tshow="open", tsearch="goog") == [
        ["No open position matches “GOOG”."]]


def test_a_rolled_position_shows_its_roll_count_beside_its_name():
    """A position rolled three times and one never rolled drew the same row, so
    the rolls were found only by opening each card. The row carries the count
    after the symbol, and a position never rolled carries nothing. The sentence
    behind it says "so far" while the position is open, since it can roll again."""
    book = [{**_lc("GOOG", "closed", "2026-09-24", "2026-10-09"), "rolls": 3},
            {**_lc("CRWD", "open", "2026-10-14"), "rolls": 1},
            {**_lc("META", "closed", "2026-09-25", "2026-10-12"), "rolls": 0},
            _lc("SPX", "closed", "2026-09-28", "2026-09-28")]
    assert [r[0] for r in _trades_rows(book)] == [
        "▸ CRWD 1", "▸ META", "▸ GOOG 3", "▸ SPX"]
    said = _node_run([
        _page_stmt("ROLL_ICON"), *_page_fns("rollMark"),
        "const say=lc=>{const html=rollMark(lc);",
        "  const lab=html.match(/aria-label=\"([^\"]*)\"/), tip=html.match(/title=\"([^\"]*)\"/);",
        "  return lab?[lab[1],tip[1]===lab[1]]:html;};",
        f"console.log(JSON.stringify({json.dumps(book)}.map(say)));",
    ])
    assert said == [["Rolled 3 times", True], ["Rolled once so far", True], "", ""]


def test_a_trades_card_says_what_happened_and_keeps_the_order_ids_for_a_tooltip():
    """Every card carried IBKR's order ids in its event lines, ISO dates, and on a
    single leg the same 25-word paragraph explaining what a strategy is. The line
    reads "14 Oct — Opened"; the ids are in its tooltip, and the paragraph is gone."""
    leg = {"buy_sell": "SELL", "open_close": "O", "underlying_symbol": "CRWD",
           "strike": 220, "expiry": "2026-11-20", "put_call": "P", "quantity": -1,
           "avg_price": 4.23, "currency": "USD",
           "money": {"proceeds": {"base": 380.07, "native": None, "ccy": None}}}
    lc = {"underlying": "CRWD", "label": "Short put", "status": "open",
          "opened_at": "2026-10-14 10:38:17", "replay_key": "lc:1@2026-10-14",
          "realized_pnl": None, "unrealized": None,
          "events": [{"label": "Short put", "first_fill_at": "2026-10-14 10:38:17",
                      "order_ids": ["1310361346"], "orders": [{"legs": [leg]}]}]}
    out = _node_run([
        f"import {{esc,money,cls,strike,dayLabel}} from '{_static('format.js')}';",
        "Date.now=()=>Date.parse('2026-10-15T15:00:00Z');",
        "const DISP=()=>'EUR', conv=v=>v==null?null:Number(v);",
        "const cash=(v,d)=>money(conv(v),DISP(),d);",
        *(_page_stmt(n) for n in ("isNativeCharge", "moneyOf", "amountOf", "MKT",
                                  "etday")),
        "function journalRow(){return '';}",
        "const S={state:{replays:{}},replay:null};",
        _fn("actClass"), *_page_fns("actLabel", "contractChips", "legRow", "shortDay",
                                    "tradeCard"),
        f"const html=tradeCard({json.dumps(lc)});",
        "console.log(JSON.stringify({html,",
        "  text:html.replace(/<[^>]+>/g,' ').replace(/\\s+/g,' ').trim()}));",
    ])
    assert re.search(r'<span class="gl" title="order 1310361346">14 Oct — Opened</span>',
                     out["html"]), out["html"]
    assert "1310361346" not in out["text"], "an order id is still in the visible text"
    assert "single-leg" not in out["text"]


def test_a_note_no_card_claims_is_drawn_on_the_trades_tab():
    """`serialize.journal_data` lists orphaned entries; the Trades tab draws them,
    with every reader-typed value escaped, whether or not any card is drawn."""
    src = _fn("orphanNotes")
    assert "(S.state.journal||{}).orphans" in src
    for value in ("esc(je.underlying", "esc(je.opened_on?shortDay(je.opened_on)",
                  "esc(je.anchor)", "esc(je[jf.name])"):
        assert value in src, f"{value} is not escaped"
    assert _fn("trades").count("orphanNotes()") == 2, (
        "drawn on both the empty and the populated Trades tab")


def _journal_page(lines: list[str], entries: dict, draft: dict | None = None) -> Any:
    """The page's journal layer under node, over `entries` by anchor."""
    from optjournal.journal import TRIGGERS  # noqa: PLC0415
    triggers = [{"key": k, "label": v} for k, v in TRIGGERS.items()]
    return _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const infoTip=()=>''; function note(){} function draw(){}",
        "async function load(){loads++;}",
        "let loads=0, posted=[];",
        # The server's reply: the entry as stored, or null once nothing is left.
        "const fetch=async(_url,init)=>{const body=JSON.parse(init.body); posted.push(body);",
        "  const {anchor,shows,...values}=body, was=S.state.journal.entries[anchor]||{};",
        "  const entry={...was,...values};",
        "  return {json:async()=>({ok:true,entry:Object.entries(entry).some(([k,v])=>",
        "    !['broker','account_id','anchor'].includes(k)&&v)?entry:null})};};",
        f"const S={{state:{{journal:{{entries:{json.dumps(entries)},",
        f"  triggers:{json.dumps(triggers)}}},lifecycles:[]}},jrnl:null,lnk:null,",
        f"  jdraft:{json.dumps(draft or {})}}};",
        _page_const("JENTRY"), _page_const("JTRIGGERS"), _page_const("JADHERE"),
        _page_const("JFIELDS"), _page_stmt("JTAP"),
        *_page_fns("jcount", "journalRow", "triggerTaps", "rollCandidates", "linkForm",
                   "jvalue", "jdirty", "jfield", "journalForm", "bindJournal",
                   "postJournal"),
        *lines,
    ])


def test_a_closed_card_says_why_it_came_off_in_one_tap():
    """0 of 33 closed positions were written up: the form is heavy for the one
    answer the review counts. A closed card offers the exit triggers as a row of
    chips in place of "not written up"; a tap posts that one field, the chosen
    chip is pressed, and tapping it again clears it, judged on what the tap stored
    rather than on the state from before it. An open card is unchanged."""
    from optjournal.journal import TRIGGERS  # noqa: PLC0415
    entry = {"broker": "ibkr", "account_id": "U1", "anchor": "7", "exit_trigger": "time"}
    out = _journal_page([
        "const closed={anchor:'7',status:'closed',underlying:'GOOG',links:[]};",
        "const open={anchor:'8',status:'open',underlying:'GOOG',links:[]};",
        "const html=journalRow(closed), other=journalRow(open);",
        "const chip=key=>({dataset:{jtrig:key,anchor:'7'}});",
        "const chips={time:chip('time'),target:chip('target')};",
        "const document={querySelectorAll:sel=>sel==='[data-jtrig]'?Object.values(chips):[]};",
        "bindJournal(); await chips.target.onclick(); await chips.target.onclick();",
        "console.log(JSON.stringify({html,other,posted,loads}));",
    ], {"7": entry})
    pressed = re.findall(r'data-jtrig="(\w+)"[^>]*class="on" aria-pressed="true"', out["html"])
    assert pressed == ["time"], out["html"]
    assert re.findall(r'data-jtrig="(\w+)"', out["html"]) == list(TRIGGERS)
    assert "Why it came off:" in out["html"] and "not written up" not in out["html"]
    assert "not written up" in out["other"] and "data-jtrig" not in out["other"]
    # The tap writes the trigger alone, against the row the card shows; the
    # second tap is on the chip the first one chose, so it clears.
    assert out["posted"] == [
        {"anchor": "7", "shows": ["ibkr", "U1", "7"], "exit_trigger": "target"},
        {"anchor": "7", "shows": ["ibkr", "U1", "7"], "exit_trigger": ""},
    ]
    assert out["loads"] == 2


def test_an_unsaved_write_up_is_kept_until_it_is_saved_or_discarded():
    """Typing into the write-up and then switching tabs, or opening another
    card's editor, dropped the text without a word: it lived only in the form.
    It is kept in page state as it is typed, so the editor draws it again when it
    reopens and the card can tell it is unsaved."""
    out = _journal_page([
        "const lessons={dataset:{subject:'7'},id:'j-lessons',value:'took it at half'};",
        "const document={querySelectorAll:sel=>sel==='.jform [data-subject]'?[lessons]:[]};",
        "const dirty0=jdirty('7');",
        "bindJournal(); lessons.oninput();",
        "S.jrnl='7';",
        "const form=journalRow({anchor:'7',status:'closed',underlying:'GOOG',links:[]});",
        "console.log(JSON.stringify({dirty0,dirty:jdirty('7'),draft:S.jdraft,form}));",
    ], {"7": {"broker": "ibkr", "account_id": "U1", "anchor": "7", "lessons": "first"}})
    assert out["draft"] == {"7": {"lessons": "took it at half"}}
    assert (out["dirty0"], out["dirty"]) == (False, True)
    box = re.search(r'<textarea id="j-lessons"[^>]*>([^<]*)</textarea>', out["form"])
    assert box and box.group(1) == "took it at half", out["form"]
    assert "data-bound" in box.group(0), "the preserver would put the old text back"


def test_a_failed_journal_save_keeps_the_text_on_screen():
    """The one write on this page whose input cannot be recovered.

    A watchlist note refused is a note retyped from what is still on screen; a
    journal entry refused after the form closed is writing gone. So neither the
    network failure nor the server refusal closes the editor, drops the draft or
    reloads, and both say the text is still there, while success closes it,
    clears the draft and reloads, because the act is finished and the badge now
    says what landed.
    """
    def save(fetch: str) -> dict:
        return _node_run([
            f"import {{esc}} from '{_static('format.js')}';",
            "const notes=[]; function note(text){notes.push(text);}",
            "let loads=0; async function load(){loads++;}",
            "const b={dataset:{jsave:'7'},disabled:false,classList:{add(){},remove(){}}};",
            "const document={querySelectorAll:sel=>sel==='[data-jsave]'?[b]:[]};",
            "const $=()=>({value:'kept'});",
            "const S={state:{},jrnl:'7',jdraft:{'7':{lessons:'kept'}}};",
            f"const fetch={fetch};",
            _page_const("JFIELDS"), _page_const("JENTRY"),
            *_page_fns("bindJournal", "postJournal"),
            "bindJournal(); await b.onclick();",
            "console.log(JSON.stringify({open:S.jrnl,draft:S.jdraft['7']||null,loads,notes}));",
        ])

    for fetch in ("async()=>{throw new Error('offline');}",
                  "async()=>({json:async()=>({ok:false,message:'refused'})})"):
        failed = save(fetch)
        assert (failed["open"], failed["draft"], failed["loads"]) == (
            "7", {"lessons": "kept"}, 0), failed
        assert len(failed["notes"]) == 1 and "still on screen" in failed["notes"][0], failed
    done = save("async()=>({json:async()=>({ok:true,entry:{}})})")
    assert (done["open"], done["draft"], done["loads"]) == (None, None, 1), done


def test_every_journal_field_is_one_element_with_an_id():
    """`preserveInputs` is keyed by `id`, so a field without one is unprotected.

    The adherence questions were three radios sharing a `name` first, which reads
    better and cannot be keyed: an unsaved pick reverted on the next redraw,
    silently, and Save then wrote the answer the reader had replaced. Text was
    protected and a one-word answer was not -- and the one-word answer is the half
    that lands in the adherence count.

    So every field is a textarea or a select with an id, one mechanism covers the
    whole form, and `bindJournal` reads them all the same way.
    """
    src = _fn("jfield")
    assert 'type="radio"' not in src, (
        "a radio has no id for preserveInputs to key on, so an unsaved pick is "
        "lost on the next redraw"
    )
    assert src.count('id="${esc(id)}"') == 2, (
        "every branch must give its field an id: one for the select, one for the "
        "textarea"
    )
    reader = _fn("bindJournal")
    assert "$('#j-'+jf.name)" in reader, (
        "the save reads fields by something other than their id, so the two halves "
        "of the form can disagree about what a field is called"
    )


def test_the_web_api_cannot_turn_dev_mode_on(populated, monkeypatch):
    """The `is_admin` lesson, applied: the untrusted surface cannot set the
    privileged flag.

    This server has no authentication, so a page open in another tab can POST
    here. `dev` gates developer-only surfaces, so if `/api/settings` accepted it
    that page could flip it. `_settings_write` names the query ids and the tiles
    by hand and writes nothing else, so `{dev:true}` is simply not a known setting --
    and the state it renders stays `dev:false`.

    Asserted through a real server, and both ways: the write is refused AND the
    payload is unchanged, so a future edit that started honouring `dev` here would
    fail the second half even if it returned 200.
    """
    monkeypatch.delenv("OPTJOURNAL_DEV", raising=False)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, payload = _post(base, "/api/settings", {"dev": True})
        assert status == 400 and payload["kind"] == "empty", (
            "the API treated dev as a known setting; it must not be settable here"
        )
        _, state = _get(base, "/api/state")
    assert state["dev"] is False, "a web POST turned dev mode on"


def test_the_state_carries_dev_off_by_default_and_on_when_the_env_says_so(
    populated, monkeypatch
):
    """`build_state` resolves the flag per request, so the env is enough to flip
    it without a file -- and it is off when nothing says otherwise."""
    monkeypatch.delenv("OPTJOURNAL_DEV", raising=False)
    off = web.build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    assert off["dev"] is False

    monkeypatch.setenv("OPTJOURNAL_DEV", "1")
    on = web.build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    assert on["dev"] is True


def test_the_footer_marks_dev_mode_only_when_it_is_on():
    """A visible, always-on marker -- so a dev never wonders, and never ships a
    screenshot not knowing. Off, the footer reads exactly as before.

    The marker is gated on the payload's own `dev`, not on anything the page
    decides, so it cannot disagree with the flag the server resolved.
    """
    js = _code_only(_js())
    start = js.index("$('#foot')")
    foot = js[start:js.index(";", js.index("no authentication", start))]
    assert "st.dev?" in foot and "dev mode" in foot, (
        "the footer does not render a dev marker off the payload's dev flag"
    )
    # And it is conditional: a friend's footer carries no marker.
    assert "':''" in foot, "the dev marker is not gated, so it always shows"


def test_dev_mode_opens_the_diagnostics_block_rather_than_hiding_it():
    """Dev mode REVEALS -- it opens the Advanced diagnostics by default. It must
    not gate the whole block away, because a friend still wants to check whether a
    statement ingested."""
    panel = _fn("settingsPanel")
    assert 'class="adv mt-5" id="adv"${st.dev||S.advOpen?\' open\':\'\'}' in panel, (
        "the Advanced block is not opened by dev mode (or is hidden by it)"
    )
    # The block itself is unconditional: its content shows for everyone.
    assert "Advanced — journal details and archive" in panel


# --------------------------------------------------------------------------
# POST /api/settings/token -- the settings page storing a Flex token.
#
# The credential path, so these tests are written to a different standard than
# the rest of this file: every one of them either proves the value goes where it
# is supposed to, or proves it does NOT go somewhere it must not. A test suite
# that only checked the happy path here would be green while the token sat in a
# log file.
#
# `keyring.set_password` is patched in every test that reaches it. Not for speed:
# the suite must never write to the developer's own credential store, which is
# the one piece of state on this machine that `tmp_path` cannot isolate.
# --------------------------------------------------------------------------

def _no_keyring_writes(monkeypatch) -> list[tuple[str, str, str]]:
    """Capture keyring writes instead of performing them. Returns the log."""
    import keyring  # noqa: PLC0415 - local to the credential tests

    wrote: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        keyring, "set_password",
        lambda service, account, token: wrote.append((service, account, token)),
    )
    return wrote


@pytest.mark.parametrize(("body", "expected"), [
    ({}, "no token in the request"),
    ({"token": ""}, "no token in the request"),
    ({"token": "   \n  "}, "no token in the request"),
    ({"token": "1" * 129}, "characters"),
    ({"token": "123456789012 345678901234"}, "inside"),
])
def test_the_token_endpoint_refuses_a_request_without_storing_anything(
    populated, monkeypatch, body, expected,
):
    """A refusal must leave the PREVIOUS token alone.

    The failure this rules out is the ugly one: a blank Save press overwriting a
    working token with an empty string, so the journal stops syncing because
    somebody clicked the wrong button. Hence `present: null` rather than `false` --
    nothing was written, so this reply knows nothing about what is stored, and
    saying `false` would send the reader off to re-enter a credential that is
    still there and still fine.
    """
    wrote = _no_keyring_writes(monkeypatch)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, payload = _post(base, "/api/settings/token", body)
    assert status == 400
    assert payload["ok"] is False
    assert payload["kind"] == "token"
    assert payload["present"] is None
    assert expected in payload["message"]
    assert wrote == [], "a refused request still wrote to the keyring"


def test_the_token_endpoint_stores_a_pasted_token_stripped(populated, monkeypatch):
    """The happy path, and the whitespace is the interesting half.

    A token arrives PASTED -- out of Client Portal, into a browser field -- and a
    paste carries a trailing newline often enough that IBKR rejecting the result
    as invalid would read, to the person who just pasted it correctly, as the
    token being wrong. Stripped once, in `flex.write_token`, so the terminal
    prompt gets the same treatment.
    """
    import getpass  # noqa: PLC0415 - local to this test

    wrote = _no_keyring_writes(monkeypatch)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, payload = _post(base, "/api/settings/token",
                                {"token": "  123456789012345\n"})
    assert status == 200
    assert payload["ok"] is True
    assert payload["present"] is True
    assert payload["account"] == getpass.getuser()
    assert wrote == [("ibkr-flex-token", getpass.getuser(), "123456789012345")]


@pytest.mark.parametrize("with_scheduler", [True, False])
def test_saving_the_query_id_starts_collecting_without_a_press_of_sync(
    tmp_path, monkeypatch, with_scheduler
):
    """Setup used to end one step short: the reply said "press Sync", and a new
    user's journal stayed empty until they did. Saved, the first collection now
    runs on this server's scheduler, in order. With no scheduler the reply says
    so, and Sync is still the way."""
    import dataclasses  # noqa: PLC0415 - local to this test
    import time  # noqa: PLC0415

    from conftest import connect_migrated  # noqa: PLC0415

    from optjournal import jobs, settings  # noqa: PLC0415

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv(settings.HOME_ENV, str(home))
    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    monkeypatch.setattr(jobs, "JOBS", tuple(
        dataclasses.replace(job, run=lambda _c, _x: jobs.Outcome("ok", "done"))
        for job in jobs.JOBS if job.name in jobs.FIRST_COLLECTION))
    db = tmp_path / "j.db"
    conn = connect_migrated(db)
    clock = jobs.Scheduler(ctx=jobs.Context(archive_dir=tmp_path / "raw", db_path=db),
                           tick_s=3600) if with_scheduler else None
    if clock:
        clock.start()
    try:
        with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw",
                                 collector=clock) as base:
            status, reply = _post(base, "/api/settings", {"query_id": "1591754"})
        deadline = time.monotonic() + 5
        while clock and time.monotonic() < deadline and conn.execute(
                "SELECT COUNT(*) FROM job_runs").fetchone()[0] < 3:
            time.sleep(0.05)
    finally:
        if clock:
            clock.stop()
    assert (status, reply["collecting"]) == (200, with_scheduler)
    ran = [r[0] for r in conn.execute("SELECT job FROM job_runs ORDER BY id")]
    assert ran == (list(jobs.FIRST_COLLECTION) if with_scheduler else [])


def test_the_pulse_moves_only_when_a_run_wrote_something(tmp_path, monkeypatch):
    """The open page reloads when `/api/pulse` answers a different stamp than the
    payload it holds, so the stamp must move when data arrived and only then. A
    run that wrote (`ok`) moves it; an empty run, a failure and the heartbeat,
    which beats every minute, do not, or an idle page would reload all day."""
    from conftest import connect_migrated  # noqa: PLC0415 - local to this test

    from optjournal import jobs  # noqa: PLC0415

    monkeypatch.setenv("OPTJOURNAL_QUERY_ID", "1591754")
    db = tmp_path / "j.db"
    conn = connect_migrated(db)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        def pulse() -> dict:
            status, reply = _get(base, "/api/pulse")
            assert status == 200, reply
            return reply

        first = pulse()
        _status, state = _get(base, "/api/state")
        assert first["stamp"] == state["stamp"], "a fresh page would reload at once"
        assert first["collection"] == state["collection"]
        assert set(first) == set(_parse_contract(_js())[0]["Pulse"]), first
        jobs.heartbeat(conn)
        jobs.record_run(conn, "market", status="nothing", detail="0 event(s)")
        jobs.record_run(conn, "sync", status="failed",
                        detail="FlexBusy (retried by itself): 1019")
        conn.commit()
        assert pulse()["stamp"] == first["stamp"], "nothing new, and the page reloaded"
        jobs.record_run(conn, "bars_daily", status="ok", detail="12 bar(s)")
        conn.commit()
        assert pulse()["stamp"] != first["stamp"], "new bars, and the page kept the old"


def _pulse(state: dict, reply: dict | None, *, visible: bool = True) -> dict:
    """The page's own `pulse` against `reply` (None: the request failed), from a
    page holding `state`. Reports what it did: reloaded, redrew, or neither."""
    answer = ("throw new TypeError('Failed to fetch');" if reply is None
              else f"return {{ok:true,json:async()=>({json.dumps(reply)})}};")
    shown = "visible" if visible else "hidden"
    return _node_run([
        f"const S={{state:{json.dumps(state)}}}; let loads=0, draws=0;",
        f"const document={{visibilityState:'{shown}',activeElement:null}};",
        "const nodes={'#fresh':{textContent:''}}; const $=sel=>nodes[sel]||null;",
        "async function load(){loads++;} function draw(){draws++;}",
        f"const fetch=async()=>{{{answer}}};",
        *_page_fns("keepPlace", "freshNote", "pulse"),
        "await pulse();",
        "console.log(JSON.stringify({loads,draws,collection:S.state.collection,",
        "  fresh:nodes['#fresh'].textContent}));",
    ])


def test_the_open_page_follows_the_server_without_a_refresh_button():
    """A page left open overnight showed yesterday's trades after the noon sync,
    and its dot kept the state it loaded with through a failure. Now it asks
    `/api/pulse` once a minute: a new stamp reloads, a new collection status alone
    redraws the dot and banner, and nothing new only updates "checked"."""
    ok = {"state": "ok", "message": "Up to date.", "fix": None, "through": "2026-10-05"}
    behind = {**ok, "state": "behind", "message": "Statements end 2026-10-01."}
    held = {"stamp": "7", "collection": ok}
    assert _pulse(held, {"stamp": "8", "collection": ok})["loads"] == 1
    same = _pulse(held, {"stamp": "7", "collection": ok})
    assert (same["loads"], same["draws"]) == (0, 0) and same["fresh"].startswith("checked")
    moved = _pulse(held, {"stamp": "7", "collection": behind})
    assert (moved["loads"], moved["draws"]) == (0, 1)
    assert moved["collection"]["state"] == "behind", moved
    # A pulse that could not reach the server leaves the page as it is.
    assert _pulse(held, None) == {"loads": 0, "draws": 0, "collection": ok, "fresh": ""}
    # A hidden tab asks nothing: it catches up when it is shown again.
    assert _pulse(held, {"stamp": "8", "collection": behind}, visible=False) == {
        "loads": 0, "draws": 0, "collection": ok, "fresh": ""}
    # Checked every minute while visible, and on coming back to the tab.
    js = _code_only(_js())
    assert "document.addEventListener('visibilitychange',pulse);" in js
    assert "if(Date.now()-(S.pulseAt||0)>=PULSE_MS)pulse();" in js.replace(" ", "")


def test_the_sync_button_comes_back_when_its_cooldown_ends_with_nothing_new():
    """The cooldown runs down with the clock alone, and only a load reads it
    again. So while one runs, a pulse that finds nothing new reloads anyway, and
    once it is over the pulse is back to reloading only for a new stamp."""
    ok = {"state": "ok", "message": "Up to date.", "fix": None, "through": "2026-10-05"}
    same = {"stamp": "7", "collection": ok}
    cooling = {**same, "sync": {"configured": True, "cooldown_remaining_s": 840}}
    assert _pulse(cooling, same)["loads"] == 1
    over = {**same, "sync": {"configured": True, "cooldown_remaining_s": 0}}
    assert _pulse(over, same)["loads"] == 0


def test_a_server_with_no_scheduler_reports_collection_off(tmp_path, monkeypatch):
    """`serve --no-scheduler` on a journal a scheduler once fed: the old heartbeat
    is stale, and the server, which knows it runs none, says "off" rather than
    "stopped answering, restart"."""
    from datetime import UTC, datetime, timedelta  # noqa: PLC0415

    from conftest import connect_migrated  # noqa: PLC0415

    from optjournal import jobs  # noqa: PLC0415

    monkeypatch.setenv("OPTJOURNAL_QUERY_ID", "1591754")
    db = tmp_path / "j.db"
    jobs.heartbeat(connect_migrated(db), now=datetime.now(UTC) - timedelta(days=2))
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        status, state = _get(base, "/api/state")
    assert status == 200 and state["scheduler"]["ever_ran"] is True
    assert state["collection"]["state"] == "off", state["collection"]


@pytest.mark.parametrize(("path", "body", "query_id", "demo", "collects"), [
    # The control: a token saved with a query id in force collects.
    ("/api/settings/token", {"token": "123456789012345"}, "1591754", False, True),
    # A token with no query id yet: the sync would only record a failure the
    # reader has not caused, halfway through setup.
    ("/api/settings/token", {"token": "123456789012345"}, None, False, False),
    # A save that is not the query id (the tiles) has nothing to start.
    ("/api/settings", {"tiles": None}, "1591754", False, False),
    # The demo never fetches from IBKR: it refuses both saves outright.
    ("/api/settings/token", {"token": "123456789012345"}, "1591754", True, False),
    ("/api/settings", {"query_id": "1591754"}, None, True, False),
])
def test_only_a_save_that_completes_setup_asks_for_a_collection(
    tmp_path, monkeypatch, path, body, query_id, demo, collects
):
    """`collecting` is a promise to the reader that a fetch is on its way, and a
    request to the scheduler that spends one. Each refusal here is a fetch that
    would have been asked of IBKR, or a failure recorded, for nothing."""
    from optjournal import jobs, settings  # noqa: PLC0415 - local to this test

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv(settings.HOME_ENV, str(home))
    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    if query_id:
        monkeypatch.setenv("OPTJOURNAL_QUERY_ID", query_id)
    _no_keyring_writes(monkeypatch)
    db = tmp_path / "j.db"
    # Not started: what a save asked for stays queued where this can read it.
    clock = jobs.Scheduler(ctx=jobs.Context(archive_dir=tmp_path / "raw", db_path=db))
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw", demo=demo,
                             collector=clock) as base:
        status, reply = _post(base, path, body)
    assert status == (400 if demo else 200), reply
    assert reply.get("collecting", False) is collects, reply
    assert clock._take_requested() == (frozenset(jobs.FIRST_COLLECTION) if collects
                                       else frozenset())


def test_storing_a_token_never_echoes_it_back(populated, monkeypatch):
    """The reply is read by a browser and kept in devtools history.

    Nothing about a save needs the value, so the reply must not carry it -- not in
    a confirmation message, not as a masked prefix, not anywhere. Asserted over the
    whole serialised body rather than key by key, because the next key added here
    would not be covered by a per-key check.
    """
    _no_keyring_writes(monkeypatch)
    secret = "987654321098765"
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _status, payload = _post(base, "/api/settings/token", {"token": secret})
    assert secret not in json.dumps(payload)


def test_storing_a_token_never_logs_it(populated, monkeypatch, caplog):
    """A credential in `logs/optjournal.log` is a credential on disk in the clear.

    This journal logs generously and the log is long-lived -- the real one carries
    months of scheduler history -- so the one thing the token endpoint must never
    do is mention its input. The account name it may log, and does: that is what
    tells a reader which keyring entry to look at.
    """
    _no_keyring_writes(monkeypatch)
    secret = "555000111222333"
    with caplog.at_level("DEBUG"):
        with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
            status, _payload = _post(base, "/api/settings/token",
                                     {"token": secret})
    assert status == 200
    assert secret not in caplog.text


def test_a_keyring_that_will_not_answer_reports_it_rather_than_hanging(
    populated, monkeypatch,
):
    """The measured failure: a keychain waiting on an unlock blocks the call.

    Unbounded, the request stays open with no reply and the Save button spins
    until the tab is closed. So the write gets the same deadline as the read, and
    the timeout says NOTHING WAS STORED -- with `present: null`, because a call
    that never returned cannot report what is in the keyring.

    The deadline is shortened here rather than the sleep lengthened: the point is
    that the handler gives up, not how long four seconds takes.
    """
    import threading  # noqa: PLC0415 - local to this test

    import keyring  # noqa: PLC0415

    # Gated rather than a sleep: a write still running after the test would
    # finish inside a later one, and a finished write moves what reads do.
    release = threading.Event()
    monkeypatch.setattr(web, "KEYRING_TIMEOUT_S", 0.05)
    monkeypatch.setattr(
        keyring, "set_password",
        lambda service, account, token: release.wait(5),
    )
    try:
        with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
            status, payload = _post(base, "/api/settings/token", {"token": "12345"})
    finally:
        _drain_keyring(release)
    assert status == 503
    assert payload["ok"] is False
    assert payload["kind"] == "keyring"
    assert payload["present"] is None
    assert "Nothing was stored" in payload["message"]


def _get_as(base: str, path: str, **headers: str) -> tuple[int, dict]:
    """`_get` with request headers of our choosing, such as `Sec-Fetch-Site`."""
    import urllib.error  # noqa: PLC0415 - local to this helper
    import urllib.request  # noqa: PLC0415

    request = urllib.request.Request(f"{base}{path}", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
def test_a_get_from_another_site_is_refused_before_it_does_any_work(
    tmp_path, monkeypatch, site,
):
    """M21: `/api/quotes` spends Yahoo, tastytrade and Nasdaq requests and writes
    the journal, and the two settings checks wake the keyring, so an `<img src>` on
    any page could trigger them. The browser labels such a request with
    `Sec-Fetch-Site`, and only this server's own pages (`same-origin`) and a
    typed URL (`none`) may use the API. `same-site` is refused too: another
    port on 127.0.0.1 is the same site and a different origin."""
    import keyring  # noqa: PLC0415 - local to this test

    touched: list[str] = []
    monkeypatch.setattr(keyring, "get_password",
                        lambda service, account: touched.append("keyring"))
    monkeypatch.setattr(web, "fetch_quote",
                        lambda symbol, **_: touched.append("quote"))
    monkeypatch.setattr(web.tasty, "read_credentials",
                        lambda *_a, **_k: touched.append("tastytrade keyring"))
    monkeypatch.setattr(web.tasty, "fetch_ranks",
                        lambda symbols, **_: touched.append("tastytrade"))
    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        conn.execute("INSERT INTO watchlist (symbol, added_at) VALUES ('AMD', 'x')")
        conn.commit()
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
        for path in ("/api/quotes", "/api/settings/token", "/api/settings/tastytrade",
                     "/api/state", "/api/update", "/api/jobs/run?id=1"):
            status, reply = _get_as(base, path, **{"Sec-Fetch-Site": site})
            assert (status, reply["kind"]) == (403, "origin"), path
    assert touched == [], f"a refused request still did its work: {touched}"


@pytest.mark.parametrize("site", ["same-origin", "none", None])
def test_the_pages_own_gets_and_non_browsers_are_served(tmp_path, monkeypatch, site):
    """The other direction: the page's fetches, a typed URL, and curl."""
    import keyring  # noqa: PLC0415 - local to this test

    monkeypatch.setattr(keyring, "get_password", lambda service, account: "tok")
    headers = {} if site is None else {"Sec-Fetch-Site": site}
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        status, reply = _get_as(base, "/api/settings/token", **headers)
    assert (status, reply["present"]) == (200, True)


def test_a_stuck_keyring_holds_one_thread_however_often_it_is_asked(
    tmp_path, monkeypatch,
):
    """M21: each token check started a new worker thread, and a keychain waiting
    on an unlock never lets one finish, so 50 checks left 50 threads stuck for
    the life of the process. A new call now waits on the one still pending
    instead of starting another, and reports the same "did not answer"."""
    import threading  # noqa: PLC0415 - local to this test

    import keyring  # noqa: PLC0415

    release = threading.Event()
    calls: list[int] = []

    def locked_keychain(service, account):
        calls.append(1)
        release.wait(10)
        return "tok"

    monkeypatch.setattr(web, "KEYRING_TIMEOUT_S", 0.05)
    monkeypatch.setattr(keyring, "get_password", locked_keychain)
    try:
        with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
            replies = [_get(base, "/api/settings/token") for _ in range(20)]
            assert len(calls) == 1, f"{len(calls)} keyring threads were started"
            assert {(s, r["present"]) for s, r in replies} == {(200, None)}
            release.set()
            for _ in range(100):
                status, reply = _get(base, "/api/settings/token")
                if reply["present"] is not None:
                    break
    finally:
        _drain_keyring(release)
    assert (status, reply["present"], len(calls)) == (200, True, 2), (
        "once the stuck call returned, the next check did not ask again"
    )


def _drain_keyring(release) -> None:
    """Answer every stuck keyring call, read or write, and wait for it to return.

    Reads are shared by the process, so one still pending could hand the next
    test this test's answer, and a write finishing late counts as a save made
    during it. So no keyring thread may outlive the test that started it.
    """
    import threading  # noqa: PLC0415 - local to this helper
    import time  # noqa: PLC0415

    release.set()
    deadline = time.monotonic() + 5
    while (any(t.name.startswith("keyring-") for t in threading.enumerate())
           and time.monotonic() < deadline):
        time.sleep(0.01)
    assert not any(t.name.startswith("keyring-") for t in threading.enumerate()), (
        "a keyring call outlived its test")


def test_token_checks_against_a_keychain_that_never_answers_stay_bounded(
    tmp_path, monkeypatch,
):
    """Checks spaced past every deadline, against a keychain that answers nothing.

    Each check that timed out used to leave its call stuck and the next started
    another: ten checks, ten stuck threads. Now the calls are shared across the
    process, a fresh one is started only once the last has been pending for
    `flex.KEYRING_STUCK_AFTER_DEADLINES` read deadlines, and never more than
    `flex.KEYRING_MAX_PENDING`. Each check answers `present: null`, and once the
    reads are wedged it says a restart clears them.
    """
    import threading  # noqa: PLC0415 - local to this test
    import time  # noqa: PLC0415

    import keyring  # noqa: PLC0415

    from optjournal import flex  # noqa: PLC0415

    release = threading.Event()
    calls: list[int] = []

    def locked_keychain(service, account):
        calls.append(1)
        release.wait(30)
        return "tok"

    monkeypatch.setattr(web, "KEYRING_TIMEOUT_S", 0.05)
    monkeypatch.setattr(flex, "KEYRING_READ_TIMEOUT_S", 0.1)
    monkeypatch.setattr(keyring, "get_password", locked_keychain)
    threads = threading.active_count()
    try:
        with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
            replies = []
            for _ in range(15):
                replies.append(_get(base, "/api/settings/token"))
                time.sleep(0.1)
            assert len(calls) == flex.KEYRING_MAX_PENDING, f"{len(calls)} keyring calls"
            assert threading.active_count() - threads <= flex.KEYRING_MAX_PENDING + 3, (
                "threads grew with the number of checks")
            assert {(s, r["present"]) for s, r in replies} == {(200, None)}
            assert "restart optjournal" in replies[-1][1]["message"]
    finally:
        _drain_keyring(release)


def test_a_save_straight_after_a_check_is_not_refused(tmp_path, monkeypatch):
    """A scheduled fetch met a keychain call that never returns; the reader
    pressed Check, then Save. The check's worker held the one-worker slot while
    it waited on that call, so the save was refused 503 "Nothing was stored".
    A check no longer takes that slot, and the stored token is read at once."""
    import threading  # noqa: PLC0415 - local to this test

    import keyring  # noqa: PLC0415

    from optjournal import flex  # noqa: PLC0415

    release = threading.Event()
    store: dict[str, str] = {}
    calls: list[int] = []

    def get_password(service, account):
        calls.append(1)
        if len(calls) == 1:
            release.wait(30)
        return store.get(account)

    monkeypatch.setattr(web, "KEYRING_TIMEOUT_S", 0.2)
    monkeypatch.setattr(flex, "KEYRING_READ_TIMEOUT_S", 0.3)
    monkeypatch.setattr(keyring, "get_password", get_password)
    monkeypatch.setattr(keyring, "set_password",
                        lambda service, account, token: store.__setitem__(account, token))
    try:
        with pytest.raises(flex.TokenUnreadable):
            flex.read_token()                      # the scheduled fetch's read
        with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
            status, checked = _get(base, "/api/settings/token")
            assert (status, checked["present"]) == (200, None)
            status, saved = _post(base, "/api/settings/token", {"token": "123456789012"})
            assert (status, saved["ok"]) == (200, True), saved
            status, checked = _get(base, "/api/settings/token")
            assert (status, checked["present"]) == (200, True), checked
    finally:
        _drain_keyring(release)


def test_a_save_at_the_cap_of_stuck_reads_is_read_by_the_next_check(
    tmp_path, monkeypatch,
):
    """Checks until every keyring call allowed is stuck, then a Save that works,
    as it does once the keychain is unlocked: the next Check reads it. The cap
    used to win, so the Save said "press Sync" and the Check said restart."""
    import threading  # noqa: PLC0415 - local to this test
    import time  # noqa: PLC0415

    import keyring  # noqa: PLC0415

    from optjournal import flex  # noqa: PLC0415

    release = threading.Event()
    store: dict[str, str] = {}
    calls: list[int] = []

    def get_password(service, account):
        calls.append(1)
        if len(calls) <= flex.KEYRING_MAX_PENDING:
            release.wait(30)
        return store.get(account)

    monkeypatch.setattr(web, "KEYRING_TIMEOUT_S", 0.05)
    monkeypatch.setattr(flex, "KEYRING_READ_TIMEOUT_S", 0.05)
    monkeypatch.setattr(keyring, "get_password", get_password)
    monkeypatch.setattr(keyring, "set_password",
                        lambda service, account, token: store.__setitem__(account, token))
    try:
        with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
            for _ in range(100):
                _status, checked = _get(base, "/api/settings/token")
                if "no more" in checked["message"]:
                    break
                time.sleep(0.02)
            assert len(calls) == flex.KEYRING_MAX_PENDING, "the cap was not reached"
            status, saved = _post(base, "/api/settings/token", {"token": "123456789012"})
            assert (status, saved["ok"]) == (200, True), saved
            status, checked = _get(base, "/api/settings/token")
            assert (status, checked["present"]) == (200, True), checked
    finally:
        _drain_keyring(release)


def test_a_check_behind_a_pending_read_has_room_for_its_own(tmp_path, monkeypatch):
    """A Check never takes an answer asked for before it began, so behind a
    fetch's read it waits for that one and then asks: two round trips. Its
    deadline is two of the write's, so a keychain answering within the write's
    deadline still answers the Check."""
    import threading  # noqa: PLC0415 - local to this test
    import time  # noqa: PLC0415

    import keyring  # noqa: PLC0415

    from optjournal import flex  # noqa: PLC0415

    def answers_in_a_moment(service, account):
        time.sleep(0.25)
        return "tok"

    monkeypatch.setattr(web, "KEYRING_TIMEOUT_S", 0.3)
    monkeypatch.setattr(keyring, "get_password", answers_in_a_moment)
    fetch = threading.Thread(target=lambda: flex.read_token(timeout_s=2.0))
    try:
        with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
            fetch.start()
            time.sleep(0.05)
            status, reply = _get(base, "/api/settings/token")
    finally:
        fetch.join()
        _drain_keyring(threading.Event())
    assert (status, reply["present"]) == (200, True), reply


def test_a_write_still_running_is_a_thread_the_drains_can_see(tmp_path, monkeypatch):
    """The drains wait for every "keyring-" thread. An unnamed write worker
    slipped past them, finished inside a later test and counted as a save made
    there, which is the flake this name exists for."""
    import threading  # noqa: PLC0415 - local to this test

    import keyring  # noqa: PLC0415

    release = threading.Event()
    monkeypatch.setattr(web, "KEYRING_TIMEOUT_S", 0.05)
    monkeypatch.setattr(keyring, "set_password",
                        lambda service, account, token: release.wait(5))
    try:
        with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
            status, _payload = _post(base, "/api/settings/token", {"token": "12345"})
            assert status == 503
            assert any(t.name == "keyring-write" for t in threading.enumerate()), (
                "the write still waiting on the keychain is not named for the drains")
    finally:
        _drain_keyring(release)


def test_a_keychain_past_the_read_deadline_is_unreadable_not_absent(
    tmp_path, monkeypatch,
):
    """`TokenUnreadable` is a `TokenMissing`, and the check caught that as
    "absent": a pending unlock prompt read as a missing token, the answer
    `present: null` exists to avoid."""
    import threading  # noqa: PLC0415 - local to this test

    import keyring  # noqa: PLC0415

    release = threading.Event()
    monkeypatch.setattr(web, "KEYRING_TIMEOUT_S", 0.05)
    monkeypatch.setattr(keyring, "get_password",
                        lambda service, account: release.wait(10) and "tok")
    try:
        with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
            status, reply = _get(base, "/api/settings/token")
    finally:
        _drain_keyring(release)
    assert (status, reply["present"]) == (200, None), reply
    assert "did not answer" in reply["message"]


def test_the_settings_panel_offers_a_token_field_that_does_not_render_a_value():
    """The page half, pinned where the copy cannot quietly diverge from it.

    Three properties, each answering an objection that kept this out of the page
    for a while: the input is a PASSWORD field so a shoulder or a screenshot does
    not carry it, `autocomplete` is off so the browser does not offer it back in
    another form, and the markup interpolates NO value -- a round trip through the
    page would mean the server had sent the token, which no endpoint does.
    """
    panel = _fn("settingsPanel")
    assert 'id="tok"' in panel, "the settings panel offers no token field"
    assert 'id="toksave"' in panel, "the token field has no save button"
    assert 'type="password"' in panel, "the token field is not masked"
    assert 'autocomplete="off"' in panel
    # The `value=` attribute is what a rendered credential would need. The query
    # id row legitimately has one, so this is scoped to the token input's tag.
    tag = panel[panel.index('id="tok"'):]
    assert "value=" not in tag[:tag.index(">")], (
        "the token input renders a value, which would mean the payload carries one"
    )


def test_the_token_save_handler_clears_the_field_and_reports_the_server():
    """What happens after the POST, which is where a credential lingers.

    The field is cleared ON SUCCESS ONLY -- keeping it on failure is deliberate,
    so fixing a paste that picked up one stray character does not mean another
    trip to Client Portal -- and the failure message is the SERVER's, because the
    server holds the length rule and a copy here would be a second rule to keep in
    step.
    """
    js = _code_only(_js())
    handler = js[js.index("toksave.onclick"):js.index("const tokcheck")]
    assert "'/api/settings/token'" in handler, "the save button posts elsewhere"
    assert "method:'POST'" in handler
    assert "el.value=''" in handler, "the token stays in the form field"
    assert "tok.message" in handler, "the page invents its own failure message"
    # Cleared after the ok check, not before it: the ordering IS the property.
    assert handler.index("if(!tok.ok)") < handler.index("el.value=''")


def test_a_sync_from_the_page_writes_the_ledger_row_the_scheduler_reads(
    tmp_path, monkeypatch,
):
    """The endpoint half of the outage: work done, nothing recorded.

    `POST /api/sync` fetched, ingested and reported -- and wrote no `job_runs` row,
    so `consecutive_failures` stayed where a backed-off scheduler had left it. The
    journal was syncing on demand and the schedule stayed dead, which is the
    hardest version of this bug to notice: everything a person touches works.

    `sync_journal` is patched out rather than reached: the real one spends an IBKR
    request, and what is under test is the bookkeeping around it.
    """
    from conftest import connect_migrated  # noqa: PLC0415 - local to this test

    from optjournal.jobs import FAILURE_BACKOFF  # noqa: PLC0415
    from optjournal.web import _do_sync  # noqa: PLC0415 - private by design

    db = tmp_path / "j.db"
    conn = connect_migrated(db)
    conn.execute("INSERT OR REPLACE INTO job_state (job, last_status,"
                 " consecutive_failures) VALUES ('sync', 'failed', ?)",
                 (FAILURE_BACKOFF,))
    conn.commit()
    conn.close()

    monkeypatch.setattr(web, "sync_journal", lambda **kw: {
        "changed": True, "summary": "3 new trade(s), 1 new cash row(s)",
        "new_trades": 3, "new_cash": 1,
    })
    reply = _do_sync(db_path=db, archive_dir=RAW_DIR, query_id="1591754",
                     assets=("OPT",))
    assert reply["new_trades"] == 3, "the page's own reply changed shape"

    after = connect_migrated(db)
    assert after.execute(
        "SELECT consecutive_failures FROM job_state WHERE job='sync'"
    ).fetchone()[0] == 0, (
        "a sync from the page did not clear the scheduler's backoff"
    )
    row = after.execute(
        "SELECT job, status, fired_for FROM job_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert (row["job"], row["status"], row["fired_for"]) == ("sync", "ok", None)


def test_a_refused_sync_from_the_page_is_recorded_too(tmp_path, monkeypatch):
    """A cooldown and a rejected token are outcomes, not silences.

    Recording only the successes would leave the ledger describing a job that
    apparently never fails -- and `job_runs.detail` is where the reason has to be,
    because it is what the backoff warning now reads back.
    """
    from conftest import connect_migrated  # noqa: PLC0415

    from optjournal.flex import TokenRejected  # noqa: PLC0415
    from optjournal.web import _do_sync  # noqa: PLC0415

    db = tmp_path / "j.db"
    connect_migrated(db).close()

    def rejected(**kwargs):
        raise TokenRejected("IBKR says your Flex token is expired")

    monkeypatch.setattr(web, "sync_journal", rejected)
    reply = _do_sync(db_path=db, archive_dir=RAW_DIR, query_id="1591754",
                     assets=("OPT",))
    assert reply["kind"] == "config" and reply["ok"] is False

    row = connect_migrated(db).execute(
        "SELECT status, detail FROM job_runs ORDER BY id DESC LIMIT 1").fetchone()
    assert row["status"] == "failed"
    assert "credentials:" in row["detail"]


def _sync_failures() -> list:
    from py_ibkr import FlexError, FlexLockoutError, FlexRateLimitError  # noqa: PLC0415

    from optjournal.locks import LockTimeout  # noqa: PLC0415

    return [
        (FlexError("URL Error: [Errno 8] nodename nor servname provided"), 200, "flex"),
        (FlexRateLimitError("1018: too many requests"), 200, "throttled"),
        (FlexLockoutError("1019: locked out"), 200, "throttled"),
        (LockTimeout("another process held .fetch.lock for more than 120s"), 409, "busy"),
        (RuntimeError("the statement could not be read"), 500, "internal"),
    ]


@pytest.mark.parametrize(("raised", "code", "kind"), _sync_failures(),
                         ids=["flex", "rate-limit", "lockout", "lock-timeout", "other"])
def test_every_sync_failure_answers_the_page_and_writes_the_ledger(
    tmp_path, monkeypatch, raised, code, kind,
):
    """M14: `_do_sync` caught a cooldown and the two token errors, so any other
    FlexError (no network, IBKR rate limit, a lockout) escaped: the page got an
    empty reply ("TypeError: Failed to fetch") and the ledger got no row. Each
    now answers in JSON and is recorded, and anything unforeseen is still both."""
    from conftest import connect_migrated  # noqa: PLC0415

    db = tmp_path / "j.db"
    connect_migrated(db).close()

    def fail(**_kwargs):
        raise raised

    monkeypatch.setattr(web, "sync_journal", fail)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path,
                             query_id="1591754") as base:
        status, reply = _post(base, "/api/sync")
    assert (status, reply["ok"], reply["kind"]) == (code, False, kind)
    assert str(raised) in reply["message"]
    row = connect_migrated(db).execute(
        "SELECT job FROM job_runs ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None and row["job"] == "sync", "the failure left no ledger row"


def test_a_failed_sync_commits_nothing_it_had_half_written(tmp_path, monkeypatch):
    """The ledger row is committed on the same connection, so a sync that raised
    mid-ingest must be rolled back first or the half-written rows land with it."""
    from conftest import connect_migrated  # noqa: PLC0415

    db = tmp_path / "j.db"
    connect_migrated(db).close()

    def half(*, conn, **_kwargs):
        conn.execute("INSERT INTO watchlist (symbol, added_at) VALUES ('HALF', 'x')")
        raise RuntimeError("the statement could not be read")

    monkeypatch.setattr(web, "sync_journal", half)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path,
                             query_id="1591754") as base:
        _post(base, "/api/sync")
    assert connect_migrated(db).execute(
        "SELECT COUNT(*) FROM watchlist WHERE symbol = 'HALF'").fetchone()[0] == 0


def test_both_hand_run_sync_paths_record_what_they_did():
    """The page and the CLI, pinned together, because they failed together.

    Two entry points to one piece of work, and both were invisible to the ledger.
    A pin on each is cheap insurance that a future edit to one does not quietly
    reintroduce the asymmetry that made a two-week outage look like a working
    journal.
    """
    import inspect  # noqa: PLC0415

    from optjournal.cli import cmd_sync  # noqa: PLC0415
    from optjournal.web import _do_sync  # noqa: PLC0415

    for fn in (_do_sync, cmd_sync):
        assert "record_manual_sync" in inspect.getsource(fn), (
            f"{fn.__name__} no longer records its run, so a sync through it "
            f"leaves the scheduler's backoff counter untouched"
        )


# --------------------------------------------------------------------------
# Same-session fills on the page: the estimate has to be visible.
# --------------------------------------------------------------------------

def test_the_payload_reports_how_much_of_the_journal_is_provisional(tmp_path):
    """Three counts, because they are three different claims.

    `fills` is what makes a base-currency TOTAL approximate; `unsettled` is what has
    only an estimated P&L. A journal with a EUR confirm on a EUR account has the
    second without the first, so collapsing them into one number would either
    overstate the uncertainty or hide it. `unpriced` is the confirm closes with no
    P&L at all, and a settled close is never one of them.
    """
    from conftest import connect_migrated  # noqa: PLC0415

    db = tmp_path / "j.db"
    conn = connect_migrated(db)
    conn.execute(
        "INSERT INTO statements (broker, source_file, sha256, account_id, from_date,"
        " to_date, when_generated, base_currency, asset_filter, ingested_at)"
        " VALUES ('ibkr','confirm-20260924.xml','d','U1','20260924','20260924',"
        " '20260924;1112','EUR','ALL','2026-09-24T12:00:00+00:00')"
    )
    for trade_id, kind, estimated, open_close in (
        ("1", "confirm", 1, "O"), ("2", "confirm", 0, "C"), ("3", "activity", 0, "C"),
    ):
        conn.execute(
            "INSERT INTO trades (broker, trade_id, account_id, trade_date,"
            " asset_category, symbol, quantity, currency, fx_rate_to_base, raw,"
            " source_file, first_seen_at, source_kind, fx_rate_estimated, open_close)"
            " VALUES ('ibkr',?,'U1','20260924','OPT','GOOG',1,'USD',0.88,'{}',"
            " 'confirm-20260924.xml','2026-09-24T12:00:00+00:00',?,?,?)",
            (trade_id, kind, estimated, open_close),
        )
    conn.commit()
    conn.close()

    state = build_state(db_path=db, archive_dir=RAW_DIR, query_id=None)
    pv = state["provisional"]
    assert pv["fills"] == 1, "the estimated-rate count is wrong"
    assert pv["unsettled"] == 2, "a base-currency confirm was not counted unsettled"
    assert pv["unpriced"] == 1, "the unpriced count is not the confirm closes alone"
    # The confirm rows above are written in IBKR's compact form; opening the
    # journal rewrites them into the statement's ISO form (db._normalise_confirm_dates).
    assert pv["newest"] == "2026-09-24"


def test_a_settled_journal_reports_nothing_provisional(populated):
    """The steady state, and the banner must be silent in it.

    Every row in the fixture came from an Activity Statement, so a page that warned
    about estimates here would be crying wolf on a journal with none -- which is how
    a warning stops being read.
    """
    state = build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None)
    assert state["provisional"] == {"fills": 0, "unsettled": 0, "unpriced": 0,
                                    "newest": None}


def test_the_stats_caption_warns_only_when_something_is_provisional():
    """The estimate reaches a headline card, so the card has to admit it.

    `docs/design-notes.md` quarantines modelled numbers precisely so none can reach
    one. Same-session fills are the sanctioned exception, and the condition of the
    exception is this banner -- so it is pinned: silent at zero, and naming the
    estimate when there is one.
    """
    banner = _fn("provisionalBanner")
    assert "if(!pv.unsettled) return ''" in banner, (
        "the banner is not silent on a journal with no provisional fills"
    )
    assert "pv.fills" in banner, "the banner ignores the estimated-rate count"
    assert "estimated" in banner and "FX" in banner, (
        "the banner does not say that the base-currency figures are estimated"
    )
    # And it is actually rendered into the stats caption, not merely defined.
    assert "provisionalBanner()" in _code_only(_js()).replace(banner, ""), (
        "provisionalBanner is defined but never called"
    )


def test_the_order_views_carry_provisionality_up_from_the_fills(tmp_path):
    """One estimated fill makes the order's totals estimated.

    The view columns are SUMs, so a single unconverted row taints the total it lands
    in -- MAX over the group is what lets the page mark the order rather than
    silently presenting a mixed figure as settled.
    """
    from conftest import connect_migrated  # noqa: PLC0415

    conn = connect_migrated(tmp_path / "j.db")
    conn.execute(
        "INSERT INTO statements (broker, source_file, sha256, account_id, from_date,"
        " to_date, when_generated, base_currency, asset_filter, ingested_at)"
        " VALUES ('ibkr','f.xml','d','U1','20260924','20260924','g','EUR','ALL','t')"
    )
    # One order, two fills on one contract: one settled, one same-session.
    for trade_id, kind, estimated in (("1", "activity", 0), ("2", "confirm", 1)):
        conn.execute(
            "INSERT INTO trades (broker, trade_id, ib_order_id, conid, account_id,"
            " trade_date, date_time, asset_category, symbol, quantity, trade_price,"
            " currency, fx_rate_to_base, raw, source_file, first_seen_at,"
            " source_kind, fx_rate_estimated)"
            " VALUES ('ibkr',?, 'O1','C1','U1','20260924','20260924;10','OPT','GOOG',"
            " 1, 4.9, 'USD', 0.88, '{}', 'f.xml', 't', ?, ?)",
            (trade_id, kind, estimated),
        )
    conn.commit()

    leg = conn.execute("SELECT * FROM trade_legs").fetchone()
    order = conn.execute("SELECT * FROM trade_orders").fetchone()
    assert leg["fx_rate_estimated"] == 1, "an estimated fill did not taint its leg"
    assert leg["settled"] == 0, "a leg holding a same-session fill reads as settled"
    assert order["fx_rate_estimated"] == 1
    assert order["settled"] == 0


def test_the_settings_endpoint_stores_and_clears_the_confirm_query(populated):
    """Clearing it is how the intraday poll is turned off, so a blank must save.

    Unlike the token field, which refuses an empty value: an absent confirm query is
    a supported configuration and the only way to say "statement only" from the page.
    """
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, saved = _post(base, "/api/settings",
                              {"confirm_query_id": "1621016"})
        assert (status, saved["ok"]) == (200, True)
        assert saved["stored"]["confirm_query_id"] == "1621016"

        status, bad = _post(base, "/api/settings", {"confirm_query_id": "not-an-id"})
        assert (status, bad["kind"]) == (400, "confirm_query_id")

        status, cleared = _post(base, "/api/settings", {"confirm_query_id": ""})
        assert (status, cleared["ok"]) == (200, True)
        assert cleared["stored"].get("confirm_query_id") is None, (
            "an empty confirm query id was not stored as absent, so the poll "
            "cannot be turned off from the page"
        )


def _capture_sync_job(monkeypatch) -> list:
    """Replace the `sync` job's work with a stub that records its Context and
    the id it would use, resolved the way the real job resolves it per run."""
    import dataclasses  # noqa: PLC0415 - local helper

    from optjournal import jobs as mod  # noqa: PLC0415

    seen: list = []

    def run(_conn, ctx):
        seen.append((ctx.query_id, web.prefs.query_id(ctx.query_id)))
        return mod.Outcome("nothing", "stubbed")

    monkeypatch.setattr(mod, "JOBS", tuple(
        dataclasses.replace(job, run=run) if job.name == "sync" else job
        for job in mod.JOBS
    ))
    return seen


def test_a_query_id_saved_while_serving_is_the_one_in_force(
    tmp_path, monkeypatch,
):
    """M10: the stored id was frozen into the server at startup, so after a new
    one was saved in Settings the Run button still used the old one and the page
    labelled it an override. Now the payload and the Sync button resolve the
    stored step per request, and a hand-run job is handed only the override
    (none here) and resolves the rest per run."""
    from optjournal import settings  # noqa: PLC0415 - local to this test

    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    monkeypatch.setenv(settings.HOME_ENV, str(tmp_path / "home"))
    settings.update(query_id="111111")
    seen = _capture_sync_job(monkeypatch)
    db = tmp_path / "j.db"
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        status, saved = _post(base, "/api/settings", {"query_id": "222222"})
        assert (status, saved["query_id"]) == (200, "222222")
        _, state = _get(base, "/api/state")
        status, _run = _post(base, "/api/jobs/run", {"job": "sync"})
    assert (state["settings"]["query_id"], state["settings"]["query_id_source"],
            state["sync"]["query_id"]) == ("222222", "stored", "222222")
    assert status == 202
    assert seen == [(None, "222222")], "the job was not handed the override only"


def _record_ibkr_attempts(monkeypatch) -> list[str]:
    """A stored token, and the one seam every Flex request goes through
    (`flex._client_factory`) replaced by one that records and refuses."""
    import keyring  # noqa: PLC0415 - local helper

    from optjournal import flex  # noqa: PLC0415

    attempts: list[str] = []

    class Refused:
        def __init__(self, **_kwargs):
            attempts.append("client")
            raise flex.TokenMissing("no IBKR in tests")

    monkeypatch.setattr(keyring, "get_password", lambda service, account: "123456789")
    monkeypatch.setattr(flex, "_client_factory", Refused)
    return attempts


def test_the_demo_never_resolves_a_real_query_id(populated, tmp_path, monkeypatch):
    """H6: `serve --demo` passed `query_id=None`, but `_effective_query_id` fell
    back to the stored id, so the demo page showed the real id with Sync
    enabled, and Sync fetched the real statement into `demo/` and the demo
    database. The jobs resolve the stored ids per run as well, so under the demo
    flag the payload shows none, and Sync and every job that spends an IBKR
    request (sync, confirm, history) are refused before any fetch is tried.

    Over a journal with statements, a stored token and both stored ids, so each
    of those jobs WOULD reach the Flex client without the refusal: ablated,
    the recorder below sees one attempt per job."""
    from optjournal import settings  # noqa: PLC0415 - local to this test
    from optjournal.jobs import JOBS  # noqa: PLC0415

    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    monkeypatch.setenv(settings.HOME_ENV, str(tmp_path / "home"))
    settings.update(query_id="1591754", confirm_query_id="1621016")
    attempts = _record_ibkr_attempts(monkeypatch)
    spending = sorted(job.name for job in JOBS if job.spends_broker_request)
    assert spending == ["confirm", "history", "sync"]
    with web.serve_ephemeral(db_path=populated, archive_dir=tmp_path / "demo",
                             demo=True) as base:
        _, state = _get(base, "/api/state")
        sync_status, sync_reply = _post(base, "/api/sync")
        runs = {name: _post(base, "/api/jobs/run", {"job": name})
                for name in spending}
    assert (state["settings"]["query_id"], state["settings"]["query_id_source"],
            state["settings"]["confirm_query_id"]) == (None, "unset", None)
    assert (state["sync"]["query_id"], state["sync"]["configured"]) == (None, False)
    # The page disables Sync and the request-spending Run buttons from this, so
    # it must be in the payload, not only in the server's own config.
    assert state["demo"] is True
    assert (sync_status, sync_reply["kind"]) == (400, "demo")
    assert {name: (status, reply["kind"]) for name, (status, reply) in runs.items()} == {
        name: (400, "demo") for name in spending}
    assert attempts == [], "the demo tried to fetch from IBKR"


def test_the_demos_settings_cannot_touch_the_real_journals_ids_or_token(
    tmp_path, monkeypatch,
):
    """The demo reads the real journal's settings file and shows its ids as unset,
    so Save beside a blank field deleted the real ids (the scheduled sync then
    failed with "no query id") and a typed one replaced them. Refused now, and
    the token, which is the real journal's keyring entry, too. A preference that
    is the demo's own (the dashboard tiles) still saves, without echoing the
    real ids back."""
    import keyring  # noqa: PLC0415 - local to this test

    from optjournal import settings  # noqa: PLC0415

    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    monkeypatch.setenv(settings.HOME_ENV, str(tmp_path / "home"))
    settings.update(query_id="4242424", confirm_query_id="3334445")
    wrote: list[str] = []
    monkeypatch.setattr(keyring, "set_password", lambda *a: wrote.append("set"))
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path / "demo",
                             demo=True) as base:
        replies = [_post(base, "/api/settings", {"query_id": ""}),
                   _post(base, "/api/settings", {"confirm_query_id": "999"}),
                   _post(base, "/api/settings/token", {"token": "123456789012"})]
        tiles = _post(base, "/api/settings",
                      {"tiles": ["net_pnl", "trades", "win_rate", "profit_factor"]})
    assert [(status, reply["kind"]) for status, reply in replies] == [(400, "demo")] * 3
    assert (settings.query_id(), settings.confirm_query_id()) == ("4242424", "3334445")
    assert wrote == [], "the demo wrote the real journal's keyring entry"
    assert tiles[0] == 200
    assert "query_id" not in tiles[1]["stored"]
    assert "confirm_query_id" not in tiles[1]["stored"]


@pytest.mark.parametrize(("flag", "env", "source"), [
    ("333333", None, "override"),
    (None, "444444", "override"),
    # The SAME value as the file is still an override: saving another id in
    # the page would not take effect, which is what the source is for.
    ("111111", None, "override"),
    (None, "111111", "override"),
    (None, None, "stored"),
])
def test_the_page_is_told_which_step_supplied_the_query_id(
    tmp_path, monkeypatch, flag, env, source,
):
    """The source decides whether the Settings field is editable, so it must
    follow `settings.query_id`'s precedence: a flag or the environment outranks
    the file, whatever either holds."""
    from optjournal import settings  # noqa: PLC0415 - local to this test

    monkeypatch.setenv(settings.HOME_ENV, str(tmp_path / "home"))
    if env is None:
        monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    else:
        monkeypatch.setenv("OPTJOURNAL_QUERY_ID", env)
    settings.update(query_id="111111")
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path,
                             query_id=flag) as base:
        _, state = _get(base, "/api/state")
    assert (state["settings"]["query_id"], state["settings"]["query_id_source"]) == (
        flag or env or "111111", source)


@pytest.mark.parametrize("field", ["query_id", "confirm_query_id"])
@pytest.mark.parametrize("typed", ["²³", "١٢٣", "１２３", "12³"])
def test_a_query_id_is_ascii_digits_only(populated, field, typed):
    """M24: `str.isdigit()` is true for superscripts and other scripts' digits,
    so "²³" was stored as a query id and enabled Sync, and IBKR can only refuse
    it. Client Portal shows the id as ASCII digits, and that is the rule."""
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, reply = _post(base, "/api/settings", {field: typed})
    assert (status, reply["kind"]) == (400, field)
    assert web.prefs.read().get(field) is None, "a refused id was stored anyway"


def test_the_server_and_the_page_agree_on_the_dashboard_tiles():
    """Two copies of one vocabulary, pinned together like `sweep.TABS`.

    The page needs the labels and the server needs the keys to refuse, and
    neither can import the other. Drift in one direction stores a tile the page
    cannot render (it falls back to the default, and the reader's choice silently
    vanishes); in the other, the page offers a tile the server refuses to save.
    The step and the default are pinned too, because the server stores the
    default as absence and must recognise exactly the arrangement the page means.
    """
    keys, _, step = _tile_registry()
    assert tuple(keys) == web.DASHBOARD_TILES, (
        "page.html's TILES and web.DASHBOARD_TILES disagree -- change both"
    )
    assert step == web.TILE_STEP
    default = int(re.search(r"const TILE_DEFAULT=TILES\.slice\(0,(\d+)\)", _js()).group(1))
    assert web.DASHBOARD_TILES[:default] == web.TILE_DEFAULT


@pytest.mark.parametrize("tiles, says", [
    ("net_pnl", "list"),
    (["net_pnl", 3, "trades", "wins"], "list"),
    (["net_pnl", "trades", "wins", "sharpe"], "unknown tile(s): sharpe"),
    (["net_pnl", "net_pnl", "trades", "wins"], "twice"),
    (["net_pnl", "trades", "wins"], "3 tiles leaves an empty cell"),
])
def test_a_tile_list_the_grid_cannot_hold_is_refused_with_its_reason(tiles, says):
    """Each rule is one the page depends on, and the reason is what it shows."""
    problem = web._tiles_problem(tiles)
    assert problem and says in problem, f"{tiles!r} -> {problem!r}"


def test_a_tile_list_the_grid_can_hold_is_accepted():
    assert web._tiles_problem(list(web.DASHBOARD_TILES)) is None, "every tile"
    assert web._tiles_problem(["orders", "red_days", "wins", "trades"]) is None


def test_the_settings_endpoint_stores_tiles_and_stores_the_default_as_absence(populated):
    """A chosen arrangement round-trips; the default and a reset both store nothing.

    Absence for the default: a stored copy of today's default
    would freeze it for this reader when the default later changes. A refused list
    must leave the stored one exactly as it was -- a 400 that half-applied would be
    a grid with a hole in it on the next load.
    """
    four = ["win_rate", "net_pnl", "profit_factor", "avg_pnl"]
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, saved = _post(base, "/api/settings", {"tiles": four})
        assert (status, saved["ok"]) == (200, True)
        assert saved["stored"]["tiles"] == four
        assert _get(base, "/api/state")[1]["settings"]["tiles"] == four

        status, bad = _post(base, "/api/settings", {"tiles": four[:3]})
        assert (status, bad["kind"]) == (400, "tiles")
        assert _get(base, "/api/state")[1]["settings"]["tiles"] == four, (
            "a refused tile list changed what was stored"
        )

        status, same = _post(base, "/api/settings", {"tiles": list(web.TILE_DEFAULT)})
        assert (status, same["ok"]) == (200, True)
        assert "tiles" not in same["stored"], "the default was stored as a copy"

        _post(base, "/api/settings", {"tiles": four})
        status, reset = _post(base, "/api/settings", {"tiles": None})
        assert (status, reset["ok"]) == (200, True)
        assert "tiles" not in reset["stored"], "a reset left a stored arrangement"


def test_the_provisional_banner_says_the_pnl_is_estimated_until_the_statement():
    """The page's own `provisionalBanner`, run under node.

    Same-session P&L is the journal's FIFO estimate, so the banner says so and
    names what replaces it. "No realised P&L yet" is kept for the closes the
    estimate could not price, which are the only ones it is still true of.
    """
    out = _node_run([
        f"import {{esc,dayLabel,plural}} from '{_static('format.js')}';",
        "Date.now=()=>Date.parse('2026-10-15T15:00:00Z');",
        *(_page_stmt(n) for n in ("MKT", "etday")),
        "let S={};",
        *_page_fns("shortDay", "provisionalBanner"),
        "const drawn=pv=>{S={state:{provisional:pv}}; return provisionalBanner()",
        "  .replace(/<[^>]+>/g,'').replace(/\\s+/g,' ').trim();};",
        "console.log(JSON.stringify({",
        "  settled:drawn({fills:0,unsettled:0,unpriced:0,newest:null}),",
        "  priced:drawn({fills:3,unsettled:3,unpriced:0,newest:'2026-10-12'}),",
        "  unpriced:drawn({fills:0,unsettled:2,unpriced:1,newest:'20260924'}),",
        "}));",
    ])
    assert out["settled"] == ""
    assert out["priced"] == (
        "3 same-session fills (newest 12 Oct). Their P&L is estimated from your"
        " fills, and base-currency figures use a live FX rate. Tomorrow's statement"
        " replaces both with IBKR's.")
    assert out["unpriced"] == (
        "2 same-session fills (newest 24 Sep). Their P&L is estimated from your"
        " fills. Tomorrow's statement replaces it with IBKR's. No realised P&L yet for"
        " 1 close, because the journal does not hold the fills they close.")


# --------------------------------------------------------------------------
# The 0DTE calculator's wiring
#
# Its controls are the page's only two-way surface outside the watchlist and the
# journal form: four typed fields, a sort, a toggle, two resets, two pop-outs, and
# a draggable strike in every ladder row. None of that is reachable by the checks
# that read rendered markup, because a handler attached to a selector that matches
# nothing renders perfectly and does nothing -- the same silent no-op an unstyled
# class is, one layer down. So the two halves are pinned against each other.
# --------------------------------------------------------------------------


#: Every hook the calculator's markup emits, and what it is for. The binder is
#: checked against this list in both directions, so a renamed attribute breaks a
#: test rather than a control.
_ZDTE_HOOKS = {
    "data-zread": "the four typed fields",
    "data-zstrike": "the draggable strike cell",
    "data-zreset": "back to the feed's reading",
    "data-zsort": "the strike column's direction",
    "data-zall": "collapse or reveal the outer rails",
    "data-zpop": "the Broker Companion",
    "data-zretry": "check the feed again after a stale reading",
}


@pytest.mark.parametrize("hook", sorted(_ZDTE_HOOKS), ids=lambda h: h)
def test_every_calculator_hook_is_both_rendered_and_bound(hook):
    """A control needs an attribute in `odte()` and a handler in `bindZdte()`."""
    view = _fn("odte")
    binder = _fn("bindZdte")
    assert hook in view, (
        f"{hook} ({_ZDTE_HOOKS[hook]}) is bound but never rendered, so the "
        "handler attaches to nothing"
    )
    assert hook in binder, (
        f"{hook} ({_ZDTE_HOOKS[hook]}) is rendered but never bound, so the "
        "control is inert"
    )


def test_the_calculator_binds_no_hook_it_does_not_render():
    """The other direction, over whatever the binder actually reaches for."""
    bound = set(re.findall(r"data-(z[a-z]+)", _fn("bindZdte")))
    declared = {hook.removeprefix("data-") for hook in _ZDTE_HOOKS}
    assert bound <= declared, (
        f"bindZdte reaches for {sorted(bound - declared)}, which is not in this "
        "test's hook table -- add it there and to the view, or drop the handler"
    )


def test_typing_a_reading_redraws_and_the_caret_survives():
    """The ladder is recomputed per keystroke, which is only usable if the field
    keeps its text and its cursor: `#body` is replaced wholesale on every draw.

    `preserveInputs` does the carrying, so every field needs an id -- and the two
    readings need `setSelectionRange`, because masking out a stray character
    shortens the value and the caret would otherwise jump to the end.
    """
    view = _fn("odte")
    for field in ('id="${id}"', 'id="z${side}"'):
        assert field in view, f"a calculator field has no id ({field})"
    binder = _fn("bindZdte")
    assert "el.oninput" in binder, "typing does not recompute the ladder"
    assert "sanitizeLevel" in binder, "the field accepts characters it cannot parse"
    assert "setSelectionRange" in binder, "the caret jumps on a masked keystroke"


def _redraw(before: list[dict], after: list[dict], focused: str | None = None) -> dict:
    """The page's own `preserveInputs` and `restoreInputs` across one render.

    `before` is the fields on screen and `after` the fields the new markup holds,
    each `{id, value, bound}`. Returns each field's value, focus and caret once the
    preserver has run, which is what the reader sees.
    """
    return _node_run([
        "const node=f=>({id:f.id,value:f.value,type:'text',checked:false,",
        "  dataset:f.bound?{bound:''}:{},selectionStart:f.caret??f.value.length,",
        "  selectionEnd:f.caret??f.value.length,",
        "  focus(){document.activeElement=this;},",
        "  setSelectionRange(a,b){this.selectionStart=a;this.selectionEnd=b;}});",
        f"let nodes={json.dumps(before)}.map(node);",
        "const document={activeElement:null,querySelectorAll:()=>nodes,",
        "  getElementById:id=>nodes.find(n=>n.id===id)||null};",
        f"document.activeElement=document.getElementById({json.dumps(focused)});",
        *_page_fns("preserveInputs", "restoreInputs"),
        "const keep=preserveInputs();",
        f"nodes={json.dumps(after)}.map(node); document.activeElement=null;",
        "restoreInputs(keep);",
        "console.log(JSON.stringify(Object.fromEntries(nodes.map(n=>[n.id,",
        "  {value:n.value,focused:document.activeElement===n,caret:n.selectionStart}]))));",
    ])


def test_a_feed_reading_that_lands_after_the_first_render_is_what_the_field_shows():
    """The 0DTE readings rendered EMPTY on every fresh load while the ladder below
    them was drawn from the feed: the attribute said 7718.94 and the field showed
    nothing. The first render runs before the feed answers ("Checking the
    feed..."), so the field is empty, and the preserver then wrote that empty text
    back over the reading the next render put in the markup. Seen again on a live
    VIX: the field held the payload's 17.52 while the ladder used the 17.60 the
    refresh brought.

    A reading field renders from state its own handler writes on every keystroke,
    so it is `data-bound`, and the preserver carries only its focus and caret.
    Text typed into an unbound field is still carried as before.
    """
    for tag in re.findall(r"<input[^>]*data-zread[^>]*>", _fn("odte")):
        assert "data-bound" in tag, f"a 0DTE reading is not bound to its state: {tag}"
    shown = _redraw(
        before=[{"id": "zvix", "value": "17.52", "bound": True},
                {"id": "wadd", "value": "AAP"}],
        after=[{"id": "zvix", "value": "17.60", "bound": True},
               {"id": "wadd", "value": ""}])
    assert shown["zvix"]["value"] == "17.60", (
        "the reading the new render carries was overwritten by the old text")
    assert shown["wadd"]["value"] == "AAP", "typing in an ordinary field was lost"


def test_a_bound_field_keeps_its_focus_and_caret_across_a_redraw():
    """Typing a reading redraws on every keystroke, so the caret must survive it:
    masking out a stray character shortens the value, and a caret that jumped to
    the end would make editing the middle of a number impossible."""
    shown = _redraw(
        before=[{"id": "zspx", "value": "7718.9", "bound": True, "caret": 3}],
        after=[{"id": "zspx", "value": "7718.9", "bound": True}], focused="zspx")
    assert shown["zspx"] == {"value": "7718.9", "focused": True, "caret": 3}


def test_the_companion_window_is_reused_and_kept_in_step():
    """One window, and it follows what is typed here.

    Opening a second window per click would leave two disagreeing readouts over
    the broker; opening it once and never posting into it would leave one readout
    that silently stops matching the ladder it came from.
    """
    opener = _fn("openCompanion")
    assert "S.zpop&&!S.zpop.closed" in opener.replace(" ", ""), (
        "a second click opens a second window"
    )
    assert "bitacora-companion" in opener, "the window is not named, so it cannot be reused"
    assert "noopener" not in opener, (
        "noopener would drop the handle companionPost needs"
    )
    post = _fn("companionPost")
    assert "location.origin" in post, "the message must be addressed to this origin"
    assert "companionPost();" in _fn("draw"), (
        "the floating pads stop following what is typed on the tab"
    )


def test_the_typed_readings_ride_in_the_hash_and_heal_back_out():
    """A reload lands on the ladder you left, and a reading that agrees with the
    feed stops claiming to be an override.

    Both halves matter. Without the write, the four fields are lost on every
    reload and a link carries none of them; without the heal, retyping the feed's
    own close leaves `#spx=` in the address bar for the rest of the day, and a
    link shared tomorrow pins yesterday's number as an override of a close that
    has since moved.
    """
    sync = _fn("syncHash")
    for key in ("spx", "vix", "call", "put"):
        assert f"hs.set('{key}'" in sync, f"the hash does not carry {key}"
    assert "zfeed(oc.spx_prev_close)" in _fn("draw"), (
        "a typed reading identical to the feed's no longer heals out of the URL"
    )
    apply_hash = _fn("applyHash")
    assert "sanitizeLevel" in apply_hash, (
        "a hand-edited hash could put a non-number in the field"
    )


def test_a_reading_in_the_hash_is_masked_as_its_own_field():
    """A level grouped in threes is that level, and a VIX of 18.250 stays 18.25:
    read as 18250 it would draw an expected move near 1100% with no warning."""
    out = _hash_harness([
        "location.hash='#tab=odte&spx=7,706&vix=18.250&call=7.780&put=7,600';",
        "applyHash();",
        "console.log(JSON.stringify([S.zspx,S.zvix,S.zcall,S.zput]));",
    ])
    assert out == ["7706", "18.250", "7780", "7600"]


def test_the_calculator_explains_itself_on_hover_rather_than_on_the_page():
    """Its two explanations live in tips, and the figures stay on the page.

    They were paragraphs under the readings and under the ladder: ~160 words of
    correct, once-useful prose that a seller rereads every session and then has to
    look past. The reasoning is now behind two `i` triggers -- the idiom the
    Statistics heading already uses -- and what stays visible is the expected move
    itself, which is a reading rather than an argument.

    Pinned because the pressure runs one way: the next thing worth saying about the
    ladder is easiest to add as another sentence under it.
    """
    view = _fn("odte")
    assert view.count('class="tip wide"') == 2, (
        "the calculator's two explanations are no longer both in hovers"
    )
    # Exactly one `.note` survives, and it is the empty state: an instruction for a
    # journal whose index bars have not landed, which has no figure to hide behind
    # and nothing on the tab works without.
    notes = view.count('class="note"')
    assert notes == 1 and "Not available yet" in view, (
        f"{notes} prose blocks on the tab -- explanation belongs in one of the two "
        "tips; only the 'not available yet' empty state stays on the page"
    )
    # Keyboard-reachable, or the explanation exists only for a mouse.
    assert view.count('class="info tipped"\n      tabindex="0"') + view.count(
        'class="info tipped" tabindex="0"') == 2, (
        "an info trigger is not focusable, so it cannot be opened from a keyboard"
    )
    # The reading itself is NOT in the tip.
    assert "expected move</span>" in view and "zfig" in view, (
        "the expected move has to stay on the page; only its reasoning hides"
    )


def test_the_calendar_strip_shows_us_releases_only():
    """This tab sells SPX, so a Swiss rate decision is not news on it.

    The journal's feed is worldwide -- 23 entries on the day this was written, most
    of them irrelevant to an SPX seller -- and all of them as chips buried the two
    readings under six rows. The Market tab is where the whole day lives, and the
    strip names it.
    """
    view = _fn("odte")
    assert "sessionEvents(oc.events_today)" in view, (
        "the strip no longer asks the module which releases belong on this tab, so "
        "the whole world is back on it"
    )
    assert "more US" in view, "the rest of the day is not accounted for"
    # The rule itself, and the Fed-speaker merge with it, live in the module where
    # node runs them -- see tests/frontend/zdte.test.mjs.
    module = (ROOT / "src" / "optjournal" / "static" / "zdte.js").read_text(encoding="utf-8")
    assert 'SESSION_COUNTRY = "USD"' in module, "the country filter is gone"


def test_every_font_the_stylesheet_names_is_shipped_served_and_licensed(populated):
    """Each `@font-face` source is a file under static/, of a type the server
    will send, with the Open Font License beside it.

    Three failures, each silent. A missing file falls back to the system stack
    with no error on screen, so the page just looks slightly different on every
    machine again. A missing STATIC_TYPES entry is the same fallback, via a 404.
    And OFL 1.1 permits redistributing Geist only with its license travelling
    alongside, so shipping the files without it is the one way this change could
    stop being allowed to ship at all.
    """
    css = _css()
    sources = re.findall(r"@font-face\{[^}]*src:url\(([^)]+)\)", css.replace("\n", ""))
    assert len(sources) == 2, f"expected the two faces' files, found {sources}"
    static = Path(web.__file__).parent / "static"
    for src in sources:
        assert src.startswith("/static/"), f"{src} is not same-origin static"
        path = static / src[len("/static/"):]
        assert path.is_file(), f"{src} is named by app.css but not shipped"
        assert path.suffix in web.STATIC_TYPES, f"{src} would be answered with a 404"
        assert (path.parent / "OFL.txt").is_file(), (
            f"{src} ships without the Open Font License beside it"
        )
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        import urllib.request  # noqa: PLC0415 - local, like _post's
        for src in sources:
            with urllib.request.urlopen(base + src, timeout=10) as res:  # noqa: S310
                assert res.headers["Content-Type"] == "font/woff2"


def test_the_body_and_the_tooltip_name_the_same_face():
    """The tooltip spells its family out rather than inheriting it -- its trigger
    can be a monospace glyph -- so its stack has to track the body's by hand, and
    a change to one that skips the other puts every tooltip in a different face
    from the text around it. Both lead with Geist, and so does `--fig`, which is
    the same face with tabular figures.
    """
    css = _css().replace("\n", "")
    body = re.search(r"html,body\{[^}]*font:14px/1\.5 ([^;}]+)", css).group(1).strip()
    tip = re.search(r"\.tip\{[^}]*font-family:([^;}]+)", css).group(1).strip()
    fig = re.search(r"--fig:([^;]+);", css).group(1).strip()
    assert body == tip == fig, f"body {body!r}, tooltip {tip!r} and --fig {fig!r} differ"
    assert body.startswith('"Geist",')
    assert re.search(r"--mono:([^;]+);", css).group(1).strip().startswith('"Geist Mono",')


def test_the_header_figure_cannot_break_between_its_sign_and_its_number():
    """The `+` is `.signed::before`, a separate box the line can break after, and at
    a 1200px viewport it did: a lone `+` above `€3,695.08`. Invisible at the width
    the page is usually built at, so pinned rather than remembered."""
    css = _css().replace(" ", "").replace("\n", "")
    assert "white-space:nowrap" in css.split(".pfig{", 1)[1].split("}", 1)[0]
    # And the header gives the period its own row when one row cannot hold it --
    # only when there IS a period, so the six tabs without one grow no dead row.
    assert ".brand:has(.period:empty){" in css


@pytest.mark.parametrize("width", [1320, 760])
def test_the_period_row_does_not_depend_on_has(width):
    """Found while emulating finding D3: the period's own row was granted by
    `.brand:has(.period:not(:empty))`, so a browser without `:has()` (Firefox
    before 121) dropped the rule and kept the one-row header on the tabs that have
    a period: 51px past the window at 765px, 14px at 320. The row is now the plain
    `.brand` rule and `:has(.period:empty)` takes it away, which computes the same
    layout wherever `:has()` exists (the header's geometry was compared against the
    old page on all ten tabs at five widths in Chromium) and costs a browser without
    it only a dead strip on the six tabs with no period.
    """
    rules = {sel: body.replace(" ", "") for sel, body in _media_rules(width)}
    assert "periodperiod" in rules.get(".brand", "").replace('"', ""), (
        f"at {width}px the period row is granted by :has(), which older browsers drop")
    revert = rules.get(".brand:has(.period:empty)", "")
    assert "periodperiod" not in revert.replace('"', "") and "grid-template-areas" in revert
    assert "grid-template-columns" in revert and "row-gap" in revert, (
        "the revert must restate what the other width's rules would otherwise win")
    assert ".brand:has(.period:not(:empty))" not in rules


def test_the_theme_chip_drops_under_the_wordmark_when_the_row_cannot_hold_both():
    """At 320px the title column is 168px and "Bitácora" alone takes 134px of it,
    so the edition chip squeezed to two lines and still ran past the column: to
    314px on Leather, 311 on Ledger, and to 324 on Admiralty, whose longest word is
    the widest, which scrolled every tab of the page sideways by 4px. The overflow
    was never the theme's; it was a row that could not wrap. Measured after the fix
    at 320 and 375px in all three themes: the chip sits on its own line under the
    wordmark and the page is exactly as wide as the window.
    """
    title = {sel.strip(): body.replace(" ", "") for sel, body in _toplevel_rules()}[".title"]
    assert "display:flex" in title and "flex-wrap:wrap" in title, (
        "the title row cannot wrap, so the chip overflows the header on a phone")


def test_the_strategy_ranking_sums_the_same_money_as_the_scoreboard(state, populated):
    """The ranking reads the lifecycles; the tiles read month_stats. Over all time
    the decided cards, plus whatever IBKR booked inside a card still running, must
    sum to what Avg P&L per Trade implies, or the Best Strategy tile is ranking
    different money from the tiles beside it. Recomputed, not pinned.
    """
    at = state["stats"]
    if not at["closes"]:
        pytest.skip("needs closes")
    conn = connect(populated)
    try:
        report = build_history(conn, asset_category="OPT")
        camps = campaigns_for(conn, "OPT", report.episodes)
    finally:
        conn.close()
    running = sum(report.episodes[i].realized_pnl_base
                  for c in camps if not c.is_decided for i in c.episode_indices)
    decided = [lc for lc in state["lifecycles"]
               if lc["status"] == "closed" and lc["realized_pnl"]]
    assert sum(lc["realized_pnl"]["base"] for lc in decided) + running == pytest.approx(
        at["avg_pnl"]["base"] * at["closes"])
    best = at["best_strategy"]
    assert best and best["pnl"]["base"] >= (at["worst_strategy"] or best)["pnl"]["base"]
    # And the largest outcomes bound the averages they were chosen from.
    if at["largest_win"]:
        assert at["largest_win"]["base"] >= at["avg_win"]["base"]
    if at["largest_loss"]:
        assert at["largest_loss"]["base"] <= at["avg_loss"]["base"]


def test_every_close_ranks_under_a_shape_and_each_block_ranks_its_own_period(
    state, populated,
):
    """The strategy tiles rank the money the tiles beside them count.

    Every closing fill ranks under some card's opening shape, so ranked as one
    shape a period's closes sum to its Net P&L. And a month's `stats` ranks that
    month, not everything: a lifetime answer on a one-month dashboard is the
    defect the first check would not see.
    """
    from optjournal.stats import month_stats, strategy_ranking
    from optjournal.strategies import fill_shapes

    conn = connect(populated)
    try:
        report = build_history(conn, asset_category="OPT")
        camps = campaigns_for(conn, "OPT", report.episodes)
        shapes = fill_shapes(state["lifecycles"], camps, report.episodes)
        closing = {(str(r["broker"]), str(r["trade_id"])) for r in conn.execute(
            "SELECT broker, trade_id FROM trades WHERE asset_category = 'OPT'"
            " AND open_close LIKE '%C%' AND fifo_pnl_realized IS NOT NULL")}
        assert closing and closing <= set(shapes), closing - set(shapes)
        one = dict.fromkeys(shapes, "every shape")
        closes = {}
        for month in state["months"]:
            ranked = strategy_ranking(conn, month, shapes=one)["best"]
            stats = month_stats(conn, month, report=report)
            closes[month] = stats.closes
            if not stats.closes:
                assert ranked is None, month
                continue
            assert (ranked["decided"], ranked["pnl"]["base"]) == (
                stats.closes, pytest.approx(stats.net_pnl.base)), month
    finally:
        conn.close()

    quiet = min((m for m in closes if closes[m]), key=closes.__getitem__)
    picked = build_state(db_path=populated, archive_dir=RAW_DIR, query_id=None,
                         month=quiet)["stats"]
    ranked = [r for r in (picked["best_strategy"], picked["worst_strategy"]) if r]
    assert ranked and sum(r["decided"] for r in ranked) <= closes[quiet] \
        < state["stats"]["closes"]


def _at_rules(width: int, kind: str = "media") -> list[tuple[str, str]]:
    """(selector, body) for every rule inside `@<kind> (max-width:<width>px)`."""
    css = re.sub(r"/\*.*?\*/", "", _css(), flags=re.S)
    rules: list[tuple[str, str]] = []
    for m in re.finditer(rf"@{kind}\s*\(\s*max-width:\s*{width}px\s*\)\s*\{{", css):
        depth, i = 1, m.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(css[i], 0)
            i += 1
        rules += re.findall(r"([^{}]+)\{([^{}]*)\}", css[m.end():i - 1])
    return [(sel.strip(), body) for sel, body in rules]


def _media_rules(width: int) -> list[tuple[str, str]]:
    return _at_rules(width)


def test_a_calendar_day_prints_its_figure_whole_at_every_width():
    """M33 and L52, which are the same rule read at two widths.

    M33: at 375px a day is 41px wide and "−€1,729.42" was clipped to "−€1,7", and
    the pill row ran 7px past the card. L52: the cell carries the amount and its
    `compact` form (node-tested in format.test.mjs) and the choice between them was
    made by the WINDOW, so from 761px, where the rail is back but the window is
    still narrow, a 78px day showed the full amount with `overflow-wrap:anywhere`
    and broke it inside its digits: "−", "€1,729.4", "2".

    The question belongs to the cell, so each day that carries a figure is a
    container, and below 72px (the four-digit room) the compact form shows.

    Above 72px one width could not answer it, which is the residual ae93f60 left: a
    larger amount needs more room ("€12,345.67" 73px, "−€123,456.78" 88,
    "−€9,999,999.99" 99), so from 665 to 1030px those wrapped after the minus, and
    ran past the cell (clipped by the phone rule's `overflow:hidden` at 700px). Now
    the amount itself decides: the figure is one clipped line, the amount wraps off
    it when it does not fit, and the compact form, ordered first with no width of
    its own, is then alone on the line. Measured in a browser with amounts from 1.50
    to 9,999,999.99 in both signs injected into a month, 320px to 2560px in 1px
    steps: every day shows exactly one form, on one line, inside its cell, and its
    label keeps the exact figure. The old rules failed that from 665 to 1030px.
    """
    narrow = {sel: body.replace(" ", "") for sel, body in _at_rules(72, "container")}
    assert "display:none" in narrow.get(".day .dplw", ""), "the full amount still shows"
    assert "cqi" in narrow.get(".day .dpln", ""), "the compact amount does not scale with the day"
    assert "display:block" in narrow.get(".day .dpl", ""), (
        "below 72px the figure must sit on its baseline as a plain line again")
    wide = {sel.strip(): body.replace(" ", "") for sel, body in _toplevel_rules()}
    assert "container-type:inline-size" in wide.get(".cal>.day:has(>.dpl)", ""), (
        "a day is not its own container, so the query above can never match; and "
        "the Market strip's cells must stay out of it, they size themselves")
    # The figure: one line that clips below itself, which the amount wraps off.
    fig = wide.get(".day .dpl", "")
    for prop in ("display:flex", "flex-wrap:wrap", "white-space:nowrap",
                 "height:1.5em", "overflow:hidden"):
        assert prop in fig, f".day .dpl lost {prop}, so a large amount can wrap or spill"
    raw = {sel.strip(): body for sel, body in _toplevel_rules()}

    def flex(sel: str) -> list[str]:
        return re.search(r"flex:\s*([^;}]+)", raw[sel]).group(1).split()

    # The amount takes every spare pixel while it fits, and never shrinks to fit.
    grow, shrink, basis = flex(".day .dplw")
    assert float(grow) >= 1e6 and (shrink, basis) == ("0", "auto"), (
        "the amount no longer starves the compact form of room, so both show at once")
    # The compact form: first on the line, zero width of its own, clipped.
    assert flex(".day .dpln") == ["1", "0", "0"], (
        "the compact form has a width of its own, so the amount's fit is tested "
        "against less than the whole line, or it cannot grow into the line it gets")
    compact_form = wide.get(".day .dpln", "")
    for prop in ("order:-1", "min-width:0", "overflow:hidden"):
        assert prop in compact_form, (
            f".day .dpln lost {prop}; it cannot take the line when the amount leaves it")
    assert "display:none" not in compact_form, (
        "the compact form is hidden outright, so it cannot take over when the amount "
        "does not fit")
    assert not any("anywhere" in body for sel, body in _css_rules()
                   if sel.strip() in (".day .dplw", ".day .dpl")), (
        "overflow-wrap:anywhere is back, which lets an amount break between digits")
    assert "max-width:100%" in wide.get(".pills", ""), (
        "a pill strip with a row to itself cannot wrap, so it overflows its card")
    cal = _fn("calendar")
    assert "compact(amountOf(dy.realized))" in cal and "aria-label=" in cal


def test_a_long_event_title_breaks_inside_its_row():
    """Follow-up review, optional item. The selected day's list below the Market
    strip prints each title whole, as one flex item, and a flex item will not
    shrink below its longest word: a 29-character title with no break opportunity
    ran its row 125px past the card at 320px and scrolled the page sideways by
    92px (injected in a browser; wide letters, since the width depends on them).
    The title may now break inside the word, which only ever happens where the row
    is narrower than that word.
    """
    rules = {sel.strip(): body.replace(" ", "") for sel, body in _toplevel_rules()}
    assert "overflow-wrap:anywhere" in rules.get(".mkrow-h b", ""), (
        "an unbreakable event title widens its row past the card")
    assert "<span class=\"pill\">${esc(mev.country)}</span>" in _fn("market"), (
        "the row's markup moved; the rule above may no longer reach the title")


def test_a_browser_without_container_queries_still_shows_a_fitting_figure():
    """Reviewer finding D3. The day's figure leans on three things an older browser
    lacks: container queries and `:has()` (Safari and iOS before 16, Firefox
    before 121 for `:has()`) for the compact form below 72px, and the `lh` unit
    (Safari before 16.4, Firefox before 120) for the one-line box the amount wraps
    off. Emulated in Chromium by dropping those rules: both forms showed at once and
    a phone's cells clipped the amount. The box is sized in `em` against its own
    line height now, so the wrap-off switch works in any browser with flexbox, and
    a fallback gives the compact form a size a phone's cell can hold. A browser
    with both features skips the fallback, so nothing moves there.
    """
    wide = {sel.strip(): body.replace(" ", "") for sel, body in _toplevel_rules()}
    fig = wide[".day .dpl"]
    assert "lh" not in re.sub(r"line-height", "", fig), (
        "the figure's one-line box is sized in lh, which older browsers drop")
    assert "line-height:1.5" in fig and "height:1.5em" in fig
    css = re.sub(r"/\*.*?\*/", "", _css(), flags=re.S).replace(" ", "")
    fallback = re.search(
        r"@supportsnot\(\(container-type:inline-size\)andselector\(:has\(\*\)\)\)\{(.*?)\}\}",
        css, re.S)
    assert fallback, "no fallback for a browser without container queries or :has()"
    sized = r"\.day\.dpln\{font-size:min\(var\(--t1\),[\d.]+vw\);min-height:100%"
    assert re.search(sized, fallback.group(1)), (
        "the fallback does not size the compact form to a phone's cell")


def test_the_market_week_strip_is_seven_equal_columns_at_every_width():
    """The strip reuses `.cal`, whose tracks are `1fr` with an `auto` minimum, so
    each day refused to shrink below its longest event title. Only the phone rule
    (760px and under) gave the cells a zero minimum; from 761px the rail is back,
    the card is narrow, and on the real journal the strip ran 207px past its card
    and the page scrolled sideways up to 985px wide, with the seven days drawn at
    64 to 155px each until 1285px. The zero minimum now belongs to the strip at
    every width, so the week is seven equal columns and a long title is cut with an
    ellipsis (its full text is in the selected day's list below). Measured from
    320px to 2560px in 5px steps after the fix: the strip is inside its card at
    every width.

    The Calendar tab keeps its own `.cal` rules untouched: the strip is scoped by
    its own class, so this cannot move a single day of the P&L grid.
    """
    wide = {sel.strip(): body.replace(" ", "") for sel, body in _toplevel_rules()}
    assert "repeat(7,minmax(0,1fr))" in wide.get(".cal.mkweek", ""), (
        "the week strip's tracks have an auto minimum again, so a long title widens "
        "its day and the strip runs past its card")
    calendar_grid = "display:grid;grid-template-columns:repeat(7,1fr);gap:var(--s3)"
    assert wide.get(".cal", "") == calendar_grid, (
        "the Calendar tab's grid moved; the strip's fix must stay scoped to the strip")
    assert '<div class="cal mkweek">' in _fn("market")
    # The ellipsis the strip always declared, now on a box it can apply to:
    # `text-overflow` does nothing on a flex container, so `.mkdot` cut a title
    # mid-word ("Fina") instead of ending it with "…".
    title = wide.get(".mkt", "")
    for prop in ("min-width:0", "overflow:hidden", "text-overflow:ellipsis"):
        assert prop in title, f".mkt lost {prop}, so a clipped title shows no ellipsis"
    assert "white-space:nowrap" in wide.get(".mkdot", "")
    assert "text-overflow" not in wide.get(".mkdot", ""), (
        "text-overflow on the flex row is inert; it belongs on the title's own box")
    cells = _fn("market")
    assert cells.count('<span class="mkt">') == 3, (
        "every line of a day (a title, the '+N more' count, the quiet dash) is its "
        "own truncating box")


def test_the_replay_controls_wrap_inside_their_card():
    """Reviewer finding D2. The control row is three buttons, the scrubber (80px
    at least), the speed select, two checkboxes and the readout, one `nowrap` flex
    row. The readout alone is about 270px on a real replay ("Sep 11, 11:30 AM · 104
    · $396.00 est. P&L · flat"), so from 320 to 920px the row ran past its card
    and the page scrolled sideways (456px at 320). It wraps now, as `.setrow` and
    the Market buttons do: where one row fits, nothing moves (the scrubber still
    takes the spare room and the readout ends the row); where it does not, the
    controls flow onto further lines, the readout stays at the right, and on a
    phone its own text wraps rather than widening the page.
    """
    rules = {sel.strip(): body.replace(" ", "") for sel, body in _toplevel_rules()}
    assert "flex-wrap:wrap" in rules[".rctl"], "the replay controls cannot wrap"
    readout = rules[".rread"]
    assert "white-space:nowrap" not in readout, (
        "a readout that cannot wrap is wider than a phone's card on its own")
    assert "margin-left:auto" in readout, "a wrapped readout falls to the left edge"


def test_the_replay_row_keeps_its_lines_while_the_readout_changes():
    """Follow-up review, finding 5, left by the wrapping above. The readout had no
    width of its own, so its text decided the row's line breaks: during playback
    the row flipped between one line and two and the event strip under it jumped
    28px (on an 84-bar replay of the real-journal copy, at 320 to 365, 420 to 475,
    740 to 760 and 840 to 950px; at 935px one 1x playback flipped twice). The
    readout now RESERVES its width, 30em, which every bar of every replay on that
    copy fits (the widest reads 25.1em), so the row breaks by the window alone;
    where a phone's card is narrower than that, its two lines are reserved too.
    Measured over every bar at every width from 320 to 1500px in 5px steps: the
    row's height never changes with the bar.
    """
    readout = {sel.strip(): body for sel, body in _toplevel_rules()}[".rread"]
    flex = re.search(r"flex:\s*([^;}]+)", readout)
    assert flex and flex.group(1).split() == ["0", "0", "30em"], (
        "the readout's width follows its text again, so the row reflows by the bar")
    assert "max-width:100%" in readout.replace(" ", "")
    assert "line-height:1.5" in readout.replace(" ", "")
    phone = {sel: body.replace(" ", "") for sel, body in _media_rules(420)}
    assert "min-height:3em" in phone.get(".rread", ""), (
        "on a phone the readout's second line comes and goes with the bar")
    # The play button's own label is the other moving part: "❚❚ pause" is 9px
    # wider than "▶ play", which at 340px pushed the scrubber onto a line of its
    # own the moment playback started.
    play = {sel.strip(): body.replace(" ", "") for sel, body in _toplevel_rules()}
    assert re.search(r"min-width:[\d.]+em", play.get(".rbtn[data-rplay]", "")), (
        "the play button is sized by its label, so starting playback reflows the row")


def test_the_content_column_can_shrink_below_its_widest_child():
    """A `1fr` track has an `auto` minimum, so one wide table widened `.wrap`
    past the viewport and the whole page scrolled sideways. `minmax(0,1fr)` is
    what moves the overflow down to the table that owns it.

    Ablated by restoring `auto 1fr`: this fails.
    """
    shell = [b for s, b in _css_rules() if s.strip() == ".shell"]
    assert shell, "no .shell rule"
    for body in shell:
        cols = re.search(r"grid-template-columns:([^;}]+)", body)
        if cols:
            tracks = re.sub(r"minmax\([^)]*\)", "", cols.group(1))
            assert "1fr" not in tracks, f".shell has a bare 1fr track: {cols.group(1)}"


def test_a_tooltip_does_not_inherit_nowrap_from_its_pill():
    """A `.tip` inside a `.pill` inherited `white-space:nowrap`, ran as one
    line, and widened the page even while hidden.

    Ablated by dropping the declaration: this fails.
    """
    base = [b for s, b in _css_rules() if s.strip() == ".tip"]
    assert any(re.search(r"white-space:\s*normal", b) for b in base)


def test_below_1180px_tables_scroll_in_place_and_tips_keep_their_heading():
    """Tables get their own scroller rather than the card, because a scrolling
    card clips the tips that hang out of it. The tips then anchor to the card,
    and `top:auto` keeps them at their static position under the heading
    instead of at the card's foot.

    Ablated by removing each rule in turn: each assertion fails on its own.
    """
    rules = _media_rules(1180)
    tables = [b for s, b in rules if s.startswith("table")]
    assert any("display:block" in b and "overflow-x:auto" in b for b in tables)
    assert any(s == ".card" and "position:relative" in b for s, b in rules)
    tips = [b for s, b in rules if ".tip" in s and "top:auto" in b]
    assert tips, "no tip keeps its static top below 1180px"


def test_below_760px_the_rail_becomes_a_strip():
    """The rail stays a fixed-width column otherwise, and a phone loses a
    third of its width to it.

    Ablated by removing the rule: this fails.
    """
    rules = _media_rules(760)
    assert any(s == ".shell" and "minmax(0,1fr)" in b for s, b in rules)
    assert any(s == ".rail" and "flex-direction:row" in b for s, b in rules)


def _two_cards_on_one_underlying(state) -> tuple[str, str]:
    by_under: dict[str, list[str]] = {}
    for lc in state["lifecycles"]:
        if lc["anchor"]:
            by_under.setdefault(lc["underlying"], []).append(lc["anchor"])
    pairs = [sorted(a, key=lambda o: (len(o), o))[:2]
             for a in by_under.values() if len(a) > 1]
    if not pairs:
        pytest.skip("no underlying with two separate positions in this archive")
    low, high = pairs[0]
    return low, high


def test_linking_two_cards_by_hand_makes_them_one_and_unlinking_undoes_it(populated):
    """The whole round trip against the real fills: two cards become one under
    the lower anchor, carrying the pair, stored under the two cards' first fills,
    so the page can offer the undo, and the undo restores both cards."""
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _, before = _get(base, "/api/state")
        low, high = _two_cards_on_one_underlying(before)
        status, wrote = _post(base, "/api/links", {"anchor": high, "joins": low})
        assert (status, wrote["ok"]) == (200, True)
        pair = wrote["pair"]
        assert all(end.startswith("t:") for end in pair), pair

        _, after = _get(base, "/api/state")
        anchors = {lc["anchor"]: lc for lc in after["lifecycles"]}
        assert high not in anchors, "the later card is still drawn on its own"
        assert anchors[low]["links"] == [pair]
        assert len(after["lifecycles"]) == len(before["lifecycles"]) - 1

        _post(base, "/api/links", {"anchor": pair[0], "joins": pair[1], "unlink": True})
        _, undone = _get(base, "/api/state")
    assert len(undone["lifecycles"]) == len(before["lifecycles"])


def test_a_link_that_would_hide_a_write_up_is_refused(populated):
    """A card shows one write-up, so joining two cards that each show one would
    leave one showing nowhere. Refused, and nothing is stored."""
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _, state = _get(base, "/api/state")
        low, high = _two_cards_on_one_underlying(state)
        _post(base, "/api/journal", {"anchor": high, "lessons": "keep me"})
        _post(base, "/api/journal", {"anchor": low, "lessons": "and me"})
        status, refused = _post(base, "/api/links", {"anchor": high, "joins": low})
        _, after = _get(base, "/api/state")
    assert (status, refused["ok"]) == (409, False)
    assert high in {lc["anchor"] for lc in after["lifecycles"]}


def test_a_link_across_underlyings_is_refused(populated):
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _, state = _get(base, "/api/state")
        firsts: dict[str, str] = {}
        for lc in state["lifecycles"]:
            if lc["anchor"]:
                firsts.setdefault(lc["underlying"], lc["anchor"])
        if len(firsts) < 2:
            pytest.skip("one underlying only in this archive")
        a, b = list(firsts.values())[:2]
        status, refused = _post(base, "/api/links", {"anchor": a, "joins": b})
    assert (status, refused["ok"]) == (400, False)


def test_the_page_default_is_the_current_month_and_absent_stays_all_time(populated):
    """`month=current` is what the page sends with no month chosen, and the
    server resolves it to the month today falls in, newest of `month_range`.
    No month at all stays all-time, so the CLI keeps its reading.

    Ablated by dropping the `current` branch: the first assertion fails.
    """
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _, current = _get(base, "/api/state?month=current")
        _, absent = _get(base, "/api/state")
    assert current["selected_month"] == current["month_range"][0]
    assert absent["selected_month"] is None


def test_a_money_figure_keeps_its_minus():
    """`moneyOf` routed every Money through `chargeOf`, whose `Math.abs` is right
    for a commission and wrong for P&L: a losing month rendered red with no minus,
    because `.signed` draws only the `+`. Found on the live journal's first
    losing month. The unsigned form is `chargeMo`, for commission alone.

    Ablated by restoring the `chargeOf` route: this fails.
    """
    js = _js()
    body = re.search(r"const moneyOf=(.*?);\n", js, re.S)
    assert body, "moneyOf is gone"
    assert "chargeOf" not in body.group(1) and "abs" not in body.group(1)
    assert re.search(r"\.pos\.signed::before\{content:\"\+\"\}", _css())
    assert ".neg.signed::before" not in _css(), "the minus would print twice"


def test_the_odte_refresh_fetches_now_and_answers_a_fresh_reading(populated, monkeypatch):
    """Opening the tab fetches the S&P and VIX and answers the reading as of now.
    The network is stubbed: a prior session for the S&P and a live VIX bar, both
    landing at the moment of the request, which is exactly what makes them fresh.
    """
    from datetime import UTC, datetime, timedelta  # noqa: PLC0415 - local to this test

    from optjournal import serialize  # noqa: PLC0415 - local to this test
    from optjournal.marketdata import Bar  # noqa: PLC0415 - local to this test

    now = datetime.now(UTC)
    week = [int((now - timedelta(days=d)).timestamp()) for d in range(7, 0, -1)]

    def fake(symbol, **_):
        level = 7700.0 if symbol == "^GSPC" else 15.0
        return [Bar(ts=ts, open=level, high=level, low=level, close=level + i,
                    volume=0) for i, ts in enumerate(week)]

    monkeypatch.setattr(serialize, "fetch_bars", fake)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, reply = _post(base, "/api/odte/refresh", {})
    assert (status, reply["ok"], reply["error"]) == (200, True, None)
    assert reply["context"]["fresh"] is True, reply["context"]["stale_reason"]


def test_a_failed_odte_refresh_says_so_and_the_reading_is_not_fresh(populated, monkeypatch):
    """Offline, as on the Saturday that shipped Thursday's close: the reply names
    the failure, and a reading older than the settle is not called fresh."""
    from optjournal import serialize  # noqa: PLC0415 - local to this test
    from optjournal.marketdata import Bar, BarFetchError  # noqa: PLC0415

    def offline(symbol, **_):
        raise BarFetchError(f"{symbol} 1d: URLError: nodename nor servname")

    conn = connect(populated)
    for sym, level in (("^GSPC", 7704.13), ("^VIX", 15.11)):
        serialize.upsert_bars(conn, conid=sym, symbol=sym, bar_size="1d",
                              source="yahoo",
                              bars=[Bar(ts=1790000000, open=level, high=level,
                                        low=level, close=level, volume=0)])
    # Fetched after that session's settle, and long before the last one.
    conn.execute("UPDATE price_bars SET fetched_at = '2026-09-22T00:00:00+00:00'")
    conn.commit()
    conn.close()
    monkeypatch.setattr(serialize, "fetch_bars", offline)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, reply = _post(base, "/api/odte/refresh", {})
    assert (status, reply["ok"]) == (200, False)
    assert "URLError" in reply["error"]
    assert reply["context"]["fresh"] is False


def test_a_price_alert_round_trips_and_an_empty_box_clears_it(populated):
    """Set above and below, read them back, then clear one side only: key-present
    semantics, the same as the earnings date."""
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _post(base, "/api/watchlist",
              {"symbol": "SPY", "alert_above": "800", "alert_below": "650.5"})
        _, state = _get(base, "/api/state")
        spy = next(w for w in state["watchlist"] if w["symbol"] == "SPY")
        assert (spy["alert_above"], spy["alert_below"]) == (800.0, 650.5)
        _post(base, "/api/watchlist", {"symbol": "SPY", "alert_above": ""})
        _, state = _get(base, "/api/state")
    spy = next(w for w in state["watchlist"] if w["symbol"] == "SPY")
    assert (spy["alert_above"], spy["alert_below"]) == (None, 650.5)


def test_the_row_histogram_is_five_sessions_ending_at_the_daily_reading(populated):
    """Oldest first, so the newest bar is the one the Daily column prints."""
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _post(base, "/api/watchlist", {"symbol": "SPY"})
        _, state = _get(base, "/api/state")
    for w in state["watchlist"]:
        assert len(w["bx_recent"]) == 5
        assert w["bx_recent"][-1] == w["bx_daily"]


def test_the_row_filters_and_the_bell_read_the_shared_helpers():
    """The price tier and the alert verdict are `watch.js`'s, node-tested; the page
    must not grow its own comparison beside them, and both read the price the row
    shows."""
    rows = _fn("watchRows").replace(" ", "")
    assert "priceTier(shownPrice(w,qs[w.symbol]).price)" in rows
    table = _fn("watchTable").replace(" ", "")
    assert "alertState(px.price,w.alert_above,w.alert_below)" in table


def test_adding_a_symbol_fetches_its_history_at_once(populated, monkeypatch):
    """A new watch arrives with its figures, not dashes until the next job: the
    add fetches the daily history under the key the job would use."""
    from optjournal import bars  # noqa: PLC0415 - local to this test
    from optjournal.marketdata import Bar  # noqa: PLC0415 - local to this test

    asked: list[tuple[str, str]] = []

    def fake(symbol, *, bar_size, start, end, **_):
        asked.append((symbol, bar_size))
        return [Bar(ts=end - 86400 * i, open=10.0, high=10.0, low=10.0,
                    close=10.0 + i % 3, volume=1) for i in range(200, 0, -1)]

    monkeypatch.setattr(bars, "fetch_bars", fake)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, reply = _post(base, "/api/watchlist", {"symbol": "zzzq"})
        _, state = _get(base, "/api/state")
    assert (status, reply["fetch_error"]) == (200, None)
    assert asked == [("ZZZQ", "1d")]
    row = next(w for w in state["watchlist"] if w["symbol"] == "ZZZQ")
    assert row["closes"] > 100 and row["bx_daily"] is not None


def test_saving_a_field_does_not_refetch(populated, monkeypatch):
    """Only a bare add is a new watch; saving an alert must not spend a request."""
    from optjournal import bars  # noqa: PLC0415 - local to this test
    calls: list[str] = []
    monkeypatch.setattr(bars, "fetch_bars", lambda s, **k: calls.append(s) or [])
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _post(base, "/api/watchlist", {"symbol": "SPY", "alert_above": "900"})
    assert calls == []


def test_adding_a_symbol_fetches_its_earnings_date(populated, monkeypatch):
    """A new watch arrives with its earnings countdown, not a dash until you type
    one: the add asks Nasdaq once."""
    from optjournal import earnings  # noqa: PLC0415 - local to this test

    asked: list[str] = []

    def fake(symbol, **_):
        asked.append(symbol)
        return earnings.Earnings(day="2026-10-28", confirmed=False, timing=None)

    monkeypatch.setattr(earnings, "fetch_earnings", fake)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _post(base, "/api/watchlist", {"symbol": "zzzq"})
        _, state = _get(base, "/api/state")
    assert asked == ["ZZZQ"]
    row = next(w for w in state["watchlist"] if w["symbol"] == "ZZZQ")
    assert (row["earnings_date"], row["earnings_source"]) == ("2026-10-28", "estimated")


def test_a_refresh_asks_for_an_earnings_date_once_a_day(populated, monkeypatch):
    """Earnings ride the quote route, but a company confirming its date is a
    quarterly event: one request per symbol per day, whatever the quote cadence.
    Ablated by dropping the age gate: the second refresh asks again."""
    from optjournal import earnings  # noqa: PLC0415 - local to this test

    calls: list[str] = []
    monkeypatch.setattr(earnings, "fetch_earnings",
                        lambda s, **k: calls.append(s) or None)
    _offline_quotes(monkeypatch)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _post(base, "/api/watchlist", {"symbol": "zzzq"})
        calls.clear()
        _, first = _get(base, "/api/quotes")
        asked_first = list(calls)
        _, second = _get(base, "/api/quotes")
    assert asked_first == [], "the add just asked; a refresh must not ask again"
    assert (first["earnings_asked"], second["earnings_asked"]) == (0, 0)


def test_a_failed_earnings_fetch_is_not_retried_all_day(populated, monkeypatch):
    """A dead endpoint costs one request per symbol per day, not one per refresh."""
    from optjournal import earnings  # noqa: PLC0415 - local to this test

    calls: list[str] = []

    def offline(symbol, **_):
        calls.append(symbol)
        raise earnings.EarningsFetchError(f"{symbol} earnings: URLError")

    monkeypatch.setattr(earnings, "fetch_earnings", offline)
    _offline_quotes(monkeypatch)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _post(base, "/api/watchlist", {"symbol": "zzzq"})
        assert calls == ["ZZZQ"], "the add asked and the fetch failed"
        _get(base, "/api/quotes")
    assert calls == ["ZZZQ"], "a failure is stamped, so the day's budget is spent"


def _watching(tmp_path, *symbols: str) -> Path:
    """Watched symbols whose earnings were checked just now, so only quotes and
    ranks are asked."""
    from datetime import UTC, datetime  # noqa: PLC0415 - local helper

    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        conn.executemany("INSERT INTO watchlist (symbol, added_at, earnings_checked_at)"
                         " VALUES (?, 'x', ?)",
                         [(s, datetime.now(UTC).isoformat()) for s in symbols])
        conn.commit()
    return db


def test_the_quotes_are_asked_together_and_a_failure_stays_its_symbols(
        tmp_path, monkeypatch):
    """One after another, eleven symbols took 10 to 20 s. Each fetch here waits
    for the other two, so asked in turn the first breaks the barrier after five
    seconds and the route answers 500. One symbol's failure still blanks only its
    own row."""
    import threading  # noqa: PLC0415 - local to this test

    from optjournal.marketdata import BarFetchError, Quote  # noqa: PLC0415

    together = threading.Barrier(3, timeout=5)

    def quote(symbol, **_):
        together.wait()
        if symbol == "BBB":
            raise BarFetchError("BBB quote: down")
        return Quote(symbol=symbol, price=10.0, at=1, previous_close=9.0,
                     currency="USD", name=None)

    monkeypatch.setattr(web, "fetch_quote", quote)
    db = _watching(tmp_path, "AAA", "BBB", "CCC")
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
        status, reply = _get(base, "/api/quotes")
    assert status == 200, reply
    assert sorted(reply["quotes"]) == ["AAA", "CCC"]
    assert reply["failed"] == ["BBB"]


def test_watchlist_uses_projected_bx_only_until_history_catches_up():
    result = _node_run([
        *_page_fns("hasQuoteBx", "watchQuoteRow"),
        "const w={closes_through:'2026-12-09',bx_daily:3,bx_recent:[1,2,1,2,3]};",
        "const q={bx_through:w.closes_through,bx_daily:-25,bx_bucket:'low'};",
        "const projected=watchQuoteRow(w,q);",
        "w.closes_through='2026-12-10';",
        "console.log(JSON.stringify([projected,watchQuoteRow(w,q)===w,w.bx_daily]));",
    ])
    projected, settled, original = result
    assert projected["bx_recent"] == [2, 1, 2, 3, -25]
    assert (projected["bx_bucket"], projected["bx_daily_delta"]) == ("low", -28)
    assert settled and original == 3


def test_quote_projects_one_daily_bx_until_the_session_settles(tmp_path, monkeypatch):
    from optjournal.bars import upsert_bars  # noqa: PLC0415
    from optjournal.marketdata import Bar, Quote  # noqa: PLC0415
    from optjournal.trend import bxtrender_short  # noqa: PLC0415

    db = _watching(tmp_path, "AAA")
    start = 1704207600
    closes = [100.0 + i % 13 for i in range(120)]
    bars = [Bar(ts=start + i * 86400, open=c, high=c, low=c, close=c, volume=1)
            for i, c in enumerate(closes)]
    with open_journal(db) as conn:
        upsert_bars(conn, conid="watch:AAA", symbol="AAA", bar_size="1d",
                    source="yahoo", bars=bars)
        conn.commit()
    at = bars[-1].ts + 86400
    price = 115.0

    def quote(symbol):
        return Quote(symbol=symbol, price=price, at=at, previous_close=closes[-1],
                     currency="USD", name=None)

    monkeypatch.setattr(web, "fetch_quote", quote)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
        for price in (115.0, 96.0):
            _, reply = _get(base, "/api/quotes")
            assert reply["quotes"]["AAA"]["bx_daily"] == bxtrender_short([price, *reversed(closes)])
        at = bars[-1].ts
        _, reply = _get(base, "/api/quotes")
        assert "bx_daily" not in reply["quotes"]["AAA"]
    with open_journal(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM price_bars").fetchone()[0] == len(bars)


def _rank(symbol: str, rank: float = 50.0):
    from optjournal.tasty import IvRank  # noqa: PLC0415 - local helper

    return IvRank(symbol=symbol, rank=rank, iv_index=40.0, as_of=1796914123)


def test_an_iv_rank_is_kept_a_quarter_hour_and_a_failure_is_asked_again(
        tmp_path, monkeypatch):
    """Every five-minute refresh asked for figures that move with the session.
    One request covers every symbol due, an answer is kept a quarter of an hour
    ("no rank" included), and a failed request is asked again on the next
    refresh, for the symbols it left unanswered only."""
    from optjournal.tasty import TastyError  # noqa: PLC0415

    asked: list[list[str]] = []
    down = [True]

    def ranks(symbols, **_):
        asked.append(sorted(symbols))
        if down[0]:
            raise TastyError("market-metrics: HTTP 500")
        return {"AMD": _rank("AMD")}

    _offline_quotes(monkeypatch)
    monkeypatch.setattr(web.tasty, "fetch_ranks", ranks)
    db = _watching(tmp_path, "AMD", "NONE")
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
        _, first = _get(base, "/api/quotes")
        assert (first["ranks"], first["ranks_failed"], first["unranked"]) == (
            {}, ["AMD", "NONE"], [])
        down[0] = False
        _, second = _get(base, "/api/quotes")
        _, third = _get(base, "/api/quotes")
        assert asked == [["AMD", "NONE"], ["AMD", "NONE"]], "an answer was asked again"
        for reply in (second, third):
            assert reply["ranks"]["AMD"] == {
                "rank": 50.0, "iv_index": 40.0, "band": "upper", "as_of": 1796914123}
            assert (reply["unranked"], reply["ranks_failed"], reply["ranks_setup"]) == (
                ["NONE"], [], None)
        monkeypatch.setattr(web, "IV_RANK_MAX_AGE_S", 0)
        _get(base, "/api/quotes")
    assert len(asked) == 3, "a rank past its age is asked again"


def test_a_failed_refresh_keeps_the_ranks_already_in_hand(tmp_path, monkeypatch):
    """A symbol added between two refreshes is asked for alone. When that request
    fails, the symbols answered earlier still carry their ranks."""
    from optjournal.tasty import TastyError  # noqa: PLC0415

    def ranks(symbols, **_):
        if "NEW" in symbols:
            raise TastyError("market-metrics: HTTP 500")
        return {"AMD": _rank("AMD", 12.5)}

    _offline_quotes(monkeypatch)
    monkeypatch.setattr(web.tasty, "fetch_ranks", ranks)
    db = _watching(tmp_path, "AMD")
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
        _get(base, "/api/quotes")
        with open_journal(db) as conn:
            conn.execute("INSERT INTO watchlist (symbol, added_at) VALUES ('NEW', 'x')")
            conn.commit()
        _, reply = _get(base, "/api/quotes")
    assert (reply["ranks"]["AMD"]["rank"], reply["ranks"]["AMD"]["band"]) == (12.5, "lower")
    assert reply["ranks_failed"] == ["NEW"]


@pytest.mark.parametrize("problem", ["CredentialsMissing", "CredentialsRefused"])
def test_ranks_that_wait_on_credentials_say_so_and_are_not_failures(
        tmp_path, monkeypatch, problem):
    """With no tastytrade credentials saved, or a pair tastytrade refuses, no
    retry brings a rank back. The reply carries the sentence that says what to do
    in Settings, and lists nothing as failed, which the page words as "press
    Refresh to try again"."""
    from optjournal import tasty  # noqa: PLC0415

    def ranks(symbols, **_):
        raise getattr(tasty, problem)("save the pair in Settings")

    _offline_quotes(monkeypatch)
    monkeypatch.setattr(web.tasty, "fetch_ranks", ranks)
    db = _watching(tmp_path, "AMD")
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
        status, reply = _get(base, "/api/quotes")
    assert status == 200
    assert (reply["ranks"], reply["unranked"], reply["ranks_failed"]) == ({}, [], [])
    assert reply["ranks_setup"] == "save the pair in Settings"


def _stale_earnings_row(db: Path) -> None:
    """One watched symbol with a fetched date whose check is days old."""
    with open_journal(db) as conn:
        conn.execute(
            "INSERT INTO watchlist (symbol, added_at, earnings_next,"
            " earnings_confirmed, earnings_timing, earnings_checked_at)"
            " VALUES ('AMD', '2026-01-01', '2026-10-28', 1, 'after close',"
            " '2026-01-01T00:00:00+00:00')")
        conn.commit()


def _offline_quotes(monkeypatch) -> None:
    """The quote and IV-rank halves of /api/quotes, failing without the network."""
    from optjournal.marketdata import BarFetchError  # noqa: PLC0415
    from optjournal.tasty import TastyError  # noqa: PLC0415 - local helper

    def no_quote(symbol, **_):
        raise BarFetchError("no network in tests")

    def no_ranks(symbols, **_):
        raise TastyError("no network in tests")

    monkeypatch.setattr(web, "fetch_quote", no_quote)
    monkeypatch.setattr(web.tasty, "fetch_ranks", no_ranks)


def test_a_nasdaq_error_reply_keeps_the_stored_earnings_date(tmp_path, monkeypatch):
    """L8: a throttled Nasdaq reply (HTTP 200, `rCode` 429, no data) used to parse
    as "no earnings" and wipe the stored date for a day. It is a failure now, so
    the date on screen stays."""
    from optjournal import earnings  # noqa: PLC0415 - local to this test

    db = tmp_path / "j.db"
    _stale_earnings_row(db)
    _offline_quotes(monkeypatch)
    monkeypatch.setattr(earnings, "fetch_earnings", lambda symbol, **_: (
        earnings.parse_earnings({"data": None, "status": {"rCode": 429}})))
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        status, _ = _get(base, "/api/quotes")
    assert status == 200
    with open_journal(db) as conn:
        row = conn.execute(
            "SELECT earnings_next, earnings_confirmed, earnings_timing"
            " FROM watchlist WHERE symbol = 'AMD'").fetchone()
    assert tuple(row) == ("2026-10-28", 1, "after close")


def test_the_earnings_refresh_holds_no_write_lock_while_it_asks_nasdaq(tmp_path, monkeypatch):
    """L25: each fetch can take up to 15 s, and the refresh used to UPDATE after
    the first symbol and commit after the last, so every later fetch ran inside
    an open write transaction and a watchlist save meanwhile got 503. Probed
    from inside the fetch: another connection must be able to start a write."""
    import threading  # noqa: PLC0415 - local to this test

    from optjournal import earnings  # noqa: PLC0415 - local to this test

    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        for symbol in ("AAA", "BBB", "CCC"):
            conn.execute("INSERT INTO watchlist (symbol, added_at)"
                         " VALUES (?, '2026-01-01')", (symbol,))
        conn.commit()
    blocked: list[str] = []
    # One probe at a time: the fetches run side by side, and a probe holding the
    # write lock for its own check made a sibling's report "locked" with nothing
    # else holding the journal. CI caught it as ['AAA'].
    one_at_a_time = threading.Lock()

    def fetch(symbol, **_):
        with one_at_a_time:
            probe = sqlite3.connect(db, timeout=0)
            try:
                probe.execute("BEGIN IMMEDIATE")
                probe.rollback()
            except sqlite3.OperationalError:
                blocked.append(symbol)
            finally:
                probe.close()
        if symbol == "BBB":
            raise earnings.EarningsFetchError("BBB earnings: URLError")
        return earnings.Earnings(day="2026-10-28", confirmed=True, timing=None)

    monkeypatch.setattr(earnings, "fetch_earnings", fetch)
    with open_journal(db) as conn:
        asked = web._refresh_earnings(conn, ["AAA", "BBB", "CCC"])
        rows = {r["symbol"]: (r["earnings_next"], bool(r["earnings_checked_at"]))
                for r in conn.execute("SELECT * FROM watchlist")}
    assert blocked == [], f"a fetch ran while the journal was write-locked: {blocked}"
    assert asked == 3
    assert rows == {"AAA": ("2026-10-28", True), "BBB": (None, True),
                    "CCC": ("2026-10-28", True)}


def test_the_earnings_refresh_asks_nasdaq_for_its_symbols_side_by_side(tmp_path, monkeypatch):
    """Nasdaq takes 2 to 3 s a symbol, 15 s when it hangs, and the quotes wait on
    these dates: a pool's width of symbols is in flight at once, with the same
    answers and the same failures as one after another."""
    import threading

    from optjournal import earnings

    symbols = [f"S{n}" for n in range(web.QUOTE_WORKERS)]
    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        for symbol in symbols:
            conn.execute("INSERT INTO watchlist (symbol, added_at, earnings_next)"
                         " VALUES (?, '2026-01-01', '2026-01-15')", (symbol,))
        conn.commit()
    together = threading.Barrier(len(symbols), timeout=2)
    alone: list[str] = []

    def fetch(symbol, **_):
        try:
            together.wait()
        except threading.BrokenBarrierError:
            alone.append(symbol)
        if symbol in ("S2", "S5"):
            raise earnings.EarningsFetchError(f"{symbol} earnings: URLError")
        return earnings.Earnings(day="2026-10-28", confirmed=True, timing=None)

    monkeypatch.setattr(earnings, "fetch_earnings", fetch)
    with open_journal(db) as conn:
        asked = web._refresh_earnings(conn, symbols)
        rows = {r["symbol"]: (r["earnings_next"], bool(r["earnings_checked_at"]))
                for r in conn.execute("SELECT * FROM watchlist")}
    assert alone == [], "the symbols were asked one after another"
    assert asked == len(symbols)
    assert rows == {s: ("2026-01-15" if s in ("S2", "S5") else "2026-10-28", True)
                    for s in symbols}


def _earnings_rows(db: Path) -> dict[str, tuple]:
    with open_journal(db) as conn:
        return {r["symbol"]: (r["earnings_next"], r["earnings_confirmed"],
                              r["earnings_timing"], r["earnings_feed"])
                for r in conn.execute("SELECT * FROM watchlist")}


def test_tastytrade_fills_in_the_earnings_dates_nasdaq_does_not_have(
        tmp_path, monkeypatch):
    """Nasdaq is asked first, since it says whether a date is announced or
    estimated. The symbols it has no date for, and the one it could not be asked
    about, go to tastytrade in ONE request. tastytrade lists the next report or
    the most recent one, so a date already past is no answer; one with a release
    time is taken as announced and one without as an estimate. Each row records
    which feed answered."""
    from datetime import UTC, datetime, timedelta  # noqa: PLC0415 - local to this test

    from optjournal import earnings, tasty  # noqa: PLC0415

    today = datetime.now(UTC).date()
    ahead = (today + timedelta(days=30)).isoformat()
    gone = (today - timedelta(days=30)).isoformat()
    symbols = ["DOWN", "FIRM", "FUND", "GONE", "LOOSE", "NASDAQ"]
    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        for symbol in symbols:
            conn.execute("INSERT INTO watchlist (symbol, added_at, earnings_next,"
                         " earnings_confirmed) VALUES (?, '2026-01-01', '2098-01-01', 1)",
                         (symbol,))
        conn.commit()
    asked_tasty: list[list[str]] = []

    def nasdaq(symbol, **_):
        if symbol == "DOWN":
            raise earnings.EarningsFetchError("DOWN earnings: URLError")
        return earnings.Earnings(day="2099-01-15", confirmed=False, timing=None) \
            if symbol == "NASDAQ" else None

    def theirs(symbols, **_):
        asked_tasty.append(sorted(symbols))
        return {
            "FIRM": tasty.Earnings(symbol="FIRM", day=ahead, timing="after close"),
            "LOOSE": tasty.Earnings(symbol="LOOSE", day=ahead, timing=None),
            "GONE": tasty.Earnings(symbol="GONE", day=gone, timing="after close"),
        }

    monkeypatch.setattr(earnings, "fetch_earnings", nasdaq)
    monkeypatch.setattr(web.tasty, "fetch_earnings", theirs)
    with open_journal(db) as conn:
        assert web._refresh_earnings(conn, symbols) == len(symbols)
    assert asked_tasty == [["DOWN", "FIRM", "FUND", "GONE", "LOOSE"]], (
        "tastytrade is asked once, and not about a symbol Nasdaq dated")
    assert _earnings_rows(db) == {
        # Neither feed answered: the stored date stays.
        "DOWN": ("2098-01-01", 1, None, None),
        "FIRM": (ahead, 1, "after close", "tastytrade"),
        "FUND": (None, None, None, None),
        "GONE": (None, None, None, None),
        "LOOSE": (ahead, 0, None, "tastytrade"),
        "NASDAQ": ("2099-01-15", 0, None, "nasdaq"),
    }


@pytest.mark.parametrize("problem", ["CredentialsMissing", "CredentialsRefused",
                                     "TastyError"])
def test_without_tastytrade_every_earnings_date_is_nasdaqs_as_before(
        tmp_path, monkeypatch, problem):
    """A reader with no tastytrade account, or tastytrade having a bad minute,
    gets exactly what Nasdaq alone gave: its date where it has one, none where
    it has none."""
    from optjournal import earnings, tasty  # noqa: PLC0415 - local to this test

    def theirs(symbols, **_):
        raise getattr(tasty, problem)("not this time")

    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        for symbol in ("AMD", "SPY"):
            conn.execute("INSERT INTO watchlist (symbol, added_at) VALUES (?, 'x')",
                         (symbol,))
        conn.commit()
    monkeypatch.setattr(web.tasty, "fetch_earnings", theirs)
    monkeypatch.setattr(earnings, "fetch_earnings", lambda symbol, **_: (
        None if symbol == "SPY" else earnings.Earnings(
            day="2099-01-15", confirmed=True, timing="before open")))
    with open_journal(db) as conn:
        web._refresh_earnings(conn, ["AMD", "SPY"])
    assert _earnings_rows(db) == {"AMD": ("2099-01-15", 1, "before open", "nasdaq"),
                                  "SPY": (None, None, None, None)}


def test_an_earnings_date_says_which_feed_it_came_from():
    """The page's own `wearnWhose`: tastytrade's date is not attributed to Zacks,
    and one it lists with no release time says it may be an estimate, since
    tastytrade does not say which kind its date is."""
    out = _node_run([
        _page_stmt("wearnWhose"),
        "const say=(earnings_source,earnings_feed,earnings_timing)=>",
        "  wearnWhose({earnings_source,earnings_feed,earnings_timing});",
        "console.log(JSON.stringify([say('typed',null,null),",
        "  say('confirmed','tastytrade','after close'),say('estimated','tastytrade',null),",
        "  say('confirmed','nasdaq','before open'),say('estimated','nasdaq',null)]));",
    ])
    assert out == [
        "recorded by you",
        "listed by tastytrade, after close",
        "listed by tastytrade with no release time yet, so it may be an estimate",
        "announced, before open (Nasdaq, from Zacks)",
        "estimated by Zacks from past reporting dates, not yet announced",
    ]


def test_each_job_row_says_how_many_requests_one_run_spends():
    """The confirm dialogue reads this, so it must not say "one" for five."""
    from optjournal.web import _with_request_counts

    scheduler = {"jobs": [
        {"job": "sync", "spends_request": True},
        {"job": "market", "spends_request": False},
        {"job": "history", "spends_request": True},
    ]}
    plan = [("20240802", "20250801"), ("20230804", "20240802")]
    counts = {r["job"]: r["requests"] for r in _with_request_counts(scheduler, plan)["jobs"]}
    assert counts == {"sync": 1, "market": 0, "history": 2}


def test_the_update_button_is_refused_where_it_could_not_restart(populated, monkeypatch):
    monkeypatch.delenv("OPTJOURNAL_SUPERVISED", raising=False)
    from optjournal import updates

    monkeypatch.setattr(updates, "latest_release", lambda: updates.Release(
        version="9.9.9", notes="", page_url="", zip_url="https://x/y.zip"))
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, reply = _post(base, "/api/update")
    assert status == 409 and reply["kind"] == "refused"


def test_the_update_button_stages_and_answers_before_restarting(populated, monkeypatch):
    from optjournal import updates

    staged = []
    monkeypatch.setattr(updates, "latest_release", lambda: updates.Release(
        version="9.9.9", notes="", page_url="", zip_url="https://x/y.zip"))
    monkeypatch.setattr(updates, "stage", lambda release: staged.append(release.version))
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, reply = _post(base, "/api/update")
    assert (status, reply["version"], staged) == (202, "9.9.9", ["9.9.9"])


@pytest.mark.parametrize("latest", ["the same", "older"])
def test_the_update_button_never_installs_a_version_that_is_not_newer(
        populated, monkeypatch, latest):
    """A banner left open on a server that had since updated asked again, and the
    server staged, swapped and restarted onto the version it already ran; a
    retracted release would have moved a friend back a version. Refused before
    anything is downloaded."""
    from optjournal import updates

    current = updates.current_version()
    version = current if latest == "the same" else "0.0.1"
    downloads: list[str] = []

    def get(url, *, limit):
        downloads.append(url)
        raise OSError("no network in this test")

    monkeypatch.setattr(updates, "latest_release", lambda: updates.Release(
        version=version, notes="", page_url="", zip_url="https://x/y.zip"))
    monkeypatch.setattr(updates, "cannot_apply", lambda root=None: None)
    monkeypatch.setattr(updates, "_get", get)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, reply = _post(base, "/api/update")
    assert (status, reply["kind"], downloads) == (409, "current", [])
    assert f"already version {current}" in reply["message"]


def test_two_state_loads_look_for_a_previous_download_once(tmp_path, monkeypatch):
    """While the journal is empty, every /api/state walked Downloads, Desktop and
    Documents for a journal a previous download left, every 5 s of a first
    collection, and on macOS each walk of those folders can ask the reader for
    access. Now one walk per server, and what it found is still offered."""
    old = tmp_path / "me" / "Downloads" / "optjournal-old"
    old.mkdir(parents=True)
    (old / "pyproject.toml").write_text('[project]\nname = "optjournal"\n')
    with sqlite3.connect(old / "journal.db") as held:
        held.execute("CREATE TABLE statements (source_file TEXT)")
        held.execute("INSERT INTO statements VALUES ('activity-1.xml')")
    held.close()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path / "me"))
    listed: list[Path] = []
    iterdir = Path.iterdir

    def listing(self):
        if self.name == "Downloads":
            listed.append(self)
        return iterdir(self)

    monkeypatch.setattr(Path, "iterdir", listing)
    with web.serve_ephemeral(db_path=tmp_path / "journal.db", archive_dir=tmp_path / "raw") as base:
        offered = [_get(base, "/api/state")[1]["install"]["previous"] for _ in range(2)]
    assert offered == [[str(old)], [str(old)]]
    assert len(listed) == 1, f"Downloads was listed {len(listed)} times"


def test_importing_a_journal_it_did_not_find_is_refused(populated, monkeypatch, tmp_path):
    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    from optjournal import install

    monkeypatch.setattr(install, "previous_journals", lambda *_a, **_k: [])
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, reply = _post(base, "/api/install/import", {"source": str(tmp_path)})
    assert status == 400 and reply["kind"] == "refused"


#: How a banner POST can fail, as the fetch stand-in the harness answers with.
_BANNER_FAILURES = {
    "refused": "fetch=async()=>({json:async()=>({ok:false,message:'no <b>way</b>'})});",
    "offline": "fetch=async()=>{throw new TypeError('Failed to fetch');};",
    "not json": "fetch=async()=>({json:async()=>{throw new SyntaxError('Unexpected <');}});",
    # Accepted, then the server never came back: awaitRestart gives up and returns.
    "never back": "fetch=async()=>({json:async()=>({ok:true,version:'0.2.0'})});",
}


@pytest.mark.parametrize("failure", sorted(_BANNER_FAILURES))
@pytest.mark.parametrize(("button", "label"), [
    ("updgo", "Update to 0.2.0<img src=x>"), ("impgo", "Use this journal")])
def test_a_banner_button_is_handed_back_after_any_failure(button, label, failure):
    """M29: the Update button stayed disabled on "Updating…" after a network error
    or a reply that was not JSON, and so did Use this journal; only a refusal
    handed it back. L39: that refusal restored the label through `esc` into
    `textContent`, so it read "Update to 0.2.0&lt;img…". Pressed here through the
    page's own `bindAppBanners`, against every way the POST can end short of a
    reload.
    """
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const notes=[];",
        "const btn=(id,text)=>({id,textContent:text,disabled:false,dataset:{source:'/x'},",
        "  cls:new Set(),get classList(){const c=this.cls;",
        "    return {add:k=>c.add(k),remove:k=>c.delete(k)};}});",
        f"const b=btn({json.dumps(button)},{json.dumps(label)});",
        "const $=sel=>sel==='#'+b.id?b:null;",
        "const S={update:{latest:'0.2.0<img src=x>'}};",
        "function note(text,kind){notes.push(kind);}",
        "async function awaitRestart(){}",
        f"let fetch; {_BANNER_FAILURES[failure]}",
        *_page_fns("bannerPost", "bindAppBanners"),
        "bindAppBanners();",
        "await b.onclick();",
        "console.log(JSON.stringify({disabled:b.disabled,busy:b.cls.has('busy'),",
        "  text:b.textContent,notes}));",
    ])
    assert (out["disabled"], out["busy"], out["text"]) == (False, False, label)
    if failure != "never back":
        assert out["notes"] == ["bad"], "the failure was not reported"


def test_an_update_already_installed_takes_its_banner_down():
    """The server answers kind "current" when the newest release is the version it
    runs, which a banner drawn from an older check can still offer. The banner goes,
    and the note says why, rather than offering the same click again."""
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const notes=[]; let drawn=0;",
        "const b={id:'updgo',textContent:'Update to 0.5.1',disabled:false,dataset:{},",
        "  cls:new Set(),get classList(){const c=this.cls;",
        "    return {add:k=>c.add(k),remove:k=>c.delete(k)};}};",
        "const $=sel=>sel==='#updgo'?b:null;",
        "const S={update:{latest:'0.5.1',current:'0.5.1',available:true}};",
        "function note(text,kind){notes.push([kind,text]);}",
        "function draw(){drawn++;}",
        "async function awaitRestart(){throw new Error('no restart is due');}",
        "const fetch=async()=>({json:async()=>({ok:false,kind:'current',",
        "  message:'the newest release is 0.5.1, and this is already version 0.5.1'})});",
        *_page_fns("bannerPost", "bindAppBanners"),
        "bindAppBanners();",
        "await b.onclick();",
        "console.log(JSON.stringify({available:S.update.available,drawn,notes}));",
    ])
    assert out["available"] is False, "the banner still offers an update already in"
    assert out["drawn"] == 1
    assert out["notes"] == [["ok", "the newest release is 0.5.1, and this is "
                                   "already version 0.5.1."]]


@pytest.mark.parametrize(("replies", "reload_on"), [
    # A job running: the old server answers for seconds after it agreed.
    (["0.5.1"] * 5 + [None] * 3 + ["0.5.2"], 8),
    # A restart quicker than one poll: no failure is ever seen.
    (["0.5.1", "0.5.1", "0.5.2"], 3),
    # Restart now and Use this journal keep the version.
    (["0.5.1", None, "0.5.1"], 2),
    # The old server never went: taken as done after twenty seconds.
    (["0.5.1"] * 30, 21),
])
def test_after_a_restart_the_page_reloads_onto_the_new_server(replies, reload_on):
    """The page reloaded on the first reply after three seconds, and while a job
    ran the old server was still answering, so it reloaded onto the old process
    and then went dead under the reader. The page's own `awaitRestart` against a
    stand-in server: each poll gets the next reply, a version or a refused
    connection (None), and the reload must land on the poll named here.
    """
    out = _node_run([
        f"const replies={json.dumps(replies)}; let polls=0, reloaded=null;",
        "const setTimeout=f=>f();",
        "const location={reload(){reloaded=polls-1;}};",
        "function note(){}",
        "async function fetch(){const v=replies[Math.min(polls++,replies.length-1)];",
        "  if(v===null) throw new TypeError('Failed to fetch');",
        "  return {ok:true,json:async()=>({current:v})};}",
        *_page_fns("awaitRestart"),
        "await awaitRestart();",
        "console.log(JSON.stringify({reloaded,polls}));",
    ])
    assert out["reloaded"] == reload_on, out


def test_a_restart_onto_the_same_version_is_seen_by_its_new_process():
    """A server that restarts itself in place can be back between two polls, on
    the version it left, and the page then waited out twenty seconds on a server
    that had already restarted. The poll names the process, so the reload lands
    on the first reply from another one."""
    out = _node_run([
        "const replies=[100,100,100,200,200]; let polls=0, reloaded=null;",
        "const setTimeout=f=>f();",
        "const location={reload(){reloaded=polls-1;}};",
        "function note(){}",
        "async function fetch(){const v=replies[Math.min(polls++,replies.length-1)];",
        "  return {ok:true,json:async()=>({current:'0.5.4',started:v})};}",
        *_page_fns("awaitRestart"),
        "await awaitRestart();",
        "console.log(JSON.stringify({reloaded,polls}));",
    ])
    assert out["reloaded"] == 4, out


@pytest.mark.parametrize("first", ["state", "update"])
def test_a_journal_the_server_cannot_read_still_offers_the_update(first):
    """A release whose migration fails on one friend's journal answers every
    `/api/state` with a 500, and the page showed only "Could not read state": the
    update that would fix it was never drawn, because `checkUpdate` waited for a
    payload and the failed load drew nothing. Both replies land here through the
    page's own `load` and `checkUpdate`, in either order, and the button posts.
    The gear and the edition chip redraw, and a redraw over no payload erased the
    banner for "This tab could not be rendered" (seen in Chromium): it keeps it.
    """
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        _page_const("COLLECT_BANNER"),
        "const S={}; let READ_NOTE=null, LOADED={}; const posted=[];",
        "const body={innerHTML:''}, msg={innerHTML:'',className:''}; let upd=null;",
        "const $=sel=>sel==='#body'?body:sel==='#msg'?msg",
        "  :sel==='#updgo'&&body.innerHTML.includes('id=\"updgo\"')",
        "    ?(upd=upd||{id:'updgo',textContent:'Update to 0.5.2',disabled:false,",
        "      classList:{add(){},remove(){}}}):null;",
        "function note(text){msg.innerHTML=text;}",
        "async function awaitRestart(){} async function keepPlace(f){await f();}",
        "async function fetch(path,opts){",
        "  if(opts&&opts.method==='POST'){posted.push(path);",
        "    return {json:async()=>({ok:false,message:'refused'})};}",
        "  if(path.startsWith('/api/state')) return {ok:false,status:500};",
        "  return {ok:true,json:async()=>({current:'0.5.1',latest:'0.5.2',",
        "    available:true,cannot_apply:null})};}",
        *_page_fns("stateQuery", "load", "checkUpdate", "draw", "bareBanners",
                   "appBanners", "bindAppBanners", "bannerPost"),
        "await (" + ("load" if first == "state" else "checkUpdate") + ")();",
        "await (" + ("checkUpdate" if first == "state" else "load") + ")();",
        "S.showCog=true; draw();",
        "const shown=body.innerHTML.includes('Update to 0.5.2');",
        "await $('#updgo')?.onclick?.();",
        "console.log(JSON.stringify({shown,posted,msg:msg.innerHTML}));",
    ])
    assert out["shown"], "no update banner over a journal the server cannot read"
    assert out["posted"] == ["/api/update"]


def test_a_late_update_banner_leaves_the_focused_field_where_it_was():
    """L38: the update check answers seconds after the page, and the banner it
    draws landed above a journal entry being typed, moving the field 123px under
    the cursor (measured in a browser, and 0px after this fix at 1280 and 375).
    `checkUpdate` measures the focused element before its redraw and scrolls by
    exactly what moved it. Over the source, for the preserveInputs test's reason.
    """
    assert "await keepPlace(draw);" in _fn("checkUpdate")
    fn = _fn("keepPlace")
    before = fn.index("getBoundingClientRect().top")
    assert before < fn.index("await redraw();") < fn.index("window.scrollBy("), (
        "the focused field has to be measured before the redraw and put back after")


def test_the_last_lit_cost_chip_stays_lit():
    """Deselecting the only lit chip sent an empty selection, which the wire spells
    the same as none, so the server answered with its default and the chip came
    straight back, at the cost of a request. The page's own chip handler, out of
    `draw`, against the scope the server reported.
    """
    drawn = _code_only(_fn("draw"))
    handler = re.search(
        r"document\.querySelectorAll\('\.multi button\[data-cost\]'\)\.forEach\(.*?\n    \}\);",
        drawn, re.S)
    assert handler, "the cost chip handler moved"
    out = _node_run([
        "const chips=['OPT','STK'].map(k=>({dataset:{cost:k}})); let loads=0;",
        "const document={querySelectorAll:()=>chips};",
        "const S={cost:null,state:{broker_costs:{scope:{categories:['OPT']}}}};",
        "function load(){loads++;}",
        *_page_fns("costOn"), handler.group(0),
        "chips[0].onclick(); const alone={loads,cost:S.cost};",
        "chips[1].onclick();",
        "console.log(JSON.stringify({alone,added:{loads,cost:S.cost}}));",
    ])
    assert out["alone"] == {"loads": 0, "cost": None}, "the last lit chip went dark"
    assert out["added"] == {"loads": 1, "cost": ["OPT", "STK"]}


def test_a_phone_hides_the_trades_columns_its_rule_names():
    """At 390px the Trades list ran 653px wide inside its scroller, so a row's two
    figures were off screen and an opened card's legs were cut. A phone drops the
    third to fifth columns (measured: the table then fits a 390px screen). The rule
    counts columns, so the header must still put Status, Dates and Held there, or a
    reorder would hide a figure instead.
    """
    head = re.search(r'<table class="tlist"><thead><tr>(.*?)</tr></thead>', _fn("trades"), re.S)
    assert head, "the Trades list header moved"
    names = re.findall(r"<th[^>]*>([^<]+)</th>", head.group(1).replace("\n", " "))
    assert names[2:5] == ["Status", "Dates", "Held"], names
    rules = [(sel.strip(), body) for sel, body in _css_rules()]
    assert any(sel == ".tlist tr>:is(th,td):nth-child(n+3):nth-child(-n+5)"
               and "display:none" in body for sel, body in rules), (
        "the phone rule that hides Status, Dates and Held is gone")


def test_the_app_banners_wrap_on_a_phone():
    """L37: the "What's new" notes are a `<pre>`, which does not wrap, so at 375px
    the page scrolled sideways to 942px. L39: the banner is a flex row, so every
    bare text run was a flex item of its own and the full stop after a found
    journal's path wrapped onto a line by itself.
    """
    rules = [(sel, body.replace(" ", "")) for sel, body in _css_rules()]
    pre = [body for sel, body in rules if re.search(r"\.card\.banner\s+pre\b", sel)]
    assert pre and "white-space:pre-wrap" in pre[0], "the release notes do not wrap"
    path = [body for sel, body in rules if re.search(r"\.card\.banner\s+\.mono\b", sel)]
    assert path and "overflow-wrap:anywhere" in path[0], "a long path cannot wrap"
    assert re.search(r"<span><b>Found your journal</b>.*?</span>\.</span>",
                     _fn("appBanners"), re.S), (
        "the found-journal sentence is not one span, so its full stop is a flex "
        "item that wraps alone")


# --- tastytrade credentials, from the settings page ----------------------------

#: The real read, captured before `conftest._no_tastytrade` replaces it per test.
_READ_TASTY = web.tasty.read_credentials

_TT_SECRET = "sekrit-client-secret"
_TT_REFRESH = "refresh-token-that-never-expires"


@pytest.fixture
def tasty_ring(monkeypatch):
    """`tasty`'s own keyring calls over a dict, and a tastytrade that accepts
    every pair. Returns the dict and the pairs tastytrade was asked about."""
    import getpass  # noqa: PLC0415 - local to the fixture

    held: dict[tuple[str, str], str] = {}

    class Ring:
        @staticmethod
        def get_password(service, account):
            return held.get((service, account))

        @staticmethod
        def set_password(service, account, value):
            held[(service, account)] = value

    asked: list[tuple[str, str]] = []

    def accept(creds, **_):
        asked.append((creds.client_secret, creds.refresh_token))
        return "access", 900.0

    monkeypatch.setattr(web.tasty, "keyring", Ring)
    monkeypatch.setattr(web.tasty, "read_credentials", _READ_TASTY)
    monkeypatch.setattr(web.tasty, "exchange", accept)
    monkeypatch.setattr(getpass, "getuser", lambda: "me")
    return held, asked


def test_saving_tastytrade_credentials_checks_them_then_stores_them(
        tmp_path, tasty_ring, caplog):
    """A pair tastytrade accepts goes to the OS keyring as one entry. Neither
    value comes back in a reply or reaches the log, and the check afterwards
    reports presence only."""
    held, asked = tasty_ring
    with caplog.at_level("DEBUG"), web.serve_ephemeral(
            db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        _, before = _get(base, "/api/settings/tastytrade")
        status, saved = _post(base, "/api/settings/tastytrade", {
            "client_secret": f"  {_TT_SECRET}\n", "refresh_token": _TT_REFRESH})
        _, after = _get(base, "/api/settings/tastytrade")
    assert (before["ok"], before["present"]) == (True, False)
    assert (status, saved["ok"], saved["present"], saved["account"]) == (
        200, True, True, "me")
    assert "tastytrade accepted them" in saved["message"]
    assert (after["ok"], after["present"]) == (True, True)
    assert asked == [(_TT_SECRET, _TT_REFRESH)], "checked as pasted, stripped"
    assert json.loads(held[("tastytrade-oauth", "me")]) == {
        "client_secret": _TT_SECRET, "refresh_token": _TT_REFRESH}
    said = json.dumps([before, saved, after]) + caplog.text
    assert _TT_SECRET not in said and _TT_REFRESH not in said


def test_a_pair_tastytrade_refuses_is_not_stored_over_a_working_one(
        tmp_path, tasty_ring, monkeypatch):
    """A bad paste must not replace credentials that work: the refusal is
    reported and the keyring keeps what it had."""
    held, _asked = tasty_ring
    held[("tastytrade-oauth", "me")] = json.dumps(
        {"client_secret": "working", "refresh_token": "pair"})

    def refuse(creds, **_):
        raise web.tasty.CredentialsRefused("HTTP 400")

    monkeypatch.setattr(web.tasty, "exchange", refuse)
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        status, reply = _post(base, "/api/settings/tastytrade", {
            "client_secret": _TT_SECRET, "refresh_token": _TT_REFRESH})
    assert (status, reply["ok"], reply["present"]) == (400, False, None)
    assert "nothing was stored" in reply["message"]
    assert json.loads(held[("tastytrade-oauth", "me")])["client_secret"] == "working"


def test_a_pair_tastytrade_could_not_be_asked_about_is_stored_unchecked(
        tmp_path, tasty_ring, monkeypatch):
    """Offline, the save still stores, and says the check did not happen, rather
    than refusing a pair it knows nothing against."""
    held, _asked = tasty_ring

    def offline(creds, **_):
        raise web.tasty.TastyError("token: URLError: offline")

    monkeypatch.setattr(web.tasty, "exchange", offline)
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        status, reply = _post(base, "/api/settings/tastytrade", {
            "client_secret": _TT_SECRET, "refresh_token": _TT_REFRESH})
    assert (status, reply["ok"], reply["present"]) == (200, True, True)
    assert "could not be reached" in reply["message"]
    assert ("tastytrade-oauth", "me") in held


@pytest.mark.parametrize(("body", "word"), [
    ({}, "client secret"),
    ({"client_secret": _TT_SECRET}, "refresh token"),
    ({"client_secret": _TT_SECRET, "refresh_token": "two words"}, "refresh token"),
    ({"client_secret": "x" * 2049, "refresh_token": _TT_REFRESH}, "client secret"),
])
def test_a_tastytrade_save_missing_a_value_names_it_and_asks_nobody(
        tmp_path, tasty_ring, body, word):
    held, asked = tasty_ring
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        status, reply = _post(base, "/api/settings/tastytrade", body)
    assert (status, reply["ok"], reply["present"]) == (400, False, None)
    assert word in reply["message"]
    assert (held, asked) == ({}, []), "an unusable pair was checked or stored"


def test_an_unreadable_keyring_is_not_reported_as_no_tastytrade_credentials(
        tmp_path, tasty_ring, monkeypatch):
    """Telling a reader whose pair is stored that it is missing sends them to
    make a new grant. Unreadable is a third answer."""
    def locked(service, account):
        raise RuntimeError("keychain is locked")

    monkeypatch.setattr(web.tasty.keyring, "get_password", locked)
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        status, reply = _get(base, "/api/settings/tastytrade")
    assert (status, reply["ok"], reply["kind"], reply["present"]) == (
        200, False, "keyring", None)


def test_saving_tastytrade_credentials_asks_for_the_ranks_again(
        tmp_path, tasty_ring, monkeypatch):
    """Before the save every symbol was answered "no credentials", and a kept
    "no rank" would have hidden the column for a quarter of an hour after it."""
    asked: list[list[str]] = []

    def ranks(symbols, **_):
        asked.append(list(symbols))
        return {} if len(asked) == 1 else {"AMD": _rank("AMD")}

    _offline_quotes(monkeypatch)
    monkeypatch.setattr(web.tasty, "fetch_ranks", ranks)
    db = _watching(tmp_path, "AMD")
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
        _, first = _get(base, "/api/quotes")
        _post(base, "/api/settings/tastytrade", {
            "client_secret": _TT_SECRET, "refresh_token": _TT_REFRESH})
        _, second = _get(base, "/api/quotes")
    assert (first["unranked"], sorted(second["ranks"])) == (["AMD"], ["AMD"])


def test_another_sites_page_cannot_save_tastytrade_credentials(tmp_path, tasty_ring):
    """The Origin guard sits ahead of every POST route, this one included: a page
    open in another tab must not be able to point the journal at its own grant."""
    import urllib.error  # noqa: PLC0415 - local to this test
    import urllib.request  # noqa: PLC0415

    held, asked = tasty_ring
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        request = urllib.request.Request(
            f"{base}/api/settings/tastytrade", method="POST",
            data=json.dumps({"client_secret": _TT_SECRET,
                             "refresh_token": _TT_REFRESH}).encode(),
            headers={"Content-Type": "application/json",
                     "Origin": "https://evil.example"})
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(request, timeout=10)  # noqa: S310 - loopback
    assert refused.value.code == 403
    assert (held, asked) == ({}, [])


def test_the_tastytrade_fields_are_masked_and_cleared_once_saved():
    """As for the Flex token: password fields that render no value, cleared on
    success only, with the server's own message on a failure."""
    panel = _fn("settingsPanel")
    for field in ("ttsecret", "ttrefresh"):
        tag = panel[panel.index(f'id="{field}"'):]
        tag = tag[:tag.index(">")]
        assert 'type="password"' in tag and 'autocomplete="off"' in tag, field
        assert "value=" not in tag, f"{field} renders a value"
    js = _code_only(_js())
    handler = js[js.index("ttsave.onclick"):js.index("const ttcheck")]
    assert "'/api/settings/tastytrade'" in handler and "method:'POST'" in handler
    assert "tok.message" in handler, "the page invents its own failure message"
    assert handler.index("if(!tok.ok)") < handler.index("el.value=''"), (
        "the fields are cleared before the server has accepted them")


def test_a_missing_rank_says_which_absence_it_is():
    """The page's own `ivrWhy`: a rank waiting on credentials reads the server's
    sentence, which names Settings; a symbol tastytrade has no rank for says
    there is nothing to fix even then; a failed request says to try again."""
    out = _node_run([
        "let S={ivr:null};",
        *_page_fns("ivrWhy"),
        "const why=ivr=>{S.ivr=ivr; return ivrWhy('AMD');};",
        "console.log(JSON.stringify({",
        "  unasked:why(null),",
        "  setup:why({ranks:{},unranked:[],ranks_failed:[],setup:'add them in Settings'}),",
        "  none:why({ranks:{},unranked:['AMD'],ranks_failed:[],setup:'add them'}),",
        "  failed:why({ranks:{},unranked:[],ranks_failed:['AMD'],setup:null}),",
        "}));",
    ])
    assert "Refresh prices" in out["unasked"]
    assert out["setup"] == "add them in Settings"
    assert "tastytrade has no IV rank for AMD" in out["none"]
    assert "failed" in out["failed"] and "try again" in out["failed"]


def test_a_reload_keeps_the_tastytrade_status_already_in_hand():
    """Like the token's: presence is never on `/api/state`, so a reload must not
    put "not checked" back under credentials stored a moment before."""
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const S={state:{settings:{tastytrade:{ok:true,present:true,account:'me'}}},",
        "  month:null,type:null,cost:null,calday:null};",
        "function note(){} function draw(){} function staleServerCheck(){}",
        "const fetch=async()=>({ok:true,status:200,json:async()=>(",
        "  {stats:{},settings:{token:null,tastytrade:null}})});",
        _page_const("SCOPE_KEYS"), "let LOADED={}, READ_NOTE=null;",
        "const $=()=>({innerHTML:'',className:''});",
        *_page_fns("stateQuery", "pinDayMonth", "load"),
        "await load();",
        "console.log(JSON.stringify(S.state.settings.tastytrade));",
    ])
    assert out == {"ok": True, "present": True, "account": "me"}
