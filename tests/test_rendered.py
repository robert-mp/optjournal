"""The page in a real browser engine, over the journal `serve --demo` shows.

The other web tests read the page's source or run its modules in node. Three
kinds of defect show only once the page runs: a nullable field rendered
conditionally, a binding that renders blank or "undefined", and a template error
that blanks a panel. These checks render the page and assert on its DOM.

A machine with no working browser skips them, saying why, and CI fails
(`conftest.missing`). A DOM that came back and fails an assertion is the page
being wrong. `tools/browser.py` finds the browser and reads the DOM, through
`conftest.render`.

Where they can, the checks find what they read by the data attributes and ids
the views emit rather than by a class or a caption, so restyling or rewording a
view cannot turn one into a check of nothing.
"""

from __future__ import annotations

import html
import json
import re
import shutil
import sys
import urllib.request
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path

import browser
import pytest
from conftest import add_statement, connect_migrated, page_themes, render

from optjournal import demo, updates, watchlist, web
from optjournal.bars import upsert_bars
from optjournal.clock import MARKET_TZ, epoch_et, et_day
from optjournal.config import Home
from optjournal.db import write
from optjournal.events import parse_events, store_events
from optjournal.feeds import Feeds
from optjournal.marketdata import Bar, Quote
from optjournal.synthetic import UNDERLYING_CONID


def _demo(root: Path) -> tuple[Path, Path]:
    """The journal `serve --demo` shows, `demo.build`'s, with its watchlist and
    write-ups, in `root`: its database and its archive."""
    demo.build(root / "demo", root / "demo.db")
    return root / "demo.db", root / "demo"


#: What the demo's watchlist asks for its quotes and ranks, answered offline.
_OFFLINE = replace(Feeds.offline(), ranks=lambda symbols: {})


@pytest.fixture(scope="module")
def served(tmp_path_factory):
    """A live optjournal server over the demo journal, on an ephemeral port, in a
    folder whose long path has no space, which the footer prints.

    Through ``web.serve_ephemeral``, which wires the same ServeConfig and
    handler production uses, so the render exercises the real request path, and
    the OS picks the port so the suite never collides with a journal already
    serving on 8765.
    """
    root = tmp_path_factory.mktemp("demo") / ("a-long-spaceless-home" * 8)
    root.mkdir()
    db, archive = _demo(root)
    with web.serve_ephemeral(db_path=db, archive_dir=archive, feeds=_OFFLINE) as base:
        yield base


def _state(base: str, query: str = "") -> dict:
    with urllib.request.urlopen(f"{base}/api/state{query}") as res:
        return json.load(res)


@dataclass
class _Element:
    attrs: dict[str, str]
    text: str = ""
    #: The tag, and the classes of the element it sits directly inside.
    tag: str = ""
    parent: str = ""


class _Walk(HTMLParser):
    """Every element of rendered markup, its attributes and the text inside it."""

    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
            "source", "track", "wbr"}

    def __init__(self) -> None:
        super().__init__()
        self.found: list[_Element] = []
        self.open: list[tuple[str, _Element]] = []

    def handle_starttag(self, tag, attrs):
        self.handle_startendtag(tag, attrs)
        if tag not in self.VOID:
            self.open.append((tag, self.found[-1]))

    def handle_startendtag(self, tag, attrs):
        parent = self.open[-1][1].attrs.get("class", "") if self.open else ""
        self.found.append(_Element({k: v or "" for k, v in attrs}, tag=tag, parent=parent))

    def handle_endtag(self, tag):
        tags = [name for name, _ in self.open]
        if tag in tags:
            del self.open[len(tags) - 1 - tags[::-1].index(tag):]

    def handle_data(self, data):
        for _, element in self.open:
            element.text += data


def _elements(shown) -> list[_Element]:
    walk = _Walk()
    walk.feed(shown.markup)
    return walk.found


def _tabs(shown) -> set[str]:
    return {el.attrs["data-tab"] for el in _elements(shown) if "data-tab" in el.attrs}


def _every_tab(base: str) -> dict:
    """Every tab the rail and the sub-views lead to, each rendered from its own URL.

    Followed from the page's own `data-tab` links rather than listed here, so a
    tab is visited once a reader can reach it and no copy of the list can lag.
    """
    shown: dict = {}
    links = _tabs(render(base + "/"))
    while todo := sorted(links - shown.keys()):
        shown[todo[0]] = render(f"{base}/#tab={todo[0]}")
        links |= _tabs(shown[todo[0]])
    return shown


@pytest.fixture(scope="module")
def tabs(served) -> dict:
    """`_every_tab` over the demo, rendered once for every test that only reads it."""
    return _every_tab(served)


def _unnamed_contracts(shown) -> list[str]:
    """Contracts the page drew with no underlying: a blank or `?` where IBKR sends
    the ticker reads as missing data rather than as the bug it is."""
    return [el.text for el in _elements(shown)
            if "data-symbol" in el.attrs and el.text.strip() in ("", "?")]


def _assert_replay_opened(shown, key: str, replay: dict | None) -> None:
    """A replay key from the URL opens its own panel, once: a chart whose scrubber
    reaches every bar and whose strip holds a card per event, or the panel's word
    that it has no bars. A key naming no replay opens nothing."""
    els = _elements(shown)
    opened = [el.attrs["data-replay"] for el in els
              if "data-replay" in el.attrs and el.attrs.get("aria-expanded") == "true"]
    charts = [el.attrs for el in els if el.attrs.get("id") == "rscrub"]
    bare = [el for el in els if "data-empty" in el.attrs]
    if replay is None:
        assert not (opened or charts or bare), f"{key} names no replay, yet {opened} opened"
        return
    assert opened == [key], f"the URL asked for {key} and {opened} opened"
    # Two bars is the least the page draws a chart from (replay.js MIN_POINTS).
    if len(replay["points"]) < 2:
        assert (len(charts), len(bare)) == (0, 1), (
            f"{key} has no bars, and drew {len(charts)} charts and {len(bare)} empty states")
        # What a copy or a screen reader gets is the markup's text, not the screen's.
        said = bare[0].text.strip()
        assert said[:1].isupper(), f"{key}'s empty state is written {said!r}"
        return
    assert (len(charts), len(bare)) == (1, 0), f"{len(charts)} charts drawn for {key}"
    assert charts[0]["data-subject"] == key, "the scrubber names another replay"
    assert int(charts[0]["max"]) == len(replay["points"]) - 1, (
        "part of the series is out of the scrubber's reach")
    cards = [int(el.attrs["data-rts"]) for el in els if "data-rts" in el.attrs]
    assert cards == [e["ts"] for e in replay["events"] if e["ts"] is not None], (
        "the strip does not hold one card per event")


def _month_label(month: str) -> str:
    """`format.js` monthLabel, for the one label this test reads."""
    return date(int(month[:4]), int(month[5:7]), 1).strftime("%b %Y")


#: The top-level keys of the previous release's `/api/state` (0.5.4), which an open
#: page meets for as long as that release's server runs after an update.
_PREVIOUS_RELEASE_KEYS = frozenset({
    "allocation", "annual", "annual_total", "archive", "asset_category", "asset_counts",
    "broker_costs", "collection", "db", "dev", "fx", "generated_at", "history",
    "history_plan", "install", "journal", "lifecycles", "logbook", "market", "month_range",
    "monthly", "months", "odte", "portfolio", "positions", "provisional", "replays",
    "restart_needed", "scheduler", "selected_month", "settings", "stamp", "statements",
    "stats", "strategies", "sync", "trade_type", "trade_type_label", "version", "watchlist",
})


@pytest.mark.parametrize("says_so", [True, False], ids=["says its code changed", "does not"])
def test_a_page_in_front_of_the_previous_releases_server_says_to_restart(served, monkeypatch,
                                                                         says_so):
    """An update replaces the files on disk while the previous release's process
    still serves them, so the page is the new one and the payload the old one. That
    server says its code changed only when its Python files are newer than its
    import, which an update that keeps the files' times does not make them, and it
    always names its own version. Either way the page says to restart, over no
    figures, and raises nothing."""
    current = web.build_state

    def previous(*args, **kwargs):
        state = current(*args, **kwargs)
        # Its own version, as a real one sends, and older than any page this suite serves.
        return {key: value for key, value in state.items() if key in _PREVIOUS_RELEASE_KEYS
                } | {"restart_needed": says_so, "version": "0.5.3"}

    monkeypatch.setattr(web, "build_state", previous)
    shown = render(served + "/")
    assert not shown.console, "the page raised: " + "; ".join(shown.console)
    assert "was updated while it was running" in shown.text, shown.text[:400]
    assert "could not be rendered" not in shown.text


def test_the_dashboard_renders_from_the_payload(served):
    shown = render(served + "/")

    with urllib.request.urlopen(served + "/api/state") as res:
        payload = json.load(res)
    markup = shown.markup
    text = shown.text

    # The tab bar is the first thing draw() emits; its absence means the
    # page JS threw before rendering anything at all.
    assert markup.count('data-tab="') >= 5, "tab bar missing -- page JS crashed on load"

    # Data binding. At the default view the month stepper is at the current
    # month, the newest of the browsable range and the end of the walk, so
    # forward is disabled and back leads to the month before it, or to All time
    # when the account is one month old. The reference app opens the same way.
    step = re.search(r'<div class="pstep">(.*?)</div>', markup, re.S)
    assert step, "the period stepper never rendered"
    # The label between them is a button too, the month picker's, with no month.
    back, fwd = [b for b in re.findall(r"<button([^>]*)>", step.group(1)) if "data-month" in b]
    assert "disabled" in fwd, "at the current month there is nowhere forward to go"
    rng = payload["month_range"]
    if rng:
        assert _month_label(rng[0]) in step.group(1), "the default is not the current month"
        want = rng[1] if len(rng) > 1 else "all"
        assert f'data-month="{want}"' in back, (
            "one step back from the current month must land on the month before it"
        )

    # Conditional rendering, oracle-driven from the same payload the page fetched:
    # the currency toggle offers exactly the base plus each quote. This is the class
    # the source-analysis tests are structurally blind to.
    assert payload["fx"]["quotes"], "the demo journal has no quotes, so this proves nothing"
    assert '<div class="ccytog">' in markup
    for code in {payload["fx"]["base"], *(q["code"] for q in payload["fx"]["quotes"])}:
        assert code in text, f"currency toggle is missing {code}"

    # The stat-card grid actually populated, in the Annual table's unit: a tile
    # counting closes says closes.
    for tile in ("Closes", "Winning Closes", "Losing Closes", "L / Close",
                 "Commissions"):
        assert tile in text, f"no {tile} tile"
    assert "Winning Trades" not in text and "L / Trade" not in text

    # The year scorecard under the month chart. The page opens on `month=current`,
    # not the all-time payload read above.
    with urllib.request.urlopen(served + "/api/state?month=current") as res:
        opened = json.load(res)
    assert opened["year"]["closes"], "the demo's year closed nothing, so this proves nothing"
    assert f"{opened['year']['month']} Scorecard" in text, "the year scorecard is missing"

    # The header dateline, which SHIPS EMPTY in the markup and is filled by JS.
    # That is precisely the shape source analysis cannot check: a renderKicker
    # that never runs, or throws, leaves the page's most prominent small line
    # blank and every other assertion here still passes. Oracle-driven from the
    # payload the page itself fetched.
    kicker = re.search(r'<div class="kicker" id="kicker">(.*?)</div>', markup, re.S)
    assert kicker, "the kicker slot is gone from the header"
    line = kicker.group(1).strip()
    assert line, "the kicker rendered EMPTY -- nothing filled the slot"
    day = payload["logbook"]["day"]
    assert day, "the demo journal has no first activity, so this proves nothing"
    assert f"Log day {day}" in line, (
        f"the header says {line!r}, which does not carry the payload's day {day}"
    )
    # The open book, named by UNDERLYING. A count here would contradict the
    # Positions tab for a multi-leg position, which is why the line names symbols.
    names = set(payload["logbook"]["carrying"])
    assert names, "the demo journal holds no open book, so this proves nothing"
    assert "carrying" in line.lower(), f"{line!r} omits the open book"
    assert any(n in line for n in names), (
        f"the header names none of the open underlyings {sorted(names)}"
    )

    # The default theme is applied by JS on load, so an un-themed URL must still
    # come back with the attribute set. If `applyTheme` never ran, `:root` would
    # still style the page and every colour assertion would pass while the chip
    # and the switcher were dead.
    theme, label = page_themes()[0]
    assert f'data-theme="{theme}"' in markup, (
        "the default theme was never applied to <html>, so the edition chip and "
        "the palette can disagree"
    )
    assert re.search(r'<button class="edition" id="edition"', markup), (
        "the edition chip is not a <button>, so switching themes is unreachable "
        "by keyboard"
    )
    assert f"{label} Edition" in text


def test_a_themed_url_repaints_the_whole_page(served):
    """A theme in the hash must survive the load, which is the one thing the
    stylesheet alone cannot demonstrate.

    Checks the ATTRIBUTE and the CHIP together. The attribute is what selects the
    palette and the chip is what claims which palette is active, so a page where
    they disagree is lying to the reader. An unknown id is checked too. It must
    heal to the default rather than leaving `data-theme="nope"` on <html>, where
    no block matches and the page silently renders the default while the chip says
    otherwise.
    """
    (default, plain), *others = page_themes()
    for requested, expected, label in (
        *((theme, theme, f"{name} Edition") for theme, name in others),
        ("nope", default, f"{plain} Edition"),
    ):
        shown = render(f"{served}/#theme={requested}")
        assert f'data-theme="{expected}"' in shown.markup, (
            f"#theme={requested} did not put data-theme={expected} on <html>"
        )
        assert label in shown.text, (
            f"#theme={requested} left the edition chip claiming something other "
            f"than {label!r}, so the chip and the palette disagree"
        )


def _opening_tags(markup: str, attr: str) -> list[str]:
    return re.findall(rf"<[a-z]+[^>]*\b{attr}=\"[^\"]*\"[^>]*>", markup)


def test_every_drill_down_is_a_keyboard_stop(served, tabs):
    """A calendar day with fills and a replay row, on Trades and on Positions,
    open on click. Without a tab stop, Tab walks past every one of them and the
    drill-downs are out of reach without a mouse, and a calendar day also needs
    its button role. Rendered, so the check sees
    the markup the reader's browser builds rather than a template. A Trades row
    opens its card, and like a Positions row it is a table row, so it takes no
    button role.
    """
    found = {}
    for tab, attr in (("calendar&month=all", "data-calday"),
                      ("trades", "data-topen"), ("positions", "data-replay")):
        shown = tabs.get(tab) or render(f"{served}/#tab={tab}")
        tags = _opening_tags(shown.markup, attr)
        found[tab] = len(tags)
        for tag in tags:
            assert 'tabindex="0"' in tag, f"{tab}: not a tab stop: {tag}"
            if tab.startswith("calendar"):
                assert 'role="button"' in tag, f"{tab}: no button role: {tag}"
    assert found["calendar&month=all"] and found["trades"], (
        f"nothing to check, so this proved nothing: {found}")


def _rail(markup: str) -> tuple[list[str], str, list[tuple[str, bool]]]:
    """The rail's labels, the one marked current, and the sub-view buttons with
    whether each is pressed."""
    nav = re.search(r'<nav class="rail"[^>]*>(.*?)</nav>', markup, re.S).group(1)
    items = re.findall(r'<button class="tab( on)?"[^>]*>.*?</span>([^<]*)</button>', nav, re.S)
    sub = re.search(r'<div class="seg subnav">(.*?)</div>', markup, re.S)
    leaves = re.findall(r'<button data-tab="[^"]*" aria-pressed="(true|false)"\s*>([^<]*)</button>',
                        sub.group(1)) if sub else []
    return ([label.strip() for _, label in items],
            next(label.strip() for on, label in items if on),
            [(label, pressed == "true") for pressed, label in leaves])


def test_the_rail_groups_the_holdings_under_portfolio_and_old_links_still_land(
        tabs):
    """Trades stands alone, Portfolio holds the account value then its holdings,
    and Analysis leads with the years. The leaves keep their keys, so a link to
    `#tab=positions` or `#tab=costs` opens the same view under its destination."""
    seen = {}
    for leaf in ("trades", "positions", "portfolio", "costs", "review"):
        seen[leaf] = _rail(tabs[leaf].markup)
    rail = ["Dashboard", "Calendar", "Trades", "Portfolio", "Analysis", "0DTE",
            "Market", "Watchlist"]
    assert seen["trades"] == (rail, "Trades", []), seen["trades"]
    assert seen["positions"][1:] == ("Portfolio", [("Portfolio", False), ("Holdings", True)])
    assert seen["portfolio"][1:] == ("Portfolio", [("Portfolio", True), ("Holdings", False)])
    assert seen["costs"][1:] == (
        "Analysis", [("Annual", False), ("Costs", True), ("Journal", False)])
    assert seen["review"][1:] == (
        "Analysis", [("Annual", False), ("Costs", False), ("Journal", True)])


def test_the_0dte_tab_works_on_typed_readings_before_any_index_bar(
        served):
    """With no S&P or VIX bars stored (this demo journal has none), the tab still
    draws the fields, holds the readings a `#spx=…&vix=…` link carries and builds
    the ladder from them, with the note above. A note in place of the calculator
    leaves nothing to type into and a link that draws nothing.
    """
    with urllib.request.urlopen(served + "/api/state") as res:
        assert json.load(res)["odte"]["context"] is None, "the fixture now has index bars"
    shown = render(f"{served}/#tab=odte&spx=7000&vix=20")
    markup = shown.markup
    assert re.search(r'<input id="zspx"[^>]*value="7000"', markup), "no S&P field"
    assert re.search(r'<input id="zvix"[^>]*value="20"', markup), "no VIX field"
    assert '<table class="zlad">' in markup, "the typed readings drew no ladder"
    assert "Not available yet" in shown.text, "the note went missing"


def test_the_header_keeps_the_months_net_pnl_and_the_body_does_not_repeat_it(
        tabs):
    """The header keeps the month's Net P&L on every tab with the stepper (the
    owner wants it beside the month), and the body does not repeat it. No figure
    sits in the chart's corner, no pill repeats the Open Premium or Commissions
    tile, and the whole-journal 0DTE comparison is on the 0DTE tab rather than
    under a month it ignores."""
    seen = {}
    for tab in ("dashboard", "calendar", "odte"):
        seen[tab] = (tabs[tab].markup, tabs[tab].text)
    dash, dash_text = seen["dashboard"]
    assert 'class="pfig"' in dash, "the Dashboard header lost the month's Net P&L"
    assert 'class="pfig"' in seen["calendar"][0], "Calendar lost its period figure"
    # Up to the chart, or to the next card when the month has no fills to chart.
    perf = re.split(r'<svg class="chart"|<div class="card"',
                    dash.split("Performance</h2>", 1)[1], maxsplit=1)[0]
    assert "€" not in perf and "$" not in perf, f"a figure is back in the chart's corner: {perf}"
    pills = [re.sub(r"<[^>]+>", "", pill).strip() for pill in
             re.findall(r'<span class="pill"[^>]*>(.*?)</span>', dash, re.S)]
    assert not [p for p in pills if p.startswith(("open premium", "OPT"))], pills
    assert any(p.startswith("open ") for p in pills), "no tile shows the open count"
    assert "Zero days to expiration" not in dash_text
    assert "Zero days to expiration" in seen["odte"][1]


def test_every_tab_writes_dates_and_counts_the_way_a_reader_does(
        tabs):
    """A date reads "14 Oct" (the year only when it is not this one), never ISO
    ("2026-10-14") or compact ("20261013"). A contract reads as its leg does, not
    as its OSI symbol ("QQQ 261030P00735000"), a count takes its noun's number
    rather than "2 fill(s)", and a caption does not end on a separator
    ("Options ·")."""
    leaks = {}
    for tab, shown in tabs.items():
        # What is on screen and what a tooltip says; the footer's path aside.
        text = re.sub(r"\S+\.db\b", "", " ".join(
            [shown.text,
             *re.findall(r'title="([^"]*)"', shown.markup)]))
        found = (re.findall(r"\b\d{4}-\d{2}-\d{2}\b|\b20\d{6}\b", text)
                 + re.findall(r"\w\(s\)", text)
                 + re.findall(r"\b[A-Z]{1,5} +\d{6}[CP]\d{8}\b", text)
                 + re.findall(r"\S+ ·\s*</div>", shown.markup))
        if found:
            leaks[tab] = found
    assert not leaks, (
        f"machine dates, OSI symbols, (s) plurals or trailing separators: {leaks}")


def test_an_estimated_close_is_marked_where_its_pnl_shows(tmp_path):
    """Same-session P&L priced from the fills reads as final unless it is marked.
    The Calendar day, the Trades row's Realised and Return, the card's Realised and
    the event line's return chip and figure each
    carry a "≈" whose tooltip says the statement replaces it, and a journal with
    no estimate shows none."""
    db, archive = _demo(tmp_path)
    conn = connect_migrated(db)

    def marks(base: str, card: dict, month: str) -> dict[str, list[str]]:
        seen = {}
        for name, hash_ in (("calendar", f"tab=calendar&month={month}"),
                            ("trades", f"tab=trades&replay={card['anchor']}")):
            shown = render(f"{base}/#{hash_}")
            seen[name] = re.findall(r'<span class="approx" title="([^"]*)">≈</span>',
                                    shown.markup)
        return seen

    with web.serve_ephemeral(db_path=db, archive_dir=archive, feeds=_OFFLINE) as base:
        with urllib.request.urlopen(base + "/api/state?month=all") as res:
            card = next(lc for lc in json.load(res)["lifecycles"]
                        if lc["status"] == "closed")
        leg = next(leg for ev in card["events"] for o in ev["orders"] for leg in o["legs"]
                   if leg["action"] == "close")
        month = leg["first_fill_at"][:7]
        settled = marks(base, card, month)
        conn.execute("UPDATE trades SET pnl_estimated = 1 WHERE ib_order_id = ?"
                     " AND conid = ?", (leg["ib_order_id"], leg["conid"]))
        conn.commit()
        estimated = marks(base, card, month)
    conn.close()
    assert settled == {"calendar": [], "trades": []}, settled
    why = "Estimated from your fills; the next statement replaces it."
    # Both of the calendar cell's forms, the wide figure and the phone's compact one.
    assert estimated["calendar"] == [why, why], estimated
    assert estimated["trades"] == [why] * 5, (
        f"the row's Realised and Return, the card's Realised and the event line's "
        f"return and figure: {estimated['trades']}")


def test_one_tap_shows_in_the_journal_review(tmp_path):
    """With nothing written up but one tapped trigger, the trigger leads the
    review, with the positions not answered yet beside it, and the plan table
    waits for a plan answer."""
    db, archive = _demo(tmp_path)
    with write(db) as conn:
        conn.execute("DELETE FROM journal_entries")
    with web.serve_ephemeral(db_path=db, archive_dir=archive, feeds=_OFFLINE) as base:
        with urllib.request.urlopen(base + "/api/state") as res:
            closed = [lc for lc in json.load(res)["lifecycles"]
                      if lc["status"] == "closed" and lc["anchor"]]
        request = urllib.request.Request(
            base + "/api/journal", method="POST",
            data=json.dumps({"anchor": closed[0]["anchor"], "exit_trigger": "time"}).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request) as res:
            assert json.load(res)["ok"]
        shown = render(f"{base}/#tab=review")
    text = re.sub(r"\s+", " ", shown.text)
    assert "Why they came off" in text
    assert re.search(r"Time-based \(approaching expiry\) 1 ", text), text
    assert f"Not answered yet {len(closed) - 1} " in text, text
    assert "Did the plan hold" not in text


def test_the_journal_offers_the_trade_type_its_review_follows(served):
    """The review counts the Trades tab's cards, so the trade type narrows it,
    and a control that moves a tab's numbers is one that tab displays."""
    shown = render(f"{served}/#tab=review&type=odte")
    said = re.sub(r"\s+", " ", shown.text)
    assert said.count("0DTE only. Holdings, Costs, Annual and 0DTE are unaffected.") == 1, said
    page = shown.markup
    assert 'data-type="odte"' in page, "the Journal follows a trade type it does not offer"


def _demo_without_stocks(tmp_path):
    """The demo journal with its stock fills deleted, and its archive."""
    db, archive = _demo(tmp_path)
    with write(db) as conn:
        conn.execute("DELETE FROM trades WHERE asset_category = 'STK'")
    return db, archive


def test_a_choice_the_journal_cannot_narrow_to_is_drawn_disabled(tmp_path, measuring):
    """The Trade Types buttons and the Costs chips are pressable exactly where the
    payload says they are offerable: a journal without stock fills offers neither
    Equities nor the Stocks chip, and the defaults stay pressable. A choice that
    cannot be pressed fades and refuses the pointer."""
    db, archive = _demo_without_stocks(tmp_path)
    with web.serve_ephemeral(db_path=db, archive_dir=archive, feeds=_OFFLINE) as base:
        state = _state(base)
        shown = [render(f"{base}/#tab={tab}") for tab in ("trades", "costs")]
    trades, costs = (_elements(page) for page in shown)
    faded = {(el["choice"], el["opacity"] < 1, el["cursor"])
             for page in shown for el in _measured_in(page)["disabled"]
             if el["choice"] in ("equities", "STK")}
    assert faded == {("equities", True, "not-allowed"), ("STK", True, "not-allowed")}, faded
    types = {t["key"]: t["offerable"] for t in state["trade_types"]}
    options = {o["key"]: o["offerable"] for o in state["broker_costs"]["options"]}
    assert not types["equities"] and not options["STK"], "precondition: no stock fills"
    home = state["trade_types"][0]["key"]
    assert {el.attrs["data-type"] or home: "disabled" not in el.attrs
            for el in trades if "data-type" in el.attrs} == types
    assert {el.attrs["data-cost"]: "disabled" not in el.attrs
            for el in costs if "data-cost" in el.attrs} == options


def test_every_sentence_that_defines_0dte_prints_the_0dte_types_definition(served, tabs):
    """What 0DTE means is the 0DTE block's one line, and the page prints it
    wherever it says what 0DTE is: the filter's note, the Costs chip's note, and
    on the 0DTE tab the calculator's tip, the cohorts' tip and their caption."""
    definition = _state(served)["odte"]["definition"]
    trades, costs, odte = _elements(tabs["trades"]), _elements(tabs["costs"]), tabs["odte"]
    (button,) = [el for el in trades if el.attrs.get("data-type") == "odte"]
    (chip,) = [el for el in costs if el.attrs.get("data-cost") == "0DTE"]
    assert definition in button.attrs["title"] and definition in chip.attrs["title"]
    assert re.sub(r"\s+", " ", odte.markup).count(definition) == 3, odte.text


def test_the_dashboard_renders_the_tiles_the_reader_stored(served):
    """The chosen arrangement, in its order, and the default when what is
    stored cannot be drawn.

    The second half is the one only a browser can check. The server refuses a
    bad list on the way in, but `.optjournal.json` is hand-editable and a tile
    can be retired after a reader chose it, and `settings.read` holding it to the
    same rule is all that stands between that file and a dashboard that throws
    halfway through rendering. Source analysis can see the check exists, and
    only an executed render shows it holds.
    """
    from optjournal import settings

    home = Home.at(Path(_state(served)["install"]["home"]))

    def rendered_tiles() -> list[str]:
        shown = render(served + "/")
        assert not shown.console, (
            "the page raised: " + "; ".join(shown.console)
        )
        return re.findall(r'data-tile="([a-z_]+)"', shown.markup)

    chosen = ["win_rate", "net_pnl", "profit_factor", "avg_pnl"]
    try:
        settings.update(home, tiles=chosen)
        assert rendered_tiles() == chosen, "the stored order did not render"
        # A hand-edited file holding a count the grid cannot divide.
        stored = settings.read(home).stored
        home.settings.write_text(
            json.dumps({**stored, "tiles": ["net_pnl", "trades", "wins"]}), encoding="utf-8")
        assert rendered_tiles() == list(settings.TILE_DEFAULT), (
            "a stored arrangement the grid cannot hold was drawn instead of the default"
        )
    finally:
        settings.update(home, tiles=None)


#: A company name as long as the watchlist's symbol cell must hold on one line.
_LONG_NAME = "Taiwan Semiconductor Manufacturing Company Limited"


def _named(symbol: str) -> Quote:
    return Quote(price=None, at=None, previous_close=None, name=_LONG_NAME)


@pytest.fixture(scope="module")
def replayed(tmp_path_factory):
    """The demo journal with hourly SPY closes across its same-day 0DTE trade, and
    a quote feed that names every watched symbol `_LONG_NAME` and prices none.

    The `served` journal stores no bars, so every replay panel there draws its
    empty state and nothing about time. Two sessions are enough for the 0DTE
    (sold 10:02, bought back 15:30 on 2026-01-16): its own, and the one before
    it that the chart keeps as context. Stamped at each bar's open, as the
    source stamps them. The 0DTE is traded at a hundred times the demo's size, so
    its larger P&L readouts take two lines on a phone and the others one.
    """
    db, archive = _demo(tmp_path_factory.mktemp("replay"))
    closes = (690.0, 691.0, 692.5, 691.5, 693.0, 692.0, 692.5)
    with write(db) as conn:
        conn.execute("UPDATE trades SET quantity = quantity * 100,"
                     " proceeds = proceeds * 100, proceeds_base = proceeds_base * 100,"
                     " ib_commission = ib_commission * 100,"
                     " ib_commission_base = ib_commission_base * 100,"
                     " fifo_pnl_realized = fifo_pnl_realized * 100,"
                     " fifo_pnl_realized_base = fifo_pnl_realized_base * 100,"
                     " mtm_pnl = mtm_pnl * 100"
                     " WHERE trade_date = '2026-01-16'")
        upsert_bars(
            conn, conid=UNDERLYING_CONID["SPY"], symbol="SPY", bar_size="1h",
            source="yahoo",
            bars=[Bar(ts=epoch_et(f"{day} {hour:02d}:30:00"), open=close, close=close)
                  for day in ("2026-01-15", "2026-01-16")
                  for hour, close in zip(range(9, 16), closes, strict=True)],
        )
    feeds = replace(_OFFLINE, quote=_named)
    with web.serve_ephemeral(db_path=db, archive_dir=archive, feeds=feeds) as base:
        yield base


def _hourly_replay(base: str) -> tuple[str, dict]:
    """The 0DTE traded on 2026-01-16 in `replayed`'s journal: its key and replay."""
    replays = _state(base)["replays"]
    key = next(k for k, r in replays.items()
               if r["opened_ts"] and et_day(r["opened_ts"]) == "2026-01-16")
    return key, replays[key]


def test_a_replay_card_seeks_to_the_frame_that_reveals_its_fill(replayed):
    """Each event card seeks to the first frame whose reveal uncovers its fill.

    A point is stamped at its bar's close, the instant the bar is priced at, so
    a fill lies between the previous point and the one its card seeks to. A
    chart drawing each close at the bar's OPEN, with the card seeking to the bar
    holding the fill, puts the dot right of that frame, hidden by the reveal
    clip, so the card is dark while the P&L readout already counts the fill.
    Rendered, because the card's seek, the dot's x and the points' x come from
    three places in the page and replay.js, and only the browser puts them on
    one axis.
    """
    key, replay = _hourly_replay(replayed)
    assert replay["bars"] == "hourly" and len(replay["events"]) == 2, (
        "the fixture no longer draws the 0DTE hourly, so this proves nothing")
    shown = render(f"{replayed}/#tab=trades&replay={key}")
    markup = shown.markup
    _assert_replay_opened(shown, key, replay)

    line = re.search(r'<path class="pxline" d="([^"]*)"', markup)
    assert line, "no price line drawn"
    # Each segment ends at an observed bar. Cubic control points smooth the
    # line within a session; the final coordinate pair is always the close.
    xs = [float(segment.split()[-2]) for segment in re.findall(r"[MCL]([^MCL]+)", line[1])]
    assert len(xs) == len(replay["points"])
    dots = [float(cx) for cx in re.findall(r'<circle class="fill" cx="([\d.]+)"', markup)]
    assert len(dots) == len(replay["fills"]), "a fill dot is missing"
    cards = re.findall(r'data-rts="(\d+)" data-rseek="(\d+)"', markup)
    assert len(cards) == len(replay["events"])
    for raw_ts, raw_seek in cards:
        seek, dot = int(raw_seek), dots[replay["fills"].index(int(raw_ts))]
        # 0.05 of slack for the one-decimal rounding both coordinates carry.
        assert dot <= xs[seek] + 0.05, (
            f"the fill at {raw_ts} is right of the frame its card seeks to, so the "
            "reveal clip still hides it there")
        assert seek == 0 or dot > xs[seek - 1] + 0.05, (
            f"the fill at {raw_ts} was already on screen a frame before its card")


def test_the_watchlist_draws_an_iv_rank_column_only_once_a_rank_is_in(
        tmp_path, monkeypatch):
    """Ranks are fetched when the tab opens and are not stored, so until one is
    in, or for good when every request fails, an IVR column would be a column of
    dashes. It is drawn once a rank is in.
    The daily reading beside it is labelled "bx daily", since a bare "daily" over
    -39.0 reads as a percentage change.
    """
    from optjournal import tasty
    db, archive = _demo(tmp_path)

    def headers() -> list[str]:
        shown = render(f"{base}/#tab=watchlist")
        markup = shown.markup
        return [re.sub(r"<[^>]+>|[⇅↑↓]", "", cell).strip() for cell in
                re.findall(r'<th[^>]*>(.*?)</th>', markup.split('class="wtab"')[1], re.S)]

    answer: list[tasty.IvRank | None] = [None]

    def ranks(symbols):
        return {symbol: answer[0] for symbol in symbols} if answer[0] else {}

    # Both loads ask tastytrade: the second must not reuse the first's "no rank".
    monkeypatch.setattr(watchlist, "IV_RANK_MAX_AGE_S", 0)
    with web.serve_ephemeral(db_path=db, archive_dir=archive,
                             feeds=replace(Feeds.offline(), ranks=ranks)) as base:
        unranked = headers()
        answer[0] = tasty.IvRank(rank=50.0, iv_index=40.0, as_of=1796914123)
        ranked = headers()
    assert "bx daily" in unranked and "daily" not in unranked
    assert "ivr" not in unranked, f"a column with no rank in it was drawn: {unranked}"
    assert "ivr" in ranked, f"a ranked watchlist lost its IV rank column: {ranked}"


def test_every_tab_renders_whole(tabs):
    """Every tab the rail and its sub-views lead to, from its own URL, over the
    demo. The page runs with no uncaught error, shows that tab as the current one,
    prints no failed binding, leaks no source comment into its markup and names
    every contract it draws.

    A view that throws draws nothing, and nothing drawn passes every check that
    reads what was. Only the console says so. A binding that fails inside a
    template literal does not throw at all: it prints `undefined`. And a comment
    written one line too deep in a template is text, which lands inside a tag.
    """
    broken = {}
    for tab, shown in tabs.items():
        current = [el.attrs["data-tab"] for el in _elements(shown)
                   if el.attrs.get("aria-current") == "page"]
        problems = [
            *shown.console,
            *([] if current == [tab] else [f"the rail shows {current} as current"]),
            *re.findall(r"\b(?:undefined|NaN)\b|\[object Object\]", shown.text),
            *(["a source comment reached the markup"] if "/*" in shown.markup else []),
            *(f"a contract drawn as {name!r}" for name in _unnamed_contracts(shown)),
        ]
        if problems:
            broken[tab] = problems
    assert not broken, broken
    assert {"positions", "costs", "review"} <= tabs.keys(), (
        f"the crawl never left the rail for a sub-view: {sorted(tabs)}")
    assert all(any("data-symbol" in el.attrs for el in _elements(tabs[tab]))
               for tab in ("trades", "positions")), "no contract was drawn to check"


def test_every_toggle_says_whether_it_is_pressed(tabs):
    """A toggle's state is its `aria-pressed`, which the stylesheet's selected rule
    reads, so a screen reader hears what the reader sees. An `on` class beside it
    is a second record that can disagree, so no toggle carries one."""
    groups = {"seg", "ccytog", "multi", "wtogs"}
    unstated, classed, seen = {}, {}, set()
    for tab, shown in tabs.items():
        toggles = [el for el in _elements(shown)
                   if el.tag == "button" and groups & set(el.parent.split())]
        seen |= {group for el in toggles for group in groups & set(el.parent.split())}
        if missing := [el.text.strip() for el in toggles
                       if el.attrs.get("aria-pressed") not in ("true", "false")]:
            unstated[tab] = missing
        if on := [el.text.strip() for el in toggles if "on" in el.attrs.get("class", "").split()]:
            classed[tab] = on
    assert seen == groups, f"the crawl drew no toggle in {sorted(groups - seen)}"
    assert not unstated, f"these toggles say nothing of their state: {unstated}"
    assert not classed, f"these toggles still carry their state as a class: {classed}"


def test_the_autofx_markup_range_is_the_one_the_headline_states(served):
    """The conversions table and the headline's hover print one estimated range,
    the payload's, so the two cannot drift, after the block's sentence for it."""
    costs = _state(served, "?cost=CASH")["broker_costs"]
    friction = costs["totals"]["friction"]
    shown = render(f"{served}/#tab=costs&cost=CASH")
    note = next(el.text for el in _elements(shown) if "markup is an ESTIMATE" in el.text
                and el.attrs.get("class") == "note")
    assert " ".join(note.split()).startswith(costs["notes"]["markup"]), note
    low, high = re.search(r"near (\D*[\d,]+\.\d\d)–(\D*[\d,]+\.\d\d)", note).groups()
    assert re.sub(r"[^\d.]", "", low) == f"{friction['estimated_low_base']:.2f}"
    assert re.sub(r"[^\d.]", "", high) == f"{friction['estimated_high_base']:.2f}"


def test_the_costs_tab_leads_with_the_blocks_figure_under_its_caption(served):
    """The headline and the scope caption are the Costs block's, the ones
    `optjournal friction` prints, so the tab chooses and composes neither."""
    bc = _state(served, "?cost=OPT&cost=CASH")["broker_costs"]
    shown = render(f"{served}/#tab=costs&cost=OPT&cost=CASH")
    hero = next(el.text for el in _elements(shown)
                if el.attrs.get("class") in ("fig", "fig est"))
    assert re.sub(r"[^\d.]", "", hero) == f"{bc['totals']['friction']['headline_base']:.2f}"
    assert bc["totals"]["friction"]["is_estimated"], "the midpoint is the case worth pinning"
    assert f"· {bc['scope']['label']}" in shown.text


def test_the_notes_under_the_costs_tables_are_the_blocks_words(served):
    """The commission-credit note, the markup's two rates, why the fees cannot be
    split and that they do not narrow print as the Costs block composed them, the
    words `friction` prints."""
    notes = _state(served, "?cost=OPT&cost=CASH")["broker_costs"]["notes"]
    shown = re.sub(r"\s+", " ", render(f"{served}/#tab=costs&cost=OPT&cost=CASH").text)
    assert notes["credit"], "the demo's credited fill is the case worth pinning"
    said = [note for note in notes.values() if note]
    assert [note in shown for note in said] == [True] * len(said), shown


def test_a_ledger_prints_in_the_order_the_costs_block_sends_it(tmp_path):
    """The block sends each ledger largest charge first, and the tab prints the
    billed total's and the fees' as sent, though the smaller was billed first."""
    conn = connect_migrated(tmp_path / "j.db")
    add_statement(conn)
    for tid, day, amount, currency, rate in (("1", "2026-03-01", -1.00, "EUR", 1.0),
                                             ("2", "2026-03-02", -5.00, "USD", 0.9)):
        conn.execute(
            "INSERT INTO cash_transactions (transaction_id, account_id, date_time,"
            " type, description, symbol, amount, currency, fx_rate_to_base,"
            " amount_base, raw, source_file, first_seen_at)"
            " VALUES (?, 'U1', ?, 'Other Fees', 'OPRA NP L1', NULL, ?, ?, ?, ?, '{}',"
            " 't.xml', 'now')",
            (tid, f"{day} 10:00:00", amount, currency, rate, amount * rate))
    conn.commit()
    conn.close()
    (tmp_path / "raw").mkdir()
    with web.serve_ephemeral(db_path=tmp_path / "j.db", archive_dir=tmp_path / "raw") as base:
        sent = _state(base)["broker_costs"]["totals"]["friction"]["stated"]["charged"]
        shown = render(f"{base}/#tab=costs")
    assert list(sent) == ["USD", "EUR"]
    assert re.sub(r"\s+", " ", shown.text).count("USD 5.00 EUR 1.00 =") == 2, shown.text


def test_a_replay_opens_from_the_url(served):
    """A link to a replay opens it alone: on Trades an open and a closed position's,
    on Holdings one that no lifecycle claims, and a key naming no trade opens
    nothing rather than an empty frame."""
    # The payload the page asks for at these links: the current month's.
    payload = _state(served, "?month=current")
    replays = payload["replays"]
    holders = {card["anchor"] for card in payload["holdings"]}
    links = [("trades", next(lc["anchor"] for lc in payload["lifecycles"]
                             if lc["status"] == status and lc["anchor"] in replays))
             for status in ("open", "closed")]
    links += [("positions", next(row["replay_key"] for row in payload["positions"]
                                 if row["replay_key"] not in holders)),
              ("trades", "no-such-card")]
    for tab, key in links:
        shown = render(f"{served}/#tab={tab}&replay={key}")
        _assert_replay_opened(shown, key, replays.get(key))
        assert not _unnamed_contracts(shown), key


def test_a_calendar_day_opens_from_the_url(served):
    """A link to a day draws its month with that day the one picked and its fills
    listed under the grid; a day with no fills heals away rather than open a panel
    claiming some."""
    days = [d["day"] for d in _state(served)["stats"]["days"] if d["trades"]]
    for day in [*days[:2], "1999-01-01"]:
        shown = render(f"{served}/#tab=calendar&calday={day}")
        els = _elements(shown)
        picked = [el.attrs["data-calday"] for el in els
                  if "data-calday" in el.attrs and el.attrs.get("aria-pressed") == "true"]
        listed = any("data-calday-clear" in el.attrs for el in els)
        assert (picked, listed) == (([day], True) if day in days else ([], False)), (
            f"#calday={day} picked {picked} and listed fills: {listed}")
        assert not _unnamed_contracts(shown), day


def test_the_calendar_pills_count_the_days_on_its_grid(served):
    """Under All time the grid draws one month, and its green and red pills count
    the days on that grid rather than the account's: a pill claiming days the grid
    cannot show is a figure no control on the tab explains."""
    shown = render(f"{served}/#tab=calendar&month=all")
    # All time, the payload the page asks for at this link.
    pnl = {d["day"]: d["realized"]["base"] for d in _state(served)["stats"]["days"]}
    els = _elements(shown)
    grid = [pnl[el.attrs["data-calday"]] for el in els if "data-calday" in el.attrs]
    pills = {el.attrs["data-days"]: int(re.sub(r"\D", "", el.text))
             for el in els if "data-days" in el.attrs}
    assert pills == {"green": sum(p > 0 for p in grid), "red": sum(p < 0 for p in grid)}
    assert 0 < len(grid) < len(pnl), "the grid holds every day or none: this proves nothing"


def test_each_trade_type_and_cost_chip_says_what_it_selects(tabs):
    """A Trade Types button and a Costs chip each say what pressing it selects,
    and a type on another category which tabs it moves."""
    said = {el.attrs["data-type"]: re.sub(r"\s+", " ", el.attrs["title"])
            for el in _elements(tabs["trades"]) if "data-type" in el.attrs}
    chips = {el.attrs["data-cost"]: re.sub(r"\s+", " ", el.attrs["title"])
             for el in _elements(tabs["costs"]) if "data-cost" in el.attrs}
    defined = "A round trip is 0DTE when it was opened on its own expiry date."
    assert said == {
        "": "Every OPT trade in the journal.",
        "equities": "Show the 3 stock fills instead of options."
                    " Stocks are a different asset category, not a subset. Dashboard,"
                    " Calendar, Trades and Journal switch to STK, and other tabs stay on"
                    " options.",
        "odte": f"Restrict this view to 0DTE. {defined}",
    }
    assert chips == {
        "OPT": "Commission and taxes on options, as billed.",
        "STK": "Commission and taxes on stocks, as billed.",
        "CASH": "Currency conversions. Includes the AutoFX rate markup, which IBKR never"
                " itemises -- an estimate, shown as a range.",
        "0DTE": "A subset of options, not a fourth category: narrows whichever categories"
                f" are selected to the 0DTE round trips. {defined}",
    }


def test_a_choice_that_cannot_be_pressed_says_why(tmp_path):
    """A journal without stock fills says so on the Equities button and the Stocks
    chip, in one sentence: every ingest stores every category, so no remedy
    would bring stock fills the archive holds into the journal."""
    db, archive = _demo_without_stocks(tmp_path)
    with web.serve_ephemeral(db_path=db, archive_dir=archive, feeds=_OFFLINE) as base:
        (equities,) = [el for el in _elements(render(f"{base}/#tab=trades"))
                       if el.attrs.get("data-type") == "equities"]
        (stocks,) = [el for el in _elements(render(f"{base}/#tab=costs"))
                     if el.attrs.get("data-cost") == "STK"]
    assert (equities.attrs["title"], stocks.attrs["title"]) == (
        "No stocks in the journal.", "No stocks in the journal.")


#: What the harness adds to the end of the app's own script: once the app has drawn,
#: what a reader sees of it, measured by the browser and written into the DOM as one
#: JSON record, since a render dumps the DOM and the DOM holds no geometry or
#: computed style. Everything is read before the record is added (it is one long
#: line), and before the presses at the end: the symbol names let wrap, for the room
#: their cells give them; the view options opened, for the currency toggle's width
#: and the trade types; a replay's scrubber moved through every bar, for its control
#: row and which event cards each bar shows, its play button pressed twice, for its
#: control row and its label, and an event card clicked, for the card it parks over
#: the chart; and the kicker lengthened, for the Net P&L beside it.
_MEASURE = """
setTimeout(() => {
  const page = document.documentElement;
  const all = (sel, root = document) => [...root.querySelectorAll(sel)];
  const css = (el, pseudo) => getComputedStyle(el, pseudo);
  const box = (el) => {
    const r = el.getBoundingClientRect();
    return {left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width,
      height: r.height};
  };
  /* A `display:none` element has no box; a hidden tip keeps its own. */
  const drawn = (el) => el.getClientRects().length > 0;
  /* Every text fragment inside `el` overlaps every other vertically: one line. */
  const oneLine = (el) => {
    const range = document.createRange();
    const rects = [];
    const walk = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    while (walk.nextNode()) {
      if (!walk.currentNode.textContent.trim()) continue;
      range.selectNodeContents(walk.currentNode);
      rects.push(...[...range.getClientRects()].filter((r) => r.width > 0));
    }
    return Math.max(...rects.map((r) => r.top)) < Math.min(...rects.map((r) => r.bottom));
  };
  const tops = (els) => els.filter(drawn).map((el) => el.getBoundingClientRect().top);
  const span = (el) => [el.getBoundingClientRect().top, el.getBoundingClientRect().bottom];
  /* The box of the text inside `node`, as it is laid out. */
  const text = (node) => {
    const range = document.createRange();
    range.selectNodeContents(node);
    return range.getBoundingClientRect();
  };
  /* What a bare element of these classes computes, in this theme. */
  const probe = (cls) => {
    const el = document.body.appendChild(document.createElement("span"));
    el.className = cls;
    const got = css(el);
    const out = got.color;
    el.remove();
    return out;
  };
  const root = css(page);
  all(".banner details").forEach((notes) => { notes.open = true; });
  const measured = {
    scroll: page.scrollWidth, view: page.clientWidth,
    body: css(document.body).fontFamily,
    sign: {pos: probe("pos"), neg: probe("neg"), plain: probe("")},
    scale: [...Array(9).keys()].map((i) => root.getPropertyValue(`--t${i}`).trim()),
    tips: all(".tip").map((tip) => {
      const card = tip.closest(".card"), host = tip.parentElement.closest(".info,.pill");
      return {view: page.clientWidth, text: tip.textContent.trim().slice(0, 40),
        tip: box(tip), card: card && box(card), host: host && box(host),
        face: css(tip).fontFamily};
    }),
    signed: all(".pos,.neg").filter(drawn).map((el) => ({
      sign: el.classList.contains("pos") ? "pos" : "neg", tag: el.tagName.toLowerCase(),
      cls: el.className.baseVal ?? el.className, text: el.textContent.trim().slice(0, 30),
      color: css(el).color, before: css(el, "::before").content,
      after: css(el, "::after").content})),
    headings: all("h1,h2,h3,h4,h5,h6").filter(drawn).map((el) => ({
      tag: el.tagName.toLowerCase(), text: el.textContent.trim().slice(0, 30),
      size: css(el).fontSize})),
    numeric: all("td.n,th.n").filter(drawn).map((el) => ({
      text: el.textContent.trim().slice(0, 20), align: css(el).textAlign,
      digits: css(el).fontVariantNumeric})),
    header: tops([...(document.querySelector(".hdr-actions")?.children ?? [])]),
    crowded: all(".title").flatMap((title) => [...title.children].filter((el) => drawn(el)
      && el.getBoundingClientRect().right > title.getBoundingClientRect().right + 0.5)
      .map((el) => el.textContent.trim())),
    /* The wordmark's bottom and the edition chip's top. */
    chip: all(".title").map((title) => [text(title.firstChild).bottom,
      title.querySelector(".edition").getBoundingClientRect().top]),
    rail: tops(all(".rail .tab")),
    scrollers: all(".tscroll,.zladwrap").filter(drawn).map((el) => ({
      cls: el.className, scroll: el.scrollWidth, client: el.clientWidth,
      tall: el.scrollHeight, high: el.clientHeight, overflow: css(el).overflowX})),
    charts: all("svg.chart").filter(drawn).map((svg) => ({
      width: svg.getBoundingClientRect().width, height: svg.getBoundingClientRect().height,
      viewBox: [svg.viewBox.baseVal.width, svg.viewBox.baseVal.height]})),
    legs: all(".leg").filter(drawn).map((leg) => [...leg.children].filter(drawn).map(span)),
    sides: all("td.side").map((el) => [el.className, css(el).color]),
    days: all(".day .dpl").filter((dpl) => dpl.querySelector(".dplw")).map((dpl) => {
      const cell = dpl.getBoundingClientRect();
      const seen = all(".dplw,.dpln", dpl).filter((form) => {
        const r = form.getBoundingClientRect();
        return drawn(form) && r.width > 0 && r.top < cell.bottom && r.bottom > cell.top;
      });
      return {text: dpl.textContent.trim(), seen: seen.map((form) => form.className),
        whole: seen.every((form) => form.scrollWidth <= form.clientWidth + 0.5
          && form.getBoundingClientRect().right <= cell.right + 0.5)};
    }),
    names: all(".wselb").filter(drawn).map((el) => [el.textContent.trim(), oneLine(el)]),
    toggles: [...new Set(all("[aria-pressed]").filter(drawn).map((el) => el.parentElement))]
      .map((group) => all(":scope > [aria-pressed]", group).filter(drawn).map((el) => ({
        group: group.className, pressed: el.getAttribute("aria-pressed") === "true",
        background: css(el).backgroundColor + " " + css(el).backgroundImage,
        before: css(el, "::before").content}))),
    bx: all(".wtog.wlow,.wtog.whigh").filter(drawn).map((el) => [
      el.classList.contains("wlow") ? "neg" : "pos", css(el).color]),
    nil: all(".stat .v .nil").filter(drawn).map((el) => [
      parseFloat(css(el).fontSize), parseFloat(css(el.closest(".v")).fontSize)]),
    controls: all(".rctl").filter(drawn).map((row) => ({
      height: row.getBoundingClientRect().height, row: box(row),
      fits: row.scrollWidth <= row.clientWidth + 0.5,
      kids: [...row.children].filter(drawn).map(span)})),
    /* An open replay's right edge, that of the table it opens in, which is what the
       reader sees of a table that scrolls, and whether it opens in the table's last row. */
    panels: all(".replay").filter(drawn).map((panel) => [panel.getBoundingClientRect().right,
      panel.closest(".tscroll").getBoundingClientRect().right,
      panel.closest("tr") === panel.closest("tbody").lastElementChild]),
    week: all(".mkweek").filter(drawn).map((strip) => ({right: box(strip).right,
      card: box(strip.closest(".card")).right,
      days: all(".mkday", strip).map((d) => box(d).width),
      cut: all(".mkt", strip).filter((el) => el.scrollWidth > el.clientWidth)
        .map((el) => css(el).textOverflow)})),
    titles: all(".mkrow-h b").filter(drawn).map((el) => [el.textContent.trim(), box(el).right,
      box(el.closest(".card")).right]),
    heads: all(".tlist thead th").filter((th) => css(th).display !== "none")
      .map((th) => th.textContent.trim()),
    notes: all(".banner pre").filter(drawn).map((el) => [el.scrollWidth, el.clientWidth]),
  };
  /* Each symbol cell's name on one line, and the width its cell gives it once it may
     wrap. */
  const names = all(".wselb").filter(drawn);
  const whole = names.map((el) => text(el).width);
  names.forEach((el) => { el.style.whiteSpace = "normal"; });
  measured.cells = names.map((el, i) => [whole[i], el.getBoundingClientRect().width]);
  names.forEach((el) => { el.style.whiteSpace = ""; });
  /* The room a replay's row leaves a readout sized by its text: the row less every
     other control, the scrubber at its narrowest, and the gaps between them. */
  const row = document.querySelector(".rctl");
  const others = row ? [...row.children].filter((el) => drawn(el) && el.id !== "rread") : [];
  measured.room = row && row.clientWidth - parseFloat(css(row).paddingLeft)
    - parseFloat(css(row).paddingRight) - parseFloat(css(row).columnGap) * others.length
    - others.reduce((sum, el) => sum + (el.id === "rscrub" ? parseFloat(css(el).minWidth)
      : el.getBoundingClientRect().width), 0);
  const options = document.getElementById("vpop");
  options?.showPopover();
  const toggle = document.querySelector(".ccytog");
  measured.currency = toggle && drawn(toggle) ? [toggle.getBoundingClientRect().width,
    [...toggle.children].reduce((sum, el) => sum + el.getBoundingClientRect().width, 0)] : null;
  /* With the view options open, so the trade types in them are drawn. */
  measured.disabled = all(":disabled").filter(drawn).map((el) => ({
    choice: el.dataset.type ?? el.dataset.cost ?? el.id,
    opacity: Number(css(el).opacity), cursor: css(el).cursor}));
  options?.hidePopover();
  const scrub = document.getElementById("rscrub");
  measured.sought = [];
  measured.readouts = [];
  measured.strip = [];
  for (let bar = 0; scrub && bar <= Number(scrub.max); bar++) {
    scrub.value = String(bar);
    scrub.dispatchEvent(new Event("input", {bubbles: true}));
    measured.sought.push([row.getBoundingClientRect().width, row.getBoundingClientRect().height]);
    const read = document.getElementById("rread");
    measured.readouts.push([text(read).width, oneLine(read)]);
    measured.strip.push([bar, all("[data-rts]").map((card) => [Number(card.dataset.rseek),
      css(card).visibility])]);
  }
  /* Play pressed and pressed again: the button's label and width and the row's
     height, the shown label's place in the button, and the button's height with
     the seek buttons' beside it, paused and then playing. */
  const play = document.querySelector("[data-rplay]");
  const seeks = row ? all(".rbtn:not(.rplay)", row) : [];
  measured.played = [];
  for (let press = 0; play && press < 2; press++) {
    const button = play.getBoundingClientRect();
    const label = [...play.children].find((el) => css(el).visibility === "visible")
      ?.getBoundingClientRect();
    measured.played.push([play.innerText.trim(), button.width, row.getBoundingClientRect().height,
      label ? [label.left - button.left, label.top - button.top] : null,
      [button.height, ...seeks.map((el) => el.getBoundingClientRect().height)]]);
    play.click();
  }
  /* The parked card's display, then an event card clicked and the card it raises. */
  const parked = document.getElementById("rfocus"), event = document.querySelector("[data-rts]");
  measured.parked = [];
  if (parked && event) {
    measured.parked.push([css(parked).display, null]);
    event.click();
    measured.parked.push([css(parked).display, parked.querySelector(".ft")?.textContent]);
  }
  /* The header's Net P&L and its lines once the kicker says the longest it writes,
     four names and a count. Lines by their tops: at the figure's line height two
     lines of glyphs overlap. */
  const figure = document.querySelector(".ppl");
  if (figure) {
    document.getElementById("kicker").textContent =
      "Log day 1348 · since 28 Sep 2025 · carrying GOOGL BRK.B TSLA NVDA +12 more";
    const range = document.createRange();
    range.selectNodeContents(figure);
    measured.figure = [figure.textContent.trim(),
      new Set([...range.getClientRects()].map((r) => Math.round(r.top))).size];
  }
  const out = document.body.appendChild(document.createElement("pre"));
  out.id = "measured";
  out.textContent = JSON.stringify(measured);
}, 6000);
"""


def _hooked(patch: pytest.MonkeyPatch, folder: Path) -> None:
    """The server's static files from a copy of the folder whose `app.js` carries
    `_MEASURE`. The server refuses framing and cross-origin requests, so the page
    measures itself."""
    shutil.copytree(Path(web.__file__).parent / "static", folder / "static")
    with (folder / "static" / "app.js").open("a", encoding="utf-8") as script:
        script.write(_MEASURE)
    patch.setattr(web, "__file__", str(folder / "web.py"))


@pytest.fixture
def measuring(tmp_path, monkeypatch):
    """A test's own renders measured, for a test that serves a journal of its own."""
    _hooked(monkeypatch, tmp_path)


def _measure(url: str, width: int = 1440) -> dict:
    """`url` drawn in a window `width` wide, as `_MEASURE` records it. A launch that
    draws nothing, or dumps the page before `_MEASURE` ran, is tried once more:
    `measured` makes dozens, and one slow launch would otherwise take every test
    that reads it."""
    flag = f"--window-size={width},900"
    shown = browser.render(url, flag)
    if isinstance(shown, str) or not _measurement(shown):
        shown = render(url, flag)
    assert _measurement(shown), f"{url} at {width}px was dumped twice before it measured itself"
    return _measured_in(shown)


def _measurement(shown) -> list[_Element]:
    """The element `_MEASURE` leaves, or none on a page dumped before it ran."""
    return [el for el in _elements(shown) if el.attrs.get("id") == "measured"]


def _measured_in(shown) -> dict:
    return json.loads(html.unescape(_measurement(shown)[0].text))


#: A phone, and the narrowest window the shell is not reflowed for (`max-width:760px`).
_NARROW = (390, 761)
#: Two wide windows, the one the page is built at and one under the 1180px reflow,
#: then the two narrow ones.
_WIDTHS = (1440, 1100, *_NARROW)
#: A window where two rows come within a line of breaking: the hourly replay's, whose
#: first and last readouts would fall either side of a line in a row sized by its
#: text, and a watchlist row, whose `_LONG_NAME` would wrap in a cell that let it.
_NEAR_BREAK = 900
#: Just wider than the 1320px under which the header's period takes a row of its own.
_ONE_ROW = 1330
#: An event title with no break opportunity, wider than a phone's row.
_LONG_TITLE = "Supercalifragilistic" * 3
#: Release notes whose lines are each wider than a phone.
_LONG_NOTES = "\n".join(["- The Watchlist asks for its quotes once while an ask is out, and "
                         "an ask that failed waits its interval before it is asked again."] * 4)


@pytest.fixture(scope="module")
def measured(served, replayed, tabs, tmp_path_factory):
    """What `_MEASURE` records, by `(view, width)`: every tab, and a day picked in
    the month with the most closes (whose grid prints figures, which the current
    month's does not), at `_WIDTHS`; the home page on a 320px phone; the 0DTE ladder
    from typed readings at `_NARROW`; an hourly replay opened on Trades at 320px, at
    `_NARROW` and at `_NEAR_BREAK`, a holding's replay opened at 320px, and the
    watchlist that names its symbols at `_NEAR_BREAK`; the Dashboard of a month with
    no losing close, whose loss tile says so; the Dashboard over all time at
    `_ONE_ROW`; and the Market tab at `_WIDTHS` over the demo journal with
    `_LONG_TITLE` on every day, under an update whose notes are `_LONG_NOTES`,
    opened."""
    with pytest.MonkeyPatch.context() as patch:
        _hooked(patch, tmp_path_factory.mktemp("measured"))
        out = {(tab, width): _measure(f"{served}/#tab={tab}", width)
               for tab in tabs for width in _WIDTHS}
        out["home", 320] = _measure(f"{served}/", 320)
        months = {m["month"]: _state(served, f"?month={m['month']}")["stats"]
                  for m in _state(served)["monthly"]}
        busiest = max(months, key=lambda month: months[month]["closes"])
        day = next(d["day"] for d in _state(served)["stats"]["days"]
                   if d["trades"] and d["day"].startswith(busiest))
        for width in _WIDTHS:
            out["day", width] = _measure(f"{served}/#tab=calendar&calday={day}", width)
        key, _ = _hourly_replay(replayed)
        for width in _NARROW:
            out["ladder", width] = _measure(f"{served}/#tab=odte&spx=7000&vix=20", width)
        for width in (320, *_NARROW, _NEAR_BREAK):
            out["replay", width] = _measure(f"{replayed}/#tab=trades&replay={key}", width)
        held = _state(replayed)["positions"][-1]["replay_key"]
        out["holding", 320] = _measure(f"{replayed}/#tab=positions&replay={held}", 320)
        out["named", _NEAR_BREAK] = _measure(f"{replayed}/#tab=watchlist", _NEAR_BREAK)
        calm = next(month for month, stats in months.items()
                    if stats["closes"] and not stats["losses"])
        out["no loss", 1440] = _measure(f"{served}/#month={calm}")
        out["all time", _ONE_ROW] = _measure(f"{served}/#month=all", _ONE_ROW)
        db, archive = _demo(tmp_path_factory.mktemp("long"))
        ten = datetime.now(MARKET_TZ).replace(hour=10, minute=0, second=0, microsecond=0)
        with write(db) as conn:
            store_events(conn, parse_events([
                {"title": _LONG_TITLE, "country": "USD", "impact": "High", "forecast": "",
                 "previous": "", "date": (ten + timedelta(days=d)).isoformat()}
                for d in range(-7, 8)]))
        releases = updates.Checked(latest=lambda: updates.Release(
            version="99.0.0", notes=_LONG_NOTES, zip_url="https://example.invalid/r.zip"))
        with web.serve_ephemeral(db_path=db, archive_dir=archive, feeds=_OFFLINE,
                                 releases=releases) as long:
            for width in _WIDTHS:
                out["long title", width] = _measure(f"{long}/#tab=market", width)
    return out


def test_every_tip_opens_inside_the_window_and_its_card(measured):
    """A tip that hangs past the window widens the page or is cut off, and one that
    spills out of its card reads as another card's. Over every tab the demo draws, at
    two wide windows and two narrow ones, each tip's box (hidden or not, since a hidden
    tip keeps its layout box) lies sideways inside the window and inside the card it
    sits in."""
    over = []
    count = 0
    for (view, width), page in measured.items():
        for tip in page["tips"]:
            count += 1
            box, card = tip["tip"], tip["card"]
            if box["left"] < -0.5 or box["right"] > tip["view"] + 0.5:
                over.append((view, width, tip["text"], "past the window", box))
            elif card and (box["left"] < card["left"] - 0.5
                           or box["right"] > card["right"] + 0.5):
                over.append((view, width, tip["text"], "out of its card", box, card))
    assert count > 20, f"only {count} tips measured: the page did not draw"
    assert not over, over


def test_below_1180px_a_heading_or_pill_tip_opens_level_with_its_host(measured):
    """Below 1180px the card, not the window, holds a tip, and a tip placed against
    the card would open at its foot, far from the heading or pill it explains. So
    each one opens level with its host, its box spanning the host's line."""
    tips = [(view, width, tip) for (view, width), page in measured.items() if width < 1180
            for tip in page["tips"] if tip["host"]]
    far = [(view, width, tip["text"], tip["tip"], tip["host"]) for view, width, tip in tips
           if tip["tip"]["top"] > tip["host"]["bottom"] + 0.5
           or tip["tip"]["bottom"] < tip["host"]["top"] - 0.5]
    assert tips, "no heading or pill tip measured below 1180px"
    assert not far, f"tips opening away from their host, as (view, width, tip, box, host): {far}"


def test_no_tab_scrolls_sideways_down_to_a_phone(measured, tabs):
    """A page wider than its window scrolls sideways, and on a phone the reader
    loses the right edge of every figure. Each tab the demo draws, at a phone's
    width and at the narrowest the shell keeps its rail for, is no wider than the
    window: a wide table scrolls inside its card and the 0DTE ladder inside its
    frame, so the columns past their edge are scrolled to rather than cut off, the
    rail scrolls inside its strip, and on a phone a replay opened on Trades or Holdings
    lies inside the window and inside what the reader sees of its table, its controls
    wrapping to fit, rather than running on behind the table's edge. On a 320px phone
    the header's edition chip drops under the wordmark rather than running past the
    title. On a phone each of these has more to hold than one line or one box gives
    it.

    A market event's title with no break opportunity breaks inside its row, and in
    the week strip each day is one of seven equal columns inside its card at every
    width, its title cut short with an ellipsis (its whole text is in the day's
    list). An update's notes wrap inside their banner. On a phone the Trades list
    drops Status, Dates and Held and keeps both figures."""
    wide = {key: (page["scroll"], page["view"]) for key, page in measured.items()
            if key[1] <= 761 and page["scroll"] > page["view"]}
    assert not wide, f"views wider than their window, as (page, window): {wide}"
    long = measured["long title", _NARROW[0]]
    assert long["titles"] and {title for title, _, _ in long["titles"]} == {_LONG_TITLE}, (
        long["titles"])
    past = [(right, card) for _, right, card in long["titles"] if right > card + 0.5]
    assert not past, f"an unbroken title running past its card, as (right, card): {past}"
    assert long["notes"] and all(scroll <= client + 0.5 for scroll, client in long["notes"]), (
        f"an update's notes running past their banner, as (scroll, client): {long['notes']}")
    weeks = {key: page["week"] for key, page in measured.items()
             if key[0] in ("market", "long title")}
    assert len(weeks) == 2 * len(_WIDTHS), weeks
    uneven = {key: week for key, week in weeks.items() if len(week) != 1
              or len(week[0]["days"]) != 7 or max(week[0]["days"]) - min(week[0]["days"]) > 0.5
              or week[0]["right"] > week[0]["card"] + 0.5}
    assert not uneven, f"a week strip not seven equal days inside its card: {uneven}"
    cut = [end for week in weeks.values() for strip in week for end in strip["cut"]]
    assert cut and set(cut) == {"ellipsis"}, (
        f"a day's title cut short without an ellipsis, as each cut title's end: {cut}")
    assert measured["trades", _NARROW[0]]["heads"] == [
        "Position", "Strategy", "Realised", "Return", "Unrealised"]
    over = [(key, box) for key, page in measured.items() for box in page["scrollers"]
            if box["scroll"] > box["client"] + 1]
    clipped = [(key, box) for key, box in over if box["overflow"] not in ("auto", "scroll")]
    assert not clipped, f"tables and ladders cutting off what they cannot fit: {clipped}"
    phone = {(key[0], box["cls"]) for key, box in over if key[1] == _NARROW[0]}
    assert ("ladder", "zladwrap") in phone and any(view in tabs for view, _ in phone), (
        f"on a phone the ladder or every tab's tables fit their box, as (view, box): {phone}")
    controls = [(key, row) for key, page in measured.items() for row in page["controls"]]
    assert {key[0] for key, _ in controls} == {"replay", "holding"}, "a replay drew no controls"
    spill = [(key, row) for key, row in controls if not row["fits"]]
    assert not spill, f"replay controls running past their row: {spill}"
    opened = {key: page["panels"] for key, page in measured.items()
              if key[1] <= _NARROW[0] and page["panels"]}
    assert {("replay", 320), ("replay", _NARROW[0]), ("holding", 320)} <= set(opened), opened
    behind = {key: panels for key, panels in opened.items()
              if any(right > min(measured[key]["view"], edge) + 0.5 for right, edge, _ in panels)}
    assert not behind, f"replays past the window or their table's edge, as (right, edge): {behind}"
    kids = measured["replay", _NARROW[0]]["controls"][0]["kids"]
    assert max(top for top, _ in kids) >= kids[0][1], (
        f"on a phone the replay's controls fit one line, as (top, bottom): {kids}")
    crowded = {key: page["crowded"] for key, page in measured.items() if page["crowded"]}
    assert not crowded, f"the title's parts running past its edge: {crowded}"
    [[wordmark, chip]] = measured["home", 320]["chip"]
    assert chip >= wordmark, "on a 320px phone the edition chip fits beside the wordmark"


def test_no_table_scrolls_down_to_reach_a_tip(measured):
    """A table grows to its rows, so one that scrolls down holds a box its rows do
    not: a tip, hidden or not, whose containing block lies inside the table, which
    the table then clips. A replay's tip hangs below its note, past the table's foot
    when it opens in the last row, as a holding's does on a 320px phone here."""
    [[*_, last]] = measured["holding", 320]["panels"]
    assert last, "the holding's replay opened above another row"
    tall = [(key, box) for key, page in measured.items() for box in page["scrollers"]
            if "tscroll" in box["cls"] and box["tall"] > box["high"] + 1]
    assert not tall, f"tables that scroll down to hold what their rows do not: {tall}"


def test_a_replays_control_row_keeps_its_height_as_its_readout_changes(measured):
    """The readout beside the controls changes width as playback runs, and the play
    button its label, and a row that took its size from either would move under the
    reader's pointer. Moved through every bar, the row keeps the width and height it
    opened at, and pressed, play keeps its width and the row its height. On a phone
    some readouts take two lines and some one, and at `_NEAR_BREAK` the room the
    other controls leave on their line lies between the narrowest readout and the
    widest, so in both a row that followed its readout would move."""
    rows = {key: (page["controls"], page["sought"]) for key, page in measured.items()
            if key[0] == "replay"}
    assert rows and all(len(opened) == 1 and len(sought) > 1
                        for opened, sought in rows.values()), rows
    jumped = {key: ((opened[0]["row"]["width"], opened[0]["height"]), sought)
              for key, (opened, sought) in rows.items()
              if {tuple(size) for size in sought}
              != {(opened[0]["row"]["width"], opened[0]["height"])}}
    assert not jumped, f"the control row's (width, height), opened and at each bar: {jumped}"
    played = {key: measured[key]["played"] for key in rows}
    assert all(len({label for label, *_ in states}) == 2 for states in played.values()), (
        f"pressing play did not change its label: {played}")
    moved = {key: states for key, states in played.items()
             if len({(width, height) for _, width, height, *_ in states}) > 1}
    assert not moved, f"play's label, its width and the row's height, as pressed: {moved}"
    phone = measured["replay", _NARROW[0]]["readouts"]
    assert {whole for _, whole in phone} == {True, False}, (
        f"on a phone no readout takes two lines, or none one, as (width, one line): {phone}")
    near = measured["replay", _NEAR_BREAK]
    widths = [width for width, _ in near["readouts"]]
    if not min(widths) < near["room"] < max(widths):
        # The room is a font's measure: Linux CI's fonts leave every readout wider
        # than it, so the case the near-break width stands for cannot be built there.
        # On macOS, drawn in the faces the page serves, it is built, so there a room
        # outside them is the page's doing: its row, or a face it no longer serves.
        assert sys.platform != "darwin", (
            "the room the row leaves a readout is not between its narrowest and widest: "
            f"{(min(widths), near['room'], max(widths))}")
        pytest.skip("the room the row leaves a readout is not between its narrowest and "
                    f"widest with these fonts: {(min(widths), near['room'], max(widths))}")


def test_play_holds_its_two_labels_in_one_cell_as_tall_as_the_buttons_beside_it(measured):
    """Play's labels share one cell, the one not showing hidden. In a cell each they
    stack, so the button stands taller than the seek buttons beside it and its label
    drops a line when pressed; laid out inline, they sit side by side, so the label
    moves sideways. Paused and playing, the label shows in one place, and play is
    as tall as its neighbours."""
    played = {key: page["played"] for key, page in measured.items() if key[0] == "replay"}
    assert played and all(len(states) == 2 and all(len(heights) == 3 for *_, heights in states)
                          for states in played.values()), played
    moved = {key: [place for *_, place, _ in states] for key, states in played.items()
             if states[0][3] is None or states[0][3] != states[1][3]}
    assert not moved, f"play's shown label as (left, top) in it, paused and playing: {moved}"
    tall = {key: [heights for *_, heights in states] for key, states in played.items()
            if any(max(heights) - min(heights) > 0.5 for *_, heights in states)}
    assert not tall, f"play's height, then the seek buttons', paused and playing: {tall}"


def test_a_replay_shows_what_the_classes_its_script_sets_reveal(measured):
    """The event strip, the parked card and play's label are each shown by a class
    the replay's script sets, which only a browser paints by app.css's rules. Moved
    through every bar, a card is visible from the bar it seeks to on and hidden
    before it; play reads "▶ play" paused and "❚❚ pause" playing; and the card over
    the chart is hidden until an event card clicked raises it."""
    pages = {key: page for key, page in measured.items()
             if any(cards for _, cards in page["strip"])}
    assert {key[0] for key in pages} == {"replay"}, sorted(pages)
    seen = {(key, bar >= seek, visibility) for key, page in pages.items()
            for bar, cards in page["strip"] for seek, visibility in cards}
    wrong = {(key, reached, visibility) for key, reached, visibility in seen
             if visibility != ("visible" if reached else "hidden")}
    assert not wrong, f"event cards, as (page, reached, visibility): {sorted(wrong)}"
    assert {(reached, visibility) for _, reached, visibility in seen} == {
        (True, "visible"), (False, "hidden")}, "no bar before an event, or none after it"
    labels = {key: [label for label, *_ in page["played"]] for key, page in pages.items()}
    assert all(said == ["▶ play", "❚❚ pause"] for said in labels.values()), (
        f"play's label, paused and then playing: {labels}")
    parked = {key: page["parked"] for key, page in pages.items()}
    assert all([display for display, _ in states] == ["none", "flex"] and states[1][1]
               for states in parked.values()), (
        f"the card over the chart, as (display, title) before and after a click: {parked}")


def test_a_signed_figure_wears_its_signs_hue_wherever_it_lands(measured):
    """A tint that loses the cascade to its parent's colour is a sign with no hue
    beside unsigned neighbours. Every `.pos` and `.neg` drawn computes the colour a
    bare one does."""
    off = [(view, width, el["tag"], el["cls"], el["text"], el["color"])
           for (view, width), page in measured.items() for el in page["signed"]
           if el["color"] != page["sign"][el["sign"]]]
    assert not off, off


def test_no_hued_figure_prints_a_sign_of_its_own(measured):
    """A figure's sign is text from format.js, and a red cost holds a positive
    number, so a glyph from the stylesheet would print a second sign or a false
    one. No `.pos` or `.neg` drawn carries generated content."""
    glyphs = [(view, width, el["cls"], el["text"], el["before"], el["after"])
              for (view, width), page in measured.items() for el in page["signed"]
              if {el["before"], el["after"]} - {"none", "normal", '""'}]
    assert not glyphs, glyphs


def test_every_heading_is_sized_on_the_type_scale(measured):
    """A heading left to the user agent wears its em-relative size, off the scale.
    Every heading drawn is one of the `--t*` sizes."""
    off = [(view, width, el["tag"], el["text"], el["size"])
           for (view, width), page in measured.items() for el in page["headings"]
           if el["size"] not in page["scale"]]
    assert any(page["headings"] for page in measured.values()), "no heading drawn"
    assert not off, off


def test_a_numeric_cell_is_right_aligned_with_digits_of_one_width(measured):
    """A column of figures reads down its decimal points: every numeric cell drawn
    is right-aligned and sets tabular digits."""
    off = [(view, width, el["text"], el["align"], el["digits"])
           for (view, width), page in measured.items() for el in page["numeric"]
           if el["align"] != "right" or "tabular-nums" not in el["digits"]]
    assert any(page["numeric"] for page in measured.values()), "no numeric cell drawn"
    assert not off, off


def test_a_tip_is_in_the_face_of_the_text_around_it(measured):
    """A tip's trigger can be a monospace glyph, so the tip names its face, and
    every tip drawn is in the body's."""
    off = [(view, width, tip["text"], tip["face"])
           for (view, width), page in measured.items() for tip in page["tips"]
           if tip["face"] != page["body"]]
    assert not off, off


def test_the_header_actions_sit_on_one_row_and_the_currency_toggle_is_its_buttons_wide(
        measured):
    """The view options and the icon buttons share one row at the title's top, at
    every width, and the currency toggle is as wide as its buttons, its border
    hugging the active one."""
    ragged = [key for key, page in measured.items()
              if page["header"] and max(page["header"]) - min(page["header"]) > 0.5]
    assert not ragged, f"the header's actions do not share one top: {ragged}"
    wide = {key: page["currency"] for key, page in measured.items()
            if page["currency"] and page["currency"][0] > page["currency"][1] + 2.5}
    assert all(page["currency"] for page in measured.values()), "no currency toggle drawn"
    assert not wide, f"the currency toggle wider than its buttons, as (toggle, buttons): {wide}"


def test_the_headers_net_pnl_keeps_its_sign_on_the_numbers_line(measured):
    """On one row the header gives the period only what the title and the actions
    leave, and with the longest kicker it writes there is too little: the period is
    squeezed to its narrowest. The Net P&L there is one line, not a lone sign above
    its number."""
    figure, lines = measured["all time", _ONE_ROW]["figure"]
    assert figure[0] in "+−", f"the header's figure has no sign to break from: {figure}"
    assert lines == 1, f"the header's Net P&L {figure} drawn on {lines} lines"


def test_on_a_phone_the_rail_is_a_row_of_tabs_above_the_content(measured):
    """A rail kept as a column takes a third of a phone's width. At 390px its tabs
    share one top."""
    stacked = [view for (view, width), page in measured.items()
               if width == 390 and max(page["rail"]) - min(page["rail"]) > 0.5]
    assert not stacked, stacked


def test_a_line_chart_scales_uniformly(measured):
    """A chart scaled more across than down stretches every digit on it. The
    Dashboard's performance chart and Portfolio's net liquidation are each drawn at
    their viewBox's proportions at every width."""
    charts = [(view, width, chart) for (view, width), page in measured.items()
              for chart in page["charts"]]
    assert {"no loss", "portfolio"} <= {view for view, *_ in charts}, charts
    assert all(abs(chart["width"] / chart["height"]
                   - chart["viewBox"][0] / chart["viewBox"][1]) < 0.01
               for *_, chart in charts), charts


def test_a_leg_row_keeps_its_cells_on_one_line(measured):
    """A leg row draws five cells on a Trades card and six in a calendar day's
    list. Every leg drawn has its cells on one line."""
    legs = {key: page["legs"] for key, page in measured.items() if page["legs"]}
    assert {"day", "replay"} <= {view for view, _ in legs}, sorted(legs)
    wrapped = [key for key, rows in legs.items()
               if any(max(top for top, _ in row) >= min(bottom for _, bottom in row)
                      for row in rows)]
    assert not wrapped, wrapped


def test_a_long_and_a_short_side_each_wear_their_colour(measured):
    """Holdings colours a position's side by its direction: Long and Short each
    compute a colour of their own, and neither is the plain text's."""
    sides = {(cls, color) for page in measured.values() for cls, color in page["sides"]}
    by = {cls: {color for c, color in sides if c == cls} for cls, _ in sides}
    plain = {page["sign"]["plain"] for page in measured.values()}
    assert {"side buy", "side sell"} <= by.keys(), by
    assert len(by["side buy"]) == len(by["side sell"]) == 1, by
    assert not (by["side buy"] | by["side sell"]) & plain, (by, plain)
    assert by["side buy"] != by["side sell"], by


def test_a_calendar_day_prints_its_figure_whole_at_every_width(measured):
    """The cell carries the amount and its compact form and chooses between them by
    its own width. Every day with a figure shows exactly one form, whole, inside
    its cell."""
    days = [(key, day) for key, page in measured.items()
            if key[0] in ("calendar", "day") for day in page["days"]]
    assert days, "no calendar day drew a figure"
    bad = [(key, day) for key, day in days if len(day["seen"]) != 1 or not day["whole"]]
    assert not bad, bad


def test_a_watchlist_symbol_keeps_its_name_on_one_line(measured):
    """A company name that wrapped would make its row taller than its neighbours.
    Every symbol cell's name is one line, `_LONG_NAME` included, which at
    `_NEAR_BREAK` is wider than its cell would be if it could wrap."""
    names = [(key, name, whole) for key, page in measured.items()
             for name, whole in page["names"]]
    assert any(_LONG_NAME in name for _, name, _ in names), names
    assert all(whole for *_, whole in names), [n for n in names if not n[2]]
    cells = measured["named", _NEAR_BREAK]["cells"]
    assert any(name > cell for name, cell in cells), (
        f"every name fits its cell, so none would wrap, as (name, cell): {cells}")


def test_a_pressed_toggle_looks_selected_and_a_pick_any_one_shows_its_tick(measured):
    """In every toggle group a pressed button's background is not an unpressed
    one's, and a pick-any button leads with ● when pressed and ○ when not."""
    groups = [group for page in measured.values() for group in page["toggles"]]
    alike = [group for group in groups
             if {b["background"] for b in group if b["pressed"]}
             & {b["background"] for b in group if not b["pressed"]}]
    ticks = {(b["pressed"], b["before"]) for group in groups for b in group
             if "multi" in b["group"].split()}
    assert any({b["pressed"] for b in group} == {True, False} for group in groups), groups
    assert not alike, alike
    assert ticks == {(True, '"● "'), (False, '"○ "')}, ticks


def test_each_bx_toggle_wears_the_hue_of_the_arm_it_filters_for(measured):
    """The low B-Xtrender toggle filters for the loss arm and the high one for the
    gain arm, and each wears that arm's colour."""
    worn = {(sign, color == page["sign"][sign]) for page in measured.values()
            for sign, color in page["bx"]}
    assert worn == {("neg", True), ("pos", True)}, worn


def test_a_tiles_nil_prose_is_smaller_than_a_figure(measured):
    """A tile with no losing close says so in words, which at a figure's size would
    read as a value."""
    nil = measured["no loss", 1440]["nil"]
    assert nil, "no tile said it had nothing to show"
    assert all(prose < figure for prose, figure in nil), nil


def test_a_tab_shows_a_period_control_only_where_the_control_moves_it(tabs):
    """A tab's numbers change only in response to a control that tab displays, so
    the month stepper (`data-month`) and the trade type (`data-type`) are drawn on
    exactly the tabs `scope.CONTROLS` says each drives, the server's one list."""
    from optjournal.scope import CONTROLS

    drawn = {tab: {attr for el in _elements(shown) for attr in ("data-month", "data-type")
                   if attr in el.attrs}
             for tab, shown in tabs.items()}
    assert {control: {tab for tab, shows in drawn.items() if f"data-{control}" in shows}
            for control in ("month", "type")} == {
        control: set(CONTROLS[control]) for control in ("month", "type")}

