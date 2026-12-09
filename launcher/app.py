"""What the Start files run: optjournal, kept running, restarted after an update.

STDLIB ONLY, AND IT IMPORTS NOTHING FROM OPTJOURNAL. Run with
`uv run --no-project`, so it holds no file inside the app's environment. That
matters on Windows, where a running process locks the files it has loaded, and
an update can replace the app's environment, which a launcher running from it
would stop `uv` from doing.

The loop, once per start and again after every update:

1. Swap in a staged release, if `optjournal.updates.stage` left a complete one.
   When one goes in, the launcher it put in place runs the rest of the start,
   so the next update is applied by the release's own launcher. A swap left
   half done is not served: the launcher says so and stops, and the next start
   finishes it.
2. `optjournal prepare`: move a journal home, and record what this start could
   not do, a swap that did not go in included (see `optjournal.install`).
3. `optjournal serve`, until it exits, its output passed through to this
   window. On the first start the browser opens when the server prints that it
   is listening. Exit code `RESTART` means "an update or an import is waiting,
   or the page asked, start me again"; anything else ends the loop.

Both run as `uv run --frozen`, so a start never rewrites `uv.lock`.
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import tomllib
import webbrowser
from collections.abc import Iterable
from pathlib import Path
from typing import IO

ROOT = Path(__file__).resolve().parent.parent

#: `optjournal.envelope`'s values, by its names, since this file cannot import
#: the package. `tests/test_updates.py` holds each equal to the package's.
STAGING = ".update-staging"
READY = ".ready"
RESTART = 75
PREPARE = "prepare"
SERVE = "serve"
PORT_FLAG = "--port"
READY_LINE = "optjournal UI on "
HOST = "127.0.0.1"
DEFAULT_PORT = 8765
PORT_ENV = "OPTJOURNAL_PORT"
SUPERVISED_ENV = "OPTJOURNAL_SUPERVISED"
PROBE_PATH = "/api/ping"
APP = "optjournal"
PROBE_BYTES = 4096
PROBE_S = 2.0
UV_ENV = "UV"
UV_DIRS = (".local/bin", ".cargo/bin")
UPDATE_FAILED_ENV = "OPTJOURNAL_UPDATE_FAILED"

PORT = int(os.environ.get(PORT_ENV) or DEFAULT_PORT)
URL = f"http://{HOST}:{PORT}/"
#: Where the previous code waits while a swap is in progress, so a failed swap
#: can be put back: `OLD-<version>`, named for the version going in. A file
#: another process holds can outlive the delete after a good swap, and in a
#: folder named for its own version it never reads as the next swap's undo.
OLD = ".update-old"
#: Passed to the launcher a swap put in place, when the page is open already, so
#: that it opens no second one. Read by a later release's launcher, so frozen
#: like the values above.
RESTARTED = "--restarted"


class SwapFailed(Exception):
    """A staged release that did not go in, saying why and what happens next."""


class SwapHalf(SwapFailed):
    """A swap whose undo did not finish either: part of the install is one
    version and part the other, whatever the files left say of it."""


def swap_state(root: Path) -> tuple[str, str | None]:
    """What the files at `root` say of an update from a release, and its
    version: "none"; "unpacking", a staging folder that holds no release yet;
    "staged", and the version staged; or "half", a swap that did not finish,
    and the version it was putting in, its old code still waiting in
    `OLD-<version>`. `optjournal.config.swap_state` is the twin, and
    `tests/test_updates.py` holds the two to one answer."""
    staging = root / STAGING
    if not staging.exists():
        return "none", None
    ready = staging / READY
    version = ready.read_text(encoding="utf-8").strip() if ready.exists() else ""
    # `stage` writes a version it checked against the release's tag, which is a
    # plain name. Anything else is no release, and must not become a path.
    staged = version if re.fullmatch(r"[\w.]+", version) else None
    if staged:
        old = root / f"{OLD}-{staged}"
        if old.is_dir() and any(old.iterdir()):
            return "half", staged
    hidden = _hidden_half(root)
    if hidden:
        return "half", hidden
    return ("staged", staged) if staged else ("unpacking", None)


def _hidden_half(root: Path) -> str | None:
    """The version of a half swap that no `READY` names: a released server
    stages over one without refusing, clearing the staging first, so its
    marker is gone or names the release it staged, and the undo folder is the
    only word. That folder holds the launcher the swap replaced: this file runs
    from the install, and its own `launcher/` went in only after the one before
    it moved there. It names a version newer than the code on disk, because
    only a newer release is ever staged; old code a finished swap could not
    delete names the version the disk already is, or an earlier one. A folder
    that holds no launcher is what a delete could not take, or a half whose
    launcher went back, which the launcher that went back reads from the next
    start on. Where this launcher's own rollback is what put it back, before a
    held file stopped the rest, `apply_staged` says so with `SwapHalf` and this
    start stops. Of two halves, one swapped in over the other, the newer goes
    back first."""
    disk = _version_key(_disk_version(root))
    halves: dict[tuple[int, ...], str] = {}
    for old in root.glob(f"{OLD}-*"):
        version = old.name[len(OLD) + 1:]
        key = _version_key(version)
        if key and (not disk or key > disk) and (old / "launcher" / "app.py").is_file():
            halves[key] = version
    return halves[max(halves)] if halves else None


def _disk_version(root: Path) -> str | None:
    """What `pyproject.toml` says the code on disk is, read the way
    `optjournal.config.current_version` reads it, which this file cannot
    import, and None where the file is gone, unreadable or no TOML, as it can
    be mid-swap."""
    with contextlib.suppress(OSError, ValueError, KeyError):
        project = tomllib.loads(
            (root / "pyproject.toml").read_text(encoding="utf-8")).get("project", {})
        return str(dict(project)["version"])
    return None


def _version_key(version: str | None) -> tuple[int, ...] | None:
    """`optjournal.config.version_key`'s twin, on a plain version."""
    try:
        return tuple(int(part) for part in version.split(".")) if version else None
    except ValueError:
        return None


def apply_staged(root: Path) -> str | None:
    """Swap a staged release into `root`. Returns its version, or None when no
    release is staged. Raises `SwapFailed` when one is and did not go in, and
    `SwapHalf` when its undo did not finish either.

    Entry by entry at the top level: the current one moves into `OLD-<version>`,
    the staged one into its place. If any move fails, everything already swapped
    is put back, so the install is the old version or the new one; an undo that
    cannot finish leaves the swap half, which is not served (`SwapHalf`), and the
    next start finishes it. Entries the release does not contain are left
    alone, which is what keeps the journal's data untouched when it sits beside
    the code.

    `READY` goes only once every entry is in place, so a start that still finds
    it is looking at a swap that did not finish: this process was cut off
    partway (its window closed, Ctrl+C), or a locked file stopped the undo. The
    old code waiting in that version's folder is put back first, then what the
    staging holds is tried: the release `READY` names, the half's or one a
    released server staged over it (`_hidden_half`), and nothing where `READY`
    names none, so the old version serves and the banner offers the release
    again. Only once the tree is not half swapped does anything of `OLD-*` go:
    then every such folder is old code a finished swap could not delete. (An
    entry only the release has, moved in before the cutoff, stays in place until
    a later try succeeds: nothing in the old code's folder names it.)
    """
    staging = root / STAGING
    ready = staging / READY
    state, version = swap_state(root)
    if state == "half":
        undo = root / f"{OLD}-{version}"
        if not _put_back(root, undo, [p.name for p in undo.iterdir()]):
            raise SwapHalf(f"Update to {version} is not undone yet. {_START_AGAIN}")
        return apply_staged(root)
    old = root / f"{OLD}-{version}" if version else None
    for folder in root.glob(f"{OLD}*"):
        if folder != old:
            shutil.rmtree(folder, ignore_errors=True)
    if old is None:
        # An interrupted download, or what a finished swap had left to delete.
        shutil.rmtree(staging, ignore_errors=True)
        return None
    old.mkdir(exist_ok=True)
    swapped: list[str] = []
    try:
        for entry in sorted(p.name for p in staging.iterdir() if p.name != READY):
            if (root / entry).exists():
                os.replace(root / entry, old / entry)
            swapped.append(entry)
            os.replace(staging / entry, root / entry)
    except OSError as exc:
        if _put_back(root, old, reversed(swapped)):
            raise SwapFailed(f"Update to {version} failed and was undone: {exc}") from exc
        raise SwapHalf(f"Update to {version} failed: {exc}. {_START_AGAIN}") from exc
    ready.unlink()
    shutil.rmtree(old, ignore_errors=True)
    shutil.rmtree(staging, ignore_errors=True)
    return version


_START_AGAIN = ("Some files could not be put back yet, so close this window and "
                "start optjournal again.")


def _put_back(root: Path, old: Path, entries: Iterable[str]) -> bool:
    """Undo the swap of `entries`, and say whether `old` is empty now.

    Each entry the release put in place goes back into `STAGING`, or is deleted
    where `STAGING` holds it already (a released server, which does not refuse
    to, staged the update again over the swap), then the one it replaced comes
    back from `old`. Best effort, entry by entry: one that cannot move or go (a
    file an antivirus scan holds) stays as it is, its old copy stays in `old`,
    and the next start tries again.
    """
    staging = root / STAGING
    for entry in entries:
        with contextlib.suppress(OSError):
            placed = root / entry
            if placed.exists():
                if not (staging / entry).exists():
                    os.replace(placed, staging / entry)
                elif placed.is_dir():
                    shutil.rmtree(placed)
                else:
                    placed.unlink()
            if (old / entry).exists():
                os.replace(old / entry, placed)
    return not any(old.iterdir())


def _whats_on(port: int = PORT, timeout_s: float = PROBE_S) -> str | None:
    """What answers on `port`: "optjournal", "stopping" (an optjournal that a
    signal is stopping), "other", or None when nothing does.

    Asked of the server's probe, which names the app, rather than taken from an
    open port: other programs listen on 8765 too (AnkiConnect's default), and a
    browser opened at one of them shows a stranger's page or an error. Releases
    up to 0.5.4 answer the probe 404, so the page's title, which names the app,
    is read instead. `tests/test_updates.py` pins this against the real server.
    """
    if not _listening(port):
        return None
    # A socket timeout bounds each recv, not the probe, and a program trickling
    # a byte at a time never trips it, so both requests share one deadline.
    deadline = time.monotonic() + timeout_s
    with contextlib.suppress(ValueError):
        reply = json.loads(_read(port, PROBE_PATH, deadline))
        if isinstance(reply, dict) and reply.get("app") == APP:
            return "stopping" if reply.get("stopping") else "optjournal"
    page = _read(port, "/", deadline).decode("utf-8", "replace")
    title = re.search(r"<title>([^<]*)</title>", page)
    return "optjournal" if title and APP in title[1] else "other"


def _listening(port: int = PORT) -> bool:
    try:
        with socket.create_connection((HOST, port), timeout=0.3):
            return True
    except OSError:
        return False


def _read(port: int, path: str, deadline: float) -> bytes:
    raw = b""
    left = deadline - time.monotonic()
    if left <= 0:
        return raw
    # `http.client` rather than `urlopen`, which would send a loopback request
    # through any proxy set in the environment.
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


def _serve(app: list[str], env: dict[str, str], *, open_page: bool) -> int:
    """Run the server until it exits, and return its exit code.

    Its output is read here and passed on to this window, so that with
    `open_page` the browser opens at the line saying the server is listening,
    however long a first start takes to install Python and the dependencies.
    """
    proc = subprocess.Popen([*app, SERVE, PORT_FLAG, str(PORT)], cwd=ROOT,
                            env={**env, "PYTHONUNBUFFERED": "1"}, stdout=subprocess.PIPE)
    relay = threading.Thread(target=_relay, args=(proc.stdout, open_page), daemon=True)
    relay.start()
    code = _wait(proc)
    relay.join(timeout=5)
    return code


def _wait(proc: subprocess.Popen[bytes]) -> int:
    try:
        return proc.wait()
    except KeyboardInterrupt:
        # Ctrl+C reaches the child too, which stops on its own: wait for it.
        return proc.wait()


def _relay(out: IO[bytes], open_page: bool) -> None:
    for line in out:
        sys.stdout.buffer.write(line)
        sys.stdout.buffer.flush()
        if open_page and line.startswith(READY_LINE.encode()):
            open_page = False
            webbrowser.open(URL)


def _find_uv() -> str | None:
    """The `uv` that runs the app: `$UV`, which the Start files export, then
    PATH, then where uv's installers put it. `optjournal.updates._find_uv` is the
    twin, and `tests/test_updates.py` holds the two to one answer."""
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


def main() -> int:
    uv = _find_uv()
    if not uv:
        print("uv was not found. Start optjournal with its Start file.")
        return 1
    on_port = _whats_on()
    if on_port == "stopping":
        print("optjournal is still stopping. It starts again here once it has.")
        try:
            while _listening():
                time.sleep(0.5)
        except KeyboardInterrupt:
            return 130
        on_port = _whats_on()
    if on_port == "optjournal":
        print(f"optjournal is already running. Opening {URL}")
        webbrowser.open(URL)
        return 0
    if on_port == "other":
        print(f"Port {PORT} is in use by another program, not optjournal, so "
              "optjournal cannot start. Close that program and start optjournal again.")
        return 1
    print("Starting optjournal. Keep this window open while you use it;")
    print("close it to stop optjournal.\n")
    env = {**os.environ, SUPERVISED_ENV: "1"}
    # `--frozen` on every run: install exactly the `uv.lock` that shipped. A run
    # that re-locked would leave a modified tracked file in a git clone, which
    # `optjournal update` then refuses as uncommitted work.
    app = [uv, "run", "--frozen", "--no-dev", "optjournal"]
    first = RESTARTED not in sys.argv[1:]
    while True:
        failed = ""
        try:
            version = apply_staged(ROOT)
        except SwapFailed as exc:
            version, failed = None, str(exc)
            print(failed)
            if isinstance(exc, SwapHalf):
                # Part one version and part the other: serving it could run
                # either's code on the journal.
                return 1
        if version:
            print(f"Updated to version {version}.")
            return _wait(subprocess.Popen([sys.executable, str(ROOT / "launcher" / "app.py"),
                                           *([] if first else [RESTARTED])]))
        subprocess.run([*app, PREPARE], cwd=ROOT, env={**env, UPDATE_FAILED_ENV: failed},
                       check=False)
        code = _serve(app, env, open_page=first)
        first = False
        if code != RESTART:
            return code
        print("\nRestarting optjournal...\n")


if __name__ == "__main__":
    sys.exit(main())
