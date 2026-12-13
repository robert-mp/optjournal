"""Command line entry point, wiring only.

Data extraction lives in the domain modules and presentation in `render.py`,
so a command's human table and its `--json` come from one source.
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import re
import shlex
import sys
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Literal

from optjournal import clock, demo, ibkr, install, logs, settings, watchlist
from optjournal.archive import (
    COLLECT,
    NO_STATEMENTS,
    Holding,
    holding,
    newest_statement,
    prune_archive,
    prune_data,
    statement_files,
    statements_data,
)
from optjournal.barplan import bars_manifest, window_data
from optjournal.cards import Books
from optjournal.config import (
    CONFIRM_QUERY_ID_ENV,
    QUERY_ID_ENV,
    ROOT,
    Home,
    Refused,
    current_version,
    default_home,
    restarts_itself,
)
from optjournal.costs import broker_costs_data, build_costs
from optjournal.db import SCHEMA_VERSION, is_busy, open_journal, read, write
from optjournal.envelope import (
    DEFAULT_PORT,
    PORT_ENV,
    PORT_FLAG,
    PREPARE,
    RESTART,
    SERVE,
)
from optjournal.events import upcoming_data
from optjournal.flex import fetch
from optjournal.history import build_history
from optjournal.ingest import ingest_data, ingest_files
from optjournal.jobs import FIRST_COLLECTION, Context, Role, cause_of, job_for
from optjournal.keychain import (
    KEYRING_SERVICE,
    keyring_account,
    read_token,
    write_token,
)
from optjournal.locks import LockTimeout
from optjournal.outcome import Cause
from optjournal.render import (
    render_backfill,
    render_bars_manifest,
    render_confirms,
    render_demo,
    render_friction,
    render_history,
    render_ingest,
    render_market,
    render_orders,
    render_positions,
    render_prune,
    render_statements,
    render_summary,
    render_sync,
    render_watchlist,
)
from optjournal.runner import in_order, run_job
from optjournal.scope import FillScope
from optjournal.statement import (
    StatementSummary,
    StatementUnreadable,
    read_statement,
    summary_data,
)
from optjournal.stats import history_data
from optjournal.stored import (
    book_data,
    orders,
    orders_data,
    positions_data,
    provisional,
)
from optjournal.sync import SyncResult, fold_unread, left_unread
from optjournal.updates import UpdateFailed, fast_forward

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_CONFIG = 2
EXIT_NO_DATA = 3
#: IBKR asked us to back off. Distinct from EXIT_ERROR so a scheduled caller can
#: stay silent on throttling and only alert on a genuine failure.
EXIT_THROTTLED = 4
#: Gave up waiting for a lock OTHER than the fetch lock. Each guards work far
#: shorter than the wait, so something is wedged. Not EXIT_ERROR (a failure of
#: the work itself) and not EXIT_THROTTLED ("try later"): a wedged lock needs a
#: person, whichever command met it.
EXIT_LOCKED = 5
#: `serve` stopped so the launcher can start it again (`envelope.RESTART`).
EXIT_RESTART = RESTART

EPILOG = f"""\
examples:
  optjournal fetch 1234567                 download the configured Flex query
  optjournal fetch 1234567 --from 20250801 --to 20260731
  optjournal sync 1234567                  fetch + ingest + report what is new
  optjournal statements                    what is archived, and ingested
  optjournal ingest                        fold all archived statements into the DB
  optjournal orders                        option orders, partial fills collapsed
  optjournal positions                     current option book
  optjournal history                       closed-position P&L, round trip by round trip
  optjournal friction                      what the broker cost, whole journal
  optjournal friction --assets OPT CASH    options and conversions only
  optjournal serve --query-id 1234567      local web UI with a Sync button
  optjournal demo                          synthetic data in a scratch archive and DB
  optjournal serve --demo                  serve that synthetic data instead

`show` reads the most recently archived statement unless given a path.
exit codes: {EXIT_OK} ok, {EXIT_ERROR} error, {EXIT_CONFIG} config, {EXIT_NO_DATA} no data, \
{EXIT_THROTTLED} throttled or busy (try
later), {EXIT_LOCKED} a lock held elsewhere for too long, {EXIT_RESTART} serve stopped for a
restart.
"""


def _emit(data: Any, text: str, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2, sort_keys=True))
    else:
        print(text)


#: The empty tuple means "every category", which is why it needs a name:
#: `()` at a call site reads as "nothing".
ASSET_FILTER_ALL: tuple[str, ...] = ()


def _asset_filter(raw: str) -> tuple[str, ...]:
    """Decode a `--assets` value into the tuple `friction` scopes by.

    "ALL" is a sentinel rather than a category, so it becomes
    `ASSET_FILTER_ALL`; anything else is a comma list of IBKR category codes,
    upper-cased because the codes are (`OPT`, `STK`) and a lower-case `opt`
    would silently match nothing.

    One decoder for every command that takes the option, through `_Assets` and
    `_one_category`: a copy per command is where a fix to the parsing lands in one
    command and not the others.
    """
    return (
        ASSET_FILTER_ALL
        if raw.strip().upper() == "ALL"
        else tuple(a.strip().upper() for a in raw.split(",") if a.strip())
    )


class _Assets(argparse.Action):
    """`--assets OPT,STK` or `--assets OPT STK`, stored decoded by `_asset_filter`.

    A value that is not a category's letters is refused at the parser, because the
    list runs on to the next flag: `friction --assets OPT 2026` would otherwise take
    the year for a category, which matches nothing, and report options alone.
    """

    def __call__(self, parser, namespace, values, option_string=None):
        assets = _asset_filter(",".join(values))
        if bad := [a for a in assets if not a.isalpha()]:
            raise argparse.ArgumentError(
                self, f"{bad[0]!r} is not an asset category like OPT or STK")
        setattr(namespace, self.dest, assets)


def _one_category(text: str) -> str | None:
    """`history --assets`: one position category (`ibkr.POSITION_CATEGORIES`), or
    ALL (None), refused at the parser otherwise. A history is one category's
    episodes, or all of theirs, so a list would match nothing and read as "no
    data" (exit 3) instead of a typo, and any other category would report what
    ALL leaves out."""
    assets = _asset_filter(text)
    if len(assets) > 1:
        raise argparse.ArgumentTypeError(
            f"{text!r}: history reports one asset category at a time, or ALL")
    if assets and assets[0] not in ibkr.POSITION_CATEGORIES:
        raise argparse.ArgumentTypeError(
            f"history reports {' or '.join(ibkr.POSITION_CATEGORIES)}, one at a time, "
            f"or ALL, not {assets[0]!r}")
    return assets[0] if assets else None


def _query_id(args, home: Home) -> str | None:
    """The Flex query id in force for `home` (`settings.read`), or None once it
    has said how to set one."""
    query_id = settings.read(home, query_id=args.query_id).query_id.value
    if not query_id:
        print(_STOPS[Cause.NOT_CONFIGURED][1], file=sys.stderr)
    return query_id


class SyncReport(SyncResult):
    """What `optjournal sync --json` publishes: the sync (`sync.SyncResult`), and
    that it is one."""

    ok: Literal[True]
    kind: Literal["synced"]


class FetchSummary(StatementSummary):
    """What `optjournal fetch` reports: the statement it fetched and where it went."""

    raw_path: str
    raw_bytes: int


class ShownSummary(StatementSummary):
    """What `optjournal show` reports: the statement and the file it read."""

    source_file: str


def cmd_fetch(args) -> int:
    query_id = _query_id(args, Home(default_home().journal, args.archive))
    if not query_id:
        return EXIT_CONFIG
    result = fetch(
        query_id,
        archive_dir=args.archive,
        from_date=args.from_date,
        to_date=args.to_date,
        force=args.force,
        interactive=True,
    )
    try:
        stmt = read_statement(result.raw_path)
    except StatementUnreadable as exc:
        return _unreadable(exc)
    data: FetchSummary = {**summary_data(stmt),
                          "raw_path": str(result.raw_path), "raw_bytes": result.raw_bytes}
    header = f"{result.raw_bytes:,} bytes -> {result.raw_path}"
    _emit(data, f"{header}\n{render_summary(data)}", args.json)
    return EXIT_OK


def cmd_statements(args) -> int:
    with open_journal(args.db) if args.db.exists() else nullcontext() as conn:
        data = statements_data(args.archive, conn)
    # The daily sync adds roughly one distinct statement per trading day, so the
    # full list stops being readable within weeks.
    limit = 0 if args.all else args.limit
    _emit(data, render_statements(data, limit=limit, again=_again(args)), args.json)
    return EXIT_OK if data else EXIT_NO_DATA


def cmd_prune(args) -> int:
    """Collapse byte-identical archive duplicates. Dry run unless --apply."""
    # Pruning an archive with no journal beside it is a supported run:
    # `prune_archive` takes None and skips the provenance re-pointing.
    data = prune_data(prune_archive(args.archive, args.db if args.db.exists() else None,
                                    apply=args.apply))
    _emit(data, render_prune(data, again=_again(args)), args.json)
    return EXIT_OK


def _unreadable(exc: StatementUnreadable) -> int:
    """One line for a statement file that cannot be read, not a parser traceback."""
    print(f"Unreadable statement: {exc}", file=sys.stderr)
    return EXIT_ERROR


def cmd_show(args) -> int:
    path = args.path or newest_statement(args.archive)
    if path is None:
        return _no_statements()
    try:
        stmt = read_statement(path)
    except StatementUnreadable as exc:
        return _unreadable(exc)
    data: ShownSummary = {**summary_data(stmt), "source_file": path.name}
    _emit(data, render_summary(data), args.json)
    return EXIT_OK


def cmd_demo(args) -> int:
    data = demo.build_data(demo.build(args.out, args.db))
    _emit(data, render_demo(data), args.json)
    return EXIT_OK


def cmd_ingest(args) -> int:
    paths = args.paths or statement_files(args.archive)
    if not paths:
        return _no_statements()

    results, unreadable = ingest_files(args.db, paths, reingest=args.reingest)
    with open_journal(args.db) as conn:
        data = ingest_data(conn, args.db, results, unreadable)
    _emit(data, render_ingest(data), args.json)
    return EXIT_ERROR if unreadable else EXIT_OK


def _again(args, command: str | None = None, *, leaving: str | None = None) -> str:
    """`command`, by default the one `args` ran, as advice names it: with each
    `--db`, `--archive`, `--days`, `--month` and `--assets` it takes that this run
    gave a value other than its default, so the run advised reads the journal, the
    days and the scope this one read. All but `leaving`, which the advice sets."""
    command = command or args.cmd
    defaults = vars(build_parser().parse_args([command]))
    given: list[str] = []
    for name in ("db", "archive", "days", "month", "assets"):
        value = getattr(args, name, None)
        if name in defaults and name != leaving and value not in (None, defaults[name]):
            given += [f"--{name}", ",".join(value) if isinstance(value, tuple) else str(value)]
    return shlex.join(["optjournal", command, *given])


def _remedy(conn, args) -> str | None:
    """What an empty report of the journal on `conn` says fills it, by where its
    Activity Statements are (`holding`), as a server's start reads them for its
    first collection: nothing once it holds one, the ingest of what the run's
    archive holds into its journal, which asks IBKR nothing, else the first
    collection. A confirmation is no Activity Statement, so one changes none of
    these."""
    return {Holding.JOURNAL: None, Holding.ARCHIVED: f"Run `{_again(args, 'ingest')}`",
            Holding.NONE: COLLECT}[holding(conn, args.archive)]


def cmd_orders(args) -> int:
    with open_journal(args.db) as conn:
        data = orders_data(orders(conn, ibkr.OPT))
        pending = provisional(conn, today=clock.today(), categories=(ibkr.OPT,))
        remedy = _remedy(conn, args)
    _emit(data, render_orders(data, pending, remedy=remedy), args.json)
    return EXIT_OK if data else EXIT_NO_DATA


def cmd_positions(args) -> int:
    with open_journal(args.db) as conn:
        data, book, remedy = positions_data(conn), book_data(conn), _remedy(conn, args)
    _emit(data, render_positions(data, book, remedy=remedy), args.json)
    return EXIT_OK if data else EXIT_NO_DATA


def cmd_history(args) -> int:
    """One position category's history, or for ALL each one's, summed."""
    with open_journal(args.db) as conn:
        data = history_data(conn, [build_history(conn, asset_category=category) for category in
                                   ([args.assets] if args.assets else ibkr.POSITION_CATEGORIES)],
                            today=clock.today())
        remedy = _remedy(conn, args)
    _emit(data, render_history(data, remedy=remedy, again=_again(args, leaving="assets")),
          args.json)
    return EXIT_OK if data["closed"] or data["open"] else EXIT_NO_DATA


def _month_or_year(text: str) -> str:
    """`friction --month`: `2026-08` or `2026`, refused at the parser otherwise.

    The period is a prefix match on stored ISO dates, so anything else would
    match nothing and read as "no data" (exit 3) instead of a typo.
    """
    if re.fullmatch(r"\d{4}(-(0[1-9]|1[0-2]))?", text):
        return text
    raise argparse.ArgumentTypeError(
        f"{text!r} is not a month like 2026-08 or a year like 2026")


def cmd_friction(args) -> int:
    """What the broker cost, from the DATABASE rather than one statement.

    Every ingested fill, narrowable to a set of asset categories and a period.
    The Costs tab reads the same report through the same serializer, so a scope
    both can select reads alike, but they differ on purpose: this defaults to
    every category and takes a period, the tab opens on options
    (`scope.DEFAULT_COSTS`), takes no period and offers 0DTE.
    """
    scope = FillScope.of(args.assets)
    with open_journal(args.db) as conn:
        report = build_costs(conn, scope=scope, period=args.month)
        remedy = _remedy(conn, args)
    data = broker_costs_data(report)
    _emit(data, render_friction(data, remedy=remedy, again=_again(args)), args.json)
    return EXIT_NO_DATA if report.is_empty else EXIT_OK


def cmd_watch(args) -> int:
    """Manage and show the watchlist.

    `add`/`rm` mutate, a bare `watch` shows. Subcommand-free on purpose: three
    sibling commands for one small table would be more surface than the
    feature has, and `watch AAPL` reading as "add AAPL" is the shape a reader
    already expects from `git branch`.

    Every MEASURED figure here comes from bars this journal already stores, so this
    spends no request: the price, realised vol, its rank inside the symbol's own
    trailing year, and B-Xtrender over both daily closes and ISO weeks. A figure
    whose window is not yet full shows a dash rather than a zero, and the footnotes
    name the count each dash is waiting on -- `optjournal bars` is what fills them
    in.

    The TYPED fields go through `watchlist`, the page's own writer, so a flag not
    passed leaves the stored value alone, while `--clear-note`, `--earnings ''` and
    an alert flag given '' write NULL. On a CLI the flag's presence is what says
    which request this is. A refused value writes nothing, for any of the symbols
    named.
    """
    typed: dict[str, str | None] = {}
    if args.clear_note:
        typed["note"] = None
    elif args.note is not None:
        typed["note"] = args.note
    for column, flag in (("earnings_on", args.earnings), ("alert_above", args.alert_above),
                         ("alert_below", args.alert_below)):
        if flag is not None:
            typed[column] = flag
    adding = [watchlist.symbol(text) for text in args.add or []]
    removing = [watchlist.symbol(text) for text in args.rm or []]
    fields = watchlist.fields(typed)
    if fields and not adding:
        print("\nNothing to write to: name the symbol as well, e.g."
              f" `{_again(args)} NVDA --earnings 2026-08-27`.", file=sys.stderr)
        return EXIT_CONFIG
    # A unit only to write: a bare `watch` reads, and waits on no writer.
    with write(args.db) if adding or removing else read(args.db) as conn:
        for symbol in adding:
            watchlist.write(conn, symbol, fields)
        for symbol in removing:
            watchlist.remove(conn, symbol)
        rows = watchlist.watchlist_data(conn, Books(conn)[ibkr.OPT].campaigns)
    _emit(rows, render_watchlist(rows, watchlist.rules_data(), watch=_again(args),
                                 bars=_again(args, "bars")), args.json)
    return EXIT_OK


def cmd_market(args) -> int:
    """The economic calendar: what is coming, and what the journal already holds.

    Reading and fetching are separate flags rather than one command that always
    fetches, because they answer different questions and only one touches the
    network. `--fetch` does what the `market` job and the page's Refresh do; a bare
    `market` is what a reader runs, and it works offline.

    Defaults to `events.DEFAULT_COUNTRIES` / `DEFAULT_IMPACTS` -- USD plus the
    feed's global rows, High and Medium -- which is the slice that moves an
    options book, measured against a real week. What it prints names the slice
    from those constants (`events.default_scope`), so this and the web view
    cannot describe different filters. `--all` is there because the table holds
    every country the feed lists: the default narrows the VIEW, never the STORE.
    """
    with open_journal(args.db) as conn:
        refreshed = None
        if args.fetch:
            outcome = run_job(job_for(Role.CALENDAR), ctx=Context(
                Home(args.db, args.archive), interactive=True))
            refreshed = outcome.value
            # The days ahead get no exit code of their own: the exit code is
            # ForexFactory's week, the calendar the rest is judged by.
            if refreshed.ahead_error:
                print(f"calendar ahead failed: {refreshed.ahead_error}", file=sys.stderr)
            if outcome.cause is not None and outcome.stop is not None:
                code, says = _STOPS[outcome.cause]
                print(says.format(exc=refreshed.said), file=sys.stderr)
                return code
        data = upcoming_data(conn, now=clock.now(), days=args.days,
                             everything=args.all_events, refreshed=refreshed)
    _emit(data, render_market(data, again=_again(args)), args.json)
    return EXIT_OK


def cmd_bars(args) -> int:
    """Fetch the price bars this journal's own positions imply.

    Idempotent by construction, so running it again is cheap: bars for a closed
    session never change, and the upsert makes a repeat a no-op. `--dry-run`
    prints the derived windows without spending a request, which is the way to
    see what a run would ask for before it asks.
    """
    if args.dry_run:
        with open_journal(args.db) as conn:
            windows = [window_data(r) for r in bars_manifest(conn)]
        _emit(windows, render_bars_manifest(windows), args.json)
        return EXIT_OK if windows else EXIT_NO_DATA

    run = run_job(job_for(Role.PRICES), ctx=Context(
        Home(args.db, args.archive), interactive=True))
    outcome = run.value
    stored = outcome.payload()
    _emit(stored, render_backfill(stored), args.json)
    # Stricter than the ledger, which calls a run that wrote bars `ok`: this code
    # is for a person at a terminal, who should see that a window failed.
    if run.cause is not None:
        return _STOPS[run.cause][0]
    return EXIT_OK if outcome.written else EXIT_NO_DATA


def cmd_serve(args) -> int:
    """Run the local web UI. Blocks until interrupted."""
    from optjournal.web import BindFailed, serve

    served = default_home().demo if args.demo else default_home()
    db = args.db or served.journal
    archive_dir = args.archive or served.archive
    # ONLY THE ARGUMENT, as `ServeConfig.query_id` says: resolved here, the stored
    # id would be frozen into the server and the scheduler for the life of the
    # process, so an id saved in Settings later would never reach a sync.
    query_id = args.query_id
    # A ROTATING LOG, FOR SERVE ONLY. This is the long-lived process -- the one
    # whose reconciler logs every tick -- and macOS rotates nothing for a launchd
    # agent's stdout, so a supervised `serve` would otherwise append to one file
    # forever. A one-shot `optjournal bars` needs no such thing and should not
    # leave a file behind. Beside the journal served, so a `serve --db` in a
    # scratch folder (the test suite's) never writes into the real one's log.
    logs.configure(_level(args), Home(db, archive_dir))

    try:
        restart = serve(
            db_path=db,
            archive_dir=archive_dir,
            query_id=query_id,
            port=args.port,
            scheduler=args.scheduler,
        )
    except BindFailed as exc:
        print(f"\n{exc}", file=sys.stderr)
        return EXIT_ERROR
    if restart and restarts_itself():
        _start_again()
    return EXIT_RESTART if restart else EXIT_OK


def _start_again() -> None:
    """Replace this process with the command it was started as. Does not return.

    For a `serve` the launcher does not run (`config.restarts_itself`), so the
    page's Restart now works from a shell and under launchd too: `serve` has
    stopped its scheduler and closed its listener by now, so the new process
    binds the same port and loads the code on disk. The same process id, so
    whatever is waiting on this one, a shell, `uv run` or launchd, keeps waiting
    on the new one.

    `sys.orig_argv` and not `sys.argv`: under `python -m` the latter holds the
    module's file, and running that as a script puts the package's own folder at
    the head of the import path.

    Flushed first, because `exec` runs no exit handler and would drop whatever
    the log and the two streams still hold.
    """
    print("\nRestarting optjournal...\n")
    logging.shutdown()
    sys.stdout.flush()
    sys.stderr.flush()
    os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])  # noqa: S606


def cmd_prepare(_args) -> int:
    """Bring the journal home before the server starts. The launcher runs this.

    Reports what it could not do rather than failing on it: a journal that could
    not be moved still opens from where it is. Only a wait on another start's
    prepare that never ends stops it (EXIT_LOCKED), and the launcher starts the
    server either way.
    """
    for line in install.prepare(default_home()):
        print(line)
    return EXIT_OK


def cmd_migrate(args) -> int:
    """Bring the journal at PATH to this code's schema and print the version it
    is stamped at. `optjournal update` runs this in the code it has just pulled."""
    with open_journal(args.path):
        print(SCHEMA_VERSION)
    return EXIT_OK


def cmd_update(args) -> int:
    """Fast-forward this git clone to the latest published commit, printing what
    `updates.fast_forward` reports as it goes."""
    for line in fast_forward(ROOT, Home(args.db, default_home().archive), check=args.check):
        print(line)
    return EXIT_OK


def _prompt_token(existing: bool) -> str | None:
    """Ask for the Flex token without echoing it, or None to keep what is there.

    `getpass`, not `input`: a Flex token is a bearer credential for a brokerage
    account, and echoing it puts it in the scrollback of a terminal that may be
    shared or screen-shared. It is also why nothing here prints the value back.
    """
    import getpass

    hint = " (blank keeps the stored one)" if existing else ""
    while True:
        entered = getpass.getpass(f"IBKR Flex token{hint}: ").strip()
        if entered:
            return entered
        if existing:
            return None
        print(f"  A token is required. Generate one in {ibkr.TOKEN_PAGE}.")


def _anyone_can_answer() -> bool:
    """Whether a person can answer a prompt: stdin is a terminal, and on Windows,
    where `getpass` reads the console in place of the interpreter's own stdin, a
    console. A stdin read from NUL says it is a terminal there, NUL being a
    character device."""
    if sys.platform == "win32" and sys.__stdin__ is not None and sys.stdin is sys.__stdin__:
        import ctypes
        import msvcrt

        handle = msvcrt.get_osfhandle(sys.stdin.fileno())
        return bool(ctypes.windll.kernel32.GetConsoleMode(handle, ctypes.byref(ctypes.c_ulong())))
    return sys.stdin.isatty()


def cmd_setup(args) -> int:
    """Store the Flex token and query id, so a fresh install works after this.

    The one command a new journal needs, so a journal handed to somebody else
    is set up without a shell recipe copied out of a README.

    The token goes to the OS keyring through `keyring` rather than the `security`
    binary: same store on macOS, but it also works on Linux and Windows, and it
    cannot leave the secret in shell history the way a `-w '<token>'` argument
    does.

    Non-interactive by flag as well as interactive by prompt (`--token-stdin`,
    `--query-id`, `--no-verify`), because the first thing anyone automating an
    install needs is a way to run this without a TTY.
    """
    # A value that cannot be a token counts as none, so a blank answer cannot
    # keep it, and a keyring that cannot be read stops setup with its cause. The
    # one read: the collection below is handed what it read.
    stored_token: str | None
    try:
        stored_token = read_token()
    except Exception as exc:
        if cause_of(exc) not in (Cause.TOKEN_MISSING, Cause.TOKEN_REJECTED):
            raise
        stored_token = None
    stored = stored_token is not None
    home = default_home()
    stored_qid = settings.read(home).stored.get("query_id")
    # Whether anyone can answer a prompt, decided once for both. Without a TTY
    # setup stores what it was given and leaves the rest alone: prompting into
    # a dead stdin is how a scripted install hangs forever.
    interactive = _anyone_can_answer()

    if args.token_stdin:
        token = sys.stdin.read().strip() or None
        if not token and not stored:
            print("No token on stdin, and none stored.", file=sys.stderr)
            return EXIT_CONFIG
    else:
        token = _prompt_token(stored) if interactive else None

    query_id = args.query_id
    if not query_id and interactive:
        shown = f" [{stored_qid}]" if stored_qid else ""
        query_id = input(f"Flex Query ID{shown}: ").strip() or None
    # The query id is SAVED FIRST. A settings file that cannot be written (a
    # folder that could not be made, a read-only home) then stops the run
    # before the token is stored, rather than after, which would leave a
    # journal holding a token and no query id while this run exits as failed.
    if query_id:
        try:
            settings.update(home, query_id=query_id)
        except OSError as exc:
            print(f"Could not save the query id to {home.settings}: {exc}\n"
                  "Nothing was stored. Fix that and run `optjournal setup` again.",
                  file=sys.stderr)
            return EXIT_ERROR

    if token:
        # Through `keychain.write_token`, not `keyring` directly: the settings page
        # writes the same entry, and two callers spelling the service name for
        # themselves is how one of them ends up storing a token the other cannot
        # find. It also strips the newline a pasted token arrives with.
        write_token(token)
        settings.token_stored(home)

    effective_qid = settings.read(home, query_id=query_id).query_id.value
    have_token = bool(token or stored)
    print()
    print(f"token      {'stored in the OS keyring' if have_token else 'MISSING'}"
          f" (service {KEYRING_SERVICE}, account {keyring_account()})")
    print(f"query id   {effective_qid or 'MISSING'}")
    print(f"settings   {home.settings}")
    print(f"database   {home.journal}")
    print(f"archive    {home.archive}")

    if not have_token or not effective_qid:
        print("\nIncomplete: run `optjournal setup` again.", file=sys.stderr)
        return EXIT_CONFIG

    # VERIFIED BY USE, not by inspecting the values. A token that is the right
    # shape and a query id that is a plausible number still fail together at
    # IBKR, and finding that out on the first scheduled sync, possibly days
    # later, is the failure this avoids. It is the journal's first
    # collection, as a token saved in the page starts it, and its sync costs one
    # request against the lockout budget, which is why it can be turned off.
    if not args.verify:
        print("\nNext:  `optjournal sync`, then `optjournal serve`")
        return EXIT_OK
    print("\nCollecting from IBKR (one request)...")
    ctx = Context(home, query_id=query_id, interactive=True, token=token or stored_token)
    unread = False
    for job in in_order(job_for(role) for role in FIRST_COLLECTION):
        outcome = run_job(job, ctx=ctx)
        if job.role is Role.SYNC:
            if outcome.cause not in (None, Cause.COOLDOWN) and outcome.stop is not None:
                raise outcome.stop
            unread = outcome.value is not None and fold_unread(outcome.value["folded"])
        print(f"  {job.label}: {outcome.status}, {outcome.detail}")
    print("\nNext:  `optjournal serve`")
    # As `optjournal sync` exits for the archive its fold met.
    return EXIT_ERROR if unread else EXIT_OK


def cmd_confirms(args) -> int:
    """Fetch today's Trade Confirmations and fold them in. Same-session fills.

    The intraday counterpart to `sync`: the Activity Statement is T+1, so a fill
    made this morning reaches the journal tomorrow, where a confirm reaches it
    within minutes. Both write the same `trades` rows and `ingest.SOURCE_RANK`
    decides which wins, so running this never costs you settled figures.

    A separate command rather than a flag on `sync`, because the two are different
    queries on different cadences with different budgets.

    The `confirm` job, waiting its turn behind another run of it and behind
    another fetch, as `sync` does.
    """
    home = Home(args.db, args.archive)
    if not settings.read(home, confirm_query_id=args.query_id).confirm_query_id.value:
        print(
            f"No Trade Confirmation query ID. Create the query in {ibkr.QUERY_PAGE} (the +"
            " under Trade Confirmation Flex Query Templates), then set it in the page under "
            f"Settings, pass it as an argument, or export ${CONFIRM_QUERY_ID_ENV}.",
            file=sys.stderr,
        )
        return EXIT_CONFIG

    outcome = run_job(job_for(Role.CONFIRMS), ctx=Context(
        home, confirm_query_id=args.query_id,
        from_date=args.from_date, to_date=args.to_date, force=args.force,
        interactive=True,
    ))
    if outcome.cause is not None and outcome.stop is not None:
        raise outcome.stop
    if outcome.value is None:
        # Nothing fetched: the job's detail says what it is waiting for, a
        # statement, which the next sync lands.
        print(f"\nNothing fetched: {outcome.detail}.", file=sys.stderr)
        return EXIT_NO_DATA
    _emit(outcome.value, render_confirms(outcome.value), args.json)
    return EXIT_OK


def cmd_sync(args) -> int:
    """Fetch the latest statement, fold it in, and report only what is new.

    Built for a scheduled caller as well as a person: quiet when nothing changed,
    and throttling told apart from a real failure, because a scheduler that cannot
    tell those apart either spams or hides outages.
    """
    home = Home(args.db, args.archive)
    if not _query_id(args, home):
        return EXIT_CONFIG

    # The `sync` job, waiting its turn behind another run of it and behind another
    # fetch rather than answering busy: a person asked, and has nothing else to do.
    outcome = run_job(job_for(Role.SYNC), ctx=Context(
        home, query_id=args.query_id,
        from_date=args.from_date, to_date=args.to_date, force=args.force,
        interactive=True,
    ))
    if outcome.cause is not None and outcome.stop is not None:
        raise outcome.stop
    synced: SyncResult = outcome.value
    report: SyncReport = {"ok": True, "kind": "synced", **synced}
    _emit(report, render_sync(report), args.json)
    # As `optjournal ingest` exits for the archive it folded.
    return EXIT_ERROR if fold_unread(synced["folded"]) else EXIT_OK


def _no_statements() -> int:
    print(NO_STATEMENTS, file=sys.stderr)
    return EXIT_NO_DATA


def build_parser() -> argparse.ArgumentParser:
    # Resolved now, per parser, so `$OPTJOURNAL_HOME` set after import still
    # moves every default with the settings file.
    home = default_home()
    archive_default, db_default = home.archive, home.journal
    demo_dir, demo_db = home.demo.archive, home.demo.journal
    # Every command takes -v and -q; only the ones that emit a payload, `--json`.
    levels = argparse.ArgumentParser(add_help=False)
    verbosity = levels.add_mutually_exclusive_group()
    verbosity.add_argument(
        "-v", "--verbose", action="store_true", help="log progress to stderr"
    )
    verbosity.add_argument(
        "-q", "--quiet", action="store_true", help="suppress warnings"
    )
    common = argparse.ArgumentParser(add_help=False, parents=[levels])
    common.add_argument("--json", action="store_true", help="emit JSON")

    archive = argparse.ArgumentParser(add_help=False)
    archive.add_argument(
        "--archive", type=Path, default=archive_default, help="raw statement archive"
    )

    database = argparse.ArgumentParser(add_help=False)
    database.add_argument(
        "--db", type=Path, default=db_default, help="journal database"
    )

    # For `serve`, whose --demo picks other paths. None is "not given", so an
    # explicit path always wins. Overriding the parents above per command would
    # not do it: argparse's set_defaults mutates the shared action objects, so the
    # override would leak into every other command, leaving them archive=None.
    chosen_paths = argparse.ArgumentParser(add_help=False)
    chosen_paths.add_argument("--archive", type=Path, default=None,
                              help=f"raw statement archive (default: {archive_default})")
    chosen_paths.add_argument("--db", type=Path, default=None,
                              help=f"journal database (default: {db_default})")

    query = argparse.ArgumentParser(add_help=False)
    query.add_argument("query_id", nargs="?",
                       help=f"Flex Query ID; {settings.fallback(QUERY_ID_ENV)}")

    window = argparse.ArgumentParser(add_help=False)
    window.add_argument("--from", dest="from_date", metavar="DATE",
                        help="YYYYMMDD or YYYY-MM-DD period override")
    window.add_argument("--to", dest="to_date", metavar="DATE",
                        help="YYYYMMDD or YYYY-MM-DD period override")
    window.add_argument("--force", action="store_true",
                        help="bypass the local per-query fetch cooldown")

    ap = argparse.ArgumentParser(
        prog="optjournal",
        description="Options trading journal backed by IBKR Flex.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--version", action="version", version=f"optjournal {current_version()}")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    p = sub.add_parser("fetch", parents=[common, archive, query, window],
                       help="download and archive a Flex query")
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("statements", parents=[common, archive, database],
                       help="list archived statements and their ingest state")
    p.add_argument("--limit", type=int, default=15, metavar="N",
                   help="show only the newest N (default: 15)")
    p.add_argument("--all", action="store_true", help="show every statement")
    p.set_defaults(func=cmd_statements)

    p = sub.add_parser("prune", parents=[common, archive, database],
                       help="collapse byte-identical duplicate statements")
    p.add_argument("--apply", action="store_true",
                   help="actually delete; omit for a dry run")
    p.set_defaults(func=cmd_prune)

    p = sub.add_parser("show", parents=[common, archive],
                       help="structural summary of a statement")
    p.add_argument("path", type=Path, nargs="?", help="defaults to newest")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("friction", parents=[common, archive, database],
                       help="what the broker cost, from the journal (any scope)")
    p.add_argument("--assets", nargs="*", action=_Assets, default=ASSET_FILTER_ALL,
                   metavar="CAT", help="IBKR asset categories, as OPT,STK or OPT STK,"
                                       " or ALL (default: ALL)")
    p.add_argument("--month", metavar="YYYY-MM", type=_month_or_year,
                   help="narrow to one month or year (default: the whole journal)")
    p.set_defaults(func=cmd_friction)

    p = sub.add_parser("ingest", parents=[common, archive, database],
                       help="fold archived statements into the database")
    p.add_argument("paths", type=Path, nargs="*", help="defaults to all archived")
    p.add_argument("--reingest", action="store_true",
                   help="re-process files already ingested")
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("demo", parents=[common],
                       help="generate synthetic data in a scratch archive and DB")
    p.add_argument("--out", type=Path, default=demo_dir,
                   help=f"archive directory (default: {demo_dir})")
    p.add_argument("--db", type=Path, default=demo_db,
                   help=f"database (default: {demo_db})")
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser("orders", parents=[common, archive, database],
                       help="option orders with partial fills collapsed")
    p.set_defaults(func=cmd_orders)

    p = sub.add_parser("positions", parents=[common, archive, database],
                       help="current option book")
    p.set_defaults(func=cmd_positions)

    p = sub.add_parser("history", parents=[common, archive, database],
                       help="closed-position P&L, one row per round trip")
    p.add_argument("--assets", type=_one_category, default=ibkr.OPT, metavar="CAT",
                   help=f"{' or '.join(ibkr.POSITION_CATEGORIES)}, or ALL (default: OPT)")
    p.set_defaults(func=cmd_history)

    p = sub.add_parser("watch", parents=[common, database],
                       help="watchlist: prices, realised vol and its 1y rank, "
                            "B-Xtrender daily and weekly, your earnings dates "
                            "and your context")
    p.add_argument("add", nargs="*", metavar="SYMBOL",
                   help="symbols to add; with none, just shows the list")
    p.add_argument("--rm", nargs="+", metavar="SYMBOL", help="symbols to remove")
    # Mutually exclusive, because "set this note" and "remove the note" are two
    # requests and a command carrying both has not said which it wants. Passing
    # neither leaves an existing note alone, which is what makes a bare re-add safe.
    note = p.add_mutually_exclusive_group()
    note.add_argument("--note", help="a note to attach to the symbols named")
    note.add_argument("--clear-note", action="store_true",
                      help="remove the note from the symbols named")
    p.add_argument("--earnings", metavar="YYYY-MM-DD",
                   help="the next earnings date for the symbols named, as YOU "
                        "know it; it wins over the date the page fetches from "
                        "Nasdaq. Pass '' to remove a date")
    for side in ("above", "below"):
        p.add_argument(f"--alert-{side}", metavar="PRICE",
                       help=f"ring the page's bell when the price is {side} this level;"
                            f" pass '' to remove it")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("market", parents=[common, archive, database],
                       help="economic calendar: fetch this week, or show what is stored")
    p.add_argument("--fetch", action="store_true",
                   help="pull this week from the feed, and the days after it from "
                        "Nasdaq, and store them; without this, reads only what the "
                        "journal already holds")
    p.add_argument("--days", type=int, default=7, metavar="N",
                   help="window to show, from today (default: 7)")
    p.add_argument("--all", dest="all_events", action="store_true",
                   help="every country and impact, not just the default slice")
    p.set_defaults(func=cmd_market)

    p = sub.add_parser("bars", parents=[common, archive, database],
                       help="backfill price bars for the windows positions imply")
    p.add_argument("--dry-run", action="store_true",
                   help="print the derived windows without fetching anything")
    p.set_defaults(func=cmd_bars)

    p = sub.add_parser(PREPARE, parents=[levels],
                       help="move the journal to its home folder (the Start file runs this)")
    p.set_defaults(func=cmd_prepare)

    p = sub.add_parser("migrate", parents=[levels],
                       help="bring a journal to this code's schema and print its"
                            " version (`update` runs this)")
    p.add_argument("path", type=Path, help="the journal database")
    p.set_defaults(func=cmd_migrate)

    p = sub.add_parser("update", parents=[levels, database],
                       help="fast-forward to the latest published commit")
    p.add_argument("--check", action="store_true",
                   help="report what is new without changing anything")
    p.set_defaults(func=cmd_update)

    p = sub.add_parser("setup", parents=[levels],
                       help="store the Flex token and query id (run me first)")
    p.add_argument("--query-id", dest="query_id", default=None,
                   help="Flex Query ID to store; prompted for when omitted")
    p.add_argument("--token-stdin", action="store_true",
                   help="read the token from stdin instead of prompting, for "
                        "scripted installs")
    p.add_argument("--no-verify", dest="verify", action="store_false",
                   help="skip the first collection, whose sync spends one IBKR "
                        "request against the lockout budget")
    p.set_defaults(func=cmd_setup)

    p = sub.add_parser("sync", parents=[common, archive, database, query, window],
                       help="fetch, ingest and report new activity")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("confirms", parents=[common, archive, database, window],
                       help="fetch today's Trade Confirmations (same-session fills)")
    p.add_argument("query_id", nargs="?",
                   help="Trade Confirmation Flex Query ID; "
                        f"{settings.fallback(CONFIRM_QUERY_ID_ENV)}")
    p.set_defaults(func=cmd_confirms)

    p = sub.add_parser(SERVE, parents=[levels, chosen_paths],
                       help="local web UI (loopback only, no auth)")
    p.add_argument("--query-id", dest="query_id",
                   help=f"Flex Query ID; {settings.fallback(QUERY_ID_ENV)}, read per "
                        "request. With none, the Sync button is disabled and the "
                        "scheduled sync job fails")
    p.add_argument(PORT_FLAG, type=int, default=int(os.environ.get(PORT_ENV) or DEFAULT_PORT),
                   help=f"default: ${PORT_ENV}, else {DEFAULT_PORT}")
    p.add_argument("--demo", action="store_true",
                   help=f"serve the synthetic data from `optjournal demo`"
                        f" ({demo_db})")
    # ON by default, because `serve` IS the application: with the scheduler off
    # the journal collects nothing unless a human presses a button. Off turns
    # the schedule off and nothing else: the page can still run every job, and
    # every request still opens the journal through the migration.
    p.add_argument("--no-scheduler", dest="scheduler", action="store_false",
                   help="no jobs run on a schedule (they can still be run by hand "
                        "from the page)")
    p.set_defaults(func=cmd_serve)

    return ap


def _level(args) -> int:
    if args.verbose:
        return logging.INFO
    if args.quiet:
        return logging.ERROR
    return logging.WARNING


#: What each stop exits with, and how it reads (`jobs.cause_of`). A scheduled
#: caller stays quiet on "try later" and alerts on the rest, so everything that
#: clears by itself shares EXIT_THROTTLED, and only the reader can fix a token.
_STOPS: dict[Cause, tuple[int, str]] = {
    Cause.COOLDOWN: (EXIT_THROTTLED, "Skipped: {exc} or run `optjournal {forced}`"),
    Cause.BUSY: (EXIT_THROTTLED, "Busy: {exc}"),
    Cause.TRANSIENT: (EXIT_THROTTLED, "IBKR could not be reached or asked to wait; "
                                      "try again later: {name}: {exc}"),
    Cause.THROTTLED: (EXIT_THROTTLED, "Throttled by IBKR: {name}: {exc}"),
    Cause.REFUSED: (EXIT_ERROR, "Flex request failed: {name}: {exc}"),
    Cause.NOT_CONFIGURED: (EXIT_CONFIG, "No Flex query ID. Run `optjournal setup`, pass "
                                        f"it as an argument, or set {QUERY_ID_ENV}."),
    Cause.TOKEN_MISSING: (EXIT_CONFIG, "{exc} Run `optjournal setup` to store yours."),
    Cause.TOKEN_UNREADABLE: (EXIT_CONFIG, "{exc}"),
    Cause.TOKEN_REJECTED: (EXIT_CONFIG, "{exc}\nGenerate a new token in "
                                        f"{ibkr.TOKEN_PAGE}, then run `optjournal setup` "
                                        "to store it."),
    # Only the calendar's week stops a command on a feed: the bars job collects
    # each window's failure into its report, and exits by its code alone.
    Cause.RATE_LIMITED: (EXIT_THROTTLED, "calendar: {exc}"),
    Cause.FEED: (EXIT_ERROR, "calendar fetch failed: {exc}"),
}


def _worded(cause: Cause, exc: Exception, argv: list[str]) -> tuple[int, str]:
    """The exit code and message for `exc`, the stop `cause` is, met by the run
    of `argv`: a refusal's by its kind, every other stop's by `_STOPS`, whose
    advice to force it is that run again with `--force`."""
    if isinstance(exc, Refused):
        # Only the reader can put a refusal right, so a config exit: an error
        # would tell a scheduled caller to retry what no retry fixes. A journal a
        # newer optjournal stamped, or one from before v0.2.0, is an error: no
        # invocation of this copy serves it.
        code = EXIT_ERROR if exc.kind in ("newer", "older") else EXIT_CONFIG
        return code, f"Refused: {exc}"
    code, says = _STOPS[cause]
    if code == EXIT_THROTTLED and left_unread(exc):
        # A file the fold could not read is not a "try later": as `optjournal
        # ingest` of the archive does, the sync fails on it.
        code = EXIT_ERROR
    return code, says.format(name=type(exc).__name__, exc=exc,
                             forced=shlex.join([*argv, "--force"]))


def _stopped(exc: Exception, argv: list[str]) -> tuple[int, str] | None:
    """The exit code and message for what stopped the run of `argv`, or None for
    a bug."""
    cause = cause_of(exc)
    if cause is not None:
        return _worded(cause, exc, argv)
    if is_busy(exc):
        # Another writer holds the journal, which clears by itself.
        return _worded(Cause.BUSY, exc, argv)
    if isinstance(exc, LockTimeout):
        # Not the fetch lock's, which is busy: see EXIT_LOCKED.
        return EXIT_LOCKED, f"Gave up waiting for a lock: {exc}"
    if isinstance(exc, UpdateFailed):
        return EXIT_ERROR, str(exc)
    return None


def main(argv: list[str] | None = None) -> int:
    # UTF-8 on a pipe or a file too, as on a terminal: Windows writes its code page
    # there, which lacks characters printed here (`ibkr.TOKEN_PAGE`'s arrows, a
    # reader's own notes), while everything that reads this output reads UTF-8.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors=stream.errors)
    argv = sys.argv[1:] if argv is None else argv
    args = build_parser().parse_args(argv)
    logs.configure(_level(args))
    try:
        return args.func(args)
    except Exception as exc:
        stopped = _stopped(exc, argv)
        if stopped is None:
            raise                    # a bug: its traceback, and EXIT_ERROR
        code, message = stopped
        print(f"\n{message}", file=sys.stderr)
        return code


if __name__ == "__main__":
    sys.exit(main())
