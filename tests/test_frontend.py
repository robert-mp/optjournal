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


@pytest.mark.parametrize("between", ["stalled", "token refused"])
def test_a_pulse_that_moves_the_collection_status_leaves_settings_saying_what_it_says(
        tmp_path, between):
    """The banner and Settings → Advanced, which it sends the reader to, read one
    collection: the status, and the scheduler block it is derived from. Between
    two pulses the scheduler stops ticking, or a sync is refused for its token,
    which moves the status and not the data's stamp. The page's own shell, over a
    real payload, a real later pulse and the payload the server then answers,
    follows the pulse and opens Settings: the pill and the job rows say what the
    banner says."""
    from datetime import UTC, datetime, timedelta

    from conftest import add_run, connect_migrated

    from optjournal import jobs, ledger, scheduler
    from optjournal.config import Home
    from optjournal.state import ServeConfig, build_state, pulse_state

    db = tmp_path / "j.db"
    conn = connect_migrated(db)
    home = Home(db, tmp_path / "raw")
    cfg = ServeConfig(home, query_id="7000001", collector=scheduler.Scheduler(
        ctx=jobs.Context(home), tick_s=3600))
    ledger.heartbeat(db, now=datetime.now(UTC))
    loaded = build_state(cfg)
    if between == "stalled":
        ledger.heartbeat(db, now=datetime.now(UTC) - timedelta(minutes=10))
    else:
        add_run(conn, jobs.job_for(jobs.Role.SYNC).name, status="failed",
                detail="IBKR said 1012", cause="token_rejected")
    conn.close()
    pulse, later = pulse_state(cfg), build_state(cfg)
    assert pulse["stamp"] == loaded["stamp"]
    assert pulse["collection"] != loaded["collection"]
    replies = tmp_path / "replies.json"
    replies.write_text(json.dumps({"states": [loaded, later], "pulse": pulse}), encoding="utf-8")
    script = f"""
import {{ readFileSync }} from 'node:fs';
import {{ $, advance, boot, count, press, serve }} from '{(SUITE / "shell.mjs").as_uri()}';
const {{ states, pulse }} = JSON.parse(readFileSync({json.dumps(str(replies))}, 'utf8'));
let read = 0;
serve((method, path) => path === '/api/state' ? states[Math.min(read++, states.length - 1)]
  : path === '/api/pulse' ? pulse : undefined);
await boot();
await advance(61000);
await press('#cog');
await advance(100);
const said = (sel) => [...$('#body').querySelectorAll(sel)]
  .map((el) => el.textContent.replace(/\\s+/g, ' ').trim());
console.log(JSON.stringify({{ reads: count('GET /api/state'),
  banner: said('.banner span').filter((s) => s.startsWith('Collection:')),
  pill: said('.pill').filter((s) => s.startsWith('scheduler')), rows: said('.jobrow') }}));
"""
    run = subprocess.run([node(), "--input-type=module"], input=script, capture_output=True,
                         text=True, encoding="utf-8", timeout=60, check=False, cwd=ROOT)
    assert run.returncode == 0, run.stderr[-3000:]
    seen = json.loads(run.stdout)
    sync = jobs.job_for(jobs.Role.SYNC)
    if between == "stalled":
        assert seen["banner"][0].startswith(
            "Collection: Background collection stopped answering"), seen
        assert [p.split(" · ")[0] for p in seen["pill"]] == ["scheduler stale"], seen
    else:
        assert seen["banner"][0].startswith("Collection: IBKR rejected the Flex token"), seen
        assert [row.startswith(f"{sync.label} failed IBKR said 1012") for row in seen["rows"]
                if row.startswith(sync.label)] == [True], seen
    assert seen["reads"] == 2, seen


def _page_on(base: str, story: str) -> dict:
    """The page's own shell (shell.mjs) booted on the Trades tab in node, its reads
    and journal writes answered by the real server at `base` and the rest by the
    harness, then `story`, whose last line prints what it saw as JSON. `ask(method,
    path, body)` is another client of the same server, and `quiet()` waits until
    every reply out has landed and been drawn. node:http, since the harness's clock
    stands in for the `performance` node's own fetch reports to."""
    script = f"""
const http = await import('node:http');
const sh = await import('{(SUITE / "shell.mjs").as_uri()}');
const {{ $, advance, boot, leave, location, press, serve }} = sh;
let out = 0;
const ask = (method, path, body, query = '') => new Promise((done, fail) => {{
  out++;
  const sent = body == null ? null : JSON.stringify(body);
  const req = http.request(new URL({json.dumps(base)} + path + (String(query) ? '?' + query : '')),
    {{ method, headers: sent ? {{ 'Content-Type': 'application/json',
      'Content-Length': Buffer.byteLength(sent) }} : {{}} }}, (res) => {{
      let text = '';
      res.setEncoding('utf8').on('data', (chunk) => {{ text += chunk; }})
        .on('end', () => {{ out--; done([res.statusCode, JSON.parse(text)]); }});
    }});
  req.on('error', (err) => {{ out--; fail(err); }});
  req.end(sent ?? undefined);
}});
const OURS = ['/api/state', '/api/pulse', '/api/journal', '/api/links'];
serve((method, path, body, query) => OURS.includes(path) ? ask(method, path, body, query)
  : undefined);
const quiet = async () => {{
  for (let i = 0; i < 3; i++) do await advance(0); while (out > 0);
}};
const type = async (sel, value) => {{ $(sel).value = value; await $(sel).fire('input'); }};
location.hash = '#tab=trades';
await boot();
await quiet();
{story}
"""
    run = subprocess.run([node(), "--input-type=module"], input=script, capture_output=True,
                         text=True, encoding="utf-8", timeout=60, check=False, cwd=ROOT)
    assert run.returncode == 0, run.stderr[-3000:]
    return json.loads(run.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("typed_on", ["30", "100"], ids=["on the card kept", "on the card joined"])
def test_a_write_up_typed_while_a_link_joins_its_card_is_saved_only_over_what_it_was_typed_over(
        tmp_path, typed_on):
    """Z (30) has no write-up and Y (100) has one. The reader types a lesson on one
    of them, and before Save the two are linked from another window, which the
    page's pulse reloads: one card, 30, showing Y's row. Typed on Z, the lesson was
    written over no row, so the editor shows Y's lesson, the text is listed as not
    saved, and Save leaves Y's lesson as it was. Typed on Y, it was written over
    Y's row, so it goes with the row to the joined card's editor and Save stores it
    there. Either way the text stays on screen until it is saved, and no write-up
    is written over."""
    from test_journal_keys import _Y, _Z, _form, _journal, _pair
    from test_journal_keys import _post as post
    from test_journal_keys import _state as state

    from optjournal import web
    from optjournal.db import connect

    db = _journal(tmp_path, _Z + _Y)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        assert post(base, "/api/journal", _form(state(base), "100", entry_note="Y note",
                                                lessons="Y lesson"))[0] == 200
        pair = json.dumps(_pair(state(base), "30", "100"))
        seen = _page_on(base, f"""
await press('tr[data-topen="{typed_on}"]'); await quiet();
await press('[data-jopen="{typed_on}"]'); await quiet();
await type('#j-lessons', 'typed on {typed_on}');
const linked = await ask('POST', '/api/links', {{ pair: {pair} }});
await advance(61000); await quiet();
const box = $('#j-lessons'), page = () => $('#body').textContent;
const after = {{ linked: linked[0], editor: box?.dataset.subject ?? null, box: box?.value ?? null,
  listed: page().includes('typed on {typed_on}'), leave: leave() }};
if (box) {{ await press('[data-jsave]'); await quiet(); }}
console.log(JSON.stringify({{ ...after, saved: $('#msg').textContent, kept: leave() }}));
""")
        conn = connect(db)
        (lessons,) = conn.execute("SELECT lessons FROM journal_entries").fetchone()
        conn.close()
    assert (seen["linked"], seen["editor"]) == (200, "30"), seen
    if typed_on == "30":
        assert (seen["box"], seen["listed"], lessons, seen["kept"]) == (
            "Y lesson", True, "Y lesson", True), seen
    else:
        assert (seen["box"], lessons, seen["saved"], seen["kept"]) == (
            "typed on 100", "typed on 100", "Written up.", False), seen


@pytest.mark.parametrize("act", ["save", "save, typing on", "tap",
                                 "save, typing on, no reload between"])
def test_a_reload_landing_while_the_pages_own_write_is_out_keeps_its_draft_where_it_was_typed(
        tmp_path, act):
    """Z (30) has no write-up. The reader types a lesson on it and saves, saves and
    goes on typing, or taps why it came off. The server stores the write, and the
    pulse's reload lands before the reply does: the card now shows the row the
    page's own write made, not another write-up. So what the write sent is stored
    and gone from the editor, and what it did not send stays in the editor over
    that row, as it does when no reload comes between: none of it is listed as not
    saved, and leaving asks only while some of it is not stored."""
    from test_journal_keys import _Z, _journal

    from optjournal import web
    from optjournal.db import connect

    button = '[data-jtrig="target"][data-anchor="30"]' if act == "tap" else "[data-jsave]"
    typed_on, reload = act.startswith("save, typing on"), not act.endswith("no reload between")
    db = _journal(tmp_path, _Z)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        seen = _page_on(base, f"""
await press('tr[data-topen="30"]'); await quiet();
await press('[data-jopen="30"]'); await quiet();
await type('#j-lessons', 'typed on 30');
let release; const held = new Promise((done) => {{ release = done; }});
serve((method, path, body, query) => !OURS.includes(path) ? undefined
  : path !== '/api/journal' ? ask(method, path, body, query)
  : ask(method, path, body, query).then((answer) => held.then(() => answer)));
const writing = press({json.dumps(button)});
await quiet();
if ({json.dumps(typed_on)}) await type('#j-close_note', 'typed while it saves');
if ({json.dumps(reload)}) {{ await advance(61000); await quiet(); }}
release(); await writing; await quiet();
console.log(JSON.stringify({{ editor: $('#j-lessons')?.dataset.subject ?? null,
  lessons: $('#j-lessons')?.value ?? null, close: $('#j-close_note')?.value ?? null,
  listed: !!$('[data-jstray],[data-jdrop]'), leave: leave() }}));
""")
        conn = connect(db)
        stored = conn.execute(
            "SELECT lessons, close_note, exit_trigger FROM journal_entries").fetchall()
        conn.close()
    seen["stored"] = [tuple(row) for row in stored]
    typing_on = {"editor": "30", "lessons": "typed on 30", "close": "typed while it saves",
                 "listed": False, "leave": True, "stored": [("typed on 30", None, None)]}
    assert seen == {
        "save": {"editor": None, "lessons": None, "close": None, "listed": False,
                 "leave": False, "stored": [("typed on 30", None, None)]},
        "save, typing on": typing_on, "save, typing on, no reload between": typing_on,
        "tap": {"editor": "30", "lessons": "typed on 30", "close": "", "listed": False,
                "leave": True, "stored": [(None, None, "target")]},
    }[act]


@pytest.mark.parametrize("act", ["tap", "save"])
def test_a_draft_a_link_moves_onto_a_card_whose_own_write_is_out_keeps_the_row_it_was_typed_over(
        tmp_path, act):
    """Y (100) has a write-up. The reader types a lesson on Y, and with it picks why
    it came off or empties Y's note. Then, on Z (30), they tap to clear Z's only
    field, or press Save on Z's empty editor, and the reply is slow. Meanwhile
    another window links the two, and the pulse moves Y's draft, with Y's row, onto
    the joined card 30. Z's write answers for the row it was sent over, Z's own, so
    it leaves the draft typed over Y as it is: the draft keeps all it holds, and
    after another window undoes the link it goes back with Y's row to 100, where
    Save stores it on Y. Nothing lands on Z."""
    from test_journal_keys import _Y, _Z, _form, _journal, _pair
    from test_journal_keys import _post as post
    from test_journal_keys import _state as state

    from optjournal import web
    from optjournal.db import connect

    db = _journal(tmp_path, _Z + _Y)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        assert post(base, "/api/journal", _form(state(base), "100", entry_note="Y note",
                                                lessons="Y lesson"))[0] == 200
        if act == "tap":
            assert post(base, "/api/journal", _form(state(base), "30",
                                                    exit_trigger="target"))[0] == 200
        pair = json.dumps(_pair(state(base), "30", "100"))
        also, value = ("#j-exit_trigger", "time") if act == "tap" else ("#j-entry_note", "")
        write = ('[data-jtrig="target"][data-anchor="30"]' if act == "tap"
                 else '[data-jsave="30"]')
        seen = _page_on(base, f"""
await press('tr[data-topen="100"]'); await quiet();
await press('[data-jopen="100"]'); await quiet();
await type('#j-lessons', 'typed on 100');
await type({json.dumps(also)}, {json.dumps(value)});
await press('tr[data-topen="30"]'); await quiet();
if ({json.dumps(act == "save")}) {{ await press('[data-jopen="30"]'); await quiet(); }}
let release; const held = new Promise((done) => {{ release = done; }});
serve((method, path, body, query) => !OURS.includes(path) ? undefined
  : path !== '/api/journal' ? ask(method, path, body, query)
  : ask(method, path, body, query).then((answer) => held.then(() => answer)));
const writing = press({json.dumps(write)}); await quiet();
const linked = await ask('POST', '/api/links', {{ pair: {pair} }});
await advance(61000); await quiet();
release(); await writing; await quiet();
const unlinked = await ask('POST', '/api/links', {{ pair: {pair}, unlink: true }});
await advance(61000); await quiet();
const box = $('#j-lessons');
const back = {{ links: [linked[0], unlinked[0]], editor: box?.dataset.subject ?? null,
  listed: !!$('[data-jstray],[data-jdrop]') }};
if (box) {{ await press('[data-jsave]'); await quiet(); }}
console.log(JSON.stringify({{ ...back, saved: $('#msg').textContent, leave: leave() }}));
""")
        conn = connect(db)
        stored = conn.execute("SELECT anchor_order_id, entry_note, lessons, exit_trigger"
                              " FROM journal_entries ORDER BY 1").fetchall()
        conn.close()
    seen["stored"] = [tuple(row) for row in stored]
    assert seen == {"links": [200, 200], "editor": "100", "listed": False,
                    "saved": "Written up.", "leave": False, "stored": {
                        "tap": [("t:y1", "Y note", "typed on 100", "time")],
                        "save": [("t:y1", None, "typed on 100", None)]}[act]}, seen


@pytest.mark.parametrize("editor", ["left open", "closed"])
def test_a_draft_listed_while_a_link_joined_its_card_is_back_in_its_editor_once_unlinked(
        tmp_path, editor):
    """Z (30) has no write-up and Y (100) has one. The reader types a lesson on Z,
    and another window links the two: the joined card, 30, shows Y's row, so the
    lesson is listed as not saved. The other window then undoes the link, and Z
    shows no row again, which is what the lesson was typed over. With Z's editor
    left open the lesson is back in it, listed no more, and Save stores it on a row
    of Z's own, Y's left as it was. With the editor closed it stays listed, rather
    than go back into an editor nobody sees."""
    from test_journal_keys import _Y, _Z, _form, _journal, _pair
    from test_journal_keys import _post as post
    from test_journal_keys import _state as state

    from optjournal import web
    from optjournal.db import connect

    db = _journal(tmp_path, _Z + _Y)
    with web.serve_ephemeral(db_path=db, archive_dir=tmp_path / "raw") as base:
        assert post(base, "/api/journal", _form(state(base), "100", lessons="Y lesson"))[0] == 200
        pair = json.dumps(_pair(state(base), "30", "100"))
        seen = _page_on(base, f"""
await press('tr[data-topen="30"]'); await quiet();
await press('[data-jopen="30"]'); await quiet();
await type('#j-lessons', 'typed on 30');
const linked = await ask('POST', '/api/links', {{ pair: {pair} }});
await advance(61000); await quiet();
const listed = () => !!$('[data-jstray],[data-jdrop]');
const joined = {{ box: $('#j-lessons').value, listed: listed() }};
if ({json.dumps(editor == "closed")}) {{ await press('[data-jopen="30"]'); await quiet(); }}
const unlinked = await ask('POST', '/api/links', {{ pair: {pair}, unlink: true }});
await advance(61000); await quiet();
const box = $('#j-lessons');
const after = {{ links: [linked[0], unlinked[0]], joined, editor: box?.dataset.subject ?? null,
  box: box?.value ?? null, listed: listed(), leave: leave() }};
if (box) {{ await press('[data-jsave]'); await quiet(); }}
console.log(JSON.stringify({{ ...after, saved: $('#msg').textContent, kept: leave() }}));
""")
        conn = connect(db)
        stored = conn.execute("SELECT anchor_order_id, lessons FROM journal_entries"
                              " ORDER BY 1").fetchall()
        conn.close()
    assert (seen["links"], seen["joined"]) == (
        [200, 200], {"box": "Y lesson", "listed": True}), seen
    if editor == "left open":
        assert (seen["editor"], seen["box"], seen["listed"], seen["leave"], seen["saved"],
                seen["kept"]) == ("30", "typed on 30", False, True, "Written up.", False), seen
        assert [tuple(row) for row in stored] == [("t:y1", "Y lesson"), ("t:z1", "typed on 30")]
    else:
        assert (seen["editor"], seen["listed"], seen["leave"]) == (None, True, True), seen
        assert [tuple(row) for row in stored] == [("t:y1", "Y lesson")]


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
