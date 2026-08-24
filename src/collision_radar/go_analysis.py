from __future__ import annotations

import getpass
import hashlib
import os
import re
import subprocess
import tempfile
from pathlib import Path

from .git import read_source
from .sidecar import Findings, Sidecar, decode

GO_SUFFIXES = (".go",)

SOURCE = Path(__file__).parent / "scripts" / "go-analysis.go"


def _cache_directory() -> Path:
    """A build location private to this user and this installation.

    The binary is built outside the package because an installed package may sit in
    a read-only `site-packages`, and a build artifact is not source. The temporary
    directory is shared on Unix, though, so the name carries the user and the source
    path: otherwise the first person to scan on a shared machine would own a
    directory nobody else could write, and two installations would fight over one
    binary.
    """
    try:
        user = getpass.getuser()
    except Exception:  # no password database entry, or no USER in the environment
        user = "unknown"
    key = hashlib.sha256(f"{user}|{SOURCE}".encode("utf-8", "replace")).hexdigest()[:12]
    return Path(tempfile.gettempdir()) / f"collision-radar-{key}"


BINARY = _cache_directory() / ("analysis.exe" if os.name == "nt" else "analysis")

_MODULE_PATH = re.compile(r"^module\s+(\S+)", re.MULTILINE)


def _command() -> list[str] | None:
    """Build the analyzer once, then reuse it; None when no Go toolchain is present.

    Compiling costs about ten times what starting the built binary does, so the
    binary is rebuilt only when it is missing or older than its source.
    """
    if not SOURCE.is_file():
        return None
    if not BINARY.is_file() or BINARY.stat().st_mtime < SOURCE.stat().st_mtime:
        try:
            BINARY.parent.mkdir(parents=True, exist_ok=True)
            built = subprocess.run(
                ["go", "build", "-o", str(BINARY), str(SOURCE)],
                capture_output=True, encoding="utf-8", errors="replace", check=False,
            )
        except OSError:
            return None  # no toolchain, or nowhere writable to put the binary
        if built.returncode:
            return None
    return [str(BINARY)]


sidecar = Sidecar(_command)


def go_module_path(worktree: Path) -> str:
    """The module path `go.mod` declares, used to map import paths onto repository paths."""
    manifest = worktree / "go.mod"
    if not manifest.is_file():
        return ""
    declaration = read_source(manifest)
    found = _MODULE_PATH.search(declaration) if declaration else None
    return found.group(1) if found else ""


def analyze_go_changes(changes: list[dict[str, str | None]], module_path: str = "") -> Findings:
    if not changes:
        return decode(None)
    return decode(sidecar.request({"changes": changes, "modulePath": module_path}))
