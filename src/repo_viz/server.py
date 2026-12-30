"""FastAPI service for repo-viz: probes, authenticated generated API routes, static viewer.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| create_app wires auth middleware, probes, generated router, and static mount | server.py:create_app | test_probes_are_public, test_collect_runs_with_master_key |
| serve_api is uvicorn entry point on port 8080 | server.py:serve_api | test_probes_and_artifacts (integration) |"""

from __future__ import annotations
