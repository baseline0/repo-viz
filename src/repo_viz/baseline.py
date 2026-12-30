"""Per-repository false-positive baseline: expected antipatterns with an expiry ratchet.

An entry names one ``node + antipattern`` pair with a reason and an expiry date.
Matching findings are rendered as expected (never suppressed); stale or expired
entries are reported and dropped by the ratchet, so the baseline can only shrink.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| BaselineEntry/FalsePositiveBaseline are the keyed entries and their container | baseline.py:BaselineEntry, FalsePositiveBaseline | test_parse_requires_key_reason_and_expiry |
| parse_baseline/load_baseline/render_baseline/write_baseline perform TOML round trip | baseline.py:parse_baseline, load_baseline, render_baseline, write_baseline | test_render_round_trips_and_write_is_atomic |
| evaluate_baseline matches observed keys, reports expired and stale entries, ratchets down | baseline.py:evaluate_baseline | test_evaluate_marks_expected_reports_expired_and_ratchets_stale |
| BaselineOutcome is matched, expired, stale and the pruned baseline | baseline.py:BaselineOutcome | test_empty_baseline_is_valid_and_matches_nothing |"""

from __future__ import annotations

import json
import os
import tomllib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

BASELINE_SCHEMA = "repo-viz/false-positive-baseline/1"
DEFAULT_BASELINE_RELPATH = Path("config") / "false-positive-baseline.toml"


@dataclass(frozen=True, slots=True)
class BaselineEntry:
    """One expected antipattern: a node, the pattern, why, and when it must be revisited."""

    node: str
    antipattern: str
    reason: str
    expires: date

    @property
    def key(self) -> tuple[str, str]:
        """The composite key the baseline is indexed by."""
        return (self.node, self.antipattern)

    def is_expired(self, today: date) -> bool:
        """Expired entries are reported, never honored."""
        return self.expires < today

    def to_dict(self) -> dict[str, str]:
        return {
            "node": self.node,
            "antipattern": self.antipattern,
            "reason": self.reason,
            "expires": self.expires.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class FalsePositiveBaseline:
    """The parsed per-repo baseline file."""

    entries: tuple[BaselineEntry, ...] = ()
    schema: str = BASELINE_SCHEMA

    def __post_init__(self) -> None:
        if self.schema != BASELINE_SCHEMA:
            raise ValueError(f"unsupported baseline schema {self.schema!r}; expected {BASELINE_SCHEMA}")
        keys = [entry.key for entry in self.entries]
        if len(keys) != len(set(keys)):
            raise ValueError("duplicate baseline entry for one node and antipattern")

    def by_key(self) -> dict[tuple[str, str], BaselineEntry]:
        return {entry.key: entry for entry in self.entries}


def _expiry(value: object) -> date:
    if isinstance(value, datetime):
        return value.astimezone(UTC).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value)
    raise ValueError(f"baseline entry needs an expiry date, got {value!r}")


def parse_baseline(text: str) -> FalsePositiveBaseline:
    """Parse baseline TOML text; every entry needs node, antipattern, reason and expiry."""
    raw = tomllib.loads(text)
    schema = str(raw.get("schema", BASELINE_SCHEMA))
    rows = raw.get("entries", [])
    if not isinstance(rows, list):
        raise ValueError("baseline entries must be an array of tables")
    entries: list[BaselineEntry] = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ValueError(f"baseline entries[{index}] must be a table")
        node = str(row.get("node", "")).strip()
        antipattern = str(row.get("antipattern", "")).strip()
        reason = str(row.get("reason", "")).strip()
        if not node or not antipattern:
            raise ValueError(f"baseline entries[{index}] needs a node and an antipattern")
        if not reason:
            raise ValueError(f"baseline entries[{index}] needs a reason")
        if "expires" not in row:
            raise ValueError(f"baseline entries[{index}] needs an expiry date")
        entries.append(
            BaselineEntry(node=node, antipattern=antipattern, reason=reason, expires=_expiry(row["expires"]))
        )
    return FalsePositiveBaseline(entries=tuple(entries), schema=schema)


def load_baseline(path: Path) -> FalsePositiveBaseline:
    """Read and validate one baseline TOML file."""
    return parse_baseline(path.read_text(encoding="utf-8"))


def _toml_string(value: str) -> str:
    """A TOML basic string; JSON escapes are a subset TOML accepts."""
    return json.dumps(value, ensure_ascii=False)


def render_baseline(baseline: FalsePositiveBaseline) -> str:
    """Render a baseline deterministically, sorted by node and antipattern."""
    lines = [f'schema = "{BASELINE_SCHEMA}"', ""]
    for entry in sorted(baseline.entries, key=lambda item: item.key):
        lines.extend(
            [
                "[[entries]]",
                f"node = {_toml_string(entry.node)}",
                f"antipattern = {_toml_string(entry.antipattern)}",
                f"reason = {_toml_string(entry.reason)}",
                f"expires = {entry.expires.isoformat()}",
                "",
            ]
        )
    return "\n".join(lines)


def write_baseline(baseline: FalsePositiveBaseline, path: Path) -> None:
    """Atomically write the baseline TOML."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(render_baseline(baseline), encoding="utf-8")
    os.replace(temporary, path)


@dataclass(frozen=True, slots=True)
class BaselineOutcome:
    """How the baseline met the current assessment."""

    baseline: FalsePositiveBaseline
    matched: tuple[BaselineEntry, ...]
    expired: tuple[BaselineEntry, ...]
    stale: tuple[BaselineEntry, ...]
    ratcheted: FalsePositiveBaseline

    def expected_for(self, node_id: str, antipatterns: Iterable[str]) -> tuple[str, ...]:
        """Antipatterns on this node that an active baseline entry expects."""
        keys = {entry.key for entry in self.matched}
        return tuple(sorted(pattern for pattern in antipatterns if (node_id, pattern) in keys))

    def to_report(self) -> dict[str, Any]:
        return {
            "schema": self.baseline.schema,
            "entries": len(self.baseline.entries),
            "matched": len(self.matched),
            "expired": [entry.to_dict() for entry in self.expired],
            "stale": [entry.to_dict() for entry in self.stale],
            "ratcheted_entries": len(self.ratcheted.entries),
        }


def evaluate_baseline(
    baseline: FalsePositiveBaseline,
    observed: Iterable[tuple[str, str]],
    *,
    today: date | None = None,
) -> BaselineOutcome:
    """Match observed node/antipattern keys and ratchet the baseline down.

    A matched, unexpired entry is expected. An expired entry is reported and not
    honored. An unexpired entry with no observation is stale: the ratchet drops it.
    """
    current = today or date.today()
    observed_keys = frozenset(observed)
    matched = tuple(entry for entry in baseline.entries if not entry.is_expired(current) and entry.key in observed_keys)
    expired = tuple(entry for entry in baseline.entries if entry.is_expired(current))
    stale = tuple(
        entry for entry in baseline.entries if not entry.is_expired(current) and entry.key not in observed_keys
    )
    return BaselineOutcome(
        baseline=baseline,
        matched=matched,
        expired=expired,
        stale=stale,
        ratcheted=FalsePositiveBaseline(entries=matched),
    )


__all__ = [
    "BASELINE_SCHEMA",
    "DEFAULT_BASELINE_RELPATH",
    "BaselineEntry",
    "BaselineOutcome",
    "FalsePositiveBaseline",
    "evaluate_baseline",
    "load_baseline",
    "parse_baseline",
    "render_baseline",
    "write_baseline",
]
