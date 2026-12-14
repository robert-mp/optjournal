"""Where price bars are kept, and every read of them.

``marketdata`` asks a source for bars and ``barplan`` decides which to ask for.
This module is the store between them and every reader: the idempotent write,
the one key a series is kept under (`series_key`, and `watch:SYMBOL` for a name no
statement has named yet), the windows the source had nothing for (`mark_asked`),
the reads the replay chart, the watchlist and the 0DTE tab make, and the reach of
the money the planner and the replay both measure from them (`MoneyReach`).
Nothing else queries `price_bars` outside a migration.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import cache
from typing import Any

from optjournal import clock
from optjournal.clock import et_day, parse_stamp, settle_of
from optjournal.db import upsert
from optjournal.marketdata import (
    INDEX_SYMBOLS,
    SOURCE_RANK,
    SYNTHETIC_SOURCE,
    VOL_GRID,
    Bar,
    BarSize,
    OptionParts,
    money_reach,
    occ_symbol,
    option_parts,
    source_symbol,
)
from optjournal.vol import realised_vol


def _rank(source: str) -> str:
    """The trust order from marketdata as SQL over `source`, so the upsert's guard
    and the Python constant cannot drift apart."""
    return f"CASE {source} " + " ".join(
        f"WHEN '{name}' THEN {rank}" for name, rank in sorted(SOURCE_RANK.items())
    ) + " ELSE 0 END"


#: A stored bar is rewritten only by a source at least as trusted as its own.
_RANK_GUARD = f"({_rank('excluded.source')}) >= ({_rank('price_bars.source')})"


def underlying_conids(conn: sqlite3.Connection) -> dict[str, str]:
    """Underlying symbol -> IBKR conid, from anywhere the journal states it.

    A contract held from before the first statement has no trade row, so its
    underlying id has to come from another contract on the same name or from the
    securities table. Where two conids claim
    one name, the lowest is the one, so whatever writes or reads the name's series
    meets one key (`series_key`).
    """
    found: dict[str, str] = {}
    for row in conn.execute(
        "SELECT underlying_symbol AS sym, underlying_conid AS cid FROM trades"
        " UNION SELECT underlying_symbol, underlying_conid FROM securities"
    ):
        symbol, conid = str(row["sym"] or "").strip(), str(row["cid"] or "").strip()
        if symbol and conid:
            found[symbol] = min(found.get(symbol, conid), conid)
    return found


def series_key(symbol: str, conids: Mapping[str, str]) -> str | None:
    """The key `symbol`'s own series is stored and read under, or None for a name
    the journal has never named, which no writer is given a made-up key for.

    An index's is the price source's symbol for it (`^GSPC`, which IBKR's `SPX`
    names too), so the 0DTE tab, which reads it from a fresh journal on, and an
    option on it read one series. Anything else's is the conid the journal names
    (`underlying_conids`).
    """
    index = source_symbol(symbol)
    return index if index in INDEX_SYMBOLS.values() else conids.get(symbol)


def watch_key(symbol: str, conids: Mapping[str, str]) -> str:
    """The key a watched symbol's series is stored and read under: its
    `series_key`, or `watch:SYMBOL` until a statement names its conid.

    `price_bars` is keyed on conid, so a symbol never traded needs a stable
    synthetic one, and `watch:SYMBOL` is impossible to collide with an IBKR
    integer id. Once a statement names the conid, `fold_watch_bars` moves these
    rows onto it, so a symbol's series has one key.
    """
    return series_key(symbol, conids) or f"watch:{symbol}"


def reference_key(symbol: str) -> str:
    """The key a reference contract's series is stored and read under: an option
    the journal never traded, fetched for the vol at the money (`barplan`), so no
    statement names a conid for it. `ref:` and its OCC symbol, which cannot
    collide with an IBKR integer id, as `watch_key`'s cannot."""
    return f"ref:{occ_symbol(symbol)}"


def upsert_bars(
    conn: sqlite3.Connection,
    *,
    conid: str,
    symbol: str,
    bar_size: BarSize,
    source: str,
    bars: list[Bar],
    now: datetime | None = None,
) -> int:
    """Write bars idempotently, fetched at `now`. Returns the number of rows offered.

    Re-running a backfill is free: the primary key makes a repeat a no-op
    update, and the rank guard means a lower-trust source cannot overwrite a
    higher-trust row it happens to also cover.
    """
    stamp = clock.stamp(now)
    for bar in bars:
        upsert(conn, "price_bars", {
            "conid": conid, "symbol": symbol, "bar_size": bar_size,
            "ts": bar.ts, "open": bar.open, "close": bar.close, "source": source,
            "fetched_at": stamp,
        }, key=("conid", "bar_size", "ts"),
           update=("symbol", "open", "close", "source", "fetched_at"), where=_RANK_GUARD)
    return len(bars)


def fold_watch_bars(conn: sqlite3.Connection) -> None:
    """Move a watched symbol's `watch:SYMBOL` bars onto its `series_key` once a
    trade or a security row names its conid, so its series has one key.

    A stamp both keys hold keeps the conid's row, unless the watch row's close
    differs and the upsert would have let it win: a better source, or the same
    source fetched later. What ingest runs once a statement is written, since only
    a statement names a conid, and a fetch once it has written, since one may land
    while it waits on the source.

    Self-terminating: once folded, no `watch:` row's name resolves.
    """
    # Between ':' and ';', so the primary key's index finds them without a scan.
    watched = [row[0] for row in conn.execute(
        "SELECT DISTINCT conid FROM price_bars WHERE conid >= 'watch:' AND conid < 'watch;'")]
    if not watched:
        return
    conids = underlying_conids(conn)
    for watch in watched:
        real = series_key(watch.removeprefix("watch:"), conids)
        if real is None:
            continue
        rows = conn.execute(
            "SELECT w.bar_size, w.ts, w.source AS ws, w.fetched_at AS wf,"
            " p.source AS ps, p.fetched_at AS pf FROM price_bars w"
            " JOIN price_bars p ON p.conid = ? AND p.bar_size = w.bar_size AND p.ts = w.ts"
            " WHERE w.conid = ? AND w.close IS NOT p.close",
            (real, watch),
        ).fetchall()
        for row in rows:
            if (SOURCE_RANK.get(row["ws"], 0), row["wf"]) > (
                    SOURCE_RANK.get(row["ps"], 0), row["pf"]):
                conn.execute(
                    "UPDATE price_bars SET (open, close, source, fetched_at) ="
                    " (SELECT open, close, source, fetched_at FROM price_bars"
                    " WHERE conid = ? AND bar_size = ? AND ts = ?)"
                    " WHERE conid = ? AND bar_size = ? AND ts = ?",
                    (watch, row["bar_size"], row["ts"], real, row["bar_size"], row["ts"]),
                )
        conn.execute("UPDATE OR IGNORE price_bars SET conid = ? WHERE conid = ?", (real, watch))
        conn.execute("DELETE FROM price_bars WHERE conid = ?", (watch,))


def delete_synthetic(conn: sqlite3.Connection) -> None:
    """Delete every computed bar, the demo's (`SYNTHETIC_SOURCE`), and no fetched one."""
    conn.execute("DELETE FROM price_bars WHERE source = ?", (SYNTHETIC_SOURCE,))


def mark_asked(conn: sqlite3.Connection, conid: str, *, bar_size: BarSize, start: int) -> None:
    """Record that the source had nothing for a series from `start`."""
    conn.execute("INSERT OR IGNORE INTO asked_windows (conid, bar_size, start)"
                 " VALUES (?, ?, ?)", (conid, bar_size, start))


def first_stored(
    conn: sqlite3.Connection, conid: str, *, bar_size: BarSize, start: int, end: int,
) -> int | None:
    """The first stamp in ``[start, end]`` a bar is stored at or a series was asked
    from (`mark_asked`), or None."""
    return conn.execute(
        "SELECT MIN(ts) FROM (SELECT ts FROM price_bars"
        " WHERE conid = ? AND bar_size = ? AND ts BETWEEN ? AND ?"
        " UNION ALL SELECT start FROM asked_windows"
        " WHERE conid = ? AND bar_size = ? AND start BETWEEN ? AND ?)",
        (conid, bar_size, start, end) * 2,
    ).fetchone()[0]


#: Cached for `clock.et_day`'s reason: a pure function of a bar stamp, asked for
#: every daily row read, over a key space of the stored bars.
@cache
def _settled_by(ts: int) -> str:
    """The stored stamp of the settle of the session `ts` falls in. A daily bar
    holds its session's close when it was fetched then or later, and stored stamps
    order as text (`clock.stamp`)."""
    return clock.stamp(settle_of(datetime.fromtimestamp(ts, UTC)))


def close_series(
    conn: sqlite3.Connection,
    conid: str,
    *,
    bar_size: BarSize,
    start: int | None = None,
    end: int | None = None,
    live: bool = False,
) -> list[tuple[int, float]]:
    """Timestamped closes for one conid at one granularity, oldest first.

    ``bar_size`` is required and single, never "whatever this conid has". An
    underlying legitimately holds BOTH hourly across a five-day trade and daily
    across a LEAP; selecting both and ordering by ts would splice three years of
    daily onto two weeks of hourly and draw the join as a price move.

    Timestamps are carried for the LABELS rather than for x: the chart plots bar
    position, because sessions are not evenly spaced and a linear time axis spends
    most of its width on hours the market was shut. Which bar a tick names still
    has to be true, and that needs the stamp.

    Null closes are dropped. A quiet strike genuinely has no print, and the
    window is clipped inclusively so a caller asking for a trade's span gets
    exactly that span. So is an infinite close, which is no price: drawn, it has
    no place on the axis, and every return measured across it is infinite.

    A daily bar fetched before its session's settle is dropped too, unless the
    caller asks for the `live` one: it holds the price of that moment, which the
    source keeps moving until the close, and it stays stored as the session's row
    until a later fetch replaces it, so the clock alone cannot say: read at 17:00,
    an 11:00 fetch is still an 11:00 price. The 0DTE tab's VIX is the one reader of
    a session in progress.
    """
    clauses = ["bar_size = ?", "conid = ?", "close IS NOT NULL"]
    args: list[Any] = [bar_size, conid]
    if start is not None:
        clauses.append("ts >= ?")
        args.append(start)
    if end is not None:
        clauses.append("ts <= ?")
        args.append(end)
    rows = conn.execute(
        f"SELECT ts, close, fetched_at FROM price_bars WHERE {' AND '.join(clauses)}"
        " ORDER BY ts",
        args,
    ).fetchall()
    return [(int(r["ts"]), float(r["close"])) for r in rows if math.isfinite(r["close"])
            and (live or bar_size.intraday or r["fetched_at"] >= _settled_by(int(r["ts"])))]


def opens(
    conn: sqlite3.Connection, conid: str, *, bar_size: BarSize, start: int, end: int,
) -> dict[int, float]:
    """Each bar's open over ``[start, end]`` by its stamp, where the source printed one."""
    return {
        int(row["ts"]): float(row["open"])
        for row in conn.execute(
            "SELECT ts, open FROM price_bars WHERE conid = ? AND bar_size = ?"
            " AND ts >= ? AND ts <= ? AND open IS NOT NULL",
            (conid, bar_size, start, end),
        )
    }


def option_series(conn: sqlite3.Connection) -> dict[tuple[str, str], dict[str, OptionParts]]:
    """Every option whose daily closes are stored, by its root and expiry: each
    one's contract by the key its series is kept under. The contracts the journal
    traded and the reference ones it fetched beside them (`reference_key`), which
    together are what it can read a vol at the money from (`replay.MoneyVols`).

    Told by the symbol each series was stored with, an OCC symbol for an option
    and nothing else, so a series a test stored under a made-up name is no
    option's.
    """
    found: dict[tuple[str, str], dict[str, OptionParts]] = {}
    for row in conn.execute(
            "SELECT DISTINCT conid, symbol FROM price_bars WHERE bar_size = ?", (VOL_GRID,)):
        parts = option_parts(row["symbol"])
        if parts is not None:
            found.setdefault((parts.root, parts.expiry), {})[row["conid"]] = parts
    return found


def last_fetched(
    conn: sqlite3.Connection, conid: str, *, bar_size: BarSize,
) -> datetime | None:
    """When the newest fetch of one series landed, or None before the first."""
    return parse_stamp(conn.execute(
        "SELECT MAX(fetched_at) FROM price_bars WHERE conid = ? AND bar_size = ?",
        (conid, bar_size),
    ).fetchone()[0])


def session_closes(
    conn: sqlite3.Connection, conid: str, *, sessions: int | None = None
) -> list[tuple[str, float]]:
    """One series' daily closes as SESSIONS: ``(et_day, close)``, newest first.

    NEWEST FIRST because that is `vol.log_returns`' documented input convention.
    `sessions` caps how many come back; None reads everything stored.

    One row per session: read by key, and the source stamps each session once.
    Read through `close_series`, so a day with no print or a session not yet
    settled is no session this can report a close for.
    """
    closes = close_series(conn, conid, bar_size=BarSize.DAILY)
    return [(et_day(ts), close) for ts, close in reversed(closes)][:sessions]


@dataclass(frozen=True, slots=True)
class MoneyReach:
    """How far from the money a contract on one underlying is read as at it, at
    each of the underlying's daily closes (`marketdata.money_reach`): what the
    planner names a reference contract by (`barplan`) and what the replay picks
    the contract at the money by (`replay.MoneyVols`). Measured here for both, so
    a contract the planner names for a session is one the reader takes as at the
    money that session."""

    #: The underlying's realised vol over every close stored (`vol.realised_vol`),
    #: a percentage, or None where its history is too short to have one.
    realised: float | None

    @classmethod
    def of(cls, conn: sqlite3.Connection, conid: str) -> MoneyReach:
        return cls(realised_vol([close for _day, close in session_closes(conn, conid)]))

    def at(self, stamp: int, expiry: int, spot: float) -> float | None:
        """The reach at the daily close stamped `stamp`, its session's open, of a
        contract expiring at `expiry`, with the underlying closing at `spot`. None
        where that close is at or past the expiry, where the underlying has no
        realised vol, or where `spot` is not above zero: no price, and no strike
        is near it."""
        years = (expiry - clock.session_close(stamp)) / clock.YEAR_S
        if years <= 0 or spot <= 0:
            return None
        return money_reach(years, self.realised)


def weekly_closes(
    conn: sqlite3.Connection, conid: str
) -> list[tuple[str, float, int]]:
    """One series' ISO weeks: ``(week_key, close, sessions)``, OLDEST FIRST.

    Oldest first, the opposite of `session_closes`: this is a SERIES a caller
    iterates or hands onward, not a window a caller takes the top of.

    `week_key` is ISO `YYYY-Www`, MONDAY START, which is what TradingView draws for
    US equities -- and matching it is the whole point, since the number's meaning is
    "what the published indicator says about this symbol". A week's close is its
    LAST session's close, so a week is summarised by where it ended rather than by
    an average of it.

    NO GAP FILLING AND NO HOLIDAY CALENDAR. The sessions present in the data are the
    definition of the week, rather than a date list maintained forever. A
    holiday-shortened week is still one week, which is also what TradingView does,
    and it is not an edge case: about one ISO week in five holds fewer than five
    sessions, and filling them to five would invent closes the market never
    printed.

    `sessions` is carried because the NEWEST bucket is normally incomplete, and a
    weekly figure over a partial week repaints daily. Including the partial week
    matches TradingView; shown unlabelled, it would pass a moving figure off as a
    settled one, so the count travels with the value and the surfaces print it.

    Built on `session_closes`, so the weekly arm reads the same settled sessions as
    the daily one.
    """
    weeks: dict[tuple[int, int], list[tuple[str, float]]] = {}
    for day, close in session_closes(conn, conid):
        year, week, _ = datetime.strptime(day, "%Y-%m-%d").date().isocalendar()
        weeks.setdefault((year, week), []).append((day, close))
    out: list[tuple[str, float, int]] = []
    # Sorted on the (year, week) TUPLE rather than on the formatted key, because a
    # key is only orderable as text while the week is zero-padded, and an ISO week
    # crossing a year boundary is exactly where that would first be tested.
    for (year, week), rows in sorted(weeks.items()):
        # `session_closes` returns newest first, so within a bucket the FIRST row is
        # already the week's last session. Taken by max() on the DAY anyway, so the
        # week's close does not depend on the reader's order staying what it is.
        close = max(rows)[1]
        out.append((f"{year}-W{week:02d}", close, len(rows)))
    return out
