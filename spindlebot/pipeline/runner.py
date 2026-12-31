"""
Import pipeline runner — Python equivalent of music-import.sh.

Called via: python -m spindlebot import <trigger> [--force]

Trigger types:
  directory  — manual drop or watcher event: album_dir = trigger, no archive step
  .log file  — XLD rip complete: album_dir = trigger.parent, log archived at end
  other      — logged and skipped (fswatch fires for individual files mid-copy)

Stages (in order):
  1. trigger validation   — resolve album_dir; log + skip unrecognised triggers
  2. double-fire guard    — .log mode only: missing log = already archived, exit cleanly
  3. disc check           — wait if multi-disc set is incomplete (unless --force)
  4. pretag               — normalize tags before beet import
  5. beet import          — beet import <album_dir>; a green import that adds
                            NOTHING and matches an existing album is an
                            already-in-library duplicate → move it to
                            duplicates_dir + notify + skip its later stages
  6. multidisc fix        — patch disctotal + multidisc flex attr in beets DB
  7. beet move            — relocate files into Processing (NOT Pending) so a
                            mid-fetch mount-sync can't prune audio / strand late
                            lyrics; a failed move ABORTS the run. When
                            spindlebot_cfg is None (no art/lyrics/promote to
                            follow), moves straight to Pending instead.
  8. posttag              — strip beet alias tags, truncate DATE to year
  9. fetch art + lyrics   — embed art, write .lrc sidecars (in Processing)
 10. promote              — per album: if lyric-complete, beet-move it to Pending;
                            else leave it in Processing (finalize catches it up).
                            A failed promote move leaves the album in Processing.
 11. archive              — mv XLD .log to archive dir (.log mode only)

Pending is complete-by-construction: an album lands there only once every track
has a terminal .lrc/.nolrc marker, so sync/reconciler/prune stay untouched.
"""
from __future__ import annotations

import sqlite3
import subprocess
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

import shutil

from spindlebot.disc import (
    check_wait,
    count_discs,
    find_audio_files,
    group_by_album,
    normalize_for_match,
    parse_xld_log,
    xld_batch_problem,
    xld_log_problem,
)
from spindlebot.pipeline.stages.notify import notify
from spindlebot.pipeline.stages.pretag import posttag, pretag
from spindlebot.core.errors import SpindleBotError
from spindlebot.services.beets_guard import guarded_beet


def _safe_name(name: str) -> str:
    """Filesystem-safe single path component (no separators, never empty)."""
    cleaned = name.replace("/", "_").replace("\x00", "").strip().strip(".")
    return cleaned or "Unknown"


def _unique_dest(dest: Path) -> Path:
    """Return a non-colliding path by suffixing ' (2)', ' (3)', … before the ext."""
    stem, suffix, parent = dest.stem, dest.suffix, dest.parent
    n = 2
    while True:
        candidate = parent / f"{stem} ({n}){suffix}"
        if not candidate.exists():
            return candidate
        n += 1


@dataclass
class ImportConfig:
    trigger: Path
    force: bool
    beet: Path
    python: Path
    db: Path
    pending_dir: Path   # processed albums awaiting distribution (beets canonical dir)
    processing_dir: Path  # in-flight processing area; albums promote to pending once lyric-complete
    import_dir: Path    # active import area (rips/downloads land here)
    archive: Path
    duplicates_dir: Path  # already-in-library rips moved here rather than stranded in Import
    pipeline_dir: Path
    log_file: Path
    # Full SpindleBotConfig — used by stages that need notifications/secrets.
    # Optional so existing tests that build ImportConfig directly don't break.
    spindlebot_cfg: Optional[object] = None
    # Auto-sync (opt-in): after a successful import, fire the mount-sync flow.
    auto_sync_on_import: bool = False
    # The retention destination path (e.g. the enabled local_drive dest);
    # its existence is the "is the drive mounted?" check. None → never mounted.
    retention_path: Optional[Path] = None
    # The retention destination's configured name, used in user-facing sync
    # messages. Falls back to "the retention drive" when unset.
    destination_name: Optional[str] = None
    # The self-guarding sync script; defaults to pipeline_dir/music-sync.sh.
    sync_script: Optional[Path] = None


@dataclass
class _AlbumBatch:
    """One album's worth of work resolved out of a (possibly mixed) Import dir.

    label       — human-readable identifier for logs
    beet_target — argv tail passed to `beet import`. ALWAYS a single directory
                  string. Never a file list: beets treats each non-directory
                  path as its own top-level import, so N files become N
                  single-track albums and tracks 2..N are then duplicate-skipped
                  against the album track 1 just created.
    disc_source — what disc.check_wait/count_discs read: the directory string or
                  this album's file list
    source_files— the concrete audio files backing this batch, used when a
                  duplicate is detected and the rip must be moved out of Import
    staged_dir  — set once the batch's files have been moved into their own
                  directory for import; None before staging and after unstaging
    log_paths   — every XLD .log marking this album's rip complete (a
                  multi-disc set writes one per disc). Only these are archived,
                  so a held batch keeps the logs it needs to be picked up on a
                  later run, and no stale log lingers to trigger an empty run.
    """
    label: str
    beet_target: list[str]
    disc_source: str | Path | list[Path]
    source_files: list[Path]
    staged_dir: Optional[Path] = None
    log_paths: list[Path] = field(default_factory=list)
    imported: bool = False


@dataclass
class StageResult:
    name: str
    success: bool
    skipped: bool = False
    message: str = ""


@dataclass
class ImportResult:
    success: bool
    stages: list[StageResult] = field(default_factory=list)
    artist_album: str = ""


class ImportRunner:
    def __init__(
        self,
        config: ImportConfig,
        echo: Optional[Callable[[str], None]] = None,
        sync_runner: Optional[Callable[[Path], int]] = None,
    ) -> None:
        self.cfg = config
        self._echo = echo
        # Injectable so tests never shell out for real; returns the sync exit code.
        self._sync_runner = sync_runner or self._default_sync_runner

    def _log(self, msg: str, *, echo: bool = True) -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(self.cfg.log_file, "a") as fh:
            fh.write(f"[{ts}] {msg}\n")
        if self._echo and echo:
            self._echo(msg)

    def run(self) -> ImportResult:
        cfg = self.cfg
        result = ImportResult(success=False)
        trigger = cfg.trigger

        self._log(f"Watcher fired: {trigger}{' (--force)' if cfg.force else ''}", echo=False)

        # Stage 1: trigger validation — resolve album_dir from trigger type
        if trigger.is_dir():
            album_dir = trigger
            has_log = False
            self._log(f"Detected album directory: {album_dir}", echo=False)
        elif trigger.suffix == ".log":
            # Stage 2: double-fire guard — log may have already been archived
            if not trigger.exists():
                self._log(f"Already imported (log archived): {trigger}", echo=False)
                result.success = True
                return result
            album_dir = trigger.parent
            has_log = True
            self._log(f"Detected completed rip: {album_dir}", echo=False)
        else:
            self._log(f"Nothing to import: {trigger.name} is not a directory or .log file")
            result.success = True
            return result

        # Resolve the album batches present in album_dir. When only one album
        # (or an untagged/empty dir) is present, the batch targets the whole
        # directory — identical to the pre-album-aware behavior. When a flat
        # Import holds several distinct albums, each becomes its own batch so
        # disc logic and beet import never conflate them.
        batches = self._resolve_album_batches(album_dir)

        # Stage 3: disc check — evaluated PER album. A waiting multi-disc album
        # must not block or contaminate a complete one, so waiting batches are
        # dropped (logged) and the rest proceed.
        ready: list[_AlbumBatch] = []
        if cfg.force:
            self._log("⏭  disc check skipped (--force)")
            result.stages.append(StageResult("disc_check", success=True, skipped=True))
            ready = list(batches)
        else:
            waited: list[tuple[str, str, str]] = []
            for batch in batches:
                wait = check_wait(batch.disc_source)
                if wait:
                    _, have, need = wait.split(":")
                    waited.append((batch.label, have, need))
                    self._log(
                        f"⏸  multi-disc [{batch.label}]: have {have} of {need} discs "
                        "— waiting for the rest"
                    )
                else:
                    ready.append(batch)
            if waited:
                self._log("   (run with --force to import immediately)", echo=False)
            if not ready:
                # Everything present is still waiting — nothing to import yet.
                result.success = True
                have, need = (waited[0][1], waited[0][2]) if waited else ("0", "0")
                result.stages.append(
                    StageResult("disc_check", success=True, message=f"waiting:{have}:{need}")
                )
                return result
            self._log("✓  disc check")
            result.stages.append(StageResult("disc_check", success=True))

        # Stage 3b: completeness gate — an album imports only once its XLD .log
        # has landed. check_wait cannot cover this: a single-disc album reports
        # ready at track 1 of N, so a rip still in progress would be swept in.
        if cfg.force:
            self._log("⏭  log check skipped (--force)", echo=False)
        else:
            ready, held = self._gate_on_logs(ready, album_dir)
            validated: list[_AlbumBatch] = []
            invalid: list[str] = []
            # An unfinished header cannot yet be matched to a batch.
            # Keep the directory intact until it can be attributed safely.
            anonymous = [path for path in album_dir.glob("*.log") if parse_xld_log(path) is None]
            unknown_problem = next((
                problem for path in anonymous if (problem := xld_log_problem(path))
            ), None)
            for batch in ready:
                logs = list(dict.fromkeys([*batch.log_paths, *anonymous]))
                problem = unknown_problem or xld_batch_problem(logs, batch.source_files)
                if problem:
                    invalid.append(problem)
                    self._log(
                        f"⚠  [{batch.label}]: {problem} — keeping files in Import; "
                        "re-rip the disc or use --force to import deliberately"
                    )
                else:
                    validated.append(batch)
            ready = validated
            for batch in held:
                self._log(
                    f"⏸  [{batch.label}]: no completed .log yet — waiting for the rip"
                )
            if held:
                self._log("   (run with --force to import immediately)", echo=False)
            if not ready:
                result.success = True
                result.stages.append(
                    StageResult("log_check", success=True, skipped=True,
                                message="held: " + invalid[0] if invalid else "waiting on .log")
                )
                return result
            result.stages.append(StageResult("log_check", success=True))

        # Stage 4: pretag — per-file normalization over the whole directory.
        # Order-independent; running once matches prior behavior.
        self._log("🏷  pretagging")
        self._log(f"Running pretag on: {album_dir}", echo=False)
        try:
            pretag(str(album_dir))
            result.stages.append(StageResult("pretag", success=True))
        except Exception as exc:
            self._log(f"✗  pretag failed: {exc}")
            result.stages.append(StageResult("pretag", success=False, message=str(exc)))
            return result

        # Stage 4b: staging — a batch carved out of a flat multi-album Import has
        # no directory of its own, and beets MUST be given a directory (see
        # _stage_batch). A batch that already targets one (single album, or a
        # dropped album directory) is left exactly as it was.
        run_dir = None
        if any(not b.beet_target for b in ready):
            run_dir = Path(tempfile.mkdtemp(prefix="import-", dir=self._stage_root()))
            for i, batch in enumerate(ready, start=1):
                if not batch.beet_target:
                    self._stage_batch(batch, run_dir, i)

        # Stages 5 + 6: import each ready album on its own, then apply its
        # per-album multidisc fix. run_start scopes the later move/posttag/fetch
        # to everything imported in this run.
        run_start = datetime.now().strftime('%Y-%m-%dT%H:%M:%S')
        seen_paths: set[str] = set()
        for batch in ready:
            if not self._import_one_album(batch, result, seen_paths):
                # Put every staged rip back in Import before bailing out — the
                # files must never be left in a scratch dir the watcher and the
                # user both ignore.
                for staged in ready:
                    self._unstage_batch(staged)
                self._clear_run_dir(run_dir)
                return result

        for batch in ready:
            self._clear_staging(batch)
        self._clear_run_dir(run_dir)

        # A skipped duplicate/no-op has no newly imported rows to move, tag,
        # promote, or sync. In particular, do not turn a handled duplicate into
        # a misleading "beet move ... No matching items found" failure.
        if not any(batch.imported for batch in ready):
            result.success = True
            return result

        # Get artist/album name for notification (first album alphabetically).
        ls_proc = subprocess.run(
            [str(cfg.beet), "ls", "-f", "$albumartist - $album", f"added:{run_start}.."],
            capture_output=True,
            text=True,
        )
        lines = sorted(set(ls_proc.stdout.strip().splitlines()))
        result.artist_album = lines[0] if lines else album_dir.name

        # Notify (fire-and-forget, non-critical). Skip when nothing new was
        # imported this run — an all-duplicate run already notified per album,
        # and "reply sync" would be misleading with nothing to distribute.
        if lines and cfg.spindlebot_cfg is not None:
            title = "Rip complete" if has_log else "Import complete"
            notify_result = notify(
                title,
                f"{result.artist_album} — reply 'sync' to move to "
                f"{cfg.destination_name or 'the retention drive'}",
                cfg.spindlebot_cfg,
            )
            if notify_result.macos_error:
                self._log(f"macOS notify failed: {notify_result.macos_error}")
            if notify_result.telegram_error:
                self._log(f"Telegram notify failed: {notify_result.telegram_error}")

        import_start = run_start

        # Stage 7: beet move. When spindlebot_cfg is set (the normal pipeline),
        # the art/lyrics + promote stages will run, so route the album through
        # Processing — it promotes to Pending only once lyric-complete. When
        # spindlebot_cfg is None (tests / programmatic use), those stages are
        # skipped, so there'd be nothing to promote the album out of Processing:
        # move straight to Pending, preserving the pre-Processing behavior.
        via_processing = cfg.spindlebot_cfg is not None
        if via_processing:
            move_argv = [str(cfg.beet), "move", "-d", str(cfg.processing_dir),
                         f"added:{import_start}.."]
            dest_label = "Processing"
        else:
            move_argv = [str(cfg.beet), "move",
                         f"added:{import_start}..", f"path:{cfg.pending_dir}/"]
            dest_label = "Pending"

        try:
            with guarded_beet(cfg.beet, "move") as (prefix, env):
                move_proc = subprocess.run([*prefix, *move_argv[2:]],
                                           capture_output=True, text=True, env=env)
        except (SpindleBotError, OSError) as exc:
            move_proc = subprocess.CompletedProcess(move_argv, 1, "", str(exc))
        if move_proc.returncode != 0:
            # A failed move must abort — otherwise the runner would fetch lyrics
            # against files still sitting in Pending and the promote (scoped to
            # Processing) would match nothing, silently recreating the mid-fetch
            # prune window with an incomplete album stranded in Pending.
            err = (move_proc.stderr or move_proc.stdout or "").strip() or f"exit {move_proc.returncode}"
            self._log(f"✗  beet move to {dest_label} failed: {err}")
            result.stages.append(
                StageResult("move", success=False, message=err)
            )
            return result
        self._log(f"Moved files to {dest_label}", echo=False)

        # Get canonical paths of imported files (local area only)
        paths_proc = subprocess.run(
            [str(cfg.beet), "ls", "-f", "$path", f"added:{import_start}.."],
            capture_output=True,
            text=True,
        )
        import_files = [
            p for p in paths_proc.stdout.strip().splitlines()
            if p and not p.startswith("/Volumes/")
        ]

        # Stage 8: posttag
        if import_files:
            self._log("Running posttag on imported files", echo=False)
            fixed = posttag(import_files)
            self._log(f"🏷  posttag ({fixed} file{'s' if fixed != 1 else ''} updated)")
            result.stages.append(StageResult("posttag", success=True, message=f"{fixed} files updated"))
        else:
            result.stages.append(StageResult("posttag", success=True, skipped=True))

        # Stage 9 + 10: fetch art/lyrics per album, then promote lyric-complete
        # albums to Pending. Albums stay in Processing (files under
        # processing_dir) until every track has a terminal .lrc/.nolrc marker.
        promote_move_failed = False
        if cfg.spindlebot_cfg is not None:
            from spindlebot.pipeline.stages.fetch_art import fetch_art as _fetch_art
            from spindlebot.pipeline.stages.fetch_lyrics import fetch_lyrics as _fetch_lyrics
            from spindlebot.services.promote import promote_album
            album_dirs = sorted({str(Path(p).parent) for p in import_files})
            for d in album_dirs:
                self._log(f"Fetching art for: {d}", echo=False)
                ar = _fetch_art(d, cfg.spindlebot_cfg)
                self._log(
                    f"🎨 art: embedded={ar.embedded} skipped={ar.skipped} missing={ar.missing}"
                    + (f" errors={ar.errors}" if ar.errors else "")
                )
                self._log(f"Fetching lyrics for: {d}", echo=False)
                lr = _fetch_lyrics(d, cfg.spindlebot_cfg)
                self._log(
                    f"🎵 lyrics: synced={lr.synced} plain={lr.plain} missing={lr.missing}"
                    + (f" errors={lr.errors}" if lr.errors else "")
                )

                # Path-derived "<albumartist> - <album>" label (beets nests that
                # way) so logs disambiguate across artists — no extra beet call.
                dpath = Path(d)
                label = f"{dpath.parent.name} - {dpath.name}" if dpath.parent.name else dpath.name
                pr = promote_album(d, cfg.beet, label=label)
                if pr.promoted:
                    self._log(f"✅ {pr.label} → Pending")
                    result.stages.append(
                        StageResult("promote", success=True, message=f"{pr.label} → Pending")
                    )
                    if pr.sidecar_error:
                        # Audio reached Pending but its lyrics/art did not, so
                        # that album is NOT complete-by-construction. Loud, but
                        # not a run failure — the audio did move.
                        self._log(f"⚠  {pr.label} — sidecars: {pr.sidecar_error}")
                elif pr.move_error:
                    # Lyric-complete but the move to Pending failed — the album
                    # stays in Processing; `spindlebot finalize` will retry it.
                    # This is a real failure (DB locked / beets error), unlike
                    # waiting-on-lyrics: surface it in the run's success status.
                    promote_move_failed = True
                    self._log(f"✗  {pr.label} promote failed (stays in Processing): {pr.move_error}")
                    result.stages.append(
                        StageResult("promote", success=False,
                                    message=f"{pr.label} move failed: {pr.move_error}")
                    )
                else:
                    waiting = ", ".join(pr.waiting_on) or "album"
                    self._log(f"⏳ {pr.label} waiting on lyrics: {waiting}")
                    result.stages.append(
                        StageResult("promote", success=True, skipped=True,
                                    message=f"{pr.label} waiting: {waiting}")
                    )

        # Stage 11: archive XLD logs (.log-triggered runs only).
        #
        # When the gate ran, archive ONLY the logs of albums that imported: a
        # held batch keeps its log in Import, because archiving it would delete
        # the very signal the gate needs to release that album later.
        #
        # When no batch carries a log, fall back to archiving every log present.
        # That is not a weaker version of the rule above, it covers the runs
        # where the gate never assigned any: --force skips the gate outright,
        # and the gate stands down entirely when no log is parseable. Without
        # the fallback the trigger log would survive the run, and the watcher
        # would re-fire on it forever.
        if has_log:
            cfg.archive.mkdir(parents=True, exist_ok=True)
            imported_logs = {p for b in ready if b.imported for p in b.log_paths}
            to_archive = sorted(imported_logs)
            if not any(b.log_paths for b in batches) and all(b.imported for b in batches):
                to_archive = sorted(cfg.import_dir.glob("*.log"))
            for logfile in to_archive:
                if not logfile.exists():
                    continue
                dest = cfg.archive / logfile.name
                logfile.rename(dest)
                self._log(f"Archived XLD log to: {dest}", echo=False)
            self._log("📦 log archived")

        # A promote MOVE failure (DB locked / beets error) is a real failure and
        # must be reflected in the run status. Waiting-on-lyrics is expected and
        # does NOT fail the run — that album is simply caught up later by
        # `spindlebot finalize`.
        result.success = not promote_move_failed

        # Auto-sync (opt-in) runs only on a fully successful import, and only in
        # the real pipeline (spindlebot_cfg set — mirrors the via_processing
        # gate; programmatic/test runs with no cfg skip it entirely). Pending is
        # complete-by-construction now, so it's safe to push.
        if result.success and cfg.spindlebot_cfg is not None:
            self._auto_sync_or_hint()

        return result

    def _default_sync_runner(self, script: Path) -> int:
        """Fire the self-guarding mount-sync script; return its exit code.

        The script logs to music-sync.log itself, but an early bootstrap or
        config error can die before that log is ever opened — so on a nonzero
        exit, the captured stderr (or stdout) tail is the only trace of why.
        Logged to the file only (echo=False) to keep the terminal uncluttered.
        """
        proc = subprocess.run([str(script)], capture_output=True, text=True)
        if proc.returncode != 0:
            output = (proc.stderr or proc.stdout or "").strip()
            if output:
                tail = "\n".join(output.splitlines()[-5:])
                self._log(f"auto-sync output tail:\n{tail}", echo=False)
        return proc.returncode

    def _auto_sync_or_hint(self) -> None:
        """After a successful import: either kick off the mount-sync (opt-in) or
        log a tail-friendly hint on how to sync manually.

        Never raises and never mutates the import result — the import already
        succeeded, so a sync problem here is logged, not promoted to a failure.
        """
        cfg = self.cfg
        dest = cfg.destination_name or "the retention drive"
        # The same resolved entrypoint the auto-sync branch invokes — the hint
        # must point at it too, not a hard-coded shim path the user may not have.
        script = cfg.sync_script or (Path(cfg.pipeline_dir) / "music-sync.sh")
        if not cfg.auto_sync_on_import:
            self._log(
                f"ℹ️  Not auto-syncing. Run {script} to push to {dest} now, "
                "or set core.auto_sync_on_import = true."
            )
            return

        # The retention destination path existing == the drive is mounted. Don't
        # invoke the sync when it isn't — the script would just no-op, and a
        # clear log line tells the user to run it on reconnect.
        retention = cfg.retention_path
        if retention is None or not retention.exists():
            self._log(
                f"auto-sync on, but {dest} isn't mounted — run the sync when "
                "you reconnect it."
            )
            return

        self._log(f"🔄 auto-syncing to {dest}…")
        try:
            rc = self._sync_runner(script)
        except Exception as exc:
            self._log(f"auto-sync could not start: {exc}")
            return
        if rc != 0:
            self._log(f"auto-sync exited {rc} — check music-sync.log")
        else:
            self._log("auto-sync finished ✓", echo=False)

    def _resolve_album_batches(self, album_dir: Path) -> list[_AlbumBatch]:
        """Split album_dir into per-album batches by album_key.

        The common case — a directory holding exactly one album, or an
        untagged/empty directory — collapses to a SINGLE batch whose target is
        the directory itself, so behavior is byte-for-byte identical to the
        pre-album-aware runner (whole-dir beet import + whole-dir disc logic).

        Only when 2+ distinct albums are detected do we split into explicit
        per-album file-list batches, so a mixed Import never feeds a mixed pile
        to `beet import`.
        """
        groups = group_by_album(album_dir)
        if len(groups) <= 1:
            return [_AlbumBatch(
                label=album_dir.name,
                beet_target=[str(album_dir)],
                disc_source=str(album_dir),
                source_files=find_audio_files(album_dir),
            )]

        self._log(
            f"Import dir holds {len(groups)} distinct albums — importing each separately",
            echo=False,
        )
        batches: list[_AlbumBatch] = []
        for i, files in enumerate(groups.values(), start=1):
            label = self._batch_label(files) or f"{album_dir.name} #{i}"
            # beet_target is filled in by _stage_batch: a multi-album batch has
            # no directory of its own until its files are moved into one.
            batches.append(_AlbumBatch(
                label=label,
                beet_target=[],
                disc_source=files,
                source_files=list(files),
            ))
        return batches

    def _gate_on_logs(
        self, batches: list[_AlbumBatch], album_dir: Path
    ) -> tuple[list[_AlbumBatch], list[_AlbumBatch]]:
        """Split batches into (ready, held) on XLD .log presence.

        An XLD .log is written when a rip FINISHES, so it is the only reliable
        per-album completeness signal: `check_wait` can't help a single-disc
        album, which reports ready at track 1 of N. A batch whose album has no
        matching log is still being written and is held back.

        The gate only ever holds an album when it can positively account for a
        DIFFERENT one. It stays out of the way when it has nothing to say:

        - No logs at all — a directory drop (Bandcamp download, manual
          `spindlebot import <dir>`). There is no log to wait for.
        - Logs present but none parseable (empty, truncated, some other tool's
          `.log`). No identity information, so no judgement to make; holding
          here would strand the rip forever on an unreadable file.
        - Exactly one batch and exactly one album identity. One rip, one
          completion marker, no ambiguity to resolve — match them without
          comparing titles, so a metadata quirk can't strand the common
          single-album case.

        Logs are keyed by (artist, album), not album alone: two artists sharing
        an album title ("Greatest Hits", "Live", anything self-titled) would
        otherwise collide and release a batch against a DIFFERENT album's log —
        defeating the gate in exactly the mixed Import it exists for. An
        album-title-only fallback still applies when that title is unambiguous
        across the logs, so an artist-name discrepancy ("Various Artists" vs
        "Various") can't strand a rip either.

        Each identity maps to a LIST of logs. One album legitimately produces
        several: a multi-disc set writes one log per disc, and XLD's "Rename"
        collision rule gives the later ones distinct filenames with identical
        bodies. Keeping only one would leave the rest in Import to trigger a
        spurious empty import later.
        """
        logs = sorted(p for p in album_dir.glob("*.log") if p.is_file())
        if not logs:
            return list(batches), []

        identities: dict[tuple[str, str], list[Path]] = {}
        for log in logs:
            parsed = parse_xld_log(log)
            if parsed is None:
                continue
            key = (normalize_for_match(parsed[0]), normalize_for_match(parsed[1]))
            identities.setdefault(key, []).append(log)

        if not identities:
            return list(batches), []

        if len(batches) == 1 and len(identities) == 1:
            batches[0].log_paths = list(next(iter(identities.values())))
            return list(batches), []

        # The album-title fallback may only fire where the title identifies ONE
        # album on both sides. If two logs — or two batches — share a title, the
        # artist is the only thing that can tell them apart, and falling back
        # would release a batch against the other album's log.
        # Read tags once per batch: _batch_album_ids opens files with mutagen.
        batch_ids = [self._batch_album_ids(b) for b in batches]
        batch_albums = [normalize_for_match(album) for _, album, _ in batch_ids]
        log_album_counts = Counter(album for _, album in identities)
        batch_album_counts = Counter(batch_albums)
        unambiguous = {
            key[1]: key for key in identities if log_album_counts[key[1]] == 1
        }

        ready: list[_AlbumBatch] = []
        held: list[_AlbumBatch] = []
        for batch, (raw_artist, _, _), album in zip(batches, batch_ids, batch_albums):
            exact = (normalize_for_match(raw_artist), album)
            if exact in identities:
                key = exact
            elif batch_album_counts[album] == 1:
                key = unambiguous.get(album)
            else:
                key = None

            if key is None or not album:
                held.append(batch)
            else:
                batch.log_paths = list(identities[key])
                ready.append(batch)
        return ready, held

    def _stage_root(self) -> Path:
        """Scratch parent for per-album import dirs.

        A SIBLING of Import, never inside it: music-watcher.sh fires an import
        on any directory created directly under the Import area, so staging
        there would recursively re-trigger the pipeline. Same volume as Import
        so moving a rip in is a rename, not a copy of several hundred MB.
        """
        root = self.cfg.import_dir.parent / ".spindlebot-import-work"
        root.mkdir(parents=True, exist_ok=True)
        return root

    def _stage_batch(self, batch: _AlbumBatch, run_dir: Path, index: int) -> None:
        """Move one album's files into their own directory and retarget the batch.

        beets must be handed a DIRECTORY. Given loose file paths it treats each
        as its own top-level import and builds a single-track album per file.

        The directory is prefixed with the batch index because labels are NOT
        unique. Batches are split on album_key, which prefers mb_albumid, while
        the label is only "albumartist - album" text — two editions of one album
        (or one rip where some tracks carry an MBID and some don't) produce
        distinct batches with identical labels. Sharing a staging directory
        would merge them back into the single mixed pile the split exists to
        prevent, and hand beets the same directory twice.
        """
        staged = run_dir / f"{index:02d} - {_safe_name(batch.label)}"
        staged.mkdir(parents=True, exist_ok=True)

        moved: list[Path] = []
        for src in batch.source_files:
            if not src.exists():
                continue
            dest = staged / src.name
            if dest.exists():
                dest = _unique_dest(dest)
            shutil.move(str(src), str(dest))
            moved.append(dest)

        batch.staged_dir = staged
        batch.source_files = moved
        batch.beet_target = [str(staged)]
        batch.disc_source = str(staged)
        self._log(f"Staged {len(moved)} file(s) for import [{batch.label}]", echo=False)

    def _unstage_batch(self, batch: _AlbumBatch) -> None:
        """Move a staged batch's files back to Import and drop the staging dir.

        Import is where an unimported rip belongs — leaving files in a scratch
        directory would strand them somewhere the watcher never looks.
        """
        if batch.staged_dir is None:
            return

        restored: list[Path] = []
        for src in batch.source_files:
            if not src.exists():
                continue
            dest = self.cfg.import_dir / src.name
            if dest.exists():
                dest = _unique_dest(dest)
            shutil.move(str(src), str(dest))
            restored.append(dest)

        if restored:
            self._log(
                f"Restored {len(restored)} file(s) to Import [{batch.label}]", echo=False
            )
        shutil.rmtree(batch.staged_dir, ignore_errors=True)
        batch.staged_dir = None
        batch.source_files = restored
        batch.beet_target = []
        batch.disc_source = restored

    def _clear_staging(self, batch: _AlbumBatch) -> None:
        """Tear down a staging dir after a successful import.

        beets is configured to MOVE on import, so the directory is normally
        empty by now. If any audio survived (a `copy`-configured beets, a
        partially skipped import) it is put back in Import rather than deleted —
        never discard audio to tidy up a scratch dir.
        """
        if batch.staged_dir is None:
            return
        if find_audio_files(batch.staged_dir):
            self._unstage_batch(batch)
            return
        shutil.rmtree(batch.staged_dir, ignore_errors=True)
        batch.staged_dir = None

    @staticmethod
    def _clear_run_dir(run_dir: Optional[Path]) -> None:
        """Remove the run's staging parent once every batch has been torn down.

        Only removes it when empty — a leftover directory means a batch still
        holds audio, and that is never something to delete on the way out.
        """
        if run_dir is None or not run_dir.exists():
            return
        if not any(run_dir.iterdir()):
            run_dir.rmdir()

    @staticmethod
    def _batch_label(files: list[Path]) -> str:
        """Best-effort 'artist - album' label for a batch; '' if unreadable."""
        import mutagen

        for p in files:
            try:
                mf = mutagen.File(str(p), easy=True)
            except Exception:
                continue
            if mf is None:
                continue
            aa = (mf.get("albumartist") or mf.get("artist") or [""])[0]
            al = (mf.get("album") or [""])[0]
            if aa or al:
                return f"{aa} - {al}".strip(" -")
        return ""

    def _import_one_album(
        self, batch: _AlbumBatch, result: ImportResult, seen_paths: set[str] | None = None,
    ) -> bool:
        """Import a single album batch + apply its per-album multidisc fix.

        Returns True on success, False on beet-import failure (caller aborts).
        Each batch captures its own start timestamp so the multidisc fix scopes
        to THIS album's rows only, never sibling albums imported in the run.
        """
        cfg = self.cfg
        import_start = datetime.now().strftime('%Y-%m-%dT%H:%M:%S')

        # Disc count is read HERE, before the import: beets runs with
        # `import: move: yes`, so `beet import` relocates the rip out of Import
        # and these source files stop existing. Reading disc tags afterwards
        # finds nothing, reports a single disc, and the multidisc fix then
        # stamps disc=1/disctotal=1 over every track of a genuine multi-disc
        # album — flattening it into one directory.
        actual_discs = count_discs(batch.disc_source)

        self._log("💿 importing with beet...")
        self._log(f"Starting beet import [{batch.label}]", echo=False)

        argv = [str(cfg.beet), "import", *batch.beet_target]
        try:
            with guarded_beet(cfg.beet, "import") as (prefix, env):
                argv = [*prefix, *argv[2:]]
                if self._echo is not None:
                    beet_proc = subprocess.run(argv, env=env)
                else:
                    beet_proc = subprocess.run(argv, capture_output=True, text=True, env=env)
                    if beet_proc.stdout.strip():
                        self._log(beet_proc.stdout.strip())
                    if beet_proc.stderr.strip():
                        self._log(beet_proc.stderr.strip())
        except (SpindleBotError, OSError) as exc:
            self._log(f"✗  collision protection failed: {exc}")
            beet_proc = subprocess.CompletedProcess(argv, 1, "", str(exc))

        if beet_proc.returncode != 0:
            self._log(f"✗  beet import failed (exit {beet_proc.returncode})")
            self._log(f"Import FAILED (exit {beet_proc.returncode}) [{batch.label}]", echo=False)
            result.stages.append(
                StageResult("beet_import", success=False, message=f"exit {beet_proc.returncode}")
            )
            return False

        self._log(f"Import complete [{batch.label}]", echo=False)
        result.stages.append(StageResult("beet_import", success=True))

        # Did this album actually produce new items? beet skips ("already in the
        # library") without a nonzero exit, so a green import can still be a
        # no-op. Anything added since import_start is genuinely new.
        ok, new_paths = self._items_added_since(import_start)
        if not ok:
            # `beet ls` itself failed — we CANNOT tell whether items were added.
            # Treat as unknown, never as "nothing imported": skip duplicate
            # handling entirely and leave the files in Import untouched.
            intact = bool(batch.source_files) and all(p.is_file() for p in batch.source_files)
            self._log(f"⚠  {batch.label} — could not verify import result "
                      "(beet ls failed); inspect the library before retrying")
            result.stages.append(
                StageResult("duplicate_check", success=intact, message="unknown: beet ls failed")
            )
            return intact
        # Beets timestamps have second granularity. Exclude paths already
        # attributed to a sibling in the same import run.
        fresh = set(new_paths)
        if seen_paths is not None:
            fresh.difference_update(seen_paths)
            seen_paths.update(new_paths)
        if not fresh:
            self._handle_no_new_items(batch, import_start, result)
            # A duplicate (or an unmatched no-op) produced no rows to fix.
            return True

        # Stage 6: multidisc fix — disc count read from THIS album's files,
        # captured before the import moved them (see the top of this method).
        batch.imported = True
        self._fix_multidisc(actual_discs, import_start)
        result.stages.append(StageResult("multidisc", success=True))
        return True

    def _items_added_since(self, since: str) -> tuple[bool, list[str]]:
        """(ok, paths) for beets items added at/after `since` (this batch's window).

        `ok` is False when `beet ls` itself failed (nonzero exit): the empty
        stdout of a failed query is indistinguishable from a genuine no-op, so
        the caller must treat a failure as UNKNOWN, never as "nothing imported".
        """
        proc = subprocess.run(
            [str(self.cfg.beet), "ls", "-f", "$path", f"added:{since}.."],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            return False, []
        return True, [p for p in proc.stdout.strip().splitlines() if p]

    def _existing_album_dir(self, batch: _AlbumBatch, before: str) -> tuple[str, int] | None:
        """Directory + track count of a pre-existing beets album matching this
        batch, considering only items added BEFORE this import attempt.

        Match by musicbrainz_albumid when the rip carries one, else by BOTH
        albumartist AND album — a one-sided fallback (e.g. album alone, or an
        empty albumartist:) could match an unrelated album and falsely brand a
        genuinely-new rip a duplicate. Returns None when there's no confident
        match — including when `beet ls` failed (unknown, not a duplicate).
        """
        aa, al, mbid = self._batch_album_ids(batch)
        cfg = self.cfg
        if mbid:
            query = [f"mb_albumid:{mbid}", f"added:..{before}"]
        elif aa and al:
            query = [f"albumartist:{aa}", f"album:{al}", f"added:..{before}"]
        else:
            return None

        proc = subprocess.run(
            [str(cfg.beet), "ls", "-f", "$album_id\t$path", *query],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            return None
        rows = [line.partition("\t") for line in proc.stdout.splitlines() if line]
        if not rows or any(not aid.isdecimal() or not path for aid, _, path in rows):
            return None
        if len({aid for aid, _, _ in rows}) != 1:
            return None
        return str(Path(rows[0][2]).parent), len(rows)

    @staticmethod
    def _batch_album_ids(batch: _AlbumBatch) -> tuple[str, str, str]:
        """Best-effort (albumartist, album, mb_albumid) for a batch's files."""
        from spindlebot.disc import _read_album_tags

        for p in batch.source_files:
            aa, al, mbid = _read_album_tags(p)
            if aa or al or mbid:
                return aa or "", al or "", mbid or ""
        return "", "", ""

    def _handle_no_new_items(
        self, batch: _AlbumBatch, import_start: str, result: ImportResult
    ) -> None:
        """A green import that added nothing. Either it's an already-in-library
        duplicate (move it aside + notify) or an unexplained no-op (warn, leave
        the files where they are — never silently strand or discard them)."""
        existing = self._existing_album_dir(batch, import_start)
        if existing is None:
            # Files belong back in Import, not in the scratch dir — this branch
            # exists precisely to leave an unexplained no-op where the user
            # (and the next watcher fire) will find it.
            self._unstage_batch(batch)
            self._log(
                f"⚠  {batch.label} — nothing imported and no matching album in the "
                "library; leaving files in Import for inspection"
            )
            result.stages.append(
                StageResult("duplicate_check", success=True,
                            message="no-op, no library match")
            )
            return

        existing_dir, track_count = existing
        aa, al, _ = self._batch_album_ids(batch)
        artist = aa or "Unknown Artist"
        album = al or "Unknown Album"
        if len(batch.source_files) > track_count:
            self._unstage_batch(batch)
            message = (
                f"{artist} – {album}: library has {track_count} tracks but this rip has "
                f"{len(batch.source_files)} — keeping the fuller rip in Import for recovery"
            )
            self._log(f"⚠  {message}")
            result.stages.append(StageResult("duplicate_check", success=True, message=message))
            if self.cfg.spindlebot_cfg is not None:
                notify("Incomplete library album", message, self.cfg.spindlebot_cfg)
            return
        self._log(
            f"⏭  {artist} – {album} — already in library "
            f"({track_count} track{'s' if track_count != 1 else ''} on {existing_dir}); "
            "moved to Duplicates"
        )
        self._move_to_duplicates(batch, artist, album)
        # Not `skipped`: this stage actively ran (moved files + notified).
        result.stages.append(
            StageResult("duplicate_check", success=True,
                        message=f"duplicate: moved to Duplicates ({existing_dir})")
        )

        if self.cfg.spindlebot_cfg is not None:
            notify_result = notify(
                "Duplicate rip",
                f"{artist} – {album} already in library — moved to Duplicates",
                self.cfg.spindlebot_cfg,
            )
            if notify_result.macos_error:
                self._log(f"macOS notify failed: {notify_result.macos_error}")
            if notify_result.telegram_error:
                self._log(f"Telegram notify failed: {notify_result.telegram_error}")

    def _move_to_duplicates(self, batch: _AlbumBatch, artist: str, album: str) -> None:
        """Move a duplicate album's source files into duplicates_dir/<artist>/<album>/.

        Creates parents; tolerates an already-present destination file by
        de-duplicating the name rather than crashing.
        """
        dest_dir = self.cfg.duplicates_dir / _safe_name(artist) / _safe_name(album)
        dest_dir.mkdir(parents=True, exist_ok=True)
        for src in [*batch.source_files, *batch.log_paths]:
            if not src.exists():
                continue
            dest = dest_dir / src.name
            if dest.exists():
                dest = _unique_dest(dest)
            shutil.move(str(src), str(dest))
        self._log(f"Moved duplicate rip to: {dest_dir}", echo=False)

    def _fix_multidisc(self, actual_discs: int, import_start: str) -> None:
        cfg = self.cfg
        pending_path = f"{cfg.pending_dir}/"

        if actual_discs > 1:
            subprocess.run(
                [str(cfg.beet), "modify", "--yes",
                 f"added:{import_start}..", f"path:{pending_path}", f"disctotal={actual_discs}"],
                capture_output=True,
            )
            with sqlite3.connect(str(cfg.db)) as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO item_attributes (entity_id, key, value)
                    SELECT id, 'multidisc', '1' FROM items
                    WHERE added >= strftime('%s', ?)
                      AND path LIKE ?
                      AND id NOT IN (
                          SELECT entity_id FROM item_attributes WHERE key='multidisc'
                      )
                    """,
                    (import_start, f"{cfg.pending_dir}/%"),
                )
            self._log(f"Multi-disc rip ({actual_discs} discs) — set disctotal={actual_discs}, multidisc=1")
        else:
            subprocess.run(
                [str(cfg.beet), "modify", "--yes",
                 f"added:{import_start}..", f"path:{pending_path}", "disctotal=1", "disc=1"],
                capture_output=True,
            )
            with sqlite3.connect(str(cfg.db)) as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO item_attributes (entity_id, key, value)
                    SELECT id, 'multidisc', '' FROM items
                    WHERE added >= strftime('%s', ?)
                      AND path LIKE ?
                      AND id NOT IN (
                          SELECT entity_id FROM item_attributes WHERE key='multidisc'
                      )
                    """,
                    (import_start, f"{cfg.pending_dir}/%"),
                )
            self._log("Single-disc rip — patched disctotal=1, ensured multidisc row exists")
