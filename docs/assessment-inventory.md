<!-- agentic-id: ASSESSMENT_INVENTORY_REPO_VIZ -->
<!-- doc-class: advisory -->
<!-- lifecycle: review -->
<!-- authority: canonical -->

# repo-viz antipattern and opportunity inventory (work-b781404a)

## Scope and method

Evidence was gathered at base `05a25bb` with the repository's own static tooling
(`just rv-assess . <scratch> 30 config/indicators.toml`) and source inspection. Class
values are `debt`, `opportunity` and `rationale-preserve`; line numbers refer to
`05a25bb` unless a row says otherwise. This inventory is advisory evidence for a
human decision, not a new indicator and not a change to the public contract.

Baseline gate incident (recorded before any edit): `just check` exited 0 and
`just ci` exited 1 at `05a25bb`. The failing assertion was
`tests/integration/test_docs_contract.py:96`, which compared `parts[0]` to
`"integration"` while the real value is `"tests"`. That is row AP-1 below.

## Inventory

| ID | Site | Class | Evidence | Disposition |
|---|---|---|---|---|
| AP-1 | `tests/integration/test_docs_contract.py:95-96` | debt | The tier guard compared `parts[0]`; observed `'tests' == 'integration'`, so `just ci` failed at base | Fixed on this branch: compare `parts[:2] == ("tests", "integration")`; hermetic, test-local, no public surface |
| AP-2 | `src/repo_viz/operations.py:23-40` (used at `cli.py:98` and `operations.py:73`) | rationale-preserve | `context_from_snapshot` is the single evaluation-context assembler; the entry points already share it | Keep. Landed in `d6a5cce`; pinned by `tests/unit/test_audit.py:86` |
| AP-3 | `src/repo_viz/workitem.py:91-98` (used at `cli.py:268` and `mcp_server.py:169`) | rationale-preserve | `work_item_request_from_artifacts` is the single request assembler; CLI and MCP envelopes are unchanged | Keep. Landed in `d6a5cce`; pinned by `tests/unit/test_audit.py:67` |
| AP-4 | `src/repo_viz/autogen/endpoint_source.py:350-366` | opportunity | `_Sources` accepts an injected source factory and module resolver; defaults preserve current behavior | Realized in `d6a5cce`; pinned by `tests/unit/test_autogen.py:42` |
| AP-5 | `src/repo_viz/parsers/python_ast.py:108-115` | opportunity | `function_instantiation_tags` flags direct construction without an injected parameter; the class probe already existed | Realized in `d6a5cce`; pinned by `tests/unit/test_python_ast.py:114`, `:126`, `:137`. Overlaps `work-df451cd7` — see deferral below |
| AP-6 | `src/repo_viz/indicators/builtin.py:43` | rationale-preserve | One three-line threshold lookup serves many evaluators; it is already the shared abstraction | Keep. Reaffirm the 2026-11-27 deferral in `docs/refactor-deferrals.md` |
| AP-7 | `src/repo_viz/server.py:100` | rationale-preserve | Module-level `app = create_app()` is the deliberate service decision in ADR-009 | Keep; no constructor injection at import time |
| AP-8 | `src/repo_viz/mcp_server.py:83-173` | rationale-preserve | The tool roster is declared once in `build_server` and defaults to read-only (ADR-010) | Keep; tool names and envelopes unchanged |
| AP-9 | `src/repo_viz/review_digests.py:176` | rationale-preserve | `build_review_digest_bundle` composes pure helpers; one more extraction cannot clear the coupling-hub threshold | Defer under the Chesterton fence; digest rules stay readable in one place |
| AP-10 | `src/repo_viz/cli.py:41-43` and `src/repo_viz/mcp_server.py:79-80` | opportunity | Both entry points carry the same three-line `_artifact_path` helper | Defer under the Chesterton fence: a shared helper would couple two entry points to save three lines, with no behavior or boundary change |
| AP-11 | `src/repo_viz/assessment.py:455` | debt | `walk_fleet` catches every per-repo exception and records only `str(exc)` | Defer: changing the `repo_summaries` error shape would alter the assessment output schema. Owner decision needed on error visibility |
| AP-12 | `src/repo_viz/assessment.py:173-199` and `src/repo_viz/assessment.py:202-238` | debt | At `05a25bb` the tool reports 508/612 degraded nodes and 298 Tier A candidates, with 160 `tight_coupling` and 160 `uninjected_dependency` tags — too noisy to act on directly | Defer: thresholds are context-specific (ADR-006) and changing them changes emitted results. Owner decision needed on calibration |
| AP-13 | `src/repo_viz/docs_contract.py:1-170` | rationale-preserve | Pure data and rules with a Specification Map; no I/O | Keep; it is the executable home for the documentation contract (ADR-AR-2026-11-28) |

## Selected bounded items (at most three)

1. **BI-1 — repair the broken tier assertion (AP-1).** New on this branch. One
   hermetic, test-local change; it neither adds nor changes a CLI command, MCP tool
   or artifact field. Verified by the full suite and by `just check`.
2. **BI-2 — shared entry-point assembly helpers (AP-2, AP-3).** Already landed in
   `d6a5cce` and present in this base; verified here, deliberately not reimplemented.
   Hermetic tests: `tests/unit/test_audit.py:67` and `:86`.
3. **BI-3 — injectable endpoint source and function-level DI probe (AP-4, AP-5).**
   Already landed in `d6a5cce`; verified here, deliberately not duplicated. Hermetic
   tests: `tests/unit/test_autogen.py:42` and `tests/unit/test_python_ast.py:114`,
   `:126`, `:137`.

No broad rewrite was attempted. The public contract is unchanged: command names,
generated routes and recipes, MCP tool names, read envelopes, and the graph,
indicator, audit, assessment and review-digest schemas stay as they are.

## Deferral of work-df451cd7

`work-df451cd7` (dependency-injection sensitivity assessment) is **deferred, not
absorbed and not cherry-picked**, by this branch. Its sensitivity work is already
present in the base at `d6a5cce` (AP-5, AP-4), and the WorkItem is being handled in a
separate parallel worktree. This assessment adds no second detector and does not edit
that branch; it only records the evidence and the overlap. The earlier ledger entry
that used the word "absorbs" is preserved as history and is not rewritten here.
Reconciling that wording with the current parallel-worktree plan is an owner decision.

## Deferred and rejected under the Chesterton fence

- AP-6: the shared threshold lookup stays one abstraction.
- AP-9: the digest bundle's pure helpers stay in place.
- AP-10: the duplicated three-line artifact-path helper stays local to each entry point.
- AP-11: per-repo error visibility stays as-is until the output schema can change.
- AP-12: size, coupling and tier thresholds stay context-specific (ADR-006).
- AP-7, AP-8, AP-13: the module-level service application, the declared MCP tool
  roster and the pure documentation contract are intentional decisions (ADR-009,
  ADR-010, ADR-011 and ADR-AR-2026-11-28).

## Gate evidence

- Before (base `05a25bb`): `just check` exit 0; `just ci` exit 1 (1 failed, 135 passed) — AP-1.
- After (this branch, before documentation was added): `just check` exit 0;
  `just ci` exit 0 (136 passed).
- Final gate results after this inventory was added are recorded in the commit receipt.

## Work-d118eb39 re-assessment (2026-11-28, HEAD 284c746)

Source assessment: `/home/mark/.fleet/scratch/repo-viz-walk-20261127/assessments/repo-viz.json`
at source commit `a650034a4116c8f401032a3e05712cd0741a457e`. WorkItem
`work-d118eb39-3252-4e65-a974-91d6edf51c00` asked for a bounded re-check of the four
top candidates before any refactor.

| Candidate | Source-commit shape (a650034a) | Current shape (284c746) | Current disposition | Evidence |
|---|---:|---:|---|---|
| `src/repo_viz/autogen/fastapi_autogen.py::generate_fastapi_from_typer` | 231-579, 349 LOC, god_component, squeeze 74.8 | 539-578, 40 LOC, thin orchestrator | evaluator noise / already decomposed; no refactor | Current function delegates to `_collect_commands` (`src/repo_viz/autogen/fastapi_autogen.py:310`), `_consolidate_imports` (`:287`), `_render_prologue` (`:389`), `_render_request_model` (`:460`), `_render_route_handler` (`:504`); decomposition landed in `ee1d94a` and is recorded in `docs/refactor-deferrals.md:9`. |
| `src/repo_viz/parsers/python_ast.py::_Collector` | 56-273, 218 LOC, god_component, squeeze 63.6 | 221-376, 156 LOC class, 11 methods, max method 28 LOC | evaluator noise / already decomposed; no refactor | Module-level tag/probe helpers now own class/function tagging (`src/repo_viz/parsers/python_ast.py:64-204`); `_Collector` methods are bounded (`__init__` 16 LOC, `_add_symbol` 27 LOC, `visit_ClassDef` 28 LOC, `visit_Call` 25 LOC; `src/repo_viz/parsers/python_ast.py:221-376`). Decomposition landed in `ee1d94a`; existing parser tests pass (`tests/unit/test_python_ast.py:1`). |
| `src/repo_viz/model.py::GraphSnapshot::from_dict` | 206-261, 56 LOC, coupling_hub, squeeze 26.0 | 259-269, 11 LOC | evaluator noise / already decomposed; no refactor | `from_dict` delegates to `_status_from_dict` (`src/repo_viz/model.py:199`), `_node_from_dict` (`:212`), `_edge_from_dict` (`:227`), `_port_from_dict` (`:239`); round-trip/validation coverage in `tests/unit/test_model.py:44-70` and `tests/unit/test_indicator_registry.py:67-68`. Decomposition landed in `ee1d94a`. |
| `src/repo_viz/indicators/builtin.py::_threshold` | 41-43, 3 LOC, coupling_hub, fan_in 18, squeeze 24.0 | 43-45, 3 LOC, unchanged | explicit Chesterton-fence deferral; no refactor | The function remains a deliberate shared three-line lookup used by many evaluators (`src/repo_viz/indicators/builtin.py:43-45`); wrapping it would add indirection without reducing coupling or changing behavior. Existing deferral reaffirmed from `docs/refactor-deferrals.md:17-23`. |

### Conclusion

No refactor performed. All four assessment candidates are either already decomposed on
the current tree (the assessment was against `a650034a`, before `ee1d94a`) or are an
intentional shared abstraction already covered by an explicit Chesterton-fence deferral.
The public CLI/MCP surface and output schemas were not changed. Allowed paths were not
modified except this inventory record.

### Chesterton-fence deferrals (all candidates not refactored)

- `generate_fastapi_from_typer`: defer further decomposition; current 40-LOC orchestrator
  at `src/repo_viz/autogen/fastapi_autogen.py:539-578` is bounded and behavior is covered
  by autogen/generation tests. Revisit only with a concrete new responsibility or a
  measured regression.
- `_Collector`: defer further decomposition; class is 156 LOC across 11 focused methods
  at `src/repo_viz/parsers/python_ast.py:221-376`, with tag/probe logic already extracted
  to module helpers. Revisit only if a new visitor responsibility creates a measured hotspot.
- `GraphSnapshot.from_dict`: defer further decomposition; 11-LOC delegator at
  `src/repo_viz/model.py:259-269` with dedicated reconstruction helpers. Revisit only if
  schema versioning adds real branching complexity.
- `_threshold`: defer indefinitely unless threshold sources become per-indicator state;
  current shared lookup at `src/repo_viz/indicators/builtin.py:43-45` is the smallest
  correct abstraction for 18 evaluator call sites.

## Owner decisions requested

- Confirm the `work-df451cd7` deferral wording above supersedes the earlier "absorbs"
  entry for planning purposes, while both entries remain as history.
- Decide whether AP-11 error visibility and AP-12 threshold calibration should become
  separate WorkItems; both require an output-schema or threshold-policy change and are
  out of scope for this bounded assessment.
