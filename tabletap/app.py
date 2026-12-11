"""FastAPI server mounting FastMCP Streamable HTTP with per-request tenant auth."""

from __future__ import annotations

import hmac
from contextlib import asynccontextmanager
from typing import Any

import anyio
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, Field
from starlette.types import ASGIApp, Receive, Scope, Send

from tabletap.bookings import BookingStore
from tabletap.config import Settings
from tabletap.mcp import create_mcp_server, current_tenant
from tabletap.registry import (
    TenantAlreadyExistsError,
    TenantContext,
    TenantNotFoundError,
    TenantRegistry,
)


class AddTenantRequest(BaseModel):
    """Payload to register and provision a new restaurant schema live."""

    tenant_id: str = Field(..., description="Lowercase identifier, e.g. 'sushi_zen'.")
    name: str = Field(..., min_length=1, description="Display name of the restaurant.")
    token: str | None = Field(
        default=None,
        description="Optional fixed bearer token; auto-generated if omitted.",
    )


def _extract_token_from_headers(headers: Any) -> str | None:
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        token = auth[7:].strip()
        return token or None
    alt = headers.get("x-tenant-token", "").strip()
    return alt or None


def _require_admin(request: Request, expected_token: str) -> None:
    provided = _extract_token_from_headers(request.headers)
    if not provided or not hmac.compare_digest(provided, expected_token):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing admin token.",
        )


class TenantAuthASGIApp:
    """ASGI middleware resolving caller bearer tokens into `current_tenant` per request."""

    def __init__(self, app: ASGIApp, registry: TenantRegistry) -> None:
        self._app = app
        self._registry = registry

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        token = _extract_token_from_headers(request.headers)
        if not token:
            resp = JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "Missing caller bearer token."},
            )
            await resp(scope, receive, send)
            return

        tenant: TenantContext | None = await anyio.to_thread.run_sync(
            self._registry.resolve_token, token
        )
        if tenant is None:
            resp = JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "Invalid or inactive tenant token."},
            )
            await resp(scope, receive, send)
            return

        ctx_token = current_tenant.set(tenant)
        try:
            await self._app(scope, receive, send)
        finally:
            current_tenant.reset(ctx_token)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create a configured TableTap FastAPI + FastMCP Streamable HTTP application."""
    cfg = settings or Settings.from_env()
    booking_store = BookingStore(
        schemas_dir=cfg.schemas_dir,
        booking_duration_hours=cfg.booking_duration_hours,
    )
    registry = TenantRegistry(settings=cfg, booking_store=booking_store)
    mcp_server = create_mcp_server(booking_store)

    mcp_http_app = mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*", "testserver", "testserver:*"],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*", "http://testserver"],
        ),
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        registry.initialize()
        async with mcp_server.session_manager.run():
            yield

    app = FastAPI(title="TableTap MCP Server", version="1.0.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.booking_store = booking_store
    app.state.registry = registry
    app.state.mcp_server = mcp_server

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/admin/tenants")
    async def list_tenants(request: Request) -> dict[str, Any]:
        _require_admin(request, cfg.admin_token)
        tenants = await anyio.to_thread.run_sync(registry.list_tenants)
        return {"tenants": [t.to_dict() for t in tenants]}

    @app.post("/admin/tenants", status_code=status.HTTP_201_CREATED)
    async def add_tenant(payload: AddTenantRequest, request: Request) -> dict[str, Any]:
        _require_admin(request, cfg.admin_token)
        try:
            info, raw_token = await anyio.to_thread.run_sync(
                registry.add_tenant, payload.tenant_id, payload.name, payload.token
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from exc
        except TenantAlreadyExistsError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc

        return {"tenant": info.to_dict(), "token": raw_token}

    @app.delete("/admin/tenants/{tenant_id}")
    async def offboard_tenant(
        tenant_id: str, request: Request, purge: bool = False
    ) -> dict[str, Any]:
        _require_admin(request, cfg.admin_token)
        try:
            info = await anyio.to_thread.run_sync(
                registry.offboard_tenant, tenant_id, purge
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from exc
        except TenantNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from exc

        action = "purged" if purge else "archived"
        return {"tenant": info.to_dict(), "data_action": action}

    # Mount FastMCP Streamable HTTP at root after explicit routes so /mcp has no 307 redirect.
    app.mount("/", TenantAuthASGIApp(mcp_http_app, registry))

    return app


app = create_app()
