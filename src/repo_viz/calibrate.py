"""Calibration reports for indicator thresholds: driver breakdowns and labeled samples.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| build_calibration_report is a pure function over snapshot and stored indicator results | calibrate.py:build_calibration_report | test_report_counts_drivers_and_single_indicator_nodes |
| Sample is deterministic for a given seed and stratified by each node's primary (violation-first) indicator | ADR-007 § Decision (stratified deterministic sampling) | test_sample_is_capped_stratified_and_deterministic |
| Labels are human-supplied after the fact; this module never assigns one | calibrate.py:build_calibration_report (docstring) | docstring invariant (no automated test) |"""

from __future__ import annotations

import json
import os
import random
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from repo_viz.indicators.spec import IndicatorResult, State
from repo_viz.model import GraphSnapshot, Node, NodeKind

CALIBRATION_SCHEMA = "repo-viz/calibration@1"
LABELS = ("actionable", "informational", "false_positive", "duplicate", "out_of_scope")


def _degraded_nodes(
    snapshot: GraphSnapshot, results: tuple[IndicatorResult, ...]
) -> dict[str, tuple[set[str], set[str]]]:
    """Map node id -> (partial indicator ids, violation indicator ids) for degraded concrete nodes."""
    degraded: dict[str, tuple[set[str], set[str]]] = {}
    concrete = {
        node.id
        for node in snapshot.nodes
        if node.id not in {".", "external"} and not (node.kind is NodeKind.MEMBRANE and not node.path)
    }
    for result in results:
        if result.node_id not in concrete or result.state not in (State.PARTIAL, State.VIOLATION):
            continue
        partials, violations = degraded.setdefault(result.node_id, (set(), set()))
        (partials if result.state is State.PARTIAL else violations).add(result.indicator_id)
    return degraded


def _primary_indicator(partials: set[str], violations: set[str]) -> str:
    return sorted(violations)[0] if violations else sorted(partials)[0]


def _sample_row(node: Node, partials: set[str], violations: set[str]) -> dict[str, Any]:
    metrics = node.metrics
    return {
        "node_id": node.id,
        "label": node.label,
        "kind": node.kind.value,
        "path": node.path,
        "partial_indicators": sorted(partials),
        "violation_indicators": sorted(violations),
        "loc": metrics.loc,
        "complexity": metrics.complexity,
        "cognitive_complexity": metrics.cognitive_complexity,
        "fan_in": metrics.fan_in,
        "fan_out": metrics.fan_out,
        "churn_30d": metrics.churn_30d,
        "human_label": None,
        "notes": "",
    }


def build_calibration_report(
    snapshot: GraphSnapshot,
    results: tuple[IndicatorResult, ...],
    *,
    sample_size: int = 100,
    seed: int = 0,
) -> dict[str, Any]:
    """Summarize degraded-node drivers and draw a deterministic stratified labeling sample."""
    if sample_size < 0:
        raise ValueError("sample_size must be non-negative")
    nodes_by_id = {node.id: node for node in snapshot.nodes}
    degraded = _degraded_nodes(snapshot, results)

    drivers: dict[str, dict[str, int]] = {}
    for partials, violations in degraded.values():
        for indicator in partials:
            drivers.setdefault(indicator, {"partial": 0, "violation": 0, "nodes": 0})["partial"] += 1
            drivers[indicator]["nodes"] += 1
        for indicator in violations:
            drivers.setdefault(indicator, {"partial": 0, "violation": 0, "nodes": 0})["violation"] += 1
            drivers[indicator]["nodes"] += 1

    single_indicator: Counter[str] = Counter()
    for partials, violations in degraded.values():
        indicators = partials | violations
        if len(indicators) == 1:
            single_indicator[next(iter(indicators))] += 1

    strata: dict[str, list[str]] = defaultdict(list)
    for node_id, (partials, violations) in degraded.items():
        strata[_primary_indicator(partials, violations)].append(node_id)

    rng = random.Random(seed)
    shuffled: dict[str, list[str]] = {}
    for indicator in sorted(strata):
        members = sorted(strata[indicator])
        rng.shuffle(members)
        shuffled[indicator] = members

    sample: list[dict[str, Any]] = []
    while len(sample) < sample_size:
        progressed = False
        for indicator in sorted(shuffled):
            members = shuffled[indicator]
            if not members or len(sample) >= sample_size:
                continue
            node_id = members.pop()
            partials, violations = degraded[node_id]
            sample.append(_sample_row(nodes_by_id[node_id], partials, violations))
            progressed = True
        if not progressed:
            break

    total_nodes = len([n for n in snapshot.nodes if n.id not in {".", "external"}])
    return {
        "schema": CALIBRATION_SCHEMA,
        "repo": snapshot.source_repo,
        "source_commit": snapshot.source_commit,
        "seed": seed,
        "labels": list(LABELS),
        "total_nodes": total_nodes,
        "degraded_nodes": len(degraded),
        "violation_bearing_nodes": sum(1 for _, violations in degraded.values() if violations),
        "drivers": dict(sorted(drivers.items())),
        "single_indicator_nodes": dict(sorted(single_indicator.items())),
        "sample_size_requested": sample_size,
        "sample": sample,
    }


def calibration_from_artifacts(
    snapshot_path: Path, results_path: Path, *, sample_size: int = 100, seed: int = 0
) -> dict[str, Any]:
    """Load two derived artifacts and build the calibration report."""
    from repo_viz.indicators.registry import results_from_dict

    snapshot = GraphSnapshot.from_dict(json.loads(snapshot_path.read_text(encoding="utf-8")))
    results = results_from_dict(json.loads(results_path.read_text(encoding="utf-8")))
    return build_calibration_report(snapshot, results, sample_size=sample_size, seed=seed)


def write_calibration_report(payload: dict[str, Any], out_path: Path) -> None:
    """Atomically write the calibration report."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = out_path.with_name(f".{out_path.name}.tmp")
    temporary.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, out_path)


__all__ = [
    "CALIBRATION_SCHEMA",
    "LABELS",
    "build_calibration_report",
    "calibration_from_artifacts",
    "write_calibration_report",
]
