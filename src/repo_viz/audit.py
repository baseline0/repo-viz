"""Deterministic, component-scoped audit reports from an existing snapshot and indicator results.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| audit_component is pure function; no filesystem/network/model calls; accepts flat result tuple or per-node index | audit.py:audit_component | test_audit_collects_only_degraded_findings |
| AuditReport is the versioned artifact shown in viewer and used by dispatch | audit.py:AuditReport | test_shared_work_item_request_matches_the_direct_assembly |
| AuditFinding.expected_for_role marks finding as ordinary for role; never suppresses | audit.py:AuditFinding.expected_for_role | test_shared_context_preserves_trigger_changes_and_producer_values |
| suggest_action derives action text from finding's own evidence: path:line locator, owning symbol, measured count; ACTIONS fallback | audit.py:suggest_action | test_actions_name_the_locator_symbol_and_measured_coupling |"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from repo_viz.indicators.spec import IndicatorResult, State
from repo_viz.model import GraphSnapshot, Metrics, Node

AUDIT_SCHEMA = "repo-viz/audit@1"

ACTIONS: dict[str, str] = {
    "security": "Review ingress/egress handlers and secret handling.",
    "boundary": "Replace private cross-boundary imports with a public interface.",
    "complexity": "Split the component around its largest decision point.",
    "hygiene": "Add the missing type annotations.",
    "sentinel": "Remove dead code or break up the oversized class.",
    "coverage": "Add tests for the uncovered paths.",
    "churn": "Investigate repeated changes and stabilise the interface.",
    "coupling": "Introduce an interface to reduce fan-in and fan-out.",
    "hotspot": "Prioritise this change hotspot for refactoring.",
    "satd": "Resolve the TODO/FIXME marker in this component.",
    "code_health": "Apply a focused code-health cleanup.",
    "arch_drift": "Reduce cross-boundary interactions from this membrane.",
    "cognitive_friction": "Flatten nested control flow in this component.",
    "cochange": "Look for a shared abstraction behind these co-changes.",
    "blocking_persistence": "Bound the persistence wait and shorten the connection's lifetime.",
    "test_smells": "Remove unit-test smells (sleep, direct network/subprocess, broad raises, duplicate, smoke-only, mock-heavy, tautological tests).",
    "exception_swallow": "Replace swallowed exceptions with explicit handling or re-raised errors.",
}

SEVERITY = {State.VIOLATION: "high", State.PARTIAL: "medium"}

_LOCATOR = re.compile(r"(?P<path>[\w./\\-]+\.[A-Za-z0-9]+):(?P<line>\d+)(?:\s+(?P<code>[A-Za-z_][\w-]*))?")

_ES_DETAILS = {
    "ES001": "Replace the bare except",
    "ES002": "Narrow the broad except",
    "ES003": "Handle or re-raise instead of a no-op handler",
    "ES004": "Replace contextlib.suppress with explicit handling",
}
_TS_DETAILS = {
    "TS001": "remove the sleep or inject a clock",
    "TS002": "replace the live network call with a stub or MockTransport",
    "TS003": "replace the subprocess call with an injected runner",
    "TS004": "catch the specific exception instead of a broad one",
    "TS005": "rename the duplicate test",
    "TS006": "assert an observable outcome instead of a smoke-only call",
    "TS007": "assert real behavior instead of mock interactions",
    "TS008": "replace the tautological assertion with a meaningful one",
}
_PERSISTENCE_DETAILS = {
    "missing_db_timeout": "Add a connect or busy timeout",
    "long_lived_connection": "Close the connection after the request",
    "persistence_in_request_handler": "Move the write off the request path",
    "sync_db_in_async_handler": "Use the async driver or a worker thread",
    "unbounded_db_retry": "Bound the retry loop with a deadline",
}


def _first_locator(evidence: str) -> tuple[str, int, str]:
    """First ``path:line [code]`` in evidence, or empty fields when there is none."""
    match = _LOCATOR.search(evidence)
    if match is None:
        return "", 0, ""
    return match.group("path"), int(match.group("line")), match.group("code") or ""


def suggest_action(
    indicator_id: str,
    *,
    value: str | float | None = None,
    evidence: str = "",
    node_label: str,
    path: str | None = None,
    metrics: Metrics | None = None,
) -> str:
    """Name the actual locator, symbol or count the finding came from."""
    target = path or node_label
    locator_path, line, code = _first_locator(evidence)
    where = f"{locator_path}:{line}" if locator_path else ""

    if indicator_id == "exception_swallow" and where:
        detail = _ES_DETAILS.get(code, "Narrow the caught exception or re-raise")
        rule = f" ({code})" if code else ""
        return f"{detail}{rule} at {where}."
    if indicator_id == "blocking_persistence" and where:
        detail = _PERSISTENCE_DETAILS.get(code, "Bound the persistence call")
        return f"{detail} at {where} and shorten the connection's lifetime."
    if indicator_id == "test_smells" and where:
        detail = _TS_DETAILS.get(code, "remove the smell")
        return f"Fix {code or 'the smell'} at {where}: {detail}."
    if indicator_id == "complexity":
        return f"Split {node_label} around its largest decision point ({value} complexity, {target})."
    if indicator_id == "sentinel":
        if value == "smell":
            return f"Extract cohesive helpers from {node_label} ({target})."
        if value == "global_state":
            return f"Inject the module-level state {node_label} reads as a parameter ({target})."
        if value == "uninjected_dependency":
            return f"Pass {node_label}'s dependencies through its constructor ({target})."
        if value == "duplicate":
            return f"Collapse the duplicated structure in {node_label} ({target})."
        if value == "tight_coupling":
            return f"Break {node_label}'s tight coupling behind an interface ({target})."
    if indicator_id == "coupling" and metrics is not None:
        return (
            f"Introduce an interface around {node_label}: "
            f"fan-in {metrics.fan_in}, fan-out {metrics.fan_out} ({target})."
        )
    if indicator_id == "boundary":
        if value == "cycle":
            return f"Break the import cycle through {node_label} ({target})."
        if value == "private_import":
            return f"Replace the private import in {node_label} with a public interface ({target})."
    if indicator_id == "security":
        return f"Review {value or 'ingress and egress'} handling in {node_label} ({target})."
    if indicator_id == "churn":
        return f"Stabilise {target} before changing it again ({value} touches in 30 days)."
    if indicator_id == "satd":
        return f"Resolve the TODO/FIXME marker in {target} ({value} marker(s))."
    if indicator_id == "coverage":
        return f"Add tests for {target} (coverage {value})."
    if indicator_id == "cochange":
        return f"Look for the shared abstraction behind {target}'s co-changes ({value} coupled edits)."
    if indicator_id == "hotspot":
        return f"Prioritise {node_label} for refactoring (hotspot {value}, {target})."
    if indicator_id == "cognitive_friction":
        return f"Flatten nested control flow in {node_label} ({value} friction, {target})."
    if indicator_id == "arch_drift":
        return f"Cut cross-boundary edges from {node_label} ({value} interactions)."
    if indicator_id == "hygiene":
        return f"Annotate {node_label} ({target})."
    return ACTIONS.get(indicator_id, "Investigate this indicator.")


@dataclass(frozen=True, slots=True)
class AuditFinding:
    """One degraded indicator and its suggested action."""

    indicator_id: str
    state: State
    severity: str
    value: str | float | None
    evidence: str
    action: str
    expected_for_role: bool = False


@dataclass(frozen=True, slots=True)
class AuditReport:
    """Component audit: metrics, findings and suggested actions."""

    node_id: str
    node_label: str
    path: str | None
    source_commit: str
    metrics: dict[str, Any]
    findings: tuple[AuditFinding, ...] = field(default_factory=tuple)
    suggested_actions: tuple[str, ...] = field(default_factory=tuple)
    repository: str = ""
    created_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    schema: str = AUDIT_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-ready mapping."""
        payload = asdict(self)
        payload["findings"] = [
            {**item, "state": item["state"].value if isinstance(item["state"], State) else item["state"]}
            for item in payload["findings"]
        ]
        return payload


def audit_component(
    snapshot: GraphSnapshot,
    results: tuple[IndicatorResult, ...] | Mapping[str, tuple[IndicatorResult, ...]],
    node_id: str,
    *,
    node: Node | None = None,
) -> AuditReport:
    """Build an audit for one node from already-computed evidence.

    ``results`` is the flat result tuple or a per-node index (``registry.by_node``);
    an index turns each audit into a lookup instead of a scan over every result.
    ``node`` skips the snapshot lookup when the caller already holds the node.
    """
    if node is None:
        node = next((item for item in snapshot.nodes if item.id == node_id), None)
    if node is None:
        raise ValueError(f"unknown node: {node_id}")
    owned: Iterable[IndicatorResult]
    if isinstance(results, Mapping):
        owned = results.get(node_id, ())
    else:
        owned = (result for result in results if result.node_id == node_id)
    findings = tuple(
        AuditFinding(
            indicator_id=result.indicator_id,
            state=result.state,
            severity=SEVERITY.get(result.state, "low"),
            value=result.value,
            evidence=result.evidence,
            action=suggest_action(
                result.indicator_id,
                value=result.value,
                evidence=result.evidence,
                node_label=node.label,
                path=node.path,
                metrics=node.metrics,
            ),
        )
        for result in owned
        if result.state in SEVERITY
    )
    actions = tuple(dict.fromkeys(finding.action for finding in findings))
    return AuditReport(
        node_id=node.id,
        node_label=node.label,
        path=node.path,
        source_commit=snapshot.source_commit,
        repository=snapshot.source_repo,
        metrics=asdict(node.metrics),
        findings=findings,
        suggested_actions=actions,
    )


def audit_from_artifacts(snapshot_path: Path, results_path: Path, node_id: str) -> AuditReport:
    """Load two derived artifacts and audit one node; host-side but fully testable."""
    from repo_viz.indicators.registry import results_from_dict

    snapshot = GraphSnapshot.from_dict(json.loads(snapshot_path.read_text(encoding="utf-8")))
    results = results_from_dict(json.loads(results_path.read_text(encoding="utf-8")))
    return audit_component(snapshot, results, node_id)


def write_report(report: AuditReport, out_path: Path) -> None:
    """Atomically write the derived audit artifact."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = out_path.with_name(f".{out_path.name}.tmp")
    temporary.write_text(json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, out_path)
