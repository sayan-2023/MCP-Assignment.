# TableTap MCP Server

A minimal, production-style Python **MCP (Model Context Protocol)** server for multi-tenant restaurant table bookings with strict **one schema per restaurant** isolation.

## Architecture Overview

- **Control Plane (`data/registry.db`)**: Maps SHA-256 hashed caller bearer tokens to active tenant metadata and schema names. Resolved live on every request (zero restart needed when adding or offboarding restaurants).
- **Data Plane (`data/schemas/tenant_<id>.db`)**: One isolated SQLite schema database per restaurant. Each request opens a connection exclusively to the caller's own schema file.
- **Concurrency Safety**: Per-tenant `threading.Lock` + SQLite `WAL` + `BEGIN IMMEDIATE` + `BEFORE INSERT` trigger (`prevent_overlapping_booking`) guarantee zero double bookings under parallel load.
- **MCP Protocol**: Official `mcp` Python SDK (`MCPServer` / FastMCP v2) over stateless Streamable HTTP (`POST /mcp`, `json_response=True`) and `stdio` (`tabletap stdio`).
  - `TenantAuthASGIApp` authenticates `Authorization: Bearer <token>` (or `X-Tenant-Token`) on every `/mcp` request and binds `TenantContext` into a request-scoped `ContextVar` (`current_tenant`).
  - `@mcp.tool()` handlers offload blocking SQLite calls to worker threads via `anyio.to_thread.run_sync` and expose:
    1. `list_bookings(date)`
    2. `create_booking(table_id, guest_name, party_size, starts_at)` *(fixed 2-hour duration)*
    3. `cancel_booking(booking_id)`

See [DECISIONS.md](DECISIONS.md) for all architectural and open-ended design decisions.

## Project Structure

```text
MCP_Assignment/
├── tabletap/                  # Application package
│   ├── config.py              # Settings & fixed seed restaurants
│   ├── db.py                  # SQLite WAL helpers & identifier/path guards
│   ├── registry.py            # Control plane (registry.db): token auth, add/offboard
│   ├── bookings.py            # Data plane (per-tenant schema DB): CRUD & overlap lock
│   ├── mcp.py                 # FastMCP (MCPServer) tools scoped via ContextVar
│   ├── app.py                 # FastAPI + Streamable HTTP mount + tenant auth middleware
│   └── cli.py                 # CLI: serve, stdio, add-tenant, offboard-tenant
├── tests/                     # All automated tests
│   ├── test_isolation.py      # Per-schema tenant isolation & token rejection
│   ├── test_concurrency.py    # Parallel race conditions, overlap bounds, SQL trigger
│   ├── test_dynamic_tenant.py # Zero-restart onboarding & archive/purge offboarding
│   └── test_mcp_protocol.py   # MCP lifecycle, validation & stdio round-trip
├── scripts/
│   └── demo.py                # Live TCP server end-to-end walkthrough
├── DECISIONS.md               # Architecture & open-question decision notes
├── pyproject.toml             # Project metadata & dependencies
└── README.md
```

## Fixed Seed Restaurants

| Restaurant | `tenant_id` | Schema File | Fixed Bearer Token |
|---|---|---|---|
| Bistro Aurora | `bistro_aurora` | `data/schemas/tenant_bistro_aurora.db` | `tok_bistro_aurora_001` |
| Trattoria Sol | `trattoria_sol` | `data/schemas/tenant_trattoria_sol.db` | `tok_trattoria_sol_002` |

Default admin token (override with `TABLETAP_ADMIN_TOKEN`): `tok_admin_tabletap`

## Quickstart

### 0. Install dependencies
Requires Python `>=3.11`:
```bash
pip install -e .
# or directly:
pip install "fastapi>=0.115.0" "mcp>=2.3.0" "pydantic>=2.0.0" "uvicorn>=0.30.0"
```

### 1. Run the HTTP MCP server
```bash
python3 -m tabletap.cli serve --host 127.0.0.1 --port 8000
```

### 2. Run the end-to-end demo script
```bash
python3 scripts/demo.py
```

### 3. Run the test suite
```bash
python3 -B -m unittest discover -s tests -v
```

## Example Usage (HTTP / curl)

**Create a booking (Bistro Aurora):**
```bash
curl -s -X POST http://127.0.0.1:8000/mcp \
  -H "Authorization: Bearer tok_bistro_aurora_001" \
  -H "Accept: application/json, text/event-stream" \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {
      "name": "create_booking",
      "arguments": {
        "table_id": "T1",
        "guest_name": "Alice",
        "party_size": 4,
        "starts_at": "2026-12-15T19:00:00Z"
      }
    }
  }'
```

**List bookings (Bistro Aurora):**
```bash
curl -s -X POST http://127.0.0.1:8000/mcp \
  -H "Authorization: Bearer tok_bistro_aurora_001" \
  -H "Accept: application/json, text/event-stream" \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc": "2.0",
    "id": 2,
    "method": "tools/call",
    "params": {
      "name": "list_bookings",
      "arguments": {"date": "2026-12-15"}
    }
  }'
```

**Cancel a booking (Bistro Aurora):**
```bash
curl -s -X POST http://127.0.0.1:8000/mcp \
  -H "Authorization: Bearer tok_bistro_aurora_001" \
  -H "Accept: application/json, text/event-stream" \
  -H "Content-Type: application/json" \
  -d '{
    "jsonrpc": "2.0",
    "id": 3,
    "method": "tools/call",
    "params": {
      "name": "cancel_booking",
      "arguments": {"booking_id": "<booking_id>"}
    }
  }'
```

**Add a 3rd restaurant live (no server restart):**
```bash
curl -s -X POST http://127.0.0.1:8000/admin/tenants \
  -H "Authorization: Bearer tok_admin_tabletap" \
  -H "Content-Type: application/json" \
  -d '{"tenant_id": "sushi_zen", "name": "Sushi Zen", "token": "tok_sushi_zen_003"}'
```

**Offboard a restaurant (archives schema by default, add `?purge=true` to delete):**
```bash
curl -s -X DELETE http://127.0.0.1:8000/admin/tenants/sushi_zen \
  -H "Authorization: Bearer tok_admin_tabletap"
```

## Connecting an MCP Client (AI Assistant)

- **Streamable HTTP:** Point your MCP client to `http://127.0.0.1:8000/mcp` with header `Authorization: Bearer <restaurant_token>`.
- **Stdio Mode:**
```bash
TABLETAP_TOKEN=tok_bistro_aurora_001 python3 -m tabletap.cli stdio
```
