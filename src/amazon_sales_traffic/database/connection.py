"""MySQL connections, transactions and a cross-process named lock.

PyMySQL connections are not thread-safe, so every region worker opens its own. Transactions
are explicit (autocommit off); a deadlock, lock-wait timeout or dropped connection is retried
a bounded number of times - MySQL has already rolled the statement back in those cases.

A run waits on Amazon for minutes to hours, long enough for the server or a firewall to drop an
idle connection, so callers `reconnect()` after a wait instead of trusting the old socket.
"""

from __future__ import annotations

import contextlib

import pymysql

from ..config.settings import Settings
from ..utils.logger import get_logger
from ..utils.retry import backoff, sleep

log = get_logger("db")
LOCK_ERRORS = (1205, 1213)              # lock wait timeout, deadlock: the session stays usable


class DatabaseError(Exception):
    pass


def connect(s: Settings):
    try:
        return pymysql.connect(
            host=s.db_host, port=s.db_port, user=s.db_user, password=s.db_password,
            database=s.db_name, charset="utf8mb4", autocommit=False,
            connect_timeout=20, read_timeout=600, write_timeout=600,
            init_command="SET SESSION time_zone = '+00:00'")
    except pymysql.MySQLError as exc:
        raise DatabaseError(f"cannot connect to {s.db_user}@{s.db_host}:{s.db_port}/"
                            f"{s.db_name}: {exc.args[-1] if exc.args else exc}") from None


def reconnect(conn, attempts: int = 8) -> None:
    """Replace the session with a fresh one, waiting out a short outage (about 3 minutes).

    The old socket is closed without being tested first: pinging a connection a firewall
    silently dropped blocks until the TCP or read timeout, many minutes later."""
    for attempt in range(1, attempts + 1):
        with contextlib.suppress(Exception):
            conn.close()
        try:
            conn.connect()
            return
        except pymysql.MySQLError as exc:
            reason = exc.args[-1] if exc.args else exc
            if attempt == attempts:
                raise DatabaseError(f"cannot reconnect to the database: {reason}") from None
            wait = backoff(attempt, base=2, cap=60)
            log.warning("database reconnect failed (%s) - retry %d/%d in %.0fs", reason,
                        attempt, attempts, wait)
            sleep(wait)


# 2003 can't connect, 2006 gone away, 2013 lost connection, 2055 lost connection (SSL)
_CONNECTION_LOST = (2003, 2006, 2013, 2055)


def is_connection_lost(exc: BaseException) -> bool:
    """True when the connection itself is dead (not a SQL error), so a reconnect can fix it.

    After a 2013/2006 PyMySQL closes the socket and every later query on that connection
    raises InterfaceError(0, '') instantly - that must be treated as "lost" too.
    """
    if isinstance(exc, pymysql.err.InterfaceError):
        return True
    if isinstance(exc, pymysql.err.OperationalError):
        return bool(exc.args) and exc.args[0] in _CONNECTION_LOST
    return False


@contextlib.contextmanager
def connection(s: Settings):
    conn = connect(s)
    try:
        yield conn
    finally:
        with contextlib.suppress(Exception):
            conn.close()


def run_in_transaction(conn, work, attempts: int = 5):
    """Run work(cursor) in one transaction; commit, or roll back and retry transient errors."""
    for attempt in range(1, attempts + 1):
        try:
            with conn.cursor() as cur:
                result = work(cur)
            conn.commit()
            return result
        except (pymysql.err.OperationalError, pymysql.err.InterfaceError) as exc:
            with contextlib.suppress(Exception):
                conn.rollback()
            code = exc.args[0] if exc.args else 0
            lost = is_connection_lost(exc)
            if not (lost or code in LOCK_ERRORS) or attempt == attempts:
                raise
            wait = backoff(attempt, base=1, cap=30)
            log.warning("database error %s (%s) - retrying transaction %d/%d in %.0fs",
                        code, exc.args[-1] if exc.args else "", attempt, attempts, wait)
            sleep(wait)
            if lost:
                reconnect(conn)
        except Exception:
            with contextlib.suppress(Exception):
                conn.rollback()
            raise
    return None


@contextlib.contextmanager
def named_lock(conn, name: str, timeout: int = 120):
    """MySQL GET_LOCK: serialises schema changes across threads AND across processes."""
    with conn.cursor() as cur:
        cur.execute("SELECT GET_LOCK(%s, %s)", (name, timeout))
        got = cur.fetchone()[0]
    if got != 1:
        raise DatabaseError(f"could not take database lock {name!r} within {timeout}s")
    try:
        yield
    finally:
        # A dropped session has already released its lock; failing here would hide the real error.
        with contextlib.suppress(pymysql.MySQLError), conn.cursor() as cur:
            cur.execute("SELECT RELEASE_LOCK(%s)", (name,))
            cur.fetchone()
