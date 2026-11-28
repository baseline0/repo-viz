"""Blocking-persistence detection is static, scoped to handlers, and disabled by default."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from repo_viz.assessment import DEFAULT_INDICATOR_CONFIG, Antipattern, detect_antipatterns
from repo_viz.audit import AuditFinding
from repo_viz.indicators.builtin import blocking_persistence
from repo_viz.indicators.producers import blocking_persistence_from_source, blocking_persistence_values
from repo_viz.indicators.registry import validate_config
from repo_viz.indicators.spec import EvaluationContext, State, load_config
from repo_viz.model import GraphSnapshot, Node, NodeKind
from repo_viz.operations import collect_metrics

CONFIG_PATH_DEFAULT = DEFAULT_INDICATOR_CONFIG

_HANDLER = """\
import sqlite3

@app.get("/work-items")
def load_items():
    conn = sqlite3.connect("work_items.db")
    return conn.execute("select 1").fetchall()
"""

_CLI = """\
import sqlite3

conn = sqlite3.connect("work_items.db")
rows = conn.execute("select 1").fetchall()
print(rows)
"""

_ASYNC_RETRY = """\
import sqlite3
from myapp import app

@app.post("/write")
async def write_item():
    conn = sqlite3.connect("work_items.db", timeout=1)
    while True:
        conn.execute("insert into items values (1)")
"""


def _file_node(path: str, symbol: bool = False) -> Node:
    if symbol:
        return Node(id=f"{path}::handler", label="handler", kind=NodeKind.SYMBOL, parent=path, lod_rank=4)
    return Node(id=path, label="file.py", kind=NodeKind.FILE, parent="pkg", lod_rank=3, path=path)


def _context(*nodes: Node, **values: object) -> EvaluationContext:
    graph = GraphSnapshot("r", "", "", tuple(nodes), (), ())
    return EvaluationContext(graph=graph, trigger="render", values=values)  # type: ignore[arg-type]


def test_handler_source_yields_scoped_signals_with_lines() -> None:
    findings = blocking_persistence_from_source(_HANDLER)
    assert ("persistence_in_request_handler", 5) in findings
    assert ("missing_db_timeout", 5) in findings
    assert ("long_lived_connection", 5) not in findings
    assert all(line == 5 for _, line in findings)


def test_command_line_source_is_not_a_request_handler() -> None:
    findings = blocking_persistence_from_source(_CLI)
    signals = {signal for signal, _ in findings}
    assert "persistence_in_request_handler" not in signals
    assert "sync_db_in_async_handler" not in signals
    assert "long_lived_connection" in signals
    assert "missing_db_timeout" in signals


def test_async_handler_and_unbounded_retry_are_detected() -> None:
    findings = blocking_persistence_from_source(_ASYNC_RETRY)
    signals = {signal for signal, _ in findings}
    assert "sync_db_in_async_handler" in signals
    assert "unbounded_db_retry" in signals
    assert "missing_db_timeout" not in signals


def test_source_is_parsed_never_executed() -> None:
    source = "raise RuntimeError('must not run')\n" + _HANDLER
    assert blocking_persistence_from_source(source)
    assert blocking_persistence_from_source("def broken(:\n") == ()


def test_producer_collects_counts_and_operator_locators(tmp_path: Path) -> None:
    source_path = tmp_path / "api.py"
    source_path.write_text(_HANDLER, encoding="utf-8")
    counts, locators = blocking_persistence_values(tmp_path, ["api.py"])
    assert counts == {"api.py": 2.0}
    assert "api.py:5 persistence_in_request_handler" in locators["api.py"]
    assert "api.py:5 missing_db_timeout" in locators["api.py"]


def test_evaluator_requires_producer_and_uses_context_thresholds() -> None:
    node = _file_node("pkg/api.py")
    assert blocking_persistence(node, _context(node)).state is State.NA

    partial = _context(
        node,
        blocking_persistence={"pkg/api.py": 1.0},
        blocking_persistence_locators={"pkg/api.py": "pkg/api.py:5 signal"},
    )
    result = blocking_persistence(node, partial)
    assert result.state is State.PARTIAL
    assert "2026-11-28 fleet-ops-api.service / work_items.db-journal incident" in result.evidence
    assert "pkg/api.py:5 signal" in result.evidence

    violation = _context(
        node,
        blocking_persistence={"pkg/api.py": 3.0},
        blocking_persistence_locators={"pkg/api.py": "pkg/api.py:5 signal"},
    )
    assert blocking_persistence(node, violation).state is State.VIOLATION
    scoped = replace(
        _context(
            node,
            blocking_persistence={"pkg/api.py": 3.0},
            blocking_persistence_locators={"pkg/api.py": "pkg/api.py:5 signal"},
        ),
        thresholds={"violation": 4},
    )
    assert blocking_persistence(node, scoped).state is State.PARTIAL


def test_symbol_nodes_inherit_the_file_signal() -> None:
    file_node = _file_node("pkg/api.py")
    symbol = _file_node("pkg/api.py", symbol=True)
    graph = GraphSnapshot("r", "", "", (file_node, symbol), (), ())
    context = EvaluationContext(
        graph=graph,
        trigger="render",
        values={
            "blocking_persistence": {"pkg/api.py": 2},
            "blocking_persistence_locators": {"pkg/api.py": "pkg/api.py:5 signal"},
        },
    )
    assert blocking_persistence(symbol, context).state is State.PARTIAL
    assert "pkg/api.py:5 signal" in blocking_persistence(symbol, context).evidence


def test_finding_maps_to_antipattern_without_creating_work() -> None:
    node = _file_node("pkg/api.py")
    finding = AuditFinding(
        indicator_id="blocking_persistence",
        state=State.VIOLATION,
        severity="high",
        value=3,
        evidence="pkg/api.py:5 persistence_in_request_handler",
        action="Investigate this indicator.",
    )
    assert Antipattern.BLOCKING_PERSISTENCE in detect_antipatterns(node, [finding])


def test_shipped_slot_is_disabled_and_result_envelopes_are_unchanged(tmp_path: Path) -> None:
    config = load_config(CONFIG_PATH_DEFAULT)
    slot = next(item for item in config.indicators if item.id == "blocking_persistence")
    assert slot.position == 14
    assert slot.enabled is False
    assert slot.thresholds == {"partial": 1, "violation": 3}
    assert validate_config(config)["ok"] is True
    assert "blocking_persistence" not in {item.id for item in config.enabled_for("render")}
    assert "blocking_persistence" not in {item.id for item in config.enabled_for("change")}
    assert any(item.id == "cochange" for item in config.enabled_for("render"))


def test_collection_pipeline_passes_the_producer_through(tmp_repo: Path, tmp_path: Path) -> None:
    (tmp_repo / "api.py").write_text(_HANDLER, encoding="utf-8")
    config = tmp_path / "indicators.toml"
    config.write_text(Path(CONFIG_PATH_DEFAULT).read_text(encoding="utf-8"), encoding="utf-8")
    result = collect_metrics(tmp_repo, tmp_path / "out", config)
    assert result["results"] > 0
    rows = json.loads(Path(result["indicators"]).read_text(encoding="utf-8"))["results"]
    assert not any(row["indicator_id"] == "blocking_persistence" for row in rows)
