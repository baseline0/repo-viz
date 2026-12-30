"""Producers fill ``EvaluationContext.values`` from a checkout.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| satd_from_source is pure tokenize-based counter of debt markers in comments | indicators/producers.py:satd_from_source | test_satd_counts_comments_but_not_strings |
| satd_counts maps repo-relative file paths to marker counts | indicators/producers.py:satd_counts | test_satd_uses_file_path_for_symbol_nodes |
| blocking_persistence_from_source is bounded scope-local detector for blocking persistence | indicators/producers.py:blocking_persistence_from_source | test_busy_budget_is_scoped_to_its_connect_and_scope, test_async_handler_and_unbounded_retry_are_detected |
| scan_exception_swallow produces static ES001-ES004 findings; each carries owning node id, not just enclosing file | indicators/producers.py:scan_exception_swallow | test_scan_attributes_handler_to_owning_symbol, test_scan_attributes_module_level_handler_to_file |
| count_exception_swallow/locate_exception_swallow produce file aggregates plus one entry per owning symbol so handler not stamped on siblings | indicators/producers.py:count_exception_swallow, locate_exception_swallow | test_one_handler_does_not_stamp_sibling_symbols, test_symbol_never_inherits_the_file_aggregate |
| symbol_visibility_from_source/symbol_visibility_counts split imported symbol names into public/private (leading underscore = private); exposed as public_symbols/private_symbols for coupling | indicators/producers.py:symbol_visibility_from_source, symbol_visibility_counts | test_symbol_visibility_counts_public_and_private_imports, test_symbol_visibility_records_observed_zero |
| shape_index_from_source/shape_index_slice is same-repo shape index: class name to data/exception/port classification, merged across files so sentinel distinguishes constructed collaborator from record | indicators/producers.py:shape_index_from_source, shape_index_slice | test_shape_index_merges_across_files_with_precedence |
| collect_values merges every producer's map for one checkout; each file read/parsed once, source and AST shared by per-file producers; with ArtifactCache, file slices keyed by content digest and reused; co-change map recomputed | indicators/producers.py:collect_values | test_collect_values_reuses_per_file_slices, test_collect_values_includes_test_smells |"""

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

from repo_viz.cache import ArtifactCache, digest_bytes, digest_json
from repo_viz.classify import EGRESS_SIGNATURES, is_ingress_decorator, is_ingress_registration
from repo_viz.metrics import SHAPE_PRECEDENCE, ShapeKind, build_shape_index, shape_index_from_tree

_MARKER = re.compile(r"\b(TODO|FIXME|HACK|XXX|BUG)\b")
_DB_PREFIXES = EGRESS_SIGNATURES["db"]
_DB_METHODS = frozenset({"execute", "executemany", "executescript", "commit", "rollback", "cursor", "close"})
_BOUNDED_KEYWORDS = frozenset({"timeout", "busy_timeout", "connect_timeout", "deadline"})
_DB_BOUNDS = frozenset({"busy_timeout", "set_busy_timeout"})
_DEADLINE_CALLS = frozenset({"monotonic", "perf_counter"})
_DEADLINE_KEYWORDS = frozenset({"deadline", "timeout", "max_attempts", "max_wait"})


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


def _parse_tree(source: str) -> ast.AST | None:
    """Parse source once; None when it is not valid Python."""
    try:
        return ast.parse(source)
    except (SyntaxError, ValueError):
        return None


def _local_nodes(scope: ast.AST) -> Iterable[ast.AST]:
    """Yield nodes owned by ``scope``, excluding nested function and class bodies."""
    yield scope
    for child in ast.iter_child_nodes(scope):
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        yield from _local_nodes(child)


def _is_connect(call: ast.Call) -> bool:
    return _dotted_name(call.func).split(".")[-1] == "connect"


def _bound_connects(nodes: tuple[ast.AST, ...]) -> set[int]:
    """Connect-call identities in one scope that carry an explicit bounded wait."""
    bindings: dict[str, set[int]] = {}
    bounded: set[int] = set()
    for node in nodes:
        if (
            isinstance(node, ast.Call)
            and _is_connect(node)
            and {keyword.arg for keyword in node.keywords} & _BOUNDED_KEYWORDS
        ):
            bounded.add(id(node))
        if (
            isinstance(node, (ast.Assign, ast.AnnAssign))
            and isinstance(node.value, ast.Call)
            and _is_connect(node.value)
        ):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    bindings.setdefault(target.id, set()).add(id(node.value))
    for node in nodes:
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr not in _DB_BOUNDS:
            continue
        receiver = node.func.value
        if isinstance(receiver, ast.Call) and _is_connect(receiver):
            bounded.add(id(receiver))
        elif isinstance(receiver, ast.Name):
            bounded.update(bindings.get(receiver.id, ()))
    return bounded


def _registered_handlers(nodes: Iterable[ast.AST]) -> set[str]:
    """Function names passed to framework route-registration calls in one scope."""
    names: set[str] = set()
    for node in nodes:
        if not isinstance(node, ast.Call) or not is_ingress_registration(_dotted_name(node.func)):
            continue
        for argument in node.args[1:]:
            if isinstance(argument, ast.Name):
                names.add(argument.id)
                break
        for keyword in node.keywords:
            if keyword.arg in {"endpoint", "handler", "func"} and isinstance(keyword.value, ast.Name):
                names.add(keyword.value.id)
    return names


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


def blocking_persistence_from_source(source: str, *, tree: ast.AST | None = None) -> tuple[tuple[str, int], ...]:
    """Return ``(signal, line)`` findings by parsing source; never execute it.

    ``tree`` is an already parsed module, so a caller running several producers
    over one file parses it once. Decorators and registration calls mark request
    handlers. A bounded wait is credited only to the connect in the same scope,
    never to a call elsewhere in the file; a retry loop needs a deadline, not a sleep.
    """
    parsed = tree if tree is not None else _parse_tree(source)
    if parsed is None:
        return ()
    variables = _db_variables(parsed)
    findings: set[tuple[str, int]] = set()
    functions = tuple(node for node in ast.walk(parsed) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))
    scopes: tuple[ast.AST, ...] = (parsed, *functions)
    local_by_scope = {id(scope): tuple(_local_nodes(scope)) for scope in scopes}
    registered = _registered_handlers(local_by_scope[id(parsed)])
    bounded_by_scope = {id(scope): _bound_connects(local_by_scope[id(scope)]) for scope in scopes}

    missing_timeouts: set[int] = set()
    for scope in scopes:
        bounded = bounded_by_scope[id(scope)]
        for node in local_by_scope[id(scope)]:
            if isinstance(node, ast.Call) and _is_connect(node) and id(node) not in bounded:
                missing_timeouts.add(node.lineno)
    findings.update(("missing_db_timeout", line) for line in missing_timeouts)

    for node in local_by_scope[id(parsed)]:
        if (
            isinstance(node, (ast.Assign, ast.AnnAssign))
            and isinstance(node.value, ast.Call)
            and _is_connect(node.value)
        ):
            findings.add(("long_lived_connection", node.value.lineno))

    for scope in functions:
        handler = (
            any(is_ingress_decorator(_dotted_name(decorator)) for decorator in scope.decorator_list)
            or scope.name in registered
        )
        scope_calls = [node for node in local_by_scope[id(scope)] if isinstance(node, ast.Call)]
        db_calls = [call for call in scope_calls if _is_db_call(call, variables)]

        if handler and db_calls:
            signal = (
                "sync_db_in_async_handler"
                if isinstance(scope, ast.AsyncFunctionDef)
                else "persistence_in_request_handler"
            )
            findings.add((signal, db_calls[0].lineno))

        for loop in local_by_scope[id(scope)]:
            if not isinstance(loop, (ast.For, ast.While)):
                continue
            loop_calls = [node for node in _local_nodes(loop) if isinstance(node, ast.Call)]
            if not any(_is_db_call(node, variables) for node in loop_calls):
                continue
            has_deadline = any(
                _dotted_name(call.func).split(".")[-1] in _DEADLINE_CALLS
                or {keyword.arg for keyword in call.keywords} & _DEADLINE_KEYWORDS
                for call in loop_calls
            )
            if not has_deadline:
                findings.add(("unbounded_db_retry", loop.lineno))

    return tuple(sorted(findings, key=lambda item: (item[1], item[0])))


def _persistence_slices(
    source: str, tree: ast.AST | None, rel_path: str
) -> tuple[dict[str, float | str], dict[str, float | str]]:
    """Blocking-persistence counts and locators for one parsed file."""
    findings = blocking_persistence_from_source(source, tree=tree)
    if not findings:
        return {}, {}
    return (
        {rel_path: float(len(findings))},
        {rel_path: "; ".join(f"{rel_path}:{line} {signal}" for signal, line in findings)},
    )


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


_PER_FILE_VALUES_SCHEMA = "repo-viz/producer-values@3"


def symbol_visibility_from_source(source: str, *, tree: ast.AST | None = None) -> tuple[int, int]:
    """Count imported public and private symbol names; a leading underscore is private.

    ``from x import a, _b`` contributes one public and one private name. For a
    plain ``import pkg.mod`` the final module component is the imported name.
    A wildcard import names no symbol and is ignored. ``tree`` reuses a parse.
    """
    parsed = tree if tree is not None else _parse_tree(source)
    if parsed is None:
        return 0, 0
    public = private = 0
    for node in ast.walk(parsed):
        if isinstance(node, ast.ImportFrom):
            imported = [alias.name for alias in node.names]
        elif isinstance(node, ast.Import):
            imported = [alias.name.rsplit(".", 1)[-1] for alias in node.names]
        else:
            continue
        for name in imported:
            if name == "*":
                continue
            if name.startswith("_"):
                private += 1
            else:
                public += 1
    return public, private


def _visibility_slices(source: str, tree: ast.AST | None, rel_path: str) -> dict[str, dict[str, float | str]]:
    """Coupling's public/private import counts for one file; both keys stay together."""
    public, private = symbol_visibility_from_source(source, tree=tree)
    result: dict[str, dict[str, float | str]] = {"public_symbols": {}, "private_symbols": {}}
    if public or private:
        result["public_symbols"][rel_path] = float(public)
        result["private_symbols"][rel_path] = float(private)
    return result


def symbol_visibility_counts(repo_root: Path, rel_paths: Iterable[str]) -> dict[str, dict[str, float | str]]:
    """Public and private imported-symbol counts per file, keyed for coupling.

    Both keys are recorded together whenever a file imports anything, so a zero is
    an observed zero rather than a missing producer.
    """
    result: dict[str, dict[str, float | str]] = {"public_symbols": {}, "private_symbols": {}}
    for rel_path in rel_paths:
        source = (repo_root / rel_path).read_text(encoding="utf-8", errors="ignore")
        for name, values in _visibility_slices(source, None, rel_path).items():
            result[name].update(values)
    return result


def shape_index_from_source(source: str, *, tree: ast.AST | None = None) -> dict[str, float | str]:
    """Classify every shape declared in one source: class name to kind value."""
    index = shape_index_from_tree(tree) if tree is not None else build_shape_index([source])
    return {name: kind.value for name, kind in index.declared.items()}


def shape_index_slice(repo_root: Path, rel_path: str) -> dict[str, float | str]:
    """One file's contribution to the same-repo shape index."""
    source = (repo_root / rel_path).read_text(encoding="utf-8", errors="ignore")
    return shape_index_from_source(source)


def merge_shape_index(target: dict[str, float | str], incoming: dict[str, float | str]) -> None:
    """Merge one file's shapes into the repo index; the stronger kind wins."""
    for name, kind in incoming.items():
        current = ShapeKind(str(target.get(name, ShapeKind.NONE.value)))
        candidate = ShapeKind(str(kind))
        if SHAPE_PRECEDENCE[candidate] > SHAPE_PRECEDENCE[current]:
            target[name] = candidate.value


_UNIT_LEAK_CALLS = frozenset(
    {
        "socket.socket",
        "socket.create_connection",
        "sqlite3.connect",
        "sqlite3.connect",
        "sqlalchemy.create_engine",
        "sqlalchemy.create_engine_from_connection",
        "TestClient",
        "LifespanManager",
    }
)


def _count_unit_leak_calls(tree: ast.AST) -> int:
    count = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _dotted_name(node.func) in _UNIT_LEAK_CALLS:
            count += 1
    return count


def _count_autouse_fixtures(tree: ast.AST) -> int:
    count = 0
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr == "fixture":
                for kw in dec.keywords:
                    if kw.arg == "autouse" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                        count += 1
    return count


def _unit_leakage_slices(tree: ast.AST | None, rel_path: str) -> tuple[dict[str, float | str], dict[str, float | str]]:
    if tree is None or not _is_test_file(rel_path):
        return {}, {}
    count = _count_unit_leak_calls(tree)
    if not count:
        return {}, {}
    return {rel_path: float(count)}, {rel_path: f"unit-test leakage via socket/db/TestClient/lifespan: {count}"}


def _autouse_fanout_slices(
    tree: ast.AST | None, rel_path: str
) -> tuple[dict[str, float | str], dict[str, float | str]]:
    if tree is None:
        return {}, {}
    count = _count_autouse_fixtures(tree)
    if not count:
        return {}, {}
    return {rel_path: float(count)}, {rel_path: f"autouse=True fixtures: {count}"}


def _file_value_slices(repo_root: Path, rel_path: str, source: str | None = None) -> dict[str, dict[str, float | str]]:
    """Every per-file producer's contribution for one file, over one parse.

    The file is read and parsed once; each producer receives the same source text
    and AST instead of re-reading and re-parsing it. Each producer processes paths
    independently, so merging these slices over all files reproduces the
    single-pass maps exactly.
    """
    text = (repo_root / rel_path).read_text(encoding="utf-8", errors="ignore") if source is None else source
    tree = _parse_tree(text)
    persistence_counts, persistence_locators = _persistence_slices(text, tree, rel_path)
    test_smell_counts, test_smell_locators = _test_smell_slices(text, tree, rel_path)
    swallow_counts, swallow_locators = _exception_swallow_slices(text, tree, rel_path)
    satd_count = satd_from_source(text)
    unit_leakage, unit_leakage_locators = _unit_leakage_slices(tree, rel_path)
    autouse_fan_out, autouse_fanout_locators = _autouse_fanout_slices(tree, rel_path)
    return {
        "blocking_persistence": dict(persistence_counts),
        "blocking_persistence_locators": dict(persistence_locators),
        "satd": {rel_path: float(satd_count)} if satd_count else {},
        "test_smells": dict(test_smell_counts),
        "test_smell_locators": dict(test_smell_locators),
        "exception_swallow": dict(swallow_counts),
        "exception_swallow_locators": dict(swallow_locators),
        "shape_index": shape_index_from_source(text, tree=tree),
        "unit_leakage": unit_leakage,
        "unit_leakage_locators": dict(unit_leakage_locators),
        "autouse_fan_out": autouse_fan_out,
        "autouse_fan_out_locators": dict(autouse_fanout_locators),
        **_visibility_slices(text, tree, rel_path),
    }


def collect_values(
    repo_root: Path,
    rel_paths: Iterable[str],
    *,
    days: int = 30,
    cache: ArtifactCache | None = None,
) -> dict[str, dict[str, float | str]]:
    """Build every producer's value map for one checkout.

    Per-file slices are pure functions of the file's bytes, so a cache reuses them
    on rerun; co-change depends on git history and is always recomputed.
    """
    paths = tuple(rel_paths)
    result: dict[str, dict[str, float | str]] = {
        "satd": {},
        "cochange": {},
        "blocking_persistence": {},
        "blocking_persistence_locators": {},
        "test_smells": {},
        "test_smell_locators": {},
        "exception_swallow": {},
        "exception_swallow_locators": {},
        "unit_leakage": {},
        "unit_leakage_locators": {},
        "autouse_fan_out": {},
        "autouse_fan_out_locators": {},
        "public_symbols": {},
        "private_symbols": {},
        "shape_index": {},
    }
    for rel_path in paths:
        slices: dict[str, dict[str, float | str]] | None = None
        key = ""
        raw = (repo_root / rel_path).read_bytes()
        source = raw.decode("utf-8", errors="ignore")
        if cache is not None:
            key = digest_json({"schema": _PER_FILE_VALUES_SCHEMA, "path": rel_path, "source": digest_bytes(raw)})
            slices = cache.get("producer-values", key)
        if slices is None:
            slices = _file_value_slices(repo_root, rel_path, source=source)
            if cache is not None:
                cache.put("producer-values", key, slices)
        for name, values in slices.items():
            if name == "shape_index":
                merge_shape_index(result["shape_index"], values)
            else:
                result[name].update(values)
    result["cochange"] = dict(cochange_from_git(repo_root, days=days))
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


_TEST_SMELL_RULES = ("TS001", "TS002", "TS003", "TS004", "TS005", "TS006", "TS007", "TS008")
_NETWORK_CALLS = frozenset(
    {
        "httpx.get",
        "httpx.post",
        "httpx.put",
        "httpx.patch",
        "httpx.delete",
        "httpx.request",
        "httpx.head",
        "httpx.options",
        "requests.get",
        "requests.post",
        "requests.put",
        "requests.patch",
        "requests.delete",
        "requests.request",
        "requests.head",
        "requests.options",
        "urllib.request.urlopen",
        "urllib.request.urlretrieve",
        "socket.create_connection",
        "socket.socket",
    }
)
_NETWORK_CTORS = frozenset({"httpx.Client", "httpx.AsyncClient", "requests.Session", "aiohttp.ClientSession"})
_SUBPROCESS_CALLS = frozenset(
    {
        "subprocess.run",
        "subprocess.Popen",
        "subprocess.check_output",
        "subprocess.check_call",
        "subprocess.call",
        "os.system",
    }
)

_MOCK_CONSTRUCTORS = frozenset({"Mock", "MagicMock", "AsyncMock", "NonCallableMock", "NonCallableMagicMock"})
_MOCK_ASSERTION_PREFIXES = ("assert_called", "assert_not_called", "assert_any_call", "assert_has_calls")
_MOCK_STATE_ATTRS = frozenset({"called", "call_count", "call_args", "call_args_list", "mock_calls", "method_calls"})
_MOCK_HELPER_NAMES = frozenset({"call", "ANY", "sentinel"})
_FACTORY_LITERALS = {"list": "[]", "dict": "{}", "set": "set()", "tuple": "()"}

_TEST_TIER_DIRS = frozenset({"integration", "e2e", "contract", "host", "fixtures"})


def _is_test_file(rel_path: str) -> bool:
    parts = Path(rel_path).parts
    if not parts or parts[0] != "tests":
        return False
    name = parts[-1]
    if not (name.startswith("test_") and name.endswith(".py")):
        return False
    return len(parts) < 2 or parts[1] not in _TEST_TIER_DIRS


def _pytest_raises_broad(call: ast.Call) -> bool:
    dotted = _dotted_name(call.func)
    if dotted not in {"pytest.raises", "raises"}:
        return False
    if not call.args:
        return False
    exc = _dotted_name(call.args[0])
    return exc in {"Exception", "BaseException"}


def _root_name(expr: ast.expr) -> str:
    """Name at the root of an attribute chain, or an empty string."""
    while isinstance(expr, ast.Attribute):
        expr = expr.value
    return expr.id if isinstance(expr, ast.Name) else ""


def _is_mock_constructor(dotted: str) -> bool:
    parts = dotted.split(".")
    return bool(parts) and (parts[-1] in _MOCK_CONSTRUCTORS or "patch" in parts)


def _is_mock_assertion_call(call: ast.Call) -> bool:
    return isinstance(call.func, ast.Attribute) and call.func.attr.startswith(_MOCK_ASSERTION_PREFIXES)


def _mock_names(nodes: Iterable[ast.AST]) -> set[str]:
    """Names bound to mocks: assignments, ``with ... as`` targets and ``mock*`` parameters."""
    names: set[str] = set()
    for node in nodes:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            if not (isinstance(node.value, ast.Call) and _is_mock_constructor(_dotted_name(node.value.func))):
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(target.id for target in targets if isinstance(target, ast.Name))
        elif (
            isinstance(node, ast.withitem)
            and isinstance(node.context_expr, ast.Call)
            and _is_mock_constructor(_dotted_name(node.context_expr.func))
            and isinstance(node.optional_vars, ast.Name)
        ):
            names.add(node.optional_vars.id)
        elif isinstance(node, ast.arg) and node.arg.startswith("mock"):
            names.add(node.arg)
    return names


def _mock_use_count(nodes: Iterable[ast.AST], mock_names: set[str]) -> int:
    """Mock arrangements and interactions in one test, ignoring mock assertions themselves."""
    count = 0
    for node in nodes:
        if isinstance(node, ast.Call):
            if _is_mock_constructor(_dotted_name(node.func)) or (
                isinstance(node.func, ast.Name) and node.func.id in mock_names
            ):
                count += 1
        elif (
            isinstance(node, ast.Attribute)
            and not node.attr.startswith(_MOCK_ASSERTION_PREFIXES)
            and _root_name(node) in mock_names
        ):
            count += 1
    return count


def _assert_is_mock_only(test: ast.expr, mock_names: set[str]) -> bool:
    """True when an assert only inspects mock state (``called``, ``call_count``, ...)."""
    has_mock_state = any(isinstance(node, ast.Attribute) and node.attr in _MOCK_STATE_ATTRS for node in ast.walk(test))
    if not has_mock_state:
        return False
    names = {node.id for node in ast.walk(test) if isinstance(node, ast.Name)}
    return names <= mock_names | _MOCK_HELPER_NAMES


def _is_model_class(node: ast.ClassDef) -> bool:
    """True for a dataclass or Pydantic model declared in the scanned file."""
    for decorator in node.decorator_list:
        dotted = _dotted_name(decorator)
        if dotted == "dataclass" or dotted.endswith(".dataclass"):
            return True
    return any(_dotted_name(base).endswith("BaseModel") for base in node.bases)


def _factory_default(value: ast.expr) -> ast.expr | None:
    literal = _FACTORY_LITERALS.get(_dotted_name(value))
    return ast.parse(literal, mode="eval").body if literal is not None else None


def _field_default(value: ast.expr) -> ast.expr | None:
    if isinstance(value, ast.Call) and _dotted_name(value.func).split(".")[-1] in {"field", "Field"}:
        for keyword in value.keywords:
            if keyword.arg == "default":
                return keyword.value
            if keyword.arg == "default_factory":
                return _factory_default(keyword.value)
        return None
    return value


def _model_defaults(tree: ast.AST) -> dict[str, dict[str, ast.expr]]:
    """Default field values of same-file dataclass/Pydantic models."""
    result: dict[str, dict[str, ast.expr]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef) or not _is_model_class(node):
            continue
        defaults: dict[str, ast.expr] = {}
        for statement in node.body:
            if (
                isinstance(statement, ast.AnnAssign)
                and isinstance(statement.target, ast.Name)
                and statement.value is not None
            ):
                default = _field_default(statement.value)
                if default is not None:
                    defaults[statement.target.id] = default
        result[node.name] = defaults
    return result


def _same_expr(left: ast.expr, right: ast.expr) -> bool:
    return ast.dump(left, include_attributes=False) == ast.dump(right, include_attributes=False)


def scan_test_smells(
    source: str, rel_path: str = "<test>", *, tree: ast.AST | None = None
) -> tuple[dict[str, str | int], ...]:
    """Return deterministic high-confidence test-smell findings for one test file.

    V1 rules (TS001-TS008) are static-only and scoped to unit-style test files by
    the caller. Findings are dicts with rule_id/path/line/symbol/detail for audit.
    ``tree`` reuses a parse the caller already made.
    """
    parsed = tree if tree is not None else _parse_tree(source)
    if parsed is None:
        return ()

    model_defaults = _model_defaults(parsed)
    findings: list[dict[str, str | int]] = []
    imported_sleep = False
    imported_asyncio_sleep = False
    for node in ast.walk(parsed):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "time"
            and any(alias.name == "sleep" for alias in node.names)
        ):
            imported_sleep = True
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "asyncio"
            and any(alias.name == "sleep" for alias in node.names)
        ):
            imported_asyncio_sleep = True

    seen_test_names: dict[tuple[str, ...], dict[str, int]] = {}

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.scope: list[str] = ["<module>"]
            self.symbol_stack: list[str] = ["<module>"]

        @property
        def symbol(self) -> str:
            return self.symbol_stack[-1]

        def _add(self, rule_id: str, line: int, detail: str) -> None:
            findings.append(
                {
                    "rule_id": rule_id,
                    "path": rel_path,
                    "line": line,
                    "symbol": self.symbol,
                    "detail": detail,
                }
            )

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            self.scope.append(node.name)
            self.generic_visit(node)
            self.scope.pop()

        def _handle_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            is_test = node.name.startswith("test_")
            if is_test:
                key = tuple(self.scope)
                seen = seen_test_names.setdefault(key, {})
                if node.name in seen:
                    self._add(
                        "TS005",
                        node.lineno,
                        f"Duplicate test name {node.name!r} in scope {'.'.join(key)} (first at line {seen[node.name]})",
                    )
                else:
                    seen[node.name] = node.lineno
            self.symbol_stack.append(node.name)
            if is_test:
                self._check_test(node)
            self.generic_visit(node)
            self.symbol_stack.pop()

        def _check_test(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            nodes = tuple(_local_nodes(node))
            asserts = [item for item in nodes if isinstance(item, ast.Assert)]
            has_raises = any(
                isinstance(item, ast.Call) and _dotted_name(item.func) in {"pytest.raises", "raises"} for item in nodes
            )
            if not asserts and not has_raises:
                self._add("TS006", node.lineno, f"Test {node.name!r} has no assert or pytest.raises (smoke-only)")

            mock_names = _mock_names(nodes)
            mock_asserts = [item for item in nodes if isinstance(item, ast.Call) and _is_mock_assertion_call(item)]
            if asserts or mock_asserts:
                only_mock = all(_assert_is_mock_only(item.test, mock_names) for item in asserts)
                if only_mock:
                    self._add("TS007", node.lineno, "Only mock assertions in test")
                else:
                    uses = _mock_use_count(nodes, mock_names)
                    if uses > 2 * len(asserts):
                        self._add(
                            "TS007",
                            node.lineno,
                            f"Mock-heavy test: {uses} mock uses vs {len(asserts)} assertion(s)",
                        )

            instances = self._model_instances(nodes)
            for assertion in asserts:
                self._check_tautology(assertion, instances)

        @staticmethod
        def _model_instances(nodes: Iterable[ast.AST]) -> dict[str, str]:
            """Local names constructed as a same-file model with every field defaulted."""
            instances: dict[str, str] = {}
            for item in nodes:
                if not isinstance(item, (ast.Assign, ast.AnnAssign)) or not isinstance(item.value, ast.Call):
                    continue
                call = item.value
                if call.args or call.keywords or _dotted_name(call.func) not in model_defaults:
                    continue
                targets = item.targets if isinstance(item, ast.Assign) else [item.target]
                for target in targets:
                    if isinstance(target, ast.Name):
                        instances[target.id] = _dotted_name(call.func)
            return instances

        def _check_tautology(self, assertion: ast.Assert, instances: dict[str, str]) -> None:
            test = assertion.test
            if isinstance(test, ast.Constant):
                if bool(test.value):
                    self._add("TS008", assertion.lineno, f"Tautological assertion of constant {test.value!r}")
                return
            if not isinstance(test, ast.Compare) or len(test.ops) != 1:
                return
            operation = test.ops[0]
            left, right = test.left, test.comparators[0]
            if isinstance(operation, (ast.Eq, ast.Is)) and _same_expr(left, right):
                self._add("TS008", assertion.lineno, "Tautological comparison of an expression to itself")
                return
            if not isinstance(operation, (ast.Eq, ast.Is)):
                return
            for field_expr, other in ((left, right), (right, left)):
                if not (isinstance(field_expr, ast.Attribute) and isinstance(field_expr.value, ast.Name)):
                    continue
                owner = instances.get(field_expr.value.id, "")
                default = model_defaults.get(owner, {}).get(field_expr.attr)
                if default is not None and _same_expr(default, other):
                    self._add(
                        "TS008",
                        assertion.lineno,
                        f"Tautological assertion of {owner}.{field_expr.attr} default",
                    )
                    return

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self._handle_func(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self._handle_func(node)

        def visit_Call(self, node: ast.Call) -> None:
            dotted = _dotted_name(node.func)
            if dotted == "time.sleep" or (imported_sleep and dotted == "sleep"):
                self._add("TS001", node.lineno, "Direct time.sleep() in unit test")
            # asyncio.sleep and from asyncio import sleep
            if dotted == "asyncio.sleep" or (imported_asyncio_sleep and dotted == "sleep"):
                self._add("TS001", node.lineno, "Direct asyncio.sleep() in unit test")
            # threading.Event().wait(N) or Event().wait(N) with constant timeout (blocking wall-clock wait)
            if dotted in {"threading.Event.wait", "Event.wait"} and node.args:
                first_arg = node.args[0]
                if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, (int, float)):
                    self._add("TS001", node.lineno, f"Direct {dotted}({first_arg.value}) in unit test")
            # TS002: skip when Client/AsyncClient uses a MockTransport (hermetic test)
            if dotted in {"httpx.Client", "httpx.AsyncClient"}:
                has_mock_transport = any(
                    kw.arg == "transport" and _dotted_name(kw.value).endswith(".MockTransport") for kw in node.keywords
                )
                if has_mock_transport:
                    pass  # hermetic; do not flag TS002
                elif dotted in _NETWORK_CALLS or dotted in _NETWORK_CTORS:
                    self._add("TS002", node.lineno, f"Direct network API call via {dotted} in unit test")
            elif dotted in _NETWORK_CALLS or dotted in _NETWORK_CTORS:
                self._add("TS002", node.lineno, f"Direct network API call via {dotted} in unit test")
            if dotted in _SUBPROCESS_CALLS:
                self._add("TS003", node.lineno, f"Direct subprocess/shell invocation via {dotted} in unit test")
            if dotted in _UNIT_LEAK_CALLS:
                self._add("TS003", node.lineno, f"Unit-test leak via {dotted}")
            if _pytest_raises_broad(node):
                exc = _dotted_name(node.args[0]) if node.args else "Exception"
                self._add("TS004", node.lineno, f"Broad pytest.raises({exc}) assertion")
            self.generic_visit(node)

    Visitor().visit(parsed)
    findings.sort(key=lambda item: (int(item["line"]), str(item["rule_id"]), str(item["symbol"])))
    return tuple(findings)


def _test_smell_slices(
    source: str, tree: ast.AST | None, rel_path: str
) -> tuple[dict[str, float | str], dict[str, float | str]]:
    """Test-smell counts and locators for one file, from a single scan."""
    if not _is_test_file(rel_path):
        return {}, {}
    findings = scan_test_smells(source, rel_path, tree=tree)
    if not findings:
        return {}, {}
    return (
        {rel_path: float(len(findings))},
        {rel_path: "; ".join(f"{item['path']}:{item['line']} {item['rule_id']}" for item in findings)},
    )


def count_test_smells(repo_root: Path, rel_paths: Iterable[str]) -> dict[str, float]:
    """Count high-confidence test smells per unit-style test file."""
    counts: dict[str, float] = {}
    for rel_path in rel_paths:
        if not _is_test_file(rel_path):
            continue
        source = (repo_root / rel_path).read_text(encoding="utf-8", errors="ignore")
        findings = scan_test_smells(source, rel_path)
        if findings:
            counts[rel_path] = float(len(findings))
    return counts


def locate_test_smells(repo_root: Path, rel_paths: Iterable[str]) -> dict[str, str]:
    """Return operator-checkable locators for test-smell findings."""
    locators: dict[str, str] = {}
    for rel_path in rel_paths:
        if not _is_test_file(rel_path):
            continue
        source = (repo_root / rel_path).read_text(encoding="utf-8", errors="ignore")
        findings = scan_test_smells(source, rel_path)
        if findings:
            locators[rel_path] = "; ".join(f"{item['path']}:{item['line']} {item['rule_id']}" for item in findings)
    return locators


# Exception-swallowing detector (ES001-ES004). "Swallowing" means the caught
# exception cannot propagate: the handler never raises and catches everything
# (ES001), catches the broad base classes without re-raising (ES002), does
# nothing at all (ES003), or suppresses via contextlib (ES004).

_EXCEPTION_SWALLOW_RULES = ("ES001", "ES002", "ES003", "ES004")
_BROAD_EXCEPTION_NAMES = frozenset({"Exception", "BaseException"})
_SUPPRESS_NAMES = frozenset({"suppress", "contextlib.suppress", "ignored", "contextlib.ignored"})


def _handler_raises(handler: ast.ExceptHandler) -> bool:
    """True when any statement in the handler body raises (re-raise or new error)."""
    return any(isinstance(node, ast.Raise) for node in ast.walk(handler))


def _handler_uses_bound_exception(handler: ast.ExceptHandler) -> bool:
    """True when the handler body references the caught exception by its bound name."""
    if handler.name is None:
        return False
    return any(
        isinstance(node, ast.Name) and node.id == handler.name for node in ast.walk(handler) if node is not handler
    )


def _handler_catches_broad(handler: ast.ExceptHandler) -> bool:
    """True for a bare ``except:`` or one naming Exception/BaseException (incl. tuples)."""
    if handler.type is None:
        return True
    types = handler.type.elts if isinstance(handler.type, ast.Tuple) else (handler.type,)
    names = {_dotted_name(item) for item in types}
    return bool(names & _BROAD_EXCEPTION_NAMES)


def _handler_body_is_noop(handler: ast.ExceptHandler) -> bool:
    """True when the handler body is only pass/continue/break or a constant expression."""
    for stmt in handler.body:
        if isinstance(stmt, (ast.Pass, ast.Continue, ast.Break)):
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant):
            continue
        return False
    return True


def _broad_suppress(call: ast.Call) -> bool:
    """True for ``contextlib.suppress()`` with no or broad exception arguments."""
    if _dotted_name(call.func) not in _SUPPRESS_NAMES:
        return False
    if not call.args:
        return True
    names = {_dotted_name(item) for item in call.args if isinstance(item, (ast.Name, ast.Attribute))}
    return bool(names & _BROAD_EXCEPTION_NAMES)


def scan_exception_swallow(
    source: str, rel_path: str = "<module>", *, tree: ast.AST | None = None
) -> tuple[dict[str, str | int], ...]:
    """Return deterministic high-confidence exception-swallow findings for one file.

    V1 rules (ES001-ES004) are static-only and apply to every tracked Python file.
    Findings are dicts with rule_id/path/line/symbol/detail for audit; ``symbol``
    is the owning node id: ``rel_path`` at module scope and
    ``rel_path::Outer::inner`` inside a class or function. ``tree`` reuses a parse.
    """
    parsed = tree if tree is not None else _parse_tree(source)
    if parsed is None:
        return ()

    findings: list[dict[str, str | int]] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.owner_stack: list[str] = [rel_path]

        @property
        def owner(self) -> str:
            return self.owner_stack[-1]

        def _add(self, rule_id: str, line: int, detail: str) -> None:
            findings.append(
                {
                    "rule_id": rule_id,
                    "path": rel_path,
                    "line": line,
                    "symbol": self.owner,
                    "detail": detail,
                }
            )

        def visit_ClassDef(self, node: ast.ClassDef) -> None:
            self.owner_stack.append(f"{self.owner}::{node.name}")
            self.generic_visit(node)
            self.owner_stack.pop()

        def _handle_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
            self.owner_stack.append(f"{self.owner}::{node.name}")
            self.generic_visit(node)
            self.owner_stack.pop()

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self._handle_func(node)

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self._handle_func(node)

        def visit_ExceptHandler(self, node: ast.ExceptHandler) -> None:
            if node.type is None and not _handler_raises(node):
                self._add("ES001", node.lineno, "Bare except: that never raises")
            elif _handler_catches_broad(node) and not _handler_raises(node) and not _handler_uses_bound_exception(node):
                caught = _dotted_name(node.type) if node.type is not None else ""
                self._add("ES002", node.lineno, f"Broad catch of {caught or 'Exception'} never re-raised")
            if _handler_body_is_noop(node) and not _handler_raises(node) and _handler_catches_broad(node):
                self._add("ES003", node.lineno, "Handler body does nothing (swallow-and-continue)")
            self.generic_visit(node)

        def visit_Call(self, node: ast.Call) -> None:
            if _broad_suppress(node):
                self._add("ES004", node.lineno, "contextlib.suppress of a broad exception")
            self.generic_visit(node)

    Visitor().visit(parsed)
    findings.sort(key=lambda item: (int(item["line"]), str(item["rule_id"]), str(item["symbol"])))
    return tuple(findings)


_Finding = dict[str, str | int]


def _findings_by_symbol(findings: tuple[_Finding, ...], rel_path: str) -> dict[str, list[_Finding]]:
    """Group findings by owning symbol, leaving module-level findings to the file aggregate."""
    by_owner: dict[str, list[_Finding]] = {}
    for item in findings:
        by_owner.setdefault(str(item["symbol"]), []).append(item)
    by_owner.pop(rel_path, None)
    return by_owner


def _locator_text(items: Iterable[_Finding]) -> str:
    return "; ".join(f"{item['path']}:{item['line']} {item['rule_id']}" for item in items)


def _exception_swallow_slices(
    source: str, tree: ast.AST | None, rel_path: str
) -> tuple[dict[str, float | str], dict[str, float | str]]:
    """Exception-swallow counts and locators, per file aggregate and owning symbol."""
    findings = scan_exception_swallow(source, rel_path, tree=tree)
    if not findings:
        return {}, {}
    counts: dict[str, float | str] = {rel_path: float(len(findings))}
    locators: dict[str, float | str] = {rel_path: _locator_text(findings)}
    for owner, items in _findings_by_symbol(findings, rel_path).items():
        counts[owner] = float(len(items))
        locators[owner] = _locator_text(items)
    return counts, locators


def count_exception_swallow(repo_root: Path, rel_paths: Iterable[str]) -> dict[str, float]:
    """Count exception-swallow findings per file aggregate and per owning symbol."""
    counts: dict[str, float] = {}
    for rel_path in rel_paths:
        source = (repo_root / rel_path).read_text(encoding="utf-8", errors="ignore")
        findings = scan_exception_swallow(source, rel_path)
        if not findings:
            continue
        counts[rel_path] = float(len(findings))
        for owner, items in _findings_by_symbol(findings, rel_path).items():
            counts[owner] = float(len(items))
    return counts


def locate_exception_swallow(repo_root: Path, rel_paths: Iterable[str]) -> dict[str, str]:
    """Return operator-checkable locators per file aggregate and per owning symbol."""
    locators: dict[str, str] = {}
    for rel_path in rel_paths:
        source = (repo_root / rel_path).read_text(encoding="utf-8", errors="ignore")
        findings = scan_exception_swallow(source, rel_path)
        if not findings:
            continue
        locators[rel_path] = _locator_text(findings)
        for owner, items in _findings_by_symbol(findings, rel_path).items():
            locators[owner] = _locator_text(items)
    return locators
