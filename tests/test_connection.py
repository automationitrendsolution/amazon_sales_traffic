"""Lost-connection recovery, against a fake connection (no MySQL needed)."""

from __future__ import annotations

import contextlib
import datetime as dt

import pymysql
import pytest

from amazon_sales_traffic.config import marketplaces as M
from amazon_sales_traffic.database import connection as db
from amazon_sales_traffic.services.sales_traffic_service import SyncRunner, WorkItem
from amazon_sales_traffic.utils import retry


@pytest.fixture(autouse=True)
def instant(monkeypatch):
    monkeypatch.setattr(db, "sleep", lambda seconds: retry.check_stop())


class FakeConn:
    """Behaves like PyMySQL around a dropped socket."""

    def __init__(self, refuse: int = 0) -> None:
        self.alive, self.refuse, self.connects = True, refuse, 0

    def close(self):
        self.alive = False

    def connect(self):
        if self.refuse:
            self.refuse -= 1
            raise pymysql.err.OperationalError(2003, "Can't connect")
        self.alive, self.connects = True, self.connects + 1

    def cursor(self):
        return contextlib.nullcontext(self)

    def execute(self, *args):
        if not self.alive:
            raise pymysql.err.InterfaceError(0, "")
        return 1

    def fetchone(self):
        return (1,)

    def commit(self):
        self.execute()

    def rollback(self):
        self.execute()


def test_transaction_recovers_from_a_closed_socket():
    conn = FakeConn()
    conn.alive = False
    assert db.run_in_transaction(conn, lambda cur: cur.execute("x")) == 1
    assert conn.connects == 1


def test_reconnect_keeps_trying_through_a_short_outage():
    conn = FakeConn(refuse=3)
    db.reconnect(conn)
    assert conn.alive


def test_reconnect_gives_up_with_a_database_error():
    with pytest.raises(db.DatabaseError):
        db.reconnect(FakeConn(refuse=99))


def test_lost_connection_during_a_locked_step_reports_the_real_error():
    conn = FakeConn()
    with pytest.raises(ValueError), db.named_lock(conn, "x"):
        conn.alive = False
        raise ValueError("real error")


def test_a_day_is_loaded_again_after_the_connection_drops(monkeypatch, settings):
    runner = SyncRunner(settings, "range")
    calls = []

    def load_report(*args):
        calls.append(args)
        if len(calls) == 1:
            raise pymysql.err.OperationalError(2013, "Lost connection")

    monkeypatch.setattr(runner, "load_report", load_report)
    item = WorkItem(M.BY_CODE["US"], dt.date(2026, 11, 16))
    runner._load_with_reconnect(FakeConn(), None, item, None, None)
    assert len(calls) == 2
