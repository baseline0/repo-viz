"""Snapshot construction: pure core plus a git-backed convenience wrapper.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| build_snapshot_from_sources is deterministic and hermetic; unit-tested core; file churn inherited by symbols; parses each file once; per-checkout symbol index; workspace-relative node ids | snapshot.py:build_snapshot_from_sources | test_snapshot_is_deterministic_for_identical_inputs, test_symbols_inherit_the_enclosing_file_churn |
| _symbol_index maps fully dotted Python name to symbol node id per checkout | snapshot.py:_symbol_index | test_cross_checkout_imports_never_bind_to_the_other_checkout |
| source_identity is HEAD for a checkout; workspace root reports checkouts as sorted name@sha pairs; unborn checkouts as name@unborn | snapshot.py:source_identity | test_workspace_source_commit_is_sorted_checkout_heads_and_stable |
| churn_counts reads tracked-file touches in window from checkout/subdirectory/workspace with relative paths | snapshot.py:churn_counts | test_churn_paths_stay_relative_to_a_subdirectory, test_churn_sums_workspace_checkouts_under_their_names |
| build_snapshot reads tracked files and git churn from real checkout/workspace, records checkout scoping and source identity | snapshot.py:build_snapshot | test_a_checkout_inside_a_workspace_matches_assessing_it_alone |
| write_snapshot performs atomic write of derived JSON artifact | snapshot.py:write_snapshot | test_snapshot_has_versioned_consistent_graph |"""

from __future__ import annotations

import json
import os
from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from repo_viz.aggregate import aggregate
from repo_viz.discovery import (
    build_hierarchy,
    checkout_names,
    checkout_of,
    git_output,
    list_python_files,
    module_identity,
    module_index,
    repository_checkouts,
)
from repo_viz.model import GraphSnapshot, Node, NodeKind
from repo_viz.parsers.python_ast import ParseResult, collect_source, resolve_source


def _enclosing_path(node: Node, nodes_by_id: Mapping[str, Node]) -> str | None:
    """The file path that owns a node, walking parents for symbols."""
    current: Node | None = node
    seen: set[str] = set()
    while current is not None and current.path is None and current.parent is not None and current.parent not in seen:
        seen.add(current.parent)
        current = nodes_by_id.get(current.parent)
    return current.path if current is not None else None


def _with_inherited_churn(
    symbols: list[Node],
    known: Mapping[str, Node],
    churn_by_path: Mapping[str, int],
) -> list[Node]:
    """Copy the enclosing file's churn onto every symbol node."""
    result: list[Node] = []
    for symbol in symbols:
        path = _enclosing_path(symbol, known)
        value = churn_by_path.get(path, 0) if path is not None else 0
        result.append(replace(symbol, metrics=replace(symbol.metrics, churn_30d=value)))
    return result


def _symbol_index(
    nodes_by_path: Mapping[str, tuple[Node, ...]], checkouts: Collection[str] = ()
) -> dict[str, dict[str, str]]:
    """Map checkout to fully dotted Python names to symbol node ids.

    Identity is checkout-relative and scoped per checkout, so a symbol in one
    checkout is never reachable from a same-named module in another.
    """
    index: dict[str, dict[str, str]] = {}
    for path in sorted(nodes_by_path):
        module, _ = module_identity(path, checkouts)
        per_checkout = index.setdefault(checkout_of(path, checkouts), {})
        prefix = f"{path}::"
        for node in nodes_by_path[path]:
            if node.kind is not NodeKind.SYMBOL or not node.id.startswith(prefix):
                continue
            chain = [part.split("@", 1)[0] for part in node.id[len(prefix) :].split("::")]
            per_checkout.setdefault(f"{module}.{'.'.join(chain)}", node.id)
    return index


def build_snapshot_from_sources(
    sources: Mapping[str, str],
    *,
    repo_label: str = "repo",
    source_commit: str = "",
    analyzed_at: str = "1970-01-01T00:00:00+00:00",
    churn: Mapping[str, int] | None = None,
    checkouts: Collection[str] = (),
) -> GraphSnapshot:
    """Build a snapshot from in-memory sources, with no filesystem or git access.

    ``checkouts`` names the workspace checkouts a source path may be prefixed with.
    Module and symbol identity then resolve inside each checkout separately; node
    ids stay the workspace-relative source keys. Without it the sources are one
    repository and the empty checkout name holds the only index.
    """
    hierarchy = build_hierarchy(sources.keys(), repo_label)
    modules = module_index(hierarchy, checkouts)
    churn_by_path = dict(churn or {})
    nodes = tuple(
        replace(node, metrics=replace(node.metrics, churn_30d=churn_by_path.get(str(node.path), 0)))
        if node.path is not None
        else node
        for node in hierarchy
    )
    symbols: list[Node] = []
    edges = []
    owners = {path: checkout_of(path, checkouts) for path in sources}
    package_parts = {path: module_identity(path, checkouts)[1] for path in sources}
    # Resolve one checkout at a time: each checkout's symbol index is independent,
    # so only its own collectors must be alive together and a workspace never holds
    # every file's parse state at once.
    paths_by_owner: dict[str, list[str]] = {}
    for path in sorted(sources):
        paths_by_owner.setdefault(owners[path], []).append(path)
    parsed_by_path: dict[str, ParseResult] = {}
    for owner in sorted(paths_by_owner):
        paths = paths_by_owner[owner]
        collected = {
            path: collect_source(
                sources[path],
                module_id=path,
                package_parts=package_parts[path],
                known_modules=modules.get(owner, {}),
            )
            for path in paths
        }
        checkout_nodes = {path: module.nodes for path, module in collected.items()}
        symbol_index = _symbol_index(checkout_nodes, checkouts).get(owner, {})
        symbol_ids = frozenset(symbol_index.values())
        for path in paths:
            parsed_by_path[path] = resolve_source(collected.pop(path), symbol_index, symbol_ids)
    for path in sorted(sources):
        parsed = parsed_by_path.pop(path)
        symbols.extend(parsed.nodes)
        edges.extend(parsed.edges)
    known = {node.id: node for node in (*nodes, *symbols)}
    symbols = _with_inherited_churn(symbols, known, churn_by_path)
    result = aggregate(nodes + tuple(symbols), tuple(edges))
    return GraphSnapshot(
        source_repo=repo_label,
        source_commit=source_commit,
        analyzed_at=analyzed_at,
        nodes=result.nodes,
        edges=result.edges,
        ports=result.ports,
    )


def snapshot_counts(payload: Mapping[str, Any]) -> dict[str, int]:
    """Return artifact counts from a snapshot mapping; pure and JSON-ready."""
    return {
        "nodes": len(payload["nodes"]),
        "edges": len(payload["edges"]),
        "ports": len(payload["ports"]),
    }


def _churn_for_checkout(checkout: Path, *, days: int) -> Counter[str]:
    """Touches per tracked Python path, relative to ``checkout``."""
    log = git_output(checkout, "log", "--relative", f"--since={days} days ago", "--name-only", "--pretty=format:")
    return Counter(line for line in log.splitlines() if line.endswith(".py"))


def _is_git_work_tree(path: Path) -> bool:
    return git_output(path, "rev-parse", "--is-inside-work-tree").strip() == "true"


def churn_counts(repo_root: Path, *, days: int) -> dict[str, int]:
    """Count tracked-file touches in the last ``days`` days.

    A checkout (or a subdirectory of one) keeps paths relative to itself, so a
    symbol's enclosing path matches. A workspace root sums its repository
    checkouts and prefixes each path with the checkout name.
    """
    root = repo_root.resolve()
    if _is_git_work_tree(root):
        return dict(_churn_for_checkout(root, days=days))
    counts: Counter[str] = Counter()
    for checkout in repository_checkouts(root):
        for path, value in _churn_for_checkout(checkout, days=days).items():
            counts[f"{checkout.name}/{path}"] += value
    return dict(counts)


def source_identity(repo_root: Path) -> str:
    """Return a deterministic identity for the analyzed sources.

    A checkout reports its HEAD commit. A workspace root is not itself a
    repository, so it reports its checkouts as sorted ``name@sha`` pairs,
    comma-joined; a checkout with no commit yet contributes ``name@unborn``.
    The value is stable while the checkouts are unchanged and never empty when
    there is a checkout to read.
    """
    root = repo_root.resolve()
    head = git_output(root, "rev-parse", "HEAD").strip()
    if head:
        return head
    pairs = (
        f"{checkout.name}@{git_output(checkout, 'rev-parse', 'HEAD').strip() or 'unborn'}"
        for checkout in repository_checkouts(root)
    )
    return ",".join(sorted(pairs))


def build_snapshot(repo_root: Path, *, days: int = 30) -> GraphSnapshot:
    """Read a checkout or workspace root and build its snapshot."""
    paths = list_python_files(repo_root)
    sources = {path: (repo_root / path).read_text(encoding="utf-8", errors="ignore") for path in paths}
    return build_snapshot_from_sources(
        sources,
        repo_label=repo_root.name,
        source_commit=source_identity(repo_root),
        analyzed_at=datetime.now(UTC).isoformat(),
        churn=churn_counts(repo_root, days=days),
        checkouts=checkout_names(repo_root),
    )


def write_snapshot(snapshot: GraphSnapshot, out_path: Path) -> None:
    """Atomically write the derived snapshot artifact."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = out_path.with_name(f".{out_path.name}.tmp")
    payload: dict[str, Any] = snapshot.to_dict()
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, out_path)
