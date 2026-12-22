"""Workspace-root discovery follows repository checkouts and skips everything else."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from repo_viz.assessment import assess_repo
from repo_viz.discovery import (
    NotARepositoryError,
    build_hierarchy,
    checkout_of,
    list_python_files,
    module_identity,
    module_index,
)
from repo_viz.snapshot import build_snapshot


def _init_repo(path: Path, *, module: str = "pkg/mod.py") -> Path:
    """Create a git checkout with one tracked Python module (no commit needed)."""
    target = path / module
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("def f() -> int:\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    return path


def _workspace(tmp_path: Path) -> Path:
    """Workspace root holding a symlinked checkout, a non-repo dir and an empty checkout."""
    repo = _init_repo(tmp_path / "real-repo")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "linked-repo").symlink_to(repo, target_is_directory=True)
    notes = workspace / "notes"
    notes.mkdir()
    (notes / "scratch.py").write_text("x = 1\n", encoding="utf-8")
    empty = workspace / "empty-repo"
    empty.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=empty, check=True)
    return workspace


def test_workspace_root_reads_symlinked_checkouts_and_skips_non_repos(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    assert list_python_files(workspace) == ("linked-repo/pkg/mod.py",)


def test_workspace_root_builds_a_snapshot_without_empty_nodes(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    snapshot = build_snapshot(workspace)

    ids = {node.id for node in snapshot.nodes}
    assert "linked-repo/pkg/mod.py" in ids
    assert "linked-repo" in ids
    assert all(node.id and node.label for node in snapshot.nodes)
    assert not any("scratch" in node_id for node_id in ids)
    assert not any("empty-repo" in node_id for node_id in ids)


def test_assess_tolerates_a_workspace_root(tmp_path: Path) -> None:
    workspace = _workspace(tmp_path)
    assessment = assess_repo(workspace)
    assert assessment.repo_name == "workspace"
    assert assessment.total_nodes >= 2


def test_non_repository_root_reports_a_clear_diagnostic(tmp_path: Path) -> None:
    root = tmp_path / "plain"
    root.mkdir()
    (root / "loose.py").write_text("x = 1\n", encoding="utf-8")

    with pytest.raises(NotARepositoryError, match="not a git repository") as caught:
        list_python_files(root)
    assert str(root) in str(caught.value)


def test_hierarchy_rejects_absolute_paths_instead_of_empty_nodes() -> None:
    with pytest.raises(ValueError, match="repository-relative"):
        build_hierarchy(["/tmp/loose.py"])


def test_module_identity_strips_only_a_known_checkout_prefix() -> None:
    checkouts = ("alpha", "beta")
    assert checkout_of("alpha/pkg/core.py", checkouts) == "alpha"
    assert checkout_of("pkg/core.py", checkouts) == ""
    assert module_identity("alpha/pkg/core.py", checkouts) == ("pkg.core", ("pkg",))
    assert module_identity("pkg/core.py", checkouts) == ("pkg.core", ("pkg",))
    # A top-level directory that is not a checkout stays part of the module name.
    assert module_identity("vendor/pkg/core.py", checkouts) == ("vendor.pkg.core", ("vendor", "pkg"))


def test_module_index_is_per_checkout() -> None:
    nodes = build_hierarchy(["alpha/pkg/core.py", "beta/pkg/core.py"])
    assert module_index(nodes, ("alpha", "beta")) == {
        "alpha": {"pkg.core": "alpha/pkg/core.py"},
        "beta": {"pkg.core": "beta/pkg/core.py"},
    }
    # Without checkout scoping the sources are one repository: unchanged behavior.
    assert module_index(nodes) == {"": {"alpha.pkg.core": "alpha/pkg/core.py", "beta.pkg.core": "beta/pkg/core.py"}}
