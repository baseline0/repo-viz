"""Versioned graph snapshot specification for repo-viz.

## Specification Map

| Rule or Invariant | Authority | Enforcement |
|---|---|---|
| SCHEMA_VERSION is the only accepted snapshot schema identifier | model.py:SCHEMA_VERSION | test_snapshot_rejects_duplicate_ids_and_dangling_edges |
| Node represents a membrane/file/class/function with metrics and status strip; tags is viewer's rolled-up view, local_tags is node's own evidence | model.py:Node | test_non_root_node_requires_parent, test_local_tags_round_trip_and_legacy_snapshots_still_load |
| Edge represents interaction between nodes with visualization tracks; names carries imported symbols canonicalized for stable JSON round-trip | model.py:Edge | test_edge_rejects_self_reference_and_empty_tracks, test_edge_names_are_canonicalized_and_default_empty |
| Port is an aggregated boundary crossing on a specific membrane wall | model.py:Port | docstring invariant (no automated test) |
| GraphSnapshot is the immutable, regenerated artifact consumed by the viewer | model.py:GraphSnapshot | test_snapshot_serializes_enums_and_tag_sets |"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any

SCHEMA_VERSION = "repo-viz/graph@1"
ROOT_ID = "."
RESERVED_ARC = (315.0, 45.0)  # status strip owns this wrapped arc; ports use the remaining 290 degrees


class NodeKind(StrEnum):
    MEMBRANE = "membrane"
    FILE = "file"
    SYMBOL = "symbol"


class EdgeKind(StrEnum):
    AGGREGATE = "aggregate"
    IMPORT = "import"
    CALL = "call"
    INHERIT = "inherit"
    HTTP = "http"
    EVENT = "event"
    DB = "db"
    SECRET = "secret"
    EXEC = "exec"


class Track(StrEnum):
    DATA = "data"
    CONTROL = "control"
    SECURITY = "security"


class StatusSlot(StrEnum):
    SECURITY = "security"
    BOUNDARY = "boundary"
    EFFICIENCY = "efficiency"
    HYGIENE = "hygiene"
    SENTINEL = "sentinel"


class StatusState(StrEnum):
    VERIFIED = "verified"
    NOT_APPLICABLE = "na"
    PARTIAL = "partial"
    VIOLATION = "violation"


@dataclass(frozen=True, slots=True)
class Metrics:
    """Quantities computed statically; coverage is filled in only by an on-demand audit."""

    complexity: int = 0
    cognitive_complexity: int = 0
    loc: int = 0
    fan_in: int = 0
    fan_out: int = 0
    churn_30d: int = 0
    coverage: float | None = None

    def __post_init__(self) -> None:
        for name in ("complexity", "cognitive_complexity", "loc", "fan_in", "fan_out", "churn_30d"):
            if getattr(self, name) < 0:
                raise ValueError(f"{name} must be non-negative")
        if self.coverage is not None and not 0.0 <= self.coverage <= 1.0:
            raise ValueError("coverage must be between 0 and 1")


@dataclass(frozen=True, slots=True)
class StatusStrip:
    """Five fixed slots along a reserved perimeter arc; silent means not applicable."""

    security: StatusState = StatusState.NOT_APPLICABLE
    boundary: StatusState = StatusState.NOT_APPLICABLE
    efficiency: StatusState = StatusState.NOT_APPLICABLE
    hygiene: StatusState = StatusState.NOT_APPLICABLE
    sentinel: StatusState = StatusState.NOT_APPLICABLE
    arc_start_deg: float = RESERVED_ARC[0]
    arc_end_deg: float = RESERVED_ARC[1]

    def __post_init__(self) -> None:
        span = (self.arc_end_deg - self.arc_start_deg) % 360
        if span > 90:
            raise ValueError("status arc must occupy at most 90 degrees")
        for slot in StatusSlot:
            if not isinstance(getattr(self, slot.value), StatusState):
                raise ValueError(f"slot {slot.value} must be a StatusState")


@dataclass(frozen=True, slots=True)
class Node:
    """A container or leaf in the membrane hierarchy.

    ``tags`` is what the viewer displays: after ``rollup_status`` it is the union
    of this node and its descendants. ``local_tags`` keeps the evidence recorded
    on the node itself, so assessment never scores a descendant's tags at an
    ancestor; it is ``None`` for a node that has not been through the roll-up.
    """

    id: str
    label: str
    kind: NodeKind
    parent: str | None = None
    lod_rank: int = 0
    path: str | None = None
    tags: frozenset[str] = frozenset()
    metrics: Metrics = field(default_factory=Metrics)
    status: StatusStrip = field(default_factory=StatusStrip)
    local_tags: frozenset[str] | None = None

    @property
    def own_tags(self) -> frozenset[str]:
        """Tags recorded on this node itself; ``tags`` may include rolled-up descendants."""
        return self.tags if self.local_tags is None else self.local_tags

    def __post_init__(self) -> None:
        if not self.id or not self.label:
            raise ValueError("node id and label must be non-empty")
        if not 0 <= self.lod_rank <= 4:
            raise ValueError("lod_rank must be between 0 and 4")
        if self.id != ROOT_ID and self.parent is None:
            raise ValueError("only the root node may have no parent")


@dataclass(frozen=True, slots=True)
class Edge:
    """An interaction; ``tracks`` is a set because a DB call is both data and security.

    ``names`` is the set of symbols imported by one import statement, stored as a
    sorted, de-duplicated tuple so serialization is deterministic. It is empty for
    every other edge kind and for snapshots written before the field existed.
    """

    source: str
    target: str
    kind: EdgeKind
    tracks: frozenset[Track] = frozenset({Track.CONTROL})
    weight: int = 1
    line: int = 0
    names: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.source == self.target:
            raise ValueError("self edges are not recorded")
        if self.weight < 0:
            raise ValueError("weight must be non-negative")
        if not self.tracks:
            raise ValueError("an edge must have at least one track")
        if any(not name for name in self.names):
            raise ValueError("edge names must be non-empty")
        object.__setattr__(self, "names", tuple(sorted(set(self.names))))


@dataclass(frozen=True, slots=True)
class Port:
    """A counted crossing on membrane ``membrane`` facing ``peer``."""

    membrane: str
    peer: str
    direction: str  # "in" or "out"
    kind: EdgeKind
    tracks: frozenset[Track]
    count: int
    weight: int

    def __post_init__(self) -> None:
        if self.direction not in {"in", "out"}:
            raise ValueError("direction must be in or out")
        if self.count <= 0:
            raise ValueError("count must be positive")


def _jsonable(value: Any) -> Any:
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, (list, tuple, set, frozenset)):
        return sorted((_jsonable(item) for item in value), key=str)
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    return value


def _status_from_dict(raw: dict[str, Any]) -> StatusStrip:
    """Rebuild the fixed status slots from their JSON form."""
    return StatusStrip(
        security=StatusState(raw["security"]),
        boundary=StatusState(raw["boundary"]),
        efficiency=StatusState(raw["efficiency"]),
        hygiene=StatusState(raw["hygiene"]),
        sentinel=StatusState(raw["sentinel"]),
        arc_start_deg=raw["arc_start_deg"],
        arc_end_deg=raw["arc_end_deg"],
    )


def _node_from_dict(raw: dict[str, Any]) -> Node:
    """Rebuild one node, including nested metrics and status."""
    return Node(
        id=raw["id"],
        label=raw["label"],
        kind=NodeKind(raw["kind"]),
        parent=raw.get("parent"),
        lod_rank=raw["lod_rank"],
        path=raw.get("path"),
        tags=frozenset(raw.get("tags", [])),
        metrics=Metrics(**raw["metrics"]),
        status=_status_from_dict(raw["status"]),
        local_tags=None if raw.get("local_tags") is None else frozenset(raw["local_tags"]),
    )


def _edge_from_dict(raw: dict[str, Any]) -> Edge:
    """Rebuild one edge with its enum-valued kind, tracks and optional names."""
    return Edge(
        source=raw["source"],
        target=raw["target"],
        kind=EdgeKind(raw["kind"]),
        tracks=frozenset(Track(item) for item in raw["tracks"]),
        weight=raw["weight"],
        line=raw.get("line", 0),
        names=tuple(raw.get("names", ())),
    )


def _port_from_dict(raw: dict[str, Any]) -> Port:
    """Rebuild one membrane port."""
    return Port(
        membrane=raw["membrane"],
        peer=raw["peer"],
        direction=raw["direction"],
        kind=EdgeKind(raw["kind"]),
        tracks=frozenset(Track(item) for item in raw["tracks"]),
        count=raw["count"],
        weight=raw["weight"],
    )


@dataclass(frozen=True, slots=True)
class GraphSnapshot:
    """The derived artifact. Regenerate it; never hand-edit it."""

    source_repo: str
    source_commit: str
    analyzed_at: str
    nodes: tuple[Node, ...]
    edges: tuple[Edge, ...]
    ports: tuple[Port, ...]
    schema: str = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema != SCHEMA_VERSION:
            raise ValueError(f"unsupported schema {self.schema!r}; expected {SCHEMA_VERSION}")
        ids = [node.id for node in self.nodes]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate node id")
        known = set(ids)
        for edge in self.edges:
            if edge.source not in known or edge.target not in known:
                raise ValueError(f"edge references unknown node: {edge.source} -> {edge.target}")
        for port in self.ports:
            if port.membrane not in known or port.peer not in known:
                raise ValueError("port references unknown node")

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-ready mapping (enums as strings, tag sets as lists)."""
        return _jsonable(asdict(self))

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GraphSnapshot:
        """Rebuild a snapshot from its JSON form, including nested dataclasses."""
        return cls(
            source_repo=data["source_repo"],
            source_commit=data["source_commit"],
            analyzed_at=data["analyzed_at"],
            nodes=tuple(_node_from_dict(raw) for raw in data["nodes"]),
            edges=tuple(_edge_from_dict(raw) for raw in data["edges"]),
            ports=tuple(_port_from_dict(raw) for raw in data["ports"]),
            schema=data.get("schema", SCHEMA_VERSION),
        )
