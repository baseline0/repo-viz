"""Snapshot construction: pure core plus a git-backed convenience wrapper.

## Specification Map

- ``build_snapshot_from_sources`` — deterministic and hermetic; the unit-tested core.
  A file's churn is inherited by its symbols, so every node reports the churn of
  the file that changed, not zero. It parses twice: the first pass indexes dotted
  symbol names, the second resolves calls on imported names to the defining symbol.
- ``_symbol_index`` — fully dotted Python name to symbol node id, repo-wide.
- ``churn_counts`` — reads tracked-file touches in the window from a checkout, a
  subdirectory (paths stay relative to it) or a workspace of checkouts (prefixed).
- ``build_snapshot`` — reads tracked files and git churn from a real checkout.
- ``write_snapshot`` — atomic write of the derived JSON artifact.
"""

from __future__ import annotations

import json
import os
from collections import Counter
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from repo_viz.aggregate import aggregate
from repo_viz.discovery import (
    build_hierarchy,
    git_output,
    list_python_files,
    module_dotted,
    module_index,
    repository_checkouts,
)
from repo_viz.model import GraphSnapshot, Node, NodeKind
from repo_viz.parsers.python_ast import ParseResult, parse_source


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


def _symbol_index(parsed: Mapping[str, ParseResult]) -> dict[str, str]:
    """Map fully dotted Python names to symbol node ids across the repository."""
    index: dict[str, str] = {}
    for path in sorted(parsed):
        module = module_dotted(path)
        prefix = f"{path}::"
        for node in parsed[path].nodes:
            if node.kind is not NodeKind.SYMBOL or not node.id.startswith(prefix):
                continue
            chain = [part.split("@", 1)[0] for part in node.id[len(prefix) :].split("::")]
            index.setdefault(f"{module}.{'.'.join(chain)}", node.id)
    return index


def build_snapshot_from_sources(
    sources: Mapping[str, str],
    *,
    repo_label: str = "repo",
    source_commit: str = "",
    analyzed_at: str = "1970-01-01T00:00:00+00:00",
    churn: Mapping[str, int] | None = None,
) -> GraphSnapshot:
    """Build a snapshot from in-memory sources, with no filesystem or git access."""
    hierarchy = build_hierarchy(sources.keys(), repo_label)
    modules = module_index(hierarchy)
    churn_by_path = dict(churn or {})
    nodes = tuple(
        replace(node, metrics=replace(node.metrics, churn_30d=churn_by_path.get(str(node.path), 0)))
        if node.path is not None
        else node
        for node in hierarchy
    )
    symbols: list[Node] = []
    edges = []
    package_parts = {path: tuple(path.split("/")[:-1]) for path in sources}
    first_pass = {
        path: parse_source(
            sources[path],
            module_id=path,
            package_parts=package_parts[path],
            known_modules=modules,
        )
        for path in sorted(sources)
    }
    symbol_index = _symbol_index(first_pass)
    for path in sorted(sources):
        parsed = parse_source(
            sources[path],
            module_id=path,
            package_parts=package_parts[path],
            known_modules=modules,
            known_symbols=symbol_index,
        )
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


def build_snapshot(repo_root: Path, *, days: int = 30) -> GraphSnapshot:
    """Read a checkout and build its snapshot."""
    paths = list_python_files(repo_root)
    sources = {path: (repo_root / path).read_text(encoding="utf-8", errors="ignore") for path in paths}
    return build_snapshot_from_sources(
        sources,
        repo_label=repo_root.name,
        source_commit=git_output(repo_root, "rev-parse", "HEAD").strip(),
        analyzed_at=datetime.now(UTC).isoformat(),
        churn=churn_counts(repo_root, days=days),
    )


def write_snapshot(snapshot: GraphSnapshot, out_path: Path) -> None:
    """Atomically write the derived snapshot artifact."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = out_path.with_name(f".{out_path.name}.tmp")
    payload: dict[str, Any] = snapshot.to_dict()
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, out_path)
