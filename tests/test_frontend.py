"""The frontend seam: run the JS unit suite, and police what may live in it.

`pytest` is the one command that has to be green, so the node suite runs from
here rather than needing to be remembered separately. Outside CI it skips when
node is absent (`conftest.missing`), because the Python half of this project must
stay installable and testable on a machine with no JavaScript runtime at all.

The boundary tests matter as much as the suite. A seam only keeps its value while
the pure side stays pure. The moment a DOM call lands in replay.js, the module
stops being importable by `node --test` and the tests quietly stop covering the
code that actually runs.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest
from conftest import ROOT, code_only, node

STATIC = ROOT / "src" / "optjournal" / "static"
#: The page's modules: the primitives, the pure modules over plain data, what
#: more than one tab draws, the tabs, and the two documents with their scripts.
JS_LAYERS: tuple[set[str], ...] = (
    {"chart.js", "format.js", "state.js"},
    {"market.js", "replay.js", "watch.js", "zdte.js"},
    {"components.js", "replay-view.js"},
    {"annual-view.js", "calendar-view.js", "costs-view.js", "dashboard-view.js",
     "market-view.js", "portfolio-view.js", "settings-view.js", "trades-view.js",
     "watch-view.js", "zdte-view.js"},
    {"app.js", "companion.html", "companion.js", "page.html"},
)
#: Every pure module the page imports: the bottom two layers of `JS_LAYERS` but
#: the page's state, which reaches the network. The 0DTE calculator's ladder is
#: one, since its arithmetic runs on a keystroke.
MODULES = tuple(STATIC / name for name in sorted((JS_LAYERS[0] | JS_LAYERS[1]) - {"state.js"}))
#: The page's state, its views and the cells they share: every other module below
#: the documents. A view reaches `document` or the network, and node tests import
#: them with the DOM stood in for.
VIEWS = tuple(STATIC / name for name in sorted(set().union(*JS_LAYERS[:-1]))
              if STATIC / name not in MODULES)
SUITE = ROOT / "tests" / "frontend"
#: The page's shell, and the 0DTE tab's Broker Companion window.
APP = STATIC / "app.js"
COMPANION = ROOT / "src" / "optjournal" / "companion.html"


def test_the_javascript_suite_passes():
    """One `pytest` covers both languages, so neither half can rot unnoticed."""
    files = sorted(SUITE.glob("*.test.mjs"))
    assert files, f"no JavaScript tests found in {SUITE}"
    result = subprocess.run(
        [node(), "--test", *(str(path) for path in files)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        cwd=ROOT, timeout=120, check=False,
    )
    assert result.returncode == 0, (
        "the JS unit suite failed:\n"
        + result.stdout[-4000:] + "\n" + result.stderr[-2000:]
    )
    passed = re.search(r"^# pass (\d+)$", result.stdout, re.M)
    assert passed and int(passed.group(1)) > 0, (
        "node reported no passing tests -- the suite is not being discovered"
    )


def test_the_watch_views_rules_are_the_block_the_server_sends():
    """watch-view.test.mjs draws over this file, so a gate or caption retuned in
    `watchlist.rules_data` cannot leave the node tests passing over the old one."""
    from optjournal.watchlist import rules_data

    fixture = SUITE / "watch-rules.json"
    assert json.loads(fixture.read_text(encoding="utf-8")) == rules_data(), (
        f"{fixture.name} is not `rules_data()`: write it again from the block")


def test_the_words_the_stories_draw_over_are_the_ones_the_server_sends():
    """The node stories draw every event kind, note tone, run tone, collection
    state, journal field kind, earnings source and strike side from this file,
    so one renamed or added in Python cannot leave them passing over the old
    vocabulary. A state's message, fix, through and requested are the fixture's
    own, and its fixes are every one Python names; its banner, tone, busy and
    sync_held are what `CollectionState.says` derives from them."""
    from typing import get_args, get_type_hints

    from optjournal.collection import CollectionState, Fix
    from optjournal.journal import Field
    from optjournal.outcome import RunStatus, Tone
    from optjournal.replay import StrikeData
    from optjournal.strategies import Kind
    from optjournal.watchlist import EarningsSource

    sent = json.loads((SUITE / "sent.json").read_text(encoding="utf-8"))
    assert [sent["kinds"], sent["tones"], sent["run_tones"]] == [
        list(get_args(Kind)), list(get_args(Tone)), {s.value: s.tone for s in RunStatus}]
    assert [sent["field_kinds"], sent["earnings_sources"], sent["strike_sides"]] == [
        list(get_args(get_type_hints(Field)["kind"])), list(get_args(EarningsSource)),
        list(get_args(get_type_hints(StrikeData)["side"]))]
    assert {said["fix"] for said in sent["collection"].values()} == {
        None, *get_args(get_args(Fix)[0])}
    assert list(sent["collection"]) == [s.value for s in CollectionState]
    assert sent["collection"] == {
        state: CollectionState(state).says(said["message"], said["fix"], said["through"],
                                           said["requested"])
        for state, said in sent["collection"].items()}


def test_the_pages_clock_holds_the_keys_the_server_sends():
    """The page takes the payload's clock over its own by `Object.assign`, so a key
    renamed in Python leaves the page's default standing, and every date and age
    reads in the browser's zone. `at` is the page's own: when the facts arrived."""
    from optjournal.clock import Clock

    held = re.search(r"^const CLOCK = \{([^}]*)\};$", (STATIC / "format.js").read_text(
        encoding="utf-8"), re.M)
    assert held, "format.js declares no CLOCK"
    assert sorted(re.findall(r"(\w+):", held[1])) == sorted([*Clock.__annotations__, "at"])


@pytest.mark.parametrize("module", MODULES, ids=lambda p: p.name)
def test_the_pure_module_loads_no_view_module(tmp_path, module):
    """Imported under node, a pure module loads only pure ones: in a copy of the
    page's modules where every view throws as it loads, it still imports."""
    static = tmp_path / "static"
    shutil.copytree(STATIC, static)
    for view in VIEWS:
        (static / view.name).write_text(f"throw new Error('{view.name} loaded');\n",
                                        encoding="utf-8")
    result = subprocess.run(
        [node(), "--input-type=module", "-e",
         f"await import('{(static / module.name).as_uri()}');"],
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
    )
    assert result.returncode == 0, result.stderr[-1500:]


def _import_block(source: str, module) -> re.Match | None:
    """`import {...} from` the module, by the page's absolute path or a view's
    relative one. Both resolve to one URL, so to one instance."""
    return re.search(
        rf"import\s*\{{([^}}]*)\}}\s*from\s*'(?:/static/|\./){re.escape(module.name)}'",
        source,
    )


def test_the_shell_takes_nothing_from_a_tabs_module_but_its_registration():
    """A tab, or a panel such as Settings, is one module and one registration:
    what it keeps (the Calendar's picked day, say) is its module's, and the shell
    asks the registration about it, so a change to a view's state is a change to
    that module alone. Every view module the shell imports is held to it."""
    shell = APP.read_text(encoding="utf-8")
    checked, taken = 0, {}
    for module in sorted(STATIC.glob("*-view.js")):
        registers = set(re.findall(r"^export const (\w+View)=",
                                   module.read_text(encoding="utf-8"), re.M))
        block = _import_block(shell, module)
        if block:
            checked += 1
            if extra := {n.strip() for n in block.group(1).split(",")} - registers:
                taken[module.name] = extra
    assert checked and taken == {}, taken


#: What the Broker Companion legitimately needs: the shared formatters with the theme
#: registry, and the calculator's arithmetic with the window's vocabulary. It draws
#: no chart and holds no watchlist, so the two it does import are named here.
#: Parametrising over MODULES would assert imports the window has no reason to carry.
_COMPANION_MODULES = (STATIC / "format.js", STATIC / "zdte.js")

#: An import of another of the page's modules, with or without a binding.
_JS_IMPORT = re.compile(r"""\b(?:from|import)\s*\(?\s*['"](?:\./|/static/)([\w.-]+\.js)['"]""")


def _js_graph() -> dict[str, set[str]]:
    files = {p.name: p for p in [*STATIC.glob("*.js"), *STATIC.parent.glob("*.html")]}
    return {name: set(_JS_IMPORT.findall(code_only(path.read_text(encoding="utf-8"))))
            & files.keys() - {name} for name, path in files.items()}


def test_the_companion_loads_only_the_modules_it_draws_with():
    """The window evaluates `_COMPANION_MODULES` and nothing they import beyond
    them, so reading a theme's name never loads the shell's state."""
    graph, loaded, todo = _js_graph(), set(), ["companion.js"]
    while todo:
        for dep in graph[todo.pop()] - loaded:
            loaded.add(dep)
            todo.append(dep)
    assert loaded == {module.name for module in _COMPANION_MODULES}, sorted(loaded)


def test_the_companion_wears_the_shared_stylesheet():
    """Every styling decision stays in app.css, which the second document wears
    as the page does. The server's `default-src 'self'` refuses a `<style>` block
    in either."""
    markup = COMPANION.read_text(encoding="utf-8")
    assert '/static/app.css' in markup, "the companion must share the stylesheet"


def test_the_costs_tab_is_empty_only_when_the_report_has_no_lines(conn):
    """Deciding "nothing in this selection" on the fee sum hides lines the report
    holds: a charge and the CANCEL row refunding it, or a month of dividend
    withholding alone. A dividend nothing was withheld from is not one of
    them. The tab, drawn over the serializer's payload, must agree with
    `friction`'s exit code on every month."""
    from conftest import add_statement

    from optjournal.costs import broker_costs_data, build_costs
    from optjournal.scope import FillScope

    add_statement(conn)
    for tid, day, kind, symbol, amount in (
        ("1", "2026-03-01", "Other Fees", None, -1.29),
        ("2", "2026-03-02", "Other Fees", None, 1.29),
        ("3", "2026-04-01", "Withholding Tax", "KO", -3.00),
        ("4", "2026-05-01", "Dividends", "PEP", 5.00),
    ):
        conn.execute(
            "INSERT INTO cash_transactions (transaction_id, account_id, date_time,"
            " type, description, symbol, amount, currency, fx_rate_to_base,"
            " amount_base, raw, source_file, first_seen_at)"
            " VALUES (?, 'U1', ?, ?, 'x', ?, ?, 'EUR', 1.0, ?, '{}', 't.xml', 'now')",
            (tid, f"{day} 10:00:00", kind, symbol, amount, amount),
        )
    payloads = {m: {**broker_costs_data(build_costs(conn, period=m, scope=FillScope())),
                    "options": []}
                for m in ("2026-03", "2026-04", "2026-05")}
    script = (
        f"import {{S}} from '{(STATIC / 'state.js').as_uri()}';"
        f"import {{costs}} from '{(STATIC / 'costs-view.js').as_uri()}';"
        f"const out={{}};for(const [m,bc] of Object.entries({json.dumps(payloads)})){{"
        "S.state={broker_costs:bc,fx:{base:'EUR',quotes:[]}};"
        "out[m]=costs().includes('Nothing in this selection');}"
        "console.log(JSON.stringify(out));"
    )
    run = subprocess.run([node(), "--input-type=module", "-e", script], capture_output=True,
                         text=True, encoding="utf-8", timeout=30)
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == {"2026-03": False, "2026-04": False,
                                      "2026-05": True}
