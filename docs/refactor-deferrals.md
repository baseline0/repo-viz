<!-- agentic-id: REFACTOR_DEFERRALS_REPO_VIZ -->
<!-- doc-class: advisory -->
<!-- lifecycle: review -->
<!-- authority: canonical -->

# Refactor deferrals

## `wi-repoviz-repo-viz-debt` (2026-11-27)

Accepted candidates were decomposed into named, individually testable helpers:

- `generate_fastapi_from_typer` → command collection, import consolidation, prologue,
  request-model, access-check and invocation renderers.
- `_Collector` → pure class/function tag helpers; the visitor now orchestrates.
- `GraphSnapshot.from_dict` → node, edge, port and status reconstruction helpers.

Deferred candidate:

- `src/repo_viz/indicators/builtin.py::_threshold` — the reported `fan_in=18` is
  eighteen evaluators deliberately sharing one three-line threshold lookup. It is
  already the shared abstraction a wrapper would imitate; splitting it would add
  indirection without changing behavior, coupling or boundaries. Revisit only
  when threshold sources become per-indicator state rather than one context map.

## De-duplicated assessment (2026-11-28)

Owner decision: work-b781404a absorbs work-df451cd7. Dependency-injection
sensitivity already landed before this assessment, so no duplicate detector was
added. The earlier authorized WorkItem remains the ancestor of the accepted
decomposition. ADR-013 records the rubric and the de-duplication decision.

Accepted bounded items, each covered by hermetic tests:

- Function-level direct-instantiation sensitivity, reusing the existing class probe
  and the existing tag-to-state path.
- An injectable source factory and module resolver for the endpoint source, with the
  current behavior as defaults.
- One shared evaluation-context helper and one shared work-item-request helper for
  the CLI and MCP entry points. Command names, envelopes and artifact shapes are
  unchanged.

Deferred or rejected under the Chesterton-fence rationale:

- The threshold lookup: reaffirm the 2026-11-27 deferral above.
- The digest bundle: its outgoing calls are deliberate pure helpers; extracting one
  more cannot clear the coupling-hub threshold and would obscure digest rules.
- Size and coupling thresholds: context-specific priors stay as they are (ADR-006).
- The module-level service application and the MCP tool registry: intentional
  decisions from ADR-009, ADR-010 and ADR-011.

## Work-b781404a evidence inventory (2026-11-28)

The file-by-file evidence inventory with line citations, the three selected bounded
items and the explicit deferral of `work-df451cd7` are recorded in
`docs/assessment-inventory.md`. This entry is additive; every disposition above
remains the historical record.
