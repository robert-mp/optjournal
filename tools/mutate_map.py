"""The pytest plugin `tools/mutate.py` loads into each clean run that maps the suite.

Coverage measures such a run, and this names what it measured after the test running
at the time, so each line of the package is known by the tests that execute it. A
Python child a test starts measures itself, and names its lines after the test
through `PYTEST_CURRENT_TEST`, which it inherits. A test that READS a module,
checking its source text rather than running it, opens the file, so the plugin
records every file each test opens, and a defect there is put to that test too.
"""

from __future__ import annotations

import json
import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import coverage
import pytest


class Contexts:
    """Names each test's coverage after it, and writes what each test opened under
    `package` and how long it took to `out` when the session ends."""

    def __init__(self, out: str, package: str) -> None:
        self.out = Path(out)
        self.package = {os.path.join(p, "") for p in (package, os.path.realpath(package))}
        self.test = ""
        self.opened: defaultdict[str, set[str]] = defaultdict(set)
        self.seconds: defaultdict[str, float] = defaultdict(float)
        cov = coverage.Coverage.current()
        if cov is None:
            raise RuntimeError("coverage is not measuring this run")
        self.cov = cov
        sys.addaudithook(self._audit)

    def _audit(self, event: str, args: tuple[Any, ...]) -> None:
        if event != "open" or not self.test or not isinstance(args[0], str | os.PathLike):
            return
        path = os.fspath(args[0])
        for package in self.package:
            if isinstance(path, str) and path.startswith(package):
                self.opened[self.test].add(path[len(package):])

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_protocol(self, item: pytest.Item) -> Any:
        self.test = item.nodeid
        self.cov.switch_context(item.nodeid)
        # Under sys.monitoring a line reports only the first time it runs, so each
        # test arms them all again.
        sys.monitoring.restart_events()
        try:
            return (yield)
        finally:
            self.test = ""
            self.cov.switch_context("")

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        self.seconds[report.nodeid] += report.duration

    def pytest_sessionfinish(self) -> None:
        self.out.write_text(json.dumps({
            "seconds": self.seconds,
            "opened": {test: sorted(names) for test, names in self.opened.items()},
        }), encoding="utf-8")
