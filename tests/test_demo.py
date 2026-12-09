"""Tests driven by the synthetic statement.

The suite's tracked statement is the demo's own (`conftest.DEMO_STATEMENT`), and
this module covers the paths a real account's statements need not reach: closed
round trips, `leg_count > 1`, expiry and assignment dispositions, a roll, a 0DTE
trade, a commission credit, and more than one calendar year.

The generator is treated as code under test, not as a trusted fixture: the
money arithmetic is asserted to be internally consistent, so a bug in the
generator surfaces here rather than quietly weakening every test that uses it.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from conftest import DEMO_STATEMENT, add_statement, as_released, connect_migrated

from optjournal.cards import Books
from optjournal.clock import day_of
from optjournal.config import Home, Refused
from optjournal.db import write
from optjournal.demo import assert_not_real, write_demo_statement
from optjournal.history import Verdict, build_history
from optjournal.ingest import ingest_file
from optjournal.marketdata import BarSize
from optjournal.scope import EVERYTHING, is_odte, keeping
from optjournal.statement import read_statement
from optjournal.stats import (
    annual_stats,
    available_months,
    month_stats,
    monthly_stats,
    odte_cohorts,
)
from optjournal.synthetic import (
    DEMO_ACCOUNT,
    FROM_DATE,
    TO_DATE,
    build_demo_statement,
    commission_for,
)


@pytest.fixture
def demo(tmp_path) -> Path:
    return write_demo_statement(tmp_path / "demo", tmp_path / "demo.db")


@pytest.fixture
def conn(demo, tmp_path):
    db = connect_migrated(tmp_path / "demo.db")
    # The production default: everything stored, categories scoped per query.
    ingest_file(db, demo)
    db.commit()
    yield db
    db.close()


# ------------------------------------------------------------------- generator


def test_the_tracked_statement_is_the_one_the_demo_writes():
    """The suite's statement is the demo's, so the suite and the demo read one
    script. Written by another process, it also holds the generator to the same
    output in every process: conids are derived from each contract's symbol, and
    one that moved between runs would make a second ingest a parallel set of
    contracts. After a change to the script, write the file again from
    `build_demo_statement()`."""
    assert DEMO_STATEMENT.read_text(encoding="utf-8") == build_demo_statement(), (
        f"{DEMO_STATEMENT.name} is not what synthetic writes")


def test_statement_parses_through_the_real_reader(demo):
    """Through `read_statement`, the reader every real statement takes."""
    stmt = read_statement(demo)
    (block,) = stmt.blocks
    meta = block.meta
    assert (meta.from_date, meta.to_date) == (FROM_DATE.isoformat(), TO_DATE.isoformat())
    assert block.fills and block.cash


def test_trade_arithmetic_is_self_consistent(demo):
    """The generator is under test too: these identities are IBKR's own."""
    for fill in read_statement(demo).blocks[0].fills:
        t = fill.raw
        qty, price = Decimal(t["quantity"]), Decimal(t["tradePrice"])
        # The multiplier comes off the row, not from a constant: options carry
        # 100, stock carries 1, and using one for the other is exactly the
        # arithmetic slip this identity exists to catch.
        mult = Decimal(t["multiplier"])
        assert Decimal(t["tradeMoney"]) == qty * price * mult, t["symbol"]
        # proceeds is the cash effect, so it is signed opposite to the position.
        assert Decimal(t["proceeds"]) == -qty * price * mult, t["symbol"]
        assert (Decimal(t["netCash"])
                == Decimal(t["proceeds"]) + Decimal(t["ibCommission"])), t["symbol"]
        assert t["buySell"] == ("BUY" if qty > 0 else "SELL")


def test_a_held_positions_basis_is_what_its_own_fills_left_open(demo):
    """IBKR's identities over a contract still held: its cost basis is what its
    fills paid less what they realised, commission in both, whichever lots the
    closes took, and its unrealised P&L is its value less that basis."""
    (block,) = read_statement(demo).blocks
    paid: dict[str, Decimal] = {}
    for fill in block.fills:
        if fill.asset_category != "CASH":
            t = fill.raw
            paid[t["conid"]] = (paid.get(t["conid"], Decimal("0"))
                                + Decimal(t["fifoPnlRealized"]) - Decimal(t["netCash"]))
    held = [p.raw for p in block.positions if p.conid in paid]
    assert len(held) == 3, "every held position but the snapshot-only call has fills"
    for r in held:
        assert Decimal(r["costBasisMoney"]) == paid[r["conid"]], r["symbol"]
        assert (Decimal(r["fifoPnlUnrealized"])
                == Decimal(r["positionValue"]) - Decimal(r["costBasisMoney"])), r["symbol"]


def test_commission_minimum_binds_and_over_collection_is_credited():
    """A split order over-collects the minimum, so the true-up is positive."""
    assert commission_for(-1) == [Decimal("-1.00")], "minimum binds on one lot"
    assert commission_for(-5) == [Decimal("-3.25")], "0.65 per contract above it"

    split = commission_for(-5, (-1, -1, -1, -1, -1))
    assert sum(split) == Decimal("-3.25"), "allocation must sum to the order total"
    assert any(c > 0 for c in split), "no credit, so the sign path is untested"


def test_refuses_to_touch_real_data_wherever_it_sits(tmp_path):
    """The refusal is about the DATA, not about two hardcoded paths.

    Comparing paths gets it backwards in both directions: it refuses only the
    developer's own checkout, and waves through every copy of it (a backup, a
    clone, a restored snapshot). It also makes this very test location-dependent.

    Real means stated for any account but the demo's, so the tracked fixture
    with its account changed is real as far as the guard can tell. A confirm is
    real data too, under its own name.
    """
    tracked = DEMO_STATEMENT
    real = tracked.read_bytes().replace(
        f'accountId="{DEMO_ACCOUNT}"'.encode(), b'accountId="U1234567"')
    assert real != tracked.read_bytes()

    statement = tmp_path / "somewhere-else" / tracked.name
    confirm = tmp_path / "confirms-only" / "confirm-20260227T150000Z.xml"
    for path in (statement, confirm):
        path.parent.mkdir()
        path.write_bytes(real)
        with pytest.raises(Refused, match="real statement"):
            assert_not_real(path.parent, path.parent / "demo.db")

    db_copy = tmp_path / "restored.db"
    with write(db_copy) as conn:
        ingest_file(conn, statement)
    with pytest.raises(Refused, match="real account"):
        assert_not_real(tmp_path / "fresh", db_copy)

    # A scratch pair is fine, and so is a directory holding only demo output, or
    # `optjournal demo` could not be run twice.
    assert_not_real(tmp_path / "scratch", tmp_path / "scratch" / "demo.db")
    demo_dir = tmp_path / "demo-out"
    write_demo_statement(demo_dir, demo_dir / "demo.db")
    assert_not_real(demo_dir, demo_dir / "demo.db")


def test_an_archive_holding_a_file_the_guard_cannot_read_is_refused(tmp_path):
    """Whose a statement is, the guard reads off its header. One it cannot read
    may be a real statement torn or garbled, so the archive holding it is refused
    rather than taken for an empty one."""
    out = tmp_path / "demo"
    out.mkdir()
    (out / "activity-20260301T000000Z.xml").write_bytes(b'<FlexQueryResponse type="AF">')
    with pytest.raises(Refused, match="activity-20260301T000000Z.xml"):
        assert_not_real(out, out / "demo.db")


def test_a_demo_write_cut_short_leaves_no_torn_statement(tmp_path, disk_full):
    """The demo files its statement through the archive's own write, as a fetch
    does, so a disk filling mid-write leaves no torn statement that every later
    read refuses."""
    from optjournal.archive import statement_files

    out = tmp_path / "demo"
    with pytest.raises(OSError, match="No space"):
        write_demo_statement(out, out / "demo.db")
    assert statement_files(out) == []
    assert not list(out.glob("*.tmp")), "a staging file was left behind"


def test_a_rebuild_of_a_changed_statement_replaces_the_demos_file(tmp_path, monkeypatch,
                                                                    clock):
    """The demo archive holds the one statement it was last built from, so a
    rebuild after the generator changed, on another day, leaves no stale
    statement beside it."""
    from datetime import timedelta

    from optjournal import demo
    from optjournal.archive import statement_files

    out = tmp_path / "demo"
    first = write_demo_statement(out, out / "demo.db")
    changed = demo.build_demo_statement().replace('whenGenerated="20260227;060000"',
                                                  'whenGenerated="20260227;070000"')
    monkeypatch.setattr(demo, "build_demo_statement", lambda: changed)
    clock["t"] += timedelta(days=1)
    second = write_demo_statement(out, out / "demo.db")
    assert statement_files(out) == [first] == [second]
    assert second.read_text(encoding="utf-8") == changed


@pytest.mark.parametrize("folder", ["hash #1", "q?mark", "pct%41", "pct 100%", "ünï code"])
def test_refuses_a_real_database_whatever_its_path_contains(tmp_path, folder):
    """The database path goes into a `file:` URI escaped. Unescaped, a `#` or `?`
    cuts it short, so the guard reads some other (empty) file, finds no real
    account, and lets demo data into the real journal."""
    if "?" in folder and sys.platform == "win32":
        pytest.skip("`?` is not allowed in a Windows file name")
    db = tmp_path / folder / "journal.db"
    conn = connect_migrated(db)
    add_statement(conn, account_id="U7654321")
    conn.commit()
    conn.close()
    # A read-only open of a WAL database may add its own `-shm`; anything else
    # is a file the guard created by opening the wrong path.
    def files() -> list[str]:
        return sorted(p.name for p in tmp_path.rglob("*")
                      if not p.name.endswith(("-wal", "-shm")))
    before = files()

    with pytest.raises(Refused, match="U7654321"):
        assert_not_real(tmp_path / "scratch", db)
    assert files() == before, "the guard opened, and created, some other file"


def test_a_journal_the_guard_refuses_is_left_at_its_version(tmp_path):
    """The guard only reads: a journal an older release wrote is refused as it
    stands, not migrated first."""
    db = tmp_path / "journal.db"
    conn = connect_migrated(db)
    add_statement(conn, account_id="U7654321")
    as_released(conn).close()

    with pytest.raises(Refused, match="U7654321"):
        assert_not_real(tmp_path / "scratch", db)
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] == 18, (
        "the guard migrated a journal it refused")
    conn.close()


def test_a_real_account_in_a_files_second_block_is_real(tmp_path):
    """A file whose first block is the demo's account and whose second is not
    holds a real statement, which the guard and the bars both refuse."""
    from conftest import two_accounts

    from optjournal.demo import write_demo_bars

    db = tmp_path / "journal.db"
    with write(db) as conn:
        ingest_file(conn, two_accounts(tmp_path))
    with pytest.raises(Refused, match="U9999999"):
        assert_not_real(tmp_path / "scratch", db)
    with pytest.raises(Refused, match="U9999999"), write(db) as conn:
        write_demo_bars(conn)


# ------------------------------------------------------------ what it unlocks


def test_ingests_cleanly(conn, demo):
    """No warnings, and a second pass inserts nothing."""
    again = ingest_file(conn, demo, reingest=True)
    assert again.warnings == []
    assert again.trades_inserted == 0, "re-ingest must be idempotent"
    assert again.trades_skipped_existing > 0


def test_spans_more_than_one_calendar_year(conn):
    months = available_months(conn)
    assert len({m[:4] for m in months}) > 1, "Annual needs two calendar years"
    assert len(months) >= 12


def test_has_closed_round_trips_with_wins_and_losses(conn):
    """Win Rate, Avg Win and Avg Loss need both sides, and a real account's
    statements need not hold them."""
    s = month_stats(conn, None)
    assert s.wins and s.losses, "need both sides for Win Rate to mean anything"
    assert s.avg_win is not None and s.avg_loss is not None
    assert s.avg_win.base > 0 > s.avg_loss.base
    assert 0 < s.win_rate < 100


def test_profit_factor_and_average_outcome_reconcile_with_the_averages(conn):
    """Both are RECOMPUTED here from the win and loss averages the dashboard
    already shows, never pinned as literals.

    That is the property worth holding: the Profit Factor and Avg P&L per Trade
    tiles sit beside Avg Win and Avg Loss, so a reader can check one against the
    others, and they must agree. Gross won is `avg_win * wins`; the ratio divides
    it by gross lost. The mean outcome includes scratches (decided at exactly
    zero, neither won nor lost), which is why it divides by `closes`
    rather than by `wins + losses`, and why a scratch adds nothing to the sum.
    """
    s = month_stats(conn, None)
    assert s.avg_win is not None and s.avg_loss is not None and s.avg_pnl is not None
    won, lost = s.avg_win.base * s.wins, s.avg_loss.base * s.losses
    assert s.profit_factor == pytest.approx(won / -lost)
    assert s.avg_pnl.base == pytest.approx((won + lost) / s.closes)
    # Every realising fill is a closing fill, the demo's partial close included,
    # so the mean outcome is Net P&L over the closes.
    assert s.avg_pnl.base == pytest.approx(s.net_pnl.base / s.closes)


def test_a_month_with_wins_and_no_losses_has_no_profit_factor(conn):
    """Nothing lost means an infinite ratio, reported as None, while the average
    outcome, which has a perfectly good denominator, is still reported."""
    clean = [m for m in available_months(conn)
             if (s := month_stats(conn, m)).wins and not s.losses]
    assert clean, "the demo needs a month of wins and no losses to exercise this"
    for m in clean:
        s = month_stats(conn, m)
        assert s.profit_factor is None, f"{m}: {s.profit_factor} over zero losses"
        assert s.avg_pnl is not None and s.avg_pnl.base > 0


def test_the_scoreboard_counts_each_close(conn):
    """The roll, the vertical and the partial buyback, end to end through the
    real path.

    The generator holds all three on purpose: a SPY roll (Nov -> Dec, one order
    closing 560P and opening 555P), an NVDA put vertical whose two legs closed at
    +1150.86 and -588.54, and 1 of 3 puts bought back while 2 stay open. Counted
    per close that is 10 outcomes, 8 wins and 2 losses (80%). Each leg of the roll,
    each leg of the vertical and the partial buyback is its own outcome, which is
    what a broker trade log shows.

    The money is the same money the Trades tab draws: the cards' realised
    figures add up to Net P&L, the open card's partial close included, and every
    contract's commission is in the total, the open ones' too.
    """
    from optjournal.stored import orders
    from optjournal.strategies import lifecycle_data, position_groups

    s = month_stats(conn, None)
    assert (s.closes, s.wins, s.losses) == (10, 8, 2)
    assert s.win_rate == pytest.approx(80.0)

    report = build_history(conn, asset_category="OPT")
    cards = [lifecycle_data(card, {}, today=date(2026, 10, 15)) for card in position_groups(
        Books(conn)["OPT"].campaigns, orders(conn, "OPT"), marks={})]
    assert s.net_pnl.base == pytest.approx(
        sum(c["realized_pnl"]["base"] for c in cards if c["realized_pnl"]))
    assert s.commissions.base == pytest.approx(
        sum(e.commission.base for e in report.episodes))


def test_a_rolled_contract_scores_in_the_month_its_cash_lands(conn):
    """The SPY roll spans November into December, and each month scores its own
    contract.

    November closed the 560P for +585.82, so November has that money and that
    win. December's expiry closes the 555P, so December has its own +1044.76 and
    its own win. The outcome lands where the P&L does.
    """
    nov = month_stats(conn, "2025-11")
    dec = month_stats(conn, "2025-12")

    assert nov.closes == 1, "a contract really did close in November"
    assert nov.net_pnl.base == pytest.approx(585.82, abs=1e-2)
    assert (nov.wins, nov.losses) == (1, 0)

    assert (dec.closes, dec.wins) == (1, 1)
    assert dec.net_pnl.base == pytest.approx(1044.76, abs=1e-2), (
        "December's money is December's, not the whole chain's"
    )


def test_has_a_multi_leg_order(conn):
    """`leg_count > 1` is what distinguishes a spread from a single-leg trade."""
    rows = conn.execute(
        "SELECT ib_order_id, COUNT(DISTINCT conid) AS legs FROM trades"
        " GROUP BY ib_order_id HAVING legs > 1"
    ).fetchall()
    assert rows, "no spread, so the trade_orders grouping is untested"


def test_has_a_multi_fill_leg_carrying_a_credit(conn):
    """A commission credit, which a per-fill abs() overstates."""
    credits = conn.execute(
        "SELECT COUNT(*) FROM trades WHERE ib_commission > 0"
    ).fetchone()[0]
    assert credits, "no commission credit in the data"


def test_an_expiry_is_charged_no_commission(conn):
    """IBKR charges nothing for a contract that expires, so neither does the demo."""
    charged = conn.execute(
        "SELECT symbol, ib_commission FROM trades WHERE notes = 'Ep'").fetchall()
    assert charged and all(row["ib_commission"] == 0 for row in charged), [
        tuple(row) for row in charged]


@pytest.mark.parametrize("disposition", ["EXPIRED", "ASSIGNED"])
def test_note_code_dispositions_are_present(conn, disposition):
    """`ibkr.disposition` maps note codes, and the demo holds each one tested here.

    Asserts on `Episode.status`, which is where the mapped disposition lands
    and what the report's "how" column shows, rather than re-deriving it and
    testing a parallel implementation.
    """
    assert disposition in {e.status for e in build_history(conn, asset_category="OPT").closed}


def test_has_a_zero_day_round_trip(conn):
    """A 0DTE trade opens and closes on expiry day, so held days is zero."""
    same_day = [
        e for e in build_history(conn, asset_category="OPT").closed
        if e.opened_at and e.closed_at and str(e.opened_at)[:10] == str(e.closed_at)[:10]
    ]
    assert same_day, "no 0DTE round trip"
    assert same_day[0].expiry and str(same_day[0].expiry).replace("-", "")[:8] == (
        str(same_day[0].closed_at).replace("-", "")[:8]
    ), "a 0DTE trade must expire the day it closes"


def test_leaves_positions_open_including_one_without_fills(conn):
    """All three open-position paths: reconstructed from fills, snapshot-only,
    and partially closed (the one whose booked P&L counts while its contract is
    still held, and whose outcome waits until it is flat)."""
    open_eps = build_history(conn, asset_category="OPT").open
    assert len(open_eps) == 3
    assert any(e.verdict is Verdict.SNAPSHOT_ONLY for e in open_eps), "no snapshot-only position"
    assert any(e.verdict is not Verdict.SNAPSHOT_ONLY for e in open_eps), (
        "no fill-derived position")
    assert any(
        e.close_fills and e.net_qty != 0 for e in open_eps
    ), "no partially closed position"


# ----------------------------------------------------------------- annual/0DTE


def test_the_years_account_for_everything(conn):
    """Per-year figures must sum to the all-time ones they sit beside.

    The Annual tab shows an all-time total row, so any figure that failed to
    reconcile would be visible on screen. Guarded here because the two are
    computed over different period widths and a filter that dropped or
    double-counted a boundary date would still look plausible per year.
    """
    years = annual_stats(conn)
    everything = month_stats(conn, None)
    assert len(years) == 2, "the demo spans two calendar years"

    assert sum(y.total_trades for y in years) == everything.total_trades
    assert sum(y.closes for y in years) == everything.closes
    assert sum(y.wins for y in years) == everything.wins
    assert sum(y.losses for y in years) == everything.losses
    assert sum(y.net_pnl.base for y in years) == pytest.approx(
        everything.net_pnl.base, abs=1e-9
    )
    assert sum(y.commissions.base for y in years) == pytest.approx(
        everything.commissions.base, abs=1e-9
    )
    # Every trading day belongs to exactly one year.
    assert sum(len(y.days) for y in years) == len(everything.days)


def test_years_are_newest_first_and_span_only_traded_years(conn):
    years = [y.month for y in annual_stats(conn)]
    assert years == sorted(years, reverse=True)
    assert years == ["2026", "2025"]


def test_the_annual_tab_ignores_the_month_selector_it_does_not_display(demo, tmp_path):
    """The page's invariant: a tab's numbers change only in response to a
    control that tab displays. Annual renders no filter bar.

    The demo spans 2025 and 2026, so a year-granular leak shows here. Filtering
    `annual` by the selected month would make picking a 2025 month silently
    delete the 2026 row from a tab with no month control on it, and the reader has
    nothing on screen to explain why a year vanished.
    """
    from optjournal.state import ServeConfig, build_state

    db = tmp_path / "annual.db"
    with write(db) as conn:
        ingest_file(conn, demo)

    cfg = ServeConfig(Home(db, demo.parent), query_id=None)
    unfiltered = build_state(cfg)
    years = [row["month"] for row in unfiltered["annual"]]
    assert len(years) > 1, (
        f"precondition: this fixture must span more than one year, got {years}"
    )

    # A month in the EARLIER year, so a leak would drop the later year's row.
    earlier = next(m for m in reversed(unfiltered["months"]) if m.startswith(years[-1]))
    filtered = build_state(cfg, month=earlier)
    assert filtered["selected_month"] == earlier, "precondition: the filter applied"
    assert filtered["stats"]["month"] == earlier, "the Dashboard SHOULD follow it"
    assert [row["month"] for row in filtered["annual"]] == years, (
        "the Annual tab followed the month selector, which it does not display"
    )
    assert filtered["annual_total"] == unfiltered["annual_total"], (
        "the Annual total row moved with a control the tab does not render"
    )
    # The 0DTE tab renders no month control either: a cohort of one month's trades
    # is too small to compare against anything.
    assert filtered["odte"] == unfiltered["odte"], (
        "the 0DTE tab followed the month selector, which it does not display")


def test_a_year_crossing_round_trip_counts_in_the_year_it_closed(conn):
    """The attribution rule, which the generated data cannot exercise.

    Every synthetic episode opens and closes inside one calendar year, so
    attributing by entry instead of exit would pass every other assertion here.
    A December-to-January round trip is the case that separates them, and the
    convention has to match the month selector's, or the annual rows stop
    summing to the monthly ones.
    """
    template = conn.execute(
        "SELECT * FROM trades WHERE open_close = 'O' LIMIT 1"
    ).fetchone()
    columns = list(template.keys())

    def clone(**overrides) -> None:
        row = dict(template)
        row.update(overrides)
        conn.execute(
            f"INSERT INTO trades ({','.join(columns)})"
            f" VALUES ({','.join('?' for _ in columns)})",
            [row[c] for c in columns],
        )

    before = {y.month: y for y in annual_stats(conn)}
    common = dict(conid="999000001", symbol="XCROSS 260130C00100000",
                  expiry="20260130", notes=None)
    clone(trade_id="X-OPEN", ib_exec_id="X-EXEC-1", transaction_id="X-TXN-1",
          ib_order_id="X-ORD-1", quantity=-1,
          trade_date="2025-12-22", date_time="2025-12-22 14:30:05",
          open_close="O", fifo_pnl_realized=0.0, fifo_pnl_realized_base=0.0,
          **common)
    clone(trade_id="X-CLOSE", ib_exec_id="X-EXEC-2", transaction_id="X-TXN-2",
          ib_order_id="X-ORD-2", quantity=1,
          trade_date="2026-01-05", date_time="2026-01-05 14:30:05",
          open_close="C", fifo_pnl_realized=100.0, fifo_pnl_realized_base=90.0,
          **common)
    conn.commit()

    after = {y.month: y for y in annual_stats(conn)}
    assert after["2026"].closes == before["2026"].closes + 1, (
        "a round trip closed in January must count as a January-year outcome"
    )
    assert after["2025"].closes == before["2025"].closes, (
        "counting it in the entry year would double it across the two rows"
    )
    # The realised P&L follows the closing fill's own trade date, so the two
    # measures agree about which year the money landed in.
    assert after["2026"].net_pnl.base == pytest.approx(
        before["2026"].net_pnl.base + 90.0, abs=1e-9
    )
    # And the reconciliation still holds with a boundary-crossing episode.
    everything = month_stats(conn, None)
    assert sum(y.closes for y in after.values()) == everything.closes


def test_odte_cohorts_partition_the_whole_journal(conn):
    """Nothing may be counted twice or fall between the two columns."""
    odte, rest = odte_cohorts(conn, build_history(conn, asset_category="OPT"))
    everything = month_stats(conn, None)
    assert odte.closes + rest.closes == everything.closes
    assert odte.total_trades + rest.total_trades == everything.total_trades
    assert odte.net_pnl.base + rest.net_pnl.base == pytest.approx(everything.net_pnl.base)


def test_the_demo_has_exactly_one_odte_close(conn):
    """The 0DTE tab has one trade to show, and a cohort to compare it against."""
    odte, rest = odte_cohorts(conn, build_history(conn, asset_category="OPT"))
    assert odte.closes == 1
    assert rest.closes > 1, "a cohort of one needs something to compare against"
    assert odte.win_rate is not None
    assert odte.avg_pnl.base == pytest.approx(odte.net_pnl.base, abs=1e-9), (
        "one close, so the average is the total"
    )


# ------------------------------------------------------------------- scoping


def odte_scope(conn):
    """The 0DTE trade type's scope over the demo's options."""
    return keeping(build_history(conn, asset_category="OPT"), is_odte)


def test_odte_scope_is_episode_membership_not_a_fill_predicate(conn):
    """The trap: "every fill whose trade date equals its expiry" is wider.

    An expiry-day close of a position held for weeks satisfies that predicate
    without being 0DTE trading at all. The demo has exactly such a fill (an
    expiry and an assignment both settle on the expiry date), so the two
    definitions give different answers here and the scope must take the
    narrower one.
    """
    scope = odte_scope(conn)
    same_day_fills = {
        str(r["trade_id"])
        for r in conn.execute("SELECT trade_id, trade_date, expiry FROM trades")
        if day_of(r["trade_date"]) == day_of(r["expiry"])
    }
    assert same_day_fills > set(scope.fill_ids or ()), (
        "precondition: the fill-level predicate must be strictly wider here, "
        "otherwise this test proves nothing"
    )
    # Every fill the scope claims is one of a 0DTE round trip's own fills.
    odte_eps = [e for e in build_history(conn, asset_category="OPT").episodes
                if e.is_odte]
    assert set(scope.fill_ids or ()) == {t for e in odte_eps for t in e.fill_parts}


def test_scope_narrows_every_trade_derived_figure(conn):
    """A filter that moved only some of the numbers would be worse than none."""
    everything = month_stats(conn, None)
    only = month_stats(conn, None, scope=odte_scope(conn))
    assert 0 < only.total_trades < everything.total_trades
    assert 0 < only.closes < everything.closes
    assert only.orders < everything.orders
    assert abs(only.net_pnl.base) < abs(everything.net_pnl.base)
    assert abs(only.commissions.base) < abs(everything.commissions.base)
    assert len(only.days) < len(everything.days)


def test_scope_hides_months_it_has_emptied(conn):
    """Offering a month the filter emptied would look like a broken dashboard."""
    all_months = available_months(conn)
    odte_months = available_months(conn, "OPT", odte_scope(conn))
    assert odte_months, "the demo has a 0DTE trade, so at least one month remains"
    assert set(odte_months) < set(all_months)
    for month in odte_months:
        assert month_stats(conn, month, scope=odte_scope(conn)).total_trades > 0


# --------------------------------------------------------- monthly breakdown


def test_the_months_account_for_everything(conn):
    """Same reconciliation as the years, one granularity down."""
    months = monthly_stats(conn)
    everything = month_stats(conn, None)
    assert len(months) == 14, "the demo spans fourteen months with option fills"
    assert sum(m.total_trades for m in months) == everything.total_trades
    assert sum(m.closes for m in months) == everything.closes
    assert sum(m.net_pnl.base for m in months) == pytest.approx(
        everything.net_pnl.base, abs=1e-9
    )


def test_the_closes_sum_to_net_pnl_in_every_period_and_scope(conn):
    """Every realising fill is a closing fill, and each sits in exactly one close,
    so the scoreboard and Net P&L read the same money. That holds for every month,
    year and all time, under both scopes, the empty months included."""
    from optjournal import clock
    from optjournal.scope import month_range

    periods = [*month_range(conn, clock.today()), *(y.month for y in annual_stats(conn)),
               None]
    for name, scope in (("all", EVERYTHING), ("odte", odte_scope(conn))):
        for period in periods:
            s = month_stats(conn, period, scope=scope)
            summed = s.avg_pnl.base * s.closes if s.avg_pnl else 0.0
            assert summed == pytest.approx(s.net_pnl.base, abs=1e-9), (name, period)


def test_the_months_under_each_year_sum_to_that_year(conn):
    """What the Annual tab's grouping invites the reader to check by eye."""
    years = {y.month: y for y in annual_stats(conn)}
    by_year: dict[str, list] = {}
    for m in monthly_stats(conn):
        by_year.setdefault(str(m.month)[:4], []).append(m)

    assert set(by_year) == set(years), "every month must sit under a listed year"
    for year, months in by_year.items():
        assert sum(m.total_trades for m in months) == years[year].total_trades, year
        assert sum(m.closes for m in months) == years[year].closes
        assert sum(m.net_pnl.base for m in months) == pytest.approx(
            years[year].net_pnl.base, abs=1e-9
        ), year


def test_a_monthly_row_equals_what_the_month_selector_produces(conn):
    """The breakdown and the Dashboard must not be two opinions of one month."""
    for row in monthly_stats(conn):
        picked = month_stats(conn, row.month)
        assert row.total_trades == picked.total_trades, row.month
        assert row.net_pnl.base == pytest.approx(picked.net_pnl.base, abs=1e-9)
        assert row.closes == picked.closes
        assert row.win_rate == picked.win_rate


def test_months_are_newest_first(conn):
    months = [m.month for m in monthly_stats(conn)]
    assert months == sorted(months, reverse=True)


def test_holdings_and_their_replays_read_the_options_cards_whatever_the_type(demo, tmp_path):
    """Holdings groups its rows, and claims their replays, by the open option card
    holding each, whatever the trade type. Read from the Trades cards, which the
    trade type scopes, Equities would claim no option holding and give each leg of
    a position a chart of its own, on a tab the control does not drive."""
    from optjournal.state import ServeConfig, build_state

    db = tmp_path / "state.db"
    with write(db) as conn:
        ingest_file(conn, demo)
    cfg = ServeConfig(Home(db, demo.parent), query_id=None)
    everything = build_state(cfg)
    held = {card["anchor"] for card in everything["holdings"]}
    claimed = {row["position_key"]: row["replay_key"] for row in everything["positions"]
               if row["replay_key"] in held}
    assert claimed, "precondition: the demo holds options on an open card"
    for kind in ("equities", "odte"):
        scoped = build_state(cfg, trade_type=kind)
        keys = {row["position_key"]: row["replay_key"] for row in scoped["positions"]}
        assert {p: keys[p] for p in claimed} == claimed, kind
        assert scoped["holdings"] == everything["holdings"], kind
        assert {card["anchor"] for card in scoped["holdings"]} == set(claimed.values())
        assert set(keys.values()) <= set(scoped["replays"]), kind


def test_the_scope_reaches_the_payload_end_to_end(demo, tmp_path):
    """The wiring, from the parameter to the aggregation, on data that actually
    has a 0DTE round trip."""
    from optjournal.state import ServeConfig, build_state

    db = tmp_path / "state.db"
    with write(db) as conn:
        ingest_file(conn, demo)

    cfg = ServeConfig(Home(db, demo.parent), query_id=None)
    everything = build_state(cfg)
    scoped = build_state(cfg, trade_type="odte")

    assert everything["trade_type"] == "all"
    assert scoped["trade_type"] == "odte"
    assert build_state(cfg, trade_type="ODTE")["trade_type"] == "odte", (
        "the key's case is the query string's, not the scope's")

    assert scoped["stats"]["total_trades"] < everything["stats"]["total_trades"]
    assert scoped["stats"]["closes"] == 1
    assert len(scoped["strategies"]) < len(everything["strategies"])
    assert set(scoped["months"]) < set(everything["months"])

    # Tabs with no filter bar must not move: a tab whose numbers change with a
    # control it does not display leaves the reader nothing to explain it with.
    assert scoped["annual"] == everything["annual"]
    assert scoped["monthly"] == everything["monthly"]
    assert scoped["annual_total"] == everything["annual_total"], (
        "the Annual table's total row must not follow a filter that tab does "
        "not show, or it drops below the sum of its own rows"
    )
    assert scoped["positions"] == everything["positions"]
    assert scoped["odte"] == everything["odte"]

    # The reconciliation the Annual table invites must survive an active filter.
    assert sum(y["total_trades"] for y in scoped["annual"]) == (
        scoped["annual_total"]["total_trades"]
    )


# ------------------------------------------------------------- per-fill P&L


def test_every_month_reconciles_with_the_statement(conn):
    """Net P&L and commission are what IBKR booked, month by month: the sums of
    the statement's own `fifo_pnl_realized_base` and `ib_commission_base` over
    the month's option fills, the commission as the cost IBKR states negative.
    Every month in range, the empty ones included, so a figure that moved a
    fill's money into another month fails both."""
    from optjournal import clock
    from optjournal.scope import month_range

    months = month_range(conn, clock.today())
    assert len(months) > 12, "the demo spans more than a year of months"
    for month in months:
        pnl, commission = conn.execute(
            "SELECT COALESCE(SUM(fifo_pnl_realized_base), 0),"
            " COALESCE(SUM(ib_commission_base), 0) FROM trades"
            " WHERE asset_category = 'OPT' AND trade_date LIKE ?", (f"{month}%",),
        ).fetchone()
        s = month_stats(conn, month)
        assert s.net_pnl.base == pytest.approx(pnl, abs=1e-9), month
        assert s.commissions.base == pytest.approx(-commission, abs=1e-9), month


def test_a_partial_close_is_money_and_an_outcome_on_its_day(conn):
    """The demo sells 3 puts and buys back 1. IBKR books realised P&L on that
    fill, so its month and its Calendar day carry it, and it is a close, a win,
    while the contract stays open. The precondition first proves the data really
    holds that case. Without it, this test would pass on an archive where every
    close is total."""
    (partial,) = [e for e in build_history(conn, asset_category="OPT").open
                  if e.close_fills and e.realized_pnl.base]
    month = month_stats(conn, "2026-02")
    assert month.total_trades == 1, "the buyback is the month's one fill"
    assert month.net_pnl.base == pytest.approx(partial.realized_pnl.base)
    assert (month.closes, month.wins, month.losses) == (1, 1, 0)
    assert month.largest_win.base == pytest.approx(partial.realized_pnl.base)
    (day,) = month.days
    assert (day.day, day.trades) == ("2026-02-11", 1)
    assert day.realized.base == pytest.approx(partial.realized_pnl.base)


def test_money_lands_on_the_day_of_each_fill(conn):
    """Money and activity both stay on fill days, so a day with no closing fill
    carries none, and a round trip opened and closed in one day sits whole on it."""
    days = {d.day: d for d in month_stats(conn, None).days}
    # The 0DTE round trip opened and closed on 2026-01-16; the whole outcome
    # sits on that day and equals the episode's own figure.
    report = build_history(conn, asset_category="OPT")
    zero_dte = next(e for e in report.closed if e.is_odte)
    assert days["2026-01-16"].realized.base == pytest.approx(
        zero_dte.realized_pnl.base
    )
    # And nothing realised sits on any day without a closing fill.
    closing_days = {r[0] for r in conn.execute(
        "SELECT DISTINCT trade_date FROM trades"
        " WHERE asset_category = 'OPT' AND open_close LIKE '%C%'")}
    assert closing_days < set(days), "some day holds only opening fills"
    for day, bucket in days.items():
        if day not in closing_days:
            assert bucket.realized.base == 0, day


def test_stock_pnl_keeps_ibkrs_per_fill_realisation(conn):
    """Each share lot sold is realised when it is sold, so the stock figure is
    the plain sum of per-fill realisation, attributed to the sale's own month,
    even though a stock episode may never be "closed" in the options sense.
    """
    booked = conn.execute(
        "SELECT SUM(COALESCE(fifo_pnl_realized_base, 0)) AS s FROM trades"
        " WHERE asset_category = 'STK'"
    ).fetchone()["s"]
    stats = month_stats(conn, None, asset_category="STK")
    assert stats.net_pnl.base == pytest.approx(booked)
    assert stats.net_pnl.base > 0, "the scripted stock round trip is a win"
    sale_month = month_stats(conn, "2025-09", asset_category="STK")
    assert sale_month.net_pnl.base == pytest.approx(booked), (
        "stock realisation lands in the month the lot was sold"
    )


# ------------------------------------------------------------- net liquidity


def test_equity_summaries_are_ingested_with_the_long_short_fallback(conn):
    """One NAV row per month end, and the split-field fallback is exercised.

    The demo deliberately emits `stockLong`/`stockShort` instead of a single
    `stock` attribute, so a regression in the combined-field fallback shows
    up here as a NULL stock component through the real pipeline.
    """
    rows = conn.execute(
        "SELECT * FROM equity_summaries ORDER BY report_date"
    ).fetchall()
    assert len(rows) == 14, "one row per month of the demo period"
    for row in rows:
        assert row["stock_base"] is not None, "long/short fallback failed"
        assert row["total_base"] == pytest.approx(
            row["cash_base"] + row["stock_base"] + row["options_base"]
        ), "NAV components must sum to the total they were generated from"


def test_the_snapshots_rows_and_cash_add_up_to_its_net_liquidation(conn):
    """The allocation's promise, held on the demo as on a real statement: the
    snapshot's rows, valued in base, plus its month-end cash are its NAV, and so
    every share of it, cash included, sums to 100%."""
    from optjournal.nav import allocation_data

    allocation = allocation_data(conn)
    rows = allocation["rows"]
    assert allocation["cash"] is not None and allocation["nav"] is not None
    assert sum(row["net"] for row in rows) + allocation["cash"] == pytest.approx(
        allocation["nav"])
    assert sum(row["share"] for row in rows) + allocation["cash_share"] == pytest.approx(1)


def test_gain_pct_of_net_liq_uses_the_nav_at_the_periods_end(conn):
    everything = month_stats(conn, None)
    assert everything.net_liq_base is not None
    assert everything.net_liq_date == "2026-02-27", "TO_DATE caps the last row"
    assert everything.gain_pct_of_net_liq == pytest.approx(
        everything.net_pnl.base / everything.net_liq_base * 100.0
    )
    # A month period reads its own month-end NAV, not the latest overall.
    october = month_stats(conn, "2025-10")
    assert october.net_liq_date == "2025-10-31"
    # A NAV-less database yields None, not zero, because unavailable is not broke:
    # a 0 would print "Gain % of Net Liq: 0.0%", a wrong answer rather than none.
    from optjournal.state import ServeConfig, build_state

    db = Path(conn.execute("PRAGMA database_list").fetchone()[2]).parent / "bare.db"
    connect_migrated(db).close()
    stats = build_state(ServeConfig(Home(db, db.parent / "raw"), query_id=None))["stats"]
    assert (stats["net_liq_base"], stats["gain_pct_of_net_liq"]) == (None, None)


# ------------------------------------------------------------------ equities


def test_the_equities_selection_switches_category_and_reaches_no_further(conn,
                                                                  demo, tmp_path):
    """`type=equities` swaps the category for the filter-bar views only."""
    from optjournal.state import ServeConfig, build_state

    cfg = ServeConfig(Home(tmp_path / "demo.db", demo.parent), query_id=None)
    plain = build_state(cfg)
    stk = build_state(cfg, trade_type="equities")

    assert stk["trade_type"] == "equities"
    assert stk["stats"]["asset_category"] == "STK"
    assert stk["stats"]["total_trades"] == 3
    assert all(o["asset_category"] == "STK" for event in stk["strategies"]
               for o in event["orders"])
    assert set(stk["months"]) == {"2025-04", "2025-09", "2025-11"}
    # Pinned to the journal's home category: no filter bar on these tabs.
    for key in ("annual", "annual_total", "monthly", "odte", "positions",
                "history"):
        assert stk[key] == plain[key], f"{key} must not follow the control"
    # Offerability is derived from the data, not asserted in markup.
    (equities,) = [t for t in plain["trade_types"] if t["key"] == "equities"]
    assert equities["offerable"] and equities["note"].startswith("Show the 3 stock fills")


def test_each_trade_type_and_costs_option_says_whether_it_can_be_pressed(demo, tmp_path):
    """A choice is offerable when it is the default or narrows to at least one fill:
    Equities by the journal's stock fills, 0DTE by its 0DTE round trips, each Costs
    category by its fills. Decided by the server, so the page asserts none of it."""
    from optjournal.state import ServeConfig, build_state

    db = tmp_path / "state.db"
    with write(db) as conn:
        ingest_file(conn, demo)
    cfg = ServeConfig(Home(db, demo.parent), query_id=None)

    def offered(state):
        return ({t["key"]: t["offerable"] for t in state["trade_types"]},
                {o["key"]: o["offerable"] for o in state["broker_costs"]["options"]})

    assert offered(build_state(cfg)) == (
        {"all": True, "equities": True, "odte": True},
        {"OPT": True, "STK": True, "CASH": True, "0DTE": True})
    # Without its stock fills and its 0DTE round trip, those choices go dark, and
    # the default stays pressable.
    with write(db) as conn:
        conn.execute("DELETE FROM trades WHERE asset_category IN ('STK', 'CASH')"
                     " OR (asset_category = 'OPT' AND substr(trade_date, 1, 10) ="
                     " substr(expiry, 1, 10))")
    state = build_state(cfg)
    assert offered(state) == (
        {"all": True, "equities": False, "odte": False},
        {"OPT": True, "STK": False, "CASH": False, "0DTE": False})


# ------------------------------------------------------- synthetic option bars

#: The real close of each underlying on each day the demo's statement first
#: states a price for one of its options, but `_NO_CLOSE`'s. Settled history, so
#: it stays here, while the contracts and their prices come from the statement
#: the demo writes: the check is of the demo's strikes against the market the
#: chart draws.
_REAL_CLOSE = {
    ("NVDA", "2025-05-12"): 123.00,
    ("NVDA", "2025-07-09"): 162.88, ("NVDA", "2025-09-08"): 168.31,
    ("NVDA", "2026-01-27"): 188.52, ("SPY", "2025-03-05"): 583.06,
    ("SPY", "2025-10-20"): 671.30, ("SPY", "2025-11-17"): 665.67,
    ("SPY", "2026-01-08"): 689.51, ("SPY", "2026-01-16"): 691.66,
    ("SPY", "2026-02-27"): 685.99,
}


#: The days the demo prices an option on whose real close is not on record here,
#: so their check is skipped rather than run against a figure from memory.
_NO_CLOSE = {("NVDA", "2025-01-14")}


def _scripted_options() -> list[tuple[str, str, str, float, float, str, float]]:
    """Each option the demo's statement holds, at the first price it states for
    it: (symbol, underlying, stamp, price, strike, right, years to expiry). A
    contract the statement never trades is priced by its position's mark."""
    from datetime import datetime

    from optjournal import ibkr
    from optjournal.clock import MARKET_TZ
    from optjournal.statement import read_reply

    (block,) = read_reply(build_demo_statement().encode(), expect=ibkr.ACTIVITY,
                          source="the demo statement").blocks
    first: dict[str, tuple[str, float, float | None, str | None, str | None, str | None]] = {}
    for fill in sorted((f for f in block.fills if f.asset_category == ibkr.OPT),
                       key=lambda f: f.date_time or f.trade_date):
        first.setdefault(fill.symbol, (fill.date_time or f"{fill.trade_date} 16:00:00",
                                       fill.trade_price, fill.strike, fill.put_call,
                                       fill.expiry, fill.underlying_symbol))
    for held in block.positions:
        if held.asset_category == ibkr.OPT:
            first.setdefault(held.symbol, (f"{held.report_date} 16:00:00", held.mark_price,
                                           held.strike, held.put_call, held.expiry,
                                           held.underlying_symbol))
    year_s = 365 * 86400
    return [(symbol, str(under), stamp, float(price), float(strike or 0), str(right),
             (datetime.fromisoformat(f"{expiry} 16:00:00").replace(tzinfo=MARKET_TZ)
              - datetime.fromisoformat(stamp).replace(tzinfo=MARKET_TZ)).total_seconds()
             / year_s)
            for symbol, (stamp, price, strike, right, expiry, under) in first.items()]


@pytest.mark.parametrize(
    ("symbol", "underlying", "stamp", "price", "strike", "right", "years"),
    [pytest.param(*option, id="".join(option[0].split()), marks=[pytest.mark.skip(
        reason=f"no real {option[1]} close on record for {option[2][:10]}")]
        if (option[1], option[2][:10]) in _NO_CLOSE else [])
     for option in _scripted_options()])
def test_every_scripted_option_is_priceable_against_the_real_market(
    symbol, underlying, stamp, price, strike, right, years
):
    """A demo premium must be above intrinsic at the real spot for its own date.

    Below intrinsic there is no volatility that reproduces the price, so the vol
    solve refuses it, and the contract loses its band, its effective delta and
    its modelled P&L. The demo exists to exercise paths the real account cannot,
    so a contract that cannot be priced exercises nothing.
    """
    from optjournal.blackscholes import implied_vol

    day = stamp[:10]
    spot = _REAL_CLOSE.get((underlying, day))
    assert spot is not None, f"no real {underlying} close for {day}, when {symbol} is priced"
    intrinsic = max(0.0, (strike - spot) if right == "P" else (spot - strike))
    assert price > intrinsic, (
        f"{symbol} is priced at {price} on {day} when {spot} spot makes it worth "
        f"{intrinsic:.2f} at once; no volatility can produce that"
    )
    vol = implied_vol(price, spot, strike, years, right)
    assert vol is not None, f"{symbol} has no implied vol on {day}"
    assert 0.01 < vol < 3.0, f"{symbol} implies an absurd {vol:.1%} vol"


def _with_underlying(conn, symbol="SPY", closes=((0, 690.0),)):
    """Store a daily underlying series at given (day offset, close) pairs, each at
    its session's open as a daily bar is stored."""
    from datetime import timedelta

    from optjournal.bars import upsert_bars
    from optjournal.clock import midnight, session_open
    from optjournal.marketdata import Bar
    from optjournal.synthetic import UNDERLYING_CONID

    bars = [
        Bar(ts=session_open(midnight(date(2026, 1, 5) + timedelta(days=offset))),
            open=close, close=close)
        for offset, close in closes
    ]
    upsert_bars(conn, conid=UNDERLYING_CONID[symbol], symbol=symbol,
                bar_size="1d", source="yahoo", bars=bars)


def test_synthetic_bars_reprice_the_statements_own_anchor(conn):
    """The property that makes computed bars trustworthy rather than decorative.

    Vol is solved from a price the statement itself states, and the bar for that
    same session carries that price verbatim, so the series the chart draws
    passes through the figure the journal reports. A generator that assumed a
    plausible vol instead would mark positions at values contradicting the
    realised P&L printed beside them.
    """
    from optjournal.bars import close_series
    from optjournal.blackscholes import implied_vol
    from optjournal.clock import epoch_et, et_day
    from optjournal.demo import write_demo_bars
    from optjournal.synthetic import UNDERLYING_CONID

    _with_underlying(conn, "SPY", [(n, 690.0 - n) for n in range(40)])
    assert write_demo_bars(conn) > 0, "no bars written for a priceable contract"

    # The partial-close SPY 590 put: opened 2026-01-08 at 7.20.
    leg = conn.execute(
        "SELECT conid, first_fill_at, avg_price FROM trade_legs"
        " WHERE symbol = 'SPY   260417P00590000' ORDER BY first_fill_at LIMIT 1"
    ).fetchone()
    option = close_series(conn, str(leg["conid"]), bar_size=BarSize.DAILY)
    assert option, "the contract got no bars"

    anchor_day = et_day(epoch_et(leg["first_fill_at"]))
    priced = {et_day(stamp): close for stamp, close in option}
    assert priced[anchor_day] == pytest.approx(abs(float(leg["avg_price"])), abs=0.01), (
        "the session the statement priced does not carry the statement's price"
    )

    spots = {
        et_day(stamp): close
        for stamp, close in close_series(
            conn, UNDERLYING_CONID["SPY"], bar_size=BarSize.DAILY
        )
    }
    for stamp, close in option[:5]:
        vol = implied_vol(close, spots[et_day(stamp)], 590.0, 0.27, "P")
        assert vol is not None, f"a generated bar at {close} cannot be solved back"


def test_a_synthetic_bar_solves_back_to_the_vol_it_was_priced_at(conn):
    """The demo prices a bar the way the replay model reads one, at its session's
    close with the model's year (`clock.session_close`, `clock.YEAR_S`), so the
    vol a bar solves back to is the vol the demo drew it at, to within the cent its
    price is rounded to. Priced on any other clock, the replay's band would show a
    vol path the demo never drew."""
    from optjournal.bars import close_series
    from optjournal.blackscholes import implied_vol
    from optjournal.clock import YEAR_S, epoch_et, et_day, expiry_epoch, session_close
    from optjournal.demo import _session_vol, write_demo_bars
    from optjournal.synthetic import UNDERLYING_CONID

    _with_underlying(conn, "SPY", [(n, 690.0 - n) for n in range(40)])
    write_demo_bars(conn)
    leg = conn.execute(
        "SELECT conid, first_fill_at, avg_price FROM trade_legs"
        " WHERE symbol = 'SPY   260417P00590000' ORDER BY first_fill_at LIMIT 1"
    ).fetchone()
    expiry = expiry_epoch("2026-04-17")
    spots = {et_day(stamp): close for stamp, close in close_series(
        conn, UNDERLYING_CONID["SPY"], bar_size=BarSize.DAILY)}
    anchor = epoch_et(leg["first_fill_at"])
    base = implied_vol(abs(float(leg["avg_price"])), spots[et_day(anchor)], 590.0,
                       (expiry - anchor) / YEAR_S, "P")
    bars = close_series(conn, str(leg["conid"]), bar_size=BarSize.DAILY)[1:8]
    assert base is not None and bars, "premise: the anchor solved and bars followed it"
    for stamp, close in bars:
        # The vol path the demo draws has no public reader.
        drawn = _session_vol(base, et_day(stamp))
        solved = implied_vol(close, spots[et_day(stamp)], 590.0,
                             (expiry - session_close(stamp)) / YEAR_S, "P")
        assert solved == pytest.approx(drawn, abs=2e-4), et_day(stamp)


def test_the_generated_vol_steps_between_sessions(conn):
    """On real data the vol input is re-solved from each session's own close, so
    the band steps. A single vol held flat across a window would draw a smooth
    cone the real journal never produces, and the demo would misrepresent the
    feature it exists to show.
    """
    from optjournal.bars import close_series
    from optjournal.demo import write_demo_bars

    # A FLAT underlying, so any variation in the option's price can only come
    # from the vol input rather than from spot moving.
    _with_underlying(conn, "SPY", [(n, 690.0) for n in range(40)])
    write_demo_bars(conn)
    conid = conn.execute(
        "SELECT conid FROM trade_legs WHERE symbol = 'SPY   260417P00590000'"
        " LIMIT 1"
    ).fetchone()["conid"]
    closes = [close for _stamp, close in close_series(conn, str(conid), bar_size=BarSize.DAILY)]
    assert len(closes) > 5, "too few bars to judge"
    # Decay alone would make this monotonic; stepping vol must break that.
    falling = all(b <= a for a, b in zip(closes, closes[1:], strict=False))
    assert not falling, "the vol input never changed between sessions"


def test_a_synthetic_close_on_expiry_day_is_intrinsic(conn):
    """A daily option close is the 16:00 price, which is how the replay model
    reads it, so on its own expiry session it has no time left and is worth its
    intrinsic value. Priced from the session's opening stamp instead, it would
    carry hours of time value the model then solves into a wrong vol."""
    from optjournal.bars import close_series
    from optjournal.clock import et_day
    from optjournal.demo import write_demo_bars

    # High enough at the 2026-01-08 anchor for its 7.20 premium to solve, then
    # 10 dollars under the strike by the 2026-04-17 expiry (offset 102).
    _with_underlying(conn, "SPY", [(n, 690.0 if n < 60 else 580.0) for n in range(110)])
    write_demo_bars(conn)
    conid = conn.execute(
        "SELECT conid FROM trade_legs WHERE symbol = 'SPY   260417P00590000' LIMIT 1"
    ).fetchone()["conid"]
    closes = {et_day(stamp): close
              for stamp, close in close_series(conn, str(conid), bar_size=BarSize.DAILY)}
    assert closes["2026-04-17"] == pytest.approx(10.0, abs=0.005)


def test_synthetic_bars_are_stamped_where_their_underlying_is(conn):
    """At the session's open, where every daily bar is stored whatever the source
    stamped it, so the replay pairs a computed close with its session's spot as it
    pairs a fetched one.
    """
    from datetime import datetime

    from optjournal.clock import MARKET_TZ
    from optjournal.demo import write_demo_bars

    _with_underlying(conn, "SPY", [(n, 690.0 - n) for n in range(40)])
    write_demo_bars(conn)
    rows = conn.execute(
        "SELECT ts FROM price_bars WHERE source = 'synthetic' LIMIT 20"
    ).fetchall()
    assert rows, "no synthetic bars to check"
    for row in rows:
        local = datetime.fromtimestamp(int(row["ts"]), MARKET_TZ)
        assert (local.hour, local.minute) == (9, 30), (
            f"stamped {local:%H:%M} ET, not at the open"
        )


def test_synthetic_bars_are_reproducible(conn):
    """`optjournal demo` must produce the same journal twice. The vol jitter is
    hashed from the calendar day rather than drawn from `random` for exactly this
    reason, or every re-run would move the band and no chart in the demo could be
    compared with itself.
    """
    from optjournal.demo import write_demo_bars

    _with_underlying(conn, "SPY", [(n, 690.0 - n) for n in range(40)])
    write_demo_bars(conn)
    first = conn.execute(
        "SELECT conid, ts, close FROM price_bars WHERE source = 'synthetic'"
        " ORDER BY conid, ts"
    ).fetchall()
    conn.execute("DELETE FROM price_bars WHERE source = 'synthetic'")
    conn.commit()
    write_demo_bars(conn)
    second = conn.execute(
        "SELECT conid, ts, close FROM price_bars WHERE source = 'synthetic'"
        " ORDER BY conid, ts"
    ).fetchall()
    assert first, "nothing generated"
    assert [tuple(r) for r in first] == [tuple(r) for r in second]


@pytest.mark.parametrize(("account", "source_file", "real"), [
    ("U1234567", "activity-demo-20260227T000000Z.xml", True),
    (DEMO_ACCOUNT, "activity-renamed.xml", False),
], ids=["real-account-demo-name", "demo-account-other-name"])
def test_the_demo_and_its_bars_call_the_same_journal_real(tmp_path, account, source_file,
                                                          real):
    """Real means a statement for an account that is not the demo's, wherever it is
    asked. A file name says nothing: a real statement named like the demo's would
    otherwise let computed bars into a real journal."""
    from optjournal.demo import write_demo_bars

    db = tmp_path / "journal.db"
    conn = connect_migrated(db)
    add_statement(conn, source_file=source_file, account_id=account)
    conn.commit()
    refused = []
    for guard in (lambda: assert_not_real(tmp_path / "scratch", db),
                  lambda: write_demo_bars(conn)):
        try:
            guard()
        except ValueError:
            refused.append(True)
        else:
            refused.append(False)
    conn.close()

    assert refused == [real, real]


def test_a_rerun_replaces_the_demo_and_keeps_the_real_underlying_series(conn):
    """Trades dedupe on identifiers the generator derives deterministically, so a
    changed contract arrives under an existing trade_id and the insert is a no-op.
    Without the reset the database keeps describing a statement it was not built
    from, an old strike surviving beside a snapshot of the new one.

    The underlying series must survive: it is real market history that cost
    network requests, and re-fetching it is the expensive part of a rebuild.
    """
    from optjournal.demo import reset_demo_rows, write_demo_bars

    _with_underlying(conn, "SPY", [(n, 690.0 - n) for n in range(40)])
    write_demo_bars(conn)
    before = conn.execute(
        "SELECT COUNT(*) AS n FROM price_bars WHERE source = 'yahoo'"
    ).fetchone()["n"]
    assert before > 0 and conn.execute(
        "SELECT COUNT(*) AS n FROM trades WHERE account_id = ?", (DEMO_ACCOUNT,)
    ).fetchone()["n"] > 0

    reset_demo_rows(conn)
    for table in ("trades", "position_snapshots", "statements"):
        left = conn.execute(
            f"SELECT COUNT(*) AS n FROM {table} WHERE account_id = ?",
            (DEMO_ACCOUNT,),
        ).fetchone()["n"]
        assert left == 0, f"{table} kept demo rows a re-ingest would not replace"
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM price_bars WHERE source = 'yahoo'"
    ).fetchone()["n"] == before, "the real underlying history was thrown away"
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM price_bars WHERE source = 'synthetic'"
    ).fetchone()["n"] == 0, "stale computed bars survived a rebuild"


def test_a_rerun_clears_every_table_a_statement_fills_and_keeps_another_account(conn):
    """Which tables a statement fills is read from the schema's foreign keys, so a
    rebuild clears the demo's rows from one added later too, and the file rows
    the demo's statements were the last to describe. Another account's rows, and
    what a reader wrote, stay."""
    from optjournal.demo import reset_demo_rows

    add_statement(conn, source_file="activity-demo.xml", account_id=DEMO_ACCOUNT)
    add_statement(conn, source_file="activity-real.xml", account_id="U7654321")
    conn.execute("CREATE TABLE later_section (account_id TEXT NOT NULL,"
                 " source_file TEXT NOT NULL REFERENCES source_files(source_file))")
    conn.executemany("INSERT INTO later_section VALUES (?, ?)", [
        (DEMO_ACCOUNT, "activity-demo.xml"), ("U7654321", "activity-real.xml")])
    conn.execute("INSERT INTO journal_entries (account_id, anchor_order_id, created_at,"
                 " updated_at) VALUES (?, 't:1', 'now', 'now')", (DEMO_ACCOUNT,))

    reset_demo_rows(conn)
    assert [tuple(r) for r in conn.execute("SELECT * FROM later_section")] == [
        ("U7654321", "activity-real.xml")]
    assert [r[0] for r in conn.execute("SELECT source_file FROM source_files")] == [
        "activity-real.xml"]
    assert conn.execute("SELECT COUNT(*) FROM journal_entries").fetchone()[0] == 1


def test_every_demo_replay_carries_a_band_and_an_effective_delta(demo, tmp_path):
    """Every replay the demo draws carries its band.

    Both the payload contract and the rendered checks hold markup to the
    payload, so an empty band satisfies every one of them: nothing drawn, nothing
    to draw, no complaint. A replay with no band, no effective delta and no
    modelled P&L passes them all, and the demo exists precisely to exercise what
    the real account cannot.

    Asserted absolutely rather than conditionally because the demo's data is
    fixed: every contract it scripts is priceable against the real underlying
    series (see the parametrized test above), so a replay without a band means
    something upstream stopped working rather than data being unavailable.
    """
    from optjournal.demo import write_demo_bars
    from optjournal.state import ServeConfig, build_state

    db = tmp_path / "replays.db"
    with write(db) as conn:
        ingest_file(conn, demo)
        _with_underlying(conn, "SPY", [(n, 690.0 - n * 0.5) for n in range(60)])
        _with_underlying(conn, "NVDA", [(n, 190.0 - n * 0.4) for n in range(60)])
        assert write_demo_bars(conn) > 0, "no option bars generated"

    state = build_state(ServeConfig(Home(db, tmp_path / "demo"), query_id=None))
    replays = state.get("replays") or {}
    assert replays, "no replays in the payload at all"

    blank = sorted(
        key for key, replay in replays.items()
        if replay.get("points") and not (replay.get("band") and replay.get("marks"))
    )
    assert not blank, (
        f"{len(blank)} of {len(replays)} replays draw a price line and nothing "
        f"modelled on it: {blank}"
    )
    compared = 0
    for key, replay in replays.items():
        # A replay outside this fixture's fabricated underlying window has no
        # points and so nothing to compare. The assertion above already covers
        # the case that matters, which is points WITHOUT a band.
        band, marks = replay.get("band") or [], replay.get("marks") or []
        if not band or not marks:
            continue
        compared += 1
        assert band[-1][0] == marks[-1][0], (
            f"{key}: band ends at {band[-1][0]}, marks run to {marks[-1][0]}"
        )
    assert compared, "nothing was actually compared"



# ------------------------------------------------------------------ watchlist
#
# Three seeded symbols give `serve --demo` a Watchlist tab with rows in it, and the
# barren one is the interesting one: it is the state of a watched symbol whose
# bars have not arrived.


def test_the_demo_seeds_watched_symbols_and_a_rerun_adds_none(conn):
    """Three rows, and re-running the generator must not disturb them.

    Additive, and outside `reset_demo_rows` on purpose: `watchlist` is the
    user-input table and has no account column to scope a delete by, so a re-run
    that rewrote it could remove a symbol or blank a note a reader typed into their
    own demo database. The cost is that a change to the seeded notes does not reach
    a database already holding these rows, which is stated in the function's
    docstring rather than discovered.
    """
    from optjournal.demo import DEMO_WATCHLIST, write_demo_watchlist

    assert write_demo_watchlist(conn) == len(DEMO_WATCHLIST) == 3
    stored = [str(r["symbol"]) for r in conn.execute(
        "SELECT symbol FROM watchlist ORDER BY symbol")]
    assert stored == ["NVDA", "SPY", "ZZZDEMO"], (
        "NVDA and SPY are the only symbols whose real underlying series the demo "
        "holds, so they are the only two that can produce an indicator offline"
    )

    conn.execute("UPDATE watchlist SET note = 'mine' WHERE symbol = 'NVDA'")
    conn.commit()
    assert write_demo_watchlist(conn) == 0, "a re-run inserted a duplicate"
    assert conn.execute(
        "SELECT note FROM watchlist WHERE symbol = 'NVDA'"
    ).fetchone()["note"] == "mine", "a re-run overwrote a note the reader typed"


def test_a_seeded_symbol_is_stamped_as_a_typed_one_is(conn, clock):
    """Seeded through the watchlist's own writer, like the write-ups through
    `cards.file_entry`, so a seeded row holds the stored stamp of the moment it was
    seeded rather than an `added_at` format of the demo's own."""
    from datetime import UTC, datetime

    from optjournal.demo import write_demo_watchlist

    clock["t"] = datetime(2026, 10, 21, 18, 0, tzinfo=UTC)
    write_demo_watchlist(conn)
    assert {r["added_at"] for r in conn.execute("SELECT added_at FROM watchlist")} == {
        "2026-10-21T18:00:00+00:00"}


def test_the_barren_demo_symbol_reports_nothing_rather_than_zero(conn):
    """Every derived figure absent, every count a real number.

    ZZZDEMO holds no bars and never will, because the source answers HTTP 404 for
    both its chart and its quote, so `optjournal bars` cannot populate it the way
    it populates NVDA and SPY. That is what keeps one dash-with-a-reason row on
    screen beside populated ones instead of the tab looking uniformly full.

    Note what this does NOT assert: that the other two rows carry indicators. On a
    fresh demo `price_bars` is empty (the real NVDA and SPY history arrives only
    once `optjournal bars` has run against the demo database), so no test may
    assume a populated figure here.
    """
    from optjournal.demo import write_demo_watchlist
    from optjournal.watchlist import watchlist_data

    write_demo_watchlist(conn)
    row = next(r for r in watchlist_data(conn, []) if r["symbol"] == "ZZZDEMO")

    for key in (
        "last", "change_1d", "change_5d", "realised_vol", "expected_move_5d",
        "bx_daily", "bx_daily_delta", "bx_bucket", "bx_weekly", "bx_weekly_week",
        "bx_weekly_sessions", "rv_rank", "rv_rank_low", "rv_rank_high",
        "rv_rank_band", "closes_through",
    ):
        assert row[key] is None, f"{key} is {row[key]!r} on a symbol with no bars"
    assert (row["closes"], row["rv_rank_windows"]) == (0, 0), (
        "the counts are what explain each dash, so they are zeroes rather than "
        "Nones -- 'no sessions stored' is itself a measurement"
    )
    assert row["note"], "the seeded row carries a note, which the panel renders"


def test_the_demo_seeds_write_ups_without_making_every_card_complete(conn):
    """The journal layer needs rendered state, and needs the EMPTY state too.

    Without a seeded entry, `serve --demo` draws nine cards all reading "not
    written up" and the badge, the form and the adherence vocabulary are rendered
    by nothing that runs. With every card written up, the badge that says a
    decision has NOT been thought about (the state most cards are in for any real
    reader) is the one that never appears.

    Anchors are checked against the cards rather than trusted: `DEMO_JOURNAL`
    names positions in the order of the cards' anchors precisely because the ids
    are derived from a hash, and a seed pointing at no fill would be an entry no
    card can ever show.
    """
    from optjournal import journal
    from optjournal.demo import DEMO_JOURNAL, write_demo_journal

    written = write_demo_journal(conn)
    assert written == len(DEMO_JOURNAL)

    from optjournal.cards import shown

    entries = journal.entries(conn)
    assert len(entries) == len(DEMO_JOURNAL)
    for (account, filed), entry in entries.items():
        assert account == DEMO_ACCOUNT
        assert entry.underlying_symbol and entry.opened_on, (
            "the entry cannot say which decision it belongs to"
        )
        assert filed.startswith("t:"), (
            f"{filed} is filed the released way, not as the endpoint files a card's "
            "first write-up, so the demo never draws a row the endpoint writes")
    # Filed under an anchor a decision has: a note filed under a key no card
    # holds shows only as an orphan.
    assert shown(conn, Books(conn)).orphans == [], (
        "a seeded write-up is filed under an order no decision is anchored on"
    )

    # One reviewed and one not, so both halves of the form have rendered state.
    reviewed = [e for e in entries.values() if e.values["exit_trigger"]]
    assert len(reviewed) == 1, "the close review has no seeded example"
    assert reviewed[0].values["followed_target"] in journal.ADHERENCE
    # Reviewed on the card it describes, a long call closed at a loss.
    from optjournal import ibkr
    from optjournal.stored import orders
    from optjournal.strategies import position_groups
    books = Books(conn)
    (anchor,) = [a for a, e in shown(conn, books).entries.items() if e.values["exit_trigger"]]
    (card,) = [c for c in position_groups(books[ibkr.OPT].campaigns, orders(conn, ibkr.OPT),
                                          marks={}) if c.anchor == anchor]
    pnl = card.realized_pnl
    assert (card.opening.shape, pnl is not None and pnl.base < 0) == ("Long call", True)
    plan = reviewed[0].values["plan_target"] + reviewed[0].values["plan_invalidation"]
    assert ("debit" in plan, "credit" in plan) == (True, False), (
        "the plan is not one for a call bought for a debit")

    # And most cards stay un-written: the state a real journal is mostly in.
    lifecycles = conn.execute(
        "SELECT COUNT(DISTINCT ib_order_id) AS n FROM trades"
    ).fetchone()["n"]
    assert len(entries) < lifecycles / 2, (
        "the demo writes up too many decisions to show the un-written badge"
    )


def test_re_running_the_demo_never_overwrites_a_seeded_write_up(conn):
    """`journal.save` MERGES, so a second run could rewrite a sentence.

    The demo database is a place readers poke at, and this is the user-input
    table, the same argument that makes `write_demo_watchlist` add only what is absent and
    keeps `reset_demo_rows` off both tables.
    """
    from optjournal import journal
    from optjournal.demo import write_demo_journal

    write_demo_journal(conn)

    key = sorted(journal.entries(conn))[0]
    assert key.account_id == DEMO_ACCOUNT
    journal.save(conn, key, values={"plan_target": "what the reader typed"},
                 underlying_symbol=None, opened_on=None)

    assert write_demo_journal(conn) == 0, "a re-run created a second entry"
    kept = journal.entry_for(conn, key)
    assert kept.values["plan_target"] == "what the reader typed", (
        "the re-run overwrote a note the reader had written"
    )


def test_re_running_the_demo_on_a_released_seed_adds_no_second_row(conn):
    """A release seeded each write-up under its card's order id, and
    opening the journal files each under the fill that id named. A re-run has
    to see those cards as written: a second row beside each would take the card,
    and list the text the reader may have edited as unclaimed."""
    from optjournal import journal
    from optjournal.cards import journal_cards, shown
    from optjournal.db import migrate
    from optjournal.demo import write_demo_journal

    write_demo_journal(conn)
    seeded = sorted(journal.entries(conn))
    anchor_of = {c.key.filed: c.anchor for c in journal_cards(Books(conn)) if c.key}
    for _account, filed in list(journal.entries(conn)):
        conn.execute("UPDATE journal_entries SET anchor_order_id = ?"
                     " WHERE anchor_order_id = ?", (anchor_of[filed], filed))
    migrate(as_released(conn))
    assert sorted(journal.entries(conn)) == seeded

    assert write_demo_journal(conn) == 0, "a re-run filed a second row on a seeded card"
    assert sorted(journal.entries(conn)) == seeded
    assert shown(conn, Books(conn)).orphans == []


# ------------------------------------------------------------------------ build


def test_the_demo_build_is_the_journal_serve_demo_shows_and_a_rerun_seeds_once(tmp_path):
    """`demo.build` is the one route to the journal `serve --demo` opens, so it is
    built here and read back the way that server reads it: the statement's fills,
    the three watched symbols and the two write-ups all reach the page's state.
    A second build replaces the statement's rows and seeds nothing twice."""
    import contextlib
    import urllib.request

    from optjournal import web
    from optjournal.demo import DEMO_WATCHLIST, build

    out, db = tmp_path / "demo", tmp_path / "demo.db"
    built = build(out, db)
    assert built.statement.parent == out
    assert (built.option_bars, built.watched, built.journalled) == (0, 3, 2)

    with web.serve_ephemeral(db_path=db, archive_dir=out) as base:
        with urllib.request.urlopen(base + "/api/state") as reply:
            state = json.load(reply)
    assert state["collection"]["state"] == "demo"
    assert [s["file"] for s in state["statements"]] == [built.statement.name]
    assert [w["symbol"] for w in state["watchlist"]] == [s for s, _ in DEMO_WATCHLIST]
    assert len(state["journal"]["entries"]) == 2

    again = build(out, db)
    assert again.ingested.trades_inserted == built.ingested.trades_inserted == 30
    assert (again.watched, again.journalled) == (0, 0)
    with contextlib.closing(connect_migrated(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 30


def test_the_demo_journal_never_reaches_ibkr_whoever_runs_its_jobs(tmp_path, monkeypatch):
    """`optjournal sync` pointed at the demo must not fetch the real statement
    into the synthetic journal: the runner refuses a job that spends a request on
    any journal holding the demo's statement, before anything is asked."""
    from optjournal import cli, flex

    asked: list[str] = []

    def download(_token, query, *_period):
        asked.append(query)
        raise flex.FlexError("the test's IBKR answers nothing")

    monkeypatch.setattr(flex, "read_token", lambda *_a, **_k: "123456789012345")
    monkeypatch.setattr(flex, "_download", download)
    out = tmp_path / "demo"
    db = out / "journal.db"
    out.mkdir()
    write_demo_statement(out, db)
    with write(db) as conn:
        ingest_file(conn, next(out.glob("*.xml")))

    code = cli.main(["sync", "1591754", "--db", str(db), "--archive", str(out)])

    assert asked == [], "the demo asked IBKR for a statement"
    assert code == cli.EXIT_CONFIG
