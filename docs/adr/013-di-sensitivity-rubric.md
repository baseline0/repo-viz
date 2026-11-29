<!-- agentic-id: ADR_RV_013_DI_SENSITIVITY -->
<!-- doc-class: advisory -->
<!-- lifecycle: specify -->
<!-- authority: canonical -->

# ADR-013: Dependency-injection opportunity sensitivity rubric

## Decision

Dependency-injection opportunities remain structural tags on parsed nodes, not a new
indicator and not a new fleet capability. A function is flagged only when it directly
constructs a concrete dependency and no caller-facing parameter supplies that
dependency. A class is flagged under the same rule when its constructor accepts no
caller-supplied dependency. Existing exclusions for built-in value types are the
false-positive guard.

The rubric is deliberately conservative: tags are evidence for a human assessment,
not a verdict that a constructor should change. Structural size and coupling signals
may corroborate a flag but do not create one on their own. Thresholds stay
context-specific rather than universal constants.

The work-item pair is de-duplicated. The dependency-injection sensitivity work was
already landed before this assessment; this ADR records the rubric it implements and
prevents a second duplicate pass. The earlier authorized refactor WorkItem remains
the ancestor of the accepted decomposition.

The sensitivity WorkItem was later re-dispatched for a scoped audit. ADR-014 records
the audited metric gap, the concrete-versus-port heuristics, the scoring rubric and
the proposed opt-in detection schema; it complements rather than replaces this rule.

## Consequences

- No public contract changes: graph and assessment schemas, CLI commands, generated
  endpoints, MCP tool names and emitted envelopes stay as they are.
- A tagged function gains the same two coupling tags a tagged class already had, so
  downstream assessment and status behavior reuse one path.
- Construction sites that intentionally create local value objects can be flagged;
  the exclusions are the guard, not a promise of zero false positives.
- Entry points now assemble evaluation contexts and work-item requests through one
  shared helper each. Tool names, request shape and file output are unchanged.

## Deferred and rejected

- The shared threshold lookup remains one deliberate abstraction; splitting it adds
  indirection without reducing coupling.
- The digest bundle's outgoing calls are deliberate pure helpers. Extracting another
  helper cannot clear the coupling-hub threshold and would obscure digest rules.
- Structural thresholds for size and coupling remain unchanged; resetting them is a
  separate owner decision.
- The module-level service application and the current MCP tool registry are
  intentional and stay as they are.

## Review triggers

- The false-positive rate is measured on a representative target set.
- A constructor gains a standard injection convention that the parser cannot see.
- The owner changes the structural thresholds or the public artifact schemas.
