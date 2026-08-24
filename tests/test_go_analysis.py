import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from collision_radar.go_analysis import analyze_go_changes, go_module_path
from collision_radar.radar import findings, scan

GO = shutil.which("go")


@unittest.skipUnless(GO, "no Go toolchain on PATH")
class GoAnalysisTests(unittest.TestCase):
    def test_signature_change_and_package_qualified_call_are_detected(self):
        symbols, changes, calls, imports = analyze_go_changes(
            [
                {
                    "file": "auth/tokens.go",
                    "module": "auth",
                    "before": "package auth\n\nfunc VerifyToken(token string) string { return token }\n",
                    "after": "package auth\n\nfunc VerifyToken(token string, clock int) string { return token }\n",
                },
                {
                    "file": "admin/admin.go",
                    "module": "admin",
                    "before": "",
                    "after": 'package admin\n\nimport "example.com/app/auth"\n\nfunc Admin(t string) string { return auth.VerifyToken(t) }\n',
                },
            ],
            "example.com/app",
        )
        self.assertEqual({"auth:VerifyToken", "admin:Admin"}, symbols)
        self.assertEqual(("token", "token, clock"), (changes[0].before_signature, changes[0].after_signature))
        # the import path is stripped of the go.mod module prefix to reach a repository path
        self.assertEqual("auth.VerifyToken", calls[0].target)
        self.assertEqual(("auth", "auth"), (imports[0].symbol, imports[0].target))

    def test_a_trailing_variadic_is_the_one_compatible_expansion(self):
        _, changes, _, _ = analyze_go_changes([{
            "file": "log/log.go",
            "module": "log",
            "before": "package log\n\nfunc Log(msg string) {}\n",
            "after": "package log\n\nfunc Log(msg string, extra ...string) {}\n",
        }])
        self.assertTrue(changes[0].backward_compatible)

    def test_a_required_parameter_is_not_compatible(self):
        _, changes, _, _ = analyze_go_changes([{
            "file": "log/log.go",
            "module": "log",
            "before": "package log\n\nfunc Log(msg string) {}\n",
            "after": "package log\n\nfunc Log(msg string, level int) {}\n",
        }])
        self.assertFalse(changes[0].backward_compatible)

    def test_methods_are_qualified_by_their_receiver(self):
        _, changes, _, _ = analyze_go_changes([{
            "file": "auth/verifier.go",
            "module": "auth",
            "before": "package auth\n\ntype Verifier struct{}\n\nfunc (v *Verifier) Verify(token string) string { return token }\n",
            "after": "package auth\n\ntype Verifier struct{}\n\nfunc (v *Verifier) Verify(token string, clock int) string { return token }\n",
        }])
        self.assertEqual("Verifier.Verify", changes[0].qualname)

    def test_resolves_method_calls_on_a_directly_typed_value(self):
        """Every shape that writes the type out resolves; anything else must not."""
        shapes = {
            "v := auth.Verifier{}; return v.Verify(t)": "auth.Verifier.Verify",
            "v := &auth.Verifier{}; return v.Verify(t)": "auth.Verifier.Verify",
            "var v auth.Verifier; return v.Verify(t)": "auth.Verifier.Verify",
            "var v = auth.Verifier{}; return v.Verify(t)": "auth.Verifier.Verify",
            # a factory hides the type, and reassignment invalidates what was known
            "v := auth.NewVerifier(); return v.Verify(t)": None,
            "v := auth.Verifier{}; v = makeVerifier(); return v.Verify(t)": None,
        }
        for body, expected in shapes.items():
            with self.subTest(body):
                _, _, calls, _ = analyze_go_changes([{
                    "file": "admin/admin.go",
                    "module": "admin",
                    "before": "",
                    "after": f'package admin\n\nimport "example.com/app/auth"\n\nfunc Admin(t string) string {{ {body} }}\n',
                }], "example.com/app")
                verify = next(call for call in calls if call.callee == "Verify")
                self.assertEqual(expected, verify.target)

    def test_a_binding_does_not_leak_into_the_next_function(self):
        _, _, calls, _ = analyze_go_changes([{
            "file": "admin/admin.go",
            "module": "admin",
            "before": "",
            "after": (
                'package admin\n\nimport "example.com/app/auth"\n\n'
                "func A(t string) string { v := auth.Verifier{}; return v.Verify(t) }\n"
                "func B(t string) string { return v.Verify(t) }\n"
            ),
        }], "example.com/app")
        self.assertEqual(["auth.Verifier.Verify", None], [call.target for call in calls if call.callee == "Verify"])

    def test_a_bound_value_shadows_a_package_of_the_same_name(self):
        _, _, calls, _ = analyze_go_changes([{
            "file": "admin/admin.go",
            "module": "admin",
            "before": "",
            "after": (
                'package admin\n\nimport "example.com/app/auth"\n\n'
                "func A(t string) string { auth := auth.Verifier{}; return auth.Verify(t) }\n"
            ),
        }], "example.com/app")
        verify = next(call for call in calls if call.callee == "Verify")
        self.assertEqual("auth.Verifier.Verify", verify.target)

    def test_unparsable_go_yields_no_signal(self):
        symbols, changes, calls, imports = analyze_go_changes([{
            "file": "auth/tokens.go",
            "module": "auth",
            "before": "package auth\n\nfunc VerifyToken(token string) string { return token }\n",
            "after": "package auth\n\nfunc VerifyToken(token string {{{\n",
        }])
        self.assertEqual((set(), [], [], []), (symbols, changes, calls, imports))

    def test_reads_the_module_path_from_go_mod(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            worktree = Path(temporary)
            self.assertEqual("", go_module_path(worktree))
            (worktree / "go.mod").write_text("module example.com/app\n\ngo 1.26\n", encoding="utf-8")
            self.assertEqual("example.com/app", go_module_path(worktree))

    def test_scans_dirty_go_worktrees(self):
        with go_repository() as (root, left, right):
            (left / "auth" / "tokens.go").write_text(
                "package auth\n\nfunc VerifyToken(token string, clock int) string { return token }\n", encoding="utf-8"
            )
            (right / "admin").mkdir()
            (right / "admin" / "admin.go").write_text(
                'package admin\n\nimport "example.com/app/auth"\n\nfunc Admin(t string) string { return auth.VerifyToken(t) }\n',
                encoding="utf-8",
            )

            risk = next(item for item in findings(root, scan(root)) if item.kind == "signature_caller_risk")
        self.assertEqual("SERIALIZE", risk.severity)

    def test_a_method_signature_change_reaches_a_bound_caller(self):
        with go_repository(**{"auth/verifier.go": VERIFIER}) as (root, left, right):
            (left / "auth" / "verifier.go").write_text(
                VERIFIER.replace("Verify(token string)", "Verify(token string, clock int)"), encoding="utf-8"
            )
            (right / "admin").mkdir()
            (right / "admin" / "admin.go").write_text(
                'package admin\n\nimport "example.com/app/auth"\n\n'
                "func Admin(t string) string { v := auth.Verifier{}; return v.Verify(t) }\n",
                encoding="utf-8",
            )

            risk = next(item for item in findings(root, scan(root)) if item.kind == "signature_caller_risk")
        self.assertEqual("SERIALIZE", risk.severity)
        self.assertIn("auth.Verifier.Verify", risk.evidence[0])

    def test_a_package_outlives_the_loss_of_one_of_its_files(self):
        """A Go module is a directory, so losing one file is not losing the package."""
        with go_repository(**{"auth/audit.go": AUDIT}) as (root, left, right):
            (left / "auth" / "tokens.go").unlink()  # audit.go keeps the package alive
            (right / "admin").mkdir()
            (right / "admin" / "admin.go").write_text(
                'package admin\n\nimport "example.com/app/auth"\n\nvar Handler = auth.Audit\n', encoding="utf-8"
            )

            report = findings(root, scan(root))
        self.assertEqual([], [item for item in report if item.kind == "broken_import"])

    def test_moving_one_file_out_of_a_package_is_not_a_package_move(self):
        with go_repository(**{"auth/audit.go": AUDIT}) as (root, left, right):
            (left / "pkg").mkdir()
            git(left, "mv", "auth/tokens.go", "pkg/tokens.go")  # audit.go stays behind
            (right / "admin").mkdir()
            (right / "admin" / "admin.go").write_text(
                'package admin\n\nimport "example.com/app/auth"\n\nvar Handler = auth.Audit\n', encoding="utf-8"
            )

            report = findings(root, scan(root))
        self.assertEqual([], [item for item in report if item.kind == "broken_import"])

    def test_a_deleted_root_level_file_names_no_module(self):
        """A file at the repository root has no directory, so it names no Go package."""
        with go_repository(**{"main.go": "package main\n\nfunc main() {}\n"}) as (root, left, _right):
            (left / "main.go").unlink()

            removed = next(item.removed_targets for item in scan(root) if item.label == "left")
        self.assertNotIn("", removed)

    def test_a_moved_go_package_breaks_a_new_import(self):
        with go_repository() as (root, left, right):
            (left / "pkg").mkdir()
            git(left, "mv", "auth/tokens.go", "pkg/tokens.go")
            (right / "admin").mkdir()
            (right / "admin" / "admin.go").write_text(
                'package admin\n\nimport "example.com/app/auth"\n\nvar Handler = auth.VerifyToken\n', encoding="utf-8"
            )

            risk = next(item for item in findings(root, scan(root)) if item.kind == "broken_import")
        self.assertEqual("BREAK", risk.severity)
        self.assertEqual("left: renamed auth to pkg", risk.evidence[0])


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True)


AUDIT = "package auth\n\nfunc Audit(event string) string { return event }\n"
VERIFIER = "package auth\n\ntype Verifier struct{}\n\nfunc (v Verifier) Verify(token string) string { return token }\n"


class go_repository:
    """A committed Go module with `left` and `right` worktrees branched from it.

    The `auth` package holds one file unless a test adds more, so a plain fixture
    can express "the whole package moved" without moving several files.
    """

    def __init__(self, **extra: str):
        self.extra = extra

    def __enter__(self):
        self.temporary = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self.temporary.name) / "repo"
        (root / "auth").mkdir(parents=True)
        git(root.parent, "init", "-b", "main", str(root))
        git(root, "config", "user.email", "radar@example.test")
        git(root, "config", "user.name", "Radar Test")
        (root / "go.mod").write_text("module example.com/app\n\ngo 1.26\n", encoding="utf-8")
        (root / "auth" / "tokens.go").write_text(
            "package auth\n\nfunc VerifyToken(token string) string { return token }\n", encoding="utf-8"
        )
        for name, content in self.extra.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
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
