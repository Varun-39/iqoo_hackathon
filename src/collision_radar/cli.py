from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

from . import __version__, qr
from .explain import DEFAULT_ENDPOINT, DEFAULT_MODEL, Explainer, NotLocal
from .git import GitError
from .models import SEVERITY_ORDER
from .report import collect
from .serve import DEFAULT_PORT, Dashboard, build_server, lan_address


def main(argv: list[str] | None = None, output=None, sleep=time.sleep) -> int:
    parser = argparse.ArgumentParser(description="Pre-merge collision signals for parallel Git worktrees.")
    parser.add_argument("command", choices=("status", "check", "watch", "serve"), nargs="?", default="status")
    parser.add_argument("--version", action="version", version=f"collision-radar {__version__}")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Any path inside the Git repository.")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable output.")
    parser.add_argument("--base", help="Revision to measure every worktree against (default: the merge base of all worktree HEADs).")
    parser.add_argument("--interval", type=float, default=2.0, help="Seconds between watch or serve scans (default: 2).")
    parser.add_argument("--iterations", type=int, help="Stop watch after this many scans; useful for automation.")
    parser.add_argument("--host", default="0.0.0.0", help="Address serve binds (default: every interface, so a phone can reach it).")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Port serve listens on (default: {DEFAULT_PORT}).")
    parser.add_argument("--no-qr", action="store_true", help="Print serve's URL without the pairing QR code.")
    parser.add_argument("--light-terminal", action="store_true", help="Invert the QR code for a light terminal theme.")
    parser.add_argument("--explain", action="store_true", help="Explain findings in plain language, using a local model when one is running.")
    parser.add_argument("--model", help=f"Local model to explain with (default: {DEFAULT_MODEL}).")
    parser.add_argument("--model-endpoint", help=f"Local model server (default: {DEFAULT_ENDPOINT}). Must be on this machine.")
    parser.add_argument(
        "--fail-on",
        choices=[severity.lower() for severity in SEVERITY_ORDER],
        default="serialize",
        help="Lowest severity that makes check exit 2 (default: serialize).",
    )
    args = parser.parse_args(argv)
    polling = args.command in ("watch", "serve")
    if (not polling and args.interval != 2.0) or (args.command != "watch" and args.iterations is not None):
        parser.error("--interval is only valid with watch or serve, and --iterations only with watch")
    if args.command != "check" and args.fail_on != "serialize":
        parser.error("--fail-on is only valid with check")
    if args.command != "serve" and (args.no_qr or args.light_terminal or args.host != "0.0.0.0" or args.port != DEFAULT_PORT):
        parser.error("--host, --port, --no-qr and --light-terminal are only valid with serve")
    if args.command != "serve" and (args.explain or args.model or args.model_endpoint):
        parser.error("--explain, --model and --model-endpoint are only valid with serve")
    if polling and (args.json or args.interval <= 0 or args.iterations is not None and args.iterations <= 0):
        parser.error(f"{args.command} requires a positive interval/iterations and does not support --json")
    output = output or sys.stdout
    if args.command == "serve":
        return _serve(args, output)
    if args.command == "watch":
        return _watch(args.repo, args.base, args.interval, args.iterations, output, sleep)
    # Only check gates; status and watch stay reports that succeed unless Git fails.
    threshold = args.fail_on.upper() if args.command == "check" else None
    return _report(args.repo, args.base, args.json, output, parser, threshold)


def _serve(args, output) -> int:
    """Bind the dashboard, print how to reach it, and serve until interrupted.

    The scan itself is deferred to the first request. Starting the server first means
    the QR code is on screen while the first scan runs, which on a large repository is
    the difference between pairing immediately and waiting at a blank terminal.
    """
    try:
        explainer = Explainer(args.model_endpoint, args.model) if args.explain else None
    except NotLocal as error:
        print(f"Collision Radar error: {error}", file=output)
        return 1
    dashboard = Dashboard(args.repo, args.base, args.interval, explainer)
    try:
        server = build_server(dashboard, args.host, args.port)
    except OSError as error:
        print(f"Collision Radar error: cannot listen on {args.host}:{args.port} ({error})", file=output)
        return 1
    port = server.server_address[1]
    # A bound wildcard address is not one a phone can be told to open, so the URL always
    # names the interface this machine is actually reachable on.
    url = f"http://{lan_address() if args.host == '0.0.0.0' else args.host}:{port}"
    print("Collision Radar dashboard", file=output)
    print(f"  {url}", file=output)
    if not args.no_qr:
        _print_qr(url, output, args.light_terminal)
    print(f"  Repository: {args.repo}", file=output)
    print(f"  Rescans at most every {args.interval:g}s, shared by every viewer.", file=output)
    if explainer:
        model = f"{explainer.model} (local)" if explainer.available() else f"{explainer.model} not reachable; using Radar's own wording"
        print(f"  Explanations: {model}", file=output)
    print("  Same Wi-Fi, no internet. Ctrl+C to stop.", file=output)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard stopped.", file=output)
    finally:
        server.server_close()
    return 0


def _print_qr(url: str, output, light_terminal: bool) -> None:
    """Print the pairing code, or fall back when the console cannot draw it.

    Half-block characters are not in every Windows console's code page, and a
    half-encoded QR code is worse than none: it looks scannable and is not. A console
    that cannot render them is told to use the URL instead.
    """
    try:
        code = qr.render(qr.encode(url), dark_terminal=not light_terminal)
    except ValueError:  # a URL this long cannot happen from lan_address, but never guess
        return
    encoding = getattr(output, "encoding", None) or "utf-8"
    try:
        code.encode(encoding)
    except (UnicodeEncodeError, LookupError):
        print("  (this console cannot draw the pairing code; open the URL above)", file=output)
        return
    print(file=output)
    for line in code.splitlines():
        print(f"  {line}", file=output)
    print(file=output)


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
        result = collect(repo, base)
    except GitError as error:
        if parser:
            parser.error(str(error))
        print(f"Collision Radar error: {error}", file=output)
        return 1
    snapshots, report, plan = result.snapshots, result.findings, result.plan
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
