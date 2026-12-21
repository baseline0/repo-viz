"""Exception-swallow findings belong to the symbol that owns the handler."""

from __future__ import annotations

from pathlib import Path

from repo_viz.indicators.builtin import exception_swallow
from repo_viz.indicators.producers import (
    collect_values,
    locate_exception_swallow,
    scan_exception_swallow,
)
from repo_viz.indicators.spec import EvaluationContext, State
from repo_viz.model import GraphSnapshot, Node, NodeKind
from repo_viz.snapshot import build_snapshot_from_sources

PATH = "pkg/service.py"

SOURCE = """\
class Service:
    def healthy(self) -> int:
        return 1

    def risky(self) -> int:
        try:
            return self.call()
        except Exception:
            return 0

def helper() -> int:
    return 2
"""


def _file_node(node_id: str, kind: NodeKind = NodeKind.FILE) -> Node:
    return Node(
        id=node_id,
        label=node_id.rsplit("::", 1)[-1],
        kind=kind,
        parent=PATH if kind is NodeKind.SYMBOL else "pkg",
        lod_rank=4 if kind is NodeKind.SYMBOL else 3,
        path=PATH if kind is NodeKind.FILE else None,
    )


def test_scan_attributes_handler_to_owning_symbol() -> None:
    findings = scan_exception_swallow(SOURCE, PATH)
    assert findings
    assert {item["symbol"] for item in findings} == {f"{PATH}::Service::risky"}


def test_scan_attributes_module_level_handler_to_file() -> None:
    source = "try:\n    work()\nexcept Exception:\n    pass\n"
    findings = scan_exception_swallow(source, "pkg/mod.py")
    assert findings
    assert {item["symbol"] for item in findings} == {"pkg/mod.py"}


def test_one_handler_does_not_stamp_sibling_symbols(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / PATH).write_text(SOURCE, encoding="utf-8")
    snapshot = build_snapshot_from_sources({PATH: SOURCE})
    context = EvaluationContext(graph=snapshot, trigger="render", values=collect_values(tmp_path, [PATH]))

    states = {node.id: exception_swallow(node, context).state for node in snapshot.nodes}
    flagged = {node_id for node_id, state in states.items() if state in {State.PARTIAL, State.VIOLATION}}

    assert flagged == {PATH, f"{PATH}::Service::risky"}
    assert states[f"{PATH}::Service"] is State.NA
    assert states[f"{PATH}::Service::healthy"] is State.NA
    assert states[f"{PATH}::helper"] is State.NA


def test_symbol_never_inherits_the_file_aggregate() -> None:
    file_node = _file_node(PATH)
    owner = _file_node(f"{PATH}::Service::risky", NodeKind.SYMBOL)
    sibling = _file_node(f"{PATH}::Service::healthy", NodeKind.SYMBOL)
    graph = GraphSnapshot("r", "", "", (file_node, owner, sibling), (), ())
    context = EvaluationContext(
        graph=graph,
        trigger="render",
        values={"exception_swallow": {PATH: 2, f"{PATH}::Service::risky": 1}},
    )

    assert exception_swallow(file_node, context).state is State.PARTIAL
    assert exception_swallow(owner, context).state is State.PARTIAL
    assert exception_swallow(sibling, context).state is State.NA


def test_locators_are_scoped_to_the_owner(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / PATH).write_text(SOURCE, encoding="utf-8")
    locators = locate_exception_swallow(tmp_path, [PATH])
    assert "ES002" in locators[f"{PATH}::Service::risky"]
    assert PATH in locators
