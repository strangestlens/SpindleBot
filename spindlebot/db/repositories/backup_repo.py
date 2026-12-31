"""Validate a standalone snapshot before publication, without migrating it."""
import sqlite3
from contextlib import closing

from spindlebot.db.migrations import LATEST_VERSION, MIGRATIONS, current_version
from pathlib import Path


def validate(conn: sqlite3.Connection) -> None:
    version = current_version(conn)
    if not 1 <= version <= LATEST_VERSION:
        raise ValueError(f"Unsupported SpindleBot schema version {version}")
    # Rebuild the reference schema at the snapshot's version, without running
    # migrations against the user's data or assuming today's column set.
    with closing(sqlite3.connect(":memory:")) as reference:
        for number, file in MIGRATIONS:
            if number > version:
                break
            reference.executescript((Path(__file__).parents[1] / file).read_text(encoding="utf-8"))
        for (table,) in reference.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            columns = "SELECT name FROM pragma_table_info(?)"
            required = set(reference.execute(columns, (table,)))
            if not required <= set(conn.execute(columns, (table,))):
                raise ValueError(f"Missing table or columns in snapshot: {table}")
    if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("Snapshot failed SQLite integrity check")
    if conn.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Snapshot has broken foreign keys")
