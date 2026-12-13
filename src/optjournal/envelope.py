"""What a running launcher and the code it starts rely on across releases.

Two releases meet at every update: a friend's launcher is the previous
release's code when it swaps this one in, runs it with the argv and the
variables it was built with, and reads its exit code. So a name, a code or a
line here is frozen once released, and new ones may be added. The probe's
limits and uv's folders are here because the launcher and the package must look
the same way, not because a release reads another's.

`launcher/app.py` cannot import the package (see its docstring), so it keeps its
own copy of each value under the same name, and `tests/test_updates.py` holds
the two equal. Stdlib only and nothing from the package, so any module may
hold it.
"""

#: Where a verified release waits for the launcher, beside the code.
STAGING = ".update-staging"
#: Written last into `STAGING`: a staging folder without it is a download that
#: was interrupted, and the launcher ignores it. The launcher deletes it only
#: once the swap is complete, so it also marks a swap still to finish.
READY = ".ready"
#: Where the code a swap replaces waits, as `OLD-<version>` for the version going
#: in, until the swap is whole, so a swap that fails can be put back.
OLD = ".update-old"
#: The exit code that asks the launcher to start the server again: an update
#: or a journal import is waiting, or the page asked. sysexits' EX_TEMPFAIL.
RESTART = 75

#: What the launcher runs after `uv run --frozen --no-dev optjournal`: the
#: journal brought home, then the server on the launcher's port.
PREPARE = "prepare"
SERVE = "serve"
PORT_FLAG = "--port"

#: The start of the line `serve` prints, and flushes, once it is listening: the
#: launcher opens the page when it reads it, however long a first start takes.
READY_LINE = "optjournal UI on "

#: Where the server binds and the launcher opens the page.
HOST = "127.0.0.1"
DEFAULT_PORT = 8765
#: Moves the port, for running a second copy beside the first.
PORT_ENV = "OPTJOURNAL_PORT"
#: Set by the launcher on what it runs, which is what lets the page restart the
#: server and update it in place.
SUPERVISED_ENV = "OPTJOURNAL_SUPERVISED"
#: Where uv is found: the variable the Start files and `uv run` export, then the
#: PATH, then the folders under the home folder that uv's installers write to,
#: which a double-clicked Start file's PATH need not include.
UV_ENV = "UV"
UV_DIRS = (".local/bin", ".cargo/bin")
#: Set by the launcher on `prepare`, holding what it printed when the release it
#: was to swap in did not go in, so the next server can say why.
UPDATE_FAILED_ENV = "OPTJOURNAL_UPDATE_FAILED"

#: The serving probe: a GET of this path answers JSON naming the app and the
#: server's boot. Releases up to 0.5.4 answer it 404, so the probe then reads
#: the title of the page at `/`, which names the app. Each read takes at most
#: `PROBE_BYTES` and both share one `PROBE_S` deadline, so another program on
#: the port (AnkiConnect's default is 8765 too) or one that streams there is
#: told apart in bounded time.
PROBE_PATH = "/api/ping"
APP = "optjournal"
PROBE_BYTES = 4096
PROBE_S = 2.0
