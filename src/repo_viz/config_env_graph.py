"""Static config-target and env-var coupling analyzer.

## Specification Map

- ``CONFIG_ENV_GRAPH_SCHEMA`` — versioned JSON schema identifier (``repo-viz/config-env-graph@1``).
- ``ConfigTargetEdge`` / ``EnvVarRef`` / ``ShadowChain`` / ``ParseWarning`` — per-occurrence Pydantic
  v2 models (``extra="forbid"``) carrying structured paths/names and line numbers only.
- ``MultiWriterTarget`` / ``UnverifiedTarget`` / ``MultiScriptVar`` — deterministic findings.
- ``ConfigEnvGraphReport`` — report model with canonical ``schema`` alias and ``counts``.
- ``analyze_config_env_graph`` — filesystem entrypoint; walks a checkout, skips secret-bearing files
  and vendored directories, parses Python with ``ast`` (never importing target code) and shell/just
  files with bounded regexes.
- ``render_config_env_graph_d2`` — compact D2 diagram of scripts, targets, env vars and findings.
"""

from __future__ import annotations

import ast
import json
import os
import posixpath
import re
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

CONFIG_ENV_GRAPH_SCHEMA = "repo-viz/config-env-graph@1"

TargetRole = Literal["read", "write", "verify"]
EnvVarRole = Literal["read", "write", "scrub", "template_ref"]

_TARGET_SEGMENTS = (".config", ".local/share", ".fleet")
_HOST_PATH_RE = re.compile(r"(?:~|\$HOME|\$\{HOME\})/(?:\.config|\.local/share|\.fleet)(?:/[A-Za-z0-9._@%+-]+)*")
_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,}$")
_ENV_TEMPLATE_RE = re.compile(r"\{env:([A-Z][A-Z0-9_]{2,})\}")
_SHELL_BRACED_RE = re.compile(r"\$\{([A-Z][A-Z0-9_]{2,})\}")
_SHELL_BARE_RE = re.compile(r"(?<![A-Za-z0-9_{])\$([A-Z][A-Z0-9_]{2,})\b")
_SHELL_EXPORT_RE = re.compile(r"^(?:export\s+)?([A-Z][A-Z0-9_]{2,})\s*:?=")
_SHELL_UNSET_RE = re.compile(r"^unset\s+(.+)$")
_SHELL_ASSIGN_RE = re.compile(r"^(?:(?:export|local|readonly|declare)\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")
_SHELL_EXPANSION_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}|\$([A-Za-z_][A-Za-z0-9_]*)")
_KEY_SUFFIXES = ("_API_KEY", "_KEY", "_ENV", "_TOKEN")

_NOISE_ENV = frozenset({"PATH", "HOME", "USER", "PWD", "SHELL", "TERM", "PYTHONPATH", "TMPDIR"})
_VERIFIER_TOKENS = ("healthcheck", "audit", "verify", "check", "doctor")
_EXCLUDED_DIRS = frozenset({".git", ".venv", "__pycache__", "node_modules"})
_EXCLUDED_FILES = frozenset({"auth.json"})

_PY_WRITE_ATTRS = frozenset(
    {"write_text", "write_bytes", "touch", "mkdir", "unlink", "rmdir", "chmod", "lchmod", "rename", "replace"}
)
_PY_READ_ATTRS = frozenset(
    {"read_text", "read_bytes", "exists", "is_file", "is_dir", "stat", "iterdir", "glob", "rglob"}
)
_SHELL_MOVING_CMDS = frozenset({"mv", "cp", "install", "ln", "rsync"})
_SHELL_WRITE_CMDS = frozenset({"tee", "chmod", "mkdir", "touch", "rm", "truncate", "sed"})


class ConfigTargetEdge(BaseModel):
    """One script's access to a normalized host-config target."""

    model_config = ConfigDict(extra="forbid")

    target: str
    file_path: str
    line: int
    role: TargetRole


class EnvVarRef(BaseModel):
    """One script's reference to an environment variable name (never a value)."""

    model_config = ConfigDict(extra="forbid")

    env_var: str
    file_path: str
    line: int
    role: EnvVarRole
    precedence_group: str | None = None
    precedence_index: int | None = None


class ShadowChain(BaseModel):
    """An ordered fallback list where an earlier alias can shadow a later key."""

    model_config = ConfigDict(extra="forbid")

    group: str
    file_path: str
    line: int
    names: list[str]


class ParseWarning(BaseModel):
    """Structured record for a Python file that failed ``ast.parse``."""

    model_config = ConfigDict(extra="forbid")

    file_path: str
    line: int | None = None
    message: str


class MultiWriterTarget(BaseModel):
    """A host-config target written by two or more distinct scripts."""

    model_config = ConfigDict(extra="forbid")

    target: str
    writers: list[str]
    edges: list[ConfigTargetEdge] = Field(default_factory=list)


class UnverifiedTarget(BaseModel):
    """A host-config target with at least one writer and no verifier script."""

    model_config = ConfigDict(extra="forbid")

    target: str
    writers: list[str]
    verifiers: list[str] = Field(default_factory=list)


class MultiScriptVar(BaseModel):
    """An env var referenced by two or more distinct scripts."""

    model_config = ConfigDict(extra="forbid")

    env_var: str
    scripts: list[str]
    refs: list[EnvVarRef] = Field(default_factory=list)


class ConfigEnvGraphReport(BaseModel):
    """Complete static config-target and env-var coupling report."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_version: Literal["repo-viz/config-env-graph@1"] = Field(
        default=CONFIG_ENV_GRAPH_SCHEMA,
        alias="schema",
    )
    repo_name: str
    repo_root: str
    target_edges: list[ConfigTargetEdge] = Field(default_factory=list)
    env_var_refs: list[EnvVarRef] = Field(default_factory=list)
    multi_writer_targets: list[MultiWriterTarget] = Field(default_factory=list)
    unverified_targets: list[UnverifiedTarget] = Field(default_factory=list)
    shadow_chains: list[ShadowChain] = Field(default_factory=list)
    multi_script_vars: list[MultiScriptVar] = Field(default_factory=list)
    parse_warnings: list[ParseWarning] = Field(default_factory=list)
    counts: dict[str, int] = Field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the report using the canonical ``schema`` key."""
        return self.model_dump(mode="json", by_alias=True)


def _dotted_expr(expr: ast.expr) -> str:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        prefix = _dotted_expr(expr.value)
        return f"{prefix}.{expr.attr}" if prefix else expr.attr
    return ""


def _const_str(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _is_verifier_path(rel_path: str) -> bool:
    basename = posixpath.basename(rel_path).lower()
    return any(token in basename for token in _VERIFIER_TOKENS)


def _normalize_target(raw: str) -> str | None:
    text = raw.strip().replace("${HOME}", "~").replace("$HOME", "~")
    if not text.startswith("~/"):
        return None
    normalized = posixpath.normpath(text)
    if not normalized.startswith("~/"):
        return None
    return normalized


def _is_host_target(normalized: str) -> bool:
    return any(normalized == f"~/{segment}" or normalized.startswith(f"~/{segment}/") for segment in _TARGET_SEGMENTS)


def _path_chain(node: ast.AST) -> list[str] | None:
    """Flatten a ``Path.home() / ".config" / ...`` (or joinpath) chain into string parts."""
    if isinstance(node, ast.Call):
        dotted = _dotted_expr(node.func)
        if dotted in {"Path.home", "pathlib.Path.home"} and not node.args and not node.keywords:
            return ["~"]
        if isinstance(node.func, ast.Attribute) and node.func.attr == "joinpath":
            base = _path_chain(node.func.value)
            parts = [_const_str(arg) for arg in node.args]
            if base is not None and parts and all(part is not None for part in parts):
                return base + [part for part in parts if part is not None]
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = _path_chain(node.left)
        right = _path_chain(node.right)
        if left is not None and right is not None:
            return left + right
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    return None


def _target_from_chain(chain: list[str] | None) -> str | None:
    if not chain or chain[0] != "~":
        return None
    raw = "/".join(part.strip("/") for part in chain[1:] if part.strip("/"))
    if not raw:
        return None
    normalized = _normalize_target(f"~/{raw}")
    if normalized is None or not _is_host_target(normalized):
        return None
    return normalized


def _build_parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    return parents


def _iter_function_params(func: ast.FunctionDef | ast.AsyncFunctionDef) -> list[tuple[str, ast.AST | None]]:
    params: list[tuple[str, ast.AST | None]] = []
    seen: set[str] = set()
    positional: list[ast.arg] = list(getattr(func.args, "posonlyargs", []))
    positional.extend(func.args.args)
    defaults = list(func.args.defaults)
    default_offset = len(positional) - len(defaults)
    for index, arg in enumerate(positional):
        if arg.arg in seen:
            continue
        seen.add(arg.arg)
        default = defaults[index - default_offset] if index >= default_offset else None
        params.append((arg.arg, default))
    for index, arg in enumerate(func.args.kwonlyargs):
        if arg.arg in seen:
            continue
        seen.add(arg.arg)
        kw_default = func.args.kw_defaults[index] if index < len(func.args.kw_defaults) else None
        params.append((arg.arg, kw_default))
    for arg in (func.args.vararg, func.args.kwarg):
        if arg is not None and arg.arg not in seen:
            seen.add(arg.arg)
            params.append((arg.arg, None))
    return params


def _collect_py_functions(tree: ast.AST) -> dict[ast.AST, ast.FunctionDef | ast.AsyncFunctionDef]:
    funcs: dict[ast.AST, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs.setdefault(node, node)
    return funcs


def _enclosing_py_function(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> ast.AST | None:
    current: ast.AST | None = node
    while current is not None:
        parent = parents.get(current)
        if parent is None:
            return None
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return parent
        if isinstance(parent, ast.Module):
            return None
        current = parent
    return None


def _py_call_callee_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _py_call_param_map(call: ast.Call, param_names: list[str]) -> list[tuple[ast.AST, str | None]]:
    mapping: list[tuple[ast.AST, str | None]] = []
    for position, arg in enumerate(call.args):
        mapping.append((arg, param_names[position] if position < len(param_names) else None))
    for keyword in call.keywords:
        mapping.append((keyword.value, keyword.arg))
    return mapping


def _py_default_targets(
    default: ast.AST | None,
    name_targets: Callable[[str], set[str]],
) -> set[str]:
    if default is None:
        return set()
    if isinstance(default, ast.Name):
        return name_targets(default.id)
    if isinstance(default, ast.Call):
        dotted = _dotted_expr(default.func)
        if dotted in {"typer.Option", "typer.Argument"} and default.args:
            first = default.args[0]
            if isinstance(first, ast.Name):
                return name_targets(first.id)
    return set()


def _propagate_param_targets(
    tree: ast.AST,
    parents: dict[ast.AST, ast.AST],
    module_aliases: dict[str, list[tuple[str, int]]],
    external_aliases: dict[str, set[str]],
) -> dict[tuple[ast.AST, str], set[str]]:
    funcs = _collect_py_functions(tree)
    funcs_by_name: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for func in funcs.values():
        funcs_by_name.setdefault(func.name, func)

    def name_targets(name: str) -> set[str]:
        if name in module_aliases:
            return {target for target, _line in module_aliases[name]}
        return set(external_aliases.get(name, ()))

    param_targets: dict[tuple[ast.AST, str], set[str]] = defaultdict(set)

    for func in funcs.values():
        for pname, default in _iter_function_params(func):
            targets = _py_default_targets(default, name_targets)
            if targets:
                param_targets[(func, pname)] |= targets

    changed = True
    rounds = 0
    while changed and rounds < 20:
        changed = False
        rounds += 1
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            callee_name = _py_call_callee_name(node)
            callee = funcs_by_name.get(callee_name) if callee_name else None
            if callee is None:
                continue
            param_names = [p for p, _ in _iter_function_params(callee)]
            caller = _enclosing_py_function(node, parents)
            for arg, pname in _py_call_param_map(node, param_names):
                if pname is None:
                    continue
                arg_targets: set[str] = set()
                if isinstance(arg, ast.Name):
                    arg_targets |= name_targets(arg.id)
                    if not arg_targets and caller is not None:
                        arg_targets |= param_targets.get((caller, arg.id), set())
                if arg_targets:
                    key = (callee, pname)
                    before = len(param_targets[key])
                    param_targets[key] |= arg_targets
                    if len(param_targets[key]) != before:
                        changed = True
    return param_targets


def _param_target_edges(
    param_targets: dict[tuple[ast.AST, str], set[str]],
    is_verifier: bool,
    parents: dict[ast.AST, ast.AST],
    rel_path: str,
    add_edge: Callable[[str, int, TargetRole], None],
) -> None:
    for (func, pname), targets in param_targets.items():
        for t in targets:
            for node in ast.walk(func):
                if isinstance(node, ast.Name) and node.id == pname and isinstance(node.ctx, ast.Load):
                    role = "verify" if is_verifier else _classify_python_target(node, parents)
                    add_edge(t, node.lineno, role)


def _open_call_role(call: ast.Call, mode_index: int) -> TargetRole:
    mode = ""
    if len(call.args) > mode_index:
        mode = _const_str(call.args[mode_index]) or ""
    for keyword in call.keywords:
        if keyword.arg == "mode":
            mode = _const_str(keyword.value) or ""
    return "write" if any(flag in mode for flag in ("w", "a", "x", "+")) else "read"


def _call_role(call: ast.Call, target_node: ast.AST) -> TargetRole | None:
    dotted = _dotted_expr(call.func)
    leaf = dotted.rsplit(".", 1)[-1]
    if isinstance(call.func, ast.Attribute):
        attr = call.func.attr
        if attr in _PY_WRITE_ATTRS:
            if attr in {"rename", "replace"}:
                return "write" if call.args and target_node in set(ast.walk(call.args[-1])) else "read"
            return "write"
        if attr in _PY_READ_ATTRS:
            return "read"
        if attr == "open":
            return _open_call_role(call, 0)
    if leaf == "open":
        return _open_call_role(call, 1)
    if leaf in {"write_text", "write_bytes", "touch", "mkdir", "unlink", "rmdir", "chmod", "lchmod"}:
        return "write"
    if leaf in {"read_text", "read_bytes", "exists", "is_file", "is_dir", "stat", "iterdir"}:
        return "read"
    if leaf == "dump":
        return "write"
    if leaf == "load":
        return "read"
    if leaf in {"move", "copy", "copy2", "copyfile"}:
        return "write" if call.args and target_node in set(ast.walk(call.args[-1])) else "read"
    return None


def _classify_python_target(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> TargetRole:
    current = node
    for _ in range(60):
        parent = parents.get(current)
        if parent is None:
            break
        if isinstance(parent, ast.Call):
            role = _call_role(parent, node)
            if role is not None:
                return role
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
            break
        current = parent
    return "read"


def _collect_docstring_node_ids(tree: ast.AST) -> set[int]:
    """Collect ids of Expr nodes that are docstrings (first statement of Module/Function/Class bodies)."""
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", None)
            if not body:
                continue
            first = body[0]
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                ids.add(id(first))
                ids.add(id(first.value))
    return ids


def _collect_target_occurrences(
    tree: ast.AST,
    parents: dict[ast.AST, ast.AST],
    skip_ids: set[int] | None = None,
) -> list[tuple[ast.expr, str]]:
    occurrences: list[tuple[ast.expr, str]] = []
    for node in ast.walk(tree):
        if skip_ids is not None and id(node) in skip_ids:
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            for match in _HOST_PATH_RE.finditer(node.value):
                target = _normalize_target(match.group(0))
                if target is not None and _is_host_target(target):
                    occurrences.append((node, target))
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            parent = parents.get(node)
            if isinstance(parent, ast.BinOp) and isinstance(parent.op, ast.Div):
                continue
            target = _target_from_chain(_path_chain(node))
            if target is not None:
                occurrences.append((node, target))
    return occurrences


def _assignment_alias(
    node: ast.AST, parents: dict[ast.AST, ast.AST]
) -> tuple[str | None, ast.Assign | ast.AnnAssign | None]:
    current = node
    for _ in range(60):
        parent = parents.get(current)
        if parent is None:
            return None, None
        if isinstance(parent, (ast.Assign, ast.AnnAssign)) and getattr(parent, "value", None) is current:
            if isinstance(parent, ast.Assign) and len(parent.targets) == 1 and isinstance(parent.targets[0], ast.Name):
                return parent.targets[0].id, parent
            if isinstance(parent, ast.AnnAssign) and isinstance(parent.target, ast.Name):
                return parent.target.id, parent
            return None, None
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module, ast.stmt)):
            return None, None
        current = parent
    return None, None


def _emit_env_ref(refs: list[EnvVarRef], seen: set[tuple[Any, ...]], ref: EnvVarRef) -> None:
    if ref.env_var in _NOISE_ENV or not _ENV_NAME_RE.match(ref.env_var):
        return
    key = (
        ref.env_var,
        ref.file_path,
        ref.line,
        ref.role,
        ref.precedence_group,
        ref.precedence_index,
    )
    if key not in seen:
        seen.add(key)
        refs.append(ref)


def _scan_python_env(
    rel_path: str,
    tree: ast.AST,
    refs: list[EnvVarRef],
    shadow_chains: list[ShadowChain],
    seen: set[tuple[Any, ...]],
    skip_ids: set[int] | None = None,
) -> None:
    for node in ast.walk(tree):
        if skip_ids is not None and id(node) in skip_ids:
            continue
        if isinstance(node, ast.Subscript) and _dotted_expr(node.value) in {"os.environ", "environ"}:
            name = _const_str(node.slice)
            if name:
                if isinstance(node.ctx, ast.Store):
                    role: EnvVarRole = "write"
                elif isinstance(node.ctx, ast.Del):
                    role = "scrub"
                else:
                    role = "read"
                _emit_env_ref(refs, seen, EnvVarRef(env_var=name, file_path=rel_path, line=node.lineno, role=role))
        elif isinstance(node, ast.Call):
            dotted = _dotted_expr(node.func)
            if (
                dotted in {"os.environ.get", "environ.get", "os.getenv", "getenv"}
                or dotted.endswith(".get_process_env")
                or dotted == "get_process_env"
            ):
                name = _const_str(node.args[0]) if node.args else None
                if name:
                    _emit_env_ref(
                        refs, seen, EnvVarRef(env_var=name, file_path=rel_path, line=node.lineno, role="read")
                    )
            elif dotted in {"os.environ.pop", "environ.pop"}:
                name = _const_str(node.args[0]) if node.args else None
                if name:
                    _emit_env_ref(
                        refs, seen, EnvVarRef(env_var=name, file_path=rel_path, line=node.lineno, role="scrub")
                    )
            elif dotted in {"os.environ.setdefault", "environ.setdefault"}:
                name = _const_str(node.args[0]) if node.args else None
                if name:
                    _emit_env_ref(
                        refs, seen, EnvVarRef(env_var=name, file_path=rel_path, line=node.lineno, role="write")
                    )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            for match in _ENV_TEMPLATE_RE.finditer(node.value):
                _emit_env_ref(
                    refs,
                    seen,
                    EnvVarRef(
                        env_var=match.group(1),
                        file_path=rel_path,
                        line=node.lineno,
                        role="template_ref",
                    ),
                )
        elif isinstance(node, (ast.Tuple, ast.List)) and len(node.elts) >= 2:
            names = [_const_str(elt) for elt in node.elts]
            if not all(name is not None and _ENV_NAME_RE.match(name) for name in names):
                continue
            valid_names = [name for name in names if name is not None and name not in _NOISE_ENV]
            if len(valid_names) < 2:
                continue
            if not any(name.endswith(_KEY_SUFFIXES) for name in valid_names):
                continue
            group = f"{rel_path}:{node.lineno}"
            for index, name in enumerate(valid_names):
                _emit_env_ref(
                    refs,
                    seen,
                    EnvVarRef(
                        env_var=name,
                        file_path=rel_path,
                        line=node.lineno,
                        role="read",
                        precedence_group=group,
                        precedence_index=index,
                    ),
                )
            shadow_chains.append(ShadowChain(group=group, file_path=rel_path, line=node.lineno, names=valid_names))


def _scan_python_file(
    rel_path: str,
    source: str,
    external_aliases: dict[str, set[str]] | None = None,
) -> tuple[list[ConfigTargetEdge], list[EnvVarRef], list[ShadowChain], list[ParseWarning]]:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError) as exc:
        message = getattr(exc, "msg", None) or str(exc)
        line = getattr(exc, "lineno", None)
        return [], [], [], [ParseWarning(file_path=rel_path, line=line, message=f"{type(exc).__name__}: {message}")]

    parents = _build_parents(tree)
    is_verifier = _is_verifier_path(rel_path)
    docstring_ids = _collect_docstring_node_ids(tree)

    # Map alias variable -> (target, assignment line) and remember which occurrence nodes are consumed.
    aliases: dict[str, list[tuple[str, int]]] = defaultdict(list)
    consumed: set[int] = set()
    occurrences = _collect_target_occurrences(tree, parents, skip_ids=docstring_ids)
    for node, target in occurrences:
        alias, assign_node = _assignment_alias(node, parents)
        if alias is not None and assign_node is not None:
            aliases[alias].append((target, assign_node.lineno))
            consumed.add(id(node))

    edges: list[ConfigTargetEdge] = []
    edge_seen: set[tuple[str, str, int, str]] = set()

    def _add_edge(target: str, line: int, role: TargetRole) -> None:
        key = (target, rel_path, line, role)
        if key not in edge_seen:
            edge_seen.add(key)
            edges.append(ConfigTargetEdge(target=target, file_path=rel_path, line=line, role=role))

    for node, target in occurrences:
        if id(node) in consumed:
            continue
        role: TargetRole = "verify" if is_verifier else _classify_python_target(node, parents)
        _add_edge(target, node.lineno, role)

    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id in aliases:
            role = "verify" if is_verifier else _classify_python_target(node, parents)
            for target, _assign_line in aliases[node.id]:
                _add_edge(target, node.lineno, role)

    # Propagate module/imported path aliases through function defaults and helper call sites,
    # then emit edges wherever a parameter bound to a host target is loaded inside its function.
    param_targets = _propagate_param_targets(tree, parents, aliases, external_aliases or {})
    _param_target_edges(param_targets, is_verifier, parents, rel_path, _add_edge)

    env_refs: list[EnvVarRef] = []
    shadow_chains: list[ShadowChain] = []
    seen_env: set[tuple[Any, ...]] = set()
    _scan_python_env(rel_path, tree, env_refs, shadow_chains, seen_env, skip_ids=docstring_ids)
    return edges, env_refs, shadow_chains, []


def _shell_expand_value(value: str, env: dict[str, str]) -> str:
    """Expand $VAR, ${VAR}, ${VAR:-default} references in a shell string using env mapping."""

    def repl(match: re.Match[str]) -> str:
        if match.group(1) is not None:
            name = match.group(1)
            default = match.group(2)
            resolved = env.get(name)
            if resolved not in (None, ""):
                return resolved
            if default is not None:
                return default
            return ""
        name = match.group(3)
        resolved = env.get(name)
        if resolved not in (None, ""):
            return resolved
        return ""

    current = value
    for _ in range(10):
        new = _SHELL_EXPANSION_RE.sub(repl, current)
        if new == current:
            break
        current = new
    return current


def _shell_target_role_for_var(line: str, var_name: str, command: str) -> TargetRole:
    """Determine role for a variable reference based on command context."""
    if command in _SHELL_WRITE_CMDS:
        return "write"
    if command in _SHELL_MOVING_CMDS:
        tokens = line.strip().lstrip("@-").split()
        for index, token in enumerate(tokens):
            if var_name in token:
                return "write" if index > 1 else "read"
    return "read"


def _shell_target_role(line: str, match_start: int) -> TargetRole:
    prefix = line[:match_start]
    if re.search(r"(?<![0-9])>>?", prefix):
        return "write"
    tokens = line.strip().lstrip("@-").split()
    if not tokens:
        return "read"
    command = posixpath.basename(tokens[0])
    if command in {"sudo", "env"} and len(tokens) > 1:
        command = posixpath.basename(tokens[1])
    if command in _SHELL_WRITE_CMDS:
        return "write"
    if command in _SHELL_MOVING_CMDS:
        for index, token in enumerate(tokens):
            if _HOST_PATH_RE.search(token):
                return "write" if index > 1 else "read"
    return "read"


def _scan_shell_file(
    rel_path: str,
    text: str,
) -> tuple[list[ConfigTargetEdge], list[EnvVarRef], list[ShadowChain]]:
    is_verifier = _is_verifier_path(rel_path)
    edges: list[ConfigTargetEdge] = []
    edge_seen: set[tuple[str, str, int, str]] = set()
    env_refs: list[EnvVarRef] = []
    seen_env: set[tuple[Any, ...]] = set()

    # Pass 1: collect raw variable assignments.
    raw_vars: dict[str, str] = {}
    var_lines: dict[str, int] = {}
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        assign_match = _SHELL_ASSIGN_RE.match(line)
        if assign_match:
            name = assign_match.group(1)
            value = assign_match.group(2).strip()
            if (value.startswith('"') and value.endswith('"')) or (value.startswith("'") and value.endswith("'")):
                value = value[1:-1]
            raw_vars[name] = value
            var_lines[name] = lineno

    # Pass 2: iteratively expand variable values until stable.
    # Expansion uses only already-expanded variables, so self-referential
    # defaults (e.g. ``VAR="${VAR:-...}"``) do not compound the string.
    env: dict[str, str] = {"HOME": "~"}
    for _ in range(5):
        new_env = {name: _shell_expand_value(value, env) for name, value in raw_vars.items()}
        updated = {"HOME": "~", **new_env}
        if updated == env:
            break
        env = updated

    # Identify which resolved variables point to host targets.
    var_targets: dict[str, str] = {}
    for name, value in env.items():
        for match in _HOST_PATH_RE.finditer(value):
            target = _normalize_target(match.group(0))
            if target is not None and _is_host_target(target):
                var_targets[name] = target
                break

    # Emit read edges at assignment lines for vars that resolve to host targets.
    for name, target in var_targets.items():
        if name in var_lines:
            key = (target, rel_path, var_lines[name], "read")
            if key not in edge_seen:
                edge_seen.add(key)
                edges.append(ConfigTargetEdge(target=target, file_path=rel_path, line=var_lines[name], role="read"))

    # Pass 3: scan lines for host path literals, env var refs, and variable-target references.
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        # Host path literals (existing logic)
        for match in _HOST_PATH_RE.finditer(line):
            target = _normalize_target(match.group(0))
            if target is None or not _is_host_target(target):
                continue
            role: TargetRole = "verify" if is_verifier else _shell_target_role(line, match.start())
            key = (target, rel_path, lineno, role)
            if key not in edge_seen:
                edge_seen.add(key)
                edges.append(ConfigTargetEdge(target=target, file_path=rel_path, line=lineno, role=role))

        # Variable references that resolve to host targets
        for match in _SHELL_EXPANSION_RE.finditer(line):
            var_name = match.group(1) or match.group(3)
            if var_name in var_targets:
                target = var_targets[var_name]
                tokens = line.strip().lstrip("@-").split()
                command = posixpath.basename(tokens[0]) if tokens else ""
                if command in {"sudo", "env"} and len(tokens) > 1:
                    command = posixpath.basename(tokens[1])
                role = "verify" if is_verifier else _shell_target_role_for_var(line, var_name, command)
                key = (target, rel_path, lineno, role)
                if key not in edge_seen:
                    edge_seen.add(key)
                    edges.append(ConfigTargetEdge(target=target, file_path=rel_path, line=lineno, role=role))

        export_match = _SHELL_EXPORT_RE.match(line)
        if export_match:
            _emit_env_ref(
                env_refs,
                seen_env,
                EnvVarRef(env_var=export_match.group(1), file_path=rel_path, line=lineno, role="write"),
            )

        unset_match = _SHELL_UNSET_RE.match(line)
        if unset_match:
            for token in unset_match.group(1).split():
                name = token.strip("\"'")
                _emit_env_ref(
                    env_refs,
                    seen_env,
                    EnvVarRef(env_var=name, file_path=rel_path, line=lineno, role="scrub"),
                )

        for match in _SHELL_BRACED_RE.finditer(line):
            _emit_env_ref(
                env_refs,
                seen_env,
                EnvVarRef(env_var=match.group(1), file_path=rel_path, line=lineno, role="read"),
            )
        for match in _SHELL_BARE_RE.finditer(line):
            _emit_env_ref(
                env_refs,
                seen_env,
                EnvVarRef(env_var=match.group(1), file_path=rel_path, line=lineno, role="read"),
            )

    return edges, env_refs, []


def _is_excluded_file(name: str) -> bool:
    if name in _EXCLUDED_FILES:
        return True
    return name == ".env" or name.startswith(".env.") or name.endswith(".env")


def _iter_scan_files(repo_root: Path) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = sorted(name for name in dirnames if name not in _EXCLUDED_DIRS)
        base = Path(dirpath)
        for filename in sorted(filenames):
            if _is_excluded_file(filename):
                continue
            path = base / filename
            if path.is_symlink() or not path.is_file():
                continue
            rel = path.relative_to(repo_root).as_posix()
            if filename == "justfile" or (rel.startswith("just/") and filename.endswith(".just")):
                found.append((rel, "shell"))
            elif filename.endswith(".py"):
                found.append((rel, "python"))
            elif filename.endswith((".sh", ".zsh")):
                found.append((rel, "shell"))
    return found


def _target_kind(target: str) -> str:
    """Classify a host target as config (user-tweakable) or state (runtime artifacts)."""
    if (
        target in {"~/.config", "~/.local/share"}
        or target.startswith("~/.config/")
        or target.startswith("~/.local/share/")
    ):
        return "config"
    return "state"


def _collapse_directory_prefixes(targets: set[str]) -> set[str]:
    """Drop directory targets that are strict path prefixes of a more specific file target."""
    ordered = sorted(targets, key=len, reverse=True)
    kept: set[str] = set()
    for target in ordered:
        prefix = target.rstrip("/")
        if any(other != target and other.startswith(prefix + "/") for other in ordered):
            continue
        kept.add(target)
    return kept


def _collect_module_aliases(repo_root: Path, python_rels: list[str]) -> dict[str, dict[str, set[str]]]:
    """Collect host-path aliases exported by each python module: {module_name: {alias: targets}}."""
    module_aliases: dict[str, dict[str, set[str]]] = {}
    for rel_path in python_rels:
        try:
            source = (repo_root / rel_path).read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source)
        except (OSError, SyntaxError, ValueError):
            continue
        parents = _build_parents(tree)
        docstring_ids = _collect_docstring_node_ids(tree)
        aliases: dict[str, set[str]] = defaultdict(set)
        for node, target in _collect_target_occurrences(tree, parents, skip_ids=docstring_ids):
            alias, _assign_node = _assignment_alias(node, parents)
            if alias is not None:
                aliases[alias].add(target)
        if aliases:
            module_aliases[Path(rel_path).stem] = {name: set(targets) for name, targets in aliases.items()}
    return module_aliases


def _external_aliases_for(tree: ast.AST, module_aliases: dict[str, dict[str, set[str]]]) -> dict[str, set[str]]:
    """Map imported names to their source module's host-path aliases."""
    external: dict[str, set[str]] = defaultdict(set)
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or not node.module:
            continue
        source_aliases = module_aliases.get(node.module)
        if not source_aliases:
            continue
        for alias in node.names:
            if alias.name in source_aliases:
                external[alias.asname or alias.name] |= set(source_aliases[alias.name])
    return dict(external)


def analyze_config_env_graph(repo_root: Path, include_state: bool = False) -> ConfigEnvGraphReport:
    """Scan ``repo_root`` statically for host-config contention and env-var coupling."""
    resolved = repo_root.resolve()
    target_edges: list[ConfigTargetEdge] = []
    env_refs: list[EnvVarRef] = []
    shadow_chains: list[ShadowChain] = []
    parse_warnings: list[ParseWarning] = []

    files = _iter_scan_files(resolved)
    python_rels = [rel for rel, kind in files if kind == "python"]
    module_aliases = _collect_module_aliases(resolved, python_rels)

    for rel_path, kind in files:
        try:
            source = (resolved / rel_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if kind == "python":
            external_aliases: dict[str, set[str]] = {}
            try:
                tree = ast.parse(source)
                external_aliases = _external_aliases_for(tree, module_aliases)
            except (SyntaxError, ValueError):
                pass
            edges, refs, shadows, warnings = _scan_python_file(rel_path, source, external_aliases)
            target_edges.extend(edges)
            env_refs.extend(refs)
            shadow_chains.extend(shadows)
            parse_warnings.extend(warnings)
        else:
            edges, refs, shadows = _scan_shell_file(rel_path, source)
            target_edges.extend(edges)
            env_refs.extend(refs)
            shadow_chains.extend(shadows)

    target_edges.sort(key=lambda e: (e.target, e.file_path, e.line, e.role))
    env_refs.sort(key=lambda r: (r.env_var, r.file_path, r.line, r.role, r.precedence_index or 0))
    shadow_chains.sort(key=lambda c: (c.file_path, c.line, c.group))
    parse_warnings.sort(key=lambda w: (w.file_path, w.line or 0, w.message))

    edges_by_target: dict[str, list[ConfigTargetEdge]] = defaultdict(list)
    for edge in target_edges:
        edges_by_target[edge.target].append(edge)

    finding_targets = {t for t in edges_by_target if include_state or _target_kind(t) == "config"}
    collapsed_targets = _collapse_directory_prefixes(finding_targets)

    multi_writer_targets: list[MultiWriterTarget] = []
    unverified_targets: list[UnverifiedTarget] = []
    for target in sorted(edges_by_target):
        if target not in collapsed_targets:
            continue
        group_edges = edges_by_target[target]
        writers = sorted({edge.file_path for edge in group_edges if edge.role == "write"})
        verifiers = sorted({edge.file_path for edge in group_edges if edge.role == "verify"})
        if len(writers) >= 2:
            multi_writer_targets.append(MultiWriterTarget(target=target, writers=writers, edges=group_edges))
        if writers and not verifiers:
            unverified_targets.append(UnverifiedTarget(target=target, writers=writers, verifiers=verifiers))

    refs_by_var: dict[str, list[EnvVarRef]] = defaultdict(list)
    for ref in env_refs:
        refs_by_var[ref.env_var].append(ref)
    multi_script_vars: list[MultiScriptVar] = []
    for env_var in sorted(refs_by_var):
        group_refs = refs_by_var[env_var]
        scripts = sorted({ref.file_path for ref in group_refs})
        if len(scripts) >= 2:
            multi_script_vars.append(MultiScriptVar(env_var=env_var, scripts=scripts, refs=group_refs))

    counts = {
        "targets": len(edges_by_target),
        "target_edges": len(target_edges),
        "env_vars": len(refs_by_var),
        "env_var_refs": len(env_refs),
        "multi_writer_targets": len(multi_writer_targets),
        "unverified_targets": len(unverified_targets),
        "shadow_chains": len(shadow_chains),
        "multi_script_vars": len(multi_script_vars),
        "parse_warnings": len(parse_warnings),
    }

    return ConfigEnvGraphReport(
        repo_name=resolved.name,
        repo_root=str(resolved),
        target_edges=target_edges,
        env_var_refs=env_refs,
        multi_writer_targets=multi_writer_targets,
        unverified_targets=unverified_targets,
        shadow_chains=shadow_chains,
        multi_script_vars=multi_script_vars,
        parse_warnings=parse_warnings,
        counts=counts,
    )


def _d2_key(value: str) -> str:
    return json.dumps(value)


def render_config_env_graph_d2(report: ConfigEnvGraphReport) -> str:
    """Render a compact D2 diagram of scripts, host targets, env vars and findings."""
    lines: list[str] = ["direction: right", "", f"repo: {_d2_key(report.repo_name)}", ""]

    target_names = sorted({edge.target for edge in report.target_edges})
    script_names = sorted(
        {edge.file_path for edge in report.target_edges} | {ref.file_path for ref in report.env_var_refs}
    )
    env_names = sorted({ref.env_var for ref in report.env_var_refs})

    if target_names:
        lines.append("targets: {")
        for target in target_names:
            lines.append(f"  {_d2_key(target)}: {{ label: {_d2_key(target)} }}")
        lines.append("}")
        lines.append("")
    if script_names:
        lines.append("scripts: {")
        for script in script_names:
            lines.append(f"  {_d2_key(script)}: {{ label: {_d2_key(script)} }}")
        lines.append("}")
        lines.append("")
    if env_names:
        lines.append("env_vars: {")
        for env_var in env_names:
            lines.append(f"  {_d2_key(env_var)}: {{ label: {_d2_key(env_var)} }}")
        lines.append("}")
        lines.append("")

    for edge in report.target_edges:
        label = f"{edge.role} L{edge.line}"
        lines.append(f"scripts.{_d2_key(edge.file_path)} -> targets.{_d2_key(edge.target)}: {_d2_key(label)}")
    for ref in report.env_var_refs:
        label = f"{ref.role} L{ref.line}"
        if ref.precedence_group is not None and ref.precedence_index is not None:
            label = f"{label} precedence {ref.precedence_group}#{ref.precedence_index}"
        lines.append(f"scripts.{_d2_key(ref.file_path)} -> env_vars.{_d2_key(ref.env_var)}: {_d2_key(label)}")
    for chain in report.shadow_chains:
        for earlier, later in zip(chain.names, chain.names[1:], strict=False):
            lines.append(
                f"env_vars.{_d2_key(earlier)} -> env_vars.{_d2_key(later)}: {_d2_key(f'shadow fallback L{chain.line}')}"
            )

    findings_lines: list[str] = []
    if report.multi_writer_targets:
        findings_lines.append("  multi_writer_targets: {")
        for finding in report.multi_writer_targets:
            writers = ", ".join(finding.writers)
            findings_lines.append(f"    {_d2_key(finding.target)}: {_d2_key(f'written by {writers}')}")
        findings_lines.append("  }")
    if report.unverified_targets:
        findings_lines.append("  unverified_targets: {")
        for finding in report.unverified_targets:
            findings_lines.append(f"    {_d2_key(finding.target)}: {_d2_key('no verifier')}")
        findings_lines.append("  }")
    if report.shadow_chains:
        findings_lines.append("  shadow_chains: {")
        for chain in report.shadow_chains:
            names = " > ".join(chain.names)
            findings_lines.append(f"    {_d2_key(chain.group)}: {_d2_key(names)}")
        findings_lines.append("  }")
    if report.multi_script_vars:
        findings_lines.append("  multi_script_vars: {")
        for finding in report.multi_script_vars:
            scripts = ", ".join(finding.scripts)
            findings_lines.append(f"    {_d2_key(finding.env_var)}: {_d2_key(f'referenced by {scripts}')}")
        findings_lines.append("  }")
    if report.parse_warnings:
        findings_lines.append("  parse_warnings: {")
        for warning in report.parse_warnings:
            location = f"{warning.file_path}:{warning.line or 0}"
            findings_lines.append(f"    {_d2_key(location)}: {_d2_key(warning.message)}")
        findings_lines.append("  }")
    if findings_lines:
        lines.append("")
        lines.append("findings: {")
        lines.extend(findings_lines)
        lines.append("}")
    return "\n".join(lines) + "\n"


__all__ = [
    "CONFIG_ENV_GRAPH_SCHEMA",
    "ConfigEnvGraphReport",
    "ConfigTargetEdge",
    "EnvVarRef",
    "MultiScriptVar",
    "MultiWriterTarget",
    "ParseWarning",
    "ShadowChain",
    "UnverifiedTarget",
    "analyze_config_env_graph",
    "render_config_env_graph_d2",
]
