from __future__ import annotations

import itertools
import subprocess
import threading
import os
import tempfile
from collections.abc import Iterable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

# Merge simulations are subprocess-bound rather than CPU-bound, so more threads than
# cores helps; the cap keeps a wide scan from starting dozens of Git processes at once.
_MERGE_WORKERS = min(16, 4 * (os.cpu_count() or 2))


class GitError(RuntimeError):
    pass


def run_git(repo: Path, *args: str, check: bool = True, env: dict[str, str] | None = None, input: str | None = None) -> subprocess.CompletedProcess[str]:
    try:
        result = _run(repo, args, env, input)
    except FileNotFoundError as missing:
        raise GitError("git was not found on PATH; Collision Radar reads repositories through it") from missing
    except OSError as failure:
        raise GitError(f"git could not be started: {failure}") from failure
    if check and result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise GitError(f"git {' '.join(args)} failed: {detail}")
    return result


def _run(repo: Path, args: Sequence[str], env: dict[str, str] | None, input: str | None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        # Git speaks UTF-8 regardless of the console locale. Decoding with the
        # platform default instead would mangle non-ASCII paths and file contents
        # on Windows, so the same repository would report different findings there.
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        check=False,
        env={**os.environ, **env} if env else None,
        input=input,
    )


def repository_root(path: Path) -> Path:
    return Path(run_git(path, "rev-parse", "--show-toplevel").stdout.strip()).resolve()


def worktrees(repo: Path) -> list[dict[str, str]]:
    """Every worktree that can actually be inspected.

    A bare repository has no working tree to read. A `prunable` record is one Git
    itself reports as stale — most often a directory somebody deleted without
    running `git worktree prune` — and every command against it fails, so listing
    one would abort a scan over a worktree that no longer exists. The directory is
    checked too, since a record can go stale between the listing and the read.
    """
    output = run_git(repo, "worktree", "list", "--porcelain", "-z").stdout
    records: list[dict[str, str]] = []
    for block in output.split("\0\0"):
        record: dict[str, str] = {}
        for line in block.split("\0"):
            if not line:
                continue
            key, _, value = line.partition(" ")
            record[key] = value
        path = record.get("worktree")
        if path and "bare" not in record and "prunable" not in record and Path(path).is_dir():
            records.append(record)
    return records


def changed_paths(worktree: Path, base: str | None = None) -> list[str]:
    """Paths this worktree changed, against `base` when given and its own `HEAD` otherwise."""
    return worktree_diff(worktree, base)[0]


def worktree_diff(worktree: Path, base: str | None = None) -> tuple[list[str], dict[str, str], list[str]]:
    """Changed paths, old -> new for every rename Git detected, and the uncommitted paths.

    The first two come from one `diff --name-status -M`, since a scan needs them together
    and a Git invocation costs far more than parsing its output. A base diff covers
    committed work as well, so untracked files are added from status; without a base the
    status entries already describe the whole change.

    The third is every path `git status` reports, which is exactly this worktree's
    uncommitted work. It is returned from the status call the diff already makes, so
    knowing which worktrees are dirty costs a scan no extra Git invocations.

    Rename detection needs both sides tracked, so a move whose new file is still
    untracked appears as a plain deletion rather than a rename.
    """
    entries = _status_entries(worktree)
    dirty = sorted({path for _, path in entries})
    paths = {path for status, path in entries if base is None or status == "??"}
    renames: dict[str, str] = {}
    if base:
        fields = [field for field in run_git(worktree, "diff", "--name-status", "-M", "-z", base).stdout.split("\0") if field]
        index = 0
        while index < len(fields):
            # A rename or copy record is status, old, new; every other status is status, path.
            if fields[index][0] in "RC" and index + 2 < len(fields):
                old, new = (field.replace("\\", "/") for field in fields[index + 1:index + 3])
                renames[old] = new
                paths.add(new)
                index += 3
            else:
                if index + 1 < len(fields):
                    paths.add(fields[index + 1].replace("\\", "/"))
                index += 2
    return sorted(paths), renames, dirty


def _status_entries(worktree: Path) -> list[tuple[str, str]]:
    output = run_git(worktree, "status", "--porcelain=v1", "--untracked-files=all", "-z").stdout
    entries: list[tuple[str, str]] = []
    fields = iter(output.split("\0"))
    for field in fields:
        if not field:
            continue
        status, path = field[:2], field[3:]
        if status[0] in "RC" or status[1] in "RC":
            next(fields, None)  # old path in porcelain v1 -z rename/copy records
        entries.append((status, path.replace("\\", "/")))
    return entries


def read_source(path: Path) -> str | None:
    """Decode a source file, or None when it holds bytes this scan cannot read.

    A byte-order mark is accepted and stripped, because editors on Windows write
    them and a leading mark otherwise makes an ordinary file unparsable. Anything
    that is not UTF-8 text — a legacy encoding, or a binary file wearing a source
    extension — makes that one file unknown rather than failing the whole scan.
    """
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError, ValueError):
        return None


def head(worktree: Path) -> str | None:
    result = run_git(worktree, "rev-parse", "HEAD", check=False)
    return result.stdout.strip() if result.returncode == 0 else None


def show_file(worktree: Path, revision: str, path: str) -> str | None:
    """A file's contents at a revision, decoded the same way the working copy is.

    The byte-order mark is stripped here too: `read_source` drops it from the working
    copy, and leaving it on this side would make every committed version of a marked
    file unparsable, so the file would look brand new on every scan.
    """
    result = run_git(worktree, "show", f"{revision}:{path}", check=False)
    return result.stdout.removeprefix("﻿") if result.returncode == 0 else None


def resolve_commit(repo: Path, revision: str) -> str:
    """The commit a caller-supplied revision names, or a GitError naming what failed."""
    result = run_git(repo, "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}", check=False)
    commit = result.stdout.strip()
    if not commit:
        raise GitError(f"base revision {revision!r} does not name a commit in this repository")
    return commit


def merge_base(repo: Path, commits: Sequence[str]) -> str | None:
    """Common ancestor of every worktree HEAD, or None when the histories share none."""
    unique = list(dict.fromkeys(commits))
    if len(unique) < 2:
        return unique[0] if unique else None
    result = run_git(repo, "merge-base", "--octopus", *unique, check=False)
    return result.stdout.strip() or None


@contextmanager
def dirty_snapshots(repo: Path) -> Iterator["DirtySnapshots"]:
    """Open temporary Git storage shared by every comparison in one scan.

    Cleanup errors are ignored because by the time they can happen the report is
    already complete: Windows may still hold a handle from a Git process that has
    just exited, and losing a finished scan to a stale handle would be a worse
    outcome than leaving a directory the operating system will reclaim anyway.
    """
    with tempfile.TemporaryDirectory(prefix="collision-radar-", ignore_cleanup_errors=True) as temporary:
        yield DirtySnapshots(repo, Path(temporary))


class DirtySnapshots:
    """Snapshot each worktree once, then merge pairs from that shared storage.

    A snapshot commit is built only for a dirty worktree; a clean one merges at
    its own HEAD. Commits are cached per worktree so a scan of N worktrees does
    N snapshots instead of one per pair.
    """

    def __init__(self, repo: Path, temporary_root: Path) -> None:
        objects = temporary_root / "objects"
        objects.mkdir()
        self._repo = repo
        self._root = temporary_root
        self._env = _temporary_git_env(repo, objects, temporary_root / "radar.index")
        self._commits: dict[Path, str | None] = {}
        # The cache is read and written from merge threads, and every snapshot needs
        # an index of its own; both are guarded here rather than left to the order
        # callers happen to use.
        self._guard = threading.Lock()
        self._indexes = itertools.count()

    def conflict_map(self, pairs: Sequence[tuple[Path, Path]]) -> dict[tuple[Path, Path], bool | None]:
        """Answer every pair at once, running both phases concurrently.

        Snapshotting and merging are both subprocess-bound and share no mutable
        state — each snapshot writes its own index file, and `merge-tree
        --write-tree` only reads commits and writes loose objects, which Git
        already makes safe to do concurrently. Merges are the half that grows with
        the square of the worktree count, so they dominate a wide scan.
        """
        self.prime(dict.fromkeys(path for pair in pairs for path in pair))
        if not pairs:
            return {}
        with ThreadPoolExecutor(max_workers=min(len(pairs), _MERGE_WORKERS)) as pool:
            return dict(zip(pairs, pool.map(lambda pair: self.conflicts(*pair), pairs)))

    def prime(self, worktrees: Iterable[Path]) -> None:
        """Snapshot each worktree not already cached, in parallel and exactly once."""
        with self._guard:
            pending = [worktree for worktree in dict.fromkeys(worktrees) if worktree not in self._commits]
        if not pending:
            return
        with ThreadPoolExecutor(max_workers=min(len(pending), _MERGE_WORKERS)) as pool:
            taken = list(pool.map(self._snapshot, pending))
        with self._guard:
            self._commits.update(zip(pending, taken))

    def conflicts(self, left: Path, right: Path) -> bool | None:
        """Return None when either worktree has no commit to compare."""
        left_commit, right_commit = self.commit(left), self.commit(right)
        if not left_commit or not right_commit:
            return None
        if left_commit == right_commit:
            return False
        result = run_git(self._repo, "merge-tree", "--write-tree", left_commit, right_commit, check=False, env=self._env)
        return result.returncode == 1 if result.returncode in (0, 1) else None

    def commit(self, worktree: Path) -> str | None:
        with self._guard:
            if worktree in self._commits:
                return self._commits[worktree]
        taken = self._snapshot(worktree)
        with self._guard:
            return self._commits.setdefault(worktree, taken)

    def _snapshot(self, worktree: Path) -> str | None:
        """Commit this worktree's working tree into the scan's temporary storage.

        Each call takes an index file of its own, because building a tree is the one
        part of a scan that writes Git state and a shared index would serialize — or
        worse, interleave — concurrent snapshots.

        A worktree Git refuses to snapshot yields no commit rather than an exception:
        `conflicts` already reports an unanswerable pair as unknown, so one locked or
        vanished worktree costs its own answers instead of the entire report.
        """
        try:
            current_head = head(worktree)
            if not current_head or not changed_paths(worktree):
                return current_head
            env = {**self._env, "GIT_INDEX_FILE": str(self._root / f"index-{next(self._indexes)}")}
            return self._build(worktree, current_head, env)
        except GitError:
            return None

    def _build(self, worktree: Path, current_head: str, env: dict[str, str]) -> str:
        run_git(worktree, "read-tree", current_head, env=env)
        run_git(worktree, "add", "-A", env=env)
        tree = run_git(worktree, "write-tree", env=env).stdout.strip()
        return run_git(
            worktree,
            "commit-tree",
            tree,
            "-p",
            current_head,
            "-m",
            "collision-radar temporary snapshot",
            env=env,
        ).stdout.strip()


def _temporary_git_env(worktree: Path, objects: Path, index: Path) -> dict[str, str]:
    common = Path(run_git(worktree, "rev-parse", "--git-common-dir").stdout.strip())
    common = common if common.is_absolute() else (worktree / common).resolve()
    return {
        "GIT_OBJECT_DIRECTORY": str(objects),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(common / "objects"),
        "GIT_INDEX_FILE": str(index),
        "GIT_AUTHOR_NAME": "Collision Radar",
        "GIT_AUTHOR_EMAIL": "radar@local.invalid",
        "GIT_COMMITTER_NAME": "Collision Radar",
        "GIT_COMMITTER_EMAIL": "radar@local.invalid",
    }
