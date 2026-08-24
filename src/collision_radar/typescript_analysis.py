from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from .sidecar import Findings, Sidecar, decode

# The TypeScript compiler parses the whole JavaScript family, so one sidecar covers both.
NODE_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")

SCRIPT = Path(__file__).parent / "scripts" / "typescript-analysis.cjs"

sidecar = Sidecar(lambda: ["node", str(SCRIPT)])


def analyze_typescript_changes(changes: list[dict[str, str | None]], roots: Sequence[Path | str] = ()) -> Findings:
    """`roots` are directories the sidecar may borrow a TypeScript compiler from."""
    if not changes:
        return decode(None)
    return decode(sidecar.request({"changes": changes, "roots": _roots(roots)}))


def typescript_reexports(sources: list[dict[str, str]], roots: Sequence[Path | str] = ()) -> dict[str, str]:
    if not sources:
        return {}
    return sidecar.request({"reexports": sources, "roots": _roots(roots)}) or {}


def _roots(roots: Sequence[Path | str]) -> list[str]:
    """Candidate directories, in order, with duplicates dropped."""
    return list(dict.fromkeys(str(root) for root in roots if root))
