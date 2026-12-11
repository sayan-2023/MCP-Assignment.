"""End-to-end live demo verifying isolation, parallel safety, dynamic onboarding, and offboarding."""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

AURORA_TOKEN = "tok_bistro_aurora_001"
SOL_TOKEN = "tok_trattoria_sol_002"
ADMIN_TOKEN = "tok_admin_tabletap"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _wait_for_server(client: httpx.AsyncClient, url: str) -> None:
    for _ in range(40):
        try:
            resp = await client.get(f"{url}/health")
            if resp.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        await asyncio.sleep(0.1)
    raise RuntimeError("Server did not become healthy in time.")


async def _mcp(
    client: httpx.AsyncClient, base_url: str, token: str, tool: str, arguments: dict
) -> dict:
    resp = await client.post(
        f"{base_url}/mcp",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
    )
    resp.raise_for_status()
    return resp.json()["result"]


async def run_demo() -> None:
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"

    with tempfile.TemporaryDirectory() as tmp:
        env = os.environ.copy()
        env["TABLETAP_DATA_DIR"] = tmp
        env["TABLETAP_ADMIN_TOKEN"] = ADMIN_TOKEN

        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "tabletap.cli",
                "serve",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                await _wait_for_server(client, base_url)
                print(f"[1] Live server running at {base_url}")

                # 1. Tenant isolation
                res_a = await _mcp(
                    client,
                    base_url,
                    AURORA_TOKEN,
                    "create_booking",
                    {
                        "table_id": "T1",
                        "guest_name": "Alice",
                        "party_size": 4,
                        "starts_at": "2026-12-15T19:00:00Z",
                    },
                )
                booking_id = res_a["structuredContent"]["booking"]["booking_id"]
                print(f"[2] Bistro Aurora created booking {booking_id} on T1 (19:00-21:00)")

                sol_list = await _mcp(
                    client, base_url, SOL_TOKEN, "list_bookings", {"date": "2026-12-15"}
                )
                assert sol_list["structuredContent"]["bookings"] == []
                print("[3] Trattoria Sol sees 0 bookings on 2026-12-15 (strict isolation)")

                cross_cancel = await _mcp(
                    client, base_url, SOL_TOKEN, "cancel_booking", {"booking_id": booking_id}
                )
                assert cross_cancel["isError"] is True
                print("[4] Trattoria Sol cannot cancel Bistro Aurora's booking")

                # 2. Parallel double-booking race test (10 concurrent requests)
                results = await asyncio.gather(
                    *(
                        _mcp(
                            client,
                            base_url,
                            AURORA_TOKEN,
                            "create_booking",
                            {
                                "table_id": "T2",
                                "guest_name": f"Concurrent-{i}",
                                "party_size": 2,
                                "starts_at": "2026-12-15T20:00:00Z",
                            },
                        )
                        for i in range(10)
                    )
                )
                wins = sum(1 for r in results if not r["isError"])
                conflicts = sum(1 for r in results if r["isError"])
                assert wins == 1 and conflicts == 9
                print(f"[5] Parallel race (10 requests on T2): {wins} succeeded, {conflicts} blocked")

                # 3. Dynamic restaurant added without restarting server
                add_resp = await client.post(
                    f"{base_url}/admin/tenants",
                    headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
                    json={
                        "tenant_id": "sushi_zen",
                        "name": "Sushi Zen",
                        "token": "tok_sushi_zen_003",
                    },
                )
                assert add_resp.status_code == 201
                zen_book = await _mcp(
                    client,
                    base_url,
                    "tok_sushi_zen_003",
                    "create_booking",
                    {
                        "table_id": "T1",
                        "guest_name": "Kenji",
                        "party_size": 2,
                        "starts_at": "2026-12-15T19:00:00Z",
                    },
                )
                assert not zen_book["isError"]
                print("[6] Added 'Sushi Zen' live without restart and booked T1 successfully")

                # 4. Offboard restaurant (archive + revoke)
                off_resp = await client.delete(
                    f"{base_url}/admin/tenants/sushi_zen",
                    headers={"Authorization": f"Bearer {ADMIN_TOKEN}"},
                )
                assert off_resp.status_code == 200
                denied = await client.post(
                    f"{base_url}/mcp",
                    headers={"Authorization": "Bearer tok_sushi_zen_003"},
                    json={"jsonrpc": "2.0", "id": 9, "method": "tools/list", "params": {}},
                )
                assert denied.status_code == 401
                archives = list((Path(tmp) / "archive").glob("tenant_sushi_zen_*.db"))
                assert len(archives) == 1
                print(f"[7] Offboarded 'Sushi Zen': token revoked (401), schema archived -> {archives[0].name}")
                print("\nAll end-to-end checks passed!")
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    start = time.perf_counter()
    asyncio.run(run_demo())
    print(f"Elapsed: {time.perf_counter() - start:.2f}s")
