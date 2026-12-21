"""False-positive baseline: keyed entries, expiry, expected rendering and the down-only ratchet."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from repo_viz.baseline import (
    FalsePositiveBaseline,
    evaluate_baseline,
    load_baseline,
    parse_baseline,
    render_baseline,
    write_baseline,
)

TODAY = date(2026, 12, 21)

BASELINE_TOML = """\
schema = "repo-viz/false-positive-baseline/1"

[[entries]]
node = "src/a.py::A"
antipattern = "coupling_hub"
reason = "registry hub by design"
expires = 2027-01-31

[[entries]]
node = "src/b.py"
antipattern = "god_component"
reason = "generated model"
expires = 2026-01-01
"""


def test_parse_requires_key_reason_and_expiry() -> None:
    with pytest.raises(ValueError, match="reason"):
        parse_baseline('[[entries]]\nnode = "a"\nantipattern = "b"\nexpires = 2027-01-01\n')
    with pytest.raises(ValueError, match="expiry"):
        parse_baseline('[[entries]]\nnode = "a"\nantipattern = "b"\nreason = "r"\n')
    duplicate = """\
[[entries]]
node = "a"
antipattern = "b"
reason = "first"
expires = 2027-01-01

[[entries]]
node = "a"
antipattern = "b"
reason = "second"
expires = 2027-02-01
"""
    with pytest.raises(ValueError, match="duplicate"):
        parse_baseline(duplicate)


def test_evaluate_marks_expected_reports_expired_and_ratchets_stale() -> None:
    baseline = parse_baseline(
        BASELINE_TOML
        + """\

[[entries]]
node = "src/gone.py"
antipattern = "satd_debt"
reason = "debt was paid"
expires = 2027-05-01
"""
    )
    outcome = evaluate_baseline(
        baseline,
        {("src/a.py::A", "coupling_hub"), ("src/c.py", "hygiene_rot")},
        today=TODAY,
    )

    # Expected, not suppressed: the key is still returned as an antipattern.
    assert outcome.expected_for("src/a.py::A", ("coupling_hub", "god_component")) == ("coupling_hub",)
    assert outcome.expected_for("src/c.py", ("hygiene_rot",)) == ()

    assert [entry.node for entry in outcome.expired] == ["src/b.py"]
    assert [entry.node for entry in outcome.stale] == ["src/gone.py"]
    assert [entry.key for entry in outcome.ratcheted.entries] == [("src/a.py::A", "coupling_hub")]

    report = outcome.to_report()
    assert report["entries"] == 3
    assert report["matched"] == 1
    assert report["ratcheted_entries"] == 1
    assert [row["node"] for row in report["expired"]] == ["src/b.py"]
    assert [row["node"] for row in report["stale"]] == ["src/gone.py"]


def test_render_round_trips_and_write_is_atomic(tmp_path: Path) -> None:
    baseline = parse_baseline(BASELINE_TOML)
    assert parse_baseline(render_baseline(baseline)) == baseline

    target = tmp_path / "config" / "false-positive-baseline.toml"
    write_baseline(baseline, target)
    assert load_baseline(target) == baseline
    assert not (target.parent / f".{target.name}.tmp").exists()


def test_empty_baseline_is_valid_and_matches_nothing() -> None:
    baseline = FalsePositiveBaseline()
    outcome = evaluate_baseline(baseline, {("src/a.py", "coupling_hub")}, today=TODAY)
    assert outcome.matched == ()
    assert outcome.ratcheted.entries == ()
