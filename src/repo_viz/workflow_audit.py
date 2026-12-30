"""Workflow audit: inventory paved-road CLIs, de facto callers, and structural drift.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| WORKFLOW_AUDIT_SCHEMA is versioned JSON schema identifier (repo-viz/workflow-audit@1) | workflow_audit.py:WORKFLOW_AUDIT_SCHEMA | test_models_forbid_extra_fields_and_emit_schema |
| PavedRoadCommand/DeFactoCaller/WorkflowFinding/WorkflowAuditReport are Pydantic v2 models (extra=forbid) for workflow-audit artifact | workflow_audit.py:PavedRoadCommand, DeFactoCaller, WorkflowFinding, WorkflowAuditReport | test_models_forbid_extra_fields_and_emit_schema |
| audit_workflow_files is pure in-memory analyzer over repo-relative file contents | workflow_audit.py:audit_workflow_files | test_detects_unpaved_workflow_and_split_brain, test_detects_orphan_paved_road_and_respects_test_refs |
| audit_workflows is filesystem entrypoint scanning a repository checkout | workflow_audit.py:audit_workflows | test_detects_role_drift_and_fragile_paved_road |
| render_workflow_audit_markdown produces concise Markdown summary for humans and PRs | workflow_audit.py:render_workflow_audit_markdown | test_render_markdown_and_cli_invocation |"""

from __future__ import annotations

import ast
import re
import tomllib
import xml.etree.ElementTree as ET
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from repo_viz.roles import NodeRole, function_role

WORKFLOW_AUDIT_SCHEMA = "repo-viz/workflow-audit@1"

FindingCategory = Literal[
    "unpaved_workflow",
    "orphan_paved_road",
    "split_brain_workflow",
    "role_drift",
    "fragile_paved_road",
]
Severity = Literal["high", "medium", "low"]

_JUST_RECIPE_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)(?:\s+[^:=]*)?:(?!=)")
_PYTHON_MOD_RE = re.compile(r"(?:^|\s)(?:uv\s+run\s+)?python3?\s+-m\s+([A-Za-z_][A-Za-z0-9_.]*)")
_SCRIPT_CALL_RE = re.compile(r"(?:^|[\s\"'])(\.?/?scripts/[A-Za-z0-9_./-]+\.(?:py|sh))\b")
_JUST_CALL_RE = re.compile(r"(?:^|\s)just\s+([A-Za-z_][A-Za-z0-9_-]*)")
_SYSTEMD_EXEC_RE = re.compile(r"^\s*Exec(?:Start|StartPre|StartPost|Reload)\s*=\s*(.+)$")
_READ_ONLY_NAME_PREFIXES = ("check", "validate", "audit", "inspect", "list", "summary", "review")
_MUTATING_CALL_NAMES = frozenset(
    {
        "write_text",
        "write_bytes",
        "unlink",
        "rmdir",
        "mkdir",
        "touch",
        "rmtree",
        "remove",
        "rename",
        "replace",
        "system",
        "Popen",
    }
)


class PavedRoadCommand(BaseModel):
    """A declared CLI entrypoint: either a Typer command or a console script."""

    model_config = ConfigDict(extra="forbid")

    name: str
    kind: Literal["typer_command", "console_script"]
    module: str
    function: str
    file_path: str
    line: int = 1
    has_dry_run: bool = False
    has_apply: bool = False
    has_json: bool = False
    has_timeout: bool = False
    callers: list[str] = Field(default_factory=list)
    inferred_role: str | None = None


class DeFactoCaller(BaseModel):
    """A workflow caller discovered in justfiles, CI, deploy units, or scripts."""

    model_config = ConfigDict(extra="forbid")

    caller_id: str
    kind: Literal["just", "ci", "deploy", "script"]
    name: str
    file_path: str
    line: int = 1
    invocations: list[str] = Field(default_factory=list)
    resolved_targets: list[str] = Field(default_factory=list)


class WorkflowFinding(BaseModel):
    """One structural or operational finding from the workflow audit."""

    model_config = ConfigDict(extra="forbid")

    category: FindingCategory
    severity: Severity
    subject: str
    file_path: str
    line: int = 1
    message: str
    recommendation: str
    details: dict[str, Any] = Field(default_factory=dict)


class WorkflowAuditReport(BaseModel):
    """Complete workflow-audit report conforming to ``repo-viz/workflow-audit@1``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_version: Literal["repo-viz/workflow-audit@1"] = Field(
        default=WORKFLOW_AUDIT_SCHEMA,
        alias="schema",
    )
    repo_name: str
    repo_root: str
    paved_roads: list[PavedRoadCommand] = Field(default_factory=list)
    callers: list[DeFactoCaller] = Field(default_factory=list)
    findings: list[WorkflowFinding] = Field(default_factory=list)
    counts: dict[str, int] = Field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the report using the canonical ``schema`` key."""
        return self.model_dump(mode="json", by_alias=True)


def _module_from_path(rel_path: str) -> str:
    """Convert a repo-relative Python file path to its dotted module name."""
    norm = rel_path.replace("\\", "/")
    if norm.startswith("src/"):
        norm = norm[len("src/") :]
    parts = norm.removesuffix(".py").split("/")
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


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


def _is_typer_command_decorator(dec: ast.expr) -> tuple[bool, str | None]:
    """Return ``(is_command, explicit_name)`` for a decorator expression."""
    if isinstance(dec, ast.Call):
        dotted = _dotted_expr(dec.func)
        if dotted.endswith(".command") or dotted == "command":
            explicit = _const_str(dec.args[0]) if dec.args else None
            for kw in dec.keywords:
                if kw.arg == "name":
                    explicit = _const_str(kw.value)
            return True, explicit
    elif isinstance(dec, ast.Attribute) and dec.attr == "command":
        return True, None
    return False, None


def _extract_option_flags(node: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, bool]:
    """Inspect Typer function parameters and defaults for safety/output flags."""
    has_dry_run = False
    has_apply = False
    has_json = False
    has_timeout = False

    all_args = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
    defaults: list[ast.expr | None] = [None] * (
        len(node.args.posonlyargs) + len(node.args.args) - len(node.args.defaults)
    )
    defaults.extend(node.args.defaults)
    defaults.extend(node.args.kw_defaults)

    for arg, default in zip(all_args, defaults, strict=False):
        name = arg.arg.lower()
        if name in {"dry_run", "dryrun"}:
            has_dry_run = True
        if name == "apply":
            has_apply = True
            has_dry_run = True
        if name in {"json_output", "json", "output_format", "format"}:
            has_json = True
        if "timeout" in name:
            has_timeout = True

        if default is None:
            continue
        if isinstance(default, ast.Name) and default.id == "JsonOption":
            has_json = True
        for sub in ast.walk(default):
            val = _const_str(sub)
            if not val:
                continue
            if val in {"--dry-run", "--apply"}:
                has_dry_run = True
            if val == "--apply":
                has_apply = True
            if val in {"--json", "--format"}:
                has_json = True
            if val.startswith("--timeout"):
                has_timeout = True

    return {
        "has_dry_run": has_dry_run,
        "has_apply": has_apply,
        "has_json": has_json,
        "has_timeout": has_timeout,
    }


def _has_mutating_side_effects(node: ast.AST) -> bool:
    """True when an AST subtree contains file/process mutation calls."""
    for child in ast.walk(node):
        if isinstance(child, ast.Call):
            dotted = _dotted_expr(child.func)
            leaf = dotted.split(".")[-1]
            if leaf in _MUTATING_CALL_NAMES or dotted in {"subprocess.run", "subprocess.call", "subprocess.Popen"}:
                return True
            if leaf == "open" and len(child.args) >= 2:
                mode = _const_str(child.args[1])
                if mode and any(ch in mode for ch in ("w", "a", "x", "+")):
                    return True
    return False


def _extract_typer_commands(
    files: Mapping[str, str],
) -> tuple[list[PavedRoadCommand], dict[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """Extract Typer ``@app.command()`` definitions from source Python files."""
    commands: list[PavedRoadCommand] = []
    fn_asts: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}

    for rel_path in sorted(files):
        if not rel_path.endswith(".py") or rel_path.startswith("tests/") or rel_path.startswith("scripts/"):
            continue
        source = files[rel_path]
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        module = _module_from_path(rel_path)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                is_cmd, explicit_name = _is_typer_command_decorator(dec)
                if not is_cmd:
                    continue
                cmd_name = explicit_name or node.name.replace("_", "-")
                flags = _extract_option_flags(node)
                role = function_role(node).value
                cmd = PavedRoadCommand(
                    name=cmd_name,
                    kind="typer_command",
                    module=module,
                    function=node.name,
                    file_path=rel_path,
                    line=node.lineno,
                    inferred_role=role,
                    has_dry_run=flags["has_dry_run"],
                    has_apply=flags["has_apply"],
                    has_json=flags["has_json"],
                    has_timeout=flags["has_timeout"],
                )
                commands.append(cmd)
                fn_asts[f"{module}:{node.name}"] = node
                break
    return commands, fn_asts


def _extract_console_scripts(files: Mapping[str, str]) -> list[PavedRoadCommand]:
    """Extract ``[project.scripts]`` entries from ``pyproject.toml``."""
    raw = files.get("pyproject.toml")
    if not raw:
        return []
    try:
        data = tomllib.loads(raw)
    except tomllib.TOMLDecodeError:
        return []
    scripts = data.get("project", {}).get("scripts", {})
    if not isinstance(scripts, dict):
        return []

    commands: list[PavedRoadCommand] = []
    for name, target in sorted(scripts.items()):
        if not isinstance(target, str):
            continue
        module, _, attr = target.partition(":")
        commands.append(
            PavedRoadCommand(
                name=str(name),
                kind="console_script",
                module=module.strip(),
                function=attr.strip() or "main",
                file_path="pyproject.toml",
                line=1,
            )
        )
    return commands


def _extract_invocations_from_lines(lines: list[str]) -> list[str]:
    """Extract normalized invocation strings from shell/recipe lines."""
    invocations: list[str] = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        invocations.append(line)
    return invocations


def _resolve_targets(
    invocations: list[str],
    console_scripts: set[str],
    typer_cmd_names: set[str],
) -> list[str]:
    """Map raw invocation lines to normalized target keys."""
    targets: list[str] = []
    for line in invocations:
        for match in _SCRIPT_CALL_RE.finditer(line):
            script_path = match.group(1).lstrip("./")
            targets.append(f"script:{script_path}")
        for match in _PYTHON_MOD_RE.finditer(line):
            targets.append(f"module:{match.group(1)}")
        for match in _JUST_CALL_RE.finditer(line):
            targets.append(f"just:{match.group(1)}")
        for script in console_scripts:
            pattern = re.compile(rf"(?:^|\s|/)(?:uv\s+run\s+)?{re.escape(script)}\s+([A-Za-z0-9_-]+)")
            for match in pattern.finditer(line):
                subcmd = match.group(1)
                if subcmd in typer_cmd_names:
                    targets.append(f"cmd:{subcmd}")
                else:
                    targets.append(f"script_cmd:{script}:{subcmd}")
    # Preserve order while deduplicating
    return list(dict.fromkeys(targets))


def _extract_just_callers(
    files: Mapping[str, str],
    console_scripts: set[str],
    typer_cmd_names: set[str],
) -> list[DeFactoCaller]:
    """Parse ``justfile`` and ``just/*.just`` recipes (excluding ``just/generated.just``)."""
    callers: list[DeFactoCaller] = []
    for rel_path in sorted(files):
        if rel_path != "justfile" and not (rel_path.startswith("just/") and rel_path.endswith(".just")):
            continue
        if rel_path == "just/generated.just":
            continue
        lines = files[rel_path].splitlines()
        current_name: str | None = None
        current_line = 1
        body: list[str] = []

        def _flush() -> None:
            if current_name is None:
                return
            invocations = _extract_invocations_from_lines(body)
            resolved = _resolve_targets(invocations, console_scripts, typer_cmd_names)
            callers.append(
                DeFactoCaller(
                    caller_id=f"just:{current_name}",
                    kind="just",
                    name=current_name,
                    file_path=rel_path,
                    line=current_line,
                    invocations=invocations,
                    resolved_targets=resolved,
                )
            )

        for idx, line in enumerate(lines, start=1):
            if line and not line[0].isspace() and not line.startswith("#") and not line.startswith("["):
                match = _JUST_RECIPE_RE.match(line)
                if match:
                    _flush()
                    current_name = match.group(1)
                    current_line = idx
                    body = []
                    continue
                _flush()
                current_name = None
                body = []
            elif current_name is not None:
                body.append(line)
        _flush()
    return callers


def _extract_ci_callers(
    files: Mapping[str, str],
    console_scripts: set[str],
    typer_cmd_names: set[str],
) -> list[DeFactoCaller]:
    """Parse ``.github/workflows/*.{yml,yaml}`` ``run:`` steps."""
    callers: list[DeFactoCaller] = []
    for rel_path in sorted(files):
        if not rel_path.startswith(".github/workflows/") or not rel_path.endswith((".yml", ".yaml")):
            continue
        try:
            data = yaml.safe_load(files[rel_path])
        except yaml.YAMLError:
            continue
        if not isinstance(data, dict):
            continue
        jobs = data.get("jobs")
        if not isinstance(jobs, dict):
            continue
        for job_id, job_body in jobs.items():
            if not isinstance(job_body, dict):
                continue
            steps = job_body.get("steps")
            if not isinstance(steps, list):
                continue
            for idx, step in enumerate(steps):
                if not isinstance(step, dict):
                    continue
                run_block = step.get("run")
                if not isinstance(run_block, str):
                    continue
                step_name = str(step.get("name") or f"{job_id}#step-{idx + 1}")
                invocations = _extract_invocations_from_lines(run_block.splitlines())
                resolved = _resolve_targets(invocations, console_scripts, typer_cmd_names)
                callers.append(
                    DeFactoCaller(
                        caller_id=f"ci:{rel_path}#{job_id}:{step_name}",
                        kind="ci",
                        name=step_name,
                        file_path=rel_path,
                        line=1,
                        invocations=invocations,
                        resolved_targets=resolved,
                    )
                )
    return callers


def _extract_deploy_callers(
    files: Mapping[str, str],
    console_scripts: set[str],
    typer_cmd_names: set[str],
) -> list[DeFactoCaller]:
    """Parse ``deploy/**/*.{plist,service}`` units."""
    callers: list[DeFactoCaller] = []
    for rel_path in sorted(files):
        if not rel_path.startswith("deploy/"):
            continue
        content = files[rel_path]
        invocations: list[str] = []
        if rel_path.endswith(".plist"):
            try:
                root = ET.fromstring(content)
                strings = [elem.text.strip() for elem in root.findall(".//array/string") if elem.text]
                if strings:
                    invocations.append(" ".join(strings))
            except ET.ParseError:
                pass
        elif rel_path.endswith(".service"):
            for line in content.splitlines():
                match = _SYSTEMD_EXEC_RE.match(line)
                if match:
                    invocations.append(match.group(1).strip())
        else:
            continue
        resolved = _resolve_targets(invocations, console_scripts, typer_cmd_names)
        callers.append(
            DeFactoCaller(
                caller_id=f"deploy:{rel_path}",
                kind="deploy",
                name=Path(rel_path).name,
                file_path=rel_path,
                line=1,
                invocations=invocations,
                resolved_targets=resolved,
            )
        )
    return callers


def _extract_script_callers(
    files: Mapping[str, str],
    console_scripts: set[str],
    typer_cmd_names: set[str],
) -> list[DeFactoCaller]:
    """Extract standalone ``scripts/**/*.{py,sh}`` files."""
    callers: list[DeFactoCaller] = []
    for rel_path in sorted(files):
        if not rel_path.startswith("scripts/") or not rel_path.endswith((".py", ".sh")):
            continue
        content = files[rel_path]
        invocations: list[str] = []
        if rel_path.endswith(".sh"):
            invocations = _extract_invocations_from_lines(content.splitlines())
        else:
            invocations = [f"python {rel_path}"]
        resolved = _resolve_targets(invocations, console_scripts, typer_cmd_names)
        if f"script:{rel_path}" not in resolved:
            resolved.insert(0, f"script:{rel_path}")
        callers.append(
            DeFactoCaller(
                caller_id=f"script:{rel_path}",
                kind="script",
                name=Path(rel_path).name,
                file_path=rel_path,
                line=1,
                invocations=invocations,
                resolved_targets=resolved,
            )
        )
    return callers


def _generated_recipe_map(files: Mapping[str, str]) -> dict[str, str]:
    """Map generated ``rv-*`` recipe names in ``just/generated.just`` to Typer command names."""
    raw = files.get("just/generated.just", "")
    mapping: dict[str, str] = {}
    current_recipe: str | None = None
    for line in raw.splitlines():
        if line and not line[0].isspace() and not line.startswith("#") and not line.startswith("["):
            match = _JUST_RECIPE_RE.match(line)
            current_recipe = match.group(1) if match else None
        elif current_recipe and line.strip():
            parts = line.strip().split()
            for idx, token in enumerate(parts):
                if token in {"repo-viz", "uv"}:
                    continue
                if idx > 0 and not token.startswith("-"):
                    mapping[current_recipe] = token
                    break
            current_recipe = None
    return mapping


def _test_referenced_commands(files: Mapping[str, str], typer_cmd_names: set[str]) -> dict[str, list[str]]:
    """Find Typer command names referenced in ``tests/``."""
    refs: dict[str, list[str]] = defaultdict(list)
    for rel_path in sorted(files):
        if not rel_path.startswith("tests/") or not rel_path.endswith(".py"):
            continue
        content = files[rel_path]
        for cmd_name in typer_cmd_names:
            if f'"{cmd_name}"' in content or f"'{cmd_name}'" in content:
                refs[cmd_name].append(f"test:{rel_path}")
    return refs


def audit_workflow_files(
    files: Mapping[str, str],
    repo_name: str = "repo",
    repo_root: str = ".",
) -> WorkflowAuditReport:
    """Analyze workflow paved roads, de facto callers, and findings from an in-memory file map."""
    typer_cmds, fn_asts = _extract_typer_commands(files)
    console_scripts = _extract_console_scripts(files)
    paved_roads = [*typer_cmds, *console_scripts]

    console_script_names = {c.name for c in console_scripts}
    typer_cmd_names = {c.name for c in typer_cmds}
    typer_modules = {c.module for c in typer_cmds} | {c.module for c in console_scripts}

    just_callers = _extract_just_callers(files, console_script_names, typer_cmd_names)
    ci_callers = _extract_ci_callers(files, console_script_names, typer_cmd_names)
    deploy_callers = _extract_deploy_callers(files, console_script_names, typer_cmd_names)
    script_callers = _extract_script_callers(files, console_script_names, typer_cmd_names)
    callers = [*just_callers, *ci_callers, *deploy_callers, *script_callers]

    generated_map = _generated_recipe_map(files)
    test_refs = _test_referenced_commands(files, typer_cmd_names)

    # Link callers to Typer commands (directly or via generated `just rv-*` recipes)
    cmd_by_name = {c.name: c for c in typer_cmds}
    for caller in callers:
        for target in caller.resolved_targets:
            if target.startswith("cmd:"):
                cmd_name = target[len("cmd:") :]
                if cmd_name in cmd_by_name and caller.caller_id not in cmd_by_name[cmd_name].callers:
                    cmd_by_name[cmd_name].callers.append(caller.caller_id)
            elif target.startswith("just:"):
                recipe_name = target[len("just:") :]
                mapped_cmd = generated_map.get(recipe_name)
                if mapped_cmd and mapped_cmd in cmd_by_name and caller.caller_id not in cmd_by_name[mapped_cmd].callers:
                    cmd_by_name[mapped_cmd].callers.append(caller.caller_id)

    findings: list[WorkflowFinding] = []

    # 1. unpaved_workflow: caller invokes scripts/*.py|.sh or python -m <mod> not exposed as Typer command
    for caller in callers:
        for target in caller.resolved_targets:
            if target.startswith("script:"):
                script_path = target[len("script:") :]
                findings.append(
                    WorkflowFinding(
                        category="unpaved_workflow",
                        severity="medium",
                        subject=script_path,
                        file_path=caller.file_path,
                        line=caller.line,
                        message=f"Caller {caller.caller_id} invokes unpaved script {script_path}",
                        recommendation=f"Expose {script_path} as a Typer @app.command() and invoke it via the CLI.",
                        details={"caller": caller.caller_id, "target": target},
                    )
                )
            elif target.startswith("module:"):
                mod = target[len("module:") :]
                if mod not in typer_modules:
                    findings.append(
                        WorkflowFinding(
                            category="unpaved_workflow",
                            severity="medium",
                            subject=mod,
                            file_path=caller.file_path,
                            line=caller.line,
                            message=f"Caller {caller.caller_id} invokes python -m {mod} which is not a declared CLI entrypoint",
                            recommendation=f"Route {mod} through a Typer @app.command() or declare it in [project.scripts].",
                            details={"caller": caller.caller_id, "target": target},
                        )
                    )

    # 2. orphan_paved_road: Typer command with 0 callers in just, CI, deploy, or tests
    for cmd in typer_cmds:
        all_refs = [*cmd.callers, *test_refs.get(cmd.name, [])]
        if not all_refs:
            findings.append(
                WorkflowFinding(
                    category="orphan_paved_road",
                    severity="low",
                    subject=cmd.name,
                    file_path=cmd.file_path,
                    line=cmd.line,
                    message=f"Typer command '{cmd.name}' has no callers in justfile, CI, deploy, or tests",
                    recommendation=f"Wire '{cmd.name}' into a workflow/test or deprecate and remove it.",
                    details={"module": cmd.module, "function": cmd.function},
                )
            )

    # 3. split_brain_workflow: multiple distinct entrypoints invoking the same target module/script
    target_to_entrypoints: dict[str, list[tuple[str, str, int]]] = defaultdict(list)
    for caller in callers:
        for target in caller.resolved_targets:
            if target.startswith(("script:", "module:")):
                target_to_entrypoints[target].append((caller.caller_id, caller.file_path, caller.line))
    for target, entrypoints in sorted(target_to_entrypoints.items()):
        distinct_ids = list(dict.fromkeys(ep[0] for ep in entrypoints))
        if len(distinct_ids) >= 2:
            _, first_file, first_line = entrypoints[0]
            findings.append(
                WorkflowFinding(
                    category="split_brain_workflow",
                    severity="high",
                    subject=target,
                    file_path=first_file,
                    line=first_line,
                    message=f"Target {target} is invoked by {len(distinct_ids)} distinct entrypoints: {', '.join(distinct_ids)}",
                    recommendation=f"Consolidate {target} behind a single paved-road Typer command.",
                    details={"entrypoints": distinct_ids, "target": target},
                )
            )

    # 4. role_drift: workflow side effects inconsistent with repo role from roles.py
    for cmd in typer_cmds:
        fn_node = fn_asts.get(f"{cmd.module}:{cmd.function}")
        if fn_node is None:
            continue
        role = cmd.inferred_role or NodeRole.ORCHESTRATOR.value
        is_read_only_name = cmd.name.startswith(_READ_ONLY_NAME_PREFIXES)
        mutates = _has_mutating_side_effects(fn_node)
        if role == NodeRole.PURE_HELPER.value:
            findings.append(
                WorkflowFinding(
                    category="role_drift",
                    severity="medium",
                    subject=cmd.name,
                    file_path=cmd.file_path,
                    line=cmd.line,
                    message=f"CLI command '{cmd.name}' is classified as {role} rather than boundary_adapter/orchestrator",
                    recommendation="Move pure computation into a helper module and keep CLI commands as boundary adapters.",
                    details={"role": role},
                )
            )
        elif is_read_only_name and mutates and not cmd.has_dry_run:
            findings.append(
                WorkflowFinding(
                    category="role_drift",
                    severity="high",
                    subject=cmd.name,
                    file_path=cmd.file_path,
                    line=cmd.line,
                    message=f"Read-only-named command '{cmd.name}' ({role}) performs mutating I/O without --dry-run/--apply",
                    recommendation="Add --dry-run/--apply guard or rename the command to reflect its mutation side effects.",
                    details={"role": role, "mutates": True},
                )
            )

    # 5. fragile_paved_road: high-fan-in Typer command lacking --dry-run or --json / receipt output
    for cmd in typer_cmds:
        fan_in = len(cmd.callers)
        if fan_in >= 2 and (not cmd.has_json or not cmd.has_dry_run):
            missing = []
            if not cmd.has_dry_run:
                missing.append("--dry-run/--apply")
            if not cmd.has_json:
                missing.append("--json")
            findings.append(
                WorkflowFinding(
                    category="fragile_paved_road",
                    severity="medium",
                    subject=cmd.name,
                    file_path=cmd.file_path,
                    line=cmd.line,
                    message=f"High-fan-in command '{cmd.name}' ({fan_in} callers) is missing {', '.join(missing)}",
                    recommendation=f"Add {', '.join(missing)} to '{cmd.name}' for safe, machine-readable automation.",
                    details={"fan_in": fan_in, "callers": cmd.callers, "missing": missing},
                )
            )

    counts = {
        "paved_roads": len(paved_roads),
        "typer_commands": len(typer_cmds),
        "console_scripts": len(console_scripts),
        "callers": len(callers),
        "findings": len(findings),
        "unpaved_workflow": sum(1 for f in findings if f.category == "unpaved_workflow"),
        "orphan_paved_road": sum(1 for f in findings if f.category == "orphan_paved_road"),
        "split_brain_workflow": sum(1 for f in findings if f.category == "split_brain_workflow"),
        "role_drift": sum(1 for f in findings if f.category == "role_drift"),
        "fragile_paved_road": sum(1 for f in findings if f.category == "fragile_paved_road"),
    }

    return WorkflowAuditReport(
        repo_name=repo_name,
        repo_root=repo_root,
        paved_roads=paved_roads,
        callers=callers,
        findings=findings,
        counts=counts,
    )


def _read_relevant_files(repo_root: Path) -> dict[str, str]:
    """Read workflow-relevant files from ``repo_root`` into a repo-relative mapping."""
    files: dict[str, str] = {}
    candidates: list[Path] = []

    for single in ("pyproject.toml", "justfile"):
        path = repo_root / single
        if path.is_file():
            candidates.append(path)

    for folder, patterns in (
        ("src", ("*.py",)),
        ("just", ("*.just",)),
        (".github/workflows", ("*.yml", "*.yaml")),
        ("deploy", ("*.plist", "*.service")),
        ("scripts", ("*.py", "*.sh")),
        ("tests", ("*.py",)),
    ):
        base = repo_root / folder
        if not base.is_dir():
            continue
        for pattern in patterns:
            candidates.extend(p for p in sorted(base.rglob(pattern)) if p.is_file())

    for path in candidates:
        if ".venv" in path.parts or ".git" in path.parts or "__pycache__" in path.parts:
            continue
        rel = path.relative_to(repo_root).as_posix()
        try:
            files[rel] = path.read_text(encoding="utf-8")
        except OSError:
            continue
    return files


def audit_workflows(repo_root: Path) -> WorkflowAuditReport:
    """Audit paved roads, de facto callers, and workflow drift in ``repo_root``."""
    resolved = repo_root.resolve()
    files = _read_relevant_files(resolved)
    return audit_workflow_files(files, repo_name=resolved.name, repo_root=str(resolved))


def render_workflow_audit_markdown(report: WorkflowAuditReport) -> str:
    """Render a ``WorkflowAuditReport`` as a concise Markdown report."""
    lines = [
        f"# Workflow Audit: {report.repo_name}",
        "",
        f"- **Schema**: `{report.schema_version}`",
        f"- **Paved roads**: {report.counts.get('paved_roads', len(report.paved_roads))} "
        f"({report.counts.get('typer_commands', 0)} Typer commands, "
        f"{report.counts.get('console_scripts', 0)} console scripts)",
        f"- **De facto callers**: {report.counts.get('callers', len(report.callers))}",
        f"- **Findings**: {report.counts.get('findings', len(report.findings))}",
        "",
    ]

    if report.findings:
        lines.extend(["## Findings", ""])
        for finding in report.findings:
            lines.append(
                f"- **[{finding.severity.upper()}] `{finding.category}`** "
                f"`{finding.subject}` ({finding.file_path}:{finding.line}): {finding.message}"
            )
        lines.append("")
    else:
        lines.extend(["## Findings", "", "No workflow findings detected.", ""])

    if report.paved_roads:
        lines.extend(["## Paved Roads", ""])
        for cmd in report.paved_roads:
            flags = [
                flag
                for flag, enabled in (
                    ("--dry-run", cmd.has_dry_run),
                    ("--json", cmd.has_json),
                    ("--timeout", cmd.has_timeout),
                )
                if enabled
            ]
            flag_str = ", ".join(flags) if flags else "none"
            lines.append(
                f"- `{cmd.name}` ({cmd.kind}, `{cmd.module}:{cmd.function}`, "
                f"flags: {flag_str}, callers: {len(cmd.callers)})"
            )
        lines.append("")

    return "\n".join(lines)


__all__ = [
    "WORKFLOW_AUDIT_SCHEMA",
    "DeFactoCaller",
    "PavedRoadCommand",
    "WorkflowAuditReport",
    "WorkflowFinding",
    "audit_workflow_files",
    "audit_workflows",
    "render_workflow_audit_markdown",
]
