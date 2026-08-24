import unittest
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

from collision_radar.models import WorktreeSnapshot
from collision_radar.git import DirtySnapshots, dirty_snapshots
from collision_radar.python_analysis import analyze_python_change, python_reexports
from collision_radar.radar import findings, scan


class PythonAnalysisTests(unittest.TestCase):
    def test_signature_change_and_new_call_are_detected(self):
        symbols, changes, calls, _ = analyze_python_change(
            "auth",
            "def verify_token(token):\n    return token\n",
            "def verify_token(token, clock):\n    return token\n",
        )
        _, _, caller_calls, _ = analyze_python_change(
            "routes.admin",
            "",
            "def admin(token):\n    return verify_token(token)\n",
        )
        self.assertEqual({"auth:verify_token"}, symbols)
        self.assertEqual("token", changes[0].before_signature)
        self.assertEqual("token, clock", changes[0].after_signature)
        self.assertEqual([], calls)
        self.assertIsNone(caller_calls[0].target)

        auth = WorktreeSnapshot(__import__("pathlib").Path("auth"), "auth-refactor", "a", [], symbols, changes, [])
        admin = WorktreeSnapshot(__import__("pathlib").Path("admin"), "admin-route", "b", [], set(), [], caller_calls)
        report = findings_for_test(auth, admin)
        self.assertEqual("signature_caller_risk", report[0].kind)
        self.assertEqual("SERIALIZE", report[0].severity)

    def test_half_written_code_is_unknown_rather_than_deleted(self):
        """The file exists but cannot be parsed, so its functions are not gone."""
        symbols, changes, calls, imports = analyze_python_change(
            "auth",
            "def verify_token(token):\n    return token\n",
            "def verify_token(token, clo",
        )
        self.assertEqual((set(), [], [], []), (symbols, changes, calls, imports))

    def test_a_removed_file_is_still_reported_as_deleted(self):
        _, changes, _, _ = analyze_python_change("auth", "def verify_token(token):\n    return token\n", None)
        self.assertEqual("deleted", changes[0].kind)

    def test_optional_parameter_is_preserved_in_signature(self):
        _, changes, _, _ = analyze_python_change(
            "auth",
            "def verify_token(token):\n    return token\n",
            "def verify_token(token, clock=None):\n    return token\n",
        )
        self.assertEqual("token, clock?", changes[0].after_signature)
        self.assertTrue(changes[0].backward_compatible)

    def test_optional_parameter_change_warns_instead_of_serializing(self):
        _, changes, _, _ = analyze_python_change(
            "auth",
            "def verify_token(token):\n    return token\n",
            "def verify_token(token, clock=None):\n    return token\n",
        )
        _, _, caller_calls, _ = analyze_python_change(
            "routes.admin",
            "",
            "from auth import verify_token\n\ndef admin(token):\n    return verify_token(token)\n",
        )
        auth = WorktreeSnapshot(Path("auth"), "auth-refactor", "a", [], set(), changes, [])
        admin = WorktreeSnapshot(Path("admin"), "admin-route", "b", [], set(), [], caller_calls)
        risk = findings_for_test(auth, admin)[0]
        self.assertEqual("WARN", risk.severity)
        self.assertIn("optional", risk.plan[0])

    def test_required_parameter_change_remains_breaking(self):
        _, changes, _, _ = analyze_python_change(
            "auth",
            "def verify_token(token, clock=None):\n    return token\n",
            "def verify_token(token, clock):\n    return token\n",
        )
        self.assertFalse(changes[0].backward_compatible)

    def test_optional_positional_only_parameter_cannot_become_required(self):
        _, changes, _, _ = analyze_python_change(
            "auth",
            "def verify_token(token=None, /):\n    return token\n",
            "def verify_token(token, /):\n    return token\n",
        )
        self.assertFalse(changes[0].backward_compatible)

    def test_scans_dirty_sibling_worktrees(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            root = Path(temporary) / "repo"
            root.mkdir()
            git(root, "init", "-b", "main")
            git(root, "config", "user.email", "radar@example.test")
            git(root, "config", "user.name", "Radar Test")
            (root / "auth.py").write_text("def verify_token(token):\n    return token\n", encoding="utf-8")
            git(root, "add", "auth.py")
            git(root, "commit", "-m", "base")

            auth = Path(temporary) / "auth"
            admin = Path(temporary) / "admin"
            git(root, "worktree", "add", "-b", "auth-refactor", str(auth))
            git(root, "worktree", "add", "-b", "admin-route", str(admin))
            (auth / "auth.py").write_text("def verify_token(token, clock):\n    return token\n", encoding="utf-8")
            (admin / "admin.py").write_text("from auth import verify_token\n\ndef admin(token):\n    return verify_token(token)\n", encoding="utf-8")

            report = findings(root, scan(root))
            risk = next(item for item in report if item.kind == "signature_caller_risk")
            self.assertEqual("SERIALIZE", risk.severity)
            self.assertIn("auth-refactor", risk.message)
            self.assertIn("admin-route", risk.message)

    def test_resolves_python_barrel_reexport_in_dirty_worktrees(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            root = Path(temporary) / "repo"
            root.mkdir()
            git(root, "init", "-b", "main")
            git(root, "config", "user.email", "radar@example.test")
            git(root, "config", "user.name", "Radar Test")
            (root / "core.py").write_text("def verify_token(token):\n    return token\n", encoding="utf-8")
            (root / "auth.py").write_text("from core import verify_token\n", encoding="utf-8")
            git(root, "add", "core.py", "auth.py")
            git(root, "commit", "-m", "base")
            auth = Path(temporary) / "auth"
            admin = Path(temporary) / "admin"
            git(root, "worktree", "add", "-b", "auth-refactor", str(auth))
            git(root, "worktree", "add", "-b", "admin-route", str(admin))
            (auth / "core.py").write_text("def verify_token(token, clock):\n    return token\n", encoding="utf-8")
            (admin / "admin.py").write_text("from auth import verify_token\n\ndef admin(token):\n    return verify_token(token)\n", encoding="utf-8")

            risk = next(item for item in findings(root, scan(root)) if item.kind == "signature_caller_risk")
            self.assertEqual("SERIALIZE", risk.severity)

    def test_reads_only_the_modules_named_by_call_targets(self):
        files = {
            "core.py": "def verify_token(token):\n    return token\n",
            "auth.py": "from core import verify_token\n",
            **{f"unrelated_{index}.py": f"VALUE = {index}\n" for index in range(5)},
        }
        with temporary_repo(**files) as (root, left, right):
            (left / "core.py").write_text("def verify_token(token, clock):\n    return token\n", encoding="utf-8")
            (right / "admin.py").write_text("from auth import verify_token\n\ndef admin(token):\n    return verify_token(token)\n", encoding="utf-8")

            with mock.patch("collision_radar.radar.python_reexports", side_effect=python_reexports) as spy:
                report = findings(root, scan(root))

            # only the barrel and the module it points at, never the unrelated files
            self.assertEqual(["auth", "core"], sorted({call.args[0] for call in spy.call_args_list}))
            risk = next(item for item in report if item.kind == "signature_caller_risk")
            self.assertEqual("SERIALIZE", risk.severity)

    def test_distinguishes_same_named_import_from_another_module(self):
        _, auth_changes, _, _ = analyze_python_change(
            "auth",
            "def verify_token(token):\n    return token\n",
            "def verify_token(token, clock):\n    return token\n",
        )
        _, _, audit_calls, _ = analyze_python_change(
            "routes.admin",
            "",
            "from audit import verify_token\n\ndef admin(token):\n    return verify_token(token)\n",
        )
        auth = WorktreeSnapshot(Path("auth"), "auth-refactor", "a", [], set(), auth_changes, [])
        admin = WorktreeSnapshot(Path("admin"), "admin-route", "b", [], set(), [], audit_calls)
        self.assertEqual("audit.verify_token", audit_calls[0].target)
        self.assertEqual([], findings_for_test(auth, admin))

    def test_resolves_constructor_bound_python_method_call(self):
        _, changes, _, _ = analyze_python_change(
            "auth",
            "class Verifier:\n    def verify(self, token):\n        return token\n",
            "class Verifier:\n    def verify(self, token, clock):\n        return token\n",
        )
        _, _, calls, _ = analyze_python_change(
            "routes.admin",
            "",
            "from auth import Verifier\n\ndef admin(token):\n    verifier = Verifier()\n    return verifier.verify(token)\n",
        )
        method_call = next(call for call in calls if call.callee == "verify")
        self.assertEqual("auth.Verifier.verify", method_call.target)
        auth = WorktreeSnapshot(Path("auth"), "auth-refactor", "a", [], set(), changes, [])
        admin = WorktreeSnapshot(Path("admin"), "admin-route", "b", [], set(), [], calls)
        self.assertEqual("SERIALIZE", findings_for_test(auth, admin)[0].severity)

    def test_does_not_resolve_reassigned_python_receiver(self):
        _, _, calls, _ = analyze_python_change(
            "routes.admin",
            "",
            "from auth import Verifier\n\ndef build():\n    verifier = Verifier()\n    verifier = make_verifier()\n    return verifier.verify('token')\n",
        )
        method_call = next(call for call in calls if call.callee == "verify")
        self.assertIsNone(method_call.target)

    def test_detects_committed_signature_change_from_merge_base(self):
        with temporary_repo(**{"auth.py": "def verify_token(token):\n    return token\n"}) as (root, left, right):
            (left / "auth.py").write_text("def verify_token(token, clock):\n    return token\n", encoding="utf-8")
            git(left, "commit", "-am", "require a clock")
            (right / "admin.py").write_text("from auth import verify_token\n\ndef admin(token):\n    return verify_token(token)\n", encoding="utf-8")

            snapshots = scan(root)
            committed = next(item for item in snapshots if item.label == "left")
            self.assertEqual(["auth.py"], committed.changed_files)  # clean worktree, change only visible from the merge base
            risk = next(item for item in findings(root, snapshots) if item.kind == "signature_caller_risk")
            self.assertEqual("SERIALIZE", risk.severity)
            self.assertIn("left", risk.message)

    def test_detects_conflicting_committed_branch_tips(self):
        with temporary_repo() as (root, left, right):
            (left / "settings.py").write_text("TIMEOUT = 10\n", encoding="utf-8")
            git(left, "commit", "-am", "left timeout")
            (right / "settings.py").write_text("TIMEOUT = 60\n", encoding="utf-8")
            git(right, "commit", "-am", "right timeout")
            with dirty_snapshots(root) as merges:
                self.assertTrue(merges.conflicts(left, right))

    def test_detects_conflicting_dirty_worktrees_without_commits(self):
        with temporary_repo() as (root, left, right):
            (left / "settings.py").write_text("TIMEOUT = 10\n", encoding="utf-8")
            (right / "settings.py").write_text("TIMEOUT = 60\n", encoding="utf-8")
            with dirty_snapshots(root) as merges:
                self.assertTrue(merges.conflicts(left, right))

    def test_detects_conflicting_untracked_files(self):
        with temporary_repo() as (root, left, right):
            (left / "new_setting.py").write_text("TIMEOUT = 10\n", encoding="utf-8")
            (right / "new_setting.py").write_text("TIMEOUT = 60\n", encoding="utf-8")
            with dirty_snapshots(root) as merges:
                self.assertTrue(merges.conflicts(left, right))

    def test_snapshots_each_worktree_once_across_pairs(self):
        with temporary_repo() as (root, left, right):
            third = root.parent / "third"
            git(root, "worktree", "add", "-b", "third", str(third))
            for index, worktree in enumerate((root, left, right, third)):
                (worktree / "settings.py").write_text(f"TIMEOUT = {index}\n", encoding="utf-8")
            snapshot = DirtySnapshots._snapshot
            with mock.patch.object(DirtySnapshots, "_snapshot", autospec=True, side_effect=snapshot) as spy:
                report = findings(root)
            self.assertEqual(4, spy.call_count)  # 4 worktrees, not 6 pairs
            self.assertEqual(6, sum(1 for item in report if item.kind == "textual_conflict"))

    def test_concurrent_conflict_map_agrees_with_one_pair_at_a_time(self):
        """The parallel path must answer exactly what the serial path answers."""
        with temporary_repo() as (root, left, right):
            worktrees = [root, left, right]
            for index in range(3):  # enough worktrees that pairs outnumber them
                extra = root.parent / f"extra{index}"
                git(root, "worktree", "add", "-b", f"extra{index}", str(extra))
                worktrees.append(extra)
            for index, worktree in enumerate(worktrees):
                # even indexes collide on one line, odd ones edit a file of their own
                (worktree / "settings.py").write_text(f"TIMEOUT = {index % 2}\n", encoding="utf-8")
                (worktree / f"own_{index}.py").write_text(f"VALUE = {index}\n", encoding="utf-8")
            pairs = [(one, other) for position, one in enumerate(worktrees) for other in worktrees[position + 1:]]

            with dirty_snapshots(root) as parallel:
                concurrent = parallel.conflict_map(pairs)
            with dirty_snapshots(root) as sequential:
                one_at_a_time = {pair: sequential.conflicts(*pair) for pair in pairs}

        self.assertEqual(15, len(pairs))
        self.assertEqual(one_at_a_time, concurrent)
        self.assertIn(True, concurrent.values())  # the comparison is doing real work


class BrokenImportTests(unittest.TestCase):
    """One worktree removes a target another newly imports; no merge order repairs it."""

    BASE = {"auth.py": "def verify_token(token):\n    return token\n\ndef audit(event):\n    return event\n"}

    def test_deleted_module_breaks_a_new_import(self):
        with temporary_repo(**self.BASE) as (root, left, right):
            (left / "auth.py").unlink()
            (right / "admin.py").write_text("from auth import verify_token\n\nHANDLER = verify_token\n", encoding="utf-8")

            risk = next(item for item in findings(root, scan(root)) if item.kind == "broken_import")
        self.assertEqual("BREAK", risk.severity)
        self.assertEqual(("left", "right"), (risk.left, risk.right))
        self.assertIn("removed auth", risk.evidence[0])
        self.assertIn("admin:1 imports verify_token", risk.evidence[1])

    def test_deleted_symbol_breaks_a_new_import_of_a_surviving_module(self):
        with temporary_repo(**self.BASE) as (root, left, right):
            (left / "auth.py").write_text("def audit(event):\n    return event\n", encoding="utf-8")
            (right / "admin.py").write_text("from auth import verify_token\n\nHANDLER = verify_token\n", encoding="utf-8")

            risk = next(item for item in findings(root, scan(root)) if item.kind == "broken_import")
        self.assertIn("removed auth.verify_token", risk.evidence[0])

    def test_an_imported_and_called_target_is_left_to_the_signature_rule(self):
        with temporary_repo(**self.BASE) as (root, left, right):
            (left / "auth.py").unlink()
            (right / "admin.py").write_text(
                "from auth import verify_token\n\ndef admin(token):\n    return verify_token(token)\n", encoding="utf-8"
            )

            report = findings(root, scan(root))
        self.assertEqual([], [item for item in report if item.kind == "broken_import"])
        self.assertTrue(any(item.kind == "signature_caller_risk" for item in report))

    def test_renamed_module_is_reported_with_its_new_location(self):
        with temporary_repo(**self.BASE) as (root, left, right):
            (left / "pkg").mkdir()
            git(left, "mv", "auth.py", "pkg/tokens.py")
            (right / "admin.py").write_text("from auth import verify_token\n\nHANDLER = verify_token\n", encoding="utf-8")

            risk = next(item for item in findings(root, scan(root)) if item.kind == "broken_import")
        self.assertIn("moved auth to pkg.tokens", risk.message)
        self.assertEqual("left: renamed auth to pkg.tokens", risk.evidence[0])
        self.assertIn("Point right's import at pkg.tokens", risk.plan[1])

    def test_a_surviving_import_is_not_reported(self):
        with temporary_repo(**self.BASE) as (root, left, right):
            (left / "auth.py").write_text("def verify_token(token, clock):\n    return token\n", encoding="utf-8")
            (right / "admin.py").write_text("from auth import verify_token\n\nHANDLER = verify_token\n", encoding="utf-8")

            report = findings(root, scan(root))
        self.assertEqual([], [item for item in report if item.kind == "broken_import"])


def findings_for_test(left, right):
    from collision_radar.radar import _signature_risks

    return _signature_risks(left, right)


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True)


class temporary_repo:
    """A committed base plus `left` and `right` worktrees branched from it."""

    def __init__(self, **files: str):
        self.files = files or {"settings.py": "TIMEOUT = 30\n"}

    def __enter__(self):
        self.temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self.temporary.name) / "repo"
        root.mkdir()
        git(root, "init", "-b", "main")
        git(root, "config", "user.email", "radar@example.test")
        git(root, "config", "user.name", "Radar Test")
        for name, content in self.files.items():
            (root / name).write_text(content, encoding="utf-8")
        git(root, "add", "-A")
        git(root, "commit", "-m", "base")
        left = Path(self.temporary.name) / "left"
        right = Path(self.temporary.name) / "right"
        git(root, "worktree", "add", "-b", "left", str(left))
        git(root, "worktree", "add", "-b", "right", str(right))
        return root, left, right

    def __exit__(self, *_):
        self.temporary.cleanup()


if __name__ == "__main__":
    unittest.main()
