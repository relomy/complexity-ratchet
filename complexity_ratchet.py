"""Fail CI when touched Python code regresses in cyclomatic complexity.

Compares Radon cyclomatic-complexity blocks between the merge-base of
``origin/main``/``HEAD`` (or explicit revisions) and the head revision, for
Python files changed between those two points. A block is identified by its
qualified name (module path + class + function/method name) so that reordered
code doesn't produce false positives as long as the block's name is stable.
Renamed or moved files (detected by ``git diff -M``) are compared against
their pre-move content, with the base side keyed under the new path. A file
that is renamed and edited past git's similarity threshold is seen as a delete
plus an add, so its blocks count as new.

Only function/method blocks are compared. Radon's class-level "complexity" is
an average of its methods' complexities (roughly ``avg(method_complexities) +
1``), not a real measurement of anything a change touches directly: adding a
single well-scoped method whose complexity is above the class's current
average always raises that average, regardless of how clean the method is.
Ratcheting on that number would punish normal class growth and reward
gaming it (e.g. moving methods to module-level functions purely to dodge the
average), so class blocks are excluded here; per-method/per-function
complexity is where a real regression would show up anyway.

Fails when:
  - a function or method exists only at head and its complexity is worse
    than grade B (i.e. complexity > 10), or
  - a changed file does not parse at head, or
  - a function or method exists at both revisions, its complexity increased,
    and the resulting (head) complexity leaves grade A (i.e. complexity > 5).
    A regression that lands the block anywhere within grade A -- e.g. 1 -> 2,
    or 4 -> 5 -- is allowed: grade A is already the lowest, self-imposed
    complexity band, so a one-point wobble inside it (a single added guard
    clause, say) isn't the kind of creep this ratchet exists to catch. Once a
    block's head complexity leaves grade A, any increase is still flagged,
    including further growth of an already-worse-than-A block (e.g. 11 -> 15).

Run as a script (``uv run python complexity_ratchet.py``) or import
``compare_blocks``/``check_revisions``/``check_worktree`` for testing.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

GRADE_A_MAX_COMPLEXITY = 5
GRADE_B_MAX_COMPLEXITY = 10


@dataclass(frozen=True)
class Violation:
    qualified_name: str
    file_path: str
    base_complexity: int | None
    base_rank: str | None
    head_complexity: int
    head_rank: str

    def describe(self) -> str:
        if self.base_complexity is None:
            return (
                f"{self.file_path}: {self.qualified_name} is new with complexity "
                f"{self.head_complexity} (grade {self.head_rank}); new code must be "
                "grade B or better"
            )
        return (
            f"{self.file_path}: {self.qualified_name} complexity increased from "
            f"{self.base_complexity} (grade {self.base_rank}) to {self.head_complexity} "
            f"(grade {self.head_rank})"
        )


class RatchetError(Exception):
    """The check could not be completed, so it must not pass."""


@dataclass(frozen=True)
class ParseFailure:
    file_path: str
    error: str

    def describe(self) -> str:
        return f"{self.file_path}: could not be parsed: {self.error}"


def run_git(
    args: list[str],
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    stdin: str | None = None,
) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=None if env is None else {**os.environ, **env},
        input=stdin,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def read_blob(spec: str, cwd: Path | None = None) -> bytes:
    """Return a file's committed or indexed bytes, which need not be valid text."""
    return subprocess.run(
        ["git", "show", spec], cwd=cwd, check=True, capture_output=True
    ).stdout


def get_merge_base(base_ref: str, head_ref: str, cwd: Path | None = None) -> str:
    return run_git(["merge-base", base_ref, head_ref], cwd=cwd).strip()


def _parse_name_status(output: str) -> dict[str, str]:
    """Map each changed ``.py`` path to its path at the base revision.

    ``output`` is NUL-separated ``git diff --name-status -z`` output: a status
    token followed by one path, or two paths (old, new) for renames and copies.
    """
    tokens = output.split("\0")
    paths: dict[str, str] = {}
    i = 0
    while i < len(tokens) and tokens[i]:
        status = tokens[i]
        count = 2 if status[0] in "RC" else 1
        names = tokens[i + 1 : i + 1 + count]
        i += 1 + count
        if names and names[-1].endswith(".py"):
            renamed = len(names) == 2 and names[0].endswith(".py")
            paths[names[-1]] = names[0] if renamed else names[-1]
    return paths


def get_changed_python_files(
    base_rev: str, head_rev: str, cwd: Path | None = None
) -> dict[str, str]:
    """Return {head path: base path} for changed Python files (differ only on renames)."""
    output = run_git(
        [
            "diff",
            "--no-relative",
            "--name-status",
            "-z",
            "-M",
            "--diff-filter=ACMR",
            base_rev,
            head_rev,
        ],
        cwd=cwd,
    )
    return _parse_name_status(output)


@contextmanager
def index_with_untracked_python_files(
    cwd: Path | None = None,
) -> Generator[dict[str, str]]:
    """Yield the environment for git commands to see untracked Python files in the index.

    Git only pairs a move when both ends are in the index, so untracked files are
    marked intent-to-add in a temporary copy of it. The real index is not written,
    and intent-to-add stores no file content in the repository.
    """
    untracked_output = run_git(
        ["ls-files", "-z", "--others", "--exclude-standard"], cwd=cwd
    )
    untracked = [p for p in untracked_output.split("\0") if p.endswith(".py")]
    index_path = Path(cwd or ".") / run_git(
        ["rev-parse", "--git-path", "index"], cwd=cwd
    ).removesuffix("\n")

    with tempfile.TemporaryDirectory() as index_tmp:
        temp_index = Path(index_tmp) / "index"
        if index_path.is_file():
            # copy2 keeps the mtime, which git uses to spot same-second edits.
            shutil.copy2(index_path, temp_index)
        env = {"GIT_INDEX_FILE": str(temp_index), "GIT_LITERAL_PATHSPECS": "1"}
        if untracked:
            run_git(
                [
                    "add",
                    "--intent-to-add",
                    "--sparse",
                    "--pathspec-from-file=-",
                    "--pathspec-file-nul",
                ],
                cwd=cwd,
                env=env,
                stdin="".join(f"{path}\0" for path in untracked),
            )
        yield env


def get_worktree_changed_python_files(
    base_rev: str, cwd: Path | None = None
) -> dict[str, str]:
    """Return {worktree path: base path} for tracked and untracked Python files changed from ``base_rev``."""
    with index_with_untracked_python_files(cwd) as env:
        output = run_git(
            ["diff", "--name-status", "-z", "-M", "--diff-filter=ACMR", base_rev, "--"],
            cwd=cwd,
            env=env,
        )
    return dict(sorted(_parse_name_status(output).items()))


def file_exists_at_revision(
    revision: str, file_path: str, cwd: Path | None = None
) -> bool:
    try:
        run_git(["cat-file", "-e", f"{revision}:{file_path}"], cwd=cwd)
        return True
    except subprocess.CalledProcessError:
        return False


def materialize_files_at_revision(
    revision: str,
    file_paths: list[str],
    dest_dir: Path,
    cwd: Path | None = None,
    source_paths: dict[str, str] | None = None,
) -> list[Path]:
    """Write each file's content at ``revision`` into ``dest_dir``, preserving relative paths.

    ``source_paths`` maps a path in ``file_paths`` to the path to read at
    ``revision`` when it differs (a renamed file). The content is still written
    under the ``file_paths`` name so block keys line up with the head side.
    """
    written: list[Path] = []
    for file_path in file_paths:
        source = (source_paths or {}).get(file_path, file_path)
        if not file_exists_at_revision(revision, source, cwd=cwd):
            continue
        content = read_blob(f"{revision}:{source}", cwd=cwd)
        target = dest_dir / file_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        written.append(target)
    return written


def materialize_worktree_files(
    file_paths: list[str], dest_dir: Path, repo_root: Path
) -> list[Path]:
    """Copy current working-tree files into ``dest_dir`` preserving their paths."""
    written: list[Path] = []
    for file_path in file_paths:
        target = dest_dir / file_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(read_worktree_file(file_path, repo_root))
        written.append(target)
    return written


def read_worktree_file(file_path: str, repo_root: Path) -> bytes:
    """Return a changed file's content, from the index if sparse checkout left it out."""
    source = repo_root / file_path
    if source.is_file():
        return source.read_bytes()
    entry = run_git(
        ["--literal-pathspecs", "ls-files", "-t", "--", file_path], repo_root
    )
    if not entry.startswith("S "):
        raise RatchetError(f"{file_path}: changed file not found in the working tree")
    return read_blob(f":{file_path}", cwd=repo_root)


def require_all_materialized(written: list[Path], file_paths: list[str]) -> None:
    if len(written) != len(file_paths):
        raise RatchetError(
            "could not read every changed file: " + ", ".join(file_paths)
        )


def run_radon_json(paths: list[Path], cwd: Path) -> dict:
    if not paths:
        return {}
    result = subprocess.run(
        [sys.executable, "-m", "radon", "cc", "--json", *[str(p) for p in paths]],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def flatten_blocks(radon_json: dict, root: Path) -> dict[str, dict]:
    """Flatten Radon's JSON output into {qualified_name: block}, keyed by module + name.

    Class-level entries are skipped: Radon reports a class's "complexity" as
    an average over its methods, not a real measurement of any single change,
    so ratcheting on it produces false positives (see module docstring).
    Methods are unaffected -- Radon also lists them as their own top-level
    entries alongside the class.
    """
    blocks: dict[str, dict] = {}
    for file_path, entries in radon_json.items():
        if isinstance(entries, dict):  # {"error": ...}; see parse_failures
            continue
        module = Path(file_path).relative_to(root).as_posix()
        for entry in entries:
            if entry.get("type") == "class":
                continue
            qualified_name = _qualified_name(module, entry)
            blocks[qualified_name] = entry
    return blocks


def parse_failures(radon_json: dict, root: Path) -> list[ParseFailure]:
    """Return the files Radon reported an error for instead of blocks."""
    return [
        ParseFailure(Path(file_path).relative_to(root).as_posix(), entries["error"])
        for file_path, entries in radon_json.items()
        if isinstance(entries, dict)
    ]


def compare_trees(
    base_paths: list[Path], base_dir: Path, head_paths: list[Path], head_dir: Path
) -> list[Violation | ParseFailure]:
    """Compare materialized base and head files.

    A file that does not parse at head is a failure. One that does not parse at
    the base has no blocks to compare with, so its head blocks count as new.
    """
    base_json = run_radon_json(base_paths, cwd=base_dir)
    head_json = run_radon_json(head_paths, cwd=head_dir)

    failures = parse_failures(head_json, head_dir)
    failed_at_head = {failure.file_path for failure in failures}
    for failure in parse_failures(base_json, base_dir):
        if failure.file_path not in failed_at_head:
            print(
                f"{failure.file_path}: could not be parsed at the base revision, "
                "so its blocks are checked as new",
                file=sys.stderr,
            )

    base_blocks = flatten_blocks(base_json, base_dir)
    head_blocks = flatten_blocks(head_json, head_dir)
    return [*failures, *compare_blocks(base_blocks, head_blocks)]


def _qualified_name(module: str, entry: dict) -> str:
    classname = entry.get("classname")
    name = entry["name"]
    if classname:
        return f"{module}::{classname}.{name}"
    return f"{module}::{name}"


def compare_blocks(
    base_blocks: dict[str, dict], head_blocks: dict[str, dict]
) -> list[Violation]:
    violations: list[Violation] = []
    for qualified_name, head_entry in head_blocks.items():
        file_path = qualified_name.split("::", 1)[0]
        head_complexity = head_entry["complexity"]
        head_rank = head_entry["rank"]
        base_entry = base_blocks.get(qualified_name)
        if base_entry is None:
            if head_complexity > GRADE_B_MAX_COMPLEXITY:
                violations.append(
                    Violation(
                        qualified_name=qualified_name,
                        file_path=file_path,
                        base_complexity=None,
                        base_rank=None,
                        head_complexity=head_complexity,
                        head_rank=head_rank,
                    )
                )
            continue
        base_complexity = base_entry["complexity"]
        if (
            head_complexity > base_complexity
            and head_complexity > GRADE_A_MAX_COMPLEXITY
        ):
            violations.append(
                Violation(
                    qualified_name=qualified_name,
                    file_path=file_path,
                    base_complexity=base_complexity,
                    base_rank=base_entry["rank"],
                    head_complexity=head_complexity,
                    head_rank=head_rank,
                )
            )
    return violations


def check_revisions(
    base_rev: str, head_rev: str, repo_root: Path | None = None
) -> list[Violation | ParseFailure]:
    repo_root = repo_root or Path.cwd()
    changed_files = get_changed_python_files(base_rev, head_rev, cwd=repo_root)
    if not changed_files:
        return []

    with (
        tempfile.TemporaryDirectory() as base_tmp,
        tempfile.TemporaryDirectory() as head_tmp,
    ):
        base_dir = Path(base_tmp)
        head_dir = Path(head_tmp)

        base_paths = materialize_files_at_revision(
            base_rev,
            list(changed_files),
            base_dir,
            cwd=repo_root,
            source_paths=changed_files,
        )
        head_paths = materialize_files_at_revision(
            head_rev, list(changed_files), head_dir, cwd=repo_root
        )
        require_all_materialized(head_paths, list(changed_files))

        return compare_trees(base_paths, base_dir, head_paths, head_dir)


def check_worktree(
    base_rev: str, repo_root: Path | None = None
) -> list[Violation | ParseFailure]:
    """Compare ``base_rev`` with the current working tree before committing.

    ``repo_root`` may be any directory inside the working tree.
    """
    # Git reports paths from the top of the tree, but lists untracked files
    # only below the current directory, so work from the top.
    toplevel = run_git(["rev-parse", "--show-toplevel"], cwd=repo_root)
    repo_root = Path(toplevel.removesuffix("\n"))
    changed_files = get_worktree_changed_python_files(base_rev, cwd=repo_root)
    if not changed_files:
        return []

    with (
        tempfile.TemporaryDirectory() as base_tmp,
        tempfile.TemporaryDirectory() as head_tmp,
    ):
        base_dir = Path(base_tmp)
        head_dir = Path(head_tmp)

        base_paths = materialize_files_at_revision(
            base_rev,
            list(changed_files),
            base_dir,
            cwd=repo_root,
            source_paths=changed_files,
        )
        head_paths = materialize_worktree_files(
            list(changed_files), head_dir, repo_root
        )

        return compare_trees(base_paths, base_dir, head_paths, head_dir)


def main(argv: list[str] | None = None) -> int:
    try:
        return run_check(argv)
    except RatchetError as error:
        print(f"::error::complexity ratchet could not run: {error}")
        return 1


def run_check(argv: list[str] | None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base",
        default=None,
        help="Base revision (default: merge-base of origin/main and --head)",
    )
    head_group = parser.add_mutually_exclusive_group()
    head_group.add_argument(
        "--head", default="HEAD", help="Head revision (default: HEAD)"
    )
    head_group.add_argument(
        "--worktree",
        action="store_true",
        help="Compare the base revision with the current working tree, including uncommitted files.",
    )
    args = parser.parse_args(argv)

    base_rev = args.base
    if base_rev is None:
        base_rev = get_merge_base("origin/main", args.head)

    if args.worktree:
        violations = check_worktree(base_rev)
    else:
        violations = check_revisions(base_rev, args.head)

    if violations:
        for violation in violations:
            print(violation.describe())
        print(
            "::error::complexity ratchet found regressions or unparsable files in touched code"
        )
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
