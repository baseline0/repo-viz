"""Pure static metrics used by the snapshot builder.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| cyclomatic computes branch count over AST statement list; match cases and try/try* handlers are branches | metrics.py:cyclomatic | test_five_case_match_is_a_five_way_dispatch |
| cognitive_complexity computes nesting-aware score over AST node/statement list; match cases, guards, try* blocks follow if and try | metrics.py:cognitive_complexity | test_flat_match_is_cheaper_than_nested_ifs_cognitively, test_match_guards_add_one_condition_each, test_except_star_handlers_score_like_except_handlers |
| loc computes physical lines occupied by AST node | metrics.py:loc | docstring invariant (no automated test) |
| fan_counts computes in/out degree per node from leaf edge set | metrics.py:fan_counts | docstring invariant (no automated test) |
| ShapeKind/ShapeIndex is same-repo shape vocabulary: data record/port/exception class is not a collaborator | metrics.py:ShapeKind, ShapeIndex | docstring invariant (no automated test) |
| classify_class_shape/build_shape_index/shape_index_from_tree/shape_index_from_source extract declaration evidence (dataclass, Pydantic, Enum, TypedDict, NamedTuple, Protocol, exception bases) plus stdlib suffixes; tree variant avoids re-parsing | metrics.py:classify_class_shape, build_shape_index, shape_index_from_tree, shape_index_from_source | test_declared_shapes_are_indexed_by_kind, test_build_shape_index_tolerates_unparseable_sources, test_classify_reads_base_suffix_not_just_the_name |
"""

from __future__ import annotations

import ast
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from itertools import chain

from repo_viz.model import Edge, Node

_BRANCH_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.IfExp, ast.Assert)
_BOOL_BRANCHES = (ast.And, ast.Or)


def cyclomatic(statements: Iterable[ast.stmt]) -> int:
    """Count decision points in a function body, starting from one linear path.

    A ``match`` contributes one branch per case, so a 5-case match is a 5-way
    dispatch. ``try`` and ``try*`` contribute one branch per handler, so
    ``except`` and ``except*`` score alike; the handler nodes are not counted
    separately.
    """
    score = 1
    for statement in statements:
        for node in ast.walk(statement):
            if isinstance(node, ast.Match):
                score += len(node.cases)
            elif isinstance(node, (ast.Try, ast.TryStar)):
                score += len(node.handlers)
            elif isinstance(node, _BRANCH_NODES):
                score += 1
            elif isinstance(node, ast.BoolOp) and isinstance(node.op, _BOOL_BRANCHES):
                score += len(node.values) - 1
            elif isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
                score += len(node.generators)
    return score


class _CognitiveVisitor(ast.NodeVisitor):
    """Nesting-aware complexity: each decision adds one plus its nesting depth."""

    def __init__(self) -> None:
        self.score = 0
        self.nesting = 0

    def _block(self, statements: Iterable[ast.stmt]) -> None:
        self.nesting += 1
        for statement in statements:
            self.visit(statement)
        self.nesting -= 1

    def _decision(self, node: ast.AST, *blocks: Iterable[ast.stmt]) -> None:
        self.score += 1 + self.nesting
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, ast.stmt):
                self.visit(child)
        for block in blocks:
            self._block(block)

    def visit_If(self, node: ast.If) -> None:
        self._decision(node, node.body, node.orelse)

    def visit_For(self, node: ast.For) -> None:
        self._decision(node, node.body, node.orelse)

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self._decision(node, node.body, node.orelse)

    def visit_While(self, node: ast.While) -> None:
        self._decision(node, node.body, node.orelse)

    def visit_Try(self, node: ast.Try) -> None:
        self._try_like(node)

    def visit_TryStar(self, node: ast.TryStar) -> None:
        self._try_like(node)

    def _try_like(self, node: ast.Try | ast.TryStar) -> None:
        self._decision(
            node,
            chain(node.body, *(handler.body for handler in node.handlers), node.orelse, node.finalbody),
        )

    def visit_Match(self, node: ast.Match) -> None:
        """Each case is a branch; a case body nests one level under its case."""
        self.visit(node.subject)
        self.nesting += 1
        for case in node.cases:
            self.score += 1 + self.nesting
            if case.guard is not None:
                self.score += 1
                self.visit(case.guard)
            self.nesting += 1
            for statement in case.body:
                self.visit(statement)
            self.nesting -= 1
        self.nesting -= 1

    def visit_IfExp(self, node: ast.IfExp) -> None:
        self._decision(node)

    def visit_BoolOp(self, node: ast.BoolOp) -> None:
        self.score += len(node.values) - 1
        self.generic_visit(node)


def cognitive_complexity(node: ast.AST | Iterable[ast.stmt]) -> int:
    """Return nesting-aware cognitive complexity for an AST node or statement list."""
    visitor = _CognitiveVisitor()
    if isinstance(node, ast.AST):
        visitor.visit(node)
    else:
        for statement in node:
            visitor.visit(statement)
    return visitor.score


def loc(node: ast.AST) -> int:
    """Return the physical line span of an AST node."""
    start = getattr(node, "lineno", 0)
    end = getattr(node, "end_lineno", start)
    return max(0, end - start + 1)


def fan_counts(edges: Iterable[Edge]) -> dict[str, tuple[int, int]]:
    """Return ``node_id -> (fan_in, fan_out)`` over the given edges."""
    incoming: Counter[str] = Counter()
    outgoing: Counter[str] = Counter()
    for edge in edges:
        outgoing[edge.source] += edge.weight
        incoming[edge.target] += edge.weight
    return {node_id: (incoming[node_id], outgoing[node_id]) for node_id in incoming.keys() | outgoing.keys()}


def is_untyped(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return True when the function has any unannotated argument or no return annotation."""
    args = [*function.args.posonlyargs, *function.args.args, *function.args.kwonlyargs]
    if function.args.vararg is not None:
        args.append(function.args.vararg)
    if function.args.kwarg is not None:
        args.append(function.args.kwarg)
    # `self` and `cls` are conventionally unannotated; skip them.
    args = [a for a in args if a.arg not in {"self", "cls"}]
    return any(argument.annotation is None for argument in args) or function.returns is None


class ShapeKind(StrEnum):
    """What a class name denotes for construction evidence.

    ``DATA`` is a record-shaped model, ``EXCEPTION`` an error type and ``PORT`` an
    interface (Protocol/ABC). None of the three is a collaborator to instantiate.
    """

    NONE = "none"
    DATA = "data"
    EXCEPTION = "exception"
    PORT = "port"


SHAPE_PRECEDENCE: dict[ShapeKind, int] = {
    ShapeKind.NONE: 0,
    ShapeKind.DATA: 1,
    ShapeKind.EXCEPTION: 2,
    ShapeKind.PORT: 3,
}

_DATA_DECORATORS = frozenset(
    {
        "dataclass",
        "define",
        "frozen",
        "mutable",
        "attrs.define",
        "attrs.frozen",
        "attr.s",
        "pydantic.dataclasses.dataclass",
    }
)
_DATA_BASES = (
    "BaseModel",
    "BaseSettings",
    "RootModel",
    "TypedDict",
    "NamedTuple",
    "Enum",
    "IntEnum",
    "StrEnum",
    "Flag",
    "IntFlag",
    "Struct",
)
_PORT_BASES = frozenset({"Protocol", "ABC", "ABCMeta"})
_EXCEPTION_BASES = frozenset({"Exception", "BaseException", "Warning"})
_EXCEPTION_SUFFIXES = ("Error", "Exception", "Warning")
_MODEL_SUFFIXES = (
    "Arc",
    "Args",
    "Attempt",
    "Batch",
    "Budget",
    "Checkpoint",
    "Chunk",
    "Claim",
    "Config",
    "Configuration",
    "DTO",
    "Data",
    "Decision",
    "Descriptor",
    "Details",
    "Digest",
    "Dto",
    "Edge",
    "Envelope",
    "Entry",
    "Enum",
    "Event",
    "Identity",
    "Info",
    "Intent",
    "Item",
    "Kind",
    "Kwargs",
    "Lease",
    "Manifest",
    "Message",
    "Metadata",
    "Metrics",
    "Model",
    "Node",
    "Notification",
    "Options",
    "Outcome",
    "Page",
    "Params",
    "Parameters",
    "Payload",
    "Plan",
    "Port",
    "Preferences",
    "Probe",
    "Profile",
    "Receipt",
    "Record",
    "Report",
    "Request",
    "Response",
    "Result",
    "Results",
    "Row",
    "Schema",
    "Settings",
    "Snapshot",
    "Spec",
    "State",
    "Stats",
    "Status",
    "Summary",
    "Track",
    "Type",
    "Visitor",
)
_SHAPE_FACTORIES = frozenset({"TypedDict", "NamedTuple", "namedtuple", "Enum", "IntEnum", "StrEnum", "Flag", "IntFlag"})


def _terminal_name(expr: ast.expr) -> str | None:
    """Return the last component of a Name/Attribute expression."""
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    if isinstance(expr, ast.Call):
        return _terminal_name(expr.func)
    return None


def _dotted_name(expr: ast.expr) -> str:
    """Render a Name/Attribute chain without evaluating it."""
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        prefix = _dotted_name(expr.value)
        return f"{prefix}.{expr.attr}" if prefix else expr.attr
    if isinstance(expr, ast.Call):
        return _dotted_name(expr.func)
    return ""


def _is_fields_only_class(node: ast.ClassDef) -> bool:
    """True when a class body declares fields and no behaviour beyond ``__post_init__``."""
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


def classify_class_shape(node: ast.ClassDef) -> ShapeKind:
    """Classify one class declaration as data, exception, port or none."""
    bases = {_terminal_name(base) or "" for base in node.bases}
    decorators = {_dotted_name(decorator) for decorator in node.decorator_list}
    if (
        bases & _EXCEPTION_BASES
        or any(base.endswith(_EXCEPTION_SUFFIXES) for base in bases)
        or node.name.endswith(_EXCEPTION_SUFFIXES)
    ):
        return ShapeKind.EXCEPTION
    if bases & _PORT_BASES:
        return ShapeKind.PORT
    if any(decorator in _DATA_DECORATORS or decorator.endswith(".dataclass") for decorator in decorators):
        return ShapeKind.DATA
    if any(base.endswith(_DATA_BASES) for base in bases):
        return ShapeKind.DATA
    if _is_fields_only_class(node):
        return ShapeKind.DATA
    return ShapeKind.NONE


def _suffix_shape(name: str) -> ShapeKind:
    """Fallback for names with no declaration in the scanned sources."""
    if name.endswith(_EXCEPTION_SUFFIXES):
        return ShapeKind.EXCEPTION
    if name.endswith(_MODEL_SUFFIXES):
        return ShapeKind.DATA
    return ShapeKind.NONE


@dataclass(frozen=True, slots=True)
class ShapeIndex:
    """Declared class shapes plus a suffix fallback for names declared elsewhere."""

    declared: Mapping[str, ShapeKind] = field(default_factory=dict)

    def kind(self, name: str) -> ShapeKind:
        """Shape kind for ``name``: the declaration wins, suffixes fill the gap."""
        declared = self.declared.get(name)
        return declared if declared is not None else _suffix_shape(name)

    def is_shape(self, name: str) -> bool:
        """True when ``name`` denotes data, an exception or a port."""
        return self.kind(name) is not ShapeKind.NONE

    def merged(self, other: ShapeIndex | None) -> ShapeIndex:
        """Combine two indexes; the stronger classification wins for a shared name."""
        if other is None:
            return self
        declared = dict(self.declared)
        for name, kind in other.declared.items():
            if SHAPE_PRECEDENCE[kind] > SHAPE_PRECEDENCE[declared.get(name, ShapeKind.NONE)]:
                declared[name] = kind
        return ShapeIndex(declared)


EMPTY_SHAPE_INDEX = ShapeIndex()


def _remember(declared: dict[str, ShapeKind], name: str, kind: ShapeKind) -> None:
    """Record a declaration; a behavioural class overrides only its own suffix guess."""
    current = declared.get(name)
    if kind is ShapeKind.NONE:
        if current is None and _suffix_shape(name) is not ShapeKind.NONE:
            declared[name] = kind
    elif current is None or SHAPE_PRECEDENCE[kind] > SHAPE_PRECEDENCE[current]:
        declared[name] = kind


def _index_tree(declared: dict[str, ShapeKind], tree: ast.AST) -> None:
    """Record every shape declaration in one parsed tree."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            _remember(declared, node.name, classify_class_shape(node))
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and isinstance(node.value, ast.Call):
            factory = _terminal_name(node.value.func)
            if factory not in _SHAPE_FACTORIES:
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    _remember(declared, target.id, ShapeKind.DATA)


def shape_index_from_tree(tree: ast.AST) -> ShapeIndex:
    """Index the shapes declared in one already parsed tree."""
    declared: dict[str, ShapeKind] = {}
    _index_tree(declared, tree)
    return ShapeIndex(declared)


def build_shape_index(sources: Mapping[str, str] | Iterable[str]) -> ShapeIndex:
    """Index every class declaration that is a data shape, exception or port.

    ``sources`` is either a mapping of module id to source text or an iterable of
    source texts. Unparseable sources contribute nothing; the index never raises.
    """
    texts = sources.values() if isinstance(sources, Mapping) else sources
    declared: dict[str, ShapeKind] = {}
    for source in texts:
        try:
            tree = ast.parse(source)
        except (SyntaxError, ValueError):
            continue
        _index_tree(declared, tree)
    return ShapeIndex(declared)


def shape_index_from_source(source: str) -> ShapeIndex:
    """Index the shapes declared in one module's source text."""
    return build_shape_index([source])


def with_fan(nodes: tuple[Node, ...], edges: Iterable[Edge]) -> tuple[Node, ...]:
    """Return nodes with fan-in and fan-out copied from their metrics."""
    counts = fan_counts(edges)
    result: list[Node] = []
    for node in nodes:
        fan_in, fan_out = counts.get(node.id, (0, 0))
        metrics = node.metrics
        result.append(
            Node(
                id=node.id,
                label=node.label,
                kind=node.kind,
                parent=node.parent,
                lod_rank=node.lod_rank,
                path=node.path,
                tags=node.tags,
                metrics=type(metrics)(
                    complexity=metrics.complexity,
                    cognitive_complexity=metrics.cognitive_complexity,
                    loc=metrics.loc,
                    fan_in=fan_in,
                    fan_out=fan_out,
                    churn_30d=metrics.churn_30d,
                    coverage=metrics.coverage,
                ),
                status=node.status,
            )
        )
    return tuple(result)
