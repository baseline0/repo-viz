"""Static test-smell producer (TS001-TS008) is deterministic and test-path scoped."""

from __future__ import annotations

from pathlib import Path

from repo_viz.assessment import DEFAULT_INDICATOR_CONFIG
from repo_viz.audit import audit_component
from repo_viz.constants import REPO_ROOT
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
    assert elapsed >= 0
"""

_TS002 = """\
import httpx

def test_api():
    response = httpx.get("https://example.test")
    assert response.status_code == 200
"""

_TS003 = """\
import subprocess

def test_cmd():
    completed = subprocess.run(["echo", "ok"], check=True)
    assert completed.returncode == 0
"""

_TS004 = """\
import pytest

def test_err():
    with pytest.raises(Exception):
        raise ValueError("x")
"""

_TS005 = """\
def test_same():
    assert compute() == 1

def test_same():
    assert compute() == 2
"""

_CLEAN = """\
def test_ok():
    assert compute() == 42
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
        "    assert client is not None\n"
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


def test_ts006_smoke_only_test_detected() -> None:
    src = "def test_smoke():\n    compute()\n"
    findings = scan_test_smells(src, "tests/unit/test_a.py")
    assert [(f["rule_id"], f["line"]) for f in findings] == [("TS006", 1)]
    assert "smoke-only" in str(findings[0]["detail"])


def test_ts006_assert_or_raises_not_flagged() -> None:
    src = (
        "import pytest\n\n"
        "def test_asserted():\n"
        "    assert compute() == 1\n\n"
        "def test_raises():\n"
        "    with pytest.raises(ValueError):\n"
        "        fail()\n"
    )
    assert scan_test_smells(src, "tests/unit/test_a.py") == ()


def test_ts007_mock_heavy_test_detected() -> None:
    src = (
        "from unittest.mock import Mock\n\n"
        "def test_heavy():\n"
        "    first = Mock()\n"
        "    second = Mock()\n"
        "    first.value = 1\n"
        "    second.value = 2\n"
        "    assert run(first, second) == 3\n"
    )
    findings = scan_test_smells(src, "tests/unit/test_a.py")
    assert [(f["rule_id"], f["line"]) for f in findings] == [("TS007", 3)]
    assert "4 mock uses" in str(findings[0]["detail"])


def test_ts007_only_mock_assertions_detected() -> None:
    src = (
        "def test_mock_only(mock_client):\n"
        "    with pytest.raises(ValueError):\n"
        '        mock_client.get("/")\n'
        '    mock_client.get.assert_called_once_with("/")\n'
    )
    findings = scan_test_smells(src, "tests/unit/test_a.py")
    assert [(f["rule_id"], f["line"]) for f in findings] == [("TS007", 1)]
    assert "Only mock assertions" in str(findings[0]["detail"])


def test_ts007_balanced_mocks_not_flagged() -> None:
    src = (
        "from unittest.mock import Mock\n\n"
        "def test_balanced():\n"
        "    client = Mock()\n"
        "    assert run(client) == 1\n"
        "    client.assert_called_once_with(1)\n"
    )
    assert scan_test_smells(src, "tests/unit/test_a.py") == ()


def test_ts008_constant_and_self_comparison_detected() -> None:
    src = "def test_tautologies():\n    value = compute()\n    assert True\n    assert value == value\n"
    findings = scan_test_smells(src, "tests/unit/test_a.py")
    assert [(f["rule_id"], f["line"]) for f in findings] == [("TS008", 3), ("TS008", 4)]


def test_ts008_real_assertion_not_flagged() -> None:
    src = "def test_real():\n    value = compute()\n    assert value == 42\n"
    assert scan_test_smells(src, "tests/unit/test_a.py") == ()


def test_ts008_dataclass_default_assertion_detected() -> None:
    src = (
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class Item:\n"
        '    name: str = "widget"\n\n'
        "def test_default():\n"
        "    item = Item()\n"
        '    assert item.name == "widget"\n'
    )
    findings = scan_test_smells(src, "tests/unit/test_a.py")
    assert [(f["rule_id"], f["line"]) for f in findings] == [("TS008", 9)]
    assert "Item.name default" in str(findings[0]["detail"])


def test_ts008_pydantic_default_assertion_detected() -> None:
    src = (
        "from pydantic import BaseModel, Field\n\n"
        "class Item(BaseModel):\n"
        '    name: str = Field(default="widget")\n\n'
        "def test_default():\n"
        "    item = Item()\n"
        '    assert item.name == "widget"\n'
    )
    findings = scan_test_smells(src, "tests/unit/test_a.py")
    assert [(f["rule_id"], f["line"]) for f in findings] == [("TS008", 8)]


def test_ts008_model_value_after_change_not_flagged() -> None:
    src = (
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class Item:\n"
        '    name: str = "widget"\n\n'
        "def test_value():\n"
        "    item = Item()\n"
        '    item.name = "custom"\n'
        '    assert item.name == "custom"\n'
    )
    assert scan_test_smells(src, "tests/unit/test_a.py") == ()


def test_clean_test_has_no_findings() -> None:
    assert scan_test_smells(_CLEAN, "tests/unit/test_a.py") == ()


def test_syntax_error_returns_no_findings() -> None:
    assert scan_test_smells("def broken(:\n", "tests/unit/test_a.py") == ()


def test_from_time_import_sleep_detected() -> None:
    src = "from time import sleep\n\ndef test_x():\n    sleep(1)\n    assert result == 1\n"
    findings = scan_test_smells(src, "tests/unit/test_a.py")
    assert [f["rule_id"] for f in findings] == ["TS001"]


def test_asyncio_sleep_detected() -> None:
    src = "import asyncio\n\ndef test_x():\n    asyncio.sleep(0.1)\n    assert result == 1\n"
    findings = scan_test_smells(src, "tests/unit/test_a.py")
    assert [(f["rule_id"], f["line"]) for f in findings] == [("TS001", 4)]


def test_from_asyncio_import_sleep_detected() -> None:
    src = "from asyncio import sleep\n\ndef test_x():\n    sleep(0.5)\n    assert result == 1\n"
    findings = scan_test_smells(src, "tests/unit/test_a.py")
    assert [f["rule_id"] for f in findings] == ["TS001"]


def test_threading_event_wait_constant_detected() -> None:
    src = "import threading\n\ndef test_x():\n    threading.Event().wait(0.5)\n    assert result == 1\n"
    findings = scan_test_smells(src, "tests/unit/test_a.py")
    assert [(f["rule_id"], f["line"]) for f in findings] == [("TS001", 4)]
    assert "threading.Event.wait" in findings[0]["detail"]


def test_event_wait_constant_detected() -> None:
    src = "from threading import Event\n\ndef test_x():\n    Event().wait(1.0)\n    assert result == 1\n"
    findings = scan_test_smells(src, "tests/unit/test_a.py")
    assert [(f["rule_id"], f["line"]) for f in findings] == [("TS001", 4)]
    assert "Event.wait" in findings[0]["detail"]


def test_event_wait_no_timeout_not_flagged() -> None:
    src = "import threading\n\ndef test_x():\n    e = threading.Event()\n    e.wait()\n    assert result == 1\n"
    assert scan_test_smells(src, "tests/unit/test_a.py") == ()


def test_event_wait_variable_timeout_not_flagged() -> None:
    src = "import threading\n\ndef test_x():\n    timeout = 5.0\n    threading.Event().wait(timeout)\n    assert result == 1\n"
    assert scan_test_smells(src, "tests/unit/test_a.py") == ()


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


def test_config_slot_registered_and_enabled() -> None:
    config = load_config(DEFAULT_INDICATOR_CONFIG)
    slot = next(item for item in config.indicators if item.id == "test_smells")
    assert slot.position == 15
    assert slot.enabled is True
    assert "test_smells" in {item.id for item in config.enabled_for("render")}
    assert validate_config(config)["ok"] is True


def test_config_no_diff_markers() -> None:
    config_path = REPO_ROOT / "config" / "indicators.toml"
    content = config_path.read_text()
    lines = content.splitlines()
    for i, line in enumerate(lines):
        stripped = line.strip()
        if (
            stripped.startswith("+++")
            or stripped.startswith("---")
            or (
                stripped.startswith("@@")
                and (" " in stripped or i + 1 < len(lines) and lines[i + 1].strip().startswith(("+", "-")))
            )
        ):
            raise AssertionError(f"Diff marker found at line {i + 1} of config/indicators.toml: {line!r}")
    import tomllib

    tomllib.loads(config_path.read_text())  # raises on invalid TOML


def test_audit_reports_test_smell_action() -> None:
    node = _file_node("tests/unit/test_a.py")
    graph = GraphSnapshot("r", "sha", "now", (node,), (), ())
    results = (IndicatorResult("test_smells", "tests/unit/test_a.py", "render", State.VIOLATION, 3, "e", "now"),)
    report = audit_component(graph, results, "tests/unit/test_a.py")
    assert report.findings[0].indicator_id == "test_smells"
    assert "unit-test smells" in report.suggested_actions[0].lower() or "sleep" in report.suggested_actions[0].lower()
