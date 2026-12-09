"""The statement archive: where each Flex reply is written, the names it is
filed under, and the maintenance that collapses redundant files.

Why the maintenance is needed at all. IBKR regenerates an Activity Statement
once per calendar day and re-serves identical bytes for the rest of it, so a
second fetch that day brings a byte-for-byte copy. `store` dedupes at write
time; `prune` collapses copies that reached the archive any other way.

Two kinds of redundancy, treated very differently:

* **Byte-identical duplicates.** Provably zero information loss -- the files
  have the same sha256. Safe to delete, and that is what `prune` does.
* **Period-subsumed files**, where one statement's date range sits entirely
  inside another's. Usually redundant, but not provably: a superset range
  from a query template with fewer sections enabled would contain less data
  despite covering more days. These are *reported* and never deleted.

Provenance is preserved rather than broken. Rows in `trades`,
`cash_transactions`, `position_snapshots` and `equity_summaries` carry the
`source_file` they came from, and the tables disagree about which duplicate that
is: a byte-identical copy restates nothing, so a trade or cash row keeps the
copy that first brought it, the oldest (the write policy is `ingest`'s), while
the snapshots and NAV replace on conflict so they point at the newest. Deleting
files without fixing that would dangle a foreign key and leave rows claiming
to originate from a file that no longer exists. Because the duplicates are
byte-identical, re-pointing them at the retained copy is accurate, not a
fudge: that file contains exactly the same statement.

The retained copy is one the journal has a `statements` row for, when there is
one: a copy restored under an older name was skipped at ingest as a duplicate and
has none, and re-pointing rows at it would leave them referencing nothing.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from collections import defaultdict
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import Any, TypedDict

from optjournal import clock, ibkr
from optjournal.db import open_journal, repoint, write
from optjournal.locks import locked, write_atomic
from optjournal.statement import (
    StatementMeta,
    StatementUnreadable,
    read_archived,
    read_header,
    read_statement,
)
from optjournal.stored import coverage, original

log = logging.getLogger(__name__)

#: The archive's own lock, in the directory it guards. Every write and delete
#: there holds it, whoever calls: a prune must not delete a copy a store is
#: matching a reply against. Apart from `flex`'s fetch lock, which guards the
#: request budget and is held for a whole fetch.
ARCHIVE_LOCK = ".archive.lock"


def statement_files(archive_dir: Path) -> list[Path]:
    """Every archived Activity Statement, in name order. Files only: a directory
    named as one is no statement to any walker of the archive."""
    return sorted(path for path in archive_dir.glob(f"{ibkr.ACTIVITY.prefix}*.xml")
                  if path.is_file())


def archive_digest(path: Path) -> str | None:
    """SHA-256 of an archived statement, used to detect exact duplicates. None for
    one the reader cannot open, which is then a copy of nothing: it is named as an
    ingest names it."""
    try:
        return hashlib.sha256(read_archived(path)).hexdigest()
    except StatementUnreadable as exc:
        log.warning("%s", exc)
        return None


def _find_identical(raw: bytes, archive_dir: Path) -> Path | None:
    """An already-archived file byte-identical to `raw`, if one exists.

    IBKR generates an Activity statement once per calendar day and re-serves
    the same bytes for the rest of it -- verified: four fetches on one day
    returned identical content, same sha256 and the same whenGenerated of
    05:06:22. So the daily sync plus any manual one fetches exact duplicates,
    and writing a fresh timestamped file each time would grow the archive
    without adding information.

    Size is compared first so a full read is only done for real candidates.
    """
    size, digest = len(raw), hashlib.sha256(raw).hexdigest()
    for candidate in statement_files(archive_dir):
        if candidate.stat().st_size != size:
            continue
        if archive_digest(candidate) == digest:
            return candidate
    return None


def store(raw: bytes, header: StatementMeta, archive_dir: Path, *,
          at: datetime | None = None) -> tuple[Path, Path | None]:
    """Archive a Flex reply, named from `header`, its first block's.

    Returns (path_to_use, duplicate_of). A statement byte-identical to one already
    archived is not written again: `path_to_use` is the pre-existing file, so the
    archive holds exactly one copy of each distinct statement, and any other is
    named by the instant it was fetched, `at`, by default now.

    A confirm is ONE FILE PER DAY, the day its header's period ends, overwritten
    by each poll. The reason is in the payload: `whenGenerated` changes on every
    request, so the bytes are never identical and no content dedupe can collapse
    them -- polling through a session would archive a file and open a `statements`
    row per poll for one day of fills. Nothing is lost by overwriting. A confirm
    payload is CUMULATIVE for its period, so the last poll of the day is a
    superset of every earlier one, and the Activity Statement supersedes all of it
    tomorrow anyway. The day is the payload's own, never the poll's: an evening
    poll in Europe is already tomorrow in UTC.

    Matched and written under the archive's lock (`ARCHIVE_LOCK`), and written
    whole or not at all (`locks.write_atomic`): a process killed or a disk
    filling mid-write would otherwise leave a truncated `activity-*.xml` that every
    ingest lists as unreadable and no dedupe matches, or tear the confirm file a
    poll replaces.
    """
    with locked(archive_dir / ARCHIVE_LOCK):
        if header.kind is ibkr.CONFIRM:
            dest = archive_dir / f"{ibkr.CONFIRM.prefix}{header.to_date.replace('-', '')}.xml"
        elif existing := _find_identical(raw, archive_dir):
            return existing, existing
        else:
            dest = archive_dir / f"{ibkr.ACTIVITY.prefix}{clock.file_stamp(at)}.xml"
        write_atomic(dest, raw)
    return dest, None

@dataclass(slots=True)
class DuplicateGroup:
    """One set of byte-identical archive files."""

    digest: str
    #: The copy to retain. The oldest filename the journal holds a `statements`
    #: row for, or the oldest filename when it holds none (or there is no
    #: journal). Deterministic either way.
    keep: Path
    redundant: list[Path] = field(default_factory=list)
    #: Captured at construction. Reading sizes lazily would report zero once
    #: the files have been unlinked, making the applied run look like a no-op.
    bytes_reclaimed: int = 0


@dataclass(slots=True)
class PruneResult:
    applied: bool
    groups: list[DuplicateGroup]
    rows_repointed: dict[str, int] = field(default_factory=dict)
    statement_rows_removed: int = 0
    subsumed: list[tuple[str, str]] = field(default_factory=list)

    @property
    def files_removed(self) -> int:
        return sum(len(g.redundant) for g in self.groups)

    @property
    def bytes_reclaimed(self) -> int:
        return sum(g.bytes_reclaimed for g in self.groups)


def duplicate_groups(
    archive_dir: Path, conn: sqlite3.Connection | None,
) -> list[DuplicateGroup]:
    """Group archived statements by content, returning only real duplicates.

    With a journal, each group keeps a copy the journal ingested (see `keep`).
    """
    if not archive_dir.is_dir():
        return []

    # Hash only within same-size cohorts; distinct sizes cannot collide.
    by_size: dict[int, list[Path]] = defaultdict(list)
    for path in statement_files(archive_dir):
        by_size[path.stat().st_size].append(path)

    by_digest: dict[str, list[Path]] = defaultdict(list)
    for paths in by_size.values():
        if len(paths) < 2:
            continue
        for path in paths:
            if digest := archive_digest(path):
                by_digest[digest].append(path)

    ingested = _ingested_names(conn)
    groups = []
    for digest, paths in by_digest.items():
        if len(paths) < 2:
            continue
        ordered = sorted(paths)
        keep = next((p for p in ordered if p.name in ingested), ordered[0])
        redundant = [p for p in ordered if p != keep]
        groups.append(
            DuplicateGroup(
                digest=digest,
                keep=keep,
                redundant=redundant,
                bytes_reclaimed=sum(p.stat().st_size for p in redundant),
            )
        )
    return sorted(groups, key=lambda g: g.keep.name)


def _ingested_names(conn: sqlite3.Connection | None) -> set[str]:
    if conn is None:
        return set()
    return {r[0] for r in conn.execute("SELECT source_file FROM statements")}


def subsumed_candidates(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """Activity Statements whose period sits entirely inside another's.

    Reported for judgement, never deleted -- see the module docstring for why
    a wider date range does not guarantee a superset of the data.
    """
    rows = [
        dict(r)
        for r in conn.execute("SELECT source_file, MIN(from_date) AS from_date,"
                              " MAX(to_date) AS to_date FROM statements WHERE kind = ?"
                              " GROUP BY source_file", (ibkr.ACTIVITY.source_kind,))
    ]

    out: list[tuple[str, str]] = []
    for inner in rows:
        for outer in rows:
            if inner["source_file"] == outer["source_file"]:
                continue
            wider = (
                outer["from_date"] <= inner["from_date"]
                and outer["to_date"] >= inner["to_date"]
            )
            strictly = (
                outer["from_date"] < inner["from_date"]
                or outer["to_date"] > inner["to_date"]
            )
            if wider and strictly:
                out.append((inner["source_file"], outer["source_file"]))
                break
    return sorted(out)


def prune_archive(
    archive_dir: Path,
    db_path: Path | None,
    *,
    apply: bool = False,
) -> PruneResult:
    """Collapse byte-identical archive duplicates, re-pointing the journal at
    `db_path`, or none when None.

    Dry run unless `apply=True`, because this is the only operation in the
    project that deletes archived source data. Provenance is re-pointed to the
    retained copy before anything is removed, and the whole database change is
    one unit of work, so a failure cannot leave rows pointing at a deleted file.

    The groups, and so the keep and drop lists a dry run reports, are chosen
    the same way in both modes, so the dry run describes what --apply does.
    """
    # A dry run deletes nothing, so only an applied one holds the archive's lock.
    with locked(archive_dir / ARCHIVE_LOCK) if apply else nullcontext():
        with open_journal(db_path) if db_path else nullcontext() as conn:
            groups = duplicate_groups(archive_dir, conn)
            result = PruneResult(applied=apply, groups=groups, subsumed=(
                subsumed_candidates(conn) if conn is not None else []))
        if not apply or not groups:
            # Dry run: report against current state, nothing has changed.
            return result

        if db_path is not None:
            with write(db_path) as conn:
                for group in groups:
                    repointed, dropped = repoint(conn, group.keep.name,
                                                 [p.name for p in group.redundant])
                    result.statement_rows_removed += dropped
                    for table, rows in repointed.items():
                        if rows:
                            result.rows_repointed[table] = (
                                result.rows_repointed.get(table, 0) + rows
                            )

        # Files are unlinked only after the database agrees, so an interrupted run
        # leaves redundant files present rather than rows pointing at nothing.
        for group in groups:
            for path in group.redundant:
                path.unlink(missing_ok=True)

        # Reported from post-prune state, so the list never names a file this run
        # has just deleted.
        if db_path is not None:
            with open_journal(db_path) as conn:
                result.subsumed = subsumed_candidates(conn)
        return result


def _period_end(path: Path) -> str:
    """The last day a statement covers, empty when its header cannot be read."""
    try:
        return read_header(path).to_date
    except StatementUnreadable:
        return ""


def newest_statement(archive_dir: Path) -> Path | None:
    """The statement covering the latest period, or None if the archive is empty.

    A statement-store question, so it is answered beside the dedupe and prune
    that answer the others.

    ORDERED BY THE PERIOD, NOT THE FETCH. The filename stamp says when a file
    was downloaded, and a history import downloads 2022 today: ordered by stamp,
    `optjournal show` would read a four-year-old statement until the next daily
    sync. The stamp still breaks ties, so of two statements ending on the same
    day the later download wins.
    """
    files = sorted(statement_files(archive_dir), key=lambda p: (_period_end(p), p.name))
    return files[-1] if files else None


class Holding(Enum):
    """Where a journal's Activity Statements are (`holding`)."""

    #: In the journal.
    JOURNAL = "journal"
    #: Archived but not ingested: the journal holds none, and its archive holds
    #: one that reads, which an ingest folds in without asking IBKR, as a first
    #: sync does. A file an ingest cannot read, even one whose header reads, is
    #: skipped by it, so it is no statement here either.
    ARCHIVED = "archived"
    #: Nowhere: only a fetch brings one.
    NONE = "none"


def holding(conn: sqlite3.Connection, archive_dir: Path) -> Holding:
    """Where the journal on `conn`, whose archive is `archive_dir`, holds its
    Activity Statements. By `coverage`, so a journal holding only a confirmation
    holds none."""
    if coverage(conn).last is not None:
        return Holding.JOURNAL
    readable = any(_reads(path) for path in statement_files(archive_dir))
    return Holding.ARCHIVED if readable else Holding.NONE


def _reads(path: Path) -> bool:
    """Whether `path` reads whole as the Activity Statement an ingest stores."""
    try:
        read_statement(path)
    except StatementUnreadable:
        return False
    return True


#: What every report of an empty journal says to do: a journal starts collecting
#: with `setup`, which stores the token and the query id and runs the first
#: collection.
COLLECT = "Run `optjournal setup`"
NO_STATEMENTS = f"No archived statements. {COLLECT}."


def same_bytes_as(original: str) -> str:
    """What a report says of a twin: the ingested file it holds the same bytes as,
    which an ingest skips it for (`IngestResult.duplicate_of`)."""
    return f"same bytes as {original}"


class StatementRow(TypedDict):
    """One archived statement (`statements_data`)."""

    file: str
    bytes: int
    ingested: bool
    #: The ingested file this one holds the same bytes as, when it has no row of
    #: its own: a twin, which an ingest skips (`IngestResult.duplicate_of`).
    same_as: str | None
    #: What the archive's "ingested" column says of it, `optjournal statements`'
    #: and the page's: yes, no, or the file a twin holds the same bytes as.
    says: str
    from_date: str | None
    to_date: str | None
    asset_filter: str | None


def statements_data(
    archive_dir: Path, conn: sqlite3.Connection | None
) -> list[StatementRow]:
    """List archived statements, flagging which have been ingested, and naming
    the ingested file each twin holds the same bytes as."""
    ingested: dict[str, dict[str, Any]] = {}
    if conn is not None:
        ingested = {
            r["source_file"]: dict(r)
            for r in conn.execute(
                "SELECT source_file, MIN(from_date) AS from_date, MAX(to_date) AS to_date,"
                " asset_filter FROM statements GROUP BY source_file")
        }

    out: list[StatementRow] = []
    for path in statement_files(archive_dir):
        meta = ingested.get(path.name)
        digest = None if meta or conn is None or not ingested else archive_digest(path)
        same_as = None if conn is None or digest is None else original(conn, digest)
        out.append(
            {
                "file": path.name,
                "bytes": path.stat().st_size,
                "ingested": meta is not None,
                "same_as": same_as,
                "says": "yes" if meta else same_bytes_as(same_as) if same_as else "no",
                "from_date": meta["from_date"] if meta else None,
                "to_date": meta["to_date"] if meta else None,
                "asset_filter": meta["asset_filter"] if meta else None,
            }
        )
    return out


class PruneGroup(TypedDict):
    digest: str
    keep: str
    redundant: list[str]


class Subsumed(TypedDict):
    file: str
    covered_by: str


class PruneData(TypedDict):
    """What `optjournal prune` reports (`prune_data`)."""

    applied: bool
    files_removed: int
    bytes_reclaimed: int
    statement_rows_removed: int
    rows_repointed: dict[str, int]
    groups: list[PruneGroup]
    subsumed: list[Subsumed]


def prune_data(result: PruneResult) -> PruneData:
    """What `optjournal prune` reports: what it removed or would remove, and the
    overlaps it leaves to a person."""
    return {
        "applied": result.applied,
        "files_removed": result.files_removed,
        "bytes_reclaimed": result.bytes_reclaimed,
        "statement_rows_removed": result.statement_rows_removed,
        "rows_repointed": result.rows_repointed,
        "groups": [
            {
                "digest": g.digest[:12],
                "keep": g.keep.name,
                "redundant": [p.name for p in g.redundant],
            }
            for g in result.groups
        ],
        "subsumed": [
            {"file": inner, "covered_by": outer} for inner, outer in result.subsumed
        ],
    }
