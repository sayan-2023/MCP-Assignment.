"""Tests verifying strict per-tenant schema isolation."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient

from tabletap.app import create_app
from tabletap.config import Settings

AURORA_TOKEN = "tok_bistro_aurora_001"
SOL_TOKEN = "tok_trattoria_sol_002"


def _mcp_call(client: TestClient, token: str, tool: str, arguments: dict) -> dict:
    resp = client.post(
        "/mcp",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["result"]


class TenantIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name)
        self.settings = Settings(data_dir=self.data_dir, admin_token="tok_admin_test")
        self.app = create_app(self.settings)
        self.client_cm = TestClient(self.app)
        self.client = self.client_cm.__enter__()

    def tearDown(self) -> None:
        self.client_cm.__exit__(None, None, None)
        self._tmp.cleanup()

    def test_each_restaurant_has_dedicated_schema_file(self) -> None:
        self.assertTrue((self.settings.schemas_dir / "tenant_bistro_aurora.db").exists())
        self.assertTrue((self.settings.schemas_dir / "tenant_trattoria_sol.db").exists())

    def test_bookings_are_strictly_isolated_between_restaurants(self) -> None:
        # Bistro Aurora books T1 at 19:00.
        aurora_create = _mcp_call(
            self.client,
            AURORA_TOKEN,
            "create_booking",
            {
                "table_id": "T1",
                "guest_name": "Alice",
                "party_size": 4,
                "starts_at": "2026-12-15T19:00:00Z",
            },
        )
        self.assertFalse(aurora_create["isError"])
        aurora_booking_id = aurora_create["structuredContent"]["booking"]["booking_id"]

        # Trattoria Sol sees zero bookings on the same date.
        sol_list = _mcp_call(
            self.client, SOL_TOKEN, "list_bookings", {"date": "2026-12-15"}
        )
        self.assertFalse(sol_list["isError"])
        self.assertEqual(sol_list["structuredContent"]["bookings"], [])

        # Trattoria Sol can book T1 at the exact same timestamp with zero conflict.
        sol_create = _mcp_call(
            self.client,
            SOL_TOKEN,
            "create_booking",
            {
                "table_id": "T1",
                "guest_name": "Marco",
                "party_size": 2,
                "starts_at": "2026-12-15T19:00:00Z",
            },
        )
        self.assertFalse(sol_create["isError"])

        # Trattoria Sol cannot cancel Bistro Aurora's booking.
        cross_cancel = _mcp_call(
            self.client,
            SOL_TOKEN,
            "cancel_booking",
            {"booking_id": aurora_booking_id},
        )
        self.assertTrue(cross_cancel["isError"])
        self.assertIn("not found", cross_cancel["content"][0]["text"].lower())

        # Bistro Aurora's booking remains intact.
        aurora_list = _mcp_call(
            self.client, AURORA_TOKEN, "list_bookings", {"date": "2026-12-15"}
        )
        bookings = aurora_list["structuredContent"]["bookings"]
        self.assertEqual(len(bookings), 1)
        self.assertEqual(bookings[0]["guest_name"], "Alice")

        # Verify physical DB schemas on disk contain only their own restaurant's guest.
        with closing(sqlite3.connect(self.settings.schemas_dir / "tenant_bistro_aurora.db")) as c1:
            guests1 = [r[0] for r in c1.execute("SELECT guest_name FROM bookings").fetchall()]
        with closing(sqlite3.connect(self.settings.schemas_dir / "tenant_trattoria_sol.db")) as c2:
            guests2 = [r[0] for r in c2.execute("SELECT guest_name FROM bookings").fetchall()]
        self.assertEqual(guests1, ["Alice"])
        self.assertEqual(guests2, ["Marco"])

    def test_missing_or_invalid_token_is_rejected(self) -> None:
        payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
        no_auth = self.client.post("/mcp", json=payload)
        self.assertEqual(no_auth.status_code, 401)

        bad_auth = self.client.post(
            "/mcp",
            headers={"Authorization": "Bearer tok_does_not_exist"},
            json=payload,
        )
        self.assertEqual(bad_auth.status_code, 401)


if __name__ == "__main__":
    unittest.main()
