"""SQLite connection helpers and tenant schema identifier validation."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

TENANT_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,48}$")


def validate_identifier(value: str, label: str = "identifier") -> str:
    """Ensure a tenant or schema identifier is safe and normalized."""
    if not isinstance(value, str) or not TENANT_ID_PATTERN.fullmatch(value):
        raise ValueError(
            f"Invalid {label} '{value}': must match ^[a-z][a-z0-9_]{{1,48}}$"
        )
    return value


def schema_name_for_tenant(tenant_id: str) -> str:
    """Derive a deterministic, validated SQLite schema name for a tenant."""
    return f"tenant_{validate_identifier(tenant_id, 'tenant_id')}"


def hash_token(token: str) -> str:
    """Hash a bearer token with SHA-256 for storage and constant-structure lookup."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def safe_schema_path(schemas_dir: Path, schema_name: str) -> Path:
    """Resolve a tenant schema DB path and guard against path traversal."""
    validate_identifier(schema_name, "schema_name")
    base = schemas_dir.resolve()
    target = (base / f"{schema_name}.db").resolve()
    if target.parent != base:
        raise ValueError(f"Unsafe schema path for '{schema_name}'")
    return target


@contextmanager
def open_sqlite(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Open an isolated SQLite connection with manual transaction control."""
    conn = sqlite3.connect(
        str(db_path),
        timeout=5.0,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        yield conn
    finally:
        conn.close()


def init_wal_mode(db_path: Path) -> None:
    """Enable WAL journaling once when creating a database file."""
    with open_sqlite(db_path) as conn:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
