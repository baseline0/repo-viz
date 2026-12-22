"""The same-repo shape index separates data records, ports and exceptions from collaborators."""

from __future__ import annotations

from repo_viz.metrics import ShapeIndex, ShapeKind, build_shape_index, classify_class_shape, shape_index_from_source

SOURCE = """\
from dataclasses import dataclass
from enum import StrEnum
from typing import NamedTuple, Protocol, TypedDict

import pydantic

@dataclass
class WorktreeInfo:
    path: str
    branch: str

class ViewRow(pydantic.BaseModel):
    name: str

class Reply(StrEnum):
    OK = "ok"

class Payload(TypedDict):
    value: int

class Pair(NamedTuple):
    left: int
    right: int

class Store(Protocol):
    def save(self) -> None: ...

class WorkItemError(Exception):
    pass

class FieldsOnly:
    name: str

class DispatchRouter:
    def route(self) -> str:
        return "agent"

TypedMap = TypedDict("TypedMap", {"key": str})
"""


def test_declared_shapes_are_indexed_by_kind() -> None:
    index = shape_index_from_source(SOURCE)
    assert index.kind("WorktreeInfo") is ShapeKind.DATA
    assert index.kind("ViewRow") is ShapeKind.DATA
    assert index.kind("Reply") is ShapeKind.DATA
    assert index.kind("Payload") is ShapeKind.DATA
    assert index.kind("Pair") is ShapeKind.DATA
    assert index.kind("Store") is ShapeKind.PORT
    assert index.kind("WorkItemError") is ShapeKind.EXCEPTION
    assert index.kind("FieldsOnly") is ShapeKind.DATA
    assert index.kind("TypedMap") is ShapeKind.DATA
    assert index.kind("DispatchRouter") is ShapeKind.NONE


def test_behavioral_class_is_not_a_shape() -> None:
    source = """\
class Dispatcher:
    def __init__(self, store):
        self.store = store

    def run(self) -> None:
        self.store.save()
"""
    index = shape_index_from_source(source)
    assert index.kind("Dispatcher") is ShapeKind.NONE
    assert index.is_shape("Dispatcher") is False


def test_declared_behaviour_overrides_a_model_suffix() -> None:
    index = shape_index_from_source("class Report:\n    def run(self) -> None: ...\n")
    assert index.kind("Report") is ShapeKind.NONE


def test_suffix_fallback_covers_names_declared_elsewhere() -> None:
    index = ShapeIndex()
    for name in (
        "Probe",
        "Report",
        "KnowledgeEvent",
        "ViewRow",
        "WorktreeInfo",
        "LeaseManifest",
        "RoutingDecision",
    ):
        assert index.kind(name) is ShapeKind.DATA, name
    assert index.kind("ValueError") is ShapeKind.EXCEPTION
    assert index.kind("RetryWarning") is ShapeKind.EXCEPTION
    assert index.kind("WorkItemStore") is ShapeKind.NONE
    assert index.kind("DispatchRouter") is ShapeKind.NONE
    assert index.kind("SentenceTransformer") is ShapeKind.NONE


def test_merged_index_prefers_the_stronger_kind() -> None:
    local = ShapeIndex({"AuditSink": ShapeKind.DATA})
    external = ShapeIndex({"AuditSink": ShapeKind.PORT, "OrderRepository": ShapeKind.NONE})
    merged = local.merged(external)
    assert merged.kind("AuditSink") is ShapeKind.PORT
    assert merged.kind("OrderRepository") is ShapeKind.NONE


def test_build_shape_index_tolerates_unparseable_sources() -> None:
    index = build_shape_index({"broken.py": "def nope(:", "ok.py": "class Report:\n    value: int\n"})
    assert index.kind("Report") is ShapeKind.DATA


def test_classify_reads_base_suffix_not_just_the_name() -> None:
    import ast

    node = ast.parse("class RepositoryPort(pkg.Protocol): pass").body[0]
    assert isinstance(node, ast.ClassDef)
    assert classify_class_shape(node) is ShapeKind.PORT
