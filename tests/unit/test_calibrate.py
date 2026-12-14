"""Calibration reports are pure functions of stored evidence, deterministic per seed."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from repo_viz.calibrate import LABELS, build_calibration_report
from repo_viz.cli import app
from repo_viz.indicators.registry import write_results
from repo_viz.indicators.spec import IndicatorResult, State
from repo_viz.model import GraphSnapshot, Metrics, Node, NodeKind
from repo_viz.snapshot import write_snapshot


def _graph(count: int = 6) -> GraphSnapshot:
    nodes = []
    for i in range(count):
        nodes.append(
            Node(
                id=f"pkg/f{i}.py",
                label=f"f{i}.py",
                kind=NodeKind.FILE,
                parent="pkg",
                lod_rank=3,
                path=f"pkg/f{i}.py",
                metrics=Metrics(complexity=3 + i, loc=10 * (i + 1)),
            )
        )
    return GraphSnapshot("sample-repo", "sha", "now", tuple(nodes), (), ())


def _result(indicator: str, node_id: str, state: State) -> IndicatorResult:
    return IndicatorResult(indicator, node_id, "render", state, None, "evidence", "now")


def _results() -> tuple[IndicatorResult, ...]:
    return (
        _result("hygiene", "pkg/f0.py", State.PARTIAL),
        _result("hygiene", "pkg/f1.py", State.PARTIAL),
        _result("hygiene", "pkg/f2.py", State.PARTIAL),
        _result("sentinel", "pkg/f2.py", State.VIOLATION),
        _result("coupling", "pkg/f3.py", State.VIOLATION),
        _result("coverage", "pkg/f4.py", State.PARTIAL),
        _result("security", "pkg/f5.py", State.VERIFIED),
    )


def test_report_counts_drivers_and_single_indicator_nodes() -> None:
    report = build_calibration_report(_graph(), _results(), sample_size=10, seed=0)

    assert report["schema"] == "repo-viz/calibration@1"
    assert report["repo"] == "sample-repo"
    assert report["total_nodes"] == 6
    assert report["degraded_nodes"] == 5
    assert report["violation_bearing_nodes"] == 2
    assert report["drivers"]["hygiene"] == {"partial": 3, "violation": 0, "nodes": 3}
    assert report["drivers"]["sentinel"]["violation"] == 1
    assert report["single_indicator_nodes"] == {"coupling": 1, "coverage": 1, "hygiene": 2}
    assert report["labels"] == list(LABELS)


def test_sample_is_capped_stratified_and_deterministic() -> None:
    graph, results = (
        _graph(10),
        tuple(_result("hygiene" if i % 2 == 0 else "sentinel", f"pkg/f{i}.py", State.PARTIAL) for i in range(10)),
    )
    first = build_calibration_report(graph, results, sample_size=4, seed=7)
    again = build_calibration_report(graph, results, sample_size=4, seed=7)

    assert first == again
    assert len(first["sample"]) == 4
    sampled = [row["node_id"] for row in first["sample"]]
    assert len(set(sampled)) == 4
    primaries = {
        row["violation_indicators"][0] if row["violation_indicators"] else row["partial_indicators"][0]
        for row in first["sample"]
    }
    assert primaries == {"hygiene", "sentinel"}
    assert all(row["human_label"] is None for row in first["sample"])


def test_sample_size_zero_and_oversize_are_bounded() -> None:
    graph, results = _graph(), _results()
    assert build_calibration_report(graph, results, sample_size=0)["sample"] == []
    oversize = build_calibration_report(graph, results, sample_size=999)
    assert len(oversize["sample"]) == oversize["degraded_nodes"]


def test_cli_calibrate_writes_report(tmp_path: Path) -> None:
    graph_path = tmp_path / "graph.json"
    results_path = tmp_path / "indicators.json"
    out = tmp_path / "calibration.json"
    write_snapshot(_graph(), graph_path)
    write_results(_results(), results_path)

    result = CliRunner().invoke(
        app,
        [
            "calibrate",
            "--snapshot",
            str(graph_path),
            "--results",
            str(results_path),
            "--out",
            str(out),
            "--sample-size",
            "3",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "top driver hygiene (3 nodes)" in result.output
    assert out.is_file()
