<!-- agentic-id: ADR_RV_012_BLOCKING_PERSISTENCE -->
<!-- doc-class: advisory -->
<!-- lifecycle: specify -->
<!-- authority: canonical -->

# ADR-012: Detect blocking persistence in service request paths

## Decision

repo-viz should be able to name the failure class behind the 2026-11-28 fleet-ops incident: a persistence call that can block an HTTP request without a bounded timeout, a connection owned longer than one operation, or a synchronous database call inside an `async def` handler.

The proposed shape follows ADR-005 (one config entry plus one pure evaluator, no renderer change) and ADR-008 (thresholds are context-specific and every result carries evidence):

- one **disabled-by-default** slot in `config/indicators.toml` at the next free position (currently 13, so position 14): `id = "blocking_persistence"`, `compute = "repo_viz.indicators.builtin:blocking_persistence"`, `triggers = ["render", "change"]`, `timeout_seconds = 5`, `thresholds = { partial = 1, violation = 3 }`.
- one evaluator in `src/repo_viz/indicators/builtin.py` returning `verified` / `partial` / `violation` / `na` from file-level tags, with `na` when the snapshot has no service-source evidence (never a false pass or a false violation).
- one tag `BLOCKING_PERSISTENCE = "blocking_persistence"` in `Antipattern` (`src/repo_viz/assessment.py:43`), consumed by the existing smell path around `:208-233` so an audit report can carry the finding to `prepare-work-item` (ADR-011).

The slot stays disabled until an AST producer supplies the signals and the thresholds are calibrated on a real snapshot. Enabling it earlier would produce confident results from absent evidence.

## Signals

The producer is a read-only AST scan of service source during `--repo` snapshot construction. repo-viz never opens the target database and never executes target code. It emits file-level tags; symbol nodes inherit them through the existing `_node_path` mechanism.

| Tag | Signal | Evidence locator |
|---|---|---|
| `blocking_db_io_in_handler` | `sqlite3.connect` / `execute` / `commit` reachable from a function decorated with `@app.get/post/put/delete` or registered as a route | handler `file:line` |
| `missing_db_timeout` | `sqlite3.connect(...)` with no `timeout=` and no `PRAGMA busy_timeout` | connect call `file:line` |
| `long_lived_connection` | connection created at module scope or stored on `self` and reused across requests | assignment `file:line` |
| `sync_db_in_async_handler` | synchronous DB call inside an `async def` route | call `file:line` |
| `unbounded_db_retry` | `while True` or an uncappered retry loop around DB I/O with no deadline | loop `file:line` |

A file with one signal is `partial`; three or more is `violation`. These are starting thresholds, not literature constants. The `evidence` string on the slot must name the incident (`fleet-ops-api.service`, 2026-11-28, `work_items.db-journal`) and the snapshot date used for calibration. ADR-006's literature supports structural indicators generally; there is no cited study for this specific class, so the incident is its primary evidence and the config must say so.

## Consequences

- No new fleet package dependency and no renderer change; the indicator is derived data, like the other slots.
- Disabled by default means existing snapshots and CI envelopes do not change when this lands.
- An `Antipattern` tag makes the class visible to `audit` and `prepare-work-item`, but repo-viz still does not create or dispatch work items (ADR-011).
- False positives are plausible: a CLI script that opens SQLite without a timeout is not a request path. The producer must scope `blocking_db_io_in_handler` to route handlers, and every result must carry a `file:line` locator an operator can check.

## Coordination, not duplication

Two open WorkItems already cover adjacent repo-viz work:

- `work-b781404a-6076-4a1e-80c3-2745cd17b47a` — "repo-viz: assess and refactor a bounded set of antipatterns/opportunities" (triage, next).
- `work-df451cd7-1035-4e9b-8708-c25eb9fec971` — "Assess repo-viz sensitivity to detect opportunities for dependency injection" (triage, next).

This ADR proposes the persistence signals only. Before implementation, the owner must decide whether they are merged into one of those items or deferred behind them; the audit artifact for WorkItem `work-1ffd75ef-f481-4ebf-ba34-3f2e337c7fc1` records that decision. No implementation starts on this ADR alone.

## Review triggers

- A service in an active repo adds or changes a persistent connection.
- The indicator producer is implemented or the `blocking_persistence` slot is enabled.
- Either referenced WorkItem changes status or scope.
- The `Antipattern` enum or `audit` severity mapping changes.
