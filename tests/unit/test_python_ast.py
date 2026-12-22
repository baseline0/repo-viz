"""The stdlib parser extracts hierarchy, imports, inheritance, receptors and sinks."""

from __future__ import annotations

from repo_viz.model import EdgeKind, NodeKind
from repo_viz.parsers.python_ast import EXTERNAL_ID, parse_source, resolve_from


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
