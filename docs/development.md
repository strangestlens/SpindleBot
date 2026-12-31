# Development

Read [`CLAUDE.md`](../CLAUDE.md) first. It's the contract — layering rules,
naming conventions, the active epic, and the full gotcha list. This page covers
the mechanics: how to run things, what CI enforces, and how work lands.

## Running the suites

```bash
python3 -m pytest tests/ --ignore=tests/shell    # Python suite
git ls-files -z -- '*.sh' | xargs -0 shellcheck  # shell lint
bats tests/shell/                                 # shell integration
python3 -m ruff check .                           # lint
```

Both suites must be green before anything lands.

## Testing philosophy

**Tests are the contract, not the implementation.** A failing test after a code
change means: investigate whether the behaviour broke, first. Only change a test
if the intended behaviour intentionally changed — and that should be an explicit
decision, not a response to friction. Never silently update a test to make CI
green.

Practical consequences:

- Every new module in `spindlebot/` or `lyric_timing/` needs tests in `tests/`.
- Anything touching FLAC identity uses the controllable-STREAMINFO-md5 fake-FLAC
  fixture (`_write_flac` in `tests/test_identity.py` / `tests/test_inventory.py`),
  so hashes are deterministic without shipping binaries.
- External calls are injected, never live. The Discogs client takes a fetcher;
  the alignment backend sits behind a `Protocol` with a deterministic mock;
  `ImportRunner` takes a `sync_runner`. The standard `pytest` run touches no
  network and needs none of the AI dependencies.
- `tests/test_lyric_timing_torchaudio.py` is the one exception — it exercises
  the real model stack and is skipped unless `LYRIC_TIMING_IT_AUDIO` and
  `LYRIC_TIMING_IT_LRC` point at a real track. It never runs in CI.

## CI

`.github/workflows/ci.yml` runs on pushes and pull requests. The Python
matrix produces two independent checks. SpindleBot runs from source and has
no separate build target.

| Required GitHub check on `main` | Commands |
|---|---|
| `Python tests (3.11)` | `python -m ruff check .` and `python -m pytest tests/ -v --ignore=tests/shell` |
| `Python tests (3.14)` | Same commands under Python 3.14 |
| `Shell lint + tests` | `git ls-files -z -- '*.sh' \| xargs -0 shellcheck` and `bats tests/shell/` |

Install the Python CI dependencies with
`python -m pip install -r requirements.txt pytest beets==2.7.1`.
Check the active GitHub rules with
`gh api repos/{owner}/{repo}/rules/branches/main` when changing job names.
A workflow can run successfully without being required by a branch rule.

Ubuntu CI cannot exercise launchd, fswatch, XLD, macOS permissions, native
case-insensitive paths, removable-drive mounts or the real AI model on Apple
Silicon. For changes in these areas, exercise the affected flow on a Mac with
a scratch library and test volume. Record the environment and outcome in the PR.

**Why both Python versions.** 3.11 is the floor the code claims to support
(`StrEnum`, `tomllib`); 3.14 is what the dev machine runs. Testing only the
floor lets dev-machine-only syntax through — a 3.12+ f-string did exactly that.
Testing only 3.14 would let the documented floor rot.

Locally, `python3.10 -m compileall` is a cheap pre-push syntax gate for the
floor.

## Code quality non-negotiables

- **shellcheck clean** on all `.sh` files. `# shellcheck disable=SC####` needs a
  comment explaining why — no blanket suppressions. beets template vars
  (`$albumartist`, `$path`) must be single-quoted in shell, with
  `# shellcheck disable=SC2016` and the comment `"beet template var, not a bash var"`.
- **ruff is pinned** (`ruff==0.15.20` in `requirements.txt`). An unpinned linter
  drifts and breaks unrelated PRs on new default rules; bumping it is a
  deliberate cleanup, not a side effect of someone else's change.
- **No print-driven side effects in library code.** `print()` belongs in
  `cli.py` and the standalone web tools, nowhere else. Services return typed
  results; the CLI renders them.
- **Nothing heavy in `spindlebot/`.** torch, torchaudio, demucs, and Flask stay
  out of the core package — that boundary is what keeps the pipeline and CI
  light. Heavy AI deps go in `lyric_timing/` with its own venv; Flask tools
  (`lrc-editor`, `collection-browser`) live at the repo root as standalone
  executables.
- **Schema is append-only.** Never edit a shipped `schema_v*.sql`; add a new
  version and register it in `migrations.py`.

## Branch and PR workflow

Follow [Workflow](../CLAUDE.md#workflow) for approval, draft state, both
review rounds, blockers and secret handling.

For each round, commit first. Set `base` to the PR's actual base branch
(`main` for an independent change). Resolve the branch tip once so the
reviewer sees the same committed changes even if the checkout moves.

```bash
git fetch origin
branch=$(git branch --show-current)
commit=$(git rev-parse --verify "refs/heads/$branch^{commit}")
range="origin/$base...$commit"
git diff --stat "$range"
git diff "$range"
```

Stop if a command fails or the diff is empty. Give the reviewer the expanded
range. Before any authorized push, inspect all unpublished patches, including
changes introduced by merges. Repeat for every outgoing branch in a stack.

```bash
git fetch origin
git log -p --diff-merges=first-parent "refs/heads/$branch" --not --remotes=origin
```

For dependent PRs, `gh stack link` connects existing PRs. Use
`gh pr ready NUMBER --undo` before reviewing or pushing to an existing ready
PR. Use `gh pr create --draft` for a new PR and `gh pr ready NUMBER` after
the readiness conditions are met.

## Repo layout

`CLAUDE.md` carries the annotated file map and the layering rules that go with
it. The short version:

```
spindlebot/       the package — core/ (pure) → db/ (SQL only in repositories/)
                  → services/ (orchestration) → cli.py (the only place that prints)
lyric_timing/     optional AI subsystem, peer package, heavy deps
tests/            pytest suite + tests/shell/ (bats)
*.sh              thin shims that source bootstrap.sh
lrc-editor        standalone Flask apps, outside the package on purpose
collection-browser
```
