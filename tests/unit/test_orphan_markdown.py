"""Unit tests for the orphan/snapshot markdown detector."""

from __future__ import annotations

from pathlib import Path

from repo_viz.orphan_markdown import scan_fleet_markdown, scan_repo_markdown


def test_scan_repo_markdown_flags_orphan_and_snapshot_while_respecting_exemptions(tmp_path: Path) -> None:
    repo = tmp_path / "sample-repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "README.md").write_text("# Sample\nSee [guide](docs/guide.md).\n", encoding="utf-8")
    (repo / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
    (repo / "docs" / "adr").mkdir(parents=True)
    (repo / "docs" / "adr" / "ADR-001-design.md").write_text("# ADR-001\n", encoding="utf-8")
    (repo / "docs" / "guide.md").write_text("# Guide\n", encoding="utf-8")
    (repo / "docs" / "reviews").mkdir(parents=True)
    (repo / "docs" / "reviews" / "LANE3_REVIEW.md").write_text(
        "# Review\n496 passed, 173 deselected in 5.38s\n", encoding="utf-8"
    )

    findings = scan_repo_markdown(repo)
    assert len(findings) == 1
    assert findings[0].path == "docs/reviews/LANE3_REVIEW.md"
    assert findings[0].orphan is True
    assert findings[0].snapshot_smell is True


def test_scan_fleet_markdown_scans_child_git_repos(tmp_path: Path) -> None:
    repo = tmp_path / "alpha"
    (repo / ".git").mkdir(parents=True)
    (repo / "OLD_SUMMARY.md").write_text("# Summary\n", encoding="utf-8")

    findings = scan_fleet_markdown(tmp_path)
    assert [(f.repo, f.path) for f in findings] == [("alpha", "OLD_SUMMARY.md")]
