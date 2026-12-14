"""The CLI's text reports.

Each `render_*` prints the block its command emits under `--json` (`cli._emit`),
so the text and the JSON cannot disagree about it. Three read one block more:
`render_positions` the book's totals, `render_orders` what is not settled yet,
and `render_watchlist` the rules.
"""

from __future__ import annotations

import re
import shlex
import textwrap
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from optjournal import ibkr
from optjournal.archive import NO_STATEMENTS, PruneData, StatementRow, same_bytes_as
from optjournal.barplan import BackfillData, BarWindow
from optjournal.clock import MARKET_TZ, day_of, et_day
from optjournal.config import default_home
from optjournal.costs import BrokerCosts
from optjournal.demo import DemoData
from optjournal.envelope import DEFAULT_PORT, PORT_FLAG, SERVE
from optjournal.events import NASDAQ, Upcoming
from optjournal.ingest import IngestData
from optjournal.jobs import ConfirmsResult
from optjournal.money import MoneyData
from optjournal.statement import StatementSummary
from optjournal.stats import CLOSE_RULE, PNL_RULE, HistoryData
from optjournal.stored import BookData, OrderData, PositionData, Provisional
from optjournal.sync import SyncResult
from optjournal.watchlist import WatchRow, WatchRules


def table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    align: str = "",
    indent: str = "  ",
) -> str:
    """`align` is one character per column: '<' left, '>' right. Missing entries
    default to left for the first column and right for the rest, which is the
    convention for label-then-numbers tables.
    """
    cells = [[("" if c is None else str(c)) for c in row] for row in rows]
    widths = [
        max(len(headers[i]), *(len(r[i]) for r in cells))
        for i in range(len(headers))
    ]

    def a(i: int) -> str:
        if i < len(align) and align[i] in "<>":
            return align[i]
        return "<" if i == 0 else ">"

    def line(values: Sequence[str]) -> str:
        return indent + "  ".join(
            f"{v:{a(i)}{widths[i]}}" for i, v in enumerate(values)
        )

    out = [line(headers)]
    out.append(indent + "  ".join("-" * w for w in widths))
    out.extend(line(r) for r in cells)
    return "\n".join(out)


def _money(value: Any, places: int = 2) -> str:
    if value is None:
        return "-"
    return f"{float(value):,.{places}f}"


def _charged(mo: Any, places: int = 2) -> str:
    """The as-charged amount of a `Money` payload key.

    Withheld -- rendered "-" -- whenever no single currency accounts for the
    figure, which an order spanning currencies legitimately does. The `_base`
    column beside it always answers, so the pair reads as "exactly this, or
    the translation" rather than as a missing number.
    """
    return _money((mo or {}).get("native"), places)


def _base(mo: MoneyData, places: int = 2) -> str:
    """The base-currency translation of a `Money` payload key. Always present."""
    return _money(mo["base"], places)


def render_summary(data: StatementSummary) -> str:
    out: list[str] = []
    for s in data["statements"]:
        out.append(f"account {s['account_id']}  {s['from_date']} .. {s['to_date']}")
        out.append(
            table(
                ["", "count"],
                [
                    ["trades", s["trades"]],
                    ["distinct orders", s["distinct_orders"]],
                    ["underlyings", s["underlyings"]],
                    ["cash transactions", s["cash_transactions"]],
                ],
            )
        )
        for label, counts in (
            ("asset class", s["by_asset"]),
            ("open/close", s["by_open_close"]),
            ("cash types", s["cash_by_type"]),
        ):
            if counts:
                pretty = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
                out.append(f"  {label:<18} {pretty}")

    sections = data["unmodelled_sections"]
    pretty = ", ".join(f"{k}={v}" for k, v in sorted(sections.items())) or "none"
    out.append(f"  {'not summarised':<18} {pretty}")
    return "\n".join(out)


def _base_note(cur: str | None) -> str:
    """`, base USD` for a header, or nothing: a journal holding only confirmations
    knows no base currency."""
    return f", base {cur}" if cur else ""


def _nothing(said: str, remedy: str | None) -> str:
    """An empty report: what is missing, and what fills the journal, while it
    holds no statement (`cli._remedy`)."""
    return said if remedy is None else f"{said} {remedy}."


def render_orders(data: list[OrderData], provisional: Provisional, *,
                  remedy: str | None) -> str:
    """The orders, under what the journal holds that is not settled yet."""
    if not data:
        return _nothing("No option orders.", remedy)

    out = [f"{len(data)} option order(s)", *_provisional(provisional)]
    for o in data:
        tag = "  [multi-leg]" if o["leg_count"] > 1 else ""
        name = "no order id" if o["ib_order_id"] is None else f"order {o['ib_order_id']}"
        out.append("")
        out.append(
            f"{name}  {o['underlyings']}  "
            f"{o['leg_count']} leg(s) / {o['fills']} fill(s){tag}"
        )
        out.append(
            f"  {o['first_fill_at']}   proceeds {_charged(o['proceeds'])}"
            f"   commission {_charged(o['commission'], 4)}"
            f"   base {_base(o['proceeds'])}"
        )
        out.append(
            table(
                ["symbol", "o/c", "side", "qty", "avg price", "fills"],
                [
                    [
                        lg["symbol"], lg["open_close"] or "-", lg["buy_sell"] or "-",
                        lg["quantity"], _money(lg["avg_price"], 4), lg["fills"],
                    ]
                    for lg in o["legs"]
                ],
                align="<<<>>>",
                indent="    ",
            )
        )
    return "\n".join(out)


def render_positions(data: list[PositionData], book: BookData, *, remedy: str | None) -> str:
    """The option book's rows under `book`'s date, and its totals (`book_data`)."""
    if not data:
        return _nothing("No option positions.", remedy)

    out = [f"Option book as of {book['as_of']}"]
    out.append(
        table(
            ["symbol", "qty", "mark", "value", "unrealised", "ccy"],
            [
                [
                    r["symbol"], r["position"], _money(r["mark_price"]),
                    _charged(r["value"]), _charged(r["unrealized"]), r["currency"],
                ]
                for r in data
            ],
            align="<>>>><",
        )
    )
    out.append("")
    # Unrealised P&L totals per currency, since USD and SEK cannot share a number,
    # and the base translation is the one figure spanning them.
    for ccy, amount in sorted(book["unrealized"]["charged"].items()):
        out.append(f"  {f'unrealised ({ccy})':<28}{_money(amount):>14}")
    out.append(f"  {'unrealised (base ccy)':<28}{_base(book['unrealized']):>14}")
    out.append(f"  {'position value (base ccy)':<28}{_base(book['value']):>14}")
    return "\n".join(out)


def _provisional(pending: Provisional) -> list[str]:
    """The provisional sentence (`stored.provisional`), where the Dashboard shows it."""
    says = pending["says"]
    return [] if says is None else [_wrapped(f"{says['count']}. {says['means']}")]


def _day(value: Any, placeholder: str = "-") -> str:
    return day_of(value) or placeholder


def render_history(data: HistoryData, *, remedy: str | None, again: str) -> str:
    """The history, or what fills it (`_nothing`), where `again` is this command
    as its advice names it (`cli._again`), less the `--assets` that advice sets."""
    closed, still_open = data["closed"], data["open"]
    cur = data["base_currency"]
    scope = data["asset_category"]

    if not closed and not still_open:
        said = f"No {scope} position history."
        if remedy is None and scope != "ALL":
            said += f" Widen scope with `{again} --assets ALL`."
        return _nothing(said, remedy)

    out = [f"Position history ({scope}{_base_note(cur)})", *_provisional(data["provisional"])]

    out.append("")
    out.append(f"Closed  {len(closed)} episode(s)")
    if closed:
        out.append(
            table(
                ["symbol", "opened", "closed", "days", "qty",
                 "realized", f"realized {cur}", "how"],
                [
                    [
                        e["symbol"],
                        _day(e["opened_at"], "pre-archive"),
                        _day(e["closed_at"]),
                        e["holding_days"] if e["holding_days"] is not None else "-",
                        e["contracts"],
                        _charged(e["realized_pnl"]),
                        _base(e["realized_pnl"]),
                        e["status"],
                    ]
                    for e in closed
                ],
                align="<<<>>>><",
            )
        )
    else:
        out.append("  (none)")

    out.append("")
    out.append(f"Open  {len(still_open)} episode(s)")
    if still_open:
        out.append(
            table(
                ["symbol", "opened", "qty", "fills", f"commission {cur}",
                 "cost basis", "record"],
                [
                    [
                        e["symbol"],
                        _day(e["opened_at"], "pre-archive"),
                        e["net_qty"],
                        e["open_fills"] + e["close_fills"],
                        _base(e["commission"], 4),
                        _charged(e["cost_basis"]),
                        e["record"],
                    ]
                    for e in still_open
                ],
                align="<<>>>><",
            )
        )
        out.extend(_wrapped(f'A position marked "{record}" {means}')
                   for record, means in data["records"].items()
                   if any(e["record"] == record for e in still_open))
    else:
        out.append("  (none)")

    # The Dashboard's scoreboard (`stats.history_data`), not a sum of the rows above.
    t = data["totals"]
    rate = f"{t['win_rate']:.0f}%" if t["win_rate"] is not None else "-"
    out.append("")
    out.append(f"All time, {' and '.join(ibkr.POSITION_CATEGORIES)}, by the Dashboard's rule"
               if scope == "ALL" else "All time, as on the Dashboard")
    unit = f" ({cur})" if cur else ""
    out.append(f"  net P&L{unit}{_base(t['net_pnl']):>25}")
    out.append(f"  commission paid{unit}{_base(t['commissions']):>17}")
    out.append(f"  closes {t['closes']}, won {t['wins']}, lost {t['losses']}, "
               f"win rate {rate}")
    out.append(_wrapped(f"{PNL_RULE} Commission is inside it, so the two lines above "
                        f"must not be added together. {CLOSE_RULE}"))

    if data["partial_record"]:
        out.append("")
        out.append(
            f"  note: {data['partial_record']} closed episode(s) opened before the "
            f"earliest archived"
        )
        out.append(
            "        statement, so entry price and holding period are unknown."
        )
        decided = data["snapshot_decided"]
        if decided:
            those = "those" if decided == data["partial_record"] else f"{decided} of those"
            out.append(f"        Open/closed for {those} was decided from the "
                       f"{data['snapshot_date']} snapshot.")
    return "\n".join(out)


def render_statements(data: list[StatementRow], *, limit: int, again: str) -> str:
    """The newest `limit` statements (0: every one), and how many it hides, where
    `again` is this command as its advice names it (`cli._again`)."""
    if not data:
        return NO_STATEMENTS

    # Newest last in the underlying list, so the tail is the recent window.
    shown = data[-limit:] if limit and len(data) > limit else data
    hidden = len(data) - len(shown)

    header = f"{len(data)} archived statement(s)"
    if hidden:
        header += (f" — showing newest {len(shown)}, {hidden} older hidden"
                   f" (`{again} --all`)")

    return "\n".join(
        [
            header,
            table(
                ["file", "size", "period", "ingested"],
                [
                    [
                        d["file"],
                        f"{d['bytes']:,}",
                        f"{d['from_date']} .. {d['to_date']}" if d["from_date"] else "-",
                        d["says"],
                    ]
                    for d in shown
                ],
                align="<><<",
            ),
        ]
    )


def render_prune(data: PruneData, *, again: str) -> str:
    """What a prune removed, or would, where `again` is this command as its
    advice names it (`cli._again`)."""
    verb = "Removed" if data["applied"] else "Would remove"
    out: list[str] = []
    if not data["groups"]:
        out.append("No byte-identical duplicates in the archive.")
    else:
        out.append(
            f"{verb} {data['files_removed']} duplicate file(s), "
            f"{data['bytes_reclaimed']:,} bytes"
        )
        for g in data["groups"]:
            out.append(f"  keep {g['keep']}  (sha {g['digest']})")
            for name in g["redundant"]:
                out.append(f"    drop {name}")
        if data["applied"] and data["rows_repointed"]:
            moved = ", ".join(
                f"{k}={v}" for k, v in sorted(data["rows_repointed"].items())
            )
            out.append(f"  provenance re-pointed to the retained copy: {moved}")
            out.append(
                f"  statement rows removed: {data['statement_rows_removed']}"
            )
        if not data["applied"]:
            out.append(f"  dry run -- `{again} --apply` deletes them")

    if data["subsumed"]:
        out.append("")
        out.append(
            f"{len(data['subsumed'])} file(s) have a period fully inside another "
            f"statement:"
        )
        for pair in data["subsumed"]:
            out.append(f"  {pair['file']}  covered by  {pair['covered_by']}")
        out.append(
            "  Not deleted. A wider date range does not prove a superset of the"
        )
        out.append(
            "  data -- a template with fewer sections would cover more days with"
        )
        out.append("  less content. Remove by hand if you are sure.")
    return "\n".join(out)


def render_ingest(data: IngestData) -> str:
    files, unreadable = data["files"], data["unreadable"]
    out = [f"Ingesting {len(files) + len(unreadable)} statement(s) -> {data['db']}"]
    for r in files:
        if r["already_ingested"]:
            out.append(f"  {r['source_file']}: " + (
                f"{same_bytes_as(r['duplicate_of'])}, skipped" if r["duplicate_of"]
                else "unchanged, skipped"))
            continue
        # Named only when nonzero: a statement with no confirms behind it reports
        # zero, and a counter that reads 0 line after line teaches the eye to skip it.
        settled = (f" settled {r['trades_superseded']}," if r["trades_superseded"] else "")
        dropped = (f" confirms dropped {r['confirms_dropped']},"
                   if r["confirms_dropped"] else "")
        out.append(
            f"  {r['source_file']}: trades +{r['trades_inserted']}"
            f" ({settled}{dropped}dup {r['trades_skipped_existing']})"
            f"  cash +{r['cash_inserted']} (dup {r['cash_skipped_existing']})"
            f"  positions {r['positions_written']}"
            f"  securities {r['securities_written']}"
        )
        for w in r["warnings"]:
            out.append(f"    ! {w}")
    for u in unreadable:
        out.append(f"  {u['file']}: UNREADABLE, skipped")
        out.append(f"    ! {u['reason']}")
    out.append("  totals: " + ", ".join(f"{k}={v}" for k, v in data["totals"].items()))
    if unreadable:
        out.append(f"  {len(unreadable)} file(s) could not be read; see above")
    return "\n".join(out)


def render_sync(data: SyncResult) -> str:
    """What a sync did: the archive it folded in first, as `optjournal ingest`
    reports one (`render_ingest`), then the statement it fetched."""
    out = [] if data["folded"] is None else [render_ingest(data["folded"])]
    out.append(f"sync {data['query_id']}" + (
        "" if data["archive"] is None else f"  {data['raw_bytes']:,} bytes -> {data['archive']}"))
    out.append(f"  {data['summary']}")
    for t in data["new_trade_rows"]:
        out.append(
            f"    {t['trade_date']}  {t['symbol']:<24}"
            f" {t['open_close'] or '-'} {t['buy_sell'] or '-':<4}"
            f" qty {t['quantity']:>5} @ {t['trade_price']}"
            f"  comm {t['commission']}  {t['currency']}"
        )
    if data["snapshot"]:
        out.append(f"  snapshot {data['snapshot']}")
    for w in data["warnings"]:
        out.append(f"  ! {w}")
    return "\n".join(out)


def render_confirms(data: ConfirmsResult) -> str:
    out = [
        f"confirms {data['query_id']}  {data['raw_bytes']:,} bytes -> {data['archive']}",
        f"  {data['new_trades']} new, {data['already_known']} already known",
    ]
    out.extend(_provisional(data["provisional"]))
    out.extend(f"  ! {w}" for w in data["warnings"])
    return "\n".join(out)


def render_demo(data: DemoData) -> str:
    out = [
        f"wrote {Path(data['statement']).name}  ({data['bytes']:,} bytes)",
        f"  {data['trades']} fills, {data['cash']} cash rows,"
        f" {data['positions']} open positions,"
        f" {data['nav_rows']} NAV rows",
        f"  database: {data['db']}",
    ]
    out += [
        f"  {data['option_bars']} synthetic option bar(s), priced off the stored"
        " underlying series"
        if data["option_bars"] else
        "  0 synthetic option bars: no underlying series stored yet. Run `"
        + shlex.join(["optjournal", "bars", "--db", data["db"], "--archive", data["archive"]])
        + "` for the real NVDA/SPY history, then re-run this to price the options"
        " against it."
    ]
    out += [
        f"  {data['journalled']} write-up(s) seeded on the Trades tab"
        if data["journalled"] else
        "  0 write-ups seeded: the demo already holds them (a re-run never "
        "overwrites a note you wrote)",
    ]
    out += [
        f"  {data['watched']} watched symbol(s) added"
        if data["watched"] else
        "  watchlist already seeded (a re-run never removes a symbol you added)"
    ]
    demo = default_home().demo
    defaults = (Path(data["archive"]), Path(data["db"])) == (demo.archive, demo.journal)
    out += [
        "",
        "synthetic data -- closed round trips, a vertical spread, a roll, an",
        "expiry, an assignment, a 0DTE trade and a credited multi-fill order.",
        "",
        # The port after the real app's, so the demo serves beside it.
        "  " + shlex.join([
            "optjournal", SERVE,
            *(["--demo"] if defaults else ["--db", data["db"], "--archive", data["archive"]]),
            PORT_FLAG, str(DEFAULT_PORT + 1)]),
    ]
    return "\n".join(out)


def render_bars_manifest(rows: list[BarWindow]) -> str:
    out = [f"{len(rows)} window(s) derived, nothing fetched"]
    out += [
        f"  {r['kind']:<10} {r['symbol']:<20} {r['bar_size']}  "
        f"{et_day(r['start'])} -> {et_day(r['end'])}"
        for r in rows
    ]
    return "\n".join(out)


def render_backfill(outcome: BackfillData) -> str:
    out = [
        f"{outcome['written']} bar(s) stored across {outcome['requested']} window(s)"
        + (f", {outcome['skipped']} with no bars at that granularity"
           if outcome["skipped"] else "")
    ]
    out += [f"  FAILED: {failure}" for failure in outcome["failures"]]
    return "\n".join(out)


def render_market(data: Upcoming, *, again: str) -> str:
    """The calendar's window, where `again` is this command as its advice names it
    (`cli._again`)."""
    out: list[str] = []
    if "stored" in data:
        noun = "event" if data["stored"] == 1 else "events"
        out.append(f"calendar {data['stored']} {noun} stored")
    if "ahead" in data:
        out.append(f"ahead {data['ahead']} listed by {NASDAQ}")
    events = data["events"]
    out.append(f"\nNext {data['days']} day(s), {data['scope']}: {len(events)} event(s)")
    if not events:
        out.append(f"  (none in this slice -- `{again} --all` shows {data['hidden']})"
                   if data["hidden"] else f"  (none stored -- run `{again} --fetch`)")
    for event in events:
        when = datetime.fromtimestamp(event["starts_at"], MARKET_TZ)
        figures = " ".join(
            f"{label} {value}"
            for label, value in (("fc", event["forecast"]), ("prev", event["previous"]))
            if value
        )
        out.append(
            f"  {when:%a %b} {when.day} {when:%H:%M} {event['country']:<4}"
            f" {event['impact']:<7} {event['title']}"
            + (f"   [{figures}]" if figures else "")
        )
    if events:
        out.append(f"\n  {data['attribution']}")
    return "\n".join(out)


def render_friction(data: BrokerCosts, *, remedy: str | None, again: str) -> str:
    """The Costs tab's three-part shape, for the same reason: what narrows with the
    scope, what cannot be attributed at all, and what was never billed. The
    estimate is printed as a RANGE rather than a single figure -- a terminal report
    that collapsed it would be the one surface where the uncertainty disappears.
    `again` is this command as its advice names it (`cli._again`).
    """
    # A journal holding a statement has a base and a scope to print, empty or not.
    if data["empty"] and remedy is not None:
        return _nothing("No broker costs.", remedy)
    cur = data["base_currency"]
    scope = data["scope"]
    notes = data["notes"]
    totals = data["totals"]
    friction = totals["friction"]
    out: list[str] = []

    span = data["span_note"] or f"{data['from_date']} .. {data['to_date']}"
    out.append(f"Broker cost  {span}  ({scope['label']}{_base_note(cur)})")

    low, high = friction["total_low_base"], friction["total_high_base"]
    estimated = friction["is_estimated"]
    billed = ", ".join(f"{code} {_money(amount)}"
                       for code, amount in friction["stated"]["charged"].items())
    summary = [
        ["total", _money(friction["headline_base"]),
         f"range {_money(low)} .. {_money(high)}" if estimated else ""],
        ["charged", _money(friction["stated"]["base"]), f"as billed: {billed or 'none'}"],
    ]
    if estimated:
        summary.append(["estimated", _money(friction["estimated_mid_base"]),
                        "never itemised by IBKR -- see below"])
    out.append(table(["", f"base {cur}" if cur else "", ""], summary, align="<><"))

    if data["by_category"]:
        out.append("\nCharged per category")
        out.append(table(
            ["category", "fills", "orders", "quantity", "commission", "taxes", "per unit"],
            [[row["category"], row["fills"], row["orders"],
              _money(row["quantity"], 4) if row["quantity"] else "-",
              _base(row["commission"]), _base(row["taxes"]),
              "-" if row["per_unit"] is None else _base(row["per_unit"], 4)]
             for row in data["by_category"]]))

    if data["fx"]:
        out.append("\nCurrency conversions")
        autofx = totals["autofx"]
        out.append(table(
            ["pair", "n", "notional", "comm", "bps", "auto n", "auto notional",
             f"@{autofx['bps']}bps"],
            [[pair["symbol"], pair["conversions"], _money(pair["notional_base"]),
              _base(pair["commission"]),
              "-" if pair["commission_bps"] is None else f"{pair['commission_bps']:,.2f}",
              pair["auto"]["conversions"], _money(pair["auto"]["notional_base"]),
              _money(pair["auto"]["markup_base"])]
             for pair in data["fx"]]))
        out.append(f"  note: {notes['markup']}" + (
            f" The total sits near {_money(friction['estimated_low_base'])} .. "
            f"{_money(friction['estimated_high_base'])}." if autofx["notional_base"] else ""))

    if fees := data["fees"]:
        out.append("\nAccount-level -- attributable to nothing")
        if owed := [fee for fee in fees if not fee["refunded"]]:
            out.append(table(
                ["fee", "n", "total"],
                [*([fee["name"], fee["count"], _base(fee["total"])] for fee in owed),
                 ["TOTAL", "", _money(totals["unattributable"]["base"])]]))
        out.extend(_unlisted(notes["fees_refunded"], again))
        out.append(f"  note: {notes['fees']}. {notes['narrow']}")

    if withheld := data["withholding"]:
        out.append("\nDividend withholding")
        if listed := [line for line in withheld if not line["refunded"]]:
            out.append(table(
                ["symbol", "ccy", "gross", "withheld", "eff"],
                [[line["symbol"], line["currency"], _base(line["gross"]),
                  _base(line["withheld"]),
                  "-" if line["effective_rate"] is None else f"{line['effective_rate']:,.1f}%"]
                 for line in listed]))
        out.extend(_unlisted(notes["withholding_refunded"], again))

    if notes["credit"]:
        out.append(f"\n  note: {notes['credit']}")
    return "\n".join(out)


def _unlisted(refunded: str | None, again: str) -> list[str]:
    """The line under a cost section naming what it leaves out (`CostNotes`)."""
    return [] if refunded is None else [
        f'  not listed: {refunded} (marked "refunded" under `{again} --json`)']


def render_watchlist(rows: list[WatchRow], rules: WatchRules, *, watch: str, bars: str) -> str:
    """The watchlist as a table, its footnotes stated against `rules`, the
    captions the tab prints too (`watchlist.rules_data`), where `watch` and `bars`
    are the commands that add a symbol and collect the closes as its advice names
    them (`cli._again`).

    The vol column is headed `realised vol` on purpose (see vol.py): `iv` would fit
    the column better and be wrong. `rvr` is headed as a realised vol rank and its
    footnote states the cut point, because a 0-to-100 column beside an options
    journal reads as IV rank to every reader who has one in another tool.

    A dash means "no data", never zero: a symbol with too few closes has
    made no claim about its volatility, and printing 0.0 would put a flat row
    beside a real one. Each derived column has its own gate, so a thin symbol
    dashes in some columns and answers in others -- which is why the footnotes name
    the count each dash is waiting on rather than one blanket sentence.
    """
    if not rows:
        return f"  (nothing watched -- `{watch} AAPL` adds a symbol)"

    def pct(value: Any) -> str:
        return "-" if value is None else f"{value:+.2f}%"

    def signed(value: Any) -> str:
        """A signed oscillator reading. The sign IS the published state, so it is
        always printed, and a dash is never a zero."""
        return "-" if value is None else f"{value:+.1f}"

    def earnings(row: WatchRow) -> str:
        """The date in force, with the derived countdown in the same cell.

        Both, never one: the date alone makes the reader do the arithmetic, and the
        countdown alone is a bare number in a table whose every other figure is
        measured off stored closes. A date its feed has not confirmed wears the
        rules' mark, as the page's does, so an estimate never reads as a date
        announced.

        The countdown is the row's own (`earnings_when`), the words the tab prints:
        a past date says so rather than printing a negative day count, and the
        footnote below names those symbols so it can be replaced.
        """
        when = row["earnings_date"]
        if not when:
            return "-"
        if row["earnings_source"] == "estimated":
            when = f"{rules['earnings_mark']}{when}"
        # No countdown is a stored value `clock.parse_day` refuses, which only a
        # hand-edited journal holds. Printed verbatim rather than hidden: the reader
        # is the only one who can correct it, so they have to be able to see it.
        return when if row["earnings_when"] is None else f"{when} {row['earnings_when']}"

    body = [
        [
            row["symbol"],
            _money(row["last"]),
            pct(row["change_1d"]),
            pct(row["change_5d"]),
            "-" if row["realised_vol"] is None else f"{row['realised_vol']:.1f}%",
            # One decimal, as the Watchlist tab prints `rv_rank`, so the terminal
            # and the tab state the same figure.
            "-" if row["rv_rank"] is None else f"{row['rv_rank']:.1f}",
            signed(row["bx_daily"]),
            signed(row["bx_weekly"]),
            _money(row["expected_move_5d"]),
            earnings(row),
            # The context a broker screen cannot give: what YOU hold against it.
            ", ".join(
                f"{o['quantity']:+g} {_num_or(o['strike'])}{o['put_call'] or ''}"
                for o in row["options"]
            ) or "-",
        ]
        for row in rows
    ]
    out = [
        table(
            ["symbol", "last", "1d", "5d", "realised vol", "rvr",
             "bx daily", "bx weekly", "move 5d", "earnings", "options"],
            body,
            # Eleven columns: one label, eight numbers, then two cells that are
            # text (a date with its countdown, and the option legs). The align
            # string defaults to right beyond its own length, so it has to reach
            # every column or the last one silently right-aligns.
            align="<>>>>>>>><<",
        ),
        "",
        "  realised vol is what the stock DID, not what the market charges for what",
        "  it might do",
        # The figures in these sentences come from `rules`, so a retune cannot leave
        # the terminal claiming the old numbers.
        _wrapped(
            f"rvr is realised vol's position in this symbol's own trailing year, "
            f"0 to 100. {rules['rank_midpoint']:.0f} is {rules['rank_bands']}"
        ),
        # Said rather than left out: a reader who has seen the tab's IVR column
        # would read silence here as "no such figure exists".
        _wrapped(
            f"ivr, the IMPLIED vol rank the Watchlist tab shows, is not here: it is "
            f"tastytrade's figure and costs {rules['ivr_cost']}, and this report reads "
            f"only the journal"
        ),
        _wrapped(f"bx is {rules['params']}; the weekly arm reads ISO weeks, "
                 f"Monday start"),
        # Unconditional: the column's provenance is stated whether it holds a date
        # or a dash.
        _wrapped(
            f"earnings counts the days to a date. {rules['earnings_whose']}. A feed's "
            f"are fetched when the Watchlist tab refreshes. A dash means neither is "
            f"stored: a fund has none. `{watch} NVDA --earnings 2026-08-27` "
            f"records one; the days beside it are counted from the ET trading day on "
            f"every run and never stored"
        ),
    ]
    thin = [r for r in rows if r["realised_vol_why"]]
    out.extend(_wrapped(f"no vol yet for {r['symbol']}. {r['realised_vol_why']}.")
               for r in thin)
    if thin:
        out.append(f"  `{bars}` collects the closes.")
    # Each gate names its own unit and its own count, because a symbol can be past
    # one and short of another: the weekly arm counts ISO weeks, so it is the last
    # of the three to answer.
    out.extend(_wrapped(f"no B-Xtrender yet for {r['symbol']}. {r['bx_daily_why']}.")
               for r in rows if r["bx_daily_why"])
    out.extend(_wrapped(f"no weekly B-Xtrender yet for {r['symbol']}. {r['bx_weekly_why']}.")
               for r in rows if r["bx_weekly_why"])
    out.extend(_wrapped(f"no rvr yet for {r['symbol']}. {r['rv_rank_why']}.")
               for r in rows if r["rv_rank_why"])
    # A recorded date that has gone by, named. The cell says only "past", which
    # cannot say what to do about it: the date STANDS until the reader records the
    # next one, so the report that shows it is where the replacement belongs. A
    # fetched date is replaced by the next fetch instead.
    stale = [
        f"{r['symbol']} ({r['earnings_date']})"
        for r in rows
        if r["earnings_source"] == "typed"
        and r["earnings_in_days"] is not None and r["earnings_in_days"] < 0
    ]
    if stale:
        out.append(_wrapped(
            f"recorded and now past: {', '.join(stale)} -- the date stands until you"
            f" record the next one, so it is not counted down any further"
        ))
    return "\n".join(out)


def _wrapped(text: str) -> str:
    """The watchlist's footnotes, the provisional sentence and the definition of
    a close carry sentences other modules write and lists of symbols, so their
    length is not this module's to know, and a hand-broken line would go ragged
    when one of them changed. The other reports break their own literals by
    hand, which is correct for a sentence whose words live in the same line as
    the break.

    A command in backticks is never broken, however long the journal's path in
    it: the reader copies it from the line it is printed on.
    """
    # NUL is no whitespace to `textwrap`, so a command whose spaces are held as
    # NULs fills as one word.
    whole = re.sub(r"`[^`]*`", lambda command: command.group().replace(" ", "\0"), text)
    return textwrap.fill(whole, width=78, initial_indent="  ", subsequent_indent="  ",
                         break_on_hyphens=False, break_long_words=False).replace("\0", " ")


def _num_or(value: Any) -> str:
    """For strikes in a compact cell: 130.0 reads as 130, and a stock leg has no
    strike."""
    return "" if value is None else f"{float(value):g}"
