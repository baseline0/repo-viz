"""Unit tests for repo_viz.config_env_graph and the ``config-env-graph`` CLI command."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from repo_viz.cli import app
from repo_viz.config_env_graph import (
    CONFIG_ENV_GRAPH_SCHEMA,
    analyze_config_env_graph,
    render_config_env_graph_d2,
)

SETUP_APP = """from pathlib import Path

CONFIG = Path.home() / ".config" / "app" / "app.jsonc"


def main() -> None:
    CONFIG.write_text("{}", encoding="utf-8")
"""

SETUP_APP_FALLBACK = """import json
from pathlib import Path

TARGET = Path("~/.config/app/app.jsonc").expanduser()


def main() -> None:
    with TARGET.open("w", encoding="utf-8") as handle:
        json.dump({}, handle)
"""

HEALTHCHECK_APP = """from pathlib import Path

CONFIG = Path.home() / ".config" / "app" / "app.jsonc"


def main() -> bool:
    return CONFIG.exists()
"""


def test_multi_writer_target_becomes_verified_after_healthcheck(tmp_path: Path) -> None:
    (tmp_path / "setup_app.py").write_text(SETUP_APP, encoding="utf-8")
    (tmp_path / "setup_app_fallback.py").write_text(SETUP_APP_FALLBACK, encoding="utf-8")

    report = analyze_config_env_graph(tmp_path)
    assert report.schema_version == CONFIG_ENV_GRAPH_SCHEMA
    assert [finding.target for finding in report.multi_writer_targets] == ["~/.config/app/app.jsonc"]
    assert report.multi_writer_targets[0].writers == ["setup_app.py", "setup_app_fallback.py"]
    assert [finding.target for finding in report.unverified_targets] == ["~/.config/app/app.jsonc"]

    (tmp_path / "healthcheck_app.py").write_text(HEALTHCHECK_APP, encoding="utf-8")
    verified_report = analyze_config_env_graph(tmp_path)
    assert [finding.target for finding in verified_report.multi_writer_targets] == ["~/.config/app/app.jsonc"]
    assert verified_report.unverified_targets == []
    assert any(
        edge.role == "verify" and edge.file_path == "healthcheck_app.py" for edge in verified_report.target_edges
    )


def test_env_var_roles_precedence_and_noise_filtering(tmp_path: Path) -> None:
    (tmp_path / "settings_demo.py").write_text(
        """import os

LEGACY_KEYS = ("LEGACY_APP_KEY", "APP_FREE_API_KEY")


def lookup():
    return (
        os.getenv("APP_FREE_API_KEY"),
        os.environ.get("APP_BASE_URL"),
        os.environ["APP_DIRECT_FLAG"],
        "{env:APP_TEMPLATE_KEY}",
        os.getenv("PATH"),
    )


def write_env():
    os.environ["APP_WRITTEN_FLAG"] = "1"
    os.environ.pop("APP_SCRUBBED_KEY", None)
""",
        encoding="utf-8",
    )
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "app.sh").write_text(
        """#!/usr/bin/env bash
export APP_SHELL_KEY="value-should-not-appear"
unset APP_OLD_KEY
echo "${APP_FREE_API_KEY}"
echo "$APP_BARE_KEY"
echo "PATH=$PATH"
""",
        encoding="utf-8",
    )

    report = analyze_config_env_graph(tmp_path)
    roles = {(ref.env_var, ref.role) for ref in report.env_var_refs}
    assert ("APP_FREE_API_KEY", "read") in roles
    assert ("APP_BASE_URL", "read") in roles
    assert ("APP_DIRECT_FLAG", "read") in roles
    assert ("APP_TEMPLATE_KEY", "template_ref") in roles
    assert ("APP_WRITTEN_FLAG", "write") in roles
    assert ("APP_SCRUBBED_KEY", "scrub") in roles
    assert ("APP_SHELL_KEY", "write") in roles
    assert ("APP_OLD_KEY", "scrub") in roles
    assert ("APP_BARE_KEY", "read") in roles

    names = {ref.env_var for ref in report.env_var_refs}
    assert "PATH" not in names
    assert "HOME" not in names

    assert len(report.shadow_chains) == 1
    chain = report.shadow_chains[0]
    assert chain.names == ["LEGACY_APP_KEY", "APP_FREE_API_KEY"]
    precedence_refs = sorted(
        (ref for ref in report.env_var_refs if ref.precedence_group == chain.group),
        key=lambda ref: ref.precedence_index,
    )
    assert [(ref.env_var, ref.precedence_index) for ref in precedence_refs] == [
        ("LEGACY_APP_KEY", 0),
        ("APP_FREE_API_KEY", 1),
    ]
    assert [finding.env_var for finding in report.multi_script_vars] == ["APP_FREE_API_KEY"]
    assert report.multi_script_vars[0].scripts == ["scripts/app.sh", "settings_demo.py"]

    rendered = json.dumps(report.to_dict(), sort_keys=True) + render_config_env_graph_d2(report)
    assert "value-should-not-appear" not in rendered


def test_secret_bearing_files_are_never_scanned_or_emitted(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("FAKE_TOKEN=never_emit_this_value_999\n", encoding="utf-8")
    (tmp_path / ".env.local").write_text("FAKE_TOKEN=never_emit_this_value_999\n", encoding="utf-8")
    (tmp_path / "config.env").write_text("FAKE_TOKEN=never_emit_this_value_999\n", encoding="utf-8")
    (tmp_path / "auth.json").write_text(
        '{"token": "never_emit_this_value_999", "FAKE_TOKEN": "never_emit_this_value_999"}\n',
        encoding="utf-8",
    )
    (tmp_path / "setup.py").write_text('import os\n\nVALUE = os.getenv("APP_FREE_API_KEY")\n', encoding="utf-8")

    report = analyze_config_env_graph(tmp_path)
    payload = report.to_dict()
    output = json.dumps(payload, sort_keys=True) + render_config_env_graph_d2(report)
    assert "never_emit_this_value_999" not in output
    assert "FAKE_TOKEN" not in output

    scanned = {edge.file_path for edge in report.target_edges} | {ref.file_path for ref in report.env_var_refs}
    assert scanned == {"setup.py"}
    assert not any(
        part in {".git", ".venv", "__pycache__", "node_modules"} for path in scanned for part in path.split("/")
    )


def test_unparsable_python_file_yields_structured_parse_warning(tmp_path: Path) -> None:
    (tmp_path / "broken.py").write_text("def broken(:\n    pass\n", encoding="utf-8")
    (tmp_path / "ok.py").write_text('import os\n\nVALUE = os.getenv("APP_FREE_API_KEY")\n', encoding="utf-8")

    report = analyze_config_env_graph(tmp_path)
    assert len(report.parse_warnings) == 1
    warning = report.parse_warnings[0]
    assert warning.file_path == "broken.py"
    assert warning.message
    assert warning.line == 1
    assert [ref.env_var for ref in report.env_var_refs] == ["APP_FREE_API_KEY"]


def test_cli_supports_json_d2_and_out(tmp_path: Path) -> None:
    (tmp_path / "setup_app.py").write_text(SETUP_APP, encoding="utf-8")
    runner = CliRunner()

    json_result = runner.invoke(app, ["config-env-graph", "--repo", str(tmp_path), "--format", "json"])
    assert json_result.exit_code == 0, json_result.output
    payload = json.loads(json_result.output)
    assert payload["schema"] == CONFIG_ENV_GRAPH_SCHEMA
    assert payload["counts"]["multi_writer_targets"] == 0
    assert payload["counts"]["unverified_targets"] == 1

    out_path = tmp_path / "artifacts" / "graph.d2"
    d2_result = runner.invoke(
        app,
        ["config-env-graph", "--repo", str(tmp_path), "--format", "d2", "--out", str(out_path)],
    )
    assert d2_result.exit_code == 0, d2_result.output
    assert "targets:" in d2_result.output
    assert out_path.read_text(encoding="utf-8").rstrip("\n") == d2_result.output.rstrip("\n")
    assert "~/.config/app/app.jsonc" in out_path.read_text(encoding="utf-8")


PARAM_SETUP_APP = """import typer
from pathlib import Path

DEFAULT_CONFIG_PATH = Path.home() / ".config" / "kilo" / "kilo.jsonc"

app = typer.Typer()


@app.command("apply")
def apply_cmd(
    config_path: Path = typer.Option(DEFAULT_CONFIG_PATH, "--config"),
):
    apply_setup(config_path=config_path)


def apply_setup(config_path: Path = DEFAULT_CONFIG_PATH):
    _atomic_write_json(config_path, {})


def _atomic_write_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("{}")
    tmp.replace(path)
    path.chmod(0o600)
"""

PROFILE_SH = """#!/usr/bin/env bash
CONFIG_DIR="${KILO_CONFIG_DIR:-$HOME/.config/kilo}"
CONFIG="$CONFIG_DIR/kilo.jsonc"

mkdir -p "$CONFIG_DIR"
staged="$(mktemp)"
mv "$staged" "$CONFIG"
"""


def test_parameter_propagation_and_shell_indirection_multi_writer(tmp_path: Path) -> None:
    (tmp_path / "setup_app.py").write_text(PARAM_SETUP_APP, encoding="utf-8")
    (tmp_path / "profile.sh").write_text(PROFILE_SH, encoding="utf-8")

    report = analyze_config_env_graph(tmp_path)

    targets = {e.target for e in report.target_edges}
    assert "~/.config/kilo/kilo.jsonc" in targets

    kilo_edges = [e for e in report.target_edges if e.target == "~/.config/kilo/kilo.jsonc"]
    writers = {e.file_path for e in kilo_edges if e.role == "write"}
    assert writers == {"setup_app.py", "profile.sh"}
    assert any(e.file_path == "setup_app.py" and e.role == "write" for e in kilo_edges), (
        "path param propagated through helper writes kilo.jsonc"
    )
    assert any(e.file_path == "profile.sh" and e.role == "write" for e in kilo_edges), (
        "$CONFIG indirection resolved kilo.jsonc write edge"
    )

    multi = {f.target: f.writers for f in report.multi_writer_targets}
    assert multi["~/.config/kilo/kilo.jsonc"] == ["profile.sh", "setup_app.py"]


CROSS_FILE_IMPORTER = """from pathlib import Path
from setup_kilo_config import DEFAULT_CONFIG_PATH

app = typer.Typer()


@app.command("apply")
def apply_cmd(
    config_path: Path = DEFAULT_CONFIG_PATH,
):
    config_path.write_text("{}", encoding="utf-8")
"""


def test_cross_file_import_alias_param_edges(tmp_path: Path) -> None:
    (tmp_path / "setup_kilo_config.py").write_text(
        "from pathlib import Path\n\n"
        'DEFAULT_CONFIG_PATH = Path.home() / ".config" / "kilo" / "kilo.jsonc"\n\n\n'
        "def load_default() -> str:\n"
        '    return DEFAULT_CONFIG_PATH.read_text(encoding="utf-8")\n',
        encoding="utf-8",
    )
    (tmp_path / "importer.py").write_text(CROSS_FILE_IMPORTER, encoding="utf-8")

    report = analyze_config_env_graph(tmp_path)

    edges = [e for e in report.target_edges if e.target == "~/.config/kilo/kilo.jsonc"]
    roles = {(e.file_path, e.role) for e in edges}
    assert ("setup_kilo_config.py", "read") in roles
    assert ("importer.py", "write") in roles


def test_docstring_only_target_yields_no_edges(tmp_path: Path) -> None:
    source = '''"""Path.home() / \".config\" / \"kilo\" / \"kilo.jsonc\" is documented here."""
import os


def main() -> None:
    """Kilo config at ~/.config/kilo/kilo.jsonc."""

    os.makedirs(Path.home() / ".config" / "kilo", exist_ok=True)
'''
    (tmp_path / "docstring_only.py").write_text(source, encoding="utf-8")
    report = analyze_config_env_graph(tmp_path)
    edges = [e for e in report.target_edges if e.target == "~/.config/kilo/kilo.jsonc"]
    assert edges == [], f"docstring targets must not yield edges: {edges}"


def test_state_targets_are_filtered_by_default(tmp_path: Path) -> None:
    (tmp_path / "cron_app.py").write_text(
        'from pathlib import Path\nLOG = Path.home() / ".fleet" / "logs" / "cron.log"\nLOG.write_text("x")\n',
        encoding="utf-8",
    )
    report = analyze_config_env_graph(tmp_path)
    assert [u.target for u in report.unverified_targets] == []
    assert [m.target for m in report.multi_writer_targets] == []

    state_report = analyze_config_env_graph(tmp_path, include_state=True)
    assert [u.target for u in state_report.unverified_targets] == ["~/.fleet/logs/cron.log"]
    assert any(e.target == "~/.fleet/logs/cron.log" for e in state_report.target_edges)


SYMLINK_APP = (
    """from pathlib import Path\nCONFIG = Path.home() / ".config" / "kilo" / "kilo.jsonc"\nCONFIG.write_text("{}")\n"""
)


def test_symlinks_are_skipped(tmp_path: Path) -> None:
    (tmp_path / "real.py").write_text(SYMLINK_APP, encoding="utf-8")
    (tmp_path / "linked.py").symlink_to(tmp_path / "real.py")
    report = analyze_config_env_graph(tmp_path)
    assert {e.file_path for e in report.target_edges} == {"real.py"}
