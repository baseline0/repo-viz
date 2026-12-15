"""Static test-smell producer (TS001-TS005) is deterministic and test-path scoped."""

from __future__ import annotations

from pathlib import Path

from repo_viz.assessment import DEFAULT_INDICATOR_CONFIG
from repo_viz.audit import audit_component
from repo_viz.indicators.builtin import detect_test_smells
from repo_viz.indicators.producers import (
    collect_values,
    count_test_smells,
    locate_test_smells,
    scan_test_smells,
)
from repo_viz.indicators.registry import validate_config
from repo_viz.indicators.spec import EvaluationContext, IndicatorResult, State, load_config
from repo_viz.model import GraphSnapshot, Node, NodeKind

_TS001 = """\
import time

def test_slow():
    time.sleep(0.1)
    assert True
"""

_TS002 = """\
import httpx

def test_api():
    httpx.get("https://example.test")
"""

_TS003 = """\
import subprocess

def test_cmd():
    subprocess.run(["echo", "ok"], check=True)
"""

_TS004 = """\
import pytest

def test_err():
    with pytest.raises(Exception):
        raise ValueError("x")
"""

_TS005 = """\
def test_same():
    assert 1 == 1

def test_same():
    assert 2 == 2
"""

_CLEAN = """\
def test_ok():
    assert 1 == 1
"""


def _file_node(path: str, symbol: bool = False) -> Node:
    if symbol:
        return Node(id=f"{path}::test_x", label="test_x", kind=NodeKind.SYMBOL, parent=path, lod_rank=4)
    return Node(id=path, label=Path(path).name, kind=NodeKind.FILE, parent="tests", lod_rank=3, path=path)


def _context(*nodes: Node, **values: object) -> EvaluationContext:
    graph = GraphSnapshot("r", "", "", tuple(nodes), (), ())
    return EvaluationContext(graph=graph, trigger="render", values=values)  # type: ignore[arg-type]


def test_ts001_sleep_detected() -> None:
    findings = scan_test_smells(_TS001, "tests/unit/test_a.py")
    assert [(f["rule_id"], f["line"]) for f in findings] == [("TS001", 4)]


def test_ts002_direct_network_detected() -> None:
    findings = scan_test_smells(_TS002, "tests/unit/test_a.py")
    assert [(f["rule_id"], f["line"]) for f in findings] == [("TS002", 4)]


def test_ts002_mock_transport_hermetic_client_not_flagged() -> None:
    src = (
        "import httpx\n\n"
        "def test_api():\n"
        "    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200)))\n"
    )
    assert scan_test_smells(src, "tests/unit/test_a.py") == ()


def test_ts003_subprocess_detected() -> None:
    findings = scan_test_smells(_TS003, "tests/unit/test_a.py")
    assert [(f["rule_id"], f["line"]) for f in findings] == [("TS003", 4)]


def test_ts004_broad_raises_detected() -> None:
    findings = scan_test_smells(_TS004, "tests/unit/test_a.py")
    assert [(f["rule_id"], f["line"]) for f in findings] == [("TS004", 4)]


def test_ts005_duplicate_test_name_detected() -> None:
    findings = scan_test_smells(_TS005, "tests/unit/test_a.py")
    assert [(f["rule_id"], f["line"]) for f in findings] == [("TS005", 4)]
    assert "first at line 1" in str(findings[0]["detail"])


def test_clean_test_has_no_findings() -> None:
    assert scan_test_smells(_CLEAN, "tests/unit/test_a.py") == ()


def test_syntax_error_returns_no_findings() -> None:
    assert scan_test_smells("def broken(:\n", "tests/unit/test_a.py") == ()


def test_from_time_import_sleep_detected() -> None:
    src = "from time import sleep\n\ndef test_x():\n    sleep(1)\n"
    findings = scan_test_smells(src, "tests/unit/test_a.py")
    assert [f["rule_id"] for f in findings] == ["TS001"]


def test_counts_and_locators_only_for_unit_style_test_files(tmp_path: Path) -> None:
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "integration").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "test_a.py").write_text(_TS001, encoding="utf-8")
    (tmp_path / "tests" / "integration" / "test_i.py").write_text(_TS001, encoding="utf-8")
    (tmp_path / "tests" / "conftest.py").write_text(_TS001, encoding="utf-8")
    paths = ["tests/unit/test_a.py", "tests/integration/test_i.py", "tests/conftest.py"]
    counts = count_test_smells(tmp_path, paths)
    locators = locate_test_smells(tmp_path, paths)
    assert counts == {"tests/unit/test_a.py": 1.0}
    assert "TS001" in locators["tests/unit/test_a.py"]
    assert "tests/integration/test_i.py" not in counts
    assert "tests/conftest.py" not in counts


def test_collect_values_includes_test_smells(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text(_TS001, encoding="utf-8")
    values = collect_values(tmp_path, ["tests/test_a.py"])
    assert values["test_smells"] == {"tests/test_a.py": 1.0}
    assert "tests/test_a.py:4 TS001" in str(values["test_smell_locators"]["tests/test_a.py"])


def test_evaluator_na_for_non_test_path() -> None:
    node = _file_node("src/pkg/a.py")
    ctx = _context(node, test_smells={"src/pkg/a.py": 5.0})
    result = detect_test_smells(node, ctx)
    assert result.state is State.NA
    assert "not a test file" in result.evidence


def test_evaluator_na_without_producer() -> None:
    node = _file_node("tests/unit/test_a.py")
    assert detect_test_smells(node, _context(node)).state is State.NA


def test_evaluator_thresholds_and_locators() -> None:
    node = _file_node("tests/unit/test_a.py")
    ctx = _context(
        node,
        test_smells={"tests/unit/test_a.py": 1.0},
        test_smell_locators={"tests/unit/test_a.py": "tests/unit/test_a.py:4 TS001"},
    )
    result = detect_test_smells(node, ctx)
    assert result.state is State.PARTIAL
    assert "tests/unit/test_a.py:4 TS001" in result.evidence

    violation = _context(
        node,
        test_smells={"tests/unit/test_a.py": 3.0},
        test_smell_locators={"tests/unit/test_a.py": "tests/unit/test_a.py:4 TS001"},
    )
    assert detect_test_smells(node, violation).state is State.VIOLATION

    clean = _context(node, test_smells={"tests/unit/test_a.py": 0.0}, test_smell_locators={})
    # 0.0 should be treated as verified when producer provides it
    result_clean = detect_test_smells(node, clean)
    assert result_clean.state is State.VERIFIED


def test_symbol_inherits_file_test_smell_signal() -> None:
    file_node = _file_node("tests/unit/test_a.py")
    symbol = _file_node("tests/unit/test_a.py", symbol=True)
    graph = GraphSnapshot("r", "", "", (file_node, symbol), (), ())
    ctx = EvaluationContext(
        graph=graph,
        trigger="render",
        values={
            "test_smells": {"tests/unit/test_a.py": 2.0},
            "test_smell_locators": {"tests/unit/test_a.py": "tests/unit/test_a.py:4 TS001"},
        },
    )
    assert detect_test_smells(symbol, ctx).state is State.PARTIAL


def test_config_slot_registered_but_disabled() -> None:
    config = load_config(DEFAULT_INDICATOR_CONFIG)
    slot = next(item for item in config.indicators if item.id == "test_smells")
    assert slot.position == 15
    assert slot.enabled is False
    assert "test_smells" not in {item.id for item in config.enabled_for("render")}
    assert validate_config(config)["ok"] is True


def test_audit_reports_test_smell_action() -> None:
    node = _file_node("tests/unit/test_a.py")
    graph = GraphSnapshot("r", "sha", "now", (node,), (), ())
    results = (IndicatorResult("test_smells", "tests/unit/test_a.py", "render", State.VIOLATION, 3, "e", "now"),)
    report = audit_component(graph, results, "tests/unit/test_a.py")
    assert report.findings[0].indicator_id == "test_smells"
    assert "unit-test smells" in report.suggested_actions[0].lower() or "sleep" in report.suggested_actions[0].lower()
