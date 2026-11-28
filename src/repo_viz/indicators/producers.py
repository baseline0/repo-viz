"""Producers fill ``EvaluationContext.values`` from a checkout.

## Specification Map

- ``satd_from_source`` — pure tokenize-based counter of debt markers in comments.
- ``satd_counts`` — maps repo-relative file paths to marker counts.
"""

from __future__ import annotations

import ast
import io
import json
import re
import subprocess
import tokenize
from collections import defaultdict
from collections.abc import Iterable
from pathlib import Path

from repo_viz.classify import EGRESS_SIGNATURES, is_ingress_decorator

_MARKER = re.compile(r"\b(TODO|FIXME|HACK|XXX|BUG)\b")
_DB_PREFIXES = EGRESS_SIGNATURES["db"]
_DB_METHODS = frozenset({"execute", "executemany", "executescript", "commit", "rollback", "cursor", "close"})
_BOUNDED_KEYWORDS = frozenset({"timeout", "busy_timeout", "connect_timeout", "deadline"})
_RETRY_BOUNDS = frozenset({"sleep", "deadline", "monotonic"})


def satd_from_source(source: str) -> int:
    """Count debt markers in comment tokens only; string literals never count."""
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
        return sum(len(_MARKER.findall(token.string)) for token in tokens if token.type == tokenize.COMMENT)
    except tokenize.TokenError:
        return 0


def coverage_from_json(path: Path) -> dict[str, float]:
    """Read per-file coverage ratios from a pytest-cov JSON report."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    result: dict[str, float] = {}
    for name, details in payload.get("files", {}).items():
        percent = details.get("summary", {}).get("percent_covered")
        if percent is not None:
            result[name] = float(percent) / 100.0
    return result


def cochange_counts(commits: Iterable[Iterable[str]]) -> dict[str, float]:
    """Count co-edit partners per file from a sequence of commit file lists."""
    counts: dict[str, float] = defaultdict(float)
    for commit in commits:
        files = sorted(set(commit))
        for index, left in enumerate(files):
            for right in files[index + 1 :]:
                counts[left] += 1
                counts[right] += 1
    return dict(counts)


def cochange_from_git(repo_root: Path, *, days: int = 30) -> dict[str, float]:
    """Count co-changes from recent git commits; only Python paths are considered."""
    completed = subprocess.run(
        ["git", "log", f"--since={days} days ago", "--format=%x00", "--name-only"],
        cwd=repo_root,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        return {}
    commits = [
        tuple(line for line in chunk.splitlines() if line.strip().endswith(".py"))
        for chunk in completed.stdout.decode("utf-8", errors="replace").split("\0")
    ]
    return cochange_counts(commits)


def _dotted_name(expr: ast.expr) -> str:
    """Render a simple dotted name, including a decorator call, without evaluating it."""
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        prefix = _dotted_name(expr.value)
        return f"{prefix}.{expr.attr}" if prefix else expr.attr
    if isinstance(expr, ast.Call):
        return _dotted_name(expr.func)
    return ""


def _matches_db_prefix(dotted: str) -> bool:
    return any(dotted == prefix.rstrip(".") or dotted.startswith(prefix) for prefix in _DB_PREFIXES)


def _db_variables(tree: ast.AST) -> set[str]:
    """Names bound from a database connect call in the parsed source."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)) or not isinstance(node.value, ast.Call):
            continue
        if not _matches_db_prefix(_dotted_name(node.value.func)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            if isinstance(target, ast.Name):
                names.add(target.id)
    return names


def _is_db_call(call: ast.Call, db_variables: set[str]) -> bool:
    dotted = _dotted_name(call.func)
    parts = dotted.split(".")
    return _matches_db_prefix(dotted) or (parts[0] in db_variables and parts[-1] in _DB_METHODS)


def blocking_persistence_from_source(source: str) -> tuple[tuple[str, int], ...]:
    """Return ``(signal, line)`` findings by parsing source; never execute it.

    Only functions carrying an ingress decorator produce request-handler signals,
    so a command-line script that opens a database is not mislabelled as a route.
    """
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return ()
    variables = _db_variables(tree)
    findings: set[tuple[str, int]] = set()
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    bounded_wait = any(_dotted_name(call.func).endswith(("busy_timeout", "set_busy_timeout")) for call in calls)
    if not bounded_wait:
        for call in calls:
            if (
                _dotted_name(call.func).endswith("connect")
                and not {keyword.arg for keyword in call.keywords} & _BOUNDED_KEYWORDS
            ):
                findings.add(("missing_db_timeout", call.lineno))

    for stmt in tree.body:
        if (
            isinstance(stmt, (ast.Assign, ast.AnnAssign))
            and isinstance(stmt.value, ast.Call)
            and _matches_db_prefix(_dotted_name(stmt.value.func))
            and _dotted_name(stmt.value.func).endswith("connect")
        ):
            findings.add(("long_lived_connection", stmt.value.lineno))

    for scope in ast.walk(tree):
        if not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        handler = any(is_ingress_decorator(_dotted_name(decorator)) for decorator in scope.decorator_list)
        scope_calls = [node for node in ast.walk(scope) if isinstance(node, ast.Call)]
        db_calls = [call for call in scope_calls if _is_db_call(call, variables)]

        if handler and db_calls:
            signal = (
                "sync_db_in_async_handler"
                if isinstance(scope, ast.AsyncFunctionDef)
                else "persistence_in_request_handler"
            )
            findings.add((signal, db_calls[0].lineno))

        for loop in ast.walk(scope):
            if not isinstance(loop, (ast.For, ast.While)):
                continue
            loop_calls = [node for node in ast.walk(loop) if isinstance(node, ast.Call)]
            if not any(_is_db_call(node, variables) for node in loop_calls):
                continue
            bounded_retry = any(
                _dotted_name(call.func).split(".")[-1] in _RETRY_BOUNDS
                or {keyword.arg for keyword in call.keywords} & _RETRY_BOUNDS
                for call in loop_calls
            )
            if not bounded_retry:
                findings.add(("unbounded_db_retry", loop.lineno))

    return tuple(sorted(findings, key=lambda item: (item[1], item[0])))


def blocking_persistence_values(repo_root: Path, rel_paths: Iterable[str]) -> tuple[dict[str, float], dict[str, str]]:
    """Collect counts and operator-checkable locators for service source files."""
    counts: dict[str, float] = {}
    locators: dict[str, str] = {}
    for rel_path in rel_paths:
        source = (repo_root / rel_path).read_text(encoding="utf-8", errors="ignore")
        findings = blocking_persistence_from_source(source)
        if findings:
            counts[rel_path] = float(len(findings))
            locators[rel_path] = "; ".join(f"{rel_path}:{line} {signal}" for signal, line in findings)
    return counts, locators


def collect_values(
    repo_root: Path,
    rel_paths: Iterable[str],
    *,
    days: int = 30,
) -> dict[str, dict[str, float | str]]:
    """Build every producer's value map for one checkout."""
    paths = tuple(rel_paths)
    counts, locators = blocking_persistence_values(repo_root, paths)
    satd_values: dict[str, float | str] = dict(satd_counts(repo_root, paths))
    cochange_values: dict[str, float | str] = dict(cochange_from_git(repo_root, days=days))
    persistence_counts: dict[str, float | str] = dict(counts)
    persistence_locators: dict[str, float | str] = dict(locators)
    result: dict[str, dict[str, float | str]] = {
        "satd": satd_values,
        "cochange": cochange_values,
        "blocking_persistence": persistence_counts,
        "blocking_persistence_locators": persistence_locators,
    }
    return result


def satd_counts(repo_root: Path, rel_paths: Iterable[str]) -> dict[str, float]:
    """Count SATD markers for each tracked Python file."""
    result: dict[str, float] = {}
    for rel_path in rel_paths:
        source = (repo_root / rel_path).read_text(encoding="utf-8", errors="ignore")
        count = satd_from_source(source)
        if count:
            result[rel_path] = float(count)
    return result
