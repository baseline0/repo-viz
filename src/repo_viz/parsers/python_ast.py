"""Standard-library AST parser: imports, calls, inheritance, receptors and sinks.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| parse_source/collect_source/resolve_source are pure entry points; take source text or parsed tree, never touch filesystem; parse_source indexes shapes, accepts optional known_symbols; collect_source visits module once and defers calls; resolve_source finishes against symbol index; one parse per file | parsers/python_ast.py:parse_source, collect_source, resolve_source | test_symbol_fixture_keeps_existing_call_edges_and_adds_symbol_targets, test_attribute_call_on_imported_module_resolves_to_symbol |
| ParseResult contains symbol nodes plus leaf edges for one module | parsers/python_ast.py:ParseResult | docstring invariant (no automated test) |
| resolve_from performs Python relative-import resolution against containing package | parsers/python_ast.py:resolve_from | docstring invariant (no automated test) |
| _Collector is one AST walk recording definitions, imports, pending calls; resolve_pending_calls resolves afterwards so forward references create call edges; pending call keeps only target shape | parsers/python_ast.py:_Collector | test_forward_reference_resolves_after_full_collection |
| _Collector._import_edge creates one import edge per (module, line); from x import a,b,c carries all aliases in Edge.names; weight stays one per edge | parsers/python_ast.py:_Collector._import_edge | test_parser_merges_imports_resolving_to_the_same_module_and_line |
| _is_type_checking_guard/_Collector.visit_If: imports under if TYPE_CHECKING are annotation-only, never runtime import edges | parsers/python_ast.py:_is_type_checking_guard, _Collector.visit_If | test_type_checking_imports_do_not_create_runtime_import_edges |
| _dynamic_import_target resolves importlib.import_module('x') and __import__('x') string literals to import edge | parsers/python_ast.py:_dynamic_import_target | test_dynamic_import_string_literals_create_import_edges |
| _BaseReference/_Collector.index_bases: resolved base classes power inheritance edges and super()/inherited self method resolution | parsers/python_ast.py:_BaseReference, _Collector.index_bases | docstring invariant (no automated test) |
| is_likely_class_instantiation is shared construction probe; declared data shape, exception, or port is never a collaborator | parsers/python_ast.py:is_likely_class_instantiation | test_dataclass_construction_is_not_a_collaborator, test_enum_and_typed_dict_constructions_are_not_collaborators, test_exception_construction_is_not_a_collaborator |
| function_instantiation_tags/_class_tags/_function_tags: structural tags including role: tag from repo_viz.roles (role describes participation, never suppresses finding); construction finding needs non-shape callee and no collaborator-typed parameter; tight_coupling stands alone for stored I/O attribute | parsers/python_ast.py:function_instantiation_tags, _class_tags, _function_tags | test_function_probe_flags_direct_instantiation_without_injection |
| _stored_io_attributes finds self.x assignments holding constructed collaborator or path used with I/O; evidence a data class never has | parsers/python_ast.py:_stored_io_attributes | docstring invariant (no automated test) |"""

from __future__ import annotations

import ast
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field, replace

from repo_viz.classify import classify_call, is_ingress_decorator
from repo_viz.metrics import (
    ShapeIndex,
    ShapeKind,
    cognitive_complexity,
    cyclomatic,
    is_untyped,
    loc,
    shape_index_from_tree,
)
from repo_viz.model import Edge, EdgeKind, Metrics, Node, NodeKind, Track
from repo_viz.roles import class_role, function_role, role_tag

EXTERNAL_ID = "external"
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_GOD_CLASS_METHODS = 30

_EXCLUDED_INSTANTIATIONS = frozenset(
    {
        "BaseException",
        "Exception",
        "ValueError",
        "TypeError",
        "KeyError",
        "IndexError",
        "AttributeError",
        "RuntimeError",
        "NotImplementedError",
        "IOError",
        "OSError",
        "FileNotFoundError",
        "StopIteration",
        "PermissionError",
        "TimeoutError",
        "Path",
        "Option",
        "Exit",
        "BadParameter",
        "Argument",
        "PurePath",
        "PosixPath",
        "WindowsPath",
        "UUID",
        "Decimal",
        "datetime",
        "date",
        "time",
        "timedelta",
        "timezone",
        "UTC",
        "Counter",
        "defaultdict",
        "deque",
        "OrderedDict",
        "BytesIO",
        "StringIO",
        "Pattern",
        "Match",
        "AsyncMock",
        "MagicMock",
        "Mock",
        "NonCallableMagicMock",
        "NonCallableMock",
        "CompletedProcess",
        "SimpleNamespace",
        "TemporaryDirectory",
        "Depends",
        "Query",
        "Body",
        "Header",
        "Cookie",
        "Form",
        "UploadFile",
    }
)

# Type expressions are annotations, never collaborators. ``Any`` in particular used to
# suppress every finding in a function because it is PascalCase.
_TYPING_NAMES = frozenset(
    {
        "Annotated",
        "Any",
        "Awaitable",
        "Callable",
        "ClassVar",
        "Coroutine",
        "Dict",
        "Final",
        "FrozenSet",
        "Generator",
        "Generic",
        "Iterable",
        "Iterator",
        "List",
        "Literal",
        "Mapping",
        "MutableMapping",
        "MutableSequence",
        "Never",
        "NoReturn",
        "Optional",
        "Protocol",
        "Self",
        "Sequence",
        "Set",
        "Tuple",
        "Type",
        "TypedDict",
        "TypeVar",
        "Union",
    }
)

# Evidence that a stored attribute is an I/O seam rather than a value.
_IO_CALL_TOKENS = frozenset(
    {
        "acquire",
        "commit",
        "connect",
        "cursor",
        "delete",
        "download",
        "dump",
        "enqueue",
        "execute",
        "executemany",
        "executescript",
        "exists",
        "fetch",
        "get",
        "glob",
        "iterdir",
        "load",
        "mkdir",
        "open",
        "patch",
        "post",
        "publish",
        "put",
        "query",
        "read",
        "recv",
        "request",
        "resolve",
        "rollback",
        "save",
        "send",
        "touch",
        "unlink",
        "upload",
        "write",
    }
)
_IO_METHOD_NAMES = frozenset(
    {
        "close",
        "commit",
        "connect",
        "cursor",
        "execute",
        "executemany",
        "executescript",
        "exists",
        "get",
        "glob",
        "iterdir",
        "mkdir",
        "open",
        "patch",
        "post",
        "put",
        "delete",
        "read",
        "read_bytes",
        "read_text",
        "request",
        "resolve",
        "rglob",
        "rollback",
        "send",
        "unlink",
        "write",
        "write_bytes",
        "write_text",
    }
)
_PATHISH_ATTR_SUFFIXES = ("path", "dir", "file", "url", "dsn", "conn", "connection", "db", "ledger")


def _terminal_name(expr: ast.expr) -> str | None:
    """Return the last component of a Name/Attribute expression."""
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    if isinstance(expr, ast.Call):
        return _terminal_name(expr.func)
    return None


def _is_pascal_case(name: str) -> bool:
    """PascalCase / CamelCase: starts uppercase, has lowercase, no underscore."""
    return len(name) > 1 and name[0].isupper() and not name.isupper() and "_" not in name


def _is_test_module(module_id: str) -> bool:
    """True for test-tier paths: tests, specs and test-looking file names.

    Test code wires fakes and collaborators on purpose; a production DI finding is
    not actionable there, and assessment already ranks test candidates separately.
    """
    parts = module_id.replace("\\", "/").split("/")
    name = parts[-1]
    return (
        any(part in {"tests", "test", "specs"} for part in parts[:-1])
        or name == "conftest.py"
        or name.startswith("test_")
        or name.endswith("_test.py")
    )


def _local_nodes(scope: ast.AST) -> Iterable[ast.AST]:
    """Yield nodes owned by ``scope``, excluding nested function and class bodies."""
    yield scope
    for child in ast.iter_child_nodes(scope):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield from _local_nodes(child)


def _owned_nodes(scope: ast.AST) -> Iterable[ast.AST]:
    """Nodes of a scope, including a class's methods but no deeper nested scope."""
    yield scope
    for child in ast.iter_child_nodes(scope):
        if isinstance(child, _FUNCTIONS):
            if isinstance(scope, ast.ClassDef):
                yield from _local_nodes(child)
            continue
        if isinstance(child, ast.ClassDef):
            continue
        yield from _local_nodes(child)


def is_likely_class_instantiation(expr: ast.expr, shapes: ShapeIndex | None = None) -> bool:
    """Return True if an AST call target represents a class instantiation candidate for DI.

    ``shapes`` is the same-repo shape index. A name it classifies as a data record,
    exception or port is not a collaborator: constructing a result is not a dependency.
    Without an index only the suffix fallback applies.
    """
    name = _terminal_name(expr)
    if name is None or not _is_pascal_case(name):
        return False
    if name in _EXCLUDED_INSTANTIATIONS or name in _TYPING_NAMES:
        return False
    index = shapes if shapes is not None else ShapeIndex()
    return not index.is_shape(name)


_SINGLETON_ACCESSORS = frozenset({"get_instance", "instance", "get_default", "default_instance"})


def _state_access(node: ast.AST) -> tuple[bool, bool]:
    """(uses global/nonlocal, calls a singleton accessor) from one AST walk."""
    global_state = False
    singleton = False
    for child in ast.walk(node):
        if isinstance(child, (ast.Global, ast.Nonlocal)):
            global_state = True
        elif (
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Attribute)
            and child.func.attr in _SINGLETON_ACCESSORS
        ):
            singleton = True
        if global_state and singleton:
            break
    return global_state, singleton


def has_global_state_access(node: ast.AST) -> bool:
    """Return True if AST node uses global or nonlocal statements."""
    return _state_access(node)[0]


def has_singleton_access(node: ast.AST) -> bool:
    """Return True if AST node calls singleton accessors or global service locators."""
    return _state_access(node)[1]


def _annotation_names(annotation: ast.expr | None) -> tuple[str, ...]:
    """Unwrap union, generic and tuple annotations to their terminal names."""
    if annotation is None:
        return ()
    names: list[str] = []
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        names.extend(_annotation_names(annotation.left))
        names.extend(_annotation_names(annotation.right))
    elif isinstance(annotation, ast.Subscript):
        names.extend(_annotation_names(annotation.slice))
    elif isinstance(annotation, ast.Tuple):
        for element in annotation.elts:
            names.extend(_annotation_names(element))
    else:
        name = _terminal_name(annotation)
        if name is not None:
            names.append(name)
    return tuple(dict.fromkeys(names))


def _is_collaborator_type(name: str, shapes: ShapeIndex) -> bool:
    """True when an annotation name denotes an injected collaborator or port."""
    kind = shapes.kind(name)
    if kind is ShapeKind.PORT:
        return True
    if kind is not ShapeKind.NONE:
        return False
    if name in _TYPING_NAMES or name in _EXCLUDED_INSTANTIATIONS:
        return False
    return _is_pascal_case(name)


def _function_arguments(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.arg]:
    arguments = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
    if node.args.vararg:
        arguments.append(node.args.vararg)
    if node.args.kwarg:
        arguments.append(node.args.kwarg)
    return arguments


def _function_has_injected_parameter(node: ast.FunctionDef | ast.AsyncFunctionDef, shapes: ShapeIndex) -> bool:
    """Return True when a caller-facing annotation supplies a collaborator or port."""
    return any(
        _is_collaborator_type(name, shapes)
        for argument in _function_arguments(node)
        for name in _annotation_names(argument.annotation)
    )


def _collaborator_calls(scope: ast.AST, shapes: ShapeIndex) -> frozenset[str]:
    """Distinct non-shape constructor names called in the scope's own body."""
    names = {
        _terminal_name(child.func)
        for child in _owned_nodes(scope)
        if isinstance(child, ast.Call) and is_likely_class_instantiation(child.func, shapes)
    }
    return frozenset(name for name in names if name is not None)


def function_instantiation_tags(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    shapes: ShapeIndex | None = None,
) -> frozenset[str]:
    """Tag a function that directly constructs a collaborator without injection."""
    index = shapes if shapes is not None else ShapeIndex()
    calls = _collaborator_calls(node, index)
    if calls and not _function_has_injected_parameter(node, index):
        return frozenset({"uninjected_dependency", "tight_coupling"})
    return frozenset()


def _injected_collaborator_params(node: ast.ClassDef, shapes: ShapeIndex) -> list[str]:
    """Return constructor parameters typed as a collaborator or port."""
    init_method = next(
        (item for item in node.body if isinstance(item, _FUNCTIONS) and item.name == "__init__"),
        None,
    )
    if init_method is None:
        return []
    return [
        argument.arg
        for argument in _function_arguments(init_method)
        if argument.arg not in {"self", "cls"}
        and any(_is_collaborator_type(name, shapes) for name in _annotation_names(argument.annotation))
    ]


def _self_attribute(target: ast.expr) -> str | None:
    """Attribute name of a ``self.<attr>`` target, else None."""
    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self":
        return target.attr
    return None


def _resolve_local(value: ast.expr, bindings: Mapping[str, ast.expr]) -> ast.expr:
    """Follow a local name to the expression bound in the same function."""
    seen: set[str] = set()
    while isinstance(value, ast.Name) and value.id in bindings and value.id not in seen:
        seen.add(value.id)
        value = bindings[value.id]
    return value


def _attribute_root(expr: ast.expr) -> str | None:
    """The first ``self.<attr>`` in an attribute chain, if any."""
    current = expr
    while isinstance(current, ast.Attribute):
        if isinstance(current.value, ast.Name) and current.value.id == "self":
            return current.attr
        current = current.value
    return None


def _call_tokens(call: ast.Call) -> set[str]:
    """Word tokens of a call's terminal name: ``bounded_connect`` -> {bounded, connect}."""
    name = _terminal_name(call.func) or ""
    return {token for token in name.replace(".", "_").split("_") if token}


def _is_pathish(value: ast.expr, attribute: str) -> bool:
    """True when an assigned value is a filesystem-ish address."""
    if attribute.lower().endswith(_PATHISH_ATTR_SUFFIXES):
        return True
    for child in ast.walk(value):
        if isinstance(child, ast.Call):
            name = (_terminal_name(child.func) or "").lower()
            if name in {"path", "purepath"} or name.endswith(("_path", "_dir", "_file", "_url")):
                return True
        elif isinstance(child, ast.Name) and child.id.lower().endswith(("_path", "_dir", "_file", "_url")):
            return True
    return False


def _io_attribute_roots(node: ast.ClassDef) -> frozenset[str]:
    """``self.<attr>`` roots feeding an I/O-flavoured call or method, in one walk."""
    roots: set[str] = set()
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        tokens = _call_tokens(child)
        if isinstance(child.func, ast.Attribute):
            root = _attribute_root(child.func.value)
            if root is not None and (child.func.attr in _IO_METHOD_NAMES or tokens & _IO_CALL_TOKENS):
                roots.add(root)
        for argument in [*child.args, *(keyword.value for keyword in child.keywords)]:
            root = _attribute_root(argument)
            if root is not None and tokens & _IO_CALL_TOKENS:
                roots.add(root)
    return frozenset(roots)


def _stored_io_attributes(node: ast.ClassDef, shapes: ShapeIndex) -> frozenset[str]:
    """Attributes that store a constructed collaborator or a path used for I/O.

    This is the collaborator evidence a pure data class never has: a record keeps
    values, while a service keeps a handle it later reads, writes or connects with.
    """
    found: set[str] = set()
    io_roots = _io_attribute_roots(node)
    for item in node.body:
        if not isinstance(item, _FUNCTIONS):
            continue
        bindings: dict[str, ast.expr] = {}
        assigned: list[tuple[str, ast.expr]] = []
        for child in _local_nodes(item):
            if isinstance(child, ast.Assign):
                for target in child.targets:
                    attribute = _self_attribute(target)
                    if attribute is not None:
                        assigned.append((attribute, child.value))
                    elif isinstance(target, ast.Name):
                        bindings[target.id] = child.value
            elif isinstance(child, ast.AnnAssign) and child.value is not None:
                attribute = _self_attribute(child.target)
                if attribute is not None:
                    assigned.append((attribute, child.value))
                elif isinstance(child.target, ast.Name):
                    bindings[child.target.id] = child.value
        for attribute, value in assigned:
            resolved = _resolve_local(value, bindings)
            constructs = any(
                isinstance(grandchild, ast.Call) and is_likely_class_instantiation(grandchild.func, shapes)
                for grandchild in ast.walk(resolved)
            )
            if constructs or (_is_pathish(resolved, attribute) and attribute in io_roots):
                found.add(attribute)
    return frozenset(found)


def _class_tags(node: ast.ClassDef, shapes: ShapeIndex, *, is_test: bool = False) -> frozenset[str]:
    """Derive structural-probe tags for one class without visitor state."""
    method_count = sum(isinstance(item, _FUNCTIONS) for item in node.body)
    tags: set[str] = set()
    if method_count > _GOD_CLASS_METHODS:
        tags.add("god_class")
    if shapes.kind(node.name) is not ShapeKind.NONE:
        # A data record, exception or port carries no collaborator tags of its own.
        tags.add(role_tag(class_role(node)))
        return frozenset(tags)

    uses_global = False
    uses_singleton = False
    for item in node.body:
        if not isinstance(item, _FUNCTIONS):
            continue
        item_global, item_singleton = _state_access(item)
        uses_global = uses_global or item_global
        uses_singleton = uses_singleton or item_singleton

    calls = frozenset() if is_test else _collaborator_calls(node, shapes)
    injected = _injected_collaborator_params(node, shapes)
    stored = frozenset() if is_test else _stored_io_attributes(node, shapes)

    if uses_global:
        tags.update({"global_state", "tight_coupling"})
    if uses_singleton:
        tags.add("tight_coupling")
    if calls and not injected:
        tags.update({"uninjected_dependency", "tight_coupling"})
    elif calls or stored:
        # Independent coupling evidence: a collaborator exists even when injected.
        tags.add("tight_coupling")
    if (method_count >= 10 or loc(node) >= 100) and not injected and (calls or uses_global):
        tags.update({"god_component", "uninjected_dependency"})
    tags.add(role_tag(class_role(node)))
    return frozenset(tags)


def _function_tags(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    shapes: ShapeIndex,
    *,
    is_test: bool = False,
) -> frozenset[str]:
    """Derive ingress, typing and coupling tags for one function."""
    tags: set[str] = set()
    decorators = [
        dotted_name(decorator.func if isinstance(decorator, ast.Call) else decorator)
        for decorator in node.decorator_list
    ]
    ingress = any(name is not None and is_ingress_decorator(name) for name in decorators)
    if ingress:
        tags.add("ingress")
    tags.add("untyped" if is_untyped(node) else "typed")
    uses_global, uses_singleton = _state_access(node)
    if uses_global:
        tags.update({"global_state", "tight_coupling"})
    if uses_singleton:
        tags.add("tight_coupling")
    if not is_test:
        tags.update(function_instantiation_tags(node, shapes))
    tags.add(role_tag(function_role(node, ingress=ingress)))
    return frozenset(tags)


@dataclass(frozen=True, slots=True)
class ParseResult:
    """Symbol nodes and leaf edges extracted from one module."""

    nodes: tuple[Node, ...]
    edges: tuple[Edge, ...]


@dataclass(frozen=True, slots=True)
class CollectedModule:
    """One module visited once, its calls pending until the symbol index is known."""

    module_id: str
    nodes: tuple[Node, ...]
    _collector: _Collector = field(repr=False)


def resolve_from(module: str | None, level: int, package_parts: tuple[str, ...]) -> str:
    """Resolve a ``from ... import`` target to a dotted module name."""
    if level == 0:
        return module or ""
    keep = max(0, len(package_parts) - (level - 1))
    parts = list(package_parts[:keep])
    if module:
        parts.extend(module.split("."))
    return ".".join(parts)


def dotted_name(expr: ast.expr) -> str | None:
    """Return the dotted spelling of a Name/Attribute chain, or None."""
    parts: list[str] = []
    while isinstance(expr, ast.Attribute):
        parts.append(expr.attr)
        expr = expr.value
    if isinstance(expr, ast.Name):
        parts.append(expr.id)
        return ".".join(reversed(parts))
    return None


def _is_type_checking_guard(test: ast.expr) -> bool:
    """True for ``if TYPE_CHECKING`` / ``if typing.TYPE_CHECKING``."""
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _is_super_call(expr: ast.expr) -> bool:
    """True for a bare ``super()`` call expression."""
    return isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == "super"


def _literal_string(expr: ast.expr | None) -> str | None:
    """The value of a string literal, else None."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    return None


@dataclass(frozen=True, slots=True)
class _BaseReference:
    """One resolved class base: its graph target and fully dotted Python name."""

    target: str | None
    dotted: str


@dataclass(frozen=True, slots=True)
class _CallTarget:
    """Structural shape of a call target, kept without the AST subtree."""

    kind: str  # "name", "attr", "super" or "other"
    root: str = ""
    path: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _PendingCall:
    """A call recorded during the walk, resolved once every definition is known."""

    scope: str
    class_id: str | None
    target: _CallTarget
    line: int


def _call_target(func: ast.expr) -> _CallTarget:
    """The shape of a call target: a name, an attribute chain, ``super()`` or nothing.

    Recorded instead of the expression itself so a deferred call does not keep its
    AST alive; resolution only ever reads this shape.
    """
    if isinstance(func, ast.Name):
        return _CallTarget("name", func.id)
    if isinstance(func, ast.Attribute):
        parts: list[str] = []
        current: ast.expr = func
        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        if isinstance(current, ast.Name):
            return _CallTarget("attr", current.id, tuple(reversed(parts)))
        if _is_super_call(current):
            return _CallTarget("super", "", tuple(reversed(parts)))
    return _CallTarget("other")


class _Collector(ast.NodeVisitor):
    def __init__(
        self,
        module_id: str,
        package_parts: tuple[str, ...],
        known_modules: Mapping[str, str],
        shapes: ShapeIndex,
        known_symbols: Mapping[str, str] | None = None,
    ) -> None:
        self.module_id = module_id
        self.package_parts = package_parts
        self.known_modules: Mapping[str, str] = known_modules if known_modules is not None else {}
        self.known_symbols: Mapping[str, str] = known_symbols if known_symbols is not None else {}
        self.known_symbol_ids: Collection[str] = frozenset(self.known_symbols.values())
        self.shapes = shapes
        self.is_test = _is_test_module(module_id)
        self.nodes: list[Node] = []
        self.edges: list[Edge] = []
        self.aliases: dict[str, str] = {}
        self.imported_symbols: dict[str, tuple[str, str]] = {}
        self.defined: dict[str, str] = {}
        self.symbol_ids: set[str] = set()
        self.node_ids: dict[int, str] = {}
        self.node_positions: dict[str, int] = {}
        self.scopes: list[str] = []
        self.class_scopes: list[str] = []
        self.scope_symbols: dict[str, dict[str, str]] = {}
        self.parents: dict[str, str] = {}
        self.pending_calls: list[_PendingCall] = []
        self.class_bases: dict[str, tuple[_BaseReference, ...]] = {}
        self._import_edges: dict[tuple[str, int], int] = {}
        self._type_checking = 0

    @property
    def scope(self) -> str:
        return self.scopes[-1] if self.scopes else self.module_id

    @property
    def class_id(self) -> str | None:
        return self.class_scopes[-1] if self.class_scopes else None

    def _add_symbol(
        self,
        symbol_id: str,
        node: ast.AST,
        parent: str,
        lod_rank: int,
        tags: frozenset[str],
        complexity: int = 0,
        cognitive: int = 0,
    ) -> str:
        if symbol_id in self.symbol_ids:
            symbol_id = f"{symbol_id}@{getattr(node, 'lineno', 0)}"
        self.node_ids[id(node)] = symbol_id
        self.symbol_ids.add(symbol_id)
        self.parents[symbol_id] = parent
        name = getattr(node, "name", None)
        if name:
            self.scope_symbols.setdefault(parent, {}).setdefault(name, symbol_id)
        self.nodes.append(
            Node(
                id=symbol_id,
                label=getattr(node, "name", symbol_id),
                kind=NodeKind.SYMBOL,
                parent=parent,
                lod_rank=lod_rank,
                path=None,
                tags=tags,
                metrics=Metrics(complexity=complexity, cognitive_complexity=cognitive, loc=loc(node)),
            )
        )
        self.node_positions[symbol_id] = len(self.nodes) - 1
        return symbol_id

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        class_id = f"{self.module_id}::{node.name}"
        class_id = self._add_symbol(
            class_id,
            node,
            self.scope,
            3,
            _class_tags(node, self.shapes, is_test=self.is_test),
            cyclomatic(node.body),
            cognitive_complexity(node.body),
        )
        self.defined[node.name] = class_id
        for item in node.body:
            if isinstance(item, _FUNCTIONS):
                method_id = f"{class_id}::{item.name}"
                method_id = self._add_symbol(
                    method_id,
                    item,
                    class_id,
                    4,
                    _function_tags(item, self.shapes, is_test=self.is_test),
                    cyclomatic(item.body),
                    cognitive_complexity(item.body),
                )
                self.defined[f"{node.name}.{item.name}"] = method_id
        self.scopes.append(class_id)
        self.class_scopes.append(class_id)
        self.generic_visit(node)
        self.class_scopes.pop()
        self.scopes.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        existing = self.node_ids.get(id(node))
        if existing is None:
            symbol_id = f"{self.scope}::{node.name}"
            symbol_id = self._add_symbol(
                symbol_id,
                node,
                self.scope,
                4,
                _function_tags(node, self.shapes, is_test=self.is_test),
                cyclomatic(node.body),
                cognitive_complexity(node.body),
            )
            self.defined.setdefault(node.name, symbol_id)
        else:
            symbol_id = existing
        self.scopes.append(symbol_id)
        self.generic_visit(node)
        self.scopes.pop()

    def visit_If(self, node: ast.If) -> None:
        guarded = _is_type_checking_guard(node.test)
        self.visit(node.test)
        if guarded:
            self._type_checking += 1
            for statement in node.body:
                self.visit(statement)
            self._type_checking -= 1
        else:
            for statement in node.body:
                self.visit(statement)
        for statement in node.orelse:
            self.visit(statement)

    def visit_Import(self, node: ast.Import) -> None:
        if self._type_checking:
            return
        for alias in node.names:
            self.aliases[alias.asname or alias.name.split(".")[0]] = alias.name
            self._import_edge(alias.name, node.lineno)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if self._type_checking:
            return
        module = resolve_from(node.module, node.level, self.package_parts)
        for alias in node.names:
            local = alias.asname or alias.name
            self.aliases[local] = module
            if alias.name != "*":
                self.imported_symbols[local] = (module, alias.name)
        self._import_edge(module, node.lineno, tuple(alias.name for alias in node.names))

    def _import_edge(self, dotted: str, line: int, names: tuple[str, ...] = ()) -> None:
        """Record one import edge per (module, line), merging names from every statement.

        ``weight`` stays at the default of one: consolidating aliases changes how many
        edges exist, never what a single edge's weight means.
        """
        target = self.known_modules.get(dotted)
        if target is None or target == self.module_id:
            return
        key = (target, line)
        index = self._import_edges.get(key)
        if index is None:
            self._import_edges[key] = len(self.edges)
            self.edges.append(
                Edge(
                    source=self.module_id,
                    target=target,
                    kind=EdgeKind.IMPORT,
                    tracks=frozenset({Track.CONTROL}),
                    line=line,
                    names=names,
                )
            )
            return
        existing = self.edges[index]
        self.edges[index] = replace(existing, names=existing.names + names)

    def visit_Call(self, node: ast.Call) -> None:
        dynamic = _dynamic_import_target(self, node)
        if dynamic is not None:
            self._import_edge(dynamic, node.lineno)
        self.pending_calls.append(
            _PendingCall(scope=self.scope, class_id=self.class_id, target=_call_target(node.func), line=node.lineno)
        )
        self.generic_visit(node)

    def lookup_name(self, scope: str, name: str) -> str | None:
        """Resolve a bare name from the nearest enclosing scope outwards."""
        current: str | None = scope
        while current is not None:
            table = self.scope_symbols.get(current)
            if table is not None and name in table:
                return table[name]
            current = self.parents.get(current)
        return None

    def resolve_pending_calls(self) -> None:
        """Second pass: resolve recorded calls now that every definition is known."""
        for pending in self.pending_calls:
            dotted = _resolve_call(self, pending.target, scope=pending.scope, class_id=pending.class_id)
            if dotted is None:
                continue
            kind, tracks, tags = classify_call(dotted)
            if tags:
                _attach_tags(self, pending.scope, tags)
                target = self.known_modules.get(dotted, EXTERNAL_ID)
            elif dotted in self.symbol_ids:
                target, kind, tracks = dotted, EdgeKind.CALL, frozenset({Track.CONTROL})
            elif dotted in self.known_symbols:
                target, kind, tracks = self.known_symbols[dotted], EdgeKind.CALL, frozenset({Track.CONTROL})
            elif dotted in self.known_symbol_ids:
                target, kind, tracks = dotted, EdgeKind.CALL, frozenset({Track.CONTROL})
            else:
                module = _longest_known_prefix(self.known_modules, dotted)
                if module is None or module == self.module_id:
                    continue
                target, kind, tracks = module, EdgeKind.CALL, frozenset({Track.CONTROL})
            if target != pending.scope:  # recursion is a self-loop, not an interaction
                self.edges.append(
                    Edge(
                        source=pending.scope,
                        target=target,
                        kind=kind,
                        tracks=tracks,
                        line=pending.line,
                    )
                )

    def resolve_instance_method(self, class_id: str, path: list[str]) -> str | None:
        """Resolve ``self.<path>`` / ``cls.<path>`` against the class hierarchy."""
        found = self._method_in_hierarchy(class_id, path)
        return found if found is not None else self.resolve_super_method(class_id, path)

    def resolve_super_method(self, class_id: str | None, path: list[str]) -> str | None:
        """Resolve ``super().<path>`` against the nearest base classes."""
        if class_id is None:
            return None
        for reference in self.class_bases.get(class_id, ()):
            if reference.target is not None and reference.target in self.symbol_ids:
                found = self._method_in_hierarchy(reference.target, path)
                if found is not None:
                    return found
            if reference.dotted:
                found = self.known_symbols.get(".".join([reference.dotted, *path]))
                if found is not None:
                    return found
        return None

    def _method_in_hierarchy(self, class_id: str, path: list[str]) -> str | None:
        """Breadth-first lookup of a method name through local base classes."""
        queue = [class_id]
        seen: set[str] = set()
        while queue:
            current = queue.pop(0)
            if current in seen:
                continue
            seen.add(current)
            candidate = "::".join([current, *path])
            if candidate in self.symbol_ids:
                return candidate
            for reference in self.class_bases.get(current, ()):
                if reference.target is not None and reference.target in self.symbol_ids:
                    queue.append(reference.target)
                elif reference.dotted:
                    found = self.known_symbols.get(".".join([reference.dotted, *path]))
                    if found is not None:
                        return found
        return None

    def index_bases(self, tree: ast.AST) -> None:
        """Resolve each class's bases, emit inheritance edges and keep them for super()."""
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            class_id = self.node_ids.get(id(node))
            if class_id is None:
                continue
            references: list[_BaseReference] = []
            for base in node.bases:
                raw = dotted_name(base) or ""
                target = self.defined.get(raw)
                dotted = raw
                if target is None:
                    imported = self.imported_symbols.get(raw)
                    if imported is not None:
                        module, name = imported
                        dotted = f"{module}.{name}"
                        target = _longest_known_prefix(self.known_modules, module)
                    else:
                        alias = self.aliases.get(raw)
                        if alias is not None:
                            dotted = f"{alias}.{raw}"
                            target = _longest_known_prefix(self.known_modules, alias)
                if target is None:
                    target = _longest_known_prefix(self.known_modules, dotted)
                references.append(_BaseReference(target=target, dotted=dotted))
                if (
                    target is not None
                    and target != class_id
                    and (target in self.symbol_ids or target in self.known_modules.values())
                ):
                    self.edges.append(
                        Edge(
                            source=class_id,
                            target=target,
                            kind=EdgeKind.INHERIT,
                            tracks=frozenset({Track.CONTROL}),
                            line=node.lineno,
                        )
                    )
            self.class_bases[class_id] = tuple(references)


def _longest_known_prefix(known_modules: Mapping[str, str], dotted: str) -> str | None:
    """Return the mapped module for the longest dotted prefix of ``dotted``.

    The empty prefix is included: a package ``__init__.py`` is indexed as module
    ``""`` and every dotted name starts with it, so it is the fallback target.
    """
    for end in range(len(dotted), -1, -1):
        module = dotted[:end]
        if module in known_modules:
            return known_modules[module]
    return None


def _dynamic_import_target(collector: _Collector, call: ast.Call) -> str | None:
    """The module named by ``importlib.import_module(...)`` or ``__import__(...)``."""
    func = call.func
    recognized = False
    if isinstance(func, ast.Name):
        if func.id == "__import__":
            recognized = True
        else:
            recognized = collector.imported_symbols.get(func.id) == ("importlib", "import_module")
    elif isinstance(func, ast.Attribute) and func.attr == "import_module" and isinstance(func.value, ast.Name):
        base = func.value.id
        recognized = base == "importlib" or collector.aliases.get(base) == "importlib"
    if not recognized or not call.args:
        return None
    target = _literal_string(call.args[0])
    if target is None:
        return None
    if not target.startswith("."):
        return target
    level = len(target) - len(target.lstrip("."))
    module = target.lstrip(".") or None
    package = _literal_string(call.args[1]) if len(call.args) > 1 else None
    if package is None:
        package = next(
            (_literal_string(keyword.value) for keyword in call.keywords if keyword.arg == "package"),
            None,
        )
    package_parts = tuple(package.split(".")) if package else collector.package_parts
    return resolve_from(module, level, package_parts)


def _attach_tags(collector: _Collector, scope_id: str, tags: frozenset[str]) -> None:
    """Merge derived tags into the node for ``scope_id`` by position, never rescanning."""
    position = collector.node_positions.get(scope_id)
    if position is None:
        return
    node = collector.nodes[position]
    collector.nodes[position] = replace(node, tags=node.tags | tags)


def _resolve_call(
    collector: _Collector,
    target: _CallTarget,
    *,
    scope: str,
    class_id: str | None,
) -> str | None:
    """Resolve a call target's recorded shape against definitions, imports and the class hierarchy."""
    if target.kind == "name":
        local = collector.lookup_name(scope, target.root)
        if local is not None:
            return local
        imported = collector.imported_symbols.get(target.root)
        if imported is not None:
            module, name = imported
            return f"{module}.{name}"
        return collector.aliases.get(target.root)
    if target.kind == "attr":
        path = list(target.path)
        base = target.root
        if base in {"self", "cls"} and class_id is not None:
            return collector.resolve_instance_method(class_id, path)
        imported = collector.imported_symbols.get(base)
        if imported is not None:
            module, name = imported
            return ".".join([module, name, *path])
        if base in collector.aliases:
            return ".".join([collector.aliases[base], *path])
        local = collector.lookup_name(scope, base)
        if local is not None:
            candidate = "::".join([local, *path])
            if candidate in collector.symbol_ids:
                return candidate
    if target.kind == "super":
        return collector.resolve_super_method(class_id, list(target.path))
    return None


def collect_source(
    source: str,
    *,
    module_id: str,
    package_parts: tuple[str, ...] = (),
    known_modules: Mapping[str, str] | None = None,
    shape_index: ShapeIndex | None = None,
    tree: ast.AST | None = None,
) -> CollectedModule:
    """Visit one module once, keeping its definitions, imports and pending calls.

    Call resolution needs the repository-wide symbol index, which only exists after
    every module is collected; :func:`resolve_source` finishes the parse. Use this
    pair when many modules are parsed together so each source is parsed once.
    """
    parsed = tree if tree is not None else ast.parse(source)
    shapes = shape_index_from_tree(parsed).merged(shape_index)
    collector = _Collector(module_id, package_parts, dict(known_modules or {}), shapes)
    collector.visit(parsed)
    collector.index_bases(parsed)
    return CollectedModule(module_id=module_id, nodes=tuple(collector.nodes), _collector=collector)


def resolve_source(
    collected: CollectedModule,
    known_symbols: Mapping[str, str] | None = None,
    known_symbol_ids: Collection[str] | None = None,
) -> ParseResult:
    """Resolve a collected module's pending calls against the repository symbol index.

    ``known_symbol_ids`` is the value set of ``known_symbols``; pass it to share one
    immutable set across every module of a checkout instead of rebuilding it per file.
    """
    collector = collected._collector
    collector.known_symbols = known_symbols if known_symbols is not None else {}
    collector.known_symbol_ids = (
        known_symbol_ids if known_symbol_ids is not None else frozenset(collector.known_symbols.values())
    )
    collector.resolve_pending_calls()
    return ParseResult(nodes=tuple(collector.nodes), edges=tuple(collector.edges))


def parse_source(
    source: str,
    *,
    module_id: str,
    package_parts: tuple[str, ...] = (),
    known_modules: Mapping[str, str] | None = None,
    shape_index: ShapeIndex | None = None,
    known_symbols: Mapping[str, str] | None = None,
    tree: ast.AST | None = None,
) -> ParseResult:
    """Parse one module's source text into symbol nodes and leaf edges.

    ``shape_index`` is the same-repo index from ``repo_viz.metrics.build_shape_index``;
    the shapes declared in this module are always indexed locally. Callers that walk a
    repository can pass the full index so a dataclass declared in another module is
    still recognised where it is constructed.

    ``known_symbols`` maps fully dotted Python names (``pkg.core.Engine.start``) to
    symbol node ids (``pkg/core.py::Engine::start``), so a call on an imported name
    lands on the defining symbol rather than the module file.

    ``tree`` is an already parsed module: a caller that keeps the AST can run the
    local shape index and a second resolution pass without parsing the text again.
    """
    collected = collect_source(
        source,
        module_id=module_id,
        package_parts=package_parts,
        known_modules=known_modules,
        shape_index=shape_index,
        tree=tree,
    )
    return resolve_source(collected, known_symbols)
