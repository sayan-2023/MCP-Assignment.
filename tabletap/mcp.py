"""MCPServer (FastMCP v2) tool definitions scoped to the authenticated tenant."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Annotated, Any

import anyio
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field, StrictInt

from tabletap.bookings import BookingError, BookingStore
from tabletap.registry import TenantContext

current_tenant: ContextVar[TenantContext | None] = ContextVar(
    "current_tenant", default=None
)


def _require_tenant() -> TenantContext:
    tenant = current_tenant.get()
    if tenant is None:
        raise ToolError("Unauthenticated request: missing tenant context.")
    return tenant


def create_mcp_server(booking_store: BookingStore) -> MCPServer:
    """Create an MCPServer (FastMCP) instance exposing TableTap booking tools."""
    mcp = MCPServer(
        name="tabletap-mcp",
        version="1.0.0",
        instructions="Manage restaurant table bookings strictly within the caller's isolated schema.",
    )

    @mcp.tool()
    async def list_bookings(
        date: Annotated[str, Field(description="Calendar date in YYYY-MM-DD format (UTC).")],
    ) -> dict[str, Any]:
        """List all confirmed 2-hour bookings on a given date for the caller's restaurant."""
        tenant = _require_tenant()
        try:
            bookings = await anyio.to_thread.run_sync(
                booking_store.list_bookings, tenant.schema_name, date
            )
        except BookingError as exc:
            raise ToolError(str(exc)) from exc
        return {
            "restaurant": tenant.name,
            "date": date,
            "bookings": [b.to_dict() for b in bookings],
        }

    @mcp.tool()
    async def create_booking(
        table_id: Annotated[str, Field(description="Restaurant table identifier (e.g. 'T1').")],
        guest_name: Annotated[str, Field(description="Guest name for the reservation.")],
        party_size: Annotated[StrictInt, Field(ge=1, description="Number of guests (positive integer).")],
        starts_at: Annotated[
            str,
            Field(description="Booking start time in ISO-8601 format (e.g. '2026-12-15T19:00:00Z')."),
        ],
    ) -> dict[str, Any]:
        """Create a 2-hour table booking for the caller's restaurant. Fails on overlap."""
        tenant = _require_tenant()

        def _create() -> dict[str, Any]:
            booking = booking_store.create_booking(
                tenant.schema_name,
                table_id=table_id,
                guest_name=guest_name,
                party_size=party_size,
                starts_at=starts_at,
            )
            return {"booking": booking.to_dict()}

        try:
            return await anyio.to_thread.run_sync(_create)
        except BookingError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool()
    async def cancel_booking(
        booking_id: Annotated[str, Field(description="Unique booking identifier returned by create_booking.")],
    ) -> dict[str, Any]:
        """Cancel an existing booking by booking_id in the caller's restaurant."""
        tenant = _require_tenant()
        try:
            booking = await anyio.to_thread.run_sync(
                booking_store.cancel_booking, tenant.schema_name, booking_id
            )
        except BookingError as exc:
            raise ToolError(str(exc)) from exc
        return {"booking": booking.to_dict()}

    return mcp
