"""Shared fixtures and builders for the suite.

Setup that says nothing about the thing under test and that the schema owns lives
here, such as the `statements` row a trade hangs off, a migrated journal, and
`journal_of`, which places the fills a test gives it. So do the helpers shared
across modules (`code_only`, `js_declared`, `page_themes`, `missing`, `FakeFlex`).
What a trade row contains stays in the module asserting it, since that is those
tests' subject.
"""

from __future__ import annotations

import faulthandler
import ipaddress
import json
import logging
import os
import re
import shutil
import signal
import socket
import sqlite3
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import NoReturn

import browser
import pytest

from optjournal.config import ARCHIVE, HOME_ENV, SNAPSHOTS, Home, data_home
from optjournal.db import connect, migrate, write
from optjournal.ingest import ingest_file

#: The tracked statement's folder, which the suite only reads.
RAW_DIR = Path(__file__).resolve().parent / "fixtures" / "statements"

#: The demo's statement, as `synthetic.build_demo_statement` writes it
#: (`test_demo` holds the two equal): the statement the suite ingests.
DEMO_STATEMENT = RAW_DIR / "activity-demo-20260227T000000Z.xml"

#: The project root, for tests reaching source files rather than data.
ROOT = Path(__file__).resolve().parent.parent

#: The developer's own archive, read only when `OPTJOURNAL_LIVE=1` asks for it,
#: for the tests whose claims are about real rows. Resolved here, at import,
#: because `_isolated_settings_home` points `OPTJOURNAL_HOME` at a scratch folder
#: before any test runs.
LIVE_STATEMENTS = (
    sorted((data_home() / "raw").glob("activity-*.xml"))
    if os.environ.get("OPTJOURNAL_LIVE") else []
)

needs_live = pytest.mark.skipif(
    not LIVE_STATEMENTS, reason="needs the live corpus: run with OPTJOURNAL_LIVE=1")


def missing(reason: str) -> NoReturn:
    """Skip a check whose tool, a browser or node, this machine lacks, except in CI.

    A machine without one is an environment, not a defect, so it skips and says
    why. A CI runner (GitHub sets `CI`) that lost one would turn every check
    needing it into a skip behind a green build, so there it fails.
    """
    if os.environ.get("CI"):
        pytest.fail(f"{reason}; CI must run it", pytrace=False)
    pytest.skip(reason)


def unreadable(path: Path) -> None:
    """`path` made unreadable for the product, proven by reading it, or a skip.

    The proof is a read attempt in this process, the read the product will make,
    because the mode bits alone prove nothing everywhere."""
    path.chmod(0)
    try:
        with path.open("rb"):
            pass
    except PermissionError:
        return
    pytest.skip("chmod(0) left the file readable: an unreadable file is a POSIX "
                "permission, Windows keeps only a read-only flag, and root reads past it")


def node() -> str:
    """The node binary the page's JavaScript runs on, or `missing`."""
    found = shutil.which("node")
    if found is None:
        missing("no node runtime")
    return found


#: The journal's page as dumped before its script ran: `app.js` fills the rail
#: first thing, so an empty one means the dump came before the page had started.
_UNSTARTED_PAGE = re.compile(r'<nav\b[^>]*\bid="rail"[^>]*>\s*</nav>')

#: Launches one render may take when the page had not started by its dump.
RENDER_ATTEMPTS = 3


def render(url: str, *flags: str) -> browser.Rendered:
    """`url` executed in a browser by `tools/browser.py` (with `flags` added to its
    command line), or `missing` when none renders it.

    A dump of the journal's page from before its script ran is launched again, up
    to `RENDER_ATTEMPTS` in all. On a loaded CI runner the browser sometimes spends
    its virtual time before the page's scripts arrive, and the check then reads
    only the static markup. A page whose script runs and still draws nothing is
    returned after the last attempt, so its check fails as it should."""
    for _ in range(RENDER_ATTEMPTS):
        shown = browser.render(url, *flags)
        if isinstance(shown, str):
            missing(shown)
        if not _UNSTARTED_PAGE.search(shown.markup):
            break
    return shown


def pytest_addoption(parser):
    parser.addini("hang_bound_s", "seconds one test may run before it fails as hung")


@pytest.fixture(autouse=True)
def _hang_bound(request):
    """A test that blocks fails at the bound rather than holding the run: through
    SIGALRM where there is one, so the run goes on to the next test, and on
    Windows by ending the run with every thread's traceback."""
    bound = float(request.config.getini("hang_bound_s") or 0)
    if not bound:
        yield
    elif hasattr(signal, "setitimer"):
        def hung(*_):
            pytest.fail(f"still running after the {bound:.0f}s hang bound", pytrace=True)

        previous = signal.signal(signal.SIGALRM, hung)
        signal.setitimer(signal.ITIMER_REAL, bound)
        try:
            yield
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
    else:
        faulthandler.dump_traceback_later(bound, exit=True)
        try:
            yield
        finally:
            faulthandler.cancel_dump_traceback_later()


@pytest.fixture(autouse=True, scope="session")
def _one_locale():
    """Every node the suite starts runs in one locale, whatever the host's.

    The page prints numbers in the reader's locale (`toLocaleString(undefined,
    ...)`), and the checks read English grouping and decimals. Node takes its
    locale from `LC_ALL` on macOS and Linux, and each check starts node with this
    process's environment.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LC_ALL", "en_US.UTF-8")
        yield


@pytest.fixture(autouse=True, scope="session")
def _isolated_settings_home(tmp_path_factory):
    """Point the default journal (`config.default_home`) at a scratch directory
    for the whole session.

    AUTOUSE, because the failure it prevents is silent and does not belong to any
    one test. The default journal is the repo root's when it holds one, so every
    command run without `--db` would otherwise read the developer's own journal
    and `.optjournal.json`, and pass or fail by whether whoever ran the suite had
    run `optjournal setup`. A test whose result depends on the machine has stopped
    describing the code.

    Session-scoped so a test CAN write settings there and see them; anything
    wanting a pristine journal names its own home (see tests/test_settings.py,
    which uses `tmp_path` throughout).
    """
    home = tmp_path_factory.mktemp("settings-home")
    previous = os.environ.get(HOME_ENV)
    os.environ[HOME_ENV] = str(home)
    yield home
    if previous is None:
        os.environ.pop(HOME_ENV, None)
    else:
        os.environ[HOME_ENV] = previous


@pytest.fixture(autouse=True, scope="session")
def _no_os_keyring():
    """Every test meets a keyring backend that refuses, here and in the commands
    it runs, so one that forgets its fake fails instead of reaching the
    developer's own credential store, which no fixture can isolate. The variable
    alone does both: keyring picks its backend from it at its first call. A
    test's own `keyring.get_password` or `set_password` replaces it."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.fail.Keyring")
        yield


@pytest.fixture
def conn(tmp_path) -> sqlite3.Connection:
    """An empty migrated journal. No rows, so a test states its own data."""
    return connect_migrated(tmp_path / "journal.db")


@pytest.fixture(scope="session")
def _populated_master(tmp_path_factory) -> Path:
    """The ingest, done ONCE per session. Never handed to a test.

    Private, and `populated` copies it, because handing this file to every
    test would make the suite order-dependent. The watchlist endpoint tests write
    rows, and a shared file would carry them into whatever ran next. A copy per
    test keeps the isolation of an ingest per test while paying for it once.
    """
    db = tmp_path_factory.mktemp("master") / "journal.db"
    with write(db) as c:
        ingest_file(c, DEMO_STATEMENT)
    return db


@pytest.fixture
def populated(tmp_path, _populated_master) -> Path:
    """A database with the demo's statement ingested.

    Returns the PATH, not a connection: the web layer opens its own connection
    per request (sqlite3 handles cannot cross threads), so a test that handed it
    a live handle would be testing something the server never does.

    A COPY of a session-scoped master, so each test still gets a private file it
    may write to, and the ingest is paid once per session rather than per test.
    """
    db = tmp_path / "journal.db"
    shutil.copy(_populated_master, db)
    return db


def connect_migrated(path: Path) -> sqlite3.Connection:
    """Open a journal at `path` and bring the schema up to date."""
    c = connect(path)
    migrate(c)
    return c


def journal_path(conn: sqlite3.Connection) -> Path:
    """The file `conn` has open, for a call that opens its own units on it."""
    return Path(conn.execute("PRAGMA database_list").fetchone()[2])


def home_of(conn: sqlite3.Connection) -> Home:
    """The Home of the journal `conn` has open, its archive beside it."""
    journal = journal_path(conn)
    return Home(journal, journal.parent / ARCHIVE)


def as_released(conn: sqlite3.Connection) -> sqlite3.Connection:
    """Stamp `conn`'s journal 18, as v0.5.4 left it, so its next migration runs
    every step since. A test planting rows or tables only an older release wrote
    needs that, since a journal at this code's version runs none. The snapshot
    this code's migration took goes too, since a second migration within the
    same second would collide with it."""
    conn.execute("DELETE FROM schema_version")
    conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (18, 'released')")
    conn.commit()
    shutil.rmtree(journal_path(conn).parent / SNAPSHOTS, ignore_errors=True)
    return conn


def from_before_v0_2_0(directory: Path) -> Path:
    """v0.2.0's journal, the oldest the release fixtures hold, stamped 15 as a
    build before that release left one: the stamp alone is what this code reads
    to refuse it."""
    path = directory / "journal.db"
    shutil.copyfile(ROOT / "tests" / "fixtures" / "journals" / "v0.2.0.db", path)
    conn = sqlite3.connect(path)
    conn.execute("UPDATE schema_version SET version = 15")
    conn.commit()
    conn.close()
    return path


def first_build_unstamped(directory: Path) -> Path:
    """What a first open by optjournal's first build, e9066c40, left when it stopped
    between its schema script, which commits as it runs, and its stamp: that
    script's tables, empty, in the WAL mode its connection set, and no stamp."""
    path = directory / "journal.db"
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.executescript((ROOT / "tests" / "fixtures" / "journals" / "e9066c40.sql")
                       .read_text(encoding="utf-8"))
    conn.close()
    return path


def version_15_unstamped(directory: Path) -> Path:
    """v0.2.0's journal less its stamp and the four columns its version 16 added:
    the tables fbb67645 made, version 15, the last schema before v0.2.0's."""
    path = directory / "journal.db"
    shutil.copyfile(ROOT / "tests" / "fixtures" / "journals" / "v0.2.0.db", path)
    conn = sqlite3.connect(path)
    conn.execute("DELETE FROM schema_version")
    for column in ("earnings_next", "earnings_confirmed", "earnings_timing",
                   "earnings_checked_at"):
        conn.execute(f"ALTER TABLE watchlist DROP COLUMN {column}")
    conn.commit()
    conn.close()
    return path


#: Each journal from before v0.2.0 this code refuses, and the sentence it says so in.
BEFORE_V0_2_0 = [
    pytest.param(from_before_v0_2_0, "this journal is at schema version 15, from before "
                 "v0.2.0, and this release of optjournal cannot open it.", id="stamped"),
    pytest.param(first_build_unstamped, "this journal is from before v0.2.0, and this "
                 "release of optjournal cannot open it.", id="first-build-unstamped"),
    pytest.param(version_15_unstamped, "this journal is from before v0.2.0, and this "
                 "release of optjournal cannot open it.", id="version-15-unstamped"),
]


def page_themes() -> list[list[str]]:
    """format.js's THEMES, `[id, label]` per theme, the first the default, read by
    importing the module the page and the Broker Companion read it from."""
    script = (f"import {{THEMES}} from '{(ROOT / 'src/optjournal/static/format.js').as_uri()}';"
              "console.log(JSON.stringify(THEMES));")
    out = subprocess.run([node(), "--input-type=module", "-e", script], capture_output=True,
                         text=True, encoding="utf-8", timeout=60, check=True)
    return json.loads(out.stdout)


#: What may precede a `/` that opens a regex literal rather than divides.
_REGEX_AFTER = set("(,=:[!&|?{};+-*%<>~^") | {""}
_REGEX_WORDS = {"return", "typeof", "case", "in", "of", "new", "delete", "void", "throw",
                "else", "do", "yield", "await"}


def _js_scan(source: str) -> tuple[str, str]:
    """JavaScript read token by token: its code with every comment removed, and
    that same text with the inside of every string, template and regex literal
    blanked, so a brace, a quote or a comment marker inside one is not code. The
    two are the same length, so an index into one is an index into the other."""
    code: list[str] = []
    blank: list[str] = []
    i, n = 0, len(source)

    def keep(text: str, hidden: bool = False) -> None:
        code.append(text)
        blank.append(re.sub(r"[^\n]", " ", text) if hidden else text)

    def last() -> str:
        """The code before here, as a regex literal's left neighbour reads it."""
        before = "".join(blank).rstrip()
        word = re.search(r"[\w$]+$", before)
        return word.group(0) if word else before[-1:]

    def literal(end_at: int) -> None:
        nonlocal i
        keep(source[i], False)
        keep(source[i + 1:end_at - 1], True)
        keep(source[end_at - 1], False)
        i = end_at

    def quoted(quote: str) -> int:
        j = i + 1
        while j < n and source[j] != quote:
            j += 2 if source[j] == "\\" else 1
        return min(j + 1, n)

    def template() -> None:
        nonlocal i
        keep("`")
        i += 1
        start = i
        while i < n and source[i] != "`":
            if source[i] == "\\":
                i += 2
            elif source.startswith("${", i):
                keep(source[start:i], True)
                keep("${")
                i += 2
                program(inside_template=True)
                keep("}")
                i += 1
                start = i
            else:
                i += 1
        keep(source[start:i], True)
        keep("`")
        i += 1

    def program(inside_template: bool = False) -> None:
        nonlocal i
        depth = 0
        while i < n:
            ch = source[i]
            if source.startswith("//", i):
                i = source.find("\n", i) if "\n" in source[i:] else n
            elif source.startswith("/*", i):
                end = source.find("*/", i + 2)
                i = n if end < 0 else end + 2
            elif ch in "'\"":
                literal(quoted(ch))
            elif ch == "`":
                template()
            elif ch == "/" and (last() in _REGEX_AFTER or last() in _REGEX_WORDS):
                j, in_class = i + 1, False
                while j < n and (in_class or source[j] != "/"):
                    in_class = (in_class or source[j] == "[") and source[j] != "]"
                    j += 2 if source[j] == "\\" else 1
                j += 1
                while j < n and source[j].isalpha():
                    j += 1
                keep(source[i])
                keep(source[i + 1:j], True)
                i = j
            else:
                if ch == "}" and inside_template and depth == 0:
                    return
                depth += {"{": 1, "}": -1}.get(ch, 0)
                keep(ch)
                i += 1

    program()
    return "".join(code), "".join(blank)


def code_only(source: str) -> str:
    """JavaScript with its comments removed, so prose is not scanned as code. Read
    token by token, so a `//` or a `/*` inside a string or a regex stays."""
    return _js_scan(source)[0]


def js_declared(source: str, pattern: str, *, top_level: bool = False) -> str:
    """The declaration in JavaScript `source` that `pattern` finds the start of,
    whole and without its comments: a function to its closing brace, anything
    else to the `;` that ends it, the first at the module's top level when
    `top_level`. Found by its tokens, so how the source is laid out never decides
    where a declaration starts or ends."""
    code, blank = _js_scan(source)
    nesting = [0]
    for ch in blank:
        nesting.append(nesting[-1] + {"{": 1, "[": 1, "(": 1, "}": -1, "]": -1, ")": -1}
                       .get(ch, 0))
    found = next((m for m in re.finditer(pattern, blank)
                  if not top_level or nesting[m.start()] == 0), None)
    assert found, f"no declaration matches {pattern!r}"
    depth = 0
    is_function = re.match(r"(?:export\s+)?(?:async\s+)?function\b", blank[found.start():])
    for at in range(found.start(), len(blank)):
        ch = blank[at]
        depth += {"{": 1, "[": 1, "(": 1, "}": -1, "]": -1, ")": -1}.get(ch, 0)
        if is_function and ch == "}" and depth == 0:
            return code[found.start():at + 1]
        if not is_function and ch == ";" and depth == 0:
            return code[found.start():at + 1]
    raise AssertionError(f"the declaration {pattern!r} finds never ends")


def add_statement(
    conn: sqlite3.Connection,
    *,
    source_file: str = "t.xml",
    sha256: str = "x",
    account_id: str = "U1",
    kind: str = "activity",
    from_date: str = "2025-01-01",
    to_date: str = "2026-12-31",
    when_generated: str | None = None,
    date_opened: str | None = None,
    base_currency: str = "EUR",
    ingested_at: str = "now",
) -> None:
    """Insert the statement row that trade and snapshot rows hang off, and the
    file row they cite.

    Every column is a keyword with a default, so a test names only what it is
    actually about (a date range when it is testing period logic) and stays
    silent about the rest. Written once because the column list is the schema's, not any one
    test's.
    """
    conn.execute("INSERT OR IGNORE INTO source_files (source_file) VALUES (?)",
                 (source_file,))
    conn.execute(
        "INSERT OR IGNORE INTO statements (source_file, sha256, account_id, kind,"
        " from_date,"
        " to_date, when_generated, date_opened, base_currency, asset_filter,"
        " ingested_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ALL', ?)",
        (source_file, sha256, account_id, kind, from_date, to_date, when_generated,
         date_opened, base_currency, ingested_at),
    )


def journal_of(db, fills, *, statement=True) -> None:
    """Option fills, `(trade, account, order, at, qty, open_close, realised[,
    conid])`, in a journal with its statement."""
    if statement:
        add_statement(db)
    for tid, account, oid, at, qty, open_close, pnl, *conid in fills:
        db.execute(
            "INSERT INTO trades (broker, trade_id, ib_exec_id, transaction_id,"
            " ib_order_id, account_id, trade_date, date_time, asset_category,"
            " symbol, conid, underlying_symbol, put_call, strike, expiry,"
            " multiplier, buy_sell, open_close, quantity, trade_price, currency,"
            " fx_rate_to_base, proceeds, proceeds_base, ib_commission,"
            " ib_commission_base, fifo_pnl_realized, fifo_pnl_realized_base,"
            " raw, source_file, first_seen_at)"
            " VALUES ('ibkr',?,?,?,?,?,?,?,'OPT',?,?,'SPY','P',500,"
            "'2026-12-18',100,?,?,?,1.0,'USD',1.0,?,?,-1.0,-1.0,?,?,'{}','t.xml','now')",
            (tid, tid, tid, oid, account, at[:10], at, f"SPY {conid[0] if conid else '1'}",
             conid[0] if conid else "1", "SELL" if qty < 0 else "BUY", open_close, qty,
             -qty * 100.0, -qty * 100.0, pnl, pnl))
    db.commit()


def as_real(statement: Path, directory: Path) -> Path:
    """`statement` as a real account's, under its own name in `directory`.

    The tracked statement is the demo's own (`synthetic.DEMO_ACCOUNT`), and a
    journal holding the demo's statement is the demo, which never reaches IBKR.
    A test standing in for what IBKR answers a real journal answers this."""
    text = statement.read_text(encoding="utf-8")
    path = directory / statement.name
    path.write_text(text.replace('accountId="U0000000"', 'accountId="U1234567"'),
                    encoding="utf-8")
    return path


def two_accounts(directory: Path) -> Path:
    """The tracked statement with its FlexStatement block repeated for a second
    account, U9999999, written into `directory`.

    The second block renumbers every IBKR id so nothing dedupes across accounts,
    and keeps every CONTRACT id, so the same option held in both accounts on the
    same day is two positions.
    """
    text = DEMO_STATEMENT.read_text(encoding="utf-8")
    start = text.index("<FlexStatement ")
    end = text.index("</FlexStatement>") + len("</FlexStatement>")
    second = text[start:end].replace('accountId="U0000000"', 'accountId="U9999999"')
    for attr in ("tradeID", "transactionID", "ibOrderID"):
        second = re.sub(rf'{attr}="(\d+)"', rf'{attr}="9\1"', second)
    second = re.sub(r'ibExecID="([^"]+)"', r'ibExecID="X\1"', second)
    doc = text[:end] + "\n" + second + text[end:]
    doc = doc.replace('<FlexStatements count="1">', '<FlexStatements count="2">')
    path = directory / "activity-two-accounts.xml"
    path.write_text(doc, encoding="utf-8")
    return path


def add_run(
    conn: sqlite3.Connection,
    job: str,
    *,
    status: str,
    detail: str | None = None,
    fired_for: int | None = None,
    started_at: str | None = None,
    cause: str | None = None,
    gave_back: int | None = None,
) -> int:
    """Insert one finished run of `job`, committed, and return its id.

    Stamped by the package's clock, so a test that stops it (`clock`) moves these
    rows with it.
    """
    from optjournal import clock

    stamp = clock.stamp()
    cursor = conn.execute(
        "INSERT INTO job_runs (job, fired_for, started_at, finished_at, status,"
        " detail, cause, gave_back) VALUES (?,?,?,?,?,?,?,?)",
        (job, fired_for, started_at or stamp, stamp, status, detail, cause, gave_back),
    )
    conn.commit()
    return int(cursor.lastrowid or 0)


@pytest.fixture
def clock(monkeypatch) -> dict[str, datetime]:
    """The wall clock, stopped: `clock.now()` answers `clock["t"]`, which a test
    sets and moves. `clock.now` is the one place the package reads the time, so
    this stops all of it."""
    from optjournal import clock as wall

    now = {"t": datetime(2026, 1, 1, tzinfo=UTC)}
    monkeypatch.setattr(wall, "now", lambda: now["t"].astimezone(UTC))
    return now


@pytest.fixture
def quiet_clock(clock) -> dict[str, datetime]:
    """The wall clock stopped (`clock`) where no job's schedule is near: a
    Wednesday at 09:00 in Dublin and 04:00 in New York, two hours before the
    first daily instant and outside the US session. A scheduler started on a
    journal with no runs then runs nothing by its schedule on its first pass,
    whatever the hour the suite runs at."""
    clock["t"] = datetime(2026, 10, 14, 8, 0, tzinfo=UTC)
    return clock


@pytest.fixture(autouse=True)
def _no_leftover_log_handlers():
    """A handler a test attaches to the root logger (a `serve` adds its rotating
    file) is closed when the test ends. AUTOUSE because one left behind writes every
    later test's warnings into whatever file it named, the per-user log folder
    included."""
    before = list(logging.getLogger().handlers)
    yield
    for handler in logging.getLogger().handlers:
        if handler not in before:
            logging.getLogger().removeHandler(handler)
            handler.close()


@pytest.fixture(autouse=True)
def _no_live_server(monkeypatch):
    """The port the launcher looks for a running server on, and `serve` binds
    by default, points at a closed one. On a machine running the real journal,
    8765 answers, and a test would then see "optjournal is running" and behave
    differently, or talk to the live instance. A test about a running server
    sets its own."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed = probe.getsockname()[1]
    monkeypatch.setenv("OPTJOURNAL_PORT", str(closed))


def _is_loopback(host: object) -> bool:
    if isinstance(host, bytes):
        host = host.decode()
    if host in (None, "", "localhost"):
        return True
    try:
        return ipaddress.ip_address(str(host).split("%")[0]).is_loopback
    except ValueError:
        return False


def block_network(monkeypatch) -> list[str]:
    """Refuse every connection to anything but loopback, through `monkeypatch`,
    and return the list each attempt is added to."""
    attempts: list[str] = []
    real_getaddrinfo = socket.getaddrinfo
    real_connect = socket.socket.connect

    def refuse(host: object) -> OSError:
        attempts.append(str(host))
        return OSError(f"the test suite never uses the network: {host!r}")

    def getaddrinfo(host, *args, **kwargs):
        if not _is_loopback(host):
            raise refuse(host)
        return real_getaddrinfo(host, *args, **kwargs)

    def connect(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6) and not _is_loopback(address[0]):
            raise refuse(address[0])
        return real_connect(self, address)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", connect)
    return attempts


@pytest.fixture(autouse=True)
def _no_internet(monkeypatch):
    """The suite never reaches past this machine, and says so when a test tries.

    Patching one fetcher per test is easy to get wrong. A module holding its own
    reference to the fetcher is not reached by the patch, and its request goes
    out for real and passes while the network is up. A connection to anything
    but loopback raises OSError, the offline path every fetcher already
    handles, and the attempt fails the test at teardown.
    Subprocesses (git, uv) are not affected. A fixture wider than a test is set up
    before this one, so it blocks the network itself (`block_network`).
    """
    attempts = block_network(monkeypatch)
    yield
    assert not attempts, f"this test tried to reach the network: {sorted(set(attempts))}"


@pytest.fixture
def broken_http():
    """A local HTTP server that breaks off mid-reply, for the transport tests.

    `url("truncated")` answers 200 with a `Content-Length` of 100 and sends ten
    bytes before closing, which `http.client` reports as `IncompleteRead`.
    `url("hangup")` accepts the connection and closes it without a word, which it
    reports as `RemoteDisconnected`. Both are what a flaky link or an overloaded
    source actually does, and neither is a `URLError`, which is why `net.get`
    has to name them.

    A real socket rather than a patched `urlopen`, so the exceptions are the
    ones the standard library really raises.
    """
    import threading

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    port = listener.getsockname()[1]

    def serve() -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with conn:
                request = conn.recv(65536).decode("latin-1")
                if "/truncated" in request.split("\r\n", 1)[0]:
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json"
                                 b"\r\nContent-Length: 100\r\n\r\n{\"chart\": ")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield lambda mode: f"http://127.0.0.1:{port}/{mode}"
    listener.close()


@pytest.fixture
def https_cut_off(monkeypatch):
    """Every HTTPS GET answered 200 and then cut off mid-body, as `broken_http`'s
    truncated reply is, for a caller that refuses anything but HTTPS. Through
    `urllib`'s own opener, so every `urlopen` meets it however it was imported."""
    import email.message
    import http.client
    import io
    import urllib.request
    import urllib.response

    class CutOff(urllib.request.HTTPSHandler):
        def https_open(self, req):
            class Body(io.BytesIO):
                def read1(self, *_args):
                    raise http.client.IncompleteRead(b'{"tag_na', 100)

            reply = urllib.response.addinfourl(Body(), email.message.Message(),
                                               req.full_url, 200)
            reply.msg = "OK"
            return reply

    monkeypatch.setattr(urllib.request, "_opener", urllib.request.build_opener(CutOff))


#: IBKR's answer to a SendRequest it accepted, naming the statement to redeem.
FLEX_ACCEPTED = (b"<FlexStatementResponse><Status>Success</Status>"
                 b"<ReferenceCode>REF</ReferenceCode></FlexStatementResponse>")


def flex_error(code: str, message: str = "Please try again shortly.") -> bytes:
    """IBKR's error envelope, as either stage answers it."""
    return (f"<FlexStatementResponse><Status>Fail</Status><ErrorCode>{code}</ErrorCode>"
            f"<ErrorMessage>{message}</ErrorMessage></FlexStatementResponse>").encode()


class FakeFlex:
    """IBKR's Flex Web Service on loopback. `answer(stage, query)` is what it sends
    each request, a body or (status, body); `asked` holds (stage, query, headers)
    per request, and `slept` each pause the fetch took between two asks. A stage
    in `trickle` sends its reply a byte at a time, that many seconds apart."""

    def __init__(self) -> None:
        statement = DEMO_STATEMENT.read_bytes()
        self.answer = lambda stage, _query: (
            FLEX_ACCEPTED if stage == "SendRequest" else statement)
        self.asked: list[tuple[str, dict[str, str], dict[str, str]]] = []
        self.slept: list[float] = []
        self.trickle: dict[str, float] = {}


@pytest.fixture
def ibkr(monkeypatch):
    """A `FakeFlex` that `flex` asks instead of IBKR, through the real transport,
    with a stored token and no real pause between two asks."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qsl, urlsplit

    from optjournal import flex

    fake = FakeFlex()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            url = urlsplit(self.path)
            stage, query = url.path.rsplit("/", 1)[-1], dict(parse_qsl(url.query))
            fake.asked.append((stage, query, dict(self.headers)))
            reply = fake.answer(stage, query)
            status, body = reply if isinstance(reply, tuple) else (200, reply)
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if stage in fake.trickle:
                for byte in body:
                    time.sleep(fake.trickle[stage])
                    self.wfile.write(bytes([byte]))
            else:
                self.wfile.write(body)

        def log_message(self, *_args) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01},
                     daemon=True).start()
    monkeypatch.setattr(flex, "BASE_URL", f"http://127.0.0.1:{server.server_port}/Flex")
    monkeypatch.setattr(flex, "read_token", lambda: "tok")
    monkeypatch.setattr(flex, "sleep", fake.slept.append)
    yield fake
    server.shutdown()
    server.server_close()


@pytest.fixture
def disk_full(monkeypatch):
    """Every file written whole (`locks.write_atomic`) fills the disk half way,
    as a disk filling or a process killed mid-write does."""
    opened = os.fdopen

    class Full:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.handle.close()
            return False

        def write(self, data):
            self.handle.write(data[: len(data) // 2])
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fdopen", lambda fd, *a, **k: Full(opened(fd, *a, **k)))
