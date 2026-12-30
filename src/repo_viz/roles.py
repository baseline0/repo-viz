"""Node role taxonomy derived from AST evidence.

A role is a property of how a node participates in the program, not a verdict:
it tells the assessment which findings are ordinary for that participation.
Findings are never suppressed; they are marked ``expected_for_role``.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| NodeRole is the five roles a node can carry | roles.py:NodeRole | test_role_tag_round_trips_and_defaults_to_orchestrator |
| ROLE_TAG_PREFIX/role_tag/role_from_tags is how a role travels on a node | roles.py:ROLE_TAG_PREFIX, role_tag, role_from_tags | test_role_tag_round_trips_and_defaults_to_orchestrator |
| function_role/class_role are AST-evidence classifiers used by the parser | roles.py:function_role, class_role | test_data_model_class_from_decorator_and_field_shape, test_class_roles_cover_composition_data_and_adapters |
| EXPECTED_FINDINGS_BY_ROLE/is_expected_for_role: findings stay; they are marked (never suppressed) | roles.py:EXPECTED_FINDINGS_BY_ROLE, is_expected_for_role | test_expected_findings_are_marked_per_role_never_suppressed |"""

from __future__ import annotations

import ast
from enum import StrEnum

from repo_viz.classify import EGRESS_SIGNATURES, SECRET_SOURCES, matches
from repo_viz.metrics import loc

ROLE_TAG_PREFIX = "role:"


class NodeRole(StrEnum):
    """How a node participates in the program."""

    COMPOSITION_ROOT = "composition_root"
    DATA_MODEL = "data_model"
    PURE_HELPER = "pure_helper"
    BOUNDARY_ADAPTER = "boundary_adapter"
    ORCHESTRATOR = "orchestrator"


# A finding listed here is ordinary for the role: it stays in the report and is
# marked expected, never dropped. Everything else remains unexpected.
EXPECTED_FINDINGS_BY_ROLE: dict[NodeRole, frozenset[str]] = {
    NodeRole.COMPOSITION_ROOT: frozenset({"coupling", "boundary", "sentinel", "arch_drift"}),
    NodeRole.DATA_MODEL: frozenset({"complexity", "hygiene", "sentinel"}),
    NodeRole.PURE_HELPER: frozenset({"hygiene"}),
    NodeRole.BOUNDARY_ADAPTER: frozenset({"security", "boundary", "exception_swallow"}),
    NodeRole.ORCHESTRATOR: frozenset({"coupling", "hotspot", "cognitive_friction"}),
}

_DATA_MODEL_DECORATORS = frozenset({"dataclass", "attr.s", "attrs.define", "attrs.frozen"})
_DATA_MODEL_BASES = ("BaseModel", "TypedDict", "NamedTuple", "Enum", "IntEnum", "StrEnum", "Protocol")
_COMPOSITION_NAMES = frozenset({"main", "create_app", "build_app", "wire_dependencies", "configure_app"})
_COMPOSITION_PREFIXES = ("build_", "make_", "create_", "wire_", "configure_")
_ADAPTER_SUFFIXES = (
    "Client",
    "Adapter",
    "Gateway",
    "Repository",
    "Store",
    "Transport",
    "Connector",
    "Session",
    "Api",
    "API",
)
_IMPURE_CALLS = frozenset({"open", "print", "input", "exec", "eval", "compile", "__import__"})
_IMPURE_METHODS = frozenset(
    {"read_text", "write_text", "read_bytes", "write_bytes", "open", "unlink", "mkdir", "rmdir", "touch"}
)
_MUTATING_METHODS = frozenset(
    {"append", "extend", "insert", "pop", "remove", "clear", "update", "setdefault", "write", "writelines", "send"}
)
_PURE_LOC_LIMIT = 40


def role_tag(role: NodeRole) -> str:
    """Return the node tag that carries ``role``."""
    return f"{ROLE_TAG_PREFIX}{role.value}"


def role_from_tags(tags: frozenset[str] | set[str] | tuple[str, ...]) -> NodeRole:
    """Read the first role tag, defaulting to orchestrator when none is present."""
    for tag in sorted(tags):
        if tag.startswith(ROLE_TAG_PREFIX):
            try:
                return NodeRole(tag[len(ROLE_TAG_PREFIX) :])
            except ValueError:
                continue
    return NodeRole.ORCHESTRATOR


def is_expected_for_role(role: NodeRole, indicator_id: str) -> bool:
    """Return True when a finding is ordinary for the role (it is still reported)."""
    return indicator_id in EXPECTED_FINDINGS_BY_ROLE.get(role, frozenset())


def _dotted(expr: ast.expr) -> str:
    """Render a Name/Attribute chain without evaluating it."""
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        prefix = _dotted(expr.value)
        return f"{prefix}.{expr.attr}" if prefix else expr.attr
    if isinstance(expr, ast.Call):
        return _dotted(expr.func)
    return ""


def _root_name(expr: ast.expr) -> str:
    while isinstance(expr, ast.Attribute):
        expr = expr.value
    return expr.id if isinstance(expr, ast.Name) else ""


def _has_external_call(node: ast.AST) -> bool:
    """True when the subtree calls an egress family or reads a secret source."""
    prefixes = tuple(prefix for family in EGRESS_SIGNATURES.values() for prefix in family)
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            dotted = _dotted(child.func)
            if matches(dotted, prefixes) or matches(dotted, SECRET_SOURCES):
                return True
    return False


def _looks_like_constructor(expr: ast.expr) -> str | None:
    """Name of a PascalCase call target, the shape a composition root wires together."""
    if isinstance(expr, ast.Name):
        name = expr.id
    elif isinstance(expr, ast.Attribute):
        name = expr.attr
    else:
        return None
    if len(name) > 1 and name[0].isupper() and not name.isupper() and "_" not in name:
        return name
    return None


def _constructed_names(node: ast.AST) -> set[str]:
    """Distinct PascalCase constructor names called in the subtree."""
    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            name = _looks_like_constructor(child.func)
            if name is not None:
                names.add(name)
    return names


def _is_data_model_class(node: ast.ClassDef) -> bool:
    """True for a record-shaped class: model decorators, model bases, or fields only."""
    for decorator in node.decorator_list:
        dotted = _dotted(decorator)
        if dotted in _DATA_MODEL_DECORATORS or dotted.split(".")[-1] == "dataclass":
            return True
    for base in node.bases:
        dotted = _dotted(base)
        if dotted in _DATA_MODEL_BASES or dotted.endswith(tuple(f".{name}" for name in _DATA_MODEL_BASES)):
            return True
    has_fields = False
    for statement in node.body:
        if isinstance(statement, ast.AnnAssign):
            has_fields = True
            continue
        if isinstance(statement, (ast.Assign, ast.Pass)):
            continue
        if isinstance(statement, ast.Expr) and isinstance(statement.value, ast.Constant):
            continue
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)) and statement.name == "__post_init__":
            continue
        return False
    return has_fields


def _is_composition_class(node: ast.ClassDef) -> bool:
    """True for a class whose job is assembling an object graph."""
    return node.name.endswith(("Container", "Factory", "Builder", "CompositionRoot")) or node.name in {
        "App",
        "Application",
    }


def _mutates_parameter(target: ast.expr, parameters: set[str]) -> bool:
    if isinstance(target, (ast.Attribute, ast.Subscript)):
        return _root_name(target) in parameters | {"self", "cls"}
    return False


def _is_pure_shape(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Conservative purity: no I/O, no parameter mutation, no state escape, bounded size."""
    if loc(node) > _PURE_LOC_LIMIT:
        return False
    parameters = {
        arg.arg
        for arg in [
            *node.args.posonlyargs,
            *node.args.args,
            *node.args.kwonlyargs,
            *([node.args.vararg] if node.args.vararg else []),
            *([node.args.kwarg] if node.args.kwarg else []),
        ]
    }
    has_return = False
    for child in ast.walk(node):
        if isinstance(child, (ast.Global, ast.Nonlocal, ast.Await, ast.With, ast.AsyncWith, ast.Yield, ast.YieldFrom)):
            return False
        if isinstance(child, ast.Return):
            has_return = has_return or child.value is not None
        elif isinstance(child, ast.Assign):
            if any(_mutates_parameter(target, parameters) for target in child.targets):
                return False
        elif isinstance(child, (ast.AnnAssign, ast.AugAssign)):
            if _mutates_parameter(child.target, parameters):
                return False
        elif isinstance(child, ast.Call):
            dotted = _dotted(child.func)
            if dotted in _IMPURE_CALLS or dotted.split(".")[-1] in _IMPURE_CALLS:
                return False
            if isinstance(child.func, ast.Attribute):
                if child.func.attr in _IMPURE_METHODS:
                    return False
                receiver = child.func.value
                if (
                    isinstance(receiver, ast.Name)
                    and receiver.id in parameters
                    and child.func.attr in _MUTATING_METHODS
                ):
                    return False
    return has_return


def function_role(node: ast.FunctionDef | ast.AsyncFunctionDef, *, ingress: bool = False) -> NodeRole:
    """Classify one function from its AST evidence.

    Precedence: boundary adapter (ingress or external calls), composition root
    (constructs the object graph), pure helper (bounded, no escaping effects),
    orchestrator (everything that coordinates).
    """
    if ingress or _has_external_call(node):
        return NodeRole.BOUNDARY_ADAPTER
    constructed = _constructed_names(node)
    if len(constructed) >= 2 or (constructed and node.name.startswith(_COMPOSITION_PREFIXES)):
        return NodeRole.COMPOSITION_ROOT
    if node.name in _COMPOSITION_NAMES and constructed:
        return NodeRole.COMPOSITION_ROOT
    if _is_pure_shape(node):
        return NodeRole.PURE_HELPER
    return NodeRole.ORCHESTRATOR


def class_role(node: ast.ClassDef) -> NodeRole:
    """Classify one class from its declaration and body evidence."""
    if _is_data_model_class(node):
        return NodeRole.DATA_MODEL
    if _is_composition_class(node):
        return NodeRole.COMPOSITION_ROOT
    bases = {_dotted(base) for base in node.bases}
    if node.name.endswith(_ADAPTER_SUFFIXES) or any(base.endswith(_ADAPTER_SUFFIXES) for base in bases):
        return NodeRole.BOUNDARY_ADAPTER
    return NodeRole.ORCHESTRATOR


__all__ = [
    "EXPECTED_FINDINGS_BY_ROLE",
    "ROLE_TAG_PREFIX",
    "NodeRole",
    "class_role",
    "function_role",
    "is_expected_for_role",
    "role_from_tags",
    "role_tag",
]
