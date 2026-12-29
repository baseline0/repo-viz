"""Unit tests for scripts/dev/zero_caller_detector.py."""

from __future__ import annotations

import pathlib

from repo_viz.zero_caller_detector import scan_zero_callers


def test_scan_zero_callers_distinguishes_owner_justfile_from_callers(tmp_path: pathlib.Path) -> None:
    owner = tmp_path / "fleet-ops"
    (owner / ".git").mkdir(parents=True)
    (owner / "justfile").write_text("unused-recipe:\n    echo hi\nused-recipe:\n    echo ok\n", encoding="utf-8")

    sibling = tmp_path / "news"
    (sibling / ".git").mkdir(parents=True)
    (sibling / "README.md").write_text("Run `just used-recipe` daily.\n", encoding="utf-8")

    result = scan_zero_callers(
        root=tmp_path,
        candidates=["unused-recipe", "used-recipe"],
        owner_repo="fleet-ops",
    )
    assert result.zero_callers == ["unused-recipe"]
    assert result.referenced == {"used-recipe": ["news/README.md"]}
