# Architectural & Design Decisions

This document records the key engineering decisions made for **TableTap**, especially for requirements intentionally left open in the specification.

---

## 1. Tenant Storage & Schema Isolation ("One schema per restaurant")

**Decision:** Each restaurant is stored in its own dedicated SQLite database schema file (`data/schemas/tenant_<tenant_id>.db`), completely separate from the control-plane catalog (`data/registry.db`).

**Rationale:**
- In SQLite, each `.db` file is a self-contained schema (`main`). On every MCP request, the server resolves the caller's token to a single `schema_name`, opens a fresh SQLite connection to **only** `data/schemas/<schema_name>.db`, and runs queries that do not even take a `tenant_id` parameter.
- Because no other restaurant's database file is opened or `ATTACH`ed on that connection, cross-tenant data leakage is physically impossible—even if a bug existed in a SQL `WHERE` clause.
- Keeps deployment zero-dependency (Python stdlib `sqlite3`, no external DB daemon required).

**Production Migration Path:** The `BookingStore` boundary maps 1:1 to PostgreSQL schemas (`CREATE SCHEMA tenant_<id>` + `SET LOCAL search_path TO tenant_<id>` + `EXCLUDE USING gist` constraint on `(table_id WITH =, tstzrange(starts_at, ends_at, '[)') WITH &&)`).

---

## 2. What Happens to a Restaurant's Data When It Leaves (Offboarding)

**Decision:** **Two-phase soft-offboard with cold archive by default, plus optional immediate hard purge.**

When a restaurant leaves (`DELETE /admin/tenants/{tenant_id}`):
1. **Immediate Access Revocation:** Its record in `registry.db` is marked `status = 'offboarded'` with an `offboarded_at` UTC timestamp. Every subsequent `/mcp` request using that token fails immediately with `401 Unauthorized`.
2. **Cold Archive (Default, `purge=false`):** The SQLite WAL is checkpointed (`PRAGMA wal_checkpoint(TRUNCATE)`) so the schema file is self-contained, copied to `data/archive/<schema_name>_<timestamp>.db`, and removed from active `data/schemas/`.
3. **Immediate Erasure (`purge=true`):** When a restaurant requests immediate GDPR / right-to-erasure deletion, both the active schema file and any archived snapshots are permanently unlinked.

**Trade-off:** Archiving by default prevents accidental irreversible data loss and preserves financial/audit records during a retention window while removing the tenant from the live operational path. Hard-purge remains one flag away when permanent deletion is legally required.

---

## 3. Double-Booking Prevention Under Parallel Requests

**Decision:** **Layered serialization + half-open interval overlap check + database trigger defense-in-depth.**

Every `create_booking` call enforces no-overlap across three layers:
1. **In-process per-schema `threading.Lock`:** Serializes concurrent threads/coroutines targeting the *same* restaurant without blocking *other* restaurants.
2. **SQLite `BEGIN IMMEDIATE` + `WAL` mode:** Acquires a database write lock *before* running the overlap `SELECT`, preventing classic TOCTOU races even across multiple processes. Readers (`list_bookings`) remain non-blocking under `WAL`.
3. **`BEFORE INSERT` Trigger (`prevent_overlapping_booking`):** Enforces the invariant inside the schema itself (`RAISE(ABORT, 'OVERLAPPING_BOOKING')`), so even raw SQL inserts cannot create a double booking.

**Interval Semantics:** Bookings use half-open intervals `[start_ts, end_ts)` where `end_ts = start_ts + 7200` (2 hours). Two bookings overlap iff `existing.start_ts < new.end_ts AND existing.end_ts > new.start_ts`. Back-to-back bookings (e.g., `18:00–20:00` and `20:00–22:00`) are explicitly allowed.

---

## 4. MCP Framework, Transport & Zero-Restart Tenant Onboarding

**Decision:** **Official `mcp` SDK (`MCPServer` / FastMCP v2) over stateless Streamable HTTP (`POST /mcp`) + dynamic `registry.db` lookup on every request.**

- Using `MCPServer` (`@mcp.tool()`) delegates JSON-RPC 2.0 framing, input schema validation, and Streamable HTTP / `stdio` transports to the official MCP SDK.
- An ASGI auth wrapper (`TenantAuthASGIApp`) resolves `Authorization: Bearer <token>` against `registry.db` (indexed on `(token_hash, status)`) on every request—with **zero in-memory tenant cache**—and binds the resolved `TenantContext` via `contextvars.ContextVar` for that request.
- `POST /admin/tenants` (or `python -m tabletap.cli add-tenant ...`) initializes the new restaurant's schema DB (`bookings` table, indexes, and trigger) *before* committing the new row in `registry.db`, so newly added restaurants work immediately and offboarded restaurants are revoked immediately without restarting the server.

---

## 5. Authentication & Token Storage

**Decision:**
- Caller tokens are passed via `Authorization: Bearer <token>` (or `X-Tenant-Token`).
- Tokens are stored in `registry.db` only as **SHA-256 hashes** (`token_hash`), so a database dump does not expose raw bearer secrets.
- Two fixed seed restaurants are provisioned idempotently on first boot (`bistro_aurora` and `trattoria_sol`).
- Tenant provisioning/offboarding (`/admin/tenants`) requires a separate `TABLETAP_ADMIN_TOKEN` verified with `hmac.compare_digest` so a restaurant token can never provision or inspect other tenants.

---

## 6. Booking Domain Conventions

- **No pre-seeded `tables` foreign key:** Any non-empty `table_id` (e.g., `"T1"`, `"patio-3"`) is accepted so dynamic restaurants and AI callers work immediately without a separate table-setup tool.
- **Timezone normalization:** `starts_at` accepts any ISO-8601 datetime (naive timestamps default to UTC) and is normalized to UTC (`...Z`) with integer Unix timestamps (`start_ts`, `end_ts`) for exact overlap math. `list_bookings(date)` returns confirmed bookings starting on that UTC calendar day (`YYYY-MM-DD`).
- **Soft cancellation:** `cancel_booking(booking_id)` marks `status = 'cancelled'` and records `cancelled_at`. This frees the table/time window immediately while preserving reservation history for auditability.
