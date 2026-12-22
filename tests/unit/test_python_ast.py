"""The stdlib parser extracts hierarchy, imports, inheritance, receptors and sinks."""

from __future__ import annotations

from repo_viz.metrics import build_shape_index
from repo_viz.model import EdgeKind, NodeKind
from repo_viz.parsers.python_ast import EXTERNAL_ID, parse_source, resolve_from


def _edges(parsed, kind):
    return [edge for edge in parsed.edges if edge.kind is kind]


def test_relative_import_resolution() -> None:
    assert resolve_from("core", 1, ("src", "pkg")) == "src.pkg.core"
    assert resolve_from("core", 2, ("src", "pkg")) == "src.core"
    assert resolve_from(None, 1, ("src", "pkg")) == "src.pkg"


def test_parser_extracts_symbols_imports_inheritance_and_sinks() -> None:
    source = """\
import httpx
from .core import Engine

class Child(Engine):
    def run(self):
        return httpx.get("https://example.test")
"""
    parsed = parse_source(
        source,
        module_id="pkg/api.py",
        package_parts=("pkg",),
        known_modules={"pkg.core": "pkg/core.py"},
    )
    ids = {node.id for node in parsed.nodes}
    assert "pkg/api.py::Child" in ids
    assert "pkg/api.py::Child::run" in ids
    assert all(node.kind is NodeKind.SYMBOL for node in parsed.nodes)

    method = next(node for node in parsed.nodes if node.id.endswith("::run"))
    assert "egress:http" in method.tags
    assert "untyped" in method.tags

    kinds = {edge.kind for edge in parsed.edges}
    assert EdgeKind.IMPORT in kinds
    assert EdgeKind.INHERIT in kinds
    assert EdgeKind.HTTP in kinds
    assert any(edge.target == EXTERNAL_ID for edge in parsed.edges)


def test_parser_consolidates_one_import_edge_per_statement() -> None:
    source = """\
from pkg.core import Router, Engine as E, _hidden
from pkg.core import Helper
"""
    parsed = parse_source(
        source,
        module_id="pkg/api.py",
        package_parts=("pkg",),
        known_modules={"pkg.core": "pkg/core.py"},
    )
    imports = [edge for edge in parsed.edges if edge.kind is EdgeKind.IMPORT]
    assert len(imports) == 2
    first, second = imports
    assert first.target == "pkg/core.py"
    assert first.names == ("Engine", "Router", "_hidden")
    assert first.weight == 1
    assert first.line == 1
    assert second.names == ("Helper",)
    assert second.line == 2


def test_parser_merges_imports_resolving_to_the_same_module_and_line() -> None:
    parsed = parse_source(
        "from pkg.core import A; from pkg.core import B\n",
        module_id="pkg/api.py",
        package_parts=("pkg",),
        known_modules={"pkg.core": "pkg/core.py"},
    )
    imports = [edge for edge in parsed.edges if edge.kind is EdgeKind.IMPORT]
    assert len(imports) == 1
    assert imports[0].names == ("A", "B")


def test_ingress_decorator_marks_receptor() -> None:
    source = """\
from fastapi import FastAPI
app = FastAPI()

@app.get("/healthz")
def health() -> str:
    return "ok"
"""
    parsed = parse_source(source, module_id="api.py")
    function = next(node for node in parsed.nodes if node.id == "api.py::health")
    assert "ingress" in function.tags
    assert "untyped" not in function.tags


def test_probe_detects_global_state_coupling() -> None:
    source = """\
_cache = {}

def update_cache(k: str, v: str) -> None:
    global _cache
    _cache[k] = v
"""
    parsed = parse_source(source, module_id="cache.py")
    fn = next(node for node in parsed.nodes if node.id == "cache.py::update_cache")
    assert "global_state" in fn.tags
    assert "tight_coupling" in fn.tags


def test_probe_detects_uninjectable_class_dependency() -> None:
    source = """\
class OrderProcessor:
    def __init__(self):
        pass

    def process(self, order_id: str):
        repo = OrderRepository()
        gateway = PaymentGateway()
        return repo.save(order_id)
"""
    parsed = parse_source(source, module_id="order.py")
    cls_node = next(node for node in parsed.nodes if node.id == "order.py::OrderProcessor")
    assert "uninjected_dependency" in cls_node.tags
    assert "tight_coupling" in cls_node.tags


def test_probe_flags_god_class_by_method_count() -> None:
    methods = "\n".join(f"    def method_{index}(self) -> None: pass" for index in range(31))
    parsed = parse_source(f"class Large:\n{methods}\n", module_id="large.py")
    cls = next(node for node in parsed.nodes if node.id == "large.py::Large")
    assert "god_class" in cls.tags


def test_probe_permits_injected_dependencies() -> None:
    source = """\
class OrderProcessor:
    def __init__(self, repo: OrderRepository, gateway: PaymentGateway):
        self.repo = repo
        self.gateway = gateway

    def process(self, order_id: str):
        return self.repo.save(order_id)
"""
    parsed = parse_source(source, module_id="order.py")
    cls_node = next(node for node in parsed.nodes if node.id == "order.py::OrderProcessor")
    assert "uninjected_dependency" not in cls_node.tags


def test_function_probe_flags_direct_instantiation_without_injection() -> None:
    source = """\
def handle(request_id: str):
    store = OrderRepository()
    return store.save(request_id)
"""
    parsed = parse_source(source, module_id="handler.py")
    function = next(node for node in parsed.nodes if node.id == "handler.py::handle")
    assert "uninjected_dependency" in function.tags
    assert "tight_coupling" in function.tags


def test_function_probe_permits_an_injected_parameter() -> None:
    source = """\
def handle(store: OrderRepository, request_id: str):
    return store.save(request_id)
"""
    parsed = parse_source(source, module_id="handler.py")
    function = next(node for node in parsed.nodes if node.id == "handler.py::handle")
    assert "uninjected_dependency" not in function.tags
    assert "tight_coupling" not in function.tags


def test_function_probe_ignores_excluded_value_types() -> None:
    source = """\
def handle(raw: str):
    path = Path(raw)
    return str(path)
"""
    parsed = parse_source(source, module_id="handler.py")
    function = next(node for node in parsed.nodes if node.id == "handler.py::handle")
    assert "uninjected_dependency" not in function.tags


def _symbol(parsed, node_id: str):
    return next(node for node in parsed.nodes if node.id == node_id)


def test_dataclass_construction_is_not_a_collaborator() -> None:
    source = """\
from dataclasses import dataclass

@dataclass
class Report:
    name: str

def render() -> Report:
    return Report(name="x")
"""
    parsed = parse_source(source, module_id="report.py")
    function = _symbol(parsed, "report.py::render")
    assert "uninjected_dependency" not in function.tags
    assert "tight_coupling" not in function.tags


def test_enum_and_typed_dict_constructions_are_not_collaborators() -> None:
    source = """\
from enum import StrEnum
from typing import TypedDict

class Reply(StrEnum):
    OK = "ok"

class Payload(TypedDict):
    value: int

def reply() -> str:
    payload: Payload = {"value": 1}
    return Reply("ok")
"""
    parsed = parse_source(source, module_id="reply.py")
    function = _symbol(parsed, "reply.py::reply")
    assert "uninjected_dependency" not in function.tags


def test_exception_construction_is_not_a_collaborator() -> None:
    source = """\
class WorkItemError(Exception):
    pass

def fail() -> None:
    raise WorkItemError("boom")
"""
    parsed = parse_source(source, module_id="errors.py")
    function = _symbol(parsed, "errors.py::fail")
    assert "uninjected_dependency" not in function.tags
    assert "tight_coupling" not in function.tags


def test_repo_wide_shape_index_suppresses_cross_module_models() -> None:
    index = build_shape_index(
        {"models.py": "from pydantic import BaseModel\n\nclass Customer(BaseModel):\n    name: str\n"}
    )
    source = """\
from models import Customer

def build() -> object:
    return Customer(name="x")
"""
    unresolved = parse_source(source, module_id="view.py")
    resolved = parse_source(source, module_id="view.py", shape_index=index)
    assert "uninjected_dependency" in _symbol(unresolved, "view.py::build").tags
    assert "uninjected_dependency" not in _symbol(resolved, "view.py::build").tags


def test_any_annotation_no_longer_counts_as_injection() -> None:
    source = """\
from typing import Any

def handle(work_item: Any):
    store = OrderRepository()
    return store.save(work_item)
"""
    parsed = parse_source(source, module_id="handler.py")
    function = _symbol(parsed, "handler.py::handle")
    assert "uninjected_dependency" in function.tags


def test_shape_annotation_no_longer_counts_as_injection() -> None:
    source = """\
from dataclasses import dataclass

@dataclass
class Widget:
    name: str

def handle(widget: Widget):
    store = OrderRepository()
    return store.save(widget)
"""
    parsed = parse_source(source, module_id="handler.py")
    function = _symbol(parsed, "handler.py::handle")
    assert "uninjected_dependency" in function.tags


def test_port_annotation_still_counts_as_injection() -> None:
    source = """\
from typing import Protocol

class Store(Protocol):
    def save(self, value: str) -> None: ...

def handle(store: Store):
    repo = OrderRepository()
    store.save(repo)
"""
    parsed = parse_source(source, module_id="handler.py")
    function = _symbol(parsed, "handler.py::handle")
    assert "uninjected_dependency" not in function.tags


def test_stored_io_attribute_yields_tight_coupling_without_the_di_verdict() -> None:
    source = """\
class LedgerReader:
    def __init__(self, ledger: Path | None = None) -> None:
        self.ledger = ledger or ledger_path("state")

    def read(self) -> str:
        return load(self.ledger)
"""
    parsed = parse_source(source, module_id="ledger.py")
    cls = _symbol(parsed, "ledger.py::LedgerReader")
    assert "tight_coupling" in cls.tags
    assert "uninjected_dependency" not in cls.tags


def test_lazy_external_collaborator_still_fires() -> None:
    source = """\
class Encoder:
    def __init__(self) -> None:
        self._model = None

    def _load(self):
        from sentence_transformers import SentenceTransformer

        model = SentenceTransformer("all-MiniLM")
        self._model = model
        return model
"""
    parsed = parse_source(source, module_id="encoder.py")
    cls = _symbol(parsed, "encoder.py::Encoder")
    loader = _symbol(parsed, "encoder.py::Encoder::_load")
    assert "uninjected_dependency" in cls.tags
    assert "uninjected_dependency" in loader.tags


def test_test_modules_do_not_emit_di_tags() -> None:
    source = """\
def test_store():
    store = WorkItemStore()
    assert store
"""
    parsed = parse_source(source, module_id="tests/unit/test_store.py")
    function = _symbol(parsed, "tests/unit/test_store.py::test_store")
    assert "uninjected_dependency" not in function.tags
    assert "tight_coupling" not in function.tags


def test_forward_reference_resolves_after_full_collection() -> None:
    source = """\
def caller():
    callee()

def callee():
    pass
"""
    parsed = parse_source(source, module_id="m.py")
    calls = _edges(parsed, EdgeKind.CALL)
    assert [(edge.source, edge.target) for edge in calls] == [("m.py::caller", "m.py::callee")]


def test_self_cls_and_super_calls_resolve_through_the_class_index() -> None:
    source = """\
class Base:
    def inherited(self):
        pass

class Child(Base):
    def run(self):
        self.inherited()
        super().inherited()
        self.helper()

    @classmethod
    def build(cls):
        cls.helper()

    def helper(self):
        pass
"""
    parsed = parse_source(source, module_id="m.py")
    calls = [(edge.source, edge.target) for edge in _edges(parsed, EdgeKind.CALL)]
    assert ("m.py::Child::run", "m.py::Base::inherited") in calls
    assert calls.count(("m.py::Child::run", "m.py::Base::inherited")) == 2
    assert ("m.py::Child::run", "m.py::Child::helper") in calls
    assert ("m.py::Child::build", "m.py::Child::helper") in calls


def test_recursive_self_call_stays_a_self_loop_and_is_not_an_edge() -> None:
    source = """\
class Node:
    def walk(self):
        self.walk()
"""
    parsed = parse_source(source, module_id="m.py")
    assert _edges(parsed, EdgeKind.CALL) == []


def test_type_checking_imports_do_not_create_runtime_import_edges() -> None:
    source = """\
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pkg.other import Thing

from pkg.other import Runtime
"""
    parsed = parse_source(
        source,
        module_id="pkg/api.py",
        package_parts=("pkg",),
        known_modules={"pkg.other": "pkg/other.py"},
    )
    imports = _edges(parsed, EdgeKind.IMPORT)
    assert [(edge.target, edge.names, edge.line) for edge in imports] == [
        ("pkg/other.py", ("Runtime",), 6),
    ]


def test_negated_type_checking_block_still_imports_at_runtime() -> None:
    source = """\
from typing import TYPE_CHECKING

if not TYPE_CHECKING:
    from pkg.other import Runtime
"""
    parsed = parse_source(
        source,
        module_id="pkg/api.py",
        package_parts=("pkg",),
        known_modules={"pkg.other": "pkg/other.py"},
    )
    assert [edge.names for edge in _edges(parsed, EdgeKind.IMPORT)] == [("Runtime",)]


def test_dynamic_import_string_literals_create_import_edges() -> None:
    source = """\
import importlib
from importlib import import_module

importlib.import_module("pkg.one")
import_module("pkg.two")
__import__("pkg.three")
importlib.import_module(module_name)
"""
    known_modules = {
        "pkg.one": "pkg/one.py",
        "pkg.two": "pkg/two.py",
        "pkg.three": "pkg/three.py",
    }
    parsed = parse_source(
        source,
        module_id="pkg/api.py",
        package_parts=("pkg",),
        known_modules=known_modules,
    )
    assert [edge.target for edge in _edges(parsed, EdgeKind.IMPORT)] == [
        "pkg/one.py",
        "pkg/two.py",
        "pkg/three.py",
    ]


def test_imported_call_resolves_to_symbol_with_a_repo_index() -> None:
    source = """\
from pkg.other import thing

def call():
    thing()
"""
    known_modules = {"pkg.other": "pkg/other.py"}
    resolved = parse_source(
        source,
        module_id="pkg/api.py",
        package_parts=("pkg",),
        known_modules=known_modules,
        known_symbols={"pkg.other.thing": "pkg/other.py::thing"},
    )
    assert [(edge.source, edge.target) for edge in _edges(resolved, EdgeKind.CALL)] == [
        ("pkg/api.py::call", "pkg/other.py::thing"),
    ]

    fallback = parse_source(
        source,
        module_id="pkg/api.py",
        package_parts=("pkg",),
        known_modules=known_modules,
    )
    assert [edge.target for edge in _edges(fallback, EdgeKind.CALL)] == ["pkg/other.py"]
