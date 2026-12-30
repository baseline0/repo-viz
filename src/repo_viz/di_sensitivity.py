"""Read-only DI-opportunity sensitivity analysis over Python source text.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| analyze_source is pure entry point; parses source text, never reads files or executes code | di_sensitivity.py:analyze_source | test_direct_instantiation_in_domain_service_is_an_opportunity |
| DIEvidence is one scored symbol site with construction and injection evidence | di_sensitivity.py:DIEvidence | test_multiple_distinct_instantiations_increase_the_score |
| DISensitivityReport is module findings plus ports declared in source | di_sensitivity.py:DISensitivityReport | test_union_annotation_and_known_ports_are_resolved |
| Module refines uninjected_dependency tag from parsers.python_ast; deliberately not wired into parse_source; owner decision to add tag | di_sensitivity.py (module docstring) | docstring invariant (no automated test) |"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from enum import StrEnum

from repo_viz.parsers.python_ast import is_likely_class_instantiation

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_ROLE_SUFFIXES = ("Service", "UseCase", "Handler", "Interactor", "Manager")
_DOMAIN_PATH_PARTS = frozenset({"domain", "service", "services", "usecases", "use_cases", "application"})
_PORT_BASES = frozenset({"Protocol", "ABC", "ABCMeta"})

_SCORE_CONSTRUCTION = 3
_SCORE_MULTIPLE = 1
_SCORE_PROTOCOL_INJECTION = -4
_SCORE_CONCRETE_INJECTION = -2
_OPPORTUNITY_THRESHOLD = 3
_WATCH_THRESHOLD = 1
_MAX_SCORE = 4


class InjectionKind(StrEnum):
    """How a symbol's caller-facing signature supplies a collaborator."""

    NONE = "none"
    CONCRETE = "concrete"
    PROTOCOL = "protocol"


@dataclass(frozen=True, slots=True)
class InstantiationSite:
    """A concrete construction candidate with its source line."""

    name: str
    line: int


@dataclass(frozen=True, slots=True)
class DIEvidence:
    """Scored DI evidence for one function or method site."""

    site: str
    domain_role: bool
    instantiations: tuple[InstantiationSite, ...]
    injection_kind: InjectionKind
    injected_names: tuple[str, ...]
    score: int
    band: str
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DISensitivityReport:
    """Module-level DI evidence, with the ports declared in that module."""

    module_id: str
    ports: tuple[str, ...]
    findings: tuple[DIEvidence, ...]


def _terminal_name(expr: ast.expr) -> str | None:
    """Return the terminal Name/Attribute of an expression, or None."""
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return None


def _annotation_names(annotation: ast.expr | None) -> tuple[str, ...]:
    """Unwrap the annotation forms used for collaborators: unions, generics, tuples."""
    if annotation is None:
        return ()
    names: list[str] = []
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        names.extend(_annotation_names(annotation.left))
        names.extend(_annotation_names(annotation.right))
    elif isinstance(annotation, ast.Subscript):
        # Only the parameter is a collaborator; the wrapper (Optional, List, ...) is not.
        names.extend(_annotation_names(annotation.slice))
    elif isinstance(annotation, ast.Tuple):
        for element in annotation.elts:
            names.extend(_annotation_names(element))
    else:
        name = _terminal_name(annotation)
        if name is not None:
            names.append(name)
    return tuple(dict.fromkeys(names))


def _is_collaborator(name: str) -> bool:
    """Reuse the parser's exclusion-backed instantiation probe for annotation names."""
    return is_likely_class_instantiation(ast.Name(id=name, ctx=ast.Load()))


def _declared_ports(tree: ast.Module) -> frozenset[str]:
    """Find classes declared locally as Protocol/ABC or carrying abstract methods."""
    ports: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        bases = {_terminal_name(base) or "" for base in node.bases}
        has_abstract = any(
            isinstance(item, _FUNCTIONS)
            and any(
                isinstance(decorator, ast.Name) and decorator.id == "abstractmethod"
                for decorator in item.decorator_list
            )
            for item in node.body
        )
        if bases & _PORT_BASES or has_abstract:
            ports.add(node.name)
    return frozenset(ports)


def _signature_injections(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    ports: frozenset[str],
    known_ports: frozenset[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return (protocol names, concrete names) supplied by this symbol's own signature."""
    arguments = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
    arguments.extend(arg for arg in (node.args.vararg, node.args.kwarg) if arg is not None)
    declared = ports | known_ports
    protocol_names: list[str] = []
    concrete_names: list[str] = []
    for argument in arguments:
        for name in _annotation_names(argument.annotation):
            if name in declared:
                protocol_names.append(name)
            elif _is_collaborator(name):
                concrete_names.append(name)
    return tuple(dict.fromkeys(protocol_names)), tuple(dict.fromkeys(concrete_names))


def _instantiations(node: ast.AST, known_collaborators: frozenset[str]) -> tuple[InstantiationSite, ...]:
    """Collect concrete construction candidates in a symbol body (including defaults)."""
    sites: set[InstantiationSite] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Call) and is_likely_class_instantiation(child.func):
            name = _terminal_name(child.func)
            if name is not None and (not known_collaborators or name in known_collaborators):
                sites.add(InstantiationSite(name=name, line=child.lineno))
    return tuple(sorted(sites, key=lambda site: (site.line, site.name)))


def _is_domain_role(name: str, module_id: str, role_suffixes: tuple[str, ...], domain_parts: frozenset[str]) -> bool:
    """Match a domain-service naming convention; never infer domain semantics."""
    if any(name.endswith(suffix) for suffix in role_suffixes):
        return True
    parts = [part.removesuffix(".py") for part in module_id.replace("\\", "/").split("/")]
    return any(part in domain_parts for part in parts)


def _score(
    sites: tuple[InstantiationSite, ...], protocols: tuple[str, ...], concretes: tuple[str, ...]
) -> tuple[int, list[str]]:
    """Apply the documented DI-opportunity rubric; return score and reason codes."""
    score = 0
    reasons: list[str] = []
    distinct = {site.name for site in sites}
    if distinct:
        score += _SCORE_CONSTRUCTION
        reasons.append("direct_concrete_instantiation")
        if len(distinct) >= 2:
            score += _SCORE_MULTIPLE
            reasons.append("multiple_instantiations")
    if protocols:
        score += _SCORE_PROTOCOL_INJECTION
        reasons.append("protocol_injection")
    elif concretes:
        score += _SCORE_CONCRETE_INJECTION
        reasons.append("concrete_injection")
    return max(0, min(_MAX_SCORE, score)), reasons


def analyze_source(
    source: str,
    *,
    module_id: str,
    known_ports: frozenset[str] = frozenset(),
    known_collaborators: frozenset[str] = frozenset(),
    role_suffixes: tuple[str, ...] = _ROLE_SUFFIXES,
    domain_path_parts: frozenset[str] = _DOMAIN_PATH_PARTS,
) -> DISensitivityReport:
    """Analyse one module's source for DI opportunities without side effects.

    ``known_ports`` lets a caller supply port names declared in other modules;
    locally declared Protocol/ABC classes are always detected from the source.
    ``known_collaborators`` lets a graph-aware caller restrict construction sites to
    classes it can actually resolve, suppressing stdlib primitives such as ``Popen``.
    """
    tree = ast.parse(source)
    ports = _declared_ports(tree)
    owner_of: dict[int, ast.ClassDef] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, _FUNCTIONS):
                    owner_of[id(item)] = node

    findings: list[DIEvidence] = []
    for node in ast.walk(tree):
        if not isinstance(node, _FUNCTIONS):
            continue
        owner = owner_of.get(id(node))
        role_name = owner.name if owner is not None else node.name
        domain_role = _is_domain_role(role_name, module_id, role_suffixes, domain_path_parts)
        sites = _instantiations(node, known_collaborators)
        protocols, concretes = _signature_injections(node, ports, known_ports)
        score, reasons = _score(sites, protocols, concretes)
        if not domain_role:
            score = min(score, _WATCH_THRESHOLD + 1)
            reasons.append("non_domain_site")

        if domain_role and score >= _OPPORTUNITY_THRESHOLD:
            band = "opportunity"
        elif score >= _WATCH_THRESHOLD:
            band = "watch"
        else:
            band = "clear"

        prefix = f"{module_id}::{owner.name}::{node.name}" if owner is not None else f"{module_id}::{node.name}"
        findings.append(
            DIEvidence(
                site=prefix,
                domain_role=domain_role,
                instantiations=sites,
                injection_kind=InjectionKind.PROTOCOL
                if protocols
                else InjectionKind.CONCRETE
                if concretes
                else InjectionKind.NONE,
                injected_names=protocols + concretes,
                score=score,
                band=band,
                reasons=tuple(reasons),
            )
        )

    return DISensitivityReport(module_id=module_id, ports=tuple(sorted(ports)), findings=tuple(findings))
