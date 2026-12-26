"""Unit tests for repo_viz.workflow_audit and the ``workflows`` CLI command."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError
from typer.testing import CliRunner

from repo_viz.cli import app
from repo_viz.constants import REPO_ROOT
from repo_viz.workflow_audit import (
    WORKFLOW_AUDIT_SCHEMA,
    PavedRoadCommand,
    WorkflowAuditReport,
    audit_workflow_files,
    render_workflow_audit_markdown,
)


def test_models_forbid_extra_fields_and_emit_schema() -> None:
    with pytest.raises(ValidationError):
        PavedRoadCommand(
            name="demo",
            kind="typer_command",
            module="demo.cli",
            function="demo",
            file_path="src/demo/cli.py",
            unexpected="boom",  # type: ignore[call-arg]
        )

    report = WorkflowAuditReport(repo_name="demo", repo_root="/demo")
    payload = report.to_dict()
    assert payload["schema"] == WORKFLOW_AUDIT_SCHEMA
    assert payload["repo_name"] == "demo"


def test_detects_unpaved_workflow_and_split_brain() -> None:
    files = {
        "pyproject.toml": '[project.scripts]\ndemo = "demo.cli:app"\n',
        "src/demo/cli.py": (
            "import typer\n"
            "app = typer.Typer()\n"
            "@app.command()\n"
            "def run(dry_run: bool = typer.Option(False, '--dry-run'), json_output: bool = typer.Option(False, '--json')):\n"
            "    print('ok')\n"
        ),
        "justfile": (
            "check-a:\n"
            "    uv run python scripts/check_thing.py\n"
            "check-b:\n"
            "    uv run python -m demo.legacy_runner\n"
            "use-cli:\n"
            "    uv run demo run\n"
        ),
        ".github/workflows/ci.yml": (
            "jobs:\n"
            "  lint:\n"
            "    steps:\n"
            "      - name: Run check script\n"
            "        run: uv run python scripts/check_thing.py\n"
        ),
        "scripts/check_thing.py": "print('checking')\n",
    }

    report = audit_workflow_files(files, repo_name="demo", repo_root="/demo")
    categories = {f.category for f in report.findings}
    assert "unpaved_workflow" in categories
    assert "split_brain_workflow" in categories

    unpaved_subjects = {f.subject for f in report.findings if f.category == "unpaved_workflow"}
    assert "scripts/check_thing.py" in unpaved_subjects
    assert "demo.legacy_runner" in unpaved_subjects

    split_subjects = {f.subject for f in report.findings if f.category == "split_brain_workflow"}
    assert "script:scripts/check_thing.py" in split_subjects


def test_detects_orphan_paved_road_and_respects_test_refs() -> None:
    files = {
        "pyproject.toml": '[project.scripts]\ndemo = "demo.cli:app"\n',
        "src/demo/cli.py": (
            "import typer\n"
            "app = typer.Typer()\n"
            "@app.command()\n"
            "def used_in_test():\n"
            "    print('used')\n"
            "@app.command()\n"
            "def unused_cmd():\n"
            "    print('unused')\n"
        ),
        "tests/unit/test_cli.py": 'def test_it():\n    cmd = "used-in-test"\n',
    }

    report = audit_workflow_files(files, repo_name="demo", repo_root="/demo")
    orphans = [f.subject for f in report.findings if f.category == "orphan_paved_road"]
    assert orphans == ["unused-cmd"]


def test_detects_role_drift_and_fragile_paved_road() -> None:
    files = {
        "pyproject.toml": '[project.scripts]\ndemo = "demo.cli:app"\n',
        "src/demo/cli.py": (
            "from pathlib import Path\n"
            "import typer\n"
            "app = typer.Typer()\n"
            "@app.command()\n"
            "def pure_calc(x: int = typer.Option(1, '--x')) -> int:\n"
            "    return x + 1\n"
            "@app.command()\n"
            "def check_state(target: Path = typer.Option(..., '--target')):\n"
            "    target.write_text('mutated')\n"
        ),
        "justfile": "r1:\n    uv run demo check-state --target a\n",
        "deploy/demo.service": "[Service]\nExecStart=/usr/local/bin/demo check-state --target b\n",
        "deploy/demo.plist": (
            "<plist><dict><key>ProgramArguments</key>"
            "<array><string>demo</string><string>pure-calc</string></array>"
            "</dict></plist>"
        ),
    }

    report = audit_workflow_files(files, repo_name="demo", repo_root="/demo")
    role_drift = [f for f in report.findings if f.category == "role_drift"]
    assert {f.subject for f in role_drift} == {"pure-calc", "check-state"}

    fragile = [f for f in report.findings if f.category == "fragile_paved_road"]
    assert [f.subject for f in fragile] == ["check-state"]


def test_render_markdown_and_cli_invocation() -> None:
    runner = CliRunner()

    json_result = runner.invoke(app, ["workflows", "--repo", str(REPO_ROOT), "--json"])
    assert json_result.exit_code == 0, json_result.output
    payload = json.loads(json_result.output)
    assert payload["schema"] == WORKFLOW_AUDIT_SCHEMA
    assert payload["counts"]["typer_commands"] >= 1
    assert payload["counts"]["console_scripts"] >= 1

    md_result = runner.invoke(app, ["workflows", "--repo", str(REPO_ROOT), "--format", "markdown"])
    assert md_result.exit_code == 0, md_result.output
    assert "# Workflow Audit:" in md_result.output
    assert "## Paved Roads" in md_result.output

    report = WorkflowAuditReport.model_validate(payload)
    assert "Workflow Audit:" in render_workflow_audit_markdown(report)
