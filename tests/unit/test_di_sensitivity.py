"""DI sensitivity heuristics score evidence without executing or mutating target source."""

from __future__ import annotations

from repo_viz.di_sensitivity import DIEvidence, DISensitivityReport, InjectionKind, analyze_source


def _finding(report: DISensitivityReport, suffix: str) -> DIEvidence:
    return next(finding for finding in report.findings if finding.site.endswith(suffix))


def test_direct_instantiation_in_domain_service_is_an_opportunity() -> None:
    source = """\
class OrderService:
    def place(self, order_id: str) -> str:
        repo = OrderRepository()
        return repo.save(order_id)
"""
    report = analyze_source(source, module_id="src/orders/service.py")
    finding = _finding(report, "::place")
    assert finding.domain_role is True
    assert finding.injection_kind is InjectionKind.NONE
    assert tuple(site.name for site in finding.instantiations) == ("OrderRepository",)
    assert finding.score == 3
    assert finding.band == "opportunity"
    assert "direct_concrete_instantiation" in finding.reasons


def test_multiple_distinct_instantiations_increase_the_score() -> None:
    source = """\
class OrderService:
    def place(self) -> None:
        repo = OrderRepository()
        gateway = PaymentGateway()
"""
    report = analyze_source(source, module_id="src/orders/service.py")
    finding = _finding(report, "::place")
    assert finding.score == 4
    assert "multiple_instantiations" in finding.reasons
    assert finding.band == "opportunity"


def test_locally_declared_protocol_injection_clears_the_flag() -> None:
    source = """\
from typing import Protocol

class RepositoryPort(Protocol):
    def save(self, order_id: str) -> None: ...

class OrderService:
    def __init__(self, repo: RepositoryPort) -> None:
        self.repo = repo

    def place(self, order_id: str) -> None:
        gateway = PaymentGateway()
        self.repo.save(order_id)
"""
    report = analyze_source(source, module_id="src/orders/service.py")
    assert "RepositoryPort" in report.ports
    init = _finding(report, "::__init__")
    assert init.injection_kind is InjectionKind.PROTOCOL
    assert init.score == 0
    assert init.band == "clear"
    # A constructor port does not license a new concrete collaborator in a method.
    place = _finding(report, "::place")
    assert place.band == "opportunity"


def test_abstract_base_class_counts_as_a_port() -> None:
    source = """\
from abc import ABC, abstractmethod

class Store(ABC):
    @abstractmethod
    def save(self) -> None: ...

class OrderService:
    def __init__(self, store: Store) -> None:
        self.store = store
"""
    report = analyze_source(source, module_id="src/orders/service.py")
    assert "Store" in report.ports
    assert _finding(report, "::__init__").injection_kind is InjectionKind.PROTOCOL


def test_concrete_injection_only_partially_mitigates() -> None:
    source = """\
def handle(store: OrderRepository, request_id: str) -> None:
    gateway = PaymentGateway()
    store.save(request_id, gateway)
"""
    report = analyze_source(source, module_id="src/orders/service.py")
    finding = _finding(report, "::handle")
    assert finding.injection_kind is InjectionKind.CONCRETE
    assert finding.injected_names == ("OrderRepository",)
    assert finding.score == 1
    assert finding.band == "watch"


def test_union_annotation_and_known_ports_are_resolved() -> None:
    source = """\
import typing

def handle(port: typing.Optional[AuditSink] | None) -> None:
    port.write("x")
"""
    report = analyze_source(source, module_id="src/orders/service.py", known_ports=frozenset({"AuditSink"}))
    finding = _finding(report, "::handle")
    assert finding.injection_kind is InjectionKind.PROTOCOL
    assert finding.injected_names == ("AuditSink",)


def test_enum_named_protocol_is_not_treated_as_a_port() -> None:
    source = """\
from enum import StrEnum

class ReplyProtocol(StrEnum):
    OK = "ok"

def reply(choice: ReplyProtocol) -> str:
    return str(choice)
"""
    report = analyze_source(source, module_id="src/orders/service.py")
    assert "ReplyProtocol" not in report.ports
    assert _finding(report, "::reply").injection_kind is InjectionKind.CONCRETE


def test_excluded_value_types_are_not_construction_evidence() -> None:
    source = """\
def normalise(raw: str) -> str:
    path = Path(raw)
    return str(path)
"""
    report = analyze_source(source, module_id="src/orders/service.py")
    finding = _finding(report, "::normalise")
    assert finding.instantiations == ()
    assert finding.score == 0
    assert finding.band == "clear"


def test_known_collaborators_suppress_unresolved_stdlib_constructors() -> None:
    source = """\
import subprocess

class ProcessManager:
    def spawn(self) -> None:
        process = subprocess.Popen(["true"])
        process.wait()
"""
    unrestricted = analyze_source(source, module_id="src/orders/service.py")
    assert unrestricted.findings[0].band == "opportunity"
    resolved = analyze_source(
        source,
        module_id="src/orders/service.py",
        known_collaborators=frozenset({"OrderRepository"}),
    )
    assert resolved.findings[0].instantiations == ()
    assert resolved.findings[0].band == "clear"


def test_non_domain_site_cannot_become_an_opportunity() -> None:
    source = """\
def build() -> object:
    return OrderRepository()
"""
    report = analyze_source(source, module_id="src/utils/helpers.py")
    finding = _finding(report, "::build")
    assert finding.domain_role is False
    assert "non_domain_site" in finding.reasons
    assert finding.band == "watch"
