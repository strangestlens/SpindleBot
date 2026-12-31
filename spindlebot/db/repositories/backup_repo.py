"""Validate a standalone snapshot before publication, without migrating it."""
import sqlite3

from spindlebot.db.migrations import LATEST_VERSION, current_version


def validate(conn: sqlite3.Connection) -> None:
    version = current_version(conn)
    if not 1 <= version <= LATEST_VERSION:
        raise ValueError(f"Unsupported SpindleBot schema version {version}")
    required = {"location", "audio_content", "audio_presence"}
    if version >= 8:
        required.update({"note", "note_revision", "note_subject", "note_session", "note_tag"})
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not required <= tables:
        raise ValueError("Missing SpindleBot tables")
    if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("Snapshot failed SQLite integrity check")
    if conn.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Snapshot has broken foreign keys")
