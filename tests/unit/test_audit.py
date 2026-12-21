"""Audit reports and work-item requests are pure functions of stored evidence."""

from __future__ import annotations

from pathlib import Path

import pytest

from repo_viz.audit import audit_component
from repo_viz.indicators.registry import write_results
from repo_viz.indicators.spec import IndicatorResult, State
from repo_viz.model import GraphSnapshot, Metrics, Node, NodeKind
from repo_viz.operations import context_from_snapshot
from repo_viz.snapshot import write_snapshot
from repo_viz.workitem import build_work_item_payload, work_item_request_from_artifacts


def _graph() -> GraphSnapshot:
    file_node = Node(
        id="pkg/a.py",
        label="a.py",
        kind=NodeKind.FILE,
        parent="pkg",
        lod_rank=3,
        path="pkg/a.py",
        metrics=Metrics(complexity=16, coverage=0.4, churn_30d=4),
    )
    return GraphSnapshot("sample-repo", "sha", "now", (file_node,), (), ())


def _results() -> tuple[IndicatorResult, ...]:
    return (
        IndicatorResult("complexity", "pkg/a.py", "render", State.VIOLATION, 16, "high", "now"),
        IndicatorResult("coverage", "pkg/a.py", "render", State.PARTIAL, 0.4, "low", "now"),
        IndicatorResult("security", "pkg/a.py", "render", State.VERIFIED, None, "ok", "now"),
    )


def test_audit_collects_only_degraded_findings() -> None:
    report = audit_component(_graph(), _results(), "pkg/a.py")
    assert [item.indicator_id for item in report.findings] == ["complexity", "coverage"]
    assert report.findings[0].severity == "high"
    assert report.findings[1].severity == "medium"
    assert len(report.suggested_actions) == 2
    assert report.metrics["complexity"] == 16


def test_work_item_payload_is_unauthorized_and_bounded() -> None:
    report = audit_component(_graph(), _results(), "pkg/a.py")
    payload = build_work_item_payload(report, snapshot="graph.json", results="indicators.json")
    assert payload["status"] == "idea"
    assert payload["repo"] == "sample-repo"
    assert payload["acceptance_criteria"][-1] == "just ci passes in sample-repo."
    assert payload["id"].startswith("rv-")
    assert payload["allowed_paths"] == ["pkg/a.py"]
    assert payload["intent_allowed_paths"] == ["pkg/a.py"]
    assert payload["test_cmd"] == "uv run pytest tests/"
    assert payload["suite_command"] == ["uv", "run", "pytest", "tests/"]
    assert payload["base_sha"] == "sha"
    assert payload["lease_authorization"] is None
    assert len(payload["description"].split()) >= 15
    assert "pkg/a.py" in payload["description"]
    assert payload["gate"] is None
    assert payload["gate_hash"] is None
    assert "graph.json" in payload["evidence"]["snapshot"]


def test_shared_work_item_request_matches_the_direct_assembly(tmp_path: Path) -> None:
    graph_path = tmp_path / "graph.json"
    results_path = tmp_path / "indicators.json"
    graph = _graph()
    results = _results()
    write_snapshot(graph, graph_path)
    write_results(results, results_path)
    direct = build_work_item_payload(
        audit_component(graph, results, "pkg/a.py"),
        snapshot=str(graph_path),
        results=str(results_path),
    )
    shared = work_item_request_from_artifacts(graph_path, results_path, "pkg/a.py")
    assert shared["status"] == "idea"
    assert shared["gate"] is None
    assert shared["findings"] == direct["findings"]
    assert shared["evidence"] == direct["evidence"]


def test_shared_context_preserves_trigger_changes_and_producer_values() -> None:
    context = context_from_snapshot(
        _graph(),
        trigger="change",
        changed_paths=("pkg/a.py",),
        values={"satd": {"pkg/a.py": 2}},
        coverage={"pkg/a.py": 0.5},
    )
    assert context.trigger == "change"
    assert context.changed_paths == ("pkg/a.py",)
    assert context.values == {"satd": {"pkg/a.py": 2}}
    assert context.coverage == {"pkg/a.py": 0.5}
    with pytest.raises(ValueError, match="trigger"):
        context_from_snapshot(_graph(), trigger="nightly")


def test_actions_name_the_locator_symbol_and_measured_coupling() -> None:
    graph = _graph()
    results = (
        IndicatorResult(
            "exception_swallow",
            "pkg/a.py",
            "render",
            State.VIOLATION,
            2,
            "pkg/a.py:95 ES002; pkg/a.py:120 ES003",
            "now",
        ),
        IndicatorResult("complexity", "pkg/a.py", "render", State.VIOLATION, 16, "complexity 16 > 15", "now"),
        IndicatorResult("coupling", "pkg/a.py", "render", State.PARTIAL, 20, "elevated coupling", "now"),
        IndicatorResult("sentinel", "pkg/a.py", "render", State.VIOLATION, "smell", "structural antipattern", "now"),
    )
    report = audit_component(graph, results, "pkg/a.py")
    actions = {finding.indicator_id: finding.action for finding in report.findings}

    assert "pkg/a.py:95" in actions["exception_swallow"]
    assert "ES002" in actions["exception_swallow"]
    assert "a.py" in actions["complexity"]
    assert "16" in actions["complexity"]
    assert "fan-in 0" in actions["coupling"]
    assert actions["sentinel"].startswith("Extract cohesive helpers from")


def test_action_for_an_unknown_indicator_stays_generic() -> None:
    graph = _graph()
    results = (IndicatorResult("mystery", "pkg/a.py", "render", State.PARTIAL, 1, "no locator", "now"),)
    report = audit_component(graph, results, "pkg/a.py")
    assert report.findings[0].action == "Investigate this indicator."
