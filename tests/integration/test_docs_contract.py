"""Documentation contract rules, exercised with synthetic valid and invalid documents."""

from __future__ import annotations

from pathlib import Path

import pytest

from repo_viz.constants import REPO_ROOT
from repo_viz.docs_contract import ROOT_GOVERNANCE, DocumentationContract, DocumentHeader

VALID_HEADER = (
    "<!-- agentic-id: README_REPO_VIZ -->",
    "<!-- doc-class: informational -->",
    "<!-- lifecycle: all -->",
    "<!-- authority: canonical -->",
)


def test_valid_header_parses_and_invalid_orders_are_rejected() -> None:
    header = DocumentHeader.from_lines(VALID_HEADER)
    assert header is not None
    assert header.doc_class == "informational"
    swapped = list(VALID_HEADER)
    swapped[0], swapped[1] = swapped[1], swapped[0]
    assert DocumentHeader.from_lines(swapped) is None
    bad_class = tuple(
        line.replace("informational", "wrong") if index == 1 else line for index, line in enumerate(VALID_HEADER)
    )
    assert DocumentHeader.from_lines(bad_class) is None
    assert DocumentHeader.from_lines(VALID_HEADER[:3]) is None


def test_contract_rejects_invalid_configuration() -> None:
    with pytest.raises(ValueError, match="index_path"):
        DocumentationContract(index_path="")
    with pytest.raises(ValueError, match="unique"):
        DocumentationContract(header_keys=("agentic-id", "agentic-id"))
    with pytest.raises(ValueError, match="rationale_prefixes"):
        DocumentationContract(rationale_prefixes=())


def test_blueprint_is_exempt_from_the_header() -> None:
    contract = DocumentationContract()
    assert contract.requires_header("docs/adr/ADR-AR-2026-11-28-x.md") is False
    assert contract.requires_header("CLAUDE.md") is False
    assert contract.requires_header("README.md") is True
    assert contract.requires_header("docs/adr/001-graph-snapshot.md") is True


def test_index_rejects_restated_roster_and_missing_pointers() -> None:
    contract = DocumentationContract(
        forbidden_index_terms=("/api/v1/",),
        required_index_pointers=("docs/adr/",),
    )
    assert contract.check_index("Routes: /api/v1/collect") == (
        "index restates a declared source: /api/v1/",
        "index lacks pointer: docs/adr/",
    )
    assert contract.check_index("See docs/adr/ for rationale.") == ()


def test_links_reject_broken_target_but_skip_fenced_code() -> None:
    contract = DocumentationContract()
    text = "[real](README.md) [bad](missing.md)\n\n```\n[fenced](also-missing.md)\n```\n"
    assert contract.check_links(text, ("README.md",)) == ("broken relative link: missing.md",)
    assert contract.check_links("[external](https://example.test)", ()) == ()


def test_rationale_requires_every_home() -> None:
    contract = DocumentationContract()
    assert contract.check_rationale(("docs/adr/001-x.md",)) == ("rationale home missing: docs/refactor-deferrals.md",)
    assert contract.check_rationale(("docs/adr/001-x.md", "docs/refactor-deferrals.md")) == ()


def test_header_rule_rejects_missing_and_wrong_class() -> None:
    contract = DocumentationContract()
    assert contract.check_header("README.md", DocumentHeader.from_lines(VALID_HEADER)) == ()
    assert contract.check_header("README.md", None) == ("missing or malformed four-line header",)
    normative = tuple(
        "<!-- doc-class: normative -->" if index == 1 else line for index, line in enumerate(VALID_HEADER)
    )
    assert contract.check_header("README.md", DocumentHeader.from_lines(normative)) == (
        "root index must be informational",
    )


def test_contract_module_is_pure_and_has_specification_map() -> None:
    source = (REPO_ROOT / "src/repo_viz/docs_contract.py").read_text(encoding="utf-8")
    assert "## Specification Map" in source
    for forbidden in ("read_text", "open(", "subprocess", "sqlite3", "urllib"):
        assert forbidden not in source


def test_verification_lives_in_integration_tier() -> None:
    # A test that reads files must stay under tests/integration/, not tests/unit/.
    assert Path(__file__).resolve().relative_to(REPO_ROOT).parts[:2] == ("tests", "integration")


def _repository_documents(root: Path) -> dict[str, str]:
    documents = {
        path.relative_to(root).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(root.glob("docs/**/*.md"))
    }
    for name in ROOT_GOVERNANCE:
        path = root / name
        if path.exists():
            documents[name] = path.read_text(encoding="utf-8")
    return documents


def _available_paths(root: Path) -> set[str]:
    ignored = {".git", ".venv", "node_modules"}
    return {path.relative_to(root).as_posix() for path in root.rglob("*") if not ignored.intersection(path.parts)}


def test_repository_documents_satisfy_the_contract() -> None:
    root = REPO_ROOT
    contract = DocumentationContract()
    documents = _repository_documents(root)
    available = _available_paths(root)
    assert documents
    issues: list[str] = []
    for path, text in documents.items():
        header = DocumentHeader.from_lines(text.splitlines())
        issues.extend(f"{path}: {problem}" for problem in contract.check_header(path, header))
        issues.extend(f"{path}: {problem}" for problem in contract.check_links(text, available))
    issues.extend(contract.check_index(documents[contract.index_path]))
    issues.extend(contract.check_rationale(documents))
    assert issues == []
