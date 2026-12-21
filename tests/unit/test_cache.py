"""The artifact cache lives outside the checkout and never trusts a corrupt entry."""

from __future__ import annotations

from pathlib import Path

from repo_viz.cache import (
    ArtifactCache,
    default_cache_dir,
    digest_bytes,
    digest_file,
    digest_json,
    digest_text,
    state_root,
)


def test_state_root_follows_the_fleet_convention(tmp_path: Path) -> None:
    assert state_root({"HOME": str(tmp_path)}) == tmp_path / ".local" / "state" / "fleet"
    assert state_root({"XDG_STATE_HOME": str(tmp_path / "xdg")}) == tmp_path / "xdg" / "fleet"
    assert (
        state_root({"FLEET_STATE_DIR": str(tmp_path / "state"), "XDG_STATE_HOME": str(tmp_path / "xdg")})
        == tmp_path / "state"
    )


def test_default_cache_dir_respects_its_override(tmp_path: Path) -> None:
    assert default_cache_dir({"REPO_VIZ_CACHE_DIR": str(tmp_path / "cache")}) == tmp_path / "cache"
    assert default_cache_dir({"FLEET_STATE_DIR": str(tmp_path / "state")}) == tmp_path / "state" / "repo-viz" / "cache"


def test_digests_are_stable_and_distinguish_content(tmp_path: Path) -> None:
    assert digest_text("a") == digest_bytes(b"a")
    assert digest_text("a") != digest_text("b")
    assert digest_json({"b": 1, "a": 2}) == digest_json({"a": 2, "b": 1})

    source = tmp_path / "source.py"
    source.write_text("hello", encoding="utf-8")
    assert digest_file(source) == digest_text("hello")
    assert digest_file(tmp_path / "missing.py") == digest_bytes(b"")


def test_cache_round_trip_counts_hits_and_misses(tmp_path: Path) -> None:
    cache = ArtifactCache(tmp_path / "cache")
    assert cache.get("assessment", "k") is None
    assert cache.misses == 1

    cache.put("assessment", "k", {"payload": {"x": 1}})
    assert cache.get("assessment", "k") == {"payload": {"x": 1}}
    assert cache.hits == 1
    assert cache.stats() == {"hits": 1, "misses": 1, "assessment": 1}
    assert [path.name for path in (tmp_path / "cache" / "assessment").iterdir()] == ["k.json"]


def test_cache_rejects_corrupt_and_foreign_entries(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    entry = root / "assessment" / "bad.json"
    entry.parent.mkdir(parents=True)
    entry.write_text("{not json", encoding="utf-8")
    (root / "assessment" / "foreign.json").write_text('{"schema": "other", "data": {}}', encoding="utf-8")

    cache = ArtifactCache(root)
    assert cache.get("assessment", "bad") is None
    assert cache.get("assessment", "foreign") is None
    assert cache.hits == 0
    assert cache.misses == 2
