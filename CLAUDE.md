# SpindleBot Music Pipeline

## What this is

SpindleBot is an event-driven pipeline for ripping, tagging, and managing a lossless music library on macOS. It handles two primary flows:

**Import:** XLD rips a CD → writes a `.log` to the Import area → fswatch triggers `music-watcher.sh` → `spindlebot import` → pretag → `beet import` → multidisc fix → **beet move → Processing** → posttag → fetch-art → fetch-lyrics → **per-album promote to Pending (only if lyric-complete)** → archive log → notify. An album lands in Pending only once every track has a terminal `.lrc`/`.nolrc` marker, so Pending is complete-by-construction and sync/prune can trust it. Promotion happens inline at import time (runner stage 10) — but only if the album is lyric-complete by the end of its *own* run. Albums left in Processing by a transient lyric error are caught up by `spindlebot finalize`, which `music-sync.sh` now runs on every mount; before that wiring, nothing ever called it and stranded albums stayed stranded indefinitely.

Also triggered automatically when a directory is dropped into the Import area (e.g. Amazon download).

> **Working areas (renamed Apr 2026, Phase A):** "Staging" → **Import** (active import) and "Library" → **Pending** (processed albums awaiting distribution), both relocated under `~/Library/Application Support/SpindleBot/`. Config keys are `core.import_dir` / `core.pending_dir` (legacy `staging_dir`/`library_dir` still honored); env vars are `SPINDLEBOT_IMPORT_DIR` / `SPINDLEBOT_PENDING_DIR`.
> **Processing area (added Jul 2026, Option C):** a third area **Processing** between Import and Pending holds in-flight albums while art/lyrics are fetched; an album is promoted to Pending only once `album_lyrics_complete()` holds. This eliminates the fetch-lyrics window in which a mount-sync could prune audio out of Pending mid-fetch and strand late lyric sidecars. Config key `core.processing_dir` (default `~/Library/Application Support/SpindleBot/Processing`); env var `SPINDLEBOT_PROCESSING_DIR`. The promote/finalize orchestration lives in `services/promote.py`; `spindlebot finalize` re-fetches lyrics and promotes anything still stuck.

**Sync:** launchd detects the retention-drive mount (WatchPaths, generated from the first enabled local_drive `[[destinations]]`) → `music-sync.sh` → **finalize (promote anything stranded in Processing)** → inventory → review + acknowledge → sync (copy→verify→record presence) → prune (release Pending copies verified on retention) → beets DB path reconciliation → notify

> The finalize step runs first, and before the "nothing pending" guard, so an album it promotes is synced in the same pass rather than waiting for the next mount. It is skipped entirely when Processing is empty (a spurious mount still does no work) and is non-fatal — promotion is a convenience, never a reason to skip syncing what is already in Pending.

## Documentation map

**This file is the contract.** It owns the *rules* — layering, conventions, the
active epic, gotchas — and stays self-contained so an agent never has to go
fetch a second file to know what it may not do. `docs/` owns the *explanations* a
human needs, and `README.md` is orientation and routing only.

Keep that boundary when editing. If a change adds a rule, it belongs here; if it
adds a walkthrough, a CLI reference, or an operational procedure, it belongs in
`docs/` and should not be restated here.

| Doc | Owns |
|-----|------|
| `docs/getting-started.md` | Fresh-Mac setup: prereqs → `setup.sh` → config → `check` → first import → first inventory |
| `docs/configuration.md` | `config.toml` by section, secrets, env-var precedence, `[[destinations]]` rules |
| `docs/commands.md` | Full CLI reference (`spindlebot` + `lyric_timing`), the plan/act staging table, destructive-op gates |
| `docs/operations.md` | launchd agents, scripts table, logs, what a sync run does step by step, troubleshooting |
| `docs/architecture.md` | The two flows, the working areas and why Processing exists, content addressing, import stage sequence, path template, layering summary |
| `docs/development.md` | Test suites, testing philosophy, CI matrix, ruff pin, quality bar, branch/PR workflow |
| `docs/lyrics.md` | `.lrc` sidecars, playback, lrc-editor |
| `docs/ai-lyric-timing.md` | The optional `lyric_timing/` subsystem end to end |
| `docs/collection-audit.md` | The optional collection audit, ignore list, and collection-browser |
| `docs/notes.md` | Listening notes: writing, filtering, sessions, markdown import/export |
| `docs/archive/original-roadmap.md` | The superseded 6-phase plan (historical) |

## Phase status (April 2026)

| Phase | Status | Notes |
|-------|--------|-------|
| 1 — Config & Portability | Complete | `config.toml`, `bootstrap.sh`, `spindlebot check`, all scripts use `$SPINDLEBOT_*` env vars |
| 2 — Modular Architecture | Complete | All import pipeline logic in Python (`runner.py` + `stages/`). Shell scripts are one-liner shims. Full test coverage. |
| 3 — Sync pipeline in Python | Not started | `music-sync.sh` still shell; next target for Pythonification |
| 4–6 | Not started | |

> The table above is the **original roadmap**. It is superseded by the active epic below, which uses its own phase labels (**A, 0, 1, 2, …**). Don't conflate the two numbering schemes.

## Content-addressed library refactor (ACTIVE epic)

Replacing "library = whatever is at known paths" with a **SpindleBot-owned SQLite DB** (`~/.config/spindlebot/spindlebot.db`) that is the system of record for content **identity**, every **location** a file lives, and (later) version history. Long-form design + locked decisions: `~/.claude/plans/immutable-shimmying-blanket.md` (user-local; not in the repo).

**Status:** Phase A (#26), Phase 0 (#27), Phase 1 (#28), Phase sidecars (#30), Phase 2 (reconciler + `review` + vclock/lyric/conflict substrate, #31) — all merged. **Phase 3 (destructive sync) merged:** `services/sync.py` `execute_pending` runs acknowledged `pending_action` COPY rows via verify-source-against-plan→copy→verify-dest-sha256→write-presence (merged #35, non-destructive) incl. sidecars (#36); `prune_released` + `spindlebot prune` release the authoring copy once verified on retention (dry-run default). **Two distinct destructive ops, different gates:** (a) **PRUNE** (release the non-retention authoring/Pending copy) fires at the FIRST retention copy — Daniel's chosen model; releasing a non-retention copy never lowers the retention count, so `min_copies` is only a *warning* (`below_floor`), not a gate. (b) **DELETE** (remove a *retention* copy) IS gated: never drop retention copies below `min_copies` — built via `services/sync.py` + `spindlebot delete` (#39, dry-run default). The **LIVE CUTOVER has landed** (#38): `music-sync.sh` is now the content-addressed mount-sync (inventory→review→sync→prune; no `rsync --remove-source-files`). Active line of work is **Phase 4 (lyrics bidirectional sync)**: **4.0 the causal-lineage substrate** (#48) — schema v7 `lyric_version_presence` + `services/lyrics_sync.py`; the reconciler infers linear-edit vs concurrent-conflict vs behind from scan history instead of stamping every observed `.lrc` with a naive single-location vclock. No bytes moved yet — **4.1** is auto-propagation of clean wins + conflict-file preservation, **4.2** the `conflicts list|resolve` CLI. Later: 5 plugins + AI re-timer, 6 DB snapshot, 7 daemon.

**Layering (keep consistent):**
- `spindlebot/core/` — pure, no DB/IO side effects, no `print`: `identity.py` (hashing), `enums.py`, `models.py` (frozen dataclasses + `from_row`), `errors.py`.
- `spindlebot/db/` — `connection.py` (`open_db` = WAL + `foreign_keys=ON` + migrate); `schema.sql`=v1 … `schema_v10.sql`=v10; `migrations.py` (append-only `[(version, file)]`, forward-only, `user_version`-keyed). `repositories/` is the **only** layer that issues SQL; the caller owns the transaction (repos don't commit).
- `spindlebot/services/` — orchestration over repos+core; side-effect-free re `print`; returns typed results. `inventory.py`, `locations.py` (registry + deterministic `location_uuid`), `volumes.py` (marker files), `reconciler.py` (planner: diff DB vs observed → `pending_action`; never touches bytes/FS), `promote.py` (promote a lyric-complete album out of Processing into Pending via a beets-native `beet move path:<dir>/`; `finalize_processing` sweeps the whole area), `push.py` (one-pass fill of ONE location: rescan the authoring library → inventory the target → reconcile → acknowledge → scoped sync, and **never prune** — see gotcha 14), `lyrics_sync.py` (per-doc lyric lineage: fold each location's observed `.lrc` sha into current/behind/concurrent against the head; pure DB reasoning, no bytes).
- `cli.py` — thin client; `print` only here; every command supports `--json`.

**Conventions:**
- **Identity** = decoded-audio MD5 (FLAC STREAMINFO `md5_signature`), fallback to whole-file sha256, recorded via `IdentityKind`. File sha256 is per-copy *integrity*, never identity.
- **Closed sets are `StrEnum`s** (`LocationKind`, `IdentityKind`, `ScanStatus`, `SidecarRole`, `SidecarParentKind`, `RunKind`, `ActionKind`, `ContentKind`, `ConflictStatus`, `MediaKind`, plus `MatchStatus` in `core/collection_match.py`) — stored as TEXT, validated on read+write, fail loud on unknown. No bare string literals for these. One deliberate exception: `[collection] media` stays raw strings in config and is validated by `resolve_media` at the point of use, because `config.load()` bootstraps every shell script and a typo in an optional assistive feature must not take down import and sync.
- **Schema is minimal per phase** — add new tables in a *new* migration version; never edit a shipped schema file. Current `user_version` = **10**. v1: `location`/`audio_content`/`audio_presence`; v2: `location.root_path` + `location_scan`; v3: `album`/`album_track`/`sidecar_content`/`sidecar_presence`; v4: `run`/`pending_action`; v5: `lyric_doc`/`lyric_version`/`conflict`; v6: `mtime` on both presence tables + `(location_id, rel_path)` indexes (incremental rescan); v7: `lyric_version_presence` (per-`(doc, location)` version each location holds — the causal memory Phase 4.0 lineage needs); v8: listening notes; v9: `pending_action.expected_sha256` (source checksum frozen at COPY planning time); v10: scan-linked confirmed absences plus separate source paths and exclusive-destination restoration plans. Polymorphic ids (`sidecar_content.parent_id`, `pending_action.content_id`) carry **no FK** by design — deleters must clean up explicitly.
- **Locations are first-class**, identified by a marker file `.spindlebot-location-<uuid>` at `root_path` (a path — may be a *subfolder* of a shared volume, not a whole volume). A *missing* marker is never treated as a wiped drive; a *foreign* marker refuses resolution.
- **beets overlay**: `audio_content.beets_item_id` linked by path during inventory (read-only); advisory, nullable, never depended on.
- **Tests**: use the controllable-STREAMINFO-md5 fake-FLAC fixture (`_write_flac` in `tests/test_identity.py` / `tests/test_inventory.py`). Tests are the contract.

## Workflow

### Pull requests

- Fetch first. Start each independent task in a fresh worktree off the latest
  `origin/main`. Use conventional branch names and commit messages. Keep each
  commit green. Link dependent PRs with `gh stack` and review each against its
  actual base.
- Use descriptive names such as `fix/verify-copy`, `feat/db-snapshots` or
  `docs/review-policy`. Other prefixes include `chore/`, `ci/` and `refactor/`.
  Rename autogenerated branches before pushing. A matching commit might read
  `fix(sync): verify the source before copying`.
- Push or open a PR only when the owner asks. **Never merge a PR.** The owner
  decides when to squash-merge to `main`.
- Open every PR as a draft. Return a ready PR to draft **before** another local
  review or any push. Mark it ready only after both rounds, all required fixes
  are pushed and no blocker remains.
- Explain what changed, why, how it was verified, and what was omitted or
  untested. Include one line per review round with findings, fixes and deferred
  issues linked individually.

### Local review before the final push

An authorized work-in-progress push may precede review. For **each** round,
commit the work, fetch and resolve the full commit hash. Start a fresh subagent
without inherited conversation context. Give it only the PR title, description,
branch and diff. Withhold prior reviews, your checks and suspicions. Keep review
notes separate from the description shown to the next reviewer.

1. Have the reviewer run the `code-review` skill at `high` on
   `origin/BASE...FULL_COMMIT_HASH`. Substitute the actual remote base and full
   hash. Never use `HEAD` or a local base in the review range. An empty diff
   means no review occurred. If the skill is unavailable, review the same diff
   carefully. The reviewer reports findings only and makes no edits.
2. **Round 1** — Verify each finding against the code. Fix every sound finding,
   add a regression test where possible and commit the fixes.
3. **Round 2** — Use a second fresh reviewer with the same instructions and
   the updated diff. Verify each finding. Fix only blockers. File one issue for
   every other sound finding and link each issue in the PR.
4. Stop after round 2. Commit any fixes, rerun the tests covering them and
   push once after the secret check. Disclose in the PR that round 2 fixes
   received no third review. Record both rounds even when there were no findings.

### Blockers

Security vulnerabilities, exposed secrets, lost data or settings, a core feature
broken by the change, a crash or hang in normal use, and failing CI always block
readiness. The following SpindleBot failures also block readiness.

- Overwriting another album, silently discarding a rip, or losing audio, artwork,
  lyrics, listening notes or revision history. This includes incorrect duplicate
  matches and merging distinct releases or note subjects.
- Copying or restoring the wrong content, writing to the wrong device, marking an
  unverified copy as present, or treating an offline or unrecognized volume as
  proof that files were deleted.
- Pruning Pending without a verified retention copy, deleting below `min_copies`,
  pruning during `push`, or bypassing acknowledgement, scope or dry-run safeguards.
- Corrupting either database, losing committed writes during migration or backup,
  or overwriting a live database during recovery.

### Secrets

Before **every** push, including work in progress and stacks, fetch and inspect
`git log -p --diff-merges=first-parent` for every unpushed commit on every
outgoing branch. Include merge resolutions and commits whose later changes
removed a secret. Rewrite affected unpublished commits and
check again. If a secret has already been pushed, notify the owner immediately
for rotation. Check PR descriptions, issues and replies before publishing them.

### CI and manual verification

- Run lint, tests and any applicable build on every PR. Require all three checks
  on `main` by exact name. These are `Python tests (3.11)`, `Python tests (3.14)` and
  `Shell lint + tests`. Update GitHub branch rules when adding or renaming
  jobs. See [development](docs/development.md#ci) for commands and coverage.
- Inject clocks, waits, process runners, filesystem access and network clients
  in unit tests. Keep integration tests isolated with disposable fixtures.
  Never depend on live services, personal files, mounted devices or real delays.
- Manually verify affected behavior outside CI coverage, including macOS
  automation and hardware. Use disposable data and record results or any
  untested paths in the PR.

### Copilot review

Copilot approval is optional. Reviews consume a monthly quota. Never push just
to trigger one. Verify its findings, fix the sound ones and explain each
remaining dismissal in a reply.

## Current file map

```
spindlebot/
  cli.py                         — CLI entry point: check / config / import / import-staging /
                                     inventory / review / sync / push / prune / delete /
                                     finalize / collection-audit / collection-ignore /
                                     fetch-lyrics / fetch-art / notify / restart /
                                     note (add|list|show|edit|rm|restore|tag|untag|
                                           session|sessions|import|export)
  config.py                      — typed config dataclasses, loads config.toml + secrets.toml,
                                     env var overrides
  disc.py                        — AUDIO_EXTENSIONS, find_audio_files(), check_wait(),
                                     count_discs()
  staging.py                     — scan_staging() → list[StagingItem]
  pipeline/
    runner.py                    — ImportRunner: orchestrates all import stages (incl. move→Processing
                                     + per-album promote to Pending), echo
                                     callback for live terminal output
    stages/
      pretag.py                  — pretag() + posttag(): normalize tags pre/post beet import,
                                     Bandcamp encoding fix
      notify.py                  — notify(): macOS + Telegram notifications
      fetch_lyrics.py            — fetch_lyrics(): lrclib .lrc sidecar fetching
      fetch_art.py               — fetch_art(): embed album art (CAA → iTunes fallback),
                                     writes cover.jpg sidecar
  core/                          — pure, side-effect-free (see ACTIVE epic section)
    identity.py                  — audio_md5 / file_sha256 / audio_content_id (ContentId)
    albums.py                    — album_key(): deterministic album grouping (mb_albumid → albumartist+album)
    vclock.py                    — pure version vectors: dominates / concurrent / merge / bump / json
    collection.py                — CollectionItem (the common reduction every external
                                     collection source adapts to) + LibraryAlbum + resolve_media
    collection_match.py          — ARTIST-SCOPED matcher: normalize → artist candidates →
                                     exact/containment/score → owned|uncertain|missing
    enums.py                     — LocationKind / IdentityKind / ScanStatus / SidecarRole /
                                     SidecarParentKind / RunKind / ActionKind / ContentKind /
                                     ConflictStatus / MediaKind
    models.py                    — frozen row dataclasses (+ from_row): Location, AudioContent,
                                     AudioPresence, Album, SidecarContent, SidecarPresence, Run,
                                     PendingAction, LyricDoc, LyricVersion, LyricVersionPresence,
                                     Conflict, NoteSubject, NoteSession, Note,
                                     NoteRevision
    errors.py                    — SpindleBotError, MarkerMismatch, UnknownLocation
  db/                            — SpindleBot's own SQLite system-of-record
    connection.py                — open_db(): WAL, foreign_keys, migrate
    schema.sql … schema_v10.sql  — versioned DDL (user_version 1–10); migrations.py applies in order
    repositories/                — ONLY SQL layer: audio_repo, location_repo, presence_repo,
                                     scan_repo, album_repo, sidecar_repo, sidecar_presence_repo,
                                     run_repo, action_repo, lyric_repo, lyric_version_presence_repo,
                                     conflict_repo, note_repo, note_subject_repo
  collections/                   — OPTIONAL external collection sources (assistive; nothing in
                                     the import/sync path depends on this). Each provider splits
                                     into an impure client + a PURE transformer, so every
                                     source quirk is testable against a recorded fixture.
    base.py                      — CollectionProvider Protocol + name→factory registry.
                                     fetch(cached_only=True) = answer from local data or
                                     not at all — a bookkeeping command (collection-ignore)
                                     must never be able to stall on HTTP.
    discogs.py                   — DiscogsClient (paging/throttle/cache) + to_items() (pure)
    fixture.py                   — hand-written JSON collection; test double AND the
                                     supported way in for anyone not on Discogs
  services/                      — orchestration over repos+core (no print side effects)
    inventory.py                 — scan a location → upsert content + albums + sidecars + presence
    library_index.py             — the library as a LibraryIndex; `auto` (DEFAULT) unions
                                     beets + the SpindleBot album table, because NEITHER is
                                     a superset (measured: 67 albums db-only, 2 beets-only).
                                     Refuses to answer from an empty index.
    collection_audit.py          — provider → media filter → match → AuditReport buckets
    collection_ignore.py         — IgnoreStore: keyed set of discs you've decided not to
                                     rip, JSON at ~/.config/spindlebot/collection-ignore.json.
                                     Ignoring NEVER overwrites the match verdict (ItemMatch
                                     keeps its status + an `ignored` flag), so un-ignoring is
                                     free. An OWNED album is never marked ignored.
    collection_report.py         — render_html(report, interactive=): AuditReport → HTML page
                                     (inline CSS/JS, lrc-editor palette). Pure: returns a
                                     string, the CLI writes the file
    locations.py                 — register_from_config; deterministic location_uuid
    volumes.py                   — marker files (.spindlebot-location-<uuid>), resolve_root
    reconciler.py                — planner: diff DB vs observed → pending_action (copy/missing/
                                     conflict); min_copies floor; requires a target scan; no bytes
    promote.py                   — promote_album() moves a lyric-complete album out of Processing
                                     into Pending (beet move path:<dir>/); finalize_processing()
                                     sweeps the whole Processing area (retry lyrics + promote)
    push.py                      — push_location(): fill ONE location in a single pass
                                     (rescan Pending → inventory the target → reconcile →
                                     acknowledge → sync scoped to that dest). The Pending rescan
                                     is NOT optional: import writes nothing to this DB, so a push
                                     after a rip would otherwise plan nothing. Stops before
                                     prune, deliberately; --dry-run stops after planning
    lyrics_sync.py               — reconcile_doc(): per-doc lyric causal lineage — classify each
                                     location's observed .lrc as current/behind/concurrent vs the
                                     head via core.vclock + scan history; no bytes, no files
    notes.py                     — note lifecycle, subject adoption, filters and sessions
    note_resolve.py              — resolve typed subjects against the library; refuse ambiguity
    note_import.py               — read-only Markdown import plans + explicit atomic application

music-watcher.sh                 — fswatch daemon: fires spindlebot import on .log or dir drop
                                     installed to ~/.local/bin/ by setup.sh
music-import.sh                  — shim: sources bootstrap.sh, exec's spindlebot import "$@"
music-sync.sh                    — content-addressed sync to the retention drive (first enabled local_drive dest)
music-notify.sh                  — legacy notify shim (superseded by stages/notify.py)
music-pretag.py                  — legacy root-level script (superseded by stages/pretag.py)
music-fetch-lyrics.py            — legacy root-level script (superseded by stages/fetch_lyrics.py)
music-fetch-art.py               — legacy root-level script (superseded by stages/fetch_art.py)
setup.sh                         — first-time environment setup: config files, bootstrap.sh,
                                     music-watcher.sh → ~/.local/bin/, plists → ~/Library/LaunchAgents/
install-beets-config.sh          — sourceable helper: installs beets-config.yaml to
                                     tools.beets_config when absent, NEVER overwriting an
                                     existing one (it holds the user's Genius key). Functions
                                     only, no top-level side effects — same pattern as
                                     migrate-work-dirs.sh, so bats can exercise it.
beets-config.yaml                — the ONE shipped beets config template (there used to be a
                                     drifted duplicate at config.yaml). Ships an empty
                                     genius_api_key; a real key belongs only in the installed
                                     copy.
(launchd agents com.strangestlens.music-watcher + com.strangestlens.music-sync
                                     are GENERATED per-machine by setup.sh — home dir, log dir, and
                                     the retention volume to watch all come from config, not baked in)
collection-browser               — standalone Flask UI for the collection audit: the report
                                     plus click-to-ignore / click-to-undo. Lives OUTSIDE
                                     spindlebot/ on purpose so the pipeline package never takes
                                     a Flask dependency (same reasoning as lrc-editor). Binds to
                                     127.0.0.1 and refuses cross-origin POSTs.
lrc-editor                       — standalone Flask/WaveSurfer.js lyrics timing editor (single
                                     executable); its "AI Arrange" button POSTs /ai-arrange, which runs
                                     lyric_timing retime as a background subprocess of the AI venv;
                                     /audit page runs lyric_timing audit, remembers paths in
                                     ~/.config/spindlebot/lrc-editor-state.json, loads rows into
                                     the editor via POST /load

lyric_timing/                    — OPTIONAL AI lyric-timing subsystem (peer package; heavy deps
                                     NOT in core spindlebot). Plan: ~/.claude/plans/ai-lyric-timing-plan.md
  lrc.py                         — parse_lrc (file-order-preserving) / format_lrc
                                     (byte-compatible with lrc-editor)
  detector.py                    — audit_lrc(): flag .lrc files needing re-timing
                                     (all-identical / low-distinct / crammed-early / non-monotonic)
  aligner.py                     — align(): word→line matching, interpolation over *sung* time,
                                     monotonicity, confidence — the offline-testable core
  activity.py                    — intervals_from_rms(): vocal-stem RMS envelope → intervals of
                                     actual singing (pure; the torch part lives in the backend)
  backends/base.py               — AlignmentBackend Protocol + Word + BackendResult
                                     (words + optional vocal activity; swappable + mockable)
  backends/mock.py               — deterministic fake for tests
  backends/torchaudio_backend.py — real backend: Demucs vocal sep + chunked wav2vec2 CTC forced
                                     alignment with a star wildcard token (torchaudio; memory
                                     bounded by 30s windows, not track length; lazy heavy imports;
                                     run from the AI venv). build_targets() needs no torch and is
                                     unit-tested; it warns when the lyrics are in a script the
                                     model has no orthography for
  cli.py                         — python -m lyric_timing audit|retime
setup-ai.sh                      — creates the AI venv at ~/.local/share/spindlebot/ai-venv
                                     (Python 3.13) from requirements-ai.txt

docs/                            — human-facing guides; see "Documentation map" above for
                                     which doc owns what. Explanations live here, RULES live
                                     in this file — don't restate one in the other.

tests/
  test_config.py
  test_disc_check.py
  test_fetch_art.py
  test_fetch_lyrics.py
  test_notify.py
  test_pretag.py
  test_runner.py
  test_staging.py
  test_identity.py               — core/identity (controllable-md5 fake-FLAC fixture)
  test_albums.py                 — core/albums album_key
  test_vclock.py                 — core/vclock version-vector logic
  test_db.py                     — connection + schema migrations (v1–v7)
  test_repositories.py           — audio/location/presence repos
  test_sidecar_repositories.py   — album/sidecar/sidecar-presence repos
  test_run_action_repositories.py— run + pending_action repos
  test_lyric_conflict_repositories.py — lyric_doc/lyric_version + conflict repos
  test_locations.py              — location registry + LocationKind
  test_volumes.py                — marker files + root resolution
  test_inventory.py              — inventory service (+ albums, sidecars, beets linkage, scan status)
  test_reconciler.py             — reconciler planner (copy/missing/conflict, min_copies, scan gate,
                                     lyric lineage: linear-edit/behind/concurrent, per-copy observed_utc)
  test_lyrics_sync.py            — lyric lineage service (current/behind/concurrent, legacy-head
                                     repair, stable-uuid actor, per-observation version presence)
  test_review_cli.py             — spindlebot review CLI (plan + acknowledge)
  test_push.py                   — push service + CLI: never prunes the authoring copy, dry-run
                                     plans only, sync stays scoped to the pushed location
  test_collection_match.py       — THE matcher contract: normalization + a match table whose
                                     rows are real Discogs/beets pairs (incl. the containment
                                     cases a whole-string fuzzy match got wrong)
  test_collection_discogs.py     — Discogs transformer against tests/fixtures/
                                     discogs_collection_page1.json + client paging/throttle/
                                     cache/errors (injected fetcher; never hits the network)
  test_collection_audit.py       — audit service, fixture provider, registry, library index
  test_collection_cli.py         — spindlebot collection-audit CLI (text + --json)
  test_collection_ignore.py      — ignore store round-trip, audit overlay, and the
                                     collection-ignore CLI (add/list/remove/clear)
  test_collection_browser.py     — collection-browser Flask endpoints (ignore/unignore/
                                     audit.json), the origin guard, and that the EXPORTED
                                     report stays inert (no dead buttons)
  test_collection_report.py      — HTML report: structure, escaping, http(s)-only URL
                                     sanitization, self-containment, --html CLI wiring
  test_notes_identity.py         — THE note identity contract: which spellings fold onto
                                     one subject, and which must stay apart
  test_note_models.py            — note row models + fail-loud enum validation
  test_note_markdown.py          — parse/render incl. the round-trip property, gapped
                                     chains, and the one shape markdown cannot express
  test_note_repositories.py      — note + subject repos: no-op edits, canonical bodies,
                                     display-field preservation, empty-filter semantics
  test_note_resolve.py           — resolution: never guesses; --new is the only way to
                                     create a subject the library lacks
  test_notes_service.py          — service filters (downward reach), sessions, soft delete
  test_note_cli.py               — the note CLI: four body-input modes, refusal on an
                                     ambiguous subject, argv value-vs-positional parsing
  test_note_import_export.py     — atomic + idempotent import, and the end-to-end
                                     export → fresh DB → export byte-equality round trip
  test_lyric_timing_lrc.py       — lyric_timing/lrc parse/format
  test_lyric_timing_detector.py  — audit heuristics
  test_lyric_timing_aligner.py   — word→line assignment, interpolation (incl. over sung time),
                                     monotonicity (mock backend)
  test_lyric_timing_activity.py  — RMS envelope → singing intervals
  test_lyric_timing_backend_targets.py — CTC target building: star placement, word separators,
                                     unmappable words (pure; no torch)
  test_lyric_timing_cli.py       — audit + retime CLIs (mock backend)
  test_lyric_timing_torchaudio.py— real-backend integration; skipped unless
                                     LYRIC_TIMING_IT_AUDIO/LYRIC_TIMING_IT_LRC set (never in CI)
  test_lrc_editor_ai.py          — lrc-editor /ai-arrange job orchestration (mock backend)
  test_lrc_editor_audit.py       — lrc-editor /audit page: run job, saved-state recall, /load
  test_beets_config_template.py  — guards on the SHIPPED beets-config.yaml: no committed
                                     secret, the album_dir path override survives, one
                                     template only. Text-parsed, NOT PyYAML — requirements.txt
                                     stays light and a template guard isn't worth a dep.
  shell/                         — bats shell tests (shellcheck + integration)
    test_install_beets_config.bats — install-beets-config.sh: installs when absent, and
                                     NEVER overwrites an existing beets config
```

## ImportRunner stage sequence

`spindlebot/pipeline/runner.py` — `ImportRunner.run()`:

1. **trigger validation** — directory → `album_dir = trigger`; `.log` → `album_dir = trigger.parent`; other → logged and skipped
2. **double-fire guard** — `.log` mode only: already-archived log → clean exit
3. **disc check** — `check_wait()`: wait if multi-disc set incomplete (bypass with `--force`)
4. **pretag** — normalize tags before beet sees them
5. **beet import** — streams live to terminal when echo callback set
   - **duplicate handling** (per album batch): a green `beet import` that adds NO new items is checked against the existing library (match by `musicbrainz_albumid`, else BOTH `albumartist`+`album` — a one-sided fallback could false-match an unrelated album — on items added *before* the import). A match ⇒ already-in-library duplicate: log the `⏭` milestone, move the rip to `duplicates_dir/<artist>/<album>/`, notify, and skip the remaining stages for it. No match ⇒ a *different* no-op failure: warn and LEAVE the files in Import (never moved/discarded). If the post-import `beet ls` verification itself *fails* (nonzero exit), the result is UNKNOWN — skip duplicate handling and leave the files in place rather than risk moving a real import.
6. **multidisc fix** — patch `disctotal` + `multidisc` flex attr in beets DB via `sqlite3`
7. **beet move** — relocate to canonical library paths
8. **posttag** — strip beet alias tags, truncate DATE to year
9. **fetch-art + fetch-lyrics** — embed art, write `.lrc` sidecars
10. **archive** — move XLD `.log` to archive dir
11. **auto-sync-or-hint** — only on a fully successful run with `spindlebot_cfg` set (mirrors the `via_processing` gate). If `core.auto_sync_on_import` is **false** (default): log a tail-friendly HINT to run `music-sync.sh` manually. If **true**: check whether the retention destination path (`ImportConfig.retention_path`, the first enabled **local_drive** `[[destinations]]` — an rclone path can never serve as the mount check) exists — mounted ⇒ log `🔄 auto-syncing…` and invoke the self-guarding `music-sync.sh` (do NOT reimplement sync); not mounted ⇒ log a reconnect hint and don't invoke. A sync failure here is logged, never promoted to an import failure. Injectable via `ImportRunner(sync_runner=…)` + `ImportConfig.sync_script`/`retention_path` so tests never shell out.

`ImportRunner.__init__` accepts an optional `echo: Callable[[str], None]` for live terminal
feedback, and an optional `sync_runner: Callable[[Path], int]` (defaults to running
`sync_script` via subprocess) so auto-sync is testable without shelling out.
`_log(msg, *, echo=True)` always writes to the log file; routes to echo only for
user-facing milestones (emoji-prefixed). Verbose/internal messages pass `echo=False`.

## Testing

Tests are the contract, not the implementation. A failing test after a code change means:
investigate whether the behavior broke first. Only change a test if the intended behavior
intentionally changed — and that should be an explicit decision, not a response to friction.
Never silently update tests to make CI green.

CI runs on every push/PR:
- `python` job: `pytest tests/ --ignore=tests/shell`
- `shell` job: shellcheck + bats `tests/shell/`

Both must pass. shellcheck must be clean — no suppressions without a comment explaining why.

## Listening notes (schema v8)

Notes are the **only authored, un-regenerable data** in `spindlebot.db`.
Everything else comes back from `spindlebot inventory`; a lost note does not.
Four rules follow, and none of them are negotiable:

1. **Notes key to musical works, never to bytes.** `audio_content.id` is a
   decoded-audio MD5 — one rip of one pressing — so a note keyed to it dies on a
   re-rip and forks on a remaster. Album subjects reuse `album_key()` unchanged
   (so `note_subject.subject_key` **is** `album.album_key`, and note → library
   album is a plain join); artists and tracks use `core/notes.py`.
   `track_key` deliberately excludes disc/track number — see gotcha #2, the
   numbering is patched *after* import.
2. **No foreign key from a note into the library.** A note about an unripped
   album, an artist with no rows, or a pruned track is legal. Resolution is a
   lookup, never a constraint. `note.subject_id` also carries no `ON DELETE`
   clause: deleting a subject that still has notes must fail loudly.
3. **Revisions append; deletes are soft.** Editing writes seq+1 and an unchanged
   body writes nothing at all. `rm` is a status change. Never add a code path
   that overwrites or hard-deletes authored text.
4. **`note export` must keep working.** `parse(render(x)) == x` is tested
   end-to-end (export → fresh DB → export → byte-equal). It is the guarantee
   that the writing is never trapped in SQLite.

**`normalize_artist` is a FUZZY-MATCHING normalizer and must never back an
identity key.** Use `artist_key` / `text_key`. It went wrong three times on one
branch, two different ways: it replaces punctuation with a SPACE, so "Old 97's"
folds to `old 97 s` and "Old 97s" to `old 97s`; and it strips a leading article,
so "The Band" and "Band" reduce to the same string. The collection matcher
absorbs both because it scores candidates afterwards — a uuid has no downstream,
so the second one merged two real artists' notes permanently and in silence.
Article-insensitivity belongs in **lookup**, which prefers strict keys before
accepting a unique loose match. Resolution keys off the library's spelling;
filters and wishlist adoption use the same preference without merging distinct
identified releases or choosing among ambiguous loose candidates.
Loose adoption requires the resolver's transient `allow_loose_artist` evidence
that the full library contains only one matching artist identity; `--mbid`
does not narrow that safety check. Callers without library context stay strict.

**`note export` sorts by artist → album → track for a reason beyond
readability.** Heading nesting cannot express an empty parent level once one is
in scope, so a note that empties a level must never follow one that fills it;
sorting None as `""` puts such notes first within their prefix and makes the bad
ordering unreachable. `core/note_markdown.unrepresentable()` states the limit and
a test asserts the sort keeps it empty.

Resolution **never guesses**: ambiguous returns candidates and exits non-zero,
and `--new` is the only way to create a subject the library lacks. A note filed
under the wrong album is invisible, because nothing errors later. Three
consequences that are easy to undo by accident:
- **Settle the ARTIST before matching a title.** Calling `match_items` directly
  inherits its *fuzzy* artist candidates, so a typo'd artist plus an exact album
  title came back OWNED. `_match_artist` is the single rule for "same artist".
- **An exact title matching two releases is ambiguous**, not first-wins —
  editions differ by `mb_albumid`, and picking one bakes an arbitrary release
  into the subject key.
- **`--new` keys off the library's artist spelling**, not what was typed, or
  "Old 97s" and "Old 97's" fork into two subjects for one unowned record.

**A subject's key changes when its identity sharpens**, because `album_key`
prefers a MusicBrainz id — so a note written before an album was ripped must be
ADOPTED onto the real subject, or it is silently orphaned on a key nothing
resolves to. `services/notes.find_adoptable_subject` decides, and it matches on
CANONICALIZED DISPLAY FIELDS, not on a recomputed key: `alt_keys` goes through
`album_key`, which only lowercases and strips, so a wishlist typed "Old 97s" did
not match a later library row spelling it "Old 97's". Only an UNIDENTIFIED
subject is adoptable and only BY one carrying an mbid, which is what keeps two
real editions from merging.

`note import` must adopt too: a DUPLICATE row (body already present) still needs
its subject re-keyed, and `apply_import` therefore runs even when nothing is
READY. A session is only opened when something will be written into it.

**No user input may reach a traceback.** `cmd_note` ends in a boundary that
turns every user-causable failure — a bad `-F` path, non-UTF-8 bytes, a missing
row, a foreign-key refusal, a failed conversion — into `fail()`. This was fixed
four times as individual instances first (`note show nope`, `note tag 999`,
`--session nope`, `-F /nope`) before being fixed as a class; specific checks
still come first where a better message is possible, but the floor is there so
the next one degrades to an error rather than a stack trace. Integer options are
listed in `_NOTE_INT_OPTIONS` and validated in one place, so a new numeric flag
cannot reintroduce a bare `int()` on user input.

**Anything the CLI does not define is an error, PER SUBCOMMAND** (`_NOTE_SPECS`).
Silently ignoring unknown options is not lenient, it is dangerous: `note list
--artistt X` dropped the filter and listed the whole corpus, and `note export
--artsit X` exported everything. A single shared flag table was not enough
either — it let `note list --new` and `note export --tag todo` through to be
ignored, dropped stray operands, and let a non-numeric id reach a bare `int()`
and print a traceback.

**Two export formats, and the split is deliberate.** Markdown carries PROSE for
humans and nothing else; `note export --json` is a structured archival export (tags, uuid,
subject key, timestamps, sessions, every revision, INCLUDING soft-deleted notes)
with no implemented JSON restore command. Database recovery needs a SQLite
backup. Markdown stays active-only — it cannot record deletion
state, so re-importing a deleted note would resurrect it.
Encoding tags into the markdown was tried and reverted: tags are an open set, so
no delimiter is safe inside one, and any marker can also begin a line of real
writing. Do not re-add metadata to the markdown format.

**`library_index._dedupe` groups by artist+title but keeps one row per distinct
`mb_albumid`.** Collapsing on artist+title alone merged an original and a
reissue, which understated the audit AND silently disabled note resolution's
release disambiguation — a resolver can only refuse to guess between editions it
can see. A row with no MBID is kept only when its group has no identified
release at all, which is the beets-vs-DB overlap the function exists for.

**`--new` means "the library is not the authority", never "pick one".** Gated on
the match STATUS being MISSING with no exact releases — not on how many releases
share a title, which let an UNCERTAIN near-miss ("Fite Songs" against a library
holding "Fight Songs") mint a second subject. Also blocked when the artist
matches several real artists. `--mbid` is a precise claim: it requires
`--album`, and an unknown id is refused even under `--new` rather than dropped.

**`--new` skips an UNAVAILABLE library (RuntimeError), never an invalid one.** A
mistyped `--index` raises ValueError and must reach `fail()`; swallowing it
silently consulted a different backend than the one asked for.

**Dedup must look where adoption will land.** `note import` checks
`subject.alt_keys` as well as the current key; otherwise re-importing a note
whose album has since been ripped inserts a second copy, since the MBID-backed
key it now resolves to has no row yet.

## Known gotchas

**1. multidisc flex attribute**
`beet modify multidisc=` **deletes** the DB row, causing `$multidisc` to render as the literal
string `"$multidisc"` (truthy) in templates. Always INSERT via `sqlite3` directly. This is
handled in `runner.py` `_fix_multidisc()` — don't change the approach.

**2. disctotal from MusicBrainz**
Can report `disctotal=2` for single-disc albums (DualDiscs, conceptual A/B sides). The runner
patches this post-import based on actual disc count, not MusicBrainz metadata.

**2a. Read the rip's own tags BEFORE `beet import` — it moves the files**
beets runs with `import: move: yes`, so `beet import` relocates the rip out of Import. Any
stage that reads tags off `batch.disc_source` afterwards opens paths that no longer exist;
`_read_disc_tags` swallows the error per file, so `count_discs` quietly returns 1 instead of
failing. That fed `_fix_multidisc` a permanent `actual_discs=1`, whose else-branch stamps
`disctotal=1, disc=1` over every track — flattening genuine multi-disc albums into one
directory and making the `actual_discs > 1` branch dead code. `_import_one_album` now captures
the count at the top, before the import. The test suite missed this for the same reason: the
`beet import` double left the source files in place. Any new runner test that depends on
post-import state must use `_consuming_import_stub_beet`, which models the move.

**3. beets `path:` query syntax**
Always use a trailing slash: `path:/full/path/` — without it, matches may be missed.

**4. DwRugged path reconciliation**
After rsync, the beets DB still has local paths. The sync script updates them via `sqlite3
UPDATE`. This must happen before any lyrics fetch on DwRugged.

**4a. `items.path` is a BLOB — any raw SQL rewrite must `CAST(... AS BLOB)`**
beets stores `items.path` as a BLOB and `PathQuery.col_clause()` binds its pattern as one
too, but SQLite's `replace()` returns TEXT — and SQLite never compares TEXT equal to BLOB.
So a bare `UPDATE items SET path = replace(path, …)` silently retypes every row it touches,
after which **`beet ls path:…` matches nothing** library-wide. Nothing errors; the failure
surfaces far away, as `beet move path:<dir>/` reporting "No matching items found" and albums
stranding in Processing. `music-sync.sh` step 5 is the one place that does this, and it is
covered by the `typeof(path)='blob'` assertions in `tests/shell/test_music_sync.bats` —
a value-only assertion passes against the bug, so any new test must check the storage class.
To repair a library already retyped: `UPDATE items SET path = CAST(path AS BLOB) WHERE
typeof(path)='text';`
The **match** side needs a cast too: a bare `path LIKE '…%'` against a BLOB column is
version-dependent — SQLite's LIKE optimization can become a range comparison, and in
storage-class ordering a BLOB sorts after every TEXT value, so it matches nothing. macOS
SQLite 3.51 coerces and matches; CI's older build does not, which only surfaced once the
column was correctly BLOB rather than TEXT. Read through `CAST(path AS TEXT)` on both
sides so neither behaviour is relied on.

**4b. Unreadable album names use `album_dir`, never a retagged `$album`**
Some album names sanitize into noise (`/\/\ /\ Y /\` becomes `____ __ Y __`, since `/`
and `\` cannot appear in a filename). The path template resolves this with
`%ifdef{album_dir,,$album}`: set an `album_dir` flex field and it becomes the directory name,
leave it unset — the case for nearly every album — and `$album` is used exactly as before.
Set it on the **items**, not the album, because `tmpl_ifdef` checks `field in self.item`:
`beet modify album_dir='MAYA' mb_albumid:<id> && beet move`. Do **not** instead retag
`$album` to a readable value: `mbsync` is an enabled plugin and reverts MusicBrainz-derived
fields on the next metadata sync, which sends the directory straight back to the noise name.

**4c. Canonical import/move destinations must be guarded by audio identity**
`beet import` can write canonical paths before the runner's Processing move.
Both import and move therefore run through the mandatory collision adapter in
`services/beets_guard.py` / `beets_plugins/spindlebot_collision_guard.py`.
Use beets' post-metadata destination, never a hand-built path or a name-based
album comparison. A directory holding foreign decoded-audio identity refuses
the operation. Guard-owned commands must fail closed if the adapter cannot
load; do not silently fall back to unguarded native import/move.

**5. bootstrap.sh sourcing**
Every shell script sources `~/.config/spindlebot/bootstrap.sh`, which evals
`python -m spindlebot config shell`. If Python or the config fails, all `$SPINDLEBOT_*` vars
will be empty. Scripts should fail loudly, not silently.

**6. PYTHONPATH in shell scripts**
When calling spindlebot modules from shell scripts, always `export PYTHONPATH="$SPINDLEBOT_PIPELINE_DIR"` on a separate line before `exec`. Using `exec VAR=val cmd` syntax doesn't work — the assignment gets prepended to the binary path.

**7. `SPINDLEBOT_IMPORT_DIR` not `SPINDLEBOT_IMPORT`**
The bootstrap env var for the import area is `SPINDLEBOT_IMPORT_DIR` (and the Pending area is `SPINDLEBOT_PENDING_DIR`). Using a name without the `_DIR` suffix silently resolves to empty — fswatch will then watch the wrong directory (the cwd at daemon launch) with no error. `music-watcher.sh` guards against this at startup with an explicit empty-check.

**7a. lrclib 5xx is retried; only a clean answer is a definitive miss**
lrclib serves sporadic 5xx under load — the same query alternates between 200 and 503
seconds apart. `_query_lrclib` retries retryable failures (5xx, 429, connection/timeout)
up to `LRCLIB_RETRY_ATTEMPTS` with exponential backoff; a 404 or any other 4xx is the
server answering and is never retried. This matters because a track that genuinely has
no lyrics exhausts every attempt variant instead of short-circuiting on a hit, so it draws
the most requests and is the most likely to catch a blip — and pre-retry, one blip made
`_fetch_from_lrclib` raise, which writes NO terminal marker, leaves the album short of
`album_lyrics_complete()`, and strands it in Processing indefinitely. Keep the miss/error
distinction intact: never widen "definitive miss" to cover an errored attempt just to get
a marker written. Tests patch `spindlebot.pipeline.stages.fetch_lyrics.time.sleep` — the
module calls `time.sleep` through its own namespace precisely so that patch point works.

**7b. The miss/error distinction cuts BOTH ways — a permanent 4xx is not transient**
Gotcha 7a guards one direction (don't call a blip a miss). The other direction stranded two
albums: an "error" writes no terminal marker, so a *permanent* failure reported as transient
retries a query that can never succeed, forever. Two concrete rules, both load-bearing:
- **Never send lrclib a duration outside 1..3600.** It answers `400 ValidationError`, and a
  long continuous track (a 64-minute album side ripped as one file) always exceeds it.
  `_usable_duration` drops it; duration is a narrowing hint, never required.
- **`_fetch_from_lrclib` suppresses only non-429 HTTP 4xx failures.** It tries several
  (artist, title, album) × (duration, no-duration) variants. A non-429 4xx means the server
  rejected *that variant* as invalid — as definitive as a 404, hiding nothing — so it must not
  suppress a clean miss from another variant. Every other exception remains an error:
  malformed JSON and truncated responses are not proof of a miss, even when
  `_is_retryable` declines an immediate retry. A later successful variant can still win.
Letting a permanent error through also skipped the embedded-lyrics fallback in `_process_file`
(it sits after the `except: return "error"`), so a file that already carried its lyrics still
stranded. Guarded by `TestDurationCap`, `TestPermanentVsTransientFailure`, and
`TestResponseFailures`.

**8. fetch_art test fixtures**
Tests that need controlled art-fetching behaviour must include `musicbrainz_albumid` in the
FLAC fixture tags. Without it, `_fetch_from_caa` is skipped entirely (no MBID → `if mbid:`
not entered), so `_fetch_from_itunes` runs for real against the network.
This is not theoretical: `test_dry_run_does_not_embed` shipped without the MBID and was the
one test in the suite that needed the network. It took ~2 minutes and failed intermittently
on commits that had passed minutes earlier — a CI failure that looks like the PR under
review and isn't. Any test reaching `fetch_art()` must therefore ALSO patch
`_fetch_from_itunes` and `assert_not_called()` it, so a future fixture losing its MBID fails
loudly instead of quietly dialling out.

**9. `lyric_timing retime` runs from the repo root, in the AI venv**
The AI venv doesn't have `lyric_timing` installed — it resolves off the CWD. Any caller
must set `cwd` to the pipeline dir (`lrc-editor` passes `PIPELINE_DIR`), or the subprocess
dies with `No module named lyric_timing`. Same reason `audit` shells out with
`cwd=PIPELINE_DIR`.

**10. `retime` stdout is a data channel**
`--json` and the default LRC output go to stdout and nothing else may. Demucs and torch
print progress freely, so `cmd_retime` wraps the whole `align()` call in
`contextlib.redirect_stdout(sys.stderr)`. Anything new that prints during alignment must
stay on stderr or it will corrupt the caller's parse — this already broke `--json` once.

**11. Heavy imports in `lyric_timing` stay lazy**
`torch`/`torchaudio`/`demucs` are imported inside methods, never at module scope, so
`audit` and the whole test suite run on a bare Python. `_ai_deps_available()` probes for
`torch` via `importlib.util.find_spec` rather than catching an `ImportError` mid-alignment.
MPS watermark env vars must be set *before* torch is first imported.

**12. Collection matching is artist-scoped — do not "simplify" it to one fuzzy score**
Resolve the artist first, then compare titles only within that artist's albums. A whole-string
similarity over `"artist title"` measurably does not work: a multi-disc rip carries a
`" - <disc title>"` suffix from MusicBrainz and Discogs release names run long or short, so
`Ummagumma` vs `Ummagumma - Live Album` scored 0.78 — below every usable threshold and
indistinguishable from an album that genuinely isn't there. Seven real albums were reported
missing that way. The match table in `tests/test_collection_match.py` guards each case.

**13. Non-Latin scripts must survive normalization**
`normalize_*` strips combining marks only from ASCII bases. Blanket NFKD + combining-mark
removal also strips Japanese dakuten (パ decays to ハ, a different kana), and an ASCII-only
character class empties a katakana title entirely — which throws away the only thing a
dual-script release can match on. A library tagged in a different script than the collection
lists (e.g. beets `ベック / ハイパースペース(2020)` vs Discogs `Beck / Hyperspace (2020)`)
remains unmatchable without transliteration; that is what the ignore list is for, not a reason
to add a heavy dependency to `spindlebot/`.

**14. `push` must never grow a prune step**
`services/push.py` stops at sync on purpose. `prune_released` has NO per-location scope —
it releases every Pending file verified on *any* retention location — so a DAP configured
`is_retention = true` would make a post-push prune release the authoring copy on the strength
of the DAP alone, long before the retention drive has it. That is the whole reason push is
safe to run against a retention DAP today, ahead of decoupling retention from the
`min_copies` floor. `tests/test_push.py::test_push_never_prunes_the_authoring_copy` guards
it (verified: it fails when a prune is added). Adding "and prune when the pass is clean"
is not a convenience — it is the data-loss path.

## Code quality non-negotiables

- shellcheck clean on all `.sh` files before commit. Use `# shellcheck disable=SC####` with a comment explaining why — no blanket suppressions.
- ruff for Python linting (configured in `requirements.txt`).
- No print-driven side effects in library code. `print()` only in CLI entry points.
- beets template vars (`$albumartist`, `$path`, etc.) must be in single quotes in shell — use `# shellcheck disable=SC2016` with the comment `"beet template var, not a bash var"`.
- All new Python modules go in `spindlebot/` — or, for the optional AI subsystem, in `lyric_timing/` — and must have corresponding tests in `tests/`. Nothing that pulls a heavy dependency (torch, demucs) may land in `spindlebot/`; that boundary is what keeps the core pipeline and CI light.

## Design decisions

- Use `subprocess` (not shell) for `beet` and `rsync` calls in Python — easier to test and capture output.
- Each pipeline stage: typed input → typed result, no global state.
- `mutagen` for all tag reading/writing — never shell out to `metaflac` or `id3v2`.
- `AUDIO_EXTENSIONS` in `spindlebot/disc.py` is the single source of truth for supported formats.
- Bandcamp `COMMENT` tags (`"Visit https://...bandcamp.com"`) are preserved — do not strip them.

## Future constraints to keep in mind

**DAP/multi-device library tracking:** Daniel has DAPs (digital audio players) each with their
own Library folders. The current model ("library = whatever is at known paths") will eventually
need a device registry: which copies exist, on which device, at what sync state. This is
orthogonal to beets' per-track metadata. When building Phase 3 destination flexibility,
destinations should be first-class named entities with sync state — not just rsync targets.

**The beets DB is not the long-term source of truth.** It knows about local paths. A future
SpindleBot DB would track copies across devices.

## Environment

- macOS, Apple Silicon
- Python: `/opt/homebrew/bin/python3` (3.11+, currently resolves to 3.14 — tests pass on both)
- beet: `/opt/homebrew/bin/beet`
- Config: `~/.config/spindlebot/config.toml` + `secrets.toml`
- Import area: `~/Library/Application Support/SpindleBot/Import` (active import; formerly `~/Music/Staging`)
- Processing area: `~/Library/Application Support/SpindleBot/Processing` (in-flight import processing; albums promote to Pending once lyric-complete; `core.processing_dir`, env `SPINDLEBOT_PROCESSING_DIR`)
- Pending area: `~/Library/Application Support/SpindleBot/Pending` → `/Volumes/DwRugged/Music/Library` (processed, lyric-complete albums awaiting distribution; formerly `~/Music/Library`)
- Duplicates area: `~/Library/Application Support/SpindleBot/Duplicates` (already-in-library rips moved here by import instead of stranding in Import; `core.duplicates_dir`, env `SPINDLEBOT_DUPLICATES_DIR`)
- beets DB: `~/.config/beets/library.db`
- launchd agents: `com.strangestlens.music-watcher`, `com.strangestlens.music-sync`

## Setup and useful commands

```bash
cd ~/Music/music-pipeline
./setup.sh                                                   # first time (and after moving pipeline dir)
                                                             # installs music-watcher.sh + plists
python3 -m spindlebot check                                  # validate environment
python3 -m pytest tests/ -v                                  # run test suite
bats tests/shell/                                            # run shell tests

python3 -m spindlebot import-staging --dry-run               # preview what's in the Import area
python3 -m spindlebot import "~/Library/Application Support/SpindleBot/Import/Album/"        # import a specific directory
python3 -m spindlebot import "~/Library/Application Support/SpindleBot/Import/Album.log" --force   # skip disc check
python3 -m spindlebot finalize [--dry-run] [--json]          # retry lyrics + promote lyric-complete albums out of Processing → Pending
python3 -m spindlebot fetch-art <album_dir> [--dry-run] [--force]
python3 -m spindlebot fetch-lyrics <album_dir> [--dry-run] [--force]

python3 -m spindlebot collection-audit [--handle <name>] [--media cd,vinyl] [--index auto|beets|db] [--refresh] [--html <f>] [--json]
python3 -m spindlebot collection-ignore <id...> [--reason <t>]  # stop reporting a disc as missing
python3 -m spindlebot collection-ignore --list | --remove <id...> | --clear --yes
                                                             # optional: what's in the Discogs
                                                             # collection but not in the library
python3 -m spindlebot inventory [--location <name>] [--json]  # scan a location into the DB (read-only re: bytes)
python3 -m spindlebot review --location <name> [--json]       # plan reconciliation (run inventory first); no bytes moved
python3 -m spindlebot review --acknowledge-run <run_id>       # acknowledge a run's proposed actions
python3 -m spindlebot push --location <name> [--dry-run] [--json]  # fill one location in one pass; NEVER prunes
python3 -m spindlebot restart                                # restart launchd agents

./setup-ai.sh                                                # one-time: install AI lyric-timing deps (heavy)
python3 -m lyric_timing audit <dir-or-lrc...> [--json]       # flag .lrc files needing re-timing (no heavy deps)
~/.local/share/spindlebot/ai-venv/bin/python -m lyric_timing retime <audio> <lrc> \
    [--overwrite] [--json] [--no-vocal-sep] \
    [--model wav2vec2_en|mms_fa]                             # AI re-time via forced alignment (run from repo root;
                                                             #   mms_fa = multilingual, for non-English lyrics)
```
