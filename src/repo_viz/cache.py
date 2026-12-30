"""Content-addressed JSON cache for derived assessment artifacts.

The cache lives under the fleet state root, never in the checkout: a cached
report is derived data and must not become a tracked file. Entries are keyed by
a digest of their inputs and written atomically, so a crashed run leaves the
previous entry intact.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| state_root resolves FLEET_STATE_DIR, XDG_STATE_HOME/fleet, or ~/.local/state/fleet following fleet state-root convention | cache.py:state_root | test_state_root_follows_the_fleet_convention |
| default_cache_dir is REPO_VIZ_CACHE_DIR override or state root's repo-viz/cache namespace | cache.py:default_cache_dir | test_default_cache_dir_respects_its_override |
| open_cache builds a cache, or None when caching is disabled | cache.py:open_cache | test_cache_round_trip_counts_hits_and_misses |
| digest_bytes/digest_text/digest_file/digest_json are stable SHA-256 keys; JSON canonicalized before hashing | cache.py:digest_bytes, digest_text, digest_file, digest_json | test_digests_are_stable_and_distinguish_content |
| ArtifactCache is namespaced JSON entries with hit/miss counters and atomic writes; corrupt/schema-mismatched entry is miss, never error | cache.py:ArtifactCache | test_cache_rejects_corrupt_and_foreign_entries, test_cache_round_trip_counts_hits_and_misses |"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CACHE_SCHEMA = "repo-viz/cache@1"


def state_root(environ: Mapping[str, str] | None = None) -> Path:
    """Resolve the fleet state root from the environment."""
    env = os.environ if environ is None else environ
    if value := env.get("FLEET_STATE_DIR"):
        return Path(value).expanduser()
    if value := env.get("XDG_STATE_HOME"):
        return Path(value).expanduser() / "fleet"
    home = Path(env["HOME"]).expanduser() if env.get("HOME") else Path.home()
    return home / ".local" / "state" / "fleet"


def default_cache_dir(environ: Mapping[str, str] | None = None) -> Path:
    """Return the assessment cache directory under the fleet state root."""
    env = os.environ if environ is None else environ
    if value := env.get("REPO_VIZ_CACHE_DIR"):
        return Path(value).expanduser()
    return state_root(env) / "repo-viz" / "cache"


def digest_bytes(data: bytes) -> str:
    """SHA-256 of raw bytes."""
    return hashlib.sha256(data).hexdigest()


def digest_text(text: str) -> str:
    """SHA-256 of UTF-8 text."""
    return digest_bytes(text.encode("utf-8"))


def digest_file(path: Path) -> str:
    """SHA-256 of a file's bytes, or the empty digest when it does not exist."""
    try:
        return digest_bytes(path.read_bytes())
    except OSError:
        return digest_bytes(b"")


def digest_json(payload: Any) -> str:
    """SHA-256 of a canonical JSON rendering: sorted keys, no insignificant whitespace."""
    return digest_text(json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str))


@dataclass
class ArtifactCache:
    """Namespaced JSON entries under one directory, with hit and miss counters."""

    root: Path
    hits: int = 0
    misses: int = 0
    _stats: dict[str, int] = field(default_factory=dict, repr=False)

    def _entry_path(self, namespace: str, key: str) -> Path:
        return self.root / namespace / f"{key}.json"

    def get(self, namespace: str, key: str) -> dict[str, Any] | None:
        """Return one cached entry, counting a hit only when it is usable."""
        path = self._entry_path(namespace, key)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.misses += 1
            return None
        if not isinstance(payload, dict) or payload.get("schema") != CACHE_SCHEMA:
            self.misses += 1
            return None
        data = payload.get("data")
        if not isinstance(data, dict):
            self.misses += 1
            return None
        self.hits += 1
        self._stats[namespace] = self._stats.get(namespace, 0) + 1
        return data

    def put(self, namespace: str, key: str, data: Mapping[str, Any]) -> Path:
        """Atomically store one entry; concurrent writers cannot see a partial file."""
        path = self._entry_path(namespace, key)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.tmp")
        temporary.write_text(
            json.dumps({"schema": CACHE_SCHEMA, "data": data}, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
        return path

    def stats(self) -> dict[str, int]:
        """Hit count per namespace plus the aggregate counters."""
        return {"hits": self.hits, "misses": self.misses, **self._stats}


def open_cache(*, enabled: bool = True, directory: Path | None = None) -> ArtifactCache | None:
    """Build the cache used by the CLI, or ``None`` when caching is disabled."""
    if not enabled:
        return None
    return ArtifactCache(directory or default_cache_dir())


__all__ = [
    "CACHE_SCHEMA",
    "ArtifactCache",
    "default_cache_dir",
    "digest_bytes",
    "digest_file",
    "digest_json",
    "digest_text",
    "open_cache",
    "state_root",
]
