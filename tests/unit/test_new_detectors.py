"""Tests for extended test-pyramid, unit-leakage and autouse fan-out detectors."""

from __future__ import annotations

import ast

from repo_viz.indicators.builtin import autouse_fan_out, unit_leakage
from repo_viz.indicators.producers import _count_autouse_fixtures, _count_unit_leak_calls
from repo_viz.indicators.spec import EvaluationContext
from repo_viz.model import GraphSnapshot, Node, NodeKind

_LEAK_SRC = """\
import socket
import sqlalchemy
from fastapi import FastAPI
from fastapi.testclient import TestClient

app = FastAPI()

def test_leaks():
    sock = socket.create_connection(("127.0.0.1", 1))
    engine = sqlalchemy.create_engine("postgresql://localhost/x")
    client = TestClient(app)
    assert sock and engine and client
"""

_AUTOUSE_CONFTEST = """\
import pytest

@pytest.fixture(autouse=True)
def auto_env(monkeypatch):
    monkeypatch.setenv("X", "1")

@pytest.fixture
def plain():
    return 1
"""


def _file_node(path: str) -> Node:
    return Node(id=path, label=path.rsplit("/", 1)[-1], kind=NodeKind.FILE, parent="tests", lod_rank=3, path=path)


def _context(*nodes: Node, **values: object) -> EvaluationContext:
    graph = GraphSnapshot("r", "", "", tuple(nodes), (), ())
    return EvaluationContext(graph=graph, trigger="render", values=values)  # type: ignore[arg-type]


def test_count_unit_leak_calls_detects_network_db_and_client() -> None:
    tree = ast.parse(_LEAK_SRC)
    assert _count_unit_leak_calls(tree) == 3


def test_count_unit_leak_calls_clean_test() -> None:
    tree = ast.parse("def test_ok():\n    assert compute() == 42\n")
    assert _count_unit_leak_calls(tree) == 0


def test_count_autouse_fixtures_counts_only_autouse() -> None:
    tree = ast.parse(_AUTOUSE_CONFTEST)
    assert _count_autouse_fixtures(tree) == 1


def test_unit_leakage_evaluator_partial_for_one_leak() -> None:
    node = _file_node("tests/unit/test_a.py")
    ctx = _context(
        node,
        unit_leakage={"tests/unit/test_a.py": 1.0},
        unit_leakage_locators={"tests/unit/test_a.py": "tests/unit/test_a.py:9 sqlalchemy.create_engine"},
    )
    result = unit_leakage(node, ctx)
    assert result.state.value == "partial"
    assert "sqlalchemy.create_engine" in result.evidence


def test_autouse_fan_out_evaluator_na_without_producer() -> None:
    node = _file_node("tests/conftest.py")
    ctx = _context(node)
    result = autouse_fan_out(node, ctx)
    assert result.state.value == "na"


def test_autouse_fan_out_evaluator_partial_for_conftest() -> None:
    node = _file_node("tests/conftest.py")
    ctx = _context(
        node,
        autouse_fan_out={"tests/conftest.py": 1.0},
        autouse_fan_out_locators={"tests/conftest.py": "tests/conftest.py:4"},
    )
    result = autouse_fan_out(node, ctx)
    assert result.state.value == "partial"
    assert "autouse=True fixture fan-out" in result.evidence


def test_unit_leakage_evaluator_na_for_non_test_path() -> None:
    node = _file_node("src/pkg/a.py")
    ctx = _context(node, unit_leakage={"src/pkg/a.py": 1.0})
    result = unit_leakage(node, ctx)
    assert result.state.value == "na"
    assert "not a test file" in result.evidence
