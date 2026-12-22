"""The pure snapshot builder is hermetic, versioned and deterministic."""

from __future__ import annotations

import subprocess
from pathlib import Path

from repo_viz.model import SCHEMA_VERSION, Edge, EdgeKind
from repo_viz.snapshot import build_snapshot, build_snapshot_from_sources, churn_counts

SOURCES = {
    "pkg/core.py": "class Engine:\n    pass\n",
    "pkg/api.py": "from .core import Engine\n\nclass Child(Engine):\n    pass\n",
}


def test_snapshot_has_versioned_consistent_graph() -> None:
    snapshot = build_snapshot_from_sources(SOURCES, repo_label="sample", source_commit="abc")
    assert snapshot.schema == SCHEMA_VERSION
    ids = {node.id for node in snapshot.nodes}
    assert {"pkg", "pkg/core.py", "pkg/api.py", "pkg/api.py::Child"} <= ids
    assert all(edge.source in ids and edge.target in ids for edge in snapshot.edges)
    assert all(port.membrane in ids and port.peer in ids for port in snapshot.ports)


def test_snapshot_is_deterministic_for_identical_inputs() -> None:
    first = build_snapshot_from_sources(SOURCES, repo_label="sample", analyzed_at="now")
    second = build_snapshot_from_sources(SOURCES, repo_label="sample", analyzed_at="now")
    assert first.to_dict() == second.to_dict()


def test_deep_paths_duplicate_symbols_and_recursion_are_safe() -> None:
    sources = {
        "a/b/c/d/e/deep.py": "class Mock:\n    pass\n\nclass Mock:\n    def run(self):\n        self.run()\n",
        "a/b/c/d/e/other.py": "from .deep import Mock\n\nclass Child(Mock):\n    pass\n",
    }
    snapshot = build_snapshot_from_sources(sources)
    ids = [node.id for node in snapshot.nodes]
    assert len(ids) == len(set(ids))
    assert all(node.lod_rank <= 4 for node in snapshot.nodes)
    assert all(edge.source != edge.target for edge in snapshot.edges)


def test_cross_package_edge_creates_ports_and_macro_edge() -> None:
    sources = {
        "pkg_a/core.py": "def helper(): pass\n",
        "pkg_b/api.py": "from pkg_a.core import helper\n\ndef call(): helper()\n",
    }
    snapshot = build_snapshot_from_sources(sources)
    assert any(edge.source == "pkg_b" and edge.target == "pkg_a" for edge in snapshot.edges)
    assert any(port.membrane == "pkg_a" and port.direction == "out" for port in snapshot.ports)
    assert any(port.membrane == "pkg_b" and port.direction == "out" for port in snapshot.ports)


def test_symbols_inherit_the_enclosing_file_churn() -> None:
    snapshot = build_snapshot_from_sources(SOURCES, churn={"pkg/api.py": 4})
    child = next(node for node in snapshot.nodes if node.id == "pkg/api.py::Child")
    engine = next(node for node in snapshot.nodes if node.id == "pkg/core.py::Engine")
    assert child.metrics.churn_30d == 4
    assert engine.metrics.churn_30d == 0


def _commit(checkout: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=checkout, check=True)
    subprocess.run(["git", "add", "-A"], cwd=checkout, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "init"],
        cwd=checkout,
        check=True,
    )


def test_a_file_changed_inside_the_window_has_nonzero_churn(tmp_repo: Path) -> None:
    counts = churn_counts(tmp_repo, days=30)
    assert counts.get("pkg/api.py", 0) >= 1

    snapshot = build_snapshot(tmp_repo, days=30)
    file_node = next(node for node in snapshot.nodes if node.id == "pkg/api.py")
    call = next(node for node in snapshot.nodes if node.id == "pkg/api.py::call")
    assert file_node.metrics.churn_30d >= 1
    assert call.metrics.churn_30d == file_node.metrics.churn_30d


def test_churn_paths_stay_relative_to_a_subdirectory(tmp_repo: Path) -> None:
    counts = churn_counts(tmp_repo / "pkg", days=30)
    assert counts.get("api.py", 0) >= 1
    assert not any(path.startswith("pkg/") for path in counts)


def test_churn_sums_workspace_checkouts_under_their_names(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for name in ("alpha", "beta"):
        checkout = workspace / name
        checkout.mkdir()
        (checkout / "mod.py").write_text("x = 1\n", encoding="utf-8")
        _commit(checkout)
    assert churn_counts(workspace, days=30) == {"alpha/mod.py": 1, "beta/mod.py": 1}


SYMBOL_SOURCES = {
    "pkg/core.py": """\
class Engine:
    def start(self) -> None:
        pass

def helper() -> None:
    pass
""",
    "pkg/missing.py": "class Ghost:\n    pass\n",
    "pkg/api.py": """\
import importlib
from typing import TYPE_CHECKING

from pkg.core import Engine, helper

if TYPE_CHECKING:
    from pkg.missing import Ghost

def forward():
    later()

def later():
    helper()

class Child(Engine):
    def run(self):
        self.start()
        super().start()
        self.helper()

    def helper(self):
        pass

def dynamic():
    importlib.import_module("pkg.core")

def ghost():
    Ghost()
""",
}


def test_symbol_fixture_keeps_existing_call_edges_and_adds_symbol_targets() -> None:
    # Before symbol resolution this fixture had two call edges: later -> pkg/core.py
    # and the TYPE_CHECKING-imported ghost -> pkg/missing.py. Both old targets stay
    # reachable, the first now lands on the defining symbol, and the false one is gone.
    snapshot = build_snapshot_from_sources(SYMBOL_SOURCES)
    calls = [edge for edge in snapshot.edges if edge.kind is EdgeKind.CALL]
    imports = [edge for edge in snapshot.edges if edge.kind is EdgeKind.IMPORT]

    assert len(calls) == 5
    assert ("pkg/api.py::later", "pkg/core.py::helper") in {(edge.source, edge.target) for edge in calls}
    assert [edge.target for edge in calls].count("pkg/core.py::Engine::start") == 2
    assert ("pkg/api.py::forward", "pkg/api.py::later") in {(edge.source, edge.target) for edge in calls}
    assert ("pkg/api.py::Child::run", "pkg/api.py::Child::helper") in {(edge.source, edge.target) for edge in calls}

    # TYPE_CHECKING hides the annotation-only import; the dynamic import is real.
    assert not any(edge.target == "pkg/missing.py" for edge in imports)
    assert [edge.target for edge in imports].count("pkg/core.py") == 2


def test_attribute_call_on_imported_module_resolves_to_symbol() -> None:
    sources = {
        "pkg/other.py": "def thing() -> None:\n    pass\n",
        "pkg/api.py": "import pkg.other as other\n\ndef call():\n    other.thing()\n",
    }
    snapshot = build_snapshot_from_sources(sources)
    call = next(edge for edge in snapshot.edges if edge.kind is EdgeKind.CALL)
    assert (call.source, call.target) == ("pkg/api.py::call", "pkg/other.py::thing")


def _workspace_checkout(root: Path, files: dict[str, str]) -> Path:
    """Create a committed checkout under ``root`` holding ``files``."""
    for name, text in files.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _commit(root)
    return root


def _two_checkout_workspace(tmp_path: Path) -> Path:
    """A workspace with the same ``pkg`` package in two checkouts, each importing itself."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for name in ("alpha", "beta"):
        _workspace_checkout(
            workspace / name,
            {
                "pkg/core.py": "def helper() -> int:\n    return 1\n",
                "pkg/app.py": "from pkg.core import helper\n\ndef run() -> int:\n    return helper()\n",
            },
        )
    return workspace


def _head(checkout: Path) -> str:
    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=checkout, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def test_workspace_checkouts_resolve_imports_inside_themselves(tmp_path: Path) -> None:
    snapshot = build_snapshot(_two_checkout_workspace(tmp_path))
    imports = {(edge.source, edge.target) for edge in snapshot.edges if edge.kind is EdgeKind.IMPORT}
    assert imports == {
        ("alpha/pkg/app.py", "alpha/pkg/core.py"),
        ("beta/pkg/app.py", "beta/pkg/core.py"),
    }
    calls = {(edge.source, edge.target) for edge in snapshot.edges if edge.kind is EdgeKind.CALL}
    assert calls == {
        ("alpha/pkg/app.py::run", "alpha/pkg/core.py::helper"),
        ("beta/pkg/app.py::run", "beta/pkg/core.py::helper"),
    }


def test_a_checkout_inside_a_workspace_matches_assessing_it_alone(tmp_path: Path) -> None:
    workspace = _two_checkout_workspace(tmp_path)
    together = build_snapshot(workspace)
    alone = build_snapshot(workspace / "alpha")

    def normalized(edges: tuple[Edge, ...], prefix: str) -> set[tuple[EdgeKind, str, str]]:
        return {
            (edge.kind, edge.source.removeprefix(prefix), edge.target.removeprefix(prefix))
            for edge in edges
            if edge.source.startswith(prefix) and edge.target.startswith(prefix)
        }

    assert normalized(together.edges, "alpha/") == normalized(alone.edges, "")


def test_cross_checkout_imports_never_bind_to_the_other_checkout(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _workspace_checkout(
        workspace / "alpha",
        {
            "pkg/app.py": "from beta.pkg.core import helper\n\ndef run() -> int:\n    return helper()\n",
        },
    )
    _workspace_checkout(
        workspace / "beta",
        {"pkg/core.py": "def helper() -> int:\n    return 1\n"},
    )
    snapshot = build_snapshot(workspace)
    assert not [edge for edge in snapshot.edges if edge.source.startswith("alpha/") and edge.target.startswith("beta/")]
    # The unresolved import leaves no alpha import or call edge at all.
    assert not [
        edge
        for edge in snapshot.edges
        if edge.source.startswith("alpha/") and edge.kind in {EdgeKind.IMPORT, EdgeKind.CALL}
    ]


def test_workspace_source_commit_is_sorted_checkout_heads_and_stable(tmp_path: Path) -> None:
    workspace = _two_checkout_workspace(tmp_path)
    first = build_snapshot(workspace)
    second = build_snapshot(workspace)

    assert first.source_commit
    assert first.source_commit == second.source_commit
    assert first.source_commit == ",".join(f"{name}@{_head(workspace / name)}" for name in ("alpha", "beta"))
    # A single checkout still reports its HEAD unchanged.
    assert build_snapshot(workspace / "alpha").source_commit == _head(workspace / "alpha")
