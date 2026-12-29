"""Zero-caller detector for justfile recipes across fleet repositories."""

from __future__ import annotations

import json
import pathlib
import re
import subprocess
from dataclasses import dataclass

import typer

app = typer.Typer(help="Detect zero-caller recipe names across fleet repositories.")

_DEFAULT_EXCLUDED_GLOBS = ("!.git", "!just/generated.just", "!*.lock", "!node_modules")


@dataclass(frozen=True)
class CallerScanResult:
    """Scan summary mapping candidate names to referencing repo-relative paths."""

    zero_callers: list[str]
    referenced: dict[str, list[str]]


def scan_zero_callers(
    *,
    root: pathlib.Path,
    candidates: list[str],
    owner_repo: str = "fleet-ops",
) -> CallerScanResult:
    """Scan git repositories under ``root`` for references to ``candidates``."""
    cleaned = [c.strip() for c in candidates if c.strip()]
    if not cleaned:
        return CallerScanResult(zero_callers=[], referenced={})

    pattern = re.compile(r"\b(?:" + "|".join(re.escape(c) for c in cleaned) + r")\b")
    word_patterns = {c: re.compile(rf"\b{re.escape(c)}\b") for c in cleaned}
    hits: dict[str, list[str]] = {c: [] for c in cleaned}

    repos = sorted(p for p in root.iterdir() if p.is_dir() and (p / ".git").exists())
    for repo in repos:
        cmd = ["rg", "-l", "--hidden"]
        for glob in _DEFAULT_EXCLUDED_GLOBS:
            cmd.extend(["--glob", glob])
        cmd.extend([pattern.pattern, str(repo)])
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            continue
        for file_str in proc.stdout.splitlines():
            fp = pathlib.Path(file_str)
            if fp.name == "justfile" and repo.name == owner_repo:
                continue
            try:
                text = fp.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            rel = str(fp.relative_to(root))
            for c, word_re in word_patterns.items():
                if word_re.search(text) and rel not in hits[c]:
                    hits[c].append(rel)

    zero = [c for c in cleaned if not hits[c]]
    referenced = {c: hits[c] for c in cleaned if hits[c]}
    return CallerScanResult(zero_callers=zero, referenced=referenced)


@app.command()
def scan(
    root: pathlib.Path = typer.Option(..., "--root", help="Fleet projects root directory."),
    candidates: list[str] = typer.Option(..., "--candidate", help="Candidate recipe name to check."),
    owner_repo: str = typer.Option(
        "fleet-ops", "--owner-repo", help="Repo whose top-level justfile defines candidates."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON instead of human-readable text."),
) -> None:
    """Report which candidate names have zero callers vs. live references."""
    result = scan_zero_callers(root=root, candidates=candidates, owner_repo=owner_repo)
    if json_output:
        typer.echo(json.dumps({"zero_callers": result.zero_callers, "referenced": result.referenced}, indent=2))
        return

    typer.echo(f"ZERO CALLERS ({len(result.zero_callers)}):")
    for name in result.zero_callers:
        typer.echo(f"  - {name}")
    typer.echo(f"\nHAS REFERENCES ({len(result.referenced)}):")
    for name, files in result.referenced.items():
        sample = ", ".join(files[:4]) + (f" (+{len(files) - 4} more)" if len(files) > 4 else "")
        typer.echo(f"  - {name}: {sample}")


if __name__ == "__main__":
    app()
