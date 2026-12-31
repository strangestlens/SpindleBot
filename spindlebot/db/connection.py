"""
SQLite connection helpers for the SpindleBot database.

`open_db()` is the normal entry point: it connects, applies pragmas, and brings
the schema up to the latest version. `connect()` is the lower-level primitive
(no migration) used by tests and by migration code itself.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from spindlebot.db.migrations import migrate


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open a connection with SpindleBot's standard pragmas. No migration."""
    path = Path(db_path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def open_db(db_path: str | Path) -> sqlite3.Connection:
    """Connect and migrate to the latest schema version."""
    conn = connect(db_path)
    migrate(conn)
    return conn


LOCK_RETRIES = 50  # 5 seconds at 100 ms per busy/locked response


def copy_database(source: Path, destination: Path) -> None:
    """Copy committed pages (including WAL) to a private, empty staging file."""
    from contextlib import closing

    from spindlebot.db.repositories.backup_repo import validate

    retries = 0

    def progress(status, remaining, total):
        nonlocal retries
        if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            if retries >= LOCK_RETRIES:
                raise TimeoutError("SQLite database busy during backup. Retry after writers finish.")
            retries += 1

    uri = source.absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as reader, closing(sqlite3.connect(destination)) as dest:
        reader.backup(dest, progress=progress, sleep=0.1)
        if dest.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
            raise ValueError("Could not make a standalone database")
        validate(dest)
