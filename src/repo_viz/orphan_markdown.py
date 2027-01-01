"""Orphan and snapshot markdown detector for code-as-docs hygiene across fleet repositories."""

from __future__ import annotations

import json
import pathlib
import re
from dataclasses import asdict, dataclass

import typer

app = typer.Typer(help="Detect unreferenced or frozen-snapshot markdown files across fleet repositories.")

_EXEMPT_NAMES = frozenset(
    {
        "README.md",
        "CONTRIBUTING.md",
        "AGENTS.md",
        "CLAUDE.md",
        "STANDARDS.md",
        "ARCHITECTURE.md",
        "CHANGELOG.md",
        "LICENSE.md",
        "SECURITY.md",
        "SKILL.md",
        "ORGANIZATION.md",
    }
)
_SKIP_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "dist", "build", "__pycache__", ".pytest_cache"})
_EXEMPT_PREFIXES = ("docs/adr/", "docs/archive/", ".github/", "skills/", "papers/")
_SNAPSHOT_PATH_RE = re.compile(
    r"(?:^|/)(?:reviews|audits)/|(?:_REVIEW|_AUDIT|_SUMMARY|_REPORT|_STATUS|_PLAN)\.md$",
    re.IGNORECASE,
)
_FROZEN_TEST_RE = re.compile(r"\b\d+\s+passed\b.*\b(?:deselected|skipped|failed)\b|test session starts")
_TEXT_EXTS = frozenset({".py", ".md", ".yaml", ".yml", ".toml", ".json", ".sh", ".zsh", ".just", ".html", ".typ"})


@dataclass(frozen=True)
class MarkdownFinding:
    """One candidate stale/orphan markdown file in a repository."""

    repo: str
    path: str
    orphan: bool
    snapshot_smell: bool
    reasons: tuple[str, ...]


def _is_skipped(rel_parts: tuple[str, ...]) -> bool:
    return any(part in _SKIP_DIRS for part in rel_parts)


def scan_repo_markdown(repo_root: pathlib.Path) -> list[MarkdownFinding]:
    """Scan one git repository for unreferenced or frozen-snapshot markdown files."""
    candidates: list[tuple[pathlib.Path, str]] = []
    corpus: list[tuple[str, str]] = []

    for path in sorted(repo_root.rglob("*")):
        rel = path.relative_to(repo_root)
        if _is_skipped(rel.parts) or path.name.startswith(".env"):
            continue
        if path.suffix != ".md" and path.suffix not in _TEXT_EXTS and path.name != "justfile":
            continue
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        rel_posix = rel.as_posix()
        if path.suffix == ".md":
            is_exempt = path.name in _EXEMPT_NAMES or rel_posix.startswith(_EXEMPT_PREFIXES)
            if not is_exempt:
                candidates.append((path, rel_posix))
        if path.suffix in _TEXT_EXTS or path.name == "justfile":
            try:
                corpus.append((rel_posix, path.read_text(encoding="utf-8", errors="ignore")))
            except OSError:
                continue

    findings: list[MarkdownFinding] = []
    for path, rel_posix in candidates:
        name = path.name
        stem = path.stem
        referenced = any(
            other_rel != rel_posix and (rel_posix in text or name in text or (len(stem) >= 6 and stem in text))
            for other_rel, text in corpus
        )
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            content = ""

        reasons: list[str] = []
        if not referenced:
            reasons.append("orphan (0 inbound references)")
        smell = bool(_SNAPSHOT_PATH_RE.search(rel_posix) or _FROZEN_TEST_RE.search(content))
        if smell:
            reasons.append("snapshot/review smell")

        if reasons:
            findings.append(
                MarkdownFinding(
                    repo=repo_root.name,
                    path=rel_posix,
                    orphan=not referenced,
                    snapshot_smell=smell,
                    reasons=tuple(reasons),
                )
            )
    return findings


def scan_fleet_markdown(root: pathlib.Path) -> list[MarkdownFinding]:
    """Scan all git repositories directly under ``root``."""
    repos = sorted(p for p in root.iterdir() if p.is_dir() and (p / ".git").exists())
    all_findings: list[MarkdownFinding] = []
    for repo in repos:
        all_findings.extend(scan_repo_markdown(repo))
    return all_findings


@app.command()
def scan(
    root: pathlib.Path = typer.Option(..., "--root", help="Fleet projects root directory (or a single repo)."),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON instead of human-readable text."),
) -> None:
    """Report unreferenced or frozen-snapshot markdown files across repositories."""
    findings = scan_repo_markdown(root) if (root / ".git").exists() else scan_fleet_markdown(root)
    if json_output:
        typer.echo(json.dumps([asdict(f) for f in findings], indent=2))
        return

    orphans = [f for f in findings if f.orphan]
    both = [f for f in findings if f.orphan and f.snapshot_smell]
    typer.echo(f"Found {len(findings)} candidate(s) ({len(orphans)} orphan, {len(both)} orphan+snapshot):")
    by_repo: dict[str, list[MarkdownFinding]] = {}
    for f in findings:
        by_repo.setdefault(f.repo, []).append(f)
    for repo, items in sorted(by_repo.items()):
        typer.echo(f"  {repo} ({len(items)}):")
        for item in items:
            typer.echo(f"    - {item.path}  [{', '.join(item.reasons)}]")


if __name__ == "__main__":
    app()
