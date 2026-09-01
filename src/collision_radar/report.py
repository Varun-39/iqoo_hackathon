"""One scan, shaped for whoever is reading it.

`collect` is the whole detector in one call, so the CLI, the dashboard, and anything
added later share a scan rather than each re-deriving one. `dashboard_payload` adds
what a screen needs and the terminal does not: a severity roll-up, dirty-state, and a
generation timestamp. The CLI's `--json` shape is deliberately not built here — it is
a published interface, and it stays exactly what it has always been.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from zlib import crc32
from pathlib import Path

from .git import repository_root
from .models import SEVERITY_ORDER, Finding, WorktreeSnapshot
from .ordering import MergePlan, merge_plan
from .radar import findings, scan


@dataclass(frozen=True)
class Report:
    root: Path
    snapshots: list[WorktreeSnapshot]
    findings: list[Finding]
    plan: MergePlan


def collect(repo: Path, base: str | None = None) -> Report:
    root = repository_root(repo)
    snapshots = scan(root, base)
    report = findings(root, snapshots)
    return Report(root, snapshots, report, merge_plan(snapshots, report))


def dashboard_payload(report: Report, base: str | None = None) -> dict[str, object]:
    """The full report as JSON for the mobile dashboard.

    Findings arrive strongest-first because a phone screen shows a handful of rows at
    a time, and the one that decides whether to merge should not be scrolled to.
    """
    ordered = sorted(report.findings, key=lambda finding: (-finding.rank, finding.left, finding.right))
    counts = {severity: 0 for severity in SEVERITY_ORDER}
    for finding in report.findings:
        counts[finding.severity] += 1
    return {
        "generatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
        "repo": str(report.root),
        "base": base,
        "worktrees": [_worktree(snapshot) for snapshot in report.snapshots],
        "findings": [dict(item.to_dict(), id=finding_id(item)) for item in ordered],
        "mergeOrder": report.plan.to_dict(),
        "summary": {
            "worktrees": len(report.snapshots),
            "findings": len(report.findings),
            "bySeverity": counts,
            "highest": max((item.severity for item in report.findings), key=SEVERITY_ORDER.index, default=None),
            "dirty": [snapshot.label for snapshot in report.snapshots if snapshot.dirty],
        },
    }


def finding_id(finding: Finding) -> str:
    """A stable name for one finding, so a client can key explanations by it.

    Two worktrees can collide in more than one way, so the kind and both sides are
    needed; the message distinguishes the several signature risks one pair can raise.
    A checksum rather than `hash`, which is salted per process: the same repository
    must produce the same ids on every run, as every other output here does.
    """
    digest = crc32(finding.message.encode("utf-8"))
    return f"{finding.kind}:{finding.left}:{finding.right}:{digest:08x}"


def _worktree(snapshot: WorktreeSnapshot) -> dict[str, object]:
    return {
        "path": str(snapshot.path),
        "label": snapshot.label,
        "branch": snapshot.branch,
        "head": snapshot.head[:8] if snapshot.head else None,
        "changedFiles": snapshot.changed_files,
        "changedSymbols": sorted(snapshot.changed_symbols),
        "dirty": snapshot.dirty,
        "dirtyFiles": snapshot.dirty_files,
    }
