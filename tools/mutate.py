"""Mutation testing: inject one defect at a time, and see which tests notice.

Coverage says a line ran; this says a wrong line was caught, and by which tests.
A defect no test catches is a rule the suite does not hold: add a test, fix the
code, or, when the change cannot be observed, name the mutant equivalent and
drop it. A defect many tests catch is a shared rule or a shared chokepoint,
which only the names of the tests that failed tell apart, so `--count` lists
them for the low counts and the JSON always does.

The defects are `MUTANTS` in `tests/mutants.py`. Each is measured in a clone of
this checkout, and a number is reported only once the clone's pytest is shown to
import the clone's own source. Three traps make that proof necessary, and each
reads as "caught by nothing" when it springs:

1. `uv run pytest` inside a clone resolves to the ORIGINAL project, so the
   clone's mutated file is never imported.
2. `cp -R` copies `.venv`, whose editable-install `.pth` names the original
   repo's `src`, so even the clone's own interpreter imports the original.
3. On macOS `/tmp` is a symlink to `/private/tmp`, so a guard comparing the
   paths as strings rejects correct clones.

Run a survey as `uv run python tools/mutate.py`; `--help` lists its options.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import itertools
import json
import os
import queue
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from optjournal.config import DATA_NAMES

assert sys.platform != "win32", "tools/mutate.py runs on macOS and Linux only"

#: The checkout this file sits in, which the clones copy.
ROOT = Path(__file__).resolve().parents[1]

#: The variable naming the mutant a clone's suite runs under, so the test that
#: places every mutant in the code does not count the one applied as gone.
MUTANT_ENV = "OPTJOURNAL_MUTANT"

#: The folder in the surveyed checkout holding its map and verdicts. It ignores
#: itself, as pytest's and ruff's caches do, and no clone carries it.
CACHE = ".mutate-cache"

#: Bumped when what a kept verdict means changes, so an older one is measured again.
_CACHE_FORMAT = 4


@dataclass(frozen=True, slots=True)
class Mutant:
    """One defect: where it goes, the code it replaces, and what it breaks.

    `find` and `replace` are source a reader can judge as a bug. `find` is
    matched as a syntax tree inside the function or class `scope` names, so a
    reformatted or moved line still matches, and only a rewrite of the rule
    itself leaves the mutant with nothing to replace.
    """

    key: str
    #: The file under `src/optjournal`.
    module: str
    #: The dotted name of the function or class holding `find`, or "" for the
    #: module's top level.
    scope: str
    find: str
    replace: str
    #: What a maintainer should conclude if nothing catches this.
    breaks: str


def _shape(node: ast.AST) -> str:
    return ast.dump(node, annotate_fields=False)


def _pattern(find: str) -> ast.AST:
    """`find` as one expression, or else as one statement."""
    with contextlib.suppress(SyntaxError):
        return ast.parse(find.strip(), mode="eval").body
    [statement] = ast.parse(find.strip()).body
    return statement


def _located(mutant: Mutant, text: str) -> tuple[ast.expr | ast.stmt, bool]:
    """The one node of `text`, a module's source, that `mutant` replaces, and
    whether it runs only when the function holding it is called, rather than when
    the module is imported; ValueError when the module does not hold `find`
    exactly once within `scope`."""
    tree = ast.parse(text)
    scope: ast.AST = tree
    for name in filter(None, mutant.scope.split(".")):
        found = [n for n in ast.iter_child_nodes(scope) if getattr(n, "name", None) == name
                 and isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)]
        if len(found) != 1:
            raise ValueError(f"{mutant.module} holds no single {mutant.scope}")
        scope = found[0]
    want = _shape(_pattern(mutant.find))
    hits = [n for n in ast.walk(scope) if isinstance(n, ast.expr | ast.stmt)
            and _shape(n) == want]
    if len(hits) != 1:
        raise ValueError(f"{mutant.find!r} is in {mutant.scope or mutant.module} "
                         f"{len(hits)} times, not once")
    [hit] = hits
    # Only a body waits for the call: a default, a decorator or an annotation runs
    # with its `def`.
    bodies = [part for node in ast.walk(tree)
              if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda)
              for part in (node.body if isinstance(node.body, list) else [node.body])]
    return hit, any(hit in ast.walk(part) for part in bodies)


def mutated(mutant: Mutant, text: str) -> str:
    """`text`, a module's source, with `mutant` applied; ValueError when the
    module does not hold `find` exactly once within `scope`, or the result
    does not parse."""
    hit, _ = _located(mutant, text)
    lines = text.split("\n")

    def offset(line: int, column: int) -> int:
        """A node's position, whose column counts UTF-8 bytes, as a str index."""
        return (sum(len(before) + 1 for before in lines[:line - 1])
                + len(lines[line - 1].encode()[:column].decode()))

    start = offset(hit.lineno, hit.col_offset)
    end = offset(hit.end_lineno or hit.lineno, hit.end_col_offset or hit.col_offset)
    replace = mutant.replace.strip().replace("\n", "\n" + " " * hit.col_offset)
    out = text[:start] + replace + text[end:]
    try:
        ast.parse(out)
    except SyntaxError as error:
        raise ValueError(f"the replacement does not parse: {error}") from None
    return out


@dataclass(frozen=True, slots=True)
class MutationOutcome:
    """What one mutant did to the suite."""

    mutant: Mutant
    #: "measured", or why no number could be trusted.
    status: str
    #: The tests that failed or errored under the mutant.
    tests: tuple[str, ...] = ()
    detail: str = ""
    #: Whether `tests` is every test that catches it, rather than the first one a
    #: run that stops at the first failure met.
    counted: bool = True
    #: What measured it: "last catchers", "selection", "full suite", or "cache" for
    #: a verdict read back.
    how: str = ""

    @property
    def uncaught(self) -> bool:
        """A defect the suite was measured against and no test noticed."""
        return self.status == "measured" and not self.tests

    def payload(self) -> dict[str, Any]:
        return {"defect": self.mutant.key, "module": self.mutant.module,
                "scope": self.mutant.scope,
                "breaks": self.mutant.breaks, "status": self.status,
                "uncaught": self.uncaught, "failed": len(self.tests),
                "counted": self.counted, "how": self.how,
                "tests": list(self.tests), "detail": self.detail}


@dataclass(frozen=True, slots=True)
class Survey:
    """Every outcome, and where the clones were left if they could not be removed."""

    outcomes: list[MutationOutcome]
    left: str | None = None
    #: The tests that failed on the clean tree in this survey's runs of it (the map,
    #: and the clean side of each check) and in earlier surveys of the same tree.
    red: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SuiteRun:
    """One pytest run in a clone."""

    #: The tests its junit report names as failed or errored, or None when it
    #: measured nothing: it wrote no report, was killed, or stopped short and
    #: named no failure.
    failed: tuple[str, ...] | None
    #: Killed at its bound rather than finished.
    timed_out: bool
    seconds: float
    #: What it printed, for a reader.
    output: str


@dataclass(frozen=True, slots=True)
class SuiteMap:
    """What the clean suite ran, under coverage, on one tree, each test by its node id."""

    #: The digest of each file it ran on (`_hashes`), so a line of a module changed
    #: since is not taken for the line mapped.
    files: dict[str, str]
    #: Every test, in the suite's order, with its own seconds in that run.
    tests: dict[str, float]
    #: Per module of the package, the tests executing each of its lines.
    lines: dict[str, dict[int, frozenset[str]]]
    #: Per module, the tests that opened it: those reading its source as text.
    opened: dict[str, frozenset[str]]

    def payload(self) -> dict[str, Any]:
        """As JSON, each test by its place in `tests`."""
        index = {test: n for n, test in enumerate(self.tests)}
        return {"files": self.files, "tests": list(self.tests.items()),
                "lines": {module: {str(line): sorted(index[t] for t in tests)
                                   for line, tests in by_line.items()}
                          for module, by_line in self.lines.items()},
                "opened": {module: sorted(index[t] for t in tests)
                           for module, tests in self.opened.items()}}

    @classmethod
    def of(cls, payload: dict[str, Any]) -> SuiteMap:
        names = [test for test, _ in payload["tests"]]
        return cls(payload["files"], dict(payload["tests"]),
                   {module: {int(line): frozenset(names[n] for n in tests)
                             for line, tests in by_line.items()}
                    for module, by_line in payload["lines"].items()},
                   {module: frozenset(names[n] for n in tests)
                    for module, tests in payload["opened"].items()})


_PTH = "_editable_impl_optjournal.pth"

#: Seconds the canary and each piece of the map may take: well past what the whole
#: suite takes under coverage on a loaded machine, so one slower than this has hung.
_BASELINE_TIMEOUT_S = 1800

#: A run may take this many times its tests' seconds in the map, past `_FLOOR_S`,
#: so the bound follows the tests: room for a slow run, since reporting "hung"
#: would be worse than waiting, and short enough that a test a defect makes block
#: costs minutes. A run of some tests that overruns it gives way to the next
#: guess; the whole suite's is "hung".
_HEADROOM = 3

#: Seconds any run may take before its tests' own count, for pytest's start: a
#: second when the machine is idle, many when other suites load it, and a bound
#: it overran would cost a run of the whole suite.
_FLOOR_S = 60

#: How a piece of the map starts pytest with `mutate_map.Contexts`, loaded by path
#: from beside this file, so the `tools` the clone's suite imports stay its own.
_MAP_BOOT = ("import runpy, sys; contexts = runpy.run_path(sys.argv[1])['Contexts']; "
             "import pytest; "
             "sys.exit(pytest.main(sys.argv[4:], plugins=[contexts(*sys.argv[2:4])]))")

#: The suites running now. Ctrl-C reaches only the main thread, while the suites
#: belong to the pool's workers and sit in sessions of their own, beyond the
#: terminal's signal, so an interrupted survey kills each one from here.
_running: set[subprocess.Popen[str]] = set()
_running_lock = threading.Lock()
#: Set while an interrupted survey winds down, so no worker starts another suite.
_stopping = threading.Event()

#: Per clone, when the check after its last run ended: a change there since then is
#: no run's of this survey, but a process's that outlived its run.
_checked: dict[Path, int] = {}

#: What the suites never see: each would have them import another tree, or run
#: other tests than the tree and the survey name.
_DROPPED = ("PYTHONPATH", "VIRTUAL_ENV", "PYTEST_CURRENT_TEST", "PYTEST_ADDOPTS",
            "PYTEST_PLUGINS")


def _inherited() -> dict[str, str]:
    """The environment the suites inherit from the survey's: all of it but `_DROPPED`
    and coverage's own."""
    return {name: value for name, value in os.environ.items()
            if name not in _DROPPED and not name.startswith("COVERAGE_")}


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    """Kill what is left of a suite's process group, any server it started included.

    The group's id is the suite's pid, and stays the group's while a member lives,
    even once pytest itself is reaped. macOS answers EPERM for a group left with
    only a zombie."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)


def _pytest(source: Path, clone: Path, *args: str, timeout_s: float,
            mutant: Mutant | None = None, boot: Sequence[str] = ("-m", "pytest"),
            env: dict[str, str] | None = None) -> SuiteRun:
    """Run the CLONE's pytest, under `mutant` or on the clean tree, with the parent
    environment stripped, and leave the clone as `_prepare` made it from `source`.

    `env -u PYTHONPATH -u VIRTUAL_ENV` and the clone's own interpreter, never
    `uv run` (trap 1), and none of `_DROPPED`, so what runs is what the tree and
    this call name. What counts is read from its junit report; its text output is
    only for a reader.

    Bounded, and killed as a process GROUP once it ends or runs past the bound: a
    defect can make a test block rather than fail, and a server a test started
    can outlive pytest and keep writing.

    A clone serves run after run, so a run that changed anything in it, as a test
    that writes to its working directory does, leaves it made again, and the next
    run starts on a clone as fresh as the first. The check looks back to the end
    of the one before, so what a child in a process group of its own, beyond the
    group kill, writes after its run is seen too, by the next run's check at the latest;
    that run is kept, though it may have begun on what the child wrote.
    """
    environ = _inherited()
    # A clone measures one mutant after another, and a module's bytecode cached
    # under one of them must never be the code the next one runs.
    environ["PYTHONDONTWRITEBYTECODE"] = "1"
    environ[MUTANT_ENV] = mutant.key if mutant else ""
    environ |= env or {}
    report = clone.parent / f"{clone.name}.xml"
    report.unlink(missing_ok=True)
    since = _checked.get(clone) or time.time_ns()
    with _applied(mutant, clone):
        with _running_lock:
            if _stopping.is_set():
                raise KeyboardInterrupt
            proc = subprocess.Popen(
                [str(clone / ".venv" / "bin" / "python"), *boot, "-q", "--tb=no",
                 "--color=no", "-p", "no:cacheprovider", f"--junitxml={report}", *args],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                cwd=str(clone), env=environ,
                # A session of its own, so the group kill reaches its servers.
                start_new_session=True,
            )
            _running.add(proc)
        started = time.monotonic()
        try:
            out, err = proc.communicate(timeout=timeout_s)
            timed_out = False
        except subprocess.TimeoutExpired:
            timed_out = True
        _kill_process_tree(proc)
        if timed_out:
            out, err = proc.communicate()
    # Not on the way out of an interrupt: `run_all` still has to kill this one.
    with _running_lock:
        _running.discard(proc)
    if _changed(clone, since, None if mutant is None else _module(clone, mutant)):
        _remade(source, clone)
    _checked[clone] = time.time_ns()
    failed = None if timed_out else _failed(report)
    # Past 1, pytest stopped short (interrupted, an internal or a usage error, or
    # nothing collected), so a report naming no failure does not say none would fail.
    if proc.returncode not in (0, 1) and not failed:
        failed = None
    return SuiteRun(failed=failed, timed_out=timed_out,
                    seconds=time.monotonic() - started, output=(out or "") + (err or ""))


def _failed(report: Path) -> tuple[str, ...] | None:
    """The tests a junit report names as failed or errored, or None with no report.

    ERROR as well as FAILED: a defect that breaks a fixture errors the tests
    using it, and catches the defect all the same.
    """
    try:
        cases = list(ET.parse(report).getroot().iter("testcase"))
    except (OSError, ET.ParseError):
        return None
    # A test that fails and then errors at teardown is two cases of one name.
    return tuple(dict.fromkeys(
        f"{case.get('classname')}::{case.get('name')}" for case in cases
        if case.find("failure") is not None or case.find("error") is not None))


def _node_id(name: str, root: Path) -> str:
    """A test as `_failed` names it, as the node id that runs it in a checkout `root`
    holds: `tests.test_x.C::t[p]` is `tests/test_x.py::C::t[p]`, by the file that is
    there. A name with no file runs nothing, and so catches nothing."""
    path, bracket, params = name.partition("[")
    outer, _, test = path.rpartition("::")
    parts = outer.split(".")
    for n in range(len(parts), 0, -1):
        module = "/".join(parts[:n]) + ".py"
        if (root / module).is_file():
            return "::".join([module, *parts[n:], test]) + bracket + params
    return name


def _tail(output: str) -> str:
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _listed(source: Path) -> list[str]:
    """What a clone of `source` carries besides `.git` and `.venv`: what git does
    not ignore, and never a name a journal is made of (`config.DATA_NAMES`), the
    way an update refuses one in a release, nor the survey's own cache."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=source, check=True, capture_output=True, text=True,
    ).stdout.split("\0")
    return sorted(name for name in filter(None, listed)
                  if Path(name).parts[0] not in (*DATA_NAMES, CACHE))


def _prepare(source: Path, clone: Path) -> None:
    """A clone that imports its OWN source, and carries nothing but code.

    What `_listed` names, plus the interpreter and the history the suite reads:
    the owner's journal must not be copied into a temporary folder whatever
    `.gitignore` says. Repointing the editable-install `.pth` is trap 2: without
    it the clone's interpreter imports the original repo, and every mutant reads
    as uncaught.
    """
    for name in (*_listed(source), ".venv"):
        src, dst = source / name, clone / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir() and not src.is_symlink():
            shutil.copytree(src, dst, symlinks=True)
        elif src.is_symlink() or src.exists():  # the index still lists a deleted file
            shutil.copy2(src, dst, follow_symlinks=False)
    for pth in (clone / ".venv").rglob(_PTH):
        pth.write_text(f"{clone / 'src'}\n", encoding="utf-8")
    _git(source, clone)


def _git(source: Path, clone: Path) -> None:
    """A git folder of `clone`'s own, so git there writes nothing of `source`'s.

    A copy of `source`'s, or, for a linked worktree, whose `.git` is a file naming
    a folder in its main repository, a new one that reads that repository's
    objects and holds the worktree's commit, index and excludes: git in the clone
    shows the worktree's commit, files and ignores, on a detached HEAD and without
    the main repository's config."""
    if not (source / ".git").is_file():
        shutil.copytree(source / ".git", clone / ".git", symlinks=True)
        return
    common, index, exclude, head = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir",
         "--git-path", "index", "--git-path", "info/exclude", "HEAD"],
        cwd=source, check=True, capture_output=True, text=True).stdout.splitlines()
    subprocess.run(["git", "init", "-q", str(clone)], check=True, capture_output=True)
    own = clone / ".git"
    (own / "objects" / "info" / "alternates").write_text(f"{Path(common) / 'objects'}\n")
    (own / "HEAD").write_text(f"{head}\n")
    for there, here in ((index, "index"), (exclude, "info/exclude")):
        if Path(there).is_file():
            (own / here).parent.mkdir(exist_ok=True)
            shutil.copy2(there, own / here)


def _changed(folder: Path, since_ns: int, mutated: Path | None = None) -> bool:
    """Whether anything in `folder` was made, written, moved, removed or given another
    mode since `since_ns`, a `time.time_ns()`: each moves an entry's change time,
    which no program can set back. Not `mutated`, the module the survey wrote a
    mutant into and its source back over."""
    skip = str(mutated)
    pending = [str(folder)]
    try:
        while pending:
            here = pending.pop()
            if os.lstat(here).st_ctime_ns >= since_ns:
                return True
            with os.scandir(here) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(entry.path)
                    elif (entry.path != skip
                          and entry.stat(follow_symlinks=False).st_ctime_ns >= since_ns):
                        return True
    except OSError:  # a folder gone, or one no longer readable
        return True
    return False


def _remade(source: Path, clone: Path) -> None:
    """`clone` made again from `source`. What of the old one refuses removal stays
    beside it, for the survey to report as it removes its clones."""
    with contextlib.suppress(FileNotFoundError):
        gone = clone.with_name(f"{clone.name}.{time.monotonic_ns()}")
        clone.rename(gone)
        shutil.rmtree(gone, ignore_errors=True)
    _prepare(source, clone)


def _hash(path: Path) -> str:
    """A file by its content and, since a test may run it, whether it can be run."""
    if path.is_symlink():
        return _digest(os.readlink(path))
    runnable = "x" if path.stat().st_mode & stat.S_IXUSR else ""
    return hashlib.sha256(path.read_bytes()).hexdigest() + runnable


def _hashes(source: Path) -> dict[str, str]:
    """Each file `_listed` names, by the digest of its content."""
    return {name: _hash(source / name) for name in _listed(source)
            if (source / name).is_symlink() or (source / name).is_file()}


def _unlisted(source: Path) -> dict[str, Any]:
    """What else a clone's suite can read, which `_hashes` does not: each file of the
    `.venv` of `source` by its content, but the compiled bytecode that follows its
    source; the commit and the index git holds; and, of the variables the suites
    inherit, those known to steer them: `CI` (a skip becomes a failure), `HOME`
    and `PATH` (where a test looks for its tool, and skips without it), `UV` (the
    uv the launcher runs), the journal's own `OPTJOURNAL_*`, and every `PYTHON*`
    (`PYTHONWARNINGS` makes a warning a failure)."""
    venv = {}
    for folder, dirs, names in os.walk(source / ".venv"):
        dirs[:] = [name for name in dirs if name != "__pycache__"]
        for name in names:
            path = Path(folder, name)
            venv[str(path.relative_to(source))] = _hash(path)
    git = [subprocess.run(["git", *argv], cwd=source, capture_output=True, text=True).stdout
           for argv in (["rev-parse", "HEAD"], ["ls-files", "--stage"])]
    environ = {name: value for name, value in _inherited().items()
               if name in ("CI", "HOME", "PATH", "UV")
               or name.startswith(("OPTJOURNAL_", "PYTHON"))}
    return {"venv": venv, "git": git, "environ": environ}


def _digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def _canary(source: Path, clone: Path) -> tuple[str, str] | None:
    """Why the clone's suite cannot be trusted to measure the clone, or None.

    The canary writes down the file it imported, and only that file outside the
    clone is a path leak; a test that fails, or a canary that never ran, proves
    nothing either way. Trap 3: compare RESOLVED paths, since /tmp is a symlink
    to /private/tmp.
    """
    probe = clone / "tests" / "test_zz_mutation_canary.py"
    loaded = clone.parent / f"{clone.name}.loaded"
    loaded.unlink(missing_ok=True)
    probe.write_text(
        "import pathlib\n\n"
        "def test_canary():\n"
        "    import optjournal\n"
        f"    pathlib.Path({str(loaded)!r}).write_text(\n"
        "        str(pathlib.Path(optjournal.__file__).resolve()))\n",
        encoding="utf-8",
    )
    run = _pytest(source, clone, str(probe), timeout_s=_BASELINE_TIMEOUT_S)
    probe.unlink(missing_ok=True)
    # The probe came and went by the survey's own hand.
    _checked[clone] = time.time_ns()
    if run.timed_out:
        return "hung", f"the canary did not finish within {_BASELINE_TIMEOUT_S}s"
    if run.failed is None:
        return "canary-failed", _tail(run.output)
    if run.failed:
        return "canary-failed", ", ".join(run.failed)
    try:
        got = Path(loaded.read_text(encoding="utf-8"))
    except OSError:
        return "canary-failed", f"the canary did not run: {_tail(run.output)}"
    if clone.resolve() not in got.parents:
        return "path-leak", f"the clone imported {got}, not its own copy"
    return None


def _collected(source: Path, clone: Path) -> tuple[list[str], str]:
    """The node ids of the clone's suite, in its order; or none, and why, when pytest
    did not collect it cleanly or printed no id, since a run leaves out every test
    its list does not name."""
    listed = _pytest(source, clone, "--collect-only", timeout_s=_BASELINE_TIMEOUT_S)
    ids = list(dict.fromkeys(line for line in listed.output.splitlines()
                             if "::" in line and not line[0].isspace()))
    if listed.failed != () or not ids:
        return [], f"pytest --collect-only did not list the whole suite: {_tail(listed.output)}"
    return ids, ""


def _map_suite(source: Path, clones: list[Path], pool: ThreadPoolExecutor,
               files: dict[str, str], tests: list[str],
               last: SuiteMap | None) -> tuple[SuiteMap, set[str]]:
    """The clean suite, `tests` in its order, under coverage, in pieces the clones
    run side by side: the tests that run and read each module, and each test's
    seconds; and the tests that failed.

    A piece is a file's tests in their order, a file the last map found slow cut
    in several, the heaviest first. A piece changes what a test runs beside, and
    one that fails or hangs leaves lines out. No verdict is read from the map: a
    test it leaves out of a selection costs a run of the whole suite, and a catch
    only where the whole suite's order hides it.
    """
    known = last.tests if last else {}
    mean = sum(known.values()) / len(known) if known else 1.0
    weight = {test: known.get(test, mean) for test in tests}
    todo: queue.SimpleQueue[list[str]] = queue.SimpleQueue()
    for piece in _pieces(tests, weight, len(clones)):
        todo.put(piece)
    seconds = dict.fromkeys(tests, 0.0)
    lines: dict[str, dict[int, frozenset[str]]] = {}
    opened: dict[str, set[str]] = {}
    red: set[str] = set()
    pieces = pool.map(lambda clone: _map_pieces(source, clone, todo), clones)
    for ran, measured, read, failed in pieces:
        seconds |= ran
        red |= failed
        for module, by_line in measured.items():
            into = lines.setdefault(module, {})
            for line, tests_there in by_line.items():
                into[line] = into.get(line, frozenset()) | tests_there
        for module, readers in read.items():
            opened.setdefault(module, set()).update(readers)
    return SuiteMap(files, seconds, lines,
                    {module: frozenset(names) for module, names in opened.items()}), red


def _pieces(tests: list[str], weight: dict[str, float], workers: int) -> list[list[str]]:
    """`tests`, node ids in the suite's order, cut into runs for `workers` to share:
    each file's tests, a file heavier than a third of one worker's share cut into
    several, the heaviest first, so the last to finish starts early."""
    cap = sum(weight.values()) / (3 * workers)
    pieces: list[list[str]] = []
    for _, group in itertools.groupby(tests, key=lambda test: test.split("::")[0]):
        pieces.append([])
        held = 0.0
        for test in group:
            if pieces[-1] and held + weight[test] > cap:
                pieces.append([])
                held = 0.0
            pieces[-1].append(test)
            held += weight[test]
    return sorted(pieces, key=lambda piece: -sum(weight[test] for test in piece))


def _map_pieces(source: Path, clone: Path, todo: queue.SimpleQueue[list[str]]) -> tuple[
        dict[str, float], dict[str, dict[int, frozenset[str]]], dict[str, set[str]], set[str]]:
    """Pieces of the clean suite from `todo`, run in `clone` under coverage until
    none is left: each test's seconds, the tests executing each line of each
    module, the tests that opened each module, and the tests that failed."""
    import coverage

    work = clone.parent / f"{clone.name}.map"
    (work / "data").mkdir(parents=True)
    package = clone / "src" / "optjournal"
    rc = work / "coveragerc"
    rc.write_text(
        "[run]\n"
        f"data_file = {work / 'data' / 'coverage'}\n"
        "parallel = true\n"
        f"source = {package}\n"
        # A Python child a test starts measures itself under that test's name.
        "context = ${PYTEST_CURRENT_TEST}\n"
        "sigterm = true\n"
        # Unlike a trace function, sys.monitoring sees through a test that sets one
        # of its own to count lines, and maps this suite a fifth faster.
        "core = sysmon\n"
        "disable_warnings = no-data-collected, module-not-measured, module-not-imported,"
        " no-sysmon-context\n",
        encoding="utf-8")
    seconds: dict[str, float] = {}
    opened: dict[str, set[str]] = {}
    red: set[str] = set()
    for n in itertools.count():
        try:
            piece = todo.get_nowait()
        except queue.Empty:
            break
        side = work / f"contexts-{n}.json"
        red.update(_pytest(source, clone, _ids(clone, piece), timeout_s=_BASELINE_TIMEOUT_S,
                           boot=("-c", _MAP_BOOT, str(Path(__file__).with_name("mutate_map.py")),
                                 str(side), str(package)),
                           env={"COVERAGE_PROCESS_START": str(rc)}).failed or ())
        with contextlib.suppress(OSError, ValueError):
            contexts = json.loads(side.read_text(encoding="utf-8"))
            seconds |= contexts["seconds"]
            for test, names in contexts["opened"].items():
                for name in names:
                    opened.setdefault(name, set()).add(test)
    cov = coverage.Coverage(data_file=str(work / "data" / "coverage"), config_file=False)
    with contextlib.suppress(coverage.exceptions.NoDataError):
        cov.combine([str(work / "data")])
    data = cov.get_data()
    lines = {Path(measured).name: {
        line: tests for line, names in data.contexts_by_lineno(measured).items()
        if (tests := frozenset(filter(None, map(_test_of, names))))}
        for measured in data.measured_files()
        if Path(measured).parent.resolve() == package.resolve()}
    return seconds, lines, opened, red


def _test_of(context: str) -> str:
    """The test a coverage context names: in pytest's own process its node id, in
    a child the `PYTEST_CURRENT_TEST` it inherited, which adds the phase."""
    return re.sub(r" \((setup|call|teardown)\)$", "", context)


#: In the order a defect in code run at import meets every test, fastest first, a
#: test that neither runs nor reads its module counts this many times its seconds.
#: Measured cold, the slowest of the table's such mutants then met its first
#: catcher in about 200 s, where with its module's tests first one took over five
#: minutes, and whole files in suite order would have taken longer still.
_FAR = 3


def _selection(mutant: Mutant, text: str, mapped: SuiteMap,
               files: dict[str, str]) -> tuple[bool, list[str]]:
    """Whether the code `mutant` replaces in `text`, its module's source, runs only
    when called, and the tests to put it to, in the order to run them: those that
    run or read that code, fastest first, or, for code that runs when the module is
    imported, whose value any test can reach through any module, every test,
    fastest first, one that neither runs nor reads the module counted at `_FAR`
    times its seconds. In a module changed since the map, that code may be on any
    of the lines mapped."""
    hit, called = _located(mutant, text)
    name = f"src/optjournal/{mutant.module}"
    by_line = mapped.lines.get(mutant.module, {})
    span = (range(hit.lineno, (hit.end_lineno or hit.lineno) + 1)
            if called and mapped.files.get(name) == files.get(name) else by_line)
    near = frozenset().union(*(by_line.get(line, ()) for line in span),
                             mapped.opened.get(mutant.module, ()))
    return called, sorted(near if called else mapped.tests,
                          key=lambda test: (mapped.tests.get(test, 0.0)
                                            * (1 if test in near else _FAR), test))


def _module(clone: Path, mutant: Mutant) -> Path:
    return clone / "src" / "optjournal" / mutant.module


@contextlib.contextmanager
def _applied(mutant: Mutant | None, clone: Path) -> Iterator[None]:
    """`mutant` in `clone`'s source for the block, or nothing for None; ValueError
    when it cannot be placed."""
    if mutant is None:
        yield
        return
    target = _module(clone, mutant)
    text = target.read_text(encoding="utf-8")
    target.write_text(mutated(mutant, text), encoding="utf-8")
    try:
        yield
    finally:
        target.write_text(text, encoding="utf-8")


def _ids(clone: Path, tests: Iterable[str]) -> str:
    """`tests`, node ids, as the argument that has pytest run them in this order."""
    ids = clone.parent / f"{clone.name}.ids"
    ids.write_text("".join(f"{test}\n" for test in tests), encoding="utf-8")
    return f"@{ids}"


def _spec(mutant: Mutant) -> list[str]:
    return [mutant.module, mutant.scope, mutant.find, mutant.replace]


class _Cache:
    """The last map, each mutant's last verdict with the tree it was measured on,
    and the tests seen failing on the clean tree with that tree, kept in
    `source / CACHE`."""

    def __init__(self, source: Path) -> None:
        self.folder = source / CACHE
        self.map: SuiteMap | None = None
        self.verdicts: dict[str, dict[str, Any]] = {}
        self.red: dict[str, Any] = {}
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
            self.map = SuiteMap.of(json.loads((self.folder / "map.json").read_text()))
        with contextlib.suppress(OSError, ValueError):
            self.verdicts = json.loads((self.folder / "verdicts.json").read_text())
        with contextlib.suppress(OSError, ValueError):
            self.red = json.loads((self.folder / "red.json").read_text())

    def verdict(self, mutant: Mutant, tree: str, count: bool) -> MutationOutcome | None:
        """The verdict kept for `mutant`, if it was measured on `tree` and answers a
        survey that counts or not."""
        kept = self.verdicts.get(mutant.key)
        if (kept is None or kept.get("tree") != tree or kept.get("mutant") != _spec(mutant)
                or (count and not kept["counted"])):
            return None
        return MutationOutcome(mutant, "measured", tests=tuple(kept["tests"]),
                               counted=kept["counted"], how="cache")

    def catchers(self, mutant: Mutant) -> tuple[str, ...]:
        """The tests that caught `mutant` when it was last measured, on any tree."""
        return tuple(self.verdicts.get(mutant.key, {}).get("tests", ()))

    def keep(self, outcome: MutationOutcome, tree: str) -> None:
        if outcome.status == "measured" and outcome.how != "cache":
            self.verdicts[outcome.mutant.key] = {
                "tree": tree, "mutant": _spec(outcome.mutant), "tests": list(outcome.tests),
                "counted": outcome.counted}

    def save(self) -> None:
        self.folder.mkdir(exist_ok=True)
        (self.folder / ".gitignore").write_text("*\n", encoding="utf-8")
        for name, payload in [("verdicts.json", self.verdicts),
                              ("map.json", self.map and self.map.payload()),
                              ("red.json", self.red)]:
            if payload is not None:
                staged = self.folder / f"{name}.tmp"
                staged.write_text(json.dumps(payload), encoding="utf-8")
                staged.replace(self.folder / name)


def run_all(mutants: Sequence[Mutant], *, source: Path, jobs: int = 1,
            count: bool = False, remap: bool = False) -> Survey:
    """Every mutant in `mutants`, in clones of `source`.

    Each of `jobs` workers reuses one clone, taking each mutant out again before
    the next, and making the clone again after a run that changed it. The workers
    measure at the same time safely because each clone has its own interpreter and
    git folder, and each suite its own database and `tmp_path`: nothing is shared
    but what they only read, the source and, for a linked worktree, its main
    repository's objects. Threads, because each worker only waits on a pytest that
    is a process of its own.

    A verdict measured on this very tree is read back rather than measured, and so
    are the tests seen failing on it; when every verdict is, and the map is not to
    be made again (`remap`), no clone is made.
    """
    files = _hashes(source)
    tree = _digest(_CACHE_FORMAT, files, _unlisted(source))
    cache = _Cache(source)
    red = set(cache.red.get("tests", ())) if cache.red.get("tree") == tree else set()
    kept = {m.key: o for m in mutants if (o := cache.verdict(m, tree, count)) is not None}
    rest = [m for m in mutants if m.key not in kept]
    if not rest and not remap:
        return Survey(list(kept.values()), red=tuple(sorted(red)))
    mapping = cache.map is None or remap
    work = Path(tempfile.mkdtemp(prefix="optjournal-mutants-")).resolve()
    clones = [work / f"clone-{n}"
              for n in range(max(1, jobs if mapping else min(jobs, len(rest))))]
    pool = ThreadPoolExecutor(max_workers=len(clones))
    try:
        measured, seen = _measure(rest, source, clones, pool, cache, files, count, mapping)
    except BaseException:
        with _running_lock:
            _stopping.set()
            for proc in _running:
                _kill_process_tree(proc)
            _running.clear()
        raise
    finally:
        pool.shutdown(cancel_futures=True)
        _stopping.clear()
        left = _remove(work)
    for outcome in measured.values():
        cache.keep(outcome, tree)
    red |= seen
    cache.red = {"tree": tree, "tests": sorted(red)}
    cache.save()
    return Survey([kept.get(m.key) or measured[m.key] for m in mutants], left,
                  tuple(sorted(red)))


class _Bench:
    """The clones a survey measures in, and the runs it has made on the clean tree.

    A run takes whichever clone is free. Runs the pool makes go side by side; one
    the survey makes itself, between the pool's rounds, runs alone.
    """

    def __init__(self, source: Path, clones: list[Path], pool: ThreadPoolExecutor,
                 mapped: SuiteMap, collected: frozenset[str]) -> None:
        self.source = source
        self.pool = pool
        #: The node ids the clean tree holds now: one in a list that it does not
        #: hold makes pytest run nothing of the list.
        self.collected = collected
        self.seconds = mapped.tests
        self.free: queue.SimpleQueue[Path] = queue.SimpleQueue()
        for clone in clones:
            self.free.put(clone)
        #: Each list of node ids run on the clean tree, None for the whole suite,
        #: and what the run did.
        self.cleans: dict[tuple[str, ...] | None, SuiteRun] = {}

    def run(self, mutant: Mutant | None, tests: Sequence[str] | None, *,
            first: bool = False) -> SuiteRun:
        """`tests`, node ids in their order, or the whole suite for None, under
        `mutant` or on the clean tree; with `first`, up to the first failure."""
        clone = self.free.get()
        try:
            args = [] if tests is None else [*(["-x"] if first else []), _ids(clone, tests)]
            return _pytest(self.source, clone, *args, timeout_s=self.bound(tests),
                           mutant=mutant)
        finally:
            self.free.put(clone)

    def bound(self, tests: Iterable[str] | None) -> float:
        return _FLOOR_S + _HEADROOM * sum(self.seconds.get(test, 0.0) for test in
                                          (self.seconds if tests is None else tests))

    def clean(self, lists: Iterable[tuple[str, ...] | None]) -> None:
        """Each of `lists` not run on the clean tree yet, run there side by side."""
        new = [tests for tests in dict.fromkeys(lists) if tests not in self.cleans]
        self.cleans.update(zip(new, self.pool.map(lambda tests: self.run(None, tests), new),
                               strict=True))


def _say(text: str) -> None:
    print(f"  {text} ...", file=sys.stderr, flush=True)


def _measure(mutants: Sequence[Mutant], source: Path, clones: list[Path],
             pool: ThreadPoolExecutor, cache: _Cache, files: dict[str, str],
             count: bool, mapping: bool) -> tuple[dict[str, MutationOutcome], set[str]]:
    """Each mutant put to its last catchers, then to the tests the map selects for
    it, then, for code run when called, to each of those on its own, then to the
    whole suite, until a catch stands or none can; and the tests that failed on
    the clean tree."""
    list(pool.map(lambda clone: _prepare(source, clone), clones))
    if (untrusted := _canary(source, clones[0])) is not None:
        return {m.key: MutationOutcome(m, untrusted[0], detail=untrusted[1])
                for m in mutants}, set()
    tests, why = _collected(source, clones[0])
    if not tests:
        return {m.key: MutationOutcome(m, "no-report", detail=why) for m in mutants}, set()
    red: set[str] = set()
    if mapping:
        _say("mapping the clean suite")
        cache.map, red = _map_suite(source, clones, pool, files, tests, cache.map)
        cache.save()
    assert cache.map is not None
    bench = _Bench(source, clones, pool, cache.map, frozenset(tests))
    out: dict[str, MutationOutcome] = {}
    todo: dict[str, Mutant] = {}
    order: dict[str, list[str]] = {}
    # For code that runs when called, the tests each to run on its own.
    alone: dict[str, list[str]] = {}
    for mutant in mutants:
        text = (source / "src" / "optjournal" / mutant.module).read_text(encoding="utf-8")
        try:
            mutated(mutant, text)
            called, selection = _selection(mutant, text, cache.map, files)
        except ValueError as error:
            out[mutant.key] = MutationOutcome(mutant, "stale-mutant", detail=str(error))
            continue
        todo[mutant.key] = mutant
        last = [_node_id(name, source) for name in cache.catchers(mutant)] if count else []
        order[mutant.key] = [test for test in dict.fromkeys([*last, *selection])
                             if test in bench.collected]
        if called:
            alone[mutant.key] = order[mutant.key]

    def left() -> list[Mutant]:
        return [mutant for key, mutant in todo.items() if key not in out]

    def settle(claims: dict[str, tuple[str, ...]], how: str, counted: bool) -> None:
        for key, tests in _confirmed(bench, {key: (todo[key], names)
                                             for key, names in claims.items()},
                                     source, counted).items():
            out[key] = MutationOutcome(todo[key], "measured", tests=tests, counted=counted,
                                       how=how)

    if not count and (claims := {m.key: names for m in left()
                                 if (names := cache.catchers(m))}):
        _say(f"{len(claims)} by the tests that caught them last")
        settle(claims, "last catchers", False)
    if tried := [m for m in left() if order[m.key]]:
        _say(f"{len(tried)} by the tests the map selects")
    runs = pool.map(lambda m: bench.run(m, order[m.key], first=not count), tried)
    settle({m.key: run.failed for m, run in zip(tried, runs, strict=True)
            if run.failed}, "selection", count)
    # In one list, a test that runs first can leave state that hides the defect from
    # the test that catches it; on its own each one meets the defect as it is.
    lone = [(m, test) for m in left() for test in alone.get(m.key, ())]
    if lone:
        _say(f"{len({m.key for m, _ in lone})} by each test the map selects, on its own")
    failing: dict[str, tuple[str, ...]] = {}
    # A test that hung or ended pytest on its own did not pass there, so its mutant
    # cannot be UNCAUGHT, whatever the whole suite says.
    unfinished: dict[str, MutationOutcome] = {}
    for (m, test), run in zip(lone, pool.map(lambda pair: bench.run(pair[0], pair[1:]), lone),
                              strict=True):
        failing[m.key] = (*failing.get(m.key, ()), *(run.failed or ()))
        if run.failed is None:
            unfinished.setdefault(m.key, _whole(m, run, ran=test))
    settle({key: names for key, names in failing.items() if names}, "selection", True)
    whole = left()
    if whole:
        _say(f"{len(whole)} by the whole suite")
    found = {}
    for mutant, run in zip(whole, pool.map(lambda m: bench.run(m, None), whole), strict=True):
        if run.failed:
            found[mutant.key] = run.failed
        else:
            out[mutant.key] = _whole(mutant, run)
    settle(found, "full suite", True)
    # A catch the whole suite made that its failing tests do not make again on their
    # own: judged in the whole suite's own order, alone, against the clean tree's.
    for mutant in left():
        run = bench.run(mutant, None)
        if run.failed:
            bench.clean([None])
        out[mutant.key] = _whole(mutant, run, bench.cleans.get(None))
    out |= {key: outcome for key, outcome in unfinished.items() if out[key].uncaught}
    return out, red.union(*(run.failed or () for run in bench.cleans.values()))


def _confirmed(bench: _Bench, claims: dict[str, tuple[Mutant, tuple[str, ...]]], root: Path,
               counted: bool) -> dict[str, tuple[str, ...]]:
    """Of each claim, a mutant and the tests said to catch it, the tests that do:
    each, run on its own, passes on the clean tree and fails under the mutant,
    alone. Unless `counted`, only the claim's first test the tree still holds."""
    own = {key: [(name, (test,)) for name in names
                 if (test := _node_id(name, root)) in bench.collected][:None if counted else 1]
           for key, (_, names) in claims.items()}
    bench.clean(test for tests in own.values() for _, test in tests)
    out = {}
    # One at a time, with nothing else running: a catch made beside other suites may
    # be one of them upsetting a test that looks for processes machine-wide.
    for key, tests in own.items():
        if caught := tuple(sorted(name for name, test in tests
                                  if bench.cleans[test].failed == ()
                                  and bench.run(claims[key][0], test).failed)):
            out[key] = caught
    return out


def _whole(mutant: Mutant, run: SuiteRun, clean: SuiteRun | None = None, *,
           ran: str = "the suite") -> MutationOutcome:
    """What a run of the whole suite, or what `ran` names, under `mutant` measured,
    its failures judged against `clean`, the whole suite on the clean tree."""
    # A killed suite measured nothing: counted, its zero would read as UNCAUGHT.
    if run.timed_out:
        return MutationOutcome(mutant, "hung", detail=f"{ran} did not finish within "
                               f"{run.seconds:.0f}s; a test blocks rather than fails "
                               f"under this defect")
    if run.failed is None:
        return MutationOutcome(mutant, "no-report", detail=f"{ran}: {_tail(run.output)}")
    if not run.failed:
        return MutationOutcome(mutant, "measured", how="full suite")
    assert clean is not None
    if clean.timed_out:
        return MutationOutcome(mutant, "hung", detail=f"the clean suite did not finish "
                               f"within {clean.seconds:.0f}s")
    if clean.failed is None:
        return MutationOutcome(mutant, "dirty-baseline", detail=_tail(clean.output))
    if caught := tuple(sorted(set(run.failed) - set(clean.failed))):
        return MutationOutcome(mutant, "measured", tests=caught, how="full suite")
    return MutationOutcome(mutant, "dirty-baseline", detail="every test that fails under it "
                           f"fails on the clean tree too: {', '.join(run.failed)}")


def _remove(work: Path) -> str | None:
    """Remove the survey's clones, or say where they stay: each is a copy of the
    checkout, untracked work included."""
    refused: list[BaseException] = []
    shutil.rmtree(work, onexc=lambda _call, _path, exc: refused.append(exc))
    if not refused:
        return None
    print(f"could not remove {work}, a copy of this checkout: {refused[0]}",
          file=sys.stderr)
    return str(work)


def format_report(report: dict[str, Any]) -> str:
    """The survey as text, written from the payload `--json` prints."""
    mutants = report["mutants"]
    measured = [m for m in mutants if m["status"] == "measured"]
    caught = [m for m in measured if not m["uncaught"]]
    counts = sorted(m["failed"] for m in caught if m["counted"])
    head = f"{len(caught)}/{len(measured)} defects caught"
    if len(counts) == len(caught):
        head += (f"  median {counts[len(counts) // 2] if counts else 0} test(s),"
                 f" max {max(counts, default=0)}")
    else:
        head += "  (some by the first test to fail; --count counts them all)"
    lines = [head]
    if hows := Counter(m["how"] for m in measured if m["how"]):
        lines.append("  measured by " + ", ".join(f"{how}: {n}" for how, n in hows.items()))
    for m in mutants:
        if m["status"] != "measured":
            lines.append(f"  !! {m['defect']:16} {m['status']}: {m['detail']}")
            continue
        mark = ("UNCAUGHT" if m["uncaught"] else
                f"{m['failed']:2} test(s)" if m["counted"] else "caught")
        lines.append(f"  {mark:>10}  {m['defect']:16} {m['breaks']}")
        if m["uncaught"]:
            lines.append("              ^ judge equivalence: if this is a real bug, "
                         "the suite needs a sentinel here")
        elif m["failed"] <= 3 or not m["counted"]:
            lines.extend(f"              {name}" for name in m["tests"])
    if report["red"]:
        lines.append(f"  !! failed on the clean tree: {', '.join(report['red'])}")
    if report["left"]:
        lines.append(f"  !! could not remove {report['left']}, a copy of this checkout")
    return "\n".join(lines)


def _table() -> tuple[Mutant, ...]:
    """The defects a survey runs, from `tests/mutants.py`, beside the tests they
    measure."""
    sys.path.insert(0, str(ROOT / "tests"))
    from mutants import MUTANTS  # type: ignore[import-not-found]

    return tuple(MUTANTS)


def main(argv: list[str] | None = None) -> int:
    """`uv run python tools/mutate.py`: exit 1 when a defect went uncaught or a
    run could not be trusted, 2 for a name no mutant has."""
    ap = argparse.ArgumentParser(
        prog="tools/mutate.py",
        description="inject known defects, report which tests catch each")
    ap.add_argument("--only", action="append", default=[], metavar="KEY",
                    help="run just this defect (repeatable); default is all")
    ap.add_argument("--jobs", "-j", type=int, default=max(1, (os.cpu_count() or 2) // 2),
                    metavar="N", help="run up to N mutants at once, one clone per worker "
                                      "(default: half the cores)")
    ap.add_argument("--count", action="store_true",
                    help="run every test that runs or reads each defect, and count those "
                         "that catch it, rather than stop at the first")
    ap.add_argument("--remap", action="store_true",
                    help="map the clean suite again before measuring, rather than use the "
                         "map kept from an earlier tree")
    ap.add_argument("--json", action="store_true", help="emit JSON")
    args = ap.parse_args(argv)
    # Started as a background job, this process inherits Ctrl-C ignored and passes
    # that on to every suite, where a test that stops a script with it then hangs;
    # a handler of its own resets the signal in each child.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    table = _table()
    if unknown := sorted(set(args.only) - {m.key for m in table}):
        print(f"no mutant is named {', '.join(unknown)}", file=sys.stderr)
        return 2
    survey = run_all([m for m in table if not args.only or m.key in args.only],
                     source=ROOT, jobs=args.jobs, count=args.count, remap=args.remap)
    report = {"mutants": [o.payload() for o in survey.outcomes], "left": survey.left,
              "red": list(survey.red)}
    print(json.dumps(report, indent=2) if args.json else format_report(report))
    return 1 if any(o.uncaught or o.status != "measured" for o in survey.outcomes) else 0


if __name__ == "__main__":
    raise SystemExit(main())
