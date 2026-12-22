"""Standard-library AST parser: imports, calls, inheritance, receptors and sinks.

## Specification Map

- ``parse_source`` — pure entry point; takes source text, never touches the filesystem.
- ``ParseResult`` — symbol nodes plus leaf edges for one module.
- ``resolve_from`` — Python relative-import resolution against the containing package.
- ``_Collector._import_edge`` — one import edge per (module, line); a ``from x import
  a, b, c`` statement carries all aliases in ``Edge.names`` instead of repeating an
  identical edge, while weight stays one per edge.
- ``_function_tags`` / ``_class_tags`` — structural tags, including the ``role:`` tag
  from ``repo_viz.roles`` (a role describes participation; it never suppresses a finding).
"""

from __future__ import annotations

import ast
from collections.abc import Mapping
from dataclasses import dataclass, replace

from repo_viz.classify import classify_call, is_ingress_decorator
from repo_viz.metrics import cognitive_complexity, cyclomatic, is_untyped, loc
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
    }
)


def is_likely_class_instantiation(expr: ast.expr) -> bool:
    """Return True if an AST call target represents a class instantiation candidate for DI."""
    name: str | None = None
    if isinstance(expr, ast.Name):
        name = expr.id
    elif isinstance(expr, ast.Attribute):
        name = expr.attr
    if name is not None:
        if name in _EXCLUDED_INSTANTIATIONS:
            return False
        if name.endswith(
            ("Error", "Kind", "State", "Config", "Result", "Metrics", "Node", "Edge", "Track", "Port", "Arc", "Visitor")
        ):
            return False
        # PascalCase / CamelCase: starts with uppercase, has lowercase, no underscore
        if len(name) > 1 and name[0].isupper() and not name.isupper() and "_" not in name:
            return True
    return False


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


def _function_has_injected_parameter(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return True when a caller-facing annotation supplies a concrete dependency."""
    args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
    if node.args.vararg:
        args.append(node.args.vararg)
    if node.args.kwarg:
        args.append(node.args.kwarg)
    return any(arg.annotation is not None and is_likely_class_instantiation(arg.annotation) for arg in args)


def function_instantiation_tags(node: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[str]:
    """Tag a function that directly constructs a dependency without injection."""
    instantiations = sum(
        1 for child in ast.walk(node) if isinstance(child, ast.Call) and is_likely_class_instantiation(child.func)
    )
    if instantiations and not _function_has_injected_parameter(node):
        return frozenset({"uninjected_dependency", "tight_coupling"})
    return frozenset()


def _injectable_params(node: ast.ClassDef) -> list[str]:
    """Return the constructor parameters that could be supplied by a caller."""
    init_method = next(
        (item for item in node.body if isinstance(item, _FUNCTIONS) and item.name == "__init__"),
        None,
    )
    if init_method is None:
        return []

    params = [arg.arg for arg in init_method.args.args if arg.arg != "self"] + [
        arg.arg for arg in init_method.args.kwonlyargs
    ]
    if init_method.args.vararg:
        params.append(init_method.args.vararg.arg)
    if init_method.args.kwarg:
        params.append(init_method.args.kwarg.arg)
    return params


def _class_tags(node: ast.ClassDef) -> frozenset[str]:
    """Derive structural-probe tags for one class without visitor state."""
    method_count = sum(isinstance(item, _FUNCTIONS) for item in node.body)
    has_injectable_init = bool(_injectable_params(node))
    concrete_instantiations = 0
    uses_global = False
    uses_singleton = False

    for item in node.body:
        if not isinstance(item, _FUNCTIONS):
            continue
        concrete_instantiations += sum(
            1 for child in ast.walk(item) if isinstance(child, ast.Call) and is_likely_class_instantiation(child.func)
        )
        uses_global = uses_global or has_global_state_access(item)
        uses_singleton = uses_singleton or has_singleton_access(item)

    tags: set[str] = set()
    if method_count > _GOD_CLASS_METHODS:
        tags.add("god_class")
    if uses_global:
        tags.update({"global_state", "tight_coupling"})
    if uses_singleton:
        tags.add("tight_coupling")
    if concrete_instantiations > 0 and not has_injectable_init:
        tags.update({"uninjected_dependency", "tight_coupling"})
    if (
        (method_count >= 10 or loc(node) >= 100)
        and not has_injectable_init
        and (concrete_instantiations > 0 or uses_global)
    ):
        tags.update({"god_component", "uninjected_dependency"})
    tags.add(role_tag(class_role(node)))
    return frozenset(tags)


def _function_tags(node: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[str]:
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
    tags.update(function_instantiation_tags(node))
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
    ) -> None:
        self.module_id = module_id
        self.package_parts = package_parts
        self.known_modules = known_modules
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
            _class_tags(node),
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
                    _function_tags(item),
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
                _function_tags(node),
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
) -> ParseResult:
    """Parse one module's source text into symbol nodes and leaf edges."""
    tree = ast.parse(source)
    collector = _Collector(module_id, package_parts, dict(known_modules or {}))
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
