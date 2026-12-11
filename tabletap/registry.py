"""Control-plane tenant registry mapping caller tokens to isolated schemas."""

from __future__ import annotations

import secrets
import shutil
import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from tabletap.bookings import BookingStore
from tabletap.config import Settings
from tabletap.db import (
    hash_token,
    init_wal_mode,
    open_sqlite,
    safe_schema_path,
    schema_name_for_tenant,
    validate_identifier,
)

REGISTRY_DDL = """
CREATE TABLE IF NOT EXISTS tenants (
    tenant_id      TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    schema_name    TEXT NOT NULL UNIQUE,
    token_hash     TEXT NOT NULL UNIQUE,
    status         TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'offboarded')),
    created_at     TEXT NOT NULL,
    offboarded_at  TEXT
);

CREATE INDEX IF NOT EXISTS idx_tenants_token_active
    ON tenants (token_hash, status);
"""


class RegistryError(Exception):
    """Base exception for tenant registry operations."""


class TenantAlreadyExistsError(RegistryError):
    """Raised when tenant_id or token collides with an existing tenant."""


class TenantNotFoundError(RegistryError):
    """Raised when a tenant cannot be located."""


@dataclass(frozen=True)
class TenantContext:
    """Authenticated tenant identity bound to a single request."""

    tenant_id: str
    name: str
    schema_name: str


@dataclass(frozen=True)
class TenantInfo:
    """Public metadata for a tenant in the registry."""

    tenant_id: str
    name: str
    schema_name: str
    status: str
    created_at: str
    offboarded_at: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "tenant_id": self.tenant_id,
            "name": self.name,
            "schema_name": self.schema_name,
            "status": self.status,
            "created_at": self.created_at,
            "offboarded_at": self.offboarded_at,
        }


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cleanup_sqlite_files(db_path: Path) -> None:
    """Remove a SQLite DB file and any sibling WAL/SHM files."""
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}")
        if candidate.exists():
            candidate.unlink()


class TenantRegistry:
    """Manages tenant provisioning, token resolution, and offboarding."""

    def __init__(self, settings: Settings, booking_store: BookingStore) -> None:
        self._settings = settings
        self._booking_store = booking_store
        self._lock = threading.Lock()

    def initialize(self) -> None:
        """Initialize control-plane DB, directories, and default seed tenants."""
        self._settings.data_dir.mkdir(parents=True, exist_ok=True)
        self._settings.schemas_dir.mkdir(parents=True, exist_ok=True)
        self._settings.archive_dir.mkdir(parents=True, exist_ok=True)

        init_wal_mode(self._settings.registry_db_path)
        with open_sqlite(self._settings.registry_db_path) as conn:
            conn.executescript(REGISTRY_DDL)

        for seed in self._settings.seed_tenants:
            self._seed_if_absent(seed.tenant_id, seed.name, seed.token)

    def _seed_if_absent(self, tenant_id: str, name: str, token: str) -> None:
        with self._lock, open_sqlite(self._settings.registry_db_path) as conn:
            existing = conn.execute(
                "SELECT 1 FROM tenants WHERE tenant_id = ?", (tenant_id,)
            ).fetchone()
            if existing is not None:
                return
        try:
            self.add_tenant(tenant_id=tenant_id, name=name, token=token)
        except TenantAlreadyExistsError:
            pass

    def resolve_token(self, token: str) -> TenantContext | None:
        """Resolve a bearer token directly from registry.db (no stale cache)."""
        if not token:
            return None
        digest = hash_token(token)
        with open_sqlite(self._settings.registry_db_path) as conn:
            row = conn.execute(
                """
                SELECT tenant_id, name, schema_name
                FROM tenants
                WHERE token_hash = ? AND status = 'active'
                """,
                (digest,),
            ).fetchone()
        if row is None:
            return None
        return TenantContext(
            tenant_id=row["tenant_id"],
            name=row["name"],
            schema_name=row["schema_name"],
        )

    def list_tenants(self) -> list[TenantInfo]:
        """Return metadata for all registered tenants."""
        with open_sqlite(self._settings.registry_db_path) as conn:
            rows = conn.execute(
                """
                SELECT tenant_id, name, schema_name, status, created_at, offboarded_at
                FROM tenants
                ORDER BY created_at ASC, tenant_id ASC
                """
            ).fetchall()
        return [
            TenantInfo(
                tenant_id=r["tenant_id"],
                name=r["name"],
                schema_name=r["schema_name"],
                status=r["status"],
                created_at=r["created_at"],
                offboarded_at=r["offboarded_at"],
            )
            for r in rows
        ]

    def add_tenant(
        self, tenant_id: str, name: str, token: str | None = None
    ) -> tuple[TenantInfo, str]:
        """Provision a new tenant schema and register its token live (no restart)."""
        clean_id = validate_identifier(tenant_id.strip(), "tenant_id")
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Restaurant name must not be empty.")

        raw_token = token.strip() if token else f"tok_{clean_id}_{secrets.token_hex(8)}"
        if not raw_token:
            raise ValueError("Token must not be empty.")

        schema_name = schema_name_for_tenant(clean_id)
        digest = hash_token(raw_token)
        now_iso = _utc_now()

        with self._lock:
            schema_path = safe_schema_path(self._settings.schemas_dir, schema_name)
            existed_before = schema_path.exists()

            with open_sqlite(self._settings.registry_db_path) as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    dup = conn.execute(
                        "SELECT tenant_id FROM tenants WHERE tenant_id = ? OR token_hash = ?",
                        (clean_id, digest),
                    ).fetchone()
                    if dup is not None:
                        raise TenantAlreadyExistsError(
                            f"Tenant '{clean_id}' or token already exists."
                        )

                    # Initialize isolated schema DB before committing registry entry.
                    self._booking_store.init_schema(schema_name)

                    conn.execute(
                        """
                        INSERT INTO tenants (
                            tenant_id, name, schema_name, token_hash, status, created_at
                        ) VALUES (?, ?, ?, ?, 'active', ?)
                        """,
                        (clean_id, clean_name, schema_name, digest, now_iso),
                    )
                    conn.execute("COMMIT;")
                except sqlite3.IntegrityError as exc:
                    conn.execute("ROLLBACK;")
                    if not existed_before:
                        _cleanup_sqlite_files(schema_path)
                    raise TenantAlreadyExistsError(
                        f"Tenant '{clean_id}' or token already exists."
                    ) from exc
                except Exception:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK;")
                    if not existed_before:
                        _cleanup_sqlite_files(schema_path)
                    raise

        return (
            TenantInfo(
                tenant_id=clean_id,
                name=clean_name,
                schema_name=schema_name,
                status="active",
                created_at=now_iso,
            ),
            raw_token,
        )

    def offboard_tenant(self, tenant_id: str, purge: bool = False) -> TenantInfo:
        """Revoke tenant access and either archive (default) or purge its schema DB."""
        clean_id = validate_identifier(tenant_id.strip(), "tenant_id")
        now_iso = _utc_now()

        with self._lock, open_sqlite(self._settings.registry_db_path) as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    """
                    SELECT tenant_id, name, schema_name, status, created_at, offboarded_at
                    FROM tenants
                    WHERE tenant_id = ?
                    """,
                    (clean_id,),
                ).fetchone()
                if row is None:
                    raise TenantNotFoundError(f"Tenant '{clean_id}' was not found.")

                schema_name = row["schema_name"]
                offboarded_at = row["offboarded_at"] or now_iso

                if row["status"] != "offboarded":
                    conn.execute(
                        """
                        UPDATE tenants
                        SET status = 'offboarded', offboarded_at = ?
                        WHERE tenant_id = ?
                        """,
                        (offboarded_at, clean_id),
                    )
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise

            schema_path = safe_schema_path(self._settings.schemas_dir, schema_name)
            if schema_path.exists():
                # Checkpoint WAL into main DB file so archive/delete is clean and complete.
                with open_sqlite(schema_path) as s_conn:
                    s_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")

                if not purge:
                    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                    archive_path = self._settings.archive_dir / f"{schema_name}_{stamp}.db"
                    shutil.copy2(schema_path, archive_path)
                _cleanup_sqlite_files(schema_path)

            if purge:
                for archived in self._settings.archive_dir.glob(f"{schema_name}_*.db"):
                    archived.unlink(missing_ok=True)

        return TenantInfo(
            tenant_id=row["tenant_id"],
            name=row["name"],
            schema_name=schema_name,
            status="offboarded",
            created_at=row["created_at"],
            offboarded_at=offboarded_at,
        )
