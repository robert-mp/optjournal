"""Tests for stored preferences and the query id's precedence.

Every case runs against a `tmp_path` home, so nothing here can read or write the
developer's own `.optjournal.json`, which is the whole risk in testing a module
whose entire job is one file.
"""

from __future__ import annotations

import json
import threading

import pytest

from optjournal import config, settings
from optjournal.config import Home, Refused
from optjournal.locks import locked

#: A tile arrangement the grid can hold that is not the default, so it is stored.
FOUR = ["net_pnl", "trades", "win_rate", "profit_factor"]



def _stored(root):
    """What `settings.read` reads for the journal kept in `root`."""
    return settings.read(Home.at(root))

@pytest.mark.parametrize("damage", [
    None,                   # absent, as in a fresh clone, the ordinary case
    "",                     # truncated to nothing
    "{",                    # interrupted mid-write
    "null",                 # valid JSON, not an object
    "[1, 2, 3]",            # valid JSON, wrong shape
    "not json at all",
])
def test_damage_reads_as_absence_rather_than_raising(tmp_path, damage):
    """A preference file must never be able to stop the journal.

    The data is in SQLite and `raw/`; this file holds preferences. So an absent
    file reads as no preferences, which lets every caller read each setting's
    default and never branch on whether the file exists, and every kind of
    damage answers the same way: the journal comes up with defaults rather than
    a traceback. Same rule as `flex._read_state`.
    """
    if damage is not None:
        Home.at(tmp_path).settings.write_text(damage, encoding="utf-8")
    assert settings.read(Home.at(tmp_path)).stored == {}
    assert _stored(tmp_path).query_id.value is None
    assert _stored(tmp_path).tiles is None


@pytest.mark.parametrize(("saved", "epoch"), [
    ("2026-10-21T18:00:00+00:00", 1792605600), ("yesterday", None), (5, None), (None, None),
])
def test_when_a_token_was_stored_reads_only_as_a_stamp(tmp_path, saved, epoch):
    """The collection status reads when a token was last stored, and a hand edit
    that is not a stamp reads as never, as any other damage reads as absence."""
    Home.at(tmp_path).settings.write_text(json.dumps({"token_saved": saved}), encoding="utf-8")
    assert _stored(tmp_path).token_saved == epoch


def test_a_token_stored_where_the_settings_cannot_be_written_still_stands(tmp_path, caplog):
    """A token is stored before its stamp, so a settings file a hand edit broke
    costs only the stamp, said in the log, never the store."""
    Home.at(tmp_path).settings.write_text("{", encoding="utf-8")
    settings.token_stored(Home.at(tmp_path))
    assert "could not record that a token was stored" in caplog.text
    assert Home.at(tmp_path).settings.read_text(encoding="utf-8") == "{"


def test_a_token_stored_while_another_holds_the_settings_still_stands(
        tmp_path, caplog, monkeypatch):
    """A settings file held past the lock's wait, by another process's save, costs
    only the stamp, as a file that cannot be written does."""
    home = Home.at(tmp_path)
    monkeypatch.setattr(settings, "locked", lambda path: locked(path, timeout_s=0))
    with locked(home.settings_lock):
        settings.token_stored(home)
    assert "could not record that a token was stored" in caplog.text
    assert settings.read(home).token_saved is None


def test_a_save_refuses_to_replace_a_file_a_hand_edit_broke(tmp_path):
    """`read` fails open, so a file with a typo reads as no preferences. A save
    merges into what it reads, so saving over that file would store the one new
    value and drop every other. It refuses instead, and once the typo is fixed
    every stored preference is still there."""
    home = Home.at(tmp_path)
    kept = {"query_id": "111111", "confirm_query_id": "222222", "tiles": FOUR, "dev": True}
    settings.update(home, **kept)
    typo = home.settings.read_text(encoding="utf-8").replace('"dev": true,', '"dev": true')
    home.settings.write_text(typo, encoding="utf-8")
    assert settings.read(home).stored == {}, "a damaged file no longer reads as absence"
    with pytest.raises(Refused) as refused:
        settings.update(home, query_id="333333")
    assert refused.value.kind == "settings" and str(home.settings) in str(refused.value)
    assert home.settings.read_text(encoding="utf-8") == typo, "the damaged file was replaced"
    home.settings.write_text(typo.replace('"dev": true', '"dev": true,'), encoding="utf-8")
    assert settings.read(home).stored == kept


def test_none_deletes_a_preference_rather_than_storing_a_null(tmp_path):
    """"Back to the default" is spelled `None`, and leaves no trace.

    Storing null would make every reader distinguish "chosen as empty" from
    "never chosen", a distinction no caller wants: `tiles=None` means the page
    is back on the default, which is exactly the state a fresh install is in.
    """
    settings.update(Home.at(tmp_path), query_id="7000001", tiles=FOUR)
    settings.update(Home.at(tmp_path), tiles=None)
    assert settings.read(Home.at(tmp_path)).stored == {"query_id": "7000001"}
    assert "tiles" not in Home.at(tmp_path).settings.read_text(encoding="utf-8")


def test_an_unknown_key_is_refused_at_the_call_site(tmp_path):
    """A typo must fail loudly, not become a preference that never applies.

    The failure a free-form settings dict invites is silent: `update(qurey_id=…)`
    writes a key nothing reads, the page keeps showing the default, and there is
    nothing to notice.
    """
    with pytest.raises(ValueError, match="not settings this journal stores"):
        settings.update(Home.at(tmp_path), qurey_id="7000001")
    assert settings.read(Home.at(tmp_path)).stored == {}, "a refused write must store nothing"


@pytest.mark.parametrize(("values", "says"), [
    ({"query_id": "²³ abc"}, "is not a Flex query id"),
    ({"confirm_query_id": "١٢٣"}, "is not a Flex query id"),
    ({"query_id": "12³"}, "is not a Flex query id"),
    ({"confirm_query_id": "1" * (settings.QUERY_ID_LENGTH + 1)}, "is not a Flex query id"),
    ({"tiles": "net_pnl"}, "list"),
    ({"tiles": ["net_pnl", 3, "trades", "wins"]}, "list"),
    ({"tiles": ["net_pnl", "trades", "wins", "sharpe"]}, "unknown tile(s): sharpe"),
    ({"tiles": ["net_pnl", "net_pnl", "trades", "wins"]}, "twice"),
    ({"tiles": ["net_pnl", "trades", "wins"]}, "3 tiles leaves an empty cell"),
])
def test_a_value_the_page_would_refuse_is_refused_with_its_reason(tmp_path, values, says):
    """`update` holds every value to the page's rules, because `optjournal setup
    --query-id` saves through it too and must not store an id IBKR can only
    refuse. Each tile rule is one the page depends on, and the reason is what it
    shows."""
    with pytest.raises(Refused) as refused:
        settings.update(Home.at(tmp_path), **values)
    assert says in str(refused.value) and refused.value.kind in values
    assert settings.read(Home.at(tmp_path)).stored == {}, "a refused value was stored"


def test_a_query_id_of_the_longest_length_is_stored(tmp_path):
    """The bound refuses one digit past `QUERY_ID_LENGTH`, so an id of exactly that
    many is the longest one stored."""
    longest = "1" * settings.QUERY_ID_LENGTH
    settings.update(Home.at(tmp_path), query_id=longest)
    assert settings.read(Home.at(tmp_path)).stored == {"query_id": longest}


def test_a_tile_list_the_grid_can_hold_is_stored_and_the_default_as_absence(tmp_path):
    everything = list(settings.DASHBOARD_TILES)
    settings.update(Home.at(tmp_path), tiles=everything)
    assert settings.read(Home.at(tmp_path)).stored == {"tiles": everything}
    settings.update(Home.at(tmp_path), tiles=list(settings.TILE_DEFAULT))
    assert settings.read(Home.at(tmp_path)).stored == {}


@pytest.mark.parametrize("tiles", [
    ["net_pnl", "trades", "wins"],
    ["net_pnl", "trades", "wins", "retired"],
    ["net_pnl", "net_pnl", "trades", "wins"],
    "net_pnl",
    [],
])
def test_a_stored_tile_list_update_would_refuse_reads_as_the_default(tmp_path, tiles):
    """The file is hand-editable and a tile can be retired after a reader chose
    it, so the rule `update` holds a list to on the way in is held on the way out
    too, and the page is never handed a list it cannot draw."""
    Home.at(tmp_path).settings.write_text(json.dumps({"tiles": tiles}), encoding="utf-8")
    assert _stored(tmp_path).tiles is None


@pytest.mark.parametrize(("key", "env"), [("query_id", "OPTJOURNAL_QUERY_ID"),
                                          ("confirm_query_id", "OPTJOURNAL_CONFIRM_QUERY_ID")])
def test_each_id_names_the_step_that_supplies_it(tmp_path, monkeypatch, key, env):
    """Which step answers decides whether the settings page may offer the field,
    and an argument or a variable holding the file's own value still answers:
    saving a different id would not take effect."""
    monkeypatch.delenv(env, raising=False)
    home, Resolved, Source = Home.at(tmp_path), settings.Resolved, settings.Source

    def resolved(argument=None):
        return getattr(settings.read(home, **{key: argument}), key)

    assert resolved() == Resolved(None, Source.UNSET)
    settings.update(home, **{key: "111111"})
    assert resolved() == Resolved("111111", Source.STORED)
    assert resolved("111111") == Resolved("111111", Source.ARGUMENT)
    monkeypatch.setenv(env, " 111111 ")
    assert resolved() == Resolved("111111", Source.ENVIRONMENT)
    assert resolved("333333") == Resolved("333333", Source.ARGUMENT)


def test_a_blank_value_is_absence_at_every_level(tmp_path, monkeypatch):
    """`--query-id ''` is not a query id, and neither is an exported empty var.

    Treating either as real would send IBKR a request for a query that cannot
    exist, and the reply to that is indistinguishable from a genuine failure.
    """
    settings.update(Home.at(tmp_path), query_id="111111")
    monkeypatch.setenv("OPTJOURNAL_QUERY_ID", "   ")
    assert settings.read(Home.at(tmp_path), query_id="  ").query_id.value == "111111", (
        "a blank argument and a blank environment both fall through"
    )


def test_stored_values_are_stripped_so_a_pasted_id_still_works(tmp_path):
    """An id pasted with a trailing newline is the same id.

    Whitespace surviving into the URL is a 400 from IBKR describing a query that
    looks correct in every log line that reports it.
    """
    settings.update(Home.at(tmp_path), query_id=" 7000001\n")
    assert _stored(tmp_path).query_id.value == "7000001"


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", "on", True])
def test_dev_reads_the_recognised_yeses_as_on(tmp_path, value):
    settings.update(Home.at(tmp_path), dev=value)
    assert _stored(tmp_path).dev is True, f"{value!r} should enable dev mode"


@pytest.mark.parametrize("value", ["0", "false", "no", "off", "", "maybe", "2"])
def test_dev_fails_closed_on_anything_unrecognised(tmp_path, value):
    """Not a recognised yes is off, so a stray value never reads as on."""
    settings.update(Home.at(tmp_path), dev=value)
    assert _stored(tmp_path).dev is False, f"{value!r} should NOT enable dev"


def test_dev_precedence_is_environment_then_stored(tmp_path, monkeypatch):
    """Env beats the file, matching `query_id`; there is no argument step.

    A blank or whitespace env value is absence, not "off". An exported-but-empty
    variable falls through to the stored flag rather than forcing dev off.
    """
    monkeypatch.delenv(config.DEV_ENV, raising=False)
    settings.update(Home.at(tmp_path), dev=True)
    assert _stored(tmp_path).dev is True, "the stored flag should apply"

    monkeypatch.setenv(config.DEV_ENV, "0")
    assert _stored(tmp_path).dev is False, "a set env value beats the file"

    monkeypatch.setenv(config.DEV_ENV, "   ")
    assert _stored(tmp_path).dev is True, (
        "a blank env value is absence, so the stored flag applies -- as with query_id"
    )

    monkeypatch.setenv(config.DEV_ENV, "1")
    (tmp_path / "none").mkdir()
    assert _stored(tmp_path / "none").dev is True, "env alone turns dev on with no file"


def test_the_first_save_on_a_fresh_machine_creates_the_folder(tmp_path):
    """`optjournal setup` is the README's first terminal step, and on a fresh machine
    the per-user folder does not exist yet. The save must create it rather than
    fail on the staging file inside a directory nobody made."""
    home = tmp_path / "Library" / "Application Support" / "optjournal"
    settings.update(Home.at(home), query_id="7000001")
    assert settings.read(Home.at(home)).query_id.value == "7000001"


def test_concurrent_saves_keep_every_value(tmp_path):
    """The settings page saves each field on its own request, so two saves
    can overlap. Each read-merge-write must see the other's result, and neither
    may fail on a staging file the other already renamed away."""
    values = {"query_id": "111111", "confirm_query_id": "222222",
              "tiles": FOUR, "dev": True}
    errors: list[BaseException] = []
    barrier = threading.Barrier(len(values))

    def save(key: str) -> None:
        barrier.wait()
        try:
            for _ in range(25):
                settings.update(Home.at(tmp_path), **{key: values[key]})
        except BaseException as exc:  # reported below
            errors.append(exc)

    threads = [threading.Thread(target=save, args=(k,)) for k in values]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert settings.read(Home.at(tmp_path)).stored == values
    assert not list(tmp_path.glob("*.tmp")), "a staging file was left behind"


def test_a_save_waits_for_another_process_holding_the_settings_lock(tmp_path):
    """Across processes the lock is an OS file lock, so a second
    process (a `setup` run while `serve` saves) waits instead of interleaving.
    Two opens of one file conflict even inside one process, which is what lets
    a thread stand in for the other process here."""
    with locked(Home.at(tmp_path).settings_lock):
        writer = threading.Thread(
            target=lambda: settings.update(Home.at(tmp_path), query_id="7000001"))
        writer.start()
        writer.join(0.3)
        assert writer.is_alive(), "the save did not wait for the lock holder"
        assert settings.read(Home.at(tmp_path)).stored == {}
    writer.join(5)
    assert settings.read(Home.at(tmp_path)).stored == {"query_id": "7000001"}


def test_a_byte_order_mark_does_not_hide_the_settings(tmp_path):
    """Windows Notepad can save UTF-8 with a byte order mark. Reading that as
    damage would show every setting as unset and refuse every save."""
    Home.at(tmp_path).settings.write_text(
        '﻿{"query_id": "7000001", "confirm_query_id": "7000002"}', encoding="utf-8")
    assert _stored(tmp_path).stored == {"query_id": "7000001", "confirm_query_id": "7000002"}
    settings.update(Home.at(tmp_path), tiles=FOUR)
    assert settings.read(Home.at(tmp_path)).stored["query_id"] == "7000001"
