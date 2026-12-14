"""Updating an install through either channel, end to end but offline.

For a downloaded ZIP, `updates.stage` downloads and verifies and
`launcher/app.py` swaps. The tests run both halves against an archive built here
in the shape GitHub serves, and the property they protect is the one a friend
would notice: after an update the journal is exactly where it was and the code
is the new version, or nothing changed at all. A git clone's fast-forward runs
against real repositories in a temp folder, at the end of this file.
"""

from __future__ import annotations

import http.server
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import tomllib
import urllib.request
import zipfile
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_web import _stopped, _stopping_server

from optjournal import cli, config, envelope, net, updates
from optjournal.config import ROOT, Home, Refused
from optjournal.db import SCHEMA_VERSION, connect


def _launcher():
    spec = importlib.util.spec_from_file_location("launcher_app", ROOT / "launcher" / "app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _zipball(version: str = "0.2.0", *, extra: dict[str, bytes] | None = None) -> bytes:
    top = "robert-mp-optjournal-abc1234"
    files = {
        "pyproject.toml": f'[project]\nname = "optjournal"\nversion = "{version}"\n'.encode(),
        "src/optjournal/new.py": b"NEW = True\n",
        "Start optjournal.command": b"#!/bin/bash\necho hi\n",
        **(extra or {}),
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(zipfile.ZipInfo(f"{top}/"), b"")
        for name, body in files.items():
            info = zipfile.ZipInfo(f"{top}/{name}")
            info.external_attr = (0o755 if name.endswith(".command") else 0o644) << 16
            archive.writestr(info, body)
    return buf.getvalue()


def _install(tmp_path: Path) -> Path:
    """A downloaded 0.1.0 with a journal beside its code, the worst case."""
    root = tmp_path / "optjournal-main"
    (root / "src" / "optjournal").mkdir(parents=True)
    (root / "src" / "optjournal" / "old.py").write_text("OLD = True\n", encoding="utf-8")
    (root / "pyproject.toml").write_text('[project]\nname = "optjournal"\nversion = "0.1.0"\n',
                                         encoding="utf-8")
    (root / "journal.db").write_bytes(b"my trades")
    (root / "raw").mkdir()
    (root / "raw" / "activity-1.xml").write_text("<statement/>", encoding="utf-8")
    return root


def _release(version: str = "0.2.0") -> updates.Release:
    return updates.Release(version=version, notes="n",
                           zip_url="https://api.github.com/repos/x/y/zipball/v0.2.0")


def test_an_update_replaces_the_code_and_leaves_the_journal(tmp_path, monkeypatch):
    root = _install(tmp_path)
    monkeypatch.setattr(updates, "_get", lambda _url, **_k: _zipball())

    updates.stage(_release(), root=root)
    assert (root / "src" / "optjournal" / "old.py").exists(), (
        "staging changed the running code; only the launcher may")
    assert _launcher().apply_staged(root) == "0.2.0"

    assert config.current_version(root) == "0.2.0"
    assert (root / "src" / "optjournal" / "new.py").exists()
    assert not (root / "src" / "optjournal" / "old.py").exists(), "src/ was merged, not replaced"
    assert (root / "journal.db").read_bytes() == b"my trades"
    assert (root / "raw" / "activity-1.xml").exists()
    # Windows has no executable bit to keep, and never runs the macOS Start file.
    assert os.name == "nt" or (root / "Start optjournal.command").stat().st_mode & 0o111, (
        "the macOS Start file lost its executable bit, so it no longer opens")
    assert not (root / envelope.STAGING).exists() and not list(root.glob(".update-old*"))


def test_a_release_that_names_journal_data_is_refused(tmp_path, monkeypatch):
    root = _install(tmp_path)
    monkeypatch.setattr(updates, "_get",
                        lambda _url, **_k: _zipball(extra={"journal.db": b"empty"}))
    with pytest.raises(Refused, match="journal data"):
        updates.stage(_release(), root=root)
    assert (root / "journal.db").read_bytes() == b"my trades"


@pytest.mark.parametrize("top", ["top", "/top"])
def test_a_path_outside_the_folder_is_refused(tmp_path, monkeypatch, top):
    root = _install(tmp_path)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr(f"{top}/pyproject.toml", '[project]\nname="optjournal"\nversion="0.2.0"\n')
        archive.writestr(f"{top}/../escape.py" if top == "top" else f"{top}/abs.py", b"x")
    monkeypatch.setattr(updates, "_get", lambda _url, **_k: buf.getvalue())
    with pytest.raises(Refused):
        updates.stage(_release(), root=root)
    assert not (tmp_path / "escape.py").exists()


def test_a_download_that_is_not_a_zip_stages_nothing(tmp_path, monkeypatch):
    """A non-zip body (an error or rate-limit page) is a failed download, which
    the endpoint answers as a retryable 502, and nothing is staged from it."""
    root = _install(tmp_path)
    monkeypatch.setattr(updates, "_get", lambda _url, **_k: b"<html>rate limited</html>")
    with pytest.raises(updates.UpdateFailed, match="not a release archive"):
        updates.stage(_release(), root=root)
    assert not (root / envelope.STAGING).exists()


def test_a_staging_that_cannot_read_the_code_on_disk_is_a_failed_update(tmp_path):
    """Staging weighs the release against the version on disk, so a pyproject.toml
    that does not read is a staging that failed, which the Update button answers
    as one, and nothing is asked of GitHub."""
    root = _install(tmp_path)
    (root / "pyproject.toml").unlink()
    with pytest.raises(updates.UpdateFailed,
                       match="^staging the release failed: .*pyproject.toml"):
        updates.stage(_release(), root=root)
    assert not (root / envelope.STAGING).exists()


def test_a_release_that_does_not_unpack_is_a_failed_update_that_says_so(
        tmp_path, monkeypatch):
    """A zip whose pyproject.toml is missing downloaded whole and failed at its
    unpacking, which is the step its failure names, and nothing is staged."""
    root = _install(tmp_path)
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as release:
        release.writestr("top/src/optjournal/new.py", b"NEW = True\n")
    monkeypatch.setattr(updates, "_get", lambda _url, **_k: body.getvalue())
    with pytest.raises(updates.UpdateFailed,
                       match="^unpacking the release failed: .*pyproject.toml"):
        updates.stage(_release(), root=root)
    assert not (root / envelope.STAGING).exists()


def test_a_release_whose_code_is_another_version_is_refused(tmp_path, monkeypatch):
    root = _install(tmp_path)
    monkeypatch.setattr(updates, "_get", lambda _url, **_k: _zipball("0.1.5"))
    with pytest.raises(Refused, match="holds version"):
        updates.stage(_release("0.2.0"), root=root)


def test_a_release_of_another_project_is_refused(tmp_path, monkeypatch):
    root = _install(tmp_path)
    other = b'[project]\nname = "not-optjournal"\nversion = "0.2.0"\n'
    monkeypatch.setattr(updates, "_get",
                        lambda _url, **_k: _zipball(extra={"pyproject.toml": other}))
    with pytest.raises(Refused, match="not optjournal"):
        updates.stage(_release(), root=root)
    assert not (root / envelope.STAGING).exists()


def test_a_git_clone_is_never_updated_from_a_release(tmp_path):
    root = _install(tmp_path)
    (root / ".git").mkdir()
    with pytest.raises(Refused, match="git clone"):
        updates.stage(_release(), root=root)


@pytest.mark.parametrize("replaces_itself", [True, False], ids=["posix", "windows"])
def test_an_install_its_start_file_did_not_open_says_why_it_takes_no_update(
        tmp_path, monkeypatch, replaces_itself):
    """Only the launcher puts a staged release in place between two runs, so a
    `serve` it did not start refuses an update, and says that is why rather than
    that nothing would start it again: from a shell on macOS or Linux its Restart
    now starts it again. On Windows nothing would, and its restart is refused in
    the same words."""
    monkeypatch.delenv("OPTJOURNAL_SUPERVISED", raising=False)
    monkeypatch.setattr(config, "REPLACES_ITSELF", replaces_itself)
    why = updates.cannot_apply(_install(tmp_path))
    assert why == config.cannot_relaunch()
    assert ("Start file" in why, "update" in why, why.endswith(".")) == (True, True, True), why
    assert "nothing would start it again" not in why, why
    assert config.cannot_restart() == (None if replaces_itself else why)


def test_downloads_must_be_https():
    with pytest.raises(Refused, match="HTTPS"):
        updates._get("http://example.com/x.zip", step="the download", limit=10)


def _answering(monkeypatch, body: bytes) -> list[tuple[str, float, dict[str, str]]]:
    """`urlopen` answering `body`. Returns each URL it was asked, with its timeout
    and the headers it was sent."""
    asked: list[tuple[str, float, dict[str, str]]] = []

    def urlopen(request, *, timeout):
        asked.append((request.full_url, timeout, dict(request.header_items())))
        return io.BytesIO(body)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return asked


#: What GitHub is sent, as `urllib` spells the names.
_GITHUB = {"Accept": "application/vnd.github+json", "User-agent": "optjournal-updater"}


def test_a_download_one_byte_over_its_limit_is_a_failed_download(monkeypatch):
    asked = _answering(monkeypatch, b"x" * 11)
    with pytest.raises(updates.UpdateFailed, match="more than 10 bytes"):
        updates._get("https://example.com/x.zip", step="the download", limit=10)
    assert asked == [("https://example.com/x.zip", net.TIMEOUT_S, _GITHUB)]
    _answering(monkeypatch, b"x" * 10)
    assert updates._get("https://example.com/x.zip", step="the download", limit=10) == b"x" * 10


def test_a_release_archive_has_its_own_bound_to_arrive_in_and_the_silence_every_request_has(
        tmp_path, monkeypatch):
    """A request's whole bound (`net.get`) is one a feed's few kilobytes meet in
    seconds and an archive of megabytes on a slow link does not, so the download
    has its own, `DOWNLOAD_S`. Its reads are cut at the silence every request
    GitHub is sent is cut at, so a download that has stopped coming ends there."""
    asked = _answering(monkeypatch, _zipball())
    updates.stage(_release(), root=_install(tmp_path / "on-time"))
    assert [timeout for _url, timeout, _sent in asked] == [net.TIMEOUT_S]

    def arriving_late(_request, *, timeout):
        time.sleep(1)
        return io.BytesIO(_zipball())

    monkeypatch.setattr(urllib.request, "urlopen", arriving_late)
    monkeypatch.setattr(updates, "DOWNLOAD_S", 0.2)
    with pytest.raises(updates.UpdateFailed,
                       match="^the download failed: GitHub: TimeoutError: timed out$"):
        updates.stage(_release(), root=_install(tmp_path / "late"))


def test_githubs_latest_release_is_read_by_its_tag_and_a_tag_that_is_no_version_refused(
        monkeypatch):
    def latest(tag: str) -> bytes:
        return json.dumps({
            "tag_name": tag, "body": "What changed.",
            "zipball_url": f"https://api.github.com/repos/robert-mp/optjournal/zipball/{tag}",
            "html_url": f"https://github.com/robert-mp/optjournal/releases/tag/{tag}",
        }).encode()

    asked = _answering(monkeypatch, latest("v0.5.0"))
    assert updates.latest_release() == updates.Release(
        version="0.5.0", notes="What changed.",
        zip_url="https://api.github.com/repos/robert-mp/optjournal/zipball/v0.5.0")
    assert asked == [("https://api.github.com/repos/robert-mp/optjournal/releases/latest",
                      net.TIMEOUT_S, _GITHUB)]
    _answering(monkeypatch, latest("nightly"))
    with pytest.raises(Refused, match="'nightly' is not a version"):
        updates.latest_release()


def test_a_latest_release_github_does_not_answer_for_is_a_failed_update_that_says_so(
        monkeypatch):
    """Update asks GitHub for the latest release before it downloads anything, so
    a request that fails there names that step, not a download."""
    def silent(_request, *, timeout):
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", silent)
    with pytest.raises(updates.UpdateFailed, match="^asking for the latest release failed: "
                                                   "GitHub: TimeoutError: timed out$"):
        updates.latest_release()


@pytest.mark.parametrize("said", [b"<html>rate limited</html>", b"[]",
                                  b'{"tag_name": "v1.0.0"}'],
                         ids=["not-json", "not-an-object", "no-archive"])
def test_a_reply_from_github_that_names_no_release_is_a_failed_check(
        tmp_path, monkeypatch, said):
    """A reply that is not a release is a failed lookup of the latest release like
    any other, so the banner's check finds nothing and the Update button answers 502, rather than
    an `AttributeError` escaping both."""
    _answering(monkeypatch, said)
    with pytest.raises(updates.UpdateFailed, match="GitHub's latest release"):
        updates.latest_release()
    reply = updates.check(updates.Checked(), root=_install(tmp_path))
    assert reply["available"] is False


def test_an_interrupted_download_is_discarded_not_applied(tmp_path):
    root = _install(tmp_path)
    (root / envelope.STAGING / "src").mkdir(parents=True)     # no READY marker
    assert _launcher().apply_staged(root) is None
    assert (root / "src" / "optjournal" / "old.py").exists()
    assert not (root / envelope.STAGING).exists()


def _code(root: Path) -> dict[str, bytes | None]:
    """Everything in `root` but the swap's own two folders, by relative path."""
    return {p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None
            for p in sorted(root.rglob("*"))
            if not p.relative_to(root).parts[0].startswith((".update-",))}


#: `os.replace` itself, before any test wraps it. The launcher's `os` is this one.
_REPLACE = os.replace


def _replace_failing(monkeypatch, launcher, fail) -> list[int]:
    """The launcher's `os.replace`, raising `fail(n, src)` at its n-th call when
    that is an exception rather than None. Returns the count, as a one-item list."""
    calls = [0]

    def replace(src, dst):
        calls[0] += 1
        exc = fail(calls[0], Path(src))
        if exc is not None:
            raise exc
        return _REPLACE(src, dst)

    monkeypatch.setattr(launcher.os, "replace", replace)
    return calls


def _a_clean_update(root: Path, monkeypatch, launcher) -> tuple[int, dict[str, bytes | None]]:
    """How many renames a whole swap makes, and the install it leaves."""
    updates.stage(_release(), root=root)
    calls = _replace_failing(monkeypatch, launcher, lambda _n, _src: None)
    assert launcher.apply_staged(root) == "0.2.0"
    assert calls[0] >= 4
    return calls[0], _code(root)


def test_a_swap_that_fails_at_any_step_puts_the_old_code_back(
        tmp_path, monkeypatch):
    """Every rename of the swap is made to fail in turn, and each time the install
    must be exactly the old version, with nothing left stranded mid-swap."""
    monkeypatch.setattr(updates, "_get", lambda _url, **_k: _zipball())
    launcher = _launcher()
    total, _new = _a_clean_update(_install(tmp_path / "clean"), monkeypatch, launcher)

    for failing in range(1, total + 1):
        root = _install(tmp_path / f"fail-{failing}")
        before = _code(root)
        updates.stage(_release(), root=root)
        fail = {failing: OSError("in use")}
        _replace_failing(monkeypatch, launcher, lambda n, _src, fail=fail: fail.get(n))
        with pytest.raises(launcher.SwapFailed, match="failed and was undone: in use"):
            launcher.apply_staged(root)
        assert _code(root) == before, f"step {failing} of {total} left a mixed install"
        assert not list(root.glob(f"{launcher.OLD}*/*")), "old code stranded mid-swap"


class _Died(BaseException):
    """The launcher's process ending: its window closed, or Ctrl+C, which is no
    OSError. Raised from inside a rename, so nothing after it runs."""


def test_a_swap_cut_off_at_any_step_is_put_right_by_the_next_starts(
        tmp_path, monkeypatch):
    """Cut off after `src` has moved into `.update-old`, the install has no
    `src/`. The next start puts the old code back before it tries the release
    again, so when that try cannot install anything the old version runs, and
    the start after it installs the new one."""
    monkeypatch.setattr(updates, "_get", lambda _url, **_k: _zipball())
    launcher = _launcher()
    total, new = _a_clean_update(_install(tmp_path / "clean"), monkeypatch, launcher)

    def blocked(_n, src):
        return OSError("in use") if src.parent.name == envelope.STAGING else None

    for step in range(1, total + 1):
        root = _install(tmp_path / f"cut-{step}")
        updates.stage(_release(), root=root)
        cut = {step: _Died()}
        _replace_failing(monkeypatch, launcher, lambda n, _src, cut=cut: cut.get(n))
        with pytest.raises(_Died):
            launcher.apply_staged(root)

        _replace_failing(monkeypatch, launcher, blocked)
        with pytest.raises(launcher.SwapFailed):
            launcher.apply_staged(root)
        code = sorted(p.name for p in (root / "src" / "optjournal").iterdir())
        assert (config.current_version(root), code) == ("0.1.0", ["old.py"]), (
            f"cut at step {step} of {total}, then a mixed install")
        assert (root / "journal.db").read_bytes() == b"my trades"

        monkeypatch.setattr(launcher.os, "replace", _REPLACE)
        assert launcher.apply_staged(root) == "0.2.0", f"cut at step {step} of {total}"
        assert _code(root) == new, f"cut at step {step} of {total}, then a mixed install"
        assert not (root / envelope.STAGING).exists() and not list(root.glob(f"{launcher.OLD}*"))


def test_an_undo_that_meets_a_locked_file_is_finished_by_the_next_start(
        tmp_path, monkeypatch):
    """On Windows the undo of a failed swap can meet a file an antivirus scan
    holds. The undo goes on past that PermissionError, and the next start
    finishes it and installs the release. Were the old code waiting in
    `.update-old` deleted instead, pyproject.toml would name the new version over
    the old `src/`, and the banner would never offer the update again."""
    monkeypatch.setattr(updates, "_get", lambda _url, **_k: _zipball())
    launcher = _launcher()
    total, new = _a_clean_update(_install(tmp_path / "clean"), monkeypatch, launcher)

    for failing in range(1, total + 1):
        root = _install(tmp_path / f"held-{failing}")
        updates.stage(_release(), root=root)
        # The rename after the failing one is the undo's first.
        fail = {failing: OSError("in use"), failing + 1: PermissionError("scanning")}
        _replace_failing(monkeypatch, launcher, lambda n, _src, fail=fail: fail.get(n))
        with pytest.raises(launcher.SwapFailed):
            launcher.apply_staged(root)
        monkeypatch.setattr(launcher.os, "replace", _REPLACE)
        assert launcher.apply_staged(root) == "0.2.0", f"failed at step {failing} of {total}"
        assert _code(root) == new, f"failed at step {failing} of {total}, then a mixed install"


#: `os.unlink` itself, for the same reason as `_REPLACE`.
_UNLINK = os.unlink


def test_a_file_held_after_a_good_swap_does_not_stop_the_next_update(
        tmp_path, monkeypatch):
    """A file another process holds (an antivirus scan, on Windows) can outlive
    the delete of the old code after a good swap. That old code is no undo for
    a second update staged in the same window: it goes in while the files are
    still held, none of them comes back into the install, and a later start
    deletes them once they are let go."""
    launcher = _launcher()
    root = _install(tmp_path)

    def held(path, *args, **kwargs):
        if os.path.basename(path) in ("old.py", "pyproject.toml"):
            raise PermissionError("scanning")
        return _UNLINK(path, *args, **kwargs)

    monkeypatch.setattr(updates, "_get", lambda _url, **_k: _zipball("0.2.0"))
    updates.stage(_release("0.2.0"), root=root)
    monkeypatch.setattr(os, "unlink", held)
    assert launcher.apply_staged(root) == "0.2.0"

    monkeypatch.setattr(updates, "_get", lambda _url, **_k: _zipball("0.3.0"))
    updates.stage(_release("0.3.0"), root=root)
    version = launcher.apply_staged(root)
    code = sorted(p.name for p in (root / "src" / "optjournal").iterdir())
    assert (config.current_version(root), code) == ("0.3.0", ["new.py"])
    assert version == "0.3.0"

    monkeypatch.setattr(os, "unlink", _UNLINK)
    assert launcher.apply_staged(root) is None
    assert config.current_version(root) == "0.3.0"
    assert sorted(p.name for p in root.iterdir() if p.name.startswith(".update-")) == []


def test_a_ready_marker_that_names_no_version_is_never_made_a_path(
        tmp_path, monkeypatch):
    """The old code's folder is named for the version `READY` holds, so a name
    that is not a plain version swaps nothing in and writes nothing outside."""
    monkeypatch.setattr(updates, "_get", lambda _url, **_k: _zipball())
    root = _install(tmp_path)
    before = _code(root)
    updates.stage(_release(), root=root)
    (root / envelope.STAGING / envelope.READY).write_text("../../escape", encoding="utf-8")
    assert _launcher().apply_staged(root) is None
    assert _code(root) == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["optjournal-main"]


def test_a_second_update_asked_while_one_stages_is_refused(tmp_path, monkeypatch):
    """Two presses of Update (two tabs, or one press repeated) each stage the
    release into the one staging folder. The second is refused while the first is
    still at it, so neither can clear the other's files under the marker that
    says the release is whole, and the first stages the whole release."""
    root = _install(tmp_path)
    first, downloading = threading.Event(), threading.Event()

    def get(_url, **_k):
        if threading.current_thread().name == "first":
            downloading.set()
            assert first.wait(10)
        return _zipball()

    monkeypatch.setattr(updates, "_get", get)
    staged: list[object] = []
    pressed = threading.Thread(target=lambda: staged.append(
        updates.stage(_release(), root=root)), name="first")
    pressed.start()
    try:
        assert downloading.wait(10)
        with pytest.raises(Refused, match="already being installed"):
            updates.stage(_release(), root=root)
    finally:
        first.set()
        pressed.join(10)
    assert staged == [root / envelope.STAGING]
    assert (root / envelope.STAGING / envelope.READY).read_text(encoding="utf-8") == "0.2.0"
    assert (root / envelope.STAGING / "src" / "optjournal" / "new.py").exists()


def test_a_restage_cut_while_clearing_the_staging_leaves_nothing_to_swap_in(
        tmp_path, monkeypatch):
    """`stage` clears a staged release before it unpacks the new one, file by
    file. The marker goes before everything else, so a restage cut off anywhere
    in the clearing leaves an unpacking the next start discards, never `READY`
    over what remains of a release, which that start would swap in whole and
    report as installed."""
    root = _install(tmp_path)
    monkeypatch.setattr(updates, "_get", lambda _url, **_k: _zipball())
    updates.stage(_release(), root=root)
    real = shutil.rmtree

    def died(_path, **_kwargs):
        raise _Died()

    monkeypatch.setattr(updates.shutil, "rmtree", died)
    monkeypatch.setattr(updates, "_get", lambda _url, **_k: _zipball("0.3.0"))
    with pytest.raises(_Died):
        updates.stage(_release("0.3.0"), root=root)
    monkeypatch.setattr(updates.shutil, "rmtree", real)
    assert not (root / envelope.STAGING / envelope.READY).exists(), (
        "the cut left the marker over what remains of a release")
    assert _launcher().apply_staged(root) is None, "a cut restage left a release to swap in"


def test_a_marker_whose_write_fails_goes_before_the_failed_stagings_files(
        tmp_path, monkeypatch):
    """`READY` is written last, and its write can fail with its bytes already in
    (a network drive that fails the close): a failed update, whose files go.
    The marker goes first, so a cleanup cut off too leaves an unpacking the
    next start discards, never `READY` over files the update said it could not
    stage."""
    root = _install(tmp_path)
    before = _code(root)
    monkeypatch.setattr(updates, "_get", lambda _url, **_k: _zipball())
    write, real = Path.write_text, shutil.rmtree

    def fails_closing(self, data, *args, **kwargs):
        written = write(self, data, *args, **kwargs)
        if self.name == envelope.READY:
            raise OSError(5, "Input/output error")
        return written

    def died(path, **kwargs):
        if Path(path).exists():
            raise _Died()
        return real(path, **kwargs)

    monkeypatch.setattr(Path, "write_text", fails_closing)
    monkeypatch.setattr(updates.shutil, "rmtree", died)
    with pytest.raises(_Died):
        updates.stage(_release(), root=root)
    monkeypatch.setattr(updates.shutil, "rmtree", real)
    monkeypatch.setattr(Path, "write_text", write)
    assert not (root / envelope.STAGING / envelope.READY).exists(), (
        "the cut left the marker over a staging that failed")
    assert _launcher().apply_staged(root) is None, "a failed staging left a release to swap in"
    assert _code(root) == before


def test_a_staging_that_fails_partway_leaves_nothing_staged(tmp_path, monkeypatch):
    """A disk that stops taking the files partway is a failed update, and the
    files it took go with it, so the next press stages afresh rather than meeting
    an unpacking that nothing is finishing."""
    root = _install(tmp_path)
    monkeypatch.setattr(updates, "_get", lambda _url, **_k: _zipball())
    write = Path.write_bytes

    def full(self, data):
        if self.name == "new.py":
            raise OSError(28, "No space left on device")
        return write(self, data)

    monkeypatch.setattr(Path, "write_bytes", full)
    with pytest.raises(updates.UpdateFailed,
                       match="^staging the release failed: .*No space left"):
        updates.stage(_release(), root=root)
    assert not (root / envelope.STAGING).exists()
    monkeypatch.setattr(Path, "write_bytes", write)
    updates.stage(_release(), root=root)
    assert (root / envelope.STAGING / envelope.READY).read_text(encoding="utf-8") == "0.2.0"


#: Each state of an update from a release, as the files that say it.
_SWAP_STATES = {
    "nothing": ({}, ("none", None)),
    "old code a good swap left": ({".update-old-0.1.9/src/x.py": "x"}, ("none", None)),
    "an unpacking": ({".update-staging/src/x.py": "x"}, ("unpacking", None)),
    "a marker that is no version": ({".update-staging/.ready": "../../escape"},
                                    ("unpacking", None)),
    "a release staged": ({".update-staging/.ready": "0.2.0"}, ("staged", "0.2.0")),
    "a swap cut off before it moved anything": (
        {".update-staging/.ready": "0.2.0", ".update-old-0.2.0/": ""}, ("staged", "0.2.0")),
    "a swap half done": ({".update-staging/.ready": "0.2.0\n",
                          ".update-old-0.2.0/src/": ""}, ("half", "0.2.0")),
    "a half swap a restage was cut off over": (
        {".update-staging/src/x.py": "x", ".update-old-0.6.0/launcher/app.py": "old"},
        ("half", "0.6.0")),
    "a half swap to a version with a part of two digits": (
        {"pyproject.toml": '[project]\nname = "optjournal"\nversion = "0.9.0"\n',
         ".update-staging/src/x.py": "x", ".update-old-0.10.0/launcher/app.py": "old"},
        ("half", "0.10.0")),
    "old code a finished swap could not delete, beside an unpacking": (
        {"pyproject.toml": '[project]\nname = "optjournal"\nversion = "0.6.0"\n',
         ".update-staging/src/x.py": "x", ".update-old-0.6.0/launcher/app.py": "old"},
        ("unpacking", None)),
    "old code an earlier swap left, beside an unpacking": (
        {"pyproject.toml": '[project]\nname = "optjournal"\nversion = "0.6.0"\n',
         ".update-staging/src/x.py": "x", ".update-old-0.5.0/launcher/app.py": "old"},
        ("unpacking", None)),
    "a remnant of an older half, beside the half a restage was cut off over": (
        {"pyproject.toml": '[project]\nname = "optjournal"\nversion = "0.1.0"\n',
         ".update-staging/src/x.py": "x",
         ".update-old-0.1.5/src/held.pyc": "x",
         ".update-old-0.2.0/launcher/app.py": "old"},
        ("half", "0.2.0")),
    "the half, its pyproject mid-rollback, beside a remnant": (
        {".update-staging/src/x.py": "x",
         ".update-old-0.0.9/src/held.pyc": "x",
         ".update-old-0.2.0/pyproject.toml": '[project]\nname = "optjournal"\n'
                                             'version = "0.1.0"\n',
         ".update-old-0.2.0/launcher/app.py": "old"},
        ("half", "0.2.0")),
    "a remnant of an older half, beside an empty marker": (
        {"pyproject.toml": '[project]\nname = "optjournal"\nversion = "0.1.0"\n',
         ".update-staging/.ready": "", ".update-staging/src/x.py": "x",
         ".update-old-0.1.5/src/held.pyc": "x"},
        ("unpacking", None)),
    "a remnant of an older half, beside a release staged": (
        {"pyproject.toml": '[project]\nname = "optjournal"\nversion = "0.1.0"\n',
         ".update-staging/.ready": "0.2.0", ".update-staging/src/x.py": "x",
         ".update-old-0.1.5/src/held.pyc": "x"},
        ("staged", "0.2.0")),
    "a release staged over a half of an earlier one": (
        {"pyproject.toml": '[project]\nname = "optjournal"\nversion = "0.1.0"\n',
         ".update-staging/.ready": "0.3.0", ".update-staging/src/x.py": "x",
         ".update-old-0.2.0/launcher/app.py": "old"},
        ("half", "0.2.0")),
    "a half swapped in over another, its marker gone": (
        {"pyproject.toml": '[project]\nname = "optjournal"\nversion = "0.1.0"\n',
         ".update-staging/src/x.py": "x",
         ".update-old-0.2.0/launcher/app.py": "old",
         ".update-old-0.3.0/launcher/app.py": "new 0.2.0"},
        ("half", "0.3.0")),
    "a pyproject with single quotes, beside an unpacking": (
        {"pyproject.toml": "[project]\nname = 'optjournal'\nversion = '0.6.0'\n",
         ".update-staging/src/x.py": "x", ".update-old-0.6.0/launcher/app.py": "old"},
        ("unpacking", None)),
    "a pyproject with its version indented, beside an unpacking": (
        {"pyproject.toml": '[project]\nname = "optjournal"\n  version = "0.6.0"\n',
         ".update-staging/src/x.py": "x", ".update-old-0.6.0/launcher/app.py": "old"},
        ("unpacking", None)),
    "a pyproject with another table's version first, beside the half": (
        {"pyproject.toml": '[tool.x]\nversion = "9.9.9"\n[project]\n'
                           'name = "optjournal"\nversion = "0.6.0"\n',
         ".update-staging/src/x.py": "x", ".update-old-0.7.0/launcher/app.py": "old"},
        ("half", "0.7.0")),
    "a pyproject that is not TOML, its version line fine, beside the half": (
        {"pyproject.toml": '[project\nversion = "0.6.0"\n',
         ".update-staging/src/x.py": "x", ".update-old-0.6.0/launcher/app.py": "old"},
        ("half", "0.6.0")),
    "a pyproject that is not text, beside an unpacking": (
        {"pyproject.toml": b"\xff\xfe\x00v\x00e", ".update-staging/src/x.py": "x"},
        ("unpacking", None)),
}


@pytest.mark.parametrize("files", sorted(_SWAP_STATES))
def test_the_launcher_and_the_app_read_one_swap_state(tmp_path, files):
    """The launcher cannot import the package, so each reads the swap's files
    itself, and both read each state alike."""
    tree, expected = _SWAP_STATES[files]
    for name, text in tree.items():
        path = tmp_path / name
        if name.endswith("/"):
            path.mkdir(parents=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text if isinstance(text, bytes) else text.encode())
    assert _launcher().swap_state(tmp_path) == expected
    assert config.swap_state(tmp_path) == expected[0]


def test_no_update_is_staged_over_a_staging_another_is_unpacking(
        tmp_path, monkeypatch):
    """A staging folder that holds no release yet is another's, still unpacking
    or cut off, which the next start discards: nothing stages over it, and the
    refusal says both and that."""
    root = _install(tmp_path)
    monkeypatch.setattr(updates, "_get", lambda _url, **_k: _zipball())
    (root / envelope.STAGING / "src").mkdir(parents=True)
    with pytest.raises(Refused, match="being unpacked by another optjournal or left by one "
                                      "that was cut off, and the next start of optjournal "
                                      "clears it"):
        updates.stage(_release(), root=root)
    assert (root / envelope.STAGING / "src").exists()


def _a_swap_that_stops_half_done(root: Path, monkeypatch, launcher) -> None:
    """Stage 0.2.0 at `root` and make its swap stop half done until
    `launcher.os.replace` is put back: `uv.lock` will not go in, and the undo
    cannot move the new `src/` back out (a file in it held), so the old
    pyproject.toml sits over the new `src/`, the old `src/` waiting to go back."""
    monkeypatch.setattr(updates, "_get",
                        lambda _url, **_k: _zipball(extra={"uv.lock": b"lock\n"}))
    updates.stage(_release(), root=root)

    def replace(src, dst):
        if Path(src) == root / envelope.STAGING / "uv.lock":
            raise OSError("in use")
        if Path(src) == root / "src" and Path(dst).parent.name == envelope.STAGING:
            raise PermissionError("held")
        return _REPLACE(src, dst)

    monkeypatch.setattr(launcher.os, "replace", replace)


def test_no_update_is_staged_over_a_swap_that_did_not_finish(
        tmp_path, monkeypatch):
    """A half-swapped install still reads as the old version, so the banner would
    offer the same update again, and a second staging over the first's would
    leave the next start nothing to put the old code back with: every start after
    it would fail. So the banner says why it offers nothing, the update is
    refused, and the next start finishes the swap."""
    launcher = _launcher()
    root = _install(tmp_path)
    _a_swap_that_stops_half_done(root, monkeypatch, launcher)
    with pytest.raises(launcher.SwapFailed, match="start optjournal again"):
        launcher.apply_staged(root)
    monkeypatch.setattr(launcher.os, "replace", _REPLACE)
    assert (config.current_version(root),
            sorted(p.name for p in (root / "src" / "optjournal").iterdir())) == (
        "0.1.0", ["new.py"]), "not the half swap this test is about"

    reason = updates.cannot_apply(root)
    assert reason and "start optjournal again" in reason
    with pytest.raises(Refused, match="start optjournal again"):
        updates.stage(_release(), root=root)
    assert launcher.apply_staged(root) == "0.2.0"
    assert (config.current_version(root),
            sorted(p.name for p in (root / "src" / "optjournal").iterdir())) == (
        "0.2.0", ["new.py"])


def _a_field_install(tmp_path: Path) -> Path:
    """`_install` plus the `launcher/` and `uv.lock` every real install has."""
    root = _install(tmp_path)
    (root / "launcher").mkdir()
    (root / "launcher" / "app.py").write_text("OLD LAUNCHER\n", encoding="utf-8")
    (root / "uv.lock").write_text("lock 0.1.0\n", encoding="utf-8")
    return root


def _a_field_release(version: str) -> bytes:
    """`_zipball` plus the `launcher/` every release carries."""
    return _zipball(version, extra={"launcher/app.py": f"NEW {version} LAUNCHER\n".encode()})


def _a_half_swap_holding_the_new_launcher(root: Path, monkeypatch, launcher) -> None:
    """Stage a 0.2.0 that carries its own `launcher/` and cut its swap at `src`,
    the undo then meeting a held `launcher/`: the release's launcher stays in
    place over the old `src/` and pyproject.toml, the old launcher's only copy
    waiting in `.update-old-0.2.0`. The tree a released launcher leaves in the
    field, where `launcher` sorts before `src` and goes in early."""
    monkeypatch.setattr(updates, "_get", lambda _url, **_k: _a_field_release("0.2.0"))
    updates.stage(_release(), root=root)
    staging = root / envelope.STAGING

    def replace(src, dst):
        if Path(src) == staging / "src":
            raise OSError("in use")
        if Path(src) == root / "launcher" and Path(dst).parent.name == envelope.STAGING:
            raise PermissionError("held")
        return _REPLACE(src, dst)

    monkeypatch.setattr(launcher.os, "replace", replace)
    with pytest.raises(launcher.SwapFailed, match="start optjournal again"):
        launcher.apply_staged(root)
    monkeypatch.setattr(launcher.os, "replace", _REPLACE)
    assert (root / "launcher" / "app.py").read_text(encoding="utf-8") == "NEW 0.2.0 LAUNCHER\n", (
        "not the half this helper is about")
    assert config.current_version(root) == "0.1.0"


def _a_released_restage(root: Path, version: str, marker: str | None) -> None:
    """What a released server's `stage` leaves over a half swap, which it does
    not refuse: it clears the staging first (the half's entries and its `READY`
    with them), then unpacks the release file by file and writes `READY` last.
    With `marker` None it was cut off after two files, leaving no marker;
    otherwise it unpacked the whole release and `marker` is what reached
    `READY`."""
    staging = root / envelope.STAGING
    shutil.rmtree(staging)
    with zipfile.ZipFile(io.BytesIO(_a_field_release(version))) as archive:
        files = [info for info in archive.infolist() if not info.is_dir()]
        for info in files[:2] if marker is None else files:
            target = staging.joinpath(*Path(info.filename).parts[1:])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive.read(info))
    if marker is not None:
        (staging / envelope.READY).write_text(marker, encoding="utf-8")


def test_a_restage_cut_off_over_a_half_swap_is_rolled_back_not_served(
        tmp_path, monkeypatch):
    """A released server stages over a half swap without refusing, and its
    staging clears the folder first, `READY` and all: cut off mid-unpack, it
    leaves the half swap with no marker naming it. The undo folder holds the
    only copy of the old launcher, so the next start puts that back and
    discards the partial staging, instead of deleting both and serving the
    release's launcher over the old code, and the banner then offers the
    release again."""
    launcher = _launcher()
    root = _a_field_install(tmp_path)
    before = _code(root)
    _a_half_swap_holding_the_new_launcher(root, monkeypatch, launcher)
    _a_released_restage(root, "0.2.0", None)

    assert launcher.apply_staged(root) is None
    assert _code(root) == before, "a mix of two versions was left to serve"
    assert not (root / envelope.STAGING).exists()
    assert not list(root.glob(f"{launcher.OLD}*"))
    updates.stage(_release(), root=root)
    assert launcher.apply_staged(root) == "0.2.0"


@pytest.mark.parametrize("goes_in", [True, False],
                         ids=["the release goes in", "the release fails and is undone"])
def test_a_release_restaged_over_a_half_swap_is_tried_only_once_the_half_is_rolled_back(
        tmp_path, monkeypatch, goes_in):
    """A released server's restage of a newer release over a half swap that
    runs to its end leaves `READY` naming that release, not the half, whose
    undo folder holds the old launcher's only copy. The next start rolls the
    half back before it tries the release, so the install is the newer
    version, or the old one where that try is undone, never the half's
    launcher over the old code."""
    launcher = _launcher()
    monkeypatch.setattr(updates, "_get", lambda _url, **_k: _a_field_release("0.3.0"))
    straight = _a_field_install(tmp_path / "straight")
    updates.stage(_release("0.3.0"), root=straight)
    assert launcher.apply_staged(straight) == "0.3.0"
    root = _a_field_install(tmp_path / "half")
    before = _code(root)
    _a_half_swap_holding_the_new_launcher(root, monkeypatch, launcher)
    _a_released_restage(root, "0.3.0", "0.3.0")

    if goes_in:
        assert launcher.apply_staged(root) == "0.3.0"
        assert _code(root) == _code(straight), "the release went in over a half swap"
    else:
        staging = root / envelope.STAGING
        _replace_failing(monkeypatch, launcher,
                         lambda _n, src: OSError("in use") if src == staging / "src" else None)
        with pytest.raises(launcher.SwapFailed, match="failed and was undone"):
            launcher.apply_staged(root)
        assert _code(root) == before, "a mix of two versions was left to serve"
    assert not list(root.glob(f"{launcher.OLD}*/*")), "old code stranded mid-swap"


@pytest.mark.parametrize("marker", [None, ""], ids=["cut before READY", "READY left empty"])
def test_a_remnant_beside_the_half_does_not_misdirect_the_rollback(
        tmp_path, monkeypatch, marker):
    """Old code a delete could not take whole can survive in a second undo
    folder named newer than the disk, beside a live half swap. The rollback is
    the live half's, whose folder holds the launcher it replaced, and once it
    is done with no release staged, by a restage cut off before its marker or
    inside its write, the staging and every undo folder are discarded: putting
    the remnant back instead would delete the live `src/` wherever the staging
    holds one, and leave the remnant's junk in its place."""
    launcher = _launcher()
    root = _a_field_install(tmp_path)
    before = _code(root)
    _a_half_swap_holding_the_new_launcher(root, monkeypatch, launcher)
    # What an earlier half to 0.1.5 left after rmtree could not take a held
    # file; made after the swap above, whose cleanup would have taken it here.
    (root / f"{launcher.OLD}-0.1.5" / "src").mkdir(parents=True)
    (root / f"{launcher.OLD}-0.1.5" / "src" / "held.pyc").write_text("x", encoding="utf-8")
    _a_released_restage(root, "0.2.0", marker)

    assert launcher.apply_staged(root) is None
    assert _code(root) == before, "the live src/ gave way to the remnant's junk"
    assert not (root / envelope.STAGING).exists()
    assert not list(root.glob(f"{launcher.OLD}*"))


def _a_rollback_a_second_held_file_stops(root: Path, monkeypatch, launcher) -> None:
    """A half swap at `root` whose undo held both the old launcher and the old
    `src/`, its `READY` gone under a released restage cut off, and a `src/` held
    again until `shutil.rmtree` is put back: the next start's rollback puts the
    launcher back and leaves the old `src/` waiting, so the undo folder holds no
    launcher any more and the files no longer say half, though the tree is."""
    (root / "launcher").mkdir()
    (root / "launcher" / "app.py").write_text("OLD LAUNCHER\n", encoding="utf-8")
    monkeypatch.setattr(updates, "_get", lambda _url, **_k: _zipball(
        extra={"launcher/app.py": b"NEW 0.2.0 LAUNCHER\n", "uv.lock": b"lock 0.2.0\n"}))
    updates.stage(_release(), root=root)
    staging = root / envelope.STAGING

    def replace(src, dst):
        if Path(src) == staging / "uv.lock":
            raise OSError("in use")
        if Path(src) in (root / "launcher", root / "src") and Path(dst).parent == staging:
            raise PermissionError("held")
        return _REPLACE(src, dst)

    monkeypatch.setattr(launcher.os, "replace", replace)
    with pytest.raises(launcher.SwapFailed, match="start optjournal again"):
        launcher.apply_staged(root)
    monkeypatch.setattr(launcher.os, "replace", _REPLACE)
    _a_released_restage(root, "0.2.0", None)
    assert launcher.swap_state(root) == ("half", "0.2.0"), "not the half this helper is about"
    real = shutil.rmtree

    def rmtree(path, *args, **kwargs):
        if Path(path) == root / "src":
            raise PermissionError("held")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(launcher.shutil, "rmtree", rmtree)


@pytest.mark.parametrize("half",
                         [_a_swap_that_stops_half_done, _a_rollback_a_second_held_file_stops],
                         ids=["an undo that stops", "a rollback a second held file stops"])
def test_the_launcher_serves_no_half_swapped_install(tmp_path, monkeypatch,
                                                     capsys, half):
    """Half of each version is not an install: serving it could run either's
    code on the journal. The launcher says what happened and stops instead, and
    the next start puts it right. That holds where the undo that stopped took
    with it what the files said: a hidden half's rollback that put the launcher
    back before a held `src/` stopped it."""
    launcher, _opened = _run_launcher(monkeypatch, tmp_path, _free_port())
    log = _fake_uv_for_launcher(tmp_path, [0])
    monkeypatch.setenv("UV", str(tmp_path / _UV))
    half(launcher.ROOT, monkeypatch, launcher)
    assert launcher.main() == 1
    assert not log.exists(), "a half-swapped install was prepared and served"
    assert "start optjournal again" in capsys.readouterr().out


@pytest.mark.parametrize(("latest", "available"), [("0.2.0", True), ("0.1.0", False),
                                                   ("0.0.9", False), ("0.10.0", True)])
def test_the_banner_offers_only_a_newer_version(tmp_path, latest, available):
    root = _install(tmp_path)
    reply = updates.check(updates.Checked(latest=lambda: _release(latest)), root=root)
    assert reply["available"] is available and reply["current"] == "0.1.0"
    assert set(reply) == {"current", "available", "cannot_apply", "latest", "notes"}


def test_a_check_github_cut_off_mid_reply_is_answered_as_offline(
        tmp_path, https_cut_off):
    """`check` never raises. A reply cut off mid-body is an `IncompleteRead`,
    which is no `OSError`, and must not reach the banner's route as a 500. Every
    way the transport fails is a check that found nothing."""
    reply = updates.check(updates.Checked(), root=_install(tmp_path))
    assert (reply["available"], set(reply)) == (False, {"current", "available", "cannot_apply"})


def test_a_failed_check_is_asked_again_and_a_successful_one_is_kept(tmp_path):
    """Only an answer is kept, so a server started offline shows the banner as
    soon as the network comes back, and GitHub is still asked at most once per
    `CHECK_EVERY_S` (six hours)."""
    asked: list[int] = []

    def latest():
        asked.append(1)
        if len(asked) == 1:
            raise updates.UpdateFailed("offline")
        return _release("0.2.0")

    root, kept = _install(tmp_path), updates.Checked(latest=latest)
    assert updates.check(kept, root=root)["available"] is False
    assert updates.check(kept, root=root)["available"] is True, "the failure was kept"
    assert updates.check(kept, root=root)["available"] is True
    assert len(asked) == 2, "the answer was not kept"


def test_a_check_is_asked_again_once_its_answer_is_six_hours_of_the_wall_clock_old(
        tmp_path, clock):
    """Six hours as the reader lives them, a laptop's sleep included, which the
    monotonic clock leaves out: the overnight sleep that ends with a release out
    would otherwise hold the banner back for most of the next day."""
    from datetime import timedelta

    asked: list[str] = []

    def latest():
        asked.append("asked")
        return _release("0.2.0")

    root, kept = _install(tmp_path), updates.Checked(latest=latest)
    updates.check(kept, root=root)
    clock["t"] += timedelta(seconds=updates.CHECK_EVERY_S - 1)
    updates.check(kept, root=root)
    clock["t"] += timedelta(seconds=1)
    updates.check(kept, root=root)
    assert len(asked) == 2, "an answer CHECK_EVERY_S old was kept"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _other_program(port: int = 0):
    """Something else answering HTTP on a port, as AnkiConnect does on 8765."""
    class Anki(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"result": null, "error": "unsupported action"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", port), Anki)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield int(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()


#: Abridged from the page releases up to 0.5.4 serve at `/`.
_RELEASED_PAGE = '<!DOCTYPE html>\n<html lang="en"><head>\n<title>Bitácora — optjournal</title>\n'


@contextmanager
def _site(pages: dict[str, str]):
    class Pages(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            page = pages.get(self.path)
            self.send_response(404 if page is None else 200)
            self.end_headers()
            self.wfile.write(b'{"error": "not found"}' if page is None else page.encode())

        def log_message(self, *_args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Pages)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield int(server.server_address[1])
    finally:
        server.shutdown()
        server.server_close()


def test_both_probes_know_a_released_server_by_its_pages_title(tmp_path):
    """A release up to 0.5.4 answers `/api/ping` with a 404, so both probes read
    its page's title, which names the app, and a server still running one is not
    taken for another program."""
    launcher = _launcher()

    def both(port: int) -> tuple[str | None, bool]:
        updates.note_serving(Home.at(tmp_path), port)
        return launcher._whats_on(port), updates._serving_here(Home.at(tmp_path))

    with _site({"/": _RELEASED_PAGE}) as port:
        assert both(port) == ("optjournal", True)
    with _site({}) as port:
        assert both(port) == ("other", False)
    assert both(_free_port()) == (None, False)


def test_the_launcher_knows_optjournal_from_anything_else_on_its_port(tmp_path):
    """The launcher opens the browser only at optjournal, never at another
    program on its port. Pinned against the real server, so the page and the
    launcher cannot drift apart on what identifies it."""
    from optjournal import web

    launcher = _launcher()
    with web.serve_ephemeral(db_path=tmp_path / "journal.db", archive_dir=tmp_path / "raw") as base:
        assert launcher._whats_on(int(base.rsplit(":", 1)[1].strip("/"))) == "optjournal"
    with _other_program() as port:
        assert launcher._whats_on(port) == "other"
    with socket.socket() as silent:                   # accepts, never answers
        silent.bind(("127.0.0.1", 0))
        silent.listen()
        assert launcher._whats_on(silent.getsockname()[1], timeout_s=0.5) == "other"
    assert launcher._whats_on(_free_port()) is None


def test_the_launchers_probe_is_bounded_by_a_program_that_streams():
    """A program streaming on the port (a byte every tenth of a second) would
    keep the probe reading for as long as it streams, because a socket timeout
    bounds each read rather than the whole probe. The probe has one deadline of
    its own, so asking for the page as well takes no longer."""
    class Stream(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            with suppress(OSError):
                for _ in range(50):
                    self.wfile.write(b".")
                    self.wfile.flush()
                    time.sleep(0.1)

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stream)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        started = time.monotonic()
        seen = _launcher()._whats_on(int(server.server_address[1]), timeout_s=1.0)
        elapsed = time.monotonic() - started
    finally:
        server.shutdown()
        server.server_close()
    assert seen == "other"
    assert elapsed < 1.5, f"the probe read for {elapsed:.1f}s, past its one deadline"


#: What the stand-in `serve` runs, given `ready_after`: that long a start, then
#: optjournal answering on its port, the line that says so, and a moment more.
_SERVING = """
import http.server, threading
time.sleep(ready_after)
port = int(sys.argv[sys.argv.index("--port") + 1])
class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = (b"<title>optjournal</title>" if self.path == "/"
                else json.dumps({"app": "optjournal", "version": "0"}).encode())
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *_args):
        pass
server = http.server.HTTPServer(("127.0.0.1", port), Page)
threading.Thread(target=server.serve_forever, daemon=True).start()
print(f"optjournal UI on http://127.0.0.1:{port}", flush=True)
time.sleep(1)
"""


#: The name `_stand_in_uv` gives the `uv` it writes.
_UV = "uv.cmd" if sys.platform == "win32" else "uv"


def _stand_in_uv(path: Path, body: str) -> Path:
    """`path` as a `uv` that runs `body` on this interpreter: a script with a
    shebang, or on Windows a `.cmd` naming the interpreter and the script."""
    (script := path.with_suffix(".py")).write_text(body, encoding="utf-8")
    if sys.platform != "win32":
        path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
        path.chmod(0o755)
        return path
    runner = path.with_suffix(".cmd")
    runner.write_text(f'@"{sys.executable}" "{script}" %*\r\n@exit /b %errorlevel%\r\n',
                      encoding="utf-8")
    return runner


def _fake_uv_for_launcher(tmp_path: Path, serve_codes: list[int], *,
                          ready_after: float | None = None, prepare: bool = False,
                          stages: Path | None = None) -> Path:
    """A `uv` that logs each call and exits `serve` with the next code given. With
    `ready_after`, that `serve` answers as optjournal first (`_SERVING`); without,
    it prints nothing. With `prepare`, `prepare` is this CLI's own. With `stages`,
    `serve` moves that staged release into place, as the page's Update does."""
    log = tmp_path / "uv.log"
    codes = tmp_path / "codes.json"
    codes.write_text(json.dumps(serve_codes), encoding="utf-8")
    _stand_in_uv(tmp_path / "uv", (
        "import json, os, subprocess, sys, time\n"
        f"with open({str(log)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps([os.getcwd(), *sys.argv[1:]]) + '\\n')\n"
        f"if 'prepare' in sys.argv and {prepare!r}:\n"
        "    sys.exit(subprocess.call([sys.executable, '-m', 'optjournal.cli', 'prepare']))\n"
        "if 'serve' in sys.argv:\n"
        f"    if {str(stages)!r} != 'None' and os.path.exists({str(stages)!r}):\n"
        f"        os.rename({str(stages)!r}, {envelope.STAGING!r})\n"
        f"    ready_after = {ready_after!r}\n"
        f"    if ready_after is not None: exec({_SERVING!r})\n"
        f"    left = json.loads(open({str(codes)!r}, encoding='utf-8').read())\n"
        f"    open({str(codes)!r}, 'w', encoding='utf-8').write(json.dumps(left[1:]))\n"
        "    sys.exit(left[0])\n"
    ))
    return log


def _run_launcher(monkeypatch, tmp_path, port: int):
    monkeypatch.setenv(envelope.PORT_ENV, str(port))
    launcher = _launcher()
    opened: list[str] = []
    monkeypatch.setattr(launcher.webbrowser, "open", opened.append)
    monkeypatch.setattr(launcher, "ROOT", _install(tmp_path))
    return launcher, opened


def test_the_launcher_refuses_a_port_another_program_holds(tmp_path, monkeypatch, capsys):
    with _other_program() as port:
        launcher, opened = _run_launcher(monkeypatch, tmp_path, port)
        monkeypatch.setenv("UV", str(_fake_uv_for_launcher(tmp_path, []).parent / _UV))
        assert launcher.main() == 1
    assert opened == [], "the browser was opened at another program"
    assert "another program" in capsys.readouterr().out


@pytest.mark.parametrize("why", ["signal", "restart"])
def test_a_start_file_opened_while_optjournal_stops_waits_for_it_and_starts_it(
        tmp_path, monkeypatch, capsys, why):
    """A server a signal is stopping (its window closed) answers until its runs
    have ended, which can take minutes, then exits for good. A Start file opened
    meanwhile starts optjournal once that server has let go of the port, rather
    than opening a page about to go and closing, which would leave nothing
    running, or starting one that cannot listen. A server stopping to restart is
    started again by its own launcher, so a Start file opened then opens its page,
    as it does any running optjournal's."""
    with _stopping_server(tmp_path, _stopped(why)) as (_, httpd):
        launcher, opened = _run_launcher(monkeypatch, tmp_path, httpd.server_port)
        log = _fake_uv_for_launcher(tmp_path, [0])
        monkeypatch.setenv("UV", str(tmp_path / _UV))
        serve, held = launcher._serve, []

        def serving(*args, **kwargs):
            held.append(launcher._listening())
            return serve(*args, **kwargs)

        monkeypatch.setattr(launcher, "_serve", serving)
        exits = threading.Timer(1.0, lambda: (httpd.shutdown(), httpd.server_close()))
        exits.start()
        try:
            code = launcher.main()
        finally:
            exits.join()
    calls = [json.loads(line)
             for line in (log.read_text(encoding="utf-8").splitlines() if log.exists() else [])]
    calls = [c[-1] if "prepare" in c else "serve" for c in calls]
    assert (code, opened, calls, held) == {
        "signal": (0, [], ["prepare", "serve"], [False]),
        "restart": (0, [launcher.URL], [], [])}[why], capsys.readouterr().out


def test_a_program_that_takes_the_port_as_the_stop_ends_is_not_started_over(
        tmp_path, monkeypatch, capsys):
    """The port a stopping optjournal lets go of can be taken by another program
    before the Start file starts, so it asks what is on the port again, rather
    than starting optjournal into a port it cannot bind."""
    with _stopping_server(tmp_path, _stopped("signal")) as (_, httpd), ExitStack() as taken:
        port = httpd.server_port
        launcher, opened = _run_launcher(monkeypatch, tmp_path, port)
        log = _fake_uv_for_launcher(tmp_path, [0])
        monkeypatch.setenv("UV", str(tmp_path / _UV))
        listening, other = launcher._listening, []

        def listening_then_taken(*args):
            up = listening(*args)
            if not up and not other:
                other.append(taken.enter_context(_other_program(port)))
            return up

        monkeypatch.setattr(launcher, "_listening", listening_then_taken)
        exits = threading.Timer(1.0, lambda: (httpd.shutdown(), httpd.server_close()))
        exits.start()
        try:
            code = launcher.main()
        finally:
            exits.join()
    assert (code, opened, log.exists()) == (1, [], False), capsys.readouterr().out


def test_ctrl_c_while_a_start_file_waits_for_a_stop_ends_it_quietly(tmp_path, monkeypatch):
    """Ctrl+C while a Start file waits for a stopping optjournal ends the wait with
    the code a shell gives an interrupted program, and no traceback."""
    import _thread
    import signal

    with _stopping_server(tmp_path, _stopped("signal")) as (_, httpd):
        launcher, _ = _run_launcher(monkeypatch, tmp_path, httpd.server_port)
        log = _fake_uv_for_launcher(tmp_path, [0])
        monkeypatch.setenv("UV", str(tmp_path / _UV))
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        ctrl_c = threading.Timer(1.0, _thread.interrupt_main)
        ctrl_c.start()
        try:
            code = launcher.main()
            ctrl_c.cancel()
        except KeyboardInterrupt:
            code = "a traceback"
        finally:
            ctrl_c.cancel()
            ctrl_c.join()
            signal.signal(signal.SIGINT, previous)
    assert (code, log.exists()) == (130, False)


def test_the_launcher_restarts_after_an_update_and_never_relocks(tmp_path, monkeypatch):
    """Exit code RESTART starts the app again; anything else ends the loop. Every
    uv call is `--frozen`, because a start must not rewrite `uv.lock`. The
    stand-in `serve` prints no readiness line, like a server older than that
    line. The loop runs all the same, and only the browser waits for it."""
    launcher, opened = _run_launcher(monkeypatch, tmp_path, _free_port())
    log = _fake_uv_for_launcher(tmp_path, [launcher.RESTART, 0])
    monkeypatch.setenv("UV", str(tmp_path / _UV))

    assert launcher.main() == 0

    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [c[-1] if "prepare" in c else "serve" for c in calls] == [
        "prepare", "serve", "prepare", "serve"]
    assert all(c[0] == str(launcher.ROOT) for c in calls)
    assert all("--frozen" in c for c in calls), calls
    assert opened == [], "a server that never answered was opened in the browser"


def test_the_launcher_opens_the_page_when_the_server_says_it_serves(tmp_path, monkeypatch):
    """The page opens on the server's own word, not when a port answers within a
    time limit. A first start can be slower than any limit (Python and the
    dependencies over a slow link), and then the browser would never open and
    nothing would say so. Here every look at the clock is a minute later, so any
    limit has passed long before the server is up."""
    launcher, opened = _run_launcher(monkeypatch, tmp_path, _free_port())
    _fake_uv_for_launcher(tmp_path, [0], ready_after=1)
    monkeypatch.setenv("UV", str(tmp_path / _UV))
    minutes = iter(range(0, 10**6, 60))
    monkeypatch.setattr(launcher, "time", SimpleNamespace(
        monotonic=lambda: float(next(minutes)), sleep=time.sleep))

    assert launcher.main() == 0
    assert opened == [launcher.URL]


def test_an_update_the_launcher_could_not_swap_in_is_explained_by_the_next_server(
        tmp_path, monkeypatch):
    """A swap that fails is reported by the server that comes back on the old
    code, not only in the launcher's window, so the page that said "Installing
    version 0.2.0" says why it offers the same update again."""
    from optjournal.state import ServeConfig, build_state

    monkeypatch.setattr(updates, "_get", lambda _url, **_k: _zipball())
    launcher, _opened = _run_launcher(monkeypatch, tmp_path, _free_port())
    updates.stage(_release(), root=launcher.ROOT)
    _replace_failing(monkeypatch, launcher, lambda n, _src: OSError("in use") if n == 1 else None)
    home = tmp_path / "home"
    monkeypatch.setenv("OPTJOURNAL_HOME", str(home))
    _fake_uv_for_launcher(tmp_path, [0], prepare=True)
    monkeypatch.setenv("UV", str(tmp_path / _UV))

    assert launcher.main() == 0
    shown = build_state(ServeConfig(Home.at(home), query_id=None))["install"]
    assert shown.get("update_failed") == "Update to 0.2.0 failed and was undone: in use"


def test_serve_says_it_is_listening_in_its_first_line(tmp_path):
    """The readiness line, from the real server: first, flushed into a pipe, and
    printed once the port answers."""
    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "optjournal.cli", "serve", "--port", str(port),
         "--no-scheduler", "--db", str(tmp_path / "journal.db"),
         "--archive", str(tmp_path / "raw")], stdout=subprocess.PIPE)
    lines: list[bytes] = []
    try:
        reader = threading.Thread(target=lambda: lines.append(proc.stdout.readline()),
                                  daemon=True)
        reader.start()
        reader.join(timeout=30)
        assert lines, "no line came through the pipe while the server ran"
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    finally:
        proc.terminate()
        proc.wait(timeout=30)
    # Windows' stdout ends the line with CRLF.
    assert lines[0].decode().rstrip() == f"{envelope.READY_LINE}http://127.0.0.1:{port}"


#: Every release a friend may be running, by what its launcher and server rely on.
RELEASES = json.loads((Path(__file__).parent / "fixtures" / "protocol.json")
                      .read_text(encoding="utf-8"))

#: This CLI as `uv run optjournal` starts it, but with no job registered, so the
#: scheduler a released launcher's `serve` starts reaches nothing.
_CLI = "import sys; from optjournal import cli, jobs; jobs.JOBS = (); sys.exit(cli.main())"


def _title_when_up(port: int, proc: subprocess.Popen[bytes]) -> str:
    """The page's title, asked of `/` as a released launcher asks it, once it answers."""
    import re

    deadline = time.monotonic() + 30
    while proc.poll() is None and time.monotonic() < deadline:
        with suppress(OSError), urllib.request.urlopen(f"http://127.0.0.1:{port}/",
                                                         timeout=2) as page:
            return re.search(r"<title>([^<]*)</title>", page.read().decode())[1]
        time.sleep(0.1)
    raise AssertionError(f"nothing answered on {port}; serve exited {proc.poll()}")


@pytest.mark.parametrize("release", sorted(RELEASES))
def test_a_released_launchers_loop_runs_this_code(release, tmp_path):
    """After a friend's launcher swaps this code in, its own loop runs it. The
    argv, the variables, the restart code and the title it looks for are the
    recorded release's, and only the CLI is this code's. `prepare` runs, `serve
    --port N` binds where it was told, and the restart code brings it back."""
    rec = RELEASES[release]["launcher"]
    port = _free_port()
    prepare, serve = rec["argv"]
    serve = [*serve[:serve.index("--port") + 1], str(port)]
    env = {**os.environ, rec["supervised_env"]: "1",
           RELEASES[release]["home"]["env"]: str(tmp_path)}
    run = [sys.executable, "-c", _CLI]
    for _start in range(2):
        assert subprocess.run([*run, *prepare], cwd=ROOT, env=env, timeout=60).returncode == 0
        proc = subprocess.Popen([*run, *serve], cwd=ROOT, env=env, stdout=subprocess.DEVNULL)
        try:
            assert rec["title_has"] in _title_when_up(port, proc)
            asked = urllib.request.Request(f"http://{rec['host']}:{port}/api/restart",
                                           method="POST")
            with urllib.request.urlopen(asked, timeout=10) as reply:
                assert reply.status == 202
            assert proc.wait(timeout=30) == rec["restart"]
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


@pytest.mark.parametrize("restart", [False, True], ids=["first start", "after a restart"])
def test_after_a_swap_the_launcher_it_put_in_place_runs_the_rest(
        tmp_path, monkeypatch, restart):
    """The launcher a swap puts in place runs the rest, told when the page is open
    already. Were the launcher loaded before the swap to run every later start and
    update with its own code, a release's launcher would first run only after the
    window was closed."""
    ran = tmp_path / "ran.json"
    release_launcher = (f"import json, sys\nopen({str(ran)!r}, 'w', encoding='utf-8')"
                        ".write(json.dumps(sys.argv[1:]))\nsys.exit(7)\n").encode()
    monkeypatch.setattr(updates, "_get", lambda _url, **_k: _zipball(
        extra={"launcher/app.py": release_launcher}))
    launcher, _opened = _run_launcher(monkeypatch, tmp_path, _free_port())
    updates.stage(_release(), root=launcher.ROOT)
    staged = tmp_path / "staged"
    if restart:
        (launcher.ROOT / envelope.STAGING).rename(staged)
    _fake_uv_for_launcher(tmp_path, [launcher.RESTART], stages=staged)
    monkeypatch.setenv("UV", str(tmp_path / _UV))

    assert launcher.main() == 7
    assert json.loads(ran.read_text(encoding="utf-8")) == ([launcher.RESTARTED] if restart else [])


def _uv_lock_check(project: Path, *, offline: bool) -> subprocess.CompletedProcess[str]:
    uv = os.environ.get("UV") or shutil.which("uv")
    if not uv:
        pytest.skip("uv is not on PATH")
    argv = [uv, "lock", "--check", *(["--offline"] if offline else [])]
    try:
        return subprocess.run(argv, cwd=project, capture_output=True, text=True, encoding="utf-8",
                              timeout=120, check=False)
    except subprocess.TimeoutExpired:
        pytest.skip("uv lock --check timed out (no network?)")


def test_the_committed_lockfile_matches_the_committed_pyproject(tmp_path):
    """A version bump committed without `uv lock` ships a stale lock.

    `update` and the launcher install with `--frozen` and leave it alone, but a
    hand-typed `uv run` rewrites `uv.lock`, and that modified tracked file
    refuses the next update.

    The COMMITTED pair, from git, not the working tree, because `uv run pytest`
    (and CI's first `uv run`) re-locks the working tree before this test can see
    it. Checked offline first, which needs no network when the lock is current;
    only when that cannot decide (a dependency not in this machine's cache) is
    the index asked, and the test is skipped if it cannot be reached.
    """
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    for name in ("pyproject.toml", "uv.lock"):
        shown = subprocess.run(["git", "show", f"HEAD:{name}"], cwd=ROOT,
                               capture_output=True, check=False)
        if shown.returncode:
            pytest.skip(f"git cannot show HEAD:{name}")
        (tmp_path / name).write_bytes(shown.stdout)

    checked = _uv_lock_check(tmp_path, offline=True)
    if checked.returncode and "needs to be updated" not in checked.stderr + checked.stdout:
        checked = _uv_lock_check(tmp_path, offline=False)
        if checked.returncode and "needs to be updated" not in checked.stderr + checked.stdout:
            pytest.skip(f"uv could not check the lock: {checked.stderr.strip()[-300:]}")
    assert checked.returncode == 0, (
        "the committed uv.lock does not match the committed pyproject.toml: run "
        "`uv lock` and commit uv.lock with the change")


def test_the_start_files_keep_their_line_endings_and_the_mac_one_its_mode():
    """cmd.exe misreads a `.bat` with bare LF, bash a `.command` with CR, and a
    `.command` without its executable bit does not open on double-click. Kept by
    `.gitattributes` and the index; a release is `git archive` of both."""
    bat = (ROOT / "Start optjournal.bat").read_bytes()
    command = (ROOT / "Start optjournal.command").read_bytes()
    assert bat.count(b"\r\n") == bat.count(b"\n") > 0, "the .bat lost its CRLF"
    assert b"\r" not in command, "the .command has CR line endings"
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout, so there is no index to read the mode from")
    staged = subprocess.run(["git", "ls-files", "-s", "Start optjournal.command"],
                            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", check=False)
    assert staged.stdout.startswith("100755"), staged.stdout


def test_the_bat_starts_the_launcher_and_exits_on_its_last_line():
    """cmd.exe reads a `.bat` from disk again, at the byte offset it reached, after
    each command, and `apply_staged` replaces this file while the launcher it
    started runs, so a line after the launch would run whatever the new release
    holds at that offset."""
    lines = [line.strip() for line in
             (ROOT / "Start optjournal.bat").read_text(encoding="utf-8").splitlines()
             if line.strip()]
    [launch] = [line for line in lines if "launcher\\app.py" in line]
    assert launch == lines[-1] and launch.endswith("exit /b"), lines[-1]


def test_each_start_file_looks_for_uv_in_every_folder_its_installers_use():
    """A double-clicked Start file's PATH need not hold uv, so each looks in every
    folder uv's installers write to (`envelope.UV_DIRS`) before installing it,
    as the launcher does: a friend with uv only in ~/.cargo/bin otherwise
    reinstalls it on every start, and cannot start offline."""
    bat = (ROOT / "Start optjournal.bat").read_text(encoding="utf-8")
    missing = [folder for folder in envelope.UV_DIRS
               if f'"%USERPROFILE%\\{folder.replace("/", "\\")}\\uv.exe"' not in bat]
    assert missing == [], f"the .bat never looks in {missing}"


@pytest.mark.skipif(os.name == "nt", reason="the .command runs only where bash does")
@pytest.mark.parametrize("folder", envelope.UV_DIRS)
def test_the_mac_start_file_runs_uv_from_each_folder_its_installers_use(tmp_path, folder):
    """The `.command` itself, with uv in one installer folder alone and nothing on
    PATH but what it reads with, so a miss tries an install that cannot run
    here rather than one that reaches the network."""
    tools = tmp_path / "bin"
    tools.mkdir()
    for tool in ("dirname", "cat"):
        (tools / tool).symlink_to(shutil.which(tool))
    ran = tmp_path / "ran"
    uv = tmp_path / "home" / folder / "uv"
    uv.parent.mkdir(parents=True)
    uv.write_text(f'#!/bin/bash\necho "$@" > "{ran}"\n', encoding="utf-8")
    uv.chmod(0o755)
    started = subprocess.run(
        ["/bin/bash", str(ROOT / "Start optjournal.command")], stdin=subprocess.DEVNULL,
        capture_output=True, text=True, encoding="utf-8", timeout=60,
        env={"HOME": str(tmp_path / "home"), "PATH": str(tools)})
    assert ran.exists(), started.stdout + started.stderr
    assert ran.read_text(encoding="utf-8").split()[-1] == "launcher/app.py"


def test_the_launcher_runs_on_the_interpreter_the_app_runs_on():
    """Both Start files read `.python-version` rather than pin a `--python` of
    their own, so moving the app's interpreter never has a first start fetch two,
    and CI tests the interpreter that file names."""
    import re

    for name in ("Start optjournal.command", "Start optjournal.bat"):
        start = (ROOT / name).read_text(encoding="utf-8")
        assert ".python-version" in start and not re.search(r"--python \d", start), name
    pinned = (ROOT / ".python-version").read_text(encoding="utf-8").strip()
    ci = (ROOT / ".github" / "workflows" / "quality.yml").read_text(encoding="utf-8")
    # setup-python takes the version itself or the file that names it.
    named = re.search(r'python-version-file: *"?([^"\s]+)', ci)
    stated = re.search(r'python-version: *"?([\d.]+)', ci)
    assert (named and named[1] == ".python-version") or (stated and stated[1] == pinned), ci


def test_the_launcher_and_the_app_agree_on_the_contract(tmp_path, monkeypatch):
    """The launcher cannot import the package (see its docstring), so it keeps
    every `envelope` value under the same name, held equal here. And it is run:
    what it runs, as this CLI parses it, on the port its variable names, with the
    variable that marks the run supervised, whose restart code starts it again."""
    launcher, _opened = _run_launcher(monkeypatch, tmp_path, _free_port())
    shared = {name: value for name, value in vars(envelope).items() if name.isupper()}
    assert {name: getattr(launcher, name, None) for name in shared} == shared
    exits = [cli.EXIT_RESTART, cli.EXIT_OK]
    ran: list[tuple[list[str], dict[str, str]]] = []

    class Serve:
        """A `serve` that has already exited, with the next code in `exits`."""

        stdout = io.BytesIO()

        def __init__(self, argv, **kwargs):
            ran.append((argv, kwargs["env"]))

        def wait(self):
            return exits.pop(0)

    monkeypatch.setattr(launcher, "subprocess", SimpleNamespace(
        run=lambda argv, **kwargs: ran.append((argv, kwargs["env"])), Popen=Serve,
        PIPE=subprocess.PIPE))
    monkeypatch.setenv("UV", str(_fake_uv_for_launcher(tmp_path, []).parent / _UV))
    monkeypatch.delenv(envelope.SUPERVISED_ENV, raising=False)
    assert launcher.main() == cli.EXIT_OK

    (script, entry), = tomllib.loads(
        (ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["scripts"].items()
    assert entry == "optjournal.cli:main"
    args = [cli.build_parser().parse_args(argv[argv.index(script) + 1:]) for argv, _ in ran]
    assert [a.func for a in args] == [cli.cmd_prepare, cli.cmd_serve] * 2
    assert {a.port for a in args[1::2]} == {launcher.PORT}
    assert all(env.get(envelope.SUPERVISED_ENV) for _, env in ran)
    monkeypatch.delenv(envelope.PORT_ENV)
    assert cli.build_parser().parse_args(["serve"]).port == _launcher().PORT


def test_the_launcher_imports_nothing_from_the_app():
    """On Windows a running process locks what it loaded, and an update replaces
    the app's dependencies, so the launcher must hold none of them."""
    source = (ROOT / "launcher" / "app.py").read_text(encoding="utf-8")
    assert "import optjournal" not in source and "from optjournal" not in source


def test_every_surface_names_the_version_the_code_on_disk_holds(tmp_path, capsys):
    """The version has one reader, pyproject.toml on disk, and every surface asks
    it. The installed metadata lags a swap until uv next installs the project, so
    a `--version` read from it would disagree with the update banner."""
    from optjournal import web

    version = config.current_version()
    with pytest.raises(SystemExit):
        cli.main(["--version"])
    assert capsys.readouterr().out == f"optjournal {version}\n"
    with web.serve_ephemeral(db_path=tmp_path / "journal.db", archive_dir=tmp_path) as base:
        with urllib.request.urlopen(base + envelope.PROBE_PATH, timeout=10) as reply:
            assert reply.headers["Server"].startswith(f"optjournal/{version} ")
        with urllib.request.urlopen(base + "/api/state", timeout=10) as reply:
            assert json.loads(reply.read())["version"] == version


# --- a git clone, fast-forwarded ------------------------------------------------
#
# Against REAL git: a bare "published" repository, the publisher's clone and the
# friend's. The refusals are the point of `fast_forward`, and the subtle ones (no
# upstream, a detached HEAD, a clone ahead of the remote) are states only git
# itself describes faithfully. Each is a few commits in a temp folder.
#
# `uv` is the one stand-in: a script that records what it was asked to run, and
# runs the `optjournal` command it names with this interpreter, so the schema
# step really migrates the journal in a separate process.


def _git(cwd: Path, *argv: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "advice.detachedHead=false", *argv],
        cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8").stdout.strip()


def _publish(repo: Path, text: str) -> None:
    (repo / "README.md").write_text(text, encoding="utf-8")
    _git(repo, "commit", "-qam", text)
    _git(repo, "push", "-q", "origin", "HEAD:main")


def _commit_locally(repo: Path) -> None:
    (repo / "notes.txt").write_text("mine", encoding="utf-8")
    _git(repo, "add", "notes.txt")
    _git(repo, "commit", "-qm", "local")


@pytest.fixture(scope="session")
def _published(tmp_path_factory):
    """The published repository and its two clones, built once."""
    root = tmp_path_factory.mktemp("published")
    remote = root / "remote.git"
    _git(root, "init", "-q", "--bare", str(remote))
    _git(remote, "symbolic-ref", "HEAD", "refs/heads/main")
    pub = root / "pub"
    _git(root, "clone", "-q", str(remote), str(pub))
    (pub / "README.md").write_text("v1", encoding="utf-8")
    _git(pub, "add", "README.md")
    _git(pub, "commit", "-qm", "v1")
    _git(pub, "push", "-q", "origin", "HEAD:main")
    _git(root, "clone", "-q", str(remote), str(root / "friend"))
    return root


@pytest.fixture
def clones(tmp_path, _published):
    """(publisher, friend): two clones of one published repository, in step, in
    `tmp_path` as `remote.git`, `pub` and `friend`, copied from `_published`."""
    for name in ("remote.git", "pub", "friend"):
        shutil.copytree(_published / name, tmp_path / name, symlinks=True)
    pub, friend = tmp_path / "pub", tmp_path / "friend"
    for clone in (pub, friend):
        _git(clone, "remote", "set-url", "origin", str(tmp_path / "remote.git"))
    return pub, friend


@pytest.fixture
def fake_uv(tmp_path, monkeypatch):
    """A `uv` that logs each call, as `[cwd, *argv]`, to the returned file."""
    log = tmp_path / "uv.log"
    (tmp_path / "bin").mkdir()
    script = _stand_in_uv(tmp_path / "bin" / "uv", (
        "import json, os, subprocess, sys\n"
        f"with open({str(log)!r}, 'a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps([os.getcwd(), *sys.argv[1:]]) + '\\n')\n"
        "if sys.argv[1] == 'run':\n"
        "    rest = sys.argv[sys.argv.index('optjournal') + 1:]\n"
        "    sys.exit(subprocess.call([sys.executable, '-m', 'optjournal.cli', *rest]))\n"
    ))
    monkeypatch.setenv("UV", str(script))
    return log


def _uv_calls(log: Path) -> list[list[str]]:
    lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
    return [json.loads(line) for line in lines]


def _fast_forward(root: Path, db: Path, *, check: bool = False
                  ) -> tuple[str, Exception | None]:
    """What `fast_forward` reported, and the stop it raised, if any."""
    said: list[str] = []
    try:
        said.extend(updates.fast_forward(root, Home(db, db.parent / "raw"), check=check))
    except (Refused, updates.UpdateFailed) as exc:
        return "\n".join(said), exc
    return "\n".join(said), None


def test_a_dirty_tree_is_refused_before_anything_is_fetched(clones, tmp_path):
    """Uncommitted edits to tracked files stop the update, and stop it early.

    Before `git fetch`. The remote is made unreachable here, so a refusal that
    came after the fetch would report the network instead.
    """
    pub, friend = clones
    _publish(pub, "v2")
    (friend / "README.md").write_text("my edit", encoding="utf-8")
    (tmp_path / "remote.git").rename(tmp_path / "gone.git")
    _said, stop = _fast_forward(friend, tmp_path / "journal.db")
    assert isinstance(stop, Refused), stop
    assert "uncommitted changes" in str(stop) and "README.md" in str(stop)


def test_an_untracked_file_does_not_block_an_update(clones, tmp_path):
    """Finder's `.DS_Store` is not the reader's work, so it must not block an update.

    Safe to ignore because git itself refuses a pull that would overwrite an
    untracked file, so nothing of the reader's can be lost this way.
    """
    pub, friend = clones
    _publish(pub, "v2")
    (friend / ".DS_Store").write_bytes(b"finder")
    said, stop = _fast_forward(friend, tmp_path / "journal.db", check=True)
    assert stop is None, stop
    assert "1 new commit(s)" in said and "v2" in said


def test_check_reports_what_is_new_without_pulling(clones, tmp_path):
    pub, friend = clones
    before = _git(friend, "rev-parse", "HEAD")
    _publish(pub, "v2")
    said, stop = _fast_forward(friend, tmp_path / "journal.db", check=True)
    assert stop is None and "1 new commit(s)" in said
    assert "Checked only (`optjournal update --check`), so nothing was changed" in said
    assert _git(friend, "rev-parse", "HEAD") == before, "--check pulled"


def test_a_clone_level_with_the_remote_is_up_to_date(clones, tmp_path):
    _pub, friend = clones
    said, stop = _fast_forward(friend, tmp_path / "journal.db")
    assert stop is None and said.startswith("Already up to date (")


@pytest.mark.parametrize("move", [("switch", "-q", "-c", "mine"), ("switch", "-q", "--detach")],
                         ids=["no-upstream", "detached"])
@pytest.mark.parametrize("check", [False, True], ids=["update", "check"])
def test_a_clone_off_its_tracking_branch_is_told_so(clones, tmp_path, move, check):
    """A branch with no upstream, or a detached HEAD, has nothing to pull. It is
    refused in a message of its own, with no commits listed and none of git's
    fatal text."""
    pub, friend = clones
    _publish(pub, "v2")
    _git(friend, *move)
    said, stop = _fast_forward(friend, tmp_path / "journal.db", check=check)
    assert isinstance(stop, Refused), stop
    assert "not on a branch that tracks a remote" in str(stop)
    assert said == "" and "fatal" not in str(stop)


@pytest.mark.parametrize("check", [False, True], ids=["update", "check"])
def test_a_clone_ahead_of_the_remote_is_up_to_date(clones, tmp_path, fake_uv, check):
    """Local commits and nothing new upstream is up to date, not an update, so
    nothing runs and no new commit is reported."""
    _pub, friend = clones
    _commit_locally(friend)
    said, stop = _fast_forward(friend, tmp_path / "journal.db", check=check)
    assert stop is None, stop
    assert "Already up to date" in said and "1 local commit" in said
    assert "Updated to" not in said and "new commit" not in said
    assert _uv_calls(fake_uv) == [], "nothing to install, so nothing may run"


@pytest.mark.parametrize("check", [False, True], ids=["update", "check"])
def test_a_diverged_clone_is_refused_before_anything_runs(clones, tmp_path, fake_uv, check):
    pub, friend = clones
    _publish(pub, "v2")
    _commit_locally(friend)
    before = _git(friend, "rev-parse", "HEAD")
    _said, stop = _fast_forward(friend, tmp_path / "journal.db", check=check)
    assert isinstance(stop, updates.UpdateFailed) and "diverged" in str(stop), stop
    assert _git(friend, "rev-parse", "HEAD") == before
    assert _uv_calls(fake_uv) == []


@contextmanager
def _serve_by_hand(db: Path, port: int):
    """`optjournal serve --port` as a person types it: no launcher, no variable."""
    proc = subprocess.Popen(
        [sys.executable, "-m", "optjournal.cli", "serve", "--port", str(port),
         "--no-scheduler", "--db", str(db), "--archive", str(db.parent / "raw")],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, encoding="utf-8")
    try:
        deadline = time.monotonic() + 30
        while proc.poll() is None and time.monotonic() < deadline:
            with suppress(OSError), socket.create_connection(("127.0.0.1", port), 0.2):
                break
            time.sleep(0.05)
        assert proc.poll() is None, proc.communicate()[1]
        yield
    finally:
        proc.terminate()
        proc.wait(timeout=30)


def test_an_update_leaves_the_migration_to_a_server_still_running(
        clones, tmp_path, fake_uv):
    """The running `serve` is the OLD code and migrates on every request, so it
    would refuse a journal the new code migrated (or, older than 0.3.0, roll it
    back). With optjournal answering on the port its server recorded, the update
    installs the new code and leaves the migration to the restart it asks for. A
    server started by hand records its port too, whatever `$OPTJOURNAL_PORT` says."""
    pub, friend = clones
    _publish(pub, "v2")
    db = tmp_path / "home" / "journal.db"
    connect(db).close()
    with _serve_by_hand(db, _free_port()):
        said, stop = _fast_forward(friend, db)

    assert stop is None, stop
    assert [c[1] for c in _uv_calls(fake_uv)] == ["sync"], "it migrated anyway"
    assert "not migrated: optjournal is running with the old code" in said


def test_an_update_leaves_the_migration_to_a_released_server_still_running(
        clones, tmp_path, monkeypatch, fake_uv):
    """A release up to 0.5.4 records no port. With no record the update asks where
    that release's own update asked, `$OPTJOURNAL_PORT`, else 8765, so it finds a
    server still running from before the update and migrates nothing under it."""
    pub, friend = clones
    _publish(pub, "v2")
    db = tmp_path / "home" / "journal.db"
    connect(db).close()
    with _site({"/": _RELEASED_PAGE}) as port:
        monkeypatch.setenv(envelope.PORT_ENV, str(port))
        said, stop = _fast_forward(friend, db)

    assert stop is None, stop
    assert [c[1] for c in _uv_calls(fake_uv)] == ["sync"], "it migrated anyway"
    assert "not migrated: optjournal is running with the old code" in said


def test_an_update_migrates_with_the_new_code_in_a_fresh_process(clones, tmp_path, fake_uv):
    """The migration is the PULLED code's, so it runs in a new process.

    The process that pulled imported the old `db.py` before the pull, and a
    migration there would stop at the old schema version and skip every new
    migration. No uv call may rewrite the lock. The sync is `--locked`, which
    refuses a stale lock by name, and the migration `--frozen`, so an update
    never writes a new lock that then blocks the next update as a dirty tree.
    """
    pub, friend = clones
    _publish(pub, "v2")
    db = tmp_path / "home" / "journal.db"
    connect(db).close()                            # a journal, not yet migrated

    said, stop = _fast_forward(friend, db)

    assert stop is None, stop
    calls = _uv_calls(fake_uv)
    assert [c[1] for c in calls] == ["sync", "run"], "sync first, then migrate"
    assert all(c[0] == str(friend) for c in calls), "uv ran outside the code folder"
    assert "--locked" in calls[0] and "--frozen" in calls[1], calls
    assert f"Schema at version {SCHEMA_VERSION}." in said
    assert "Updated to" in said
    conn = connect(db)
    try:
        assert conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0] \
            == SCHEMA_VERSION
    finally:
        conn.close()
    assert _git(friend, "status", "--porcelain") == ""


#: What the 0.5.4 updater (`git show 3285a00:src/optjournal/cli.py`) runs to
#: migrate the journal, in a new process with the code it has just pulled, so its
#: `connect`, `migrate` and stamp are this code's.
RELEASED_MIGRATE = (
    "import sys; from pathlib import Path; from optjournal.db import connect, migrate; "
    "c = connect(Path(sys.argv[1])); migrate(c); "
    "print(c.execute('SELECT MAX(version) FROM schema_version').fetchone()[0]); c.close()"
)


def test_the_released_updater_migrates_a_released_journal_with_this_code(tmp_path):
    """A clone on 0.5.4 updating to this code migrates its journal with 0.5.4's own
    string, so `connect` and `migrate` keep the names and the stamp it reads."""
    db = tmp_path / "journal.db"
    shutil.copyfile(Path(__file__).parent / "fixtures" / "journals" / "v0.5.4.db", db)
    run = subprocess.run([sys.executable, "-c", RELEASED_MIGRATE, str(db)],
                         capture_output=True, text=True, encoding="utf-8", check=False)
    assert (run.returncode, run.stdout.strip()) == (0, str(SCHEMA_VERSION)), run.stderr


#: What this release's updater runs in the code it has just pulled, which a later
#: release must still answer: `uv run ... optjournal` and these arguments, with the
#: journal's path after them. Its stdout is read as the schema version. Changing it
#: breaks every install still on this release's updater.
UPDATER_MIGRATE = ["optjournal", "migrate"]
LAUNCHER = ROOT / "launcher" / "app.py"

#: How this release's launcher starts the launcher it has swapped in: `launcher/app.py`
#: under the install on its own interpreter, and the flag it adds once the page is open.
LAUNCHER_RE_EXEC_FLAGS = ([], ["--restarted"])


def test_a_later_release_answers_the_updaters_migrate_call(tmp_path, clones, fake_uv):
    """The updater's call is the recorded one. What this code prints in answer is
    test_cli's `test_migrate_brings_a_released_journal_to_this_code_and_prints_its_version`."""
    pub, friend = clones
    _publish(pub, "v2")
    db = tmp_path / "journal.db"
    shutil.copyfile(Path(__file__).parent / "fixtures" / "journals" / "v0.5.4.db", db)
    _fast_forward(friend, db)
    ran = _uv_calls(fake_uv)[-1]
    assert ran[ran.index("optjournal"):] == [*UPDATER_MIGRATE, str(db)], ran


@pytest.mark.parametrize("flags", LAUNCHER_RE_EXEC_FLAGS, ids=["first start", "after a restart"])
def test_a_later_release_runs_where_the_swapping_launcher_starts_it(tmp_path, flags):
    """The launcher that swapped this code in runs `launcher/app.py` on its own
    interpreter, with the flag that says the page is open. This file runs there,
    starts the app through `uv`, and opens the page only without the flag."""
    log = tmp_path / "uv.log"
    opened = tmp_path / "opened.json"
    _stand_in_uv(tmp_path / "uv", (
        "import json, os, sys\n"
        f"open({str(log)!r}, 'a', encoding='utf-8').write(json.dumps(sys.argv[1:]) + '\\n')\n"
        f"if 'serve' in sys.argv: print({envelope.READY_LINE!r} + 'http://x', flush=True)\n"))
    start = ("import json, runpy, sys, webbrowser\n"
             f"seen = []; webbrowser.open = seen.append; sys.argv = {[str(LAUNCHER), *flags]!r}\n"
             "try: runpy.run_path(sys.argv[0], run_name='__main__')\n"
             f"finally: open({str(opened)!r}, 'w', encoding='utf-8').write(json.dumps(seen))\n")
    done = subprocess.run(
        [sys.executable, "-c", start], capture_output=True, text=True, encoding="utf-8",
        check=False, timeout=60,
        env={**os.environ, "UV": str(tmp_path / _UV), envelope.PORT_ENV: str(_free_port())})
    assert done.returncode == 0, done.stdout + done.stderr
    calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [c[c.index("optjournal") + 1] for c in calls] == ["prepare", "serve"], calls
    assert (len(json.loads(opened.read_text(encoding="utf-8"))) == 1) == (not flags)


def test_a_failed_migration_is_reported_by_the_update(clones, tmp_path, fake_uv):
    """Not left for `serve` to hit later, when nobody is watching the terminal."""
    pub, friend = clones
    _publish(pub, "v2")
    db = tmp_path / "journal.db"
    db.write_bytes(b"this is not a database" * 100)

    said, stop = _fast_forward(friend, db)

    assert isinstance(stop, updates.UpdateFailed), stop
    assert "migrating the journal failed" in str(stop) and "not a database" in str(stop)
    assert "Updated to" not in said


@pytest.mark.parametrize("finder", ["updates", "launcher"])
def test_uv_is_found_through_its_own_variable_then_path_then_its_installers(
        tmp_path, monkeypatch, finder):
    """`uv run` exports `$UV`, and the installers put uv in ~/.local/bin or
    ~/.cargo/bin, which a double-clicked Start file's PATH need not include. The
    launcher and the updater look in the same places, in the same order."""
    find_uv = updates._find_uv if finder == "updates" else _launcher()._find_uv
    git_dir = str(Path(shutil.which("git") or "git").parent)
    if shutil.which("uv", path=git_dir):
        pytest.skip("uv sits beside git here, so PATH cannot exclude it")
    monkeypatch.setenv("PATH", git_dir)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setenv(envelope.UV_ENV, str(tmp_path / "no-such-uv"))
    assert find_uv() is None

    name = "uv.exe" if sys.platform == "win32" else "uv"
    for folder in reversed(envelope.UV_DIRS):
        installed = tmp_path / folder / name
        installed.parent.mkdir(parents=True)
        installed.write_text("", encoding="utf-8")
        assert find_uv() == str(installed)

    exported = tmp_path / "exported-uv"
    exported.write_text("", encoding="utf-8")
    monkeypatch.setenv(envelope.UV_ENV, str(exported))
    assert find_uv() == str(exported)


def test_an_update_without_uv_refuses_before_it_pulls(clones, tmp_path, monkeypatch):
    """Without uv the update refuses before it pulls, so it never leaves new code
    on old dependencies."""
    pub, friend = clones
    _publish(pub, "v2")
    before = _git(friend, "rev-parse", "HEAD")
    monkeypatch.setattr(updates, "_find_uv", lambda: None)
    _said, stop = _fast_forward(friend, tmp_path / "journal.db")
    assert isinstance(stop, Refused) and "uv" in str(stop), stop
    assert _git(friend, "rev-parse", "HEAD") == before, "pulled without a uv to finish"
    missing = [where for where in ("$UV", "PATH", "~/.local/bin", "~/.cargo/bin")
               if where not in str(stop)]
    assert missing == [], f"the refusal does not name where uv was looked for: {missing}"


def test_the_update_knows_optjournal_from_anything_else_on_the_port_it_recorded(tmp_path):
    """The twin of the launcher's probe, against the same three: the real server,
    another program on its port, and a home whose server never recorded one,
    with nothing where a released server listens."""
    from optjournal import web

    with web.serve_ephemeral(db_path=tmp_path / "journal.db", archive_dir=tmp_path / "raw") as base:
        updates.note_serving(Home.at(tmp_path), int(base.rsplit(":", 1)[1]))
        assert updates._serving_here(Home.at(tmp_path))
    with _other_program() as port:
        updates.note_serving(Home.at(tmp_path), port)
        assert not updates._serving_here(Home.at(tmp_path))
    assert not updates._serving_here(Home.at(tmp_path / "elsewhere"))


def test_the_update_probe_is_bounded_by_a_program_that_streams(tmp_path):
    """`fast_forward` asks the port whether optjournal is running. A program
    streaming there would hold that read for as long as it streams, because a
    socket timeout bounds each read rather than the probe, as in the launcher's
    twin. The probe has one deadline of its own, so asking for the page as well
    takes no longer."""
    class Stream(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            with suppress(OSError):
                for _ in range(50):
                    self.wfile.write(b".")
                    self.wfile.flush()
                    time.sleep(0.1)

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stream)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        updates.note_serving(Home.at(tmp_path), int(server.server_address[1]))
        started = time.monotonic()
        answered = updates._serving_here(Home.at(tmp_path), timeout_s=1.0)
        elapsed = time.monotonic() - started
    finally:
        server.shutdown()
        server.server_close()
    assert answered is False
    assert elapsed < 1.5, f"the probe read for {elapsed:.1f}s, past its one deadline"


@pytest.mark.parametrize(("state", "exit_code", "says"), [
    ("no-remote", cli.EXIT_CONFIG, "No git remote"),
    ("diverged", cli.EXIT_ERROR, "diverged"),
    ("current", cli.EXIT_OK, "Already up to date"),
])
def test_optjournal_update_exits_by_what_stopped_it(
        clones, tmp_path, monkeypatch, capsys, state, exit_code, says):
    """A clone only the reader can put right is a config exit, an update that could
    not go ahead an error, and either says why in one message, never a traceback."""
    pub, friend = clones
    if state == "no-remote":
        _git(friend, "remote", "remove", "origin")
    elif state == "diverged":
        _publish(pub, "v2")
        _commit_locally(friend)
    monkeypatch.setattr(cli, "ROOT", friend)
    code = cli.main(["update", "--db", str(tmp_path / "journal.db")])
    out = capsys.readouterr()
    assert code == exit_code, out
    assert says in out.out + out.err and "Traceback" not in out.err


