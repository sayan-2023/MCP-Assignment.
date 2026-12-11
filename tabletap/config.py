"""Application configuration and fixed seed tenants."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BOOKING_DURATION_HOURS = 2


@dataclass(frozen=True)
class SeedTenant:
    """Default restaurant provisioned on initial startup."""

    tenant_id: str
    name: str
    token: str


DEFAULT_SEED_TENANTS: tuple[SeedTenant, ...] = (
    SeedTenant(
        tenant_id="bistro_aurora",
        name="Bistro Aurora",
        token="tok_bistro_aurora_001",
    ),
    SeedTenant(
        tenant_id="trattoria_sol",
        name="Trattoria Sol",
        token="tok_trattoria_sol_002",
    ),
)


@dataclass(frozen=True)
class Settings:
    """Runtime settings for storage paths and authentication."""

    data_dir: Path
    admin_token: str
    booking_duration_hours: int = BOOKING_DURATION_HOURS
    seed_tenants: tuple[SeedTenant, ...] = DEFAULT_SEED_TENANTS

    @property
    def registry_db_path(self) -> Path:
        return self.data_dir / "registry.db"

    @property
    def schemas_dir(self) -> Path:
        return self.data_dir / "schemas"

    @property
    def archive_dir(self) -> Path:
        return self.data_dir / "archive"

    @classmethod
    def from_env(cls, data_dir: Path | None = None) -> Settings:
        """Build settings from environment variables with sensible defaults."""
        resolved_dir = data_dir or Path(
            os.environ.get("TABLETAP_DATA_DIR", str(Path.cwd() / "data"))
        )
        admin_token = os.environ.get("TABLETAP_ADMIN_TOKEN", "tok_admin_tabletap")
        return cls(data_dir=resolved_dir, admin_token=admin_token)
