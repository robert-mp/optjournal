"""New versions, through the channel this install came by.

A GIT CLONE fast-forwards (`fast_forward`, which `optjournal update` runs): the
code is a clone, so `git pull` is the delivery channel and there is no second
one to build.

A DOWNLOADED ZIP, which is how this app reaches people who do not use a
terminal, has no `.git` to pull into, so it follows GitHub Releases instead:
whether there is a newer one, and fetching it. A git clone is refused that way
and keeps using `optjournal update`.

RELEASES, NOT WHATEVER IS ON MAIN, so the person publishing decides when
friends get a version: bump `version` in `pyproject.toml`, then publish a
GitHub release tagged `v<version>`. `latest_release` reads GitHub's "latest",
which already skips drafts and pre-releases.

TWO HALVES, IN TWO PROCESSES. This module downloads and checks a release and
unpacks it into `STAGING` beside the code, then the server exits asking for a
restart. The launcher (`launcher/app.py`) swaps the staged files in while
nothing is running, and starts the server again. Swapping from inside the
server would replace code under a running process, and on Windows a running
process locks its files.

NOTHING OF THE JOURNAL IS IN A RELEASE: a release is `git archive` of tracked
files, and every data file is gitignored. `stage` still refuses an archive that
names any of `config.DATA_NAMES`, so a mistaken commit cannot become a release
that overwrites someone's journal.
"""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import NotRequired, TypedDict

from optjournal import clock
from optjournal.config import (
    DATA_NAMES,
    ROOT,
    Home,
    Refused,
    Swap,
    cannot_relaunch,
    current_version,
    is_clone,
    project,
    swap_state,
    version_key,
)
from optjournal.envelope import (
    APP,
    DEFAULT_PORT,
    HOST,
    PORT_ENV,
    PROBE_BYTES,
    PROBE_PATH,
    PROBE_S,
    READY,
    STAGING,
    UV_DIRS,
    UV_ENV,
)
from optjournal.net import FetchError, get

log = logging.getLogger(__name__)

#: Where releases are published: the git remote's slug.
REPO = "robert-mp/optjournal"

#: Far past any release archive's size: anything larger is not one.
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
#: How long a release archive's download may take, whole (`net.get`), its reads
#: still cut at a feed's silence: an archive is about 2 MB, so a link that cannot
#: bring it in ten minutes is one no update should be staged over.
DOWNLOAD_S = 600
#: What GitHub is asked with: its API's own media type, and a name of our own.
_HEADERS = {"Accept": "application/vnd.github+json", "User-Agent": "optjournal-updater"}
#: How long a check is trusted. GitHub allows 60 unauthenticated API calls an
#: hour per address, and a release is not something anyone needs within minutes.
CHECK_EVERY_S = 6 * 3600


class UpdateFailed(RuntimeError):
    """An update that could not go ahead or finish what it began: a release that
    could not be asked for, downloaded, unpacked or staged, its message naming
    the step, or a fast-forward that failed."""


@dataclass(frozen=True)
class Release:
    version: str
    notes: str
    zip_url: str


def _version_key(version: str) -> tuple[int, ...] | None:
    """`config.version_key` on a release tag, its `v` shed."""
    return version_key(version.strip().lstrip("v"))


def newer(version: str, than: str) -> bool:
    """Whether `version` is later than `than`, which `scripts/release` asks too."""
    return (_version_key(version) or ()) > (_version_key(than) or ())


def _get(url: str, *, step: str, limit: int, within_s: float | None = None) -> bytes:
    """`url`'s body from GitHub, at most `limit` bytes, whole within `within_s`
    where given (`net.get`); `UpdateFailed` naming `step` for any way the GET
    fails."""
    if not url.startswith("https://"):
        raise Refused("refused", f"refusing a non-HTTPS download: {url}")
    try:
        return get(url, what="GitHub", headers=_HEADERS, limit=limit, within_s=within_s)
    except FetchError as exc:
        raise UpdateFailed(f"{step} failed: {exc}") from exc


def latest_release() -> Release:
    """The newest published release: `UpdateFailed` when GitHub does not answer
    with one, and a refusal (`Refused`) for one this install will not take."""
    reply = _get(f"https://api.github.com/repos/{REPO}/releases/latest",
                 step="asking for the latest release", limit=1024 * 1024)
    try:
        data = json.loads(reply)
    except ValueError as exc:
        raise UpdateFailed(f"GitHub's latest release is unreadable: {exc}") from exc
    if not isinstance(data, dict):
        raise UpdateFailed("GitHub's latest release is unreadable: not an object")
    tag = str(data.get("tag_name") or "")
    if _version_key(tag) is None:
        raise Refused("refused", f"release tag {tag!r} is not a version like v1.2.3")
    if "zipball_url" not in data:
        raise UpdateFailed("GitHub's latest release names no archive")
    return Release(
        version=tag.lstrip("v"),
        notes=str(data.get("body") or ""),
        zip_url=str(data["zipball_url"]),
    )


def cannot_apply(root: Path) -> str | None:
    """Why this install cannot update itself from a release, or None: why no
    release can be staged into it, or why no launcher would swap one in between
    two runs."""
    return _cannot_stage(root) or cannot_relaunch()


def _cannot_stage(root: Path) -> str | None:
    if is_clone(root):
        return "this is a git clone: run `optjournal update` instead."
    if swap_state(root) is Swap.HALF:
        return ("the last update did not finish going in, so close optjournal's window "
                "and start optjournal again, which finishes it.")
    return None


def _offline() -> Release:
    raise UpdateFailed("offline: this server asks GitHub nothing")


class UpdateCheck(TypedDict):
    """What the page's update banner needs (`check`): the running version, and the
    newest release when GitHub answered."""

    current: str
    available: bool
    cannot_apply: str | None
    latest: NotRequired[str]
    notes: NotRequired[str]


@dataclass
class Checked:
    """How one server asks GitHub for the newest release, and the last check
    GitHub answered, with when it ran (`clock.now`). A failed check is not kept,
    so a server started offline shows the banner on the first page load after
    the network is back. `offline()` asks nothing."""

    latest: Callable[[], Release] = latest_release
    last: tuple[float, UpdateCheck] | None = None

    @classmethod
    def offline(cls) -> Checked:
        return cls(latest=_offline)


def check(kept: Checked, *, root: Path = ROOT) -> UpdateCheck:
    """What the page's banner needs, reusing `kept` for `CHECK_EVERY_S`. Never
    raises for what the network or GitHub does: offline is a normal state."""
    now = clock.now().timestamp()
    if kept.last and now - kept.last[0] < CHECK_EVERY_S:
        return kept.last[1].copy()
    current = current_version(root)
    reply: UpdateCheck = {"current": current, "available": False,
                          "cannot_apply": cannot_apply(root)}
    try:
        release = kept.latest()
    except (UpdateFailed, Refused):
        return reply
    reply["latest"], reply["notes"] = release.version, release.notes
    reply["available"] = newer(release.version, current)
    kept.last = (now, reply)
    return reply.copy()


def _members(archive: zipfile.ZipFile) -> tuple[str, list[zipfile.ZipInfo]]:
    """The archive's single top folder, and its members. Refuses anything else.

    GitHub's zipball holds one folder, `<owner>-<repo>-<sha>/`. Every member must
    sit inside it with no absolute path and no `..`, or extracting could write
    outside the staging folder.
    """
    infos = archive.infolist()
    tops = {PurePosixPath(i.filename).parts[0] for i in infos if i.filename}
    if len(tops) != 1:
        raise Refused("refused", f"expected one top folder, found {sorted(tops)}")
    (top,) = tops
    for info in infos:
        path = PurePosixPath(info.filename)
        if path.is_absolute() or ".." in path.parts or "\\" in info.filename:
            raise Refused("refused", f"unsafe path in the release: {info.filename!r}")
    return top, infos


#: One staging at a time in this server: each clears and fills the one staging
#: folder, so two at once could leave the marker over half the files.
_staging = threading.Lock()


def stage(release: Release, *, root: Path = ROOT) -> Path:
    """Download, verify and unpack `release` into `root/STAGING`. Returns it.

    Only over nothing staged or a release staged whole (`swap_state`): refused
    (`Refused`) while another is being staged or unpacked, and over a swap that
    did not finish. Verifies that the release is newer than the code on disk, that the
    archive is optjournal at the version the release claims, and that it names
    no journal data, and refuses one that does not. Nothing outside `STAGING` is
    written. A download, unpacking or staging that fails is `UpdateFailed`, named
    for its step, and a staging that fails partway takes its files with it.
    """
    if not _staging.acquire(blocking=False):
        raise Refused("refused", "an update is already being installed.")
    try:
        if (reason := _cannot_stage(root)) is not None:
            raise Refused("refused", reason)
        if swap_state(root) is Swap.UNPACKING:
            raise Refused("refused", "part of an update is in the install folder already, "
                                     "being unpacked by another optjournal or left by one "
                                     "that was cut off, and the next start of optjournal "
                                     "clears it.")
        # A banner left open across an update asks again, and GitHub's latest can
        # be an older release once a newer one is retracted.
        current = current_version(root)
        if not newer(release.version, current):
            raise Refused("current", f"the newest release is {release.version}, and this "
                                     f"is already version {current}.")
        body = _get(release.zip_url, step="the download", limit=MAX_DOWNLOAD_BYTES,
                    within_s=DOWNLOAD_S)
        if not zipfile.is_zipfile(io.BytesIO(body)):
            # A failed download (an error or rate-limit page), not a release this
            # install refuses: worth retrying, so it is not a refusal.
            raise UpdateFailed("the download is not a release archive (an error page?)")
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            top, infos = _members(archive)
            meta = project(archive.read(f"{top}/pyproject.toml").decode())
            if meta.get("name") != "optjournal":
                raise Refused("refused", "the release is not optjournal")
            if meta.get("version") != release.version:
                raise Refused("refused", f"release v{release.version} holds version "
                                         f"{meta.get('version')}")
            entries = {PurePosixPath(i.filename).parts[1]
                       for i in infos if len(PurePosixPath(i.filename).parts) > 1}
            clash = sorted(entries & {*DATA_NAMES, STAGING})
            if clash:
                raise Refused("refused", f"the release names journal data: {clash}")

            staging = root / STAGING
            # The marker goes before the files: a clearing cut off partway must
            # not leave `READY` over what remains of a release.
            (staging / READY).unlink(missing_ok=True)
            shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir()
            try:
                for info in infos:
                    relative = PurePosixPath(info.filename).relative_to(top)
                    if not relative.parts:
                        continue
                    target = staging.joinpath(*relative.parts)
                    if info.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(archive.read(info))
                    # The unix mode rides in the high bits. Without it the macOS
                    # Start file loses its executable bit and stops opening on
                    # double-click.
                    mode = (info.external_attr >> 16) & 0o777
                    if mode:
                        target.chmod(mode)
                (staging / READY).write_text(release.version, encoding="utf-8")
            except Exception:
                with contextlib.suppress(OSError):
                    (staging / READY).unlink(missing_ok=True)
                shutil.rmtree(staging, ignore_errors=True)
                raise
    except Refused:
        raise
    except OSError as exc:
        # A disk that would not take the files, or code on disk that does not read.
        raise UpdateFailed(f"staging the release failed: {exc}") from exc
    except (ValueError, KeyError, zipfile.BadZipFile) as exc:
        # No pyproject.toml, one that is not text or TOML, or a member that does
        # not read back.
        raise UpdateFailed(f"unpacking the release failed: {exc}") from exc
    finally:
        _staging.release()
    log.info("staged v%s in %s", release.version, staging)
    return staging


def _git(root: Path, *argv: str) -> tuple[int, str]:
    """Run one git command in the code folder `root`.

    Not the caller's cwd: `optjournal update` is meant to work from anywhere,
    and a `git pull` that silently updated whichever repository the shell
    happened to be sitting in would be a genuinely bad surprise.
    """
    proc = subprocess.run(
        ["git", *argv], cwd=root, capture_output=True, text=True, encoding="utf-8", check=False,
    )
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def _find_uv() -> str | None:
    """The `uv` that installs this app's dependencies, or None if there is none.

    `$UV` first, which `uv run` exports, so `uv run optjournal update` finds the
    uv that started it. Then PATH. Then where uv's installers put it, which a
    shell that has not re-read its profile since the install may not have on
    PATH. `launcher/app.py`'s `_find_uv` is the twin, for the reason
    `_serving_here` gives.
    """
    exported = os.environ.get(UV_ENV)
    if exported and Path(exported).is_file():
        return exported
    found = shutil.which("uv")
    if found:
        return found
    name = "uv.exe" if sys.platform == "win32" else "uv"
    for folder in UV_DIRS:
        if (Path.home() / folder / name).is_file():
            return str(Path.home() / folder / name)
    return None


def note_serving(home: Home, port: int) -> None:
    """Record that a server of `home` listens on `port` (`Home.serving`), so
    `fast_forward` asks the server actually running, wherever it was started. A
    home that cannot take it only costs `fast_forward` the check, not the
    server."""
    try:
        home.root.mkdir(parents=True, exist_ok=True)
        home.serving.write_text(json.dumps({"port": port}), encoding="utf-8")
    except OSError as exc:
        log.warning("could not record the port in %s: %s", home, exc)


def _serving_here(home: Home, timeout_s: float = PROBE_S) -> bool:
    """Whether optjournal answers on the port `home`'s server recorded. Releases
    up to 0.5.4 record none, so without a record the port is theirs:
    `$OPTJOURNAL_PORT`, else the default. They also answer the serving probe
    404, so the page's title, which names the app, is read instead.

    `launcher/app.py`'s `_whats_on` and `_read` are the twins, and they cannot
    share this: the launcher runs before the virtual environment exists, so it
    imports nothing from this package. A socket timeout bounds each recv, not
    the probe, so both requests share one deadline against a program that
    trickles bytes.
    """
    try:
        port = int(json.loads(home.serving.read_text(encoding="utf-8"))["port"])
    except (OSError, ValueError, KeyError, TypeError):
        port = int(os.environ.get(PORT_ENV) or DEFAULT_PORT)
    deadline = time.monotonic() + timeout_s
    with contextlib.suppress(ValueError):
        reply = json.loads(_read(port, PROBE_PATH, deadline))
        if isinstance(reply, dict) and reply.get("app") == APP:
            return True
    page = _read(port, "/", deadline).decode("utf-8", "replace")
    title = re.search(r"<title>([^<]*)</title>", page)
    return bool(title and APP in title[1])


def _read(port: int, path: str, deadline: float) -> bytes:
    raw = b""
    left = deadline - time.monotonic()
    if left <= 0:
        return raw
    conn = http.client.HTTPConnection(HOST, port, timeout=left)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        while len(raw) < PROBE_BYTES and time.monotonic() < deadline:
            chunk = response.read1(PROBE_BYTES - len(raw))
            if not chunk:
                break
            raw += chunk
    except (OSError, http.client.HTTPException):
        pass
    finally:
        conn.close()
    return raw


def fast_forward(root: Path, home: Home, *, check: bool = False) -> Iterator[str]:
    """Fast-forward the clone at `root` to the latest published commit, yielding
    what it reports as it goes. `check` stops once it has said what is new.

    What this adds over typing `git pull` is the three things that have to
    happen with it: dependencies resolved, the journal migrated, and a
    refusal when the tree is not in a state where a fast-forward is safe. The
    journal is `home`'s, and its server is the one `home` recorded.
    A refusal (`Refused`) is a clone the reader has to put right first, and
    `UpdateFailed` an update that could not go ahead or finish.

    Refuses rather than merges, always. `--ff-only` is the whole safety model:
    anything that is not a fast-forward means the clone has diverged in a way a
    tool should not guess about, and its owner sorts it out. Uncommitted edits to
    tracked files are refused for the same reason: a pull that stashed someone's
    edits without being asked is a worse outcome than stopping. Untracked files
    are not edits (Finder writes `.DS_Store` into every folder it opens), and git
    itself refuses a pull that would overwrite one.

    Neither uv call rewrites `uv.lock`: a rewritten lock is a modified tracked
    file, which would then block every later update. The sync is `--locked`, so
    a release whose lock does not match its pyproject (a publishing mistake) is
    refused by name before anything is migrated, rather than installing the old
    lock and failing later on a missing module. The migration then runs
    `--frozen` against the lock the sync has just checked.

    The migration runs in a NEW process, after the pull and `uv sync`, so it is
    the new code's (`optjournal migrate PATH`): the process that pulled loaded the old
    `db.py` before pulling. A failing one is reported here, rather than by the
    next `serve` at a moment nobody is watching.
    """
    code, remote = _git(root, "remote")
    if code != 0 or not remote:
        raise Refused(
            "refused", "No git remote, so there is nothing to update from. This command "
                       "is for a clone installed from a repository; see the README.")

    # Local, so a clone that cannot be updated is told so without a network call.
    code, _ = _git(root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if code != 0:
        raise Refused(
            "refused", "Nothing to update from: this clone is not on a branch that tracks "
                       "a remote (a detached HEAD, or a branch of your own). Switch back "
                       "to the branch you cloned, usually with `git switch main`.")

    code, dirty = _git(root, "status", "--porcelain", "--untracked-files=no")
    if code == 0 and dirty:
        raise Refused("refused", "this working tree has uncommitted changes, so it "
                                 f"was not updated.\n{dirty}\n\nCommit or discard them "
                                 "first.")

    code, out = _git(root, "fetch", "--quiet")
    if code != 0:
        raise UpdateFailed(f"Could not reach the remote: {out}")

    _, head = _git(root, "rev-parse", "--short=9", "HEAD")
    _, counts = _git(root, "rev-list", "--left-right", "--count", "HEAD...@{u}")
    ahead, behind = (int(n) for n in counts.split())
    if not behind:
        extra = (f", with {ahead} local commit(s) the remote does not have"
                 if ahead else "")
        yield f"Already up to date ({head}){extra}."
        return
    if ahead:
        raise UpdateFailed(
            f"Refusing to update: this clone and the remote have diverged "
            f"({ahead} local commit(s), {behind} new on the remote), so a "
            "fast-forward is not possible. Sort that out by hand: a tool "
            "guessing here would be guessing about your work.")

    _, log = _git(root, "log", "--oneline", "HEAD..@{u}")
    yield f"{behind} new commit(s):"
    yield log
    if check:
        yield ("\nChecked only (`optjournal update --check`), so nothing was changed. Run "
               "`optjournal update` to apply.")
        return

    # Before the pull: new code on the old dependencies is an install that may
    # not start, and without uv this could not finish what it began.
    uv = _find_uv()
    if uv is None:
        raise Refused(
            "refused", f"uv was not found (${UV_ENV}, PATH, "
                       f"{', '.join(f'~/{folder}' for folder in UV_DIRS)}), so the new "
                       "code's dependencies could not be installed and nothing was "
                       "updated. Run this as `uv run optjournal update`.")

    code, out = _git(root, "pull", "--ff-only", "--quiet")
    if code != 0:
        raise UpdateFailed(f"Fast-forward refused, so nothing changed: {out}")

    # Dependencies BEFORE the schema: a migration added in the new commits may
    # import something the old lockfile does not have, and `uv sync` failing
    # after a partial migration is the one ordering that leaves a journal in a
    # state neither commit describes.
    yield "\nResolving dependencies..."
    synced = subprocess.run([uv, "sync", "--locked", "--quiet"], cwd=root, check=False)
    if synced.returncode != 0:
        raise UpdateFailed(
            "`uv sync` failed, so the journal was not migrated. The code is "
            "updated but its dependencies are not. If uv says the lockfile needs "
            "to be updated, the release was published with a stale uv.lock: wait "
            "for a fixed release and run `optjournal update` again.")

    if home.journal.exists() and _serving_here(home):
        # The running server is the OLD code, which opens the journal through its
        # own migration on every request: it would refuse a journal the new code
        # migrated (`db._stamp`), or, older than 0.3.0, roll it back. The restart
        # migrates with the new code.
        yield ("\nThe journal was not migrated: optjournal is running with the old "
               "code. Stop it and start it again, and it migrates the journal with "
               "the new code as it starts.")
    elif home.journal.exists():
        migrated = subprocess.run(
            [uv, "run", "--frozen", "--quiet", "optjournal", "migrate", str(home.journal)],
            cwd=root, capture_output=True, text=True, encoding="utf-8", check=False)
        if migrated.returncode != 0:
            raise UpdateFailed(
                f"The code is updated, but migrating the journal failed, and "
                f"optjournal will not open it until that is fixed:\n"
                f"{migrated.stderr.strip()}")
        yield f"Schema at version {migrated.stdout.strip()}."

    _, now = _git(root, "rev-parse", "--short=9", "HEAD")
    yield (f"\nUpdated to {now}. Restart `optjournal serve` to pick it up: "
           "the server re-reads the page on every request but loads its Python "
           "once, at startup.")
