"""Unit tests for repo_viz.tool_audit."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from repo_viz.tool_audit import (
    RepoReport,
    classify_repo,
    extract_search_tokens,
    is_fleet_infra_repo,
    render_tool_audit_table,
)


def test_classify_repo_marks_archive_merge_core_and_active() -> None:
    assert classify_repo(days_ago=90, loc=2000, caller_count=0) == "ARCHIVE?"
    assert classify_repo(days_ago=None, loc=2000, caller_count=0) == "ARCHIVE?"
    assert classify_repo(days_ago=10, loc=300, caller_count=1) == "MERGE?"
    assert classify_repo(days_ago=10, loc=1200, caller_count=2) == "CORE"
    assert classify_repo(days_ago=10, loc=1200, caller_count=1) == "ACTIVE"


def test_extract_search_tokens_reads_pyproject_scripts_and_ignores_short_names(monkeypatch) -> None:
    fake_toml = '[project]\nname = "tool-sample"\n[project.scripts]\ncli = "x:a"\nsample-run = "x:b"\n'
    monkeypatch.setattr(Path, "is_file", lambda self: self.name == "pyproject.toml")
    monkeypatch.setattr(Path, "read_text", lambda self, encoding="utf-8": fake_toml)

    tokens = extract_search_tokens(Path("/virtual/tool-sample"))

    assert {"tool-sample", "tool_sample", "sample-run"} <= tokens
    assert "cli" not in tokens


def test_render_tool_audit_table_formats_rows_and_caller_overflow() -> None:
    reports = [
        RepoReport(
            name="tool-alpha",
            last_commit="2027-01-01",
            days_ago=1,
            py_loc=1200,
            caller_count=5,
            callers=["a", "b", "c", "d", "e"],
            signal="CORE",
        ),
        RepoReport(
            name="tool-old",
            last_commit="2026-09-01",
            days_ago=123,
            py_loc=150,
            caller_count=0,
            callers=[],
            signal="ARCHIVE?",
        ),
    ]

    rendered = render_tool_audit_table(reports, title="Test Audit")

    assert "tool-alpha" in rendered
    assert "a, b, c, d (+1)" in rendered
    assert "tool-old" in rendered
    assert "ARCHIVE?" in rendered
    assert isinstance(MagicMock(), MagicMock)


def test_is_fleet_infra_repo_matches_fleet_infrastructure_and_portfolio_ops() -> None:
    assert is_fleet_infra_repo("fleet-ops") is True
    assert is_fleet_infra_repo("fleet-base") is True
    assert is_fleet_infra_repo("infrastructure") is True
    assert is_fleet_infra_repo("portfolio-ops") is True
    assert is_fleet_infra_repo("book-hinges") is False
    assert is_fleet_infra_repo("applications") is False
