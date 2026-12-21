"""Role classification from AST evidence: five roles, and findings marked not suppressed."""

from __future__ import annotations

from repo_viz.parsers.python_ast import parse_source
from repo_viz.roles import NodeRole, is_expected_for_role, role_from_tags, role_tag


def _role(source: str, suffix: str) -> NodeRole:
    parsed = parse_source(source, module_id="mod.py")
    node = next(item for item in parsed.nodes if item.id.endswith(suffix))
    return role_from_tags(node.tags)


def test_role_tag_round_trips_and_defaults_to_orchestrator() -> None:
    assert role_tag(NodeRole.DATA_MODEL) == "role:data_model"
    assert role_from_tags({role_tag(NodeRole.DATA_MODEL)}) is NodeRole.DATA_MODEL
    assert role_from_tags(frozenset()) is NodeRole.ORCHESTRATOR


def test_data_model_class_from_decorator_and_field_shape() -> None:
    decorated = "@dataclass\nclass Point:\n    x: int\n    y: int\n"
    assert _role(decorated, "::Point") is NodeRole.DATA_MODEL

    fields_only = "class Span:\n    start: int\n    end: int\n"
    assert _role(fields_only, "::Span") is NodeRole.DATA_MODEL


def test_composition_root_wires_objects():
    source = "def build_service(repo: Repo, gateway: Gateway) -> Service:\n    return Service(repo, gateway)\n"
    assert _role(source, "::build_service") is NodeRole.COMPOSITION_ROOT


def test_boundary_adapter_covers_ingress_and_egress():
    ingress = (
        "from fastapi import FastAPI\napp = FastAPI()\n\n@app.get('/healthz')\ndef health() -> str:\n    return 'ok'\n"
    )
    assert _role(ingress, "::health") is NodeRole.BOUNDARY_ADAPTER

    egress = "import httpx\n\ndef fetch(url: str):\n    return httpx.get(url)\n"
    assert _role(egress, "::fetch") is NodeRole.BOUNDARY_ADAPTER


def test_pure_helper_and_orchestrator_are_distinguished():
    pure = "def add(a: int, b: int) -> int:\n    return a + b\n"
    assert _role(pure, "::add") is NodeRole.PURE_HELPER

    coordinating = "def run(x):\n    step_one(x)\n    step_two(x)\n    step_three(x)\n"
    assert _role(coordinating, "::run") is NodeRole.ORCHESTRATOR

    reading = "def load(path):\n    return path.read_text()\n"
    assert _role(reading, "::load") is NodeRole.ORCHESTRATOR


def test_class_roles_cover_composition_data_and_adapters() -> None:
    container = "class AppContainer:\n    def build(self):\n        return Service()\n"
    assert _role(container, "::AppContainer") is NodeRole.COMPOSITION_ROOT

    adapter = "class HttpGateway:\n    def fetch(self, url):\n        return client.get(url)\n"
    assert _role(adapter, "::HttpGateway") is NodeRole.BOUNDARY_ADAPTER


def test_expected_findings_are_marked_per_role_never_suppressed() -> None:
    assert is_expected_for_role(NodeRole.DATA_MODEL, "complexity")
    assert is_expected_for_role(NodeRole.BOUNDARY_ADAPTER, "security")
    assert is_expected_for_role(NodeRole.COMPOSITION_ROOT, "coupling")
    assert not is_expected_for_role(NodeRole.PURE_HELPER, "coupling")
    assert not is_expected_for_role(NodeRole.DATA_MODEL, "security")
