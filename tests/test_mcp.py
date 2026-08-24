import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from collision_radar.mcp import handle_request


class McpTests(unittest.TestCase):
    def test_initialize_and_tool_list(self):
        initialized = handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual("2025-06-18", initialized["result"]["protocolVersion"])

        tools = handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual("collision_radar_status", tools["result"]["tools"][0]["name"])

    def test_unknown_tool_returns_tool_error(self):
        response = handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "not_a_radar_tool", "arguments": {}},
        })
        self.assertTrue(response["result"]["isError"])

    def test_status_tool_returns_structured_report(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            repository = Path(temporary) / "repo"
            repository.mkdir()
            subprocess.run(["git", "-C", str(repository), "init"], check=True, capture_output=True, text=True)
            response = handle_request({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "collision_radar_status", "arguments": {"repo": str(repository)}},
            })
        result = response["result"]
        self.assertFalse(result.get("isError", False))
        self.assertIn("worktrees", result["structuredContent"])

    def test_status_tool_accepts_a_base_and_rejects_unknown_arguments(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temporary:
            repository = Path(temporary) / "repo"
            repository.mkdir()
            for command in (["init", "-b", "main"], ["commit", "--allow-empty", "-m", "base"]):
                subprocess.run(
                    ["git", "-C", str(repository), "-c", "user.email=r@e.test", "-c", "user.name=R", *command],
                    check=True, capture_output=True, text=True,
                )
            accepted = self._call({"repo": str(repository), "base": "main"})
            unknown = self._call({"repo": str(repository), "branch": "main"})
            missing = self._call({"repo": str(repository), "base": "no-such-revision"})
        self.assertFalse(accepted.get("isError", False))
        self.assertTrue(unknown["isError"])
        self.assertTrue(missing["isError"])
        self.assertIn("does not name a commit", missing["content"][0]["text"])

    def _call(self, arguments):
        response = handle_request({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "collision_radar_status", "arguments": arguments},
        })
        return response["result"]

    def test_stdio_server_returns_json_rpc_response(self):
        process = subprocess.Popen(
            [sys.executable, "-m", "collision_radar.mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            process.stdin.write('{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n')
            process.stdin.flush()
            response = json.loads(process.stdout.readline())
            self.assertEqual("collision_radar_status", response["result"]["tools"][0]["name"])
        finally:
            process.stdin.close()
            process.terminate()
            process.wait(timeout=5)
            process.stdout.close()
