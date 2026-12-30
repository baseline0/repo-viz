"""Unit tests for optional Justfile evaluation in repo-viz."""

from __future__ import annotations

from pathlib import Path

from repo_viz.justfile_audit import audit_justfile_dump, render_justfile_audit_markdown


def test_audit_justfile_dump_detects_duplicates_naming_docs_and_lifecycles() -> None:
    dump = {
        "recipes": {
            "review-close": {
                "doc": "Close review item",
                "private": False,
                "parameters": [],
                "body": [["uv run cto review close"]],
            },
            "cto-review-close": {
                "doc": "",
                "private": False,
                "parameters": [],
                "body": [["uv run cto review close"]],
            },
            "fleet-pull-apply": {
                "doc": "--------",
                "private": False,
                "parameters": [{"name": "APPLY"}, {"name": "repo"}],
                "body": [["git pull"]],
            },
            "check": {
                "doc": "Run checks",
                "private": False,
                "parameters": [],
                "body": [["pytest"]],
            },
        }
    }

    report = audit_justfile_dump(dump, repo_root=Path("/tmp/fake-repo"))
    assert report["total_recipes"] == 4
    assert report["public_recipes"] == 4
    assert len(report["uniqueness_duplicates"]) == 1
    assert sorted(report["uniqueness_duplicates"][0]["recipes"]) == ["cto-review-close", "review-close"]
    assert report["naming_and_dry_run"]["mixed_dry_run_conventions"] == [
        "fleet-pull-apply: suffix + param flag ['APPLY', 'repo']"
    ]
    assert report["naming_and_dry_run"]["mixed_param_case"] == ["fleet-pull-apply: ['APPLY', 'repo']"]
    assert report["docstrings"]["missing_public_docs"] == ["cto-review-close"]
    assert report["docstrings"]["noise_or_truncated_docs"] == ["fleet-pull-apply: '--------'"]
    assert "plan" in report["lifecycle_coverage"]["empty_stages"]

    md = render_justfile_audit_markdown(report)
    assert "# Justfile Audit:" in md
    assert "cto-review-close, review-close" in md


def test_audit_justfile_dump_detects_semantic_fleet_cli_twins() -> None:
    dump = {
        "recipes": {
            "review-show": {
                "doc": "Show review",
                "private": False,
                "parameters": [{"name": "ID"}],
                "body": ["#!/bin/bash", "set -euo pipefail", 'uv run fleet-ops review show --work-item-id "{{ID}}"'],
            },
            "cto-review-show": {
                "doc": "Show review",
                "private": True,
                "parameters": [{"name": "work_item_id"}],
                "body": ["uv run python -m fleet_ops.cli.app_factory review show --work-item-id '{{ work_item_id }}'"],
            },
        }
    }
    report = audit_justfile_dump(dump, repo_root=Path("/tmp/fake-repo"))
    assert len(report["uniqueness_duplicates"]) == 1
    assert sorted(report["uniqueness_duplicates"][0]["recipes"]) == ["cto-review-show", "review-show"]
