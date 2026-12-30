"""Validated collection jobs and per-target indicator thresholds.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| CollectionJob is one validated description of a collection run | collection.py:CollectionJob | test_collection_job_validates_trigger_days_and_target |
| TargetThresholds holds threshold overrides keyed by target and indicator | collection.py:TargetThresholds | test_target_thresholds_merge_only_for_matching_indicator |
| load_target_thresholds reads overrides from an indicator TOML file | collection.py:load_target_thresholds | test_load_target_thresholds_reads_optional_table |"""

from __future__ import annotations

import math
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from repo_viz.indicators.spec import VALID_TRIGGERS

Overrides = dict[str, dict[str, dict[str, float]]]


def _finite(value: object, label: str) -> float:
    """Return a finite float or fail closed on a non-numeric threshold."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{label} must be finite")
    return result


@dataclass(frozen=True, slots=True)
class CollectionJob:
    """A collection run with validated target, trigger and artifact settings."""

    target: str
    out_dir: str = "data"
    trigger: str = "render"
    days: int = 30
    coverage: str = ""
    config: str = ""

    def __post_init__(self) -> None:
        if not self.target.strip():
            raise ValueError("collection job needs a target")
        if not self.out_dir.strip():
            raise ValueError("collection job needs an output directory")
        if self.trigger not in VALID_TRIGGERS:
            raise ValueError("trigger must be render or change")
        if self.days < 0:
            raise ValueError("days must be non-negative")
        if self.config and not self.config.endswith(".toml"):
            raise ValueError("config must be a TOML path")

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-ready description of this job."""
        return {
            "target": self.target,
            "out_dir": self.out_dir,
            "trigger": self.trigger,
            "days": self.days,
            "coverage": self.coverage,
            "config": self.config,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> CollectionJob:
        """Validate and rebuild a job from a stored or API-supplied mapping."""
        if "target" not in payload:
            raise ValueError("collection job needs a target")
        return cls(
            target=str(payload["target"]),
            out_dir=str(payload.get("out_dir", "data")),
            trigger=str(payload.get("trigger", "render")),
            days=int(payload.get("days", 30)),
            coverage=str(payload.get("coverage", "")),
            config=str(payload.get("config", "")),
        )


@dataclass(frozen=True, slots=True)
class TargetThresholds:
    """Threshold overrides for named targets, keyed by indicator id."""

    overrides: Mapping[str, Mapping[str, Mapping[str, float]]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for target, indicators in self.overrides.items():
            if not target.strip():
                raise ValueError("target name must not be empty")
            for indicator_id, thresholds in indicators.items():
                if not indicator_id.strip():
                    raise ValueError("indicator id must not be empty")
                for name, value in thresholds.items():
                    if not name.strip():
                        raise ValueError("threshold name must not be empty")
                    _finite(value, f"{target}.{indicator_id}.{name}")

    def for_target(self, target: str) -> Mapping[str, Mapping[str, float]]:
        """Return the overrides that apply to one target."""
        return self.overrides.get(target, {})

    def merged(self, indicator_id: str, base: Mapping[str, float], target: str) -> dict[str, float]:
        """Overlay target thresholds on an indicator's configured thresholds."""
        return {**base, **self.for_target(target).get(indicator_id, {})}

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-ready mapping of all overrides."""
        return {
            target: {indicator: dict(values) for indicator, values in indicators.items()}
            for target, indicators in self.overrides.items()
        }


def load_target_thresholds(path: Path) -> TargetThresholds:
    """Read the optional ``[targets]`` table from an indicator config."""
    raw: dict[str, Any] = tomllib.loads(path.read_text(encoding="utf-8"))
    targets = raw.get("targets", {})
    if not isinstance(targets, dict):
        raise ValueError("targets must be a TOML table")
    overrides: Overrides = {}
    for target, indicators in targets.items():
        if not isinstance(indicators, dict):
            raise ValueError(f"targets.{target} must be a TOML table")
        by_indicator: dict[str, dict[str, float]] = {}
        for indicator_id, thresholds in indicators.items():
            if not isinstance(thresholds, dict):
                raise ValueError(f"targets.{target}.{indicator_id} must be a TOML table")
            by_indicator[str(indicator_id)] = {
                str(name): _finite(value, f"{target}.{indicator_id}.{name}") for name, value in thresholds.items()
            }
        overrides[str(target)] = by_indicator
    return TargetThresholds(overrides)
