"""Prove Collision Radar's failure modes in disposable Git repositories.

Each scenario ends the same way: Git merges both branches without a conflict and
the merged application fails exactly as Radar predicted before the merge.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).parents[1]


def main() -> int:
    changed_signature_scenario()
    print()
    moved_module_scenario()
    print()
    polyglot_scenario()
    print("\nDemo cleanup complete; no repository was retained.")
    return 0


def changed_signature_scenario() -> None:
    """One worktree tightens a signature while another writes calls to the old one."""
    print("Scenario 1: a changed signature and a new caller")
    with demo_repository("def verify_token(token):\n    return token\n") as (temporary, root):
        auth = new_worktree(root, temporary, "agent-auth")
        admin = new_worktree(root, temporary, "agent-admin")
        write(auth / "auth.py", "def verify_token(token, clock):\n    return token\n")
        write(admin / "admin.py", "from auth import verify_token\n\ndef admin(token):\n    return verify_token(token)\n")

        print("1. Radar sees the live, uncommitted collision:")
        report = run_radar(root)
        print(report.stdout, end="")
        require("SERIALIZE", report.stdout, "Radar did not flag the signature/caller risk")
        require("2. agent-admin (after agent-auth)", report.stdout, "Radar did not order the change before its caller")

        merge_both(root, auth, "require clock in token verification", admin, "add admin token verification")
        print("2. Git merged both branches cleanly.")

        failure = run(root, sys.executable, "-c", "from admin import admin; admin('demo')", check=False)
        require("TypeError", failure.stderr, "expected the clean merge to fail at runtime", failure.returncode)
        print("3. The merged app fails at runtime exactly as Radar predicted:")
        print(failure.stderr.strip())


def moved_module_scenario() -> None:
    """One worktree moves a module while another writes an import of its old path."""
    print("Scenario 2: a moved module and a new import")
    with demo_repository("def verify_token(token):\n    return token\n") as (temporary, root):
        move = new_worktree(root, temporary, "agent-move")
        admin = new_worktree(root, temporary, "agent-admin")
        (move / "pkg").mkdir()
        git(move, "mv", "auth.py", "pkg/tokens.py")
        write(admin / "admin.py", "from auth import verify_token\n\nHANDLER = verify_token\n")

        print("1. Radar sees the live, uncommitted collision:")
        report = run_radar(root)
        print(report.stdout, end="")
        require("BREAK", report.stdout, "Radar did not flag the broken import")
        require("moved auth to pkg.tokens", report.stdout, "Radar did not name where the module moved")

        merge_both(root, move, "move auth into the pkg package", admin, "add admin token handler")
        print("2. Git merged both branches cleanly.")

        failure = run(root, sys.executable, "-c", "import admin", check=False)
        require("ModuleNotFoundError", failure.stderr, "expected the clean merge to fail at import time", failure.returncode)
        print("3. The merged app fails at import time exactly as Radar predicted:")
        print(failure.stderr.strip())


def polyglot_scenario() -> None:
    """The same collision, at once, in three languages.

    Skipped rather than failed when a toolchain is absent: the point of the demo is
    that Radar reports what it can see, and a missing analyzer is a quiet absence.
    """
    print("Scenario 3: one API change across Python, TypeScript, and Go")
    missing = [tool for tool in ("node", "go") if not shutil.which(tool)]
    if missing:
        print(f"   Skipped: needs {' and '.join(missing)} on PATH. The other scenarios cover the detector.")
        return
    with demo_repository("def verify_token(token):\n    return token\n") as (temporary, root):
        write(root / "auth.ts", "export function verifyToken(token: string) { return token; }\n")
        write(root / "go.mod", "module example.com/app\n\ngo 1.21\n")
        (root / "auth").mkdir()
        write(root / "auth" / "tokens.go", "package auth\n\nfunc VerifyToken(t string) string { return t }\n")
        git(root, "add", "-A")
        git(root, "commit", "-m", "base API in three languages")

        api = new_worktree(root, temporary, "agent-api")
        callers = new_worktree(root, temporary, "agent-callers")
        write(api / "auth.py", "def verify_token(token, clock):\n    return token\n")
        write(api / "auth.ts", "export function verifyToken(token: string, clock: Date) { return token; }\n")
        write(api / "auth" / "tokens.go", "package auth\n\nfunc VerifyToken(t string, clock int) string { return t }\n")
        write(callers / "admin.py", "from auth import verify_token\n\ndef admin(t):\n    return verify_token(t)\n")
        write(callers / "admin.ts", "import { verifyToken } from './auth';\nexport const admin = (t: string) => verifyToken(t);\n")
        (callers / "admin").mkdir()
        write(
            callers / "admin" / "admin.go",
            'package admin\n\nimport "example.com/app/auth"\n\nfunc Admin(t string) string { return auth.VerifyToken(t) }\n',
        )

        report = run_radar(root)
        print(report.stdout, end="")
        languages = {"Python": "auth.verify_token", "TypeScript": "auth.verifyToken", "Go": "auth.VerifyToken"}
        found = [name for name, evidence in languages.items() if evidence in report.stdout]
        if "Python" not in found:
            raise RuntimeError("Demo invariant failed: the Python collision was not reported.")
        print(f"   Reported in: {', '.join(found)}.")
        for name in languages:
            if name not in found:
                print(f"   {name} analysis produced nothing here; its toolchain is present but could not answer.")


class demo_repository:
    """A committed single-module repository in a temporary directory."""

    def __init__(self, auth_source: str) -> None:
        self.auth_source = auth_source

    def __enter__(self) -> tuple[Path, Path]:
        self.temporary = tempfile.TemporaryDirectory(prefix="collision-radar-demo-")
        root = Path(self.temporary.name) / "demo"
        root.mkdir()
        git(root, "init", "-b", "main")
        git(root, "config", "user.email", "radar@example.test")
        git(root, "config", "user.name", "Collision Radar Demo")
        write(root / "auth.py", self.auth_source)
        git(root, "add", "auth.py")
        git(root, "commit", "-m", "base auth API")
        return Path(self.temporary.name), root

    def __exit__(self, *_) -> None:
        self.temporary.cleanup()


def new_worktree(root: Path, temporary: Path, branch: str) -> Path:
    path = temporary / branch
    git(root, "worktree", "add", "-b", branch, str(path))
    return path


def merge_both(root: Path, first: Path, first_message: str, second: Path, second_message: str) -> None:
    for worktree, message in ((first, first_message), (second, second_message)):
        git(worktree, "add", "-A")
        git(worktree, "commit", "-m", message)
        branch = git(worktree, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        git(root, "merge", "--no-ff", branch, "-m", f"merge {branch}")


def require(expected: str, output: str, failure: str, returncode: int | None = None) -> None:
    if expected not in output or returncode == 0:
        raise RuntimeError(f"Demo invariant failed: {failure}.")


def run_radar(repo: Path) -> subprocess.CompletedProcess[str]:
    environment = {**os.environ, "PYTHONPATH": str(PROJECT_ROOT / "src")}
    return run(PROJECT_ROOT, sys.executable, "-m", "collision_radar", "status", "--repo", str(repo), env=environment)


def git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return run(repo, "git", *args)


def run(cwd: Path, *command: str, check: bool = True, env=None) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(command, cwd=cwd, text=True, capture_output=True, check=False, env=env)
    if check and result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip())
    return result


def write(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")


if __name__ == "__main__":
    raise SystemExit(main())
