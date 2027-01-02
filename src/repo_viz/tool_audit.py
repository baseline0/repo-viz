"""Score sibling repositories (e.g. tool-*) for archive and consolidation candidates."""

from __future__ import annotations

import re
import subprocess
import tomllib
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from rich.console import Console
from rich.table import Table

SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "dist",
        "build",
        ".tox",
        "_ARCHIVE",
        "THIRD_PARTY",
    }
)

SCAN_EXTS = frozenset({".py", ".toml", ".yaml", ".yml", ".json", ".sh", ".md", ".just"})
CODE_SCAN_EXTS = frozenset({".py", ".toml"})
SCAN_NAMES = frozenset({"justfile", "Justfile", "Makefile", "Dockerfile"})
CODE_SCAN_NAMES = frozenset({"justfile", "Justfile"})
FLEET_EXCLUDE_PREFIXES = ("fleet-",)
FLEET_EXCLUDE_NAMES = frozenset({"infrastructure", "portfolio-ops"})
MAX_SCAN_BYTES = 512_000

CommitReader = Callable[[Path], tuple[str, int | None]]


@dataclass(frozen=True)
class RepoReport:
    """Audit metrics and classification signal for one repository."""

    name: str
    last_commit: str
    days_ago: int | None
    py_loc: int
    caller_count: int
    callers: list[str]
    signal: str

    def to_dict(self) -> dict[str, object]:
        """Serialize the report to a JSON-compatible dictionary."""
        return asdict(self)


def get_last_commit(repo: Path, now: datetime | None = None) -> tuple[str, int | None]:
    """Return ``(YYYY-MM-DD, days_ago)`` for the latest git commit in ``repo``."""
    if not (repo / ".git").exists():
        return ("no-git", None)
    try:
        out = subprocess.check_output(
            ["git", "-C", str(repo), "log", "-1", "--format=%cI"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        if not out:
            return ("no-commits", None)
        dt = datetime.fromisoformat(out)
        ref_now = now or datetime.now(UTC)
        days = (ref_now - dt.astimezone(UTC)).days
        return (dt.strftime("%Y-%m-%d"), max(days, 0))
    except (subprocess.SubprocessError, ValueError, OSError):
        return ("git-err", None)


def count_python_loc(repo: Path) -> int:
    """Count non-blank, non-comment Python lines in ``repo``."""
    total = 0
    for path in repo.rglob("*.py"):
        if any(part in SKIP_DIRS for part in path.relative_to(repo).parts):
            continue
        try:
            with path.open("r", encoding="utf-8", errors="ignore") as handle:
                for line in handle:
                    stripped = line.strip()
                    if stripped and not stripped.startswith("#"):
                        total += 1
        except OSError:
            continue
    return total


def extract_search_tokens(repo: Path) -> set[str]:
    """Collect repo name, module name, and ``pyproject.toml`` package/script names."""
    tokens = {repo.name, repo.name.replace("-", "_")}
    pyproject = repo / "pyproject.toml"
    if pyproject.is_file():
        try:
            data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            project = data.get("project", {})
            if isinstance(project, dict):
                pkg_name = project.get("name")
                if isinstance(pkg_name, str) and pkg_name:
                    tokens.add(pkg_name)
                    tokens.add(pkg_name.replace("-", "_"))
                scripts = project.get("scripts", {})
                if isinstance(scripts, dict):
                    for script_name in scripts:
                        if isinstance(script_name, str) and len(script_name) >= 4:
                            tokens.add(script_name)
        except (OSError, tomllib.TOMLDecodeError):
            pass
    return tokens


def is_fleet_infra_repo(name: str) -> bool:
    """Return True if ``name`` is a fleet orchestration/registry repo rather than a product caller."""
    return name in FLEET_EXCLUDE_NAMES or name.startswith(FLEET_EXCLUDE_PREFIXES)


def find_cross_repo_callers(
    root: Path,
    target_repos: list[Path],
    *,
    exclude_fleet: bool = False,
    code_only: bool = False,
) -> dict[str, list[str]]:
    """Scan sibling directories in ``root`` for references to each target repo."""
    patterns = {
        repo.name: re.compile(r"\b(" + "|".join(re.escape(t) for t in sorted(extract_search_tokens(repo))) + r")\b")
        for repo in target_repos
    }
    callers: dict[str, set[str]] = {repo.name: set() for repo in target_repos}

    sibling_dirs = [
        p
        for p in sorted(root.iterdir())
        if p.is_dir()
        and p.name not in SKIP_DIRS
        and not p.name.startswith(".")
        and not (exclude_fleet and is_fleet_infra_repo(p.name))
    ]

    allowed_exts = CODE_SCAN_EXTS if code_only else SCAN_EXTS
    allowed_names = CODE_SCAN_NAMES if code_only else SCAN_NAMES

    for sibling in sibling_dirs:
        for file_path in sibling.rglob("*"):
            rel_parts = file_path.relative_to(sibling).parts
            if any(part in SKIP_DIRS for part in rel_parts):
                continue
            if file_path.suffix not in allowed_exts and file_path.name not in allowed_names:
                continue
            try:
                if not file_path.is_file() or file_path.stat().st_size > MAX_SCAN_BYTES:
                    continue
                content = file_path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue

            for target_name, regex in patterns.items():
                if target_name == sibling.name or sibling.name in callers[target_name]:
                    continue
                if regex.search(content):
                    callers[target_name].add(sibling.name)

    return {name: sorted(refs) for name, refs in callers.items()}


def classify_repo(
    days_ago: int | None,
    loc: int,
    caller_count: int,
    stale_days: int = 60,
    small_loc: int = 500,
) -> str:
    """Classify a repository as ``ARCHIVE?``, ``MERGE?``, ``CORE``, or ``ACTIVE``."""
    if (days_ago is None or days_ago >= stale_days) and caller_count == 0:
        return "ARCHIVE?"
    if loc <= small_loc and caller_count <= 1:
        return "MERGE?"
    if caller_count >= 2:
        return "CORE"
    return "ACTIVE"


def audit_tool_repos(
    root: Path,
    *,
    prefix: str = "tool-",
    stale_days: int = 60,
    small_loc: int = 500,
    exclude_fleet: bool = False,
    code_only: bool = False,
    commit_reader: CommitReader = get_last_commit,
) -> list[RepoReport]:
    """Score all directories under ``root`` matching ``prefix``."""
    resolved = root.expanduser().resolve()
    target_repos = sorted(p for p in resolved.iterdir() if p.is_dir() and p.name.startswith(prefix))
    if not target_repos:
        return []

    caller_map = find_cross_repo_callers(resolved, target_repos, exclude_fleet=exclude_fleet, code_only=code_only)
    reports: list[RepoReport] = []
    for repo in target_repos:
        last_commit, days_ago = commit_reader(repo)
        loc = count_python_loc(repo)
        callers = caller_map[repo.name]
        signal = classify_repo(days_ago, loc, len(callers), stale_days=stale_days, small_loc=small_loc)
        reports.append(
            RepoReport(
                name=repo.name,
                last_commit=last_commit,
                days_ago=days_ago,
                py_loc=loc,
                caller_count=len(callers),
                callers=callers,
                signal=signal,
            )
        )

    reports.sort(key=lambda r: (r.caller_count, -(r.days_ago if r.days_ago is not None else 9999), r.py_loc))
    return reports


def render_tool_audit_table(reports: list[RepoReport], title: str) -> str:
    """Render ``reports`` as a Rich table string."""
    table = Table(title=title)
    table.add_column("Repo", style="bold")
    table.add_column("Last Commit", justify="center")
    table.add_column("Age (d)", justify="right")
    table.add_column("Py LOC", justify="right")
    table.add_column("Callers", justify="right")
    table.add_column("Signal", justify="center")
    table.add_column("Referenced By")

    style_map = {
        "ARCHIVE?": "red",
        "MERGE?": "yellow",
        "CORE": "green",
        "ACTIVE": "cyan",
    }

    for report in reports:
        age_str = str(report.days_ago) if report.days_ago is not None else "-"
        refs_str = ", ".join(report.callers[:4]) + (f" (+{len(report.callers) - 4})" if len(report.callers) > 4 else "")
        table.add_row(
            report.name,
            report.last_commit,
            age_str,
            f"{report.py_loc:,}",
            str(report.caller_count),
            f"[{style_map[report.signal]}]{report.signal}[/]",
            refs_str or "-",
        )

    console = Console(record=True, width=120)
    console.print(table)
    return console.export_text()
