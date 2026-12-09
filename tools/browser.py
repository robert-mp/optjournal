"""Rendering the page in a real browser engine, and stripping the result to text.

A developer tool, outside the package: the rendered tests reach it through
`tests/conftest.render`, so the knowledge below is held once.

The known hazard on this machine: an x64 desktop Chrome running under Rosetta
hangs in EVERY headless variant, profile isolation included, while the arm64
chrome-headless-shell in the Playwright cache renders in ~0.2s. So discovery
prefers native Playwright binaries, the first binary that renders is the one
launched from then on, and each launch carries a timeout so a hanging build is
bounded rather than fatal.

``--no-sandbox`` because Chromium's sandbox cannot start in a sandboxed shell
or on a CI runner ("Operation not permitted"). Acceptable here, where the
browser renders only our own page from our own loopback server.

A missing or hanging browser is an ENVIRONMENT condition and is reported as
such -- `render` returns why rather than raising, so callers can skip loudly
instead of failing a page that was never rendered.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

#: Virtual milliseconds the page runs before its DOM is dumped: past its load and
#: first render, and past its first 5 s tick, so a dumped page has polled once.
#: Idle virtual time outruns the clock, and the browser exits on its own
#: once it is spent -- no `timeout` binary needed (macOS has none).
_VIRTUAL_TIME_BUDGET_MS = 8000

#: Real seconds one launch may take: the budget above plus start-up.
_ATTEMPT_TIMEOUT_S = 12


def _windows_install_paths(environ: Mapping[str, str]) -> list[Path]:
    """Conventional Chromium locations supplied by a Windows environment."""
    roots = [
        (environ.get("PROGRAMFILES"), Path("Google/Chrome/Application/chrome.exe")),
        (environ.get("PROGRAMFILES(X86)"), Path("Google/Chrome/Application/chrome.exe")),
        (environ.get("LOCALAPPDATA"), Path("Google/Chrome/Application/chrome.exe")),
        (environ.get("PROGRAMFILES"), Path("Microsoft/Edge/Application/msedge.exe")),
        (environ.get("PROGRAMFILES(X86)"), Path("Microsoft/Edge/Application/msedge.exe")),
        (environ.get("LOCALAPPDATA"), Path("Chromium/Application/chrome.exe")),
    ]
    return [Path(root) / tail for root, tail in roots if root]


def browsers() -> list[str]:
    """Candidate binaries, best first. Empty list means skip, never fail.

    Playwright's cached arm64 binaries lead because they are the ones proven to
    work on this machine; the system Chrome trails because a Rosetta build
    hangs in headless mode, and trailing it means a working native binary is
    always tried first. PATH names cover Linux/CI.
    """
    out: list[str] = []
    if sys.platform == "win32":
        cache = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData/Local"))
        caches = cache / "ms-playwright"
        patterns = (
            "chromium_headless_shell-*/chrome-headless-shell-win64/"
            "chrome-headless-shell.exe",
            "chromium-*/chrome-win64/chrome.exe",
        )
    elif sys.platform == "darwin":
        caches = Path.home() / "Library" / "Caches" / "ms-playwright"
        patterns = (
            "chromium_headless_shell-*/chrome-headless-shell-mac-*/chrome-headless-shell",
            "chromium-*/chrome-mac-*/Google Chrome for Testing.app/Contents/MacOS/"
            "Google Chrome for Testing",
        )
    else:
        caches = Path.home() / ".cache" / "ms-playwright"
        patterns = (
            "chromium_headless_shell-*/chrome-headless-shell-linux64/"
            "chrome-headless-shell",
            "chromium_headless_shell-*/chrome-linux/headless_shell",
            "chromium-*/chrome-linux64/chrome",
            "chromium-*/chrome-linux/chrome",
        )
    for pattern in patterns:
        hits = sorted(caches.glob(pattern))
        if hits:
            out.append(str(hits[-1]))
    installed = (
        _windows_install_paths(os.environ)
        if sys.platform == "win32"
        else [
            Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        ] if sys.platform == "darwin" else []
    )
    out.extend(str(path) for path in installed if path.is_file())
    for name in (
        "chromium", "chromium-browser", "google-chrome", "chrome",
        "chrome.exe", "msedge.exe",
    ):
        found = shutil.which(name)
        if found:
            out.append(found)
    return list(dict.fromkeys(out))


@dataclass(frozen=True, slots=True)
class Rendered:
    """A page as the browser left it, in the two views a check reads."""

    #: Comments, script and style bodies gone, tags kept: what a structural
    #: check reads.
    markup: str
    #: Tags stripped too: what a reader sees.
    text: str
    #: Uncaught JavaScript errors the page raised while rendering.
    console: tuple[str, ...]

    @classmethod
    def of(cls, dom: str, console: tuple[str, ...]) -> Rendered:
        """Both views of a dumped DOM.

        The text is cut from the markup rather than from the dump, which embeds
        the page's entire <script> source: that legitimately contains words like
        "undefined", and scanning it would make the junk-text assertion fire on
        healthy code.
        """
        shown = markup(dom)
        return cls(markup=shown, text=re.sub(r"<[^>]+>", " ", shown), console=console)


#: The binary and headless flag that rendered first in this process.
_chosen: tuple[str, str] | None = None


def render(url: str, *flags: str) -> Rendered | str:
    """The page at `url` after its JavaScript ran, or why no browser rendered it.

    Until one renders, each call tries every candidate under ``--headless`` (the
    headless shell and every modern Chrome) and then ``--headless=new`` (the
    builds that spell it so). The first pair that renders is kept, and every later
    call launches that pair alone: a render that fails then is the page's or the
    machine's answer, so it is reported, not retried on another binary. `flags` go to
    the browser as given.
    """
    global _chosen
    if _chosen is not None:
        return _launch(*_chosen, url, flags)
    why = "no Chrome or Chromium found"
    for chrome in browsers():
        for headless in ("--headless", "--headless=new"):
            shown = _launch(chrome, headless, url, flags)
            if isinstance(shown, Rendered):
                _chosen = (chrome, headless)
                return shown
            why = shown
    return why


def _launch(chrome: str, headless: str, url: str, flags: tuple[str, ...]) -> Rendered | str:
    """One launch, in a throwaway profile that goes with it."""
    # A browser child outliving a timed-out launch can still hold files in it.
    with tempfile.TemporaryDirectory(prefix="optjournal-chrome-",
                                     ignore_cleanup_errors=True) as profile:
        cmd = [
            chrome, headless, "--no-sandbox", "--disable-gpu",
            "--no-first-run", "--no-default-browser-check",
            f"--user-data-dir={profile}",
            f"--virtual-time-budget={_VIRTUAL_TIME_BUDGET_MS}",
            # The page's console on stderr, so an uncaught error can be asserted
            # on: a ReferenceError blanks the whole view while every Python test
            # passes.
            "--enable-logging=stderr", "--v=0",
            *flags, "--dump-dom", url,
        ]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=_ATTEMPT_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            return f"{chrome} {headless} drew no page within {_ATTEMPT_TIMEOUT_S}s"
        except OSError as exc:
            return f"{chrome} did not start: {exc}"
    if proc.returncode == 0 and "<html" in proc.stdout.lower():
        return Rendered.of(proc.stdout, tuple(console_errors(proc.stderr)))
    said = " | ".join(proc.stderr.strip().splitlines()[-3:])
    return f"{chrome} {headless} exited {proc.returncode} with no page: {said}"


#: Substrings that identify a JavaScript failure in a console line. Plain
#: containment rather than a regex: this list is the entire specification, and a
#: reader should not have to parse word boundaries to see what counts.
_JS_ERROR_TOKENS = (
    "Uncaught",
    "Error:",
    "is not a function",
    "is not defined",
)


def console_errors(stderr: str) -> list[str]:
    """Uncaught page errors from chrome's stderr, ignoring its own chatter.

    Only CONSOLE lines are considered, and only those naming a JS error type: a
    404 for a favicon and a deprecation notice are not defects in this page,
    whereas an uncaught ReferenceError means the view did not render at all.
    """
    found: list[str] = []
    for line in stderr.splitlines():
        if ":CONSOLE(" not in line and ":CONSOLE:" not in line:
            continue
        if any(token in line for token in _JS_ERROR_TOKENS):
            found.append(line.split("] ", 1)[-1].strip())
    return found


def markup(dom: str) -> str:
    """The rendered markup: comments, script and style bodies gone, tags kept.

    The view structural checks need, and the reason it exists as a view of its
    own rather than callers reading the raw dump: ``--dump-dom`` embeds the page's
    ENTIRE <script> source, so a pattern like ``<td class="side\\s*([^"]*)"``
    matches the template literal that generates the cell as readily as the cell
    itself.

    HTML COMMENTS GO FIRST, and that ordering is the whole correctness of this.
    The pattern below is non-greedy but it cannot tell a real opening tag from the
    tag name written inside a comment, so a comment naming a script tag would open
    a match running to the document's actual closing tag and delete everything
    between -- the entire body. A comment is neither structure nor code, so no
    caller wants it anyway.

    The text view cannot serve here because it also strips tags, which is
    exactly what a structural check reads.
    """
    dom = re.sub(r"<!--.*?-->", " ", dom, flags=re.S)
    return re.sub(r"<(script|style)\b.*?</\1>", " ", dom, flags=re.S | re.I)
