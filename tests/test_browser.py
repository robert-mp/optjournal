"""`tools/browser.py`: which binary renders the page, and what a render returns."""

from __future__ import annotations

import sys
from pathlib import Path

import browser
import pytest

POSIX_STAND_IN = pytest.mark.skipif(
    sys.platform == "win32", reason="the stand-in browser is a POSIX script")


def test_on_windows_the_finder_looks_where_the_environment_says_browsers_install(
        tmp_path, monkeypatch):
    """Off the Playwright cache, a Windows machine keeps Chrome and Edge under
    either Program Files and Chrome or Chromium under the user's LOCALAPPDATA, each
    wherever its variable points."""
    roots = {name: tmp_path / name
             for name in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")}
    installed = [roots[name] / tail for name, tails in (
        ("PROGRAMFILES", ("Google/Chrome/Application/chrome.exe",
                          "Microsoft/Edge/Application/msedge.exe")),
        ("PROGRAMFILES(X86)", ("Google/Chrome/Application/chrome.exe",
                               "Microsoft/Edge/Application/msedge.exe")),
        ("LOCALAPPDATA", ("Google/Chrome/Application/chrome.exe",
                          "Chromium/Application/chrome.exe")),
    ) for tail in tails]
    for binary in installed:
        binary.parent.mkdir(parents=True)
        binary.touch()
    for name, root in roots.items():
        monkeypatch.setenv(name, str(root))
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(browser.shutil, "which", lambda _name: None)

    assert sorted(browser.browsers()) == sorted(str(path) for path in installed)


# The folder layout Playwright 1.62.1 installs, per platform (its registry's
# executable paths): the shell first, the full browser second.
PLAYWRIGHT_LAYOUTS = {
    "linux": (
        "chromium_headless_shell-1212/chrome-headless-shell-linux64/chrome-headless-shell",
        "chromium-1212/chrome-linux64/chrome",
    ),
    "linux-arm64": (
        "chromium_headless_shell-1212/chrome-linux/headless_shell",
        "chromium-1212/chrome-linux/chrome",
    ),
    "win32": (
        "chromium_headless_shell-1212/chrome-headless-shell-win64/chrome-headless-shell.exe",
        "chromium-1212/chrome-win64/chrome.exe",
    ),
    "darwin": (
        "chromium_headless_shell-1212/chrome-headless-shell-mac-arm64/chrome-headless-shell",
        "chromium-1212/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/"
        "Google Chrome for Testing",
    ),
}


@pytest.mark.parametrize("layout", PLAYWRIGHT_LAYOUTS)
def test_browsers_finds_what_playwright_installs(layout, tmp_path, monkeypatch):
    """CI installs the browser with a pinned Playwright; a folder name it does not
    use leaves every rendered check skipped or failed on a machine that has one."""
    platform = layout.split("-")[0]
    relatives = PLAYWRIGHT_LAYOUTS[layout]
    home = tmp_path / "home"
    cache = {
        "linux": home / ".cache" / "ms-playwright",
        "win32": home / "AppData" / "Local" / "ms-playwright",
        "darwin": home / "Library" / "Caches" / "ms-playwright",
    }[platform]
    for relative in relatives:
        binary = cache / relative
        binary.parent.mkdir(parents=True)
        binary.touch()
    for variable in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(variable, str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "AppData" / "Local"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(browser.shutil, "which", lambda _name: None)

    found = browser.browsers()

    assert [Path(path) for path in found[:2]] == [cache / relative for relative in relatives]


def _stand_in(path: Path, log: Path) -> str:
    """A browser that prints what Chrome prints: the DOM on stdout and the page's
    console on stderr. It logs each launch's profile and whether it existed, fails
    on a URL naming `fails` and hangs on one naming `hangs`."""
    path.write_text(
        '#!/bin/sh\nfor arg; do url="$arg"; case "$arg" in --user-data-dir=*)'
        ' profile="${arg#--user-data-dir=}";; esac; done\n'
        f'[ -d "$profile" ] && there=yes || there=no\necho "$0 $profile $there" >> "{log}"\n'
        'case "$url" in *fails*) echo "boom" >&2; exit 3;; *hangs*) sleep 5;; esac\n'
        'echo "<html><body><p>drawn</p><script>if (undefined) {}</script></body></html>"\n'
        'case "$url" in *raises*) echo "[1:2:INFO:CONSOLE(7)] Uncaught ReferenceError:'
        ' x is not defined" >&2;; esac\n',
        encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _launches(log: Path) -> list[list[str]]:
    return [line.split() for line in log.read_text(encoding="utf-8").splitlines()]


@pytest.fixture
def stand_in(tmp_path, monkeypatch):
    """The stand-in as the only browser on the machine, with nothing chosen yet."""
    log = tmp_path / "launches"
    chrome = _stand_in(tmp_path / "chrome", log)
    monkeypatch.setattr(browser, "browsers", lambda: [chrome])
    monkeypatch.setattr(browser, "_chosen", None)
    return log


@POSIX_STAND_IN
def test_each_render_carries_the_errors_its_own_page_raised(stand_in):
    """Of two pages, one raises. Each result holds its own page's errors, so a
    check reading one render cannot be handed another's."""
    raised = browser.render("http://127.0.0.1/raises")
    clean = browser.render("http://127.0.0.1/clean")

    assert isinstance(raised, browser.Rendered) and isinstance(clean, browser.Rendered)
    assert raised.console == ("Uncaught ReferenceError: x is not defined",)
    assert clean.console == ()
    assert "drawn" in raised.text and "undefined" not in raised.text


@POSIX_STAND_IN
def test_each_launch_has_a_profile_of_its_own_that_goes_with_it(stand_in):
    """Chrome writes its user-data-dir as it runs, so two launches sharing one would
    read each other's state, and one left behind is litter in the temp folder."""
    browser.render("http://127.0.0.1/a")
    browser.render("http://127.0.0.1/b")

    profiles = [profile for _, profile, there in _launches(stand_in) if there == "yes"]
    assert len(set(profiles)) == 2, _launches(stand_in)
    assert not any(Path(profile).exists() for profile in profiles), "a profile was left"


@POSIX_STAND_IN
def test_a_render_that_fails_says_why(stand_in, monkeypatch):
    """A skip that cannot say whether the browser exited, hung or was never found
    hides which of the three the machine needs fixing for."""
    assert browser.render("http://127.0.0.1/fails").endswith("exited 3 with no page: boom")
    monkeypatch.setattr(browser, "_ATTEMPT_TIMEOUT_S", 1)
    assert "drew no page within 1s" in browser.render("http://127.0.0.1/hangs")
    monkeypatch.setattr(browser, "browsers", lambda: [])
    monkeypatch.setattr(browser, "_chosen", None)
    assert browser.render("http://127.0.0.1/a") == "no Chrome or Chromium found"


@POSIX_STAND_IN
def test_the_first_browser_that_renders_is_the_one_launched_after_it(tmp_path, monkeypatch):
    """Discovery runs once, so a binary that hangs costs its timeout on the first
    page only. A later page that fails is that page's answer, and trying another binary
    would only double what it costs."""
    log = tmp_path / "launches"
    broken = tmp_path / "broken"
    broken.write_text(f'#!/bin/sh\necho "$0 - no" >> "{log}"\nexit 1\n', encoding="utf-8")
    broken.chmod(0o755)
    working = _stand_in(tmp_path / "working", log)
    monkeypatch.setattr(browser, "browsers", lambda: [str(broken), working])
    monkeypatch.setattr(browser, "_chosen", None)

    assert isinstance(browser.render("http://127.0.0.1/a"), browser.Rendered)
    assert isinstance(browser.render("http://127.0.0.1/fails"), str)

    tried = [Path(binary).name for binary, *_ in _launches(log)]
    assert tried == ["broken", "broken", "working", "working"], tried


def test_a_real_browser_reports_the_error_a_page_raises(tmp_path):
    """The console is the one channel a page's uncaught error reaches the suite
    by, and every rendered check asserts its absence, so a browser that stopped
    reporting errors there would pass them all. A page that raises, rendered for
    real, must arrive with its error."""
    import threading
    from functools import partial
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

    from conftest import render

    (tmp_path / "raises.html").write_text(
        "<html><body><p>drawn</p><script>notDefinedAnywhere();</script></body></html>",
        encoding="utf-8")

    class Quiet(SimpleHTTPRequestHandler):
        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(Quiet, directory=str(tmp_path)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        shown = render(f"http://127.0.0.1:{server.server_port}/raises.html")
    finally:
        server.shutdown()
        server.server_close()

    assert "drawn" in shown.text
    assert any("notDefinedAnywhere is not defined" in line for line in shown.console), (
        shown.console)


def _dump(rail: str) -> browser.Rendered:
    return browser.Rendered.of(
        f'<html><body><nav class="rail" id="rail" aria-label="Sections">{rail}</nav>'
        "</body></html>", ())


def test_a_dump_from_before_the_page_started_is_rendered_again(monkeypatch):
    """A loaded CI runner can dump the page before its script runs, and a check
    reading that static markup fails on a page that works. The rail, which the
    script fills first, tells the two apart: an empty one is launched again."""
    import conftest

    dumps = iter([_dump(""), _dump("  "), _dump("<a>Trades</a>")])
    urls = []
    monkeypatch.setattr(browser, "render", lambda url, *_: urls.append(url) or next(dumps))

    shown = conftest.render("http://127.0.0.1/")

    assert "Trades" in shown.text
    assert len(urls) == conftest.RENDER_ATTEMPTS == 3


def test_a_page_that_never_starts_still_reaches_its_check(monkeypatch):
    """Retrying is bounded, and the last dump is returned rather than hidden, so a
    script that never draws fails the check reading it."""
    import conftest

    urls = []
    monkeypatch.setattr(browser, "render", lambda url, *_: urls.append(url) or _dump(""))

    shown = conftest.render("http://127.0.0.1/")

    assert len(urls) == conftest.RENDER_ATTEMPTS
    assert shown.text.strip() == ""


def test_a_page_without_the_rail_is_rendered_once(monkeypatch):
    """Only the journal's own page has the rail. Any other page is read as the
    browser first dumped it."""
    import conftest

    urls = []
    page = browser.Rendered.of("<html><body><p>drawn</p></body></html>", ())
    monkeypatch.setattr(browser, "render", lambda url, *_: urls.append(url) or page)

    assert conftest.render("http://127.0.0.1/a") is page
    assert urls == ["http://127.0.0.1/a"]
