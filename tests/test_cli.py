import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from collision_radar.cli import main
from test_python_analysis import temporary_repo


class CliTests(unittest.TestCase):
    def test_watch_renders_a_bounded_number_of_reports(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            repository = Path(temporary) / "repo"
            repository.mkdir()
            git(repository, "init")
            output = io.StringIO()
            status = main(["watch", "--repo", str(repository), "--iterations", "2", "--interval", "0.01"], output, lambda _: None)
        self.assertEqual(0, status)
        self.assertEqual(2, output.getvalue().count("Collision Radar watch"))
        self.assertEqual(2, output.getvalue().count("SAFE -"))


class CheckGateTests(unittest.TestCase):
    """`check` is the pre-merge gate; `status` stays a report that only fails on Git errors."""

    def test_serialize_risk_fails_check_but_not_status(self):
        with serialize_repo() as root:
            self.assertEqual(2, run(["check", "--repo", str(root)]))
            self.assertEqual(0, run(["status", "--repo", str(root)]))

    def test_threshold_selects_which_severities_gate(self):
        with serialize_repo() as root:
            self.assertEqual(2, run(["check", "--repo", str(root), "--fail-on", "warn"]))
            self.assertEqual(0, run(["check", "--repo", str(root), "--fail-on", "conflict"]))

    def test_clean_repository_passes_and_says_so(self):
        with temporary_repo() as (root, _, _unused):
            output = io.StringIO()
            self.assertEqual(0, main(["check", "--repo", str(root)], output))
        self.assertIn("CHECK PASSED - no finding at or above SERIALIZE.", output.getvalue())

    def test_failed_check_names_the_threshold_it_applied(self):
        with serialize_repo() as root:
            output = io.StringIO()
            main(["check", "--repo", str(root)], output)
        self.assertIn("CHECK FAILED - 1 finding(s) at or above SERIALIZE.", output.getvalue())

    def test_fail_on_is_rejected_outside_check(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main(["status", "--repo", ".", "--fail-on", "warn"], io.StringIO())


class BaseRevisionTests(unittest.TestCase):
    """`--base` measures every worktree against one revision instead of the shared ancestor."""

    def test_an_explicit_base_replaces_the_merge_base(self):
        with temporary_repo(**{"auth.py": "A = 1\n"}) as (root, left, _right):
            (left / "notes.py").write_text("B = 2\n", encoding="utf-8")
            git(left, "add", "-A")
            git(left, "commit", "-m", "add notes")
            midpoint = git(left, "rev-parse", "HEAD").stdout.strip()
            (left / "auth.py").write_text("A = 2\n", encoding="utf-8")
            git(left, "commit", "-am", "change auth")

            # The shared ancestor is the base commit, so both of left's commits are in view.
            self.assertEqual(["auth.py", "notes.py"], changed_files(root, "left"))
            # Measured from the midpoint, only the work done after it is.
            self.assertEqual(["auth.py"], changed_files(root, "left", base=midpoint))

    def test_a_worktree_behind_the_base_is_not_treated_as_reverting_it(self):
        with serialize_repo() as root:
            git(root, "commit", "--allow-empty", "-m", "trunk moved on")
            (root / "auth.py").write_text("def verify_token(token, clock):\n    return token\n", encoding="utf-8")
            git(root, "commit", "-am", "trunk took the same signature change")

            # right branched before that trunk commit; it did not revert the signature,
            # so measuring against main must not attribute the old shape to it.
            self.assertEqual(["admin.py"], changed_files(root, "right", base="main"))

    def test_an_unknown_base_is_reported_as_a_usage_error(self):
        with serialize_repo() as root, contextlib.redirect_stderr(io.StringIO()) as stderr:
            with self.assertRaises(SystemExit):
                main(["status", "--repo", str(root), "--base", "no-such-revision"], io.StringIO())
        self.assertIn("does not name a commit", stderr.getvalue())


class serialize_repo:
    """A repository whose only finding is one SERIALIZE signature-to-caller risk."""

    def __enter__(self):
        self.repo = temporary_repo(**{"auth.py": "def verify_token(token):\n    return token\n"})
        root, left, right = self.repo.__enter__()
        (left / "auth.py").write_text("def verify_token(token, clock):\n    return token\n", encoding="utf-8")
        (right / "admin.py").write_text(
            "from auth import verify_token\n\ndef admin(token):\n    return verify_token(token)\n", encoding="utf-8"
        )
        return root

    def __exit__(self, *_):
        self.repo.__exit__()


def run(argv):
    return main(argv, io.StringIO())


def changed_files(root, label, base=None):
    """The files one worktree is reported to have changed, via the JSON report."""
    output = io.StringIO()
    main(["status", "--repo", str(root), "--json", *(["--base", base] if base else [])], output)
    worktree = next(item for item in json.loads(output.getvalue())["worktrees"] if item["branch"] == label)
    return worktree["changed_files"]


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True)
