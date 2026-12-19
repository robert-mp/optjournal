"""Trade designations use the opening fills and the shares that could cover them."""

from contextlib import closing

import pytest
from conftest import connect_migrated, journal_of

from optjournal import ibkr
from optjournal.cards import Books
from optjournal.collateral import COVERED, SECURED, Collateral, save
from optjournal.config import Refused
from optjournal.stored import orders
from optjournal.strategies import fill_shapes, position_groups


def options(conn):
    cards = position_groups(Books(conn)[ibkr.OPT].campaigns, orders(conn, ibkr.OPT), marks={})
    return {c.anchor: c for c in Collateral(conn, cards).apply(cards)}


def shares(conn, day, amount, account="U1"):
    conn.execute(
        "INSERT INTO position_snapshots (report_date,conid,account_id,symbol,asset_category,"
        " position,currency,fx_rate_to_base,raw,source_file,ingested_at)"
        " VALUES (?,'101',?,'SPY','STK',?,'USD',1,'{}','t.xml','now')",
        (day, account, amount))


def test_cash_secured_uses_all_opening_orders_and_contract_multiplier_after_reload(tmp_path):
    path = tmp_path / "journal.db"
    with closing(connect_migrated(path)) as conn:
        journal_of(conn, [("1", "U1", "11", "2026-08-03 10:00:00", -1, "O", 0),
                          ("2", "U1", "12", "2026-08-03 10:00:04", -2, "O", 0),
                          ("3", "U1", "13", "2026-08-10 10:00:00", 3, "C", 32)])
        conn.execute("UPDATE trades SET multiplier=20, currency='CAD', strike=15.5")
        c = options(conn)["11"]
        assert c.collateral["quantity"] == 3 * 20 * 15.5 and c.collateral["currency"] == "CAD"
        assert c.strategy == "Short put"
        with pytest.raises(Refused):
            save(conn, "11", "t:2", SECURED, True)
        save(conn, "11", "t:1", SECURED, True)
        save(conn, "11", "t:1", SECURED, True)
        conn.commit()
    with closing(connect_migrated(path)) as conn:
        c = options(conn)["11"]
        assert c.strategy == "Cash-secured put" and c.realized_pnl.base == 32
        assert fill_shapes([c])["3"] == c.strategy
        save(conn, "11", "t:1", SECURED, False)
        assert options(conn)["11"].strategy == "Short put"


def test_covered_call_uses_dated_balances_and_reserves_replacement_legs(tmp_path):
    with closing(connect_migrated(tmp_path / "journal.db")) as conn:
        journal_of(conn, [
            ("1", "U1", "11", "2026-08-03 10:00:00", -1, "O", 0, "A"),
            ("2", "U1", "12", "2026-08-05 10:00:00", 1, "C", 10, "A"),
            ("3", "U1", "13", "2026-08-05 10:00:05", -1, "O", 0, "B"),
            ("4", "U1", "14", "2026-08-06 10:00:00", -1, "O", 0, "C"),
            ("5", "U1", "15", "2026-08-10 10:00:00", 1, "C", 10, "B"),
            ("6", "U1", "16", "2026-08-10 10:10:00", 1, "C", 10, "C"),
        ])
        conn.execute("UPDATE trades SET put_call='C',underlying_conid='101'")
        shares(conn, "2026-08-01", 1000, account="U2")
        shares(conn, "2026-08-07", 1000)
        assert options(conn)["11"].collateral["unavailable"]
        shares(conn, "2026-08-01", 100)
        save(conn, "11", "t:1", COVERED, True)
        assert options(conn)["11"].strategy == "Covered call"
        with pytest.raises(Refused, match="Too few"):
            save(conn, "14", "t:4", COVERED, True)
        # Backdating the first call cannot displace a link on the later call either.
        save(conn, "11", "t:1", COVERED, False)
        save(conn, "14", "t:4", COVERED, True)
        with pytest.raises(Refused, match="Too few"):
            save(conn, "11", "t:1", COVERED, True)
        shares(conn, "2026-08-05", 200)
        save(conn, "11", "t:1", COVERED, True)
        assert options(conn)["11"].collateral["share_conid"] == "101"


def test_covered_call_validates_partial_fills_in_execution_order(tmp_path):
    with closing(connect_migrated(tmp_path / "journal.db")) as conn:
        journal_of(conn, [
            ("1", "U1", "11", "2026-08-03 10:00:00", -1, "O", 0, "A"),
            ("2", "U1", "12", "2026-08-03 10:00:04", 100, "O", 0, "101"),
            ("3", "U1", "13", "2026-08-03 10:00:04", -1, "O", 0, "A"),
        ])
        conn.execute("UPDATE trades SET put_call='C',underlying_conid='101'")
        conn.execute("UPDATE trades SET asset_category='STK',symbol='SPY',put_call=NULL"
                     " WHERE trade_id='2'")
        shares(conn, "2026-08-01", 100)
        assert options(conn)["11"].collateral["quantity"] == 200
        save(conn, "11", "t:1", COVERED, True)
        save(conn, "11", "t:1", COVERED, False)
        conn.execute("UPDATE trades SET date_time=NULL WHERE trade_id='2'")
        with pytest.raises(Refused, match="Too few"):
            save(conn, "11", "t:1", COVERED, True)
