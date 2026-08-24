import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from collision_radar.models import WorktreeSnapshot
from collision_radar.radar import _signature_risks, findings, scan
from collision_radar import typescript_analysis
from collision_radar.typescript_analysis import analyze_typescript_changes, typescript_reexports

REPOSITORY = Path(__file__).parents[1]  # where `npm ci` puts the pinned compiler


class TypeScriptAnalysisTests(unittest.TestCase):
    def test_required_signature_change_and_imported_call_are_detected(self):
        symbols, changes, calls, _ = analyze_typescript_changes([
            {
                "file": "auth.ts",
                "module": "auth",
                "before": "export function verifyToken(token: string) { return token; }\n",
                "after": "export function verifyToken(token: string, clock: Date) { return token; }\n",
            },
            {
                "file": "routes/admin.ts",
                "module": "routes/admin",
                "before": "",
                "after": "import { verifyToken } from '../auth';\nexport const admin = (token: string) => verifyToken(token);\n",
            },
        ])
        self.assertIn("auth:verifyToken", symbols)
        self.assertEqual("token, clock", changes[0].after_signature)
        self.assertEqual("auth.verifyToken", calls[0].target)
        auth = WorktreeSnapshot(Path("auth"), "auth-refactor", "a", [], symbols, changes, [])
        admin = WorktreeSnapshot(Path("admin"), "admin-route", "b", [], set(), [], calls)
        self.assertEqual("SERIALIZE", _signature_risks(auth, admin)[0].severity)

    def test_optional_typescript_parameter_is_compatible(self):
        _, changes, _, _ = analyze_typescript_changes([{
            "file": "auth.ts",
            "module": "auth",
            "before": "export function verifyToken(token: string) { return token; }\n",
            "after": "export function verifyToken(token: string, clock?: Date) { return token; }\n",
        }])
        self.assertTrue(changes[0].backward_compatible)

    def test_resolves_constructor_bound_typescript_method_call(self):
        _, changes, _, _ = analyze_typescript_changes([{
            "file": "auth.ts",
            "module": "auth",
            "before": "export class Verifier { verify(token: string) { return token; } }\n",
            "after": "export class Verifier { verify(token: string, clock: Date) { return token; } }\n",
        }])
        _, _, calls, _ = analyze_typescript_changes([{
            "file": "admin.ts",
            "module": "admin",
            "before": "",
            "after": "import { Verifier } from './auth';\nconst verifier = new Verifier();\nexport const admin = (token: string) => verifier.verify(token);\n",
        }])
        method_call = next(call for call in calls if call.callee == "verify")
        self.assertEqual("auth.Verifier.verify", method_call.target)
        auth = WorktreeSnapshot(Path("auth"), "auth-refactor", "a", [], set(), changes, [])
        admin = WorktreeSnapshot(Path("admin"), "admin-route", "b", [], set(), [], calls)
        self.assertEqual("SERIALIZE", _signature_risks(auth, admin)[0].severity)

    def test_does_not_resolve_reassigned_typescript_receiver(self):
        _, _, calls, _ = analyze_typescript_changes([{
            "file": "admin.ts",
            "module": "admin",
            "before": "",
            "after": "import { Verifier } from './auth';\nlet verifier = new Verifier();\nverifier = makeVerifier();\nverifier.verify('token');\n",
        }])
        method_call = next(call for call in calls if call.callee == "verify")
        self.assertIsNone(method_call.target)

    def test_half_written_code_is_unknown_rather_than_deleted(self):
        symbols, changes, calls, imports = analyze_typescript_changes([{
            "file": "auth.ts",
            "module": "auth",
            "before": "export function verifyToken(token: string) { return token; }\n",
            "after": "export function verifyToken(token: str",
        }])
        self.assertEqual((set(), [], [], []), (symbols, changes, calls, imports))

    def test_a_removed_file_is_still_reported_as_deleted(self):
        _, changes, _, _ = analyze_typescript_changes([{
            "file": "auth.ts",
            "module": "auth",
            "before": "export function verifyToken(token: string) { return token; }\n",
            "after": None,
        }])
        self.assertEqual("deleted", changes[0].kind)

    def test_scans_dirty_typescript_worktrees(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            root = Path(temporary) / "repo"
            root.mkdir()
            git(root, "init", "-b", "main")
            git(root, "config", "user.email", "radar@example.test")
            git(root, "config", "user.name", "Radar Test")
            (root / "auth.ts").write_text("export function verifyToken(token: string) { return token; }\n", encoding="utf-8")
            git(root, "add", "auth.ts")
            git(root, "commit", "-m", "base")
            auth = Path(temporary) / "auth"
            admin = Path(temporary) / "admin"
            git(root, "worktree", "add", "-b", "auth-refactor", str(auth))
            git(root, "worktree", "add", "-b", "admin-route", str(admin))
            (auth / "auth.ts").write_text("export function verifyToken(token: string, clock: Date) { return token; }\n", encoding="utf-8")
            (admin / "admin.ts").write_text("import { verifyToken } from './auth';\nexport const admin = (token: string) => verifyToken(token);\n", encoding="utf-8")

            report = findings(root, scan(root))
            risk = next(item for item in report if item.kind == "signature_caller_risk")
            self.assertEqual("SERIALIZE", risk.severity)

    def test_resolves_typescript_barrel_reexport_in_dirty_worktrees(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            root = Path(temporary) / "repo"
            root.mkdir()
            git(root, "init", "-b", "main")
            git(root, "config", "user.email", "radar@example.test")
            git(root, "config", "user.name", "Radar Test")
            (root / "core.ts").write_text("export function verifyToken(token: string) { return token; }\n", encoding="utf-8")
            (root / "auth.ts").write_text("export { verifyToken } from './core';\n", encoding="utf-8")
            git(root, "add", "core.ts", "auth.ts")
            git(root, "commit", "-m", "base")
            auth = Path(temporary) / "auth"
            admin = Path(temporary) / "admin"
            git(root, "worktree", "add", "-b", "auth-refactor", str(auth))
            git(root, "worktree", "add", "-b", "admin-route", str(admin))
            (auth / "core.ts").write_text("export function verifyToken(token: string, clock: Date) { return token; }\n", encoding="utf-8")
            (admin / "admin.ts").write_text("import { verifyToken } from './auth';\nexport const admin = (token: string) => verifyToken(token);\n", encoding="utf-8")

            risk = next(item for item in findings(root, scan(root)) if item.kind == "signature_caller_risk")
            self.assertEqual("SERIALIZE", risk.severity)

    def test_deleted_typescript_module_breaks_a_new_import(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            root = Path(temporary) / "repo"
            root.mkdir()
            git(root, "init", "-b", "main")
            git(root, "config", "user.email", "radar@example.test")
            git(root, "config", "user.name", "Radar Test")
            (root / "auth.ts").write_text("export function verifyToken(token: string) { return token; }\n", encoding="utf-8")
            git(root, "add", "auth.ts")
            git(root, "commit", "-m", "base")
            auth = Path(temporary) / "auth"
            admin = Path(temporary) / "admin"
            git(root, "worktree", "add", "-b", "auth-refactor", str(auth))
            git(root, "worktree", "add", "-b", "admin-route", str(admin))
            (auth / "auth.ts").unlink()
            (admin / "admin.ts").write_text("import { verifyToken } from './auth';\nexport const handler = verifyToken;\n", encoding="utf-8")

            risk = next(item for item in findings(root, scan(root)) if item.kind == "broken_import")
            self.assertEqual("BREAK", risk.severity)
            self.assertIn("admin:1 imports verifyToken", risk.evidence[1])


class JavaScriptTests(unittest.TestCase):
    """The same sidecar covers the JavaScript family; CommonJS is the part ES imports do not."""

    def test_commonjs_destructured_require_resolves_to_the_defining_module(self):
        _, _, calls, imports = analyze_typescript_changes([{
            "file": "admin.js",
            "module": "admin",
            "before": "",
            "after": "const { verifyToken } = require('./auth');\n\nfunction admin(t) { return verifyToken(t); }\n",
        }])
        self.assertEqual([("verifyToken", "auth.verifyToken")], [(site.symbol, site.target) for site in imports])
        # require() is an import, not a call, so it must not appear as targetless evidence.
        self.assertEqual([("verifyToken", "auth.verifyToken")], [(call.callee, call.target) for call in calls])

    def test_commonjs_module_binding_resolves_a_member_call(self):
        _, _, calls, _ = analyze_typescript_changes([{
            "file": "admin.js",
            "module": "admin",
            "before": "",
            "after": "const auth = require('./auth');\n\nfunction admin(t) { return auth.verifyToken(t); }\n",
        }])
        self.assertEqual("auth.verifyToken", calls[0].target)

    def test_renamed_commonjs_binding_keeps_the_exported_name_as_the_target(self):
        _, _, _, imports = analyze_typescript_changes([{
            "file": "admin.js",
            "module": "admin",
            "before": "",
            "after": "const { verifyToken: check } = require('./auth');\nmodule.exports = { check };\n",
        }])
        self.assertEqual([("check", "auth.verifyToken")], [(site.symbol, site.target) for site in imports])

    def test_commonjs_barrel_shapes_resolve_and_wildcards_do_not(self):
        shapes = {
            "const { verifyToken } = require('./core');\nmodule.exports = { verifyToken };\n": {"auth.verifyToken": "core.verifyToken"},
            "const { verifyToken } = require('./core');\nmodule.exports = { check: verifyToken };\n": {"auth.check": "core.verifyToken"},
            "exports.verifyToken = require('./core').verifyToken;\n": {"auth.verifyToken": "core.verifyToken"},
            "module.exports.verifyToken = require('./core').verifyToken;\n": {"auth.verifyToken": "core.verifyToken"},
            # a wildcard barrel and a locally defined name are deliberately unresolved
            "module.exports = { ...require('./core') };\n": {},
            "function verifyToken(t) { return t; }\nmodule.exports = { verifyToken };\n": {},
        }
        for content, expected in shapes.items():
            with self.subTest(content.splitlines()[-1]):
                self.assertEqual(expected, typescript_reexports([{"file": "auth.js", "module": "auth", "content": content}]))

    def test_resolves_commonjs_barrel_in_dirty_worktrees(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            root = Path(temporary) / "repo"
            root.mkdir()
            git(root, "init", "-b", "main")
            git(root, "config", "user.email", "radar@example.test")
            git(root, "config", "user.name", "Radar Test")
            (root / "core.js").write_text("function verifyToken(token) { return token; }\nmodule.exports = { verifyToken };\n", encoding="utf-8")
            (root / "auth.js").write_text("const { verifyToken } = require('./core');\nmodule.exports = { verifyToken };\n", encoding="utf-8")
            git(root, "add", "core.js", "auth.js")
            git(root, "commit", "-m", "base")
            auth = Path(temporary) / "auth"
            admin = Path(temporary) / "admin"
            git(root, "worktree", "add", "-b", "auth-refactor", str(auth))
            git(root, "worktree", "add", "-b", "admin-route", str(admin))
            (auth / "core.js").write_text("function verifyToken(token, clock) { return token; }\nmodule.exports = { verifyToken };\n", encoding="utf-8")
            # admin imports through the barrel, not from the module that defines the function
            (admin / "admin.js").write_text("const { verifyToken } = require('./auth');\n\nfunction admin(t) { return verifyToken(t); }\n", encoding="utf-8")

            risk = next(item for item in findings(root, scan(root)) if item.kind == "signature_caller_risk")
            self.assertEqual("SERIALIZE", risk.severity)

    def test_scans_dirty_javascript_worktrees(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            root = Path(temporary) / "repo"
            root.mkdir()
            git(root, "init", "-b", "main")
            git(root, "config", "user.email", "radar@example.test")
            git(root, "config", "user.name", "Radar Test")
            (root / "auth.js").write_text("function verifyToken(token) { return token; }\nmodule.exports = { verifyToken };\n", encoding="utf-8")
            git(root, "add", "auth.js")
            git(root, "commit", "-m", "base")
            auth = Path(temporary) / "auth"
            admin = Path(temporary) / "admin"
            git(root, "worktree", "add", "-b", "auth-refactor", str(auth))
            git(root, "worktree", "add", "-b", "admin-route", str(admin))
            (auth / "auth.js").write_text("function verifyToken(token, clock) { return token; }\nmodule.exports = { verifyToken };\n", encoding="utf-8")
            (admin / "admin.js").write_text("const { verifyToken } = require('./auth');\n\nfunction admin(t) { return verifyToken(t); }\n", encoding="utf-8")

            risk = next(item for item in findings(root, scan(root)) if item.kind == "signature_caller_risk")
            self.assertEqual("SERIALIZE", risk.severity)


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True)


class CompilerResolutionTests(unittest.TestCase):
    """A package named "typescript" is not necessarily the compiler API this uses."""

    def _ask(self, sidecar, roots):
        request = json.dumps({
            "roots": roots,
            "changes": [{
                "file": "auth.ts",
                "module": "auth",
                "before": "export function verifyToken(token: string) { return token; }\n",
                "after": "export function verifyToken(token: string, clock: Date) { return token; }\n",
            }],
        })
        finished = subprocess.run(
            ["node", str(sidecar)], input=request + "\n",
            capture_output=True, encoding="utf-8", cwd=str(sidecar.parent),
        )
        return json.loads(finished.stdout.strip().splitlines()[-1])

    def test_a_compiler_without_the_api_is_rejected_and_the_search_continues(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            # The sidecar is copied away from the repository so it cannot find the
            # pinned compiler beside itself, the way an installed package cannot.
            isolated = Path(temporary) / "installed"
            isolated.mkdir()
            sidecar = isolated / typescript_analysis.SCRIPT.name
            sidecar.write_bytes(typescript_analysis.SCRIPT.read_bytes())

            # A "typescript" that resolves but exposes nothing, as the 7.x port does.
            impostor = Path(temporary) / "impostor"
            package = impostor / "node_modules" / "typescript"
            package.mkdir(parents=True)
            (impostor / "package.json").write_text('{"name":"impostor"}\n', encoding="utf-8")
            (package / "package.json").write_text('{"name":"typescript","version":"7.0.0","main":"index.js"}\n', encoding="utf-8")
            (package / "index.js").write_text('module.exports = { version: "7.0.0" };\n', encoding="utf-8")

            # Alone, the impostor yields nothing rather than a crash or a wrong answer.
            self.assertIsNone(self._ask(sidecar, [str(impostor)]))
            # Behind it, a real compiler is still found.
            answered = self._ask(sidecar, [str(impostor), str(REPOSITORY)])
        self.assertEqual("token, clock", answered[0]["signatures"][0]["afterSignature"])

    def test_the_vendored_compiler_exposes_the_api_the_analyzer_uses(self):
        """`npm ci` must keep pinning a version that has the compiler API."""
        probe = "const ts=require('typescript');console.log(ts.version, typeof ts.createSourceFile, typeof ts.forEachChild);"
        reported = subprocess.run(
            ["node", "-e", probe], capture_output=True, encoding="utf-8", cwd=str(REPOSITORY),
        ).stdout.split()
        self.assertEqual(["function", "function"], reported[1:3], f"typescript {reported[:1]} lacks the compiler API")
        self.assertTrue(reported[0].startswith("5."), f"expected a 5.x compiler, got {reported[0]}")


class TypeScriptSidecarTests(unittest.TestCase):
    CHANGE = [{
        "file": "auth.ts",
        "module": "auth",
        "before": "export function verifyToken(token: string) { return token; }\n",
        "after": "export function verifyToken(token: string, clock: Date) { return token; }\n",
    }]

    def test_reuses_one_node_process_across_calls(self):
        analyze_typescript_changes(self.CHANGE)
        first = typescript_analysis.sidecar.process
        self.assertIsNotNone(first)
        analyze_typescript_changes(self.CHANGE)
        self.assertIs(first, typescript_analysis.sidecar.process)
        self.assertIsNone(first.poll())

    def test_restarts_the_sidecar_after_it_exits(self):
        analyze_typescript_changes(self.CHANGE)
        dead = typescript_analysis.sidecar.process
        dead.kill()
        dead.wait()
        symbols, _, _, _ = analyze_typescript_changes(self.CHANGE)
        self.assertIn("auth:verifyToken", symbols)
        self.assertIsNot(dead, typescript_analysis.sidecar.process)

    def test_survives_a_request_it_cannot_answer(self):
        self.assertIsNone(typescript_analysis.sidecar.request({"changes": "not a list"}))
        self.assertEqual({}, typescript_reexports([{"file": "auth.ts", "module": "auth"}]))  # no content to parse
        symbols, _, _, _ = analyze_typescript_changes(self.CHANGE)
        self.assertIn("auth:verifyToken", symbols)  # the shared process is still usable
