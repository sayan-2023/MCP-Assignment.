"""Tests for live tenant provisioning and offboarding without server restart."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from tabletap.app import create_app
from tabletap.config import Settings

ADMIN_TOKEN = "tok_admin_test"


class DynamicTenantLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.settings = Settings(data_dir=Path(self._tmp.name), admin_token=ADMIN_TOKEN)
        self.app = create_app(self.settings)
        self.client_cm = TestClient(self.app)
        self.client = self.client_cm.__enter__()

    def tearDown(self) -> None:
        self.client_cm.__exit__(None, None, None)
        self._tmp.cleanup()

    def test_add_new_restaurant_without_restart_and_offboard(self) -> None:
        # Restaurant token cannot call admin endpoints.
        denied = self.client.post(
            "/admin/tenants",
            headers={"Authorization": "Bearer tok_bistro_aurora_001"},
            json={"tenant_id": "sushi_zen", "name": "Sushi Zen"},
        )
        self.assertEqual(denied.status_code, 401)

        # Provision 3rd restaurant live on the running server.
        created = self.client.post(
            "/admin/tenants",
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
            json={
                "tenant_id": "sushi_zen",
                "name": "Sushi Zen",
                "token": "tok_sushi_zen_003",
            },
        )
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(created.json()["token"], "tok_sushi_zen_003")
        self.assertTrue((self.settings.schemas_dir / "tenant_sushi_zen.db").exists())

        # Immediately use the new token on /mcp with zero server restart.
        book_resp = self.client.post(
            "/mcp",
            headers={"Authorization": "Bearer tok_sushi_zen_003"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "create_booking",
                    "arguments": {
                        "table_id": "counter-1",
                        "guest_name": "Kenji",
                        "party_size": 2,
                        "starts_at": "2026-12-24T20:00:00Z",
                    },
                },
            },
        )
        self.assertEqual(book_resp.status_code, 200)
        self.assertFalse(book_resp.json()["result"]["isError"])

        # Confirm Bistro Aurora cannot see Sushi Zen's booking.
        aurora_list = self.client.post(
            "/mcp",
            headers={"Authorization": "Bearer tok_bistro_aurora_001"},
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "list_bookings", "arguments": {"date": "2026-12-24"}},
            },
        )
        self.assertEqual(aurora_list.json()["result"]["structuredContent"]["bookings"], [])

        # Out-of-band registry addition (simulating CLI while server runs) also works live.
        self.app.state.registry.add_tenant(
            tenant_id="taco_lindo", name="Taco Lindo", token="tok_taco_lindo_004"
        )
        taco_list = self.client.post(
            "/mcp",
            headers={"Authorization": "Bearer tok_taco_lindo_004"},
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "list_bookings", "arguments": {"date": "2026-12-24"}},
            },
        )
        self.assertEqual(taco_list.status_code, 200)
        self.assertEqual(taco_list.json()["result"]["structuredContent"]["restaurant"], "Taco Lindo")

        # Offboard Sushi Zen (default: archive schema DB and revoke token immediately).
        offboard = self.client.delete(
            "/admin/tenants/sushi_zen",
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        self.assertEqual(offboard.status_code, 200)
        self.assertEqual(offboard.json()["data_action"], "archived")
        self.assertFalse((self.settings.schemas_dir / "tenant_sushi_zen.db").exists())
        archives = list(self.settings.archive_dir.glob("tenant_sushi_zen_*.db"))
        self.assertEqual(len(archives), 1)

        # Offboarded token is immediately rejected.
        rejected = self.client.post(
            "/mcp",
            headers={"Authorization": "Bearer tok_sushi_zen_003"},
            json={"jsonrpc": "2.0", "id": 4, "method": "tools/list", "params": {}},
        )
        self.assertEqual(rejected.status_code, 401)

        # Hard-purge removes both active schema and any archive.
        purged = self.client.delete(
            "/admin/tenants/taco_lindo?purge=true",
            headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
        )
        self.assertEqual(purged.status_code, 200)
        self.assertEqual(purged.json()["data_action"], "purged")
        self.assertFalse((self.settings.schemas_dir / "tenant_taco_lindo.db").exists())
        self.assertEqual(list(self.settings.archive_dir.glob("tenant_taco_lindo_*.db")), [])


if __name__ == "__main__":
    unittest.main()
