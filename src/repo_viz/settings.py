"""Typed environment settings for repo-viz."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from repo_viz.constants import REPO_ROOT


@dataclass(frozen=True)
class Settings:
    """Environment-backed configuration for repo-viz."""

    data_dir: Path = REPO_ROOT / ".fleet"
    fleet_api_key: str = ""
    fleet_api_keys: str = ""
    fleet_api_keys_file: str = ""
    require_auth: bool = False
    indicator_config: str | None = None
    allow_write: bool = False

    @classmethod
    def from_env(cls) -> Settings:
        """Load settings from process environment variables."""
        return cls(
            data_dir=Path(os.environ.get("FLEET_DATA_DIR", str(REPO_ROOT / ".fleet"))),
            fleet_api_key=os.environ.get("FLEET_API_KEY", ""),
            fleet_api_keys=os.environ.get("FLEET_API_KEYS", ""),
            fleet_api_keys_file=os.environ.get("FLEET_API_KEYS_FILE", ""),
            require_auth=os.environ.get("FLEET_REQUIRE_AUTH") == "1",
            indicator_config=os.environ.get("REPO_VIZ_INDICATOR_CONFIG"),
            allow_write=os.environ.get("REPO_VIZ_ALLOW_WRITE", "").lower() in {"1", "true", "yes"},
        )
