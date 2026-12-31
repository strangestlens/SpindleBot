"""
Schema migrations, keyed to PRAGMA user_version.

Each phase appends a (target_version, sql_filename) step; `migrate()` applies
every step whose target is above the database's current user_version, in order,
inside a transaction. Forward-only — there are no down-migrations.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

_SCHEMA_DIR = Path(__file__).parent

# Ordered, append-only. Later phases add (3, "..."), (4, "...") here.
MIGRATIONS: list[tuple[int, str]] = [
    (1, "schema.sql"),
    (2, "schema_v2.sql"),
    (3, "schema_v3.sql"),
    (4, "schema_v4.sql"),
    (5, "schema_v5.sql"),
    (6, "schema_v6.sql"),
    (7, "schema_v7.sql"),
    (8, "schema_v8.sql"),
    (9, "schema_v9.sql"),
    (10, "schema_v10.sql"),
    (11, "schema_v11.sql"),
]

LATEST_VERSION = MIGRATIONS[-1][0]


def current_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def migrate(conn: sqlite3.Connection) -> int:
    """Bring `conn` up to LATEST_VERSION; return the resulting version."""
    version = current_version(conn)
    for target, sql_file in MIGRATIONS:
        if version >= target:
            continue
        sql = (_SCHEMA_DIR / sql_file).read_text(encoding="utf-8")
        with conn:  # one transaction per step
            # executescript commits any pending transaction before it runs.
            # Begin inside the script so DDL and the version roll back together.
            conn.executescript(f"BEGIN IMMEDIATE;\n{sql}\nPRAGMA user_version = {target};\nCOMMIT;")
        version = target
    return version
