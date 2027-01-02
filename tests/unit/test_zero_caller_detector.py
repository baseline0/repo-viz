"""Unit tests for scripts/dev/zero_caller_detector.py."""

from __future__ import annotations

import subprocess

from repo_viz.zero_caller_detector import scan_zero_callers


class _FakePath:
    def __init__(self, full: str, text: str = "", exists: bool = True) -> None:
        self._full = full
        self.name = full.rsplit("/", 1)[-1]
        self._text = text
        self._exists = exists

    def read_text(self, encoding: str = "utf-8", errors: str = "ignore") -> str:
        return self._text

    def relative_to(self, root: object) -> str:
        return self._full

    def exists(self) -> bool:
        return self._exists


class _FakeRepo:
    def __init__(self, name: str) -> None:
        self.name = name

    def __str__(self) -> str:
        return self.name

    def is_dir(self) -> bool:
        return True

    def __lt__(self, other: object) -> bool:
        return self.name < str(other)  # type: ignore[arg-type]

    def __truediv__(self, child: str) -> _FakePath:
        return _FakePath(child, exists=child == ".git")


class _FakeRoot:
    def __init__(self, repos: list[_FakeRepo]) -> None:
        self._repos = repos

    def iterdir(self) -> list[_FakeRepo]:
        return self._repos


def test_scan_zero_callers_distinguishes_owner_justfile_from_callers(
    monkeypatch,
) -> None:
    contents = {
        "fleet-ops/justfile": "unused-recipe:\n    echo hi\nused-recipe:\n    echo ok\n",
        "news/README.md": "Run `just used-recipe` daily.\n",
    }

    def fake_run(cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "rg":
            repo = cmd[-1]
            stdout = "fleet-ops/justfile\nnews/README.md\n"
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout="\n".join(line for line in stdout.splitlines() if line.startswith(repo)) + "\n",
            )
        return subprocess.CompletedProcess(cmd, 1, stdout="")

    def fake_path(path: str) -> _FakePath:
        return _FakePath(path, contents.get(path, ""))

    monkeypatch.setattr("repo_viz.zero_caller_detector.subprocess.run", fake_run)
    monkeypatch.setattr(
        "repo_viz.zero_caller_detector.pathlib.Path",
        lambda path: fake_path(path),
    )

    result = scan_zero_callers(
        root=_FakeRoot([_FakeRepo("fleet-ops"), _FakeRepo("news")]),
        candidates=["unused-recipe", "used-recipe"],
        owner_repo="fleet-ops",
    )
    assert result.zero_callers == ["unused-recipe"]
    assert result.referenced == {"used-recipe": ["news/README.md"]}
