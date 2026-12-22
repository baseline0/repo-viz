"""Antipattern detection, calibrated Cost/Blast/Squeeze calculation, and repository assessment.

## Specification Map

- ``compute_change_cost`` — estimate physical authoring effort and complexity.
- ``compute_blast_radius`` — estimate downstream breakage risk and API exposure.
- ``compute_lift`` — combined effort index (change_cost + blast_radius).
- ``compute_squeeze_breakdown`` — separate structural debt from capped hygiene noise.
- ``compute_roi`` — calculate ROI = squeeze / (change_cost + blast_radius) * 10.
- ``assign_tier`` — classify candidates into Tier A/B/C/D actionability buckets.
- ``classify_coupling`` / ``is_coupling_hub`` — split fan-in from fan-out; a hub needs
  both directions high, or high fan-out outside a data model.
- ``detect_antipatterns`` — classify architectural and code-health smells.
- ``is_test_path`` / ``candidate_origin`` — separate test-tier candidates from source.
- ``node_role`` — resolve a node's role, letting a file inherit its children's majority.
- ``local_evidence_snapshot`` / ``_values_by_owner`` / ``_owned_results`` — assessment
  reads each node's own tags and producer keys only, so one finding is scored once
  at its owner and never at both symbol and file.
- ``_without_owned_aggregates`` — leave only a file's module-level remainder after
  its symbol-owned producer entries are scored.
- ``apply_baseline_to_candidates`` — mark baseline-expected antipatterns and ratchet down.
- ``assess_repo`` — assess a repository and rank refactoring proposals by ROI and Tier,
  separately per origin (source and test); symbols are the default scope and
  ``include_files`` adds file and membrane containers; an optional
  ``ArtifactCache`` keyed by commit, indicator-config digest and per-file digests
  reuses a previous report.
- ``write_assessment`` / ``write_csv_ledger`` — atomic report and ledger artifacts.
- ``compact_assessment`` / ``compact_fleet_assessment`` — summary-only and top-N
  projections that preserve the established candidate order.
- ``walk_fleet`` — assess all matching fleet and tool repositories.
"""

from __future__ import annotations

import csv
import json
import os
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from repo_viz.audit import AuditFinding, AuditReport, audit_component
from repo_viz.baseline import (
    DEFAULT_BASELINE_RELPATH,
    BaselineOutcome,
    FalsePositiveBaseline,
    evaluate_baseline,
    load_baseline,
    write_baseline,
)
from repo_viz.cache import ArtifactCache, digest_file, digest_json
from repo_viz.constants import CONFIG_DIR
from repo_viz.discovery import git_output, list_python_files
from repo_viz.indicators.producers import collect_values
from repo_viz.indicators.registry import evaluate
from repo_viz.indicators.spec import EvaluationContext, IndicatorConfig, IndicatorResult, load_config
from repo_viz.model import GraphSnapshot, Metrics, Node, NodeKind
from repo_viz.roles import NodeRole, is_expected_for_role, role_from_tags
from repo_viz.snapshot import build_snapshot

ASSESSMENT_SCHEMA = "repo-viz/assessment@2"
FLEET_ASSESSMENT_SCHEMA = "repo-viz/fleet-assessment@2"
DEFAULT_INDICATOR_CONFIG = CONFIG_DIR / "indicators.toml"


class Antipattern:
    GOD_COMPONENT = "god_component"
    COGNITIVE_HOTSPOT = "cognitive_hotspot"
    COUPLING_HUB = "coupling_hub"
    BOUNDARY_LEAK = "boundary_leak"
    HYGIENE_ROT = "hygiene_rot"
    SATD_DEBT = "satd_debt"
    SECURITY_SMELL = "security_smell"
    EXCEPTION_SWALLOW = "exception_swallow"
    TIGHT_COUPLING = "tight_coupling"
    GLOBAL_STATE = "global_state"
    UNINJECTED_DEPENDENCY = "uninjected_dependency"
    BLOCKING_PERSISTENCE = "blocking_persistence"


class RefactorTier(StrEnum):
    TIER_A = "tier_a"  # High Squeeze, Contained Blast Radius -> Prime Agent Target
    TIER_B = "tier_b"  # High Squeeze, High Blast Radius -> Needs Architectural ADR / Human Review
    TIER_C = "tier_c"  # Hygiene / Style Backlog -> Pre-commit Ratchet / Linter candidate
    TIER_D = "tier_d"  # High Cost, Low Squeeze -> Defer (Deficit Trap)


class CandidateOrigin(StrEnum):
    SOURCE = "source"
    TEST = "test"


class CouplingKind(StrEnum):
    """Which direction(s) of a node's coupling dominate."""

    INBOUND = "inbound"
    OUTBOUND = "outbound"
    BIDIRECTIONAL = "bidirectional"
    BALANCED = "balanced"


_COUPLING_DIMENSION = 8  # one direction is "high" at this degree; the old total-only gate hid inbound hubs


def compute_change_cost(metrics: Metrics) -> float:
    """Estimate physical authoring effort and cognitive complexity.

    - Physical size: LOC scaled by ~1.0 unit per 50 lines.
    - Authoring friction: Cognitive complexity and cyclomatic branch points.
    - Volatility factor: Recent churn multiplier (active code has higher test/verify friction).
    """
    loc_factor = max(0.5, metrics.loc / 50.0)
    complexity_factor = (metrics.cognitive_complexity / 10.0) + (metrics.complexity / 15.0)
    churn_factor = 1.0 + (0.05 * min(metrics.churn_30d, 10))
    cost = (loc_factor + complexity_factor) * churn_factor
    return round(max(1.0, cost), 2)


def compute_blast_radius(node: Node, metrics: Metrics) -> float:
    """Estimate downstream breakage risk, caller dependency scope, and API exposure.

    - Inbound callers: fan_in heavily weighted (each caller represents breakage risk).
    - Outbound entanglements: fan_out lightly weighted.
    - Membrane / Container level: higher hierarchy rank = wider blast radius.
    - Public / Ingress exposure: framework receptors (.route, .get, etc.) carry higher risk.
    """
    caller_risk = 1.0 + (0.35 * metrics.fan_in)
    outbound_risk = 0.05 * metrics.fan_out

    kind_multiplier = 1.0
    if node.kind is NodeKind.MEMBRANE:
        kind_multiplier = 2.0
    elif node.kind is NodeKind.FILE:
        kind_multiplier = 1.4

    exposure_bonus = 1.0 if "ingress" in node.tags else 0.0

    radius = (caller_risk + outbound_risk + exposure_bonus) * kind_multiplier
    return round(max(1.0, radius), 2)


def compute_lift(metrics: Metrics) -> float:
    """Combined effort index for backward compatibility: change_cost + blast_radius."""
    # Approximate blast radius without node reference for pure metrics compatibility
    loc_factor = max(0.5, metrics.loc / 50.0)
    complexity_factor = (metrics.cognitive_complexity / 10.0) + (metrics.complexity / 15.0)
    churn_factor = 1.0 + (0.05 * min(metrics.churn_30d, 10))
    cost = max(1.0, (loc_factor + complexity_factor) * churn_factor)

    caller_risk = 1.0 + (0.35 * metrics.fan_in) + (0.05 * metrics.fan_out)
    return round(cost + caller_risk, 2)


def _finding_points(finding: AuditFinding) -> float:
    """Nominal structural points for one non-hygiene finding."""
    if finding.indicator_id in ("boundary", "arch_drift"):
        return 20.0 if finding.severity == "high" else 8.0
    if finding.indicator_id == "sentinel":
        return 15.0
    if finding.indicator_id == "coupling":
        return 10.0
    if finding.indicator_id == "satd":
        return 5.0
    if finding.indicator_id == "security":
        return 10.0 if finding.severity == "high" else 4.0
    return 10.0 if finding.severity == "high" else 4.0


def compute_squeeze_breakdown(
    findings: Sequence[AuditFinding],
    metrics: Metrics,
) -> tuple[float, float, float]:
    """Calculate structural squeeze vs hygiene squeeze.

    Returns:
        (total_squeeze, structural_squeeze, hygiene_squeeze)
    """
    structural = 0.0
    hygiene_findings = 0

    for finding in findings:
        if finding.indicator_id == "hygiene":
            hygiene_findings += 1
        else:
            structural += _finding_points(finding)

    # Cap hygiene points so typing noise cannot swamp architectural debt (max 4.0 pts)
    hygiene = min(hygiene_findings, 2) * 2.0

    # Cognitive load dividend
    if metrics.cognitive_complexity > 5:
        structural += (metrics.cognitive_complexity - 5) * 0.8

    # Friction dividend
    friction = metrics.cognitive_complexity * metrics.churn_30d
    if friction >= 20:
        structural += 10.0
    elif friction >= 8:
        structural += 4.0

    total = round(max(0.0, structural + hygiene), 2)
    return total, round(structural, 2), round(hygiene, 2)


def compute_squeeze(findings: Sequence[AuditFinding], metrics: Metrics) -> float:
    """Return total squeeze score."""
    total, _, _ = compute_squeeze_breakdown(findings, metrics)
    return total


def compute_roi(squeeze: float, change_cost: float, blast_radius: float) -> float:
    """Calculate the refactoring return on investment: squeeze / (cost + radius) * 10."""
    total_effort = change_cost + blast_radius
    if total_effort <= 0.0:
        return 0.0
    return round((squeeze / total_effort) * 10.0, 2)


def classify_coupling(metrics: Metrics) -> CouplingKind:
    """Name which direction(s) of coupling dominate for a node."""
    high_in = metrics.fan_in >= _COUPLING_DIMENSION
    high_out = metrics.fan_out >= _COUPLING_DIMENSION
    if high_in and high_out:
        return CouplingKind.BIDIRECTIONAL
    if high_in:
        return CouplingKind.INBOUND
    if high_out:
        return CouplingKind.OUTBOUND
    return CouplingKind.BALANCED


def is_coupling_hub(metrics: Metrics, role: NodeRole | None = None) -> bool:
    """A hub needs high fan-in and fan-out, or high fan-out outside a data model.

    Inbound-only nodes (widely imported leaves) are not hubs: they are stable
    surfaces, not bottlenecks. A data model's fan-out is usually field access,
    so it is split out rather than rewarded with a hub label.
    """
    high_in = metrics.fan_in >= _COUPLING_DIMENSION
    high_out = metrics.fan_out >= _COUPLING_DIMENSION
    if high_in and high_out:
        return True
    return high_out and role is not NodeRole.DATA_MODEL


def assign_tier(
    squeeze: float,
    structural_squeeze: float,
    change_cost: float,
    blast_radius: float,
    roi: float,
    antipatterns: Sequence[str],
) -> RefactorTier:
    """Assign candidate to an actionable decision tier."""
    # If findings are strictly hygiene/satd with minimal structural payoff -> Tier C
    if structural_squeeze <= 5.0 and set(antipatterns).issubset({Antipattern.HYGIENE_ROT, Antipattern.SATD_DEBT}):
        return RefactorTier.TIER_C

    # High payoff with manageable blast radius -> Tier A (Prime agent target)
    if structural_squeeze >= 18.0 and blast_radius <= 4.0 and change_cost <= 6.0 and roi >= 20.0:
        return RefactorTier.TIER_A

    # High payoff with wide blast radius -> Tier B (Architectural ADR required)
    if structural_squeeze >= 18.0 and blast_radius > 4.0:
        return RefactorTier.TIER_B

    # Moderate ROI with contained blast radius -> Tier A if structural payoff is solid
    if structural_squeeze >= 12.0 and blast_radius <= 3.0 and roi >= 15.0:
        return RefactorTier.TIER_A

    # Low payoff or poor ROI -> Tier D (Defer)
    return RefactorTier.TIER_D


def detect_antipatterns(
    node: Node,
    findings: Sequence[AuditFinding],
    *,
    role: NodeRole | None = None,
) -> tuple[str, ...]:
    """Identify architectural and structural antipatterns for a node."""
    patterns: list[str] = []
    metrics = node.metrics

    # God component: oversized LOC or high complexity + size
    if metrics.loc >= 350 or (metrics.loc >= 200 and metrics.complexity >= 15):
        patterns.append(Antipattern.GOD_COMPONENT)

    # Cognitive hotspot: high cognitive complexity with high churn
    if metrics.cognitive_complexity >= 15 and metrics.churn_30d >= 3:
        patterns.append(Antipattern.COGNITIVE_HOTSPOT)

    # Coupling hub: bidirectional bottleneck, or outbound outside a data model
    if is_coupling_hub(metrics, role):
        patterns.append(Antipattern.COUPLING_HUB)

    # Smells detected via findings and AST tags
    finding_indicators = {f.indicator_id for f in findings}
    if "boundary" in finding_indicators or "arch_drift" in finding_indicators:
        patterns.append(Antipattern.BOUNDARY_LEAK)
    if "hygiene" in finding_indicators:
        patterns.append(Antipattern.HYGIENE_ROT)
    if "satd" in finding_indicators:
        patterns.append(Antipattern.SATD_DEBT)
    if "security" in finding_indicators:
        patterns.append(Antipattern.SECURITY_SMELL)
    if "exception_swallow" in finding_indicators:
        patterns.append(Antipattern.EXCEPTION_SWALLOW)
    if "blocking_persistence" in finding_indicators:
        patterns.append(Antipattern.BLOCKING_PERSISTENCE)
    if "global_state" in node.tags:
        patterns.append(Antipattern.GLOBAL_STATE)
    if "uninjected_dependency" in node.tags:
        patterns.append(Antipattern.UNINJECTED_DEPENDENCY)
    if "tight_coupling" in node.tags:
        patterns.append(Antipattern.TIGHT_COUPLING)

    return tuple(sorted(dict.fromkeys(patterns)))


@dataclass(frozen=True, slots=True)
class RefactoringCandidate:
    """A prioritized refactoring candidate with decoupled cost, blast radius, and tiering."""

    node_id: str
    node_label: str
    path: str | None
    kind: str
    change_cost: float
    blast_radius: float
    lift: float
    squeeze: float
    structural_squeeze: float
    hygiene_squeeze: float
    roi: float
    tier: RefactorTier
    antipatterns: tuple[str, ...]
    suggested_actions: tuple[str, ...]
    findings_count: int
    metrics: dict[str, Any]
    origin: str = CandidateOrigin.SOURCE.value
    role: str = NodeRole.ORCHESTRATOR.value
    coupling_kind: str = CouplingKind.BALANCED.value
    fan_in: int = 0
    fan_out: int = 0
    rank: int = 0
    expected_for_role: tuple[str, ...] = ()
    expected_squeeze: float = 0.0
    baseline_expected: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["tier"] = self.tier.value if isinstance(self.tier, RefactorTier) else str(self.tier)
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> RefactoringCandidate:
        """Rebuild a candidate from its JSON form, restoring enums and tuples."""
        raw = dict(payload)
        raw["tier"] = RefactorTier(raw["tier"])
        for name in ("antipatterns", "suggested_actions", "expected_for_role", "baseline_expected"):
            raw[name] = tuple(raw.get(name, ()))
        return cls(**raw)


@dataclass(frozen=True, slots=True)
class RepoAssessment:
    """Repository-wide assessment summary with ranked refactoring proposals."""

    repo_name: str
    repo_path: str
    source_commit: str
    total_nodes: int
    degraded_nodes: int
    clean_nodes: int
    total_change_cost: float
    total_blast_radius: float
    total_squeeze: float
    average_roi: float
    tier_counts: dict[str, int]
    antipattern_counts: dict[str, int]
    candidates: tuple[RefactoringCandidate, ...]
    origin_counts: dict[str, int] = field(default_factory=dict)
    baseline_report: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    schema: str = ASSESSMENT_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["candidates"] = [c.to_dict() for c in self.candidates]
        return payload

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> RepoAssessment:
        """Rebuild a report from its JSON form; ``created_at`` is preserved so a cached rerun is byte-identical."""
        return cls(
            repo_name=str(payload["repo_name"]),
            repo_path=str(payload["repo_path"]),
            source_commit=str(payload["source_commit"]),
            total_nodes=int(payload["total_nodes"]),
            degraded_nodes=int(payload["degraded_nodes"]),
            clean_nodes=int(payload["clean_nodes"]),
            total_change_cost=float(payload["total_change_cost"]),
            total_blast_radius=float(payload["total_blast_radius"]),
            total_squeeze=float(payload["total_squeeze"]),
            average_roi=float(payload["average_roi"]),
            tier_counts=dict(payload["tier_counts"]),
            antipattern_counts=dict(payload["antipattern_counts"]),
            candidates=tuple(RefactoringCandidate.from_dict(raw) for raw in payload.get("candidates", ())),
            origin_counts=dict(payload.get("origin_counts", {})),
            baseline_report=dict(payload.get("baseline_report", {})),
            created_at=str(payload.get("created_at", "")),
            schema=str(payload.get("schema", ASSESSMENT_SCHEMA)),
        )


@dataclass(frozen=True, slots=True)
class FleetAssessment:
    """Fleet-wide assessment across all analyzed repositories."""

    total_repos: int
    total_candidates: int
    tier_distribution: dict[str, int]
    antipattern_distribution: dict[str, int]
    repo_summaries: list[dict[str, Any]]
    top_tier_a_candidates: list[dict[str, Any]]
    top_tier_b_candidates: list[dict[str, Any]]
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    schema: str = FLEET_ASSESSMENT_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def is_test_path(path: str | None) -> bool:
    """True when a path lives under a ``tests/`` directory."""
    if not path:
        return False
    return "tests" in Path(path).parts


def candidate_origin(path: str | None) -> CandidateOrigin:
    """Source or test tier for one candidate path."""
    return CandidateOrigin.TEST if is_test_path(path) else CandidateOrigin.SOURCE


def _resolve_path(node: Node, nodes_by_id: Mapping[str, Node]) -> str | None:
    """Resolve a symbol to its enclosing file path through the parent chain."""
    current: Node | None = node
    seen: set[str] = set()
    while current is not None and current.path is None and current.parent is not None:
        if current.parent in seen:
            break
        seen.add(current.parent)
        current = nodes_by_id.get(current.parent)
    return current.path if current is not None else None


def node_role(node: Node, child_roles: Sequence[NodeRole] = ()) -> NodeRole:
    """Resolve one node's role; a file without a tag takes its children's majority."""
    role = role_from_tags(node.tags)
    if role is NodeRole.ORCHESTRATOR and node.kind is NodeKind.FILE and child_roles:
        return Counter(child_roles).most_common(1)[0][0]
    return role


def local_evidence_snapshot(snapshot: GraphSnapshot) -> GraphSnapshot:
    """Assessment input: every node's own tags, never a descendant's rolled-up union.

    ``rollup_status`` keeps the viewer's union in ``Node.tags`` and the original
    evidence in ``Node.local_tags``; this projects the latter back onto ``tags`` for
    the assessment pipeline only.
    """
    return replace(snapshot, nodes=tuple(replace(node, tags=node.own_tags) for node in snapshot.nodes))


def _owner_path(
    key: str,
    nodes_by_id: Mapping[str, Node],
    path_by_id: Mapping[str, str | None],
) -> str | None:
    """File that owns a producer key: the exact node, or the file prefix of a symbol id.

    A producer can name a symbol with a plain ``path::Outer::inner`` id while the
    graph disambiguates a duplicate name as ``path::Outer@12::inner``; the file
    prefix is the same, so the aggregate is reduced by the finding either way.
    """
    path = path_by_id.get(key)
    if path is not None:
        return path
    head, separator, _ = key.partition("::")
    return head if separator and head in nodes_by_id else None


def _values_by_owner(
    values: Mapping[str, Mapping[str, float | str]],
    nodes_by_id: Mapping[str, Node],
    path_by_id: Mapping[str, str | None],
) -> tuple[dict[str, dict[str, float | str]], dict[str, dict[str, float | str]]]:
    """Split producer maps into container-owned and symbol-owned entries.

    A value keyed by a symbol is only visible while that symbol is scored; a
    container keeps its own keys. One file aggregate therefore cannot be stamped
    on every symbol the file contains.
    """
    container: dict[str, dict[str, float | str]] = defaultdict(dict)
    symbol: dict[str, dict[str, float | str]] = defaultdict(dict)
    for metric, entries in values.items():
        for key, value in entries.items():
            node = nodes_by_id.get(key)
            owned_by_symbol = (node is not None and node.kind is NodeKind.SYMBOL) or (
                node is None and "::" in key and _owner_path(key, nodes_by_id, path_by_id) is not None
            )
            target = symbol if owned_by_symbol else container
            target[metric][key] = value
    return dict(container), dict(symbol)


def _without_owned_aggregates(
    values: dict[str, dict[str, float | str]],
    symbol_values: Mapping[str, Mapping[str, float | str]],
    nodes_by_id: Mapping[str, Node],
    path_by_id: Mapping[str, str | None],
) -> dict[str, dict[str, float | str]]:
    """Reduce a file aggregate by the symbol entries it already contains.

    ``exception_swallow`` records both a file total and one entry per owning
    symbol. The remainder (module-level findings) stays at the file, so a finding
    is scored once, never at both levels.
    """
    for metric, entries in symbol_values.items():
        aggregate = values.get(metric)
        if not aggregate:
            continue
        owned: dict[str, float] = defaultdict(float)
        for key, value in entries.items():
            path = _owner_path(key, nodes_by_id, path_by_id)
            if path is not None and isinstance(value, (int, float)):
                owned[path] += float(value)
        for path, count in owned.items():
            current = aggregate.get(path)
            if not isinstance(current, (int, float)):
                continue
            remainder = float(current) - count
            if remainder <= 0:
                del aggregate[path]
            else:
                aggregate[path] = remainder
    return values


def _owned_results(
    config: IndicatorConfig,
    context: EvaluationContext,
    nodes_by_id: Mapping[str, Node],
    path_by_id: Mapping[str, str | None],
) -> tuple[IndicatorResult, ...]:
    """Evaluate every indicator once per node, with only that node's own producer keys.

    Containers are scored against container keys, symbols against symbol keys,
    and each pass keeps only the results of the nodes it owns.
    """
    container_values, symbol_values = _values_by_owner(context.values, nodes_by_id, path_by_id)
    container_values = _without_owned_aggregates(container_values, symbol_values, nodes_by_id, path_by_id)
    container_results = evaluate(config, replace(context, values=container_values))
    symbol_results = evaluate(config, replace(context, values=symbol_values))
    return tuple(
        result for result in container_results if nodes_by_id[result.node_id].kind is not NodeKind.SYMBOL
    ) + tuple(result for result in symbol_results if nodes_by_id[result.node_id].kind is NodeKind.SYMBOL)


def apply_baseline_to_candidates(
    candidates: Sequence[RefactoringCandidate],
    baseline: FalsePositiveBaseline,
    *,
    today: date | None = None,
) -> tuple[tuple[RefactoringCandidate, ...], BaselineOutcome]:
    """Mark baseline-expected antipatterns on candidates and report the ratchet."""
    observed = {(candidate.node_id, pattern) for candidate in candidates for pattern in candidate.antipatterns}
    outcome = evaluate_baseline(baseline, observed, today=today)
    updated = tuple(
        replace(
            candidate,
            baseline_expected=outcome.expected_for(candidate.node_id, candidate.antipatterns),
        )
        for candidate in candidates
    )
    return updated, outcome


_ASSESSMENT_CACHE_SCHEMA = "repo-viz/assessment-cache@1"


def _file_manifest(repo: Path, files: Sequence[str]) -> dict[str, str]:
    """Content digest of every tracked Python file, so a dirty checkout cannot reuse a stale report."""
    return {path: digest_file(repo / path) for path in files}


def _assessment_cache_key(
    repo: Path,
    files: Sequence[str],
    *,
    config_path: Path,
    baseline_path: Path,
    days: int,
    source_only: bool,
    include_files: bool,
) -> str:
    """Digest the report's inputs: commit, indicator config, baseline, file contents, window and scope.

    The per-file manifest is part of the key, so an uncommitted edit misses instead
    of reusing a stale report. The churn window is relative to now, so the current
    date is included too: a report from yesterday may have seen other commits.
    """
    return digest_json(
        {
            "schema": _ASSESSMENT_CACHE_SCHEMA,
            "repo": str(repo),
            "commit": git_output(repo, "rev-parse", "HEAD").strip(),
            "config": digest_file(config_path),
            "baseline": digest_file(baseline_path) if baseline_path.is_file() else "none",
            "files": _file_manifest(repo, files),
            "days": days,
            "source_only": source_only,
            "include_files": include_files,
            "window_end": datetime.now(UTC).date().isoformat(),
        }
    )


def assess_repo(
    repo_path: Path,
    *,
    days: int = 30,
    config_path: Path | None = None,
    source_only: bool = False,
    include_files: bool = False,
    baseline_path: Path | None = None,
    prune_baseline: bool = False,
    cache: ArtifactCache | None = None,
) -> RepoAssessment:
    """Run full static analysis on a repository and rank refactoring proposals by ROI and Tier.

    Source and test candidates are ranked separately (each origin restarts at rank
    1). ``source_only`` drops test-tier candidates. Candidates are symbols by
    default; ``include_files`` also scores file and membrane containers, where a
    producer's file aggregate is owned. A per-repo baseline at
    ``config/false-positive-baseline.toml`` marks expected antipatterns and is
    ratcheted down when ``prune_baseline`` is set.

    With a cache, the report is keyed by repository commit, indicator-config
    digest, baseline digest, per-file content manifest, churn window and scope.
    A hit returns the stored payload unchanged, so a rerun is byte-identical; a
    baseline prune mutates state and always misses.
    """
    repo = repo_path.resolve()
    repo_name = repo.name
    resolved_config = config_path or DEFAULT_INDICATOR_CONFIG
    resolved_baseline = baseline_path or (repo / DEFAULT_BASELINE_RELPATH)
    files = list_python_files(repo)

    cache_key: str | None = None
    if cache is not None and not prune_baseline:
        cache_key = _assessment_cache_key(
            repo,
            files,
            config_path=resolved_config,
            baseline_path=resolved_baseline,
            days=days,
            source_only=source_only,
            include_files=include_files,
        )
        entry = cache.get("assessment", cache_key)
        if entry is not None and isinstance(entry.get("payload"), dict):
            return RepoAssessment.from_dict(entry["payload"])

    snapshot = local_evidence_snapshot(build_snapshot(repo, days=days))
    values = collect_values(repo, files, days=days, cache=cache)
    nodes_by_id = {node.id: node for node in snapshot.nodes}
    path_by_id = {node.id: _resolve_path(node, nodes_by_id) for node in snapshot.nodes}
    context = EvaluationContext(graph=snapshot, trigger="render", values=values)
    results = _owned_results(load_config(resolved_config), context, nodes_by_id, path_by_id)

    origin_by_id = {node.id: candidate_origin(path_by_id[node.id]) for node in snapshot.nodes}
    base_roles = {node.id: role_from_tags(node.tags) for node in snapshot.nodes}
    child_roles: dict[str, list[NodeRole]] = defaultdict(list)
    for node in snapshot.nodes:
        if node.parent is not None:
            child_roles[node.parent].append(base_roles[node.id])
    role_by_id = {node.id: node_role(node, child_roles.get(node.id, ())) for node in snapshot.nodes}

    if baseline_path is not None:
        baseline = load_baseline(baseline_path)
    elif resolved_baseline.is_file():
        baseline = load_baseline(resolved_baseline)
    else:
        baseline = None

    candidates: list[RefactoringCandidate] = []
    antipattern_counter: Counter[str] = Counter()
    tier_counter: Counter[str] = Counter()
    origin_counter: Counter[str] = Counter()
    degraded_node_ids: set[str] = set()

    # Symbols are the default candidates; file and membrane containers are opt-in
    # because their evidence is an aggregate of what their descendants already own.
    for node in snapshot.nodes:
        if node.id in {".", "external"}:
            continue
        if not include_files and node.kind is not NodeKind.SYMBOL:
            continue
        origin = origin_by_id[node.id]
        if source_only and origin is CandidateOrigin.TEST:
            continue

        role = role_by_id[node.id]
        report: AuditReport = audit_component(snapshot, results, node.id)
        findings = tuple(
            replace(finding, expected_for_role=is_expected_for_role(role, finding.indicator_id))
            for finding in report.findings
        )
        expected_indicators = tuple(sorted({finding.indicator_id for finding in findings if finding.expected_for_role}))
        expected_squeeze = round(
            sum(
                _finding_points(finding)
                for finding in findings
                if finding.expected_for_role and finding.indicator_id != "hygiene"
            )
            + min(sum(1 for finding in findings if finding.expected_for_role and finding.indicator_id == "hygiene"), 2)
            * 2.0,
            2,
        )
        change_cost = compute_change_cost(node.metrics)
        blast_radius = compute_blast_radius(node, node.metrics)
        lift = round(change_cost + blast_radius, 2)
        squeeze, struct_sq, hyg_sq = compute_squeeze_breakdown(findings, node.metrics)
        roi = compute_roi(squeeze, change_cost, blast_radius)
        antipatterns = detect_antipatterns(node, findings, role=role)
        tier = assign_tier(squeeze, struct_sq, change_cost, blast_radius, roi, antipatterns)

        if findings or antipatterns or squeeze > 0:
            degraded_node_ids.add(node.id)
            tier_counter[tier.value] += 1
            origin_counter[origin.value] += 1
            for ap in antipatterns:
                antipattern_counter[ap] += 1

            candidates.append(
                RefactoringCandidate(
                    node_id=node.id,
                    node_label=node.label,
                    path=path_by_id[node.id],
                    kind=node.kind.value,
                    change_cost=change_cost,
                    blast_radius=blast_radius,
                    lift=lift,
                    squeeze=squeeze,
                    structural_squeeze=struct_sq,
                    hygiene_squeeze=hyg_sq,
                    roi=roi,
                    tier=tier,
                    antipatterns=antipatterns,
                    suggested_actions=report.suggested_actions,
                    findings_count=len(findings),
                    metrics=asdict(node.metrics),
                    origin=origin.value,
                    role=role.value,
                    coupling_kind=classify_coupling(node.metrics).value,
                    fan_in=node.metrics.fan_in,
                    fan_out=node.metrics.fan_out,
                    expected_for_role=expected_indicators,
                    expected_squeeze=expected_squeeze,
                )
            )

    baseline_report: dict[str, Any] = {}
    if baseline is not None:
        baseline_candidates, outcome = apply_baseline_to_candidates(candidates, baseline)
        candidates = list(baseline_candidates)
        baseline_report = outcome.to_report()
        if prune_baseline:
            write_baseline(outcome.ratcheted, resolved_baseline)

    # Rank each origin separately: source and test candidates never compete for a rank.
    # Within an origin, Tier A first, then B, D, C, then ROI descending.
    tier_order = {RefactorTier.TIER_A: 0, RefactorTier.TIER_B: 1, RefactorTier.TIER_D: 2, RefactorTier.TIER_C: 3}
    origin_order = {CandidateOrigin.SOURCE.value: 0, CandidateOrigin.TEST.value: 1}
    candidates.sort(
        key=lambda c: (origin_order.get(c.origin, 2), tier_order.get(c.tier, 4), -c.roi, -c.structural_squeeze)
    )
    rank_counter: Counter[str] = Counter()
    ranked: list[RefactoringCandidate] = []
    for candidate in candidates:
        rank_counter[candidate.origin] += 1
        ranked.append(replace(candidate, rank=rank_counter[candidate.origin]))
    candidates = ranked

    total_nodes = len(
        [
            node
            for node in snapshot.nodes
            if node.id not in {".", "external"} and not (source_only and origin_by_id[node.id] is CandidateOrigin.TEST)
        ]
    )
    total_degraded = len(degraded_node_ids)
    clean_nodes = max(0, total_nodes - total_degraded)
    total_cost = round(sum(c.change_cost for c in candidates), 2)
    total_radius = round(sum(c.blast_radius for c in candidates), 2)
    total_squeeze = round(sum(c.squeeze for c in candidates), 2)
    avg_roi = round(sum(c.roi for c in candidates) / len(candidates), 2) if candidates else 0.0

    assessment = RepoAssessment(
        repo_name=repo_name,
        repo_path=str(repo),
        source_commit=snapshot.source_commit,
        total_nodes=total_nodes,
        degraded_nodes=total_degraded,
        clean_nodes=clean_nodes,
        total_change_cost=total_cost,
        total_blast_radius=total_radius,
        total_squeeze=total_squeeze,
        average_roi=avg_roi,
        tier_counts=dict(tier_counter),
        antipattern_counts=dict(antipattern_counter),
        candidates=tuple(candidates),
        origin_counts=dict(origin_counter),
        baseline_report=baseline_report,
    )
    if cache is not None and cache_key is not None:
        cache.put("assessment", cache_key, {"payload": assessment.to_dict()})
    return assessment


def compact_assessment(
    payload: Mapping[str, Any],
    *,
    summary_only: bool = False,
    top: int | None = None,
) -> dict[str, Any]:
    """Trim a serialized assessment for compact output without reordering candidates.

    ``summary_only`` drops the candidate list; ``top`` keeps the first ``top``
    candidates of each origin because ranks restart per origin. Every other
    field is passed through unchanged.
    """
    compact = dict(payload)
    candidates = list(payload.get("candidates", ()))
    if summary_only:
        candidates = []
    elif top is not None:
        candidates = [candidate for candidate in candidates if int(candidate.get("rank", 0)) <= top]
    compact["candidates"] = candidates
    return compact


def compact_fleet_assessment(
    payload: Mapping[str, Any],
    *,
    summary_only: bool = False,
    top: int | None = None,
) -> dict[str, Any]:
    """Trim the fleet ledger's ranked top lists; repo summaries and counters stay."""
    compact = dict(payload)
    for key in ("top_tier_a_candidates", "top_tier_b_candidates"):
        items = list(payload.get(key, ()))
        if summary_only:
            items = []
        elif top is not None:
            items = items[:top]
        compact[key] = items
    return compact


def walk_fleet(
    projects_root: Path,
    patterns: Sequence[str] = ("fleet-*", "tool-*"),
    days: int = 30,
    config_path: Path | None = None,
    source_only: bool = False,
    include_files: bool = False,
    cache: ArtifactCache | None = None,
) -> FleetAssessment:
    """Walk all matching fleet and tool repos, assessing each and compiling a fleet ledger."""
    root = projects_root.resolve()
    repo_dirs: list[Path] = []
    for pattern in patterns:
        for entry in root.glob(pattern):
            if entry.is_dir() and (entry / "pyproject.toml").is_file():
                repo_dirs.append(entry)

    repo_dirs.sort(key=lambda p: p.name)
    repo_summaries: list[dict[str, Any]] = []
    all_candidates: list[dict[str, Any]] = []
    fleet_antipatterns: Counter[str] = Counter()
    fleet_tiers: Counter[str] = Counter()

    for r_dir in repo_dirs:
        try:
            assessment = assess_repo(
                r_dir,
                days=days,
                config_path=config_path,
                source_only=source_only,
                include_files=include_files,
                cache=cache,
            )
            for k, count in assessment.antipattern_counts.items():
                fleet_antipatterns[k] += count
            for t_val, count in assessment.tier_counts.items():
                fleet_tiers[t_val] += count

            repo_summaries.append(
                {
                    "repo": assessment.repo_name,
                    "path": assessment.repo_path,
                    "total_nodes": assessment.total_nodes,
                    "degraded_nodes": assessment.degraded_nodes,
                    "clean_nodes": assessment.clean_nodes,
                    "total_change_cost": assessment.total_change_cost,
                    "total_blast_radius": assessment.total_blast_radius,
                    "total_squeeze": assessment.total_squeeze,
                    "average_roi": assessment.average_roi,
                    "tier_counts": assessment.tier_counts,
                    "antipatterns": assessment.antipattern_counts,
                }
            )

            for cand in assessment.candidates:
                cand_dict = cand.to_dict()
                cand_dict["repo"] = assessment.repo_name
                all_candidates.append(cand_dict)
        except Exception as exc:  # noqa: BLE001
            repo_summaries.append(
                {
                    "repo": r_dir.name,
                    "path": str(r_dir),
                    "error": str(exc),
                }
            )

    tier_a = [c for c in all_candidates if c["tier"] == RefactorTier.TIER_A.value]
    tier_b = [c for c in all_candidates if c["tier"] == RefactorTier.TIER_B.value]

    # Repo and node id break exact score ties, so the top list is stable across runs.
    tier_a.sort(key=lambda c: (-c["roi"], -c["structural_squeeze"], c["repo"], c["node_id"]))
    tier_b.sort(key=lambda c: (-c["roi"], -c["structural_squeeze"], c["repo"], c["node_id"]))

    return FleetAssessment(
        total_repos=len(repo_dirs),
        total_candidates=len(all_candidates),
        tier_distribution=dict(fleet_tiers),
        antipattern_distribution=dict(fleet_antipatterns),
        repo_summaries=repo_summaries,
        top_tier_a_candidates=tier_a[:50],  # top 50 Tier A across the fleet
        top_tier_b_candidates=tier_b[:50],  # top 50 Tier B across the fleet
    )


def write_assessment(payload: dict[str, Any], out_path: Path) -> None:
    """Atomically write an assessment JSON file."""
    dir_path = Path(os.path.dirname(out_path.resolve()))
    dir_path.mkdir(parents=True, exist_ok=True)
    tmp_path = Path(str(out_path) + ".tmp")
    tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp_path, out_path)


def write_csv_ledger(candidates: Sequence[dict[str, Any]], out_path: Path) -> None:
    """Write flat CSV ledger for spreadsheet review and human auditing."""
    dir_path = Path(os.path.dirname(out_path.resolve()))
    dir_path.mkdir(parents=True, exist_ok=True)
    tmp_path = Path(str(out_path) + ".tmp")
    fieldnames = [
        "repo",
        "node_id",
        "node_label",
        "path",
        "kind",
        "origin",
        "role",
        "coupling_kind",
        "fan_in",
        "fan_out",
        "rank",
        "tier",
        "roi",
        "change_cost",
        "blast_radius",
        "squeeze",
        "structural_squeeze",
        "hygiene_squeeze",
        "expected_for_role",
        "expected_squeeze",
        "baseline_expected",
        "findings_count",
        "antipatterns",
    ]
    with tmp_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for c in candidates:
            row = dict(c)
            for key in ("antipatterns", "expected_for_role", "baseline_expected"):
                row[key] = ";".join(c.get(key, ()))
            writer.writerow(row)
    os.replace(tmp_path, out_path)
