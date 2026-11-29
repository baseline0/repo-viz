"""Collection jobs are validated and thresholds are scoped to their target."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from repo_viz.collection import CollectionJob, TargetThresholds, load_target_thresholds
from repo_viz.indicators.registry import evaluate
from repo_viz.indicators.spec import EvaluationContext, IndicatorConfig, IndicatorResult, State
from repo_viz.model import GraphSnapshot
from repo_viz.operations import collect_metrics


def test_collection_job_validates_trigger_days_and_target() -> None:
    with pytest.raises(ValueError, match="target"):
        CollectionJob(target="  ")
    with pytest.raises(ValueError, match="trigger"):
        CollectionJob(target="repo-viz", trigger="nightly")
    with pytest.raises(ValueError, match="days"):
        CollectionJob(target="repo-viz", days=-1)
    with pytest.raises(ValueError, match="TOML"):
        CollectionJob(target="repo-viz", config="thresholds.json")


def test_collection_job_round_trips_and_rejects_missing_target() -> None:
    job = CollectionJob(target="repo-viz", out_dir="data/repo-viz", trigger="change", days=7, coverage="cov.json")
    assert CollectionJob.from_dict(job.to_dict()) == job
    with pytest.raises(ValueError, match="target"):
        CollectionJob.from_dict({"trigger": "render"})


def test_target_thresholds_merge_only_for_matching_indicator() -> None:
    policy = TargetThresholds({"repo-viz": {"satd": {"violation": 2}}})
    assert policy.for_target("other") == {}
    assert policy.merged("satd", {"partial": 1}, "repo-viz") == {"partial": 1, "violation": 2}
    assert policy.merged("security", {"partial": 1}, "repo-viz") == {"partial": 1}
    assert policy.to_dict() == {"repo-viz": {"satd": {"violation": 2}}}
    with pytest.raises(ValueError, match="finite"):
        TargetThresholds({"repo-viz": {"satd": {"violation": float("nan")}}})


def test_load_target_thresholds_reads_optional_table(tmp_path: Path) -> None:
    config = tmp_path / "indicators.toml"
    config.write_text(
        "version = 1\n[arc]\nstart_deg = 315\nend_deg = 45\nstep_deg = 5\nfirst_deg = 320\n"
        '[targets."repo-viz".satd]\npartial = 2\nviolation = 5\n',
        encoding="utf-8",
    )
    assert load_target_thresholds(config).merged("satd", {}, "repo-viz") == {"partial": 2, "violation": 5}


def test_evaluate_applies_target_override(sample_snapshot: object, sample_config: IndicatorConfig) -> None:
    graph = sample_snapshot
    assert isinstance(graph, GraphSnapshot)
    path = next(node.path for node in graph.nodes if node.path)
    assert path is not None
    context = EvaluationContext(graph=graph, trigger="render", values={"satd": {path: 2.0}})

    def satd_state(rows: tuple[IndicatorResult, ...]) -> State:
        return next(row.state for row in rows if row.indicator_id == "satd" and row.node_id == path)

    baseline = evaluate(sample_config, context)
    assert satd_state(baseline) is State.PARTIAL

    policy = TargetThresholds({"repo-viz": {"satd": {"violation": 2}}})
    scoped = evaluate(sample_config, context, target_thresholds=policy, target="repo-viz")
    assert satd_state(scoped) is State.VIOLATION
    other = evaluate(sample_config, context, target_thresholds=policy, target="other")
    assert satd_state(other) is State.PARTIAL


def test_collect_metrics_uses_the_target_override(tmp_repo: Path, tmp_path: Path) -> None:
    """The full pipeline passes the job's target through to evaluation."""
    colors = "{ verified = '#fff', na = '#aaa', partial = '#f00', violation = '#c00' }"
    config = tmp_path / "indicators.toml"
    config.write_text(
        "version = 1\n[arc]\nstart_deg = 315\nend_deg = 45\nstep_deg = 5\nfirst_deg = 320\n"
        "[[indicators]]\nid = 'satd'\nlabel = 'SATD'\nglyph = 'bug'\nposition = 0\n"
        f"colors = {colors}\ncompute = 'repo_viz.indicators.builtin:satd'\nthresholds = {{ partial = 1 }}\n",
        encoding="utf-8",
    )
    plain = collect_metrics(tmp_repo, tmp_path / "plain", config)
    assert plain["target"] == tmp_repo.name

    config.write_text(
        config.read_text(encoding="utf-8") + f"\n[targets.{json.dumps(tmp_repo.name)}.satd]\nviolation = 1\n",
        encoding="utf-8",
    )
    scoped = collect_metrics(tmp_repo, tmp_path / "scoped", config)
    rows = json.loads(Path(scoped["indicators"]).read_text(encoding="utf-8"))["results"]
    states = {row["state"] for row in rows if row["indicator_id"] == "satd"}
    assert "violation" in states
    assert "violation" not in {
        row["state"]
        for row in json.loads(Path(plain["indicators"]).read_text(encoding="utf-8"))["results"]
        if row["indicator_id"] == "satd"
    }
