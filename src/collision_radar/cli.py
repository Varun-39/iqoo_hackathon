from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

from . import __version__
from .git import GitError
from .models import SEVERITY_ORDER
from .ordering import merge_plan
from .radar import findings, scan


def main(argv: list[str] | None = None, output=None, sleep=time.sleep) -> int:
    parser = argparse.ArgumentParser(description="Pre-merge collision signals for parallel Git worktrees.")
    parser.add_argument("command", choices=("status", "check", "watch"), nargs="?", default="status")
    parser.add_argument("--version", action="version", version=f"collision-radar {__version__}")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Any path inside the Git repository.")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable output.")
    parser.add_argument("--base", help="Revision to measure every worktree against (default: the merge base of all worktree HEADs).")
    parser.add_argument("--interval", type=float, default=2.0, help="Seconds between watch scans (default: 2).")
    parser.add_argument("--iterations", type=int, help="Stop watch after this many scans; useful for automation.")
    parser.add_argument(
        "--fail-on",
        choices=[severity.lower() for severity in SEVERITY_ORDER],
        default="serialize",
        help="Lowest severity that makes check exit 2 (default: serialize).",
    )
    args = parser.parse_args(argv)
    if args.command != "watch" and (args.iterations is not None or args.interval != 2.0):
        parser.error("--interval and --iterations are only valid with watch")
    if args.command != "check" and args.fail_on != "serialize":
        parser.error("--fail-on is only valid with check")
    if args.command == "watch" and (args.json or args.interval <= 0 or args.iterations is not None and args.iterations <= 0):
        parser.error("watch requires a positive interval/iterations and does not support --json")
    output = output or sys.stdout
    if args.command == "watch":
        return _watch(args.repo, args.base, args.interval, args.iterations, output, sleep)
    # Only check gates; status and watch stay reports that succeed unless Git fails.
    threshold = args.fail_on.upper() if args.command == "check" else None
    return _report(args.repo, args.base, args.json, output, parser, threshold)


def _watch(repo: Path, base: str | None, interval: float, iterations: int | None, output, sleep) -> int:
    scan_number = 0
    result = 0
    try:
        while iterations is None or scan_number < iterations:
            if scan_number and output.isatty():
                print("\033[2J\033[H", end="", file=output)
            print(f"Collision Radar watch - {datetime.now().strftime('%H:%M:%S')} - Ctrl+C to stop", file=output)
            result = _report(repo, base, False, output)
            scan_number += 1
            if iterations is None or scan_number < iterations:
                sleep(interval)
    except KeyboardInterrupt:
        print("\nWatch stopped.", file=output)
    return result


def _report(repo: Path, base: str | None, as_json: bool, output, parser: argparse.ArgumentParser | None = None, threshold: str | None = None) -> int:
    try:
        snapshots = scan(repo, base)
        report = findings(repo, snapshots)
    except GitError as error:
        if parser:
            parser.error(str(error))
        print(f"Collision Radar error: {error}", file=output)
        return 1
    plan = merge_plan(snapshots, report)
    if as_json:
        payload = {
            "worktrees": [_snapshot_json(item) for item in snapshots],
            "findings": [item.to_dict() for item in report],
            "merge_order": plan.to_dict(),
        }
        print(json.dumps(payload, indent=2), file=output)
    else:
        _print_report(snapshots, report, plan, output)
    if threshold is None:
        return 0
    failing = [item for item in report if item.rank >= SEVERITY_ORDER.index(threshold)]
    if not as_json:
        summary = f"{len(failing)} finding(s) at or above {threshold}." if failing else f"no finding at or above {threshold}."
        print(f"\n{'CHECK FAILED' if failing else 'CHECK PASSED'} - {summary}", file=output)
    return 2 if failing else 0


def _snapshot_json(snapshot) -> dict[str, object]:
    return {
        "path": str(snapshot.path),
        "branch": snapshot.branch,
        "changed_files": snapshot.changed_files,
        "changed_symbols": sorted(snapshot.changed_symbols),
    }


def _print_report(snapshots, report, plan, output=sys.stdout) -> None:
    print("Collision Radar", file=output)
    print(f"Worktrees: {len(snapshots)}", file=output)
    for snapshot in snapshots:
        print(f"  {snapshot.label}: {len(snapshot.changed_files)} changed file(s)", file=output)
    if not report:
        print("\nSAFE - no supported collision patterns found.", file=output)
        return
    for finding in report:
        print(f"\n{finding.severity} - {finding.message}", file=output)
        for evidence in finding.evidence:
            print(f"  evidence: {evidence}", file=output)
        print("  plan:", file=output)
        for step in finding.plan:
            print(f"    - {step}", file=output)
    _print_merge_order(plan, output)


def _print_merge_order(plan, output) -> None:
    """Only findings that name a side to land first constrain the order, so an
    unconstrained scan prints nothing rather than implying the sequence matters."""
    if not plan.constraints:
        return
    print("\nMerge order", file=output)
    for position, step in enumerate(plan.steps, start=1):
        suffix = f" (after {', '.join(step.after)})" if step.after else ""
        print(f"  {position}. {step.label}{suffix}", file=output)
    for cycle in plan.cycles:
        print(f"  unorderable cycle: {' -> '.join([*cycle, cycle[0]])}", file=output)
    if plan.cycles:
        print("    Each of these must merge before the other, so no order is safe.", file=output)
        print("    Split one of the changes or merge the cycle as one coordinated change.", file=output)
    if plan.blocked:
        print(f"  blocked by the cycle above: {', '.join(plan.blocked)}", file=output)
