"""Exercise snapshots through the CLI with an open WAL writer."""
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from spindlebot import cli, config
from spindlebot.db.connection import open_db


@pytest.fixture
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    db = tmp_path / "source #1.db"
    folder = tmp_path / "snapshots"
    folder.mkdir()
    (tmp_path / "config.toml").write_text(
        f'[core]\ndb_path="{db}"\nsnapshot_dir="{folder}"\nsnapshot_keep=2\n'
    )
    return db, folder


def test_wal_round_trip_and_no_clobber(library, capsys):
    db, folder = library
    with closing(open_db(db)) as writer:
        writer.execute("INSERT INTO note_session VALUES (1,'uuid',0,'first',0)")
        writer.execute("INSERT INTO note_subject (id,kind,subject_key,created_utc) VALUES (1,'artist','a',0)")
        writer.execute("INSERT INTO note VALUES (1,'n',1,1,'active',0,0)")
        writer.execute("INSERT INTO note_revision VALUES (1,1,1,'original','markdown','hash',NULL,0)")
        writer.commit()
        writer.execute("UPDATE note_session SET title='uncommitted'")
        assert cli.main(["sb", "backup", "--json"]) == 0
        snapshot = Path(json.loads(capsys.readouterr().out)["path"])
        assert list(folder.iterdir()) == [snapshot]
    out = db.with_name("recovered.db")
    args = ["sb", "restore", str(snapshot), "--output", str(out)]
    assert cli.main(args) == 0
    with closing(sqlite3.connect(out)) as restored:
        assert restored.execute("SELECT title FROM note_session").fetchone() == ("first",)
        assert restored.execute("SELECT body FROM note_revision").fetchone() == ("original",)
        assert restored.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    out.write_bytes(b"keep")
    assert cli.main(args) != 0
    assert out.read_bytes() == b"keep"
    assert cli.main(args[:-1] + [str(db)]) != 0


def test_rotation_and_warning(library, capsys):
    db, folder = library
    open_db(db).close()
    unrelated = folder / "spindlebot-personal.db"
    unrelated.write_text("keep")
    initial = cli.main(["sb", "check"])
    assert "No database snapshots" in capsys.readouterr().out
    assert cli.main(["sb", "backup"]) == 0
    first = next(p for p in folder.iterdir() if p != unrelated)
    for _ in range(2):
        assert cli.main(["sb", "backup"]) == 0
    assert unrelated.read_text() == "keep"
    assert len(list(folder.iterdir())) == 3 and not first.exists()
    assert cli.main(["sb", "check"]) == initial
    assert "snapshot is stale" not in capsys.readouterr().out
    for path in folder.iterdir():
        os.utime(path, (1, 1))
    assert cli.main(["sb", "check"]) == initial
    assert "snapshot is stale" in capsys.readouterr().out


def test_missing_source_or_mount_is_never_created(library):
    db, folder = library
    assert cli.main(["sb", "backup"]) != 0
    assert not db.exists()
    open_db(db).close()
    folder.rmdir()
    assert cli.main(["sb", "backup"]) != 0
    assert not folder.exists()


def test_failed_validation_preserves_previous_backup(library):
    db, folder = library
    open_db(db).close()
    assert cli.main(["sb", "backup"]) == 0
    before = list(folder.iterdir())
    db.write_bytes(b"corrupt")
    assert cli.main(["sb", "backup"]) != 0
    assert list(folder.iterdir()) == before
    assert cli.main(["sb", "restore", str(db), "--output", str(folder / "out")]) != 0
    assert list(folder.iterdir()) == before


def test_wrong_database_and_invalid_retention(library):
    db, folder = library
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE unrelated (id)")
    assert cli.main(["sb", "backup"]) != 0
    open_db(db).close()
    cfg = db.parent / "config.toml"
    cfg.write_text(cfg.read_text().replace("snapshot_keep=2", "snapshot_keep=0"))
    assert cli.main(["sb", "backup"]) != 0
    assert not list(folder.iterdir())


def test_disabled_by_default_and_help_is_inert(library, capsys):
    db, folder = library
    open_db(db).close()
    assert cli.main(["sb", "backup", "--help"]) == 0
    assert not list(folder.iterdir())
    (db.parent / "config.toml").write_text(f'[core]\ndb_path="{db}"\n')
    capsys.readouterr()
    assert cli.main(["sb", "backup", "--json"]) != 0
    assert "snapshot_dir" in json.loads(capsys.readouterr().out)["error"]
    cli.main(["sb", "check"])
    assert "snapshot" not in capsys.readouterr().out.lower()


def test_recovery_refuses_orphan_journal(library):
    db, folder = library
    open_db(db).close()
    target = folder / "recovered.db"
    wal = folder / "recovered.db-wal"
    wal.write_bytes(b"keep")
    assert cli.main(["sb", "restore", str(db), "--output", str(target)]) != 0
    assert not target.exists()
    assert wal.read_bytes() == b"keep"


def test_future_schema_never_replaces_known_good_snapshots(library):
    db, folder = library
    open_db(db).close()
    for _ in range(2):
        assert cli.main(["sb", "backup"]) == 0
    previous = set(folder.iterdir())
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA user_version=9999")
    assert cli.main(["sb", "backup"]) != 0
    assert set(folder.iterdir()) == previous


@pytest.mark.parametrize("ddl", [
    "DROP TABLE pending_action",
    "ALTER TABLE note_revision RENAME COLUMN body TO unreadable",
])
def test_incomplete_schema_cannot_rotate_good_copy(library, ddl):
    db, folder = library
    with closing(open_db(db)) as conn:
        conn.execute(ddl)
    assert cli.main(["sb", "backup"]) != 0
    assert not list(folder.iterdir())


@pytest.mark.parametrize("suffix", ["-wal", "-shm", "-journal", "-WAL"])
def test_restore_rejects_live_sidecar_names(library, suffix):
    db, folder = library
    snapshot = folder / "snapshot.db"
    open_db(snapshot).close()
    output = str(db) + suffix
    assert cli.main(["sb", "restore", str(snapshot), "--output", output]) != 0
    assert not Path(output).exists()


def test_backup_refuses_concurrent_rotation(library):
    import fcntl

    db, folder = library
    open_db(db).close()
    fd = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert cli.main(["sb", "backup"]) != 0
        assert not list(folder.iterdir())
    finally:
        os.close(fd)


def test_backup_bounds_lock_retries(library, monkeypatch):
    from spindlebot.db import connection

    db, folder = library
    open_db(db).close()
    monkeypatch.setattr(connection, "LOCK_RETRIES", 0, raising=False)
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("BEGIN EXCLUSIVE")
        assert cli.main(["sb", "backup"]) != 0
    assert not list(folder.iterdir())


def test_schema_with_missing_constraints_rejected(library):
    db, folder = library
    with closing(open_db(db)) as conn:
        conn.executescript("""
            CREATE TABLE broken AS SELECT * FROM note_revision;
            DROP TABLE note_revision;
            ALTER TABLE broken RENAME TO note_revision;
        """)
    assert cli.main(["sb", "backup"]) != 0
    assert not list(folder.iterdir())


def test_live_directory_case_aliases_are_reserved(library):
    db, folder = library
    live = db.parent / "Live"
    live.mkdir()
    alias = db.parent / "live"
    if not alias.exists():
        pytest.skip("requires a case-insensitive volume")
    db = live / db.name
    open_db(db).close()
    (live.parent / "config.toml").write_text(
        f'[core]\ndb_path="{db}"\nsnapshot_dir="{alias}"\n'
    )
    snapshot = folder / "snapshot.db"
    open_db(snapshot).close()
    assert cli.main(["sb", "backup"]) != 0
    assert cli.main(["sb", "restore", str(snapshot), "--output", str(alias / (db.name + "-wal"))]) != 0
