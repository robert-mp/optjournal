"""The CLI's own argument decoding.

`cli.py` is wiring, so its logic is thin. But the thin parts sit between the
user's intent and what a command reads or stores, and a defect there is silent
by construction: argparse succeeds, the command runs, the exit code is 0, and
the report or the database is empty.

So these tests are deliberately at that boundary: the string the user types,
and the value the command receives.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import (
    BEFORE_V0_2_0,
    DEMO_STATEMENT,
    ROOT,
    add_statement,
    as_real,
    connect_migrated,
    home_of,
    unreadable,
)
from test_costs import add_cash, add_fill

from optjournal import cli, ibkr
from optjournal.archive import COLLECT
from optjournal.cli import main
from optjournal.config import (
    CONFIRM_QUERY_ID_ENV,
    FETCH_LOCK,
    HOME_ENV,
    QUERY_ID_ENV,
    SNAPSHOTS,
    Home,
    default_home,
)


@pytest.mark.parametrize(("command", "variable"), [
    ("fetch", QUERY_ID_ENV), ("sync", QUERY_ID_ENV), ("serve", QUERY_ID_ENV),
    ("confirms", CONFIRM_QUERY_ID_ENV),
])
def test_every_query_id_argument_says_what_it_falls_back_to_in_one_sentence(
        capsys, command, variable):
    """Each names its own variable and the order `settings` resolves an id in:
    the argument, then the variable, then the saved id. Spelled out here, so a
    reworded sentence has to be read against that order before it ships."""
    with pytest.raises(SystemExit):
        main([command, "--help"])
    assert (f"falls back to ${variable}, then to the one saved in Settings"
            in " ".join(capsys.readouterr().out.split()))


def test_help_lists_every_exit_code_the_command_line_exits_with(capsys):
    """Every `EXIT_` constant is listed, the launcher's restart code 75 among them."""
    with pytest.raises(SystemExit):
        main(["--help"])
    listed = capsys.readouterr().out.split("exit codes:")[1]
    codes = {name: getattr(cli, name) for name in dir(cli) if name.startswith("EXIT_")}
    assert {name for name, code in codes.items()
            if not re.search(rf"\b{code} \w", listed)} == set()


@pytest.mark.parametrize("command", [["ingest"], ["sync", "7000001"], ["confirms", "1"],
                                     ["serve"]])
def test_a_command_that_stores_takes_no_asset_filter(command, capsys):
    """Storage keeps every category, so the commands that store refuse a scope
    rather than accepting one they would ignore."""
    with pytest.raises(SystemExit) as refused:
        cli.build_parser().parse_args([*command, "--assets", "OPT"])
    assert refused.value.code == cli.EXIT_CONFIG
    assert "unrecognized arguments: --assets" in capsys.readouterr().err


def test_a_value_after_an_asset_list_is_refused_rather_than_read_as_a_category(capsys):
    """The list runs on to the next flag, so a stray value after it would be taken
    for a category that matches nothing."""
    with pytest.raises(SystemExit) as refused:
        cli.build_parser().parse_args(["friction", "--assets", "OPT", "2026"])
    assert refused.value.code == cli.EXIT_CONFIG
    assert "'2026' is not an asset category like OPT or STK" in capsys.readouterr().err


def test_history_takes_one_category_and_refuses_a_list_at_the_parser(tmp_path, capsys):
    """A list would match nothing and exit 3, as "no data". One category's
    episodes, or every category's, is what a history is, so a list is refused by
    name, the way a month that is not one is."""
    parse = cli.build_parser().parse_args
    assert parse(["history"]).assets == "OPT"
    assert parse(["history", "--assets", "stk"]).assets == "STK"
    assert parse(["history", "--assets", "All"]).assets is None
    with pytest.raises(SystemExit) as refused:
        main(["history", "--assets", "OPT,STK", "--db", str(tmp_path / "j.db")])
    assert refused.value.code == cli.EXIT_CONFIG
    assert "one asset category at a time, or ALL" in capsys.readouterr().err


@pytest.mark.parametrize(("argv", "said"), [
    (["orders"], "No option orders."), (["positions"], "No option positions."),
    (["history"], "No OPT position history."),
    (["history", "--assets", "ALL"], "No ALL position history."),
    (["friction"], "No broker costs.")])
@pytest.mark.parametrize(("archived", "remedy"), [
    ((), COLLECT), (("statement",), "Run `optjournal ingest`"), (("unreadable",), COLLECT),
    (("body-unreadable",), COLLECT), (("directory",), COLLECT),
    (("unreadable", "statement"), "Run `optjournal ingest`")],
    ids=["empty-archive", "archive-not-ingested", "archive-unreadable",
         "archive-body-unreadable", "archive-directory",
         "archive-not-ingested-after-unreadable"])
def test_an_empty_report_of_a_journal_holding_no_statement_says_what_fills_it(
        tmp_path, capsys, monkeypatch, argv, said, archived, remedy):
    """With nothing archived the remedy is the one an empty archive gives, setup,
    which runs the first collection. With statements archived that the journal
    never read, as after `optjournal fetch` or with `raw/` restored beside a lost
    journal, it is `ingest`, which folds them in and asks IBKR nothing. A file
    named as a statement that an ingest cannot read is none, even when its header
    reads: an ingest would skip it, and the report would send the reader back to
    the ingest again. A wider scope of such a journal holds nothing either. The
    archive is the one the command is pointed at. An entry that is a directory
    cannot be read either, and never stops the report."""
    monkeypatch.setenv(HOME_ENV, str(tmp_path))
    real = DEMO_STATEMENT.read_bytes()
    files = {"statement": real, "unreadable": b"<not a statement",
             "body-unreadable": real[:real.index(b">", real.index(b"<AccountInformation")) + 1]}
    if archived:
        default_home().archive.mkdir()
    for n, kind in enumerate(archived):
        entry = default_home().archive / f"activity-{n}.xml"
        entry.mkdir() if kind == "directory" else entry.write_bytes(files[kind])
    assert main(argv) == cli.EXIT_NO_DATA
    assert capsys.readouterr().out.strip() == f"{said} {remedy}."
    assert main([*argv, "--archive", str(tmp_path / "elsewhere")]) == cli.EXIT_NO_DATA
    assert capsys.readouterr().out.strip() == f"{said} {COLLECT}."


@pytest.mark.parametrize(("argv", "said"), [
    (["orders"], "No option orders."), (["positions"], "No option positions."),
    (["history"], "No OPT position history. Widen scope with "
                  "`optjournal history --db {db} --assets ALL`."),
    (["history", "--assets", "ALL"], "No ALL position history.")])
def test_an_empty_report_of_a_journal_that_holds_a_statement_is_not_told_to_collect(
        tmp_path, capsys, argv, said):
    """A journal holding a statement has been set up and synced, so a stock-only
    account, or one with no option trade yet, is told only that nothing is there."""
    db = tmp_path / "j.db"
    conn = connect_migrated(db)
    add_statement(conn)
    conn.commit()
    conn.close()
    said = said.format(db=shlex.quote(str(db)))
    assert main([*argv, "--db", str(db)]) == cli.EXIT_NO_DATA
    assert capsys.readouterr().out.strip() == said


def test_an_empty_cost_report_of_a_journal_that_holds_a_statement_says_the_scope_it_read(
        tmp_path, capsys):
    """A journal holding a statement has a base currency, so a selection that
    holds no cost still says which selection it read, in which base, and its
    zero totals, rather than only that there are no costs."""
    db = tmp_path / "j.db"
    conn = connect_migrated(db)
    add_statement(conn)
    conn.commit()
    conn.close()
    assert main(["friction", "--month", "2020-01", "--db", str(db)]) == cli.EXIT_NO_DATA
    assert [line.rstrip() for line in capsys.readouterr().out.splitlines()] == [
        "Broker cost  no trades in this selection  (everything, base EUR)",
        "           base EUR",
        "  -------  --------  ---------------",
        "  total        0.00",
        "  charged      0.00  as billed: none"]


def test_a_cost_report_of_a_journal_that_knows_no_base_names_none(tmp_path, capsys):
    """A confirmation carries fills and no base currency, so a report of a
    journal holding only one says no base rather than an empty one."""
    db = tmp_path / "j.db"
    conn = connect_migrated(db)
    add_statement(conn, source_file="t.xml", kind="confirm")
    add_fill(conn, "1")
    conn.commit()
    conn.close()
    main(["friction", "--db", str(db), "--archive", str(tmp_path / "raw")])
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "Broker cost  2026-03-01 .. 2026-03-01  (everything)"
    assert not any(re.search(r"\bbase\s*(\)|$)", line) for line in out)


def test_the_advice_under_a_report_names_the_journal_and_the_period_it_read(
        tmp_path, capsys):
    """Advice a reader runs as printed reads the journal the report read: the
    closes a watched symbol waits on are collected into that journal, and the
    refunded charges and withholdings are marked in that journal's report over the
    same period."""
    db = tmp_path / "scratch.db"
    conn = connect_migrated(db)
    add_statement(conn)
    add_cash(conn, "f1", amount=-1.30, description="OPRA NP L1 FOR AUG 2026")
    add_cash(conn, "f2", amount=1.30, description="CANCEL[OPRA NP L1] FOR AUG 2026")
    add_cash(conn, "w1", kind="Withholding Tax", symbol="KO", amount=-3.00)
    add_cash(conn, "w2", kind="Withholding Tax", symbol="KO", amount=3.00)
    conn.commit()
    conn.close()

    assert main(["watch", "ZZZZ", "--db", str(db)]) == cli.EXIT_OK
    bars = shlex.join(["optjournal", "bars", "--db", str(db)])
    assert f"  `{bars}` collects the closes." in capsys.readouterr().out.splitlines()

    assert main(["friction", "--month", "2026", "--db", str(db)]) == cli.EXIT_OK
    again = shlex.join(["optjournal", "friction", "--db", str(db), "--month", "2026"])
    out = capsys.readouterr().out.splitlines()
    for refunded in ("1 charge", "1 withholding"):
        assert (f'  not listed: {refunded} refunded in full (marked "refunded" under '
                f'`{again} --json`)') in out, out


def test_advice_keeps_the_asset_scope_the_run_read_unless_it_sets_the_scope(tmp_path,
                                                                           capsys):
    """The refunded charges are marked in the report over the same categories as
    well as the same period: without `--assets`, the advice reads a wider scope. A
    history's advice to widen its scope sets `--assets` itself, once."""
    db = tmp_path / "scratch.db"
    conn = connect_migrated(db)
    add_statement(conn)
    add_cash(conn, "f1", amount=-1.30, description="OPRA NP L1 FOR AUG 2026")
    add_cash(conn, "f2", amount=1.30, description="CANCEL[OPRA NP L1] FOR AUG 2026")
    conn.commit()
    conn.close()

    assert main(["friction", "--assets", "OPT", "CASH", "--month", "2026",
                 "--db", str(db)]) == cli.EXIT_OK
    again = shlex.join(["optjournal", "friction", "--db", str(db), "--month", "2026",
                        "--assets", "OPT,CASH"])
    assert (f'  not listed: 1 charge refunded in full (marked "refunded" under `{again} '
            f'--json`)') in capsys.readouterr().out.splitlines()

    assert main(["history", "--assets", "STK", "--db", str(db)]) == cli.EXIT_NO_DATA
    widen = shlex.join(["optjournal", "history", "--db", str(db), "--assets", "ALL"])
    assert f"No STK position history. Widen scope with `{widen}`." in capsys.readouterr().out


def test_the_watchlists_own_advice_writes_to_the_journal_it_read(tmp_path, capsys):
    """Each `optjournal watch` the watchlist advises names the journal it read, so
    run as printed it adds to that journal and not to the default one."""
    db = str(tmp_path / "j.db")
    watch = shlex.join(["optjournal", "watch", "--db", db])

    assert main(["watch", "--db", db]) == cli.EXIT_OK
    assert f"  (nothing watched -- `{watch} AAPL` adds a symbol)" in capsys.readouterr().out
    assert main(["watch", "ZZZZ", "--db", db]) == cli.EXIT_OK
    assert f"`{watch} NVDA --earnings 2026-08-27` records one" in " ".join(
        capsys.readouterr().out.split())
    assert main(["watch", "--earnings", "2026-08-27", "--db", db]) == cli.EXIT_CONFIG
    assert f"`{watch} NVDA --earnings 2026-08-27`." in capsys.readouterr().err


def test_the_command_a_watchlist_footnote_advises_is_printed_whole_to_be_pasted(
        tmp_path, capsys):
    """A footnote wraps at the report's width, but never inside a command it
    advises, which the reader copies from the line it is printed on: a journal's
    path longer than the line, or one with a space in it, stays on one line with
    the rest of its command, however long that line is."""
    db = tmp_path / "Application Support" / ("a-folder-name-longer-than-a-line-" * 2) / "j.db"
    db.parent.mkdir(parents=True)

    assert main(["watch", "ZZZZ", "--db", str(db)]) == cli.EXIT_OK
    out = capsys.readouterr().out.splitlines()
    advised = [match.group(1) for line in out
               for match in re.finditer(r"`([^`]*--earnings[^`]*)`", line)]
    assert len(advised) == 1, out
    args = cli.build_parser().parse_args(shlex.split(advised[0])[1:])
    assert (args.cmd, args.db, args.add, args.earnings) == (
        "watch", db, ["NVDA"], "2026-08-27"), advised


def test_a_history_of_a_journal_that_knows_no_base_names_none(tmp_path, capsys):
    """The cost report's rule for the history: a journal holding only a
    confirmation has fills and no base currency, so no line prints it blank."""
    db = tmp_path / "j.db"
    conn = connect_migrated(db)
    add_statement(conn, source_file="t.xml", kind="confirm")
    add_fill(conn, "1")
    conn.commit()
    conn.close()
    main(["history", "--db", str(db), "--archive", str(tmp_path / "raw")])
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "Position history (OPT)"
    assert any(re.fullmatch(r"  net P&L +\S+", line) for line in out), out
    assert not any(re.search(r"\bbase\s*\)|\(\)", line) for line in out)


def test_an_empty_report_of_a_journal_holding_only_a_confirmation_says_what_fills_it(
        tmp_path, capsys, monkeypatch):
    """A confirmation is one day of fills, not an Activity Statement (`holding`
    reads coverage), so a journal holding only one holds no statement as a
    server's start reads it for its first collection, and its empty report is
    told what brings one."""
    monkeypatch.setenv(HOME_ENV, str(tmp_path))
    conn = connect_migrated(default_home().journal)
    add_statement(conn, source_file="confirm-20261002.xml", kind="confirm")
    conn.commit()
    conn.close()
    assert main(["positions"]) == cli.EXIT_NO_DATA
    assert capsys.readouterr().out.strip() == f"No option positions. {COLLECT}."


#: A statement and its twin: the same bytes under a later name, as a hand copy or
#: a merged `raw/` leaves one (a fetch never does, `archive.store` dedupes).
_ORIGINAL, _TWIN = "activity-demo-20260227T000000Z.xml", "activity-demo-20260228T000000Z.xml"


def _twinned(tmp_path: Path) -> list[str]:
    """`--archive` and `--db` over an archive holding a statement and its twin."""
    archive = tmp_path / "raw"
    archive.mkdir()
    (archive / _TWIN).write_bytes(as_real(DEMO_STATEMENT, archive).read_bytes())
    return ["--archive", str(archive), "--db", str(tmp_path / "j.db")]


def test_an_ingest_says_a_twin_is_the_same_bytes_as_the_file_it_ingested(tmp_path, capsys):
    """A twin was never ingested under its own name, so it is not "unchanged": it
    is skipped as the same bytes as the file that was, named."""
    assert main(["ingest", *_twinned(tmp_path)]) == cli.EXIT_OK
    assert f"  {_TWIN}: same bytes as {_ORIGINAL}, skipped" in capsys.readouterr().out


def test_the_statements_report_names_the_file_a_twin_holds_the_same_bytes_as(
        tmp_path, capsys):
    """A twin has no row of its own, so it would read as not ingested for ever:
    the report says it is the same bytes as the file that was ingested."""
    argv = _twinned(tmp_path)
    main(["ingest", *argv])
    capsys.readouterr()
    assert main(["statements", *argv]) == cli.EXIT_OK
    (twin,) = [line for line in capsys.readouterr().out.splitlines() if _TWIN in line]
    assert twin.rstrip().endswith(f"same bytes as {_ORIGINAL}"), twin
    assert main(["statements", "--json", *argv]) == cli.EXIT_OK
    assert [(r["file"], r["ingested"], r["same_as"])
            for r in json.loads(capsys.readouterr().out)] == [
        (_ORIGINAL, True, None), (_TWIN, False, _ORIGINAL)]


def test_the_statements_report_names_a_twin_it_cannot_open_and_lists_it_as_not_ingested(
        tmp_path, capsys, caplog):
    """A twin whose permissions were lost in a copy or a restore cannot be read for
    its bytes, so the report cannot know it for a twin: it names it as an ingest
    names one, and lists it as the file it ingested nothing from."""
    argv = _twinned(tmp_path)
    main(["ingest", *argv])
    twin = tmp_path / "raw" / _TWIN
    unreadable(twin)
    capsys.readouterr()
    with caplog.at_level("WARNING", logger="optjournal"):
        code = main(["statements", "--json", *argv])
    assert (code, [(r["file"], r["says"]) for r in json.loads(capsys.readouterr().out)]) == (
        cli.EXIT_OK, [(_ORIGINAL, "yes"), (_TWIN, "no")])
    assert [r.getMessage() for r in caplog.records] == [
        f"{_TWIN} cannot be read: [Errno 13] Permission denied: {str(twin)!r}"]


def test_the_default_ingest_stores_trades_rather_than_filtering_them_all_out(tmp_path):
    """End to end through `main`: it drives the real command and asserts rows
    LANDED, so any argument-decoding change that quietly stores nothing fails here
    rather than at a terminal a week later.

    Asserts a positive count, not merely exit 0, because exit 0 with an empty
    database is what the defect looks like.
    """
    db = tmp_path / "cli.db"
    code = main(["ingest", "--archive", str(DEMO_STATEMENT.parent), "--db", str(db)])
    assert code == 0, "the default ingest should succeed"

    conn = connect_migrated(db)
    trades = conn.execute("SELECT COUNT(*) AS n FROM trades").fetchone()["n"]
    assert trades > 0, "the ingest stored no trades at all"
    # Categories beyond options prove nothing was narrowed. The demo statement
    # holds stock and FX too, and storing only OPT would also read as "it worked".
    categories = {
        r["asset_category"]
        for r in conn.execute("SELECT DISTINCT asset_category FROM trades")
    }
    assert len(categories) > 1, (
        f"only {categories} stored -- the default must not narrow, since a row "
        "dropped at ingest costs a re-ingest to recover"
    )


def test_the_summary_reports_ibkrs_codes(capsys):
    """`optjournal show` and `fetch` print `summary_data`, keyed by the short codes
    the payload, the database and the page all speak, so `by_asset` joins to the
    'STK' the database stores. Asserted on the JSON, which a consumer joins on.
    """
    assert main(["show", str(DEMO_STATEMENT), "--json"]) == 0
    stmt = json.loads(capsys.readouterr().out)["statements"][0]

    # The specific codes every other layer speaks. STK because the demo statement
    # holds stock; O/C because that is what the schema and the page's filters store.
    assert "STK" in stmt["by_asset"], stmt["by_asset"]
    assert {"O", "C"} & set(stmt["by_open_close"]), stmt["by_open_close"]
    assert {"BUY", "SELL"} & set(stmt["by_buy_sell"]), stmt["by_buy_sell"]


def test_the_summary_lists_the_sections_the_reader_does_not_read(tmp_path, capsys):
    """Positions, contracts and NAV are read and stored, so they are not listed as
    unmodelled; a section the reader does not read is, under a label saying the
    summary leaves it out."""
    text = DEMO_STATEMENT.read_text(encoding="utf-8")
    assert "<Transfers />" in text
    path = tmp_path / "activity-transfers.xml"
    path.write_text(text.replace("<Transfers />", '<Transfers><Transfer type="ACATS"/>'
                                 "</Transfers>"), encoding="utf-8")
    assert main(["show", str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["unmodelled_sections"] == {"Transfers": 1}
    assert main(["show", str(path)]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "  not summarised     Transfers=1"


def test_each_block_is_summarised_with_its_own_rows(tmp_path, capsys):
    """A file holding two blocks for one account, two periods say, credits each
    block with its own fills and cash, not with every row of that account."""
    text = DEMO_STATEMENT.read_text(encoding="utf-8")
    start = text.index("<FlexStatement ")
    end = text.index("</FlexStatement>") + len("</FlexStatement>")
    quiet = re.sub(r"<(Trades|CashTransactions)>.*?</\1>", r"<\1/>", text[start:end],
                   flags=re.S)
    path = tmp_path / "activity-two-periods.xml"
    path.write_text(text[:end] + "\n" + quiet + text[end:], encoding="utf-8")
    assert main(["show", str(path), "--json"]) == 0
    blocks = json.loads(capsys.readouterr().out)["statements"]
    assert [(b["trades"] > 0, b["cash_transactions"] > 0) for b in blocks] == [
        (True, True), (False, False)]


# --- friction: the journal's costs, from the database -------------------------


def test_friction_scopes_to_the_categories_asked_for(tmp_path, capsys):
    """`--assets` is a multi-select, and it must really narrow.

    Both directions, because a decoder that ignored the flag would pass a test
    that only checked the wide case: options alone must be less than options plus
    stock, and the payload must echo what it measured.
    """
    db = tmp_path / "scope.db"
    assert main(["ingest", "--archive", str(DEMO_STATEMENT.parent), "--db", str(db)]) == 0

    def friction(*assets):
        argv = ["friction", "--db", str(db), "--json"]
        if assets:
            argv += ["--assets", *assets]
        capsys.readouterr()
        assert main(argv) == 0
        return json.loads(capsys.readouterr().out)

    opt = friction("OPT")
    both = friction("OPT", "STK")
    assert opt["scope"]["categories"] == ["OPT"]
    assert both["scope"]["categories"] == ["OPT", "STK"]
    assert (opt["totals"]["attributable"]["base"]
            < both["totals"]["attributable"]["base"])
    # And an unscoped run is the widest of the three.
    everything = friction()
    assert (both["totals"]["attributable"]["base"]
            <= everything["totals"]["attributable"]["base"])
    # The other spellings of the same request: case, spacing and stray commas are
    # the reader's, and an empty value is every category, not none.
    assert friction("OPT,STK") == friction(" opt , stk ") == friction("OPT,,STK") == both
    assert friction("opt") == friction("OPT,") == opt
    assert friction("ALL") == friction("all") == friction("  All  ") == friction("") == everything


def test_friction_names_its_scope_in_the_words_the_costs_tab_prints(tmp_path, capsys):
    """One caption for both surfaces, beside the report: the selector's labels
    joined, so the terminal and the Costs tab name a selection alike."""
    db = tmp_path / "caption.db"
    assert main(["ingest", "--archive", str(DEMO_STATEMENT.parent), "--db", str(db)]) == 0
    capsys.readouterr()
    assert main(["friction", "--assets", "OPT", "CASH", "--db", str(db)]) == 0
    assert "(FX conversions + Options, base " in capsys.readouterr().out.splitlines()[0]
    assert main(["friction", "--assets", "OPT", "CASH", "--db", str(db), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["scope"]["label"] == "FX conversions + Options"


def test_friction_prints_the_estimate_as_a_range(tmp_path, capsys):
    """A terminal report that collapsed the range would be the one surface where
    the AutoFX uncertainty disappears, and the constant behind it is one IBKR
    itself hedges."""
    db = tmp_path / "range.db"
    assert main(["ingest", "--archive", str(DEMO_STATEMENT.parent), "--db", str(db)]) == 0
    capsys.readouterr()
    assert main(["friction", "--db", str(db), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["totals"]["friction"]["is_estimated"], "the fixture has no auto-conversion"
    capsys.readouterr()
    assert main(["friction", "--db", str(db)]) == 0
    text = capsys.readouterr().out
    assert "range" in text, "the human report hides the estimate's range"
    assert "ESTIMATE" in text, "the markup column is not labelled as estimated"


@pytest.mark.parametrize("command", ["statements", "show", "ingest"])
def test_an_empty_archive_says_one_sentence_naming_setup(tmp_path, capsys, command):
    """Every command that finds the archive empty says the same thing, and it
    names the way a journal starts collecting: `optjournal setup`, whose first
    collection is the sync, so a sync after it would meet the cooldown."""
    argv = [command, "--archive", str(tmp_path / "raw")]
    if command != "show":
        argv += ["--db", str(tmp_path / "j.db")]
    assert main(argv) == cli.EXIT_NO_DATA
    said = capsys.readouterr()
    assert [line for line in (said.out + said.err).splitlines() if line] == [
        "No archived statements. Run `optjournal setup`."]


def test_a_directory_named_as_a_statement_is_no_statement_to_ingest(tmp_path, capsys):
    """A directory named `activity-*.xml` is no statement to any walker of the
    archive: `optjournal ingest` exits as it does for an archive holding no
    statement file, rather than reading the directory."""
    archive = tmp_path / "raw"
    archive.mkdir()
    (archive / "activity-dir.xml").mkdir()
    code = main(["ingest", "--archive", str(archive), "--db", str(tmp_path / "j.db")])
    said = capsys.readouterr()
    assert (code, [line for line in (said.out + said.err).splitlines() if line]) == (
        cli.EXIT_NO_DATA, ["No archived statements. Run `optjournal setup`."])


def test_statements_lists_the_newest_in_text_and_every_one_in_json(tmp_path, capsys):
    """The text shows the newest `--limit` and says how many it hides; the JSON
    is every statement, since a machine reading it wants the whole set."""
    archive = tmp_path / "raw"
    archive.mkdir()
    for stamp in ("20260101T000000Z", "20260102T000000Z", "20260103T000000Z"):
        (archive / f"activity-{stamp}.xml").write_bytes(DEMO_STATEMENT.read_bytes())
    argv = ["statements", "--limit", "1", "--archive", str(archive), "--db", str(tmp_path / "j.db")]
    assert main(argv) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "3 archived statement(s)" in out
    assert "showing newest 1, 2 older hidden" in out
    assert main([*argv, "--json"]) == cli.EXIT_OK
    assert [row["file"] for row in json.loads(capsys.readouterr().out)] == [
        "activity-20260101T000000Z.xml", "activity-20260102T000000Z.xml",
        "activity-20260103T000000Z.xml"]


def test_statements_closes_the_journal_it_read(tmp_path, monkeypatch):
    """The connection it opens is held here, as any caller that kept a reference
    would hold it, so the interpreter's cleanup cannot close it on the command's
    behalf."""
    from optjournal import db as dbmod

    opened: list[sqlite3.Connection] = []
    real = dbmod.connect

    def connect(path):
        opened.append(real(path))
        return opened[-1]

    monkeypatch.setattr(dbmod, "connect", connect)
    db = tmp_path / "j.db"
    connect_migrated(db).close()
    assert main(["statements", "--db", str(db), "--archive", str(tmp_path / "raw")]) \
        == cli.EXIT_NO_DATA
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        opened[0].execute("SELECT 1")


def test_a_journal_a_newer_optjournal_stamped_is_refused_in_one_line(tmp_path):
    """The guard's refusal is one line and exit 1, not a traceback, because no
    invocation of this copy can serve that journal. `statements` refuses it as
    every command does. A subprocess, because only the real interpreter shows
    whether a traceback reaches stderr."""
    from optjournal.db import SCHEMA_VERSION

    db = tmp_path / "j.db"
    conn = connect_migrated(db)
    conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (?, 'later')",
                 (SCHEMA_VERSION + 1,))
    conn.commit()
    conn.close()
    script = (
        "import sys\n"
        "from optjournal import cli\n"
        f"sys.exit(cli.main(['statements', '--db', {str(db)!r},"
        f" '--archive', {str(tmp_path / 'raw')!r}]))\n"
    )
    run = subprocess.run([sys.executable, "-c", script], capture_output=True,
                         text=True, encoding="utf-8", check=False,
                         env={**os.environ, "OPTJOURNAL_HOME": str(tmp_path)})
    assert (run.returncode, run.stderr.strip()) == (
        cli.EXIT_ERROR,
        f"Refused: this journal is at schema version {SCHEMA_VERSION + 1}, newer than this "
        f"optjournal's {SCHEMA_VERSION}: a newer copy has opened it. Restart optjournal so "
        f"the updated code serves it, or update this copy.")


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_a_command_writes_utf8_to_a_pipe_whatever_the_code_page(tmp_path, stream):
    """A pipe gets UTF-8, as every program reading one here expects. Windows would
    write its code page there, which `PYTHONIOENCODING` stands in for, and that has
    no arrow for the Client Portal path a refusal names: on stderr the missing
    confirms query's, on stdout the ingest report's for a statement that states no
    base currency."""
    from test_statement import _without

    db, raw = str(tmp_path / "j.db"), str(tmp_path / "raw")
    no_base = _without(tmp_path, "AccountInformation", "EquitySummaryInBase")
    argv, code = {
        "stderr": (["confirms", "--db", db, "--archive", raw], cli.EXIT_CONFIG),
        "stdout": (["ingest", "--db", db, str(no_base)], cli.EXIT_ERROR),
    }[stream]
    script = f"import sys\nfrom optjournal import cli\nsys.exit(cli.main({argv!r}))\n"
    env = {key: value for key, value in os.environ.items() if key != CONFIRM_QUERY_ID_ENV}
    run = subprocess.run([sys.executable, "-c", script], capture_output=True,
                         encoding="utf-8", errors="replace", check=False, timeout=60,
                         env={**env, "OPTJOURNAL_HOME": str(tmp_path),
                              "PYTHONIOENCODING": "cp1252"})
    assert (run.returncode, ibkr.QUERY_PAGE in getattr(run, stream)) == (code, True), (
        run.stdout, run.stderr)


@pytest.mark.parametrize(("journal", "said"), BEFORE_V0_2_0)
def test_a_journal_from_before_v0_2_0_is_refused_in_one_line_and_left_as_it_was(
        journal, said, tmp_path, capsys):
    """No step this code has brings a journal from before v0.2.0 forward, so one is
    refused before anything is written to it, the snapshot a migration takes first
    included, and the refusal is an error as a newer journal's is: no invocation
    of this copy serves it. A first open that stopped before its stamp left only
    its tables to tell it by."""
    db = journal(tmp_path)
    before = db.read_bytes()
    assert main(["statements", "--db", str(db), "--archive", str(tmp_path / "raw")]) \
        == cli.EXIT_ERROR
    assert capsys.readouterr().err.strip() == f"Refused: {said}"
    assert db.read_bytes() == before, "the journal was written"
    assert not (tmp_path / SNAPSHOTS).exists(), "a snapshot was taken"


def test_migrate_brings_a_released_journal_to_this_code_and_prints_its_version(
        tmp_path, capsys):
    """What `optjournal update` runs in the code it pulled, and reads the version
    from: the one line printed."""
    import shutil

    from optjournal.db import SCHEMA_VERSION

    db = tmp_path / "journal.db"
    shutil.copyfile(Path(__file__).parent / "fixtures" / "journals" / "v0.5.4.db", db)
    assert main(["migrate", str(db)]) == cli.EXIT_OK
    assert capsys.readouterr().out == f"{SCHEMA_VERSION}\n"
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] \
        == SCHEMA_VERSION
    conn.close()


def test_friction_refuses_a_month_that_is_not_one(tmp_path, capsys):
    """`--month garbage` is a config exit, not a month with "no data"."""
    with pytest.raises(SystemExit) as refused:
        main(["friction", "--month", "garbage", "--db", str(tmp_path / "j.db")])
    assert refused.value.code == cli.EXIT_CONFIG
    assert "--month" in capsys.readouterr().err
    for period in ("2026-08", "2026"):
        assert main(["friction", "--month", period, "--db", str(tmp_path / "j.db")]) \
            == cli.EXIT_NO_DATA


def test_friction_has_data_when_its_lines_net_to_zero(tmp_path):
    """"No data" is not decided on the fee SUM. A market-data charge and the CANCEL
    row refunding it, a month holding only dividend withholding, and tax withheld
    and reclaimed in full all have lines the report counts or prints. A dividend
    nothing was withheld from is income, a line neither surface prints, so a month
    holding only that one has no data."""
    db = tmp_path / "j.db"
    conn = connect_migrated(db)
    add_statement(conn)
    rows = [
        ("1", "2026-03-01", "Other Fees", "OPRA NP L1", None, -1.29),
        ("2", "2026-03-02", "Other Fees", "CANCEL[OPRA NP L1]", None, 1.29),
        ("3", "2026-04-01", "Withholding Tax", "KO CASH DIVIDEND", "KO", -3.00),
        ("4", "2026-05-01", "Dividends", "PEP CASH DIVIDEND", "PEP", 5.00),
        ("5", "2026-06-01", "Withholding Tax", "KO CASH DIVIDEND", "KO", -3.00),
        ("6", "2026-06-02", "Withholding Tax", "KO CASH DIVIDEND", "KO", 3.00),
    ]
    for tid, day, kind, description, symbol, amount in rows:
        conn.execute(
            "INSERT INTO cash_transactions (transaction_id, account_id, date_time,"
            " type, description, symbol, amount, currency, fx_rate_to_base,"
            " amount_base, raw, source_file, first_seen_at)"
            " VALUES (?, 'U1', ?, ?, ?, ?, ?, 'EUR', 1.0, ?, '{}', 't.xml', 'now')",
            (tid, f"{day} 10:00:00", kind, description, symbol, amount, amount),
        )
    conn.commit()
    conn.close()
    for period in ("2026-03", "2026-04", "2026-06"):
        assert main(["friction", "--month", period, "--db", str(db)]) == cli.EXIT_OK
    assert main(["friction", "--month", "2026-05", "--db", str(db)]) == cli.EXIT_NO_DATA


# --- watch: the two fields the reader types -----------------------------------
#
# `optjournal watch` is the only writer of user-typed facts in the CLI, and it is
# exactly the boundary this module exists for: argparse succeeds, the command
# prints a table, the exit code is 0, and what was typed did not reach the row.
# No statement is needed for any of it, so these run wherever the suite does.


def _watch_json(capsys, *argv: str) -> list[dict]:
    """Run `optjournal watch ... --json` and hand back the rows it printed."""
    capsys.readouterr()
    assert main(["watch", *argv, "--json"]) == 0
    return json.loads(capsys.readouterr().out)


def test_watch_records_an_earnings_date_that_round_trips(tmp_path, capsys):
    """The date reaches the row, comes back verbatim, and carries a countdown.

    Verbatim because it is the one figure on this tab the reader supplied: there is
    no source to reconcile it against, so the only claim being made is "this is what
    you typed". The countdown beside it is derived on every read, so it is asserted
    as a TYPE here and pinned to a fixed clock in `test_blocks.py`, because
    asserting the number here would make this test fail on a date rather than on a
    change.
    """
    db = tmp_path / "watch.db"
    rows = _watch_json(capsys, "dell", "--earnings", "2026-08-27",
                       "--note", "watching the print", "--db", str(db))
    assert [r["symbol"] for r in rows] == ["DELL"], "lower case in, upper case stored"
    assert rows[0]["earnings_on"] == "2026-08-27"
    assert isinstance(rows[0]["earnings_in_days"], int)
    assert rows[0]["note"] == "watching the print"


def test_watch_leaves_typed_fields_alone_unless_the_flag_is_passed(tmp_path, capsys):
    """A bare re-add is not an edit, and `--clear-note` is.

    The same key-present rule as the endpoint, and here the flag's presence is what
    says which request this is. Both directions matter. A re-add that blanked a note
    would lose what nothing in this journal can re-derive, and a note must still be
    clearable, so the CLI has an explicit verb rather than overloading `--note ''`,
    which argparse and a shell disagree about often enough.
    """
    db = tmp_path / "watch.db"
    _watch_json(capsys, "DELL", "--earnings", "2026-08-27", "--note", "mine",
                "--db", str(db))

    rows = _watch_json(capsys, "DELL", "--db", str(db))
    assert (rows[0]["note"], rows[0]["earnings_on"]) == ("mine", "2026-08-27"), (
        "a bare re-add rewrote a typed field"
    )

    rows = _watch_json(capsys, "DELL", "--clear-note", "--db", str(db))
    assert rows[0]["note"] is None
    assert rows[0]["earnings_on"] == "2026-08-27", (
        "clearing the note cleared a date the command never mentioned"
    )

    # And a date can be un-recorded, since the reader is the only source of it.
    rows = _watch_json(capsys, "DELL", "--earnings", "", "--db", str(db))
    assert rows[0]["earnings_on"] is None
    assert rows[0]["earnings_in_days"] is None


def test_watch_refuses_a_malformed_earnings_date(tmp_path, capsys):
    """Refused with a reason, and nothing written.

    A format check only, through the same `clock.parse_day` the endpoint uses, so
    the two surfaces cannot disagree about what a date is. `27/08/2026` is the
    interesting case: it is a date to a human, and stored it would sort wrong, print
    beside a YYYY-MM-DD date in the same column, and count down to nothing.

    Exit 2 (config) rather than 1, because nothing failed. The invocation was
    wrong, which is what that code means.
    """
    db = tmp_path / "watch.db"
    assert main(["watch", "DELL", "--earnings", "27/08/2026", "--db", str(db)]) == 2
    assert ("27/08/2026 is not a YYYY-MM-DD date. A typed earnings date outranks the"
            " fetched one, so it is checked only for being a real day in that form.") \
        in capsys.readouterr().err

    rows = _watch_json(capsys, "--db", str(db))
    assert rows == [], "a refused command still added the symbol"


def test_watch_refuses_a_field_with_no_symbol_to_write_it_to(tmp_path, capsys):
    """`optjournal watch --earnings 2026-08-27` names nothing to record it against.

    Silently doing nothing is the failure this module's docstring describes: the
    table prints, the exit code is 0, and the date is nowhere. So it is refused with
    the shape of a working command in the message.
    """
    db = tmp_path / "watch.db"
    assert main(["watch", "--earnings", "2026-08-27", "--db", str(db)]) == 2
    assert "name the symbol" in capsys.readouterr().err


def test_watch_help_says_a_typed_earnings_date_wins_over_the_fetched_one(capsys):
    """The page fetches each symbol's next date from Nasdaq, else tastytrade
    (`watchlist.refresh_earnings`), and the typed one is the one in force
    (`earnings_date`), so that is what the flag's help says of it."""
    with pytest.raises(SystemExit):
        main(["watch", "--help"])
    assert ("wins over the date the page fetches from Nasdaq or tastytrade"
            in " ".join(capsys.readouterr().out.split()))


def test_watch_stores_a_symbol_the_way_the_page_does(tmp_path, capsys):
    """The CLI strips and checks a symbol with the endpoint's own rule,
    `watchlist.symbol`, so it stores no " NVDA" or "BRK B", rows the page's Remove
    would refuse as no symbol."""
    db = tmp_path / "watch.db"
    rows = _watch_json(capsys, " nvda ", "--db", str(db))
    assert [r["symbol"] for r in rows] == ["NVDA"]

    assert main(["watch", "brk b", "--db", str(db)]) == 2
    assert "'BRK B' is not a symbol" in capsys.readouterr().err
    assert [r["symbol"] for r in _watch_json(capsys, "--db", str(db))] == ["NVDA"]


def _open_trade(conn: sqlite3.Connection, n: int, symbol: str, under: str, day: str,
                quantity: int, open_close: str) -> None:
    """One option fill on contract `C<n>`, in its own order."""
    conn.execute(
        "INSERT INTO trades (trade_id, ib_exec_id, transaction_id, ib_order_id, account_id,"
        " trade_date, date_time, asset_category, symbol, conid, underlying_symbol,"
        " underlying_conid, put_call, strike, expiry, multiplier, buy_sell, open_close,"
        " notes, level_of_detail, quantity, trade_price, currency, fx_rate_to_base,"
        " proceeds, proceeds_base, ib_commission, ib_commission_base, taxes,"
        " fifo_pnl_realized, fifo_pnl_realized_base, mtm_pnl, raw, source_file,"
        " first_seen_at) VALUES (?, ?, ?, ?, 'U1', ?, ?, 'OPT', ?, ?, ?, ?, 'P', 100.0,"
        " '2026-09-18', 100.0, ?, ?, '', 'EXECUTION', ?, 1.0, 'USD', 1.0, ?, ?, -1.0,"
        " -1.0, 0.0, 0.0, 0.0, 0.0, '{}', 's.xml', 'now')",
        (f"T{day}{n}", f"E{day}{n}", f"X{day}{n}", f"O{day}{n}", day, f"{day} 10:00:00",
         symbol, f"C{n}", under, f"U{n}", "SELL" if quantity < 0 else "BUY", open_close,
         quantity, -100.0 * quantity, -100.0 * quantity))


def test_watch_marks_held_what_the_cards_hold_since_the_newest_statement(tmp_path, capsys):
    """The held marker and the options read the cards, as the header's carrying does:
    a put sold since the newest statement is held, and one bought back since is not,
    whatever that statement's position snapshot still says."""
    db = tmp_path / "watch.db"
    _watch_json(capsys, "CRWD", "QQQ", "TSLA", "--db", str(db))
    conn = connect_migrated(db)
    add_statement(conn, source_file="s.xml", from_date="2026-07-01", to_date="2026-08-31")
    for n, symbol, under, day, quantity, open_close in (
            (1, "TSLA  260918P00100000", "TSLA", "2026-07-24", -1, "O"),
            (3, "QQQ   260918P00100000", "QQQ", "2026-07-20", -1, "O"),
            (3, "QQQ   260918P00100000", "QQQ", "2026-08-03", 1, "C"),
            (2, "CRWD  260918P00100000", "CRWD", "2026-08-04", -1, "O")):
        _open_trade(conn, n, symbol, under, day, quantity, open_close)
    for n, symbol, under in ((1, "TSLA  260918P00100000", "TSLA"),
                             (3, "QQQ   260918P00100000", "QQQ")):
        conn.execute(
            "INSERT INTO position_snapshots (report_date, conid, account_id, symbol,"
            " asset_category, underlying_symbol, put_call, strike, expiry, multiplier,"
            " position, currency, fx_rate_to_base, raw, source_file, ingested_at)"
            " VALUES ('2026-07-31', ?, 'U1', ?, 'OPT', ?, 'P', 100.0, '2026-09-18',"
            " 100.0, -1, 'USD', 1.0, '{}', 's.xml', 'now')", (f"C{n}", symbol, under))
    conn.commit()
    conn.close()

    rows = {r["symbol"]: r for r in _watch_json(capsys, "--db", str(db))}

    assert {name: row["held"] for name, row in rows.items()} == {
        "CRWD": True, "QQQ": False, "TSLA": True}
    assert rows["CRWD"]["options"] == [{
        "symbol": "CRWD  260918P00100000", "quantity": -1, "put_call": "P",
        "strike": 100.0, "expiry": "2026-09-18"}]


def test_watch_sets_a_price_alert_the_way_the_page_does(tmp_path, capsys):
    """The levels reach the row as numbers, a pair that is crossed at every price
    is refused against the side already stored, and '' clears one side."""
    db = tmp_path / "watch.db"
    rows = _watch_json(capsys, "nvda", "--alert-above", "150", "--alert-below", "120",
                       "--db", str(db))
    assert (rows[0]["alert_above"], rows[0]["alert_below"]) == (150.0, 120.0)

    assert main(["watch", "NVDA", "--alert-above", "100", "--db", str(db)]) == 2
    assert "crossed at every price" in capsys.readouterr().err
    assert main(["watch", "NVDA", "--alert-below", "abc", "--db", str(db)]) == 2
    assert "is not a price" in capsys.readouterr().err

    rows = _watch_json(capsys, "NVDA", "--alert-above", "", "--db", str(db))
    assert (rows[0]["alert_above"], rows[0]["alert_below"]) == (None, 120.0)


def test_watch_refuses_to_remove_what_is_not_a_symbol(tmp_path, capsys):
    """Deleting nothing and exiting 0 would read a typo as a removal."""
    db = tmp_path / "watch.db"
    _watch_json(capsys, "BRK.B", "--db", str(db))
    assert main(["watch", "--rm", "brk b", "--db", str(db)]) == 2
    assert "'BRK B' is not a symbol" in capsys.readouterr().err
    assert [r["symbol"] for r in _watch_json(capsys, "--db", str(db))] == ["BRK.B"]


def test_watch_refuses_setting_and_clearing_a_note_at_once(tmp_path):
    """Two requests in one command, so argparse refuses it at the parser.

    SystemExit rather than a return code: a mutually exclusive group is argparse's
    own answer, and it prints the usage line naming both flags.
    """
    db = tmp_path / "watch.db"
    with pytest.raises(SystemExit):
        main(["watch", "DELL", "--note", "x", "--clear-note", "--db", str(db)])


def _fake_keyring(monkeypatch, read=lambda service, account: None) -> list[str]:
    """Reads answered by `read`, by default no token stored, and writes captured:
    the suite never touches the real one."""
    import keyring

    wrote: list[str] = []
    monkeypatch.setattr(keyring, "get_password", read)
    monkeypatch.setattr(keyring, "set_password",
                        lambda service, account, token: wrote.append(token))
    return wrote


def _setup(monkeypatch, home, stdin: str = "123456789012345\n") -> int:
    import io

    monkeypatch.setenv("OPTJOURNAL_HOME", str(home))
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    return main(["setup", "--query-id", "7000001", "--token-stdin", "--no-verify"])


def test_setup_on_a_fresh_machine_stores_the_token_and_the_query_id(
    tmp_path, monkeypatch,
):
    """The README's first terminal step, on a machine whose journal folder does not exist
    yet. Both halves must land."""
    from optjournal import settings

    wrote = _fake_keyring(monkeypatch)
    home = tmp_path / "Application Support" / "optjournal"
    assert _setup(monkeypatch, home) == 0
    assert wrote == ["123456789012345"]
    assert settings.read(Home.at(home)).query_id.value == "7000001"


def test_a_token_setup_stores_stops_the_header_asking_for_one(tmp_path, monkeypatch, clock):
    """A token `setup` stores answers the header that asked for one over a run
    refused before it, as one saved in the page does, though `--no-verify` runs
    nothing that tries it."""
    from datetime import UTC, datetime, timedelta

    from conftest import add_run

    from optjournal import settings
    from optjournal.outcome import Cause
    from optjournal.state import ServeConfig, pulse_state

    home = Home.at(tmp_path / "home")
    clock["t"] = datetime(2026, 10, 21, 18, tzinfo=UTC)
    with connect_migrated(home.journal) as conn:
        add_statement(conn)
        add_run(conn, "sync", status="failed", detail="IBKR says the token is expired",
                cause=Cause.TOKEN_REJECTED)
    settings.update(home, query_id="7000001")

    def header() -> str:
        return pulse_state(ServeConfig(home, query_id=None))["collection"]["state"]

    asked = header()
    clock["t"] += timedelta(minutes=1)
    _fake_keyring(monkeypatch)
    assert _setup(monkeypatch, home.root) == 0
    assert (asked, header()) == ("attention", "off")


def test_setup_stores_no_token_when_the_query_id_cannot_be_saved(
    tmp_path, monkeypatch, capsys,
):
    """A settings write that fails must not leave the token stored and the
    query id lost, which is a half-configured journal that says it is set up.
    The query id is saved first, so a failure there stores nothing."""
    wrote = _fake_keyring(monkeypatch)
    blocker = tmp_path / "a-file"
    blocker.write_text("", encoding="utf-8")
    assert _setup(monkeypatch, blocker / "optjournal") == 1
    assert wrote == [], "the token was stored although the query id was not"
    assert "Nothing was stored" in capsys.readouterr().err


def _verified_setup(tmp_path, monkeypatch, ibkr, reads: list[str]) -> int:
    """`setup` with a stored token and `--verify`, IBKR answering with a real
    account's statement and the keychain counting its reads in `reads`. The
    prices and the calendar, which ask public feeds, find nothing."""
    import dataclasses
    import io

    from conftest import FLEX_ACCEPTED

    from optjournal import flex, jobs, keychain

    monkeypatch.setattr(jobs, "JOBS", tuple(
        job if job.role is jobs.Role.SYNC
        else dataclasses.replace(job, run=lambda _ctx: jobs.Outcome("nothing", "no feed"))
        for job in jobs.JOBS))

    reply = as_real(DEMO_STATEMENT, tmp_path).read_bytes()
    ibkr.answer = lambda stage, _q: FLEX_ACCEPTED if stage == "SendRequest" else reply
    _fake_keyring(monkeypatch, read=lambda _s, account: (
        reads.append(account), "123456789012345")[1])
    # The keychain itself, not the fixture's stand-in, so its reads are counted.
    monkeypatch.setattr(flex, "read_token", keychain.read_token)
    monkeypatch.setenv("OPTJOURNAL_HOME", str(tmp_path / "home"))
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    return main(["setup", "--query-id", "7000001"])


def test_setup_verifies_by_running_the_first_collection(tmp_path, monkeypatch, capsys,
                                                        ibkr):
    """`setup` verifies as the page's save of a token does: by the journal's first
    collection, the statement sync under its lock and in the ledger, then the
    prices and the calendar, so what it fetched is ingested and nothing is left
    for `optjournal ingest`."""
    from optjournal.stored import coverage

    assert _verified_setup(tmp_path, monkeypatch, ibkr, []) == cli.EXIT_OK
    conn = connect_migrated(tmp_path / "home" / "journal.db")
    assert [r[0] for r in conn.execute("SELECT job FROM job_runs ORDER BY id")] == [
        "sync", "bars_daily", "market"]
    assert coverage(conn).last is not None, "the statement was fetched but not ingested"
    assert "optjournal ingest" not in capsys.readouterr().out


@pytest.mark.parametrize("fetch", ["lands", "unreachable"])
def test_setup_fails_when_its_first_collection_could_not_read_an_archived_file(
        tmp_path, monkeypatch, capsys, ibkr, fetch):
    """Setup's first collection folds the archive in as `optjournal sync` does,
    so it exits as that sync does when the fold could not read a file, whether its
    fetch then lands or IBKR cannot be reached."""
    from optjournal import flex, sync

    raw = tmp_path / "home" / "raw"
    raw.mkdir(parents=True)
    (raw / "activity-zz-broken.xml").write_text("not a statement", encoding="utf-8")
    if fetch == "unreachable":
        def unreachable(*_a, **_k):
            raise flex.FlexUnreachable("IBKR could not be reached")

        monkeypatch.setattr(sync, "fetch", unreachable)
    code = _verified_setup(tmp_path, monkeypatch, ibkr, [])
    assert code == cli.EXIT_ERROR, capsys.readouterr()


def test_setup_reads_the_token_once_and_its_collection_uses_it(tmp_path, monkeypatch,
                                                               ibkr):
    """One keychain read, which on macOS can be one "Allow" prompt: setup reads
    the token to know whether one is stored and hands that token to the run it
    starts, so it is checked whatever the cooldown says and never read again."""
    reads: list[str] = []
    assert _verified_setup(tmp_path, monkeypatch, ibkr, reads) == cli.EXIT_OK
    assert len(reads) == 1, reads


def test_setup_run_again_inside_the_cooldown_says_so_and_succeeds(tmp_path, monkeypatch,
                                                                  capsys, ibkr):
    """A second `setup` soon after the first meets the cooldown its fetch set: the
    sync fetches nothing and folds nothing, which is no failure of the setup."""
    assert _verified_setup(tmp_path, monkeypatch, ibkr, []) == cli.EXIT_OK
    capsys.readouterr()
    assert _verified_setup(tmp_path, monkeypatch, ibkr, []) == cli.EXIT_OK
    said = [line.strip() for line in capsys.readouterr().out.splitlines()
            if line.strip().startswith("statement sync:")]
    assert len(said) == 1 and "retry in" in said[0], said


def _setup_against(release, monkeypatch, home) -> list[int]:
    """`_setup` on a thread, given 5s: its exit code, or none while it still
    waits on the keychain. Then `release` answers every keyring call it made."""
    import threading

    from test_keychain import _drain

    codes: list[int] = []
    setup = threading.Thread(target=lambda: codes.append(_setup(monkeypatch, home)))
    setup.start()
    setup.join(5)
    answered = list(codes)
    release.set()
    setup.join(10)
    _drain(release)
    return answered


def test_setup_stops_at_the_deadline_against_a_keychain_that_never_answers(
    tmp_path, monkeypatch, capsys,
):
    """Setup reads the stored token through keychain's bounded reader, so a
    keychain waiting on an unlock nobody answers stops it at the read's deadline,
    as it stops every reader, with the reason, and nothing is stored."""
    import threading

    from optjournal import keychain

    release = threading.Event()
    wrote = _fake_keyring(monkeypatch, lambda service, account: release.wait(30) and None)
    monkeypatch.setattr(keychain, "KEYRING_TIMEOUT_S", 0.1)
    assert _setup_against(release, monkeypatch, tmp_path) == [cli.EXIT_CONFIG], (
        "setup is still waiting on the keychain")
    assert "did not answer within 0.1s" in capsys.readouterr().err
    assert wrote == [], "a token was stored past a keyring nobody could read"


def test_setup_stops_at_the_deadline_against_a_keychain_that_never_takes_the_token(
    tmp_path, monkeypatch, capsys,
):
    """A keychain waiting on an unlock never takes the token, so setup's write
    stops at the deadline a job's read waits, and setup says nothing was stored."""
    import threading

    import keyring

    from optjournal import keychain

    release = threading.Event()
    _fake_keyring(monkeypatch)
    monkeypatch.setattr(keyring, "set_password",
                        lambda service, account, token: release.wait(30))
    monkeypatch.setattr(keychain, "KEYRING_TIMEOUT_S", 0.1)
    assert _setup_against(release, monkeypatch, tmp_path) == [cli.EXIT_CONFIG], (
        "setup is still waiting on the keychain")
    err = capsys.readouterr().err
    assert "did not answer within 0.1s" in err and "Nothing was stored" in err, err


def test_setup_stops_at_a_keyring_with_no_backend_before_storing_anything(
    tmp_path, monkeypatch, capsys,
):
    """A keyring with no backend to reach is unreadable to setup, as to every
    reader: it stops with the reason before it stores anything, rather than read
    it as holding no token and go on to a write that keyring cannot take."""
    import keyring
    from keyring.backends import fail

    from optjournal import settings

    backend = fail.Keyring()
    monkeypatch.setattr(keyring, "get_password", backend.get_password)
    monkeypatch.setattr(keyring, "set_password", backend.set_password)
    assert _setup(monkeypatch, tmp_path) == cli.EXIT_CONFIG
    err = capsys.readouterr().err
    assert "could not be reached" in err and "Refused" not in err, err
    assert settings.read(Home.at(tmp_path)).stored.get("query_id") is None


def test_setup_does_not_count_a_stored_value_that_cannot_be_a_token(
    tmp_path, monkeypatch, capsys,
):
    """A stored value no request can carry (`token_problem`) is no token to setup,
    as to every reader, so with none on stdin setup stops and says none is stored:
    calling it stored would leave the next sync to stop on it."""
    wrote = _fake_keyring(monkeypatch, lambda service, account: "123456 789012")
    code = _setup(monkeypatch, tmp_path, stdin="")
    err = capsys.readouterr().err
    assert (code, wrote) == (cli.EXIT_CONFIG, []), err
    assert "No token on stdin, and none stored." in err


@pytest.mark.parametrize("tty", [True, False], ids=["a-terminal", "nobody"])
def test_setup_asks_both_questions_or_neither_by_whether_anyone_can_answer(
    tmp_path, monkeypatch, capsys, tty,
):
    """Whether anyone can answer a prompt is decided once, from the terminal. On
    one, setup asks for the token and the query id; with none it asks nothing,
    since a stdin that never answers would hold it for good, stores what it was
    given and says what is missing."""
    import getpass
    import io

    class Stdin(io.StringIO):
        def isatty(self) -> bool:
            return tty

    answers = {"IBKR Flex token: ": "123456789012345", "Flex Query ID: ": "7000001"}
    asked: list[str] = []

    def answer(prompt: str = "") -> str:
        asked.append(prompt)
        return answers[prompt]

    wrote = _fake_keyring(monkeypatch)
    monkeypatch.setattr(getpass, "getpass", answer)
    monkeypatch.setattr("builtins.input", answer)
    monkeypatch.setenv("OPTJOURNAL_HOME", str(tmp_path))
    monkeypatch.setattr("sys.stdin", Stdin())
    code = main(["setup", "--no-verify"])
    err = capsys.readouterr().err
    assert (code, asked, wrote) == ((cli.EXIT_OK, list(answers), ["123456789012345"]) if tty
                                    else (cli.EXIT_CONFIG, [], [])), err
    assert ("Incomplete" in err) is not tty, err


# --- an unreadable file in the archive ----------------------------------------


@pytest.mark.parametrize("damaged", [
    pytest.param(lambda real: b"<html><body>Scheduled maintenance</body></html>",
                 id="a web page"),
    pytest.param(lambda real: real.replace(b"'utf-8'", b"'utf-9'", 1),
                 id="an encoding no codec reads"),
    pytest.param(lambda real: real.replace(b"'utf-8'", b"'shift_jis'", 1),
                 id="a multi-byte encoding"),
])
def test_an_unreadable_archive_file_is_skipped_and_the_rest_still_ingest(
    tmp_path, capsys, damaged,
):
    """One bad file is named and skipped, every later statement lands, and the exit
    code still says something went wrong. It sorts FIRST here, so an ingest that
    halted at it would store nothing at all. A statement whose declaration names
    an encoding the parser cannot load is as unreadable as any malformed XML.
    """
    archive = tmp_path / "raw"
    archive.mkdir()
    real = DEMO_STATEMENT.read_bytes()
    (archive / "activity-20200101T000000Z.xml").write_bytes(damaged(real))
    (archive / DEMO_STATEMENT.name).write_bytes(real)
    db = tmp_path / "cli.db"

    code = main(["ingest", "--archive", str(archive), "--db", str(db)])

    out = capsys.readouterr()
    assert code != 0, "a skipped file must not read as a clean run"
    assert "activity-20200101T000000Z.xml" in out.out
    assert "Traceback" not in out.err
    conn = connect_migrated(db)
    names = [r[0] for r in conn.execute("SELECT source_file FROM statements")]
    assert names == [DEMO_STATEMENT.name]
    assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] > 0


def test_ingest_reports_an_unreadable_file_in_its_json(tmp_path, capsys):
    bad = tmp_path / "activity-bad.xml"
    bad.write_bytes(b"<FlexQueryResponse")
    code = main(["ingest", str(bad), "--db", str(tmp_path / "cli.db"), "--json"])
    data = json.loads(capsys.readouterr().out)
    assert code != 0
    assert [u["file"] for u in data["unreadable"]] == ["activity-bad.xml"]


def test_a_malformed_statement_is_one_line_not_a_traceback(tmp_path, capsys):
    bad = tmp_path / "activity-bad.xml"
    bad.write_bytes(b"<FlexQueryResponse")
    code = main(["show", str(bad)])
    err = capsys.readouterr().err.strip()
    assert code != 0
    assert "activity-bad.xml" in err
    assert len(err.splitlines()) == 1, err
    assert "request" not in err, "a local file is not a failed Flex request"


@pytest.mark.parametrize("declared", [b"'utf-9'", b"'shift_jis'"])
def test_a_statement_declaring_an_encoding_the_parser_cannot_load_is_named_not_raised(
        tmp_path, capsys, declared):
    """IBKR declares UTF-8. A file declaring an encoding no codec reads, or a
    multi-byte one the parser does not, is as unreadable as any malformed XML:
    `show` reads the newest statement past it, and shows it alone as one line
    naming it."""
    archive = tmp_path / "raw"
    archive.mkdir()
    real = DEMO_STATEMENT.read_bytes()
    bad = archive / "activity-20990101T000000Z.xml"
    bad.write_bytes(real.replace(b"'utf-8'", declared, 1))
    (archive / DEMO_STATEMENT.name).write_bytes(real)

    assert main(["show", "--archive", str(archive), "--json"]) == cli.EXIT_OK
    assert json.loads(capsys.readouterr().out)["source_file"] == DEMO_STATEMENT.name
    assert main(["show", str(bad)]) == cli.EXIT_ERROR
    err = capsys.readouterr().err
    assert err.startswith(f"Unreadable statement: {bad.name} is not readable XML: "), err
    assert len(err.splitlines()) == 1, err


@pytest.mark.parametrize("locked, reason", [
    (True, "[Errno 13] Permission denied"), (False, "[Errno 2] No such file or directory")])
def test_a_statement_show_cannot_open_is_one_line_naming_it(tmp_path, capsys, locked, reason):
    """A file the process cannot open, or that is not there, is refused as a broken
    one is: one line, in the sentence `ingest` prints for it, and an error exit."""
    path = tmp_path / "activity-locked.xml"
    if locked:
        path.write_bytes(DEMO_STATEMENT.read_bytes())
        unreadable(path)
    code = main(["show", str(path)])
    said = capsys.readouterr()
    assert (code, said.out, said.err) == (
        cli.EXIT_ERROR, "",
        f"Unreadable statement: {path.name} cannot be read: {reason}: {str(path)!r}\n")


def test_a_fetched_statement_the_reader_refuses_is_neither_archived_nor_read(
    tmp_path, capsys, monkeypatch,
):
    """The reader refuses the reply before it is archived, and the message names
    the value it could not read."""
    from optjournal import flex

    body = (b'<FlexQueryResponse type="AF"><FlexStatements count="1">'
            b'<FlexStatement accountId="U1" fromDate="20260105" toDate="20260109">'
            b'<AccountInformation accountId="U1" currency="EUR"/>'
            b'<Trades><Trade currency="EUR" tradePrice="1.2.3"/></Trades>'
            b'</FlexStatement></FlexStatements></FlexQueryResponse>')
    monkeypatch.setattr(flex, "read_token", lambda: "a-token")
    monkeypatch.setattr(flex, "_download", lambda *_a: body)
    code = main(["fetch", "7000001", "--archive", str(tmp_path / "raw")])
    err = capsys.readouterr().err.strip()
    assert code == cli.EXIT_ERROR, err
    assert err == ("Flex request failed: StatementUnreadable: IBKR's reply to query "
                   "7000001 could not be parsed: tradePrice='1.2.3' is not a number"), err
    assert not list((tmp_path / "raw").glob("*.xml"))


@pytest.mark.parametrize("damage, said", [
    pytest.param(unreadable, "cannot be read: [Errno 13] Permission denied",
                 id="unreadable"),
    pytest.param(lambda p: p.write_bytes(b"<FlexQueryResponse"), "is not readable XML",
                 id="unparsable"),
])
def test_a_fetch_that_cannot_reread_its_archive_names_the_file_not_the_request(
    tmp_path, capsys, monkeypatch, damage, said,
):
    """`fetch` re-reads the file it archived for its summary. That read is local,
    so a file it cannot open or parse gets `show`'s one unreadable-statement line
    and an error exit, never "Flex request failed": the request was answered."""
    from optjournal.flex import FetchResult
    from optjournal.synthetic import build_demo_statement

    def fetch(query_id, *, archive_dir, **_kw):
        archive_dir.mkdir(parents=True, exist_ok=True)
        path = archive_dir / "activity-x.xml"
        path.write_text(build_demo_statement(), encoding="utf-8")
        damage(path)
        return FetchResult(raw_path=path, raw_bytes=path.stat().st_size)

    monkeypatch.setattr(cli, "fetch", fetch)
    code = main(["fetch", "7000001", "--archive", str(tmp_path / "raw")])
    out = capsys.readouterr()
    line = out.err.strip()
    assert (code, out.out) == (cli.EXIT_ERROR, "")
    assert len(line.splitlines()) == 1, line
    assert line.startswith("Unreadable statement: activity-x.xml"), line
    assert said in line, line
    assert "request" not in line, "a local file is not a failed Flex request"


@pytest.mark.parametrize("command", ["show", "ingest"])
def test_a_statement_with_a_malformed_number_is_one_line_not_a_traceback(
    tmp_path, capsys, command,
):
    """Well-formed XML whose one number is not a number is refused in one line
    naming the file, never a traceback."""
    text = DEMO_STATEMENT.read_text(encoding="utf-8")
    assert 'quantity="' in text
    bad = tmp_path / "activity-badnumber.xml"
    bad.write_text(re.sub(r'quantity="[^"]*"', 'quantity="abc"', text, count=1),
                   encoding="utf-8")
    args = [command, str(bad)] + (["--db", str(tmp_path / "j.db")]
                                  if command == "ingest" else [])
    code = main(args)
    out = capsys.readouterr()
    assert code != 0
    assert "Traceback" not in out.err
    assert "activity-badnumber.xml" in out.out + out.err


def test_fetch_finds_the_query_id_where_sync_does(tmp_path, monkeypatch, capsys):
    """The help calls `optjournal fetch` "download the configured Flex query", so
    it reads the id from the environment or Settings as `sync` does."""
    from optjournal import settings
    from optjournal.flex import FetchResult
    from optjournal.synthetic import build_demo_statement

    asked: list[str] = []

    def fetch(query_id, *, archive_dir, **_kw):
        asked.append(query_id)
        archive_dir.mkdir(parents=True, exist_ok=True)
        path = archive_dir / "activity-x.xml"
        path.write_text(build_demo_statement(), encoding="utf-8")
        return FetchResult(raw_path=path, raw_bytes=path.stat().st_size)

    monkeypatch.setattr(cli, "fetch", fetch)
    monkeypatch.setenv(HOME_ENV, str(tmp_path))
    monkeypatch.delenv(QUERY_ID_ENV, raising=False)
    argv = ["fetch", "--archive", str(tmp_path / "raw")]
    assert main(argv) == cli.EXIT_CONFIG
    assert "No Flex query ID" in capsys.readouterr().err and asked == []

    settings.update(Home.at(tmp_path), query_id="7000001")
    assert main(argv) == cli.EXIT_OK
    monkeypatch.setenv(QUERY_ID_ENV, "1600000")
    assert main(argv) == cli.EXIT_OK
    assert main([*argv[:1], "1700000", *argv[1:]]) == cli.EXIT_OK
    assert asked == ["7000001", "1600000", "1700000"], "not settings.read's precedence"


def test_sync_behind_another_fetch_is_busy_not_a_traceback(tmp_path, capsys, monkeypatch):
    """`optjournal sync` waits out a whole fetch for the lock (it has nothing else
    to do), and if another fetch holds it even longer, says busy, exits as
    throttled, and records it for the scheduler."""
    from optjournal.flex import FetchLockTimeout

    seen: dict = {}

    def held(**kwargs):
        seen.update(kwargs)
        raise FetchLockTimeout()

    from optjournal import jobs

    monkeypatch.setattr(jobs, "sync_journal", held)
    db = tmp_path / "j.db"

    code = main(["sync", "7000001", "--db", str(db), "--archive", str(tmp_path / "raw")])

    err = capsys.readouterr().err
    assert code == cli.EXIT_THROTTLED
    assert "Traceback" not in err and "Busy" in err, err
    assert seen["interactive"] is True
    row = connect_migrated(db).execute(
        "SELECT status, cause FROM job_runs WHERE job = 'sync' ORDER BY id DESC"
    ).fetchone()
    assert (row["status"], row["cause"]) == ("nothing", "busy")


def test_sync_waits_for_the_real_fetch_lock_as_long_as_it_is_told(
    tmp_path, capsys, monkeypatch,
):
    """The whole path behind the test above, with a real holder: the CLI's own wait,
    cut short here, then busy and throttled. Nothing past the lock may run, so the
    keyring and IBKR are refused outright."""
    import time

    from optjournal import flex, locks

    def refused(*_a, **_k):
        raise AssertionError("got past the fetch lock: keyring/IBKR must not be reached")

    monkeypatch.setattr(flex, "read_token", refused)
    monkeypatch.setattr(flex, "_download", refused)
    monkeypatch.setattr(flex, "FETCH_LOCK_TIMEOUT_S", 0.2)
    archive = tmp_path / "raw"
    started = time.monotonic()
    with locks.locked(archive / FETCH_LOCK):
        code = main(["sync", "7000001", "--db", str(tmp_path / "j.db"),
                     "--archive", str(archive)])
    assert code == cli.EXIT_THROTTLED
    assert "Busy" in capsys.readouterr().err
    assert time.monotonic() - started < 5, "the wait it was told was not the one used"


def _runs(db: Path) -> list[tuple[str, str]]:
    return [(r["job"], r["status"]) for r in connect_migrated(db).execute(
        "SELECT job, status FROM job_runs ORDER BY id")]


@pytest.mark.parametrize("argv", [["bars"], ["market", "--fetch"]])
def test_a_job_run_by_hand_while_the_scheduler_runs_it_is_busy_and_does_nothing(
    tmp_path, capsys, monkeypatch, argv,
):
    """`optjournal bars` and `market --fetch` are the `bars_daily` and `market`
    jobs, so a scheduled run holding the job's lock makes them answer busy rather
    than fetch every window a second time beside it."""
    from optjournal import jobs, locks

    def fetched(*_a, **_k):
        raise AssertionError("ran the job's work while another run held its lock")

    monkeypatch.setattr(jobs, "backfill_bars", fetched)
    monkeypatch.setattr(jobs, "refresh_calendar", fetched)
    archive, db = tmp_path / "raw", tmp_path / "j.db"
    name = "bars_daily" if argv[0] == "bars" else "market"
    with locks.locked(Home(db, archive).job_lock(name), timeout_s=0):
        code = main([*argv, "--db", str(db), "--archive", str(archive)])
    err = capsys.readouterr().err
    assert code == cli.EXIT_THROTTLED, err
    assert f"{name} is already running" in err
    assert _runs(db) == []


def test_a_partial_bars_run_by_hand_reads_as_the_scheduled_job_does(
    tmp_path, capsys, monkeypatch,
):
    """One window failing among many that landed is `ok` in the ledger, whoever
    ran it, because five `failed` runs back the scheduled job off. The exit code
    stays a person's, and says a window failed."""
    from optjournal import jobs
    from optjournal.barplan import BackfillOutcome

    monkeypatch.setattr(jobs, "backfill_bars", lambda _db, fetch, now: BackfillOutcome(
        requested=22, written=8889, failures=("SPX 1d: HTTP Error 404",)))
    db = tmp_path / "j.db"
    code = main(["bars", "--db", str(db), "--archive", str(tmp_path / "raw"), "--json"])
    assert code == cli.EXIT_ERROR
    assert json.loads(capsys.readouterr().out) == {
        "requested": 22, "written": 8889, "skipped": 0,
        "failures": ["SPX 1d: HTTP Error 404"]}, "bars --json publishes the outcome's keys"
    assert _runs(db) == [("bars_daily", "ok")]


@pytest.mark.parametrize("raised", ["FlexUnreachable", "FlexBusy", "KeychainAsleep"])
def test_a_hand_sync_that_stopped_is_in_the_ledger_and_says_try_later(
    tmp_path, capsys, monkeypatch, raised,
):
    """The scheduler reads a sync by hand the way it reads its own, and the exit
    code reads it the same way too. Each of these clears by itself, so it is in
    the ledger and a scheduled caller hears "try later"."""
    from optjournal import flex, keychain, sync

    def stopped(*_a, **_k):
        if raised == "FlexBusy":
            raise flex.FlexBusy("IBKR could not answer just now (error 1018)")
        raise getattr(keychain if raised == "KeychainAsleep" else flex, raised)("stopped")

    monkeypatch.setattr(sync, "fetch", stopped)
    db = tmp_path / "j.db"
    code = main(["sync", "7000001", "--db", str(db), "--archive", str(tmp_path / "raw")])
    assert code == cli.EXIT_THROTTLED
    assert "Traceback" not in capsys.readouterr().err
    assert [job for job, _ in _runs(db)] == ["sync"]


def _held_elsewhere(monkeypatch, module, path):
    """Hold the lock file at `path` here, and make `module` wait for it not at all.

    The two locks this is for wait `locks.DEFAULT_TIMEOUT_S` (120s), so the wait is
    cut to one attempt. The lock itself is real, and so is the timeout it raises.
    """
    from optjournal import locks

    monkeypatch.setattr(module, "locked",
                        lambda target, **_: locks.locked(target, timeout_s=0))
    return locks.locked(path)


def test_a_migration_lock_timeout_is_an_error_not_busy(tmp_path, capsys, monkeypatch):
    """Only the FETCH lock's timeout means "another fetch is running, try later".
    Every other lock guards work far shorter than its wait, so a migration wedged
    behind another process needs a person. That is EXIT_LOCKED, neither
    EXIT_THROTTLED nor EXIT_ERROR, a failure of the work itself."""
    from optjournal import db as dbmod

    journal = tmp_path / "j.db"             # new, so the migration takes its lock
    with _held_elsewhere(monkeypatch, dbmod, Path(f"{journal}.migrate.lock")):
        code = main(["sync", "7000001", "--db", str(journal),
                     "--archive", str(tmp_path / "raw")])
    err = capsys.readouterr().err
    assert code == cli.EXIT_LOCKED, err
    assert "Busy" not in err and "another fetch" not in err, err
    assert "migrate.lock" in err and "Traceback" not in err, err


def test_a_settings_lock_timeout_is_an_error_not_busy(tmp_path, capsys, monkeypatch):
    """The same for the settings file's lock, which `setup` takes to save the id."""
    from optjournal import settings

    _fake_keyring(monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    with _held_elsewhere(monkeypatch, settings, Home.at(home).settings_lock):
        code = _setup(monkeypatch, home)
    err = capsys.readouterr().err
    assert code == cli.EXIT_LOCKED, err
    assert "Busy" not in err and Home.at(home).settings_lock.name in err, err


def test_the_default_paths_follow_a_home_set_after_import(tmp_path, monkeypatch):
    """The journal's paths and its settings file resolve from one home, at one
    time, so a home set after import (as the suite's own isolation does) moves
    every command's default database with the settings."""

    monkeypatch.setenv(HOME_ENV, str(tmp_path))
    args = cli.build_parser().parse_args(["sync", "7000001"])
    assert (args.db, args.archive) == (tmp_path / "journal.db", tmp_path / "raw")
    assert default_home().settings == tmp_path / ".optjournal.json"


def test_a_bug_that_raises_valueerror_keeps_its_traceback_and_exits_1(tmp_path):
    """Only a deliberate refusal is a config exit. A parsing bug inside a command
    is the code's fault. Exit 2 would tell a scheduled caller its arguments were
    wrong, and without the traceback nobody can find the line."""
    script = (
        "import sys\n"
        "from optjournal import cli\n"
        "cli.orders_data = lambda conn: float('1,5')\n"
        f"sys.exit(cli.main(['orders', '--db', {str(tmp_path / 'j.db')!r}]))\n"
    )
    run = subprocess.run([sys.executable, "-c", script], capture_output=True,
                         text=True, encoding="utf-8", check=False,
                         env={**os.environ, "OPTJOURNAL_HOME": str(tmp_path)})
    assert (run.returncode, run.stderr.strip().splitlines()[-1]) == (
        cli.EXIT_ERROR, "ValueError: could not convert string to float: '1,5'")
    assert "Traceback (most recent call last)" in run.stderr


@pytest.mark.parametrize("command", ["fetch", "sync", "confirms"])
def test_the_three_fetching_commands_take_one_period_override(command):
    args = cli.build_parser().parse_args(
        [command, "7000001", "--from", "20260105", "--to", "20260109", "--force"])
    assert (args.from_date, args.to_date, args.force) == ("20260105", "20260109", True)


@pytest.mark.parametrize("command", ["fetch", "sync"])
@pytest.mark.parametrize(("period", "says"), [
    (["--from", "20260105"], "a period override needs both ends"),
    (["--from", "2026/01/05", "--to", "20260109"],
     "date '2026/01/05' is not YYYYMMDD or YYYY-MM-DD"),
    (["--from", "20260230", "--to", "20260302"], "not a calendar date"),
    (["--from", "20260109", "--to", "20260105"],
     "the period starts 20260109, after its end 20260105"),
    (["--from", "20260105", "--to", "20990105"], "the period ends 20990105, later than"),
    (["--from", "20260105", "--to", "20260110"],
     "the period ends 20260110, a Saturday, and IBKR refuses weekend dates; use 20260109"),
    (["--from", "20240102", "--to", "20260102"],
     "the period runs 732 days, from 20240102 to 20260102, and IBKR serves at most 365"),
], ids=["one-end", "format", "no-such-day", "inverted", "future", "weekend", "span"])
def test_a_period_ibkr_would_refuse_is_a_config_exit_that_names_it(
    tmp_path, capsys, monkeypatch, command, period, says,
):
    from optjournal import flex

    def spent(*_a, **_k):
        raise AssertionError("a refused period reached the keyring or IBKR")

    monkeypatch.setattr(flex, "read_token", spent)
    monkeypatch.setattr(flex, "_download", spent)
    code = main([command, "7000001", *period, "--archive", str(tmp_path / "raw"),
                 *(["--db", str(tmp_path / "j.db")] if command == "sync" else [])])
    err = capsys.readouterr().err.strip()
    assert code == cli.EXIT_CONFIG, err
    assert err.startswith(f"Refused: {says}"), err
    assert "--from" not in err and "--to" not in err, "flex worded it for one caller"


def test_a_sync_inside_the_cooldown_is_skipped_with_the_command_lines_remedy(
    tmp_path, capsys, monkeypatch,
):
    """The cooldown states its facts, which query was fetched when and how long
    until it may be asked again, and the command line adds its own remedy: the
    command as it ran, with its `--force` flag."""
    from datetime import UTC, datetime

    from optjournal import jobs
    from optjournal.flex import FetchCooldown

    def cooled(**_kwargs):
        raise FetchCooldown("7000001", datetime(2026, 10, 22, 18, tzinfo=UTC), 900)

    monkeypatch.setattr(jobs, "sync_journal", cooled)
    ran = ["sync", "7000001", "--db", str(tmp_path / "j.db"), "--archive", str(tmp_path / "raw")]
    code = main(ran)
    assert code == cli.EXIT_THROTTLED
    assert capsys.readouterr().err.strip() == (
        "Skipped: query 7000001 was fetched at 2026-10-22T18:00:00+00:00; retry in 900s"
        f" or run `optjournal {shlex.join([*ran, '--force'])}`")


def _advised(said: str) -> list[list[str]]:
    """Each command `said` advises, as its arguments."""
    return [shlex.split(command)[1:] for command in re.findall(r"`(optjournal [^`]*)`", said)]


@pytest.mark.parametrize(("argv", "flag"), [
    (["prune"], "--apply"), (["statements", "--limit", "1"], "--all"),
    (["history"], "--assets"), (["market", "--days", "14"], "--fetch"),
    (["orders"], None), (["sync", "999", "--from", "20260105", "--to", "20260109"], "--force"),
], ids=["prune", "statements", "history", "market", "orders", "sync"])
def test_advice_that_names_a_command_names_the_run_the_reader_made(
        tmp_path, capsys, monkeypatch, argv, flag):
    """A command a report advises reads what the run that advised it read: its
    journal, its archive and its window, where the reader gave others than the
    defaults. Advised as the default journal's command, `prune --apply` would prune
    another archive, and `sync --force` spend a request on another journal's query
    and period."""
    from datetime import UTC, datetime

    from optjournal import jobs
    from optjournal.flex import FetchCooldown

    def cooled(**_kwargs):
        raise FetchCooldown("999", datetime(2026, 10, 22, 18, tzinfo=UTC), 900)

    monkeypatch.setattr(jobs, "sync_journal", cooled)
    db, archive = tmp_path / "scratch.db", tmp_path / "scratch-raw"
    archive.mkdir()
    for name in ("activity-a.xml", "activity-b.xml"):
        (archive / name).write_bytes(DEMO_STATEMENT.read_bytes())
    if argv[0] == "history":
        conn = connect_migrated(db)
        add_statement(conn)
        conn.commit()
        conn.close()
    ran = [*argv, "--db", str(db), "--archive", str(archive)]
    main(ran)
    said = capsys.readouterr()
    (advised,) = _advised(said.out + said.err)
    parse = cli.build_parser().parse_args
    asked, told = parse(ran), parse(advised)
    assert advised[0] == argv[0] if flag else advised[0] == "ingest", advised
    assert flag is None or flag in advised, advised
    for name in ("db", "archive", "days", "query_id", "from_date", "to_date"):
        if hasattr(told, name):
            assert getattr(told, name) == getattr(asked, name), (name, advised)


def test_the_command_line_words_a_token_stop_in_its_own_terms(tmp_path, capsys,
                                                               monkeypatch, ibkr):
    """A command-line reader is told IBKR refused the token, and why, in the
    command line's terms: its remedy is `optjournal setup`, and nothing of the
    page's."""
    from conftest import flex_error

    from optjournal import flex, keychain
    from optjournal.ibkr import TOKEN_PAGE

    monkeypatch.setattr(keychain.keyring, "get_password",
                        lambda service, account: "a-good-token")
    monkeypatch.setattr(flex, "read_token", keychain.read_token)
    ibkr.answer = lambda _stage, _query: flex_error("1012", "Token has expired.")
    code = main(["sync", "7000001", "--db", str(tmp_path / "j.db"),
                 "--archive", str(tmp_path / "raw")])
    err = capsys.readouterr().err
    assert (code, err) == (cli.EXIT_CONFIG, (
        "\nIBKR says the Flex token it was sent is expired. Nothing here can retry past "
        "that.\n  IBKR said: Flex API Error 1012: Token has expired.\nGenerate a new token "
        f"in {TOKEN_PAGE}, then run `optjournal setup` to store it.\n")), err


def test_a_mistyped_period_on_sync_is_recorded_as_asking_nothing(tmp_path, capsys):
    """`sync --from` without `--to` is refused before anything is asked of IBKR,
    so it is recorded as `nothing` with the cause it is. Five typos add no
    failure toward the scheduled sync's backoff, and on a journal with no
    statement the header does not say the first sync failed."""
    from datetime import UTC, date, datetime

    from optjournal.collection import collection_status, jobs_data
    from optjournal.ledger import NEVER_RAN, fold

    db = tmp_path / "j.db"
    for _ in range(5):
        assert main(["sync", "7000001", "--from", "20260105", "--db", str(db),
                     "--archive", str(tmp_path / "raw")]) == cli.EXIT_CONFIG
    capsys.readouterr()
    conn = connect_migrated(db)
    rows = {tuple(r) for r in conn.execute("SELECT status, cause FROM job_runs")}
    assert rows == {("nothing", "declined")}, rows
    assert fold(conn).get("sync", NEVER_RAN).failures == 0
    header = collection_status(jobs_data(conn, home=home_of(conn), scheduled=True,
                                         now=datetime(2026, 10, 21, tzinfo=UTC)),
                               configured=True, demo=False, newest=None,
                               today=date(2026, 10, 21), requested=False,
                               remedy="Restart it.", token_saved=None)
    assert "failed" not in header["message"], header


@pytest.mark.parametrize("raised", [sqlite3.OperationalError("no such column: x"),
                                    FileNotFoundError(2, "No such file", "code.py")],
                         ids=["sql-error", "missing-file"])
def test_a_database_or_file_error_in_the_code_keeps_its_traceback(tmp_path, monkeypatch,
                                                                 raised):
    """A SQL typo or a wrong path in the code is a bug, so it keeps its
    traceback rather than reading as a problem with the reader's machine. Only a
    journal another writer holds is a stop."""
    monkeypatch.setattr(cli, "orders_data", lambda _conn: (_ for _ in ()).throw(raised))
    with pytest.raises(type(raised)):
        main(["orders", "--db", str(tmp_path / "j.db")])


def test_a_journal_another_writer_holds_exits_as_busy(tmp_path, capsys, monkeypatch):
    """A locked journal clears by itself, so it exits as every "try later" does,
    with a real lock held and the wait shortened."""
    from optjournal import db as db_mod

    monkeypatch.setattr(db_mod, "BUSY_TIMEOUT_MS", 200)
    path = tmp_path / "j.db"
    holder = connect_migrated(path)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        code = main(["watch", "AAPL", "--db", str(path)])
    finally:
        holder.rollback()
        holder.close()
    err = capsys.readouterr().err
    assert code == cli.EXIT_THROTTLED, err
    assert "Busy" in err and "Traceback" not in err, err


def test_demo_refuses_an_archive_or_a_database_holding_real_data(tmp_path, capsys):
    real_archive = tmp_path / "raw"
    real_archive.mkdir()
    (real_archive / "activity-real.xml").write_text(
        '<FlexQueryResponse><FlexStatements><FlexStatement accountId="U1234567"/>'
        "</FlexStatements></FlexQueryResponse>", encoding="utf-8")
    code = main(["demo", "--out", str(real_archive), "--db", str(tmp_path / "d.db")])
    err = capsys.readouterr().err.strip()
    assert code == cli.EXIT_CONFIG, err
    assert err.startswith(f"Refused: refusing to write demo data into {real_archive}"), err

    real_db = tmp_path / "journal.db"
    conn = connect_migrated(real_db)
    add_statement(conn, account_id="U7654321")
    conn.commit()
    conn.close()
    code = main(["demo", "--out", str(tmp_path / "demo"), "--db", str(real_db)])
    err = capsys.readouterr().err.strip()
    assert code == cli.EXIT_CONFIG, err
    assert err.startswith(f"Refused: refusing to ingest demo data into {real_db}"), err


@pytest.mark.parametrize(("token", "problem"), [
    ("123456 789012", "it has a space or line break inside it, which no request can carry"),
    ("1" * 129, "it is 129 characters, and IBKR's tokens are under 128"),
], ids=["space", "too-long"])
def test_setup_refuses_a_token_that_cannot_be_one(
    tmp_path, capsys, monkeypatch, token, problem,
):
    import io

    wrote = _fake_keyring(monkeypatch)
    monkeypatch.setenv("OPTJOURNAL_HOME", str(tmp_path))
    monkeypatch.setattr("sys.stdin", io.StringIO(f"{token}\n"))
    code = main(["setup", "--query-id", "7000001", "--token-stdin", "--no-verify"])
    err = capsys.readouterr().err
    assert code == cli.EXIT_CONFIG, err
    # The settings page's words too (`test_the_token_endpoint_refuses_a_request_...`),
    # after the blank line every refusal that stops a command starts with.
    assert err == (f"\nRefused: refusing to store this Flex token: {problem}. Copy it again "
                   f"from {ibkr.TOKEN_PAGE}.\n"), err
    assert wrote == []


def test_setup_refuses_a_query_id_the_settings_page_would_refuse_without_a_traceback(
    tmp_path,
):
    """The id the reader typed is wrong, not the code: exit 2 with the reason, the
    way every other refusal reads, and no traceback. A subprocess, because only
    the real interpreter shows whether a traceback reaches stderr."""
    script = (
        "import sys, keyring\n"
        "from optjournal import cli\n"
        "keyring.get_password = lambda service, account: None\n"
        "keyring.set_password = lambda *a: sys.exit('setup wrote the keyring')\n"
        "sys.exit(cli.main(['setup', '--query-id', '²³']))\n"
    )
    run = subprocess.run([sys.executable, "-c", script], capture_output=True,
                         text=True, encoding="utf-8", stdin=subprocess.DEVNULL, check=False,
                         timeout=60, env={**os.environ, "OPTJOURNAL_HOME": str(tmp_path)})
    assert (run.returncode, run.stderr.strip()) == (
        cli.EXIT_CONFIG,
        "Refused: '²³' is not a Flex query id: Client Portal shows it as digits.")


@pytest.mark.parametrize("command", [["setup"], ["prepare"], ["serve"], ["update"]])
def test_a_command_with_no_payload_takes_no_json_flag(command, capsys):
    """`--json` is for the commands that emit one; these report progress or run,
    so the flag is refused at the parser rather than accepted and ignored."""
    with pytest.raises(SystemExit) as refused:
        cli.build_parser().parse_args([*command, "--json"])
    assert refused.value.code == cli.EXIT_CONFIG
    assert "unrecognized arguments: --json" in capsys.readouterr().err
    assert not cli.build_parser().parse_args([*command, "-q"]).verbose


def test_every_message_sending_a_reader_to_the_flex_queries_names_one_path(
    tmp_path, capsys, monkeypatch,
):
    """The command line's missing confirms query and the statement reader's two
    refusals send the reader to Client Portal's Flex queries by one path, the one
    Settings prints, so a menu IBKR renames is renamed in each."""
    from test_statement import _rates_cut, _without

    from optjournal.statement import StatementUnreadable, read_statement

    path = ibkr.QUERY_PAGE
    monkeypatch.delenv(CONFIRM_QUERY_ID_ENV, raising=False)
    assert main(["confirms", "--db", str(tmp_path / "j.db"),
                 "--archive", str(tmp_path / "raw")]) == cli.EXIT_CONFIG
    said = [capsys.readouterr().err]
    for cut in (_without(tmp_path, "AccountInformation", "EquitySummaryInBase"),
                _rates_cut(tmp_path, "USD")):
        with pytest.raises(StatementUnreadable) as refused:
            read_statement(cut)
        said.append(str(refused.value))
    assert [path in message for message in said] == [True] * 3, said


def test_every_command_the_code_tells_a_reader_to_run_parses():
    """A sentence that says `optjournal bars --db PATH` sends the reader to type
    it. Each such invocation, in the package and the launcher, parses, so a
    renamed command or flag cannot leave its advice behind. A stop's remedy
    repeats the run that met it with `--force` (`{forced}`), and the one stop
    that does, the cooldown, is met by the commands that fetch, so it is read as
    `sync --force`. A report's advice built from the run (`cli._again`) is held
    by `test_advice_that_names_a_command_names_the_run_the_reader_made`."""
    sources = [*(ROOT / "src" / "optjournal").glob("*.py"), *(ROOT / "launcher").glob("*.py"),
               *(ROOT / "src" / "optjournal" / "static").glob("*.js"),
               *(ROOT / "src" / "optjournal").glob("*.html")]
    said = sorted({(path.name, match.group(1)) for path in sources
                   for match in re.finditer(r"`optjournal ([a-z{][^`]*)`",
                                            path.read_text(encoding="utf-8"))})
    assert len(said) > 30, said
    nexts = [line for line in (ROOT / "src" / "optjournal" / "cli.py").read_text(
        encoding="utf-8").splitlines() if "Next:" in line]
    assert nexts and not any("optjournal" in re.sub(r"`optjournal [^`]*`", "", line)
                             for line in nexts), nexts
    examples = re.findall(r"^  optjournal (\S.*?)(?: {2,}.*)?$", cli.EPILOG, re.MULTILINE)
    assert examples, "the epilog shows no example"
    refused = []
    for name, text in [*said, *(("EPILOG", example) for example in examples)]:
        argv = re.sub(r"\{[^}]*\}?", "X", text.replace("{forced}", "sync --force")).split()
        try:
            cli.build_parser().parse_args(argv)
        except SystemExit:
            refused.append(f"{name}: optjournal {text}")
    assert not refused, refused
