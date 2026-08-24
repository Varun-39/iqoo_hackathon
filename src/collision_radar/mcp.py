from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .git import GitError
from .ordering import merge_plan
from .radar import findings, scan

PROTOCOL_VERSION = "2025-06-18"
SERVER_INFO = {"name": "collision-radar", "version": __version__}
TOOLS = [{
    "name": "collision_radar_status",
    "title": "Collision Radar status",
    "description": "Inspect parallel Git worktrees for textual, symbol, signature-to-caller, and broken-import collision risks, and derive a safe merge order.",
    "inputSchema": {
        "type": "object",
        "properties": {
            "repo": {
                "type": "string",
                "description": "Any path inside the Git repository. Defaults to the server working directory.",
            },
            "base": {
                "type": "string",
                "description": "Revision to measure every worktree against. Defaults to the merge base of all worktree HEADs.",
            },
        },
        "additionalProperties": False,
    },
}]


def main() -> int:
    for line in sys.stdin:
        response = handle_request(line)
        if response is not None:
            print(json.dumps(response, separators=(",", ":")), flush=True)
    return 0


def handle_request(raw: str | dict[str, Any]) -> dict[str, Any] | None:
    try:
        request = json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        return _error(None, -32700, "Parse error")
    if request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
        return _error(request.get("id"), -32600, "Invalid Request")
    identifier = request.get("id")
    result = _dispatch(request["method"], request.get("params", {}))
    if identifier is None:
        return None
    if "error" in result:
        return _error(identifier, *result["error"])
    return {"jsonrpc": "2.0", "id": identifier, "result": result["result"]}


def _dispatch(method: str, params: Any) -> dict[str, Any]:
    if method == "initialize":
        return {"result": {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
        }}
    if method == "ping":
        return {"result": {}}
    if method == "tools/list":
        return {"result": {"tools": TOOLS}}
    if method == "tools/call":
        return {"result": _call_tool(params)}
    if method == "notifications/initialized":
        return {"result": {}}
    return {"error": (-32601, "Method not found")}


def _call_tool(params: Any) -> dict[str, Any]:
    if not isinstance(params, dict) or params.get("name") != "collision_radar_status":
        return _tool_error("Unknown tool. Use collision_radar_status.")
    arguments = params.get("arguments", {})
    if not isinstance(arguments, dict) or any(key not in ("repo", "base") for key in arguments):
        return _tool_error("Arguments must be an object containing only the optional repo path and base revision.")
    repo = arguments.get("repo", Path.cwd())
    base = arguments.get("base")
    if not isinstance(repo, str | Path) or not isinstance(base, str | None):
        return _tool_error("repo must be a string path and base must be a string revision.")
    try:
        snapshots = scan(Path(repo), base)
        report = findings(Path(repo), snapshots)
    except GitError as error:
        return _tool_error(str(error))
    structured = {
        "worktrees": [
            {
                "path": str(snapshot.path),
                "branch": snapshot.branch,
                "changedFiles": snapshot.changed_files,
                "changedSymbols": sorted(snapshot.changed_symbols),
            }
            for snapshot in snapshots
        ],
        "findings": [finding.to_dict() for finding in report],
        "mergeOrder": merge_plan(snapshots, report).to_dict(),
    }
    summary = f"Collision Radar found {len(report)} risk signal(s) across {len(snapshots)} worktree(s)."
    return {"content": [{"type": "text", "text": summary}], "structuredContent": structured}


def _tool_error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def _error(identifier: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": identifier, "error": {"code": code, "message": message}}


if __name__ == "__main__":
    raise SystemExit(main())
