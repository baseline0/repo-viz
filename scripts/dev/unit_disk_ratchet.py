"""Count unit-test files that touch disk or SQLite, and refuse a count above the ceiling in config/unit_disk_ratchet.yaml.

A file counts when it has a test function and uses tmp_path, a temporary directory, or a SQLite connection. The
ceiling only moves down: a commit that raises the count fails, and converting a file to mocks lowers it. Update the
ceiling in the same commit that lowers the count.
"""

from __future__ import annotations

import re
import sys

import yaml

from repo_viz.constants import CONFIG_DIR, TESTS_DIR

UNIT = TESTS_DIR / "unit"
CEILING_FILE = CONFIG_DIR / "unit_disk_ratchet.yaml"
TEST_DEF = re.compile(r"^\s*(async\s+)?def test_", re.MULTILINE)
DISK = re.compile(r"tmp_path|TemporaryDirectory|mkdtemp|NamedTemporaryFile|sqlite3\.connect")


def count() -> int:
    return sum(
        1
        for path in sorted(UNIT.rglob("*.py"))
        if (text := path.read_text(encoding="utf-8")) and TEST_DEF.search(text) and DISK.search(text)
    )


def main() -> int:
    ceiling = int(yaml.safe_load(CEILING_FILE.read_text(encoding="utf-8"))["disk_files"])
    current = count()
    if current > ceiling:
        print(f"unit disk ratchet: {current} unit files use disk or SQLite, above the ceiling of {ceiling}.")
        print("Convert the new test to mocks, or lower a ceiling only after converting files.")
        return 1
    print(f"unit disk ratchet: {current} unit files use disk or SQLite (ceiling {ceiling}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
