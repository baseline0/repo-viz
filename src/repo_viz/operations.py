"""Orchestration shared by the CLI and the generated API routes.

## Specification Map

- ``collect_metrics`` — build a snapshot, run producers, evaluate indicators, write artifacts.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from repo_viz.collection import CollectionJob, load_target_thresholds
from repo_viz.discovery import list_python_files
from repo_viz.indicators.producers import collect_values, coverage_from_json
from repo_viz.indicators.registry import evaluate, write_results
from repo_viz.indicators.spec import EvaluationContext, load_config
from repo_viz.snapshot import build_snapshot, write_snapshot


def collect_metrics(
    repo: Path,
    out_dir: Path,
    config: Path,
    *,
    trigger: str = "render",
    days: int = 30,
    coverage_path: str = "",
    target: str = "",
) -> dict[str, Any]:
    """Run the full static collection pipeline and return artifact locations."""
    job = CollectionJob(
        target=target or repo.name,
        out_dir=str(out_dir),
        trigger=trigger,
        days=days,
        coverage=coverage_path,
        config=str(config),
    )
    job_out_dir = Path(job.out_dir)
    job_config = Path(job.config)
    job_out_dir.mkdir(parents=True, exist_ok=True)
    graph_path = job_out_dir / "graph.json"
    results_path = job_out_dir / "indicators.json"
    snapshot = build_snapshot(repo, days=job.days)
    write_snapshot(snapshot, graph_path)
    values = collect_values(repo, list_python_files(repo), days=job.days)
    coverage = coverage_from_json(Path(job.coverage)) if job.coverage else {}
    context = EvaluationContext(graph=snapshot, trigger=job.trigger, values=values, coverage=coverage)
    results = evaluate(
        load_config(job_config),
        context,
        target_thresholds=load_target_thresholds(job_config),
        target=job.target,
    )
    write_results(results, results_path)
    return {
        "schema": snapshot.schema,
        "graph": str(graph_path),
        "indicators": str(results_path),
        "results": len(results),
        "trigger": job.trigger,
        "target": job.target,
    }
