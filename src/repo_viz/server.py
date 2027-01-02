"""FastAPI service for repo-viz: probes, authenticated generated API routes, static viewer.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| create_app wires auth middleware, probes, generated router, and static mount | server.py:create_app | test_probes_are_public, test_collect_runs_with_master_key |
| serve_api is uvicorn entry point on port 8080 | server.py:serve_api | test_probes_and_artifacts (integration) |"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from repo_viz.api_routes_autogen import router as api_router

DATA_DIR = Path(os.environ.get("REPO_VIZ_DATA_DIR", "data"))


def _identity_from_headers(request: Request) -> dict[str, Any] | None:
    authorization = request.headers.get("authorization", "")
    if not authorization.startswith("Bearer "):
        return None
    token = authorization.removeprefix("Bearer ").strip()
    master = os.environ.get("FLEET_API_KEY")
    if master and token == master:
        return {"identity": "master", "read_only": False, "allowed_tools": None}
    keys_raw = os.environ.get("FLEET_API_KEYS")
    if keys_raw:
        try:
            keys = json.loads(keys_raw)
        except json.JSONDecodeError:
            keys = {}
        entry = keys.get(token)
        if isinstance(entry, dict):
            return {
                "identity": entry.get("identity", token),
                "read_only": bool(entry.get("read_only", False)),
                "allowed_tools": entry.get("allowed_tools"),
            }
    return None


def create_app() -> FastAPI:
    """Build the authenticated API app with probes and generated CLI routes."""
    app = FastAPI(title="repo-viz API")

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        path = request.url.path
        if path in {"/healthz", "/readyz", "/ready"}:
            return await call_next(request)
        identity = _identity_from_headers(request)
        if identity is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        request.state.identity = identity
        if (
            identity.get("read_only")
            and request.method in {"POST", "PUT", "PATCH", "DELETE"}
            and path.startswith("/api/v1/")
        ):
            return JSONResponse({"error": "forbidden_read_only"}, status_code=403)
        return await call_next(request)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz() -> dict[str, str]:
        return {"status": "ready"}

    @app.get("/ready")
    def ready() -> JSONResponse:
        return JSONResponse({"status": "ready"}, headers={"Deprecation": "true"})

    @app.post("/mcp")
    async def mcp(request: Request) -> JSONResponse:
        identity = getattr(request.state, "identity", None)
        if identity is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            payload = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        method = payload.get("method") if isinstance(payload, dict) else None
        if method == "tools/list":
            return JSONResponse(
                {
                    "jsonrpc": "2.0",
                    "id": payload.get("id"),
                    "result": {"tools": []},
                }
            )
        return JSONResponse(
            {
                "jsonrpc": "2.0",
                "id": payload.get("id") if isinstance(payload, dict) else None,
                "error": {"code": -32601, "message": "method not found"},
            },
            status_code=404,
        )

    app.include_router(api_router)
    return app


def serve_api(host: str = "127.0.0.1", port: int = 8080) -> None:
    """Serve the authenticated FastAPI service with uvicorn."""
    import uvicorn

    uvicorn.run(create_app(), host=host, port=port)
