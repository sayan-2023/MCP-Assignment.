"""CLI entrypoint for running the HTTP server, stdio MCP mode, or tenant admin commands."""

from __future__ import annotations

import argparse
import json
import os
import sys

import uvicorn

from tabletap.bookings import BookingStore
from tabletap.config import Settings
from tabletap.mcp import create_mcp_server, current_tenant
from tabletap.registry import TenantRegistry


def _build_services() -> tuple[Settings, BookingStore, TenantRegistry]:
    settings = Settings.from_env()
    store = BookingStore(
        schemas_dir=settings.schemas_dir,
        booking_duration_hours=settings.booking_duration_hours,
    )
    registry = TenantRegistry(settings=settings, booking_store=store)
    registry.initialize()
    return settings, store, registry


def _run_stdio(token: str) -> int:
    """Run FastMCP over stdio bound to a single tenant token."""
    _, store, registry = _build_services()
    tenant = registry.resolve_token(token)
    if tenant is None:
        print("Invalid or inactive tenant token.", file=sys.stderr)
        return 1

    mcp_server = create_mcp_server(store)
    ctx_token = current_tenant.set(tenant)
    try:
        mcp_server.run(transport="stdio")
    finally:
        current_tenant.reset(ctx_token)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tabletap", description="TableTap MCP CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    serve_p = sub.add_parser("serve", help="Run the HTTP MCP server")
    serve_p.add_argument("--host", default="127.0.0.1")
    serve_p.add_argument("--port", type=int, default=8000)

    stdio_p = sub.add_parser("stdio", help="Run MCP over stdio for a fixed token")
    stdio_p.add_argument(
        "--token",
        default=os.environ.get("TABLETAP_TOKEN", ""),
        help="Caller bearer token (or set TABLETAP_TOKEN)",
    )

    add_p = sub.add_parser("add-tenant", help="Provision a new restaurant live")
    add_p.add_argument("tenant_id", help="Lowercase identifier, e.g. 'sushi_zen'")
    add_p.add_argument("name", help="Restaurant display name")
    add_p.add_argument("--token", default=None, help="Optional fixed token")

    off_p = sub.add_parser("offboard-tenant", help="Offboard a restaurant")
    off_p.add_argument("tenant_id", help="Tenant identifier to offboard")
    off_p.add_argument("--purge", action="store_true", help="Hard-delete schema data")

    args = parser.parse_args(argv)

    if args.command == "serve":
        uvicorn.run("tabletap.app:app", host=args.host, port=args.port)
        return 0

    if args.command == "stdio":
        if not args.token:
            print("Provide --token or set TABLETAP_TOKEN.", file=sys.stderr)
            return 1
        return _run_stdio(args.token)

    if args.command == "add-tenant":
        _, _, registry = _build_services()
        info, raw_token = registry.add_tenant(args.tenant_id, args.name, args.token)
        print(json.dumps({"tenant": info.to_dict(), "token": raw_token}, indent=2))
        return 0

    if args.command == "offboard-tenant":
        _, _, registry = _build_services()
        info = registry.offboard_tenant(args.tenant_id, purge=args.purge)
        print(json.dumps({"tenant": info.to_dict(), "purged": args.purge}, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
