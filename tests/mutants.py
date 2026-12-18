"""The defects `tools/mutate.py` injects, one at a time, to see which tests notice.

Each breaks one rule a module states (how to read one no test catches is
`tools/mutate.py`'s). It sits beside the tests it measures because it moves
with the code they test: a survey reports a mutant whose code is gone as stale.
"""

from mutate import Mutant

MUTANTS: tuple[Mutant, ...] = (
    # The money, the P&L and the domain built on them.
    Mutant(key="money-gate", module="money.py", scope="one_currency",
           find="len(live) != 1", replace="not live",
           breaks="a figure spanning USD, SEK and KRW would claim to be a USD figure"),
    Mutant(key="payload-shape", module="money.py", scope="Money.payload",
           find='return {"base": self.base, "native": self.native, "ccy": self.currency}',
           replace='return {k: v for k, v in {"base": self.base, "native": self.native, '
                   '"ccy": self.currency}.items() if v is not None}',
           breaks="the page would see a missing property where it tests for null"),
    Mutant(key="pnl-trade-date", module="fills.py", scope="booked_on",
           find="day_of(trade_date or date_time)", replace="day_of(date_time or trade_date)",
           breaks="an evening fill's realised P&L would land on the day it executed rather "
                  "than the trade date IBKR booked it on, so the Calendar's day cells would "
                  "stop reconciling with the statement"),
    Mutant(key="episode-flat", module="history.py", scope="_flat",
           find="qty == 0 if isinstance(qty, int) else abs(qty) < _FLAT_EPS",
           replace="abs(qty) < 0.5",
           breaks="0.4 shares still held would book a partial close as a closed round trip"),
    Mutant(key="scratch-is-no-win", module="stats.py", scope="month_stats",
           find="won = [rows for rows in closes if Money.charged(rows).base > 0]",
           replace="won = [rows for rows in closes if Money.charged(rows).base >= 0]",
           breaks="a close that netted exactly zero would count as a win"),
    Mutant(key="close-per-order", module="stats.py", scope="_close_of",
           find="(order_of(fill.account_id, fill.ib_order_id, fill.trade_id), fill.conid, "
                "booked_on(fill.trade_date, fill.date_time))",
           replace="(fill.account_id, fill.conid, booked_on(fill.trade_date, fill.date_time))",
           breaks="two orders closing one contract on one day would score as one close"),
    Mutant(key="stats-avg-zero", module="stats.py", scope="period_data",
           find="None if stats.avg_win is None else stats.avg_win.payload()",
           replace="(stats.avg_win or Money(base=0.0)).payload()",
           breaks="a period with no closed win would report an average win of zero, "
                  "reading as trades that closed flat rather than none closing"),
    Mutant(key="cost-scope", module="costs.py", scope="build_costs",
           find='fills(conn, categories=scope.categories, ids=scope.kept.fill_ids, '
                'period=period, by="day")',
           replace='fills(conn, period=period, by="day")',
           breaks="every Costs selection would read every category: an options-only "
                  "reader would be shown stock and FX costs as theirs, with the AutoFX "
                  "markup estimate"),
    Mutant(key="fee-scope", module="costs.py", scope="_read_cash",
           find="kind is ibkr.CashKind.FEE",
           replace="kind is ibkr.CashKind.FEE and report.scope.is_everything",
           breaks="account fees would narrow with the reader's category selection, so an "
                  "options-only scope would report a total quietly missing the market-data "
                  "and custody charges the account still pays"),
    Mutant(key="qty-truncate", module="costs.py", scope="build_costs",
           find="cost.quantity += abs(float(row.quantity))",
           replace="cost.quantity += int(abs(row.quantity))",
           breaks="a thousand half-share fills would sum to 0 units, so the per-unit "
                  "commission column silently shows a dash"),
    Mutant(key="credit-gate", module="costs.py", scope="build_costs",
           find="commission_base < 0", replace="commission_base != 0",
           breaks="every charged fill would be reported as carrying a commission CREDIT"),
    Mutant(key="withholding-sign", module="costs.py", scope="_read_cash",
           find="withheld[key] = withheld.get(key, Charge()) + charge",
           replace="withheld[key] = withheld.get(key, Charge()) + stated",
           breaks="withholding arrives negative, so the effective tax rate would invert"),
    Mutant(key="roll-continues", module="strategies.py", scope="position_groups",
           find="decided = all(e.is_closed for e in eps)",
           replace="decided = any(e.is_closed for e in eps)",
           breaks="a roll would close its Trades card while the rolled-into leg is still open"),
    Mutant(key="journal-key", module="cards.py", scope="file_entry",
           find="card.key if shown is None else shown.key",
           replace="card.key and JournalKey(card.key.account_id, str(card.anchor)) "
                   "if shown is None else shown.key",
           breaks="a new write-up would be filed under the card's order id rather than its "
                  "first fill, which names no card, so it would drop off the card it was "
                  "written on and list as an orphan"),
    Mutant(key="journal-merge", module="journal.py", scope="save",
           find='("underlying_symbol", "opened_on", *fields, "updated_at")',
           replace='("underlying_symbol", "opened_on", *FIELDS, "updated_at")',
           breaks="saving the close review would blank the plan and the entry note written "
                  "before the trade, the one text no re-ingest can bring back"),
    Mutant(key="estimate-plain-close", module="estimate.py", scope="fifo_realized",
           find="realized if matched and not (plain_close and units) else None",
           replace="realized if matched else None",
           breaks="a same-session buy-to-close of more than the journal saw opened would "
                  "show an estimated P&L priced from the lots on record alone, missing the "
                  "cost of the ones bought before the archive"),
    Mutant(key="nav-every-account", module="nav.py", scope="portfolio_data",
           find='sorted(day for day, row in by_day.items() if row["accounts"] == accounts)',
           replace="sorted(by_day)",
           breaks="a session one account skipped would chart the other account's value as "
                  "the whole, reading as a loss the account never took"),
    Mutant(key="odte-hole", module="odte.py", scope="odte_scoring_data",
           find="clock.sessions_between(date.fromisoformat(before), "
                "date.fromisoformat(day)) > 1",
           replace="False",
           breaks="after weeks unopened, the first new session would be scored against a "
                  "close from before the gap, a one-session band against weeks of movement"),
    Mutant(key="unrealized-partial", module="strategies.py", scope="_unrealized",
           find="not held or len(known) < len(held)", replace="not known",
           breaks="a card holding a leg opened since the newest statement would print its "
                  "other legs' unrealised P&L as the whole position's"),
    Mutant(key="snapshot-sign", module="replay.py", scope="_snapshot_leg",
           find="float(snapshot.position)",
           replace="abs(float(snapshot.position))",
           breaks="a short snapshot-only position would draw its P&L upside down"),
    Mutant(key="strike-side", module="history.py", scope="_absorb",
           find="ep.sold = (-qty if closing else qty) < 0",
           replace="ep.sold = qty < 0",
           breaks="a position whose first fill on record closes it would take its side from "
                  "that close, charting a short sold before the archive as a long bought"),
    Mutant(key="newest-open", module="history.py", scope="HistoryReport.newest",
           find='(not e.is_closed, e.closed_at or "")',
           replace='(e.is_closed, e.closed_at or "")',
           breaks="a put sold again after a round trip and held would group its Holdings row "
                  "under the card that closed before it"),

    # Storage: the reader, the ingest, the unit of work and the migration.
    Mutant(key="newer-journal", module="db.py", scope="_stamp",
           find="stamped is not None and stamped > SCHEMA_VERSION",
           replace="False",
           breaks="a journal a newer optjournal had migrated would be opened and served "
                  "by this older code instead of refused"),
    Mutant(key="step-guard", module="db.py", scope="_given_back",
           find='"gave_back" not in held',
           replace="True",
           breaks="a journal stamped lower again after this step ran would fail to open, "
                  "the step adding `job_runs.gave_back` a second time"),
    Mutant(key="snapshot-trigger", module="db.py", scope="write.__exit__",
           find="self.snapshot_due",
           replace="False",
           breaks="a sync that wrote new statement rows would take no snapshot, leaving "
                  "nothing to go back to past a later bad sync"),
    Mutant(key="unit-rollback", module="db.py", scope="write.__exit__",
           find="kind is not None",
           replace="False",
           breaks="a statement whose ingest raised partway would commit the rows written "
                  "before the error, and the digest check would then skip the file as "
                  "already ingested on every retry"),
    Mutant(key="run-cause-once", module="db.py", scope="_add_run_cause",
           find='if "cause" in {r["name"] for r in conn.execute("PRAGMA table_info(job_runs)")}:'
                "\n    return",
           replace='if "cause" in {r["name"] for r in conn.execute("PRAGMA table_info(job_runs)")}:'
                   "\n    for cause, where in _LEGACY_RUN_CAUSES:"
                   '\n        conn.execute(f"UPDATE job_runs SET cause = ? WHERE cause IS NULL '
                   'AND {where}", (cause,))'
                   "\n    return",
           breaks="every open would read a cause into the free-text detail of a run "
                  "written with none, so a bug's failure could read as IBKR's refusal"),
    Mutant(key="confirm-rank", module="ingest.py", scope="_ingest_trades",
           find="stored_rank is not None and incoming_rank <= stored_rank",
           replace="stored_rank is not None",
           breaks="a fill first seen in a same-session Trade Confirmation would keep the "
                  "mid-session view of itself forever (no realised P&L, no FIFO match, a "
                  "provisional commission), because the settled Activity Statement "
                  "arrives under the same tradeID and would be skipped"),
    Mutant(key="commission-conv", module="ingest.py", scope="_commission_base",
           find='return commission, (None if commission_ccy == instrument_ccy '
                'else f"treated as already-base {base_ccy}")',
           replace='return commission * rate, (None if commission_ccy == instrument_ccy '
                   'else f"treated as already-base {base_ccy}")',
           breaks="a commission billed in another currency would be converted at the "
                  "instrument's rate, storing an EUR amount 11x too small"),
    Mutant(key="commission-sign", module="ingest.py", scope="_contract_ledger",
           find='f"SELECT trade_id, quantity, open_close, COALESCE(proceeds, 0) + '
                'COALESCE(ib_commission, 0) AS cash FROM trades WHERE broker = ? AND '
                'account_id = ? AND conid = ? ORDER BY {IN_ORDER_SQL}"',
           replace='f"SELECT trade_id, quantity, open_close, COALESCE(proceeds, 0) - '
                   'COALESCE(ib_commission, 0) AS cash FROM trades WHERE broker = ? AND '
                   'account_id = ? AND conid = ? ORDER BY {IN_ORDER_SQL}"',
           breaks="a same-session close's estimated P&L would add its commissions back "
                  "instead of charging them, overstating it by twice what was paid"),
    Mutant(key="watch-fold", module="ingest.py", scope="ingest_file",
           find="fold_watch_bars(conn)",
           replace="None",
           breaks="a watched symbol's bars would stay under `watch:SYMBOL` after a "
                  "statement names its conid, so its series under the conid would lack "
                  "that history until the next bar fetch"),
    Mutant(key="statement-unrated", module="statement.py", scope="_rate",
           find='rate is None and _code(attrs, "currency") != base',
           replace="False",
           breaks="a SEK row stating no fxRateToBase would be read at a rate of 1, "
                  "booking its kronor as the base currency's euros"),
    Mutant(key="band-at-the-money", module="replay.py", scope="expected_move_band",
           find="_fresh(money.get(listing, []), at)", replace="None",
           breaks="the band would read the vol of the strike held with a contract at the "
                  "money stored: a put sold far below the market would band its underlying "
                  "half again too wide, as the skew priced into that strike"),
    Mutant(key="band-trading-clock", module="replay.py", scope="_trading_years",
           find="(1 - OVERNIGHT_SHARE) * max(close - at, 0) / SESSION_S",
           replace="max(close - at, 0) / SESSION_S",
           breaks="a 0DTE's band would open at the whole of the day's expected move, the "
                  "night's gap counted as still to come after it had landed"),
    Mutant(key="band-log-edges", module="replay.py", scope="expected_move_band",
           find="round(spot * math.exp(-deviation), 4)",
           replace="round(spot * (1 - deviation), 4)",
           breaks="a LEAP's band would draw its lower edge at or under nothing, a price "
                  "the underlying cannot fall to"),
    Mutant(key="money-reach", module="replay.py", scope="MoneyVols._solve",
           find="distance > reach", replace="False",
           breaks="the nearest contract stored on an expiry would be read as at the money "
                  "however far from it, so a far strike's skew would band the underlying"),
    Mutant(key="money-fresh", module="replay.py", scope="_fresh",
           find="value if stamp - observed_at <= MONEY_FRESH_S else None",
           replace="value",
           breaks="a contract near the money for one day would band every bar after it "
                  "with that day's vol, weeks on"),
    Mutant(key="money-print", module="replay.py", scope="MoneyVols._solve",
           find="vol is not None and _plausible(vol, realised)",
           replace="vol is not None",
           breaks="the last print on a strike nobody traded would be read as its price: a "
                  "band a hundredth of its width, on a stock moving 5% a day"),
    Mutant(key="whatif-anchor", module="replay.py", scope="what_if",
           find="round(booked.realised + pnl - at_exit, 2)", replace="round(pnl, 2)",
           breaks="the what-if would start from the model's own figure at the exit rather "
                  "than what you took, so its error at the exit would read as a gain or a "
                  "loss holding on made"),
    Mutant(key="whatif-partial-exit", module="replay.py", scope="_exit",
           find="first = stamp", replace="break",
           breaks="a position bought back in two would hold only what the last buyback "
                  "closed, so the what-if of a partial close would mark half the trade"),
    Mutant(key="whatif-exit-commission", module="replay.py", scope="what_if",
           find="exit_cash -= sum(c for c in commissions if c is not None)",
           replace="exit_cash += sum(c for c in commissions if c is not None)",
           breaks="a settlement held to would pay back twice the closing commission it "
                  "never paid, so the exact figure would be off by it"),
    Mutant(key="whatif-window", module="barplan.py", scope="bars_manifest",
           find="max(end, beyond(closed_at, expiry, moment) or end)", replace="end",
           breaks="no bar past a closed hold's own window would be asked for while the "
                  "source still serves it, so the what-if of every hold would end two "
                  "sessions after its exit, and an expired contract's never get its closes"),
    Mutant(key="reference-absent", module="barplan.py", scope="fetch_requests",
           find="absent or (request.may_not_exist and exc.status == _NO_DATA)",
           replace="absent",
           breaks="a reference contract listed after the days it is asked for would fail "
                  "the prices job on every run"),
    Mutant(key="reference-served", module="barplan.py", scope="bars_manifest",
           find="parts and expiry is not None and expiry > served and name",
           replace="parts and expiry is not None and name",
           breaks="every expiry the journal ever held would be asked for a reference the "
                  "source removed long ago, a run of 404s on each start"),
    Mutant(key="prune-dry-run", module="archive.py", scope="prune_archive",
           find="not apply or not groups",
           replace="not groups",
           breaks="a dry-run prune would delete the archived duplicates it was only "
                  "meant to list"),
    Mutant(key="bar-rank", module="bars.py", scope="upsert_bars",
           find="_RANK_GUARD",
           replace='""',
           breaks="a lower-trust source fetched later, the demo's synthetic bars, would "
                  "overwrite a real Yahoo bar at the same stamp"),
    Mutant(key="current-book", module="stored.py", scope="book_dates_sql",
           find='f"SELECT broker, account_id, MAX(d) AS book_date FROM ( SELECT broker, '
                'account_id, report_date AS d FROM position_snapshots{nav}) GROUP BY '
                'broker, account_id"',
           replace='f"SELECT broker, account_id, MAX(d) AS book_date FROM ( SELECT broker, '
                   'account_id, report_date AS d FROM position_snapshots WHERE '
                   'asset_category = \'OPT\'{nav}) GROUP BY broker, account_id"',
           breaks="the newest date that had an option is a stale book once the option "
                  "book goes flat, so a sold option stays on the Positions tab"),
    Mutant(key="nav-flat-per-category", module="stored.py", scope="_nav_flat_where",
           find='f"{figure}_base = 0" if figure else ""',
           replace='"stock_base = 0 AND options_base = 0" if figure else ""',
           breaks="an account whose NAV still prices stock would never read its option "
                  "book as flat, so options that all closed on a day with no position "
                  "row would stay on the Positions tab"),
    Mutant(key="keep-claim", module="ledger.py", scope="prune_runs",
           find="newest_scheduled is not None",
           replace="False",
           breaks="pruning a job's history past `RUN_HISTORY` could delete the run that "
                  "claimed the latest scheduled instant, making it due again and "
                  "spending another IBKR request on it"),
    Mutant(key="busy-no-reset", module="ledger.py", scope="_folded",
           find='row["status"] == RunStatus.RUNNING or not (cause is None or cause.counts)',
           replace='row["status"] == RunStatus.RUNNING',
           breaks="a backed-off job whose run met another fetch's lock once would read "
                  "as healthy again and poll IBKR every tick until it failed five more "
                  "times"),
    Mutant(key="dev-not-page-key", module="settings.py", scope="",
           find='("query_id", "confirm_query_id", "tiles")',
           replace='("query_id", "confirm_query_id", "tiles", "dev")',
           breaks="a page open in another tab could turn dev mode on over the "
                  "unauthenticated HTTP surface"),
    Mutant(key="lock-exclusive", module="locks.py", scope="locked",
           find="_try_lock(handle)",
           replace="True",
           breaks="two processes would hold the same lock at once, so a migration or a "
                  "fetch that must happen once could run twice side by side"),
    Mutant(key="log-idempotent", module="logs.py", scope="configure",
           find="existing",
           replace="False",
           breaks="configuring logging twice in one process, as a second `serve` does, "
                  "would stack another file handler and write every line twice"),
    Mutant(key="never-overwrite", module="install.py", scope="relocate",
           find="_holds_statements(Home.at(home))",
           replace="False",
           breaks="importing another download's journal would set aside a home journal "
                  "that already holds statements and serve the import in its place"),
    Mutant(key="zip-slip", module="updates.py", scope="_members",
           find='path.is_absolute() or ".." in path.parts or "\\\\" in info.filename',
           replace="False",
           breaks="a release archive holding a `../` entry would write outside the "
                  "staging folder when it is unpacked"),
    Mutant(key="restart-code", module="envelope.py", scope="",
           find="RESTART = 75",
           replace="RESTART = 76",
           breaks="a server asking to be started again would exit with a code the "
                  "previous release's launcher does not read as a restart, leaving the "
                  "app stopped after an update"),
    Mutant(key="cannot-restart", module="config.py", scope="cannot_relaunch",
           find="supervised()",
           replace="False",
           breaks="a server the launcher started would refuse every restart and "
                  "in-place update the page asks for"),

    # Runtime and surfaces: the fetch budget, the jobs, the server's guards.
    Mutant(key="cooldown-order", module="flex.py", scope="_fetch_archived",
           find="if not force:\n    _check_cooldown(archive_dir, query_id, expect.cooldown_s)",
           replace="pass",
           breaks="the request-budget guard would be gone: every call spends an IBKR "
                  "request against a lockout allowance"),
    Mutant(key="period-ends-today", module="flex.py", scope="fetch",
           find="clock.today() - timedelta(days=1)",
           replace="clock.today()",
           breaks="a statement period ending today would be sent to IBKR, which refuses "
                  "it, and the refusal costs a request against the lockout allowance"),
    Mutant(key="period-one-end", module="flex.py", scope="_check_period",
           find="(fd is None) != (td is None)",
           replace="fd is None and td is not None",
           breaks="a period override with only a start date would be dropped without a "
                  "word, and the query's own 30 days fetched in its place"),
    Mutant(key="loopback", module="web.py", scope="serve",
           find="_Server((HOST, port), partial(_Handler, cfg))",
           replace='_Server(("0.0.0.0", port), partial(_Handler, cfg))',
           breaks="an unauthenticated brokerage dashboard could bind a public interface"),
    Mutant(key="origin-port", module="web.py", scope="_origin_is_same",
           find='origin.strip().lower() in {f"http://{authority}" '
                'for authority in _authorities(host, port, *_HOST_NAMES)}',
           replace='urllib.parse.urlsplit(origin.strip().lower()).hostname '
                   'in {host.lower(), *_HOST_NAMES}',
           breaks="a page served by any other local process, a dev server on another "
                  "port, could post to the journal and spend its IBKR request budget"),
    Mutant(key="host-rebinding", module="web.py", scope="_host_is_self",
           find="header.strip().lower() in _authorities(host, port, *_HOST_NAMES)",
           replace='header.strip().lower().endswith(f":{port}")',
           breaks="a page on another domain that re-points its name at 127.0.0.1 could "
                  "read the whole account through DNS rebinding"),
    Mutant(key="static-root", module="web.py", scope="_Handler._document",
           find="ctype and root in asset.parents and asset.is_file()",
           replace="ctype and asset.is_file()",
           breaks="a GET could read any script, stylesheet, image or font on the disk "
                  "that the server's user can read"),
    Mutant(key="restart-on-ok", module="web.py", scope="_Handler._dispatch",
           find='self._restarts = route.restarts and reply.get("ok") is True',
           replace="self._restarts = route.restarts",
           breaks="a failed update download, which stages nothing, would still restart "
                  "the server"),
    Mutant(key="refused-after-years", module="web.py", scope="_says",
           find="cause in _STOPS and detail and status is not RunStatus.OK",
           replace="cause in _STOPS and detail",
           breaks="a history import that brought years before IBKR refused an older one "
                  "would read as a failed Flex request"),
    Mutant(key="worded-bug", module="web.py", scope="_says",
           find="role in _WORDED and (cause is not None or status in (RunStatus.OK, "
                "RunStatus.NOTHING))",
           replace="role in _WORDED",
           breaks="a sync that failed by a bug would read as its exception alone, not "
                  "as a statement sync that failed"),
    Mutant(key="drain-shut-write", module="web.py", scope="_Handler._drop",
           find="self.connection.shutdown(socket.SHUT_WR)", replace="pass",
           breaks="a client sent a refusal before its body was read would wait out the "
                  "whole drain before its reply ended"),
    Mutant(key="save-while-stopping", module="web.py", scope="_collect_now",
           find="cfg.stopping.reason is not None", replace="False",
           breaks="a query id or token saved once the server's stop had begun would say "
                  "it is fetching from IBKR now, while a stopping server starts no run"),
    Mutant(key="sync-snapshot-noop", module="sync.py", scope="sync_journal",
           find="unit.snapshot_due = fold_changed or ingested.new_activity",
           replace="unit.snapshot_due = True",
           breaks="every sync that brought nothing would take a snapshot, filling the "
                  "retention with identical copies and evicting the one taken before "
                  "the change that mattered"),
    Mutant(key="history-stop", module="sync.py", scope="import_history",
           find='log.warning("history import stopped at %s: %s", stopped, exc)',
           replace="continue",
           breaks="a history import refused at one year would go on asking IBKR for "
                  "every older year, spending a request on each to meet the same refusal"),
    Mutant(key="sync-empty-ok", module="jobs.py", scope="_sync",
           find='RunStatus.OK if result["changed"] or result["settled"] or result["archived"]'
                ' else RunStatus.NOTHING',
           replace="RunStatus.OK",
           breaks="a sync that collected nothing would record `ok`, so the journal "
                  "would report health while nothing was being collected"),
    Mutant(key="demo-no-ibkr", module="runner.py", scope="run_job",
           find='raise Refused("demo", DEMO_REFUSAL)',
           replace="pass",
           breaks="a sync run in the demo journal would read the real journal's Flex "
                  "token and spend an IBKR request fetching into synthetic data"),
    Mutant(key="broker-failure-keeps-claim", module="runner.py", scope="_gives_back",
           find="outcome.status == RunStatus.FAILED and not job.spends_broker_request",
           replace="outcome.status == RunStatus.FAILED",
           breaks="a sync that failed after its request may have reached IBKR would give "
                  "its noon instant back and be retried the same day, spending a second "
                  "request"),
    Mutant(key="empty-ledger-unknown", module="runner.py", scope="_owed",
           find="not ever_ran and stamp < since",
           replace="False",
           breaks="the first tick after a journal is rebuilt from its archive would "
                  "catch up every daily job, spending an IBKR request nobody asked for"),
    Mutant(key="cooldown-not-failure", module="outcome.py", scope="Cause",
           find='COOLDOWN = "cooldown", _Facts(RunStatus.NOTHING, tone="warn")',
           replace='COOLDOWN = "cooldown", _Facts(tone="warn")',
           breaks="a run the cooldown refused would record `failed` and count toward "
                  "the backoff, though nothing was wrong and nothing was asked"),
    Mutant(key="job-contained", module="scheduler.py", scope="_contained",
           find='log.exception("%s failed", job.name)',
           replace="raise",
           breaks="one job that raises would end the pass, so the jobs after it would "
                  "not run for as long as it keeps failing"),
    Mutant(key="heartbeat-stale", module="collection.py", scope="jobs_data",
           find="age is not None and age <= STALLED_AFTER_S",
           replace="age is not None",
           breaks="a scheduler that died hours ago would still read as running, so the "
                  "header would never say background collection stopped"),
    Mutant(key="annual-filter", module="state.py", scope="build_state",
           find="[period_data(s) for s in annual_stats(conn)]",
           replace="[period_data(s) for s in annual_stats(conn) "
                   "if selected is None or s.month.startswith(selected[:4])]",
           breaks="the Annual tab would follow a month control it does not display"),
    Mutant(key="stale-server", module="state.py", scope="_code_mtime",
           find='max(p.stat().st_mtime for p in _PACKAGE.glob("*.py"))',
           replace='min(p.stat().st_mtime for p in _PACKAGE.glob("*.py"))',
           breaks="a server left running across an update that changed only some "
                  "modules would serve old figures under the new page and never ask "
                  "for a restart"),
    Mutant(key="token-service", module="keychain.py", scope="_Keyring.next_call",
           find="keyring.get_password(service, keyring_account())",
           replace='keyring.get_password(service + "-old", keyring_account())',
           breaks="a read under another service name than the save's would find no token "
                  "for every reader who saved one"),
    Mutant(key="dark-wake-busy", module="keychain.py", scope="read",
           find="_status(answer) == DARK_WAKE_STATUS",
           replace="False",
           breaks="a scheduled sync during a dark wake would record a failed run that "
                  "counts toward the backoff and keeps its claim, instead of retrying "
                  "shortly"),
    Mutant(key="net-truncated", module="net.py", scope="_ask",
           find="(urllib.error.URLError, OSError, ValueError, http.client.HTTPException)",
           replace="(urllib.error.URLError, OSError, ValueError)",
           breaks="a reply broken off mid-way would escape every feed as a traceback "
                  "rather than a fetch error, and fail the whole job or request"),
    Mutant(key="table-width", module="render.py", scope="table",
           find="max(len(headers[i]), *(len(r[i]) for r in cells))",
           replace="max(len(r[i]) for r in cells)",
           breaks="a header longer than its column would overflow and misalign the table"),
    Mutant(key="asset-sentinel", module="cli.py", scope="_asset_filter",
           find='raw.strip().upper() == "ALL"',
           replace="False",
           breaks="`friction --assets ALL` would scope the report to a category named "
                  "ALL, which matches nothing, so it would report no data, and "
                  "`history --assets ALL` would be refused at the parser"),
    Mutant(key="demo-real-unreadable", module="demo.py", scope="_holds_real_statement",
           find="pass",
           replace="continue",
           breaks="a real statement whose header cannot be read would not stop the demo "
                  "from writing synthetic data beside it, where it could not be told "
                  "from real data afterwards"),

    # Feeds and market data.
    Mutant(key="et-zone", module="clock.py", scope="epoch_et",
           find="return int(naive.replace(tzinfo=MARKET_TZ).timestamp())",
           replace="return int(naive.replace(tzinfo=UTC).timestamp())",
           breaks="every fill marker would sit four or five hours off its bar"),
    Mutant(key="bar-stub", module="marketdata.py", scope="_on_grid",
           find="return [bar for bar in bars if bar.ts % seconds == phase]",
           replace="return bars",
           breaks="the source's synthetic live bar would be stored as a real one"),
    Mutant(key="null-close", module="marketdata.py", scope="parse_chart",
           find="number(closes[index])",
           replace="number(closes[index]) or 0.0",
           breaks="a session with no print on a quiet strike would store a close of "
                  "zero, drawn as the option's value collapsing to nothing rather than "
                  "as a gap"),
    Mutant(key="impact-default", module="events.py", scope="parse_events",
           find='impact = str(row["impact"])',
           replace='impact = str(row["impact"]) if row["impact"] in IMPACT_ORDER else LOW',
           breaks="a high-impact release would be filed as Low, so the calendar "
                  "de-emphasises the one day that mattered and says nothing"),
    Mutant(key="calendar-replace", module="events.py", scope="replace_span",
           find='"DELETE FROM market_events WHERE source = ? AND starts_at >= ? AND starts_at < ?"',
           replace='"DELETE FROM market_events WHERE 0 AND source = ? AND starts_at >= ? '
                   'AND starts_at < ?"',
           breaks="a release either feed moves would stay listed at its old time as "
                  "well as its new one"),
    Mutant(key="events-window", module="events.py", scope="upcoming",
           find='f"SELECT {\', \'.join(f.name for f in fields(StoredEvent))} FROM '
                "market_events WHERE starts_at >= ? AND starts_at < ? ORDER BY starts_at, "
                'country, title"',
           replace='f"SELECT {\', \'.join(f.name for f in fields(StoredEvent))} FROM '
                   "market_events WHERE starts_at BETWEEN ? AND ? ORDER BY starts_at, country, "
                   'title"',
           breaks="a holiday on the Monday after a Market week would be counted on both "
                  "weeks' pages, in chips and totals the strip cannot show"),
    Mutant(key="ahead-calibrate", module="events.py", scope="refresh_ahead",
           find="calibrate(fetch(wednesday), requested=wednesday, "
                "held=[(r[0], r[1], r[2]) for r in held])",
           replace="MEASURED",
           breaks="the day Nasdaq fixes its dates, every release listed ahead would be "
                  "filed a day early, next week's claims on the Wednesday"),
    Mutant(key="ahead-clock", module="events.py", scope="",
           find="(-4, -5)",
           replace="(-4,)",
           breaks="if Nasdaq's clock follows New York onto UTC-5 on 1 Nov, nothing "
                  "would line up and the days ahead would stop refreshing all winter"),
    Mutant(key="ahead-reach", module="events.py", scope="refresh_ahead",
           find="_unlisted(reply)",
           replace="False",
           breaks="a Monday that asks one day past Nasdaq's reach would fail the whole "
                  "listing, so next week and the week after stop refreshing"),
    Mutant(key="ahead-overlap", module="events.py", scope="refresh_ahead",
           find="not is_listed_ahead(date.fromisoformat(et_day(row[1])), covered)",
           replace="False",
           breaks="a week ForexFactory serves would keep Nasdaq's rows beside its "
                  "own, so every release that week is listed twice"),
    Mutant(key="ahead-grade", module="events.py", scope="grade",
           find="_HIGH.search(title)",
           replace="False",
           breaks="next week's CPI, payrolls and FOMC would be graded Low, so the "
                  "Market tab's default filter hides the prints that move a US book"),
    Mutant(key="ahead-on-outage", module="events.py", scope="refresh_calendar",
           find="ahead = refresh_ahead(db_path, now=now, fetch=feeds.calendar_day)",
           replace="ahead = error or refresh_ahead(db_path, now=now, fetch=feeds.calendar_day)",
           breaks="while ForexFactory is down or backing off, the days ahead would not "
                  "be refreshed either, which is when they are most worth having"),
    Mutant(key="vol-thin", module="vol.py", scope="realised_vol",
           find="if len(rets) < MIN_RETURNS:\n    return None",
           replace="if len(rets) < 2:\n    return None",
           breaks="a symbol with three closes would report a confident volatility, so "
                  "a row added yesterday reads as measured rather than as unknown"),
    Mutant(key="rank-degenerate", module="vol.py", scope="rank",
           find="if high == low:\n    return Rank(None, low, high)",
           replace="if high == low:\n    return Rank(RANK_MIDPOINT, low, high)",
           breaks="a symbol whose realised vol was identical across its whole "
                  "trailing year would report a rank of 50.0, the middle of a range "
                  "that does not exist, where the only honest answer is a dash"),
    Mutant(key="bx-gate", module="trend.py", scope="bxtrender_short",
           find="len(usable) < MIN_SETTLED",
           replace="len(usable) < SHORT_L2 + SHORT_L3",
           breaks="a symbol holding 40 closes would report a B-Xtrender reading from "
                  "inside the warm-up, up to 27 points off its settled value and with "
                  "a sign that can still flip, while the caption still says 120"),
    Mutant(key="typed-earnings-day", module="watchlist.py", scope="fields",
           find="parse_day(typed) is None",
           replace="False",
           breaks="a typed earnings date of 2026-13-45 would be stored and printed as "
                  "the date in force, with no countdown beside it"),
    Mutant(key="alert-price", module="watchlist.py", scope="fields",
           find="level > 0 and math.isfinite(level)",
           replace="math.isfinite(level)",
           breaks="a word or a negative number typed as an alert would be stored as a "
                  "level below zero, which an above alert crosses at every price"),
    Mutant(key="absent-field-kept", module="watchlist.py", scope="write",
           find="[c for c in FIELDS if c in values]",
           replace="list(FIELDS)",
           breaks="re-adding a watched symbol from the page's add form, which sends no "
                  "note, would blank its note, its typed earnings date and both alerts"),
    Mutant(key="earnings-throttle", module="earnings.py", scope="parse_earnings",
           find='code == "400"',
           replace='code not in (None, "200")',
           breaks="a throttled or failing Nasdaq reply would read as no earnings and "
                  "wipe a stored date that is still right, then not ask again for a day"),
    Mutant(key="merge-by-conid", module="barplan.py", scope="bars_manifest.keep",
           find="request.key",
           replace="request.conid",
           breaks="an underlying wanted hourly across a short put and daily across a "
                  "LEAP would be asked at one size only, so one of the two replays "
                  "draws no underlying"),

    # Rules whose code moved between modules.
    Mutant(key="qty-lossless", module="statement.py", scope="exact_quantity",
           find="whole if abs(value - whole) < 1e-9 else value", replace="whole",
           breaks="a 0.0007-share fill would be stored as 0 shares"),
    Mutant(key="held-scope", module="stored.py", scope="book_join_sql",
           find='f" JOIN ({book_dates_sql(asset_category)}) b ON b.broker = p.broker" f" AND '
                'b.account_id = p.account_id AND b.book_date = p.report_date"',
           replace='f" JOIN ({book_dates_sql(asset_category)}) b ON b.broker = p.broker AND '
                   'b.book_date = p.report_date"',
           breaks="a lagging account's held positions would be read at another account's newer "
                  "date, so a position still open reads as gone"),
    Mutant(key="fx-rate-guard", module="stored.py", scope="fx_quotes",
           find="p.fx_rate_to_base > 0", replace="True",
           breaks="a stored rate of zero would be offered as a quote, and restating a figure "
                  "by it divides by zero"),
    Mutant(key="fx-self-quote", module="stored.py", scope="fx_quotes",
           find="currency == base", replace="False",
           breaks="the base currency would be offered as an alternative to itself, a toggle "
                  "entry that restates nothing"),
    Mutant(key="fee-kind", module="ibkr.py", scope="CashKind",
           find="FEE = ('FEES',)", replace="FEE = ('FEES', 'INT')",
           breaks="broker interest received would be booked as a fee: its type holds INT but "
                  "not FEES"),
    Mutant(key="note-token", module="ibkr.py", scope="has_code",
           find="code in split_codes(notes)", replace="code in (notes or '')",
           breaks="a fill flagged AFx (an automatic conversion) would also read as carrying A, "
                  "an assignment"),
    Mutant(key="calendar-status", module="jobs.py", scope="_market",
           find="None if done.error is None else cause_of(done.error)",
           replace="None if done.error is None or not isinstance(done.ahead, Exception) else "
                   "cause_of(done.error)",
           breaks="a rate-limited or failed ForexFactory run would record no cause whenever "
                  "the days ahead were rewritten, so an outage never reads failed"),
    Mutant(key="odte-empty-subset", module="scope.py", scope="keeping",
           find="Scope(keeps, frozenset(taken), "
                "{t: part for t, part in kept if taken[t] < held[t]})",
           replace="Scope(keeps, frozenset(taken) or None, "
                   "{t: part for t, part in kept if taken[t] < held[t]})",
           breaks="a 0DTE selection holding no fill would widen to every option, so an empty "
                  "0DTE tab shows the whole book"),
    Mutant(key="reversal-one-card", module="campaigns.py", scope="link",
           find="len({episodes[i].conid for i in touched}) > 1",
           replace="len({episodes[i].conid for i in touched}) >= 1",
           breaks="the two sides of a position reversed through zero would join into one "
                  "Trades card"),
    Mutant(key="buyback-side", module="strategies.py", scope="classify",
           find="(side == 'BUY') != ibkr.closes(marker)", replace="side == 'BUY'",
           breaks="buying back a short put would be named a Long put"),
    Mutant(key="iv-no-arbitrage", module="blackscholes.py", scope="implied_vol",
           find="if not low <= price <= high:\n    return None", replace="pass",
           breaks="a price below intrinsic or above the no-arbitrage ceiling would be given a "
                  "fabricated implied vol instead of a gap"),
)
