# complexity-ratchet

A composite GitHub Action that fails CI when Python code touched by a PR
regresses in [Radon](https://radon.readthedocs.io/) cyclomatic complexity.

It compares functions and methods (not classes — see below) between the
merge-base of `origin/main` and the head revision, for files that changed
between those two points, and fails when:

- a changed file does not parse, or
- a function/method exists only at head and its complexity is worse than
  grade B (complexity > 10), or
- a function/method exists at both revisions, its complexity increased, and
  the resulting (head) complexity leaves grade A (complexity > 5).

A regression that lands the block anywhere within grade A — e.g. 1 → 2, or
4 → 5 — is allowed: grade A is already the lowest, self-imposed complexity
band, so a one-point wobble inside it (a single added guard clause, say)
isn't the kind of creep this ratchet exists to catch. Once a block's head
complexity leaves grade A, any increase is flagged, including further growth
of an already-worse-than-A block.

New code is held to a real bar; existing code you didn't touch is never
penalized; and code you did touch can only get simpler, stay the same, or
wobble within grade A.

## Why classes are excluded

Radon reports a class's "complexity" as roughly
`average(method_complexities) + 1` — not a measurement of anything you
changed. Adding one perfectly reasonable method whose complexity is above a
class's current average will always raise that average, regardless of how
clean the method is. Ratcheting on that number punishes normal class growth
and rewards gaming it (e.g. moving methods to module-level functions purely
to dodge the average). Per-function/method complexity doesn't have this
problem, since each one is a real, independent unit — so only those are
ratcheted.

## Usage

### Local checks

The comparison engine can check edits that have not been committed yet:

```bash
uvx --from 'git+https://github.com/relomy/complexity-ratchet@v0.1.0' \
  complexity-ratchet --base origin/main --worktree
```

`--worktree` compares the base revision with the current working tree and
includes staged, unstaged, and untracked Python files. Moves are recognised
whether or not they are staged; this works on a temporary copy of the Git index,
so your index is not changed. It can be run from any directory in the
repository: the whole repository is checked, and reported paths are relative to
its root. The command takes revisions, not paths. `--head` remains the
revision-based mode used by the GitHub Action.

The CLI and GitHub Action are released together using semantic version tags.
Release Please opens a release PR from Conventional Commit messages merged to
`main`; merging that PR creates the corresponding GitHub release and tag.

Your workflow needs to check out enough history to resolve a merge-base
(`fetch-depth: 0`, or at least enough to reach the base branch), and needs
Python + `radon` available on `PATH` (or via whatever command you pass as
`python-command`) before calling this action.

```yaml
- uses: actions/checkout@v4
  with:
    fetch-depth: 0

- uses: astral-sh/setup-uv@v5
- run: uv sync

- uses: relomy/complexity-ratchet@main
  with:
    python-command: "uv run python"
```

Pin to a commit SHA or tag once one exists, rather than tracking `main`, so a
change here can't silently affect every caller repo's CI on its next run.

### Inputs

| Input             | Default                                   | Description                                                        |
| ------------------ | ------------------------------------------ | -------------------------------------------------------------------- |
| `base`            | merge-base of `origin/main` and `head`    | Base revision to compare against.                                   |
| `head`            | `HEAD`                                    | Head revision to check.                                             |
| `python-command`  | `python`                                  | Command used to invoke Python (e.g. `uv run python`, `poetry run python`). |

## Known limitations

- Assumes the base branch is named `main` when `base` isn't given.
- No path-exclusion mechanism — every changed `.py` file is in scope
  (including tests, migrations, generated code).
- A block renamed and made more complex in the same change is treated as
  "new" (checked against the grade-B bar) rather than as a regression of
  the old block, since blocks are matched by qualified name.
- A file that did not parse at the base revision has nothing to compare
  against, so all its blocks are checked as new.
- Requires enough git history to compute a merge-base; a shallow checkout
  can make that fail.

## Development

```bash
uv sync --locked --all-groups
uv run ruff format --check
uv run ruff check
uv run ty check
uv run xenon --max-absolute B .
uv run pytest
uv run --locked --isolated --python 3.13 --only-dev py-standard-check .
uv run --locked --isolated --python 3.13 --only-dev py-standard-check --local .
```

The lint setup follows [py-standard](https://github.com/relomy/py-standard) v0.4.0:
Ruff's default rules plus the base families in `extend-select`. `--local` also
checks that `.venv` matches `uv.lock`. py-standard is a dev dependency that needs
Python 3.13, while this project supports 3.11, so its commands run in a separate
environment (`--isolated`) that leaves `.venv` as it is.

### Commit subjects

Commit subjects and PR titles follow `type(scope): lowercase summary`, with the
scope optional and no trailing period. The types are feat, fix, perf, refactor,
test, docs, build, ci and chore. CI checks PR titles. Enable the `commit-msg`
hook once per clone:

```bash
git config core.hooksPath .githooks
```

The setting is shared by every worktree of the clone, so a worktree on a commit
without `.githooks/` runs no hook, and Git no longer runs hooks in `.git/hooks`.
The first commit needs network access if uv has not cached Python 3.13 and the
dev tools yet.
