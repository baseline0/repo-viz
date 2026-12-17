"""HTTP surface checks against a local, thread-backed static server.

No external network, GPU, or sibling repo is used.
"""

from __future__ import annotations

import json
import threading
import urllib.request
from collections.abc import Iterator
from functools import partial
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from repo_viz import web
from repo_viz.constants import REPO_ROOT
from repo_viz.indicators.spec import load_config


@pytest.fixture
def viewer_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Start a local viewer server backed by temporary artifacts."""
    (tmp_path / "index.html").write_text("viewer", encoding="utf-8")
    monkeypatch.setattr(web, "STATIC_DIR", tmp_path)
    graph = tmp_path / "graph.json"
    graph.write_text('{"schema": "repo-viz/graph@1"}', encoding="utf-8")
    results = tmp_path / "indicators.json"
    results.write_text('{"version": 1, "results": []}', encoding="utf-8")
    handler = partial(
        web.ViewerHandler,
        graph=graph,
        config=load_config(REPO_ROOT / "config" / "indicators.toml"),
        indicators=results,
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def test_probes_and_artifacts(viewer_url: str) -> None:
    """Probes and artifact routes answer without external services."""
    for path in ("/healthz", "/readyz", "/graph.json", "/config.json", "/indicators.json", "/"):
        with urllib.request.urlopen(viewer_url + path, timeout=2) as response:
            assert response.status == 200

    with urllib.request.urlopen(viewer_url + "/graph.json", timeout=2) as response:
        assert json.loads(response.read())["schema"] == "repo-viz/graph@1"
    with urllib.request.urlopen(viewer_url + "/config.json", timeout=2) as response:
        indicators = json.loads(response.read())["indicators"]
        assert len(indicators) == 17
        blocking = next(item for item in indicators if item["id"] == "blocking_persistence")
        assert blocking["enabled"] is False
        test_smells = next(item for item in indicators if item["id"] == "test_smells")
        assert test_smells["enabled"] is True


def test_config_indicator_enabled_states_match_config() -> None:
    """Assert that integration test expectations for indicator enabled states match config/indicators.toml.

    This regression test prevents config drift: if config/indicators.toml is changed to enable/disable
    an indicator, this test will fail and alert the team to update the corresponding test assertion.
    """
    config = load_config(REPO_ROOT / "config" / "indicators.toml")
    indicators = {item.id: item for item in config.indicators}

    # blocking_persistence must be disabled per test_probes_and_artifacts expectations
    blocking = indicators.get("blocking_persistence")
    assert blocking is not None, "blocking_persistence indicator not found in config"
    assert blocking.enabled is False, (
        f"blocking_persistence.enabled should be False per test_probes_and_artifacts, "
        f"but got {blocking.enabled}. Update test_probes_and_artifacts or config accordingly."
    )

    # test_smells must be enabled per test_probes_and_artifacts expectations
    test_smells = indicators.get("test_smells")
    assert test_smells is not None, "test_smells indicator not found in config"
    assert test_smells.enabled is True, (
        f"test_smells.enabled should be True per test_probes_and_artifacts, "
        f"but got {test_smells.enabled}. Update test_probes_and_artifacts or config accordingly."
    )
