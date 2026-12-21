"""Tests for the local web UI: the server, the payload it builds, and the page's
scripts and stylesheet.

A page whose JavaScript reads a key the API never sends renders a blank cell, not
an error, because JavaScript reading a missing property yields `undefined`.
"""

from __future__ import annotations

import json
import logging
import os
import re
import socket
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, get_type_hints

import pytest
from conftest import (
    BEFORE_V0_2_0,
    FLEX_ACCEPTED,
    RAW_DIR,
    ROOT,
    add_run,
    add_statement,
    as_released,
    code_only,
    connect_migrated,
    home_of,
    journal_of,
    js_declared,
    node,
)
from test_css import decls, parse, rules, stats_divisors
from test_keychain import _drain

from optjournal import config, envelope, ibkr, jobs, ledger, scheduler, updates, watchlist, web
from optjournal import state as state_mod
from optjournal.cards import Books
from optjournal.config import (
    HOME_ENV,
    Home,
    Refused,
    default_home,
)
from optjournal.db import SCHEMA_VERSION, connect, migrate, open_journal
from optjournal.feeds import Feeds
from optjournal.history import HistoryReport, Verdict, build_history
from optjournal.locks import LockTimeout
from optjournal.net import FetchError
from optjournal.outcome import Cause, RunStatus
from optjournal.state import ServeConfig, build_state
from optjournal.web import (
    _host_is_self,
    _origin_is_same,
    companion_html,
    page_html,
    serve,
)


@pytest.fixture
def state(populated) -> dict:
    """The payload, with a calendar, a watchlist, a job run and a journal entry stored.

    A fresh journal holds none of these, so each is seeded to put a row of its
    shape in the payload `test_state_is_pure_json` serialises. The events are
    seeded rather than fetched, because no test here touches the network, and
    dated from today so they land inside the week `market_data` derives. The
    watchlist names SPY, which this journal holds options on.
    """
    from optjournal import journal
    from optjournal.clock import MARKET_TZ
    from optjournal.events import parse_events, store_events
    from optjournal.fills import JournalKey, fill_key

    # MARKET_TZ, not UTC. `market_data` anchors its week in market time, so
    # "today" taken in UTC dates an event outside the window between UTC midnight
    # and market midnight.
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
    # A run and a fresh heartbeat, so the sync's row has a run to show and the
    # scheduler reads as running.
    fired = int(datetime.now(UTC).timestamp()) - 3600
    conn.execute("INSERT OR REPLACE INTO job_heartbeat (id, at) VALUES (1, ?)",
                 (int(datetime.now(UTC).timestamp()),))
    conn.execute(
        "INSERT INTO job_runs (job, fired_for, started_at, finished_at, status,"
        " detail) VALUES ('sync', ?, ?, ?, 'ok', '2 new trades')",
        (fired, str(today), str(today)),
    )
    # A journal entry, written under a real fill (`fills.fill_key`) through the
    # module's own writer, as the endpoint files one, so it attaches to a lifecycle
    # card the Trades tab draws.
    target = conn.execute(
        "SELECT trade_id, account_id, COALESCE(underlying_symbol, symbol) AS u,"
        " MIN(trade_date) AS opened FROM trades WHERE ib_order_id IS NOT NULL"
    ).fetchone()
    if target:
        journal.save(conn, JournalKey(target["account_id"], fill_key(target["trade_id"])),
            underlying_symbol=target["u"], opened_on=target["opened"],
            values={"plan_target": "take at 50% of credit",
                    "plan_invalidation": "short strike tested",
                    "followed_target": "yes", "exit_trigger": "target",
                    "lessons": "sized right, closed a week early"},
        )
    conn.commit()
    conn.close()
    return build_state(ServeConfig(Home(populated, RAW_DIR), query_id="7000001"))


def _js() -> str:
    """The shell's script, `static/app.js`, with its imports dropped."""
    return _IMPORT.sub("", (STATIC / "app.js").read_text(encoding="utf-8"))


#: Every ES module import, dropped from the scanned script. `code_only` keeps string
#: literals, which tests assert on, and a quoted path such as `'./replay.js'` would
#: read as a property access on a binding that exists nowhere.
_IMPORT = re.compile(r"^\s*import\s*\{[^}]*\}\s*from\s*['\"][^'\"]+['\"];?", re.M)

STATIC = ROOT / "src" / "optjournal" / "static"


def _views() -> dict[str, str]:
    """The page's scripts by name: `state.js` and each module that imports it, which
    is what lets a module read the page's state and the payload in it. Not the
    Broker Companion's, which reads the theme list there and no payload."""
    views = {}
    for path in sorted(STATIC.glob("*.js")):
        text = path.read_text(encoding="utf-8")
        if path.name == "companion.js":
            continue
        if path.name == "state.js" or re.search(r"""from\s*['"]\./state\.js['"]""", text):
            views[path.name] = text
    return views


def _scopes() -> dict[str, str]:
    """Every file that reads the payload, by name, with its imports dropped: the
    shell and each view module.

    One scope per file, because `w` in one file and `w` in another are two names.
    """
    return {name: _IMPORT.sub("", text) for name, text in _views().items()}


def _all_js() -> str:
    """The shell and every view module, for a rule that holds of all of it."""
    return "\n".join(_scopes().values())


def test_state_is_pure_json(state):
    """No default=str crutch. The payload must serialise on its own, so a
    Decimal or a datetime.date that reaches it fails here."""
    json.dumps(state)


def test_the_page_carries_the_version_of_its_code():
    """The page tells a server of another release by the version written into it,
    so that version must be the one `config` reads for the code it ships with. A
    release that sets pyproject's version and not the page's fails here, rather
    than shipping a page that takes its own server for an old one. Matched in the
    one line `scripts/release` rewrites."""
    found = re.search(r"^const PAGE_VERSION='(.*)';$", _js(), re.M)
    assert found, "the page's version is not on the line scripts/release sets"
    assert found.group(1) == config.current_version()


def test_a_server_says_when_its_code_changed_under_it(populated, tmp_path,
                                                       monkeypatch):
    """The page is re-read per request but the Python is loaded once, so a process
    left running across an update serves the new page against the old payload, with
    no warning. The server compares its code on disk against what it imported,
    and an update rewrites some modules, not every one: a module the update left
    alone, older than the rest, stays as it was. A scratch directory stands in
    for the package, so no real source file is touched."""
    module, untouched = tmp_path / "stats.py", tmp_path / "money.py"
    for each in (module, untouched):
        each.write_text("", encoding="utf-8")
    older = module.stat().st_mtime - 3600
    os.utime(untouched, (older, older))
    # The package on disk has no public stand-in, and touching the real one would
    # be touching this checkout's source.
    monkeypatch.setattr(state_mod, "_PACKAGE", tmp_path)
    monkeypatch.setattr(state_mod, "_CODE_MTIME", state_mod._code_mtime())

    def code_changed() -> object:
        return build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))["code_changed"]

    assert code_changed() is False
    later = module.stat().st_mtime + 60
    os.utime(module, (later, later))
    assert code_changed() is True


#: The restart banner's slot (`#hold`), as a harness stands it in for `renderHold`.
_HOLD = ["const hold={innerHTML:'',className:''}; const $=sel=>sel==='#hold'?hold:null;",
         "let holdDrawn='';"]


#: The previous release's page (0.5.4) checks each payload with this, its own
#: `staleServerCheck`, copied from its release commit with the comments left out.
#: It predates `PAGE_VERSION`, and a tab of it stays open across the update.
_PREVIOUS_PAGE_CHECK = """
const STATE_KEYS_REQUIRED=['journal','restart_needed'];
function staleServerCheck(state){
  const restart='Bitácora was updated while it was running, so the figures on '
    +'this page may be from the old version. Close its window and open '
    +'<b>Start optjournal</b> again.';
  if(state&&state.restart_needed){
    const ins=state.install||{};
    note(restart+(ins.restartable
      ?' <button class="btn" id="restartgo">Restart now</button>':''),'bad');
    const b=ins.restartable&&$('#restartgo');
    if(b) b.onclick=()=>bannerPost(b,'/api/restart',null,'Could not restart: ',
      ()=>'Restarting. The page reloads by itself.');
    return;
  }
  const s=state&&state.stats;
  if(!s){
    note(restart,'bad');
    return;
  }
  if(STATE_KEYS_REQUIRED.every(k=>k in state)) return;
  note(restart,'bad');
}
"""


def test_the_previous_releases_page_says_to_restart_in_front_of_this_server(state):
    """A tab of the previous release's page meets this server's payload once the
    update has restarted it. Drawn without a word, that page holds Sync back as
    "Add your Flex query id in Settings first." and a press it still offers
    answers "nothing is served at /api/sync". So its own check raises its
    restart banner, whose remedy reopens the page, before anything is pressed."""
    out = _node_run([
        "const notes=[]; function note(text,kind){notes.push({text,kind});}",
        "const $=()=>null;",
        _PREVIOUS_PAGE_CHECK,
        f"staleServerCheck({json.dumps(state)});",
        "console.log(JSON.stringify(notes));",
    ])
    assert [n["kind"] for n in out] == ["bad"], out
    assert "Start optjournal" in out[0]["text"]


@pytest.mark.parametrize(("supervised", "system", "restartable", "itself"), [
    (True, "posix", True, False), (True, "nt", True, False),
    (False, "posix", True, True), (False, "nt", False, False),
])
def test_what_restarts_serve_is_the_launcher_or_serve_itself(
        populated, monkeypatch, supervised, system, restartable, itself):
    """The page offers Restart now on `restartable`, so it must be true exactly
    where `/api/restart` restarts rather than refuses: under the launcher, and
    for a `serve` run by hand on POSIX, which starts itself again. Windows cannot
    replace a process under a console, so by hand there nothing would."""
    if supervised:
        monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    else:
        monkeypatch.delenv("OPTJOURNAL_SUPERVISED", raising=False)
    monkeypatch.setattr(config, "REPLACES_ITSELF", system == "posix")
    assert (config.cannot_restart() is None, config.restarts_itself()) == (
        restartable, itself)
    assert (config.cannot_relaunch() is None) is supervised
    install = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))["install"]
    assert (install["restartable"], install["supervised"]) == (restartable, supervised)


@pytest.mark.parametrize("supervised", [True, False])
def test_the_remedy_names_what_started_the_server(populated, monkeypatch, supervised):
    if supervised:
        monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    else:
        monkeypatch.delenv("OPTJOURNAL_SUPERVISED", raising=False)
    remedy = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))["install"]["remedy"]
    assert ("Start optjournal" in remedy) is supervised
    assert ("optjournal serve" in remedy) is not supervised


@pytest.mark.parametrize("supervised", [True, False])
@pytest.mark.parametrize(("asks", "state"), [("stalled", "stalled"),
                                             ("unreadable", "attention")])
def test_a_collection_status_that_asks_for_a_restart_names_this_servers_remedy(
    tmp_path, monkeypatch, supervised, asks, state,
):
    """A scheduler that stopped answering and a keychain that did not answer both
    ask the reader to restart, in the words the install block gives for what
    started this server, so a terminal's `serve` is not told to reopen an app."""
    from optjournal.scheduler import STALLED_AFTER_S

    monkeypatch.setenv("OPTJOURNAL_QUERY_ID", "7000001")
    if supervised:
        monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    else:
        monkeypatch.delenv("OPTJOURNAL_SUPERVISED", raising=False)
    db = tmp_path / "j.db"
    if asks == "stalled":
        ledger.heartbeat(db, now=datetime.now(UTC) - timedelta(seconds=STALLED_AFTER_S + 60))
    else:
        add_run(connect_migrated(db), "sync", status="failed", cause="token_unreadable",
                detail="the keychain did not answer")
    home = Home(db, tmp_path / "raw")
    got = build_state(ServeConfig(home, query_id=None, collector=scheduler.Scheduler(
        ctx=jobs.Context(home), tick_s=3600)))
    assert got["collection"]["state"] == state, got["collection"]
    assert got["install"]["remedy"] in got["collection"]["message"], got["collection"]


def test_month_range_spans_account_life_and_contains_months(state):
    """`month_range` walks first activity to now; `months` is a subset of it.

    The range is what the calendar chevrons and the dropdown walk. It must be
    contiguous and newest-first, or prev/next would jump or reverse.
    """
    rng, months = state["month_range"], state["months"]
    assert set(months) <= set(rng)
    assert rng == sorted(rng, reverse=True)
    for newer, older in zip(rng, rng[1:], strict=False):
        y, m = int(newer[:4]), int(newer[5:7])
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        assert older == f"{y:04d}-{m:02d}", f"gap between {newer} and {older}"


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="the local zone is set through TZ")
def test_today_is_the_markets_date_in_any_readers_zone(populated, monkeypatch, clock):
    """At 00:30 in Dublin on 1 November it is still 31 October in New York, whose
    days the journal is stated in, so the current month is October, and the header
    counts its days to the 31st."""
    clock["t"] = datetime(2026, 11, 1, 0, 30, tzinfo=UTC)
    try:
        with monkeypatch.context() as local:
            local.setenv("TZ", "Europe/Dublin")
            time.tzset()
            shown = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None),
                                month="current")
    finally:
        time.tzset()
    assert (shown["month_range"][0], shown["selected_month"]) == ("2026-10", "2026-10")
    opened = date.fromisoformat(shown["logbook"]["opened"])
    assert shown["logbook"]["day"] == (date(2026, 10, 31) - opened).days + 1


def test_the_browsable_range_survives_a_compact_ibkr_date(conn):
    """A journal whose earliest row is stored compact browses from the right month.

    A Trade Confirmation row can hold `trades.trade_date` as IBKR's compact
    `20250114`. Sliced to seven characters that reads `2025011`, which passes a
    length check and parses as month eleven, so an account whose first fill was in
    January would browse from November. Opening the journal rewrites such a row to
    ISO, and `first_activity` cuts it through `clock.day_of`, which `logbook_data`
    reads too, so the header counts days from the instant the calendar starts at.
    """
    columns = ["broker", "trade_id", "ib_exec_id", "transaction_id", "account_id",
               "trade_date", "asset_category", "symbol", "quantity", "currency",
               "fx_rate_to_base", "raw", "source_file", "first_seen_at", "source_kind"]
    values = ["IBKR", "t1", "e1", "x1", "U1", "20250114", "OPT", "SPY", 1,
              "USD", 1.0, "{}", "f.xml", "2025-01-14T00:00:00Z", ibkr.CONFIRM.source_kind]
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute(
        f"INSERT INTO trades ({','.join(columns)})"
        f" VALUES ({','.join('?' * len(columns))})",
        values,
    )
    migrate(as_released(conn))
    from optjournal.scope import month_range
    from optjournal.stored import first_activity

    assert first_activity(conn) == "2025-01-14"
    months = month_range(conn, date(2026, 10, 21))
    assert months, "a compact earliest date left the account with no months"
    assert months[-1] == "2025-01"


def test_a_fill_free_month_is_an_honest_zero_not_all_time(populated):
    """Selecting an in-range month with no option fills shows zeros, not the
    all-time figures."""
    everything = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))
    empty = [m for m in everything["month_range"] if m not in everything["months"]]
    assert empty, "the fixture has option fills in every month of its range"
    chosen = empty[0]
    st = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None), month=chosen
    )
    assert st["selected_month"] == chosen, "in-range month must be honoured"
    assert st["stats"]["total_trades"] == 0
    assert st["stats"]["net_pnl"]["base"] in (0, 0.0, None)


def test_a_calendar_day_lists_the_fills_booked_on_it(tmp_path):
    """The cells are keyed by IBKR's trade date, the day each fill's money is
    booked on, and the day detail lists the fills booked on its day. Matched on a
    leg's first fill, an evening fill (traded 11 Jun 20:25, booked 12 Jun) shows
    "No leg detail". Matched on the span from a leg's first trade date to its last,
    an order filled over two sessions is listed whole on both days, "2 fills" under
    a cell that counts one. Checked through the payload `/api/state` sends and
    calendar-view.js's own drill-down.
    """
    db = tmp_path / "journal.db"
    conn = connect_migrated(db)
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
    conn.commit()
    conn.close()
    state = build_state(ServeConfig(Home(db, tmp_path), query_id=None),
                        trade_type="equities")
    assert {dy["day"]: dy["trades"] for dy in state["stats"]["days"]} == {
        "2026-06-12": 2, "2026-06-15": 1, "2026-06-16": 1}

    out = _node_run([
        f"import {{setClock}} from '{_static('format.js')}';",
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{calendar}} from '{_static('calendar-view.js')}';",
        "setClock({now:Date.parse('2026-10-15T15:00:00Z')/1000,today:'2026-10-15',zone:'America/New_York'});",
        "Object.assign(S,{type:null,state:{fx:{base:'EUR',quotes:[]},",
        "  month_range:['2026-06'],strategies:" + json.dumps(state["strategies"]) + ",",
        "  stats:" + json.dumps({**state["stats"], "month": "2026-06"}) + "}});",
        "console.log(JSON.stringify(['2026-06-12','2026-06-15','2026-06-16'].map(d=>{",
        "  C.calday=d;return calendar().split('<div class=\"grp\">')[1];})));",
    ])
    overnight, first, second = out
    leg = '<span class="mono" data-symbol>{}</span>'.format
    assert leg("S1") in overnight and "12 Jun · 2 fills" in overnight, overnight
    assert leg("S2") in first and "15 Jun · 1 fill<" in first, first
    assert leg("S2") in second and "16 Jun · 1 fill<" in second, second
    assert leg("S1") not in first + second


def test_a_lifecycle_spans_open_and_close_and_matches_the_dashboard(populated):
    """A contract opened in one month and closed in the next is ONE closed
    lifecycle whose P&L equals the episode accounting the Dashboard uses."""
    conn = connect(populated)
    try:
        report = build_history(conn, asset_category="OPT")
    finally:
        conn.close()
    spanning = [e for e in report.closed
                if e.opened_at and e.closed_at
                and e.opened_at[:7] != e.closed_at[:7]]
    assert spanning, "the fixture has no closed round trip spanning two months"
    st = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))
    candidates = []
    for episode in spanning:
        owners = [
            lifecycle
            for lifecycle in st["lifecycles"]
            if str(episode.conid) in _conids(lifecycle)
        ]
        if len(owners) == 1 and len(_conids(owners[0])) == 1:
            candidates.append((episode, owners[0]))
    assert candidates, "the fixture has no single-contract lifecycle spanning two months"
    ep, lc = candidates[0]
    assert lc["status"] == "closed"
    assert len(lc["events"]) >= 2, "the open and the close are both present"
    assert lc["opened_at"][:10] == ep.opened_at[:10]
    assert lc["closed_at"][:10] == ep.closed_at[:10]
    assert lc["realized_pnl"]["base"] == pytest.approx(ep.realized_pnl.base)
    # Every card keeps the Dashboard's rule, open ones too. Each carries what
    # IBKR booked on its fills, a partial close included, so the cards add up to
    # the all-time Net P&L.
    assert any(x["status"] == "open" and x["realized_pnl"] for x in st["lifecycles"]), (
        "precondition: an open card has booked P&L")
    assert sum(x["realized_pnl"]["base"] for x in st["lifecycles"]
               if x["realized_pnl"]) == pytest.approx(st["stats"]["net_pnl"]["base"])


def test_a_month_outside_the_account_life_falls_back_to_all_time(populated):
    """A hand-edited `#month=1999-01` must not render a calendar of nothing.

    The other half of `test_a_fill_free_month_is_an_honest_zero_not_all_time`. A
    month inside the account's life with no fills is selectable and shows zeros,
    while one outside it heals to all-time.
    """
    state = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None), month="1999-01"
    )
    assert state["selected_month"] is None
    assert state["stats"]["month"] == "ALL"


def test_the_year_scorecard_is_the_selected_months_whole_year(populated):
    """The Dashboard's year scorecard is the selected month's year, and only it.

    It counts every day the month does, so the two agree on the month they share;
    under All time there is no year to score.
    """
    everything = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))
    assert everything["year"] is None
    month = everything["months"][0]
    state = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None), month=month)
    year = state["year"]
    assert year["month"] == month[:4]
    days = [d["day"] for d in year["days"]]
    assert days and all(day.startswith(month[:4]) for day in days)
    assert {d["day"] for d in state["stats"]["days"]} <= set(days)
    assert year["closes"] >= state["stats"]["closes"]


@pytest.mark.parametrize(("trade_type", "written", "built"), [
    (None, False, 1), ("odte", False, 1), ("equities", False, 2),
    (None, True, 2), ("odte", True, 2), ("equities", True, 2),
])
def test_a_request_derives_each_categorys_history_and_cards_once(
    request, populated, trade_type, written, built,
):
    """A payload reads two categories at most: options, and equities under the
    Equities type or once a write-up (`state` seeds one) or a hand link exists,
    because the journal files on the cards of both. One request builds each category's
    history and cards once, and every panel reads that one derivation. Counted
    by code object, so no import binding can hide a call."""
    if written:
        request.getfixturevalue("state")
    import sys
    from collections import Counter

    from optjournal import campaigns, history

    watched = {history.build_history.__code__: "build_history",
               campaigns.link.__code__: "link"}
    calls: Counter[str] = Counter()

    def count(frame, event, _arg):
        if event == "call" and frame.f_code in watched:
            calls[watched[frame.f_code]] += 1

    previous = sys.getprofile()
    sys.setprofile(count)
    try:
        build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None),
                    trade_type=trade_type)
    finally:
        sys.setprofile(previous)
    assert calls == {"build_history": built, "link": built}


def test_page_loads_no_external_resources():
    """Offline by construction, and the CSP header assumes it.

    External means off-origin. Same-origin `/static/` assets are exactly what the
    CSP's `default-src 'self'` permits.
    """
    page = "\n".join([page_html(), *_views().values()])
    assert not re.search(r'(src|href)="https?://', page)
    assert "cdn." not in page
    # Every local reference must be root-relative, so the page cannot depend on
    # which URL it was loaded from.
    for ref in re.findall(r'(?:src|href)="([^"]+)"', page):
        assert ref.startswith("/"), f"{ref} is not a root-relative local path"


def test_the_stylesheet_is_served_and_its_rules_reach_the_page():
    """End to end through a real server, because the Python half cannot see this.

    Every layout assertion, here and in tests/test_css.py, reads `static/app.css`
    off disk. That proves the rules are right and says nothing about whether the
    browser receives them. A missing STATIC_TYPES entry, a typo'd href or a stray
    `<style>` would leave those tests green. Under `nosniff` a wrong or absent
    Content-Type has the browser drop a file rather than sniff it, so every asset
    the page links is fetched and must come back as its own type.
    """
    import urllib.error
    import urllib.request

    linked = re.findall(r'(?:href|src)="(/static/[^"]+)"', page_html())
    assert "/static/app.css" in linked, linked
    types = {".css": "text/css", ".js": "text/javascript", ".svg": "image/svg+xml"}
    demo = default_home().demo
    with web.serve_ephemeral(db_path=demo.journal, archive_dir=demo.archive) as base:
        for ref in linked:
            try:
                with urllib.request.urlopen(f"{base}{ref}", timeout=10) as resp:
                    got = (resp.status, resp.headers["Content-Type"].split(";")[0])
            except urllib.error.HTTPError as exc:
                got = (exc.code, None)
            assert got == (200, types[Path(ref).suffix]), ref
        with urllib.request.urlopen(f"{base}/static/app.css", timeout=10) as resp:
            assert resp.status == 200
            assert resp.headers["Content-Type"].startswith("text/css"), (
                "a wrong Content-Type plus nosniff means the browser drops it"
            )
            body = resp.read().decode()

    assert any(".card" in rule.selectors for rule in parse(body)), (
        "the served file is not the stylesheet")
    assert "<style>" not in page_html(), "a stylesheet was left embedded in the page"


def test_the_companion_window_is_served_as_a_document_of_its_own():
    """`window.open('/companion')` has to answer with markup, not with a 404 JSON.

    The one route the page opens in a SECOND window, so nothing about it is
    exercised by loading the dashboard. A missing branch in `do_GET` would leave
    the 0DTE tab's Broker Companion button opening a window containing a 404's
    JSON, and every other test in this file green.

    Checked over a real server rather than by reading `do_GET`, because the failure
    is the response, its status, its type, and that the body is the companion and
    not the page.
    """
    import urllib.request

    demo = default_home().demo
    with web.serve_ephemeral(db_path=demo.journal, archive_dir=demo.archive) as base:
        with urllib.request.urlopen(f"{base}/companion", timeout=10) as resp:
            assert resp.status == 200
            assert resp.headers["Content-Type"].startswith("text/html")
            body = resp.read().decode()

    assert "Broker Companion" in body
    assert '<script type="module" src="/static/companion.js">' in body
    script = (STATIC / "companion.js").read_text(encoding="utf-8")
    assert "from './zdte.js'" in script, "it must share the calculator's arithmetic"
    # `fetch(` rather than a path, because the prose in this document names
    # /api/state to explain why it does NOT ask for it.
    assert "fetch(" not in body + script, (
        "the companion takes its three numbers from its own hash; a payload fetch "
        "here would put a brokerage account behind a 330px window that needs none"
    )


def test_no_element_carries_two_class_attributes():
    """HTML keeps the first `class` and silently drops the rest.

    An element with `class="v mono ${...}"` that gains a second `class="big"`
    renders its headline figure at the inherited size, with no error and no
    warning. Only a computed-style check in a browser sees it, and one regex is
    cheaper than noticing by eye.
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

    The layout assertions in tests/test_css.py read `static/app.css`, and an
    inline attribute is invisible to them. A computed value that ever needs one
    gets a comment saying why and an allowlist here. None is pre-built, because an
    unused exemption invites use.
    """
    attrs = [a for markup in _dressed() for a in re.findall(r'style="([^"]*)"', markup)]
    assert not attrs, (
        f"styling belongs in static/app.css, where the layout tests can see it: "
        f"{attrs}"
    )


#: Words of visible prose one `.note` or `.sub` may carry.
PROSE_BUDGET = 40


def test_no_caption_carries_more_prose_than_a_reader_will_read():
    """A `.note` or `.sub` the reader sees on every load holds a fact they can see;
    reference, why two counts disagree or how a figure is modelled, goes behind an
    `i` (`infoTip`). Counted on the templates of every file that writes the page's
    markup, so it holds for data the demo cannot produce and for prose drawn only
    behind a control. Conditional notices, an empty state or a warning, sit under
    the cap legitimately; the paragraphs sit over it.
    """
    code = _shipped_code()
    over = []
    for found in re.finditer(r'class="(?:note|sub)[^"]*">(.*?)</div>', code, flags=re.S):
        body = found.group(1)
        # An `i`'s contents are not visible prose, which is the whole point of it.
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


def test_the_csp_allows_nothing_inline_and_nothing_needs_it():
    """`'unsafe-inline'` would be the whole policy's weak point: an injected broker
    string reaching a `style="..."` or an inline script. Nothing here needs it. Both
    documents import their code from /static/ and carry no script of their own,
    `test_styling_lives_in_the_stylesheet_not_in_the_markup` above forbids
    `style="..."`, and the regex below finds no `.style.x =` in the page's code. This
    test and that one hold the property jointly, over the policy every response
    carries (`test_no_response_of_this_server_can_be_framed_or_cached`).
    """
    for document in (page_html(), companion_html()):
        assert not re.search(r"<script(?![^>]*\ssrc=)[^>]*>", document), (
            "a document carries a script of its own, which the CSP refuses to run")

    # What makes the strict style-src safe, checked directly rather than assumed.
    js = code_only(_all_js())
    styled = re.findall(r"\.style\.[A-Za-z]", js)
    assert not styled, (
        f"the page sets styles from JavaScript ({sorted(set(styled))}), which the "
        f"strict style-src now blocks. Move it to a class, or the policy has to "
        f"loosen again."
    )


# --------------------------------------------------------------------------
# The class contract: the page and the stylesheet name the same things.
#
# A class and its rules live in two files, so a rule can outlive its element, or
# an element ask for a rule that does not exist, with the whole suite green. Both
# directions are strict, and neither has an allowlist because neither needs one.
# --------------------------------------------------------------------------


def _css_classes() -> set[str]:
    """Every class named by a selector in the stylesheet, comments stripped.

    Comments matter, because app.css explains its own layout decisions and prose
    about `.stats` would otherwise read as a definition of it. Selectors only,
    because a declaration value such as `url(/static/fonts/Geist-Variable.woff2)`
    would otherwise define a class `.woff2`.
    """
    return {name for rule in rules() for one in rule.selectors
            for name in re.findall(r"\.([A-Za-z][A-Za-z0-9_-]*)", one)}


def _shipped_code() -> str:
    """Every file the browser loads to draw the page or the companion, without its
    comments: both documents and every module."""
    return "\n".join([
        *(re.sub(r"<!--.*?-->", "", path.read_text(encoding="utf-8"), flags=re.S)
          for path in (STATIC.parent / "page.html", STATIC.parent / "companion.html")),
        *(code_only(path.read_text(encoding="utf-8")) for path in sorted(STATIC.glob("*.js")))])


def test_the_page_keeps_nothing_in_browser_storage():
    """Every preference lives in the URL or the journal's settings file: a setting the
    URL cannot express disagrees with a shared link, and browser storage outlives the
    journal it was about."""
    code = _shipped_code()
    assert [name for name in ("localStorage", "sessionStorage", "document.cookie", "indexedDB")
            if name in code] == []


def test_no_module_reads_the_browsers_date():
    """A date or an age on the page is judged by the server's clock (`setClock`), so a
    frozen server, a demo or a test, draws one day everywhere, whatever the browser's
    clock says."""
    assert "new Date()" not in _shipped_code()


def _dressed() -> list[str]:
    """Every document `app.css` styles, with the modules that write the page's
    markup: the view modules, format.js's info tip and stat card, and chart.js's
    legend key.

    Two documents, the page and the Broker Companion window it opens. The
    companion reuses the calculator's own classes, so a contract over the page
    alone would report a rule as dead when only the companion uses it.
    """
    return [page_html(), *_views().values(),
            *((STATIC / name).read_text(encoding="utf-8") for name in ("format.js", "chart.js")),
            companion_html(), (STATIC / "companion.js").read_text(encoding="utf-8")]


def _literal_page_classes() -> set[str]:
    """Class tokens the documents state outright, with `${...}` blanked out.

    Blanked rather than parsed, because an interpolation is a JS expression whose value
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
    """A class with no rules is a silent no-op.

    It is also what makes a rename safe. Change a selector in app.css and this
    names every element still asking for the old one.
    """
    orphans = sorted(_literal_page_classes() - _css_classes())
    assert not orphans, (
        f"the page asks for these classes and static/app.css defines none of them, "
        f"so they style nothing: {orphans}"
    )


def test_every_rule_in_the_stylesheet_is_reachable_from_the_page():
    """The other direction, so deleting an element cannot leave rules behind.

    A dead rule is what a reader trusts when deciding what a class does, and it
    hides that the element is gone.

    Reachability, not literal use, because some classes are assembled in JS
    (`'sm '+cls(x)`, `classList.add('busy')`, `${shown?' open':''}`). A
    whole-word match anywhere in the page is the weakest rule that admits those.
    It proves the name is written somewhere, not that the code path runs. The
    word boundaries matter, because without them `.g`, `.lo` and `.hi` match
    inside `logo` and `hidden`.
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


def test_serve_binds_the_loopback_address_alone(tmp_path, monkeypatch):
    """The page has no auth and exposes an entire account, so `serve` takes no
    address to bind: it binds `envelope.HOST`, a loopback address, and nothing
    else."""
    import ipaddress
    import signal

    bound = []

    def _bind(address, _handler):
        bound.append(address)
        raise OSError("stopped before listening")

    monkeypatch.setattr(signal, "signal", lambda *_a: None)
    monkeypatch.setattr(web, "_Server", _bind)
    with pytest.raises(web.BindFailed):
        serve(db_path=tmp_path / "x.db", archive_dir=tmp_path, query_id=None, port=0,
              scheduler=True)
    assert bound == [(envelope.HOST, 0)]
    assert ipaddress.ip_address(envelope.HOST).is_loopback


# --- cross-origin writes --------------------------------------------------


@pytest.mark.parametrize("origin", [
    "https://evil.example",
    "http://evil.example:8765",
    # A prefix comparison would pass this. The hostname is `127.0.0.1.evil.com`,
    # which resolves to whatever that domain's owner wants.
    "http://127.0.0.1.evil.com",
    "http://localhost.evil.com",
    "null",                       # a sandboxed iframe or a file:// page
    # The port. A guard comparing only the hostname passes these.
    "http://127.0.0.1:8799",
    "http://localhost:8799",
    "http://127.0.0.1",           # port 80: a different origin from 8765
    # Other loopback addresses on the same port. This server binds IPv4
    # 127.0.0.1, so a page from `[::1]:8765` or `127.0.0.2:8765` is served by a
    # different process that bound the same port number there.
    "http://[::1]:8765",
    "http://127.0.0.2:8765",
    "https://127.0.0.1:8765",     # this server speaks http only
])
def test_a_cross_origin_post_is_refused(origin):
    """Binding loopback stops the network, not your own browser.

    The journal has no authentication, and its sync POST spends an IBKR request
    against a lockout budget, so any page open in a tab could push you toward a
    lockout while the journal runs.

    The port cases matter most. A guard that checks only that the origin's
    hostname is loopback sounds right and is not, because a page served on
    `http://127.0.0.1:8799` could then POST to the journal on another port.
    Anything able to serve one file locally (a dev server, `python -m http.server`
    in a downloads folder, another tool's UI) could spend the request budget. Two
    ports are two origins, as the browser's own same-origin rule says.

    Parametrised over every shape a plausible but wrong implementation would
    accept. `127.0.0.1.evil.com` defeats a prefix test, and `127.0.0.1:8799`
    defeats a hostname-only test.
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

    A guard that refuses the page's own POSTs breaks the Sync button, a security
    fix that removes a feature and teaches you to disable it. A same-origin
    `fetch(..., {method:'POST'})` sends `Origin: http://127.0.0.1:<port>` and
    `Sec-Fetch-Site: same-origin`, so a missing Origin means the caller is not a
    browser at all.
    """
    assert _origin_is_same(origin, host="127.0.0.1", port=8765)


# --- the Host header (DNS rebinding) ----------------------------------------
#
# The Host and Origin rules are read as tables of the shapes a wrong rule
# accepts; every route's use of them is checked end to end.


@pytest.mark.parametrize("host", [
    "127.0.0.1:8765", "localhost:8765", "LOCALHOST:8765",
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
    "[::1]:8765",                 # IPv6 loopback: the listener is IPv4 (`_Server`)
    "evil@127.0.0.1:8765",
    "",
    None,
])
def test_a_request_naming_another_host_is_refused(host):
    """A rebinding page is same-origin to the browser, so only the Host shows it is
    not this server. Without this check a plain GET of /api/state reads the whole
    account."""
    assert not _host_is_self(host, host="127.0.0.1", port=8765)


def _raw(base: str, request: bytes) -> tuple[int, dict]:
    """Send one hand-written request, so the Host header is ours to choose."""
    import urllib.parse

    parts = urllib.parse.urlsplit(base)
    with socket.create_connection((parts.hostname, parts.port), timeout=10) as sock:
        sock.sendall(request)
        data = b""
        while chunk := sock.recv(65536):
            data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    return int(head.split()[1]), json.loads(body)


def test_a_rebinding_page_can_neither_read_nor_write(tmp_path):
    """End to end. The Host is checked before any route, GET or POST."""
    db = tmp_path / "j.db"
    before = web.prefs.read(Home(db, tmp_path)).stored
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
    assert web.prefs.read(Home(db, tmp_path)).stored == before, "a refused POST was stored"


def _request(verb: str, path: str, host: str, **headers: str) -> bytes:
    """One hand-written request, with the `Host` and headers of our choosing."""
    lines = [f"{verb} {path} HTTP/1.1", f"Host: {host}", "Connection: close",
             "Content-Length: 0", *(f"{name}: {value}" for name, value in headers.items())]
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


def test_the_host_refusal_names_the_addresses_this_server_answers_to(tmp_path):
    """The refusal tells the reader which addresses to use instead, so each one it
    names is one this server answers to, on the port it names."""
    import urllib.parse

    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        port = urllib.parse.urlsplit(base).port
        status, refused = _raw(base, _request("GET", envelope.PROBE_PATH, "attacker.example"))
        named = re.search(rf"port {port} \(([^)]*)\)", refused["message"])
        assert (status, bool(named)) == (403, True), refused
        names = named.group(1).split(" or ")
        served = [_raw(base, _request("GET", envelope.PROBE_PATH, f"{name}:{port}"))[0]
                  for name in names]
    assert (names, served) == (["127.0.0.1", "localhost"], [200, 200])


@pytest.mark.parametrize(("verb", "path"), [
    *(("GET", path) for path in sorted(web.GET_ROUTES)),
    *(("POST", path) for path in sorted(web.POST_ROUTES)),
])
def test_every_route_refuses_another_sites_page_and_another_host(tmp_path, verb, path):
    """The guards run before a route is looked up, so a route is guarded the moment
    it is in a table, rather than when someone remembers. Another site's page,
    by its `Origin` or by the `Sec-Fetch-Site` the browser stamps, may neither
    read nor write, since several reads spend requests or wake the keyring; a
    `Host` naming another server is DNS rebinding; and a path that only starts
    with a route is no route, because a prefix match is where an unguarded
    route hides."""
    import urllib.parse

    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        here = f"127.0.0.1:{urllib.parse.urlsplit(base).port}"
        answers = [
            _raw(base, _request(verb, path, here, Origin="https://evil.example")),
            _raw(base, _request(verb, path, here, **{"Sec-Fetch-Site": "cross-site"})),
            _raw(base, _request(verb, path, here.replace("127.0.0.1", "attacker.example"))),
            _raw(base, _request(verb, f"{path}/sync", here)),
        ]
    assert [(status, reply["kind"]) for status, reply in answers] == [
        (403, "origin"), (403, "origin"), (403, "host"), (404, "missing")]


def _post(base: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    """A POST through a real server, so the routing and guard are exercised."""
    import urllib.error
    import urllib.request

    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        f"{base}{path}", method="POST", data=data,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


@pytest.mark.parametrize(("body", "kind"), [
    ({"action": "add", "symbol": "../etc/passwd"}, "symbol"),
    ({"action": "add", "symbol": ""}, "symbol"),
    ({"action": "add", "symbol": "A" * 25}, "symbol"),
    ({"action": "add", "symbol": "SPY DROP TABLE"}, "symbol"),
    ({"symbol": "SPY", "action": "drop"}, "action"),
    ({}, "symbol"),
    # The typed earnings date, refused by its own `kind` so the page can point at
    # the field rather than at the row. A format check only, because this journal
    # cannot know whether a company reports that day. Both halves of the format are
    # checked. The spelling, because `date.fromisoformat` accepts `20260827` and
    # `2026-W35-1` on Python 3.11 and later, and a column with two spellings of one
    # date cannot be sorted. The calendar, because a countdown to 2026-13-45 would
    # be arithmetic over a day that does not exist.
    ({"action": "add", "symbol": "SPY", "earnings_on": "27/08/2026"}, "date"),
    ({"action": "add", "symbol": "SPY", "earnings_on": "2026-13-45"}, "date"),
    ({"action": "add", "symbol": "SPY", "earnings_on": "20260827"}, "date"),
    ({"action": "add", "symbol": "SPY", "earnings_on": "next thursday"}, "date"),
    # A price alert is a level above zero, or empty to clear it.
    ({"action": "add", "symbol": "SPY", "alert_above": "abc"}, "alert"),
    ({"action": "add", "symbol": "SPY", "alert_below": "-5"}, "alert"),
    ({"action": "add", "symbol": "SPY", "alert_above": "0"}, "alert"),
    ({"action": "add", "symbol": "SPY", "alert_above": "nan"}, "alert"),
    ({"action": "add", "symbol": "SPY", "alert_above": "inf"}, "alert"),
    # A body is checked whole, whatever its action.
    ({"symbol": "SPY", "action": "remove", "alert_above": "abc"}, "alert"),
])
def test_the_watchlist_endpoint_refuses_a_bad_request(populated, body, kind):
    """A user-input table reached over HTTP, so the input is not trusted.

    `watchlist` is written from typed input in a browser rather than from a broker
    statement. The pattern accepts letters, digits, dot and dash, which is enough
    for BRK.B and a foreign listing, and not enough for a path, a space-separated
    injection or a quote.

    Deliberately NOT validated against a ticker universe, because this journal has
    no such list and inventing one would reject a legitimate listing. A symbol that
    does not exist stores a row with no bars, which the tab renders as a dash.
    """
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, payload = _post(base, "/api/watchlist", body)
    assert status == 400
    assert payload["kind"] == kind
    assert payload["ok"] is False


def test_the_watchlist_endpoint_round_trips_a_symbol(populated):
    """Add, re-add, remove, remove again, through the real server.

    One test, because they are one behaviour and the sequence is what matters.
    Re-adding must not blank a note, as `optjournal watch` does not, and removing
    what is absent must report `changed: 0` rather than claiming a removal, so the
    page can say "was not on the list" instead of "stopped watching" something it
    never watched.
    """
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        # Lower case in, upper case stored: the page shows what the DB holds.
        status, added = _post(base, "/api/watchlist",
                              {"action": "add", "symbol": "amd", "note": "a note"})
        assert (status, added["symbol"], added["action"]) == (200, "AMD", "add")

        _, again = _post(base, "/api/watchlist", {"action": "add", "symbol": "AMD"})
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


@pytest.mark.parametrize("body", [
    {"symbol": "AMD", "actoin": "remove"},
    {"symbol": "AMD", "notes": "a note under a name no field has"},
], ids=["misspelled-action", "misspelled-field"])
def test_the_watchlist_endpoint_refuses_a_key_it_does_not_read(populated, tmp_path, body):
    """A key the endpoint does not read was left out and the write answered `ok`:
    a misspelled `action` added the symbol it meant to remove, and a misspelled
    field stored nothing the page then said it saved. Refused whole, as
    `/api/journal` refuses a field it does not declare."""
    with web.serve_ephemeral(db_path=populated, archive_dir=tmp_path) as base:
        status, reply = _post(base, "/api/watchlist", body)
    conn = connect(populated)
    watched = conn.execute("SELECT symbol FROM watchlist WHERE symbol = 'AMD'").fetchall()
    conn.close()
    assert (status, reply["ok"], reply["kind"]) == (400, False, "malformed"), reply
    assert watched == [], "a refused write stored a row"


@pytest.mark.parametrize("action", [None, ""], ids=["absent", "empty"])
def test_a_watchlist_write_that_names_no_action_is_refused(populated, tmp_path, action):
    """A body with no `action` was read as an add, so a caller that left it out
    stored a row it never asked for. Every write names `add` or `remove`, as the
    page sends them, and one naming neither is refused whole."""
    body = {"symbol": "AMD", "note": "x"} | ({} if action is None else {"action": action})
    with web.serve_ephemeral(db_path=populated, archive_dir=tmp_path) as base:
        status, reply = _post(base, "/api/watchlist", body)
    conn = connect(populated)
    watched = conn.execute("SELECT symbol FROM watchlist WHERE symbol = 'AMD'").fetchall()
    conn.close()
    assert (status, reply["ok"], reply["kind"]) == (400, False, "action"), reply
    assert "`add` or `remove`" in reply["message"], reply
    assert watched == [], "a refused write stored a row"


def test_the_state_route_refuses_a_query_key_it_does_not_read(populated, tmp_path):
    """A misspelled key was left out and the payload served for the default scope
    with 200, so a caller read every month's figures as the month it asked for."""
    with web.serve_ephemeral(db_path=populated, archive_dir=tmp_path) as base:
        status, reply = _get(base, "/api/state?mnth=2026-01")
        asked = _get(base, "/api/state?month=current&type=odte&cost=OPT&cost=CASH")[0]
    assert (status, reply.get("ok"), reply.get("kind")) == (400, False, "malformed"), status
    assert "mnth" in reply["message"], reply
    assert asked == 200, "a query of the keys the page sends was refused"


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
    """Key-present semantics, in the sequence that makes them necessary.

    Three requests that all look like "add AMD" and mean three different things:

    * `note` and `earnings_on` PRESENT, so both are written.
    * both ABSENT (the add form's own body), so both are left alone. A bare re-add
      keys off presence rather than emptiness, which is why the request shape
      decides.
    * `note` present and EMPTY, so it is written as NULL: a note set can be cleared.

    Over a scratch journal, because this rule needs no statement.
    """
    db = tmp_path / "j.db"
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        _, added = _post(base, "/api/watchlist", {
            "action": "add", "symbol": "amd", "note": "a note", "earnings_on": "2026-08-27"})
        assert added["symbol"] == "AMD"
        assert _watch_row(db) == {"note": "a note", "earnings_on": "2026-08-27"}

        # The add form sends neither key, so neither is touched.
        _post(base, "/api/watchlist", {"action": "add", "symbol": "AMD"})
        assert _watch_row(db) == {"note": "a note", "earnings_on": "2026-08-27"}, (
            "a bare re-add blanked a typed field: absence must mean 'leave alone'"
        )

        _, cleared = _post(base, "/api/watchlist", {"action": "add", "symbol": "AMD", "note": ""})
        assert cleared["ok"] is True
        assert _watch_row(db)["note"] is None, (
            "an explicit empty note must clear it -- the endpoint answered ok and "
            "kept the old value, which is the hole this closes"
        )
        assert _watch_row(db)["earnings_on"] == "2026-08-27", (
            "clearing one field rewrote another the request never mentioned"
        )

        # And the date clears the same way, since the reader can un-record one.
        _post(base, "/api/watchlist", {"action": "add", "symbol": "AMD", "earnings_on": "   "})
        assert _watch_row(db)["earnings_on"] is None, (
            "whitespace is not a date: a field emptied in a text box has to clear "
            "rather than store spaces the reader cannot see or delete"
        )


def test_a_refused_date_writes_nothing_at_all(tmp_path):
    """A 400 leaves the row as it was, including the fields that WERE valid.

    One request is one edit. Writing the acceptable half of a refused body would
    leave the reader looking at a row that half-took, with an error message about
    the other half, and no way to tell which half landed.
    """
    db = tmp_path / "j.db"
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        _post(base, "/api/watchlist", {"action": "add", "symbol": "AMD", "note": "keep me"})
        status, payload = _post(base, "/api/watchlist", {
            "action": "add", "symbol": "AMD", "note": "and this", "earnings_on": "27/08/2026"})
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
    """`float()` reads "1_000" and other scripts' digits and SQLite does not, so a
    level stored from such text would be TEXT and its alert could never fire."""
    db = tmp_path / "j.db"
    with open_journal(db):
        pass
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        status, reply = _post(base, "/api/watchlist",
                              {"action": "add", "symbol": "AMD", "alert_above": typed})
    assert (status, reply["kind"]) == (400, "alert")
    assert _watch_row(db) == {}, "a refused level was stored anyway"


def test_an_alert_level_is_stored_as_a_number(tmp_path):
    """What is stored is the parsed level, never the typed text."""
    db = tmp_path / "j.db"
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        status, _ = _post(base, "/api/watchlist", {"action": "add", "symbol": "AMD",
                                                   "alert_above": "1e3", "alert_below": "650.5"})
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
    """Above 100 and below 900 is crossed at every price, so the bell would
    ring forever. The pair is judged with whatever the other side already
    holds, because the page saves one row's two boxes together but a request
    may carry only one."""
    db = tmp_path / "j.db"
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        if first:
            assert _post(base, "/api/watchlist",
                         {"action": "add", "symbol": "AMD", **first})[0] == 200
        before = _alerts(db) if first else None
        status, reply = _post(base, "/api/watchlist", {"action": "add", "symbol": "AMD", **second})
    assert (status, reply["kind"]) == (400, "alert")
    assert (_alerts(db) if first else _watch_row(db)) == (before if first else {})


@pytest.mark.parametrize(("path", "extra", "size", "refused"), [
    pytest.param("/api/journal", "", web.JOURNAL_BODY_LIMIT + 4096, (413, "too-long"),
                 id="too-long"),
    pytest.param("/api/nothing", "", 20_000, (404, "missing"), id="no-such-route"),
    pytest.param("/api/journal", "Origin: http://evil.example\r\n", 20_000, (403, "origin"),
                 id="another-site"),
])
def test_a_body_refused_unread_reaches_a_client_that_reads_after_sending_it(
        tmp_path, path, extra, size, refused):
    """A browser sends the whole body before it reads, and a loaded one reads
    late: whatever the server refuses before reading the body, the refusal must
    still be there to read once the server has answered, and end there, not once
    the server stops draining the body (`DRAIN_S`)."""
    import urllib.parse

    body = b'{"lessons": "' + b"x" * size + b'"}'
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        parts = urllib.parse.urlsplit(base)
        with socket.create_connection((parts.hostname, parts.port), timeout=10) as sock:
            sock.sendall(f"POST {path} HTTP/1.1\r\nHost: {parts.netloc}\r\n{extra}"
                         f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                         f"Connection: close\r\n\r\n".encode() + body)
            time.sleep(0.5)
            data, reading = b"", time.monotonic()
            while chunk := sock.recv(65536):
                data += chunk
            waited = time.monotonic() - reading
    head, _, reply = data.partition(b"\r\n\r\n")
    assert (int(head.split()[1]), json.loads(reply)["kind"]) == refused, data[:200]
    assert waited < web.DRAIN_S / 2, f"the reply ended {waited:.2f}s after it was read"


def test_no_response_of_this_server_can_be_framed_or_cached(tmp_path):
    """A page in another tab could load the journal in an invisible frame and have
    the reader click Update or "Use this journal" unawares, and the framed page's
    own POSTs carry its own Origin, so the Origin guard passes them. Framing is
    refused by both the CSP directive and the older header, on every response.

    A cached page is a stale page, and a cached payload is a stale account: with
    no cache headers at all, a browser may keep the old page indefinitely and run
    old JS against a changed server. So no response may be stored either."""
    import urllib.error
    import urllib.request

    db = tmp_path / "j.db"
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
        for path in ("/", "/companion", "/static/app.css", "/api/state", "/api/missing"):
            try:
                with urllib.request.urlopen(f"{base}{path}", timeout=30) as response:
                    headers = response.headers
            except urllib.error.HTTPError as exc:
                headers = exc.headers
            policy = headers["Content-Security-Policy"]
            assert headers["X-Frame-Options"] == "DENY", path
            assert "frame-ancestors 'none'" in policy, path
            assert "default-src 'self'" in policy, (path, "the same-origin default is gone")
            assert "unsafe-inline" not in policy, (
                f"{path}: `'unsafe-inline'` is back ({policy!r}), which licenses every "
                f"inline script or style attribute an injected value could carry")
            assert "unsafe-eval" not in policy, (path, "unsafe-eval is never needed here")
            assert "no-store" in headers["Cache-Control"], path


def _conids(card: dict) -> set[str]:
    """The contracts a Trades card's events filled."""
    return {str(leg["conid"]) for event in card["events"] for order in event["orders"]
            for leg in order["legs"]}


def test_a_position_the_statement_did_not_mark_has_no_unrealised_figure(populated):
    """A snapshot row with no unrealised P&L is null, not €0.00, which would read as
    a position at break-even: on the row and on the Trades card that holds the
    contract, while the rows that carry one are kept."""
    before = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))
    held = {c for lc in before["lifecycles"] if lc["status"] == "open" for c in _conids(lc)}
    conid = next(str(pos["conid"]) for pos in before["positions"]
                 if str(pos["conid"]) in held)
    card = next(lc for lc in before["lifecycles"]
                if lc["status"] == "open" and conid in _conids(lc))
    # Against the Positions tab's own rows (`stored.option_book`), so the card and
    # the tab cannot disagree about a contract both show.
    rows = [pos["unrealized"]["base"] for pos in before["positions"]
            if str(pos["conid"]) in _conids(card)]
    assert card["unrealized"]["base"] == pytest.approx(sum(rows)), (
        "the card does not carry what the Positions tab shows for its contracts")
    conn = connect(populated)
    conn.execute("UPDATE position_snapshots SET fifo_pnl_unrealized = NULL"
                 " WHERE conid = ?", (conid,))
    conn.commit()
    conn.close()
    state = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))
    marks = {str(pos["conid"]): pos["unrealized"] for pos in state["positions"]}
    assert marks.pop(conid) is None, "a missing mark is still sent as a zero"
    assert marks and all(mark is not None for mark in marks.values())
    holding = [lc for lc in state["lifecycles"]
               if lc["status"] == "open" and conid in _conids(lc)]
    assert holding and all(lc["unrealized"] is None for lc in holding), (
        "the card holding the unmarked contract still sums a figure")


def _two_accounts_short_one_put(tmp_path: Path) -> Path:
    """U1 short the SPY 590P at 10:00 and marked +50, U2 short the same contract
    at 11:00 and marked -30: one contract, two positions."""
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
    return path


def test_each_account_holding_a_contract_is_marked_from_its_own_row(tmp_path):
    """The same contract held in two accounts is two positions, and each card
    carries its own account's mark: U1 is up 50 on a short SPY put, and U2 down
    30 on the same put sold an hour later."""
    state = build_state(ServeConfig(Home(_two_accounts_short_one_put(tmp_path), tmp_path),
                                    query_id=None))
    assert {lc["opened_at"]: lc["unrealized"]["base"] for lc in state["lifecycles"]} == {
        "2026-09-01 10:00:00": 50.0, "2026-09-01 11:00:00": -30.0}


def _history(path: Path) -> HistoryReport:
    """The journal's option history, the walk the state's blocks are read from."""
    conn = connect(path)
    try:
        return build_history(conn, asset_category=ibkr.OPT)
    finally:
        conn.close()


def test_each_accounts_holdings_row_opens_its_own_accounts_replay(tmp_path):
    """Joined to the Trades cards by conid alone, both accounts' rows of the SPY
    put would fall in one group and U2's row would open U1's chart. Run through
    portfolio-view.js's own `positions`, whose rows are in the payload's order
    here. Each account's row is a group of its own."""
    state = build_state(ServeConfig(Home(_two_accounts_short_one_put(tmp_path), tmp_path),
                                    query_id=None))
    opened = {"2026-09-01 10:00:00": "U1", "2026-09-01 11:00:00": "U2"}
    want = {opened[lc["opened_at"]]: lc["anchor"] for lc in state["lifecycles"]}
    assert len(set(want.values())) == 2, "the control: each account has its own chart"
    rows = _node_run([
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{positions}} from '{_static('portfolio-view.js')}';",
        f"Object.assign(S,{{replay:null,state:{json.dumps(state)}}});",
        "const html=positions();",
        "const keys=[...html.matchAll(/<tr class=\"rk\" data-replay=\"([^\"]*)\"/g)].map(m=>m[1]);",
        "console.log(JSON.stringify({groups:html.split('<tr class=\"trgrp\">').length-1,",
        "  rows:S.state.positions.map((pos,i)=>[pos.account_id,keys[i]])}));",
    ])
    assert dict(rows["rows"]) == want
    assert rows["groups"] == 2, f"the two accounts' rows share one group: {rows}"


def test_each_accounts_holdings_row_shows_its_own_accounts_record(tmp_path):
    """Read by conid alone, U2's row of the SPY put would show U1's record. Here
    U2's fill is not on record, so its row reads
    "snapshot only" and U1's, opened by its 10:00 fill, "complete"."""
    path = _two_accounts_short_one_put(tmp_path)
    conn = sqlite3.connect(path)
    conn.execute("DELETE FROM trades WHERE account_id = 'U2'")
    conn.commit()
    conn.close()
    state = build_state(ServeConfig(Home(path, tmp_path), query_id=None))
    assert sorted(e.verdict is Verdict.SNAPSHOT_ONLY for e in _history(path).open) == [
        False, True], (
        "the control: one account's position has its fill on record, one does not")
    rows = _node_run([
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{positions}} from '{_static('portfolio-view.js')}';",
        f"Object.assign(S,{{replay:null,state:{json.dumps(state)}}});",
        "const records=[...positions().matchAll(/<td class=\"dim2\">([^<]*)<\\/td>/g)];",
        "console.log(JSON.stringify(S.state.positions.map((pos,i)=>",
        "  [pos.account_id,records[i][1]])));",
    ])
    assert dict(rows) == {"U1": "complete", "U2": "snapshot only"}


def _one_order_for_two_accounts(tmp_path: Path) -> Path:
    """Order 7 sold two of the SPY 590P for U1 and one for U2, at 10:00."""
    path = tmp_path / "j.db"
    conn = connect_migrated(path)
    for account, quantity in (("U1", -2), ("U2", -1)):
        add_statement(conn, source_file=f"{account}.xml", sha256=account,
                      account_id=account)
        conn.execute(
            "INSERT INTO trades (trade_id, ib_exec_id, transaction_id, ib_order_id,"
            " account_id, trade_date, date_time, asset_category, symbol, conid,"
            " underlying_symbol, put_call, strike, expiry, multiplier, buy_sell,"
            " open_close, quantity, trade_price, currency, fx_rate_to_base, proceeds,"
            " proceeds_base, ib_commission, ib_commission_base, raw, source_file,"
            " first_seen_at) VALUES (?,?,?,'7',?,'2026-09-01','2026-09-01 10:00:00',"
            " 'OPT','SPY 590P','C1','SPY','P',590,'2026-12-18',100,'SELL','O',?,2.5,"
            " 'USD',1.0,?,?,-1,-1,'{}',?,'now')",
            (f"t{account}", f"e{account}", f"x{account}", account, quantity,
             -250 * quantity, -250 * quantity, f"{account}.xml"))
    conn.commit()
    conn.close()
    return path


def test_one_order_allocated_to_two_accounts_is_an_order_in_each(tmp_path, capsys):
    """Each account's share of order 7 is an order of its own, one leg of one
    contract, as each is a leg of its own. Grouped by order id alone, it would be
    one order of two legs under whichever account SQLite picked, and `optjournal
    orders` would print it as a multi-leg order."""
    from optjournal.cli import main

    path = _one_order_for_two_accounts(tmp_path)
    assert main(["orders", "--db", str(path), "--json"]) == 0
    assert sorted((o["account_id"], o["leg_count"], [leg["account_id"] for leg in o["legs"]])
                  for o in json.loads(capsys.readouterr().out)) == [
        ("U1", 1, ["U1"]), ("U2", 1, ["U2"])]
    assert main(["orders", "--db", str(path)]) == 0
    assert [line for line in capsys.readouterr().out.splitlines()
            if line.startswith("order 7")] == ["order 7  SPY  1 leg(s) / 1 fill(s)"] * 2


def test_one_order_allocated_to_two_accounts_counts_once_in_each(tmp_path):
    """Each account's share of order 7 is that account's order, so the period
    and the Costs tab count two orders, as the Orders list shows two."""
    state = build_state(ServeConfig(Home(_one_order_for_two_accounts(tmp_path), tmp_path),
                                    query_id=None))
    assert state["stats"]["orders"] == 2
    assert [(c["category"], c["orders"]) for c in state["broker_costs"]["by_category"]
            ] == [("OPT", 2)]


def test_a_position_with_no_basis_reads_unknown_not_free(populated):
    """A snapshot row with no cost basis is null, not "€0.00", which Holdings would
    print as a position that cost nothing. It is null as a missing unrealised
    figure is, which `moneyOf` prints as a dash, and the rows that carry one keep
    their own row's basis, as charged."""
    from optjournal.stored import book_join_sql

    state = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))
    conid = str(state["positions"][0]["conid"])
    conn = connect(populated)
    conn.execute("UPDATE position_snapshots SET cost_basis_money = NULL"
                 " WHERE conid = ?", (conid,))
    conn.commit()
    stored = {str(r["conid"]): r["cost_basis_money"] for r in conn.execute(
        f"SELECT p.conid, p.cost_basis_money FROM position_snapshots p{book_join_sql('OPT')}"
        " WHERE p.asset_category = 'OPT' AND p.cost_basis_money IS NOT NULL")}
    conn.close()
    state = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))
    basis = {str(pos["conid"]): pos["cost_basis"] for pos in state["positions"]}
    assert basis.pop(conid) is None, "a missing basis is still sent as a zero"
    assert basis and {c: mo["native"] for c, mo in basis.items()} == stored


def test_a_stock_card_is_marked_from_the_stock_book(populated):
    """Under Equities the cards are stock positions, and each is marked from its
    own category's book, so it carries the newest stock snapshot's figure for its
    contract. Summed from the option book, which never holds them, every one would
    read €0.00."""
    conn = connect(populated)
    newest = {str(r["conid"]): r["fifo_pnl_unrealized"] for r in conn.execute(
        "SELECT conid, fifo_pnl_unrealized FROM position_snapshots p"
        " WHERE asset_category = 'STK' AND report_date ="
        " (SELECT MAX(report_date) FROM position_snapshots WHERE asset_category = 'STK')")}
    conn.close()
    state = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None),
                        trade_type="equities")
    held = [lc for lc in state["lifecycles"] if lc["status"] == "open"
            and len(_conids(lc)) == 1 and next(iter(_conids(lc))) in newest]
    assert held, "the fixture holds no open stock position on its book"
    for lc in held:
        assert lc["unrealized"]["native"] == pytest.approx(
            newest[next(iter(_conids(lc)))]), lc["underlying"]


def test_page_is_reread_per_call(tmp_path, monkeypatch):
    """An edit to page.html must show on reload, with no server restart.

    A page cached at import misleads, because a server left running from an
    earlier session serves the pre-edit page, and a screenshot taken to verify a
    UI change shows the old layout.
    """
    page = tmp_path / "page.html"
    page.write_text("<html>first</html>", encoding="utf-8")
    monkeypatch.setattr(web, "PAGE_PATH", page)
    assert "first" in page_html()

    page.write_text("<html>second</html>", encoding="utf-8")
    assert "second" in page_html(), "edit not picked up -- the page is cached again"


@pytest.mark.parametrize("document", ["PAGE_PATH", "COMPANION_PATH"])
def test_serve_fails_fast_when_a_document_is_missing(tmp_path, monkeypatch, document):
    """Reading per request must not defer a missing document to a browser 500:
    `serve` reads every one `DOCUMENTS` serves before it binds anything, so on a
    port already taken it fails for the document, not the bind."""
    monkeypatch.setattr(web, document, tmp_path / "absent.html")
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        with pytest.raises(FileNotFoundError):
            serve(db_path=tmp_path / "x.db", archive_dir=tmp_path, query_id=None,
                  port=taken.getsockname()[1], scheduler=False)


def test_only_a_bind_failure_is_reported_as_one(tmp_path, monkeypatch, capsys):
    """`optjournal serve` says "Could not bind" for the listener's own failure
    alone. A missing page is a broken install, which reaches the reader as itself
    rather than as a port to free."""
    from optjournal import cli

    monkeypatch.setattr(web, "PAGE_PATH", tmp_path / "absent.html")
    with pytest.raises(FileNotFoundError):
        cli.main(["serve", "--db", str(tmp_path / "x.db"), "--archive", str(tmp_path),
                  "--port", "0", "--no-scheduler"])
    assert "Could not bind" not in capsys.readouterr().err


@pytest.mark.parametrize("accounts", [(), ("U1",), ("U1", "U2"), ("U1", "U1")])
def test_the_payload_counts_the_accounts_the_statements_name(tmp_path, accounts):
    """The view options' Account row says this count (`shell-url.test.mjs`): the
    distinct accounts the statements name."""
    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        for n, account in enumerate(accounts):
            add_statement(conn, source_file=f"s{n}.xml", account_id=account)
        conn.commit()
    state = build_state(ServeConfig(Home(db, tmp_path), query_id=None))
    assert state["account_count"] == len(set(accounts))


def test_sync_panel_reports_cooldown(state):
    sync = state["sync"]
    assert sync["cooldown_s"] > 0
    assert sync["cooldown_ends"] is None, "a query never fetched has no cooldown to end"


def test_build_state_survives_an_empty_database(tmp_path):
    db = tmp_path / "empty.db"
    conn = connect(db)
    migrate(conn)
    conn.close()
    state = build_state(ServeConfig(Home(db, tmp_path), query_id=None))
    assert state["positions"] == []
    # A journal where nothing has happened has no first day, so there is no day
    # to be the Nth of. Null rather than 1, so the header drops the dateline
    # entirely, which is honest, where "log day 1" would date a log that was
    # never opened.
    assert state["logbook"] == {"opened": None, "day": None, "carrying": []}
    json.dumps(state)


def test_the_header_carries_what_the_trades_tab_shows_open(populated):
    """One source for both, so a position on Trades is in the header too, and the
    header does not follow the trade type onto tabs it does not reach."""
    state = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))
    shown = {lc["underlying"] for lc in state["lifecycles"]
             if lc["status"] == "open" and lc["anchor"]}
    assert shown and set(state["logbook"]["carrying"]) == shown
    stocks = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None),
                         trade_type="equities")
    assert stocks["logbook"]["carrying"] == state["logbook"]["carrying"]


def test_the_logbook_dates_from_first_activity_counting_inclusively(populated):
    """The header's dateline.

    Two things are worth pinning. The opening day is day ONE, not day zero,
    because a log's first page is page one, and an off-by-one shows on the page's
    most prominent small line. And `opened` is an ISO day, because a cash row's
    `date_time` carries a clock and the page splits `opened` on '-' to format it.
    """
    from optjournal.cards import logbook_data

    conn = connect(populated)
    try:
        opened = logbook_data(conn, today=date(2030, 1, 1), carrying=[])["opened"]
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", opened or ""), (
            f"opened is not an ISO day: {opened!r} -- the page splits it on '-' "
            f"to format the dateline, so a compact IBKR date renders as nonsense"
        )
        start = date.fromisoformat(opened)
        # Read on its own opening day, the log is on day 1.
        assert logbook_data(conn, today=start, carrying=[])["day"] == 1
        assert logbook_data(conn, today=start + timedelta(days=1), carrying=[])["day"] == 2
        # A clock behind the archive cannot produce day 0 or a negative day, because
        # statements carry exchange-local timestamps and a reader west of the
        # exchange can hold a fill dated tomorrow.
        assert logbook_data(conn, today=start - timedelta(days=5), carrying=[])["day"] == 1
    finally:
        conn.close()


# --- the Costs tab's scope selection -----------------------------------------
#
# Four peer options on the wire, two different kinds of narrowing underneath:
# OPT/STK/CASH are asset categories, 0DTE is a subset of options resolved to
# fills. `scope.costs` is the seam that reconciles them, so these pin the
# translation rather than the arithmetic (which `test_costs.py` owns).


def _costs(populated, selection=None):
    return build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None),
        cost_scope=selection,
    )["broker_costs"]


def test_costs_default_to_the_journals_own_category(populated):
    """So the tab opens agreeing with every other tab.

    The account-wide figure is larger, and a tab that opened on it would look like
    the others were wrong.
    """
    for empty in (None, [], ["", "  "]):
        assert _costs(populated, empty)["scope"]["categories"] == ["OPT"], empty


def test_a_repeated_parameter_is_a_multi_select(populated):
    """`?cost=OPT&cost=CASH`, so neither layer invents a delimiter."""
    costs = _costs(populated, ["OPT", "CASH"])
    assert costs["scope"]["categories"] == ["CASH", "OPT"]
    assert costs["totals"]["attributable"]["base"] > 0


def test_a_key_no_option_has_is_read_as_the_category_it_names(populated):
    """`?cost=FUT` is no option the selector offers, and the server reads it as
    asked, as a category this journal holds no fills in, not the default."""
    read = _costs(populated, ["fut"])
    assert read["scope"]["categories"] == ["FUT"]
    assert read["totals"]["attributable"]["base"] == 0


def test_selecting_0dte_alone_implies_options(populated):
    """Asking for a subset of options is asking about options.

    A fill set with no category would also admit a stock fill that happened to
    share an id, and 0DTE is defined only for contracts with an expiry. Beside
    Options it is a subset, not a peer, so ticking both narrows Options rather
    than adding to them. `test_costs.py` owns the narrowing's arithmetic.
    """
    for chosen in (["0DTE"], ["OPT", "0DTE"]):
        scope = _costs(populated, chosen)["scope"]
        assert (scope["categories"], scope["subset"], scope["is_subset"]) == (
            ["OPT"], "0DTE", True), chosen
    odte = _costs(populated, ["OPT", "0DTE"])["totals"]["fills"]
    assert odte < _costs(populated, ["OPT"])["totals"]["fills"], odte


def test_the_base_currency_is_the_one_the_statement_states(populated):
    """A USD account's figures are labelled USD, and USD is not offered as a switch.

    Every figure is IBKR's own `*_base` column, so only the label can be wrong,
    and a hard-coded EUR would offer USD as a switch at the rate of a conversion
    that never happens.
    """
    with open_journal(populated) as conn:
        conn.execute("UPDATE statements SET base_currency = 'USD'")
        conn.commit()
    state = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))
    assert state["fx"]["base"] == "USD"
    assert "USD" not in [q["code"] for q in state["fx"]["quotes"]]
    assert {state["broker_costs"]["base_currency"], _history(populated).base_currency} == {"USD"}


# --------------------------------------------------------- annual / 0DTE tabs


def test_the_book_value_is_charged_from_the_rows_holdings_lists(state):
    """Holdings prints the total it is sent over its rows, so the total is theirs:
    the base adds, and the as-charged amount stands where one currency holds all."""
    rows = state["positions"]
    value = state["book"]["value"]
    assert rows and value["base"] == pytest.approx(sum(r["value"]["base"] for r in rows))
    currencies = {r["value"]["ccy"] for r in rows if r["value"]["native"]}
    if len(currencies) == 1:
        assert value["native"] == pytest.approx(sum(r["value"]["native"] or 0 for r in rows))
    unrealized = state["book"]["unrealized"]
    assert unrealized["base"] == pytest.approx(
        sum((r["unrealized"] or {}).get("base") or 0 for r in rows))


# ------------------------------------------- monthly breakdown / trade scope


def test_an_unknown_trade_type_serves_the_whole_journal(populated):
    """The value comes from a query string, so it must fail open."""
    cfg = ServeConfig(Home(populated, RAW_DIR), query_id=None)
    baseline = build_state(cfg)
    for bad in ("", "nonsense", "OPTIONS"):
        state = build_state(cfg, trade_type=bad)
        assert state["trade_type"] == "all", bad
        assert state["stats"]["total_trades"] == baseline["stats"]["total_trades"]


def test_scope_does_not_reach_the_tabs_without_a_filter_bar(populated):
    """Positions, Costs, Annual and the cohorts render no filter, so must not narrow.

    A tab whose numbers move with a control it does not display gives the
    reader no way to explain the change.
    """
    cfg = ServeConfig(Home(populated, RAW_DIR), query_id=None)
    everything = build_state(cfg)
    scoped = build_state(cfg, trade_type="odte")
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


def test_the_period_controls_appear_only_on_the_tabs_they_drive():
    """The page's invariant, in the direction easiest to break.

    "A tab's numbers change only in response to a control that tab displays."
    The month and the trade type sit in the header, and the reference app shows
    them on every tab. But Positions, Costs, Annual and 0DTE ignore both, so there
    they would be controls that move nothing on screen. Trades lists every
    position whatever the month, so a month stepper there would look like a filter
    on the list and not be one. It keeps the trade type and loses the month. One
    list per control, the server's, names the tabs it drives, and the renderers
    read those.
    """
    from optjournal.scope import CONTROLS

    assert CONTROLS["month"] == ("dashboard", "calendar")
    assert CONTROLS["type"] == ("dashboard", "calendar", "trades", "review")


def _view_modules() -> dict[str, Path]:
    """The views app.js lists in `VIEWS`, in order, each with the module that
    exports it."""
    listed = re.search(r"^const VIEWS=\[(.*?)\];", code_only(_js()), re.S | re.M)
    assert listed, "app.js lists no VIEWS"
    modules = {name: path for path in sorted(STATIC.glob("*-view.js"))
               for name in re.findall(r"^export const (\w+View)=", path.read_text("utf-8"), re.M)}
    return {name: modules[name] for name in re.findall(r"\w+", listed.group(1))}


def _imports(views: dict[str, Path]) -> list[str]:
    return [f"import {{{name}}} from '{path.as_uri()}';" for name, path in views.items()]


def _page_const(name: str) -> str:
    """One top-level `const` declaration of the page's scripts, whole."""
    return js_declared(_script_of(rf"^\s*const\s+{name}\s*="), rf"\bconst\s+{name}\s*=",
                       top_level=True)


def _page_fns(*names: str) -> list[str]:
    """The page's own functions by name, each whole, because a harness declares its
    own stand-ins, and page code beside the function would run against them."""
    js = code_only(_all_js())
    return [("async " if re.search(rf"\basync\s+function\s+{name}\s*\(", js) else "")
            + _fn(name) for name in names]


def _static(name: str) -> str:
    return (ROOT / "src" / "optjournal" / "static" / name).as_uri()


#: The view state the shell's functions read from each module's own slice.
_SLICES = {"C": "calendar-view.js", "K": "costs-view.js", "M": "market-view.js",
           "P": "settings-view.js",
           "R": "replay-view.js", "T": "trades-view.js", "W": "watch-view.js",
           "Z": "zdte-view.js"}


def _top_const(name: str) -> str:
    """One top-level `const` of app.js, whole, however many lines it runs to."""
    return js_declared(_js(), rf"\bconst\s+{name}\s*=", top_level=True)


def _module_scope(lines: list[str]) -> list[str]:
    """What the page code a harness splices in closes over at module level and
    the harness does not declare: each view's slice, from its real module, the
    writes out (`pending`, `once`, `JOBRUN`) from state.js, the shell's own `shell`, `api`,
    and the helpers a spliced function calls."""
    program = "\n".join(lines)
    declared = lambda name: re.search(  # noqa: E731
        rf"(?:\b(?:const|let|var|function)\s+{name}\b|import\s*\{{[^}}]*\b{name}\b)", program)
    scope = [f"import {{{name}}} from '{_static(module)}';" for name, module in _SLICES.items()
             if re.search(rf"(?<![\w.$]){name}\.", program) and not declared(name)]
    if re.search(r"(?<![\w.$])shell\.", program) and not declared("shell"):
        scope.append(_top_const("shell"))
    # Spliced rather than imported, so it asks the harness's own `fetch`.
    if re.search(r"(?<![\w.$])api\(", program) and not declared("api"):
        scope.extend(_page_fns("api"))
    if re.search(r"(?<![\w.$])viewMonth\(", program) and not declared("viewMonth"):
        scope.extend(_page_fns("viewMonth"))
    if re.search(r"(?<![\w.$])restartButton\(", program) and not declared("restartButton"):
        scope.extend(_page_fns("restartButton"))
    if re.search(r"(?<![\w.$])VIEWS\.", "\n".join([program, *scope])) and not declared("VIEWS"):
        scope.extend(_listed_views(declared))
    scope.extend(f"import {{{name}}} from '{_static('state.js')}';"
                 for name, use in (("pending", r"pending\."), ("once", r"once\("),
                                   ("JOBRUN", r"JOBRUN\("))
                 if re.search(rf"(?<![\w.$]){use}", "\n".join([program, *scope]))
                 and not declared(name))
    return scope


def _node_run(lines: list[str]) -> Any:
    """Run page code under node as a module, and return what it printed as JSON.

    For the page's handlers, which read and write plain state and a handful of
    DOM nodes. The caller declares stand-ins for those, and every line of
    behaviour under test is the page's own source.

    The program goes in on stdin, not `-e`, because a caller inlining enough of
    the page passes Windows' 32,767-character command line (WinError 206).
    """
    result = subprocess.run(
        [node(), "--input-type=module"], input="\n".join([*_module_scope(lines), *lines]),
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    return json.loads(result.stdout)


def _listed_views(declared: Callable[[str], object] = lambda name: None) -> list[str]:
    """`VIEWS` as app.js lists it, over each registration's real module, but for
    a registration the harness imports itself (`declared`)."""
    views = {name: path for name, path in _view_modules().items() if not declared(name)}
    return [*_imports(views), _top_const("VIEWS")]


def _url_table() -> list[str]:
    """The URL key table as app.js builds it, over the real registrations and the
    real `S`: every view's module, `VIEWS`, `VIEW`, the shell's own keys and the
    table, and the functions that read, heal and write it."""
    return [
        *_listed_views(),
        f"import {{BASE,QUOTES,S}} from '{_static('state.js')}';",
        f"import {{THEMES}} from '{_static('format.js')}';",
        *(_top_const(name) for name in ("VIEW", "THEME_IDS", "SHELL_URL", "URL_KEYS")),
        *_page_fns("applyHash", "healHash", "syncHash", "stateQuery", "pinDayMonth"),
    ]


def _hash_harness(script: list[str]) -> Any:
    """The page's real URL key table, `stateQuery`, `load` and hashchange handler
    against a stand-in server with build_state's month rule.

    The server's range is 2026-09 (current) and 2026-08, a month outside it is
    answered with all-time figures, every month holds fills on its 3rd, and the
    Market tab has its three weeks. `draw` is a stand-in that heals and writes the
    URL as draw() does (`healHash`, `syncHash`), then records what the page shows:
    `shown` (the figures' month), `hash` and `asks` (the next query). `fresh(hash)`
    loads a hash as a new page would; `typed(hash)` changes it as the address bar
    does and waits for any read the handler starts.
    """
    js = code_only(_js())
    handler = re.search(r"^window\.onhashchange=\(\)=>\{.*?\n\};", js, re.S | re.M)
    assert handler, "the hashchange handler moved"
    return _node_run([
        *_url_table(),
        "const location={hash:'',pathname:'/'}, window={};",
        "const history={replaceState:(a,b,u)=>{location.hash=u.slice(1);},",
        "  pushState:(a,b,u)=>{location.hash=u.slice(1);}};",
        "let LOADED=[], drawn=null; function dropNote(){}",
        "const $=()=>({innerHTML:'',className:''});",
        "const RANGE=['2026-09','2026-08'];",
        # The server's month rule, as build_state applies it.
        "async function fetch(url){",
        "  const m=new URLSearchParams(url.split('?')[1]||'').get('month');",
        "  const month=m==='current'?RANGE[0]:m;",
        "  const selected=RANGE.includes(month)?month:null;",
        "  const days=(selected?[selected]:RANGE).map(mo=>({day:mo+'-03'}));",
        "  const type=new URLSearchParams(url.split('?')[1]||'').get('type')||'all';",
        "  return {ok:true,json:async()=>({month_range:RANGE,months:RANGE,",
        "    selected_month:selected,current_month:RANGE[0],trade_type:type,",
        "    trade_types:[{key:'all'},{key:'odte'}],",
        "    broker_costs:{options:[{key:'OPT'},{key:'0DTE'}]},",
        "    market:[{key:''},{key:'next'},{key:'after-next'}],replays:{'7':{}},",
        "    watchlist:[{symbol:'DELL'}],fx:{base:'EUR',quotes:[{code:'USD',per_base:1.1}]},",
        "    odte:{context:{fresh:true,spx_prev_close:7706.03,vix:18.25}},",
        "    stats:{month:selected||'ALL',days}})};",
        "}",
        "function note(){} function staleServerCheck(){} function setClock(){}",
        "function serverNow(){return 0;}",
        "function draw(){healHash(); syncHash();drawn={shown:S.state.stats.month,",
        "  hash:location.hash,asks:stateQuery()};}",
        _page_const("SCOPE_KEYS"), *_page_fns("load"),
        handler.group(0),
        "const flush=()=>new Promise(r=>setTimeout(r,0));",
        "async function fresh(hash){S.state=null;location.hash=hash;applyHash();await load();",
        "  return drawn;}",
        "async function typed(hash){location.hash=hash;window.onhashchange();",
        "  await flush();await flush();return drawn;}",
        *script,
    ])


def test_a_journal_the_server_cannot_read_is_refused_with_the_reason(tmp_path):
    """`/api/state` over a journal the server cannot read is a 500 that says why,
    the reason the page's banner shows (`shell-read.test.mjs`)."""
    db = tmp_path / "journal.db"
    db.write_bytes(b"this is not a database" * 64)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
        status, reply = _get(base, "/api/state")
    assert (status, reply) == (500, {"ok": False, "kind": "internal",
                                     "message": "DatabaseError: file is not a database."})


def test_serves_path_defaults_do_not_poison_other_subcommands():
    """serve's None-path defaults must stay on serve.

    Overriding the shared parent parsers' defaults with set_defaults mutates the
    shared action objects, so `serve` setting archive=None would reach every
    subcommand built from the same parents, and `optjournal ingest` and `sync`
    would crash on `None.glob(...)`. Only a parse without explicit paths shows it,
    so this parses each that way.
    """
    from optjournal.cli import build_parser

    ap = build_parser()
    assert ap.parse_args(["ingest"]).archive == default_home().archive
    assert ap.parse_args(["ingest"]).db == default_home().journal
    assert ap.parse_args(["sync", "0"]).archive == default_home().archive
    assert ap.parse_args(["statements"]).db == default_home().journal
    # And serve keeps its deliberate None, which is what --demo relies on.
    assert ap.parse_args(["serve"]).archive is None
    assert ap.parse_args(["serve"]).db is None


# ---------------------------------------------------------------- UI defect pins
#
# Rendering defects, each pinned by the narrowest assertion that catches it. The
# ones that live in CSS are pinned in tests/test_css.py, which reads the stylesheet.


def _script_of(pattern: str) -> str:
    """The one script of the page that declares what `pattern` finds, imports
    dropped: the shell or the view module that holds it."""
    found = [js for js in _scopes().values() if re.search(pattern, code_only(js), re.M)]
    assert len(found) == 1, f"{len(found)} of the page's scripts match {pattern!r}"
    return found[0]


def _fn(name: str) -> str:
    """One function's source, whole, so a pin cannot be satisfied elsewhere."""
    return js_declared(_script_of(rf"\bfunction\s+{name}\s*\("),
                       rf"\bfunction\s+{name}\s*\(")


def test_net_pnl_is_shown_as_realised_not_restated(state):
    """IBKR books each episode's realised P&L in the currency it settled in, and
    stores that native figure alongside the base translation. Restating the base
    sum into a display currency sends every episode on a round trip, its own
    date's rate out and one snapshot rate back, so the figure drifts. The
    dashboard leads with that number, so it carries IBKR's native figure.
    """
    pnl = state["stats"]["net_pnl"]
    assert set(pnl) == {"base", "native", "ccy"}
    # Every closed option episode on this account settled in USD, so the gate
    # answers rather than withholding.
    assert pnl["ccy"] == "USD"
    assert pnl["native"] is not None
    # The two readings are close but not equal. Were they equal, the conversion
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


def _costs_tab(state: dict) -> str:
    """The Costs tab as the page draws it over `state`."""
    return _node_run([
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{setClock}} from '{_static('format.js')}';",
        f"import {{costsView}} from '{_static('costs-view.js')}';",
        f"S.state={json.dumps(state)}; setClock(S.state.clock);",
        "console.log(JSON.stringify(costsView.render()));",
    ])


def test_a_refund_keeps_its_minus_on_every_line_the_costs_tab_prints_it(conn):
    """Costs are stated positive, but a refund can make a total negative, and the
    Costs tab prints that sign alike on the fee row, the ledger line beneath it
    and the per-unit column, through one charge rule, `moneyOf`, signed like every
    other figure."""
    charge = {"base": -3.1, "native": None, "ccy": None, "charged": {"USD": -2.5, "EUR": -1}}
    journal_of(conn, [("t1", "U1", "o1", "2026-08-03 15:00:00", -1, "O", 0.0)])
    state = build_state(ServeConfig(home_of(conn), query_id=None))
    costs = state["broker_costs"]
    (row,) = costs["by_category"]
    html = _costs_tab({**state, "broker_costs": {
        **costs, "by_category": [{**row, "commission": charge,
                                  "per_unit": {"base": -0.0155, "native": None, "ccy": None}}],
        "totals": {**costs["totals"],
                   "friction": {**costs["totals"]["friction"], "stated": charge}}}})
    ledgers = [" ".join(re.sub(r"<[^>]+>", " ", line).split())
               for line in re.findall(r'<div class="ledger">.*?</div>', html, re.S)]
    assert ledgers and all("USD −2.50" in line and "= −€3.10" in line for line in ledgers), (
        ledgers)
    assert "−€0.0155" in re.sub(r"<[^>]+>", " ", html), "the per-unit column dropped the minus"


def test_a_cost_line_that_nets_to_zero_is_folded_under_its_sections_count(conn):
    """A fee cancelled in full and tax withheld and reclaimed in full are not rows
    of their tables: each section ends in the server's count of them, a native
    <details>, closed, that opens them."""
    journal_of(conn, [("t1", "U1", "o1", "2026-08-03 15:00:00", -1, "O", 0.0)])
    for tid, kind, description, symbol, amount in (
            ("f1", "Other Fees", "OPRA NP L1 FOR AUG 2026", None, -1.30),
            ("f2", "Other Fees", "CANCEL[OPRA NP L1] FOR AUG 2026", None, 1.30),
            ("f3", "Other Fees", "EUR CUSTODY FEE FOR FEB 2026", None, -0.02),
            ("w1", "Withholding Tax", "KO CASH DIVIDEND", "KO", -3.00),
            ("w2", "Withholding Tax", "KO CASH DIVIDEND", "KO", 3.00)):
        conn.execute(
            "INSERT INTO cash_transactions (transaction_id, account_id, date_time, type,"
            " description, symbol, amount, currency, fx_rate_to_base, amount_base, raw,"
            " source_file, first_seen_at) VALUES (?, 'U1', '2026-08-04 10:00:00', ?, ?, ?,"
            " ?, 'EUR', 1.0, ?, '{}', 't.xml', 'now')",
            (tid, kind, description, symbol, amount, amount))
    conn.commit()
    html = _costs_tab(build_state(ServeConfig(home_of(conn), query_id=None)))
    folded = re.findall(r"<details\b[^>]*>.*?</details>", html, re.S)
    listed = re.sub(r"<details\b[^>]*>.*?</details>", "", html, flags=re.S)
    assert "Custody" in listed and "OPRA" not in listed and ">KO<" not in listed, listed
    assert [(re.search(r"<details\b[^>]*>", d)[0], re.search(r"<summary>(.*?)</summary>", d)[1])
            for d in folded] == [
        ('<details class="adv" data-refunded="fees">', "1 charge refunded in full"),
        ('<details class="adv" data-refunded="withholding">',
         "1 withholding refunded in full")], folded
    assert "OPRA NP L1 FOR AUG 2026" in folded[0] and ">KO<" in folded[1], folded


def test_no_colour_literal_lives_in_the_page_either():
    """A colour can hide outside the stylesheet, in an SVG presentation attribute
    or a `style.foo =` assignment, which no theme can repaint and an inline style
    no rule can override. So every file the browser loads to draw the page or the
    companion is scanned for hex and rgb(); `url(#gpos)` and `fill="none"` are
    not colours.
    """
    page = _shipped_code()
    strays = re.findall(r"#[0-9a-fA-F]{6}\b|rgba?\([0-9.,\s]+\)", page)
    assert not strays, (
        f"colour literals in the page: {sorted(set(strays))} -- a hex in an SVG "
        f"attribute or an inline style cannot be themed, and an inline style "
        f"cannot even be overridden from app.css. Move it to a class."
    )


def _tile_registry(state: dict) -> dict:
    """state.js's tile labels, and the tiles dashboard-view.js draws with every key
    the server sends chosen, and with none chosen."""
    return _node_run([
        f"import {{S,TILE_LABELS}} from '{_static('state.js')}';",
        f"import {{dashboard}} from '{_static('dashboard-view.js')}';",
        f"const st={json.dumps(state)};",
        "const drawn=tiles=>{S.state={...st,settings:{...st.settings,tiles}};",
        "  return [...dashboard().matchAll(/data-tile=\"([a-z_]+)\"/g)].map(m=>m[1]);};",
        "console.log(JSON.stringify({labels:Object.keys(TILE_LABELS),",
        "  all:drawn(st.settings.tile_keys),default:drawn(null)}));",
    ])

def test_every_tile_the_server_offers_has_a_label_and_a_renderer(state):
    """The server sends which tiles there are and the default (`settings`); the
    page holds a label per key and draws each. A key the dashboard cannot draw is
    a tile that vanishes the moment a reader ticks it, and a label the server
    never offers is a tile no reader can ever see. Both directions."""
    keys, default = state["settings"]["tile_keys"], state["settings"]["tile_default"]
    assert keys == list(web.prefs.DASHBOARD_TILES) and len(keys) == len(set(keys))
    tiles = _tile_registry(state)
    assert tiles["all"] == keys, "a tile the server offers does not render"
    assert tiles["default"] == default, "the page drew another default than the server's"
    assert sorted(tiles["labels"]) == sorted(keys), "a label names no tile the server offers"


def test_the_tile_counts_the_page_allows_are_the_ones_the_grid_divides(state):
    """The step, the default and the full set the page is sent, against the grid
    statsGrid draws them in.

    The step is what the chooser enforces and what the server validates, and
    every count it permits has to be a count the grid's columns divide. Read out
    of the payload rather than restated, so changing the step without rechecking
    the grid fails here instead of shipping a hole. The default must be one of
    those counts, and so must showing everything, since "tick them all" is the
    first thing a reader tries.
    """
    tiles = state["settings"]
    keys, step = tiles["tile_keys"], tiles["tile_step"]
    allowed = tuple(range(step, len(keys) + 1, step))
    assert step % stats_divisors()[""] == 0, (
        f"the page permits {allowed} visible tiles, which statsGrid does not draw in "
        f"its four-column grid, the one tests/test_css.py's divisibility check reads"
    )
    default = len(tiles["tile_default"])
    assert default in allowed, f"the default shows {default} tiles, not a multiple of {step}"
    assert len(keys) in allowed, (
        f"all {len(keys)} tiles shown leaves a hole; the full set must be a multiple "
        f"of {step} too"
    )


def test_the_tile_chooser_names_the_grid_by_the_step_it_was_sent(state):
    """The chooser's note says how wide the grid is from the step the server sends
    (`settings.TILE_STEP`), the one it enforces, so a retuned step cannot leave the
    note describing the old grid."""
    html = _settings({**state, "settings": {**state["settings"], "tile_step": 2}},
                     "Dashboard tiles")
    assert "The grid is 2 across, so show 2, 4, 6," in " ".join(html.split()), html


def test_only_a_success_note_fades_out():
    """A success has been read the instant it appears, and a failure has not.

    A success that stays above the calendar until the next note claims the
    reader's attention for something already absorbed. The asymmetry is the point
    and must not be flattened. An error that disappears on a timer is an error
    nobody saw, because the reader who looked away is exactly the reader who
    needed it, so `bad` and `warn` stay until something replaces them. The fade is
    CSS's, and the page takes the kind away when it ends (shell-watch).
    """
    assert decls(".msgbar>.ok").get("animation", "").endswith("forwards"), (
        "a success no longer fades out by itself")
    assert all("animation" not in decls(f".msgbar>.{kind}") for kind in ("warn", "bad")), (
        "a failure fades away before it is read")


# --------------------------------------------------------------------------
# The collection strip.
#
# The one panel whose job is to say whether this journal is still being fed. A
# job can read `ok` while `price_bars` gains nothing, so these tests are about
# which signal the page reads, not about layout.
# --------------------------------------------------------------------------


def _settings(state: dict, section: str) -> str:
    """The part of the Settings panel under the heading `section`, as the cog's
    panel draws it over `state`."""
    html = _node_run([
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{setClock}} from '{_static('format.js')}';",
        f"import {{settingsView}} from '{_static('settings-view.js')}';",
        f"S.state={json.dumps(state)}; setClock(S.state.clock);",
        "console.log(JSON.stringify(settingsView.render()));",
    ])
    part = re.search(rf'<h2 class="sub3">{section}.*?(?=<h2 |<div class="note"><b>Needs|$)',
                     html, re.S)
    assert part, html
    return part[0]


def _with_scheduler(conn, scheduler_part: dict, **parts) -> dict:
    """A whole payload over `conn`'s journal with the jobs block's keys, the rows
    of the jobs it names and any other key replaced, so the panel draws the part
    a test states beside the rest of a real payload."""
    state = build_state(ServeConfig(home_of(conn), query_id=None))
    stated = {row["job"]: row for row in scheduler_part.get("jobs", [])}
    rows = [{**row, **stated.pop(row["job"], {})} for row in state["scheduler"]["jobs"]]
    return {**state, **parts, "scheduler": {**state["scheduler"], **scheduler_part,
                                            "jobs": [*rows, *stated.values()]}}


def _pill(tmp_path, *, scheduled: bool, beat: datetime | None) -> tuple[str, str, str, dict]:
    """The scheduler pill Settings draws over a real `build_state`, on a server
    that runs a scheduler or none, with the journal's heartbeat at `beat`: its
    word, the word's class, its title and the collection status."""
    db = tmp_path / "j.db"
    if beat is not None:
        ledger.heartbeat(db, now=beat)
    home = Home(db, tmp_path / "raw")
    state = build_state(ServeConfig(home, query_id="123456", collector=scheduler.Scheduler(
        ctx=jobs.Context(home), tick_s=3600) if scheduled else None))
    html = _settings(state, "Collection details")
    pill = re.search(r'<span class="pill" title="([^"]*)"\s*>scheduler <b([^>]*)>([^<]*)</b>', html)
    assert pill, html
    return pill[3], pill[2], " ".join(pill[1].split()), state["collection"]


@pytest.mark.parametrize("scheduled", [True, False], ids=["scheduler", "no-scheduler"])
def test_the_scheduler_pill_is_red_only_where_this_server_runs_a_scheduler(tmp_path, scheduled):
    """A heartbeat hours old is a loop that stopped, and red, where this server
    runs a scheduler. On one that runs none (`serve --no-scheduler`) it is a
    journal a scheduler once fed and that is fed by hand now: not a fault, as the
    header's collection status says beside it. Tinting it would make the page cry
    wolf, which teaches a reader to ignore the panel."""
    word, tint, _, collection = _pill(tmp_path, scheduled=scheduled,
                                      beat=datetime.now(UTC) - timedelta(hours=3))
    assert (word, tint) == (("stale", ' class="neg"') if scheduled else ("not running", ""))
    assert collection["state"] == ("stalled" if scheduled else "off")


def test_the_scheduler_pill_reads_alive_on_a_heartbeat_just_written(tmp_path):
    """A loop that just ticked is green, never the stale alarm that tells the
    reader no job is running."""
    word, tint, _, _ = _pill(tmp_path, scheduled=True, beat=datetime.now(UTC))
    assert (word, tint) == ("alive", ' class="pos"')


@pytest.mark.parametrize("scheduled", [True, False], ids=["scheduler", "no-scheduler"])
def test_the_scheduler_pill_says_which_server_it_is_before_a_first_heartbeat(tmp_path,
                                                                           scheduled):
    """With no heartbeat in the journal the pill reads "not running" on either
    server, and its title says which it is: one whose scheduler has not written
    its first heartbeat yet, or one that runs no scheduler. The header says
    which as well, so one whose scheduler is starting is not one with
    collection off."""
    word, tint, title, collection = _pill(tmp_path, scheduled=scheduled, beat=None)
    assert (word, tint) == ("not running", "")
    assert title == ("This server runs a scheduler, which has written no heartbeat in this"
                     " journal yet." if scheduled else
                     "No scheduler runs in this server: the journal is fed by hand, with"
                     " Sync or the CLI. This is not a fault.")
    assert (collection["state"], collection["message"]) == (
        ("starting", title) if scheduled else
        ("off", "Background collection is off in this server; Sync fetches by hand."))


def _hooks() -> set[str]:
    """Every hook the page binds behaviour on: each action's key in the shell's
    table, every registered view's and the settings panel's, and every selector
    a script hands the DOM."""
    views = {**_view_modules(), "settingsView": STATIC / "settings-view.js"}
    keys = _node_run([
        *_imports(views),
        _top_const("SHELL_ACTIONS"),
        f"const tables=[SHELL_ACTIONS,...[{','.join(views)}].map(v=>v.actions||{{}})];",
        "console.log(JSON.stringify(tables.flatMap(t=>Object.values(t)).flatMap(Object.keys)));",
    ])
    js = code_only("\n".join(p.read_text("utf-8") for p in sorted(STATIC.glob("*.js"))))
    selectors = re.findall(
        r"(?:querySelector(?:All)?|closest|matches|\$|\bat)\(\s*(['\"])(.*?)\1", js)
    return {*keys, *(sel for _, sel in selectors)}


def test_behaviour_binds_on_hooks_and_styling_keys_on_classes():
    """A class is a styling hook, and an attribute or an id is a behaviour hook.
    Mixing them means a rename in one file silently deletes a feature or a look in
    the other.

    A handler bound to `button.jrun` stops working the moment the stylesheet
    renames the class, and the stylesheet, the markup and every layout assertion
    can move together with the suite green, because nothing asserts on the
    selector. So both directions are checked. No action and no selector a script
    hands the DOM names a class, and no stylesheet rule names an id or a `data-`
    attribute a script binds on. A `data-` attribute no script reads (the theme's)
    is styling's to key on.
    """
    hooks = _hooks()
    classed = sorted(h for h in hooks if re.search(r"(?:^|[\s,>+~(\w\]])\.[A-Za-z]", h))
    assert not classed, (
        f"these handlers are bound to a styling class, so renaming it in app.css "
        f"silently unbinds them: {classed}. Bind on a `data-` attribute or an id.")
    bound = {name for h in hooks for name in re.findall(r"\bdata-[\w-]+", h)}
    crossing = sorted(
        sel for rule in rules() for sel in rule.selectors
        if re.search(r"#[A-Za-z]", re.sub(r"\[[^\]]*\]", "", sel))
        or set(re.findall(r"\[(data-[\w-]+)", sel)) & bound)
    assert not crossing, (
        f"these rules style a behaviour hook, so renaming the hook for a handler "
        f"silently restyles the page: {crossing}. Give the element a class.")


def test_collection_details_live_in_settings_and_run_nothing(populated):
    """The collection details sit in Settings → Advanced as diagnosis, with no Run
    button per job, because the app collects by itself. The scheduler's clock, a
    save in Settings and the first start all collect without a press.

    The history import keeps its own "Import now", with the request count in front
    of the reader, and a retired job stays visible and labelled, because a row that
    vanishes reads as "this never happened". Drawn over a journal whose ledger holds
    a run of a job the registry no longer names.
    """
    conn = connect(populated)
    add_run(conn, "old_sync", status="ok")
    conn.close()
    state = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))
    rows = _node_run([
        f"import {{render}} from '{(ROOT / 'tests' / 'frontend' / 'dom.mjs').as_uri()}';",
        f"import {{setClock}} from '{_static('format.js')}';",
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{P,settingsPanel}} from '{_static('settings-view.js')}';",
        f"S.state={json.dumps(state)}; setClock(S.state.clock); P.advOpen=true;",
        "const doc=render(settingsPanel());",
        "console.log(JSON.stringify(doc.querySelectorAll('.jobrow').map(row=>[",
        "  row.querySelector('.jobname').textContent,",
        "  row.querySelectorAll('.lbl-sm').map(l=>l.textContent),",
        "  row.querySelectorAll('button').length])));",
    ])
    assert [name for name, *_ in rows][-1] == "old_sync"
    assert {name: said for name, said, _ in rows if said} == {"old_sync": ["retired"]}, (
        "a retired job's row is not labelled, or a registered one is")
    assert not any(buttons for *_, buttons in rows), (
        "the collection details offer a button again; every job runs by itself, "
        "and the one worth starting sooner has the history import's own")


def test_import_now_runs_the_job_its_payload_row_names(conn, monkeypatch):
    """The history import's button sends the name of the job the jobs block says
    imports history (`jobs.Role`), so a job renamed in the registry is the one the
    page runs. The cost it confirms and the cost its sentence prints are both the
    payload plan's length, so the two cannot disagree."""
    monkeypatch.setattr(jobs, "JOBS", tuple(
        replace(job, name="backfill") if job.role is jobs.Role.HISTORY else job
        for job in jobs.JOBS))
    plan = {"chunks": [{"from": "2023-01-02", "to": "2023-12-29"},
                       {"from": "2022-01-03", "to": "2022-12-30"}],
            "pause_s": 30, "floor": "2022-01-01", "runs": ""}
    html = _settings(_with_scheduler(conn, {}, history_plan=plan), "History import")
    assert re.search(r'<button[^>]*data-job="backfill"[^>]*data-requests="2"', html), html
    assert "2 IBKR requests" in html, html


@pytest.mark.parametrize(("oldest", "opened", "floor"), [
    ("2025-06-02", None, None), ("2020-01-02", None, "2022-01-01"),
    ("2023-02-15", "2023-02-15", "2023-02-15")], ids=["owed", "complete", "opened"])
def test_the_history_import_prints_the_plans_pace_and_floor(tmp_path, monkeypatch, clock,
                                                           oldest, opened, floor):
    """The page prints the import's pace and how far back IBKR keeps statements
    from the block, which carries the pause, the day the import reaches back to
    and ISO days, so the constants that decide them are the only copy."""
    from optjournal import sync

    clock["t"] = datetime(2026, 11, 25, 12, tzinfo=UTC)
    monkeypatch.setattr(sync, "PAUSE_S", 45)
    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        add_statement(conn, from_date=oldest, to_date="2026-11-20", date_opened=opened)
        conn.commit()
    state = build_state(ServeConfig(Home(db, tmp_path), query_id=None))
    html = _settings(state, "History import")
    text = " ".join(re.sub(r"<[^>]+>", " ", html).split())
    if floor:
        assert f"reaches back to {floor}, as far as IBKR keeps" in text, text
    else:
        assert "Back to 2022-01-03 still to fetch" in text, text
        assert "newest first, 45 seconds apart" in text, text


def test_the_history_import_is_not_offered_before_the_first_statement(tmp_path, clock):
    """With no Activity Statement to reach back from, Settings offers no import
    and says it comes after the first sync, in the block's own words."""
    clock["t"] = datetime(2026, 11, 25, 12, tzinfo=UTC)
    db = tmp_path / "j.db"
    state = build_state(ServeConfig(Home(db, tmp_path), query_id=None))
    html = _settings(state, "History import")
    text = " ".join(re.sub(r"<[^>]+>", " ", html).split())
    assert ("<button" not in html and "The history import comes after the first sync. It "
            "reaches back from the journal's oldest statement, and the journal holds none "
            "yet." in text), html


_ON_THE_SERVER = (" It runs on the server, so closing this page does not stop it;"
                  " Collection details below show how it ended.")


@pytest.mark.parametrize(("demo", "scheduled", "ran", "says"), [
    (False, True, (), "It runs by itself once, after the first sync, so there is no need to"
                      " press this." + _ON_THE_SERVER),
    (False, True, ("ok",), "It has run once already, so it runs again only when you press"
                           " this." + _ON_THE_SERVER),
    (False, True, ("failed",) * ledger.FAILURE_BACKOFF,
     f"Backed off after {ledger.FAILURE_BACKOFF} failed attempts, it stops trying by"
     " itself: fix what the last run says, then run it by hand." + _ON_THE_SERVER),
    (False, False, (), "This server runs no scheduler, so it runs only when you press this."
                       + _ON_THE_SERVER),
    (True, False, (), "The demo journal never reaches IBKR: its statements are synthetic, and"
                      " the Flex token is your real journal's."),
])
def test_the_history_import_says_when_it_runs_on_this_server(tmp_path, demo, scheduled, ran,
                                                             says):
    """`jobs.Once` runs the import after the first sync only on a server that runs
    a scheduler, and only until a run of it completes or it backs off,
    `serve --no-scheduler` runs it only when asked, and the demo journal never
    runs it, which is all its note says."""
    import html as markup

    from optjournal import synthetic

    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        add_statement(conn, account_id=synthetic.DEMO_ACCOUNT if demo else "U1",
                      from_date="2025-06-02", to_date="2026-11-20")
        conn.commit()
        for status in ran:
            add_run(conn, "history", status=status)
    home = Home(db, tmp_path / "raw")
    state = build_state(ServeConfig(home, query_id=None, collector=scheduler.Scheduler(
        ctx=jobs.Context(home), tick_s=3600) if scheduled else None))
    html = _settings(state, "History import")
    notes = [" ".join(markup.unescape(note).split())
             for note in re.findall(r'<div class="note">(.*?)</div>', html, re.S)]
    assert notes == [says], html


def test_the_demo_declines_the_history_import_by_the_runners_one_rule(tmp_path, monkeypatch):
    """The demo journal declines a job because it spends an IBKR request
    (`runner.declined`), and the history import's note and its button say so by
    that one rule: a job that spent none would be offered and worded as any
    other."""
    from optjournal import synthetic

    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        add_statement(conn, account_id=synthetic.DEMO_ACCOUNT, from_date="2025-06-02",
                      to_date="2026-11-20")
        conn.commit()

    def said() -> tuple[str, str | None]:
        state = build_state(ServeConfig(Home(db, tmp_path / "raw"), query_id=None))
        row = next(j for j in state["scheduler"]["jobs"] if j["role"] == "history")
        return state["history_plan"]["runs"], row["why_not"]

    demo_says = "The demo journal never reaches IBKR: its statements are synthetic, and the" \
                " Flex token is your real journal's."
    assert said() == (demo_says, demo_says)
    monkeypatch.setattr(jobs, "JOBS", tuple(
        replace(job, spends_broker_request=False) if job.role is jobs.Role.HISTORY else job
        for job in jobs.JOBS))
    runs, why_not = said()
    assert (runs.startswith("This server runs no scheduler"), why_not) == (True, None), runs


def _collection_rows(conn) -> dict[str, str]:
    """The jobs strip Settings draws, row by job name.

    `bars_daily` has a run in flight, so its newest run, and so its `last_status`,
    says `running`. `sync` is idle and spends a request. `market` has never run.
    """
    html = _settings(_with_scheduler(conn, {"ever_ran": False, "jobs": [
            {"job": "bars_daily", "label": "daily prices", "last_status": "running",
             "consecutive_failures": 0, "spends_request": False,
             "last_run": {"status": "running", "started": 1790085600,
                          "ended": None, "detail": None}},
            {"job": "sync", "label": "statement sync", "last_status": "nothing",
             "consecutive_failures": 0, "spends_request": True,
             "last_run": {"status": "nothing", "started": 1790074800,
                          "ended": 1790074804, "detail": None}},
            {"job": "market", "label": "economic calendar", "last_status": None,
             "consecutive_failures": 0, "spends_request": False, "last_run": None},
        ]}), "Collection details")
    return dict(re.findall(r'<div class="jobrow">\s*<span class="jobname mono"[^>]*>([^<]+)'
                           r"</span>(.*?)</div>", html, re.S))


def test_a_jobs_time_reads_as_an_age_not_a_bare_utc_clock(conn):
    """A UTC timestamp printed with no zone misreads by the reader's offset, so a
    run at 15:00 in Madrid would read "13:00". The strip says how long ago instead,
    and "started" while the run is still going.
    """
    now = datetime(2026, 10, 21, 18, 0, tzinfo=UTC)
    run = {"status": "ok", "started": int((now - timedelta(minutes=4)).timestamp()),
           "ended": int((now - timedelta(minutes=3)).timestamp()), "detail": None}
    live = {**run, "status": "running", "ended": None}
    state = _with_scheduler(conn, {"ever_ran": False, "jobs": [
        {"job": job, "label": job, "last_status": "ok", "consecutive_failures": 0,
         "spends_request": False, "last_run": last}
        for job, last in (("market", run), ("bars_daily", live))]})
    html = _settings({**state, "clock": {**state["clock"], "now": int(now.timestamp())}},
                     "Collection details")
    when = dict(re.findall(r'jobname mono"[^>]*>([^<]+)</span>.*?jobwhen mono"[^>]*>([^<]*)<',
                           html, re.S))
    assert {job: when[job] for job in ("market", "bars_daily")} == {
        "market": "3m ago", "bars_daily": "started 4m ago"}, when


def test_the_strip_tints_a_run_by_the_tone_the_server_sends(conn):
    """A healthy run, empty or not, and a failure are tinted, and a run in flight
    is not, from the ledger's own rows, and the page holds no copy of which word
    is which."""
    from optjournal import locks
    from optjournal.collection import jobs_data

    ran = {"sync": "ok", "confirm": "nothing", "bars_daily": "failed",
           "market": "interrupted", "history": "running"}
    conn.executemany("INSERT INTO job_runs (job, started_at, finished_at, status)"
                     " VALUES (?, '2026-10-21T17:00:00+00:00', '2026-10-21T17:00:05+00:00', ?)",
                     list(ran.items()))
    # Held, as a live runner holds it, so the running row reads in flight.
    with locks.locked(home_of(conn).job_lock("history"), timeout_s=0):
        state = {"scheduler": jobs_data(conn, home=home_of(conn), scheduled=True,
                                        now=datetime(2026, 10, 21, 18, 0, tzinfo=UTC))}
    html = _settings(_with_scheduler(conn, state["scheduler"]), "Collection details")
    tints = dict(re.findall(r'jobname mono"[^>]*>([^<]+)</span>\s*<span class="jobstat ([a-z]*)"',
                            html))
    assert tints == {"statement sync": "pos", "trade confirmations": "pos",
                     "daily prices": "neg", "economic calendar": "neg",
                     "history import": ""}, tints


@pytest.mark.parametrize("scheduled", [True, False], ids=["scheduler", "no-scheduler"])
def test_a_job_rows_titles_promise_a_run_by_itself_only_where_a_scheduler_runs(scheduled, conn):
    """A job's name is titled with when it runs, and a backed-off job's count with
    what its schedule does while backed off: a daily job keeps its scheduled
    times, the session poll keeps its window, and the history import stops until
    it is run by hand, each in the job's own sentence. On a server that runs no
    scheduler nothing runs by itself, so neither title promises a run, and nothing
    is held back, so a count of failures is all its pill says."""
    from optjournal.collection import jobs_data
    from optjournal.ledger import FAILURE_BACKOFF

    sync = jobs.schedule_says(jobs.job_for(jobs.Role.SYNC))
    for job in ("history", "confirm", "bars_daily"):
        conn.executemany(
            "INSERT INTO job_runs (job, started_at, finished_at, status, detail)"
            " VALUES (?, '2026-10-21T17:00:00+00:00', '2026-10-21T17:00:05+00:00',"
            " 'failed', 'FlexError')", [(job,)] * FAILURE_BACKOFF)
    state = {
             "scheduler": jobs_data(conn, home=home_of(conn), scheduled=scheduled,
                                    now=datetime(2026, 10, 21, 18, 0, tzinfo=UTC))}
    html = _settings(_with_scheduler(conn, state["scheduler"]), "Collection details")
    rows = [re.search(r'jobname mono" title="([^"]*)">([^<]+)</span>.*?'
                      r'(?:title="([^"]*)")?\s*>[^<]*(?:×|</div>)', row, re.S)
            for row in html.split('<div class="jobrow">')[1:]]
    runs = {m[2]: " ".join(m[1].split()) for m in rows}
    said = {m[2]: " ".join(m[3].split()) for m in rows if m[3]}
    if scheduled:
        assert runs["statement sync"] == f"Runs {sync}", runs
        assert "on its own" not in said["history import"] and "by hand" in said["history import"]
        assert "25 minutes" in said["trade confirmations"], said
        assert "at each scheduled time" in said["daily prices"], said
        return
    assert runs["statement sync"] == (f"On a server that runs a scheduler, it runs {sync}."
                                      " This one runs none."), runs
    assert set(said.values()) == {"Consecutive failures since the last healthy run."}, said
    assert "backed off" not in html, html


def test_an_empty_state_names_its_job_as_the_settings_list_does(conn):
    """The Watchlist's footer and the Settings list name the job that fills a
    symbol's history in by the one label the jobs block ships, and the footer
    says when that job runs."""
    from optjournal.collection import jobs_data
    from optjournal.watchlist import rules_data

    state = _with_scheduler(
        conn, jobs_data(conn, home=home_of(conn), scheduled=True,
                        now=datetime(2026, 10, 21, 18, 0, tzinfo=UTC)),
        watchlist=[{"symbol": "C", "realised_vol": None, "bx_recent": [],
                    "realised_vol_why": "0 sessions stored", "options": []}],
        watch_rules=rules_data())
    listed, footer = _node_run([
        f"import {{setClock}} from '{_static('format.js')}';",
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{settingsView}} from '{_static('settings-view.js')}';",
        f"import {{watchlist}} from '{_static('watch-view.js')}';",
        f"Object.assign(S, {{tab:'watchlist', wsort:'symbol:asc', wsearch:'',"
        f" state:{json.dumps(state)}}}); setClock(S.state.clock);",
        "console.log(JSON.stringify([settingsView.render(),"
        " watchlist().match(/class=\"dim srcnote\">([^<]*)</)[1]]));",
    ])
    names = re.findall(r'jobname mono"[^>]*>([^<]+)</span>', listed)
    named = [name for name in names if f"the {name} job" in footer]
    assert named, (names, footer)
    (job,) = [j for j in jobs.JOBS if j.label == named[0]]
    assert jobs.schedule_says(job) in footer, footer


def test_a_job_in_flight_reads_running(conn):
    """`last_status` is the newest run's status, so a run in flight reads
    `running` rather than the previous outcome, and each status is its word.
    """
    rows = _collection_rows(conn)
    assert '<span class="jobstat ">running</span>' in rows["daily prices"], rows
    assert '<span class="jobstat ">nothing</span>' in rows["statement sync"], rows
    assert '<span class="jobstat ">never run</span>' in rows["economic calendar"], rows


@pytest.mark.parametrize("demo", [True, False], ids=["demo", "real"])
def test_the_demo_offers_nothing_that_would_reach_ibkr(tmp_path, monkeypatch, demo):
    """Under `serve --demo` the runner refuses anything that spends an IBKR
    request. The payload says so for the Sync button and the history import, and
    the page holds both back with the payload's reason rather than its own list,
    instead of asking the reader to confirm a spend first."""
    from optjournal import synthetic

    monkeypatch.setenv("OPTJOURNAL_QUERY_ID", "7000001")
    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        add_statement(conn, account_id=synthetic.DEMO_ACCOUNT if demo else "U1",
                      from_date="2025-06-02")
        conn.commit()
    state = build_state(ServeConfig(Home(db, tmp_path), query_id=None))
    sync = _sync_button(state)
    html = _settings(state, "History import")
    (button,) = re.findall(r"<button[^>]*data-job[^>]*>", html)
    said = "The demo journal never reaches IBKR: its statements are synthetic"
    assert sync["disabled"] is demo and (said in sync["title"]) is demo, sync
    assert ("disabled" in button and said in button) is demo, button


@pytest.mark.parametrize("in_flight", [True, False], ids=["in-flight", "idle"])
@pytest.mark.parametrize("job", ["history", "market"])
def test_a_job_whose_run_is_in_flight_holds_its_own_button(tmp_path, monkeypatch, job,
                                                           in_flight):
    """While a run of a job is in flight, the automatic history import or the
    morning's calendar, that job's button is held in the sentence the held Sync
    says, so a press cannot open a confirm promising requests it would not
    spend, nor start a second follow of the same run."""
    from optjournal import locks

    monkeypatch.setenv("OPTJOURNAL_QUERY_ID", "7000001")
    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        add_statement(conn, account_id="U1", from_date="2025-06-02")
        conn.commit()
    if in_flight:
        ledger.claim(db, job, fired_for=None, slept=False)
    # Held, as a live runner holds it, so the claimed run reads in flight.
    with locks.locked(Home(db, tmp_path).job_lock(job), timeout_s=0):
        state = build_state(ServeConfig(Home(db, tmp_path), query_id=None))
    html = _node_run([
        f"import {{setClock}} from '{_static('format.js')}';",
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{settingsView}} from '{_static('settings-view.js')}';",
        f"import {{market}} from '{_static('market-view.js')}';",
        f"S.state={json.dumps(state)}; setClock(S.state.clock);",
        "console.log(JSON.stringify({history:settingsView.render(), market:market()}));",
    ])[job]
    (button,) = re.findall(r'<button[^>]*(?:data-job|id="mkfetch")[^>]*>', html)
    said = "Wait for the run in progress to finish."
    assert (f'disabled title="{said}"' in button) is in_flight, button
    assert (state["collection"]["sync_held"] == said) is in_flight, state["collection"]


def test_the_demo_says_it_never_reaches_ibkr_in_one_sentence(tmp_path):
    """The held Sync, every job row that would spend a request, and a press the
    runner refuses all give the runner's reason, so no two of them disagree. The
    held Sync's tooltip and the job rows' titles print it as a sentence of its own,
    and only the refusal, which follows what refused it, starts in lower case."""
    from optjournal import synthetic
    from optjournal.synthetic import DEMO_REFUSAL

    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        add_statement(conn, account_id=synthetic.DEMO_ACCOUNT, from_date="2025-06-02")
        conn.commit()
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
        state = _get(base, "/api/state")[1]
        pressed = _post(base, "/api/jobs/run", {"job": "sync"})[1]
    held = {state["collection"]["sync_held"],
            *(j["why_not"] for j in state["scheduler"]["jobs"] if j["spends_request"])}
    assert held == {"The demo journal never reaches IBKR: its statements are synthetic, "
                    "and the Flex token is your real journal's."}, held
    assert pressed["message"] == DEMO_REFUSAL
    assert held == {DEMO_REFUSAL[:1].upper() + DEMO_REFUSAL[1:]}


@pytest.mark.parametrize("held", ["demo", "setup"])
def test_a_sync_held_by_the_journals_state_is_held_for_the_states_own_sentence(
        tmp_path, monkeypatch, held):
    """The demo journal and one with no query id hold Sync back for the reason
    their state already gives, so the page can say it once (shell-collect)."""
    from optjournal import synthetic

    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        if held == "demo":
            add_statement(conn, account_id=synthetic.DEMO_ACCOUNT, from_date="2025-06-02")
        conn.commit()
    collection = build_state(ServeConfig(Home(db, tmp_path), query_id=None))["collection"]
    assert collection["state"] == held, collection
    assert collection["sync_held"] == collection["message"], collection


def test_the_note_bar_paints_each_tone_a_reply_carries():
    """A run's note is shown in the tone its reply carries (shell-notes shows one
    of each), so the bar paints each one."""
    from typing import get_args

    from optjournal.outcome import Tone

    assert all(decls(f".msgbar>.{tone}").get("background") for tone in get_args(Tone))


def _sync_button(state: dict) -> dict:
    """The Sync button after the page's own `drawSync` read `state`."""
    dots = re.search(r"^const COLLECT_DOT=\{.*?\};", code_only(_js()), re.S | re.M)
    assert dots, "no COLLECT_DOT in the page"
    return _node_run([
        dots.group(0),
        "const b={disabled:false,title:'',classList:{add(){},remove(){}}};",
        "const $=()=>b, S={}, serverNow=()=>1790000000, setTimeout=()=>0, clearTimeout=()=>{};",
        "const jobFor=()=>({job:'sync'});",
        f"const shell={{collection:{json.dumps(state.get('collection') or {})}}};",
        *_page_fns("cooldownLeft", "drawSync"),
        f"drawSync({json.dumps(state)});",
        "console.log(JSON.stringify({disabled:b.disabled,title:b.title}));",
    ])


def test_a_requested_collection_reloads_on_every_shown_tick_until_its_run_ends():
    """A save that started collecting leaves `requested` on the collection status
    until its run ends, and the page reloads by itself on every tick while it
    does, as while a run is busy."""
    idle = {"state": "ok", "busy": False, "requested": False}
    assert _tick(idle, since_pulse_ms=0) == []
    assert _tick({**idle, "requested": True}, since_pulse_ms=0) == ["load"]
    assert _tick({**idle, "busy": True}, since_pulse_ms=0) == ["load"]
    assert _tick({**idle, "requested": True}, since_pulse_ms=0, visible=False) == []


def _advanced(state: dict, *script: str) -> dict:
    """Settings → Advanced's opening tag as the panel draws it over `state`, after
    `script`, and whether the block's heading is drawn."""
    return _node_run([
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{setClock}} from '{_static('format.js')}';",
        f"import {{settingsView}} from '{_static('settings-view.js')}';",
        f"S.state={json.dumps(state)}; setClock(S.state.clock);",
        *script,
        "const html=settingsView.render();",
        "console.log(JSON.stringify({tag:html.match(/<details[^>]*\\bid=\"adv\"[^>]*>/)[0],",
        "  heading:html.includes('Advanced — journal details and archive')}));",
    ])


def test_settings_advanced_stays_open_across_a_redraw(populated):
    """The redraw every 5 s while collection runs must not rebuild Settings →
    Advanced closed, because the history import and the collection details are
    inside it."""
    state = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))
    assert not state["dev"]
    assert _advanced(state)["tag"].endswith('"adv">'), "Advanced opens unasked"
    opened = _advanced(state, "settingsView.actions.toggle['#adv']({open:true});")
    assert opened["tag"].endswith(" open>"), "the redraw closed what the reader opened"


def test_the_archive_table_names_the_file_a_twin_holds_the_same_bytes_as(tmp_path):
    """A twin (the same bytes under a later name, which `ingest` skips) has no row
    of its own, so the Archive table says it is the same bytes as the file that was
    ingested, rather than not ingested for ever."""
    from conftest import DEMO_STATEMENT, as_real

    from optjournal.db import write
    from optjournal.ingest import ingest_file

    archive = tmp_path / "raw"
    archive.mkdir()
    original = as_real(DEMO_STATEMENT, archive)
    twin = archive / "activity-demo-20260228T000000Z.xml"
    twin.write_bytes(original.read_bytes())
    db = tmp_path / "j.db"
    with write(db) as conn:
        ingest_file(conn, original)
    state = build_state(ServeConfig(Home(db, archive), query_id=None))
    cells = _node_run([
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{setClock}} from '{_static('format.js')}';",
        f"import {{settingsView}} from '{_static('settings-view.js')}';",
        f"S.state={json.dumps(state)}; setClock(S.state.clock);",
        "const html=settingsView.render();",
        "console.log(JSON.stringify([...html.matchAll(",
        "  /<tr><td class=\"mono\">(activity-[^<]*)<\\/td>[\\s\\S]*?<td class=\"[^\"]*\">([^<]*)"
        "<\\/td><\\/tr>/g)].map(m=>[m[1],m[2]])));",
    ])
    assert cells == [[original.name, "yes"], [twin.name, f"same bytes as {original.name}"]]


def test_a_polled_run_whose_process_died_reads_as_ended(tmp_path):
    """The server answers a run in flight only while its job's lock is held, the
    kernel's word that its process lives (`ledger.interrupted_runs`), so the poll
    of a `running` row whose process died reads it interrupted, worded, and the
    page stops following it; a run whose runner holds the lock reads in flight."""
    from optjournal import locks

    db, archive = tmp_path / "j.db", tmp_path / "raw"
    alive = ledger.claim(db, "sync", fired_for=None, slept=False)
    died = ledger.claim(db, "bars_daily", fired_for=None, slept=False)
    with (web.serve_ephemeral(db_path=db, archive_dir=archive) as base,
          locks.locked(Home(db, archive).job_lock("sync"), timeout_s=0)):
        polled = {run: _get(base, f"/api/jobs/run?id={run}")[1] for run in (alive, died)}
    assert polled == {
        alive: {"ok": True, "tone": None, "message": None},
        died: {"ok": True, "tone": "bad",
               "message": "daily prices interrupted — the process died before finishing."}}


@pytest.mark.parametrize("route", ["/api/state", "/api/pulse"])
def test_a_run_whose_process_died_reads_as_ended_with_no_scheduler_to_resolve_it(
        tmp_path, route):
    """A server with no scheduler (`serve --no-scheduler`, the demo) reads the
    ledger as the poll does: a `running` row whose job's lock is free is ended, so
    its job's button is not held and collection does not read as running, while a
    run whose runner holds its lock still holds Sync."""
    from optjournal import locks

    db, archive = tmp_path / "j.db", tmp_path / "raw"
    ledger.claim(db, "bars_daily", fired_for=None, slept=False)
    if route == "/api/state":
        ledger.claim(db, "sync", fired_for=None, slept=False)
    with (web.serve_ephemeral(db_path=db, archive_dir=archive, query_id="1") as base,
          locks.locked(Home(db, archive).job_lock("sync"), timeout_s=0)):
        _, reply = _get(base, route)
    if route == "/api/pulse":
        assert reply["collection"]["state"] != "running", reply["collection"]
        return
    rows = {row["job"]: row for row in reply["scheduler"]["jobs"]}
    assert [rows["bars_daily"]["last_run"]["status"], rows["bars_daily"]["why_not"],
            rows["sync"]["why_not"]] == [
        "interrupted", None, "Wait for the run in progress to finish."], rows


@pytest.mark.parametrize("status", [s.value for s in RunStatus])
def test_a_polled_run_reads_as_the_tone_the_server_sends(tmp_path, status):
    """`nothing` is a healthy empty run, so it reads as healthy, not as a warning,
    and its word is what tells it from a run that brought something. The server
    words a run and tones it once it has ended, and the page's own `pollRun` shows
    that ending in the tone sent and lets the run go, or follows one in flight."""
    from optjournal import locks

    db = tmp_path / "j.db"
    with connect_migrated(db) as conn:
        conn.execute("INSERT INTO job_runs (job, started_at, status, detail)"
                     " VALUES ('bars_daily', '2026-10-21T18:00:00+00:00', ?, 'x')",
                     (status,))
    # Held, as a live runner holds it, so the `running` row reads in flight.
    with (web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base,
          locks.locked(Home(db, tmp_path).job_lock("bars_daily"), timeout_s=0)):
        _, reply = _get(base, "/api/jobs/run?id=1")
    tone = {"running": None, "ok": "ok", "nothing": "ok", "failed": "bad",
            "interrupted": "bad"}[status]
    said = None if status == "running" else f"daily prices {status} — x."
    assert reply == {"ok": True, "tone": tone, "message": said}
    shown = _node_run([
        "const said=[], note=(text,kind)=>said.push([kind,text]), load=async()=>{};",
        f"globalThis.fetch=async()=>({{ok:true,status:200,json:async()=>({json.dumps(reply)})}});",
        "shell.runs.add(1); await pollRun(1);",
        *_page_fns("pollRun"),
        "console.log(JSON.stringify({followed:shell.runs.has(1), said}));",
    ])
    assert shown == ({"followed": True, "said": []} if said is None
                     else {"followed": False, "said": [[tone, said]]})


# --------------------------------------------------------------------------
# The Watchlist panel: a list beside a detail pane.
# --------------------------------------------------------------------------


def _watched(symbol: str, **cols: Any) -> dict:
    """A watched row with every key the serializer sends, settled and unheld."""
    return {
        "symbol": symbol, "note": None, "added_at": "2026-10-01", "last": 100,
        "closes": 200, "closes_through": "2026-10-20", "change_1d": 0.5,
        "change_5d": 1.2, "realised_vol": 31.4, "expected_move_5d": 4.4,
        "bx_daily": 12.3, "bx_daily_delta": 1.1, "bx_bucket": "mid", "bx_weekly": 5.5,
        "bx_daily_absent": None, "bx_daily_why": None,
        "bx_weekly_why": None, "realised_vol_why": None,
        "bx_weekly_week": "2026-W43", "bx_weekly_sessions": 3,
        "rv_rank": 40, "rv_rank_low": 20, "rv_rank_high": 60, "rv_rank_windows": 130,
        "rv_rank_band": "lower", "rv_rank_absent": None, "rv_rank_why": None,
        "alert_above": None, "alert_below": None,
        "bx_recent": [8, 10, 9, 11, 12.3], "bx_recent_why": None, "earnings_date": None,
        "earnings_source": None, "earnings_timing": None, "earnings_feed": None,
        "earnings_on": None,
        "earnings_in_days": None, "earnings_when": None, "options": [], "held": False,
        **cols,
    }


def _watch_html(rows: list[dict], **view: Any) -> str:
    """The Watchlist tab as watch-view.js draws it over `rows` and the real rules
    block, with `S` set to `view`."""
    from optjournal.watchlist import rules_data

    return _node_run([
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{W,watchlist}} from '{_static('watch-view.js')}';",
        f"Object.assign(W,{{wsearch:'',wtier:''}},{json.dumps(view)});",
        f"S.state={{watchlist:{json.dumps(rows)},",
        f"    watch_rules:{json.dumps(rules_data())},",
        "    scheduler:{scheduled:true,jobs:[{job:'bars_daily',role:'prices',"
        "label:'daily prices',schedule:'on weekdays'}]}};",
        "console.log(JSON.stringify(watchlist()));",
    ])


def test_the_watchlist_opens_in_the_order_optjournal_watch_prints(conn):
    """The tab opens on the rules block's sort, and `optjournal watch` prints the
    rows in the order `watchlist_data` returns them, so both put the same symbol
    first. The closes rise with the symbols, so a sort by the close disagrees."""
    from optjournal.bars import upsert_bars
    from optjournal.marketdata import Bar
    from optjournal.render import render_watchlist

    stamp = int(datetime(2026, 8, 7, 13, 30, tzinfo=UTC).timestamp())
    closes = {"AAPL": 100.0, "AMD": 200.0, "NVDA": 300.0, "SPY": 400.0}
    for name in ("SPY", "AAPL", "NVDA", "AMD"):
        watchlist.write(conn, name, {})
        upsert_bars(conn, conid=f"watch:{name}", symbol=name, bar_size="1d", source="yahoo",
                    bars=[Bar(ts=stamp, open=closes[name], close=closes[name])])
    rows = watchlist.watchlist_data(conn, [])
    printed = render_watchlist(rows, watchlist.rules_data(), watch="optjournal watch",
                               bars="optjournal bars")

    shown = re.findall(r'data-wsel="([^"]+)"', _watch_html(rows, wsort=None))

    assert shown == [row["symbol"] for row in rows] == sorted(closes, key=printed.index)


def test_the_watchlist_fields_take_what_the_writer_stores():
    """The box a symbol is typed into stops where `watchlist.symbol` does, and the
    earnings box asks for and fits the spelling `clock.parse_day` reads, both off
    the rules block rather than retyped, so loosening the writer cannot leave the
    page refusing what the server would take. An alert level is any number the
    writer reads, so its boxes set no length at all."""
    from optjournal import clock

    html = _watch_html([_watched("A")], wsym="A")
    assert re.search(rf'id="wsearch" value=""\s+maxlength="{watchlist.SYMBOL_LENGTH}"', html)
    assert re.search(rf'placeholder="override {clock.DAY_FORM}"\s+maxlength="'
                     rf'{len(clock.DAY_FORM)}"', html)
    for box in ("walup", "waldn"):
        tag = re.search(rf'<input[^>]*id="{box}"[^>]*>', html)
        assert tag and "maxlength" not in tag.group(0), tag
    assert watchlist.symbol("A" * watchlist.SYMBOL_LENGTH)
    with pytest.raises(Refused):
        watchlist.symbol("A" * (watchlist.SYMBOL_LENGTH + 1))

# --------------------------------------------------------------------------
# The filter row and the two gauges.
#
# The gauges' arithmetic is not here. It is in static/watch.js under node tests,
# because an inverted knob or an arc scaled by the radius renders a well-formed
# picture with no `undefined` and no `NaN`, which nothing in this file can see.
# What is pinned here is the part Python can see and would otherwise drift: that
# the numbers on screen are the numbers the Python constants produced, and that a
# control which hides every row says so.
# --------------------------------------------------------------------------


def test_each_band_edge_word_says_which_side_its_cut_falls_on():
    """"at or below" and "at or above" put a value landing on the cut inside the
    band they name, and "above" puts it outside, so each word is held to the side
    the server buckets the cut on (`trend.bucket`, `iv.band`): an edge flipped in
    Python leaves no word on screen that lies about it. Read off the drawn tab,
    each filter pressed over a row it hides."""
    from optjournal import iv, trend

    for control, key, cut, side in (
            ("wbx", "low", trend.BX_OVERSOLD, trend.bucket),
            ("wbx", "high", trend.BX_OVERBOUGHT, trend.bucket),
            ("wivr", "upper", iv.IVR_HIGH, iv.band),
            ("wivr", "lower", iv.IVR_HIGH, iv.band)):
        html = _watch_html([_watched("A")], **{control: key})
        said = re.search(r"the (?:BXTRENDER|IV rank) filter \(([^)]*)\)", html)
        assert said and said[1].startswith(("at or ", "above ")), (control, key, html)
        assert said[1].startswith("at or ") == (side(cut) == key), (control, key, said[1])


def test_the_band_caption_matches_the_constants_that_produced_it(monkeypatch):
    """The bucket chips' numbers and their provenance sentence are `trend.py`'s.

    B-Xtrender publishes no oversold or overbought level at all (no hline, no level
    inputs, only zero crossed with rising or falling), so any band on screen is
    imported, and an imported threshold with no provenance is one its reader cannot
    audit. `BANDS_SOURCE` is the sentence that names the import and, in the same
    breath, refuses the convention's valuation words, because "oversold" and
    "overbought" are claims about what a share is worth, and this is a statement
    about the shape of recent closes.

    Both halves are bound to Python, so a retune of the band cannot leave the row
    offering the old one with nothing on screen saying so. Read off the drawn tab,
    with the low bucket pressed over a row that is not in it.
    """
    from optjournal import trend

    lo, hi = int(trend.BX_OVERSOLD), int(trend.BX_OVERBOUGHT)
    html = _watch_html([_watched("A")], wbx="low")
    minus = "\N{MINUS SIGN}"
    # The chips' tips and the sentence naming what the pressed chip hides, each
    # generated from the cut point rather than typed.
    for said in (f"the daily short arm at or below {minus}{abs(lo)}",
                 f"the daily short arm at or above +{hi}",
                 f"the BXTRENDER filter (at or below {minus}{abs(lo)})"):
        assert said in html, f"the band on screen is not trend's: no {said!r}"
    # The provenance sentence, on the row's caption, naming the arm the band cuts.
    # One band holds a different share of the sessions on each arm, so a caption
    # that did not name the arm would describe a different bucket depending on the
    # series read against it.
    assert (f'title="The daily short arm, {trend.BANDS_SOURCE}. {trend.PARAMS_CAPTION}"'
            in html), "the band caption is no longer trend.BANDS_SOURCE"
    # The group's label states the band in one figure only while its edges mirror.
    assert f">bxtrender ±{hi}</div>" in html
    monkeypatch.setattr(trend, "BX_OVERSOLD", -25.0)
    assert f">bxtrender {minus}25/+{hi}</div>" in _watch_html([_watched("A")]), (
        "a band whose edges do not mirror is labelled with both")


def test_the_indicator_parameters_are_on_screen():
    """A figure headed BXTRENDER with no periods stated cannot be reproduced.

    B-Xtrender at 5/20/5 and B-Xtrender at other settings are different numbers, so
    the tile's caption is `trend.PARAMS_CAPTION`, generated in Python from the
    constants themselves, which stops a retune leaving the screen claiming the old
    periods. `impact_source` closes the same gap for the calendar feed. The column
    header carries it too, so a reader scanning the table can reach the periods
    without opening a row.
    """
    from optjournal import trend

    html = _watch_html([_watched("A")], wsym="A")
    assert f'title="{trend.PARAMS_CAPTION}">daily</span>' in html, (
        "the daily tile no longer captions itself with the generated sentence"
    )
    assert re.search(rf'<th class="whist" title="[^"]*{re.escape(trend.PARAMS_CAPTION)}"',
                     html), "the histogram's header lost the periods"


def test_the_ivr_chips_and_the_ring_tick_read_one_constant(monkeypatch):
    """The picture and the filter cannot disagree about where the cut point is.

    One cut point, `iv.IVR_HIGH` read off the rules block, spent three times: the two
    chip labels and the ring's threshold tick. Drawn from its own literal, the tick
    would stay put while a retune moved the chips, a gauge whose reference line
    contradicts the control beside it, which is worse than having no mark at all.
    Read off the drawn tab, with the cut moved off its 30 so a page that kept its
    own 30 anywhere disagrees.
    """
    import math

    from optjournal import iv

    monkeypatch.setattr(iv, "IVR_HIGH", 45.0)
    cut = int(iv.IVR_HIGH)
    html = _watch_html([_watched("A")], wsym="A", wivr="upper")
    assert f"the IV rank filter (above {cut})" in html, (
        f"the IVR chips are not cut at iv.IVR_HIGH ({iv.IVR_HIGH})")
    caption = re.search(r'title="(Cut at [^"]*)">iv rank', html)
    assert caption and caption.group(1).startswith(f"Cut at {cut}, "), (
        "the IV rank chips' caption does not state the cut point they use")
    # The tick, from the SAME constant, as a fraction of a turn: both ends on the
    # ring's radius either side of r=26, centred at 34.
    turn = 2 * math.pi * iv.IVR_HIGH / 100
    ends = [f"{34 + r * math.sin(turn):.2f}" for r in (21, 31)]
    html = _watch_html([_watched("A")], wsym="A")
    tick = re.search(r'<line class="wrtick" x1="([\d.]+)"\s+y1="[\d.]+" x2="([\d.]+)"', html)
    assert tick and list(tick.groups()) == ends, (
        "both ends of the tick must come from the same fraction as the chips, or the "
        "mark and the control point at two different numbers"
    )


# --------------------------------------------------------------------------
# POST /api/jobs/run, and the 503 guard.
#
# These use a scratch archive rather than RAW_DIR, because `market` reaches a
# rate-limited feed and `sync` spends an IBKR request against a lockout budget, so
# every test here targets a job whose work is stubbed or whose refusal happens
# before any work begins.
# --------------------------------------------------------------------------


@pytest.mark.parametrize("declined", [False, True], ids=["confirmed", "declined"])
@pytest.mark.parametrize(("press", "job", "spends"), [
    ("#sync", "sync", True), ("#mkfetch", "market", False), ("[data-job]", "history", True)])
def test_sync_refresh_and_import_run_their_job_through_one_route(press, job, spends,
                                                                declined):
    """Sync, the calendar's Refresh and Import each post their job's name to one
    route, confirm exactly when the registry says the job spends an IBKR request,
    counting the requests as Settings does, and show the note the server answers.
    A declined confirmation posts nothing."""
    rows = [{"job": "sync", "role": "sync", "label": "statement sync", "spends_request": True},
            {"job": "market", "role": "calendar", "label": "economic calendar",
             "spends_request": False},
            {"job": "history", "role": "history", "label": "history import",
             "spends_request": True}]
    out = _node_run([
        f"import {{esc,plural}} from '{_static('format.js')}';",
        f"import {{S,jobFor}} from '{_static('state.js')}';",
        f"import {{marketView}} from '{_static('market-view.js')}';",
        f"S.state={{scheduler:{{jobs:{json.dumps(rows)}}}}};",
        "const posted=[], notes=[], asked=[];",
        "const els={'#sync':{},'#mkfetch':{},'[data-job]':{dataset:{job:'history',requests:'3'}}};",
        f"const confirm=text=>{{asked.push(text); return {json.dumps(not declined)};}};",
        "const load=async()=>{}, draw=()=>{};",
        "function note(text,kind){notes.push([kind,text]);}",
        "const fetch=async(path,opts)=>{posted.push([path,opts&&opts.method||'GET',",
        "  opts&&opts.body?JSON.parse(opts.body):null]);",
        "  return {ok:true,json:async()=>({ok:true,message:'said <b>it</b>',",
        "    tone:'warn'})};};",
        *_page_fns("runJob"), _top_const("SHELL_ACTIONS"),
        "const ctx={runJob};",
        "const press={'#sync':b=>SHELL_ACTIONS.click['#sync'](b),",
        "  '#mkfetch':b=>marketView.actions.click['#mkfetch'](b,{},ctx),",
        "  '[data-job]':b=>SHELL_ACTIONS.click['data-job'](b)};",
        f"await press[{json.dumps(press)}](els[{json.dumps(press)}]);",
        "console.log(JSON.stringify({posted,notes,asked}));",
    ])
    spent = {"sync": "1 IBKR Flex request", "history": "3 IBKR Flex requests"}
    assert [re.search(r"spends (.+?) against", asked)[1] for asked in out["asked"]] == (
        [spent[job]] if spends else []), out
    if declined and spends:
        assert (out["posted"], out["notes"]) == ([], []), out
        return
    assert out["posted"] == [["/api/jobs/run", "POST", {"job": job}]], out
    assert out["notes"] == [["warn", "said <b>it</b>"]], out


def _calls(code: str, name: str) -> list[str]:
    """Each call of `name` in `code`, from its name to its closing parenthesis."""
    found = []
    for start in (m.start() for m in re.finditer(rf"\b{re.escape(name)}\(", code)):
        depth, at = 0, start + len(name)
        for at in range(start + len(name), len(code)):
            depth += {"(": 1, ")": -1}.get(code[at], 0)
            if depth == 0:
                break
        found.append(code[start:at + 1])
    return found


def test_every_path_the_page_asks_for_is_a_route_with_that_method():
    """The page and the view modules spell each path they ask for, so a renamed
    route or a GET swapped for a POST is a 404 only a browser render of the right
    click would show. Every request goes through `api()`, and every one it is
    asked for, every banner's post and the Companion's window, by its method, is
    a route of that method or a document."""
    sources = {"page.html": page_html(), "companion.html": companion_html(),
               **{p.name: p.read_text(encoding="utf-8") for p in sorted(STATIC.glob("*.js"))}}
    asked: set[tuple[str, str]] = set()
    for name, text in sources.items():
        code = code_only(text)
        for call in _calls(code, "fetch"):
            assert (name, call[:12]) == ("state.js", "fetch(path,b"), (
                f"{name} fetches outside api(): {call}")
        for call in _calls(code, "api"):
            literal = re.match(r"api\(\s*['`](/[^'`?$]*)", call)
            if literal is None:
                assert call.startswith("api(path,"), (name, call)
                continue
            asked.add(("POST" if "method:'POST'" in call else "GET", literal[1]))
        for call in _calls(code, "bannerPost"):
            if (posted := re.match(r"bannerPost\('(/[^']*)'", call)) is not None:
                asked.add(("POST", posted[1]))
        asked |= {("GET", path) for path in re.findall(r"'(/companion)#", code)}
    tables = {"GET": {*web.GET_ROUTES, *web.DOCUMENTS}, "POST": set(web.POST_ROUTES)}
    assert {(verb, path) for verb, path in asked if path not in tables[verb]} == set()
    assert {("POST", "/api/jobs/run"), ("GET", "/api/jobs/run"), ("POST", "/api/restart"),
            ("GET", "/companion"), ("POST", "/api/journal")} <= asked, sorted(asked)


def _get(base: str, path: str) -> tuple[int, dict]:
    """A GET through a real server, matching `_post`'s shape."""
    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(f"{base}{path}", timeout=10) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_an_unknown_job_is_a_400_that_names_the_job_asked_for(populated, tmp_path):
    """400, not 500: a name no job has is the caller's mistake, and the reply
    quotes the name it was sent, so a mistyped `bars-daily` reads as one."""
    with web.serve_ephemeral(db_path=populated, archive_dir=tmp_path) as base:
        status, payload = _post(base, "/api/jobs/run", {"job": "bars-daily"})
    assert (status, payload) == (400, {"ok": False, "kind": "unknown",
                                       "message": "no job named bars-daily."})


@pytest.mark.parametrize(("ended", "tone"), [
    (RunStatus.OK, "ok"), (RunStatus.NOTHING, "ok"), (RunStatus.FAILED, "bad")])
def test_a_job_run_is_recorded_and_its_status_is_readable_afterwards(
    populated, tmp_path, monkeypatch, ended, tone,
):
    """The POST runs the job and answers how it ended, in that ending's tone,
    with no poll. The GET answers the same run's row and note."""
    import dataclasses

    monkeypatch.setattr(jobs, "JOBS", tuple(
        dataclasses.replace(job, run=lambda _x: jobs.Outcome(ended, "stubbed"))
        if job.name == "bars_daily" else job
        for job in jobs.JOBS
    ))
    with web.serve_ephemeral(db_path=populated, archive_dir=tmp_path) as base:
        status, ran = _post(base, "/api/jobs/run", {"job": "bars_daily"})
        assert (status, ran) == (200, {"ok": True, "tone": tone,
                                       "message": f"daily prices {ended} — stubbed."}), ran
        with connect_migrated(populated) as conn:
            newest = ledger.fold(conn)["bars_daily"].newest
        assert newest is not None
        polled = _get(base, f"/api/jobs/run?id={newest.id}")

    assert (newest.status, newest.detail) == (ended, "stubbed")
    assert newest.ended, "the run was never stamped finished"
    assert polled == (200, ran)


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


def test_a_journal_a_newer_optjournal_stamped_is_refused_by_every_route(tmp_path):
    """The page's payload and the run poll open the journal as every route does,
    so one a newer optjournal stamped is refused rather than read as this code's,
    with its own kind, the status it always had, and the guard's sentence as the
    reader's message."""
    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        run_id = add_run(conn, "market", status="ok")
        conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (?, 'later')",
                     (SCHEMA_VERSION + 1,))
        conn.commit()
    said = (f"this journal is at schema version {SCHEMA_VERSION + 1}, newer than this "
            f"optjournal's {SCHEMA_VERSION}: a newer copy has opened it. Restart optjournal "
            f"so the updated code serves it, or update this copy.")
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
        for path in ("/api/state", f"/api/jobs/run?id={run_id}"):
            assert _get(base, path) == (500, {"ok": False, "kind": "newer", "message": said})


@pytest.mark.parametrize(("journal", "said"), BEFORE_V0_2_0)
def test_a_journal_from_before_v0_2_0_is_refused_by_the_page_in_the_guards_words(
        journal, said, tmp_path):
    """The page prints a refusal's message as sent, so a journal no step of this
    code brings forward reads as that sentence, under its own kind, rather than as
    an internal error."""
    db = journal(tmp_path)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
        _status, reply = _get(base, "/api/state")
    assert reply == {"ok": False, "kind": "older", "message": said}


def test_a_locked_database_answers_503_rather_than_dropping_the_connection(
    populated, tmp_path, monkeypatch
):
    """`BaseHTTPRequestHandler` has no error handler, so a `sqlite3.OperationalError`
    that escapes a handler drops the connection after one `BUSY_TIMEOUT_MS`, and
    the page shows a browser network error naming neither the cause nor the fact
    that waiting would fix it. A GET still succeeds, because WAL lets readers
    through.

    Exercised through a real server against a real exclusive lock rather than by
    stubbing the error, because the thing under test is what reaches the socket.
    The server's wait is shortened to 0.3 s, because what is measured is the reply
    after the wait, not the wait's length.
    """
    from optjournal import db

    monkeypatch.setattr(db, "BUSY_TIMEOUT_MS", 300)
    conn = connect(populated)
    conn.execute("BEGIN EXCLUSIVE")
    conn.execute("INSERT OR IGNORE INTO watchlist (symbol, note, added_at)"
                 " VALUES ('LOCKHOLDER', NULL, '2026-08-09')")
    try:
        with web.serve_ephemeral(db_path=populated, archive_dir=tmp_path) as base:
            status, payload = _post(base, "/api/watchlist", {"action": "add", "symbol": "SPY"})
    finally:
        conn.rollback()
        conn.close()

    assert status == 503, (
        f"a locked database answered {status}; before the guard it answered "
        "nothing at all and the connection was dropped after 16s"
    )
    assert payload["kind"] == "locked"
    assert "locked" in payload["message"], (
        "the 503 must name the cause, or it is the same dead end as a dropped "
        "connection with a status code attached"
    )


@pytest.mark.parametrize(("verb", "path"), [
    *(("GET", path) for path in sorted(web.GET_ROUTES)),
    *(("POST", path) for path in sorted(web.POST_ROUTES)),
])
def test_every_route_that_meets_a_locked_journal_answers_503(tmp_path, monkeypatch,
                                                              verb, path):
    """Answered around every route's call, as `Origin` is checked ahead of it, so
    a route added later inherits it rather than remembering it. Whatever its
    work, a journal another writer holds answers 503, never a dropped connection,
    and a read says so as a write does. The work is replaced by a call that meets
    the lock, so every route is reached; the test above holds a real lock."""
    import dataclasses

    def locked(_request):
        exc = sqlite3.OperationalError("database is locked")
        exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise exc

    routes = web.GET_ROUTES if verb == "GET" else web.POST_ROUTES
    monkeypatch.setitem(routes, path, dataclasses.replace(routes[path], handler=locked,
                                                          parse=lambda body: body))
    # So a route that restarts the server is reached rather than refused.
    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        status, reply = _get(base, path) if verb == "GET" else _post(base, path, {})
    assert (status, reply["kind"]) == (503, "locked")


def test_only_a_busy_database_is_reported_as_locked(tmp_path):
    """Only SQLITE_BUSY and SQLITE_LOCKED are "locked", and the rest are a 500 that
    carries SQLite's own words, so a journal on a read-only volume does not tell
    the reader to wait for something that will never change."""
    db = tmp_path / "j.db"
    with open_journal(db):
        pass
    files = [db, *tmp_path.glob("j.db-*")]
    for path in files:
        os.chmod(path, 0o444)
    try:
        with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
            status, reply = _post(base, "/api/watchlist",
                                  {"action": "add", "symbol": "SPY", "note": "x"})
    finally:
        for path in files:
            os.chmod(path, 0o644)
    assert (status, reply["kind"]) == (500, "database")
    assert "readonly" in reply["message"]


def _raw_for(base: str, head: bytes) -> tuple[int, dict]:
    """`_raw` with this server's own Host, for a request urllib will not send."""
    port = base.rsplit(":", 1)[1].encode()
    return _raw(base, head + b"\r\nHost: 127.0.0.1:" + port + b"\r\n"
                + b"Connection: close\r\n\r\n")


def _post_bytes(base: str, path: str, body: bytes) -> tuple[int, dict]:
    """A POST whose body is not JSON we built, so it can be malformed on purpose."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(f"{base}{path}", method="POST", data=body,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_no_malformed_request_ends_with_an_empty_reply(tmp_path):
    """Each of these raises past the usual ValueError, and an error that escapes
    its handler has `BaseHTTPRequestHandler` close the connection with no reply at
    all."""
    db = tmp_path / "j.db"
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
        # 60,000 `[` fits the journal endpoint's larger cap, and json.loads
        # raises RecursionError on it, which is not a ValueError.
        status, reply = _post_bytes(base, "/api/journal", b"[" * 60000)
        assert (status, reply["kind"]) == (400, "malformed")
        # An integer SQLite cannot bind raises OverflowError, not ValueError.
        status, reply = _get(base, "/api/jobs/run?id=99999999999999999999")
        assert (status, reply["kind"]) == (404, "missing")
        # A NUL byte makes `Path.resolve` raise.
        status, reply = _raw_for(base, b"GET /static/app.css\x00.js HTTP/1.1")
        assert (status, reply["kind"]) == (404, "missing")


@pytest.mark.parametrize("escape", ["climbs", "absolute"])
def test_no_file_outside_the_static_folder_is_served(tmp_path, escape):
    """Only the files shipped beside the page: a `/static/` path that climbs out of
    the folder, or that names an absolute path, which a join takes whole, reaches
    nothing, even a file of a type the folder serves. Otherwise a journal viewer
    would serve every script and stylesheet its user can read."""
    import http.client

    secret = tmp_path / "secret.js"
    secret.write_text("const secret = 'outside the static folder';\n", encoding="utf-8")
    name = ("../" * 40 + secret.relative_to(secret.anchor).as_posix() if escape == "climbs"
            else secret.as_posix())
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        client = http.client.HTTPConnection(web.HOST, int(base.rsplit(":", 1)[1]), timeout=10)
        client.request("GET", f"/static/{name}")
        reply = client.getresponse()
        status, body = reply.status, reply.read()
        client.close()
    assert status == 404 and json.loads(body)["kind"] == "missing", (status, body[:60])


@pytest.mark.parametrize("download", ["html", "truncated"])
def test_a_download_that_is_not_a_release_is_a_502(tmp_path, monkeypatch, https_cut_off,
                                                   download):
    """A non-zip body raises BadZipFile and a cut-off one IncompleteRead, neither
    an OSError. Each is a failed download, which the route answers as one, so the
    Update button gets a reply that names the download, after the page's own
    "Could not update: ". The cut-off one is cut off on the wire. Nothing was
    staged, so the server does not restart."""
    monkeypatch.setattr(updates, "is_clone", lambda root: False)
    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    if download == "html":
        monkeypatch.setattr(updates, "_get",
                            lambda url, **_k: b"<html>GitHub is having a bad day</html>")
    stopping = web.Stopping()
    with _stopping_server(tmp_path, stopping) as (base, _):
        # Read to the connection's end, which comes once the request is finished
        # with, restart and all.
        status, reply = _raw_for(base, b"POST /api/update HTTP/1.1")
    assert stopping.reason is None, "a failed download restarted the server"
    assert (status, reply["kind"]) == (502, "download"), reply
    assert reply["message"].startswith("the download "), reply
    assert "could not" not in reply["message"].lower(), reply
    assert ("IncompleteRead" in reply["message"]) is (download == "truncated"), reply


def test_an_unexpected_error_is_a_json_500_on_both_verbs(tmp_path):
    """The last resort. Whatever a handler did not foresee still answers, so the
    page shows the cause instead of "Failed to fetch"."""
    def boom(*_a, **_k):
        raise RuntimeError("something nobody planned for")

    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        conn.execute("INSERT INTO watchlist (symbol, added_at) VALUES ('AMD', 'x')")
        conn.commit()
    feeds = replace(Feeds.offline(), quote=boom, ranks=boom, calendar_week=boom)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path, feeds=feeds) as base:
        for status, reply in (_get(base, "/api/quotes"),
                              _post(base, "/api/jobs/run", {"job": "market"})):
            assert (status, reply["ok"], reply["kind"]) == (500, False, "internal")
            assert "something nobody planned for" in reply["message"]


def _calendar_refresh_ends(monkeypatch, failure: str | None, ahead_down: bool) -> None:
    """The calendar's refresh ends with `failure` on the week, and with the days
    ahead down when `ahead_down`."""
    from optjournal.events import Ahead, Placing, Refreshed
    from optjournal.net import RateLimited

    ahead = (FetchError("nasdaq: URLError: down") if ahead_down
             else Ahead(5, 15, Placing(-1, -4)))
    week = {None: None,
            "rate-limited": RateLimited("ff: HTTP 429", status=429, retry_after="92"),
            "unreachable": FetchError("ff_calendar_thisweek.json: URLError: down")}[failure]
    refreshed = Refreshed(0, week, ahead) if week else Refreshed(3, None, ahead)
    monkeypatch.setattr(jobs, "refresh_calendar", lambda *_a, **_k: refreshed)


@pytest.mark.parametrize(("failure", "ahead_down", "answer", "recorded"), [
    (None, False, ("ok", "Calendar refreshed: 3 events stored. 5 events listed ahead."),
     ("ok", None)),
    (None, True, ("warn", "Calendar refreshed: 3 events stored. The days ahead were not "
                          "refreshed, so the earlier listing stands: nasdaq: URLError: down."),
     ("ok", "warnings")),
    ("rate-limited", False,
     ("warn", "Calendar: the calendar feed is rate limiting; retry in 92s. Nothing is lost, "
              "the same week is served later. 5 events listed ahead."),
     ("nothing", "rate_limited")),
    ("unreachable", False,
     ("bad", "Calendar refresh failed: ff_calendar_thisweek.json: URLError: down. 5 events "
             "listed ahead."),
     ("failed", "feed")),
], ids=["stored", "ahead-down", "rate-limited", "unreachable"])
def test_a_calendar_refresh_is_answered_from_the_cause_it_stopped_on(
    tmp_path, monkeypatch, failure, ahead_down, answer, recorded,
):
    """The week's failure is the run's cause, so the note's words and tone come from
    it, the days ahead are reported either way, a warning when they were not
    refreshed, and the run is recorded as the cause says, a back-off as
    `nothing`."""
    _calendar_refresh_ends(monkeypatch, failure, ahead_down)
    db = tmp_path / "j.db"
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path) as base:
        status, reply = _post(base, "/api/jobs/run", {"job": "market"})
    assert (status, reply["tone"], reply["message"]) == (200, *answer)
    run = connect_migrated(db).execute("SELECT status, cause FROM job_runs").fetchone()
    assert tuple(run) == recorded


def test_an_offline_server_runs_the_feed_jobs_without_reaching_a_feed(
        tmp_path, monkeypatch, ibkr):
    """`serve_ephemeral` reaches no public feed unless handed one, and that holds
    for the jobs its page runs: the prices job, the calendar and the confirm
    poll's FX rate fetch through the server's feeds, which ask nothing. IBKR is
    a configured broker rather than a public feed, so the confirm's own fetch
    still runs (here against the local fake), over a real account's journal
    because the demo's never reaches IBKR."""
    from conftest import DEMO_STATEMENT, as_real, block_network
    from test_confirms import CONFIRM_XML

    from optjournal.db import write
    from optjournal.ingest import ingest_file

    db, statements = tmp_path / "journal.db", tmp_path / "in"
    statements.mkdir()
    with write(db) as unit:
        ingest_file(unit, as_real(DEMO_STATEMENT, statements))
    confirm = CONFIRM_XML.replace('accountId="U0000000"', 'accountId="U1234567"')
    ibkr.answer = lambda stage, _query: (
        FLEX_ACCEPTED if stage == "SendRequest" else confirm.encode())
    monkeypatch.setenv("OPTJOURNAL_CONFIRM_QUERY_ID", "7000002")
    attempts = block_network(monkeypatch)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        ran = [_post(base, "/api/jobs/run", {"job": jobs.job_for(role).name})
               for role in (jobs.Role.PRICES, jobs.Role.CALENDAR,
                            jobs.Role.CONFIRMS)]
    assert [status for status, _ in ran] == [200, 200, 200], ran
    assert attempts == [], f"an offline server's jobs reached {sorted(set(attempts))}"


def test_serve_starts_the_scheduler_by_default():
    """Because `serve` is the application: off by default, the journal would
    collect nothing unless a human pressed a button."""
    from optjournal.cli import build_parser

    assert build_parser().parse_args(["serve"]).scheduler is True, (
        "the scheduler is off by default, so `optjournal serve` is a viewer again"
    )


def test_the_demo_journal_never_gets_a_scheduler_whatever_the_flag_says(
        populated, capsys, monkeypatch):
    """A scheduler pointed at the demo would fetch bars and calendars into a
    synthetic journal. `serve` reads the demo off the journal it serves, so no
    caller's flag can start one. The server runs on a daemon thread, so a restart
    it refuses fails the test rather than leaving it waiting on a server that
    never stops."""
    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    serving = Home(populated, RAW_DIR).serving
    served: list[object] = []
    threading.Thread(target=lambda: served.append(web.serve(
        db_path=populated, archive_dir=RAW_DIR, query_id=None, port=0, scheduler=True)),
        daemon=True).start()
    deadline = time.monotonic() + 10
    while not serving.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    port = json.loads(serving.read_text(encoding="utf-8"))["port"]
    assert _post(f"http://127.0.0.1:{port}", "/api/restart")[0] == 202
    deadline = time.monotonic() + 10
    while not served and time.monotonic() < deadline:
        time.sleep(0.05)
    assert served == [True]
    out = capsys.readouterr().out
    assert "scheduler OFF (the demo journal)" in out, out
    assert "scheduler on" not in out, out


def _an_anchor(db_path) -> tuple[str, str]:
    """A real order id from the journal, and the account that placed it.

    Real rather than invented, because `/api/journal` derives the account, the
    underlying and the open date from the fills the anchor names, so an invented
    id is refused, which is behaviour with its own test below.
    """
    conn = connect(db_path)
    row = conn.execute(
        "SELECT ib_order_id, account_id FROM trades"
        " WHERE ib_order_id IS NOT NULL ORDER BY ib_order_id LIMIT 1"
    ).fetchone()
    conn.close()
    return str(row["ib_order_id"]), str(row["account_id"])


def test_the_journal_endpoint_derives_the_decisions_identity_from_the_fills(populated):
    """The account, the underlying and the open date are BROKER facts.

    So the form does not send them and cannot send them wrong. The entry is keyed
    on the account IBKR says placed the order, which is also what makes the key
    resolvable from a card that carries only an anchor.
    """
    anchor, account = _an_anchor(populated)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _, wrote = _post(base, "/api/journal", {"anchor": anchor, "entry_note": "n"})
    assert wrote["entry"]["key"][0] == account
    assert wrote["entry"]["underlying"], "no underlying was resolved from the fills"
    assert wrote["entry"]["opened_on"], "no open date was resolved from the fills"


def test_a_journal_write_with_no_anchor_is_refused(populated, conn):
    """The snapshot-only position: a decision with no fills to attach writing to.

    Named as such in the message, because "no anchor" is not a thing a reader did
    wrong. It is a position this journal holds only as a snapshot, so the route
    says what `journal.save` says of one, which names the fill an entry is filed
    under, not an order.
    """
    from optjournal import journal

    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, payload = _post(base, "/api/journal", {"lessons": "x"})
    with pytest.raises(Refused) as saved:
        journal.save(conn, None, values={"lessons": "x"}, underlying_symbol=None, opened_on=None)
    assert (status, payload["kind"]) == (400, "journal")
    assert payload["message"] == f"{saved.value} Nothing was saved.", payload


@pytest.mark.parametrize(("body", "status", "kind"), [
    ({"anchor": "9999999999", "lessons": "x"}, 409, "stale"),
    ({"anchor": "ANCHOR", "shows": "the card"}, 400, "journal"),
    ({"anchor": "ANCHOR", "shows": ["U0", "1"], "lessons": "x"}, 409, "stale"),
    ({"anchor": "ANCHOR", "plan": "take at 50%"}, 400, "journal"),
    ({"anchor": "ANCHOR", "followed_target": "true"}, 400, "journal"),
    ({"anchor": "ANCHOR", "followed_invalidation": "1"}, 400, "journal"),
    ({"anchor": "ANCHOR", "exit_trigger": "felt_wrong"}, 400, "journal"),
    ({"anchor": "ANCHOR", "lessons": "x" * (web.JOURNAL_BODY_LIMIT + 1)}, 413, "too-long"),
], ids=["unknown-anchor", "bad-shows", "stale", "unknown-field",
        "adherence", "adherence-flag", "trigger", "too-long"])
def test_every_refused_write_up_says_nothing_was_saved(populated, body, status, kind):
    """Every refusal of a write-up says "nothing was saved", and the page prints
    the sentence as sent. A page that searched for the words and added them where
    missing would double or drop them when one refusal is reworded.

    Refused rather than stored or coerced: a row keyed on an anchor no card
    carries is never rendered back, a field the table lacks is text never seen
    again, and a value outside an enumeration nulled would bend the adherence and
    trigger counts in the reassuring direction."""
    anchor, _account = _an_anchor(populated)
    sent = {**body, **({"anchor": anchor} if body.get("anchor") == "ANCHOR" else {})}
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        answered, reply = _post(base, "/api/journal", sent)
    assert (answered, reply["ok"], reply["kind"]) == (status, False, kind), reply
    assert reply["message"].count("Nothing was saved") == 1, reply


@pytest.mark.parametrize(("journal", "status", "kind"), [
    ("locked", 503, "locked"), ("read-only", 500, "database"), ("newer", 500, "newer"),
])
def test_a_write_up_the_journal_would_not_take_says_nothing_was_saved(
        populated, monkeypatch, journal, status, kind):
    """The write-up's one unit rolls back whatever it meets, so a journal another
    writer holds, one that cannot be written and one a newer optjournal stamped
    say so as the write-up's own refusals do, once."""
    from optjournal import db

    anchor, _account = _an_anchor(populated)
    held = connect(populated)
    files = [populated, *populated.parent.glob(f"{populated.name}-*")]
    if journal == "locked":
        monkeypatch.setattr(db, "BUSY_TIMEOUT_MS", 300)
        held.execute("BEGIN EXCLUSIVE")
    elif journal == "read-only":
        for path in files:
            os.chmod(path, 0o444)
    else:
        held.execute("INSERT INTO schema_version (version, applied_at) VALUES (?, 'later')",
                     (SCHEMA_VERSION + 1,))
        held.commit()
    try:
        with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
            said = _post(base, "/api/journal", {"anchor": anchor, "lessons": "x"})
    finally:
        for path in files:
            os.chmod(path, 0o644)
        held.rollback()
        held.close()
    assert (said[0], said[1]["kind"]) == (status, kind), said
    assert said[1]["message"].endswith(" Nothing was saved."), said
    assert said[1]["message"].count("Nothing was saved") == 1, said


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


def _saved_notes(anchor: str, reply: dict) -> list:
    """What a card's Save says of `reply`, by trades-view.js's own handler."""
    return _node_run([
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{T,tradesView}} from '{_static('trades-view.js')}';",
        f"S.state={{journal:{{entries:{{}},fields:{json.dumps(_journal_fields())}}}}};",
        "Object.assign(T,{jdraft:{},jrnl:null});",
        "globalThis.document={querySelector:()=>({value:''})};",
        "globalThis.addEventListener=globalThis.removeEventListener=()=>{};",
        f"globalThis.fetch=async()=>({{ok:true,json:async()=>({json.dumps(reply)})}});",
        "const notes=[], ctx={note:(text,kind)=>notes.push([kind,text]),draw(){},",
        "  load:async()=>{}};",
        f"await tradesView.actions.click['data-jsave']({{dataset:{{jsave:{json.dumps(anchor)}}}}},",
        "  {},ctx);",
        "console.log(JSON.stringify(notes));",
    ])


def test_a_cards_save_says_what_the_endpoint_says_it_stored(populated):
    """A write-up the endpoint stored reads written up, and one whose every field
    it emptied reads deleted, each by the page's Save over the endpoint's own
    reply: a reader told an entry is gone types it again."""
    anchor, _account = _an_anchor(populated)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        replies = [_post(base, "/api/journal", {"anchor": anchor, "lessons": said})[1]
                   for said in ("x", "")]
    assert [_saved_notes(anchor, reply) for reply in replies] == [
        [["ok", "Written up."]], [["ok", "Entry deleted: every field was empty."]]]


def test_every_route_refuses_a_body_it_will_not_read(tmp_path):
    """A body past its route's limit is 413 and one that is not a JSON object is
    400, on every POST route and before the route runs, so no route reads a
    body it refused as one with every field absent. No limit is past a journal
    entry's: `rfile.read` on a client-chosen Content-Length allocates as much as
    the limit lets through."""
    assert not [p for p, r in web.POST_ROUTES.items() if r.limit > web.JOURNAL_BODY_LIMIT]
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        host = base.removeprefix("http://")

        def send(path: str, length: int, body: bytes = b"") -> tuple[int, str]:
            status, reply = _raw(base, (
                f"POST {path} HTTP/1.1\r\nHost: {host}\r\nContent-Length: {length}\r\n"
                f"Content-Type: application/json\r\nConnection: close\r\n\r\n"
            ).encode() + body)
            return status, reply["kind"]

        for path, route in web.POST_ROUTES.items():
            assert send(path, route.limit + 1) == (413, "too-long"), path
            for bad in (b"{not json", b"[1, 2]", b'"text"'):
                assert send(path, len(bad), bad) == (400, "malformed"), (path, bad)
            assert send(path, -1) == (400, "malformed"), path


@pytest.mark.parametrize(("path", "body", "key"), [
    ("/api/watchlist", {"symbol": "NVDA", "action": 0}, "action"),
    ("/api/watchlist", {"action": "add", "symbol": ["NVDA"]}, "symbol"),
    ("/api/journal", {"anchor": 1241544513, "lessons": "kept"}, "anchor"),
    ("/api/links", {"pair": ["t:1", "t:2"], "unlink": "yes"}, "unlink"),
    ("/api/jobs/run", {"job": ["sync"]}, "job"),
    ("/api/settings/token", {"token": []}, "token"),
    ("/api/settings/tastytrade", {"client_secret": 5, "refresh_token": "r"}, "client_secret"),
    ("/api/install/import", {"source": {"path": "/tmp"}}, "source"),
    ("/api/settings", {"query_id": {}}, "query_id"),
    ("/api/settings", {"confirm_query_id": {}}, "confirm_query_id"),
    ("/api/settings", {"query_id": 5}, "query_id"),
    ("/api/settings", {"tiles": "net_pnl"}, "tiles"),
    ("/api/watchlist", {"action": "add", "symbol": "NVDA", "note": {}}, "note"),
    ("/api/watchlist", {"action": "add", "symbol": "NVDA", "alert_above": 0}, "alert_above"),
    ("/api/journal", {"anchor": ..., "lessons": {}}, "lessons"),
])
def test_a_field_sent_as_the_wrong_type_is_refused_not_read_as_empty(
        populated, monkeypatch, path, body, key):
    """Each route reads its body once, at the boundary, into what it takes. A field
    of the wrong type is a 400 naming it, before the route runs, never read as an
    empty or a default value, so nothing is written. An `action` of 0 would
    otherwise add the symbol, and a query id of `{}` clear the stored one."""
    from optjournal.settings import PAGE_KEYS

    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    body = {k: _an_anchor(populated)[0] if v is ... else v for k, v in body.items()}
    written = lambda state: (state["watchlist"], state["journal"]["entries"],  # noqa: E731
                             {k: state["settings"][k] for k in PAGE_KEYS})
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _post(base, "/api/settings", {"query_id": "7000001", "confirm_query_id": "7000002"})
        before = written(_get(base, "/api/state")[1])
        status, reply = _post(base, path, body)
        after = written(_get(base, "/api/state")[1])
    assert (status, reply["kind"]) == (400, "malformed"), reply
    assert f"`{key}`" in reply["message"], reply
    assert after == before


def test_an_over_long_entry_is_refused_rather_than_read_as_empty(populated):
    """The one place a size cap could DESTROY writing rather than reject it.

    A body read as `{}` would reach `journal.save` as an entry emptied of every
    field, which it deletes. So a body over the route's limit is refused before
    it is read, and the reply says nothing was saved, for a table whose rows
    cannot be re-derived from anything.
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
        shows = tapped["entry"]["key"]
        _post(base, "/api/journal", {"anchor": anchor, "shows": shows, "exit_trigger": "time"})
        _post(base, "/api/journal", {"anchor": anchor, "shows": shows, "lessons": "early"})
        _, state = _get(base, "/api/state")
    from optjournal.journal import FIELDS
    entry = state["journal"]["entries"][anchor]
    assert (entry["exit_trigger"], entry["lessons"]) == ("time", "early")
    assert all(entry[k] is None for k in FIELDS
               if k not in ("exit_trigger", "lessons")), entry


def test_the_lifecycle_cards_carry_the_anchor_the_journal_is_keyed_on(populated):
    """Without it the page has a journal it cannot attach to anything.

    Asserted against the state rather than against `position_groups` directly,
    because the payload is what the page reads and a key lost in serialization
    would pass a unit test on the grouping.
    """
    state = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))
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
    """The form the page draws from the journal block against `journal.FIELDS`, in
    the order the block sends them.

    The endpoint refuses a name the journal does not declare, so a box the page
    drew from anything else is text rejected on Save, and a field it left out is a
    column no reader can ever fill.
    """
    from optjournal.journal import FIELDS

    drawn = [name for names in _journal_form().values() for name in names]
    assert drawn == list(FIELDS)


def test_every_journal_field_says_which_moment_it_belongs_to():
    """Two sections, and membership is declared rather than sliced.

    Split by index, inserting a field would silently move the boundary, and a
    question meant for the close would appear at entry, asking a reader to answer,
    before the trade, whether they followed a plan they had not written yet.
    """
    form = _journal_form()
    assert list(form) == ["At entry", "At the close"]
    at_entry = set(form["At entry"])
    assert at_entry == {"plan_target", "plan_invalidation", "entry_note"}, (
        f"the entry section is {sorted(at_entry)}. Only what is known BEFORE the "
        "outcome belongs there -- that is what makes it worth reading afterwards"
    )


    # That the form's options are the payload's runs in tests/frontend/trades-view.test.mjs.


def _trades_html(lifecycles: list[dict], **view: Any) -> str:
    """trades-view.js's `trades()` over `lifecycles`, on 15 Oct 2026. `view` sets the
    list's state (`tshow`, `tsearch`)."""
    from optjournal.watchlist import rules_data

    state = {"tshow": "all", "tsearch": "", **view}
    return _node_run([
        f"import {{setClock}} from '{_static('format.js')}';",
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{T,trades}} from '{_static('trades-view.js')}';",
        "setClock({now:Date.parse('2026-10-15T15:00:00Z')/1000,today:'2026-10-15',zone:'America/New_York'});",
        f"Object.assign(S,{{type:null,state:{{lifecycles:{json.dumps(lifecycles)},",
        "  fx:{base:'EUR',quotes:[]},journal:{orphans:[],orphan_links:[]},replays:{},",
        f"  watch_rules:{json.dumps(rules_data())}}}}});",
        f"Object.assign(T,{{topen:new Set()}},{json.dumps(state)});",
        "console.log(JSON.stringify(trades()));",
    ])


def _trades_rows(lifecycles: list[dict], **view: Any) -> list[list[str]]:
    """The text of each position row's cells, or the empty row's sentence when no
    row matches."""
    html = _trades_html(lifecycles, **view)
    none = re.search(r'<td colspan="\d+" class="empty">([\s\S]*?)<button', html)
    if none:
        return [[re.sub(r"\s+", " ", none.group(1)).strip()]]
    return [[re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", cell)).strip()
             for cell in re.findall(r"<td[^>]*>([\s\S]*?)</td>", row)]
            for row in re.findall(r'<tr class="lrow[^>]*>([\s\S]*?)</tr>', html)]


def _journal_form() -> dict[str, list[str]]:
    """The write-up form trades-view.js draws on an open card: each section's heading
    and the fields it holds, in order."""
    from optjournal.watchlist import rules_data

    return _node_run([
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{T,trades}} from '{_static('trades-view.js')}';",
        "Object.assign(T,{tshow:'all',tsearch:'',topen:new Set(['7']),jrnl:'7',jdraft:{}});",
        f"Object.assign(S,{{type:null,state:{{watch_rules:{json.dumps(rules_data())},",
        "  fx:{base:'EUR',quotes:[]},replays:{},journal:{entries:{},",
        f"  fields:{json.dumps(_journal_fields())},triggers:[],adherence:[],orphans:[],",
        "  orphan_links:[]},",
        "  lifecycles:[{anchor:'7',",
        "  status:'closed',underlying:'GOOG',label:'Short put',links:[],events:[],",
        "  opened_at:'2026-09-24 10:00:00',closed_at:'2026-10-09 15:00:00'}]}});",
        "const form=trades().split('class=\"jform\"')[1];",
        "console.log(JSON.stringify(Object.fromEntries(form.split('<h3>').slice(1).map(sec=>",
        "  [sec.slice(0,sec.indexOf('</h3>')),",
        "   [...sec.matchAll(/id=\"j-([a-z_]+)\"/g)].map(m=>m[1])]))));",
    ])


def _journal_fields() -> list[dict]:
    """The write-up form as the journal block sends it."""
    from dataclasses import asdict

    from optjournal.journal import FORM

    return [asdict(f) for f in FORM]


def _lc(sym: str, status: str, opened: str, closed: str | None = None,
        unrealized: dict | None = None, *, days: int) -> dict:
    money = {"base": 100.0, "native": None, "ccy": None}
    return {"underlying": sym, "label": "Short put", "status": status,
            "opened_at": opened + " 10:00:00",
            "closed_at": closed and closed + " 15:00:00", "holding_days": days,
            "realized_pnl": money if status == "closed" else None,
            "return_pct": 40.0 if status == "closed" else None,
            "unrealized": unrealized, "anchor": f"{sym}@{opened}", "events": []}


_BOOK = [
    _lc("GOOG", "closed", "2026-09-24", "2026-10-09", days=15),
    _lc("CRWD", "open", "2026-10-14", days=1),
    _lc("SPX", "closed", "2026-09-28", "2026-09-28", days=0),
    _lc("TSLA", "open", "2025-04-04", unrealized={"base": -50.0, "native": None, "ccy": None},
        days=559),
    _lc("META", "closed", "2026-09-25", "2026-10-12", days=17),
]


def test_the_trades_list_is_one_row_per_position_open_ones_first():
    """One row per position, because fully drawn cards in open-date order run to
    thousands of pixels and bury a position closed yesterday among older ones.
    Open positions come first, newest opened first, then closed ones by their
    close. The dates use the page's short style, with the year only off this year,
    and the days held are the server's count, a day trade "same day". An open
    position with no mark says so."""
    rows = _trades_rows(_BOOK)
    assert [(r[0].lstrip("▸ "), r[2]) for r in rows] == [
        ("CRWD", "OPEN"), ("TSLA", "OPEN"),
        ("META", "CLOSED"), ("GOOG", "CLOSED"), ("SPX", "CLOSED")]
    by = {r[0].lstrip("▸ "): r for r in rows}
    assert by["CRWD"][3:] == ["since 14 Oct", "1 day", "—", "", "— no price yet"]
    assert by["TSLA"][3:5] == ["since 4 Apr '25", "559 days"]
    assert by["GOOG"][3:] == ["24 Sep to 9 Oct", "15 days", "+€100.00", "+40%", ""]
    assert by["SPX"][3:5] == ["28 Sep", "same day"]


def test_an_open_position_shows_the_mark_the_payload_sends_for_it(state):
    """The Trades list over the payload's own lifecycles: each open position the
    newest statement marked reads its unrealised figure, never "no price yet"."""
    open_rows = {r[0].lstrip("▸ "): r[-1] for r in _trades_rows(state["lifecycles"])
                 if r[2] == "OPEN"}
    assert open_rows == {"NVDA": "+€546.52", "SPY": "+€552.63"}


def test_a_lifecycle_counts_its_days_held_to_the_markets_day_while_open(populated, clock):
    """Calendar days from the first fill to the last close, a day trade 0, and to the
    server's market day while open: at 03:00 UTC on 2 November it is still
    1 November in New York, so an open card counts to the 1st."""
    clock["t"] = datetime(2026, 11, 2, 3, 0, tzinfo=UTC)
    lifecycles = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))["lifecycles"]
    day = lambda stamp: date.fromisoformat(stamp[:10])  # noqa: E731
    today = date(2026, 11, 1)
    assert {lc["status"] for lc in lifecycles} == {"open", "closed"}, "both kinds are needed"
    for lc in lifecycles:
        until = day(lc["closed_at"]) if lc["status"] == "closed" else today
        assert lc["holding_days"] == (until - day(lc["opened_at"])).days, lc["anchor"]


def test_the_trades_list_filters_by_status_and_symbol():
    """All, Open or Closed, and a symbol search, together."""
    names = lambda rows: [r[0].lstrip("▸ ") for r in rows]  # noqa: E731
    assert names(_trades_rows(_BOOK, tshow="closed")) == ["META", "GOOG", "SPX"]
    assert names(_trades_rows(_BOOK, tshow="open", tsearch=" crw ")) == ["CRWD"]
    assert _trades_rows(_BOOK, tshow="open", tsearch="goog") == [
        ["No open position matches “GOOG”."]]


def test_the_trades_lists_views_are_all_and_each_status_a_position_takes():
    """A view other than All shows the rows whose `status` is its key, a comparison
    the vocabulary check cannot see, so each key is one `LifecycleStatus` holds."""
    from typing import get_args

    from optjournal.strategies import LifecycleStatus

    views = re.findall(r'data-tshow="([^"]*)"', _trades_html(_BOOK))
    assert views[0] == "all" and sorted(views[1:]) == sorted(get_args(LifecycleStatus)), views


def test_the_web_api_cannot_turn_dev_mode_on(populated, monkeypatch):
    """The untrusted surface cannot set the privileged flag.

    This server has no authentication, so a page open in another tab can POST
    here. `dev` gates developer-only surfaces, so if `/api/settings` accepted it
    that page could flip it. `web._settings`, which reads the body, takes only
    `settings.PAGE_KEYS`, so `{dev:true}` is not a known setting, and the state
    it renders stays `dev:false`.

    Asserted through a real server, and both ways. The write is refused and the
    payload is unchanged, so an edit that honoured `dev` here would fail the
    second half even if it returned 200.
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
    it without a file, and it is off when nothing says otherwise."""
    monkeypatch.delenv("OPTJOURNAL_DEV", raising=False)
    off = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))
    assert off["dev"] is False

    monkeypatch.setenv("OPTJOURNAL_DEV", "1")
    on = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))
    assert on["dev"] is True


def test_the_footer_marks_dev_mode_only_when_it_is_on():
    """A visible marker whenever dev mode is on, so a dev never wonders, and never
    ships a screenshot not knowing. Off, the footer carries no marker.

    The marker is gated on the payload's own `dev`, not on anything the page
    decides, so it cannot disagree with the flag the server resolved.
    """
    def marked(dev: bool) -> list[str]:
        return _node_run([
            f"import {{render}} from '{(ROOT / 'tests' / 'frontend' / 'dom.mjs').as_uri()}';",
            f"import {{esc,shortDay}} from '{_static('format.js')}';",
            f"const S={{state:{{version:'0.6.0',db:'journal.db',dev:{json.dumps(dev)}}}}};",
            "const shell={collection:{through:null}};",
            "function freshNote(){return 'updated just now'}",
            "const $=sel=>document.querySelector(sel);",
            "render('<div id=\"foot\"></div>');",
            *_page_fns("renderFoot"),
            "renderFoot();",
            "console.log(JSON.stringify($('#foot').querySelectorAll('.devtag')"
            ".map(b=>b.textContent)));",
        ])

    assert marked(True) == ["dev mode"]
    assert marked(False) == [], "a friend's footer carries the dev marker"


def test_dev_mode_opens_the_diagnostics_block_rather_than_hiding_it(populated):
    """Dev mode opens the Advanced diagnostics by default rather than hiding them.
    It must not gate the whole block away, because a friend still wants to check whether a
    statement ingested."""
    state = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))
    friend, dev = _advanced(state), _advanced({**state, "dev": True})
    assert dev["tag"].endswith(" open>") and not friend["tag"].endswith(" open>"), (
        "the Advanced block is not opened by dev mode (or is hidden by it)")
    # The block itself is unconditional, so its content shows for everyone.
    assert friend["heading"] and dev["heading"]


# --------------------------------------------------------------------------
# POST /api/settings/token, the settings page storing a Flex token.
#
# The credential path, so these tests are written to a different standard than
# the rest of this file. Every one of them either proves the value goes where it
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
    import keyring

    wrote: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        keyring, "set_password",
        lambda service, account, token: wrote.append((service, account, token)),
    )
    return wrote


@pytest.mark.parametrize(("body", "problem"), [
    ({}, "it is empty"),
    ({"token": ""}, "it is empty"),
    ({"token": "   \n  "}, "it is empty"),
    ({"token": "1" * 129}, "it is 129 characters, and IBKR's tokens are under 128"),
    ({"token": "123456789012 345678901234"},
     "it has a space or line break inside it, which no request can carry"),
])
def test_the_token_endpoint_refuses_a_request_without_storing_anything(
    populated, monkeypatch, body, problem,
):
    """A refusal must leave the PREVIOUS token alone.

    The failure this rules out is the ugly one: a blank Save press overwriting a
    working token with an empty string, so the journal stops syncing because
    somebody clicked the wrong button. Hence a refusal, not a status with `present: false`.
    Nothing was written, so this reply knows nothing about what is stored, and
    saying `false` would send the reader off to re-enter a credential that is
    still there and still fine.
    """
    wrote = _no_keyring_writes(monkeypatch)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, payload = _post(base, "/api/settings/token", body)
    assert status == 400
    assert payload["ok"] is False
    assert payload["kind"] == "token"
    assert "present" not in payload, "a refusal says nothing of the stored token"
    # The command line's words too (`test_setup_refuses_a_token_that_cannot_be_one`).
    assert payload["message"] == (f"refusing to store this Flex token: {problem}. Copy it "
                                  f"again from {ibkr.TOKEN_PAGE}.")
    assert wrote == [], "a refused request still wrote to the keyring"


def test_the_token_endpoint_stores_a_pasted_token_stripped(populated, monkeypatch):
    """The happy path, and the whitespace is the interesting half.

    A token arrives pasted (out of Client Portal, into a browser field), and a
    paste carries a trailing newline often enough that IBKR rejecting the result
    as invalid would read, to the person who just pasted it correctly, as the
    token being wrong. The route strips what it reads, as cli.py's prompts do, and
    `keychain.write_token` strips again, so every way in stores the same token.
    """
    import getpass

    wrote = _no_keyring_writes(monkeypatch)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, payload = _post(base, "/api/settings/token",
                                {"token": "  123456789012345\n"})
    assert status == 200
    assert payload["ok"] is True
    assert payload["present"] is True
    assert payload["account"] == getpass.getuser()
    assert wrote == [("ibkr-flex-token", getpass.getuser(), "123456789012345")]
    assert f"stored for {getpass.getuser()}" in _token_line(payload)[1], (
        "the page reads the account off the reply the route sends")


def test_a_token_saved_over_a_rejected_one_stops_the_header_asking_for_it(
        tmp_path, monkeypatch, clock):
    """The header asks for a token while the newest run that sent one was refused
    over it. A token saved since is the reader's answer, so the header stops
    asking at once, not once the next run that spends a request has tried it,
    and asks again only over a run refused since the save."""
    from optjournal import install
    from optjournal.collection import reader_fix
    from optjournal.keychain import TokenRejected
    from optjournal.runner import outcome_of

    refused = outcome_of(TokenRejected("IBKR says your Flex token is expired"))
    asks = reader_fix(Cause.TOKEN_REJECTED, install.remedy())

    def refuse() -> None:
        with connect_migrated(db) as conn:
            add_run(conn, "sync", status="failed", detail=refused.detail,
                    cause=refused.cause)

    _no_keyring_writes(monkeypatch)
    clock["t"] = datetime(2026, 10, 21, 18, tzinfo=UTC)
    db = tmp_path / "j.db"
    with connect_migrated(db) as conn:
        add_statement(conn)
    refuse()
    said = []
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw",
                             query_id="7000001") as base:
        said.append(_get(base, "/api/pulse")[1]["collection"]["message"])
        clock["t"] += timedelta(minutes=1)
        assert _post(base, "/api/settings/token", {"token": "123456789012345"})[0] == 200
        said.append(_get(base, "/api/pulse")[1]["collection"]["message"])
        clock["t"] += timedelta(minutes=1)
        refuse()
        said.append(_get(base, "/api/pulse")[1]["collection"]["message"])
    assert [message == asks for message in said] == [True, False, True], said


def test_a_token_saved_after_the_query_id_starts_the_first_collection_again(
        tmp_path, monkeypatch, clock):
    """Settings filled top to bottom: the query id's save starts the first
    collection, whose sync finds no token. The token saved next is the reader's
    answer to that failure, so its save starts the first collection again, and
    the header waits for the first statement rather than saying the first sync
    failed."""
    import keyring

    from optjournal.runner import run_job

    stored: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(keyring, "get_password", lambda s, a: stored.get((s, a)))
    monkeypatch.setattr(keyring, "set_password",
                        lambda s, a, t: stored.__setitem__((s, a), t))
    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    clock["t"] = datetime(2026, 10, 21, 18, tzinfo=UTC)
    home = Home(tmp_path / "j.db", tmp_path / "raw")
    # One scheduler per save, neither started, so each holds only what its save asked.
    first, then = (scheduler.Scheduler(ctx=jobs.Context(home)) for _ in range(2))
    with web.serve_ephemeral(db_path=home.journal, archive_dir=home.archive,
                             collector=first) as base:
        assert _post(base, "/api/settings", {"query_id": "7000001"})[1]["collecting"]
    assert run_job(jobs.job_for(jobs.Role.SYNC), ctx=jobs.Context(home)).cause is (
        Cause.TOKEN_MISSING)
    ledger.heartbeat(home.journal, now=clock["t"])
    clock["t"] += timedelta(minutes=1)
    with web.serve_ephemeral(db_path=home.journal, archive_dir=home.archive,
                             collector=then) as base:
        reply = _post(base, "/api/settings/token", {"token": "123456789012345"})[1]
        header = _get(base, "/api/pulse")[1]["collection"]
    assert reply["message"] == ("Token stored in the OS keyring, and fetching from IBKR now,"
                                " which is the only thing that can confirm it works.")
    assert then.requested, "the token's save asked for nothing"
    assert (header["state"], header["message"]) == (
        "waiting", "Waiting for the first statement from IBKR."), header


@pytest.mark.parametrize("with_scheduler", [True, False])
def test_saving_the_query_id_starts_collecting_without_a_press_of_sync(
    tmp_path, monkeypatch, with_scheduler, quiet_clock
):
    """Saved, the query id starts the first collection on this server's
    scheduler, in order, so a new user's journal does not stay empty until they
    press Sync. With no scheduler the reply says so, and Sync is still the way.
    The clock stands where no job is due (`quiet_clock`), so nothing else runs."""
    import dataclasses

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv(HOME_ENV, str(home))
    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    monkeypatch.setattr(jobs, "JOBS", tuple(
        dataclasses.replace(job, run=lambda _x: jobs.Outcome("ok", "done"))
        for job in jobs.JOBS if job.role in jobs.FIRST_COLLECTION))
    db = tmp_path / "j.db"
    conn = connect_migrated(db)
    clock = scheduler.Scheduler(ctx=jobs.Context(Home(db, tmp_path / "raw")),
                           tick_s=3600) if with_scheduler else None
    # Bounds a hang only, because each wait ends when the scheduler says so.
    deadline = time.monotonic() + 60
    if clock:
        clock.start()
        # Past the loop's own check at its start, which found no query id. A save
        # that check saw too would be a second ask, which a second pass answers.
        while clock.ticks < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
    try:
        with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw",
                                 collector=clock) as base:
            status, reply = _post(base, "/api/settings", {"query_id": "7000001"})
        # Until the pass that took the save's request has run it.
        while clock and clock.requested and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        if clock:
            clock.stop()
    assert (status, reply["collecting"]) == (200, with_scheduler)
    ran = [r[0] for r in conn.execute("SELECT job FROM job_runs ORDER BY id")]
    first = [jobs.job_for(role).name for role in jobs.FIRST_COLLECTION]
    assert ran == (first if with_scheduler else [])


@pytest.mark.parametrize("why", ["signal", "restart"])
def test_a_save_once_the_server_is_stopping_promises_no_fetch(tmp_path, monkeypatch, why):
    """A stopping server starts no run (`_job_run`), so a query id or a token saved
    once its stop has begun asks its scheduler for nothing and says to press Sync,
    rather than that it is fetching from IBKR now."""
    import keyring

    monkeypatch.setattr(keyring, "set_password", lambda *_a: None)
    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    home = Home(tmp_path / "j.db", tmp_path)
    clock = scheduler.Scheduler(ctx=jobs.Context(home))
    with _stopping_server(tmp_path, _stopped(why), collector=clock) as (base, _):
        saved = _post(base, "/api/settings", {"query_id": "7000001"})
        stored = _post(base, "/api/settings/token", {"token": "123456789012345"})
    assert saved == (200, {"ok": True, "collecting": False})
    assert stored[1]["message"] == ("Token stored in the OS keyring. Press Sync to try it "
                                    "against IBKR, which is the only thing that can confirm "
                                    "it works.")
    assert not clock.requested, "a stopping server's scheduler was asked to collect"


def test_the_pulse_moves_only_when_a_write_changed_something(tmp_path, monkeypatch):
    """The open page reloads when `/api/pulse` answers a different stamp than the
    payload it holds, so the stamp must move when data changed and only then. A
    write that changed a row moves it. The ledger does not, whatever a run's
    status, nor its heartbeat, which beats every minute, nor a write that changed
    nothing, or an idle page would reload all day."""
    from optjournal.bars import upsert_bars
    from optjournal.db import write
    from optjournal.marketdata import Bar

    monkeypatch.setenv("OPTJOURNAL_QUERY_ID", "7000001")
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
        assert set(first) == set(get_type_hints(state_mod.Pulse)), first
        ledger.heartbeat(db, now=datetime.now(UTC))
        add_run(conn, "market", status="nothing", detail="0 event(s)")
        add_run(conn, "sync", status="failed",
                        detail="FlexBusy (retried by itself): 1019")
        add_run(conn, "bars_daily", status="ok", detail="12 bar(s)")
        with write(db):
            pass
        assert pulse()["stamp"] == first["stamp"], "nothing new, and the page reloaded"
        with write(db) as unit:
            upsert_bars(unit, conid="C1", symbol="AAA", bar_size="1d", source="yahoo",
                        bars=[Bar(ts=1786100000, open=1.0, close=1.0)])
        assert pulse()["stamp"] != first["stamp"], "new bars, and the page kept the old"


@pytest.mark.parametrize("command", ["ingest", "watch", "confirms"])
def test_every_way_data_arrives_moves_the_pages_stamp(tmp_path, monkeypatch, command):
    """An open page reloads when `/api/pulse` answers a new stamp, so a write
    that records no run moves it as much as a job's. `optjournal ingest` and
    `watch` write without one, `confirms` with one, and a page left open must not
    keep the figures it had loaded."""
    from conftest import DEMO_STATEMENT
    from test_confirms import CONFIRM_XML

    from optjournal import cli, marketdata
    from optjournal.flex import FetchResult
    from optjournal.marketdata import Quote
    from optjournal.state import pulse_state

    db, raw = tmp_path / "j.db", tmp_path / "raw"
    conn = connect_migrated(db)
    add_statement(conn)                 # the base currency a confirm converts to
    conn.commit()
    conn.close()

    def fetch_confirms(_query_id, *, archive_dir, **_kw):
        archive_dir.mkdir(parents=True, exist_ok=True)
        path = archive_dir / "confirm-20260924.xml"
        path.write_text(CONFIRM_XML, encoding="utf-8")
        return FetchResult(raw_path=path, raw_bytes=path.stat().st_size)

    monkeypatch.setattr(jobs, "fetch_confirms", fetch_confirms)
    monkeypatch.setattr(marketdata, "fetch_quote", lambda symbol, **_k: Quote(
        price=0.8795, at=0, previous_close=None))

    def stamp() -> str:
        return pulse_state(ServeConfig(Home(db, raw), query_id=None))["stamp"]

    before = stamp()
    argv = {"ingest": ["ingest", str(DEMO_STATEMENT)], "watch": ["watch", "NVDA"],
            "confirms": ["confirms", "777", "--archive", str(raw)]}[command]
    assert cli.main([*argv, "--db", str(db)]) == 0
    assert stamp() != before, (
        f"`optjournal {command}` wrote, and an open page kept the figures it had")


#: The server's instant in `_pulse`, which the page's "checked" time is of.
_PULSE_NOW = 1792000000


def _pulse(state: dict, reply: dict | None) -> dict:
    """The page's own `pulse` against `reply` (None: the request failed), from a
    page holding `state`. Reports what it did: reloaded, redrew, or neither."""
    answer = ("throw new TypeError('Failed to fetch');" if reply is None
              else f"return {{ok:true,json:async()=>({json.dumps(reply)})}};")
    return _node_run([
        f"import {{readerClock,serverNow,setClock}} from '{_static('format.js')}';",
        # The server's instant, and a browser clock that disagrees with it.
        f"setClock({{now:{_PULSE_NOW}}}); Date.now=()=>0;",
        f"const S={{state:{json.dumps(state)}}};",
        "const shell={pulseAt:0,checkedAt:null,",
        f"  collection:{json.dumps(state.get('collection') or {})}}};",
        "let loads=0, draws=0;",
        "const document={visibilityState:'visible',activeElement:null};",
        "const nodes={'#fresh':{textContent:''}}; const $=sel=>nodes[sel]||null;",
        "async function load(){loads++;} function draw(){draws++;}",
        f"const fetch=async()=>{{{answer}}};",
        *_page_fns("keepPlace", "freshNote", "pulse"),
        "await pulse();",
        "console.log(JSON.stringify({loads,draws,collection:shell.collection,",
        "  fresh:nodes['#fresh'].textContent}));",
    ])


def _tick(collection: dict, *, since_pulse_ms: int, visible: bool = True,
          shown: bool = False, payload: bool = True, since_read_ms: int = 0,
          runs: tuple[int, ...] = ()) -> list[str]:
    """The shell's own polls through the page's one `runPolls`, on a tick (or on
    coming back to the tab when `shown`), from a page whose collection status is
    `collection`, whose last pulse was `since_pulse_ms` ago and whose last read
    `since_read_ms` ago, holding a payload or, not `payload`, none, and which
    follows the runs `runs`. Reports what ran."""
    return _node_run([
        f"import {{runPolls}} from '{_static('state.js')}';",
        "Date.now=()=>1e9;",
        f"globalThis.document={{visibilityState:'{'visible' if visible else 'hidden'}'}};",
        f"const S={{state:{'{}' if payload else 'null'}}};",
        f"const shell={{pulseAt:1e9-{since_pulse_ms},readAt:1e9-{since_read_ms},",
        f"  collection:{json.dumps(collection)},runs:new Set({json.dumps(list(runs))})}};",
        "const ran=[]; function pulse(){ran.push('pulse');} function load(){ran.push('load');}",
        "function pollRun(id){ran.push(`run ${id}`);}",
        "function keepPlace(f){return f();}",
        _page_const("PULSE_MS"), _top_const("SHELL_POLLS"),
        f"runPolls([SHELL_POLLS],{json.dumps(shown)},{{}});",
        "console.log(JSON.stringify(ran));",
    ])


def test_the_open_page_follows_the_server_without_a_refresh_button():
    """A page left open overnight must not show yesterday's trades after the noon
    sync, nor keep the dot it loaded with through a failure. It asks `/api/pulse`
    once a minute. A new stamp reloads, and so does a new collection status, which
    the page takes from the payload with the scheduler block Settings draws, and
    nothing new only updates "checked"."""
    ok = {"state": "ok", "message": "Up to date.", "fix": None, "through": "2026-10-05"}
    behind = {**ok, "state": "behind", "message": "Statements end 2026-10-01."}
    held = {"stamp": "7", "collection": ok}
    assert _pulse(held, {"stamp": "8", "collection": ok})["loads"] == 1
    same = _pulse(held, {"stamp": "7", "collection": ok})
    assert (same["loads"], same["draws"]) == (0, 0)
    # The reader's own time of the server's instant, whatever the browser's clock says.
    assert same["fresh"] == "checked " + datetime.fromtimestamp(_PULSE_NOW).strftime("%H:%M")
    moved = _pulse(held, {"stamp": "7", "collection": behind})
    assert (moved["loads"], moved["draws"], moved["collection"]) == (1, 0, ok), moved
    # A pulse that could not reach the server leaves the page as it is.
    assert _pulse(held, None) == {"loads": 0, "draws": 0, "collection": ok, "fresh": ""}
    # Checked once a minute while visible, and on coming back to the tab; a hidden
    # tab asks nothing, and catches up when it is shown again.
    assert _tick(ok, since_pulse_ms=60000) == ["pulse"]
    assert _tick(ok, since_pulse_ms=30000) == []
    assert _tick(ok, since_pulse_ms=30000, shown=True) == ["pulse"]
    assert _tick(ok, since_pulse_ms=60000, visible=False) == []
    assert _tick(ok, since_pulse_ms=60000, visible=False, shown=True) == []


def test_a_page_holding_no_payload_reads_it_again_as_often_as_it_would_pulse():
    """A first read that failed (the server was restarting, say) or a payload the
    page could not draw leaves nothing to draw from. The page reads again each
    minute while visible and on coming back to the tab, until a read lands, and
    pulses only once it holds a payload whose stamp a pulse can compare."""
    busy = {"state": "ok", "busy": True}
    assert _tick(busy, since_pulse_ms=60000, payload=False, since_read_ms=60000) == ["load"]
    assert _tick(busy, since_pulse_ms=60000, payload=False, since_read_ms=30000) == []
    assert _tick(busy, since_pulse_ms=0, payload=False, since_read_ms=0, shown=True) == ["load"]
    assert _tick(busy, since_pulse_ms=0, payload=False, since_read_ms=60000, visible=False) == []


def test_sync_cannot_be_pressed_with_no_payload_to_name_its_job():
    """Sync runs the job the payload's jobs block names for it, so with no payload
    in hand, before the first read lands or after one the page could not draw, it
    is drawn disabled, and the next drawn payload hands it back."""
    button = re.search(r'<button\b[^>]*\bid="sync"[^>]*>', page_html())
    assert button is not None and re.search(r"\sdisabled[\s>]", button.group(0)), button
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const S={state:null};",
        "const nodes={'#body':{innerHTML:''},'#sync':{disabled:false}}; const $=sel=>nodes[sel];",
        *_page_fns("appBanners", "bareBanners"),
        "bareBanners();",
        "console.log(JSON.stringify(nodes['#sync'].disabled));",
    ])
    assert out is True
    # Nor does the cooldown an earlier payload drew hand it back when it ends.
    start = 1792000000
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        f"let now={start}; const S={{state:null}}, serverNow=()=>now, timers=[];",
        "const setTimeout=(f,ms)=>timers.push([now+ms/1000,f]);",
        "const clearTimeout=()=>{timers.length=0;}, COLLECT_DOT={}, jobFor=()=>({job:'sync'});",
        "const nodes={'#body':{innerHTML:''},",
        "  '#sync':{disabled:false,title:'',classList:{add(){},remove(){}}}};",
        "const $=sel=>nodes[sel];",
        *_page_fns("appBanners", "bareBanners", "cooldownLeft", "drawSync"),
        f"drawSync({json.dumps({'sync': {'cooldown_ends': start + 125}, 'collection': {}})});",
        "bareBanners();",
        "while(timers.length){const [at,f]=timers.shift(); now=at; f();}",
        "console.log(JSON.stringify(nodes['#sync'].disabled));",
    ])
    assert out is True


def test_a_run_a_press_found_in_flight_is_followed_on_the_shells_ticker():
    """The runs the page follows are the shell's (`shell.runs`), each polled on its
    one ticker while the page is visible, beside its own polls, so a follow lives
    in one place and a hidden tab asks nothing for it."""
    ok = {"state": "ok", "message": "Up to date.", "fix": None, "through": "2026-10-05"}
    assert _tick(ok, since_pulse_ms=30000, runs=(7, 9)) == ["run 7", "run 9"]
    assert _tick(ok, since_pulse_ms=60000, runs=(7,)) == ["pulse", "run 7"]
    assert _tick(ok, since_pulse_ms=30000) == []
    assert _tick(ok, since_pulse_ms=30000, runs=(7,), visible=False) == []


def test_the_sync_button_is_named_what_every_sentence_sending_a_reader_to_it_says():
    """The header's sync button is a glyph whose title the page rewrites with the
    collection state, so a reader told to press it finds it by its accessible
    name: "Sync", which the server's replies, `optjournal serve` and `--help`
    call it."""
    button = re.search(r'<button\b[^>]*\bid="sync"[^>]*>', page_html())
    assert button is not None and 'aria-label="Sync"' in button.group(0), button


def test_the_page_names_the_nav_section_as_the_query_editor_does(state):
    """The Flex query editor calls the section `Gain % of Net Liq` needs "Net
    Asset Value (NAV) in Base", the name the README's table of sections gives it,
    so the page's two sentences telling a reader to enable it, the Gain tile of a
    journal with no net liquidation value and the note in Settings, say that name,
    not the statement file's element name."""
    section = "Net Asset Value (NAV) in Base"
    assert f"| {section} (named Equity Summary in Base" in (ROOT / "README.md").read_text(
        encoding="utf-8")
    without = {**state, "stats": {**state["stats"], "net_liq_base": None},
               "settings": {**state["settings"],
                            "tiles": ["gain", "net_pnl", "trades", "win_rate"]}}
    drawn = _node_run([
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{setClock}} from '{_static('format.js')}';",
        f"import {{dashboard}} from '{_static('dashboard-view.js')}';",
        f"import {{settingsView}} from '{_static('settings-view.js')}';",
        f"S.state={json.dumps(without)}; setClock(S.state.clock);",
        "console.log(JSON.stringify([dashboard(), settingsView.render()]));",
    ])
    for html in drawn:
        text = " ".join(re.sub(r"<[^>]+>", " ", html).split())
        assert section in text and "Equity Summary" not in text, text


def test_the_sync_button_comes_back_the_moment_its_cooldown_ends_with_nothing_new():
    """The cooldown runs down with the clock alone, from the instant it ends that
    the payload sends. So the page draws Sync again by itself, with no pulse and
    no reload, each time its tooltip would count another minute, and at the
    instant the cooldown ends, when it can be pressed again."""
    start = 1792000000
    drawn = _node_run([
        "const b={disabled:false,title:'',classList:{add(){},remove(){}}};",
        f"let now={start}; const $=()=>b, serverNow=()=>now, timers=[];",
        "const setTimeout=(f,ms)=>timers.push([now+ms/1000,f]);",
        "const clearTimeout=()=>{timers.length=0;};",
        "const shell={collection:{}}, COLLECT_DOT={}, seen=[], jobFor=()=>({job:'sync'});",
        f"const said=()=>seen.push([now-{start},b.disabled,"
        "b.title.match(/Cooldown: (\\d+)m/)?.[1]??null]);",
        *_page_fns("cooldownLeft", "drawSync"),
        f"drawSync({json.dumps({'sync': {'cooldown_ends': start + 125}, 'collection': {}})});",
        "said();",
        "while(timers.length){const [at,f]=timers.shift(); now=at; f(); said();}",
        "console.log(JSON.stringify(seen));",
    ])
    assert drawn == [[0, True, "3"], [5, True, "2"], [65, True, "1"], [125, False, None]], drawn


def test_the_sync_button_counts_the_cooldown_down_from_the_payloads_end(populated):
    """A fetch a minute ago: the payload names the instant its cooldown ends, and
    the page's own `drawSync` holds Sync back until the server's clock reaches
    it, whatever minute the page was loaded in."""
    from optjournal.config import FETCH_STATE

    archive = populated.parent / "raw"
    fetched = datetime(2026, 10, 21, 17, 59, tzinfo=UTC)
    archive.mkdir(parents=True, exist_ok=True)
    (archive / FETCH_STATE).write_text(
        json.dumps({"7000001": {"last_fetch": fetched.isoformat()}}), encoding="utf-8")
    sync = build_state(ServeConfig(Home(populated, archive), query_id="7000001"))["sync"]
    ends = int(fetched.timestamp()) + ibkr.ACTIVITY.cooldown_s
    assert sync["cooldown_ends"] == ends

    def pressable(now: int) -> dict:
        return _node_run([
            "const b={disabled:false,title:'',classList:{add(){},remove(){}}};",
            f"const $=()=>b, serverNow=()=>{now}, armed=[];",
            "const setTimeout=(f,ms)=>armed.push(ms), clearTimeout=()=>{};",
            "const shell={collection:{}}, COLLECT_DOT={}, jobFor=()=>({job:'sync'});",
            *_page_fns("cooldownLeft", "drawSync"),
            f"drawSync({json.dumps({'sync': sync, 'collection': {}})});",
            "console.log(JSON.stringify({disabled:b.disabled,title:b.title,armed}));",
        ])

    held = pressable(ends - 14 * 60)
    assert (held["disabled"], held["armed"]) == (True, [60000]), held
    assert held["title"].startswith("Cooldown: 14m left"), held
    assert pressable(ends) == {"disabled": False, "armed": [],
                               "title": "Fetch from IBKR now (spends one request)."}


def test_a_server_with_no_scheduler_reports_collection_off(tmp_path, monkeypatch):
    """`serve --no-scheduler` on a journal a scheduler once fed: the old heartbeat
    is stale, and the server, which knows it runs none, says "off" rather than
    "stopped answering, restart". `serve_ephemeral` is that server, whatever the
    journal it serves: a test served one never fires a real IBKR fetch."""
    monkeypatch.setenv("OPTJOURNAL_QUERY_ID", "7000001")
    db = tmp_path / "j.db"
    ledger.heartbeat(db, now=datetime.now(UTC) - timedelta(days=2))
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        status, state = _get(base, "/api/state")
    assert status == 200 and state["scheduler"]["ever_ran"] is True
    assert state["scheduler"]["scheduled"] is False, state["scheduler"]
    assert state["collection"]["state"] == "off", state["collection"]


class _EndsWhenAsked:
    """A collector holding one requested sync, which starts and ends the moment it
    is asked whether it holds one, the latest the run can end and still be the
    reply's to tell. It ends needing the reader, so the reply says so or not."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn, self.holds = conn, True

    @property
    def requested(self) -> bool:
        if self.holds:
            add_run(self.conn, "sync", status="failed", cause="token_missing",
                    detail="No keyring entry")
            self.holds = False
        return self.holds


@pytest.mark.parametrize("read", ["state", "pulse"])
def test_a_requested_run_that_ends_while_the_reply_is_built_is_in_the_reply(
    tmp_path, monkeypatch, read,
):
    """The page follows collection while the reply says it is busy or requested,
    and believes the reply once it says neither. A requested run that starts and
    ends between a read of the job rows and a read of the request would give
    neither and no run, so the page would stop following over a status the run
    had already changed ("waiting" for a sync that failed for want of a token),
    until the next pulse. So the request is read before the job rows."""
    from optjournal.collection import READER_FIXES

    monkeypatch.setenv("OPTJOURNAL_QUERY_ID", "7000001")
    db = tmp_path / "j.db"
    ledger.heartbeat(db, now=datetime.now(UTC))
    cfg = ServeConfig(Home(db, tmp_path / "raw"), query_id=None,
                      collector=_EndsWhenAsked(connect_migrated(db)))
    reply = build_state(cfg) if read == "state" else state_mod.pulse_state(cfg)
    seen = reply["collection"]
    assert (seen["state"], seen["requested"], seen["message"]) == (
        "attention", False, READER_FIXES[Cause.TOKEN_MISSING]), seen


@pytest.mark.parametrize("journal", ["demo", "unconfigured", "stalled", "fed by hand"])
def test_the_pulse_answers_the_collection_status_the_payload_does(tmp_path, monkeypatch,
                                                                 journal):
    """The open page reloads when the pulse's collection status differs from the
    one it loaded, so for one journal at one moment the two say the same, whatever
    state it is in and whether its server runs a scheduler."""
    from optjournal import synthetic
    from optjournal.scheduler import STALLED_AFTER_S

    monkeypatch.setenv("OPTJOURNAL_QUERY_ID", "7000001")
    if journal == "unconfigured":
        monkeypatch.delenv("OPTJOURNAL_QUERY_ID")
    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        if journal == "demo":
            add_statement(conn, account_id=synthetic.DEMO_ACCOUNT, from_date="2025-06-02")
        conn.commit()
    home = Home(db, tmp_path / "raw")
    if journal in ("stalled", "fed by hand"):
        # A scheduler fed it once, and has not since.
        ledger.heartbeat(db, now=datetime.now(UTC) - timedelta(seconds=STALLED_AFTER_S + 60))
    collector = (None if journal == "fed by hand"
                 else scheduler.Scheduler(ctx=jobs.Context(home), tick_s=3600))
    cfg = ServeConfig(home, query_id=None, collector=collector)
    loaded = build_state(cfg)["collection"]
    named = {"fed by hand": "off", "unconfigured": "setup"}.get(journal, journal)
    assert loaded["state"] == named, loaded
    assert state_mod.pulse_state(cfg)["collection"] == loaded


@pytest.mark.parametrize(("path", "body", "query_id", "collects"), [
    # The control: a token saved with a query id in force collects.
    ("/api/settings/token", {"token": "123456789012345"}, "7000001", True),
    # A token with no query id yet: the sync would only record a failure the
    # reader has not caused, halfway through setup.
    ("/api/settings/token", {"token": "123456789012345"}, None, False),
    # A save that is not the query id (the tiles) has nothing to start.
    ("/api/settings", {"tiles": None}, "7000001", False),
])
def test_only_a_save_that_completes_setup_asks_for_a_collection(
    tmp_path, monkeypatch, path, body, query_id, collects
):
    """`collecting` is a promise to the reader that a fetch is on its way, and a
    request to the scheduler that spends one. Each refusal here is a fetch that
    would have been asked of IBKR, or a failure recorded, for nothing."""

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv(HOME_ENV, str(home))
    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    if query_id:
        monkeypatch.setenv("OPTJOURNAL_QUERY_ID", query_id)
    _no_keyring_writes(monkeypatch)
    db = tmp_path / "j.db"
    # Not started: what a save asked for stays queued where this can read it.
    clock = scheduler.Scheduler(ctx=jobs.Context(Home(db, tmp_path / "raw")))
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw",
                             collector=clock) as base:
        status, reply = _post(base, path, body)
    assert status == 200, reply
    assert ("fetching from IBKR now" in reply.get("message", "")) is collects, reply
    # Whether the save asked, read without running it: a running loop would spend
    # the requests, and queues an empty journal's first collection by itself.
    assert clock.requested is collects


@pytest.mark.parametrize("scheduled", [True, False])
def test_a_token_saved_before_the_query_id_says_whether_collection_follows(
    tmp_path, monkeypatch, scheduled
):
    """Saving the query id next starts collection only on a server that runs a
    scheduler (`_collect_now`); one that runs none (`--no-scheduler`, the demo)
    starts nothing by itself, so the reply does not promise it."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv(HOME_ENV, str(home))
    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    _no_keyring_writes(monkeypatch)
    db = tmp_path / "j.db"
    clock = scheduler.Scheduler(ctx=jobs.Context(Home(db, tmp_path / "raw"))) if scheduled else None
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw",
                             collector=clock) as base:
        status, reply = _post(base, "/api/settings/token", {"token": "123456789012345"})
    assert status == 200, reply
    assert ("collection starts by itself" in reply["message"]) is scheduled, reply["message"]


@pytest.mark.parametrize("query_id", [None, "7000001"])
def test_a_token_saved_in_the_demo_is_told_the_demo_never_tries_it(
    tmp_path, monkeypatch, query_id
):
    """The demo journal holds Sync back and collects nothing, so a token saved
    there is told why, with or without a query id, rather than to press Sync or
    to save the id."""
    from optjournal import synthetic
    from optjournal.synthetic import DEMO_REFUSAL

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv(HOME_ENV, str(home))
    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    if query_id:
        monkeypatch.setenv("OPTJOURNAL_QUERY_ID", query_id)
    _no_keyring_writes(monkeypatch)
    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        add_statement(conn, account_id=synthetic.DEMO_ACCOUNT, from_date="2025-06-02")
        conn.commit()
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        status, reply = _post(base, "/api/settings/token", {"token": "123456789012345"})
    assert (status, reply["message"]) == (
        200, f"Token stored in the OS keyring, but {DEMO_REFUSAL}"), reply


@pytest.mark.parametrize("path, body", [
    ("/api/settings", {"query_id": "7000001"}),
    ("/api/settings/token", {"token": "123456789012345"}),
])
@pytest.mark.parametrize("journal", ["holds a statement", "failed its sync a minute ago"])
def test_a_save_asks_for_the_first_collection_only_when_a_start_would(
    tmp_path, monkeypatch, path, body, journal,
):
    """One rule decides whether a journal's first collection starts, whichever
    of the three asks: a start, a saved token, a saved query id. A journal that
    holds a statement has had it, and a sync that failed a minute ago (a
    mistyped id) is not asked again on every save, as a restart does not ask it:
    a refusal stamps no cooldown, so each ask spends an IBKR request."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv(HOME_ENV, str(home))
    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    _no_keyring_writes(monkeypatch)
    db = tmp_path / "j.db"
    web.prefs.update(Home(db, tmp_path / "raw"), query_id="7000001")
    conn = connect_migrated(db)
    if journal == "holds a statement":
        add_statement(conn)
        conn.commit()
    else:
        add_run(conn, "sync", status="failed",
                detail="FlexError: Flex API Error 1014: Query is invalid.")
    clock = scheduler.Scheduler(ctx=jobs.Context(Home(db, tmp_path / "raw")))
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw",
                             collector=clock) as base:
        status, reply = _post(base, path, body)
    assert status == 200 and "fetching from IBKR now" not in reply.get("message", ""), reply
    assert clock.requested is False


def test_storing_a_token_never_echoes_it_back(populated, monkeypatch):
    """The reply is read by a browser and kept in devtools history.

    Nothing about a save needs the value, so the reply must not carry it, not in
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

    This journal logs generously and the log is long-lived, so the one thing the
    token endpoint must never do is mention its input. The account name it may
    log, and does, because that tells a reader which keyring entry to look at.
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
    """A keychain waiting on an unlock blocks the call.

    Unbounded, the request stays open with no reply and the Save button spins
    until the tab is closed. So the write has a deadline
    (`keychain.KEYRING_SAVE_TIMEOUT_S`), and the timeout says nothing was stored,
    as a refusal, not a status, because a call that never returned cannot report
    what is in the keyring.

    The deadline is shortened here rather than the sleep lengthened, because the
    point is that the handler gives up, not how long four seconds takes.
    """
    import keyring

    # Gated rather than a sleep, because a write still running after the test would
    # finish inside a later one, and a finished write moves what reads do.
    release = threading.Event()
    monkeypatch.setattr(web, "KEYRING_SAVE_TIMEOUT_S", 0.05)
    monkeypatch.setattr(
        keyring, "set_password",
        lambda service, account, token: release.wait(5),
    )
    try:
        with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
            status, payload = _post(base, "/api/settings/token", {"token": "12345"})
    finally:
        _drain(release)
    assert status == 503
    assert payload["ok"] is False
    assert payload["kind"] == "keyring"
    assert "present" not in payload
    assert "Nothing was stored" in payload["message"]


def test_saves_against_a_keychain_that_never_answers_hold_one_write(
    tmp_path, monkeypatch,
):
    """A keychain waiting on an unlock never lets a write finish, so a thread per
    Save would leave one stuck thread per click. A Save waits, inside its own
    deadline, for the write still in flight, and says the keyring did not
    answer."""
    import keyring

    release = threading.Event()
    asked: list[str] = []

    def stuck(service, account, token):
        asked.append(token)
        release.wait(5)

    monkeypatch.setattr(web, "KEYRING_SAVE_TIMEOUT_S", 0.05)
    monkeypatch.setattr(keyring, "set_password", stuck)
    try:
        with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
            replies = [_post(base, "/api/settings/token", {"token": "123456789012"})
                       for _ in range(5)]
            writes = sum(t.name == "keyring-write" for t in threading.enumerate())
    finally:
        _drain(release)
    assert {(status, reply["kind"]) for status, reply in replies} == {(503, "keyring")}
    assert (len(asked), writes) == (1, 1)
    assert all("did not answer" in reply["message"] for _status, reply in replies)


def _get_as(base: str, path: str, **headers: str) -> tuple[int, dict]:
    """`_get` with request headers of our choosing, such as `Sec-Fetch-Site`."""
    import urllib.error
    import urllib.request

    request = urllib.request.Request(f"{base}{path}", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
def test_a_get_from_another_site_is_refused_before_it_does_any_work(
    tmp_path, monkeypatch, site,
):
    """`/api/quotes` spends Yahoo, tastytrade and Nasdaq requests and writes the
    journal, and the two settings checks wake the keyring, so an `<img src>` on
    any page could trigger them. The browser labels such a request with
    `Sec-Fetch-Site`, and only this server's own pages (`same-origin`) and a
    typed URL (`none`) may use the API. `same-site` is refused too, because another
    port on 127.0.0.1 is the same site and a different origin."""
    import keyring

    touched: list[str] = []
    monkeypatch.setattr(keyring, "get_password",
                        lambda service, account: touched.append("keyring"))
    feeds = replace(Feeds.offline(), quote=lambda symbol, **_: touched.append("quote"),
                    ranks=lambda symbols: touched.append("tastytrade"))
    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        conn.execute("INSERT INTO watchlist (symbol, added_at) VALUES ('AMD', 'x')")
        conn.commit()
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path, feeds=feeds) as base:
        for path in ("/api/quotes", "/api/settings/token", "/api/settings/tastytrade",
                     "/api/state", "/api/update", "/api/jobs/run?id=1"):
            status, reply = _get_as(base, path, **{"Sec-Fetch-Site": site})
            assert (status, reply["kind"]) == (403, "origin"), path
    assert touched == [], f"a refused request still did its work: {touched}"


@pytest.mark.parametrize("site", ["same-origin", "none", None])
def test_the_pages_own_gets_and_non_browsers_are_served(tmp_path, monkeypatch, site):
    """The other direction: the page's fetches, a typed URL, and curl."""
    import keyring

    monkeypatch.setattr(keyring, "get_password", lambda service, account: "tok")
    headers = {} if site is None else {"Sec-Fetch-Site": site}
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        status, reply = _get_as(base, "/api/settings/token", **headers)
    assert (status, reply["present"]) == (200, True)


def test_a_keychain_past_the_read_deadline_is_unreadable_not_absent(
    tmp_path, monkeypatch,
):
    """A keychain that has not answered by the deadline says nothing of whether a
    token is stored, usually because an unlock prompt waits, so the check answers
    neither present nor absent: `present: false` would send the reader to paste a
    token the keychain probably holds."""
    import keyring

    release = threading.Event()
    monkeypatch.setattr(web, "KEYRING_CHECK_TIMEOUT_S", 0.1)
    monkeypatch.setattr(keyring, "get_password",
                        lambda service, account: release.wait(10) and "tok")
    try:
        with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
            status, reply = _get(base, "/api/settings/token")
    finally:
        _drain(release)
    assert (status, reply.get("present")) == (200, None), reply
    assert "did not answer" in reply["message"]


def test_a_stored_value_that_cannot_be_a_token_is_present_and_unusable(
    tmp_path, monkeypatch, caplog,
):
    """A value the keyring returns that is no token at all (`token_problem`) is
    present and unusable, and the reply says why, because there is a value to replace,
    not a dialog to look for, so it is not logged as the keyring unreadable."""
    import keyring

    monkeypatch.setattr(keyring, "get_password", lambda service, account: "123456 789012")
    with caplog.at_level("WARNING"):
        with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
            status, reply = _get(base, "/api/settings/token")
    assert (status, reply["ok"], reply["present"], reply.get("usable")) == (
        200, True, True, False), reply
    assert "cannot be one: it has a space or line break inside it" in reply["message"]
    assert "keyring unreadable" not in caplog.text


@pytest.mark.parametrize("scheduled", [True, False])
def test_a_journal_with_no_query_id_is_told_what_saving_starts_only_where_it_is_true(
    tmp_path, monkeypatch, scheduled,
):
    """Whether saving the token and the query id starts collection is whether this
    server runs a scheduler (`serve --no-scheduler` runs none), so the setup
    state says which, and the Settings panel under its banner promises nothing
    of its own."""
    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    db = tmp_path / "j.db"
    home = Home(db, tmp_path / "raw")
    state = build_state(ServeConfig(home, query_id=None, collector=scheduler.Scheduler(
        ctx=jobs.Context(home), tick_s=3600) if scheduled else None))
    said = state["collection"]["message"]
    assert (state["collection"]["state"], "starts by itself" in said) == ("setup", scheduled), said
    panel = _node_run([
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{setClock}} from '{_static('format.js')}';",
        f"import {{settingsView}} from '{_static('settings-view.js')}';",
        f"S.state={json.dumps(state)}; setClock(S.state.clock);",
        "console.log(JSON.stringify(settingsView.render()));",
    ])
    text = " ".join(re.sub(r"<[^>]+>", " ", panel).split())
    assert not re.search(r"(?i)collection starts|starts collecting|a save starts", text), text


def test_every_field_the_settings_panel_draws_is_one_it_keeps(populated):
    """A field the panel draws and does not register loses what was typed on the
    next redraw, which comes every 5 s while collection runs."""
    state = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))
    out = _node_run([
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{setClock}} from '{_static('format.js')}';",
        f"import {{settingsView}} from '{_static('settings-view.js')}';",
        f"S.state={json.dumps(state)}; setClock(S.state.clock);",
        "const field=/<(?:input|textarea|select)[^>]*?\\bid=\"([^\"]+)\"/g;",
        "const ids=[...settingsView.render().matchAll(field)].map(m=>m[1]);",
        "console.log(JSON.stringify({ids,kept:settingsView.preserve()}));",
    ])
    assert out["ids"] and set(out["ids"]) <= set(out["kept"]), out


#: What `settingsPanel` calls besides the panel itself, each drawn as nothing.
_SETTINGS_STANDINS = (
    "function heldNote(){return ''} function infoTip(){return ''}",
    "function tileChooser(){return ''} function plural(){return ''}",
    "function shortDay(){return ''} function historyImport(){return ''}",
    "function collection(){return ''} function cooldownLeft(){return 0}",
    "function tastyLine(){return ''}",
)


def test_the_settings_notes_name_ibkrs_menus_as_ibkr_names_them(populated, monkeypatch):
    """The Settings notes send the reader to IBKR's Client Portal menus by
    `ibkr.TOKEN_PAGE` and `QUERY_PAGE`, which every other message prints, so a
    menu IBKR renames is renamed there too."""
    monkeypatch.setattr(ibkr, "TOKEN_PAGE", "Client Portal → Users & Access → Flex Tokens")
    monkeypatch.setattr(ibkr, "QUERY_PAGE", "Client Portal → Reporting → Saved Queries")
    state = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))
    state["settings"]["query_id"] = None
    html = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        f"const S={{state:{json.dumps(state)}}};",
        *_SETTINGS_STANDINS,
        *_page_fns("settingsPanel"),
        "console.log(JSON.stringify(settingsPanel()));",
    ])
    text = " ".join(re.sub(r"<[^>]+>", " ", html).split())
    assert "Client Portal → Users &amp; Access → Flex Tokens." in text, text
    assert "Client Portal → Reporting → Saved Queries." in text, text


def _token_line(token: dict) -> tuple[str, str]:
    """The Settings panel drawn by the page over a token check's reply, as its
    markup and its text."""
    html = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const S={state:{settings:{query_id:'1',token_page:'',query_page:''},",
        "  statements:[],sync:{}}};",
        f"const P={{advOpen:false,token:{json.dumps(token)}}};",
        *_SETTINGS_STANDINS,
        *_page_fns("settingsPanel"),
        "console.log(JSON.stringify(settingsPanel()));",
    ])
    return html, " ".join(re.sub(r"<[^>]+>", " ", html).split())


@pytest.mark.parametrize("usable", [False, None], ids=["unusable", "unsaid"])
def test_the_settings_line_says_what_a_check_found(usable):
    """The page's half of a check that found a value no fetch can use: one plain
    sentence, and never "stored", which the same reply without `usable` says."""
    token = {"ok": True, "present": True, "account": "me", "message": "m"}
    if usable is not None:
        token["usable"] = usable
    html, text = _token_line(token)
    said = "unusable what is stored cannot be a Flex token, so paste a new one below" in text
    stored = '<span class="pos">stored</span>' in html and "stored for me" in text
    assert (said, stored) == (usable is False, usable is None)


def test_the_example_query_id_is_no_accounts_real_one(state):
    """The Settings placeholder and the command line's examples are what a new
    reader copies, so they show one neutral id rather than a real account's."""
    from optjournal.cli import EPILOG

    placeholder = re.findall(r'<input id="qid"[^>]*placeholder="([^"]*)"',
                             _settings(state, "IBKR connection"))
    examples = re.findall(r"(?:fetch|sync|--query-id) (\d+)", EPILOG)
    assert placeholder and examples, (placeholder, examples)
    assert set(placeholder + examples) == {"1234567"}


def test_the_settings_panel_offers_a_token_field_that_does_not_render_a_value(state):
    """The page half, as the panel draws it.

    Three properties. The input is a password field so a shoulder or a screenshot
    does not carry it, `autocomplete` is off so the browser does not offer it back
    in another form, and it is drawn with no value, because a round trip through
    the page would mean the server had sent the token, which no endpoint does.
    """
    part = _settings(state, "IBKR connection")
    (tag,) = re.findall(r'<input id="tok"[^>]*>', part)
    assert 'id="toksave"' in part, "the token field has no save button"
    assert ('type="password"' in tag, 'autocomplete="off"' in tag, "value=" in tag) == (
        True, True, False), tag


def test_the_token_save_handler_clears_the_field_and_reports_the_server():
    """What happens after the POST, which is where a credential lingers.

    The field is cleared on success only. Keeping it on failure is deliberate, so
    fixing a paste that picked up one stray character does not mean another trip
    to Client Portal. The failure message is the server's, because the server
    holds the length rule and a copy here would be a second rule to keep in step,
    and so is what a stored token started, whether a fetch or nothing yet.
    """
    from optjournal.keychain import write_token

    def press(reply: dict, typed: str = " a-token ") -> dict:
        return _node_run([
            f"import {{S}} from '{_static('state.js')}';",
            f"import {{P,settingsView}} from '{_static('settings-view.js')}';",
            f"const nodes={{'#tok':{{value:{json.dumps(typed)}}}}};",
            "globalThis.document={querySelector:sel=>nodes[sel]||null};",
            "const posted=[];",
            "globalThis.fetch=async(path,opts)=>{posted.push([path,opts.method,",
            "  JSON.parse(opts.body)]);",
            f"  return {{ok:true,json:async()=>({json.dumps(reply)})}};}};",
            "S.state={settings:{}};",
            "const notes=[]; let loads=0;",
            "const ctx={note(t,k){notes.push(k+': '+t);},draw(){},load(){loads++;}};",
            "await settingsView.actions.click['#toksave']({disabled:false},{},ctx);",
            "console.log(JSON.stringify({posted,field:nodes['#tok'].value,",
            "  said:P.held.tokmsg?.text,notes,loads}));",
        ])

    with pytest.raises(Refused) as refused:
        write_token("a token")
    kept = press({"ok": False, "kind": refused.value.kind, "message": str(refused.value)},
                 typed=" a token ")
    assert kept["posted"] == [["/api/settings/token", "POST", {"token": "a token"}]]
    assert (kept["field"], kept["said"]) == (" a token ", str(refused.value))
    stored = press({"ok": True, "present": True, "message": "Stored, and fetching."})
    assert stored["field"] == "", "the token stays in the form field"
    assert (stored["notes"], stored["loads"]) == (["ok: Stored, and fetching."], 1), stored


def _page_sync(db, archive, monkeypatch, answer) -> tuple[int, dict]:
    """The header's Sync button, with `sync_journal` answering `answer`: a reply,
    or an exception it raises. The real one spends an IBKR request, and what is
    under test is the bookkeeping around it."""

    def sync_journal(**_kw):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(jobs, "sync_journal", sync_journal)
    with web.serve_ephemeral(db_path=db, archive_dir=archive,
                             query_id="7000001") as base:
        return _post(base, "/api/jobs/run", {"job": "sync"})


def test_a_row_the_reader_drops_is_named_in_the_sync_reply_and_the_runs_detail(
        tmp_path, ibkr):
    """A Trade row IBKR sent without its trade id cannot be stored, and the
    reader says so rather than losing it quietly. The page's reply after a Sync
    names it, in the warning tone, and so does the run the ledger keeps."""
    from conftest import DEMO_STATEMENT, as_real

    real = as_real(DEMO_STATEMENT, tmp_path).read_text(encoding="utf-8")
    one_trade = re.search(r"<Trade [^>]*>", real)[0]
    statement = real.replace(one_trade, re.sub(r' tradeID="\d+"', "", one_trade), 1).encode()
    ibkr.answer = lambda stage, _query: (
        FLEX_ACCEPTED if stage == "SendRequest" else statement)
    db = tmp_path / "j.db"

    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw",
                             query_id="7000001") as base:
        status, reply = _post(base, "/api/jobs/run", {"job": "sync"})

    dropped = "1 Trade row without trade_id: not stored"
    assert (status, reply["tone"]) == (200, "warn") and dropped in reply["message"], reply
    [detail] = connect_migrated(db).execute(
        "SELECT detail FROM job_runs WHERE job = 'sync'").fetchone()
    assert dropped in detail, detail


def test_a_sync_from_the_page_writes_the_ledger_row_the_scheduler_reads(
    tmp_path, monkeypatch,
):
    """A sync from the page writes the `job_runs` row a scheduled one does.

    Without it, `consecutive_failures` stays where a backed-off scheduler left it,
    so the journal syncs on demand while the schedule stays dead, the hardest
    version of this failure to notice, because everything a person touches works.
    """
    from optjournal.ledger import FAILURE_BACKOFF, fold

    db = tmp_path / "j.db"
    conn = connect_migrated(db)
    for _ in range(FAILURE_BACKOFF):
        add_run(conn, "sync", status="failed", detail="boom")
    conn.close()

    status, reply = _page_sync(db, tmp_path / "raw", monkeypatch, {
        "ok": True, "kind": "synced", "changed": True,
        "summary": "Synced: 3 new trades, 1 new cash row.", "new_trades": 3, "new_cash": 1,
        "folded": None, "archived": 0, "reused_archive": False, "settled": 0, "warnings": [],
    })
    assert (status, reply["message"], reply["tone"]) == (
        200, "Synced: 3 new trades, 1 new cash row.", "ok"), reply

    after = connect_migrated(db)
    assert fold(after)["sync"].failures == 0, (
        "a sync from the page did not clear the scheduler's backoff"
    )
    row = after.execute(
        "SELECT job, status, fired_for FROM job_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    # Noon's run, or the newest noon's, which the schedule then leaves alone.
    from optjournal import clock, runner
    assert (row["job"], row["status"], row["fired_for"]) == ("sync", "ok", runner.open_instant(
        jobs.job_for(jobs.Role.SYNC), clock.now(), frozenset()))


def test_a_sync_with_no_query_id_is_the_jobs_own_stop(tmp_path, monkeypatch):
    """The job alone checks for a query id, so a Sync press with none is answered
    and recorded as the job's stop, in the page's words for it."""
    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    db = tmp_path / "j.db"
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        status, reply = _post(base, "/api/jobs/run", {"job": "sync"})
    assert (status, reply["tone"], reply["message"]) == (
        200, "bad", "No Flex query ID configured. Set one in Settings, or run "
                    "`optjournal setup`.")
    rows = connect_migrated(db).execute("SELECT job, status, cause FROM job_runs").fetchall()
    assert [tuple(r) for r in rows] == [("sync", "failed", "not_configured")]


def test_a_page_sync_while_the_scheduled_sync_runs_is_busy_at_once(
    tmp_path, monkeypatch,
):
    """The header's Sync and the scheduler run one job under one lock, so a press
    during a scheduled sync answers busy rather than waiting out the fetch lock
    and spending a second request after it."""
    from optjournal import locks

    db, archive = tmp_path / "j.db", tmp_path / "raw"
    with locks.locked(Home(db, archive).job_lock("sync"), timeout_s=0):
        status, reply = _page_sync(db, archive, monkeypatch,
                                   AssertionError("fetched beside a running sync"))
    assert (status, reply["kind"]) == (409, "busy"), reply
    assert connect_migrated(db).execute("SELECT COUNT(*) FROM job_runs").fetchone()[0] == 0


def test_a_busy_reply_names_the_run_in_flight(tmp_path):
    """A busy reply names the run in flight, which the page's own press follows
    until the server answers it ended (`_job_status`), in a warning's tone: a
    press that met a run in flight reads unlike a run that met the lock."""
    from optjournal import locks

    db, archive = tmp_path / "j.db", tmp_path / "raw"
    run_id = ledger.claim(db, "sync", fired_for=None, slept=False)
    with (web.serve_ephemeral(db_path=db, archive_dir=archive, query_id="7000001") as base,
          locks.locked(Home(db, archive).job_lock("sync"), timeout_s=0)):
        status, reply = _post(base, "/api/jobs/run", {"job": "sync"})
    assert (status, reply["run_id"]) == (409, run_id), reply
    out = _node_run([
        "const notes=[], note=(text,kind)=>notes.push([kind,text]);",
        "const load=async()=>{}, draw=()=>{};",
        f"const fetch=async()=>({{ok:false,status:{status},json:async()=>({json.dumps(reply)})}});",
        *_page_fns("runJob"),
        "await runJob({job:'sync',label:'statement sync',spends_request:false});",
        "console.log(JSON.stringify({notes,followed:[...shell.runs]}));",
    ])
    assert out == {"notes": [["warn", reply["message"]]], "followed": [run_id]}, out


@pytest.mark.parametrize("raised", [
    LockTimeout("another process held settings.lock for more than 120s"),
    RuntimeError("the statement could not be read"),
], ids=["other-lock", "other"])
def test_a_sync_failure_no_stop_names_answers_in_json_and_writes_the_ledger(
    tmp_path, monkeypatch, raised,
):
    """Anything a sync meets that no stop names still answers in JSON, so the page
    never gets an empty reply ("TypeError: Failed to fetch"), and the ledger never
    lacks a row. Each stop is `test_a_sync_that_met_a_stop_says_it_in_the_stops_tone`'s."""
    db = tmp_path / "j.db"

    status, reply = _page_sync(db, tmp_path, monkeypatch, raised)
    assert (status, reply["ok"], reply["kind"]) == (500, False, "internal"), reply
    assert str(raised) in reply["message"]
    row = connect_migrated(db).execute(
        "SELECT job FROM job_runs ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None and row["job"] == "sync", "the failure left no ledger row"


def _sync_stops() -> dict:
    """Each stop a Sync can meet, by its cause: a stop it raises, then the tone
    and the sentence of the note the page shows for it. A warning is a stop
    that waiting clears."""
    from optjournal import install
    from optjournal.collection import READER_FIXES, reader_fix
    from optjournal.flex import (
        FetchCooldown,
        FetchLockTimeout,
        FlexError,
        FlexLockout,
        FlexUnreachable,
    )
    from optjournal.jobs import NotConfigured
    from optjournal.keychain import TokenMissing, TokenRejected, TokenUnreadable
    from optjournal.net import RateLimited

    fetched = datetime(2026, 10, 21, 17, 59, tzinfo=UTC)
    return {
        Cause.COOLDOWN: (FetchCooldown("7000001", fetched, 840), "warn",
                         "query 7000001 was fetched at 2026-10-21T17:59:00+00:00; "
                         "retry in 840s."),
        Cause.BUSY: (FetchLockTimeout(), "warn", "another IBKR fetch is running, so this one "
                                                 "sent nothing; try again when it ends."),
        Cause.TRANSIENT: (FlexUnreachable("URL Error: no route"), "bad",
                          "IBKR could not be reached or asked to wait; try again later: "
                          "URL Error: no route."),
        Cause.THROTTLED: (FlexLockout("Flex API Error 1025: locked out"), "warn",
                          "IBKR asked for a pause: Flex API Error 1025: locked out."),
        Cause.REFUSED: (FlexError("Flex API Error 1014: Query is invalid"), "bad",
                        "the Flex request failed: Flex API Error 1014: Query is invalid."),
        Cause.NOT_CONFIGURED: (NotConfigured("no Flex query id configured"), "bad",
                               "No Flex query ID configured. Set one in Settings, or run "
                               "`optjournal setup`."),
        # The header's words, so the Sync note and the header say one thing.
        Cause.TOKEN_MISSING: (TokenMissing("no token stored"), "bad",
                              READER_FIXES[Cause.TOKEN_MISSING]),
        Cause.TOKEN_UNREADABLE: (TokenUnreadable("the keychain did not answer"), "bad",
                                 reader_fix(Cause.TOKEN_UNREADABLE, install.remedy())),
        Cause.TOKEN_REJECTED: (TokenRejected("IBKR says the token is expired"), "bad",
                               READER_FIXES[Cause.TOKEN_REJECTED]),
        Cause.RATE_LIMITED: (RateLimited("feed: HTTP 429", status=429), "warn",
                             "feed: HTTP 429."),
        Cause.FEED: (FetchError("feed: URLError: down"), "bad", "feed: URLError: down."),
    }


@pytest.mark.parametrize("cause", sorted(set(Cause) - {Cause.DECLINED, Cause.STOPPED,
                                                       Cause.WARNINGS}))
def test_a_sync_that_met_a_stop_says_it_in_the_stops_tone(tmp_path, monkeypatch, cause):
    """Every cause but a declined run, which answers as its refusal, a stopped
    one, which a sync never meets (only a history import reads the server's
    stop), and warnings, which stop nothing. The run is recorded with its cause,
    and the header's Sync shows the sentence in that tone."""
    raised, tone, said = _sync_stops()[cause]
    db = tmp_path / "j.db"
    status, reply = _page_sync(db, tmp_path, monkeypatch, raised)
    assert (status, reply["ok"], reply["tone"], reply["message"]) == (200, True, tone, said)
    row = connect_migrated(db).execute(
        "SELECT job, status, cause FROM job_runs ORDER BY id DESC LIMIT 1").fetchone()
    assert tuple(row) == ("sync", cause.status, cause)
    assert _sync_notes(reply) == [[tone, said]]


@pytest.mark.parametrize("cause", sorted(set(Cause) - {Cause.DECLINED, Cause.STOPPED,
                                                       Cause.WARNINGS}))
def test_a_sync_that_met_a_stop_reads_the_same_answered_and_polled(tmp_path, monkeypatch,
                                                                   cause):
    """The page learns how a run ended from the run's own reply, or, when it found
    the run in flight, from polling its row: one run, so one sentence in one tone
    whichever way it learned it."""
    raised = _sync_stops()[cause][0]

    def sync_journal(**_kw):
        raise raised

    monkeypatch.setattr(jobs, "sync_journal", sync_journal)
    ran, polled = _ended_two_ways(tmp_path, "sync")
    assert (polled["message"], polled["tone"]) == (ran["message"], ran["tone"]), (ran, polled)


@pytest.mark.parametrize(("warnings", "tone", "said"), [
    ([], "ok", "Synced: 1 new trade, 0 new cash rows."),
    (["2 fills had no price", "a confirm was late"], "warn",
     "Synced: 1 new trade, 0 new cash rows. 2 fills had no price · a confirm was late."),
], ids=["sentence", "warnings"])
def test_a_sync_says_the_sentence_it_was_handed(tmp_path, monkeypatch, warnings, tone, said):
    """The sync's own sentence (`SyncResult.summary`, which `sync_journal`
    words), then any warnings in the same note, which they turn to a warning."""
    db = tmp_path / "j.db"
    status, reply = _page_sync(db, tmp_path, monkeypatch, {
        "new_trades": 1, "new_cash": 0, "folded": None, "archived": 0, "reused_archive": False,
        "warnings": warnings, "changed": True, "settled": 0,
        "summary": "Synced: 1 new trade, 0 new cash rows."})
    assert (status, reply["ok"], reply["tone"], reply["message"]) == (200, True, tone, said)


@pytest.mark.parametrize("cause", sorted({c for c in Cause if c.needs_reader}
                                          | {Cause.NOT_CONFIGURED}))
def test_a_history_import_that_met_a_stop_the_reader_clears_says_how(tmp_path, monkeypatch,
                                                                    cause):
    """A Flex stop is one stop whichever job met it, so an Import now stopped by
    what only the reader can put right says what to do, in the words a Sync and
    the header say it, rather than the import's own count of years."""
    from optjournal.sync import HistoryResult

    raised, tone, said = _sync_stops()[cause]
    monkeypatch.setattr(jobs, "import_history", lambda **_kw: HistoryResult(
        fetched=False, stop=raised, warnings=[],
        summary=f"0 of 4 years fetched: 0 new trades, 0 new cash rows; stopped at "
                f"20250102 to 20260101: {raised}"))
    ran, polled = _ended_two_ways(tmp_path, "history")
    assert [(r["tone"], r["message"]) for r in (ran, polled)] == [(tone, said)] * 2


def test_a_history_import_that_fetched_nothing_says_why_in_its_own_sentence(tmp_path,
                                                                           monkeypatch):
    """The import's row holds its own sentence for how it went, as a sync's does,
    so the page says that, not the job's name and status before it: whether it
    waits for a first statement or has nothing left that IBKR keeps."""
    from optjournal.sync import HISTORY_WAITS, HistoryResult

    (waiting := tmp_path / "waiting").mkdir()
    assert [r["message"] for r in _ended_two_ways(waiting, "history")] == [HISTORY_WAITS] * 2
    owed = "History already complete back to what IBKR keeps"
    monkeypatch.setattr(jobs, "import_history", lambda **_kw: HistoryResult(
        fetched=False, stop=None, warnings=[], summary=owed))
    (complete := tmp_path / "complete").mkdir()
    assert [r["message"] for r in _ended_two_ways(complete, "history")] == [f"{owed}."] * 2


@pytest.mark.parametrize("refused", [None, "Flex API Error 1014: Query is invalid"],
                         ids=["every-year", "then-refused"])
def test_a_history_import_that_fetched_years_says_its_own_count_of_them(tmp_path,
                                                                        monkeypatch, refused):
    """An import that brought years says its own sentence for what it brought, as
    one that fetched nothing does, in the tone of a run that did its work. So does
    one that IBKR then refused an older year, which its sentence names, rather
    than reading as a failed Flex request."""
    from optjournal.flex import FlexError
    from optjournal.sync import HistoryResult

    brought = ("4 of 4 years fetched: 30 new trades, 17 new cash rows" if refused is None
               else f"3 of 4 years fetched: 30 new trades, 17 new cash rows; "
                    f"IBKR refused 2021: {refused}")
    monkeypatch.setattr(jobs, "import_history", lambda **_kw: HistoryResult(
        fetched=True, stop=refused and FlexError(refused), warnings=[], summary=brought))
    ran, polled = _ended_two_ways(tmp_path, "history")
    assert [(r["tone"], r["message"]) for r in (ran, polled)] == [("ok", f"{brought}.")] * 2


def test_a_sync_that_failed_for_no_named_cause_leads_with_the_job(tmp_path, monkeypatch):
    """A sync that raised what no stop names failed by a bug, which its own reply
    answers as one (`_failed`). Its row's detail is the exception rather than the
    job's own sentence, so a poll of the row leads with the job and how it ended."""
    def broken(**_kw):
        raise OSError("disk full")

    monkeypatch.setattr(jobs, "sync_journal", broken)
    _, polled = _ended_two_ways(tmp_path, "sync")
    assert (polled["tone"], polled["message"]) == (
        "bad", "statement sync failed — OSError: disk full."), polled


def test_a_run_its_work_declined_reads_as_a_poll_of_its_row_reads(tmp_path):
    """A sync whose fold of the archive makes the journal the demo's is declined
    before it fetches, and its own reply says so as a poll of its row does, in the
    one tone a declined run reads in."""
    from conftest import DEMO_STATEMENT

    from optjournal.synthetic import DEMO_REFUSAL

    (tmp_path / DEMO_STATEMENT.name).write_bytes(DEMO_STATEMENT.read_bytes())
    ran, polled = _ended_two_ways(tmp_path, "sync")
    assert ran == polled == {"ok": True, "tone": "warn", "message": DEMO_REFUSAL}, (ran, polled)


def _ended_two_ways(tmp_path, job: str) -> tuple[dict, dict]:
    """A run of `job` answered by its own reply, and by a poll of the row it wrote."""
    db = tmp_path / "j.db"
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path, query_id="7000001") as base:
        _, ran = _post(base, "/api/jobs/run", {"job": job})
        with connect_migrated(db) as conn:
            newest = ledger.fold(conn)[job].newest
        assert newest is not None
        _, polled = _get(base, f"/api/jobs/run?id={newest.id}")
    return ran, polled


@pytest.mark.parametrize("got", [
    {"new_trades": 3, "new_cash": 1, "archived": 0, "reused_archive": False, "warnings": []},
    {"new_trades": 0, "new_cash": 0, "archived": 0, "reused_archive": False, "warnings": []},
    {"new_trades": 0, "new_cash": 0, "archived": 0, "reused_archive": True, "warnings": []},
    {"new_trades": 1, "new_cash": 0, "archived": 0, "reused_archive": False,
     "warnings": ["2 fills had no price"]},
    {"new_trades": 0, "new_cash": 0, "archived": 0, "reused_archive": False,
     "warnings": ["late confirm"]},
], ids=["new", "nothing-new", "same-statement", "warnings-changed", "warnings-unchanged"])
def test_a_sync_that_ended_reads_the_same_answered_and_polled(tmp_path, monkeypatch, got):
    """What a sync brought is worded from the row it wrote, so the page says one
    thing in one tone whether it was answered or found the run in flight."""
    monkeypatch.setattr(jobs, "sync_journal", lambda **_kw: {
        **got, "changed": bool(got["new_trades"] or got["new_cash"]), "settled": 0,
        "folded": None, "summary": "said"})
    ran, polled = _ended_two_ways(tmp_path, "sync")
    assert (polled["message"], polled["tone"]) == (ran["message"], ran["tone"]), (ran, polled)


@pytest.mark.parametrize("failure, ahead_down", [
    (None, False), (None, True), ("rate-limited", False), ("unreachable", False)],
    ids=["stored", "ahead-down", "rate-limited", "unreachable"])
def test_a_calendar_refresh_reads_the_same_answered_and_polled(
    tmp_path, monkeypatch, failure, ahead_down,
):
    """The calendar's refresh, worded from the row it wrote, in each way it ends."""
    _calendar_refresh_ends(monkeypatch, failure, ahead_down)
    ran, polled = _ended_two_ways(tmp_path, "market")
    assert (polled["message"], polled["tone"]) == (ran["message"], ran["tone"]), (ran, polled)


def _sync_notes(reply: dict) -> list:
    """The notes the header's Sync button shows for `reply`, by the page's own
    handler."""
    return _node_run([
        f"import {{esc, plural}} from '{_static('format.js')}';",
        "const els={}, $=s=>els[s]||(els[s]={classList:{add(){},remove(){}}});",
        "const S={state:{scheduler:{jobs:[{job:'sync',role:'sync',",
        "  label:'statement sync',spends_request:true}]}}};",
        "const notes=[], note=(text,kind)=>notes.push([kind,text]);",
        "const confirm=()=>true, load=async()=>{}, draw=()=>{};",
        f"const fetch=async()=>({{ok:true,json:async()=>({json.dumps(reply)})}});",
        *_page_fns("runJob", "jobFor"), _top_const("SHELL_ACTIONS"),
        "await SHELL_ACTIONS.click['#sync']($('#sync')); console.log(JSON.stringify(notes));",
    ])


def test_a_sync_declined_before_ibkr_is_asked_answers_as_the_run_its_row_records(
        tmp_path, monkeypatch):
    """A run that met a refusal asked IBKR nothing (here a period IBKR would
    refuse), so Sync answers it as the declined run it was, as a poll of its row
    does: the refusal's sentence, in a declined run's tone, which the page prints
    as sent."""
    db = tmp_path / "j.db"
    said = "the period starts 20261023, after its end 20261022"
    status, reply = _page_sync(db, tmp_path, monkeypatch, Refused("period", said))
    assert (status, reply) == (200, {"ok": True, "tone": "warn", "message": f"{said}."})
    assert _sync_notes(reply) == [["warn", f"{said}."]]


def test_a_sync_into_a_journal_a_newer_optjournal_stamped_is_refused_in_the_guards_words(
        tmp_path, monkeypatch):
    """Sync opens the journal before it runs anything, so one a newer
    optjournal stamped is refused there as every route refuses it: kind `newer`,
    the 500 a journal error always had, and the guard's sentence, which the page
    prints as sent."""
    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (?, 'later')",
                     (SCHEMA_VERSION + 1,))
        conn.commit()
    said = (f"this journal is at schema version {SCHEMA_VERSION + 1}, newer than this "
            f"optjournal's {SCHEMA_VERSION}: a newer copy has opened it. Restart optjournal "
            f"so the updated code serves it, or update this copy.")
    status, reply = _page_sync(db, tmp_path, monkeypatch, AssertionError("the sync ran"))
    assert (status, reply) == (500, {"ok": False, "kind": "newer", "message": said})
    assert _sync_notes(reply) == [["bad", said]]


# --------------------------------------------------------------------------
# Same-session fills on the page: the estimate has to be visible.
# --------------------------------------------------------------------------

def test_how_much_of_the_journal_is_provisional_is_counted_four_ways(tmp_path):
    """Four counts, because they are four different claims.

    `estimated` and `unconverted` are what make a base-currency TOTAL approximate:
    a rate the journal estimated, or none at all, which leaves a fill's base figures
    its native ones; `unsettled` is what has only an estimated P&L. A
    journal with a EUR confirm on a EUR account has the second without the first,
    so collapsing them into one number would either overstate the uncertainty or
    hide it. `unpriced` is the confirm closes with no P&L at all, and a settled
    close is never one of them.
    """
    from optjournal.stored import provisional

    db = tmp_path / "j.db"
    conn = connect_migrated(db)
    add_statement(conn, source_file="confirm-20260924.xml", sha256="d", kind="confirm",
                  from_date="20260924", to_date="20260924", when_generated="20260924;1112",
                  ingested_at="2026-09-24T12:00:00+00:00")
    for trade_id, kind, estimated, open_close in (
        ("1", "confirm", 1, "O"), ("2", "confirm", 0, "C"), ("3", "activity", 0, "C"),
        ("4", "confirm", 2, "O"),
    ):
        conn.execute(
            "INSERT INTO trades (broker, trade_id, account_id, trade_date,"
            " asset_category, symbol, quantity, currency, fx_rate_to_base, raw,"
            " source_file, first_seen_at, source_kind, fx_rate_estimated, open_close)"
            " VALUES ('ibkr',?,'U1','20260924','OPT','GOOG',1,'USD',0.88,'{}',"
            " 'confirm-20260924.xml','2026-09-24T12:00:00+00:00',?,?,?)",
            (trade_id, kind, estimated, open_close),
        )
    as_released(conn).close()

    pv = provisional(connect_migrated(db), today=date(2026, 9, 24))
    assert (pv["estimated"], pv["unconverted"]) == (1, 1), (
        "the counts of rates that are not IBKR's are wrong")
    assert pv["unsettled"] == 3, "a base-currency confirm was not counted unsettled"
    assert pv["unpriced"] == 1, "the unpriced count is not the confirm closes alone"
    # The confirm rows above are written in IBKR's compact form, which opening the
    # journal rewrites into the statement's ISO form (db._normalise_compact_dates).
    assert pv["newest"] == "2026-09-24"
    assert pv["says"] == {
        "count": "3 same-session fills (newest 24 Sep)",
        "means": "Their P&L is estimated from your fills, and base-currency figures use a"
                 " live FX rate. 1 fill has no FX rate, so its base-currency figures are its"
                 " native ones. The next statement replaces both with IBKR's. No realised"
                 " P&L yet for 1 close, because the journal does not hold the fills they close."}


def test_a_settled_journal_reports_nothing_provisional(populated):
    """The steady state, and the banner must be silent in it.

    Every row in the fixture came from an Activity Statement, so a page that warned
    about estimates here would be crying wolf on a journal with none, which is how
    a warning stops being read.
    """
    state = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None))
    assert [state["stats"]["same_session"], state["annual_total"]["same_session"],
            state["odte"]["same_session"], state["journal"]["review"]["same_session"]] == [
        None, None, None, None]


def _estimate_counts(states: list[dict], at: Path) -> list[dict[str, list[str]]]:
    """The estimate sentence's count as each card it captions draws it over each
    payload: the Dashboard, Annual, the 0DTE cohorts and the Journal review, each
    drawn by its own view."""
    at.write_text(json.dumps(states), encoding="utf-8")
    script = f"""
import {{ readFileSync }} from 'node:fs';
import {{ render }} from '{(ROOT / "tests/frontend/dom.mjs").as_uri()}';
import {{ S }} from '{_static("state.js")}';
import {{ setClock }} from '{_static("format.js")}';
import {{ dashboard }} from '{_static("dashboard-view.js")}';
import {{ annual }} from '{_static("annual-view.js")}';
import {{ odte }} from '{_static("zdte-view.js")}';
import {{ review }} from '{_static("trades-view.js")}';
const views = {{ dashboard, annual, odte, review }};
console.log(JSON.stringify(JSON.parse(readFileSync({json.dumps(str(at))}, 'utf8')).map((st) => {{
  S.state = st; setClock(st.clock);
  S.type = st.trade_type === st.trade_types[0].key ? null : st.trade_type;
  return Object.fromEntries(Object.entries(views).map(([name, view]) =>
    [name, render(view()).querySelectorAll('.warn2').map((b) => b.textContent)]));
}})));
"""
    return json.loads(subprocess.run([node(), "--input-type=module"], input=script,
                                     capture_output=True, text=True, encoding="utf-8",
                                     timeout=60, check=True).stdout)


def test_a_card_says_so_only_of_the_same_session_fills_its_own_figures_hold(tmp_path, clock):
    """The estimate sentence qualifies the figures it captions, so each card counts
    the same-session fills its own figures hold and says nothing where they hold
    none. Annual and the 0DTE cohorts hold every option fill, the Journal review the
    closed positions of the trade type, and the Dashboard its period of the type.

    Over the demo journal, its 0DTE position linked by hand to another closed one,
    one leg at a time made same-session: the opening of a stock position since
    closed, the opening of an option position still open, the linked position's
    close outside its 0DTE round trip, and the 0DTE close. Each is drawn over the
    Options, Equities and 0DTE trade types, and over Options in a month holding
    none of its fills, where the review, which follows no month, reads as it does
    over Options."""
    from optjournal import demo, journal
    from optjournal.db import write
    from optjournal.stored import provisional

    demo.build(tmp_path / "demo", tmp_path / "demo.db")
    clock["t"] = datetime(2026, 2, 27, 18, tzinfo=UTC)
    db = tmp_path / "demo.db"
    cfg = ServeConfig(Home(db, tmp_path / "demo"), query_id=None)

    def legs(cards: list[dict], status: str | None = None) -> list[tuple[str, str, str]]:
        return [(lg["ib_order_id"], lg["conid"], lg["action"]) for lc in cards
                if status in (None, lc["status"])
                for ev in lc["events"] for o in ev["orders"] for lg in o["legs"]]

    (zero_dte,) = build_state(cfg, trade_type="odte")["lifecycles"]
    other = next(lc for lc in build_state(cfg)["lifecycles"]
                 if lc["status"] == "closed" and lc["anchor"] != zero_dte["anchor"])
    with write(db) as conn:
        journal.link(conn, zero_dte["filed"], other["filed"])
        stock = conn.execute("SELECT ib_order_id, conid FROM trades WHERE asset_category = 'STK'"
                             " ORDER BY trade_date").fetchone()
    cards, in_zero_dte = build_state(cfg)["lifecycles"], legs(
        build_state(cfg, trade_type="odte")["lifecycles"])
    linked = next(lc for lc in cards if set(in_zero_dte) <= set(legs([lc])))
    #: Each leg, and the cards whose figures hold it under each trade type, beside
    #: Annual and the cohorts, which hold every option fill whatever the type.
    cases = {
        "a stock opening": (tuple(stock), {"equities": {"dashboard", "review"}}),
        "an option opening still open": (next(leg[:2] for leg in legs(cards, "open")
                                              if leg[2] == "open"), {"options": {"dashboard"}}),
        "a close outside the 0DTE round trip": (next(
            leg[:2] for leg in legs([linked]) if leg[2] == "close" and leg not in in_zero_dte),
            {"options": {"dashboard", "review"}}),
        "the 0DTE close": (next(leg[:2] for leg in in_zero_dte if leg[2] == "close"),
                           {"options": {"dashboard", "review"}, "odte": {"dashboard", "review"}}),
    }
    states, said = [], {}
    for name, ((order, conid), _) in cases.items():
        with write(db) as conn:
            conn.execute("UPDATE trades SET source_kind = 'activity'")
            conn.execute("UPDATE trades SET source_kind = 'confirm' WHERE ib_order_id = ?"
                         " AND conid = ?", (order, conid))
            said[name] = provisional(conn, today=date(2026, 2, 27))["says"]["count"]
            elsewhere = min({row[0] for row in conn.execute(
                "SELECT substr(trade_date, 1, 7) FROM trades WHERE asset_category = 'OPT'")}
                - {row[0] for row in conn.execute(
                    "SELECT substr(trade_date, 1, 7) FROM trades WHERE source_kind = 'confirm'")})
        states += [build_state(cfg), build_state(cfg, trade_type="equities"),
                   build_state(cfg, trade_type="odte"), build_state(cfg, month=elsewhere)]
    drawn = iter(_estimate_counts(states, tmp_path / "states.json"))
    for name, (_, held) in cases.items():
        every_option = set() if name == "a stock opening" else {"annual", "odte"}
        for view in ("options", "equities", "odte", "a month without it"):
            shows = every_option | (held.get("options", set()) - {"dashboard"}
                                    if view == "a month without it" else held.get(view, set()))
            assert next(drawn) == {card: [said[name]] if card in shows else []
                                   for card in ("dashboard", "annual", "odte", "review")}, (
                f"{name}, over {view}")


def test_the_order_views_carry_provisionality_up_from_the_fills(conn):
    """One estimated fill makes the order's totals estimated.

    The view columns are SUMs, so a single unconverted row taints the total it lands
    in. MAX over the group is what lets the page mark the order rather than
    silently presenting a mixed figure as settled.
    """
    add_statement(conn, source_file="f.xml", sha256="d", from_date="20260924",
                  to_date="20260924", when_generated="g", ingested_at="t")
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


def test_a_served_journal_reads_and_saves_its_own_settings(populated, tmp_path, monkeypatch):
    """A server reads and saves the settings of the journal it serves, so
    `serve --db` elsewhere and the demo keep their own query ids and leave the
    real journal's preferences alone."""
    from optjournal import settings

    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    real = Home.at(tmp_path / "real")
    real.root.mkdir()
    real.settings.write_text(json.dumps({"query_id": "4242424"}), encoding="utf-8")
    monkeypatch.setenv(HOME_ENV, str(real.root))
    served = Home(populated, RAW_DIR)
    served.settings.write_text(json.dumps({"query_id": "1111111"}), encoding="utf-8")
    with web.serve_ephemeral(db_path=served.journal, archive_dir=served.archive) as base:
        shown = _get(base, "/api/state")[1]["settings"]
        status, _saved = _post(base, "/api/settings",
                               {"tiles": ["net_pnl", "trades", "win_rate", "profit_factor"]})
    assert (shown["query_id"], shown["query_id_writable"]) == ("1111111", True)
    assert status == 200
    assert settings.read(served).tiles == ["net_pnl", "trades", "win_rate", "profit_factor"]
    assert json.loads(real.settings.read_text(encoding="utf-8")) == {"query_id": "4242424"}


@pytest.mark.parametrize(("key", "env", "argument", "says"), [
    ("query_id", "OPTJOURNAL_QUERY_ID", None, "$OPTJOURNAL_QUERY_ID"),
    ("confirm_query_id", "OPTJOURNAL_CONFIRM_QUERY_ID", None,
     "$OPTJOURNAL_CONFIRM_QUERY_ID"),
    ("query_id", None, "7000001", "--query-id"),
    ("query_id", None, None, None),
], ids=["environment", "confirm-environment", "argument", "stored"])
def test_a_query_id_something_outranks_is_not_saved_from_the_page(
        tmp_path, monkeypatch, key, env, argument, says):
    """An id the command line or the environment sets outranks the saved one, so a
    save from the page would not take effect: the settings block says the field
    is not writable, and the save is refused with where the id comes from. With
    nothing outranking it, the field is writable and saves."""
    for name in ("OPTJOURNAL_QUERY_ID", "OPTJOURNAL_CONFIRM_QUERY_ID"):
        monkeypatch.delenv(name, raising=False)
    if env:
        monkeypatch.setenv(env, "1600000")
    home = Home(tmp_path / "j.db", tmp_path)
    with web.serve_ephemeral(db_path=home.journal, archive_dir=home.archive,
                             query_id=argument) as base:
        shown = _get(base, "/api/state")[1]["settings"]
        status, reply = _post(base, "/api/settings", {key: "222222"})
    stored = json.loads(home.settings.read_text(encoding="utf-8")) if home.settings.exists() else {}
    assert shown[f"{key}_writable"] is (says is None), shown
    if says is None:
        assert (status, stored) == (200, {key: "222222"}), reply
        return
    assert (status, reply["ok"], reply["kind"]) == (400, False, key), reply
    assert says in reply["message"], reply
    assert stored == {}, "a save that cannot take effect was stored"


@pytest.mark.parametrize(("key", "env", "argument"), [
    ("query_id", "OPTJOURNAL_QUERY_ID", None),
    ("confirm_query_id", "OPTJOURNAL_CONFIRM_QUERY_ID", None),
    ("query_id", None, "7000001"),
], ids=["environment", "confirm-environment", "argument"])
def test_an_outranked_query_ids_field_says_why_in_the_words_its_refused_save_does(
        tmp_path, monkeypatch, key, env, argument):
    """The field an outranked id fills is read-only and says why, in the sentence
    a save of it is refused with, so the two cannot drift apart."""
    for name in ("OPTJOURNAL_QUERY_ID", "OPTJOURNAL_CONFIRM_QUERY_ID"):
        monkeypatch.delenv(name, raising=False)
    if env:
        monkeypatch.setenv(env, "1600000")
    home = Home(tmp_path / "j.db", tmp_path)
    with web.serve_ephemeral(db_path=home.journal, archive_dir=home.archive,
                             query_id=argument) as base:
        state = _get(base, "/api/state")[1]
        _, refused = _post(base, "/api/settings", {key: "222222"})
    panel = _node_run([
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{setClock}} from '{_static('format.js')}';",
        f"import {{settingsView}} from '{_static('settings-view.js')}';",
        f"S.state={json.dumps(state)}; setClock(S.state.clock);",
        "console.log(JSON.stringify(settingsView.render()));",
    ])
    text = " ".join(re.sub(r"<[^>]+>", " ", panel).split())
    why = refused["message"].removesuffix(" Nothing was saved.")
    assert why != refused["message"] and why in text, (why, text)


def test_the_settings_endpoint_stores_and_clears_the_confirm_query(populated):
    """Clearing it is how the intraday poll is turned off, so a blank must save.

    Unlike the token field, which refuses an empty value, an absent confirm query is
    a supported configuration and the only way to say "statement only" from the page.
    """
    def stored() -> Mapping[str, Any]:
        return web.prefs.read(Home(populated, RAW_DIR)).stored

    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, saved = _post(base, "/api/settings",
                              {"confirm_query_id": "7000002"})
        assert (status, saved["ok"]) == (200, True)
        assert stored()["confirm_query_id"] == "7000002"

        status, bad = _post(base, "/api/settings", {"confirm_query_id": "not-an-id"})
        assert (status, bad["kind"]) == (400, "confirm_query_id")

        status, cleared = _post(base, "/api/settings", {"confirm_query_id": ""})
        assert (status, cleared["ok"]) == (200, True)
        assert stored().get("confirm_query_id") is None, (
            "an empty confirm query id was not stored as absent, so the poll "
            "cannot be turned off from the page"
        )


def _capture_sync_job(monkeypatch) -> list:
    """Replace the `sync` job's work with a stub that records its Context and
    the id it would use, resolved the way the real job resolves it per run."""
    import dataclasses

    seen: list = []

    def run(ctx):
        seen.append((ctx.query_id,
                     web.prefs.read(ctx.home, query_id=ctx.query_id).query_id.value))
        return jobs.Outcome(jobs.RunStatus.NOTHING, "stubbed")

    monkeypatch.setattr(jobs, "JOBS", tuple(
        dataclasses.replace(job, run=run) if job.name == "sync" else job
        for job in jobs.JOBS
    ))
    return seen


def test_a_query_id_saved_while_serving_is_the_one_in_force(
    tmp_path, monkeypatch,
):
    """The payload and the Sync button resolve the stored step per request, and a
    hand-run job is handed only the override (none here) and resolves the rest per
    run. Frozen at startup, an id saved in Settings would leave the Run button on
    the old one and the page labelling it an override."""
    from optjournal import settings

    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    monkeypatch.setenv(HOME_ENV, str(tmp_path / "home"))
    settings.update(Home.at(tmp_path), query_id="111111")
    seen = _capture_sync_job(monkeypatch)
    db = tmp_path / "j.db"
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        status, saved = _post(base, "/api/settings", {"query_id": "222222"})
        assert (status, saved["ok"]) == (200, True), saved
        _, state = _get(base, "/api/state")
        status, _run = _post(base, "/api/jobs/run", {"job": "sync"})
    assert (state["settings"]["query_id"], state["settings"]["query_id_writable"]) == (
        "222222", True)
    assert status == 200
    assert seen == [(None, "222222")], "the job was not handed the override only"


@pytest.mark.parametrize(("keychain_has", "stop"), [
    ("no entry", Cause.TOKEN_MISSING), ("no backend", Cause.TOKEN_UNREADABLE)])
def test_the_page_words_a_token_stop_once_on_sync_and_in_the_header(
    tmp_path, monkeypatch, keychain_has, stop,
):
    """The page words each token stop once and in its own terms, so Sync's reply
    and the header say the same sentence, and neither tells the reader to run a
    shell command such as `security`. A keyring with no backend to reach cannot
    say whether a token is stored, so it is unreadable, not missing, because a
    token pasted there could not be stored either. Its Sync answers that, not a
    500 naming `NoKeyringError`."""
    from keyring.backends import fail

    from optjournal import keychain, settings
    from optjournal.collection import reader_fix

    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    monkeypatch.setenv(HOME_ENV, str(tmp_path / "home"))
    settings.update(Home.at(tmp_path), query_id="7000001")
    monkeypatch.setattr(keychain.keyring, "get_password",
                        fail.Keyring().get_password if keychain_has == "no backend"
                        else lambda service, account: None)
    db = tmp_path / "j.db"
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        status, synced = _post(base, "/api/jobs/run", {"job": "sync"})
        _, state = _get(base, "/api/state")
    assert (status, synced.get("tone")) == (200, "bad"), synced
    assert synced["message"] == state["collection"]["message"] == reader_fix(
        stop, state["install"]["remedy"]), (synced, state["collection"])
    assert "security" not in synced["message"]
    if keychain_has == "no backend":
        assert "this computer has none" in synced["message"], synced["message"]


def test_the_token_check_reads_a_keyring_with_no_backend_as_unreadable(tmp_path, monkeypatch):
    """Settings' check of a keyring with no backend to reach answers unreadable,
    saying nothing of presence, as it does for one that did not answer, because a
    token may be stored there, and calling it missing would send the reader to
    paste one. The page's line, drawn from that reply, says so."""
    from keyring.backends import fail

    from optjournal import keychain

    monkeypatch.setattr(keychain.keyring, "get_password", fail.Keyring().get_password)
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        status, checked = _get(base, "/api/settings/token")
        _, state = _get(base, "/api/state")
    assert (status, checked["kind"], checked.get("present")) == (200, "unreadable", None), checked
    html = _node_run([
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{settingsView}} from '{_static('settings-view.js')}';",
        f"globalThis.fetch=async()=>({{ok:true,json:async()=>({json.dumps(checked)})}});",
        f"S.state={json.dumps(state)};",
        "let html='';",
        "const ctx={note(){},load(){},draw(){html=settingsView.render();}};",
        "await settingsView.actions.click['#tokcheck']({disabled:false},{},ctx);",
        "console.log(JSON.stringify(html));",
    ])
    assert '<span class="neg">unreadable</span>' in html, html
    assert ">missing<" not in html


def _record_ibkr_attempts(monkeypatch) -> list[str]:
    """A stored token, and the one seam every Flex request goes through
    (`flex._download`) replaced by one that records and refuses."""
    import keyring

    from optjournal import flex, keychain

    attempts: list[str] = []

    def refused(*_args):
        attempts.append("client")
        raise keychain.TokenMissing("no IBKR in tests")

    monkeypatch.setattr(keyring, "get_password", lambda service, account: "123456789")
    monkeypatch.setattr(flex, "_download", refused)
    return attempts


def test_the_demo_journal_never_reaches_ibkr_from_its_page(tmp_path, monkeypatch):
    """Every job that spends an IBKR request (sync, confirm, history), Sync's
    run among them, is refused on the demo journal before any fetch is tried, by the
    runner, which reads the demo off the journal's own statements rather than off
    a flag whoever served it had to remember.

    Over the demo journal with a stored token and both ids exported, so each of
    those jobs would reach the Flex client without the refusal, and the recorder
    below would see one attempt per job."""
    from optjournal import demo
    from optjournal.jobs import JOBS

    monkeypatch.setenv("OPTJOURNAL_QUERY_ID", "7000001")
    monkeypatch.setenv("OPTJOURNAL_CONFIRM_QUERY_ID", "7000002")
    attempts = _record_ibkr_attempts(monkeypatch)
    spending = sorted(job.name for job in JOBS if job.spends_broker_request)
    assert spending, "no job spends a broker request"
    built = Home(tmp_path / "demo" / "journal.db", tmp_path / "demo")
    demo.build(built.archive, built.journal)
    with web.serve_ephemeral(db_path=built.journal, archive_dir=built.archive) as base:
        _, state = _get(base, "/api/state")
        runs = {name: _post(base, "/api/jobs/run", {"job": name})
                for name in spending}
    # The page holds Sync and the request-spending Run buttons back from these,
    # so they must be in the payload, not only in the runner.
    assert state["collection"]["sync_held"]
    assert all(bool(row["why_not"]) is row["spends_request"]
               for row in state["scheduler"]["jobs"]), state["scheduler"]["jobs"]
    assert {name: (status, reply["kind"]) for name, (status, reply) in runs.items()} == {
        name: (400, "demo") for name in spending}
    assert attempts == [], "the demo tried to fetch from IBKR"


@pytest.mark.parametrize(("flag", "env", "source"), [
    ("333333", None, "argument"),
    (None, "444444", "environment"),
    # The same value as the file is still an override, because saving another id
    # in the page would not take effect, which is what the source is for.
    ("111111", None, "argument"),
    (None, "111111", "environment"),
    (None, None, "stored"),
])
def test_the_page_is_told_which_step_supplied_the_query_id(
    tmp_path, monkeypatch, flag, env, source,
):
    """The step decides whether the Settings field is editable and what its note
    names, so it must follow `settings.read`'s precedence, so a flag or the
    environment outranks the file, whatever either holds."""
    from optjournal import settings

    monkeypatch.setenv(HOME_ENV, str(tmp_path / "home"))
    if env is None:
        monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    else:
        monkeypatch.setenv("OPTJOURNAL_QUERY_ID", env)
    settings.update(Home.at(tmp_path), query_id="111111")
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path,
                             query_id=flag) as base:
        _, state = _get(base, "/api/state")
    shown = state["settings"]
    assert (shown["query_id"], shown["query_id_writable"]) == (
        flag or env or "111111", source == "stored")
    named = {"argument": "--query-id", "environment": "$OPTJOURNAL_QUERY_ID"}.get(source)
    assert named in (shown["query_id_note"] or "") if named else shown["query_id_note"] is None


@pytest.mark.parametrize(("env", "source"), [
    ("444444", "environment"),
    ("111111", "environment"),
    (None, "stored"),
])
def test_the_page_is_told_which_step_supplied_the_confirm_query_id(
    tmp_path, monkeypatch, env, source,
):
    """The confirm id has an environment step too, and an exported one outranks
    the stored one, so the page is told whether it may save it and why not, as
    for the statement id."""
    from optjournal import settings

    if env is None:
        monkeypatch.delenv("OPTJOURNAL_CONFIRM_QUERY_ID", raising=False)
    else:
        monkeypatch.setenv("OPTJOURNAL_CONFIRM_QUERY_ID", env)
    settings.update(Home.at(tmp_path), confirm_query_id="111111")
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        _, state = _get(base, "/api/state")
    shown = state["settings"]
    assert (shown["confirm_query_id"], shown["confirm_query_id_writable"]) == (
        env or "111111", source == "stored")
    note = shown["confirm_query_id_note"]
    assert "$OPTJOURNAL_CONFIRM_QUERY_ID" in note if env else note is None, note


@pytest.mark.parametrize("outranked", [True, False], ids=["outranked", "stored"])
@pytest.mark.parametrize(("field", "box"), [("query_id", "qid"), ("confirm_query_id", "cqid")])
def test_a_query_id_something_else_supplies_is_not_offered_for_saving(field, box, outranked):
    """A save of the field would not take effect while a flag or a variable
    outranks it, so the field and its Save are disabled and the page prints the
    server's note naming the one that does."""
    settings = {"query_id": "1", "query_id_writable": True, "confirm_query_id_writable": True,
                "query_id_note": None, "confirm_query_id_note": None, "token": None,
                "token_page": "", "query_page": "", f"{field}_writable": not outranked,
                f"{field}_note": "Named <here>." if outranked else None}
    html = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        f"const S={{state:{{settings:{json.dumps(settings)},statements:[],sync:{{}}}}}};",
        *_SETTINGS_STANDINS,
        *_page_fns("settingsPanel"),
        "console.log(JSON.stringify(settingsPanel()));",
    ])

    def tag(of: str) -> str:
        start = html.index(f'id="{of}"')
        return html[start:html.index(">", start)]

    assert ("disabled" in tag(box), "disabled" in tag(f"{box}save")) == (outranked, outranked)
    assert ("Named &lt;here&gt;." in html) is outranked, html


def test_the_settings_endpoint_stores_tiles_and_stores_the_default_as_absence(populated):
    """A chosen arrangement round-trips, and the default and a reset both store
    nothing.

    Absence for the default, because a stored copy of today's default would freeze
    it for this reader when the default later changes. A refused list must leave
    the stored one exactly as it was, because a 400 that half-applied would be a
    grid with a hole in it on the next load.
    """
    four = ["win_rate", "net_pnl", "profit_factor", "avg_pnl"]

    def stored() -> Mapping[str, Any]:
        return web.prefs.read(Home(populated, RAW_DIR)).stored

    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, saved = _post(base, "/api/settings", {"tiles": four})
        assert (status, saved["ok"]) == (200, True)
        assert stored()["tiles"] == four
        assert _get(base, "/api/state")[1]["settings"]["tiles"] == four

        status, bad = _post(base, "/api/settings", {"tiles": four[:3]})
        assert (status, bad["kind"]) == (400, "tiles")
        assert _get(base, "/api/state")[1]["settings"]["tiles"] == four, (
            "a refused tile list changed what was stored"
        )

        status, same = _post(base, "/api/settings", {"tiles": list(web.prefs.TILE_DEFAULT)})
        assert (status, same["ok"]) == (200, True)
        assert "tiles" not in stored(), "the default was stored as a copy"

        _post(base, "/api/settings", {"tiles": four})
        status, reset = _post(base, "/api/settings", {"tiles": None})
        assert (status, reset["ok"]) == (200, True)
        assert "tiles" not in stored(), "a reset left a stored arrangement"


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
        "const S={tab:'t'}; const settingsView={};",
        f"const VIEW={{t:{{preserve:()=>{json.dumps([f['id'] for f in before])}}}}};",
        f"document.activeElement=document.getElementById({json.dumps(focused)});",
        *_page_fns("preserveInputs", "restoreInputs"),
        "const keep=preserveInputs();",
        f"nodes={json.dumps(after)}.map(node); document.activeElement=null;",
        "restoreInputs(keep);",
        "console.log(JSON.stringify(Object.fromEntries(nodes.map(n=>[n.id,",
        "  {value:n.value,focused:document.activeElement===n,caret:n.selectionStart}]))));",
    ])


def test_a_feed_reading_that_lands_after_the_first_render_is_what_the_field_shows():
    """The first render runs before the feed answers ("Checking the feed..."), so a
    0DTE reading field is empty then, and a preserver that wrote that text back
    would blank the reading the next render puts in the markup, or keep an old
    one while the ladder below uses the new.

    A reading field renders from state its own handler writes on every keystroke,
    so it is `data-bound` (tests/frontend/zdte-view.test.mjs), and the preserver
    carries only its focus and caret. Text typed into an unbound field is still
    carried.
    """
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


def test_a_reading_in_the_hash_is_masked_as_its_own_field():
    """A level grouped in threes is that level, and a VIX of 18.250 stays 18.25:
    read as 18250 it would draw an expected move near 1100% with no warning."""
    out = _hash_harness([
        "location.hash='#tab=odte&spx=7,706&vix=18.250&call=7.780&put=7,600';",
        "applyHash();",
        "console.log(JSON.stringify([Z.zspx,Z.zvix,Z.zcall,Z.zput]));",
    ])
    assert out == ["7706", "18.250", "7780", "7600"]


def test_every_font_the_stylesheet_names_is_shipped_served_and_licensed(populated):
    """Each `@font-face` source is a file under static/, of a type the server
    will send, with the Open Font License beside it.

    Three failures, each silent. A missing file falls back to the system stack
    with no error on screen, so the page looks slightly different on every
    machine. A missing STATIC_TYPES entry is the same fallback, via a 404. And
    OFL 1.1 permits redistributing Geist only with its license travelling
    alongside, so the files may not ship without it.
    """
    sources = [re.match(r"url\(([^)]+)\)", rule.decls["src"])[1]
               for rule in rules() if rule.at == "@font-face"]
    assert sources, "app.css declares no font face"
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
        import urllib.request
        for src in sources:
            with urllib.request.urlopen(base + src, timeout=10) as res:
                assert res.headers["Content-Type"] == "font/woff2"


def test_the_strategy_ranking_sums_the_same_money_as_the_scoreboard(state, populated):
    """The ranking reads the lifecycles; the tiles read month_stats. Over all time
    the decided cards, plus whatever IBKR booked inside a card still running, must
    sum to what Avg P&L per Trade implies, or the Best Strategy tile is ranking
    different money from the tiles beside it. Recomputed, not pinned.
    """
    from optjournal.stored import orders
    from optjournal.strategies import position_groups

    at = state["stats"]
    assert at["closes"], "the fixture has no close"
    conn = connect(populated)
    try:
        cards = position_groups(Books(conn)["OPT"].campaigns, orders(conn, "OPT"), marks={})
    finally:
        conn.close()
    running = sum(e.realized_pnl.base for card in cards if not card.is_decided
                  for e in card.campaign.episodes)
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
    month, not everything, because a lifetime answer on a one-month dashboard is the
    defect the first check would not see.
    """
    from optjournal.scope import EVERYTHING
    from optjournal.stats import month_stats, strategy_ranking
    from optjournal.stored import orders
    from optjournal.strategies import fill_shapes, position_groups

    conn = connect(populated)
    try:
        shapes = fill_shapes(position_groups(Books(conn)["OPT"].campaigns, orders(conn, "OPT"),
                                             marks={}))
        closing = {str(r["trade_id"]) for r in conn.execute(
            "SELECT trade_id FROM trades WHERE asset_category = 'OPT'"
            " AND open_close LIKE '%C%' AND fifo_pnl_realized IS NOT NULL")}
        assert closing and closing <= set(shapes), closing - set(shapes)
        one = dict.fromkeys(shapes, "every shape")
        closes = {}
        for month in state["months"]:
            ranked = strategy_ranking(conn, month, shapes=one, asset_category="OPT",
                                      scope=EVERYTHING)["best"]
            stats = month_stats(conn, month)
            closes[month] = stats.closes
            if not stats.closes:
                assert ranked is None, month
                continue
            assert (ranked["decided"], ranked["pnl"]["base"]) == (
                stats.closes, pytest.approx(stats.net_pnl.base)), month
    finally:
        conn.close()

    quiet = min((m for m in closes if closes[m]), key=closes.__getitem__)
    picked = build_state(ServeConfig(Home(populated, RAW_DIR), query_id=None),
                         month=quiet)["stats"]
    ranked = [r for r in (picked["best_strategy"], picked["worst_strategy"]) if r]
    assert ranked and sum(r["decided"] for r in ranked) <= closes[quiet] \
        < state["stats"]["closes"]


def test_trader_can_split_a_window_roll_and_restore_it_after_reopening(tmp_path):
    path = tmp_path / "journal.db"
    with open_journal(path) as conn:
        journal_of(conn, [
            ("1", "U1", "101", "2026-08-03 10:00:00", -1, "O", 0, "A"),
            ("2", "U1", "102", "2026-08-07 10:00:00", 1, "C", -35, "A"),
            ("3", "U1", "103", "2026-08-07 10:00:24", -1, "O", 0, "B"),
            ("4", "U1", "104", "2026-08-12 10:00:00", 1, "C", 17, "B"),
        ])
    with web.serve_ephemeral(db_path=path, archive_dir=tmp_path / "raw") as base:
        joined, = _get(base, "/api/state")[1]["lifecycles"]
        roll, = [ev for ev in joined["events"] if ev["kind"] == "roll"]
        request = {"split": True, "pair": roll["split_pair"]}
        assert request["pair"] == ["t:2", "t:3"]
        assert _post(base, "/api/links", {**request, "pair": ["t:1", "t:3"]})[0] == 409
        assert _post(base, "/api/links", request) == (200, {"ok": True})
        assert _post(base, "/api/links", request) == (200, {"ok": True})
    with web.serve_ephemeral(db_path=path, archive_dir=tmp_path / "raw") as base:
        parted = _get(base, "/api/state")[1]["lifecycles"]
        assert len(parted) == 2
        assert sum(lc["realized_pnl"]["base"] for lc in parted) == joined["realized_pnl"]["base"]
        assert all(lc["rolls"] == 0 and lc["splits"] == [request["pair"]] for lc in parted)
        assert all(lc["link_candidates"] == [] for lc in parted)
        # A manual join cannot silently undo the explicit correction.
        assert _post(base, "/api/links", {"pair": [lc["filed"] for lc in parted]})[0] == 400
        for lc in parted:
            entry = {"anchor": lc["anchor"], "lessons": "saved"}
            assert _post(base, "/api/journal", entry)[0] == 200
        assert _post(base, "/api/links", {**request, "unlink": True})[0] == 409
        clear = {"anchor": parted[0]["anchor"], "lessons": ""}
        assert _post(base, "/api/journal", clear)[0] == 200
        assert _post(base, "/api/links", {**request, "unlink": True})[0] == 200
        restored, = _get(base, "/api/state")[1]["lifecycles"]
        assert restored["events"] == joined["events"] and restored["splits"] == []


def test_trade_collateral_is_writable_and_only_changes_strategy_reporting(tmp_path):
    path = tmp_path / "journal.db"
    with open_journal(path) as conn:
        journal_of(conn, [("1", "U1", "101", "2026-08-03 10:00:00", -1, "O", 0),
                          ("2", "U1", "102", "2026-08-05 10:00:00", 1, "C", 31)])
    with web.serve_ephemeral(db_path=path, archive_dir=tmp_path / "raw") as base:
        before = _get(base, "/api/state")[1]
        card, = before["lifecycles"]
        assert card["collateral"]["quantity"] == 50000
        change = {"anchor": card["anchor"], "filed": card["filed"], "kind": "cash_secured_put"}
        assert _post(base, "/api/collateral", change)[0] == 400
        assert _post(base, "/api/collateral", {**change, "enabled": True})[0] == 200
        after = _get(base, "/api/state")[1]
        assert after["lifecycles"][0]["label"] == "Cash-secured put"
        assert after["stats"]["best_strategy"]["label"] == "Cash-secured put"
        assert after["lifecycles"][0]["realized_pnl"] == card["realized_pnl"]
        assert _post(base, "/api/collateral", {**change, "enabled": False})[0] == 200
        assert _get(base, "/api/state")[1]["lifecycles"][0]["label"] == card["label"]


def test_a_card_cannot_be_linked_to_itself_and_is_offered_no_such_link(populated):
    """A link's two keys each name the card holding a fill, so one key twice is one
    position, not two decisions: refused, and no card lists itself as a candidate."""
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _, state = _get(base, "/api/state")
        card = next(lc for lc in state["lifecycles"] if lc["anchor"])
        reply = _post(base, "/api/links", {"pair": [card["filed"], card["filed"]]})
    assert reply == (400, {"ok": False, "kind": "link",
                           "message": "a position cannot be linked to itself."})
    assert all(lc["anchor"] not in lc["link_candidates"]
               for lc in state["lifecycles"] if lc["anchor"])


def test_a_link_across_asset_categories_is_refused(populated):
    """A stock card and an option card on one underlying are two categories' cards,
    which no card can hold both of, so the link is refused as the page never offers
    it, and nothing is stored."""
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _, options = _get(base, "/api/state")
        _, stock = _get(base, "/api/state?type=equities")
        held = {lc["underlying"]: lc["filed"] for lc in stock["lifecycles"] if lc["anchor"]}
        option = next(lc for lc in options["lifecycles"]
                      if lc["anchor"] and lc["underlying"] in held)
        pair = [held[option["underlying"]], option["filed"]]
        reply = _post(base, "/api/links", {"pair": pair})
        _, after = _get(base, "/api/state")
    assert reply == (400, {"ok": False, "kind": "link", "message": (
        "STK and OPT are different asset categories, so they cannot be one position.")})
    assert after["lifecycles"] == options["lifecycles"]


def test_the_page_default_is_the_current_month_and_absent_stays_all_time(populated):
    """`month=current` is what the page sends with no month chosen, and the
    server resolves it to the month today falls in, newest of `month_range`.
    No month at all stays all-time, so the CLI keeps its reading.
    """
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _, current = _get(base, "/api/state?month=current")
        _, absent = _get(base, "/api/state")
    assert current["selected_month"] == current["month_range"][0]
    assert absent["selected_month"] is None
    assert absent["current_month"] == current["current_month"] == current["month_range"][0]


def test_the_odte_refresh_fetches_now_and_answers_a_fresh_reading(populated):
    """Opening the tab fetches the S&P and VIX and answers the reading as of now.
    The network is stubbed: a prior session for the S&P and a live VIX bar, both
    landing at the moment of the request, which is exactly what makes them fresh.
    """
    from optjournal.marketdata import Bar

    now = datetime.now(UTC)
    week = [int((now - timedelta(days=d)).timestamp()) for d in range(7, 0, -1)]

    def fake(symbol, **_):
        level = 7700.0 if symbol == "^GSPC" else 15.0
        return [Bar(ts=ts, open=level, close=level + i) for i, ts in enumerate(week)]

    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR,
                             feeds=replace(Feeds.offline(), bars=fake)) as base:
        status, reply = _post(base, "/api/odte/refresh", {})
    assert (status, reply["ok"], reply["error"]) == (200, True, None)
    assert reply["context"]["fresh"] is True, reply["context"]["stale_reason"]


def test_a_failed_odte_refresh_says_so_and_the_reading_is_not_fresh(populated):
    """Offline, the reply names the failure, and a reading older than the settle
    is not called fresh."""
    from optjournal import bars
    from optjournal.marketdata import Bar

    def offline(symbol, **_):
        raise FetchError(f"{symbol} 1d: URLError: nodename nor servname")

    conn = connect(populated)
    for sym, level in (("^GSPC", 7704.13), ("^VIX", 15.11)):
        bars.upsert_bars(conn, conid=sym, symbol=sym, bar_size="1d", source="yahoo",
                         bars=[Bar(ts=1790000000, open=level, close=level)])
    # Fetched after that session's settle, and long before the last one.
    conn.execute("UPDATE price_bars SET fetched_at = '2026-09-22T00:00:00+00:00'")
    conn.commit()
    conn.close()
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR,
                             feeds=replace(Feeds.offline(), bars=offline)) as base:
        status, reply = _post(base, "/api/odte/refresh", {})
    assert (status, reply["ok"]) == (200, True)
    assert "URLError" in reply["error"]
    assert reply["context"]["fresh"] is False
    said = (reply["error"], reply["context"]["stale_reason"])
    assert all(sentence.endswith(".") for sentence in said), said


def test_a_price_alert_round_trips_and_an_empty_box_clears_it(populated):
    """Set above and below, read them back, then clear one side only: key-present
    semantics, the same as the earnings date."""
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        _post(base, "/api/watchlist",
              {"action": "add", "symbol": "SPY", "alert_above": "800", "alert_below": "650.5"})
        _, state = _get(base, "/api/state")
        spy = next(w for w in state["watchlist"] if w["symbol"] == "SPY")
        assert (spy["alert_above"], spy["alert_below"]) == (800.0, 650.5)
        _post(base, "/api/watchlist", {"action": "add", "symbol": "SPY", "alert_above": ""})
        _, state = _get(base, "/api/state")
    spy = next(w for w in state["watchlist"] if w["symbol"] == "SPY")
    assert (spy["alert_above"], spy["alert_below"]) == (None, 650.5)


def test_adding_a_symbol_fetches_its_history_at_once(populated):
    """A new watch arrives with its figures, not dashes until the next job, because
    the add fetches the daily history under the key the job would use."""
    from optjournal.marketdata import Bar

    asked: list[tuple[str, str]] = []

    def fake(symbol, *, bar_size, start, end, **_):
        asked.append((symbol, bar_size))
        return [Bar(ts=end - 86400 * i, open=10.0, close=10.0 + i % 3)
                for i in range(200, 0, -1)]

    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR,
                             feeds=replace(Feeds.offline(), bars=fake)) as base:
        status, reply = _post(base, "/api/watchlist", {"action": "add", "symbol": "zzzq"})
        _, state = _get(base, "/api/state")
    assert (status, reply["fetch_error"]) == (200, None)
    assert asked == [("ZZZQ", "1d")]
    row = next(w for w in state["watchlist"] if w["symbol"] == "ZZZQ")
    assert row["closes"] > 100 and row["bx_daily"] is not None


def test_saving_a_field_does_not_refetch(populated):
    """Only an insert is a new watch; saving an alert on a watched symbol must not
    spend a request."""
    calls: list[str] = []
    feeds = replace(Feeds.offline(), bars=lambda s, **k: calls.append(s) or [])
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR, feeds=feeds) as base:
        _post(base, "/api/watchlist", {"action": "add", "symbol": "SPY"})
        calls.clear()
        _post(base, "/api/watchlist", {"action": "add", "symbol": "SPY", "alert_above": "900"})
    assert calls == []


def test_a_new_watch_fetches_once_and_a_bare_re_add_changes_nothing(populated):
    """The first bar and earnings fetch follows the insert, whatever the add
    carried, and a re-add of a watched symbol changes and asks nothing."""
    asked: list[str] = []
    feeds = replace(Feeds.offline(), bars=lambda s, **k: asked.append(f"bars {s}") or [],
                    earnings=lambda s: asked.append(f"earnings {s}") or None)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR, feeds=feeds) as base:
        _, first = _post(base, "/api/watchlist",
                         {"action": "add", "symbol": "ZZZQ", "note": "at the add"})
        on_insert = sorted(asked)
        asked.clear()
        _, again = _post(base, "/api/watchlist", {"action": "add", "symbol": "ZZZQ"})
    assert (first["changed"], again["changed"]) == (1, 0)
    assert on_insert == ["bars ZZZQ", "earnings ZZZQ"], "the insert fetched nothing"
    assert asked == [], "the re-add fetched"


def test_a_watchlist_save_counts_a_change_only_where_a_stored_value_moves(populated):
    """A field saved as it is already stored changes nothing, so the page can say
    "Nothing changed": a save counts as a change only where some stored value
    moves, a cleared one included, whatever else the body carries."""
    feeds = replace(Feeds.offline(), bars=lambda *_a, **_k: [])
    saves = [{"note": "a note", "alert_above": "900"}, {"note": "a note"},
             {"alert_above": "900.0"}, {"note": "a note", "alert_above": "901"},
             {"note": ""}, {"note": ""}, {"earnings_on": "2026-10-28"},
             {"earnings_on": "2026-10-28", "alert_below": ""},
             {"alert_below": "50"}, {"alert_below": "50"}]
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR, feeds=feeds) as base:
        _post(base, "/api/watchlist", {"action": "add", "symbol": "ZZZQ"})
        changed = [_post(base, "/api/watchlist",
                         {"action": "add", "symbol": "ZZZQ", **save})[1]["changed"]
                   for save in saves]
    assert changed == [1, 0, 0, 1, 1, 0, 1, 0, 1, 0]


def test_adding_a_symbol_fetches_its_earnings_date(populated):
    """A new watch arrives with its earnings countdown, not a dash until you type
    one, because the add asks Nasdaq once."""
    from optjournal import earnings

    asked: list[str] = []

    def fake(symbol, **_):
        asked.append(symbol)
        return earnings.Earnings(day="2099-10-28", confirmed=False, timing=None)

    feeds = replace(Feeds.offline(), bars=lambda *_a, **_k: [], earnings=fake)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR, feeds=feeds) as base:
        _post(base, "/api/watchlist", {"action": "add", "symbol": "zzzq"})
        _, state = _get(base, "/api/state")
    assert asked == ["ZZZQ"]
    row = next(w for w in state["watchlist"] if w["symbol"] == "ZZZQ")
    assert (row["earnings_date"], row["earnings_source"]) == ("2099-10-28", "estimated")


def test_a_refresh_asks_for_an_earnings_date_once_a_day(populated):
    """Earnings ride the quote route, but a company confirming its date is a
    quarterly event, so one request per symbol per day, whatever the quote
    cadence."""

    calls: list[str] = []
    feeds = replace(Feeds.offline(), earnings=lambda s, **k: calls.append(s) or None)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR, feeds=feeds) as base:
        _post(base, "/api/watchlist", {"action": "add", "symbol": "zzzq"})
        calls.clear()
        _, first = _get(base, "/api/quotes")
        asked_first = list(calls)
        _, second = _get(base, "/api/quotes")
    assert asked_first == [], "the add just asked; a refresh must not ask again"
    assert (first["earnings_asked"], second["earnings_asked"]) == (0, 0)


def test_a_failed_earnings_fetch_keeps_its_date_and_its_stale_stamp(tmp_path):
    """A failed fetch confirms nothing, so it keeps the date it has, whole, and the
    stamp that says the date is stale, so the next refresh asks again rather than a
    dead endpoint going quiet for 20 hours behind a date nobody confirmed. A date
    that did not move gives the page no reason to reload its state."""
    db = tmp_path / "j.db"
    _stale_earnings_row(db)
    calls: list[str] = []

    def offline(symbol, **_):
        calls.append(symbol)
        raise FetchError(f"{symbol} earnings: URLError")

    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw",
                             feeds=replace(Feeds.offline(), earnings=offline)) as base:
        _, first = _get(base, "/api/quotes")
        _, second = _get(base, "/api/quotes")
    assert calls == ["AMD", "AMD"], "a failure was stamped as checked"
    assert (first["earnings_asked"], second["earnings_asked"]) == (0, 0), (
        "the page reloads its state for dates that did not move")
    with open_journal(db) as conn:
        row = conn.execute("SELECT earnings_next, earnings_confirmed, earnings_timing,"
                           " earnings_checked_at FROM watchlist WHERE symbol = 'AMD'").fetchone()
    assert tuple(row) == ("2026-10-28", 1, "after close", "2026-01-01T00:00:00+00:00")


def test_a_failed_earnings_fetch_is_logged_with_its_symbol(tmp_path, caplog):
    """A dead endpoint keeps a date stale and asks again, and the reply only counts
    what was stored, so the log is where a failure shows, above debug and naming
    the symbol, as the reply names a failed quote or rank."""
    db = tmp_path / "j.db"
    _stale_earnings_row(db)

    def offline(symbol, **_):
        raise FetchError(f"{symbol} earnings: URLError")

    with caplog.at_level(logging.DEBUG, logger="optjournal.watchlist"):
        watchlist.refresh_earnings(db, ["AMD"], replace(Feeds.offline(), earnings=offline))
    said = [(r.levelno, r.getMessage()) for r in caplog.records
            if r.name == "optjournal.watchlist"]
    assert said and all(level > logging.DEBUG and "AMD" in message
                        for level, message in said), said


def _watching(tmp_path, *symbols: str) -> Path:
    """Watched symbols whose earnings were checked just now, so only quotes and
    ranks are asked."""
    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        conn.executemany("INSERT INTO watchlist (symbol, added_at, earnings_checked_at)"
                         " VALUES (?, 'x', ?)",
                         [(s, datetime.now(UTC).isoformat()) for s in symbols])
        conn.commit()
    return db


def test_the_quotes_are_asked_together_and_a_failure_stays_its_symbols(tmp_path):
    """Asked one after another, a dozen symbols take 10 to 20 s, so the quotes are
    asked together. Each fetch here waits for the other two, so asked in turn the
    first breaks the barrier after five seconds and the route answers 500. One
    symbol's failure still blanks only its own row."""
    from optjournal.marketdata import Quote

    together = threading.Barrier(3, timeout=5)

    def quote(symbol, **_):
        together.wait()
        if symbol == "BBB":
            raise FetchError("BBB quote: down")
        return Quote(price=10.0, at=1, previous_close=9.0, name=None)

    feeds = replace(Feeds.offline(), quote=quote, ranks=lambda symbols: {})
    db = _watching(tmp_path, "AAA", "BBB", "CCC")
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path, feeds=feeds) as base:
        status, reply = _get(base, "/api/quotes")
    assert status == 200, reply
    assert sorted(reply["quotes"]) == ["AAA", "CCC"]
    assert reply["failed"] == ["BBB"]


def _strict(body: bytes) -> Any:
    """`body` as a browser's `JSON.parse` reads it: Python's `json` also takes
    NaN and Infinity, which are no JSON."""
    def refuse(token: str) -> Any:
        raise ValueError(f"{token} is not JSON")

    return json.loads(body, parse_constant=refuse)


def test_a_figure_a_feed_sends_as_nan_or_infinity_is_no_figure(tmp_path):
    """Python's `json` reads `NaN` and `Infinity` as floats. Taken as a price, one
    symbol's would go into the quotes reply as a token the page cannot parse, and
    every symbol's quote would be lost with it."""
    import urllib.request

    from optjournal.marketdata import parse_quote

    def quote(symbol, **_):
        price = {"AAA": "NaN", "BBB": "Infinity"}.get(symbol, "10.5")
        meta = {"regularMarketPrice": "@price", "regularMarketTime": 1786114925,
                "chartPreviousClose": "@close"}
        sent = json.dumps({"chart": {"error": None, "result": [{"meta": meta}]}})
        return parse_quote(json.loads(sent.replace('"@price"', price).replace(
            '"@close"', "-Infinity")), symbol=symbol)

    db = _watching(tmp_path, "AAA", "BBB", "CCC")
    feeds = replace(Feeds.offline(), quote=quote, ranks=lambda symbols: {})
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path, feeds=feeds) as base, \
            urllib.request.urlopen(f"{base}/api/quotes", timeout=10) as response:
        reply = _strict(response.read())
    assert {name: (q["price"], q["previous_close"]) for name, q in reply["quotes"].items()
            } == {"AAA": (None, None), "BBB": (None, None), "CCC": (10.5, None)}


def test_a_close_a_feed_sends_as_infinity_is_not_stored_as_one(tmp_path):
    """A bar whose close is `Infinity` was stored as one, and the realised vol
    read over it failed every state read until the bar was replaced."""
    import urllib.request

    from optjournal.marketdata import parse_chart

    sessions = [datetime.now(UTC) - timedelta(days=back) for back in range(40, 0, -1)]
    stamps = [int(day.replace(hour=14, minute=30).timestamp())
              for day in sessions if day.weekday() < 5]
    closes: list[float | str] = [100.0 + n for n in range(len(stamps))]
    closes[-3] = "@infinity"
    quote = {"open": closes, "close": closes}
    chart = json.dumps({"chart": {"error": None, "result": [
        {"timestamp": stamps, "indicators": {"quote": [quote]}}]}}).replace(
        '"@infinity"', "Infinity")

    def bars(symbol, *, bar_size, start, end):
        return parse_chart(json.loads(chart), symbol=symbol, bar_size=bar_size)

    db = tmp_path / "j.db"
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path,
                             feeds=replace(Feeds.offline(), bars=bars)) as base:
        _, added = _post(base, "/api/watchlist", {"action": "add", "symbol": "AAA"})
        assert (added["ok"], added["fetch_error"]) == (True, None), added
        with urllib.request.urlopen(f"{base}/api/state", timeout=10) as response:
            state = _strict(response.read())
    (row,) = state["watchlist"]
    assert row["realised_vol"] is not None, "premise: the vol is read over the closes"

def _rank(rank: float = 50.0):
    from optjournal.tasty import IvRank

    return IvRank(rank=rank, iv_index=40.0, as_of=1796914123)


def test_an_iv_rank_is_kept_a_quarter_hour_and_a_failure_is_asked_again(tmp_path, clock):
    """A refresh need not ask again for figures that move with the session. One
    request covers every symbol due, an answer is kept a quarter of an hour of the
    wall clock, which a laptop asleep keeps counting, tastytrade's "no rank"
    included, and a failed request is asked again on the next refresh."""
    asked: list[list[str]] = []
    down = [True]

    def ranks(symbols):
        asked.append(sorted(symbols))
        if down[0]:
            raise FetchError("tastytrade market-metrics: HTTP 500")
        return {"AMD": _rank()}

    db = _watching(tmp_path, "AMD", "NONE")
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path,
                             feeds=replace(Feeds.offline(), ranks=ranks)) as base:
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
        clock["t"] += timedelta(seconds=watchlist.IV_RANK_MAX_AGE_S)
        _get(base, "/api/quotes")
    assert len(asked) == 3, "a rank past its age is not asked again"


def test_a_failed_refresh_keeps_the_ranks_already_in_hand(tmp_path):
    """A symbol added between two refreshes is asked for alone. When that request
    fails, the symbols answered earlier still carry their ranks."""
    def ranks(symbols):
        if "NEW" in symbols:
            raise FetchError("tastytrade market-metrics: HTTP 500")
        return {"AMD": _rank(12.5)}

    db = _watching(tmp_path, "AMD")
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path,
                             feeds=replace(Feeds.offline(), ranks=ranks)) as base:
        _get(base, "/api/quotes")
        with open_journal(db) as conn:
            conn.execute("INSERT INTO watchlist (symbol, added_at, earnings_checked_at)"
                         " VALUES ('NEW', 'x', ?)", (datetime.now(UTC).isoformat(),))
            conn.commit()
        _, reply = _get(base, "/api/quotes")
    assert (reply["ranks"]["AMD"]["rank"], reply["ranks"]["AMD"]["band"]) == (12.5, "lower")
    assert reply["ranks_failed"] == ["NEW"]


@pytest.mark.parametrize("problem", ["CredentialsMissing", "CredentialsRefused",
                                     "CredentialsUnreadable"])
def test_ranks_that_wait_on_credentials_say_so_and_are_not_failures(tmp_path, problem):
    """With no tastytrade credentials saved, a pair tastytrade refuses, or a
    keyring that cannot be read, no retry brings a rank back until the reader
    acts, and nothing was asked of tastytrade. The reply carries the sentence that
    says what to do, and lists nothing as failed, which the page words as "press
    Refresh to try again"."""
    from optjournal import tasty

    def ranks(symbols):
        raise getattr(tasty, problem)("save the pair in Settings")

    db = _watching(tmp_path, "AMD")
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path,
                             feeds=replace(Feeds.offline(), ranks=ranks)) as base:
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


def test_the_earnings_refresh_holds_no_write_lock_while_it_asks_nasdaq(tmp_path):
    """Each fetch can take up to 15 s, so a refresh that wrote after the first
    symbol and committed after the last would run every later fetch inside an open
    write transaction, and a watchlist save meanwhile would get 503. Probed from
    inside the fetch, another connection must be able to start a write. The
    fetches run side by side, so the probes take turns, because one probe's write
    lock is not the refresh's."""
    from optjournal import earnings

    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        for symbol in ("AAA", "BBB", "CCC"):
            conn.execute("INSERT INTO watchlist (symbol, added_at)"
                         " VALUES (?, '2026-01-01')", (symbol,))
        conn.commit()
    blocked: list[str] = []
    turns = threading.Lock()

    def fetch(symbol, **_):
        with turns:
            probe = sqlite3.connect(db, timeout=0)
            try:
                probe.execute("BEGIN IMMEDIATE")
                probe.rollback()
            except sqlite3.OperationalError:
                blocked.append(symbol)
            finally:
                probe.close()
        if symbol == "BBB":
            raise FetchError("BBB earnings: URLError")
        return earnings.Earnings(day="2099-10-28", confirmed=True, timing=None)

    stored = watchlist.refresh_earnings(db, ["AAA", "BBB", "CCC"],
                                        replace(Feeds.offline(), earnings=fetch))
    with open_journal(db) as conn:
        rows = {r["symbol"]: (r["earnings_next"], bool(r["earnings_checked_at"]))
                for r in conn.execute("SELECT * FROM watchlist")}
    assert blocked == [], f"a fetch ran while the journal was write-locked: {blocked}"
    assert stored == 2
    assert rows == {"AAA": ("2099-10-28", True), "BBB": (None, False),
                    "CCC": ("2099-10-28", True)}


def _earnings_rows(db: Path) -> dict[str, tuple]:
    with open_journal(db) as conn:
        return {r["symbol"]: (r["earnings_next"], r["earnings_confirmed"],
                              r["earnings_timing"], r["earnings_feed"],
                              bool(r["earnings_checked_at"]))
                for r in conn.execute("SELECT * FROM watchlist")}


def test_tastytrade_fills_in_the_earnings_dates_nasdaq_does_not_have(tmp_path, clock):
    """Nasdaq is asked first, since it says whether a date is announced or
    estimated. The symbols it has no date for, and the one it could not be asked
    about, go to tastytrade in ONE request. tastytrade lists the next report or
    the most recent one, so a date already past is no answer; one with a release
    time is taken as announced and one without as an estimate. Each row keeps
    which feed answered."""
    from optjournal import earnings, tasty

    clock["t"] = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)
    ahead, gone = "2027-01-09", "2026-11-10"
    symbols = ["DOWN", "FIRM", "FUND", "GONE", "LOOSE", "NASDAQ", "TODAY"]
    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        for symbol in symbols:
            conn.execute("INSERT INTO watchlist (symbol, added_at, earnings_next,"
                         " earnings_confirmed) VALUES (?, '2026-01-01', '2098-01-01', 1)",
                         (symbol,))
        conn.commit()
    asked: list[list[str]] = []

    def nasdaq(symbol):
        if symbol == "DOWN":
            raise FetchError("DOWN earnings: URLError")
        return earnings.Earnings(day="2099-01-15", confirmed=False, timing=None) \
            if symbol == "NASDAQ" else None

    def theirs(symbols):
        asked.append(sorted(symbols))
        return {
            "FIRM": tasty.EarningsReport(day=ahead, timing="after close"),
            "LOOSE": tasty.EarningsReport(day=ahead, timing=None),
            "GONE": tasty.EarningsReport(day=gone, timing="after close"),
            # The ET day itself is still ahead: the report is today's.
            "TODAY": tasty.EarningsReport(day="2026-12-10", timing="before open"),
        }

    stored = watchlist.refresh_earnings(
        db, symbols, replace(Feeds.offline(), earnings=nasdaq, reports=theirs))
    assert asked == [["DOWN", "FIRM", "FUND", "GONE", "LOOSE", "TODAY"]], (
        "tastytrade is asked once, and not about a symbol Nasdaq dated")
    assert stored == 6
    assert _earnings_rows(db) == {
        # Neither feed answered: the stored date stays, to be asked again.
        "DOWN": ("2098-01-01", 1, None, None, False),
        "FIRM": (ahead, 1, "after close", "tastytrade", True),
        "FUND": (None, None, None, None, True),
        "GONE": (None, None, None, None, True),
        "LOOSE": (ahead, 0, None, "tastytrade", True),
        "NASDAQ": ("2099-01-15", 0, None, "nasdaq", True),
        "TODAY": ("2026-12-10", 1, "before open", "tastytrade", True),
    }


def test_a_date_already_past_is_no_answer_from_either_feed(tmp_path, clock):
    """Nasdaq can name the report a company has just made. Stored, it would read
    "past" on every refresh and keep the symbol from tastytrade, which may list
    the next one."""
    from optjournal import earnings, tasty

    clock["t"] = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)
    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        for symbol in ("GONE", "LATE"):
            conn.execute("INSERT INTO watchlist (symbol, added_at) VALUES (?, 'x')",
                         (symbol,))
        conn.commit()
    asked: list[list[str]] = []

    def nasdaq(symbol):
        return earnings.Earnings(day="2026-12-08", confirmed=True, timing="after close")

    def theirs(symbols):
        asked.append(sorted(symbols))
        return {"LATE": tasty.EarningsReport(day="2027-03-04", timing=None)}

    watchlist.refresh_earnings(
        db, ["GONE", "LATE"], replace(Feeds.offline(), earnings=nasdaq, reports=theirs))
    assert asked == [["GONE", "LATE"]]
    assert _earnings_rows(db) == {
        "GONE": (None, None, None, None, True),
        "LATE": ("2027-03-04", 0, None, "tastytrade", True)}


def test_a_symbol_neither_feed_dates_is_estimated_from_its_past_reports(tmp_path, clock):
    """For weeks after a report Nasdaq has no date and tastytrade lists the one
    just made. Such a symbol gets an estimate from its past report days, marked
    as one. Not a fund, and not a symbol whose stored feed date stands while
    Nasdaq merely failed; and our own estimate is made again each refresh."""
    from optjournal import earnings, tasty

    clock["t"] = datetime(2026, 12, 21, 15, 0, tzinfo=UTC)
    db = tmp_path / "j.db"
    stored_rows = {"AFTER": (None, None), "FUND": (None, None),
                   "KEPT": ("2027-01-28", None), "OURS": ("2027-02-20", "history"),
                   "PASSED": ("2026-12-17", "nasdaq")}
    with open_journal(db) as conn:
        for symbol, (day, feed) in stored_rows.items():
            conn.execute("INSERT INTO watchlist (symbol, added_at, earnings_next,"
                         " earnings_confirmed, earnings_feed) VALUES (?, 'x', ?, 0, ?)",
                         (symbol, day, feed))
        conn.commit()
    asked: list[str] = []

    def nasdaq(symbol):
        if symbol == "FUND":
            return None
        raise earnings.Malformed("no earnings date in \"Zacks hasn't provided\"")

    def theirs(symbols):
        return {"PASSED": tasty.EarningsReport(day="2026-12-17", timing="after close")}

    def history(symbol, today):
        asked.append(symbol)
        return earnings.Earnings(day="2027-03-18", confirmed=False, timing=None)

    watchlist.refresh_earnings(db, list(stored_rows), replace(
        Feeds.offline(), earnings=nasdaq, reports=theirs, history=history))
    assert sorted(asked) == ["AFTER", "OURS", "PASSED"]
    assert _earnings_rows(db) == {
        "AFTER": ("2027-03-18", 0, None, "history", True),
        "FUND": (None, None, None, None, True),
        "KEPT": ("2027-01-28", 0, None, None, False),
        "OURS": ("2027-03-18", 0, None, "history", True),
        "PASSED": ("2027-03-18", 0, None, "history", True),
    }


@pytest.mark.parametrize("problem", ["CredentialsMissing", "CredentialsRefused",
                                     "CredentialsUnreadable", "FetchError"])
def test_without_tastytrade_every_earnings_date_is_nasdaqs_as_before(tmp_path, problem):
    """A reader with no tastytrade account, or tastytrade having a bad minute,
    gets exactly what Nasdaq alone gave: its date where it has one, none where
    it has none."""
    from optjournal import earnings, tasty

    def theirs(symbols):
        raise getattr(tasty, problem)("not this time")

    def nasdaq(symbol):
        return None if symbol == "SPY" else earnings.Earnings(
            day="2099-01-15", confirmed=True, timing="before open")

    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        for symbol in ("AMD", "SPY"):
            conn.execute("INSERT INTO watchlist (symbol, added_at) VALUES (?, 'x')",
                         (symbol,))
        conn.commit()
    watchlist.refresh_earnings(
        db, ["AMD", "SPY"], replace(Feeds.offline(), earnings=nasdaq, reports=theirs))
    assert _earnings_rows(db) == {
        "AMD": ("2099-01-15", 1, "before open", "nasdaq", True),
        "SPY": (None, None, None, None, True)}


def test_the_earnings_refresh_asks_nasdaq_for_its_symbols_side_by_side(tmp_path):
    """Nasdaq takes 2 to 3 s a symbol, 15 s when it hangs, and the quotes wait on
    these dates, so a pool's width of symbols is in flight at once, with the same
    answers and the same failures as one after another."""
    from optjournal import earnings

    symbols = [f"S{n}" for n in range(watchlist.QUOTE_WORKERS)]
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
            raise FetchError(f"{symbol} earnings: URLError")
        return earnings.Earnings(day="2099-10-28", confirmed=True, timing=None)

    stored = watchlist.refresh_earnings(db, symbols, replace(Feeds.offline(), earnings=fetch))
    with open_journal(db) as conn:
        rows = {r["symbol"]: (r["earnings_next"], bool(r["earnings_checked_at"]))
                for r in conn.execute("SELECT * FROM watchlist")}
    assert alone == [], "the symbols were asked one after another"
    assert stored == len(symbols) - 2
    assert rows == {s: ("2026-01-15", False) if s in ("S2", "S5") else ("2099-10-28", True)
                    for s in symbols}


def test_a_page_served_for_a_check_asks_github_nothing(populated, monkeypatch):
    """The suite serves through `serve_ephemeral`, which is offline unless handed
    a release check of its own."""
    asked: list[str] = []
    monkeypatch.setattr(updates, "_get", lambda url, *, limit: asked.append(url) or b"{}")
    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, reply = _get(base, "/api/update")
        posted, _ = _post(base, "/api/update")
    assert (status, posted, asked) == (200, 502, [])
    assert "latest" not in reply


def test_the_update_button_stages_and_answers_before_restarting(populated, monkeypatch):
    staged = []
    releases = updates.Checked(latest=lambda: updates.Release(
        version="9.9.9", notes="", zip_url="https://x/y.zip"))
    monkeypatch.setattr(updates, "stage", lambda release: staged.append(release.version))
    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR,
                             releases=releases) as base:
        status, reply = _post(base, "/api/update")
    assert (status, reply["version"], staged) == (202, "9.9.9", ["9.9.9"])
    notes = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const notes=[], note=(text,kind)=>notes.push([kind,text]);",
        "const b={id:'updgo',textContent:'Update to 9.9.9',disabled:false,dataset:{},",
        "  classList:{add(){},remove(){}}};",
        "const shell={update:{latest:'9.9.9',available:true}};",
        "async function awaitRestart(){} function draw(){}",
        f"const fetch=async()=>({{status:{status},ok:true,json:async()=>({json.dumps(reply)})}});",
        *_page_fns("bannerPost"), _top_const("SHELL_ACTIONS"),
        "await SHELL_ACTIONS.click['#updgo'](b); console.log(JSON.stringify(notes));",
    ])
    assert notes == [["ok", "Installing version 9.9.9. The page reloads by itself."]], (
        "the page reads the version off the reply the route sends")


@pytest.mark.parametrize("latest", ["the same", "older"])
def test_the_update_button_never_installs_a_version_that_is_not_newer(
        populated, monkeypatch, latest):
    """A banner left open on a server that has since updated can ask again, and
    the server must not stage, swap and restart onto the version it already runs,
    nor a retracted release move a friend back a version. Refused before anything
    is downloaded, and the page's own press over that refusal takes the banner
    down and says why, rather than offering the same click again."""
    current = config.current_version()
    version = current if latest == "the same" else "0.0.1"
    downloads: list[str] = []

    def get(url, **_k):
        downloads.append(url)
        raise OSError("no network in this test")

    releases = updates.Checked(latest=lambda: updates.Release(
        version=version, notes="", zip_url="https://x/y.zip"))
    monkeypatch.setattr(updates, "is_clone", lambda root: False)
    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    monkeypatch.setattr(updates, "_get", get)
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR,
                             releases=releases) as base:
        status, reply = _post(base, "/api/update")
    assert (status, downloads) == (409, [])
    assert f"already version {current}" in reply["message"]
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const notes=[], drawn=[];",
        f"const b={{id:'updgo',textContent:'Update to {version}',disabled:false,dataset:{{}},",
        "  cls:new Set(),get classList(){const c=this.cls;",
        "    return {add:k=>c.add(k),remove:k=>c.delete(k)};}};",
        "const $=sel=>sel==='#updgo'?b:null;",
        f"const shell={{update:{{latest:'{version}',current:'{current}',available:true}}}};",
        "function note(text,kind){notes.push([kind,text]);}",
        "function draw(){drawn.push(shell.update.available);}",
        "async function awaitRestart(){throw new Error('no restart is due');}",
        f"const fetch=async()=>({{ok:false,status:{status},json:async()=>({json.dumps(reply)})}});",
        *_page_fns("bannerPost"), _top_const("SHELL_ACTIONS"),
        "await SHELL_ACTIONS.click['#updgo'](b);",
        "console.log(JSON.stringify({available:shell.update.available,drawn,notes}));",
    ])
    assert out == {"available": False, "drawn": [True, False],
                   "notes": [["ok", reply["message"]]]}, (
        "drawn held at the press, then without the banner, and said in the good tone", out)


def _previous_download(tmp_path: Path, monkeypatch) -> Path:
    """A journal a previous download left in the reader's Downloads, which is
    under `tmp_path / "me"`, the reader's home for this test."""
    old = tmp_path / "me" / "Downloads" / "optjournal-old"
    old.mkdir(parents=True)
    (old / "pyproject.toml").write_text('[project]\nname = "optjournal"\n', encoding="utf-8")
    with sqlite3.connect(old / "journal.db") as held:
        held.execute("CREATE TABLE statements (source_file TEXT, account_id TEXT)")
        held.execute("INSERT INTO statements VALUES ('activity-1.xml', 'U1')")
    held.close()
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path / "me"))
    return old


def test_the_payload_never_looks_for_a_previous_download(tmp_path, monkeypatch):
    """The payload, which a first collection polls every 5 s, walks nothing, because
    on macOS each walk of Downloads, Desktop and Documents for a journal a previous
    download left can ask the reader for access. The offer's own route walks
    once per ask, in the `PreviousJournals` shape."""
    old = _previous_download(tmp_path, monkeypatch)
    listed: list[Path] = []
    iterdir = Path.iterdir

    def listing(self):
        if self.name == "Downloads":
            listed.append(self)
        return iterdir(self)

    monkeypatch.setattr(Path, "iterdir", listing)
    with web.serve_ephemeral(db_path=tmp_path / "journal.db", archive_dir=tmp_path / "raw") as base:
        for _ in range(2):
            _get(base, "/api/state")
        assert listed == [], "a state load looked through Downloads"
        status, reply = _get(base, "/api/install/import")
    assert (status, reply) == (200, {"ok": True, "previous": [str(old)]})
    assert set(reply) == set(get_type_hints(web.PreviousJournals)) and len(listed) == 1


def test_the_import_a_page_offers_is_recorded_beside_the_journal_it_serves(
        tmp_path, monkeypatch):
    """A server whose journal sits outside `config.home()` offers what it finds
    and records the reader's choice beside that journal, where `prepare` for it
    looks."""
    old = _previous_download(tmp_path, monkeypatch)
    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    served = Home.at(tmp_path / "served")
    with web.serve_ephemeral(db_path=served.journal, archive_dir=served.archive) as base:
        (offered,) = _get(base, "/api/install/import")[1]["previous"]
        status, _reply = _post(base, "/api/install/import", {"source": offered})
    assert status == 202
    assert json.loads(served.pending_import.read_text(encoding="utf-8")) == {"source": str(old)}


def test_importing_a_journal_it_did_not_find_is_refused(populated, monkeypatch, tmp_path):
    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    from optjournal import install

    monkeypatch.setattr(install, "previous_journals", lambda *_a, **_k: [])
    with web.serve_ephemeral(db_path=populated, archive_dir=RAW_DIR) as base:
        status, reply = _post(base, "/api/install/import", {"source": str(tmp_path)})
    assert (status, reply["kind"]) == (400, "relocate")
    assert "is not a journal this install found" in reply["message"]


#: How a banner POST can fail, as the fetch stand-in the harness answers with.
_BANNER_FAILURES = {
    "refused": "fetch=async()=>({ok:true,json:async()=>({"
               "ok:false,kind:'relocate',message:'no <b>way</b>'})});",
    "offline": "fetch=async()=>{throw new TypeError('Failed to fetch');};",
    "not json": "fetch=async()=>({ok:true,"
                "json:async()=>{throw new SyntaxError('Unexpected <');}});",
    # Accepted, then the server never came back: awaitRestart gives up and returns.
    "never back": "fetch=async()=>({ok:true,json:async()=>({"
                  "ok:true,boot:'b',wait_s:1,version:'0.2.0'})});",
}


@pytest.mark.parametrize("failure", sorted(_BANNER_FAILURES))
@pytest.mark.parametrize(("button", "busy", "drawn"), [
    ("updgo", "Updating…",
     '<button class="btn" id="updgo">Update to 0.2.0&lt;img src=x&gt;</button>'),
    ("impgo", "Use this journal",
     '<button class="btn" id="impgo" data-source="/x">Use this journal</button>')])
def test_a_banner_button_is_handed_back_after_any_failure(button, busy, drawn, failure):
    """The Update and Use this journal buttons are drawn busy while their POST is
    out, and come back after a network error, a reply that is not JSON, a refusal
    or a wait the server never ended: the restart is no longer under way, and the
    banners are redrawn with each button enabled under its own label, escaped once.
    Pressed here through the shell's own action for it, against every way the POST
    can end short of a reload, the banners drawn by the page's own `appBanners` at
    each draw.
    """
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const notes=[], drawn=[];",
        "const shell={update:{available:true,latest:'0.2.0<img src=x>',current:'0.1.0',",
        "  cannot_apply:null},previous:['/x'],collection:{},restart:null};",
        "const S={state:{account_count:0,collection:{},install:{supervised:true,home:'/h'}}};",
        "function draw(){drawn.push(appBanners());}",
        "function note(text,kind){notes.push(kind);}",
        "async function awaitRestart(){return false;}",
        f"let fetch; {_BANNER_FAILURES[failure]}",
        *_page_fns("appBanners", "bannerPost"), _top_const("SHELL_ACTIONS"),
        f"await SHELL_ACTIONS.click['#{button}']({{dataset:{{source:'/x'}}}});",
        "console.log(JSON.stringify({restart:shell.restart,drawn,notes}));",
    ])
    pressed = re.search(rf'<button class="([^"]*)" id="{button}"[^>]*?( disabled)?>([^<]*)<',
                        out["drawn"][0])
    assert pressed is not None and pressed.groups() == ("btn busy", " disabled", busy), out
    assert out["restart"] is None
    assert drawn in out["drawn"][-1], out["drawn"]
    if failure != "never back":
        assert out["notes"] == ["bad"], "the failure was not reported"


def test_a_restart_under_way_holds_every_button_that_restarts():
    """The wait for a restart is the shell's, not the pressed button's: every
    redraw while it runs (a payload landing, the collection's follow, a failed
    read as the old server goes) draws the Update button busy as "Updating…" and
    the other buttons that restart disabled, so nothing hands one back for a
    second press, and a second press posts nothing. A failed read meanwhile is the
    old server going, which the wait already says, so it says nothing of its own.
    The wait ends in a reload and leaves every button held."""
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const posted=[], notes=[], waits=[];",
        "const b={id:'updgo',textContent:'Update to 0.2.0',disabled:false,dataset:{},",
        "  classList:{add(){},remove(){}}};",
        "Object.assign(shell,{update:{available:true,latest:'0.2.0',current:'0.1.0',",
        "  cannot_apply:null},previous:['/d/x']});",
        "const S={state:{collection:{},account_count:0,code_changed:true,",
        "  install:{supervised:true,restartable:true,home:'/h'}}};",
        "let LOADED=[]; const VIEWS=[];",
        "function note(text,kind){notes.push([kind,text]);}",
        "function dropNote(){} function draw(){} function stateQuery(){return '';}",
        *_HOLD,
        "async function awaitRestart(){await new Promise(r=>waits.push(r)); return true;}",
        "async function fetch(path,opts){",
        "  if(opts&&opts.method==='POST'){posted.push(path);",
        "    return {ok:true,json:async()=>({ok:true,boot:'b',wait_s:9,version:'0.2.0'})};}",
        "  throw new TypeError('Failed to fetch');}",
        _page_const("PAGE_VERSION"),
        *_page_fns("remedy", "staleServerCheck", "renderHold", "appBanners", "bannerPost",
                   "load"),
        _top_const("SHELL_ACTIONS"),
        "const pressed=SHELL_ACTIONS.click['#updgo'](b);",
        "await new Promise(r=>setTimeout(r,0));",
        "const banners=appBanners(); notes.length=0; staleServerCheck(S.state); renderHold();",
        "const stale=hold.innerHTML;",
        "await load(); const read=notes.slice();",
        "const again=SHELL_ACTIONS.click['#updgo'](b);",
        "await new Promise(r=>setTimeout(r,0)); waits.forEach(r=>r());",
        "await pressed; await again;",
        "console.log(JSON.stringify({banners,stale,read,posted,",
        "  after:appBanners()}));",
    ])
    assert '<button class="btn busy" id="updgo" disabled>Updating…</button>' in out["banners"]
    assert 'id="impgo" data-source="/d/x" disabled>Use this journal</button>' in out["banners"]
    assert '<button class="btn" id="restartgo" disabled>Restart now</button>' in out["stale"]
    assert out["read"] == [], "a read the old server did not answer was reported mid-restart"
    assert out["posted"] == ["/api/update"], "a second press posted again"
    assert out["after"] == out["banners"], "the reload handed a button back"


@pytest.mark.parametrize("pressed", ["updgo", "impgo", "restartgo"])
def test_a_press_draws_every_button_that_restarts_from_its_wait(pressed):
    """From the press, while its POST is still out, and not from the first redraw
    after it: the banners and the stale server's banner draw every button that
    restarts held, the pressed one busy, so none looks pressable for a press that
    would post nothing."""
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "let banners='', release;", *_HOLD,
        "const b={id:" + json.dumps(pressed) + ",textContent:'',disabled:false,",
        "  dataset:{source:'/d/x'},classList:{add(){},remove(){}}};",
        "Object.assign(shell,{update:{available:true,latest:'0.2.0',current:'0.1.0',",
        "  cannot_apply:null},previous:['/d/x']});",
        "const S={state:{collection:{},account_count:0,code_changed:true,",
        "  install:{supervised:true,restartable:true,home:'/h'}}};",
        "function note(){} function draw(){renderHold(); banners=appBanners();}",
        "async function awaitRestart(){return true;}",
        "async function fetch(){await new Promise(r=>{release=r;});",
        "  return {ok:true,json:async()=>({ok:true,boot:'b',wait_s:9,version:'0.2.0'})};}",
        _page_const("PAGE_VERSION"),
        *_page_fns("remedy", "staleServerCheck", "renderHold", "appBanners", "bannerPost"),
        _top_const("SHELL_ACTIONS"),
        "staleServerCheck(S.state); draw();",
        "const press=SHELL_ACTIONS.click['#'+b.id](b);",
        "await new Promise(r=>setTimeout(r,0));",
        "const out={banners,hold:hold.innerHTML}; release(); await press;",
        "console.log(JSON.stringify(out));",
    ])
    drawn = {found[1]: (found[0], "disabled" in found[2])
             for found in re.findall(r'<button class="([^"]*)" id="(\w+)"([^>]*)>',
                                     out["banners"] + out["hold"])}
    assert drawn == {button: ("btn busy" if button == pressed else "btn", True)
                     for button in ("updgo", "impgo", "restartgo")}, out


@pytest.mark.parametrize("found", [True, False], ids=["offered again", "no longer offered"])
def test_the_import_offer_says_why_the_last_one_did_not_happen(found):
    """On the page, the reason the last start gave is drawn in the offer of
    the same journal, and on its own once that journal is no longer offered."""
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const shell={update:null,collection:{},",
        f"  previous:{json.dumps(['/d/x'][:int(found)])}}};",
        "const S={state:{collection:{},install:{supervised:true,home:'/h',",
        "  import_failed:'import not done: /d is <b>in use</b>'}}};",
        *_page_fns("appBanners"),
        "console.log(JSON.stringify(appBanners()));",
    ])
    assert "import not done: /d is &lt;b&gt;in use&lt;/b&gt;" in out
    assert ("Use this journal" in out) is found


@pytest.mark.parametrize("accounts", [0, 1])
def test_a_found_journal_is_offered_only_while_this_one_holds_no_statement(accounts):
    """The page asks for found journals once per load, and the server refuses to
    adopt one into a journal holding statements. So the offer comes down with the
    first collection's payload instead of offering a press that is refused."""
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const shell={update:null,collection:{},previous:['/d/x']};",
        f"const S={{state:{{account_count:{accounts},collection:{{}},",
        "  install:{supervised:true,home:'/h'}}};",
        *_page_fns("appBanners"),
        "console.log(JSON.stringify(appBanners()));",
    ])
    assert ("Use this journal" in out) is (accounts == 0)


def test_the_update_banner_says_why_the_last_try_did_not_go_in():
    """On the page, the banner offering the same update again carries what the
    launcher said when it could not swap it in."""
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const shell={update:{available:true,latest:'0.2.0',current:'0.1.0',cannot_apply:null},",
        "  previous:null,collection:{}};",
        "const S={state:{collection:{},install:{supervised:true,",
        "    update_failed:'Update to 0.2.0 failed and was undone: <in use>'}}};",
        *_page_fns("appBanners"),
        "console.log(JSON.stringify(appBanners()));",
    ])
    assert "Update to 0.2.0 failed and was undone: &lt;in use&gt;" in out
    assert 'id="updgo"' in out




def _odte_tab(stale_reason: str) -> list[str]:
    """The 0DTE tab open on 21 October before the close, its VIX not current for
    `stale_reason`. `S`, `Z` and `setClock` are the importer's."""
    return [
        "const cohort={closes:0,total_trades:0,wins:0,losses:0,win_rate:null,",
        "  net_pnl:{base:0,native:null,ccy:null},avg_pnl:null};",
        "const context={spx_prev_close:7706.03,spx_date:'2026-10-20',vix:18.25,",
        "  vix_date:'2026-10-20',events_today:[],events_hidden:0,events_ahead:false,",
        "  events_stored:true,today:'2026-10-21',vix_fetched_ts:1761065700,live:true,",
        f"  fresh:false,date_gap:null,stale_reason:{json.dumps(stale_reason)}}};",
        "Object.assign(S,{tab:'odte',theme:null,state:{odte:{context,history:[],cohort,",
        "  rest:cohort,definition:'x'},fx:{base:'EUR',quotes:[]},close_rule:'x',",
        "  scheduler:{jobs:[{job:'bars_daily',role:'prices',label:'daily prices',",
        "  schedule:'s'},{job:'market',role:'calendar',label:'economic calendar',",
        "  schedule:'s'}]}}});",
        "setClock({now:1761069600,today:'2026-10-21',zone:'America/New_York',",
        "  last_close:1761076800});",
    ]


def test_the_page_prints_a_sentence_the_server_ended_without_a_stop_of_its_own():
    """A sentence the server sends ends with its own stop, so the page prints it as
    sent: why a 0DTE reading is not current, why its refresh failed, and why this
    install cannot update itself, each with one stop."""
    reason = "The VIX was last fetched Tue 20 Oct 16:05 ET."
    locked = "the journal is locked by another writer; try again in a moment."
    zdte = _node_run([
        f"import {{setClock}} from '{_static('format.js')}';",
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{Z, odte}} from '{_static('zdte-view.js')}';",
        *_odte_tab(reason),
        f"Object.assign(Z,{{zat:1761069600000,zbusy:false,zerr:{json.dumps(locked)}}});",
        "console.log(JSON.stringify(odte()));",
    ])
    banner = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const S={state:{collection:{},install:{}}};",
        "const shell={collection:{},previous:null,update:{available:true,latest:'0.6.0',",
        "  current:'0.5.4',cannot_apply:'this is a git clone: run `optjournal update` "
        "instead.'}};",
        *_page_fns("appBanners"),
        "console.log(JSON.stringify(appBanners()));",
    ])
    shown = " ".join(re.sub(r"<[^>]+>", " ", zdte).split())
    assert f"{reason} The refresh failed: {locked} Type" in shown, shown
    assert "instead.</div>" in banner, banner


def _ends_once(said: str) -> bool:
    """Whether `said` ends with its own stop, and with one."""
    return said.endswith((".", "!", "?", "…")) and not said.endswith("..")


def _every_collection_status() -> dict[str, str]:
    """What the header says, and Sync's tooltip with it, in every state
    `collection_status` answers, each failure it repeats ending in no stop."""
    from optjournal.collection import collection_status
    from optjournal.ledger import Fault

    today = date(2026, 12, 1)

    def run(status: str, cause: Cause | None = None) -> dict:
        return {"in_flight": status == "running", "status": status, "detail": "boom",
                "cause": cause, "ended": None}

    def status(*, demo=False, configured=True, scheduled=True, running=True, ever_ran=True,
               newest=today, degraded=(), runs=None) -> dict:
        scheduler = {"degraded": [{"fact": fact, "detail": "boom"} for fact in degraded],
                     "scheduled": scheduled, "running": running, "ever_ran": ever_ran,
                     "heartbeat_age_s": 10,
                     "stale_after_s": 100,
                     "jobs": [{"job": job, "last_run": ran} for job, ran in (runs or {}).items()]}
        return collection_status(scheduler, configured=configured, demo=demo, newest=newest,
                                 today=today, requested=False,
                                 remedy="Stop optjournal serve and start it again.",
                                 token_saved=None)

    states = {
        "demo": status(demo=True),
        "setup": status(configured=False),
        "setup, no scheduler": status(configured=False, scheduled=False),
        **{f"fault {fact}": status(degraded=[fact]) for fact in Fault},
        "first sync running": status(newest=None, runs={"sync": run("running")}),
        "history running": status(runs={"history": run("running")}),
        "prices running": status(runs={"bars_daily": run("running")}),
        **{f"sync {cause}": status(runs={"sync": run("failed", cause)})
           for cause in Cause if cause.needs_reader},
        **{f"first sync {cause}": status(newest=None, runs={"sync": run("failed", cause)})
           for cause in (None, Cause.REFUSED, Cause.FEED)},
        "stalled": status(running=False),
        "starting": status(running=False, ever_ran=False),
        "off": status(scheduled=False),
        "waiting": status(newest=None),
        "behind": status(newest=date(2026, 11, 2)),
        "behind, failing": status(newest=date(2026, 11, 2),
                                  runs={"sync": run("failed", Cause.TRANSIENT)}),
        "up to date": status(),
    }
    return {f"{name}: {key}": said for name, data in states.items()
            for key in ("message", "sync_held") if (said := data[key])}


def test_every_sentence_the_server_sends_ends_with_its_own_stop(tmp_path, monkeypatch):
    """One rule, held where each kind of sentence leaves the server: every
    refusal (`refuse`), the server's stop's included, every collection status
    (`CollectionState.says`), every ended run (`_says`), whatever error or detail
    it repeats, why a job's button is held while its run is in flight, and the
    0DTE refresh's error, which joins the feeds' own. Each ends with its own stop,
    once, so the page prints them as sent."""
    from contextlib import ExitStack

    from optjournal import locks

    said = _every_collection_status()
    for job in [*jobs.JOBS, None]:
        for ended in (RunStatus.OK, RunStatus.NOTHING, RunStatus.FAILED, RunStatus.INTERRUPTED):
            for cause in (None, *Cause):
                for detail in ("boom", "boom.", None):
                    name = job.name if job else "retired"
                    said[f"run {name} {ended} {cause} {detail}"] = web._says(
                        name, ended, cause, detail)[0]

    def broken(*_a, **_k):
        raise RuntimeError("boom")

    def offline(symbol, **_):
        raise FetchError(f"{symbol} 1d: timed out.")

    def no_release():
        raise updates.UpdateFailed("GitHub did not answer")

    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    db = tmp_path / "j.db"
    for job in jobs.JOBS:
        ledger.claim(db, job.name, fired_for=None, slept=False)
    stopped = jobs.Runs()
    stopped.stop_all(0)
    context = web._job_context
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path,
                             feeds=replace(Feeds.offline(), bars=offline),
                             releases=updates.Checked(latest=no_release)) as base:
        # Each job's lock held, as its live runner holds it, so each run reads in flight.
        with ExitStack() as held:
            for job in jobs.JOBS:
                held.enter_context(locks.locked(Home(db, tmp_path).job_lock(job.name),
                                                timeout_s=0))
            said |= {f"held {row['job']}": row["why_not"]
                     for row in _get(base, "/api/state")[1]["scheduler"]["jobs"]}
        replies = {
            "missing path": _get(base, "/api/nothing-here"),
            "run id": _get(base, "/api/jobs/run?id=x"),
            "no run": _get(base, "/api/jobs/run?id=999"),
            "no setting": _post(base, "/api/settings", {}),
            "unknown action": _post(base, "/api/watchlist", {"symbol": "SPY", "action": "x"}),
            "unknown job": _post(base, "/api/jobs/run", {"job": "nope"}),
            "download": _post(base, "/api/update"),
            "odte refresh": _post(base, "/api/odte/refresh", {}),
        }
        monkeypatch.setattr(web, "_job_context", lambda cfg: replace(context(cfg), runs=stopped))
        replies["stopping"] = _post(base, "/api/jobs/run", {"job": "bars_daily"})
        monkeypatch.setattr(web, "build_state", broken)
        replies["internal"] = _get(base, "/api/state")
    assert replies["stopping"][1]["kind"] == "stopping", replies["stopping"]
    for where, (_status, reply) in replies.items():
        said[where] = reply.get("message") or reply["error"]
    assert {where: text for where, text in said.items() if not _ends_once(text)} == {}


def test_a_sentence_the_page_makes_ends_with_its_own_stop():
    """The page's own words for a request that met no server, or a reply it
    could not read, and for a run it lost track of, end with one stop whatever the
    browser's error ends with, so a failed 0DTE refresh reads as two sentences."""
    shown = _node_run([
        f"import {{setClock}} from '{_static('format.js')}';",
        f"import {{S, api}} from '{_static('state.js')}';",
        f"import {{Z, odte}} from '{_static('zdte-view.js')}';",
        "const said=[];",
        "for(const err of [new TypeError('Failed to fetch'),",
        "    new TypeError('NetworkError when attempting to fetch resource.')]){",
        "  globalThis.fetch=async()=>{throw err;}; said.push((await api('/x')).message);}",
        "globalThis.fetch=async()=>({ok:false,status:500,json:async()=>{throw new Error('x')}});",
        "said.push((await api('/x')).message);",
        "const note=text=>said.push(text), load=async()=>{};",
        "globalThis.fetch=async()=>{throw new TypeError('Failed to fetch');};",
        "shell.runs.add(7); await pollRun(7);",
        "globalThis.fetch=async()=>({status:404,ok:false,",
        "  json:async()=>({ok:false,kind:'missing',message:'no run 7.'})});",
        "shell.runs.add(7); await pollRun(7);",
        *_page_fns("pollRun"),
        *_odte_tab("The VIX was last fetched Tue 20 Oct."),
        "Object.assign(Z,{zat:1761069600000,zbusy:false,zerr:said[0]});",
        "console.log(JSON.stringify({said, odte:odte()}));",
    ])
    assert [text for text in shown["said"] if not _ends_once(text)] == [], shown["said"]
    assert [text for text in shown["said"] if text.startswith("Lost track")] == [
        "Lost track of the run: could not reach the journal: TypeError: Failed to fetch.",
        "Lost track of the run: no run 7."], shown["said"]
    text = " ".join(re.sub(r"<[^>]+>", " ", shown["odte"]).split())
    assert ("The refresh failed: could not reach the journal: TypeError: Failed to fetch. "
            "Type a live reading") in text, text


def test_the_ping_names_the_app_and_the_servers_boot(tmp_path):
    """What the launcher, `update` and the page's restart wait ask, held to the
    reply `web.Ping` declares."""
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        status, reply = _get(base, envelope.PROBE_PATH)
    assert status == 200 and set(reply) == set(get_type_hints(web.Ping))
    assert reply == {"app": envelope.APP, "boot": reply["boot"], "stopping": False}
    assert reply["boot"]
    assert not (tmp_path / "j.db").exists(), "the ping opened the journal"


#: What the page says while the old server goes on answering after it agreed to
#: restart, which only a run in progress makes it do.
WAITING_ON_A_RUN = ("optjournal restarts once the run in progress has finished, which can "
                    "take several minutes. The page reloads by itself.")


@pytest.mark.parametrize(("replies", "said", "reload_on", "notes"), [
    # A job running, so the old server answers for seconds after it agreed.
    (["old"] * 5 + [None] * 3 + ["new"], "old", 8, ["warn"]),
    # A restart quicker than one poll, onto the same version, so no failure is seen.
    (["old", "new"], "old", 1, []),
    # A server that stopped at once, then a successor slow to start.
    (["old"] + [None] * 5 + ["new"], "old", 6, []),
    # The old server never goes, so the page waits what the reply says, and says so.
    (["old"] * 300, "old", None, ["warn", "bad"]),
    # A server too old to name its boot, followed by one that does.
    ([False, False, None, "new"], False, 3, ["warn"]),
])
def test_after_a_restart_the_page_reloads_onto_the_new_server(replies, said, reload_on, notes):
    """The page reloads once another server answers, never onto the old one,
    which can go on answering while a job finishes, and says so while it does. The
    page's own `awaitRestart` against a stand-in server: each poll gets the next
    reply, a boot (False for a server too old to send one) or a refused connection
    (None), every one on the same version, and the reload must land on the poll
    named here, after the reply that agreed to restart named `said`."""
    out = _node_run([
        f"const replies={json.dumps(replies)}; let polls=0, reloaded=null;",
        "const asked=new Set(), notes=[], said=[];",
        "const setTimeout=f=>f();",
        "const location={reload(){reloaded=polls-1;}};",
        "function note(text,kind){notes.push(kind); said.push(text);}",
        "function remedy(){return '';}",
        "const esc=s=>s, S={};",
        "async function fetch(path){asked.add(path);",
        "  const v=replies[Math.min(polls++,replies.length-1)];",
        "  if(v===null) throw new TypeError('Failed to fetch');",
        "  return {ok:true,json:async()=>({app:'optjournal',",
        "    ...(v===false?{}:{boot:v})})};}",
        *_page_fns("awaitRestart"),
        "await awaitRestart({ok:true,wait_s:200,",
        f"  ...({json.dumps(said)}===false?{{}}:{{boot:{json.dumps(said)}}})}});",
        "console.log(JSON.stringify({reloaded,polls,asked:[...asked],notes,said}));",
    ])
    assert out["reloaded"] == reload_on, out
    assert out["asked"] == [envelope.PROBE_PATH], "the wait polled something else"
    if reload_on is not None:
        assert out["said"].pop() == "Reload this page to use the new version."
        assert out["notes"].pop() == "warn", "a refused reload leaves the page, so it must not fade"
    assert out["notes"] == notes, out
    if "warn" in notes:
        assert out["said"][0] == WAITING_ON_A_RUN
    if reload_on is None:
        assert out["polls"] == 200, "the wait was not the one the reply named"


def test_the_page_reloads_onto_the_server_that_answers_after_a_restart(tmp_path, monkeypatch):
    """The page's own `awaitRestart` over the real replies: Restart now's, then the
    probe's of the server that agreed, still answering, and of the one after it.
    The page reloads at the first answer from the next server."""
    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    with _stopping_server(tmp_path, web.Stopping()) as (old, _):
        _, restarting = _post(old, "/api/restart", {})
        _, old_ping = _get(old, envelope.PROBE_PATH)
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as new:
        _, new_ping = _get(new, envelope.PROBE_PATH)
    out = _node_run([
        f"const replies={json.dumps([old_ping, new_ping])}; let polls=0, reloaded=null;",
        "const setTimeout=f=>f(), S={}, notes=[];",
        "const location={reload(){reloaded=polls;}};",
        "function note(text,kind){notes.push([kind,text]);}",
        "function remedy(){return '';}",
        "async function fetch(){const v=replies[Math.min(polls++,replies.length-1)];",
        "  return {ok:true,json:async()=>v};}",
        *_page_fns("awaitRestart"),
        f"await awaitRestart({json.dumps(restarting)});",
        "console.log(JSON.stringify({reloaded,notes}));",
    ])
    assert out == {"reloaded": 2, "notes": [["warn", "Reload this page to use the new version."]]}


@pytest.mark.parametrize("path", ["/api/restart", "/api/install/import", "/api/update"])
def test_a_restart_is_signalled_once_its_reply_is_sent(tmp_path, monkeypatch, path):
    """Each route that restarts the server answers first and stops it after, with
    the boot the page waits to see change. The restart reply's and the probe's
    are this server's, and the next server's is another. A server stops serving
    once it is signalled, so the signal comes only once the page holds the reply."""
    from optjournal import install

    class Restart(web.Stopping):
        """The stop reason, noting at each restart whether the page holds the reply."""

        def __init__(self) -> None:
            super().__init__()
            self.replied, self.after_reply = threading.Event(), []
            self.asked = threading.Event()

        def restart(self) -> None:
            self.after_reply.append(self.replied.wait(2))
            super().restart()
            self.asked.set()

    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    monkeypatch.setattr(install, "choose_import", lambda _source, _home: None)
    monkeypatch.setattr(updates, "stage", lambda _release, **_k: None)
    restart = Restart()
    with _stopping_server(tmp_path, restart) as (base, _):
        ping = _get(base, envelope.PROBE_PATH)[1]
        status, reply = _post(base, path, {"source": str(tmp_path)})
        restart.replied.set()
        assert restart.asked.wait(5), "the server was not asked to restart"
    assert restart.after_reply == [True], "the restart was signalled before its reply was sent"
    assert restart.reason == "restart"
    assert (status, reply["ok"], reply["boot"]) == (202, True, ping["boot"])
    assert reply["wait_s"] == web.RESTART_WAIT_S
    assert web.WebConfig(Home(tmp_path / "j.db", tmp_path), query_id=None).boot != ping["boot"]


def _stopped(why: str) -> web.Stopping:
    """A stop reason that a signal or a restart (`why`) has begun."""
    stopping = web.Stopping()
    if why == "signal":
        stopping.signals.append(15)
    else:
        stopping.restart()
    return stopping


@contextmanager
def _stopping_server(tmp_path: Path, stopping: web.Stopping,
                     **cfg: Any) -> Iterator[tuple[str, web._Server]]:
    """The base URL of a server whose stop reason is `stopping`, and the server, for
    a test that stops it itself: offline, with the rest of its `WebConfig` from
    `cfg`, and built by hand because `serve_ephemeral` takes no stop reason."""
    releases = updates.Checked(latest=lambda: updates.Release(
        version="9.9.9", notes="", zip_url="https://x/y.zip"))
    config = web.WebConfig(Home(tmp_path / "j.db", tmp_path), query_id=None,
                           feeds=Feeds.offline(), releases=releases, stopping=stopping,
                           **cfg)
    httpd = web._Server((web.HOST, 0), partial(web._Handler, config))
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05},
                     daemon=True).start()
    try:
        yield f"http://{web.HOST}:{httpd.server_port}", httpd
    finally:
        httpd.shutdown()
        httpd.server_close()


def _post_stopping(tmp_path: Path, stopping: web.Stopping, path: str,
                   **cfg: Any) -> tuple[int, dict]:
    """POST `path` to a server whose stop reason is `stopping`, and whose
    `WebConfig` is otherwise `cfg`."""
    with _stopping_server(tmp_path, stopping, **cfg) as (base, _):
        return _post(base, path, {"source": str(tmp_path), "job": "market"})


#: What a route that restarts the server or runs a job answers once a stop has
#: begun, by the stop's reason.
_STOPPING_SAYS = {"signal": "the server is stopping, so nothing more starts.",
                  "restart": "the server is restarting, so nothing more starts until it is back."}


@pytest.mark.parametrize("path", ["/api/restart", "/api/install/import", "/api/update",
                                  "/api/jobs/run"])
@pytest.mark.parametrize("why", ["signal", "restart"])
def test_nothing_restarts_or_runs_once_the_server_is_stopping(tmp_path, monkeypatch, path,
                                                              why):
    """Once a stop has begun, whether a signal's or a restart's, every route that
    restarts or runs a job refuses before it does anything, saying which stop it
    is: no release is staged, no journal chosen and no run claimed, and the stop's
    reason stays the one that began it."""
    from optjournal import install

    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    monkeypatch.setattr(install, "choose_import", lambda *_a: pytest.fail("imported"))
    monkeypatch.setattr(updates, "stage", lambda *_a, **_k: pytest.fail("staged"))
    stopping = _stopped(why)
    status, reply = _post_stopping(tmp_path, stopping, path)
    assert (status, reply["kind"], reply["message"]) == (
        503, "stopping", _STOPPING_SAYS[why]), reply
    assert stopping.reason == why
    assert not (tmp_path / "j.db").exists(), "a run was claimed"


@pytest.mark.parametrize("why", ["signal", "restart"])
def test_a_stop_that_begins_after_the_run_route_looked_refuses_the_run_in_its_words(
        tmp_path, monkeypatch, why):
    """A stop can begin after the run route has looked for one and before the run
    starts. The run is refused all the same, in the words the route has for that
    stop, and nothing is claimed."""
    stopping, runs, land = web.Stopping(), jobs.Runs(), ledger.land

    def overtaken(journal):
        if why == "signal":
            stopping.signals.append(15)
        else:
            stopping.restart()
        runs.stop.set()
        land(journal)

    monkeypatch.setattr(ledger, "land", overtaken)
    status, reply = _post_stopping(tmp_path, stopping, "/api/jobs/run", runs=runs)
    conn = connect(tmp_path / "j.db")
    claimed = conn.execute("SELECT COUNT(*) FROM job_runs").fetchone()[0]
    conn.close()
    assert (status, reply["kind"], reply["message"], claimed) == (
        503, "stopping", _STOPPING_SAYS[why], 0), reply


@pytest.mark.parametrize("path", ["/api/install/import", "/api/update"])
def test_a_signal_while_a_restart_is_asked_for_is_answered_as_a_stop(tmp_path, monkeypatch,
                                                                    path):
    """A signal that lands while a route that restarts is at its work (an update
    downloading, an import being chosen) is the reader's stop, which no restart
    follows, so the answer says that rather than telling the page to wait for
    one."""
    from optjournal import install

    stopping = web.Stopping()

    def signalled(*_a, **_k):
        stopping.signals.append(15)

    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    monkeypatch.setattr(install, "choose_import", signalled)
    monkeypatch.setattr(updates, "stage", signalled)
    status, reply = _post_stopping(tmp_path, stopping, path)
    assert (status, reply.get("kind"), reply.get("message")) == (
        503, "stopping", _STOPPING_SAYS["signal"]), reply
    assert stopping.reason == "signal"


def test_a_signal_is_the_stop_whatever_came_before_it():
    """The reader's stop holds over a restart begun before it, and a restart
    asked after it changes nothing: either way the launcher is not asked to start
    the server again."""
    for moves in (["restart", "signal"], ["signal", "restart"], ["signal", "signal"]):
        stopping = web.Stopping()
        for move in moves:
            stopping.signals.append(15) if move == "signal" else stopping.restart()
        assert stopping.reason == "signal", moves
    stopping = web.Stopping()
    assert stopping.reason is None
    stopping.restart()
    assert stopping.reason == "restart"


def test_the_page_waits_out_a_restart_behind_a_fetch_in_flight(tmp_path, monkeypatch):
    """The old server answers the probe until its scheduler has stopped, which waits
    out a run's fetch, and only then does its successor start, so the wait the page
    is told is longer than that stop."""
    monkeypatch.setenv("OPTJOURNAL_SUPERVISED", "1")
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        status, reply = _post(base, "/api/restart")
    assert status == 202, reply
    assert reply["wait_s"] > scheduler.STOP_WAIT_S, reply


@pytest.mark.parametrize("path", ["/api/restart", "/api/install/import", "/api/update"])
def test_nothing_restarts_where_nothing_would_start_it_again(tmp_path, monkeypatch, path):
    """One check owns whether a restart can happen and says why not. Every route
    that restarts refuses with its sentence, before it does anything, and the
    update banner's reason and the payload's `restartable` are the same answer.
    On Windows, where a `serve` run by hand cannot start itself again."""
    from optjournal import install

    monkeypatch.delenv("OPTJOURNAL_SUPERVISED", raising=False)
    monkeypatch.setattr(config, "REPLACES_ITSELF", False)
    monkeypatch.setattr(install, "choose_import", lambda *_a: pytest.fail("imported"))
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        status, reply = _post(base, path, {"source": str(tmp_path)})
        restartable = _get(base, "/api/state")[1]["install"]["restartable"]
    why = config.cannot_restart()
    assert why and (status, reply["kind"], reply["message"]) == (409, "refused", why)
    assert updates.cannot_apply(tmp_path) == why and restartable is False


@pytest.mark.parametrize("path", ["/api/install/import", "/api/update"])
def test_an_update_and_an_import_still_need_the_launcher(tmp_path, monkeypatch, path):
    """A `serve` that starts itself again loads the code on disk and nothing
    more. The launcher is what swaps a staged release or a found journal in
    between two runs, so without it those two are refused, while Restart now is
    not."""
    from optjournal import install

    monkeypatch.delenv("OPTJOURNAL_SUPERVISED", raising=False)
    monkeypatch.setattr(config, "REPLACES_ITSELF", True)
    monkeypatch.setattr(install, "choose_import", lambda *_a: pytest.fail("imported"))
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        status, reply = _post(base, path, {"source": str(tmp_path)})
        restartable = _get(base, "/api/state")[1]["install"]["restartable"]
    why = config.cannot_relaunch()
    assert why and (status, reply["kind"], reply["message"]) == (409, "refused", why)
    assert updates.cannot_apply(tmp_path) == why and restartable is True


@pytest.mark.parametrize("first", ["state", "update"])
def test_a_journal_the_server_cannot_read_still_offers_the_update(first):
    """A release whose migration fails on one friend's journal answers every
    `/api/state` with a 500, and the update that would fix it must still be drawn,
    so `checkUpdate` waits for no payload. Both replies land here through the
    page's own `load` and `checkUpdate`, in either order, and the button posts.
    The gear and the edition chip redraw, and a redraw over no payload keeps the
    banner rather than erasing it for "This tab could not be rendered".
    """
    out = _node_run([
        f"import {{esc}} from '{_static('format.js')}';",
        "const S={}; let READ_NOTE=null, LOADED=[]; const posted=[];",
        "const body={innerHTML:''}, msg={innerHTML:'',className:''}, sync={}; let upd=null;",
        "function renderHold(){}",
        "const $=sel=>sel==='#body'?body:sel==='#msg'?msg:sel==='#sync'?sync",
        "  :sel==='#updgo'&&body.innerHTML.includes('id=\"updgo\"')",
        "    ?(upd=upd||{id:'updgo',textContent:'Update to 0.5.2',disabled:false,",
        "      classList:{add(){},remove(){}}}):null;",
        "function note(text){msg.innerHTML=text;}",
        "async function awaitRestart(){} async function keepPlace(f){await f();}",
        "async function fetch(path,opts){",
        "  if(opts&&opts.method==='POST'){posted.push(path);",
        "    return {ok:true,json:async()=>({ok:false,message:'refused'})};}",
        "  if(path.startsWith('/api/state')) return {ok:false,status:500,",
        "    json:async()=>({ok:false,kind:'database',message:'disk I/O error'})};",
        "  return {ok:true,json:async()=>({current:'0.5.1',latest:'0.5.2',",
        "    available:true,cannot_apply:null})};}",
        *_page_fns("stateQuery", "load", "checkUpdate", "draw", "bareBanners",
                   "appBanners", "bannerPost"), _top_const("SHELL_ACTIONS"),
        "await (" + ("load" if first == "state" else "checkUpdate") + ")();",
        "await (" + ("checkUpdate" if first == "state" else "load") + ")();",
        "shell.settings=true; draw();",
        "const shown=body.innerHTML.includes('Update to 0.5.2');",
        "if($('#updgo')) await SHELL_ACTIONS.click['#updgo']($('#updgo'));",
        "console.log(JSON.stringify({shown,posted,msg:msg.innerHTML}));",
    ])
    assert out["shown"], "no update banner over a journal the server cannot read"
    assert out["posted"] == ["/api/update"]


def test_a_late_update_banner_leaves_the_focused_field_where_it_was():
    """The update check answers seconds after the page, and the banner it draws
    lands above whatever is being typed, so the page scrolls by exactly what the
    redraw moved the focused field."""
    scrolled = _node_run([
        "const scrolled=[], field={top:300,getBoundingClientRect(){return {top:this.top};}};",
        "const document={activeElement:field,body:{}};",
        "const window={scrollBy:(x,y)=>scrolled.push([x,y])};", "const shell={};",
        "const fetch=async()=>({ok:true,json:async()=>({available:true,latest:'9.9.9'})});",
        "function draw(){field.top=380;}",
        *_page_fns("checkUpdate", "keepPlace"),
        "await checkUpdate(); console.log(JSON.stringify(scrolled));",
    ])
    assert scrolled == [[0, 80]]


def test_the_last_lit_cost_chip_stays_lit():
    """Deselecting the only lit chip would send an empty selection, which the wire
    spells the same as none, so the server would answer with its default and the
    chip would come straight back, at the cost of a request. The tab's own chip
    action, against the scope the server reported.
    """
    out = _node_run([
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{K,costsView}} from '{_static('costs-view.js')}';",
        "const chips=['OPT','STK'].map(k=>({dataset:{cost:k}})); let loads=0;",
        "K.cost=null; S.state={broker_costs:{scope:{categories:['OPT']}}};",
        "const ctx={load(){loads++;}}, press=b=>costsView.actions.click['data-cost'](b,{},ctx);",
        "press(chips[0]); const alone={loads,cost:K.cost};",
        "press(chips[1]);",
        "console.log(JSON.stringify({alone,added:{loads,cost:K.cost}}));",
    ])
    assert out["alone"] == {"loads": 0, "cost": None}, "the last lit chip went dark"
    assert out["added"] == {"loads": 1, "cost": ["OPT", "STK"]}


def test_a_found_journals_path_may_wrap_on_a_phone():
    """A found journal's path has no break opportunity, so it may break anywhere
    rather than scroll a phone sideways. Read from the stylesheet: the rendered
    phone check cannot serve the offer, which is found by walking the reader's
    own folders (`install.previous_journals`). Its sentence holding its stop is
    shell-found's, and the update's notes wrapping is test_rendered's."""
    assert decls(".card.banner .mono").get("overflow-wrap") == "anywhere", (
        "a long path cannot wrap")


def test_an_earnings_check_stamp_that_does_not_parse_stops_the_refresh(tmp_path):
    """The refresh writes `earnings_checked_at` itself, through `clock.stamp`, so a
    value that does not read back is a hand-edited journal, so it fails loudly rather
    than passing for a stale stamp and refetching under it every time."""
    with open_journal(tmp_path / "j.db") as conn:
        conn.execute("INSERT INTO watchlist (symbol, added_at, earnings_checked_at)"
                     " VALUES ('AAA', '2026-01-01', 'yesterday')")
        conn.commit()
    with pytest.raises(ValueError):
        watchlist.refresh_earnings(tmp_path / "j.db", ["AAA"], Feeds.offline())


def test_a_stored_alert_that_is_not_a_price_stops_the_write(tmp_path):
    """`watchlist.fields` stores an alert as a float, so text in the column is a
    hand-edited journal, and the inversion check fails loudly rather than reading the
    level as absent and storing a pair it never judged."""
    with open_journal(tmp_path / "j.db") as conn:
        conn.execute("INSERT INTO watchlist (symbol, alert_below, added_at)"
                     " VALUES ('AAA', 'abc', '2026-01-01')")
        with pytest.raises(ValueError):
            watchlist.write(conn, "AAA", {"alert_above": 100.0})


def test_a_0dte_choice_on_a_journal_with_no_0dte_says_why_in_the_server_words(tmp_path):
    """A journal with no 0DTE round trip says so on the 0DTE type and chip, with
    what makes one 0DTE, and the type's note is the one its chip prints."""
    db = tmp_path / "j.db"
    conn = connect_migrated(db)
    add_statement(conn)
    conn.commit()
    state = build_state(ServeConfig(Home(db, RAW_DIR), query_id=None))
    defined = state["odte"]["definition"]
    (odte,) = [t for t in state["trade_types"] if t["key"] == "odte"]
    (chip,) = [o for o in state["broker_costs"]["options"] if o["subset"]]
    assert not odte["offerable"] and not chip["offerable"], "precondition: nothing is 0DTE"
    assert odte["note"] == chip["note"] == f"Nothing in the archive is 0DTE. {defined}"


def test_a_holdings_row_says_its_positions_record_as_history_does(tmp_path):
    """A row's record is the server's (`Verdict.record`), its newest episode's: a
    position the snapshot still holds that a fill has closed since is no open
    episode, and its record is the closed one's, not a word the page assumes."""
    from test_history import add_snapshot, add_trade

    conn = connect_migrated(tmp_path / "j.db")
    add_statement(conn, from_date="2026-01-01", to_date="2026-03-05")
    add_snapshot(conn, "C1", position=-1, date="2026-03-02")
    add_trade(conn, "1", conid="C1", date="2026-03-05", open_close="C", qty=1)
    conn.commit()
    conn.close()
    state = build_state(ServeConfig(Home(tmp_path / "j.db", tmp_path / "raw"), query_id=None))
    assert _history(tmp_path / "j.db").open == []
    assert [row["record"] for row in state["positions"]] == ["entry missing"]


def test_a_holdings_row_closed_since_its_snapshot_is_grouped_under_the_card_that_closed_it(
        tmp_path):
    """A put sold inside the archive is on the snapshot as held, and a fill since
    (a confirm's) has bought it back. The history walk says closed, so its row is
    grouped under its card as closed since the snapshot and opens that card's
    replay, which holds the buyback: no opening fill is missing, and a replay of
    the snapshot alone would draw a position the fills have closed."""
    from test_strategies import _fill

    conn = connect_migrated(tmp_path / "j.db")
    add_statement(conn)
    _fill(conn, "t1", "1", "2026-03-10 10:00:00", conid="P1", expiry="2026-06-19")
    conn.execute(
        "INSERT INTO position_snapshots (report_date, conid, account_id, symbol,"
        " underlying_symbol, asset_category, put_call, strike, expiry, position,"
        " position_value, position_value_base, cost_basis_money, currency, fx_rate_to_base,"
        " raw, source_file, ingested_at) VALUES ('2026-03-31', 'P1', 'U1', 'META P1', 'META',"
        " 'OPT', 'P', 520, '2026-06-19', -1, -90, -90, -115, 'USD', 1.0, '{}', 't.xml', 'now')")
    _fill(conn, "t2", "2", "2026-04-02 10:00:00", conid="P1", expiry="2026-06-19", qty=1,
          open_close="C", proceeds=-60.0, pnl=54.0)
    conn.commit()
    conn.close()
    state = build_state(ServeConfig(Home(tmp_path / "j.db", tmp_path / "raw"), query_id=None))
    (card,) = state["lifecycles"]
    assert card["status"] == "closed", "premise: the fills have closed the snapshot's put"
    (row,) = state["positions"]
    assert (row["replay_key"], row["record"]) == (card["anchor"], "complete")
    assert [len(state["replays"][row["replay_key"]]["events"])] == [2]
    drawn = _node_run([
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{positions}} from '{_static('portfolio-view.js')}';",
        f"Object.assign(S,{{replay:null,state:{json.dumps(state)}}});",
        "const html=positions();",
        "console.log(JSON.stringify([...html.matchAll(",
        "  /<tr class=\"trgrp\"><td[^>]*>([^<]*)<\\/td>\\s*<td class=\"n [^\"]*\">([^<]*)/g)]",
        "  .map(m=>[m[1],m[2]])));",
    ])
    assert drawn == [["META · Short put, closed since the snapshot", "−€90.00"]]


def test_a_holdings_row_says_whether_its_own_position_is_still_held(tmp_path):
    """A strangle sold inside the archive is on the snapshot as two held rows, and
    a fill since (a confirm's) has bought its put back. The card still holds the
    call, so it is grouped as open, and each row says whether its own position is
    still held: the put's row is marked closed since the snapshot, the call's is
    not."""
    from test_strategies import _fill

    conn = connect_migrated(tmp_path / "j.db")
    add_statement(conn)
    _fill(conn, "t1", "1", "2026-03-10 10:00:00", conid="P1", expiry="2026-06-19")
    _fill(conn, "t2", "2", "2026-03-10 10:00:00", conid="C1", put_call="C", strike=600.0,
          expiry="2026-06-19")
    for conid, right, strike in (("P1", "P", 520), ("C1", "C", 600)):
        conn.execute(
            "INSERT INTO position_snapshots (report_date, conid, account_id, symbol,"
            " underlying_symbol, asset_category, put_call, strike, expiry, position,"
            " position_value, position_value_base, cost_basis_money, currency,"
            " fx_rate_to_base, raw, source_file, ingested_at) VALUES ('2026-03-31', ?, 'U1',"
            " ?, 'META', 'OPT', ?, ?, '2026-06-19', -1, -90, -90, -115, 'USD', 1.0, '{}',"
            " 't.xml', 'now')", (conid, f"META {conid}", right, strike))
    _fill(conn, "t3", "3", "2026-04-02 10:00:00", conid="P1", expiry="2026-06-19", qty=1,
          open_close="C", proceeds=-60.0, pnl=54.0)
    conn.commit()
    conn.close()
    state = build_state(ServeConfig(Home(tmp_path / "j.db", tmp_path / "raw"), query_id=None))
    (card,) = state["lifecycles"]
    assert card["status"] == "open", "premise: the card still holds the call"
    assert [(row["conid"], row["held"]) for row in state["positions"]] == [
        ("P1", False), ("C1", True)]
    drawn = _node_run([
        f"import {{S}} from '{_static('state.js')}';",
        f"import {{positions}} from '{_static('portfolio-view.js')}';",
        f"Object.assign(S,{{replay:null,state:{json.dumps(state)}}});",
        "const html=positions();",
        "console.log(JSON.stringify([...html.matchAll(/<td class=\"dim2\">([^<]*)<\\/td>/g)]",
        "  .map(m=>m[1])));",
    ])
    assert drawn == ["complete · closed since the snapshot", "complete"]


def test_a_put_sold_again_after_a_round_trip_is_grouped_under_the_card_that_holds_it(
        tmp_path):
    """A put sold, bought back, and sold again months later, held on the snapshot:
    two cards in one position. Its Holdings row is the open one's and opens that
    card's replay, not the round trip's that closed before it."""
    from test_history import add_snapshot
    from test_strategies import _fill

    conn = connect_migrated(tmp_path / "j.db")
    add_statement(conn)
    _fill(conn, "t1", "1", "2026-01-05 10:00:00", conid="P1", expiry="2026-12-18")
    _fill(conn, "t2", "2", "2026-01-07 10:00:00", conid="P1", expiry="2026-12-18", qty=1,
          open_close="C", proceeds=-60.0, pnl=54.0)
    _fill(conn, "t3", "3", "2026-03-20 10:00:00", conid="P1", expiry="2026-12-18")
    add_snapshot(conn, "P1", position=-1, symbol="META P1", date="2026-03-31")
    conn.commit()
    conn.close()
    state = build_state(ServeConfig(Home(tmp_path / "j.db", tmp_path / "raw"), query_id=None))
    assert sorted((card["anchor"], card["status"]) for card in state["lifecycles"]) == [
        ("1", "closed"), ("3", "open")], "premise: a round trip, then the put held"
    assert [row["replay_key"] for row in state["positions"]] == ["3"]
    assert [(card["anchor"], card["held"]) for card in state["holdings"]] == [("3", True)]


def test_a_trade_type_counts_the_legs_it_keeps_of_a_combo_on_every_surface(tmp_path):
    """One order rolls a put that is not 0DTE into one expiring that day, which is
    bought back that afternoon. Under 0DTE the roll's leg out of the old put is
    not the type's: the Dashboard, the Trades card, the Review and the Calendar
    count the new put alone, +50, where counting the whole order's legs made the
    card and the Review read the old put's -200 too. The card and the Calendar
    name each event from the legs they show, so both call the roll's kept leg
    the short put it opened."""
    from test_strategies import _fill

    conn = connect_migrated(tmp_path / "j.db")
    add_statement(conn)
    spx = {"underlying": "SPX"}
    _fill(conn, "a1", "1", "2026-03-02 10:00:00", conid="PA", expiry="2026-03-13",
          strike=5000.0, proceeds=300.0, **spx)
    _fill(conn, "a2", "2", "2026-03-10 10:00:00", conid="PA", expiry="2026-03-13",
          strike=5000.0, qty=1, open_close="C", proceeds=-500.0, pnl=-200.0, **spx)
    _fill(conn, "b1", "2", "2026-03-10 10:00:00", conid="PB", expiry="2026-03-10",
          strike=4990.0, proceeds=400.0, **spx)
    _fill(conn, "b2", "3", "2026-03-10 14:00:00", conid="PB", expiry="2026-03-10",
          strike=4990.0, qty=1, open_close="C", proceeds=-350.0, pnl=50.0, **spx)
    conn.commit()
    conn.close()
    state = build_state(ServeConfig(Home(tmp_path / "j.db", tmp_path / "raw"), query_id=None),
                        trade_type="odte")
    (card,) = state["lifecycles"]
    review = state["journal"]["review"]["untriggered"]
    calendar = [event["realized_pnl"] for event in state["strategies"]]
    assert {"dashboard": state["stats"]["net_pnl"]["base"], "card": card["realized_pnl"]["base"],
            "review": review["pnl"],
            "calendar": sum(pnl["base"] for pnl in calendar if pnl is not None)} == {
        "dashboard": 50.0, "card": 50.0, "review": 50.0, "calendar": 50.0}
    assert [[leg["conid"] for order in event["orders"] for leg in order["legs"]]
            for event in card["events"]] == [["PB"], ["PB"]]
    assert sorted(event["label"] for event in state["strategies"]) == sorted(
        event["label"] for event in card["events"]) == ["Short put", "Short put close"]


def test_a_contract_the_book_lists_at_zero_is_no_holdings_row(tmp_path):
    """IBKR may list a contract at position 0 on the book: it is not held, so
    Holdings and the history walk leave it out, and the page still draws."""
    from test_history import add_snapshot

    conn = connect_migrated(tmp_path / "j.db")
    add_statement(conn, from_date="2026-01-01", to_date="2026-03-05")
    add_snapshot(conn, "C1", position=-1, date="2026-03-05")
    add_snapshot(conn, "C9", position=0, date="2026-03-05")
    conn.commit()
    conn.close()
    state = build_state(ServeConfig(Home(tmp_path / "j.db", tmp_path / "raw"), query_id=None))
    assert [row["conid"] for row in state["positions"]] == ["C1"]
    assert [e.conid for e in _history(tmp_path / "j.db").open] == ["C1"]


def test_a_card_whose_entry_predates_the_archive_has_no_open_date(tmp_path, clock):
    """A position opened before the archive's first statement has no opening fill on
    record, so its card's open date, days held and replay's entry are unknown, as
    its history episode's are, not its first fill on record's: a close, or an
    add-on to a position the snapshots size. A roll out of one is unknown too, though the put
    it rolled to is dated: one card, two episodes."""
    from test_history import add_snapshot, add_trade
    from test_strategies import _fill

    clock["t"] = datetime(2026, 4, 1, 16, 0, tzinfo=UTC)
    conn = connect_migrated(tmp_path / "j.db")
    add_statement(conn, from_date="2026-03-01", to_date="2026-03-31")
    add_trade(conn, "1", conid="C1", open_close="C", qty=1, date="2026-03-05")
    add_snapshot(conn, "C2", position=-2, date="2026-03-01")
    add_snapshot(conn, "C2", position=-3, date="2026-03-31")
    add_trade(conn, "2", conid="C2", open_close="O", qty=-1, date="2026-03-10")
    _fill(conn, "t3", "R", "2026-03-05 14:00:00", conid="P0", expiry="2026-03-20", qty=1,
          open_close="C", proceeds=-100.0, pnl=50.0)
    _fill(conn, "t4", "R", "2026-03-05 14:00:00", conid="P1", expiry="2026-04-17",
          strike=500.0, proceeds=400.0)
    conn.commit()
    conn.close()
    state = build_state(ServeConfig(Home(tmp_path / "j.db", tmp_path / "raw"), query_id=None))
    assert {(e.conid, e.opened_at, e.holding_days)
            for e in _history(tmp_path / "j.db").episodes} == {
        ("C1", None, None), ("C2", None, None), ("P0", None, None),
        ("P1", "2026-03-05 14:00:00", None)}, "precondition: history dates the put rolled to"
    assert sorted((lc["label"], lc["status"], lc["opened_at"], lc["holding_days"])
                  for lc in state["lifecycles"]) == [
        ("Put diagonal", "open", None, None), ("Single leg", "closed", None, None),
        ("Single leg", "open", None, None)]
    assert sorted((card["label"], card["opened_at"]) for card in state["holdings"]) == [
        ("Put diagonal", None), ("Single leg", None)]
    assert [state["replays"][lc["anchor"]]["opened_ts"] for lc in state["lifecycles"]] == [
        None, None, None]


# --- tastytrade credentials, from the settings page ----------------------------

_TT_SECRET = "sekrit-client-secret"
_TT_REFRESH = "refresh-token-that-never-expires"
_TT_PAIR = {"client_secret": _TT_SECRET, "refresh_token": _TT_REFRESH}


@pytest.fixture
def tasty_ring(monkeypatch):
    """The OS keyring as a dict, filed under one account, and a tastytrade that
    accepts every pair. Returns the dict, the pairs tastytrade was asked about,
    and the feeds a server is handed to ask it."""
    import keyring

    from optjournal import keychain, tasty

    held: dict[tuple[str, str], str] = {}
    asked: list[tuple[str, str]] = []

    def accept(creds):
        asked.append((creds.client_secret, creds.refresh_token))
        return "access", 900.0

    monkeypatch.setattr(keyring, "get_password", lambda service, account: held.get(
        (service, account)))
    monkeypatch.setattr(keyring, "set_password", lambda service, account, value: (
        held.__setitem__((service, account), value)))
    monkeypatch.setattr(keychain, "keyring_account", lambda: "me")
    tasty.forget_session()
    return held, asked, replace(Feeds.offline(), tasty_exchange=accept)


def test_saving_tastytrade_credentials_checks_them_then_stores_them(
        tmp_path, tasty_ring, caplog):
    """A pair tastytrade accepts goes to the OS keyring as one entry. Neither
    value comes back in a reply or reaches the log, and the check afterwards
    reports presence only."""
    held, asked, feeds = tasty_ring
    with caplog.at_level("DEBUG"), web.serve_ephemeral(
            db_path=tmp_path / "j.db", archive_dir=tmp_path, feeds=feeds) as base:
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
    assert json.loads(held[("tastytrade-oauth", "me")]) == _TT_PAIR
    said = json.dumps([before, saved, after]) + caplog.text
    assert _TT_SECRET not in said and _TT_REFRESH not in said


def test_a_pair_tastytrade_refuses_is_not_stored_over_a_working_one(tmp_path, tasty_ring):
    """A bad paste must not replace credentials that work: the refusal is
    reported and the keyring keeps what it had."""
    from optjournal import tasty

    held, _asked, feeds = tasty_ring
    held[("tastytrade-oauth", "me")] = json.dumps(
        {"client_secret": "working", "refresh_token": "pair"})

    def refuse(creds):
        raise tasty.CredentialsRefused("HTTP 400", status=400)

    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path,
                             feeds=replace(feeds, tasty_exchange=refuse)) as base:
        status, reply = _post(base, "/api/settings/tastytrade", _TT_PAIR)
    assert (status, reply["ok"], reply["kind"]) == (400, False, "tastytrade")
    assert "nothing was stored" in reply["message"]
    assert json.loads(held[("tastytrade-oauth", "me")])["client_secret"] == "working"


def test_a_pair_tastytrade_could_not_be_asked_about_is_stored_unchecked(
        tmp_path, tasty_ring):
    """Offline, the save still stores, and says the check did not happen, rather
    than refusing a pair it knows nothing against."""
    held, _asked, _feeds = tasty_ring
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        status, reply = _post(base, "/api/settings/tastytrade", _TT_PAIR)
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
    held, asked, feeds = tasty_ring
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path,
                             feeds=feeds) as base:
        status, reply = _post(base, "/api/settings/tastytrade", body)
    assert (status, reply["ok"], reply["kind"]) == (400, False, "tastytrade")
    assert word in reply["message"]
    assert (held, asked) == ({}, []), "an unusable pair was checked or stored"


@pytest.mark.parametrize("entry", ["not json", '{"client_secret": "x"}'])
def test_an_entry_this_journal_did_not_write_is_stored_but_unusable(
        tmp_path, tasty_ring, entry):
    """As for a Flex token that cannot be one: there is something stored to
    replace, so "missing" would be false, and the server's sentence says what to
    do."""
    held, _asked, _feeds = tasty_ring
    held[("tastytrade-oauth", "me")] = entry
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        status, reply = _get(base, "/api/settings/tastytrade")
    assert (status, reply["present"], reply.get("usable")) == (200, True, False), reply
    assert "save the client secret and the refresh token again" in reply["message"]


def test_an_unreadable_keyring_is_not_reported_as_no_tastytrade_credentials(
        tmp_path, tasty_ring, monkeypatch):
    """Telling a reader whose pair is stored that it is missing sends them to
    make a new grant. Unreadable is a third answer, as it is for the Flex token."""
    import keyring

    def locked(service, account):
        raise RuntimeError("keychain is locked")

    monkeypatch.setattr(keyring, "get_password", locked)
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path) as base:
        status, reply = _get(base, "/api/settings/tastytrade")
    assert (status, reply["ok"], reply["kind"]) == (200, False, "unreadable")
    assert "present" not in reply


@pytest.mark.parametrize("path", ["/api/settings/token", "/api/settings/tastytrade"])
def test_a_failed_write_and_a_failed_read_name_no_secret(
        tmp_path, tasty_ring, monkeypatch, caplog, path):
    """Neither credential's reply nor its log quotes what was pasted or what is
    stored: not when a backend refusing the write echoes the value it was handed,
    nor when what the keyring holds cannot be used."""
    import keyring

    held, _asked, feeds = tasty_ring
    token = "123456789012345"
    sent = {"token": token} if path.endswith("/token") else _TT_PAIR
    held[("ibkr-flex-token", "me")] = f"{token} 678"
    held[("tastytrade-oauth", "me")] = json.dumps(
        {"client_secret": _TT_SECRET, "refresh": _TT_REFRESH})

    def echo(service, account, value):
        raise RuntimeError(f"cannot store {value!r}")

    monkeypatch.setattr(keyring, "set_password", echo)
    with caplog.at_level("DEBUG"), web.serve_ephemeral(
            db_path=tmp_path / "j.db", archive_dir=tmp_path, feeds=feeds) as base:
        wrote_status, wrote = _post(base, path, sent)
        read_status, read = _get(base, path)
    assert (wrote_status, wrote["kind"]) == (503, "keyring"), wrote
    assert "refused the write" in wrote["message"], wrote
    assert (read_status, read["ok"]) == (200, True), read
    said = json.dumps([wrote, read]) + caplog.text
    assert [secret for secret in sent.values() if secret in said] == [], said


def test_saving_tastytrade_credentials_asks_for_the_ranks_again(tmp_path, tasty_ring):
    """Before the save every symbol was answered "no rank", and that kept answer
    would have hidden the column for a quarter of an hour after it."""
    _held, _asked, feeds = tasty_ring
    asked: list[list[str]] = []

    def ranks(symbols):
        asked.append(list(symbols))
        return {} if len(asked) == 1 else {"AMD": _rank()}

    db = _watching(tmp_path, "AMD")
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path,
                             feeds=replace(feeds, ranks=ranks)) as base:
        _, first = _get(base, "/api/quotes")
        _post(base, "/api/settings/tastytrade", _TT_PAIR)
        _, second = _get(base, "/api/quotes")
    assert (first["unranked"], sorted(second["ranks"])) == (["AMD"], ["AMD"])


def test_saving_tastytrade_credentials_asks_again_for_the_dates_nasdaq_had_none_for(
        tmp_path, tasty_ring):
    """Before the save, a symbol Nasdaq had no date for was checked with
    tastytrade not connected, and would have waited a day for the date tastytrade
    lists. A symbol with a date is not asked again."""
    from optjournal import earnings, tasty

    _held, _asked, feeds = tasty_ring
    connected = [False]
    nasdaq_asked: list[str] = []
    theirs_asked: list[list[str]] = []

    def nasdaq(symbol):
        nasdaq_asked.append(symbol)
        return None if symbol == "AMD" else earnings.Earnings(
            day="2099-01-15", confirmed=True, timing=None)

    def theirs(symbols):
        theirs_asked.append(sorted(symbols))
        if not connected[0]:
            raise tasty.CredentialsMissing("no pair saved")
        return {"AMD": tasty.EarningsReport(day="2099-02-03", timing=None)}

    db = tmp_path / "j.db"
    with open_journal(db) as conn:
        for symbol in ("AMD", "NKE"):
            conn.execute("INSERT INTO watchlist (symbol, added_at) VALUES (?, 'x')",
                         (symbol,))
        conn.commit()
    feeds = replace(feeds, earnings=nasdaq, reports=theirs, ranks=lambda symbols: {})
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path, feeds=feeds) as base:
        _get(base, "/api/quotes")
        connected[0] = True
        _post(base, "/api/settings/tastytrade", _TT_PAIR)
        _get(base, "/api/quotes")
    assert (sorted(nasdaq_asked), theirs_asked) == (["AMD", "AMD", "NKE"], [["AMD"], ["AMD"]])
    assert _earnings_rows(db)["AMD"] == ("2099-02-03", 0, None, "tastytrade", True)


@pytest.mark.parametrize("old_pair", ["refused", "still-works"])
def test_a_refresh_exchanging_the_old_pair_does_not_undo_a_save(
        tmp_path, tasty_ring, monkeypatch, old_pair):
    """A save forgets what was learnt from the pair it replaces. A refresh whose
    token exchange with that pair is still out when the save lands answers with
    it, and must not store its refusal, or its access token, over the save: the
    next refresh asks with the new pair."""
    from optjournal import tasty

    held, _asked, feeds = tasty_ring
    held[("tastytrade-oauth", "me")] = json.dumps(
        {"client_secret": "old-secret", "refresh_token": "old-refresh"})
    exchanging, answer = threading.Event(), threading.Event()
    exchanged: list[str] = []
    bearers: list[str] = []

    def post_json(url, payload, *, what, headers):
        exchanged.append(payload["refresh_token"])
        if payload["refresh_token"] == "old-refresh":
            exchanging.set()
            answer.wait(10)
            if old_pair == "refused":
                raise FetchError(f"{what}: HTTP 401", status=401)
            return {"access_token": "old-access", "expires_in": 900}
        return {"access_token": "new-access", "expires_in": 900}

    def get_json(url, *, what, headers):
        bearers.append(headers["Authorization"])
        return {"data": {"items": [{"symbol": "SPY",
                                    "implied-volatility-index-rank": "0.42"}]}}

    monkeypatch.setattr(tasty, "post_json", post_json)
    monkeypatch.setattr(tasty, "get_json", get_json)
    db = _watching(tmp_path, "SPY")
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path,
                             feeds=replace(feeds, ranks=tasty.fetch_ranks)) as base:
        refresh = threading.Thread(target=lambda: _get(base, "/api/quotes"))
        refresh.start()
        assert exchanging.wait(10), "premise: the refresh is exchanging the old pair"
        _, saved = _post(base, "/api/settings/tastytrade", {
            "client_secret": "new-secret", "refresh_token": "new-refresh"})
        answer.set()
        refresh.join(10)
        with open_journal(db) as conn:
            # A symbol no refresh has asked about, so the next one asks.
            conn.execute("INSERT INTO watchlist (symbol, added_at, earnings_checked_at)"
                         " VALUES ('QQQ', 'x', ?)", (datetime.now(UTC).isoformat(),))
            conn.commit()
        _, after = _get(base, "/api/quotes")
    assert saved["ok"], saved
    assert (after["ranks_setup"], sorted(after["ranks"])) == (None, ["SPY"])
    assert exchanged == ["old-refresh", "new-refresh"]
    assert bearers[-1] == "Bearer new-access"

