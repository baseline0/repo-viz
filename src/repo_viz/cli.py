"""Typer CLI for repo-viz: thin wrappers over testable functions.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| analyze builds and atomically writes a graph snapshot for a checkout | cli.py:analyze | test_analyze_writes_a_versioned_snapshot |
| summary prints counts from a snapshot | cli.py:summary | test_summary_prints_counts |
| evaluate_indicators runs configured evaluators with optional producers | cli.py:evaluate_indicators | test_indicators_use_the_repo_producer |
| check_indicators validates config and resolves every evaluator target | cli.py:check_indicators | test_check_indicators_resolves_compute_targets |
| assess/assess_fleet produces ROI-ranked refactoring candidates; --source-only, --baseline-prune, --summary-only, --top, cache under fleet state root | cli.py:assess, assess_fleet | test_audit_and_work_item_commands, test_assess_summary_only_and_top_flags |
| review_digests emits canonical review digests for stored structural artifacts | cli.py:review_digests | test_review_digests_cli_is_read_only_and_emits_one_json_object |
| workflows audits paved-road CLIs, de facto callers, and workflow drift | cli.py:workflows | test_render_markdown_and_cli_invocation |
| serve blocks on built viewer's static server | cli.py:serve | test_probes_and_artifacts (integration) |"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import typer

from repo_viz.audit import audit_from_artifacts, write_report
from repo_viz.autogen.api_expose import expose
from repo_viz.cache import open_cache
from repo_viz.discovery import list_python_files
from repo_viz.indicators.producers import collect_values, coverage_from_json
from repo_viz.indicators.registry import evaluate, validate_config, validate_results, write_results
from repo_viz.indicators.spec import load_config
from repo_viz.model import GraphSnapshot
from repo_viz.operations import collect_metrics, context_from_snapshot
from repo_viz.output import JsonOption, command_output
from repo_viz.review_digests import REVIEW_DIGEST_SCHEMA, build_review_digest_bundle
from repo_viz.settings import Settings
from repo_viz.snapshot import build_snapshot, snapshot_counts, write_snapshot
from repo_viz.web import serve as serve_viewer
from repo_viz.workitem import work_item_request_from_artifacts, write_work_item

app = typer.Typer(add_completion=False, no_args_is_help=True)
DATA_DIR = Settings.from_env().data_dir


def _artifact_path(value: str, name: str) -> Path:
    """Resolve an optional artifact path against the data directory."""
    return Path(value) if value else DATA_DIR / name


@app.command()
def analyze(
    repo: Path = typer.Option(..., "--repo", help="Repository checkout to analyze"),
    out: Path = typer.Option("graph.json", "--out", help="Snapshot output path"),
    days: int = typer.Option(30, min=0, help="Window for git churn"),
    json_output: bool = JsonOption,
) -> None:
    """Build a versioned graph snapshot from tracked Python files."""
    out = Path(out)
    with command_output(json_output) as out_stream:
        snapshot = build_snapshot(repo.resolve(), days=days)
        write_snapshot(snapshot, out)
        counts = snapshot_counts(snapshot.to_dict())
        out_stream.echo(
            f"{snapshot.schema}: {counts['nodes']} nodes, {counts['edges']} edges, {counts['ports']} ports -> {out}"
        )
        out_stream.data = {"schema": snapshot.schema, "out": str(out), **counts}


@app.command()
def summary(
    snapshot_path: Path = typer.Option(..., "--snapshot", help="Snapshot JSON to summarize"),
    json_output: bool = JsonOption,
) -> None:
    """Print node/edge/port counts from a snapshot."""
    snapshot_path = Path(snapshot_path)
    with command_output(json_output) as out_stream:
        counts = snapshot_counts(json.loads(snapshot_path.read_text(encoding="utf-8")))
        out_stream.echo(f"repo-viz/graph@1: {counts['nodes']} nodes, {counts['edges']} edges, {counts['ports']} ports")
        out_stream.data = counts


@app.command()
def evaluate_indicators(
    snapshot_path: Path = typer.Option(..., "--snapshot", help="Snapshot JSON to evaluate"),
    config: Path = typer.Option("config/indicators.toml", "--config"),
    out: Path = typer.Option("indicators.json", "--out"),
    trigger: str = typer.Option("render", "--trigger", help="render or change"),
    changed: str = typer.Option("", "--changed", help="Comma-separated changed paths"),
    repo: Path | None = typer.Option(None, "--repo", help="Checkout supplying producer values"),
    coverage: str = typer.Option("", "--coverage", help="pytest-cov JSON report"),
    json_output: bool = JsonOption,
) -> None:
    """Run configured indicator evaluators over a snapshot."""
    if trigger not in {"render", "change"}:
        raise typer.BadParameter("trigger must be render or change")
    config = Path(config)
    out = Path(out)
    repo = Path(repo) if repo is not None else None
    with command_output(json_output) as out_stream:
        graph = GraphSnapshot.from_dict(json.loads(snapshot_path.read_text(encoding="utf-8")))
        values = collect_values(repo.resolve(), list_python_files(repo.resolve())) if repo else {}
        context = context_from_snapshot(
            graph,
            trigger=trigger,
            changed_paths=tuple(item for item in changed.split(",") if item),
            values=values,
            coverage=coverage_from_json(Path(coverage)) if coverage else {},
        )
        results = evaluate(load_config(config), context)
        write_results(results, out)
        out_stream.echo(f"{len(results)} indicator results ({trigger}) -> {out}")
        out_stream.data = {"results": len(results), "trigger": trigger, "out": str(out)}


@app.command()
def check_indicators(
    config: Path = typer.Option("config/indicators.toml", "--config"),
    json_output: bool = JsonOption,
) -> None:
    """Validate indicator config and resolve every compute target."""
    config = Path(config)
    with command_output(json_output) as out_stream:
        report = validate_config(load_config(config))
        out_stream.echo(
            f"{report['indicators']} indicators, {report['enabled']} enabled, {len(report['problems'])} problems"
        )
        out_stream.data = report
        failed = not report["ok"]
    if failed:
        raise typer.Exit(1)


@app.command()
def check_results(
    results: str = typer.Option("indicators.json", "--results", help="Indicator results JSON"),
    json_output: bool = JsonOption,
) -> dict[str, Any]:
    """Validate an indicator-results artifact."""
    with command_output(json_output) as out_stream:
        report = validate_results(json.loads(Path(results).read_text(encoding="utf-8")))
        out_stream.echo(f"{report['results']} results, {len(report['problems'])} problems")
        out_stream.data = report
    return report


@app.command()
def review_digests(
    snapshot: Path = typer.Option(..., "--snapshot", help="Graph snapshot JSON to digest"),
    results: Path = typer.Option(..., "--results", help="Indicator results JSON to digest"),
    audit: str = typer.Option("", "--audit", help="Optional audit report JSON to digest"),
    config: str = typer.Option("", "--config", help="Optional indicator config TOML to digest"),
    trigger: str = typer.Option("", "--trigger", help="render or change; inferred from results when omitted"),
    json_output: bool = JsonOption,
) -> dict[str, Any]:
    """Emit canonical review digests for structural artifacts without writing files."""
    with command_output(json_output) as out_stream:
        bundle = build_review_digest_bundle(
            snapshot,
            results,
            audit_path=Path(audit) if audit else None,
            config_path=Path(config) if config else None,
            trigger=trigger or None,
        )
        payload = bundle.to_dict()
        out_stream.echo(
            f"{REVIEW_DIGEST_SCHEMA}: graph {payload['graph']['digest']}, indicators {payload['indicators']['digest']}"
        )
        out_stream.data = payload
    return payload


@app.command()
def serve(
    graph: Path = typer.Option(..., "--graph", help="Snapshot JSON to display"),
    host: str = typer.Option("127.0.0.1", help="Bind address"),
    port: int = typer.Option(8080, min=1, max=65535, help="Bind port"),
    config: Path = typer.Option("config/indicators.toml", "--config"),
    indicators: Path | None = typer.Option(None, "--indicators", help="Indicator results JSON"),
    json_output: bool = JsonOption,
) -> None:
    """Serve the built viewer, graph snapshot and indicator configuration."""
    graph = Path(graph)
    config = Path(config)
    indicators = Path(indicators) if indicators is not None else None
    with command_output(json_output) as out_stream:
        config_object = load_config(config) if config.is_file() else None
        out_stream.echo(f"serving {graph} on {host}:{port}")
        out_stream.data = {"graph": str(graph), "host": host, "port": port}
    serve_viewer(graph, host=host, port=port, config=config_object, indicators=indicators)


@app.command()
@expose(path="/api/v1/collect", method="POST")
def collect(
    repo: Path = typer.Option(..., "--repo", help="Checkout to collect from"),
    out_dir: str = typer.Option("data", "--out-dir", help="Artifact directory"),
    trigger: str = typer.Option("render", "--trigger", help="render or change"),
    days: int = typer.Option(30, "--days", min=0),
    coverage: str = typer.Option("", "--coverage", help="pytest-cov JSON report"),
    config: str = typer.Option("", "--config", help="Indicator config for this target repo"),
    json_output: bool = typer.Option(False, "--json"),
) -> dict[str, Any]:
    """Collect a snapshot, producer values and indicator results for an agent."""
    repo = Path(repo)
    resolved_out_dir = Path(out_dir)
    with command_output(json_output) as out_stream:
        report = collect_metrics(
            repo.resolve(),
            resolved_out_dir,
            Path(config) if config else Path(Settings.from_env().indicator_config or "config/indicators.toml"),
            trigger=trigger,
            days=days,
            coverage_path=coverage,
        )
        out_stream.echo(f"collected {report['results']} results -> {resolved_out_dir}")
        out_stream.data = report
    return report


@app.command()
def api(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8080, "--port", min=1, max=65535),
    json_output: bool = JsonOption,
) -> None:
    """Serve the authenticated FastAPI service."""
    from repo_viz.server import serve_api

    with command_output(json_output) as out_stream:
        out_stream.echo(f"serving API on {host}:{port}")
        out_stream.data = {"host": host, "port": port}
    serve_api(host=host, port=port)


@app.command()
@expose(path="/api/v1/audit", method="POST")
def audit(
    node: str = typer.Option(..., "--node", help="Node id to audit"),
    snapshot: str = typer.Option("", "--snapshot"),
    results: str = typer.Option("", "--results"),
    out: str = typer.Option("", "--out"),
    json_output: bool = JsonOption,
) -> dict[str, Any]:
    """Audit one component from existing artifacts."""
    with command_output(json_output) as out_stream:
        report = audit_from_artifacts(
            _artifact_path(snapshot, "graph.json"),
            _artifact_path(results, "indicators.json"),
            node,
        )
        if out:
            write_report(report, Path(out))
        payload = report.to_dict()
        out_stream.echo(f"{len(report.findings)} findings for {report.node_label}")
        out_stream.data = payload
    return payload


@app.command()
@expose(path="/api/v1/work-item", method="POST")
def prepare_work_item(
    node: str = typer.Option(..., "--node", help="Node id to prepare a request for"),
    snapshot: str = typer.Option("", "--snapshot"),
    results: str = typer.Option("", "--results"),
    out_dir: str = typer.Option("", "--out-dir"),
    json_output: bool = JsonOption,
) -> dict[str, Any]:
    """Prepare a human-authorized work-item request from an audit."""
    with command_output(json_output) as out_stream:
        graph_path = _artifact_path(snapshot, "graph.json")
        results_path = _artifact_path(results, "indicators.json")
        payload = work_item_request_from_artifacts(graph_path, results_path, node)
        paths = write_work_item(payload, _artifact_path(out_dir, "work-item")) if out_dir else {}
        payload["artifacts"] = paths
        out_stream.echo(f"prepared {payload['id']} ({payload['status']})")
        out_stream.data = payload
    return payload


@app.command()
def assess(
    repo: Path = typer.Option(..., "--repo", help="Repository checkout to assess"),
    out: str = typer.Option("", "--out", help="Optional output JSON path for the assessment report"),
    days: int = typer.Option(30, "--days", min=0, help="Window for git churn"),
    config: str = typer.Option("", "--config", help="Optional indicator configuration path"),
    source_only: bool = typer.Option(False, "--source-only", help="Drop test-tier candidates"),
    baseline_prune: bool = typer.Option(
        False,
        "--baseline-prune",
        help="Rewrite the false-positive baseline with stale and expired entries removed",
    ),
    summary_only: bool = typer.Option(False, "--summary-only", help="Omit ranked candidates from the report"),
    top: int | None = typer.Option(None, "--top", min=1, help="Keep only the top N candidates per origin"),
    cache_dir: str = typer.Option("", "--cache-dir", help="Assessment cache directory (default: fleet state root)"),
    no_cache: bool = typer.Option(False, "--no-cache", help="Bypass the assessment cache"),
    json_output: bool = JsonOption,
) -> dict[str, Any]:
    """Assess a repository, computing Lift, Squeeze, and ROI-ranked refactoring candidates."""
    from repo_viz.assessment import assess_repo, compact_assessment, write_assessment

    cache = open_cache(enabled=not no_cache, directory=Path(cache_dir) if cache_dir else None)
    with command_output(json_output) as out_stream:
        assessment = assess_repo(
            repo,
            days=days,
            config_path=Path(config) if config else None,
            source_only=source_only,
            prune_baseline=baseline_prune,
            cache=cache,
        )
        payload = compact_assessment(assessment.to_dict(), summary_only=summary_only, top=top)
        if out:
            write_assessment(payload, Path(out))
        out_stream.echo(
            f"Assessed {assessment.repo_name}: {assessment.degraded_nodes}/{assessment.total_nodes} degraded nodes, "
            f"{len(assessment.candidates)} refactoring candidates, avg ROI {assessment.average_roi}"
        )
        out_stream.data = payload
    return payload


@app.command()
def assess_fleet(
    root: Path = typer.Option(..., "--root", help="Root directory containing fleet-* and tool-* repositories"),
    patterns: str = typer.Option("fleet-*,tool-*", "--patterns", help="Comma-separated glob patterns to match"),
    out: str = typer.Option("", "--out", help="Optional output JSON path for the fleet assessment"),
    csv: str = typer.Option("", "--csv", help="Optional output CSV path for the candidate ledger"),
    days: int = typer.Option(30, "--days", min=0, help="Window for git churn"),
    config: str = typer.Option("", "--config", help="Optional indicator configuration path"),
    source_only: bool = typer.Option(False, "--source-only", help="Drop test-tier candidates"),
    summary_only: bool = typer.Option(False, "--summary-only", help="Omit ranked candidate lists from the ledger"),
    top: int | None = typer.Option(None, "--top", min=1, help="Keep only the top N candidates per tier"),
    cache_dir: str = typer.Option("", "--cache-dir", help="Assessment cache directory (default: fleet state root)"),
    no_cache: bool = typer.Option(False, "--no-cache", help="Bypass the assessment cache"),
    json_output: bool = JsonOption,
) -> dict[str, Any]:
    """Walk all fleet and tool repositories, compiling a unified antipattern and refactoring ledger."""
    from repo_viz.assessment import compact_fleet_assessment, walk_fleet, write_assessment, write_csv_ledger

    pattern_list = tuple(p.strip() for p in patterns.split(",") if p.strip())
    cache = open_cache(enabled=not no_cache, directory=Path(cache_dir) if cache_dir else None)
    with command_output(json_output) as out_stream:
        fleet_assessment = walk_fleet(
            root,
            patterns=pattern_list,
            days=days,
            config_path=Path(config) if config else None,
            source_only=source_only,
            cache=cache,
        )
        payload = compact_fleet_assessment(fleet_assessment.to_dict(), summary_only=summary_only, top=top)
        if out:
            write_assessment(payload, Path(out))
        if csv:
            combined = payload["top_tier_a_candidates"] + payload["top_tier_b_candidates"]
            write_csv_ledger(combined, Path(csv))
        out_stream.echo(
            f"Fleet assessment complete: {fleet_assessment.total_repos} repos, "
            f"{fleet_assessment.total_candidates} total refactoring candidates identified "
            f"({len(payload['top_tier_a_candidates'])} Tier A, {len(payload['top_tier_b_candidates'])} Tier B)"
        )
        out_stream.data = payload
    return payload


@app.command()
def calibrate(
    snapshot: str = typer.Option("", "--snapshot", help="Graph snapshot JSON (defaults to data dir graph.json)"),
    results: str = typer.Option("", "--results", help="Indicator results JSON (defaults to data dir indicators.json)"),
    out: Path = typer.Option("calibration.json", "--out", help="Calibration report output path"),
    sample_size: int = typer.Option(
        100, "--sample-size", min=0, help="Number of degraded nodes to sample for labeling"
    ),
    seed: int = typer.Option(0, "--seed", help="Deterministic sampling seed"),
    json_output: bool = JsonOption,
) -> dict[str, Any]:
    """Build a threshold-calibration report: degraded-node drivers plus a stratified labeling sample."""
    from repo_viz.calibrate import calibration_from_artifacts, write_calibration_report

    with command_output(json_output) as out_stream:
        payload = calibration_from_artifacts(
            _artifact_path(snapshot, "graph.json"),
            _artifact_path(results, "indicators.json"),
            sample_size=sample_size,
            seed=seed,
        )
        write_calibration_report(payload, Path(out))
        drivers = payload["drivers"]
        top = max(drivers.items(), key=lambda item: item[1]["nodes"], default=("none", {"nodes": 0}))
        out_stream.echo(
            f"calibration: {payload['degraded_nodes']}/{payload['total_nodes']} degraded nodes, "
            f"top driver {top[0]} ({top[1]['nodes']} nodes), sample {len(payload['sample'])} -> {out}"
        )
        out_stream.data = payload
    return payload


@app.command()
def workflows(
    repo: Path = typer.Option(..., "--repo", help="Repository checkout to audit"),
    output_format: str = typer.Option("markdown", "--format", help="Output format: markdown or json"),
    out: str = typer.Option("", "--out", help="Optional output file path"),
    json_output: bool = JsonOption,
) -> dict[str, Any]:
    """Audit paved-road CLI commands, de facto callers, and workflow drift."""
    from repo_viz.workflow_audit import audit_workflows, render_workflow_audit_markdown

    if output_format not in {"markdown", "json"}:
        raise typer.BadParameter("format must be markdown or json")

    emit_json = json_output or output_format == "json"
    report = audit_workflows(Path(repo))
    payload = report.to_dict()
    rendered_md = render_workflow_audit_markdown(report)
    if out:
        out_path = Path(out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n" if emit_json else rendered_md,
            encoding="utf-8",
        )
    with command_output(emit_json) as out_stream:
        out_stream.echo(rendered_md)
        out_stream.data = payload
    return payload


@app.command("justfile-audit")
def justfile_audit_cmd(
    repo: Path = typer.Option(..., "--repo", help="Repository checkout containing a justfile to audit"),
    output_format: str = typer.Option("markdown", "--format", help="Output format: markdown or json"),
    out: str = typer.Option("", "--out", help="Optional output file path"),
    json_output: bool = JsonOption,
) -> dict[str, Any]:
    """Optional evaluation: audit a repo's justfile for duplicates, naming, docs, and lifecycle coverage."""
    from repo_viz.justfile_audit import audit_justfile, render_justfile_audit_markdown

    if output_format not in {"markdown", "json"}:
        raise typer.BadParameter("format must be markdown or json")

    emit_json = json_output or output_format == "json"
    payload = audit_justfile(Path(repo))
    rendered_md = render_justfile_audit_markdown(payload)
    if out:
        out_path = Path(out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(payload, indent=2, sort_keys=True) + "\n" if emit_json else rendered_md,
            encoding="utf-8",
        )
    with command_output(emit_json) as out_stream:
        out_stream.echo(rendered_md)
        out_stream.data = payload
    return payload


@app.command("config-env-graph")
def config_env_graph(
    repo: Path = typer.Option(..., "--repo", help="Repository checkout to scan"),
    output_format: str = typer.Option("json", "--format", help="Output format: json or d2"),
    include_state: bool = typer.Option(
        False, "--include-state", help="Include state/log targets (default: config targets only)"
    ),
    out: str = typer.Option("", "--out", help="Optional output file path"),
    json_output: bool = JsonOption,
) -> dict[str, Any]:
    """Scan a repository static-only for host-config contention and env-var coupling."""
    from repo_viz.config_env_graph import analyze_config_env_graph, render_config_env_graph_d2

    if output_format not in {"json", "d2"}:
        raise typer.BadParameter("format must be json or d2")

    report = analyze_config_env_graph(Path(repo), include_state=include_state)
    payload = report.to_dict()
    rendered = (
        json.dumps(payload, indent=2, sort_keys=True) + "\n"
        if output_format == "json"
        else render_config_env_graph_d2(report)
    )
    if out:
        out_path = Path(out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    emit_json = json_output or output_format == "json"
    with command_output(emit_json) as out_stream:
        summary = f"{report.counts['targets']} targets, {report.counts['env_vars']} env vars"
        out_stream.echo(rendered if output_format == "d2" else summary)
        out_stream.data = payload
    return payload


@app.command("tool-audit")
def tool_audit(
    root: str = typer.Option("", "--root", help="Root projects directory (defaults to ~/projects)"),
    prefix: str = typer.Option("tool-", "--prefix", help="Directory prefix to score"),
    stale_days: int = typer.Option(60, "--stale-days", min=0, help="Days since last commit to flag as stale"),
    small_loc: int = typer.Option(500, "--small-loc", min=0, help="Python LOC threshold for merge candidates"),
    exclude_fleet: bool = typer.Option(
        False, "--exclude-fleet", help="Ignore fleet-*, infrastructure, and portfolio-ops callers"
    ),
    code_only: bool = typer.Option(
        False, "--code-only", help="Scan .py, pyproject.toml, and justfile only (skip docs/manifests)"
    ),
    json_output: bool = JsonOption,
) -> list[dict[str, Any]]:
    """Score matching repos on recency, Python LOC, and cross-repo callers."""
    from repo_viz.tool_audit import audit_tool_repos, render_tool_audit_table

    resolved = (Path(root) if root else Path.home() / "projects").expanduser().resolve()
    reports = audit_tool_repos(
        resolved,
        prefix=prefix,
        stale_days=stale_days,
        small_loc=small_loc,
        exclude_fleet=exclude_fleet,
        code_only=code_only,
    )
    if not reports:
        raise typer.BadParameter(f"No directories starting with '{prefix}' found in {resolved}")

    payload = [report.to_dict() for report in reports]
    with command_output(json_output) as out_stream:
        if not json_output:
            out_stream.echo(render_tool_audit_table(reports, title=f"Repo Audit: {resolved}/{prefix}*"))
        out_stream.data = payload
    return payload


if __name__ == "__main__":
    app()
