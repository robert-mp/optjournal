"""The demo journal, which `optjournal demo` builds and `serve --demo` shows.

`build` archives the synthetic statement (`synthetic.py`) in a scratch archive
as a fetch archives one, ingests it, prices its option bars off the real
underlying series, and seeds the watchlist and two write-ups, so every surface of
the page has something to draw.

Nothing here may be written where real data lives: `assert_not_real` refuses an
archive holding another account's statement or a file whose header it cannot
read, and a database holding another account's statement, and the bars refuse
such a database too, because the archive is the provenance root for every report
and costs IBKR requests to rebuild. Pricing those bars is the one modelled step,
which is why this module may hold `blackscholes` and `synthetic` may not.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict

from optjournal import cards, ibkr, watchlist
from optjournal.archive import store
from optjournal.bars import (
    close_series,
    delete_synthetic,
    upsert_bars,
)
from optjournal.blackscholes import bs_price, implied_vol
from optjournal.clock import YEAR_S, epoch_et, et_day, expiry_epoch, session_close
from optjournal.config import Refused
from optjournal.db import accounts, delete_account, probe_accounts, write
from optjournal.fills import id_order
from optjournal.ingest import IngestResult, ingest_file
from optjournal.marketdata import SYNTHETIC_SOURCE, Bar, BarSize
from optjournal.statement import StatementUnreadable, read_header, read_reply
from optjournal.stored import OrderLeg, order_legs, snapshots
from optjournal.synthetic import (
    DEMO_ACCOUNT,
    QUERY_NAME,
    TO_DATE,
    UNDERLYING_CONID,
    build_demo_statement,
)


def _holds_real_statement(archive_dir: Path) -> Path | None:
    """The first file in `archive_dir` that is not the demo's statement, or None.

    Identified by the account the statement's header states, not by its filename:
    a real statement carries the broker's own account id, the demo carries
    ``DEMO_ACCOUNT``. A file whose header cannot be read counts as real, since a
    torn or garbled real statement looks no different.
    """
    if not archive_dir.is_dir():
        return None
    for path in sorted(archive_dir.glob("*.xml")):
        try:
            if read_header(path).account_id == DEMO_ACCOUNT:
                continue
        except StatementUnreadable:
            pass
        return path
    return None


def assert_not_real(archive_dir: Path, db_path: Path) -> None:
    """Refuse to write synthetic data anywhere real data lives.

    The archive is the provenance root for every report, statements are
    deduplicated by content hash, and re-fetching one costs an IBKR request
    against a lockout budget. A fake statement landing beside real ones would be
    indistinguishable from a real one after the fact.

    Scoped to the DATA rather than to a path, matching `reset_demo_rows` and
    `write_demo_bars`, so a backup, a clone or a restored copy of a real journal
    is refused wherever it sits: a directory when it holds a statement for any
    account other than the demo's, and a database when it holds a non-demo
    statement row.
    """
    intruder = _holds_real_statement(archive_dir)
    if intruder is not None:
        raise Refused(
            "demo",
            f"refusing to write demo data into {archive_dir}: it already holds "
            f"{intruder.name}, a real statement or one that cannot be read as the "
            f"demo's. Give it a separate one: `optjournal demo --out DIR`."
        )
    # Without migrating what it may refuse, and failing open: a journal with no
    # statements table yet, or none at all, has nothing real to protect, and
    # refusing it would block a legitimate fresh --db.
    if real := sorted(probe_accounts(db_path) - {DEMO_ACCOUNT}):
        raise Refused(
            "demo",
            f"refusing to ingest demo data into {db_path}: it holds statements "
            f"for real account(s) {', '.join(real)}. Give it a separate one: "
            f"`optjournal demo --db PATH`."
        )


def write_demo_statement(archive_dir: Path, db_path: Path) -> Path:
    """Archive the synthetic statement in `archive_dir` as a fetch archives one,
    and return its path.

    Named as if fetched at the midnight its period ends, so a rebuild replaces the
    file rather than adding one beside it.
    """
    assert_not_real(archive_dir, db_path)
    raw = build_demo_statement().encode()
    header = read_reply(raw, expect=ibkr.ACTIVITY, source="the demo statement").blocks[0].meta
    at = datetime(TO_DATE.year, TO_DATE.month, TO_DATE.day, tzinfo=UTC)
    return store(raw, header, archive_dir, at=at)[0]


# ---------------------------------------------------------------- option bars

def reset_demo_rows(conn) -> None:
    """Delete the demo account's rows so a re-run REPLACES rather than adds to.

    A re-ingest alone would not: trades are deduplicated on identifiers
    `synthetic` derives deterministically, so a changed script would bring the
    same trade_id under a different symbol and leave the old row, and position
    snapshots would accumulate, leaving both contracts open at once. A demo whose
    contracts contradict its own statement fails at the one thing it is for,
    being an oracle for arithmetic the real account cannot exercise.

    Scoped to ``account_id = DEMO_ACCOUNT`` rather than to a path. `securities`
    carries no account, so demo contracts there are matched by the conids the
    demo's own rows name; a database holding a real statement never gets here
    (`assert_not_real`).
    """
    conn.execute(
        "DELETE FROM securities WHERE conid IN"
        " (SELECT conid FROM trades WHERE account_id = ?"
        "  UNION SELECT conid FROM position_snapshots WHERE account_id = ?)",
        (DEMO_ACCOUNT, DEMO_ACCOUNT),
    )
    delete_account(conn, DEMO_ACCOUNT)
    # Computed bars only. The UNDERLYING series in the same table is real NVDA
    # and SPY history that cost network requests to fetch, and a changed strike
    # leaves its old conid's synthetic bars behind as orphans referenced by no
    # contract. Deleting by source keeps the two apart precisely, since nothing
    # but this module writes computed bars.
    delete_synthetic(conn)


#: Deterministic per-session variation in the solved vol, as a fraction. Without
#: it every bar prices at one vol, the band is a smooth cone and the demo
#: misrepresents the feature: on real data the vol input STEPS each session,
#: because it is re-solved from that session's own close.
#:
#: Split into a slow component and a fast one, because an uncorrelated draw per
#: session does not look like volatility -- it looks like noise, and the effective
#: delta plotted from it would jump every bar, which real IV never does: it drifts
#: in regimes over weeks. The slow term is that drift; the fast one is the session
#: jitter riding on top.
_VOL_DRIFT = 0.10
_VOL_JITTER = 0.02

#: Calendar days per drift cycle, about six weeks, so a window of a few weeks
#: sees a trend rather than a full oscillation.
_DRIFT_PERIOD = 44.0


def _session_vol(base: float, day: str) -> float:
    """`base` on a vol path that drifts slowly and jitters slightly.

    Both terms are fixed by the calendar day rather than drawn from `random`,
    because `optjournal demo` must be reproducible -- a re-run that produced
    different bars would move every band in the demo and make no chart in it
    comparable with itself.
    """
    ordinal = datetime.strptime(day, "%Y-%m-%d").toordinal()
    drift = math.sin(2 * math.pi * (ordinal % _DRIFT_PERIOD) / _DRIFT_PERIOD)
    digest = hashlib.sha1(day.encode()).hexdigest()
    jitter = (int(digest[:4], 16) / 0xFFFF) * 2 - 1     # -1.0 .. +1.0
    return max(0.01, base * (1.0 + drift * _VOL_DRIFT + jitter * _VOL_JITTER))


def _assert_demo_database(conn) -> None:
    """Refuse to compute bars into a database holding any real statement.

    Real as `assert_not_real` means it. Every bar in `price_bars` is supposed to
    be something a source really served, so a computed row in the real journal
    would break the reproducibility the archive exists to provide -- and unlike a
    fake statement it would sit there looking exactly like a fetched one.
    """
    if real := sorted(accounts(conn) - {DEMO_ACCOUNT}):
        raise Refused(
            "demo",
            "refusing to write synthetic bars into a database containing real "
            f"statements, for account(s) {', '.join(real)}. Computed bars are "
            "indistinguishable from fetched ones once stored."
        )


def _option_contracts(conn) -> list[dict]:
    """Every option contract the demo holds, with the one price that anchors it.

    The anchor is an opening fill where there is one, and the snapshot's mark
    otherwise. A snapshot-only contract has no fills anywhere -- that is what
    makes it snapshot-only -- so its mark is the only price the statement ever
    states for it, and without bars it can be priced at no point on the chart.
    """
    legs: dict[str, list[OrderLeg]] = {}
    for leg in order_legs(conn, ibkr.OPT):
        if leg.conid:
            legs.setdefault(leg.conid, []).append(leg)
    contracts = []
    for conid, filled in sorted(legs.items()):
        # A leg with no fill time sorts first, as the view sorts it.
        first = min(filled, key=lambda leg: (leg.first_fill_at is not None,
                                             leg.first_fill_at or ""))
        contracts.append({
            "conid": conid, "symbol": first.symbol,
            "underlying_symbol": first.underlying_symbol, "put_call": first.put_call,
            "strike": first.strike, "expiry": first.expiry,
            "anchor_at": min(filter(None, (leg.first_fill_at for leg in filled)), default=None),
            "report_date": None, "anchor_price": first.avg_price,
        })
    contracts += [{
        "conid": held.conid, "symbol": held.symbol,
        "underlying_symbol": held.underlying_symbol, "put_call": held.put_call,
        "strike": held.strike, "expiry": held.expiry, "anchor_at": None,
        "report_date": held.report_date, "anchor_price": held.mark_price,
    } for held in snapshots(conn) if held.asset_category == ibkr.OPT and held.conid not in legs]
    return contracts


def write_demo_bars(conn) -> int:
    """Compute the demo's option bars from its REAL underlying series.

    The demo charts genuine NVDA and SPY history, but its option symbols are
    invented, so the price source returns 404 for every one of them, and the
    expected-move band and the effective delta both solve implied vol from an
    option's own daily closes.

    Each contract is priced from ONE observation the statement itself states --
    an opening fill, or a snapshot's mark -- by solving the vol that reproduces
    it at the real spot for that day, then repricing along the real spot path.
    Deriving from the statement rather than assuming a plausible vol is what
    keeps the bars consistent with the demo's own P&L: a hand-picked 30% would
    mark positions at prices contradicting the realised figures beside them.

    A contract whose anchor cannot be solved is SKIPPED rather than defaulted.
    That is a real signal, not a nuisance: an unsolvable anchor means the
    statement's price is below intrinsic against the real underlying, which is
    the statement being wrong about the market rather than the market being
    strange: see the strike comments in `synthetic._script`.

    Daily bars only. Both consumers read the daily grid, because the source
    serves no intraday option history and the vol input therefore steps per
    session on real data too. Emitting hourly option bars here would give the
    demo a fidelity the real journal cannot have.
    """
    _assert_demo_database(conn)
    written = 0
    for contract in _option_contracts(conn):
        underlying = UNDERLYING_CONID.get(str(contract["underlying_symbol"]))
        strike, right = contract["strike"], str(contract["put_call"] or "")
        if not underlying or strike is None or right not in ("P", "C"):
            continue
        spots = close_series(conn, underlying, bar_size=BarSize.DAILY)
        expiry = expiry_epoch(contract["expiry"])
        if not spots or expiry is None:
            continue

        # A snapshot's report date names the session it describes, so its 16:00
        # ET close is the instant the mark was taken -- the same parse an expiry
        # needs, which is why both go through `clock.expiry_epoch`.
        anchor_at = epoch_et(contract["anchor_at"]) or expiry_epoch(
            contract["report_date"]
        )
        anchor_price = contract["anchor_price"]
        if anchor_at is None or anchor_price is None:
            continue
        by_day = {et_day(stamp): (stamp, close) for stamp, close in spots}
        anchored = by_day.get(et_day(anchor_at))
        if anchored is None:
            continue
        base_vol = implied_vol(
            abs(float(anchor_price)), anchored[1], float(strike),
            (expiry - anchor_at) / YEAR_S, right,
        )
        if base_vol is None:
            continue

        # The window a replay can draw: from the anchor's own session to expiry,
        # clipped to what the underlying actually holds. Starting AT the anchor
        # rather than earlier because a price before a contract was observed is
        # an extrapolation, and this journal leaves a gap as a gap.
        bars: list[Bar] = []
        for stamp, spot in spots:
            if stamp < anchored[0] or stamp > expiry:
                continue
            day = et_day(stamp)
            if stamp == anchored[0]:
                # The session the statement itself priced. Emitted verbatim
                # rather than re-derived, so the demo's own figure appears in the
                # series it charts instead of within a tolerance of it -- the
                # jitter below would otherwise move the one bar whose value is
                # not a model output at all.
                close = round(abs(float(anchor_price)), 2)
            else:
                # Priced at the session's 16:00 close, which is when the replay
                # model reads a daily option close as known, so the demo's vols
                # solve back to the ones it was built from.
                years = max(0.0, (expiry - session_close(stamp)) / YEAR_S)
                price = bs_price(
                    spot, float(strike), years, _session_vol(base_vol, day), right
                )
                close = round(max(0.01, price), 2)
            bars.append(Bar(ts=stamp, open=close, close=close))
        if bars:
            written += upsert_bars(
                conn, conid=str(contract["conid"]), symbol=str(contract["symbol"]),
                bar_size=BarSize.DAILY, source=SYNTHETIC_SOURCE, bars=bars,
            )
    return written


# ------------------------------------------------------------------ watchlist

#: What the demo watches, and why each row is here.
#:
#: NVDA and SPY because they are the only symbols whose REAL underlying series this
#: database holds: the demo's option symbols are invented, so the source answers 404
#: for every one of them, and these two names are the only ones that can produce a
#: realised vol, a rank and a B-Xtrender reading. They are the two the demo trades
#: as well, which is what makes the "what YOU hold against it" column say something
#: on this database.
#:
#: ZZZDEMO is DELIBERATELY BARREN, and it has to be a symbol the price source will
#: not answer for or it would stop being barren the first time `optjournal bars`
#: ran: probed live, it is HTTP 404 for both the chart and the quote, exactly like
#: the demo's invented option symbols. It puts the dash-with-a-reason path on
#: screen beside a populated row, and it costs one failed request per bars run,
#: reported as a failure, which is the honest price of having that row.
#:
#: Sorted last by `ORDER BY symbol`, so the populated rows lead.
DEMO_WATCHLIST: tuple[tuple[str, str], ...] = (
    ("NVDA", "demo: traded here, and the underlying series is real"),
    ("SPY", "demo: watched and traded, with no option bars a source would serve"),
    ("ZZZDEMO", "demo: no bars anywhere -- this row is what a dash looks like"),
)


#: Two write-ups for the demo, and deliberately only two: the Trades tab should
#: show a card that has been written up, a card that has been written up and
#: REVIEWED, and the rest that have not -- because "not written up" is the state
#: most cards are in for any real reader, and a demo where every card is complete
#: never shows the badge that matters.
#:
#: Keyed by POSITION in the order of the cards' anchors rather than by a literal
#: id, because the ids are derived from a hash and a change to the synthetic trades
#: would silently re-point these at nothing.
DEMO_JOURNAL: tuple[tuple[int, dict[str, str]], ...] = (
    (0, {
        "plan_target": "demo: take it off at half the credit, or on the first "
                       "green day after a gap down",
        "plan_invalidation": "demo: the short strike trades through, or the "
                            "thesis for the print stops being true",
        "entry_note": "demo: sold into elevated vol ahead of earnings, sized so a "
                      "full loss is one week of income",
    }),
    (1, {
        "plan_target": "demo: double the debit, or a week above 600",
        "plan_invalidation": "demo: half the debit gone, or a close back under 570",
        "followed_target": "na",
        "followed_invalidation": "no",
        "why_not_invalidation": "demo: it lost half the debit inside a month and I "
                                "held on for a bounce",
        "exit_trigger": "time",
        "lessons": "demo: a debit has no credit to cushion it. Take the stop when it "
                   "trades, not the week of expiry",
        "close_note": "demo: the idea was wrong early, and waiting turned the planned "
                      "loss of half the debit into three quarters of it",
    }),
)


def write_demo_journal(conn) -> int:
    """Seed the demo's write-ups. Returns how many entries were created.

    Without this, the journal layer has no rendered state anywhere: `serve --demo`
    would show every card reading "not written up", and the form, the badge and
    the adherence vocabulary would never be drawn by anything that runs.

    Written through `cards.file_entry`, not an INSERT, so the demo files a card's
    first write-up the way the endpoint does -- a seed that bypassed it could store
    a row the real path could not produce, which is the failure mode of every
    hand-built fixture.

    SKIPPED where a card already shows an entry, which is `write_demo_watchlist`'s
    rule and the same reasoning: this is the user-input table, `save` MERGES rather
    than replacing, and a re-run must not be able to overwrite a sentence a reader
    wrote into their demo database, nor add a second row beside one the released
    version seeded. `reset_demo_rows` leaves the table alone for the same reason.
    The cost is stated rather than hidden: editing the seeds above does not reach a
    demo database that already holds them.
    """
    # Picked by the cards' anchors in order, so a re-run seeds the same cards.
    books = cards.Books(conn)
    ordered = [card for _anchor, card in sorted(
        ((c.anchor, c) for c in books[ibkr.OPT].campaigns
         if c.key and c.anchor),
        key=lambda row: id_order(row[0]),
    )]
    shown = cards.shown(conn, books).entries
    written = 0
    for index, values in DEMO_JOURNAL:
        if index >= len(ordered) or ordered[index].anchor in shown:
            continue
        cards.file_entry(conn, ordered[index], dict(values))
        written += 1
    return written

def write_demo_watchlist(conn) -> int:
    """Seed the demo's watched symbols. Returns how many rows were inserted.

    Without this the tab renders only its empty state in `serve --demo` and in
    the rendered checks over the demo, so no derived watchlist figure would be
    drawn by anything that runs.

    Through `watchlist.write`, like the write-ups through `cards.file_entry`, and
    only where a symbol is not watched yet rather than a delete-and-rewrite, and
    `reset_demo_rows` leaves the table alone. `watchlist` holds what a reader typed
    and has no account column to scope a delete by, so a re-run must not be able to
    remove a symbol or blank a note a reader typed into their demo database. The
    cost of that choice is stated rather than hidden: a change to the seed notes
    above does not reach a demo database that already holds these three rows.

    Not gated on `_assert_demo_database`, unlike `write_demo_bars`. A watched symbol
    is a row saying "show me this", not a price claiming to be something a source
    served, so the worst case in a real journal is three rows a reader can delete --
    where a computed bar would be indistinguishable from a fetched one forever.
    """
    before = conn.total_changes
    for symbol, note in DEMO_WATCHLIST:
        watchlist.write(conn, symbol, {"note": note}, if_absent=True)
    return conn.total_changes - before


# --------------------------------------------------------------------- build


@dataclass(frozen=True, slots=True)
class DemoBuild:
    """What one `build` wrote, and where: the statement, its ingest, and what was
    seeded."""

    archive: Path
    db: Path
    statement: Path
    ingested: IngestResult
    option_bars: int
    watched: int
    journalled: int


def build(out: Path, db: Path) -> DemoBuild:
    """The demo journal `serve --demo` shows: the synthetic statement written into
    `out` and ingested into `db`, its option bars priced, and the watchlist and
    the write-ups seeded.

    Kept away from a real journal's archive and database by `assert_not_real`:
    the archive is the provenance root for every report and a statement costs an
    IBKR request to replace, so a fake one landing there would be
    indistinguishable from a real one afterwards.
    """
    statement = write_demo_statement(out, db)
    # One unit, so a build that fails leaves the journal as it found it.
    with write(db) as conn:
        reset_demo_rows(conn)
        ingested = ingest_file(conn, statement, reingest=True)
        # Computed from whatever UNDERLYING bars are already stored, so this is
        # a no-op on a fresh database and fills in once the bars have run.
        # Ordered after the ingest because the contracts it prices come from it.
        option_bars = write_demo_bars(conn)
        watched = write_demo_watchlist(conn)
        journalled = write_demo_journal(conn)
    return DemoBuild(out, db, statement, ingested, option_bars, watched, journalled)


class DemoData(TypedDict):
    """What `optjournal demo` reports of a build (`build_data`)."""

    query_name: str
    statement: str
    db: str
    archive: str
    bytes: int
    trades: int
    cash: int
    positions: int
    nav_rows: int
    option_bars: int
    watched: int
    journalled: int


def build_data(built: DemoBuild) -> DemoData:
    """What `optjournal demo` reports of a build."""
    return {
        "query_name": QUERY_NAME, "statement": str(built.statement),
        "db": str(built.db), "archive": str(built.archive),
        "bytes": built.statement.stat().st_size,
        "trades": built.ingested.trades_inserted, "cash": built.ingested.cash_inserted,
        "positions": built.ingested.positions_written,
        "nav_rows": built.ingested.equity_summaries_written,
        "option_bars": built.option_bars,
        "watched": built.watched,
        "journalled": built.journalled,
    }
