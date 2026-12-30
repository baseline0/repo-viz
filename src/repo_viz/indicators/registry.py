"""Resolve and run configured indicator evaluators.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| resolve performs dotted module:function lookup through importlib | indicators/registry.py:resolve | test_resolve_returns_callable |
| evaluate runs every enabled, trigger-matching indicator over every node | indicators/registry.py:evaluate | test_evaluate_runs_only_enabled_indicators |
| _evaluate_one enforces indicator's time budget with SIGALRM on main thread; worker thread runs without budget (signals main-thread only); caller owns deadline | indicators/registry.py:_evaluate_one | test_time_budget_is_enforced_on_the_main_thread, test_worker_thread_runs_without_a_signal_budget |
| write_results performs atomic write of derived indicator artifact | indicators/registry.py:write_results | test_snapshot_round_trip, test_validate_results_checks_version_and_rows |"""

from __future__ import annotations

import importlib
import json
import os
import signal
import threading
from collections.abc import Callable, Mapping
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from repo_viz.collection import TargetThresholds
from repo_viz.indicators.spec import (
    Evaluation,
    EvaluationContext,
    Indicator,
    IndicatorConfig,
    IndicatorResult,
    State,
)
from repo_viz.model import Node

Evaluator = Callable[[Node, EvaluationContext], Evaluation]


def resolve(compute: str) -> Evaluator:
    """Import the evaluator named by ``module:function``."""
    module_name, function_name = compute.split(":", 1)
    evaluator = getattr(importlib.import_module(module_name), function_name)
    if not callable(evaluator):
        raise TypeError(f"{compute} is not callable")
    return cast(Evaluator, evaluator)


def validate_config(config: IndicatorConfig) -> dict[str, Any]:
    """Check the config version and resolve every dotted evaluator target."""
    problems: list[str] = []
    if config.version != 1:
        problems.append(f"unsupported indicator config version: {config.version}")
    for indicator in config.indicators:
        try:
            resolve(indicator.compute)
        except Exception as cause:
            problems.append(f"{indicator.id}: {type(cause).__name__}: {cause}")
    return {
        "version": config.version,
        "indicators": len(config.indicators),
        "enabled": sum(1 for item in config.indicators if item.enabled),
        "problems": problems,
        "ok": not problems,
    }


def _evaluate_one(evaluator: Evaluator, node: Node, context: EvaluationContext, timeout: float) -> Evaluation:
    """Evaluate one node, enforcing the budget only where SIGALRM can be installed.

    Signals reach the main thread only, so the alarm-based budget is enforced
    there. A worker thread runs the evaluator without a timeout: it cannot be
    interrupted safely, and a caller that moves ``evaluate`` off the main thread
    owns the deadline (pinned by ``tests/unit/test_indicator_registry.py``).
    """
    if timeout <= 0 or threading.current_thread() is not threading.main_thread():
        return evaluator(node, context)

    def on_alarm(_signum: int, _frame: object) -> None:
        raise TimeoutError("indicator exceeded its time budget")

    previous = signal.signal(signal.SIGALRM, on_alarm)
    previous_timer = signal.setitimer(signal.ITIMER_REAL, timeout)
    try:
        return evaluator(node, context)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        if previous_timer[0] > 0:
            signal.setitimer(signal.ITIMER_REAL, *previous_timer)


def evaluate(
    config: IndicatorConfig,
    context: EvaluationContext,
    *,
    target_thresholds: TargetThresholds | None = None,
    target: str = "",
) -> tuple[IndicatorResult, ...]:
    """Return one result per enabled indicator per node for this trigger.

    A target-specific override merges over the indicator's configured thresholds;
    with no override the existing behaviour is unchanged.
    """
    now = datetime.now(UTC).isoformat()
    results: list[IndicatorResult] = []
    for indicator in config.enabled_for(context.trigger):
        evaluator = resolve(indicator.compute)
        thresholds = (
            target_thresholds.merged(indicator.id, indicator.thresholds, target)
            if target_thresholds and target
            else dict(indicator.thresholds)
        )
        scoped = replace(context, thresholds=thresholds) if thresholds else context
        for node in context.graph.nodes:
            try:
                evaluation = _evaluate_one(evaluator, node, scoped, indicator.timeout_seconds)
            except Exception as cause:  # a broken indicator must not break the view
                evaluation = Evaluation(State.NA, None, f"{type(cause).__name__}: {cause}")
            results.append(
                IndicatorResult(
                    indicator_id=indicator.id,
                    node_id=node.id,
                    trigger=context.trigger,
                    state=evaluation.state,
                    value=evaluation.value,
                    evidence=evaluation.evidence,
                    computed_at=now,
                )
            )
    return tuple(results)


def results_from_dict(payload: Mapping[str, Any]) -> tuple[IndicatorResult, ...]:
    """Rebuild stored indicator results from their JSON form."""
    return tuple(
        IndicatorResult(
            indicator_id=row["indicator_id"],
            node_id=row["node_id"],
            trigger=row["trigger"],
            state=State(row["state"]),
            value=row["value"],
            evidence=row["evidence"],
            computed_at=row["computed_at"],
        )
        for row in payload["results"]
    )


def validate_results(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Check an indicator-results artifact without a JSON-schema dependency."""
    problems: list[str] = []
    if payload.get("version") != 1:
        problems.append(f"unsupported results version: {payload.get('version')}")
    rows = payload.get("results")
    if not isinstance(rows, list):
        problems.append("results must be an array")
        rows = []
    required = {"indicator_id", "node_id", "trigger", "state", "value", "evidence", "computed_at"}
    states = {state.value for state in State}
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            problems.append(f"results[{index}] is not an object")
            continue
        missing = required - set(row)
        if missing:
            problems.append(f"results[{index}] missing {sorted(missing)}")
        if row.get("state") not in states:
            problems.append(f"results[{index}] has invalid state {row.get('state')!r}")
        if row.get("trigger") not in {"render", "change"}:
            problems.append(f"results[{index}] has invalid trigger {row.get('trigger')!r}")
    return {
        "version": payload.get("version"),
        "results": len(rows),
        "problems": problems,
        "ok": not problems,
    }


def results_to_dict(results: tuple[IndicatorResult, ...]) -> dict[str, Any]:
    """Return a JSON-ready indicator artifact."""
    items: list[dict[str, Any]] = []
    for result in results:
        item = asdict(result)
        item["state"] = result.state.value
        items.append(item)
    return {"version": 1, "results": items}


def write_results(results: tuple[IndicatorResult, ...], out_path: Path) -> None:
    """Atomically write the derived indicator artifact."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = out_path.with_name(f".{out_path.name}.tmp")
    temporary.write_text(
        json.dumps(results_to_dict(results), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, out_path)


def by_node(results: tuple[IndicatorResult, ...]) -> dict[str, tuple[IndicatorResult, ...]]:
    """Group results by node id for the viewer."""
    grouped: dict[str, list[IndicatorResult]] = {}
    for result in results:
        grouped.setdefault(result.node_id, []).append(result)
    return {node_id: tuple(items) for node_id, items in grouped.items()}


__all__ = ["Indicator", "Evaluator", "resolve", "evaluate", "write_results", "by_node"]
