"""Validate a standalone snapshot before publication, without migrating it."""
import sqlite3
from contextlib import closing
from pathlib import Path

from spindlebot.db.migrations import LATEST_VERSION, MIGRATIONS, current_version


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
        # Require shipped definitions, including inline constraints, indexes
        # and triggers. Preserve any unrelated extra schema objects.
        schema = "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        actual = set(conn.execute(schema))
        for definition in reference.execute(schema):
            if definition not in actual:
                raise ValueError(f"Snapshot schema mismatch for {definition[0]} {definition[1]}")
    if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("Snapshot failed SQLite integrity check")
    if conn.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Snapshot has broken foreign keys")
