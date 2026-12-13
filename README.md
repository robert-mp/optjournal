# optjournal

An options trading journal backed by IBKR's Flex Web Service. It fetches your
activity statements, archives them, folds them into SQLite, and serves a local
dashboard with cost, history, annual and 0DTE views.

The dashboard is branded **Bitácora**, Spanish for a ship's logbook and for
the binnacle that housed the compass beside it. `optjournal` stays the name of
the package, the CLI and the database; the page is the only thing the brand
touches.

Local tool, one journal per install: single user, loopback only, no
authentication, and your data never leaves the machine. Several people can each
run their own copy; an install is never shared between them.

## Getting started (no terminal)

1. On GitHub, click **Code → Download ZIP**, and open the ZIP to unpack it.
2. Open the unpacked folder and double-click the Start file:
   - **Mac:** `Start optjournal.command`. The first time, macOS says it cannot
     check the file. Open **System Settings → Privacy & Security**, scroll down,
     click **Open Anyway**, and confirm. On older macOS, right-click the file
     and choose **Open** instead.
   - **Windows:** `Start optjournal.bat`. If Windows says it protected your PC,
     click **More info → Run anyway**.
3. A window opens and the first start installs what optjournal needs, which takes
   a minute. Then your browser opens the journal. **Keep that window open** while
   you use it; closing it stops optjournal.
4. In the page, open Settings (the gear) and paste your IBKR Flex token and query
   id. Saving them starts collecting by itself: the last year first, then the
   older years IBKR keeps, then each trading day's statement the day after,
   while optjournal is open. The dot on the Sync button says whether the journal
   is up to date, and a banner appears only when something needs you. The query
   needs the sections listed under
   [What the Activity Statement query needs](#what-the-activity-statement-query-needs).

**Updates:** when a new version is out, the page shows a banner. Click
**Update**, and optjournal installs it and reloads by itself.

**Your journal lives in your user folder**, not in the downloaded one:
`~/Library/Application Support/optjournal` on a Mac, `%APPDATA%\optjournal` on
Windows. Every version finds it there, so you can delete old downloads. If you
used a download from before this existed, the page offers to bring that journal
across: click **Use this journal**.

## Requirements (for the terminal)

- Windows 10 or 11, macOS or Linux
- [uv](https://docs.astral.sh/uv/), which installs the Python version that
  `.python-version` names
- An IBKR account with a **Flex Web Service** token and an **Activity
  Statement** Flex query. Settings in the page says where in Client Portal to
  make each.

### What the Activity Statement query needs

The journal reads six sections of the query. Turn each one on, and tick
**Select All** for its fields, because the journal reads many of them.

| Section | What it feeds |
|---|---|
| Account Information | The account's base currency. Without it a statement is refused, unless Net Asset Value (NAV) in Base is on. |
| Trades | Every fill. P&L, commissions, wins and losses, the calendar and the Trades tab all come from it. The currencies your options trade in, with IBKR's rate on each fill, also give the page its currency switch. |
| Open Positions | What you hold on each statement date, for Holdings under Portfolio. Without it Holdings is empty, and a position opened before your oldest statement reads as closed. |
| Cash Transactions | Fees, dividends, withholding tax and deposits, for the Costs tab and the Portfolio tab. |
| Net Asset Value (NAV) in Base (named Equity Summary in Base in the statement file) | Your account value each day, for Gain % of Net Liq, the Portfolio tab and each holding's share of the account. |
| Financial Instrument Information | Contract details. They identify the stock behind an option you hold but have no fill for, so that stock's price chart still loads. |

## Install

```bash
git clone <repo-url> optjournal && cd optjournal
uv sync
uv run optjournal setup      # asks for the token and query id, then collects
uv run optjournal serve      # dashboard on http://127.0.0.1:8765
```

The commands are identical in PowerShell, Command Prompt and Unix shells because
`uv run` selects the virtual environment's platform-specific executable. On
Windows, the app uses Windows Credential Manager for the Flex token and includes
the timezone data Python needs for US market hours.

`setup` asks for two things: the Flex token, which it writes to the OS keyring
without echoing it, and the Flex Query ID, which it stores in
`.optjournal.json` beside the database. It then runs the journal's first
collection, as saving a token in the page does: the statement sync, which spends
one request and so confirms both work against IBKR, then the prices and the
calendar. `--no-verify` skips
it; `--query-id` and `--token-stdin` make it scriptable.

A token expires, and replacing it does not need a terminal: Settings in the page
takes a new one and writes it to the same keyring entry. The page can replace the
token but never read it back, so it reports presence and never a value. Saving
one starts a fetch by itself.

On macOS the keychain may ask whether optjournal (it can appear as Python) may
read the token. Choose **Always Allow**. **Allow** grants a single read, and
optjournal asks the keychain afresh for every read, so with **Allow** every Check
and every scheduled sync asks again.

No IBKR account handy? `uv run optjournal demo` writes synthetic data to a
`demo` folder in the journal's home, and `uv run optjournal serve --demo` browses
it.

## Updating

```bash
uv run optjournal update            # fast-forward, resolve deps, migrate
uv run optjournal update --check    # report what is new, change nothing
```

It refuses rather than merges: fast-forward only, and uncommitted changes to
tracked files stop it before it touches the network (untracked files, such as the
`.DS_Store` Finder leaves, do not). It installs exactly the `uv.lock` it pulled,
then migrates the journal with the new code, or, while optjournal is running,
leaves the migration to the restart it asks for.

Restart a running `serve` afterwards; the command says so, and so does the page,
in a banner with a **Restart now** button. Opened with its Start file, the
launcher starts optjournal again; a `serve` run from a shell or under launchd
starts itself again in place, as the same process (macOS and Linux; run by hand on
Windows it has to be stopped and started).

## Commands

`optjournal --help` lists everything. The ones you will use:

| command | what it does |
|---|---|
| `setup` | store the Flex token and query id, then run the first collection with them |
| `sync` | fetch the newest statement, ingest it, report what is new |
| `confirms` | fetch today's fills from a Trade Confirmation query (same session, not next-day) |
| `serve` | the dashboard, plus the in-process scheduler |
| `update` | fast-forward a git clone to the latest published commit |
| `prepare` | move the journal to its home folder (the Start file runs this) |
| `history` | closed-position P&L, round trip by round trip |
| `positions` | the current option book |
| `friction` | what the broker cost, across the journal's whole history |
| `demo` | synthetic data in `demo/`, never in `raw/` |

Every reporting command takes `--json`.

`friction` reads the journal: every ingested fill, over the account's whole
history, narrowable to any set of asset categories and to a month or a year.

```
optjournal friction                       the whole account
optjournal friction --assets OPT          options only
optjournal friction --assets OPT CASH     options and the conversions to trade them
optjournal friction --month 2026-08       one month (or a year: 2026)
```

## Configuration

| what | where | set by |
|---|---|---|
| Flex token | OS keyring | `optjournal setup`, or Settings in the page |
| Flex Query ID | `.optjournal.json` | `optjournal setup`, or Settings in the page |
| Confirms Query ID | `.optjournal.json` | Settings in the page, or `$OPTJOURNAL_CONFIRM_QUERY_ID`, which outranks it. Optional |
| tastytrade client secret and refresh token | OS keyring | Settings in the page. Optional: the Watchlist's IV rank and earnings dates |
| Database, archive, settings | the journal's home (below) | `--db` / `--archive`, `$OPTJOURNAL_HOME` |

The query id can also come from `--query-id` or `$OPTJOURNAL_QUERY_ID`. The
flag outranks the variable, and both outrank the saved id. A running `serve`
reads the saved ids per request and per job run, so a new one saved in Settings
is used by the next sync without a restart (unless a flag or a variable
outranks it, which Settings then says).

The journal's home is `$OPTJOURNAL_HOME` if set. Otherwise it is the code folder
if that already holds a journal, so a git clone that keeps its journal beside the
code works untouched. Otherwise it is the per-user folder, which is where a
download's journal lives (`$XDG_DATA_HOME/optjournal`, else
`~/.local/share/optjournal`, on Linux).

### The Watchlist's IV rank and earnings dates

The IV rank on the Watchlist is tastytrade's own figure, the one their platform
shows, read from their API with your account. It is optional: without it the
column is not drawn. Connected, tastytrade is also the second source for an
earnings date: Nasdaq is asked first, because it says whether a date is announced
or estimated, and tastytrade fills in a symbol Nasdaq has no date for. A date you
typed outranks both. To connect it, on tastytrade's website go to Manage → My
Profile → API → OAuth Applications and create an OAuth client with the **read**
scope only: the journal never places an order. The redirect URI can be any
address on localhost, since a personal grant never uses it. Save the client
secret it shows once, then use Manage → Create Grant on that client for the
refresh token, and paste both into Settings. Saving asks tastytrade whether it
accepts them and stores nothing it refuses. To cut the journal off, delete the
grant there.

## Publishing an update

Friends on a downloaded ZIP update from GitHub Releases, not from `main`, so a
version reaches them only when you publish it. One command publishes it, and only
for a commit whose CI passed on `main`:

1. Write the release notes to a file. They are what the banner shows under
   **What's new**.
2. Run `scripts/release VERSION NOTES [BRANCH]`, for example
   `scripts/release 0.4.5 ~/notes.md feat/x`. Log `gh` in first (`gh auth login`).

It works in the main checkout, even when you run it from a worktree, and refuses,
changing nothing, unless that checkout is a clean `main`, VERSION is untagged and
newer than `main`'s (unless you are resuming as below), and BRANCH fast-forwards
`main`. It then bumps the version, commits it as `chore(release): VERSION`, pushes
`main` and waits for that commit's `quality` run on Ubuntu and Windows. Only if
the run passes does it publish `vVERSION`, at that same commit.

Your own copy runs from this checkout, so it gets the merged code before CI
finishes, and keeps it if CI fails.

If CI fails, the script publishes nothing and prints the run's link. For a flaky
failure, rerun the failed jobs with `gh run rerun RUN_ID --failed`, then run the
same `scripts/release` command again. It finds the version already bumped and
pushed, so it goes straight to waiting for CI. For a real failure, commit the fix
to `main`, or to a branch on top of it that you pass as BRANCH, and run the
command again.

Their page offers it the next time it loads, and their server asks GitHub at
most once per `updates.CHECK_EVERY_S`. A release whose code is not the version
its tag names is refused, and so is one that would contain any journal file.

## Wins and losses

Net P&L and commission are what IBKR booked on each fill, on the fill's trade
date, so every month reconciles with the statement and a partial close counts
the day it fills. A fill from today's Trade Confirmation carries the journal's
estimate, marked as one, until the next statement books IBKR's own. The
scoreboard counts closes. Each time you close all or part of a contract counts
once, as a win or a loss on that day, and the fills of one order on one day are
one close. So buying back 2 of 4 puts is one outcome while the other 2 stay
open, and a month's closes add up to its Net P&L. Each leg of a strangle, and
each leg of a roll, is its own win or loss, which is what a broker trade log
shows, so the scoreboard reconciles against one directly.

The Trades tab groups those contracts into positions, so a roll or a multi-leg
structure is one card there.

## Your data

Nothing is uploaded. What lives on disk:

- `raw/` holds your archived statements. They contain your account number,
  legal name and every fill, so they are **deliberately not version
  controlled**, and `.gitignore` carries two spellings of the rule plus a note
  explaining why.
- `journal.db` holds what the statements say and what you added. `optjournal
  ingest` rebuilds the first from `raw/`. It cannot rebuild your write-ups, the
  cards you linked by hand, your watchlist, or the calendar's past weeks (the
  feed serves only the current one), and it does not re-read the day's Trade
  Confirmations. So back up `journal.db` as well as `raw/`. The journal keeps
  copies of itself in `snapshots/`, taken before a migration and after a sync
  that brought new fills or cash rows.
- The Flex token lives in the OS keyring only. It is never a file in this tree
  and never printed. The tastytrade client secret and refresh token are kept
  the same way.

## Development

The quality gate is the Lint, Type check and Test steps of
`.github/workflows/quality.yml`: `uv run ruff check`, `uv run mypy` and
`uv run pytest`. The page checks need node and the test Chromium, which CI
installs first; locally they skip without them.
