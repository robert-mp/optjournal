"""The one JSON GET every feed shares, and the one error it raises."""

from __future__ import annotations

import io
import socket
import threading
import time
import urllib.error

import pytest

from optjournal import net
from optjournal.net import FetchError, get_json


@pytest.mark.parametrize("mode", ["truncated", "hangup"])
def test_a_reply_broken_off_mid_way_is_a_fetch_error(broken_http, mode):
    """`IncompleteRead` is an `http.client.HTTPException`, not an `OSError`.

    Escaping a fetcher's own error type, one truncated body would abort a whole
    run or answer a quotes refresh with a 500. `RemoteDisconnected` is here too.
    Every feed reaches the network through this function, so this is the one
    place that has to name them.
    """
    said = "IncompleteRead" if mode == "truncated" else "RemoteDisconnected"
    with pytest.raises(FetchError, match=f"^SPY quote: {said}: ") as caught:
        get_json(broken_http(mode), what="SPY quote")
    assert caught.value.status is None


@pytest.fixture
def trickled():
    """A local server whose ten-byte reply arrives a byte every 0.05 s, so no
    single read waits long enough to trip a socket timeout of 0.2 s."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def serve() -> None:
        try:
            conn, _ = listener.accept()
            with conn:
                conn.recv(65536)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n")
                for _ in range(10):
                    time.sleep(0.05)
                    conn.sendall(b"x")
        except OSError:      # the client gave up, or never came
            return

    threading.Thread(target=serve, daemon=True).start()
    yield f"http://127.0.0.1:{listener.getsockname()[1]}/"
    listener.close()


@pytest.mark.parametrize("stall", ["lookup", "trickle"])
def test_a_request_without_its_whole_reply_within_its_bound_is_a_fetch_error(
        monkeypatch, trickled, stall):
    """`within_s` bounds the whole request, which a socket's timeout does not: it
    bounds each read, which a reply trickled faster never trips, and not the
    lookup of the host's name at all. Every wait derived from a request's bound
    (`flex.FETCH_WORST_CASE_S`, the lock waits and the restart's) rests on it."""
    url = trickled
    if stall == "lookup":
        def slow_lookup(*_a, **_k):
            time.sleep(3)
            raise socket.gaierror("no answer")

        monkeypatch.setattr(socket, "getaddrinfo", slow_lookup)
        url = "http://feed.invalid/"
    began = time.monotonic()
    with pytest.raises(FetchError, match="^feed: TimeoutError: timed out$"):
        net.get(url, what="feed", timeout_s=0.2, within_s=0.2)
    assert time.monotonic() - began < 2.0


def test_a_request_given_up_on_stops_reading_at_its_deadline(trickled):
    """The caller stops waiting at the deadline, and so does the request's own
    thread, so requests given up on do not pile up reading what a server trickles
    to them, each holding a socket a pool of workers no longer counts."""
    with pytest.raises(FetchError, match="timed out"):
        net.get(trickled, what="given up", timeout_s=0.2, within_s=0.2)
    reading = [t for t in threading.enumerate() if t.name == "get given up"]
    for thread in reading:
        thread.join(0.2)
    assert not [t for t in reading if t.is_alive()]


def test_a_reply_that_keeps_arriving_is_read_whole_however_short_the_silence_it_is_cut_at(
        trickled):
    assert net.get(trickled, what="feed", timeout_s=0.4, within_s=10.0) == b"x" * 10


def test_a_server_gone_silent_is_cut_at_the_silence_not_at_the_whole_bound():
    """A download given minutes to arrive whole still ends at the first silence
    longer than `timeout_s`, as a reply that has stopped coming."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    began = time.monotonic()
    try:
        with pytest.raises(FetchError, match="^download: .*timed out"):
            net.get(f"http://127.0.0.1:{listener.getsockname()[1]}/", what="download",
                    timeout_s=0.2, within_s=30.0)
    finally:
        listener.close()
    assert time.monotonic() - began < 3.0


def test_an_http_error_carries_its_status_and_the_servers_delay(monkeypatch):
    """The callers read the status (404, 403, 429), so it travels as a number."""

    def limited(*_a, **_k):
        raise urllib.error.HTTPError("u", 429, "Too Many", {"retry-after": "92"}, None)

    monkeypatch.setattr(net.urllib.request, "urlopen", limited)
    with pytest.raises(FetchError, match="^calendar: HTTP 429$") as caught:
        get_json("https://example.invalid/", what="calendar")
    assert (caught.value.status, caught.value.retry_after) == (429, "92")


@pytest.mark.parametrize(("code", "named"), [(404, net.NotFound), (429, net.RateLimited),
                                             (503, FetchError)])
def test_a_status_every_feed_means_alike_is_raised_by_its_name(monkeypatch, code, named):
    def answered(*_a, **_k):
        raise urllib.error.HTTPError("u", code, "said", {}, None)

    monkeypatch.setattr(net.urllib.request, "urlopen", answered)
    with pytest.raises(FetchError) as caught:
        get_json("https://example.invalid/", what="feed")
    assert type(caught.value) is named and caught.value.status == code


def _feeds():
    from datetime import date

    from optjournal import earnings, feeds, marketdata, tasty

    return {
        "yahoo bars": lambda: marketdata.fetch_bars("SPY", bar_size="1d", start=1, end=2),
        "yahoo quote": lambda: marketdata.fetch_quote("SPY"),
        "forexfactory": feeds.fetch_calendar_week,
        "nasdaq calendar": lambda: feeds.fetch_calendar_day(date(2026, 10, 21)),
        "tastytrade": lambda: tasty.exchange(tasty.Credentials("secret", "refresh")),
        "nasdaq earnings": lambda: earnings.fetch_earnings("SPY"),
    }


@pytest.mark.parametrize("feed", list(_feeds()))
def test_every_feed_is_asked_under_optjournals_own_name(monkeypatch, feed):
    """Every feed is told which optjournal asks, and none is told a browser does:
    Yahoo answered a browser's name with 429 and Nasdaq left it unanswered, which
    stopped the daily closes and the calendar ahead."""
    from optjournal.config import current_version

    asked = []

    def unreachable(request, *_a, **_k):
        asked.append(request.get_header("User-agent"))
        raise urllib.error.URLError("no route")

    monkeypatch.setattr(net.urllib.request, "urlopen", unreachable)
    with pytest.raises(FetchError):
        _feeds()[feed]()
    assert asked == [f"optjournal/{current_version()}"]


@pytest.mark.parametrize("feed", list(_feeds()))
def test_every_feed_fails_with_the_one_family(monkeypatch, feed):
    """Every feed fails as a `FetchError`, a 404 as `NotFound`, and a page that
    is not JSON answered 200 as one too, so a fan-out over any feed catches one
    type to keep one dead symbol from failing the rest."""

    def unreachable(*_a, **_k):
        raise urllib.error.URLError("no route")

    monkeypatch.setattr(net.urllib.request, "urlopen", unreachable)
    with pytest.raises(FetchError):
        _feeds()[feed]()

    def missing(*_a, **_k):
        raise urllib.error.HTTPError("u", 404, "Not Found", {}, None)

    monkeypatch.setattr(net.urllib.request, "urlopen", missing)
    with pytest.raises(net.NotFound):
        _feeds()[feed]()

    def maintenance(*_a, **_k):
        return io.BytesIO(b"<html>down for maintenance</html>")

    monkeypatch.setattr(net.urllib.request, "urlopen", maintenance)
    with pytest.raises(FetchError):
        _feeds()[feed]()
