<!-- agentic-id: ADR_RV_012_BLOCKING_PERSISTENCE -->
<!-- doc-class: advisory -->
<!-- lifecycle: specify -->
<!-- authority: canonical -->

# ADR-012: Detect blocking persistence in service request paths

## Decision

repo-viz should be able to name the failure class behind the 2026-11-28 fleet-ops incident: a persistence call that can block an HTTP request without a bounded budget, a connection owned longer than one operation, or a synchronous database call inside an asynchronous handler.

The proposed shape follows the fleet's established indicator conventions (ADR-005): one declared, **disabled-by-default** indicator with a pure evaluator and no change to rendering, with context-specific thresholds and evidence on every result (ADR-008). The indicator stays disabled until a producer supplies the signals and the thresholds have been calibrated on a real snapshot. Enabling it earlier would produce confident results from absent evidence.

## Evidence model

The producer is a read-only static analysis of service source at snapshot time. repo-viz never opens a target database and never executes target code. It emits file-level findings with locators an operator can check; a node inherits a finding from its enclosing file. When the snapshot contains no service-source evidence, the result is `na` — never a false pass and never a false violation.

The signals describe structural properties, not a particular driver or API:

| Finding | Signal |
|---|---|
| Persistence inside a request handler | A database call reachable from a route handler |
| Unbounded wait | A connection with no bounded busy budget |
| Over-held connection | A connection created once and reused across requests |
| Synchronous call in an asynchronous handler | Blocking database I/O in an async route |
| Unbounded retry | A retry loop around database I/O with no deadline |

A file with one signal is a partial finding; three or more is a violation. These are starting thresholds, not literature constants. Each result's evidence must name the incident and the snapshot used for calibration. ADR-006 supports structural indicators generally; there is no cited study for this specific class, so the incident is its primary evidence and the declaration must say so.

## Consequences

- No new fleet package dependency and no renderer change; the indicator is derived data like the other slots.
- Disabled by default means existing snapshots and CI envelopes do not change when this lands.
- Making the class visible to audit and work-item preparation does not make repo-viz create or dispatch work (ADR-011).
- False positives are plausible: a command-line script that opens a database without a timeout is not a request path. The producer must scope the handler signal to request handlers and carry a locator on every result.

## Coordination, not duplication

Two open WorkItems already cover adjacent repo-viz work:

- `work-b781404a-6076-4a1e-80c3-2745cd17b47a` — "repo-viz: assess and refactor a bounded set of antipatterns/opportunities" (triage, next).
- `work-df451cd7-1035-4e9b-8708-c25eb9fec971` — "Assess repo-viz sensitivity to detect opportunities for dependency injection" (triage, next).

This ADR proposes the persistence signals only. Before implementation, the owner must decide whether they are merged into one of those items or deferred behind them; the audit artifact for WorkItem `work-1ffd75ef-f481-4ebf-ba34-3f2e337c7fc1` records that decision. No implementation starts on this ADR alone.

## Review triggers

- A service in an active repo adds or changes how it holds persistence.
- The indicator is implemented or enabled.
- Either referenced WorkItem changes status or scope.
- The fleet's indicator or audit severity conventions change.

## Coordination decision (2026-11-28)

The owner resolved the coordination gate recorded above. Blocking-persistence
detection is implemented on its own workstream, work-4148f097, and is neither
merged into nor deferred behind the de-duplicated antipattern/DI workstream
(work-b781404a and work-df451cd7). This section is the decision record; no
separate incident audit artifact containing it was found. The decision keeps the
four approved workstreams independent and prevents duplicate detection work.

## Review hardening (2026-11-28)

The owner approved a separate review pass on the detector workstream rather than
amending the pushed branch. The decision is that a bounded busy budget credits
only the connection and scope where it is declared; a retry loop is bounded only
by a deadline, not by a delay; framework route registration is an ingress form
alongside decorators; and degraded results are verified through the audit
emission path instead of by constructing findings by hand. The indicator remains
disabled and uncalibrated.
