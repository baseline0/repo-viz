"""The assess command wires compact output and the cache through its flags."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from typer.testing import CliRunner

from repo_viz.cli import app


def _committed_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "demo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "core.py").write_text(
        "def f(a):\n    if a:\n        return 1\n    return 0\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(
        ["git", "-c", "user.email=test@example.com", "-c", "user.name=test", "commit", "-qm", "init"],
        cwd=repo,
        check=True,
    )
    return repo


def test_assess_summary_only_and_top_flags(tmp_path: Path) -> None:
    repo = _committed_repo(tmp_path)
    runner = CliRunner()
    cache = tmp_path / "cache"

    summary = runner.invoke(app, ["assess", "--repo", str(repo), "--json", "--summary-only", "--cache-dir", str(cache)])
    assert summary.exit_code == 0, summary.output
    payload = json.loads(summary.output)
    assert payload["candidates"] == []
    assert payload["repo_name"] == "demo"

    top = runner.invoke(app, ["assess", "--repo", str(repo), "--json", "--top", "1", "--cache-dir", str(cache)])
    assert top.exit_code == 0, top.output
    trimmed = json.loads(top.output)
    assert trimmed["candidates"]
    assert {candidate["rank"] for candidate in trimmed["candidates"]} == {1}
