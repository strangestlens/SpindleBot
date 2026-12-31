"""Retry acknowledged COPY work without replanning equivalent transfers."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import mutagen.flac
import pytest

from spindlebot.core.enums import ActionKind
from spindlebot.core.identity import file_sha256
from spindlebot.db.connection import open_db
from spindlebot.db.repositories import action_repo
from spindlebot.services.inventory import inventory_location
from spindlebot.services.push import push_location
from spindlebot.services.reconciler import reconcile_location
from tests.test_push import REL, _copy, _loc, _seed


@pytest.fixture
def library(tmp_path):
    conn = open_db(tmp_path / "library.db")
    source, target = _seed(conn, tmp_path)
    audio = Path(source.root_path) / REL
    audio.with_suffix(".lrc").write_text("[00:01.00]Lyrics\n")
    audio.with_suffix(".nolrc").write_bytes(b"")
    (audio.parent / "cover.jpg").write_bytes(b"cover")
    for loc in (source, target):
        inventory_location(conn, location=loc, root=loc.root_path, now=100)
    conn.commit()
    try:
        yield conn, source, target
    finally:
        conn.close()


def _push(conn, target, **kwargs):
    return push_location(conn, location=target, root=target.root_path,
                         checkpoint=conn.commit, **kwargs)


def _fail_copy(src, dst):
    raise OSError("temporary disconnection")


def _pending(conn, target):
    return action_repo.list_pending_execution(
        conn, action_kind=ActionKind.COPY, dest_location_id=target.id)


def _make_restoration(conn, target):
    first = _push(conn, target, copy_fn=_copy, now=200)
    assert first.sync.copied == 4
    for action in action_repo.list_for_run(conn, first.run_id):
        (Path(target.root_path) / action.rel_path).unlink()


@pytest.mark.parametrize("restoration", [False, True])
@pytest.mark.parametrize("completed", [0, 1])
def test_interrupted_push_reuses_its_durable_queue(library, restoration, completed):
    conn, source, target = library
    if restoration:
        _make_restoration(conn, target)
    copied_before_interrupt = []

    def interrupt(src, dst):
        if len(copied_before_interrupt) == completed:
            raise KeyboardInterrupt("device disconnected")
        _copy(src, dst)
        copied_before_interrupt.append(src)

    with pytest.raises(KeyboardInterrupt):
        _push(conn, target, copy_fn=interrupt, now=300)
    queued = _pending(conn, target)
    assert len(queued) == 4 - completed
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    conn.close()
    # Model a separate process retry, including durable acknowledgements and
    # any completed file/presence checkpoints from the interrupted process.
    resumed = open_db(db_path)
    try:
        copies = []

        def record(src, dst):
            copies.append(src)
            _copy(src, dst)

        retry = _push(resumed, target, copy_fn=record, now=400)
        assert retry.reconcile.copies == retry.acknowledged == 0
        assert action_repo.list_for_run(resumed, retry.run_id) == []
        assert retry.sync.copied == len(queued) and retry.ok
        assert len(copies) == len(queued)
        assert _pending(resumed, target) == []
        for old in queued:
            assert action_repo.get(resumed, old.id) == replace(old, executed_utc=400)
            assert file_sha256(Path(target.root_path) / old.rel_path) == old.expected_sha256
        assert (Path(source.root_path) / REL).is_file()  # push never prunes
    finally:
        resumed.close()


def test_preview_does_not_replan_already_acknowledged_copies(library):
    conn, _, target = library
    first = _push(conn, target, copy_fn=_fail_copy, now=200)
    assert first.sync.failed == 4
    queued = _pending(conn, target)
    preview = _push(conn, target, dry_run=True, now=300)
    assert preview.reconcile.copies == 0 and preview.sync is None
    assert action_repo.list_for_run(conn, preview.run_id) == []
    assert _pending(conn, target) == queued


def test_unacknowledged_preview_does_not_block_a_fresh_plan(library):
    conn, _, target = library
    preview = _push(conn, target, dry_run=True, now=200)
    old = action_repo.list_for_run(conn, preview.run_id)
    result = _push(conn, target, copy_fn=_copy, now=300)
    assert result.reconcile.copies == result.acknowledged == result.sync.copied == 4
    assert all(action_repo.get(conn, action.id) == action for action in old)


def test_an_executed_restoration_does_not_block_a_later_loss(library):
    conn, _, target = library
    _make_restoration(conn, target)
    first = _push(conn, target, copy_fn=_copy, now=300)
    assert first.sync.copied == 4
    old = action_repo.list_for_run(conn, first.run_id)
    for action in old:
        (Path(target.root_path) / action.rel_path).unlink()
    second = _push(conn, target, copy_fn=_copy, now=400)
    assert second.reconcile.copies == second.sync.copied == 4
    assert all(action_repo.get(conn, action.id) == action for action in old)


def test_another_destinations_queue_does_not_suppress_copies(library, tmp_path):
    conn, source, target = library
    other = _loc(conn, "OtherRetention", tmp_path / "OtherRetention", is_retention=True)
    inventory_location(conn, location=other, root=other.root_path, now=150)
    plan = reconcile_location(conn, target=other, source_locations=[source], now=200)
    action_repo.acknowledge_run(conn, plan.run_id, now=200)
    old = _pending(conn, other)
    result = _push(conn, target, copy_fn=_copy, now=300)
    assert result.reconcile.copies == result.sync.copied == 4
    assert _pending(conn, other) == old
    assert all(not (Path(other.root_path) / action.rel_path).exists() for action in old)


@pytest.mark.parametrize("name", ["01.flac", "01.lrc", "01.nolrc", "cover.jpg"])
def test_changed_source_bytes_get_a_fresh_plan_without_rewriting_approval(library, name):
    conn, source, target = library
    _push(conn, target, copy_fn=_fail_copy, now=200)
    queued = _pending(conn, target)
    path = Path(source.root_path) / "Artist/Album" / name
    if path.suffix == ".flac":
        tags = mutagen.flac.FLAC(path)
        tags["title"] = ["New metadata, same audio identity"]
        tags.save()
    else:
        path.write_bytes(path.read_bytes() + b"updated")
    stale = next(a for a in queued if a.rel_path == "Artist/Album/" + name)
    result = _push(conn, target, copy_fn=_copy, now=300, rehash=True)
    assert result.reconcile.copies == 1
    assert result.sync.copied == 4 and result.sync.failed == 1
    assert _pending(conn, target) == [stale]
    fresh = action_repo.list_for_run(conn, result.run_id)
    assert len(fresh) == 1 and fresh[0].expected_sha256 != stale.expected_sha256
    assert fresh[0].expected_sha256 == file_sha256(path)
    assert file_sha256(Path(target.root_path) / stale.rel_path) == file_sha256(path)


def test_a_renamed_restoration_source_gets_a_fresh_plan(library):
    conn, source, target = library
    _make_restoration(conn, target)
    _push(conn, target, copy_fn=_fail_copy, now=300)
    old = _pending(conn, target)
    (Path(source.root_path) / "Artist").rename(Path(source.root_path) / "Renamed")
    result = _push(conn, target, copy_fn=_copy, now=400)
    assert result.reconcile.copies == result.sync.copied == 4
    assert result.sync.skipped == 4 and _pending(conn, target) == old
    for action in action_repo.list_for_run(conn, result.run_id):
        assert action.source_rel_path.startswith("Renamed/")
        assert action.rel_path.startswith("Artist/")
        assert (Path(target.root_path) / action.rel_path).is_file()


def test_changed_restoration_mode_is_not_silently_reused(library):
    conn, source, target = library
    _push(conn, target, copy_fn=_fail_copy, now=200)
    old = _pending(conn, target)
    # Another actor supplied the first fill; losing it now is a restoration,
    # whose no-overwrite mode must not be replaced by an older generic COPY.
    for action in old:
        _copy(Path(source.root_path) / action.rel_path, Path(target.root_path) / action.rel_path)
    inventory_location(conn, location=target, root=target.root_path, now=250)
    for action in old:
        (Path(target.root_path) / action.rel_path).unlink()
    preview = _push(conn, target, dry_run=True, now=300)
    assert preview.reconcile.copies == 4
    assert all(a.dest_must_be_absent for a in action_repo.list_for_run(conn, preview.run_id))
    assert _pending(conn, target) == old and all(not a.dest_must_be_absent for a in old)


def test_legacy_source_path_fallback_is_equivalent(library):
    conn, _, target = library
    _push(conn, target, copy_fn=_fail_copy, now=200)
    conn.execute("UPDATE pending_action SET source_rel_path=NULL")
    queued = _pending(conn, target)
    result = _push(conn, target, copy_fn=_copy, now=300)
    assert result.reconcile.copies == 0 and result.sync.copied == 4
    assert all(action_repo.get(conn, old.id) == replace(old, executed_utc=300) for old in queued)


def test_legacy_missing_checksum_does_not_block_a_fresh_plan(library):
    conn, _, target = library
    _push(conn, target, copy_fn=_fail_copy, now=200)
    conn.execute("UPDATE pending_action SET expected_sha256=NULL")
    queued = _pending(conn, target)
    result = _push(conn, target, copy_fn=_copy, now=300)
    assert result.reconcile.copies == result.sync.copied == result.sync.failed == 4
    assert _pending(conn, target) == queued


def test_a_different_source_location_gets_a_fresh_plan(library, tmp_path):
    conn, source, target = library
    _push(conn, target, copy_fn=_fail_copy, now=200)
    old = _pending(conn, target)
    archive = _loc(conn, "Archive", tmp_path / "Archive", is_retention=True)
    for action in old:
        _copy(Path(source.root_path) / action.rel_path, Path(archive.root_path) / action.rel_path)
    inventory_location(conn, location=archive, root=archive.root_path, now=250)
    for action in old:
        (Path(source.root_path) / action.rel_path).unlink()
    result = _push(conn, target, copy_fn=_copy, now=300)
    assert result.reconcile.copies == result.sync.copied == 4
    assert result.sync.skipped == 4 and _pending(conn, target) == old
    assert all(a.source_location_id == archive.id
               for a in action_repo.list_for_run(conn, result.run_id))


@pytest.mark.parametrize("name", ["01.flac", "01.lrc"])
@pytest.mark.parametrize("symlink", [False, True])
@pytest.mark.parametrize("acknowledgement", ["run", "ids", "legacy"])
def test_stricter_approval_prevents_older_generic_copy_from_clobbering(
    library, name, symlink, acknowledgement,
):
    from spindlebot.services.sync import execute_pending
    conn, source, target = library
    _push(conn, target, copy_fn=_fail_copy, now=200)
    old = _pending(conn, target)
    for action in old:
        _copy(Path(source.root_path) / action.rel_path, Path(target.root_path) / action.rel_path)
    inventory_location(conn, location=target, root=target.root_path, now=250)
    for action in old:
        (Path(target.root_path) / action.rel_path).unlink()
    preview = _push(conn, target, dry_run=True, now=300)
    replacements = action_repo.list_for_run(conn, preview.run_id)
    assert len(replacements) == 4 and _pending(conn, target) == old
    if acknowledgement == "run":
        action_repo.acknowledge_run(conn, preview.run_id, now=350)
    elif acknowledgement == "ids":
        action_repo.acknowledge(conn, [a.id for a in replacements], now=350)
    else:
        # An upgraded DB may already contain both kinds of approval, so the
        # executor must also normalize queues made before supersession existed.
        conn.execute("UPDATE pending_action SET acknowledged=1, acknowledged_utc=350 WHERE run_id=?",
                     (preview.run_id,))
    conn.commit()
    dst = Path(target.root_path) / "Artist/Album" / name
    outside = Path(target.root_path).parent / "unrelated-file"
    if symlink:
        outside.write_bytes(b"outside replacement must survive")
        dst.symlink_to(outside)
    else:
        dst.write_bytes(b"replacement must survive")
    result = execute_pending(conn, copy_fn=_copy, now=400, checkpoint=conn.commit)
    assert dst.is_symlink() if symlink else dst.read_bytes() == b"replacement must survive"
    if symlink:
        assert outside.read_bytes() == b"outside replacement must survive"
    assert result.copied == 3 and result.failed == 1
    for old_action in old:
        retired = action_repo.get(conn, old_action.id)
        newer = next(a for a in replacements if a.rel_path == old_action.rel_path)
        assert retired.superseded_by_action_id == newer.id
        assert retired.superseded_utc is not None
        assert replace(retired, superseded_by_action_id=None, superseded_utc=None) == old_action


def _pending_mode_change(conn, source, target):
    _push(conn, target, copy_fn=_fail_copy, now=200)
    old = _pending(conn, target)
    for action in old:
        _copy(Path(source.root_path) / action.rel_path, Path(target.root_path) / action.rel_path)
    inventory_location(conn, location=target, root=target.root_path, now=250)
    for action in old:
        (Path(target.root_path) / action.rel_path).unlink()
    preview = _push(conn, target, dry_run=True, now=300)
    conn.commit()
    return old, preview


def test_retirement_after_queue_snapshot_is_checked_before_copy(library):
    from spindlebot.services.sync import execute_pending
    conn, source, target = library
    _, preview = _pending_mode_change(conn, source, target)
    dst = Path(target.root_path) / REL
    approved = []

    def approve_after_snapshot(event):
        if not approved:
            action_repo.acknowledge_run(conn, preview.run_id, now=350)
            conn.commit()
            dst.write_bytes(b"new replacement")
            approved.append(True)

    result = execute_pending(conn, copy_fn=_copy, now=400,
                             progress=approve_after_snapshot, checkpoint=conn.commit)
    assert dst.read_bytes() == b"new replacement"
    assert result.copied == 0 and result.skipped == 4
    retry = execute_pending(conn, copy_fn=_copy, now=500, checkpoint=conn.commit)
    assert retry.copied == 3 and retry.failed == 1
    assert dst.read_bytes() == b"new replacement"


def test_each_copy_keeps_its_approval_valid_until_its_checkpoint(library):
    import sqlite3
    from spindlebot.services.sync import execute_pending
    conn, source, target = library
    _, preview = _pending_mode_change(conn, source, target)
    db_path = conn.execute("PRAGMA database_list").fetchone()[2]
    other = open_db(db_path)
    other.execute("PRAGMA busy_timeout=0")
    calls = []
    try:
        def contend_during_second_copy(src, dst):
            if len(calls) == 1:
                # The first checkpoint released the run's initial transaction.
                # This copy must have acquired its own write transaction so an
                # approval cannot be retired between validation and transfer.
                try:
                    with pytest.raises(sqlite3.OperationalError, match="locked"):
                        action_repo.acknowledge_run(other, preview.run_id, now=350)
                finally:
                    other.rollback()
            _copy(src, dst)
            calls.append(src)

        result = execute_pending(conn, copy_fn=contend_during_second_copy, now=400,
                                 checkpoint=conn.commit)
        assert result.copied == 4 and result.failed == 0 and len(calls) == 4
    finally:
        other.close()


def test_copy_refuses_an_autocommit_connection_without_a_transaction(library):
    import sqlite3
    from spindlebot.services.sync import execute_pending
    conn, source, target = library
    _pending_mode_change(conn, source, target)
    conn.isolation_level = None
    with pytest.raises(sqlite3.ProgrammingError, match="transaction"):
        execute_pending(conn, copy_fn=_copy, now=400)
    assert not (Path(target.root_path) / REL).exists()


def test_later_approval_wins_despite_earlier_creation_and_run_timestamp(library):
    from spindlebot.core.enums import RunKind
    from spindlebot.db.repositories import run_repo
    from spindlebot.services.sync import execute_pending
    conn, source, target = library
    old, preview = _pending_mode_change(conn, source, target)
    generic_run = run_repo.start_run(conn, RunKind.RECONCILE, now=300)
    later_generic = []
    for action in old:
        later_generic.append(action_repo.add(
            conn, run_id=generic_run, action_kind=action.action_kind,
            content_kind=action.content_kind, content_id=action.content_id,
            source_location_id=action.source_location_id, dest_location_id=target.id,
            rel_path=action.rel_path, source_rel_path=action.source_rel_path,
            expected_sha256=action.expected_sha256, now=300,
        ))
    action_repo.acknowledge_run(conn, generic_run, now=900)
    # A long-running push stamps every stage with its start time. Its actual
    # acknowledgement is later despite this earlier timestamp and preview id.
    action_repo.acknowledge_run(conn, preview.run_id, now=100)
    conn.commit()
    dst = Path(target.root_path) / REL
    dst.write_bytes(b"replacement must survive")
    result = execute_pending(conn, copy_fn=_copy, now=1000, checkpoint=conn.commit)
    assert dst.read_bytes() == b"replacement must survive"
    assert result.copied == 3 and result.failed == 1
    assert all(action_repo.get(conn, a.id).superseded_utc is not None for a in later_generic)


def test_retry_cannot_repropose_weaker_writer_over_outstanding_restore(library):
    conn, _, target = library
    _push(conn, target, copy_fn=_fail_copy, now=200)
    # A different identity has since acquired exclusive restoration rights
    # to these paths. Simulate the old generic plans having been superseded.
    conn.execute("UPDATE pending_action SET content_id=content_id+100, dest_must_be_absent=1")
    retry = _push(conn, target, dry_run=True, now=300)
    assert retry.reconcile.copies == 0
