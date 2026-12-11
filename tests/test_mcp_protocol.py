"""Tests for MCP Streamable HTTP & stdio protocol compliance with FastMCP (MCPServer)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from tabletap.app import create_app
from tabletap.config import Settings

AURORA_TOKEN = "tok_bistro_aurora_001"
INIT_PARAMS = {
    "protocolVersion": "2025-03-26",
    "capabilities": {},
    "clientInfo": {"name": "tabletap-test-client", "version": "1.0.0"},
}


class McpProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(data_dir=Path(self._tmp.name), admin_token="tok_admin_test")
        self.app = create_app(self.settings)
        self.client_cm = TestClient(self.app)
        self.client = self.client_cm.__enter__()

    def tearDown(self) -> None:
        self.client_cm.__exit__(None, None, None)
        self._tmp.cleanup()

    def _post_mcp(self, body: dict) -> tuple[int, dict | None]:
        resp = self.client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {AURORA_TOKEN}",
                "Accept": "application/json, text/event-stream",
            },
            json=body,
        )
        return resp.status_code, (resp.json() if resp.content else None)

    def test_mcp_lifecycle_and_tool_schemas(self) -> None:
        code, init = self._post_mcp(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INIT_PARAMS}
        )
        self.assertEqual(code, 200)
        self.assertEqual(init["result"]["serverInfo"]["name"], "tabletap-mcp")

        code, notif = self._post_mcp(
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
        )
        self.assertEqual(code, 202)
        self.assertIsNone(notif)

        code, tools = self._post_mcp(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
        )
        self.assertEqual(code, 200)
        names = [t["name"] for t in tools["result"]["tools"]]
        self.assertEqual(names, ["list_bookings", "create_booking", "cancel_booking"])

    def test_validation_and_jsonrpc_error_handling(self) -> None:
        # Invalid party_size (bool and <= 0) returns tool isError=True.
        for bad_party in (0, -3, True):
            _, res = self._post_mcp(
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "create_booking",
                        "arguments": {
                            "table_id": "T1",
                            "guest_name": "Bob",
                            "party_size": bad_party,
                            "starts_at": "2026-12-15T19:00:00Z",
                        },
                    },
                }
            )
            self.assertTrue(res["result"]["isError"])

        # Unknown tool -> MCPServer returns tool result with isError=True.
        _, unknown_tool = self._post_mcp(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "delete_all", "arguments": {}},
            }
        )
        self.assertTrue(unknown_tool["result"]["isError"])
        self.assertIn("unknown tool", unknown_tool["result"]["content"][0]["text"].lower())

        # Unknown method -> JSON-RPC -32601 (Method not found).
        _, unknown_method = self._post_mcp(
            {"jsonrpc": "2.0", "id": 12, "method": "resources/unsupported", "params": {}}
        )
        self.assertEqual(unknown_method["error"]["code"], -32601)

    def test_stdio_mode_roundtrip(self) -> None:
        with subprocess.Popen(
            [sys.executable, "-B", "-m", "tabletap.cli", "stdio", "--token", AURORA_TOKEN],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={"TABLETAP_DATA_DIR": str(self.settings.data_dir), "PATH": ""},
        ) as proc:
            try:
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INIT_PARAMS}) + "\n"
                )
                proc.stdin.flush()
                init_resp = json.loads(proc.stdout.readline())
                self.assertEqual(init_resp["id"], 1)

                proc.stdin.write(
                    json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}) + "\n"
                )
                proc.stdin.write(
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n"
                )
                proc.stdin.flush()
                tools_resp = json.loads(proc.stdout.readline())
                self.assertEqual(tools_resp["id"], 2)
                self.assertEqual(len(tools_resp["result"]["tools"]), 3)
            finally:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
