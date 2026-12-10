"""What `optjournal serve` hands the web server, and where it logs."""

from __future__ import annotations

import pytest

from optjournal import envelope, logs, web
from optjournal.cli import main
from optjournal.config import HOME_ENV, Home, default_home


def _serve_kwargs(monkeypatch, argv: list[str]) -> dict:
    captured: dict = {}
    monkeypatch.setattr(web, "serve", lambda **kw: captured.update(kw))
    # Its log would land beside the DEFAULT journal, outside the test's folders.
    monkeypatch.setattr(logs, "configure", lambda *a, **kw: None)
    assert main(argv) == 0
    return captured


def test_demo_flag_redirects_both_paths(monkeypatch):
    kw = _serve_kwargs(monkeypatch, ["serve", "--demo"])
    assert kw["db_path"] == default_home().demo.journal
    assert kw["archive_dir"] == default_home().demo.archive


def test_without_demo_the_real_paths_are_served(monkeypatch):
    kw = _serve_kwargs(monkeypatch, ["serve"])
    assert kw["db_path"] == default_home().journal
    assert kw["archive_dir"] == default_home().archive


def test_an_explicit_path_wins_over_demo(monkeypatch, tmp_path):
    kw = _serve_kwargs(
        monkeypatch, ["serve", "--demo", "--db", str(tmp_path / "mine.db")]
    )
    assert kw["db_path"] == tmp_path / "mine.db"
    assert kw["archive_dir"] == default_home().demo.archive


def test_serve_falls_back_to_the_query_id_in_the_environment(monkeypatch):
    """`serve` hands over no id. Resolved per request, the environment's id is
    found and named as its source."""
    from optjournal import settings

    monkeypatch.setenv("OPTJOURNAL_QUERY_ID", "7000001")
    kw = _serve_kwargs(monkeypatch, ["serve"])
    served = settings.read(Home(kw["db_path"], kw["archive_dir"]), query_id=kw["query_id"])
    assert served.query_id == settings.Resolved("7000001", settings.Source.ENVIRONMENT)


def test_an_explicit_query_id_beats_the_environment(monkeypatch):
    monkeypatch.setenv("OPTJOURNAL_QUERY_ID", "from-env")
    kw = _serve_kwargs(monkeypatch, ["serve", "--query-id", "explicit"])
    assert kw["query_id"] == "explicit"


def test_the_stored_query_id_is_not_frozen_into_the_server(monkeypatch, tmp_path):
    """Only the flag is handed to the server and the scheduler. The environment
    and the id saved in Settings are read per request and per run, so an id saved
    after startup reaches the Run button and the scheduled sync."""
    from optjournal import settings

    monkeypatch.delenv("OPTJOURNAL_QUERY_ID", raising=False)
    settings.update(Home.at(tmp_path), query_id="111111")
    monkeypatch.setenv(HOME_ENV, str(tmp_path))
    assert _serve_kwargs(monkeypatch, ["serve"])["query_id"] is None


@pytest.mark.parametrize(("flags", "on_stderr"), [
    ([], ["a job failed"]),
    (["-q"], []),
    (["-v"], ["a tick ran", "a job failed"]),
])
def test_serve_logs_every_job_to_its_file_and_stderr_at_its_own_level(
        monkeypatch, tmp_path, capsys, flags, on_stderr):
    """The file beside the journal records the jobs' INFO lines whatever the
    flags. Stderr says what -v, -q or the quiet default asks for, and no more."""
    import logging

    monkeypatch.setattr(web, "serve", lambda **kw: False)
    top = logging.getLogger()
    held, level = top.handlers[:], top.level
    top.handlers.clear()          # a process nothing has configured yet, as `serve` is
    try:
        assert main(["serve", *flags, "--db", str(tmp_path / "journal.db"),
                     "--archive", str(tmp_path / "raw")]) == 0
        log = logging.getLogger("optjournal.scheduler")
        log.info("a tick ran")
        log.warning("a job failed")
        for handler in top.handlers:
            handler.flush()
        written = logs.log_path(Home.at(tmp_path)).read_text(encoding="utf-8")
    finally:
        for handler in top.handlers:
            if handler not in held:
                handler.close()
        top.handlers[:] = held
        top.setLevel(level)
    said = capsys.readouterr().err
    assert [line for line in ("a tick ran", "a job failed") if line in said] == on_stderr
    assert "a tick ran" in written and "a job failed" in written


def test_serve_binds_the_port_its_variable_names_unless_one_is_given(monkeypatch):
    """The launcher and `update` look for the server at `$OPTJOURNAL_PORT`, so a
    server started by hand with the variable set must be there."""
    monkeypatch.setenv(envelope.PORT_ENV, "9123")
    assert _serve_kwargs(monkeypatch, ["serve"])["port"] == 9123
    assert _serve_kwargs(monkeypatch, ["serve", "--port", "9124"])["port"] == 9124
    monkeypatch.delenv(envelope.PORT_ENV)
    assert _serve_kwargs(monkeypatch, ["serve"])["port"] == envelope.DEFAULT_PORT
