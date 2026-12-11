"""Tests verifying double-booking prevention under parallel requests and edge overlaps."""

from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import httpx

from tabletap.app import create_app
from tabletap.bookings import BookingConflictError, BookingStore
from tabletap.config import Settings

AURORA_TOKEN = "tok_bistro_aurora_001"


class ConcurrencyAndOverlapTests(unittest.IsolatedAsyncioTestCase):
    async def test_parallel_http_requests_never_double_book(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            settings = Settings(data_dir=Path(tmp), admin_token="tok_admin_test")
            app = create_app(settings)

            async with app.router.lifespan_context(app):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(
                    transport=transport, base_url="http://testserver"
                ) as client:

                    async def attempt(i: int) -> dict:
                        resp = await client.post(
                            "/mcp",
                            headers={"Authorization": f"Bearer {AURORA_TOKEN}"},
                            json={
                                "jsonrpc": "2.0",
                                "id": i,
                                "method": "tools/call",
                                "params": {
                                    "name": "create_booking",
                                    "arguments": {
                                        "table_id": "T1",
                                        "guest_name": f"Guest-{i}",
                                        "party_size": 2,
                                        "starts_at": "2026-12-20T19:00:00Z",
                                    },
                                },
                            },
                        )
                        self.assertEqual(resp.status_code, 200)
                        return resp.json()["result"]

                    results = await asyncio.gather(*(attempt(i) for i in range(20)))

            successes = [r for r in results if not r["isError"]]
            failures = [r for r in results if r["isError"]]
            self.assertEqual(len(successes), 1)
            self.assertEqual(len(failures), 19)

    def test_multithreaded_barrier_race_never_double_books(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = BookingStore(schemas_dir=Path(tmp))
            store.init_schema("tenant_race")

            workers = 16
            barrier = threading.Barrier(workers)

            def attempt(i: int) -> bool:
                barrier.wait(timeout=5.0)
                try:
                    store.create_booking(
                        "tenant_race",
                        table_id="T7",
                        guest_name=f"Thread-{i}",
                        party_size=4,
                        starts_at="2026-12-21T18:30:00Z",
                    )
                    return True
                except BookingConflictError:
                    return False

            with ThreadPoolExecutor(max_workers=workers) as pool:
                outcomes = list(pool.map(attempt, range(workers)))

            self.assertEqual(sum(outcomes), 1)
            self.assertEqual(len(store.list_bookings("tenant_race", "2026-12-21")), 1)

    def test_overlap_boundaries_and_cancellation_free_slot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = BookingStore(schemas_dir=Path(tmp))
            store.init_schema("tenant_bounds")

            # Existing booking: 18:00 - 20:00 UTC.
            created = store.create_booking(
                "tenant_bounds",
                table_id="T2",
                guest_name="Base Guest",
                party_size=2,
                starts_at="2026-12-22T18:00:00Z",
            )
            self.assertEqual(created.ends_at, "2026-12-22T20:00:00Z")

            # Overlapping starts must fail: 17:00 (17-19), 19:00 (19-21), 18:30 (18:30-20:30).
            for bad_start in (
                "2026-12-22T17:00:00Z",
                "2026-12-22T18:00:00Z",
                "2026-12-22T18:30:00Z",
                "2026-12-22T19:59:59Z",
            ):
                with self.assertRaises(BookingConflictError):
                    store.create_booking(
                        "tenant_bounds",
                        table_id="T2",
                        guest_name="Overlap",
                        party_size=2,
                        starts_at=bad_start,
                    )

            # Back-to-back boundaries must succeed: 16:00-18:00 and 20:00-22:00.
            before = store.create_booking(
                "tenant_bounds",
                table_id="T2",
                guest_name="Before",
                party_size=2,
                starts_at="2026-12-22T16:00:00Z",
            )
            after = store.create_booking(
                "tenant_bounds",
                table_id="T2",
                guest_name="After",
                party_size=2,
                starts_at="2026-12-22T20:00:00Z",
            )
            self.assertEqual(before.ends_at, "2026-12-22T18:00:00Z")
            self.assertEqual(after.starts_at, "2026-12-22T20:00:00Z")

            # Database trigger blocks even raw SQL inserts that overlap.
            with closing(sqlite3.connect(Path(tmp) / "tenant_bounds.db")) as raw_conn:
                with self.assertRaises(sqlite3.IntegrityError):
                    raw_conn.execute(
                        """
                        INSERT INTO bookings (
                            booking_id, table_id, guest_name, party_size,
                            starts_at, ends_at, start_ts, end_ts, status, created_at
                        ) VALUES (
                            'bk_raw', 'T2', 'Bypass', 2,
                            '2026-12-22T19:00:00Z', '2026-12-22T21:00:00Z',
                            1797966000, 1797973200, 'confirmed', '2026-12-01T00:00:00Z'
                        )
                        """
                    )

            # Cancelling frees the 18:00-20:00 slot for a new guest.
            cancelled = store.cancel_booking("tenant_bounds", created.booking_id)
            self.assertEqual(cancelled.status, "cancelled")

            rebooked = store.create_booking(
                "tenant_bounds",
                table_id="T2",
                guest_name="Replacement",
                party_size=3,
                starts_at="2026-12-22T18:00:00Z",
            )
            self.assertEqual(rebooked.guest_name, "Replacement")


if __name__ == "__main__":
    unittest.main()
