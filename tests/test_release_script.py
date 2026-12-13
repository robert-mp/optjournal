"""`scripts/release`, run for real against a local origin.

Nothing touches the network. Origin is a bare repository, and `gh` and `uv` are
stand-ins first on PATH that log each call and answer what the script asks.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import ROOT

pytestmark = pytest.mark.skipif(sys.platform == "win32",
                                reason="a bash script for the maintainer's Mac and Linux")

SCRIPT = ROOT / "scripts" / "release"
RUN_URL = "https://github.com/o/r/actions/runs/4242"

_FAKE = r'''
import json, os, re, sys
from pathlib import Path

home = Path(__file__).resolve().parent.parent
argv = [Path(sys.argv[0]).name, *sys.argv[1:]]
with open(home / "calls.jsonl", "a", encoding="utf-8") as log:
    log.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "pid": os.getpid()}) + "\n")

match argv[:3]:
    case ["gh", "auth", "status"]:
        sys.exit((home / "logged-out").exists())
    case ["gh", "run", "list"]:
        print(4242)
    case ["gh", "run", "watch"]:
        if (home / "ci").read_text(encoding="utf-8") == "queued":
            import time
            time.sleep(60)
        sys.exit(int((home / "ci").read_text(encoding="utf-8")))
    case ["gh", "run", "view"]:
        print("https://github.com/o/r/actions/runs/4242")
    case ["gh", "release", "create"]:
        Path(argv[argv.index("--notes-file") + 1]).read_text(encoding="utf-8")
        print("https://github.com/o/r/releases/tag/" + argv[3])
    case ["uv", "run", *_]:
        os.execv(sys.executable, [sys.executable, *argv[argv.index("python") + 1:]])
    case ["uv", "lock"]:
        if (home / "lock-fails").exists():
            sys.exit("lock failed")
        project = Path("pyproject.toml").read_text(encoding="utf-8")
        version = re.search(r'^version = "(.*)"', project, re.M)[1]
        lock = Path("uv.lock")
        lock.write_text(re.sub(r'(name = "optjournal"\nversion = ")[^"]*',
                               rf"\g<1>{version}", lock.read_text(encoding="utf-8")),
                       encoding="utf-8")
    case _:
        sys.exit(f"unexpected call: {argv}")
'''

_PYPROJECT = '[project]\nname = "optjournal"\nversion = "0.1.0"\n'
_PAGE = "src/optjournal/static/app.js"
_LOCK = ('version = 1\nrequires-python = ">=3.12"\n\n[[package]]\nname = "optjournal"\n'
         'version = "0.1.0"\nsource = { editable = "." }\n')


class Repo:
    """A clone of a bare origin at 0.1.0, with the stand-ins on PATH."""

    def __init__(self, root: Path, template: Path | None = None) -> None:
        """Built in `root`, or copied there from a `template` Repo's root."""
        self.root = root
        self.origin = root / "origin.git"
        self.clone = root / "clone"
        self.notes = root / "notes.md"
        # A copy inside the clone, because the script finds its repository from its
        # own location. Run in place, it would release the real repository.
        self.script = self.clone / "scripts" / "release"
        bin_dir = root / "bin"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
        }
        if template is not None:
            shutil.copytree(template, root, symlinks=True, dirs_exist_ok=True)
            self.git("remote", "set-url", "origin", str(self.origin))
            return
        bin_dir.mkdir()
        for name in ("gh", "uv"):
            fake = bin_dir / name
            fake.write_text(f"#!{sys.executable}\n{_FAKE}", encoding="utf-8")
            fake.chmod(0o755)
        self.ci(0)
        self.notes.write_text("What changed\n", encoding="utf-8")
        self.git("init", "-q", "--bare", "-b", "main", str(self.origin), cwd=root)
        self.git("clone", "-q", str(self.origin), str(self.clone), cwd=root)
        (self.clone / "pyproject.toml").write_text(_PYPROJECT, encoding="utf-8")
        (self.clone / "uv.lock").write_text(_LOCK, encoding="utf-8")
        (self.clone / _PAGE).parent.mkdir(parents=True)
        (self.clone / _PAGE).write_text("const PAGE_VERSION='0.1.0';\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "init")
        self.git("push", "-q", "-u", "origin", "main")
        self.script.parent.mkdir()
        shutil.copy2(SCRIPT, self.script)

    def git(self, *argv: str, cwd: Path | None = None) -> str:
        return subprocess.run(["git", *argv], cwd=cwd or self.clone, env=self.env, check=True,
                              capture_output=True, text=True, encoding="utf-8").stdout.strip()

    def release(self, *argv: str, cwd: Path | None = None, script: Path | None = None,
                timeout: float = 60) -> subprocess.CompletedProcess[str]:
        """Run the script to its end in a session of its own. Whatever it started
        must have ended with it, and is stopped however the call ends, a timeout or
        a failed check included."""
        with subprocess.Popen([str(script or self.script), *argv], cwd=cwd or self.clone,
                              env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, encoding="utf-8", start_new_session=True) as run:
            try:
                out, err = run.communicate(timeout=timeout)
                assert _ended(run.pid), "the release left a process it started running"
            finally:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(run.pid, signal.SIGKILL)
                run.wait()
                _ended(run.pid)
        return subprocess.CompletedProcess(run.args, run.returncode, out, err)

    def ci(self, exit_code: int | str) -> None:
        (self.root / "ci").write_text(str(exit_code), encoding="utf-8")

    def calls(self) -> list[dict]:
        log = self.root / "calls.jsonl"
        lines = log.read_text(encoding="utf-8").splitlines() if log.exists() else []
        return [json.loads(line) for line in lines]

    def published(self) -> list[list[str]]:
        return [c["argv"] for c in self.calls() if c["argv"][:3] == ["gh", "release", "create"]]

    def locked(self) -> list[dict]:
        return [c for c in self.calls() if c["argv"][:2] == ["uv", "lock"]]

    def origin_main(self) -> str:
        return self.git("rev-parse", "main", cwd=self.origin)

    def state(self) -> tuple[str, ...]:
        return (self.git("for-each-ref", cwd=self.origin),
                self.git("for-each-ref", "refs/heads", "refs/tags"),
                self.git("branch", "--show-current"), self.git("status", "--porcelain"),
                self.git("diff"))


def _ended(group: int) -> bool:
    """Wait a few seconds, what a process told to stop is given, for every process
    of `group` to end, and say whether they did. macOS answers EPERM for a group
    left with only zombies, which run nothing."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.killpg(group, 0)
        except (ProcessLookupError, PermissionError):
            return True
        time.sleep(0.05)
    return False


@pytest.fixture(scope="session")
def _template(tmp_path_factory):
    return Repo(tmp_path_factory.mktemp("release")).root


@pytest.fixture
def repo(tmp_path, _template):
    """A fresh Repo, copied from one built once: every case starts from the same
    clone, and builds none of its own."""
    return Repo(tmp_path, template=_template)


def _flag(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


def test_a_release_merges_the_branch_bumps_and_publishes_the_commit_ci_passed(repo):
    repo.git("switch", "-qc", "feat/x")
    (repo.clone / "feature.txt").write_text("new", encoding="utf-8")
    repo.git("add", "feature.txt")
    repo.git("commit", "-qm", "feat: x")
    repo.git("switch", "-q", "main")
    (repo.clone / "journal.db-wal").write_text("untracked files are allowed", encoding="utf-8")

    done = repo.release("0.2.0", str(repo.notes), "feat/x")

    assert done.returncode == 0, done.stderr
    sha = repo.origin_main()
    assert repo.git("log", "-2", "--format=%s", sha, cwd=repo.origin).splitlines() == [
        "chore(release): 0.2.0", "feat: x"]
    for name in ("pyproject.toml", "uv.lock"):
        assert 'version = "0.2.0"' in repo.git("show", f"{sha}:{name}", cwd=repo.origin), name
    assert repo.git("show", f"{sha}:{_PAGE}", cwd=repo.origin) == "const PAGE_VERSION='0.2.0';"
    assert repo.git("show", "--name-only", "--format=", sha, cwd=repo.origin).splitlines() == [
        "pyproject.toml", _PAGE, "uv.lock"]
    [listed] = [c["argv"] for c in repo.calls() if c["argv"][:3] == ["gh", "run", "list"]]
    assert [_flag(listed, f) for f in ("--commit", "--branch")] == [sha, "main"]
    assert (ROOT / ".github" / "workflows" / _flag(listed, "--workflow")).is_file(), (
        "the script waits for a workflow this repository does not have")
    assert repo.published() == [["gh", "release", "create", "v0.2.0", "--target", sha,
                                  "--title", "0.2.0", "--notes-file", str(repo.notes)]]
    assert "https://github.com/o/r/releases/tag/v0.2.0" in done.stdout


def test_a_red_ci_publishes_nothing_and_the_same_command_then_resumes(repo):
    repo.ci(1)
    failed = repo.release("0.2.0", str(repo.notes))

    assert failed.returncode != 0
    assert repo.published() == []
    assert RUN_URL in failed.stderr
    assert "gh run rerun 4242 --failed" in failed.stderr
    assert f"{repo.script} 0.2.0 {repo.notes}" in failed.stderr
    bumped = repo.origin_main()

    still_red = repo.release("0.2.0", str(repo.notes))
    assert still_red.returncode != 0 and repo.published() == [], "a resume skipped the CI gate"

    repo.ci(0)
    resumed = repo.release("0.2.0", str(repo.notes))

    assert resumed.returncode == 0, resumed.stderr
    assert repo.origin_main() == bumped, "the resume pushed a new commit"
    assert len(repo.locked()) == 1, "the resume bumped again"
    assert [_flag(argv, "--target") for argv in repo.published()] == [bumped]


def test_a_ci_run_that_never_finishes_publishes_nothing_once_the_wait_runs_out(repo):
    """A run queued behind no runner never ends, so the wait has a bound and says
    to run the same command again."""
    repo.ci("queued")
    repo.env["RELEASE_CI_WAIT_S"] = "1"

    waited = repo.release("0.2.0", str(repo.notes))

    assert waited.returncode != 0
    assert "did not finish within 1s" in waited.stderr
    assert repo.published() == []


@pytest.mark.parametrize("stop", [signal.SIGINT, signal.SIGTERM])
def test_stopping_the_release_while_it_waits_leaves_no_job_behind(repo, stop):
    """A background job of a non-interactive script ignores Ctrl-C, so the CI watch
    and its timer would outlive the release."""
    repo.ci("queued")
    repo.env["RELEASE_CI_WAIT_S"] = "3571"
    # A pytest started as a background job ignores SIGINT, and a shell started with
    # a signal ignored cannot trap it, so the script starts with SIGINT as a
    # terminal's Ctrl-C finds it.
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        release = subprocess.Popen([str(repo.script), "0.2.0", str(repo.notes)],
                                   cwd=repo.clone, env=repo.env, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
    finally:
        signal.signal(signal.SIGINT, previous)
    try:
        deadline = time.monotonic() + 30
        while not any(c["argv"][:3] == ["gh", "run", "watch"] for c in repo.calls()):
            assert time.monotonic() < deadline, "the release never reached the CI watch"
            time.sleep(0.05)
        [watch] = [c for c in repo.calls() if c["argv"][:3] == ["gh", "run", "watch"]]
        release.send_signal(stop)
        release.wait(timeout=30)
        time.sleep(0.5)

        with pytest.raises(ProcessLookupError):
            os.kill(watch["pid"], 0)
        timers = subprocess.run(["pgrep", "-f", "sleep 3571"], capture_output=True, text=True,
                                encoding="utf-8")
        assert timers.stdout.strip() == "", "the wait timer was left running"
    finally:
        release.kill()
        release.wait()
        subprocess.run(["pkill", "-f", "sleep 3571"], check=False)


def test_after_a_real_failure_the_same_command_publishes_the_fix_on_main(repo):
    repo.ci(1)
    repo.release("0.2.0", str(repo.notes))
    (repo.clone / "fix.txt").write_text("fixed", encoding="utf-8")
    repo.git("add", "fix.txt")
    repo.git("commit", "-qm", "fix: what CI caught")

    repo.ci(0)
    done = repo.release("0.2.0", str(repo.notes))

    assert done.returncode == 0, done.stderr
    fixed = repo.origin_main()
    assert repo.git("log", "-2", "--format=%s", fixed, cwd=repo.origin).splitlines() == [
        "fix: what CI caught", "chore(release): 0.2.0"]
    assert [_flag(argv, "--target") for argv in repo.published()] == [fixed]


def _origin_moves_on(repo: Repo, version: str) -> None:
    """Another clone pushes, so the clone's main is behind origin's."""
    other = repo.root / "elsewhere"
    repo.git("clone", "-q", str(repo.origin), str(other), cwd=repo.root)
    (other / "pyproject.toml").write_text(_PYPROJECT.replace("0.1.0", version), encoding="utf-8")
    (other / "elsewhere.txt").write_text("pushed from another clone", encoding="utf-8")
    repo.git("add", ".", cwd=other)
    repo.git("commit", "-qm", f"elsewhere at {version}", cwd=other)
    repo.git("push", "-q", "origin", "main", cwd=other)


def test_behind_an_origin_already_at_the_version_it_catches_up_and_resumes(repo):
    _origin_moves_on(repo, "0.2.0")

    done = repo.release("0.2.0", str(repo.notes))

    assert done.returncode == 0, done.stderr
    assert repo.git("rev-parse", "HEAD") == repo.origin_main()
    assert repo.locked() == [], "origin already said 0.2.0, yet it bumped"
    assert [_flag(argv, "--target") for argv in repo.published()] == [repo.origin_main()]


def _dirty(repo: Repo) -> None:
    (repo.clone / "pyproject.toml").write_text(_PYPROJECT + "# edited\n", encoding="utf-8")


def _tagged(repo: Repo) -> None:
    repo.git("tag", "v0.2.0")
    repo.git("push", "-q", "origin", "v0.2.0")


@pytest.mark.parametrize(("argv", "setup", "says"), [
    pytest.param(["0.2.0"], _dirty, "uncommitted", id="dirty tree"),
    pytest.param(["0.2.0"], lambda repo: repo.git("switch", "-qc", "other"), "on other",
                 id="wrong branch"),
    pytest.param(["0.2.0"], lambda repo: repo.notes.write_text("", encoding="utf-8"), "notes",
                 id="empty notes"),
    pytest.param(["0.2.0"], _tagged, "already tagged", id="existing tag"),
    pytest.param(["0.2.0"], lambda repo: (repo.root / "logged-out").touch(), "gh auth login",
                 id="gh logged out"),
    pytest.param(["0.0.9"], lambda repo: None, "not newer", id="older version"),
    pytest.param(["0.9.0"], lambda repo: _origin_moves_on(repo, "0.10.0"), "not newer",
                 id="older than origin's main"),
    pytest.param(["0.2"], lambda repo: None, "1.2.3", id="not X.Y.Z"),
    pytest.param(["0.2.0", "feat/typo"], lambda repo: _origin_moves_on(repo, "0.1.0"),
                 "no branch feat/typo", id="missing branch, main behind origin"),
])
def test_a_refusal_is_one_line_and_changes_nothing(repo, argv, setup, says):
    setup(repo)
    before = repo.state()

    refused = repo.release(argv[0], str(repo.notes), *argv[1:])

    assert refused.returncode != 0
    assert len(refused.stderr.strip().splitlines()) == 1, refused.stderr
    assert says in refused.stderr
    assert repo.state() == before
    assert repo.locked() == [] and repo.published() == []


def test_run_from_a_worktree_it_releases_from_the_main_checkout(repo):
    worktree = repo.root / "trees" / "wt"
    repo.git("worktree", "add", "-q", "-b", "elsewhere", str(worktree))
    untouched = repo.git("rev-parse", "HEAD", cwd=worktree)
    script = worktree / "scripts" / "release"
    script.parent.mkdir()
    shutil.copy2(SCRIPT, script)

    done = repo.release("0.2.0", "../../notes.md", cwd=worktree, script=script)

    assert done.returncode == 0, done.stderr
    assert repo.git("rev-parse", "HEAD") == repo.origin_main()
    assert repo.git("rev-parse", "HEAD", cwd=worktree) == untouched
    assert [Path(c["cwd"]).resolve() for c in repo.locked()] == [repo.clone.resolve()]
    [published] = repo.published()
    assert Path(published[-1]).resolve() == repo.notes.resolve()


def test_run_from_outside_the_repository_it_still_releases(repo):
    done = repo.release("0.2.0", str(repo.notes), cwd=repo.root)

    assert done.returncode == 0, done.stderr
    assert repo.git("rev-parse", "HEAD") == repo.origin_main()
    assert len(repo.published()) == 1


def _page_gone(repo: Repo) -> None:
    repo.git("rm", "-q", _PAGE)
    repo.git("commit", "-qm", "the page moved")


def _page_without_its_version(repo: Repo) -> None:
    (repo.clone / _PAGE).write_text("const OTHER=1;\n", encoding="utf-8")
    repo.git("commit", "-qam", "the page lost its version line")


def _lock_fails(repo: Repo) -> None:
    (repo.root / "lock-fails").touch()


@pytest.mark.parametrize("setup", [_page_gone, _page_without_its_version, _lock_fails])
def test_a_failed_bump_leaves_both_files_as_they_were_and_nothing_committed(repo, setup):
    setup(repo)
    before = repo.state()
    head, pushed = repo.git("rev-parse", "HEAD"), repo.origin_main()

    failed = repo.release("0.2.0", str(repo.notes))

    assert failed.returncode != 0
    assert repo.state() == before
    assert repo.git("rev-parse", "HEAD") == head and repo.origin_main() == pushed
    assert (repo.clone / "pyproject.toml").read_text(encoding="utf-8") == _PYPROJECT
    assert list(repo.clone.rglob("*.bak")) == []
    assert repo.published() == []
