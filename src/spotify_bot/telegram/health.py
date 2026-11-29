"""Liveness endpoint for the scheduler and database-backed bot."""

from __future__ import annotations

import time
from dataclasses import dataclass

from aiohttp import web

HEALTH_MAX_AGE_S = 300.0


@dataclass(slots=True)
class HealthState:
    """Mutable scheduler liveness read by the HTTP handler."""

    last_tick_at: float | None = None
    last_error: str | None = None


def create_health_app(state: HealthState) -> web.Application:
    """Build the small aiohttp app serving ``GET /healthz``."""

    async def healthz(_: web.Request) -> web.Response:
        now = time.time()
        fresh = (
            state.last_tick_at is not None
            and now - state.last_tick_at <= HEALTH_MAX_AGE_S
        )
        ok = fresh and state.last_error is None
        return web.json_response(
            {"ok": ok, "last_tick_at": state.last_tick_at},
            status=200 if ok else 503,
        )

    app = web.Application()
    app.router.add_get("/healthz", healthz)
    return app
