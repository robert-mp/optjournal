"""Build `<release>.db` here: a journal written by a released optjournal's own code.

    uv run python tests/fixtures/journals/build.py [RELEASE ...]

For each release, a detached worktree of its commit under /tmp, installed from the
uv cache (or the network when the cache lacks a package), builds the demo journal
with its own `optjournal demo`. Then its own server seeds what a reader writes:
two watched symbols with a note and alert levels, a write-up on a closed card and
one on an open card, and a hand link. The journal is checkpointed and copied
here, and the worktree removed. Nothing the release runs leaves the machine,
because the server runs the demo with no scheduler, every proxy points at a
closed port and the keyring is the null backend. POSIX only.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import closing, contextmanager
from itertools import combinations
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]

#: Each release and the commit it shipped from. v0.2.0 is the first release.
RELEASES = {"v0.2.0": "v0.2.0", "v0.3.0": "v0.3.0", "v0.4.0": "v0.4.0",
            "v0.5.4": "3285a00"}

WATCHED = (
    ("AMD", {"note": "fixture: both alerts and an earnings day",
             "alert_above": "180.5", "alert_below": "150.25",
             "earnings_on": "2026-04-28"}),
    ("QQQ", {"note": "fixture: both alerts", "alert_above": "520",
             "alert_below": "480"}),
)
PLAN = {"plan_target": "fixture: half the credit",
        "plan_invalidation": "fixture: the short strike trades through",
        "entry_note": "fixture: written at entry"}
REVIEW = {"followed_target": "yes", "followed_invalidation": "na",
          "lessons": "fixture: written at the close", "close_note": "fixture: closed"}


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def offline(home: Path) -> dict[str, str]:
    """The environment a release runs in: its own home, no way off the machine."""
    closed = f"http://127.0.0.1:{free_port()}"
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("OPTJOURNAL_", "VIRTUAL_ENV"))}
    env.update(OPTJOURNAL_HOME=str(home),
               PYTHON_KEYRING_BACKEND="keyring.backends.null.Keyring",
               no_proxy="127.0.0.1,localhost", NO_PROXY="127.0.0.1,localhost")
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        env[name] = env[name.upper()] = closed
    return env


#: Talks to the release's server directly, whatever proxy the environment names.
_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def call(base: str, path: str, body: dict[str, Any] | None = None) -> Any:
    request = urllib.request.Request(
        base + path, data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Origin": base})
    try:
        with _HTTP.open(request, timeout=60) as reply:
            return json.load(reply)
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"{path} {body}: HTTP {exc.code} {exc.read().decode()}") from exc


def post(base: str, path: str, body: dict[str, Any]) -> None:
    reply = call(base, path, body)
    if not reply.get("ok"):
        raise SystemExit(f"{path} {body}: refused: {reply}")


@contextmanager
def serving(cli: Path, env: dict[str, str], log: Path) -> Iterator[str]:
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    with log.open("w", encoding="utf-8") as out:
        proc = subprocess.Popen(
            [cli, "serve", "--demo", "--no-scheduler", "--port", str(port)],
            env=env, cwd=env["OPTJOURNAL_HOME"], stdout=out, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 120
        while True:
            if proc.poll() is not None:
                said = log.read_text(encoding="utf-8")
                raise SystemExit(f"serve exited {proc.returncode}:\n{said}")
            try:
                call(base, "/api/state")
                break
            except (urllib.error.URLError, ConnectionError):
                if time.monotonic() > deadline:
                    said = log.read_text(encoding="utf-8")
                    raise SystemExit(f"serve never answered:\n{said}") from None
                time.sleep(0.5)
        yield base
    finally:
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(30)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def seed(base: str) -> None:
    """Write what a reader writes, through the endpoints the release's page posts to."""
    state = call(base, "/api/state")
    written = state["journal"]["entries"]
    free = [c for c in state["lifecycles"] if c.get("anchor") and c["anchor"] not in written]
    closed = next(c for c in free if c["status"] == "closed")
    opened = next(c for c in free if c["status"] == "open")
    trigger = state["journal"]["triggers"][0]["key"]
    post(base, "/api/journal", {"anchor": closed["anchor"], **PLAN, **REVIEW,
                                "exit_trigger": trigger})
    post(base, "/api/journal", {"anchor": opened["anchor"], **PLAN})
    rest = [c for c in free if c not in (closed, opened)]
    a, b = next((a, b) for a, b in combinations(rest, 2)
                if a["underlying"] == b["underlying"])
    post(base, "/api/links", {"anchor": a["anchor"], "joins": b["anchor"]})
    for symbol, fields in WATCHED:
        post(base, "/api/watchlist", {"symbol": symbol, "action": "add", **fields})


def build(name: str, commit: str) -> Path:
    with tempfile.TemporaryDirectory(dir="/tmp", prefix=f"optjournal-{name}-") as scratch:
        tree, home = Path(scratch) / "code", Path(scratch) / "home"
        subprocess.run(["git", "-C", REPO, "worktree", "add", "--detach", tree, commit],
                       check=True, capture_output=True)
        try:
            sync = ["uv", "sync", "--frozen", "--no-dev", "--quiet"]
            if subprocess.run([*sync, "--offline"], cwd=tree).returncode:
                print(f"{name}: the uv cache lacks a package; syncing from the network")
                subprocess.run(sync, cwd=tree, check=True)
            home.mkdir()
            env = offline(home)
            cli = tree / ".venv" / "bin" / "optjournal"
            subprocess.run([cli, "demo"], env=env, cwd=home, check=True,
                           stdout=subprocess.DEVNULL)
            with serving(cli, env, Path(scratch) / "serve.log") as base:
                seed(base)
            db = home / "demo" / "journal.db"
            with closing(sqlite3.connect(db)) as conn:
                busy, *_ = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            assert not busy, "a connection still holds the journal's WAL"
            target = HERE / f"{name}.db"
            shutil.copyfile(db, target)
        finally:
            subprocess.run(["git", "-C", REPO, "worktree", "remove", "--force", tree],
                           check=True)
    return target


def main(names: list[str]) -> None:
    for name in names or RELEASES:
        target = build(name, RELEASES[name])
        print(f"{target.name}: {target.stat().st_size:,} bytes")


if __name__ == "__main__":
    main(sys.argv[1:])
