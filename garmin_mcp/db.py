"""Read-only access to the database for the MCP tools.

Two locks on the door: the file is opened with ``mode=ro`` and ``query_only``
is on. While the sync commits, the database is locked for a moment; the busy
timeout waits for that.
"""

import sqlite3
from contextlib import contextmanager

from garmin_mcp import settings


class NoDatabase(Exception):
    pass


@contextmanager
def readonly():
    """A fresh connection per tool call: cheap, and nothing shared between threads."""
    if not settings.DB_PATH.exists():
        raise NoDatabase("no database yet: log in to Garmin and run the sync first")
    conn = sqlite3.connect(f"file:{settings.DB_PATH}?mode=ro", uri=True, timeout=10.0)
    try:
        conn.execute("PRAGMA query_only = ON")
        yield conn
    finally:
        conn.close()


def query(conn: sqlite3.Connection, sql: str, params=()) -> list[tuple]:
    return conn.execute(sql, params).fetchall()


def has_table(conn: sqlite3.Connection, name: str) -> bool:
    return bool(query(conn, "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)))


def columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in query(conn, f"PRAGMA table_info({table})")}
