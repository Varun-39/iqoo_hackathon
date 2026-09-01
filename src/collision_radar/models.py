from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path

# Ascending order of how strongly a signal argues against merging as-is.
# BREAK outranks SERIALIZE because no merge order repairs a missing import target.
SEVERITY_ORDER = ("WARN", "SERIALIZE", "BREAK", "CONFLICT")


@dataclass(frozen=True)
class FunctionChange:
    module: str
    qualname: str
    kind: str
    before_signature: str | None = None
    after_signature: str | None = None
    backward_compatible: bool = False

    @property
    def name(self) -> str:
        return self.qualname.rsplit(".", 1)[-1]


@dataclass(frozen=True)
class CallSite:
    module: str
    callee: str
    line: int
    target: str | None = None


@dataclass(frozen=True)
class ImportSite:
    """One `from x import y` style binding, with `target` module-qualified."""

    module: str
    symbol: str
    line: int
    target: str | None = None


@dataclass
class WorktreeSnapshot:
    path: Path
    branch: str | None
    head: str | None
    changed_files: list[str]
    changed_symbols: set[str]
    signature_changes: list[FunctionChange]
    new_calls: list[CallSite]
    new_imports: list[ImportSite] = field(default_factory=list)
    # module-qualified name -> where it moved, or None when it is simply gone
    removed_targets: dict[str, str | None] = field(default_factory=dict)
    # Paths this worktree has not committed. Uncommitted work already reaches every
    # rule, so this only records *why* a report can differ from what the branch holds.
    dirty_files: list[str] = field(default_factory=list)

    @property
    def dirty(self) -> bool:
        return bool(self.dirty_files)

    @property
    def label(self) -> str:
        return self.branch or self.path.name


@dataclass(frozen=True)
class Finding:
    kind: str
    severity: str
    left: str
    right: str
    message: str
    plan: list[str]
    evidence: list[str]

    @property
    def rank(self) -> int:
        return SEVERITY_ORDER.index(self.severity)

    def to_dict(self) -> dict[str, object]:
        return asdict(self)
