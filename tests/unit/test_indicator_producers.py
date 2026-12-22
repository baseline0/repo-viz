"""SATD producer and file-level inheritance are hermetic and explicit."""

from __future__ import annotations

from pathlib import Path

from repo_viz.indicators.builtin import hotspot, satd
from repo_viz.indicators.producers import (
    collect_values,
    coverage_from_json,
    satd_from_source,
    symbol_visibility_from_source,
)
from repo_viz.indicators.spec import EvaluationContext, State
from repo_viz.model import GraphSnapshot, Metrics, Node, NodeKind


def test_coverage_from_json_reads_percentages(tmp_path: Path) -> None:
    report = tmp_path / "coverage.json"
    report.write_text(
        '{"files": {"a.py": {"summary": {"percent_covered": 85.5}}}}',
        encoding="utf-8",
    )
    assert coverage_from_json(report) == {"a.py": 0.855}


def test_satd_counts_comments_but_not_strings() -> None:
    source = """\
# TODO: fix this
text = "FIXME: not a comment"

def f() -> None:  # HACK and XXX
    pass
"""
    assert satd_from_source(source) == 3


def test_symbol_visibility_counts_public_and_private_imports(tmp_path: Path) -> None:
    source = """\
from pkg.api import thing, _hidden
import pkg._internal
from pkg.core import *
"""
    assert symbol_visibility_from_source(source) == (1, 2)
    module = tmp_path / "pkg" / "a.py"
    module.parent.mkdir()
    module.write_text(source, encoding="utf-8")
    values = collect_values(tmp_path, ["pkg/a.py"])
    assert values["public_symbols"] == {"pkg/a.py": 1.0}
    assert values["private_symbols"] == {"pkg/a.py": 2.0}


def test_symbol_visibility_records_observed_zero(tmp_path: Path) -> None:
    module = tmp_path / "b.py"
    module.write_text("from pkg.api import thing\n", encoding="utf-8")
    values = collect_values(tmp_path, ["b.py"])
    assert values["public_symbols"] == {"b.py": 1.0}
    assert values["private_symbols"] == {"b.py": 0.0}


def test_symbols_inherit_file_churn_for_hotspot() -> None:
    file_node = Node(
        id="pkg/file.py",
        label="file.py",
        kind=NodeKind.FILE,
        parent="pkg",
        lod_rank=3,
        path="pkg/file.py",
        metrics=Metrics(churn_30d=3),
    )
    symbol = Node(
        id="pkg/file.py::busy",
        label="busy",
        kind=NodeKind.SYMBOL,
        parent="pkg/file.py",
        lod_rank=4,
        metrics=Metrics(fan_in=3, fan_out=2),
    )
    graph = GraphSnapshot("r", "", "", (file_node, symbol), (), ())
    context = EvaluationContext(graph=graph, trigger="render", thresholds={"partial": 6, "violation": 12})
    assert hotspot(symbol, context).value == 15
    assert hotspot(symbol, context).state is State.VIOLATION


def test_shape_index_merges_across_files_with_precedence(tmp_path: Path) -> None:
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "a.py").write_text("class Widget(BaseModel):\n    name: str\n", encoding="utf-8")
    (package / "b.py").write_text(
        "from typing import Protocol\n\nclass Widget(Protocol):\n    ...\n\nclass Report:\n    value: int\n",
        encoding="utf-8",
    )
    values = collect_values(tmp_path, ["pkg/a.py", "pkg/b.py"])
    assert values["shape_index"]["Widget"] == "port"
    assert values["shape_index"]["Report"] == "data"


def test_single_debt_marker_is_a_partial_signal() -> None:
    node = Node(
        id="pkg/file.py",
        label="file.py",
        kind=NodeKind.FILE,
        parent="pkg",
        lod_rank=3,
        path="pkg/file.py",
    )
    graph = GraphSnapshot("r", "", "", (node,), (), ())
    context = EvaluationContext(graph=graph, trigger="render", values={"satd": {"pkg/file.py": 1}})
    assert satd(node, context).state is State.PARTIAL


def test_satd_uses_file_path_for_symbol_nodes() -> None:
    file_node = Node(
        id="pkg/file.py",
        label="file.py",
        kind=NodeKind.FILE,
        parent="pkg",
        lod_rank=3,
        path="pkg/file.py",
    )
    symbol = Node(id="pkg/file.py::f", label="f", kind=NodeKind.SYMBOL, parent="pkg/file.py", lod_rank=4)
    graph = GraphSnapshot("r", "", "", (file_node, symbol), (), ())
    context = EvaluationContext(graph=graph, trigger="render", values={"satd": {"pkg/file.py": 2}})
    assert satd(symbol, context).state is State.PARTIAL
