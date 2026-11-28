"""Documentation contract for repo-viz, expressed as pure data and rules.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| In-scope markdown carries the ordered four-line header | fleet-base/docs/guidance/DOCUMENT_CONTRACT.md § 1 | `DocumentHeader.from_lines` and `DocumentationContract.check_header` |
| Architectural blueprints keep a title-first schema and are exempt | fleet-base/src/fleet_base/checks/ar_blueprint.py | `DocumentationContract.requires_header` |
| Root index is informational and restates no declared roster | fleet-base/docs/code-as-docs-contract.md § 2 | `DocumentationContract.check_index` |
| Rationale files are preserved, never deleted | fleet-base/docs/code-as-docs-contract.md § 2 | `DocumentationContract.check_rationale` |
| Relative links resolve to a declared document | fleet-base/docs/guidance/DOCUMENT_CONTRACT.md § 3 | `DocumentationContract.check_links` |
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

HEADER_KEYS: tuple[str, ...] = ("agentic-id", "doc-class", "lifecycle", "authority")
DOC_CLASSES: frozenset[str] = frozenset({"normative", "advisory", "informational", "archive"})
LIFECYCLES: frozenset[str] = frozenset(
    {"all", "intake", "specify", "implement", "verify", "review", "release", "closeout"}
)
AUTHORITIES: frozenset[str] = frozenset({"canonical", "derived", "superseded"})
ROOT_INDEX: str = "README.md"
ROOT_GOVERNANCE: frozenset[str] = frozenset({"README.md", "CONTRIBUTING.md"})
BLUEPRINT_PREFIX: str = "ADR-AR-"
RATIONALE_PREFIXES: tuple[str, ...] = ("docs/adr/", "docs/refactor-deferrals.md")
INDEX_FORBIDDEN_TERMS: tuple[str, ...] = (
    "/api/v1/",
    "rv-",
    "get_summary",
    "get_indicator_results",
    "get_indicator_config",
    "check_indicator_config",
    "audit_component",
    "prepare_work_item",
    "arch_drift",
    "cognitive_friction",
    "cochange",
    "EvaluationContext.values",
    "canonical_config_digest",
    "json.dumps",
    "localhost/tool-repo-viz",
    "deploy/tools/overlays",
)
INDEX_REQUIRED_POINTERS: tuple[str, ...] = (
    "config/indicators.toml",
    "docs/adr/",
    "CONTRIBUTING.md",
    "just --list",
    "schemas/review-digests.schema.json",
    "tool.yaml",
)
_HEADER_RE = re.compile(r"^\s*<!--\s*([a-z-]+)\s*:\s*(.+?)\s*-->\s*$")
_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
_EXTERNAL_SCHEMES = ("http://", "https://", "mailto:")


@dataclass(frozen=True, slots=True)
class DocumentHeader:
    """The ordered four-line meta header of one in-scope document."""

    agentic_id: str
    doc_class: str
    lifecycle: str
    authority: str

    def __post_init__(self) -> None:
        if _ID_RE.fullmatch(self.agentic_id) is None:
            raise ValueError("agentic-id must be a stable identifier")
        for field, value, allowed in (
            ("doc-class", self.doc_class, DOC_CLASSES),
            ("lifecycle", self.lifecycle, LIFECYCLES),
            ("authority", self.authority, AUTHORITIES),
        ):
            if value not in allowed:
                raise ValueError(f"{field} has invalid value {value!r}")

    @classmethod
    def from_lines(cls, lines: Sequence[str]) -> DocumentHeader | None:
        """Parse a valid header from the first four lines, or return None."""
        if len(lines) < len(HEADER_KEYS):
            return None
        values: list[str] = []
        for expected_key, line in zip(HEADER_KEYS, lines[: len(HEADER_KEYS)]):
            match = _HEADER_RE.match(line)
            if match is None or match.group(1) != expected_key:
                return None
            values.append(match.group(2))
        try:
            return cls(*values)
        except ValueError:
            return None


@dataclass(frozen=True, slots=True)
class DocumentationContract:
    """Rules that keep prose pointed at canonical homes instead of restating them."""

    index_path: str = ROOT_INDEX
    header_keys: tuple[str, ...] = HEADER_KEYS
    forbidden_index_terms: tuple[str, ...] = INDEX_FORBIDDEN_TERMS
    required_index_pointers: tuple[str, ...] = INDEX_REQUIRED_POINTERS
    rationale_prefixes: tuple[str, ...] = RATIONALE_PREFIXES

    def __post_init__(self) -> None:
        if not self.index_path:
            raise ValueError("index_path must be non-empty")
        if not self.header_keys or len(set(self.header_keys)) != len(self.header_keys):
            raise ValueError("header_keys must be non-empty and unique")
        if not self.rationale_prefixes:
            raise ValueError("rationale_prefixes must be non-empty")

    def in_scope(self, path: str) -> bool:
        """Return True for root governance and docs markdown."""
        return path in ROOT_GOVERNANCE or (path.startswith("docs/") and path.endswith(".md"))

    def requires_header(self, path: str) -> bool:
        """Blueprints are title-first by schema; every other in-scope file needs a header."""
        return self.in_scope(path) and not Path(path).name.startswith(BLUEPRINT_PREFIX)

    def check_header(self, path: str, header: DocumentHeader | None) -> tuple[str, ...]:
        """Report header defects for one document."""
        if not self.requires_header(path):
            return ()
        if header is None:
            return ("missing or malformed four-line header",)
        if path == self.index_path and header.doc_class != "informational":
            return ("root index must be informational",)
        return ()

    def check_index(self, text: str) -> tuple[str, ...]:
        """Report roster restatements and missing canonical pointers in the root index."""
        issues = [f"index restates a declared source: {term}" for term in self.forbidden_index_terms if term in text]
        issues.extend(
            f"index lacks pointer: {pointer}" for pointer in self.required_index_pointers if pointer not in text
        )
        return tuple(issues)

    def check_rationale(self, present: Iterable[str]) -> tuple[str, ...]:
        """Report missing rationale homes; ADRs and the deferral ledger are never deleted."""
        paths = tuple(present)
        return tuple(
            f"rationale home missing: {prefix}"
            for prefix in self.rationale_prefixes
            if not any(path.startswith(prefix) for path in paths)
        )

    def check_links(self, text: str, available: Iterable[str]) -> tuple[str, ...]:
        """Report relative links whose target is not a declared document."""
        known = frozenset(available)
        issues: list[str] = []
        in_fence = False
        for line in text.splitlines():
            if line.strip().startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            for target in _LINK_RE.findall(line):
                raw = target.split("#", 1)[0].strip().rstrip("/")
                if not raw or raw.startswith(_EXTERNAL_SCHEMES):
                    continue
                if raw not in known:
                    issues.append(f"broken relative link: {target}")
        return tuple(issues)
