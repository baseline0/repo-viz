"""Built-in evaluators. Each is a pure function of a node and its context.

Threshold rule: a value at or above a threshold takes that state. For codes where
higher is better, a value at or below the low/high break-even takes the worse state.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| security/boundary are qualitative tag-based evaluators | indicators/builtin.py:security, boundary | test_security_uses_explicit_tags |
| complexity/churn are quantitative threshold evaluators | indicators/builtin.py:complexity, churn | test_complexity_thresholds, test_churn_respects_change_set |
| coupling is fan-in plus fan-out; public_symbols/private_symbols producer distinguishes ordinary import from reach into internals (private imports set partial floor) | indicators/builtin.py:coupling | test_coupling_distinguishes_public_from_private_imports |
| hygiene/sentinel are typing and structural-smell evaluators; sentinel treats DI tags as symbol-owned; file/membrane never inherits; repo shape index exempts data/exception/port classes | indicators/builtin.py:hygiene, sentinel | test_hygiene_and_sentinel_distinguish_absence_from_pass, test_sentinel_does_not_charge_inherited_di_tags_to_a_file, test_sentinel_exempts_repo_shape_classes |
| coverage is optional evaluator; returns na unless coverage data supplied | indicators/builtin.py:coverage | test_coverage_is_na_without_data |
| _node_path/_churn_for/_produced resolve symbol to enclosing file for producers reporting file-wide aggregates; memoized on context, never rescanned | indicators/builtin.py:_node_path, _churn_for, _produced | docstring invariant (no automated test) |
| arch_drift evaluates cross-boundary aggregate edges for membrane and descendants; child and aggregate-edge indexes memoized on context | indicators/builtin.py:arch_drift | docstring invariant (no automated test) |
| _produced_owned does exact-node lookup for symbol-owned producers; symbol never inherits file's aggregate (used by exception_swallow) | indicators/builtin.py:_produced_owned | test_symbol_never_inherits_the_file_aggregate |"""

from __future__ import annotations

from typing import cast

from repo_viz.indicators.producers import _is_test_file as _is_test_path
from repo_viz.indicators.spec import Evaluation, EvaluationContext, State
from repo_viz.metrics import ShapeKind
from repo_viz.model import EdgeKind, Node, NodeKind

_COMPLEXITY_PARTIAL = 10
_COMPLEXITY_VIOLATION = 15
_CHURN_PARTIAL = 5
_CHURN_VIOLATION = 20
_DRIFT_PARTIAL = 5
_DRIFT_VIOLATION = 12
_FRICTION_PARTIAL = 8
_FRICTION_VIOLATION = 20
_COCHANGE_PARTIAL = 2
_COCHANGE_VIOLATION = 5
_COVERAGE_PARTIAL = 0.5
_COVERAGE_VERIFIED = 0.8
_SATD_PARTIAL = 1
_SATD_VIOLATION = 3
_HOTSPOT_PARTIAL = 20
_HOTSPOT_VIOLATION = 50
_COUPLING_PARTIAL = 10
_COUPLING_VIOLATION = 20
_CH_LOW = 4.9
_CH_HIGH = 7.1


# Deferred under wi-repoviz-repo-viz-debt: the fan_in is deliberate reuse of one
# three-line lookup by every evaluator; a wrapper would add indirection, not reduce coupling.
def _threshold(context: EvaluationContext, name: str, default: float) -> float:
    """Thresholds are context-specific; config overrides the literature priors."""
    return context.thresholds.get(name, default)


def _nodes_by_id(context: EvaluationContext) -> dict[str, Node]:
    """Node index memoized on the context; parent lookups stop scanning the graph."""
    index = context.memo.get("nodes_by_id")
    if index is None:
        index = {node.id: node for node in context.graph.nodes}
        context.memo["nodes_by_id"] = index
    return cast(dict[str, Node], index)


def _churn_by_path(context: EvaluationContext) -> dict[str, int]:
    """Enclosing-file churn memoized on the context, first non-zero node per path."""
    index = context.memo.get("churn_by_path")
    if index is None:
        churn: dict[str, int] = {}
        for item in context.graph.nodes:
            if item.path is not None and item.metrics.churn_30d:
                churn.setdefault(str(item.path), item.metrics.churn_30d)
        context.memo["churn_by_path"] = churn
        index = churn
    return cast(dict[str, int], index)


def _node_path(node: Node, context: EvaluationContext) -> str:
    """Resolve a symbol to its enclosing file path so file-level producers apply."""
    key = ("node_path", node.id)
    cached = context.memo.get(key)
    if cached is not None:
        return cast(str, cached)
    current = node
    seen: set[str] = set()
    parents = _nodes_by_id(context)
    while current.path is None and current.parent is not None and current.parent not in seen:
        seen.add(current.parent)
        parent = parents.get(current.parent)
        if parent is None:
            break
        current = parent
    result = current.path or node.id
    context.memo[key] = result
    return result


def _produced(context: EvaluationContext, metric: str, node: Node) -> float | None:
    """Read a producer-supplied number for this file, falling back to the node id."""
    values = context.values.get(metric, {})
    found = values.get(_node_path(node, context))
    if found is None:
        found = values.get(node.id)
    return found if isinstance(found, (int, float)) else None


def _produced_text(context: EvaluationContext, metric: str, node: Node) -> str | None:
    """Read a producer-supplied evidence string for this file or node."""
    values = context.values.get(metric, {})
    found = values.get(_node_path(node, context))
    if found is None:
        found = values.get(node.id)
    return str(found) if found is not None else None


def _produced_owned(context: EvaluationContext, metric: str, node: Node) -> float | None:
    """Read a producer value owned by this node; a symbol never inherits its file aggregate."""
    values = context.values.get(metric, {})
    found = values.get(node.id)
    if found is None and node.kind is not NodeKind.SYMBOL:
        found = values.get(_node_path(node, context))
    return found if isinstance(found, (int, float)) else None


def _produced_owned_text(context: EvaluationContext, metric: str, node: Node) -> str | None:
    """Read an owned evidence string; a symbol falls back only to its own entry."""
    values = context.values.get(metric, {})
    found = values.get(node.id)
    if found is None and node.kind is not NodeKind.SYMBOL:
        found = values.get(_node_path(node, context))
    return str(found) if found is not None else None


def _churn_for(node: Node, context: EvaluationContext) -> int:
    """Churn lives on file nodes; symbol nodes inherit their enclosing file's count."""
    if node.metrics.churn_30d:
        return node.metrics.churn_30d
    path = _node_path(node, context)
    key = ("churn", path)
    cached = context.memo.get(key)
    if cached is not None:
        return cast(int, cached)
    value = _churn_by_path(context).get(path, 0)
    context.memo[key] = value
    return value


def security(node: Node, _context: EvaluationContext) -> Evaluation:
    tags = node.tags
    egress = {tag for tag in tags if tag.startswith("egress:")}
    if "secret" in tags or "egress:exec" in tags:
        return Evaluation(State.VIOLATION, ",".join(sorted(egress | {"secret"})), "secret source or exec egress")
    if egress or "ingress" in tags:
        return Evaluation(State.PARTIAL, ",".join(sorted(egress)), "external interaction present")
    return Evaluation(State.NA, None, "no ingress or egress evidence")


def boundary(node: Node, _context: EvaluationContext) -> Evaluation:
    if "cycle" in node.tags:
        return Evaluation(State.VIOLATION, "cycle", "circular boundary crossing")
    if "private_import" in node.tags:
        return Evaluation(State.PARTIAL, "private_import", "private cross-boundary import")
    if "public_only" in node.tags:
        return Evaluation(State.VERIFIED, "public_only", "public interfaces only")
    return Evaluation(State.NA, None, "no boundary evidence")


def complexity(node: Node, context: EvaluationContext) -> Evaluation:
    value = node.metrics.complexity
    if value <= 0:
        return Evaluation(State.NA, 0, "no complexity evidence")
    partial = _threshold(context, "partial", _COMPLEXITY_PARTIAL)
    violation = _threshold(context, "violation", _COMPLEXITY_VIOLATION)
    if value >= violation:
        return Evaluation(State.VIOLATION, value, f"complexity {value} > {violation}")
    if value >= partial:
        return Evaluation(State.PARTIAL, value, f"complexity {value} > {partial}")
    return Evaluation(State.VERIFIED, value, "complexity within budget")


def hygiene(node: Node, _context: EvaluationContext) -> Evaluation:
    if "untyped" in node.tags:
        return Evaluation(State.PARTIAL, "untyped", "missing annotations")
    if "typed" in node.tags:
        return Evaluation(State.VERIFIED, "typed", "all arguments and return annotated")
    return Evaluation(State.NA, None, "no typing evidence")


_SYMBOL_OWNED_TAGS = frozenset({"uninjected_dependency", "tight_coupling"})
_SHAPE_EXEMPT = frozenset({ShapeKind.DATA.value, ShapeKind.EXCEPTION.value, ShapeKind.PORT.value})


def sentinel(node: Node, context: EvaluationContext) -> Evaluation:
    """Structural smells; inherited DI tags are not evidence on an enclosing file."""
    tags = node.tags
    if node.kind is not NodeKind.SYMBOL:
        # rollup_status copies descendant tags upward for the status strip; a file
        # must not be reported as owning a class's dependency smell.
        tags = tags - _SYMBOL_OWNED_TAGS
    shapes = context.values.get("shape_index", {})
    if shapes.get(node.label) in _SHAPE_EXEMPT:
        tags = tags - _SYMBOL_OWNED_TAGS
    if "god_class" in tags or "dead_code" in tags:
        return Evaluation(State.VIOLATION, "smell", "structural antipattern detected")
    if "global_state" in tags:
        return Evaluation(State.VIOLATION, "global_state", "coupling to mutable global/module-level state")
    if "uninjected_dependency" in tags:
        return Evaluation(State.VIOLATION, "uninjected_dependency", "tight coupling / lacks injectable dependencies")
    if "duplicate" in tags:
        return Evaluation(State.PARTIAL, "duplicate", "duplicate structure detected")
    if "tight_coupling" in tags:
        return Evaluation(State.PARTIAL, "tight_coupling", "tight coupling detected")
    if node.kind.value == "symbol":
        return Evaluation(State.VERIFIED, None, "no structural smell")
    return Evaluation(State.NA, None, "no structural evidence")


def coverage(node: Node, context: EvaluationContext) -> Evaluation:
    """Only meaningful when the caller supplies a coverage mapping."""
    ratio = context.coverage.get(node.path or "") or context.coverage.get(node.id)
    if ratio is None:
        return Evaluation(State.NA, None, "coverage not configured")
    if ratio >= _COVERAGE_VERIFIED:
        return Evaluation(State.VERIFIED, ratio, "coverage at or above 0.8")
    if ratio >= _COVERAGE_PARTIAL:
        return Evaluation(State.PARTIAL, ratio, "coverage between 0.5 and 0.8")
    return Evaluation(State.VIOLATION, ratio, "coverage below 0.5")


def churn(node: Node, context: EvaluationContext) -> Evaluation:
    if context.trigger == "change" and node.path not in context.changed_paths:
        return Evaluation(State.NA, None, "path not in this change set")
    value = node.metrics.churn_30d
    if value >= _threshold(context, "violation", _CHURN_VIOLATION):
        return Evaluation(State.VIOLATION, value, f"{value} touches in window")
    if value >= _threshold(context, "partial", _CHURN_PARTIAL):
        return Evaluation(State.PARTIAL, value, f"{value} touches in window")
    return Evaluation(State.VERIFIED, value, "low churn")


def coupling(node: Node, context: EvaluationContext) -> Evaluation:
    """Fan-in plus fan-out; private imports tighten the signal beyond the fan count."""
    produced = _produced(context, "coupling", node)
    value = produced if produced is not None else node.metrics.fan_in + node.metrics.fan_out
    public = _produced(context, "public_symbols", node)
    private = _produced(context, "private_symbols", node)
    if value <= 0 and not private:
        return Evaluation(State.NA, 0, "no coupling evidence")
    if value >= _threshold(context, "violation", _COUPLING_VIOLATION):
        return Evaluation(State.VIOLATION, value, "high coupling")
    if value >= _threshold(context, "partial", _COUPLING_PARTIAL):
        return Evaluation(State.PARTIAL, value, "elevated coupling")
    if private:
        return Evaluation(State.PARTIAL, value, f"{int(private)} private symbol imports")
    if public:
        return Evaluation(State.VERIFIED, value, f"{int(public)} public symbol imports")
    return Evaluation(State.VERIFIED, value, "coupling within budget")


def hotspot(node: Node, context: EvaluationContext) -> Evaluation:
    """Churn x coupling: the prioritisation signal used by industrial friction studies."""
    produced = _produced(context, "hotspot", node)
    value = (
        produced if produced is not None else _churn_for(node, context) * (node.metrics.fan_in + node.metrics.fan_out)
    )
    if value <= 0:
        return Evaluation(State.NA, 0, "no hotspot evidence")
    if value >= _threshold(context, "violation", _HOTSPOT_VIOLATION):
        return Evaluation(State.VIOLATION, value, "hotspot above budget")
    if value >= _threshold(context, "partial", _HOTSPOT_PARTIAL):
        return Evaluation(State.PARTIAL, value, "hotspot elevated")
    return Evaluation(State.VERIFIED, value, "low hotspot score")


def satd(node: Node, context: EvaluationContext) -> Evaluation:
    """Self-admitted technical debt; requires a TODO/FIXME producer, never inferred."""
    value = _produced(context, "satd", node)
    if value is None:
        return Evaluation(State.NA, None, "SATD producer not configured")
    if value >= _threshold(context, "violation", _SATD_VIOLATION):
        return Evaluation(State.VIOLATION, value, "multiple debt markers")
    if value >= _threshold(context, "partial", _SATD_PARTIAL):
        return Evaluation(State.PARTIAL, value, "debt marker present")
    return Evaluation(State.VERIFIED, value, "no debt markers")


def code_health(node: Node, context: EvaluationContext) -> Evaluation:
    """Composite health proxy; requires an external producer (not the proprietary CodeScore)."""
    value = _produced(context, "code_health", node)
    if value is None:
        return Evaluation(State.NA, None, "external health producer not configured")
    if value <= _threshold(context, "low", _CH_LOW):
        return Evaluation(State.VIOLATION, value, "below the low-health break-even")
    if value <= _threshold(context, "high", _CH_HIGH):
        return Evaluation(State.PARTIAL, value, "between low and high break-even")
    return Evaluation(State.VERIFIED, value, "above the high break-even")


def _children_by_parent(context: EvaluationContext) -> dict[str, tuple[str, ...]]:
    """Child ids by parent, memoized on the context."""
    index = context.memo.get("children_by_parent")
    if index is None:
        children: dict[str, list[str]] = {}
        for item in context.graph.nodes:
            if item.parent is not None:
                children.setdefault(item.parent, []).append(item.id)
        index = {key: tuple(value) for key, value in children.items()}
        context.memo["children_by_parent"] = index
    return cast(dict[str, tuple[str, ...]], index)


def _aggregate_edges_by_endpoint(context: EvaluationContext) -> dict[str, tuple[int, ...]]:
    """Positions of aggregate edges touching each node, memoized on the context."""
    index = context.memo.get("aggregate_edges_by_endpoint")
    if index is None:
        incident: dict[str, list[int]] = {}
        for position, edge in enumerate(context.graph.edges):
            if edge.kind is not EdgeKind.AGGREGATE:
                continue
            incident.setdefault(edge.source, []).append(position)
            if edge.target != edge.source:
                incident.setdefault(edge.target, []).append(position)
        index = {key: tuple(value) for key, value in incident.items()}
        context.memo["aggregate_edges_by_endpoint"] = index
    return cast(dict[str, tuple[int, ...]], index)


def arch_drift(node: Node, context: EvaluationContext) -> Evaluation:
    """Cross-boundary macro edges touching a membrane and its descendants."""
    if node.kind.value != "membrane":
        return Evaluation(State.NA, None, "structural drift is a membrane-level signal")
    children = _children_by_parent(context)
    members = {node.id}
    queue = [node.id]
    while queue:
        for child in children.get(queue.pop(), ()):
            if child not in members:
                members.add(child)
                queue.append(child)
    incident = _aggregate_edges_by_endpoint(context)
    touched: set[int] = set()
    for member in members:
        touched.update(incident.get(member, ()))
    value = len(touched)
    if value <= 0:
        return Evaluation(State.NA, 0, "no cross-boundary evidence")
    if value >= _threshold(context, "violation", _DRIFT_VIOLATION):
        return Evaluation(State.VIOLATION, value, "many cross-boundary interactions")
    if value >= _threshold(context, "partial", _DRIFT_PARTIAL):
        return Evaluation(State.PARTIAL, value, "elevated cross-boundary interactions")
    return Evaluation(State.VERIFIED, value, "few cross-boundary interactions")


def cognitive_friction(node: Node, context: EvaluationContext) -> Evaluation:
    """Nesting-aware complexity multiplied by the enclosing file's churn."""
    value = node.metrics.cognitive_complexity * _churn_for(node, context)
    if value <= 0:
        return Evaluation(State.NA, 0, "no cognitive complexity evidence")
    if value >= _threshold(context, "violation", _FRICTION_VIOLATION):
        return Evaluation(State.VIOLATION, value, "high cognitive friction")
    if value >= _threshold(context, "partial", _FRICTION_PARTIAL):
        return Evaluation(State.PARTIAL, value, "elevated cognitive friction")
    return Evaluation(State.VERIFIED, value, "low cognitive friction")


def cochange(node: Node, context: EvaluationContext) -> Evaluation:
    """Observed co-edit frequency; requires a git-history producer."""
    value = _produced(context, "cochange", node)
    if value is None:
        return Evaluation(State.NA, None, "co-change producer not configured")
    if value >= _threshold(context, "violation", _COCHANGE_VIOLATION):
        return Evaluation(State.VIOLATION, value, "frequent co-change")
    if value >= _threshold(context, "partial", _COCHANGE_PARTIAL):
        return Evaluation(State.PARTIAL, value, "co-change observed")
    return Evaluation(State.VERIFIED, value, "little co-change")


_BLOCKING_PERSISTENCE_INCIDENT = "2026-11-28 fleet-ops-api.service / work_items.db-journal incident"


def blocking_persistence(node: Node, context: EvaluationContext) -> Evaluation:
    """Structural persistence signals in service request paths; producer required."""
    value = _produced(context, "blocking_persistence", node)
    if value is None:
        return Evaluation(State.NA, None, "service-source producer not configured; no signal inferred")
    locators = _produced_text(context, "blocking_persistence_locators", node) or "no locators supplied"
    evidence = f"{_BLOCKING_PERSISTENCE_INCIDENT}; {locators}; provisional thresholds, no calibration snapshot"
    if value >= _threshold(context, "violation", 3):
        return Evaluation(State.VIOLATION, value, evidence)
    if value >= _threshold(context, "partial", 1):
        return Evaluation(State.PARTIAL, value, evidence)
    return Evaluation(State.VERIFIED, value, evidence)


_TEST_SMELL_PARTIAL = 1
_TEST_SMELL_VIOLATION = 3


def detect_test_smells(node: Node, context: EvaluationContext) -> Evaluation:
    """High-confidence static test smells; producer required and test-path scoped."""
    path = _node_path(node, context)
    if not _is_test_path(path):
        return Evaluation(State.NA, None, "not a test file")
    value = _produced(context, "test_smells", node)
    if value is None:
        return Evaluation(State.NA, None, "test-smell producer not configured")
    locators = _produced_text(context, "test_smell_locators", node) or "no locators supplied"
    evidence = f"{locators}; static-only TS001-TS008; provisional thresholds, no calibration snapshot"
    if value >= _threshold(context, "violation", _TEST_SMELL_VIOLATION):
        return Evaluation(State.VIOLATION, value, evidence)
    if value >= _threshold(context, "partial", _TEST_SMELL_PARTIAL):
        return Evaluation(State.PARTIAL, value, evidence)
    return Evaluation(State.VERIFIED, value, evidence)


_EXCEPTION_SWALLOW_PARTIAL = 1
_EXCEPTION_SWALLOW_VIOLATION = 3


def exception_swallow(node: Node, context: EvaluationContext) -> Evaluation:
    """Exception-swallowing detector; a finding belongs to its owning symbol.

    The file node keeps the deliberate aggregate for ranking, while a symbol is
    evaluated only from its own entry so one handler never stamps its siblings.
    """
    value = _produced_owned(context, "exception_swallow", node)
    if value is None:
        return Evaluation(State.NA, None, "no exception-swallow finding owned by this node")
    locators = _produced_owned_text(context, "exception_swallow_locators", node) or "no locators supplied"
    evidence = f"{locators}; static ES001-ES004; provisional thresholds, no calibration snapshot"
    if value >= _threshold(context, "violation", _EXCEPTION_SWALLOW_VIOLATION):
        return Evaluation(State.VIOLATION, value, evidence)
    if value >= _threshold(context, "partial", _EXCEPTION_SWALLOW_PARTIAL):
        return Evaluation(State.PARTIAL, value, evidence)
    return Evaluation(State.VERIFIED, value, evidence)


_UNIT_LEAKAGE_PARTIAL = 1
_UNIT_LEAKAGE_VIOLATION = 3


def unit_leakage(node: Node, context: EvaluationContext) -> Evaluation:
    """Unit-to-integration leakage (socket/db/TestClient/lifespan) in unit test files; producer required."""
    path = _node_path(node, context)
    if not _is_test_path(path):
        return Evaluation(State.NA, None, "not a test file")
    value = _produced(context, "unit_leakage", node)
    if value is None:
        return Evaluation(State.NA, None, "unit-leakage producer not configured")
    locators = _produced_text(context, "unit_leakage_locators", node) or "no locators supplied"
    evidence = f"{locators}; unit-test leakage via socket/db/TestClient/lifespan; provisional thresholds, no calibration snapshot"
    if value >= _threshold(context, "violation", _UNIT_LEAKAGE_VIOLATION):
        return Evaluation(State.VIOLATION, value, evidence)
    if value >= _threshold(context, "partial", _UNIT_LEAKAGE_PARTIAL):
        return Evaluation(State.PARTIAL, value, evidence)
    return Evaluation(State.VERIFIED, value, evidence)


_AUTOUSE_FANOUT_PARTIAL = 1
_AUTOUSE_FANOUT_VIOLATION = 5


def autouse_fan_out(node: Node, context: EvaluationContext) -> Evaluation:
    """autouse=True fixture fan-out per test file; producer required."""
    path = _node_path(node, context)
    if not (_is_test_path(path) or path.endswith("conftest.py")):
        return Evaluation(State.NA, None, "not a test file")
    value = _produced(context, "autouse_fan_out", node)
    if value is None:
        return Evaluation(State.NA, None, "autouse fan-out producer not configured")
    locators = _produced_text(context, "autouse_fan_out_locators", node) or "no locators supplied"
    evidence = f"{locators}; autouse=True fixture fan-out; provisional thresholds, no calibration snapshot"
    if value >= _threshold(context, "violation", _AUTOUSE_FANOUT_VIOLATION):
        return Evaluation(State.VIOLATION, value, evidence)
    if value >= _threshold(context, "partial", _AUTOUSE_FANOUT_PARTIAL):
        return Evaluation(State.PARTIAL, value, evidence)
    return Evaluation(State.VERIFIED, value, evidence)
