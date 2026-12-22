"""Standard-library AST parser: imports, calls, inheritance, receptors and sinks.

## Specification Map

- ``parse_source`` — pure entry point; takes source text, never touches the filesystem.
  It indexes the shapes declared in that text and accepts an optional repo-wide index.
- ``ParseResult`` — symbol nodes plus leaf edges for one module.
- ``resolve_from`` — Python relative-import resolution against the containing package.
- ``_Collector._import_edge`` — one import edge per (module, line); a ``from x import
  a, b, c`` statement carries all aliases in ``Edge.names`` instead of repeating an
  identical edge, while weight stays one per edge.
- ``is_likely_class_instantiation`` — the shared construction probe; a declared data
  shape, exception or port is never a collaborator.
- ``function_instantiation_tags`` / ``_class_tags`` / ``_function_tags`` — structural
  tags, including the ``role:`` tag from ``repo_viz.roles`` (a role describes
  participation; it never suppresses a finding). A construction finding needs a
  non-shape callee and no collaborator-typed parameter of its own; ``tight_coupling``
  also stands alone for a stored I/O attribute.
- ``_stored_io_attributes`` — ``self.x`` assignments that hold a constructed
  collaborator or a path used with I/O, the evidence a data class never has.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace

from repo_viz.classify import classify_call, is_ingress_decorator
from repo_viz.metrics import (
    ShapeIndex,
    ShapeKind,
    build_shape_index,
    cognitive_complexity,
    cyclomatic,
    is_untyped,
    loc,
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


def has_global_state_access(node: ast.AST) -> bool:
    """Return True if AST node uses global or nonlocal statements."""
    return any(isinstance(child, (ast.Global, ast.Nonlocal)) for child in ast.walk(node))


def has_singleton_access(node: ast.AST) -> bool:
    """Return True if AST node calls singleton accessors or global service locators."""
    for child in ast.walk(node):
        if (
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Attribute)
            and child.func.attr in ("get_instance", "instance", "get_default", "default_instance")
        ):
            return True
    return False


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


def _attribute_has_io_use(node: ast.ClassDef, attribute: str) -> bool:
    """True when ``self.<attribute>`` feeds an I/O-flavoured call or method."""
    for child in ast.walk(node):
        if not isinstance(child, ast.Call):
            continue
        tokens = _call_tokens(child)
        if (
            isinstance(child.func, ast.Attribute)
            and _attribute_root(child.func.value) == attribute
            and (child.func.attr in _IO_METHOD_NAMES or tokens & _IO_CALL_TOKENS)
        ):
            return True
        for argument in [*child.args, *(keyword.value for keyword in child.keywords)]:
            if _attribute_root(argument) == attribute and tokens & _IO_CALL_TOKENS:
                return True
    return False


def _stored_io_attributes(node: ast.ClassDef, shapes: ShapeIndex) -> frozenset[str]:
    """Attributes that store a constructed collaborator or a path used for I/O.

    This is the collaborator evidence a pure data class never has: a record keeps
    values, while a service keeps a handle it later reads, writes or connects with.
    """
    found: set[str] = set()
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
            if constructs or (_is_pathish(resolved, attribute) and _attribute_has_io_use(node, attribute)):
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
        uses_global = uses_global or has_global_state_access(item)
        uses_singleton = uses_singleton or has_singleton_access(item)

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
    if has_global_state_access(node):
        tags.update({"global_state", "tight_coupling"})
    if has_singleton_access(node):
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


class _Collector(ast.NodeVisitor):
    def __init__(
        self,
        module_id: str,
        package_parts: tuple[str, ...],
        known_modules: Mapping[str, str],
        shapes: ShapeIndex,
    ) -> None:
        self.module_id = module_id
        self.package_parts = package_parts
        self.known_modules = known_modules
        self.shapes = shapes
        self.is_test = _is_test_module(module_id)
        self.nodes: list[Node] = []
        self.edges: list[Edge] = []
        self.aliases: dict[str, str] = {}
        self.defined: dict[str, str] = {}
        self.symbol_ids: set[str] = set()
        self.node_ids: dict[int, str] = {}
        self.scopes: list[str] = []
        self._import_edges: dict[tuple[str, int], int] = {}

    @property
    def scope(self) -> str:
        return self.scopes[-1] if self.scopes else self.module_id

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
        self.generic_visit(node)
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

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.aliases[alias.asname or alias.name.split(".")[0]] = alias.name
            self._import_edge(alias.name, node.lineno)
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        module = resolve_from(node.module, node.level, self.package_parts)
        for alias in node.names:
            self.aliases[alias.asname or alias.name] = module
        self._import_edge(module, node.lineno, tuple(alias.name for alias in node.names))
        self.generic_visit(node)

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
        dotted = _resolve_call(self, node.func)
        if dotted is not None:
            kind, tracks, tags = classify_call(dotted)
            if tags:
                _attach_tags(self, tags)
                target = self.known_modules.get(dotted, EXTERNAL_ID)
            elif dotted in self.symbol_ids:
                target, kind, tracks = dotted, EdgeKind.CALL, frozenset({Track.CONTROL})
            else:
                module = _longest_known_prefix(self.known_modules, dotted)
                if module is None or module == self.module_id:
                    return
                target, kind, tracks = module, EdgeKind.CALL, frozenset({Track.CONTROL})
            if target != self.scope:  # recursion is a self-loop, not an interaction
                self.edges.append(
                    Edge(
                        source=self.scope,
                        target=target,
                        kind=kind,
                        tracks=tracks,
                        line=node.lineno,
                    )
                )
        self.generic_visit(node)


def _longest_known_prefix(known_modules: Mapping[str, str], dotted: str) -> str | None:
    """Return the mapped module for the longest dotted prefix of ``dotted``."""
    candidates = [module for module in known_modules if dotted.startswith(module)]
    if not candidates:
        return None
    return known_modules[max(candidates, key=len)]


def _attach_tags(collector: _Collector, tags: frozenset[str]) -> None:
    """Merge derived tags into the node for the collector's current scope."""
    scope_id = collector.scope
    collector.nodes = [
        Node(
            id=node.id,
            label=node.label,
            kind=node.kind,
            parent=node.parent,
            lod_rank=node.lod_rank,
            path=node.path,
            tags=node.tags | tags,
            metrics=node.metrics,
            status=node.status,
        )
        if node.id == scope_id
        else node
        for node in collector.nodes
    ]


def _resolve_call(collector: _Collector, func: ast.expr) -> str | None:
    """Resolve a call target against imports and symbols known to the collector."""
    if isinstance(func, ast.Name):
        if func.id in collector.defined:
            return collector.defined[func.id]
        return collector.aliases.get(func.id)
    if isinstance(func, ast.Attribute):
        parts: list[str] = []
        current: ast.expr = func
        while isinstance(current, ast.Attribute):
            parts.append(current.attr)
            current = current.value
        if isinstance(current, ast.Name):
            base = current.id
            if base in collector.aliases:
                return ".".join([collector.aliases[base], *reversed(parts)])
            if base in collector.defined:
                candidate = f"{collector.defined[base]}::{'.'.join(reversed(parts))}"
                return candidate if candidate in collector.symbol_ids else None
    return None


def parse_source(
    source: str,
    *,
    module_id: str,
    package_parts: tuple[str, ...] = (),
    known_modules: Mapping[str, str] | None = None,
    shape_index: ShapeIndex | None = None,
) -> ParseResult:
    """Parse one module's source text into symbol nodes and leaf edges.

    ``shape_index`` is the same-repo index from ``repo_viz.metrics.build_shape_index``;
    the shapes declared in this module are always indexed locally. Callers that walk a
    repository can pass the full index so a dataclass declared in another module is
    still recognised where it is constructed.
    """
    shapes = build_shape_index({module_id: source}).merged(shape_index)
    tree = ast.parse(source)
    collector = _Collector(module_id, package_parts, dict(known_modules or {}), shapes)
    collector.visit(tree)
    # Inheritance edges: resolved after all classes are known.
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        class_id = collector.node_ids.get(id(node))
        if class_id is None:
            continue
        for base in node.bases:
            dotted = dotted_name(base) or ""
            target = collector.defined.get(dotted)
            if target is None:
                alias = collector.aliases.get(dotted)
                target = _longest_known_prefix(collector.known_modules, alias) if alias is not None else None
            if target is None:
                target = _longest_known_prefix(collector.known_modules, dotted)
            if (
                target is not None
                and target != class_id
                and (target in collector.symbol_ids or target in collector.known_modules.values())
            ):
                collector.edges.append(
                    Edge(
                        source=class_id,
                        target=target,
                        kind=EdgeKind.INHERIT,
                        tracks=frozenset({Track.CONTROL}),
                        line=node.lineno,
                    )
                )
    return ParseResult(nodes=tuple(collector.nodes), edges=tuple(collector.edges))
