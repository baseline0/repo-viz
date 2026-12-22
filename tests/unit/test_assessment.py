"""Unit tests for antipattern detection, calibrated Cost/Blast/Squeeze calculation, and repo assessment."""

from __future__ import annotations

import csv
import json
import subprocess
from datetime import date
from pathlib import Path

from repo_viz.assessment import (
    DEFAULT_INDICATOR_CONFIG,
    Antipattern,
    CouplingKind,
    RefactoringCandidate,
    RefactorTier,
    RepoAssessment,
    apply_baseline_to_candidates,
    assess_repo,
    assign_tier,
    candidate_origin,
    classify_coupling,
    compact_assessment,
    compact_fleet_assessment,
    compute_blast_radius,
    compute_change_cost,
    compute_roi,
    compute_squeeze,
    compute_squeeze_breakdown,
    detect_antipatterns,
    is_coupling_hub,
    is_metric_only_candidate,
    is_test_path,
    roi_percentile,
    structural_weight,
    write_assessment,
    write_csv_ledger,
)
from repo_viz.audit import AuditFinding
from repo_viz.baseline import BaselineEntry, FalsePositiveBaseline, load_baseline, write_baseline
from repo_viz.cache import ArtifactCache
from repo_viz.discovery import list_python_files
from repo_viz.indicators.producers import collect_values
from repo_viz.indicators.spec import State, load_config
from repo_viz.model import Metrics, Node, NodeKind
from repo_viz.roles import NodeRole


def test_compute_change_cost_and_blast_radius() -> None:
    small_metrics = Metrics(loc=50, complexity=2, cognitive_complexity=2, fan_in=0, fan_out=0, churn_30d=0)
    cost = compute_change_cost(small_metrics)
    assert cost >= 1.0

    node = Node(id="src/auth.py", label="auth", kind=NodeKind.FILE, parent=".", metrics=small_metrics)
    blast = compute_blast_radius(node, small_metrics)
    # File multiplier is 1.4, base caller risk is 1.0 -> 1.4
    assert blast == 1.4

    # High fan-in node increases blast radius significantly
    popular_metrics = Metrics(loc=50, complexity=2, cognitive_complexity=2, fan_in=10, fan_out=5, churn_30d=2)
    pop_node = Node(id="src/core.py", label="core", kind=NodeKind.FILE, parent=".", metrics=popular_metrics)
    pop_blast = compute_blast_radius(pop_node, popular_metrics)
    assert pop_blast > blast
    assert pop_blast == 6.65


def test_compute_squeeze_breakdown_caps_hygiene_noise() -> None:
    # 10 hygiene findings should be capped to 4.0 points maximum
    hygiene_findings = [
        AuditFinding(
            indicator_id="hygiene",
            state=State.PARTIAL,
            severity="medium",
            value="untyped",
            evidence="missing annotations",
            action="add types",
        )
        for _ in range(10)
    ]
    clean_metrics = Metrics(cognitive_complexity=2, churn_30d=0)
    total, struct, hyg = compute_squeeze_breakdown(hygiene_findings, clean_metrics)
    assert hyg == 4.0
    assert struct == 0.0
    assert total == 4.0


def test_compute_squeeze_rewards_structural_debt_and_friction() -> None:
    findings = [
        AuditFinding(
            indicator_id="boundary",
            state=State.VIOLATION,
            severity="high",
            value="cycle",
            evidence="cycle detected",
            action="break cycle",
        ),
        AuditFinding(
            indicator_id="sentinel",
            state=State.VIOLATION,
            severity="high",
            value="god_class",
            evidence="god class",
            action="break class",
        ),
    ]
    complex_metrics = Metrics(cognitive_complexity=15, churn_30d=3)
    total, struct, hyg = compute_squeeze_breakdown(findings, complex_metrics)
    # Boundary (20.0) + Sentinel (15.0) + Cognitive ((15 - 5) * 0.8 = 8.0) + Friction (15*3 = 45 >= 20 -> +10.0) = 53.0
    assert struct == 53.0
    assert hyg == 0.0
    assert total == 53.0
    assert compute_squeeze(findings, complex_metrics) == 53.0


def test_assign_tier_buckets_candidates_correctly() -> None:
    # Tier C: Pure hygiene/satd noise
    assert (
        assign_tier(
            squeeze=4.0,
            structural_squeeze=0.0,
            change_cost=1.5,
            blast_radius=1.5,
            roi=13.33,
            antipatterns=[Antipattern.HYGIENE_ROT],
        )
        == RefactorTier.TIER_C
    )

    # Tier A: High structural squeeze, low blast radius, high ROI
    assert (
        assign_tier(
            squeeze=45.0,
            structural_squeeze=45.0,
            change_cost=2.0,
            blast_radius=2.0,
            roi=112.5,
            antipatterns=[Antipattern.BOUNDARY_LEAK],
        )
        == RefactorTier.TIER_A
    )

    # Tier B: High structural squeeze but high blast radius (architectural migration)
    assert (
        assign_tier(
            squeeze=45.0,
            structural_squeeze=45.0,
            change_cost=3.0,
            blast_radius=6.0,
            roi=50.0,
            antipatterns=[Antipattern.COUPLING_HUB],
        )
        == RefactorTier.TIER_B
    )

    # Tier D: High cost, negligible structural payoff
    assert (
        assign_tier(
            squeeze=8.0,
            structural_squeeze=8.0,
            change_cost=10.0,
            blast_radius=5.0,
            roi=5.33,
            antipatterns=[Antipattern.GOD_COMPONENT],
        )
        == RefactorTier.TIER_D
    )


def test_compute_roi_returns_scaled_ratio() -> None:
    assert compute_roi(0.0, 2.0, 2.0) == 0.0
    assert compute_roi(20.0, 0.0, 0.0) == 0.0
    # squeeze=40.0, cost=2.0, radius=2.0 -> (40 / 4) * 10 = 100.0
    assert compute_roi(40.0, 2.0, 2.0) == 100.0


def test_detect_antipatterns_identifies_architectural_smells() -> None:
    god_node = Node(
        id="src/god.py",
        label="god",
        kind=NodeKind.FILE,
        parent=".",
        metrics=Metrics(loc=400, complexity=25, fan_in=10, fan_out=10),
    )
    findings = [
        AuditFinding(
            indicator_id="boundary",
            state=State.VIOLATION,
            severity="high",
            value="cycle",
            evidence="cycle detected",
            action="break cycle",
        ),
        AuditFinding(
            indicator_id="satd",
            state=State.PARTIAL,
            severity="medium",
            value=2,
            evidence="TODO comment",
            action="fix TODO",
        ),
    ]

    patterns = detect_antipatterns(god_node, findings)
    assert Antipattern.GOD_COMPONENT in patterns
    assert Antipattern.COUPLING_HUB in patterns
    assert Antipattern.BOUNDARY_LEAK in patterns
    assert Antipattern.SATD_DEBT in patterns


def test_detect_antipatterns_identifies_di_and_global_state_coupling() -> None:
    coupled_node = Node(
        id="src/legacy.py::Manager",
        label="Manager",
        kind=NodeKind.SYMBOL,
        parent="src/legacy.py",
        tags=frozenset({"global_state", "uninjected_dependency", "tight_coupling"}),
        metrics=Metrics(loc=80, complexity=5),
    )
    patterns = detect_antipatterns(coupled_node, [])
    assert Antipattern.GLOBAL_STATE in patterns
    assert Antipattern.UNINJECTED_DEPENDENCY in patterns
    assert Antipattern.TIGHT_COUPLING in patterns


def test_repo_assessment_serialization_and_ledger(tmp_path: Path) -> None:
    candidate = RefactoringCandidate(
        node_id="src/module.py",
        node_label="module",
        path="src/module.py",
        kind="file",
        change_cost=2.0,
        blast_radius=2.0,
        lift=4.0,
        squeeze=30.0,
        structural_squeeze=30.0,
        hygiene_squeeze=0.0,
        roi=75.0,
        tier=RefactorTier.TIER_A,
        antipatterns=(Antipattern.COGNITIVE_HOTSPOT,),
        suggested_actions=("flatten nested branches",),
        findings_count=1,
        metrics={"loc": 100},
    )

    assessment = RepoAssessment(
        repo_name="demo-repo",
        repo_path="/tmp/demo-repo",
        source_commit="abcd1234",
        total_nodes=10,
        degraded_nodes=1,
        clean_nodes=9,
        total_change_cost=2.0,
        total_blast_radius=2.0,
        total_squeeze=30.0,
        average_roi=75.0,
        tier_counts={RefactorTier.TIER_A.value: 1},
        antipattern_counts={Antipattern.COGNITIVE_HOTSPOT: 1},
        candidates=(candidate,),
    )

    out_json = tmp_path / "assessment.json"
    write_assessment(assessment.to_dict(), out_json)
    assert out_json.is_file()

    loaded = json.loads(out_json.read_text(encoding="utf-8"))
    assert loaded["repo_name"] == "demo-repo"
    assert loaded["candidates"][0]["tier"] == "tier_a"
    assert loaded["schema"] == "repo-viz/assessment@2"

    out_csv = tmp_path / "ledger.csv"
    write_csv_ledger([candidate.to_dict()], out_csv)
    assert out_csv.is_file()

    with out_csv.open("r", encoding="utf-8") as f:
        reader = list(csv.DictReader(f))
        assert len(reader) == 1
        assert reader[0]["tier"] == "tier_a"
        assert reader[0]["node_id"] == "src/module.py"


def _repo_with(tmp_path: Path, files: dict[str, str]) -> Path:
    """A git checkout with staged files, enough for discovery and assessment."""
    for name, content in files.items():
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    return tmp_path


def _candidate(
    node_id: str = "src/a.py",
    antipatterns: tuple[str, ...] = (Antipattern.COUPLING_HUB,),
) -> RefactoringCandidate:
    return RefactoringCandidate(
        node_id=node_id,
        node_label=node_id.rsplit("/", 1)[-1],
        path=node_id,
        kind="file",
        change_cost=2.0,
        blast_radius=2.0,
        lift=4.0,
        squeeze=30.0,
        structural_squeeze=30.0,
        hygiene_squeeze=0.0,
        roi=75.0,
        tier=RefactorTier.TIER_B,
        antipatterns=antipatterns,
        suggested_actions=(),
        findings_count=1,
        metrics={"loc": 100},
    )


def test_source_and_test_candidates_are_tagged_and_ranked_separately(tmp_path: Path) -> None:
    repo = _repo_with(
        tmp_path,
        {
            "pkg/core.py": "def busy(a, b):\n    total = 0\n    for item in range(a):\n        if item % 2:\n            total += item\n        elif item % 3:\n            total -= item\n        else:\n            total += b\n    return total\n",
            "tests/test_core.py": "def test_busy():\n    value = 3\n    assert value == 3\n",
        },
    )
    assessment = assess_repo(repo)
    by_id = {candidate.node_id: candidate for candidate in assessment.candidates}
    assert by_id["pkg/core.py::busy"].origin == "source"
    assert by_id["tests/test_core.py::test_busy"].origin == "test"
    assert by_id["tests/test_core.py::test_busy"].path == "tests/test_core.py"

    origins = [candidate.origin for candidate in assessment.candidates]
    assert origins == sorted(origins, key=lambda origin: 0 if origin == "source" else 1)
    source_ranks = [candidate.rank for candidate in assessment.candidates if candidate.origin == "source"]
    test_ranks = [candidate.rank for candidate in assessment.candidates if candidate.origin == "test"]
    assert source_ranks == list(range(1, len(source_ranks) + 1))
    assert test_ranks == list(range(1, len(test_ranks) + 1))
    assert assessment.origin_counts == {"source": len(source_ranks), "test": len(test_ranks)}

    filtered = assess_repo(repo, source_only=True)
    assert filtered.candidates
    assert all(candidate.origin == "source" for candidate in filtered.candidates)
    assert "test" not in filtered.origin_counts


def test_test_path_detection_and_origin() -> None:
    assert is_test_path("tests/unit/test_x.py")
    assert is_test_path("tests")
    assert not is_test_path("src/tests_helper.py")
    assert not is_test_path(None)
    assert candidate_origin("tests/test_x.py").value == "test"
    assert candidate_origin("src/x.py").value == "source"


def test_coupling_split_keeps_direction_and_reserves_hub_for_bottlenecks() -> None:
    inbound = Metrics(fan_in=12, fan_out=1)
    assert classify_coupling(inbound) is CouplingKind.INBOUND
    assert not is_coupling_hub(inbound, NodeRole.ORCHESTRATOR)

    outbound = Metrics(fan_in=1, fan_out=12)
    assert classify_coupling(outbound) is CouplingKind.OUTBOUND
    assert is_coupling_hub(outbound, NodeRole.ORCHESTRATOR)
    assert not is_coupling_hub(outbound, NodeRole.DATA_MODEL)

    both = Metrics(fan_in=10, fan_out=10)
    assert classify_coupling(both) is CouplingKind.BIDIRECTIONAL
    assert is_coupling_hub(both, NodeRole.DATA_MODEL)

    node = Node(
        id="src/mod.py::wide",
        label="wide",
        kind=NodeKind.SYMBOL,
        parent="src/mod.py",
        metrics=Metrics(fan_in=1, fan_out=20),
    )
    assert Antipattern.COUPLING_HUB not in detect_antipatterns(node, [], role=NodeRole.DATA_MODEL)
    assert Antipattern.COUPLING_HUB in detect_antipatterns(node, [], role=NodeRole.ORCHESTRATOR)

    inbound_node = Node(
        id="src/mod.py::surface",
        label="surface",
        kind=NodeKind.SYMBOL,
        parent="src/mod.py",
        metrics=Metrics(fan_in=20, fan_out=0),
    )
    assert Antipattern.COUPLING_HUB not in detect_antipatterns(inbound_node, [], role=NodeRole.ORCHESTRATOR)


def test_baseline_expected_is_rendered_and_ratcheted_not_suppressed() -> None:
    candidate = _candidate()
    baseline = FalsePositiveBaseline(
        entries=(
            BaselineEntry(
                node="src/a.py",
                antipattern=Antipattern.COUPLING_HUB,
                reason="registry hub by design",
                expires=date(2027, 1, 1),
            ),
            BaselineEntry(
                node="src/gone.py",
                antipattern=Antipattern.SATD_DEBT,
                reason="debt was paid",
                expires=date(2027, 1, 1),
            ),
        )
    )
    updated, outcome = apply_baseline_to_candidates([candidate], baseline, today=date(2026, 12, 21))
    assert updated[0].antipatterns == candidate.antipatterns
    assert updated[0].baseline_expected == (Antipattern.COUPLING_HUB,)
    assert [entry.node for entry in outcome.stale] == ["src/gone.py"]
    assert [entry.key for entry in outcome.ratcheted.entries] == [("src/a.py", Antipattern.COUPLING_HUB)]


def test_assess_reads_and_prunes_the_per_repo_baseline(tmp_path: Path) -> None:
    helpers = "\n".join(f"def helper_{index}():\n    return {index}" for index in range(8))
    hub = "def hub():\n" + "\n".join(f"    helper_{index}()" for index in range(8))
    repo = _repo_with(tmp_path, {"pkg/hub.py": f"{helpers}\n\n{hub}\n"})

    first = assess_repo(repo)
    target = next(candidate for candidate in first.candidates if candidate.antipatterns)
    baseline_path = repo / "config" / "false-positive-baseline.toml"
    write_baseline(
        FalsePositiveBaseline(
            entries=(
                BaselineEntry(
                    node=target.node_id,
                    antipattern=target.antipatterns[0],
                    reason="reviewed",
                    expires=date(2027, 1, 1),
                ),
                BaselineEntry(
                    node="pkg/gone.py",
                    antipattern=Antipattern.SATD_DEBT,
                    reason="stale",
                    expires=date(2027, 1, 1),
                ),
            )
        ),
        baseline_path,
    )

    second = assess_repo(repo, prune_baseline=True)
    assert second.baseline_report["matched"] == 1
    assert second.baseline_report["ratcheted_entries"] == 1
    assert [entry.key for entry in load_baseline(baseline_path).entries] == [(target.node_id, target.antipatterns[0])]
    kept = next(candidate for candidate in second.candidates if candidate.node_id == target.node_id)
    assert kept.baseline_expected == (target.antipatterns[0],)


def _committed_repo_with(tmp_path: Path, files: dict[str, str]) -> Path:
    """A git checkout with one commit, so HEAD names the content the cache keys on."""
    repo = _repo_with(tmp_path, files)
    subprocess.run(
        ["git", "-c", "user.email=test@example.com", "-c", "user.name=test", "commit", "-qm", "init"],
        cwd=repo,
        check=True,
    )
    return repo


def test_assessment_cache_returns_a_byte_identical_report(tmp_path: Path) -> None:
    repo = _committed_repo_with(
        tmp_path,
        {
            "pkg/core.py": "def busy(a, b):\n    total = 0\n    for item in range(a):\n        if item % 2:\n            total += item\n        else:\n            total += b\n    return total\n",
            "tests/test_core.py": "def test_busy():\n    assert 3 == 3\n",
        },
    )
    cache = ArtifactCache(tmp_path / "cache")

    first = assess_repo(repo, cache=cache)
    assert cache.stats().get("assessment", 0) == 0
    second = assess_repo(repo, cache=cache)
    assert cache.stats()["assessment"] == 1
    assert second.to_dict() == first.to_dict()

    first_path = tmp_path / "first.json"
    second_path = tmp_path / "second.json"
    write_assessment(first.to_dict(), first_path)
    write_assessment(second.to_dict(), second_path)
    assert first_path.read_bytes() == second_path.read_bytes()


def test_assessment_cache_is_invalidated_by_file_content_and_config(tmp_path: Path) -> None:
    repo = _committed_repo_with(tmp_path, {"pkg/core.py": "def f():\n    return 1\n"})
    cache = ArtifactCache(tmp_path / "cache")
    assess_repo(repo, cache=cache)
    hits = cache.stats().get("assessment", 0)

    # Same commit, different working-tree content: the per-file manifest rejects the entry.
    (repo / "pkg/core.py").write_text("def f():\n    return 2\n", encoding="utf-8")
    assess_repo(repo, cache=cache)
    assert cache.stats().get("assessment", 0) == hits

    # Same files, different indicator config digest: a different key.
    custom_config = tmp_path / "custom.toml"
    custom_config.write_text(
        DEFAULT_INDICATOR_CONFIG.read_text(encoding="utf-8").replace("timeout_seconds = 5", "timeout_seconds = 6", 1),
        encoding="utf-8",
    )
    assess_repo(repo, config_path=custom_config, cache=cache)
    assert cache.stats().get("assessment", 0) == hits


def test_collect_values_reuses_per_file_slices(tmp_path: Path) -> None:
    repo = _committed_repo_with(
        tmp_path,
        {
            "pkg/one.py": "def one():\n    # TODO: tidy\n    return 1\n",
            "pkg/two.py": "def two():\n    return 2\n",
        },
    )
    files = list_python_files(repo)
    cache = ArtifactCache(tmp_path / "cache")

    first = collect_values(repo, files, cache=cache)
    assert cache.hits == 0
    second = collect_values(repo, files, cache=cache)
    assert second == first
    assert cache.hits == len(files)

    (repo / "pkg/two.py").write_text("def two():\n    return 3\n", encoding="utf-8")
    third = collect_values(repo, files, cache=cache)
    assert third["satd"] == first["satd"]
    assert cache.hits == len(files) + len(files) - 1


def test_compact_assessment_filters_without_reordering() -> None:
    payload = {
        "repo_name": "demo",
        "candidates": [
            {"node_id": "src/a.py", "origin": "source", "rank": 1},
            {"node_id": "src/b.py", "origin": "source", "rank": 2},
            {"node_id": "tests/test_a.py", "origin": "test", "rank": 1},
            {"node_id": "tests/test_b.py", "origin": "test", "rank": 2},
        ],
    }
    summary = compact_assessment(payload, summary_only=True)
    assert summary["candidates"] == []
    assert summary["repo_name"] == "demo"

    top_one = compact_assessment(payload, top=1)
    assert [candidate["node_id"] for candidate in top_one["candidates"]] == [
        "src/a.py",
        "tests/test_a.py",
    ]
    assert [candidate["node_id"] for candidate in top_one["candidates"]] == [
        candidate["node_id"] for candidate in payload["candidates"] if candidate["rank"] <= 1
    ]


def _descends_from(candidate_id: str, ancestor_id: str) -> bool:
    """True when the node id names a member of the ancestor (symbol or file)."""
    return candidate_id.startswith(f"{ancestor_id}::") or candidate_id.startswith(f"{ancestor_id}/")


def test_labeled_fixture_scores_each_finding_once_at_its_owner(tmp_path: Path) -> None:
    """Labels for one fixture: true positives stay at their owner, inherited evidence is a negative.

    - one TODO marker yields exactly one SATD candidate (the file that owns the aggregate);
    - ``bump``'s global-state/tight tags are not inherited by its file or package;
    - ``swallow``'s exception findings are not duplicated at the file aggregate.
    """
    repo = _repo_with(
        tmp_path,
        {
            "pkg/fixture.py": (
                "COUNTER = 0\n"
                "\n"
                "def bump() -> None:\n"
                "    global COUNTER\n"
                "    COUNTER += 1\n"
                "\n"
                "def swallow() -> None:\n"
                "    try:\n"
                "        run()\n"
                "    except Exception:\n"
                "        pass\n"
                "\n"
                "def todo() -> int:\n"
                "    # TODO: exactly one marker\n"
                "    return 1\n"
            ),
        },
    )

    default = assess_repo(repo)
    by_id = {candidate.node_id: candidate for candidate in default.candidates}
    assert all(candidate.kind == "symbol" for candidate in default.candidates)
    assert set(by_id) == {"pkg/fixture.py::bump", "pkg/fixture.py::swallow"}
    assert Antipattern.GLOBAL_STATE in by_id["pkg/fixture.py::bump"].antipatterns
    assert Antipattern.EXCEPTION_SWALLOW in by_id["pkg/fixture.py::swallow"].antipatterns

    with_files = assess_repo(repo, include_files=True)
    file_candidate = next(candidate for candidate in with_files.candidates if candidate.node_id == "pkg/fixture.py")
    # Only the file's own evidence: no inherited global-state/tight tags, no symbol aggregate.
    assert set(file_candidate.antipatterns) == {Antipattern.SATD_DEBT}

    satd_candidates = [c for c in with_files.candidates if Antipattern.SATD_DEBT in c.antipatterns]
    assert [candidate.node_id for candidate in satd_candidates] == ["pkg/fixture.py"]

    swallow_candidates = [c for c in with_files.candidates if Antipattern.EXCEPTION_SWALLOW in c.antipatterns]
    assert [candidate.node_id for candidate in swallow_candidates] == ["pkg/fixture.py::swallow"]

    for candidate in with_files.candidates:
        for other in with_files.candidates:
            if candidate is other or not _descends_from(other.node_id, candidate.node_id):
                continue
            assert not set(candidate.antipatterns) < set(other.antipatterns), (candidate.node_id, other.node_id)


def test_assessment_cache_separates_the_file_scope(tmp_path: Path) -> None:
    repo = _committed_repo_with(tmp_path, {"pkg/core.py": "def f() -> int:\n    # TODO: one\n    return 1\n"})
    cache = ArtifactCache(tmp_path / "cache")
    assess_repo(repo, cache=cache)
    hits = cache.stats().get("assessment", 0)
    assess_repo(repo, include_files=True, cache=cache)
    assert cache.stats().get("assessment", 0) == hits


def test_compact_fleet_assessment_trims_each_tier_list() -> None:
    payload = {
        "top_tier_a_candidates": [{"node_id": f"a{i}"} for i in range(3)],
        "top_tier_b_candidates": [{"node_id": f"b{i}"} for i in range(3)],
        "repo_summaries": [{"repo": "r"}],
    }
    top_two = compact_fleet_assessment(payload, top=2)
    assert [item["node_id"] for item in top_two["top_tier_a_candidates"]] == ["a0", "a1"]
    assert [item["node_id"] for item in top_two["top_tier_b_candidates"]] == ["b0", "b1"]
    assert top_two["repo_summaries"] == [{"repo": "r"}]

    summary = compact_fleet_assessment(payload, summary_only=True)
    assert summary["top_tier_a_candidates"] == []
    assert summary["top_tier_b_candidates"] == []
    assert summary["repo_summaries"] == [{"repo": "r"}]


def _finding(indicator_id: str, state: State) -> AuditFinding:
    return AuditFinding(
        indicator_id=indicator_id,
        state=state,
        severity="high" if state is State.VIOLATION else "medium",
        value=None,
        evidence="",
        action="",
    )


def test_structural_weight_table_is_explicit_ordered_and_complete() -> None:
    """Every configured indicator has both weights, and partial is always below violation."""
    config = load_config(DEFAULT_INDICATOR_CONFIG)
    for indicator in config.indicators:
        partial = structural_weight(indicator.id, State.PARTIAL)
        violation = structural_weight(indicator.id, State.VIOLATION)
        assert partial < violation, indicator.id

    # Metric-only threshold crossings must stay below the weakest code-evidence weight.
    for metric_indicator in ("complexity", "churn", "coupling", "hotspot", "cognitive_friction"):
        assert structural_weight(metric_indicator, State.VIOLATION) < structural_weight("satd", State.VIOLATION)
        assert structural_weight(metric_indicator, State.VIOLATION) < structural_weight("boundary", State.PARTIAL)

    # An unknown indicator falls back to a conservative weight instead of the old flat 10.
    assert structural_weight("brand_new_indicator", State.VIOLATION) == 2.0


def test_finding_points_are_severity_aware() -> None:
    assert structural_weight("boundary", State.PARTIAL) < structural_weight("boundary", State.VIOLATION)
    assert structural_weight("sentinel", State.PARTIAL) < structural_weight("sentinel", State.VIOLATION)
    assert structural_weight("security", State.PARTIAL) < structural_weight("security", State.VIOLATION)

    metrics = Metrics(cognitive_complexity=2)
    partial = compute_squeeze([_finding("boundary", State.PARTIAL)], metrics)
    violation = compute_squeeze([_finding("boundary", State.VIOLATION)], metrics)
    assert partial < violation


def test_metric_only_candidates_are_recognized_from_their_whole_signal() -> None:
    metric_findings = [_finding("complexity", State.VIOLATION), _finding("hotspot", State.PARTIAL)]
    assert is_metric_only_candidate(metric_findings, [Antipattern.GOD_COMPONENT, Antipattern.COGNITIVE_HOTSPOT])
    assert not is_metric_only_candidate(metric_findings, [Antipattern.HYGIENE_ROT])
    assert not is_metric_only_candidate(
        [*metric_findings, _finding("exception_swallow", State.VIOLATION)],
        [Antipattern.GOD_COMPONENT],
    )


def test_metric_only_candidates_are_capped_at_tier_c_or_d() -> None:
    strong_scores = {
        "squeeze": 45.0,
        "structural_squeeze": 30.0,
        "change_cost": 2.0,
        "blast_radius": 2.0,
        "roi": 112.5,
        "antipatterns": [Antipattern.COGNITIVE_HOTSPOT],
    }
    assert assign_tier(**strong_scores, roi_percentile=100.0, metric_only=True) is RefactorTier.TIER_C
    assert (
        assign_tier(**{**strong_scores, "structural_squeeze": 4.0}, roi_percentile=100.0, metric_only=True)
        is RefactorTier.TIER_D
    )


def test_tier_a_requires_an_antipattern_and_a_top_quartile_roi() -> None:
    scores = {
        "squeeze": 45.0,
        "structural_squeeze": 45.0,
        "change_cost": 2.0,
        "blast_radius": 2.0,
        "roi": 112.5,
    }
    # Same strong scores: no antipattern -> never Tier A.
    assert assign_tier(**scores, antipatterns=[], roi_percentile=100.0) is not RefactorTier.TIER_A
    # One antipattern but a middling ROI percentile -> not Tier A.
    assert (
        assign_tier(**scores, antipatterns=[Antipattern.BOUNDARY_LEAK], roi_percentile=50.0) is not RefactorTier.TIER_A
    )
    # Both gates satisfied -> Tier A.
    assert assign_tier(**scores, antipatterns=[Antipattern.BOUNDARY_LEAK], roi_percentile=75.0) is RefactorTier.TIER_A


def test_roi_percentile_is_the_share_at_or_below_the_value() -> None:
    population = [10.0, 20.0, 30.0, 40.0]
    assert roi_percentile(10.0, population) == 25.0
    assert roi_percentile(25.0, population) == 50.0
    assert roi_percentile(40.0, population) == 100.0
    assert roi_percentile(40.0, []) == 100.0
    assert roi_percentile(40.0, [40.0]) == 100.0


def _labeled_score(
    findings: list[AuditFinding],
    metrics: Metrics,
) -> tuple[float, float, float, float, tuple[str, ...]]:
    """Score one labeled sample through the real assessment pipeline functions."""
    node = Node(
        id="src/sample.py::sample", label="sample", kind=NodeKind.SYMBOL, parent="src/sample.py", metrics=metrics
    )
    antipatterns = detect_antipatterns(node, findings)
    squeeze, structural, _ = compute_squeeze_breakdown(findings, metrics)
    cost = compute_change_cost(metrics)
    blast = compute_blast_radius(node, metrics)
    return structural, cost, blast, compute_roi(squeeze, cost, blast), antipatterns


_LABELED_SAMPLES = [
    # Actionable: a concrete swallowed-exception defect on a small symbol.
    ("actionable", [_finding("exception_swallow", State.VIOLATION)], Metrics(loc=20, complexity=3, churn_30d=1)),
    # Actionable: a boundary violation with contained cost.
    ("actionable", [_finding("boundary", State.VIOLATION)], Metrics(loc=30, complexity=4, cognitive_complexity=2)),
    # Not actionable: metric threshold crossings with huge squeeze (promotable under the old rules).
    (
        "not-actionable",
        [
            _finding("complexity", State.VIOLATION),
            _finding("hotspot", State.VIOLATION),
            _finding("cognitive_friction", State.VIOLATION),
        ],
        Metrics(loc=3, complexity=20, cognitive_complexity=10, churn_30d=5),
    ),
    # Not actionable: hygiene noise only.
    ("not-actionable", [_finding("hygiene", State.PARTIAL)], Metrics(loc=10)),
    # Not actionable: one debt marker.
    ("not-actionable", [_finding("satd", State.PARTIAL)], Metrics(loc=10)),
    # Not actionable: real defect but a wide blast radius (architectural review, not an agent target).
    (
        "not-actionable",
        [_finding("boundary", State.VIOLATION)],
        Metrics(loc=400, complexity=80, cognitive_complexity=100, fan_in=30, fan_out=30, churn_30d=10),
    ),
]


def _tiered_samples(
    samples: list[tuple[str, list[AuditFinding], Metrics]],
) -> list[dict[str, object]]:
    """Score labeled samples and assign tiers with the real population percentile."""
    records = []
    for label, findings, metrics in samples:
        structural, cost, blast, roi, antipatterns = _labeled_score(findings, metrics)
        records.append(
            {
                "label": label,
                "findings": findings,
                "structural": structural,
                "cost": cost,
                "blast": blast,
                "roi": roi,
                "antipatterns": antipatterns,
            }
        )
    population = [float(record["roi"]) for record in records]
    for record in records:
        record["tier"] = assign_tier(
            squeeze=float(record["structural"]),
            structural_squeeze=float(record["structural"]),
            change_cost=float(record["cost"]),
            blast_radius=float(record["blast"]),
            roi=float(record["roi"]),
            antipatterns=record["antipatterns"],  # type: ignore[arg-type]
            roi_percentile=roi_percentile(float(record["roi"]), population),
            metric_only=is_metric_only_candidate(record["findings"], record["antipatterns"]),  # type: ignore[arg-type]
        )
    return records


def test_labeled_fixture_tier_a_precision_is_at_least_half() -> None:
    """A labeled sample: every Tier A must be an actionable label, and precision >= 50%."""
    records = _tiered_samples(_LABELED_SAMPLES)
    tier_a = [record["label"] for record in records if record["tier"] is RefactorTier.TIER_A]
    assert tier_a, "the fixture must exercise at least one Tier A candidate"
    precision = sum(1 for label in tier_a if label == "actionable") / len(tier_a)
    assert precision >= 0.5, [(r["label"], r["tier"]) for r in records]

    # The metric-noise sample would pass the old score-only Tier A thresholds...
    metric_noise = records[2]
    assert (
        float(metric_noise["structural"]) >= 18.0
        and float(metric_noise["cost"]) <= 6.0
        and float(metric_noise["blast"]) <= 4.0
        and float(metric_noise["roi"]) >= 20.0
    )
    # ...but the metric-only cap keeps it out of Tier A.
    assert metric_noise["tier"] is not RefactorTier.TIER_A


def test_repo_assessment_never_promotes_a_candidate_without_an_antipattern(tmp_path: Path) -> None:
    repo = _repo_with(
        tmp_path,
        {
            "pkg/core.py": (
                "def busy(a, b):\n"
                "    total = 0\n"
                "    for item in range(a):\n"
                "        if item % 2:\n"
                "            total += item\n"
                "        elif item % 3:\n"
                "            total -= item\n"
                "        else:\n"
                "            total += b\n"
                "    return total\n"
            ),
        },
    )
    assessment = assess_repo(repo)
    assert assessment.candidates
    assert all(candidate.antipatterns for candidate in assessment.candidates if candidate.tier is RefactorTier.TIER_A)
