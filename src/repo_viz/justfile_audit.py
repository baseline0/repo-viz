"""Read-only Justfile audit using `just --dump --dump-format json`."""

from __future__ import annotations

import json
import re
import subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LIFECYCLE_STAGES: tuple[str, ...] = (
    "plan",
    "execute",
    "verify",
    "review",
    "land",
    "cleanup",
    "observe",
)

STAGE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "plan": ("triage", "plan", "roadmap", "harvest", "backlog", "ingest", "refine", "scope"),
    "execute": ("dispatch", "drain", "run", "shift", "pulse", "implement", "start", "queue-run"),
    "verify": ("check", "test", "lint", "verify", "audit", "gate", "preflight", "ratchet", "type"),
    "review": ("review", "inbox", "approve", "reject", "defer", "close", "decide", "dossier"),
    "land": ("push", "merge", "sync", "pull", "land", "release", "deploy", "commit"),
    "cleanup": ("clean", "prune", "reap", "kill", "teardown", "remove", "quarantine", "sweep"),
    "observe": ("status", "health", "logs", "brief", "report", "monitor", "digest", "snapshot", "trace"),
}


@dataclass(frozen=True)
class RecipeRecord:
    """Normalized representation of a single recipe from `just --dump --dump-format json`."""

    name: str
    doc: str
    private: bool
    params: tuple[str, ...]
    normalized_body: str


def dump_justfile(repo_root: Path) -> dict[str, Any]:
    """Run `just --dump --dump-format json` in repo_root without mutating anything."""
    proc = subprocess.run(
        ["just", "--dump", "--dump-format", "json"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    loaded = json.loads(proc.stdout)
    if not isinstance(loaded, dict):
        raise ValueError("Expected JSON object from `just --dump --dump-format json`")
    return loaded


def _flatten_body(recipe: dict[str, Any]) -> str:
    parts: list[str] = []
    for line in recipe.get("body", []):
        if isinstance(line, str):
            parts.append(line)
        elif isinstance(line, list):
            parts.extend(str(tok) for tok in line)
    raw = " ".join(parts)
    raw = re.sub(r"#!/usr/bin/env\s+\S+|#!/bin/bash|set\s+-[a-z]+(?:\s+pipefail)?", " ", raw)
    raw = re.sub(
        r"\buv run\s+(?:fleet-ops|python3?\s+-m\s+fleet_ops\.cli\.app_factory)\b",
        "<fleet-cli>",
        raw,
    )
    raw = re.sub(r"\b(uv run|just -f \S+|python3? -m \S+)\b", "<runner>", raw)
    raw = re.sub(r"\{\{[^}]+\}\}|\['variable',\s*'[^']+'\]", "<arg>", raw)
    raw = re.sub(r"['\"]", "", raw)
    return re.sub(r"\s+", " ", raw).strip()


def extract_recipes(dump: dict[str, Any]) -> list[RecipeRecord]:
    """Extract sorted RecipeRecord entries from a `just --dump` JSON dict."""
    recipes_obj = dump.get("recipes", {})
    out: list[RecipeRecord] = []
    for name, data in sorted(recipes_obj.items()):
        if not isinstance(data, dict):
            continue
        params = tuple(str(p.get("name", "")) for p in data.get("parameters", []) if isinstance(p, dict))
        doc = str(data.get("doc") or "").strip()
        out.append(
            RecipeRecord(
                name=str(name),
                doc=doc,
                private=bool(data.get("private", False)),
                params=params,
                normalized_body=_flatten_body(data),
            )
        )
    return out


def _classify_stages(recipe: RecipeRecord) -> set[str]:
    haystack = f"{recipe.name} {recipe.doc}".lower()
    matched: set[str] = set()
    for stage, keywords in STAGE_KEYWORDS.items():
        if any(re.search(rf"\b{re.escape(kw)}|-{re.escape(kw)}|{re.escape(kw)}-", haystack) for kw in keywords):
            matched.add(stage)
    return matched


def audit_uniqueness(recipes: list[RecipeRecord]) -> dict[str, list[str]]:
    """Group recipes sharing the same normalized command body."""
    by_body: dict[str, list[str]] = defaultdict(list)
    for recipe in recipes:
        if recipe.normalized_body:
            by_body[recipe.normalized_body].append(recipe.name)
    return {body: names for body, names in by_body.items() if len(names) > 1}


def audit_naming_and_dry_run(recipes: list[RecipeRecord]) -> dict[str, list[str]]:
    """Check -apply vs parameter dry-run conventions and parameter case consistency."""
    apply_suffix_recipes = sorted(r.name for r in recipes if r.name.endswith("-apply"))
    mixed_dry_run: list[str] = []
    mixed_param_case: list[str] = []

    for recipe in recipes:
        param_names = [p for p in recipe.params if p]
        has_apply_param = any(p.upper() == "APPLY" for p in param_names)
        has_dry_param = any("dry" in p.lower() for p in param_names)
        if recipe.name.endswith("-apply") and (has_apply_param or has_dry_param):
            mixed_dry_run.append(f"{recipe.name}: suffix + param flag {param_names}")

        cases = {"upper" if p.isupper() else "lower" if p.islower() else "mixed" for p in param_names}
        if len(cases) > 1:
            mixed_param_case.append(f"{recipe.name}: {param_names}")

    return {
        "apply_suffix_count": [str(len(apply_suffix_recipes))],
        "mixed_dry_run_conventions": mixed_dry_run,
        "mixed_param_case": mixed_param_case,
    }


def audit_docstrings(recipes: list[RecipeRecord]) -> dict[str, list[str]]:
    """Flag missing, noise-only, or truncated public recipe docstrings."""
    missing: list[str] = []
    noise_or_truncated: list[str] = []

    for recipe in recipes:
        if recipe.private:
            continue
        if not recipe.doc:
            missing.append(recipe.name)
            continue
        if re.fullmatch(r"[-=_#*\s]{3,}", recipe.doc) or recipe.doc.startswith(("and ", "available:")):
            noise_or_truncated.append(f"{recipe.name}: {recipe.doc!r}")

    return {
        "missing_public_docs": missing,
        "noise_or_truncated_docs": noise_or_truncated,
    }


def audit_lifecycles(recipes: list[RecipeRecord]) -> dict[str, list[str]]:
    """Map public recipes onto lifecycle stages and surface empty stages."""
    public_recipes = [r for r in recipes if not r.private]
    stage_hits: dict[str, list[str]] = {stage: [] for stage in LIFECYCLE_STAGES}
    unmapped: list[str] = []

    for recipe in public_recipes:
        stages = _classify_stages(recipe)
        if not stages:
            unmapped.append(recipe.name)
        for stage in stages:
            stage_hits[stage].append(recipe.name)

    gaps = [stage for stage, hits in stage_hits.items() if not hits]
    return {
        "empty_stages": gaps,
        "stage_counts": [f"{stage}: {len(hits)}" for stage, hits in stage_hits.items()],
        "unmapped_public_count": [str(len(unmapped))],
    }


def prefix_clusters(recipes: list[RecipeRecord]) -> list[tuple[str, int]]:
    """Return top recipe prefix clusters with >= 3 recipes."""
    counts: Counter[str] = Counter()
    for recipe in recipes:
        counts[recipe.name.split("-", 1)[0]] += 1
    return [(k, v) for k, v in counts.most_common(12) if v >= 3]


def audit_justfile_dump(dump: dict[str, Any], *, repo_root: Path) -> dict[str, Any]:
    """Run all five Justfile audit passes on an in-memory `just --dump` dict."""
    recipes = extract_recipes(dump)
    uniqueness = audit_uniqueness(recipes)
    naming = audit_naming_and_dry_run(recipes)
    docs = audit_docstrings(recipes)
    lifecycle = audit_lifecycles(recipes)
    clusters = prefix_clusters(recipes)

    return {
        "repo_root": str(repo_root),
        "total_recipes": len(recipes),
        "public_recipes": sum(1 for r in recipes if not r.private),
        "private_recipes": sum(1 for r in recipes if r.private),
        "uniqueness_duplicates": [{"recipes": names, "normalized_body": body} for body, names in uniqueness.items()],
        "naming_and_dry_run": naming,
        "docstrings": docs,
        "lifecycle_coverage": lifecycle,
        "top_prefix_clusters": [{"prefix": k, "count": v} for k, v in clusters],
    }


def audit_justfile(repo_root: Path) -> dict[str, Any]:
    """Run a read-only Justfile audit against repo_root."""
    resolved = repo_root.resolve()
    return audit_justfile_dump(dump_justfile(resolved), repo_root=resolved)


def render_justfile_audit_markdown(report: dict[str, Any]) -> str:
    """Render a concise Markdown summary of a Justfile audit report."""
    lines = [
        f"# Justfile Audit: `{report['repo_root']}`",
        "",
        f"Total: **{report['total_recipes']}** (public={report['public_recipes']}, private={report['private_recipes']})",
        "",
        f"## Uniqueness Duplicates ({len(report['uniqueness_duplicates'])} groups)",
    ]
    for group in report["uniqueness_duplicates"]:
        lines.append(f"- {', '.join(group['recipes'])}")
    lines.extend(["", "## Naming & Dry-Run Consistency"])
    for key, vals in report["naming_and_dry_run"].items():
        lines.append(f"- `{key}`: {', '.join(vals) if vals else 'ok'}")
    lines.extend(["", "## Docstring Defects"])
    lines.append(f"- `missing_public_docs`: {len(report['docstrings']['missing_public_docs'])}")
    for item in report["docstrings"]["noise_or_truncated_docs"]:
        lines.append(f"- {item}")
    lines.extend(["", "## Lifecycle Coverage"])
    for line in report["lifecycle_coverage"]["stage_counts"]:
        lines.append(f"- {line}")
    empty = report["lifecycle_coverage"]["empty_stages"]
    lines.append(f"- `empty_stages`: {', '.join(empty) if empty else 'none'}")
    lines.append(f"- `unmapped_public_recipes`: {report['lifecycle_coverage']['unmapped_public_count'][0]}")
    lines.extend(["", "## Top Prefix Clusters"])
    for item in report["top_prefix_clusters"]:
        lines.append(f"- `{item['prefix']}-*`: {item['count']}")
    return "\n".join(lines) + "\n"
