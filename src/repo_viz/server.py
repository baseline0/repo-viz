"""FastAPI service for repo-viz: probes, authenticated generated API routes, static viewer.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| create_app wires auth middleware, probes, generated router, and static mount | server.py:create_app | test_probes_are_public, test_collect_runs_with_master_key |
| serve_api is uvicorn entry point on port 8080 | server.py:serve_api | test_probes_and_artifacts (integration) |"""

from __future__ import annotations

import contextlib
import os
from collections.abc import AsyncIterator, Awaitable, Callable

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from mcp.server.transport_security import TransportSecuritySettings

from repo_viz.api_routes_autogen import router as generated_router
from repo_viz.auth import authorize
from repo_viz.mcp_server import build_server
from repo_viz.settings import Settings
from repo_viz.web import STATIC_DIR

PROBE_PATHS = {"/healthz", "/readyz", "/ready"}
DATA_DIR = Settings.from_env().data_dir


def create_app(*, allow_write: bool | None = None) -> FastAPI:
    """Build the service; probes stay public and /api/* and /mcp are authenticated."""
    write_enabled = allow_write if allow_write is not None else Settings.from_env().allow_write
    mcp_server = build_server(allow_write=write_enabled)

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        session_manager = mcp_server._lowlevel_server._session_manager
        if session_manager is not None:
            async with session_manager.run():
                yield
        else:
            yield

    app = FastAPI(title="repo-viz", docs_url=None, redoc_url=None, lifespan=lifespan)

    @app.middleware("http")
    async def authenticate(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        if request.url.path.startswith("/api/") or request.url.path == "/mcp":
            problem = authorize(request.method, request.url.path, dict(request.headers))
            if problem is not None:
                status, message = problem
                return JSONResponse({"detail": message}, status_code=status)
        return await call_next(request)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        if DATA_DIR.is_dir() and os.access(DATA_DIR, os.W_OK):
            return JSONResponse({"status": "ready"})
        return JSONResponse({"detail": "data directory unavailable"}, status_code=503)

    @app.get("/ready", deprecated=True)
    async def ready() -> JSONResponse:
        response = await readyz()
        response.headers["Deprecation"] = "true"
        response.headers["Link"] = '</readyz>; rel="successor-version"'
        return response

    app.include_router(generated_router)
    security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
    streamable_app = mcp_server.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=security,
        host="0.0.0.0",
    )
    for route in streamable_app.routes:
        app.routes.append(route)
    if (STATIC_DIR / "index.html").is_file():
        app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="viewer")
    return app


def serve_api(host: str = "127.0.0.1", port: int = 8080) -> None:
    """Run the service with uvicorn."""
    uvicorn.run(create_app(), host=host, port=port)


app = create_app()
