"""A scan meets repositories in states nobody arranged for it.

Worktrees get deleted without pruning, detached, or locked by another process
mid-scan. None of that may abort a report: the detector already has an "unknown"
answer for a pair it cannot compare, and these tests hold it to using that instead
of raising.
"""

import subprocess
import tempfile
import unittest
from itertools import combinations
from pathlib import Path
from unittest import mock

from collision_radar.git import DirtySnapshots, GitError, dirty_snapshots, worktrees
from collision_radar.radar import findings, scan

AUTH = "def verify_token(token):\n    return token\n"
CHANGED = "def verify_token(token, clock):\n    return token\n"
CALLER = "from auth import verify_token\n\ndef admin(t):\n    return verify_token(t)\n"


class StaleWorktreeTests(unittest.TestCase):
    def test_a_deleted_worktree_directory_does_not_abort_the_scan(self):
        """`rm -rf` on a worktree is common; `git worktree prune` afterwards is not."""
        with repository() as root:
            git(root, "worktree", "add", "-b", "gone", str(root.parent / "gone"))
            remove(root.parent / "gone")

            listed = [Path(record["worktree"]).name for record in worktrees(root)]
            report = findings(root, scan(root))

        self.assertNotIn("gone", listed)
        self.assertEqual(["left", "repo", "right"], sorted(listed))
        self.assertTrue(any(item.kind == "signature_caller_risk" for item in report))

    def test_a_detached_worktree_is_scanned_and_labelled_by_directory(self):
        with repository() as root:
            git(root, "worktree", "add", "--detach", str(root.parent / "detached"), "HEAD")

            labels = sorted(item.label for item in scan(root))
        self.assertIn("detached", labels)

    def test_a_bare_repository_contributes_no_worktree(self):
        with repository() as root:
            bare = root.parent / "mirror.git"
            git(root, "clone", "--bare", str(root), str(bare))
            self.assertEqual([], [record for record in worktrees(bare) if "bare" in record])


class SnapshotFailureTests(unittest.TestCase):
    def test_one_unsnapshotable_worktree_costs_only_its_own_answers(self):
        """A pair Radar cannot compare is unknown, not fatal."""
        with repository() as root:
            paths = [Path(record["worktree"]) for record in worktrees(root)]
            doomed = next(path for path in paths if path.name == "left")
            pairs = list(combinations(paths, 2))
            real = DirtySnapshots._build

            def refuse(self, worktree, current_head, env):
                if worktree == doomed:
                    raise GitError("git write-tree failed: simulated lock")
                return real(self, worktree, current_head, env)

            with mock.patch.object(DirtySnapshots, "_build", autospec=True, side_effect=refuse):
                with dirty_snapshots(root) as merges:
                    answers = merges.conflict_map(pairs)

        self.assertEqual(len(pairs), len(answers))
        # every pair naming the broken worktree is unknown, and the rest still answer
        self.assertTrue(all(answers[pair] is None for pair in pairs if doomed in pair))
        self.assertTrue(all(answers[pair] is not None for pair in pairs if doomed not in pair))

    def test_every_snapshot_takes_an_index_of_its_own(self):
        """Concurrent snapshots sharing one index would interleave into wrong trees."""
        with repository() as root:
            paths = [Path(record["worktree"]) for record in worktrees(root)]
            seen = []
            real = DirtySnapshots._build

            def record(self, worktree, current_head, env):
                seen.append(env["GIT_INDEX_FILE"])
                return real(self, worktree, current_head, env)

            with mock.patch.object(DirtySnapshots, "_build", autospec=True, side_effect=record):
                with dirty_snapshots(root) as merges:
                    merges.conflict_map(list(combinations(paths, 2)))

        self.assertTrue(seen, "no worktree was dirty enough to snapshot")
        self.assertEqual(len(seen), len(set(seen)))

    def test_the_lazy_path_snapshots_each_worktree_exactly_once(self):
        """`commit` may be reached from merge threads; it must not snapshot twice."""
        with repository() as root:
            paths = [Path(record["worktree"]) for record in worktrees(root)]
            with dirty_snapshots(root) as merges:
                taken = mock.patch.object(DirtySnapshots, "_snapshot", autospec=True, side_effect=DirtySnapshots._snapshot)
                with taken as spy:
                    first = [merges.commit(path) for path in paths]
                    again = [merges.commit(path) for path in paths]

        self.assertEqual(first, again)
        self.assertEqual(len(paths), spy.call_count)


class RepeatedScanTests(unittest.TestCase):
    def test_the_concurrent_report_is_stable_across_repeated_scans(self):
        """Same repository, same answer, every time — no ordering or race noise."""
        with repository(extra=4) as root:
            snapshots = scan(root)
            reports = [
                sorted((item.kind, item.severity, item.left, item.right) for item in findings(root, snapshots))
                for _ in range(8)
            ]

        self.assertTrue(reports[0], "the fixture produced no findings to compare")
        for repeated in reports[1:]:
            self.assertEqual(reports[0], repeated)


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True)


def remove(path: Path) -> None:
    for child in path.rglob("*"):
        if child.is_file():
            child.chmod(0o600)
    subprocess.run(["rm", "-rf", str(path)], check=False, capture_output=True)
    if path.exists():  # no POSIX rm available
        import shutil

        shutil.rmtree(path, ignore_errors=True)


class repository:
    """A base commit plus `left` (changes a signature) and `right` (adds a caller)."""

    def __init__(self, extra: int = 0):
        self.extra = extra

    def __enter__(self) -> Path:
        self.temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self.temporary.name) / "repo"
        root.mkdir()
        git(root, "init", "-b", "main")
        git(root, "config", "user.email", "radar@example.test")
        git(root, "config", "user.name", "Radar Test")
        (root / "auth.py").write_text(AUTH, encoding="utf-8")
        git(root, "add", "-A")
        git(root, "commit", "-m", "base")
        left = root.parent / "left"
        right = root.parent / "right"
        git(root, "worktree", "add", "-b", "left", str(left))
        git(root, "worktree", "add", "-b", "right", str(right))
        (left / "auth.py").write_text(CHANGED, encoding="utf-8")
        (right / "admin.py").write_text(CALLER, encoding="utf-8")
        for index in range(self.extra):
            extra = root.parent / f"extra{index}"
            git(root, "worktree", "add", "-b", f"extra{index}", str(extra))
            (extra / "auth.py").write_text(AUTH.replace("token", f"token{index}"), encoding="utf-8")
        return root

    def __exit__(self, *_) -> None:
        self.temporary.cleanup()


if __name__ == "__main__":
    unittest.main()
