"""Opt-in database snapshots and offline recovery into a fresh file."""
import fcntl
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from spindlebot.db.connection import copy_database

_NAME = re.compile(r"spindlebot-\d{8}T\d{12}Z-[a-f0-9]{32}\.db")


def _snapshots(folder: Path) -> list[Path]:
    return sorted(
        path for path in folder.iterdir()
        if _NAME.fullmatch(path.name) and not path.is_symlink() and path.is_file()
    )


def snapshot_warning(folder: Path) -> str | None:
    try:
        files = _snapshots(folder)
        if not files:
            return "No database snapshots found"
        if time.time() - files[-1].stat().st_mtime > 48 * 3600:
            return "Latest database snapshot is stale (over 48 hours old)"
    except OSError as exc:
        return f"Cannot check snapshots: {exc}"
    return None


def backup(source: Path, folder: Path | None, keep: int) -> Path:
    if folder is None or not folder.is_absolute():
        raise ValueError("Set core.snapshot_dir to an existing absolute directory")
    if type(keep) is not int or keep < 1:
        raise ValueError("core.snapshot_keep must be a positive integer")
    if source.resolve().parent.samefile(folder):
        raise ValueError("Use a dedicated snapshot directory separate from the live database")
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Snapshot directory already in use") from exc
        return _publish(source, folder, keep)
    finally:
        os.close(fd)


def _publish(source: Path, folder: Path, keep: int) -> Path:
    with TemporaryDirectory(dir=folder) as staging:
        temp = Path(staging) / "copy.db"
        temp.touch(mode=0o600)
        copy_database(source, temp)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        target = folder / f"spindlebot-{stamp}-{uuid4().hex}.db"
        temp.rename(target)
    # Rotate only after validation and publication. Never retire this run's file
    # if the system clock moved backwards.
    for path in _snapshots(folder)[:-keep]:
        if path != target:
            path.unlink(missing_ok=True)
    return target


def restore(snapshot: Path, output: Path, live: Path) -> Path:
    suffixes = ("-wal", "-shm", "-journal")
    # Reserve sidecar names even when a writer has yet to create them.
    for database in (live, live.resolve(), snapshot, snapshot.resolve()):
        if (database.parent.exists() and output.parent.samefile(database.parent)
                and output.name.casefold() in {database.name.casefold() + s for s in ("", *suffixes)}):
            raise ValueError("Recovery target is a database or a reserved SQLite sidecar")
    if output.resolve() == live.resolve():
        raise ValueError("Choose a recovery file separate from core.db_path")
    if any(Path(str(output) + suffix).exists() for suffix in suffixes):
        raise ValueError("Recovery path has existing SQLite sidecars")
    with TemporaryDirectory(dir=output.parent) as staging:
        temp = Path(staging) / "copy.db"
        temp.touch(mode=0o600)
        copy_database(snapshot, temp)
        # Atomic no-clobber publication even if another restore won the race.
        os.link(temp, output)
    return output
