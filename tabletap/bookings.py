"""Per-tenant schema booking store with atomic double-booking prevention."""

from __future__ import annotations

import secrets
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tabletap.db import init_wal_mode, open_sqlite, safe_schema_path

SCHEMA_DDL = """
CREATE TABLE IF NOT EXISTS bookings (
    booking_id  TEXT PRIMARY KEY,
    table_id    TEXT NOT NULL,
    guest_name  TEXT NOT NULL,
    party_size  INTEGER NOT NULL CHECK (party_size > 0),
    starts_at   TEXT NOT NULL,
    ends_at     TEXT NOT NULL,
    start_ts    INTEGER NOT NULL,
    end_ts      INTEGER NOT NULL,
    status      TEXT NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed', 'cancelled')),
    created_at  TEXT NOT NULL,
    cancelled_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_bookings_active_window
    ON bookings (table_id, status, start_ts, end_ts);

CREATE INDEX IF NOT EXISTS idx_bookings_start_ts
    ON bookings (status, start_ts);

CREATE TRIGGER IF NOT EXISTS prevent_overlapping_booking
BEFORE INSERT ON bookings
WHEN NEW.status = 'confirmed'
BEGIN
    SELECT RAISE(ABORT, 'OVERLAPPING_BOOKING')
    WHERE EXISTS (
        SELECT 1 FROM bookings
        WHERE table_id = NEW.table_id
          AND status = 'confirmed'
          AND start_ts < NEW.end_ts
          AND end_ts > NEW.start_ts
    );
END;
"""


class BookingError(Exception):
    """Base error for booking domain failures."""


class BookingValidationError(BookingError):
    """Raised when booking input arguments are invalid."""


class BookingConflictError(BookingError):
    """Raised when a booking overlaps an existing confirmed booking."""


class BookingNotFoundError(BookingError):
    """Raised when a booking does not exist in the caller's schema."""


@dataclass(frozen=True)
class BookingRecord:
    """Serialized booking representation."""

    booking_id: str
    table_id: str
    guest_name: str
    party_size: int
    starts_at: str
    ends_at: str
    status: str
    created_at: str
    cancelled_at: str | None = None

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "booking_id": self.booking_id,
            "table_id": self.table_id,
            "guest_name": self.guest_name,
            "party_size": self.party_size,
            "starts_at": self.starts_at,
            "ends_at": self.ends_at,
            "status": self.status,
            "created_at": self.created_at,
        }
        if self.cancelled_at is not None:
            data["cancelled_at"] = self.cancelled_at
        return data


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_starts_at(raw: str) -> datetime:
    if not isinstance(raw, str) or not raw.strip() or ("T" not in raw and " " not in raw):
        raise BookingValidationError(
            "starts_at must be an ISO-8601 datetime string (e.g. '2026-12-15T19:00:00Z')."
        )
    try:
        dt = datetime.fromisoformat(raw.strip())
    except ValueError as exc:
        raise BookingValidationError(f"Invalid starts_at datetime '{raw}': {exc}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_date_window(raw_date: str) -> tuple[int, int, str]:
    if not isinstance(raw_date, str) or len(raw_date.strip()) != 10:
        raise BookingValidationError("date must be in YYYY-MM-DD format.")
    try:
        parsed = datetime.strptime(raw_date.strip(), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise BookingValidationError(f"Invalid date '{raw_date}': expected YYYY-MM-DD.") from exc
    start_ts = int(parsed.timestamp())
    return start_ts, start_ts + 86400, parsed.strftime("%Y-%m-%d")


def _row_to_booking(row: sqlite3.Row) -> BookingRecord:
    return BookingRecord(
        booking_id=row["booking_id"],
        table_id=row["table_id"],
        guest_name=row["guest_name"],
        party_size=row["party_size"],
        starts_at=row["starts_at"],
        ends_at=row["ends_at"],
        status=row["status"],
        created_at=row["created_at"],
        cancelled_at=row["cancelled_at"],
    )


class BookingStore:
    """Executes booking operations strictly inside a single tenant's schema DB."""

    def __init__(self, schemas_dir: Path, booking_duration_hours: int = 2) -> None:
        self._schemas_dir = schemas_dir
        self._duration = timedelta(hours=booking_duration_hours)
        self._locks_guard = threading.Lock()
        self._schema_locks: dict[str, threading.Lock] = {}

    def _lock_for(self, schema_name: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._schema_locks.get(schema_name)
            if lock is None:
                lock = threading.Lock()
                self._schema_locks[schema_name] = lock
            return lock

    def _schema_db(self, schema_name: str) -> Path:
        return safe_schema_path(self._schemas_dir, schema_name)

    def init_schema(self, schema_name: str) -> Path:
        """Create and initialize an isolated SQLite database file for one restaurant."""
        self._schemas_dir.mkdir(parents=True, exist_ok=True)
        db_path = self._schema_db(schema_name)
        init_wal_mode(db_path)
        with open_sqlite(db_path) as conn:
            conn.executescript(SCHEMA_DDL)
        return db_path

    def list_bookings(self, schema_name: str, date: str) -> list[BookingRecord]:
        """List all confirmed bookings starting on `date` (UTC) for one tenant schema."""
        day_start_ts, day_end_ts, _ = _parse_date_window(date)
        db_path = self._schema_db(schema_name)
        with open_sqlite(db_path) as conn:
            rows = conn.execute(
                """
                SELECT booking_id, table_id, guest_name, party_size,
                       starts_at, ends_at, status, created_at, cancelled_at
                FROM bookings
                WHERE status = 'confirmed'
                  AND start_ts >= ?
                  AND start_ts < ?
                ORDER BY start_ts ASC, table_id ASC
                """,
                (day_start_ts, day_end_ts),
            ).fetchall()
        return [_row_to_booking(row) for row in rows]

    def create_booking(
        self,
        schema_name: str,
        *,
        table_id: str,
        guest_name: str,
        party_size: int,
        starts_at: str,
    ) -> BookingRecord:
        """Atomically reserve a 2-hour slot on `table_id` inside the tenant schema."""
        if not isinstance(table_id, str) or not table_id.strip():
            raise BookingValidationError("table_id must be a non-empty string.")
        if not isinstance(guest_name, str) or not guest_name.strip():
            raise BookingValidationError("guest_name must be a non-empty string.")
        if isinstance(party_size, bool) or not isinstance(party_size, int) or party_size <= 0:
            raise BookingValidationError("party_size must be a positive integer.")

        clean_table = table_id.strip()
        clean_guest = guest_name.strip()
        start_dt = _parse_starts_at(starts_at)
        end_dt = start_dt + self._duration
        start_ts = int(start_dt.timestamp())
        end_ts = int(end_dt.timestamp())
        starts_iso = _format_utc(start_dt)
        ends_iso = _format_utc(end_dt)
        now_iso = _format_utc(datetime.now(timezone.utc))
        booking_id = f"bk_{secrets.token_hex(6)}"

        db_path = self._schema_db(schema_name)
        lock = self._lock_for(schema_name)

        # Serialize writers per tenant in-process and across connections via BEGIN IMMEDIATE.
        with lock, open_sqlite(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conflict = conn.execute(
                    """
                    SELECT booking_id, starts_at, ends_at
                    FROM bookings
                    WHERE table_id = ?
                      AND status = 'confirmed'
                      AND start_ts < ?
                      AND end_ts > ?
                    LIMIT 1
                    """,
                    (clean_table, end_ts, start_ts),
                ).fetchone()
                if conflict is not None:
                    raise BookingConflictError(
                        f"Table '{clean_table}' is already booked from "
                        f"{conflict['starts_at']} to {conflict['ends_at']} "
                        f"(booking {conflict['booking_id']})."
                    )

                conn.execute(
                    """
                    INSERT INTO bookings (
                        booking_id, table_id, guest_name, party_size,
                        starts_at, ends_at, start_ts, end_ts, status, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'confirmed', ?)
                    """,
                    (
                        booking_id,
                        clean_table,
                        clean_guest,
                        party_size,
                        starts_iso,
                        ends_iso,
                        start_ts,
                        end_ts,
                        now_iso,
                    ),
                )
                conn.execute("COMMIT;")
            except sqlite3.IntegrityError as exc:
                conn.execute("ROLLBACK;")
                if "OVERLAPPING_BOOKING" in str(exc):
                    raise BookingConflictError(
                        f"Table '{clean_table}' already has an overlapping booking."
                    ) from exc
                raise
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

        return BookingRecord(
            booking_id=booking_id,
            table_id=clean_table,
            guest_name=clean_guest,
            party_size=party_size,
            starts_at=starts_iso,
            ends_at=ends_iso,
            status="confirmed",
            created_at=now_iso,
        )

    def cancel_booking(self, schema_name: str, booking_id: str) -> BookingRecord:
        """Cancel a booking in the tenant's schema, freeing its time window."""
        if not isinstance(booking_id, str) or not booking_id.strip():
            raise BookingValidationError("booking_id must be a non-empty string.")
        clean_id = booking_id.strip()
        now_iso = _format_utc(datetime.now(timezone.utc))

        db_path = self._schema_db(schema_name)
        lock = self._lock_for(schema_name)

        with lock, open_sqlite(db_path) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    """
                    SELECT booking_id, table_id, guest_name, party_size,
                           starts_at, ends_at, status, created_at, cancelled_at
                    FROM bookings
                    WHERE booking_id = ?
                    """,
                    (clean_id,),
                ).fetchone()
                if row is None:
                    raise BookingNotFoundError(f"Booking '{clean_id}' was not found.")
                if row["status"] == "cancelled":
                    raise BookingValidationError(
                        f"Booking '{clean_id}' is already cancelled."
                    )

                conn.execute(
                    """
                    UPDATE bookings
                    SET status = 'cancelled', cancelled_at = ?
                    WHERE booking_id = ?
                    """,
                    (now_iso, clean_id),
                )
                updated = conn.execute(
                    """
                    SELECT booking_id, table_id, guest_name, party_size,
                           starts_at, ends_at, status, created_at, cancelled_at
                    FROM bookings
                    WHERE booking_id = ?
                    """,
                    (clean_id,),
                ).fetchone()
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

        return _row_to_booking(updated)
