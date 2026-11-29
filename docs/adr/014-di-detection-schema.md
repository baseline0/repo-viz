<!-- agentic-id: ADR_RV_014_DI_DETECTION_SCHEMA -->
<!-- doc-class: advisory -->
<!-- lifecycle: specify -->
<!-- authority: canonical -->

# ADR-014: DI sensitivity audit, heuristics and proposed detection schema

## Context

WorkItem `work-df451cd7-1035-4e9b-8708-c25eb9fec971` was re-dispatched on 2026-11-28
after the earlier de-duplication recorded in ADR-013 and `docs/refactor-deferrals.md`.
This ADR records the authorized, scoped pass: audit what the existing metrics actually
detect, specify concrete-versus-port sensitivity heuristics, publish a scoring rubric,
and validate it against representative fleet repositories. The companion
antipattern WorkItem `work-b781404a` runs in a separate worktree; no broad refactor
or shared-file rewrite is attempted here.

All evidence below comes from static parsing of source text. No target code was
executed, no target repository was modified, and no CLI, MCP, graph, assessment or
indicator schema was changed.

## Audit of the existing metrics (criterion a)

| Signal | Implementation | What it measures | Constructor / instantiation awareness |
|---|---|---|---|
| `Antipattern.GOD_COMPONENT` | `src/repo_viz/assessment.py:44`, detection at `:207-209` | `loc >= 350` or `loc >= 200 and complexity >= 15` | **None.** Pure size/complexity; a 400-line function with fully injected collaborators is flagged, a small class that constructs five services is not. |
| `Antipattern.COUPLING_HUB` | `src/repo_viz/assessment.py:46`, detection at `:215-217`; degree source `src/repo_viz/metrics.py:102-109` | `fan_in + fan_out >= 15` over leaf call/import edges | **Indirect and lossy.** `src/repo_viz/parsers/python_ast.py:352-376` resolves unclassified calls to `EXTERNAL_ID` (`python_ast.py:20`); distinct external constructors collapse onto one sink, so the caller's degree does not grow with the number of collaborators it builds. |
| `god_component` **tag** | `src/repo_viz/parsers/python_ast.py:163-168` | `method_count >= 10 or loc >= 100`, no injectable `__init__` params, plus a concrete instantiation or global access | **Partial, and name-collides with the antipattern above.** The tag and the metric are different computations sharing one name; downstream readers cannot tell them apart. |
| `uninjected_dependency` tag | `src/repo_viz/parsers/python_ast.py:98-115` (functions), `:137-169` (classes) | PascalCase call sites (`:65-78`) with exclusion list (`:24-62`), suppressed by any PascalCase-typed parameter | **Yes, but coarse.** A concrete collaborator and a `Protocol` port are indistinguishable; an injectable `__init__` suppresses the tag for *every* method, so a method that builds a different collaborator is missed. |
| Downstream consumers | `src/repo_viz/indicators/builtin.py:131-144`, `src/repo_viz/status.py:56-59`, `src/repo_viz/assessment.py:231-236` | Map tags to `VIOLATION`/`PARTIAL` states and antipatterns | Reuse the tag unchanged; they add no instantiation evidence of their own. |

**Audit conclusion.** `god_component` and `coupling_hub` are size/degree metrics and
must not be presented as constructor-coupling detectors. The only instantiation-aware
signal is the pair of AST tags, whose injection test conflates ports with concrete
classes and transfers constructor injection to unrelated methods. No public contract
change is required to fix the analysis: a companion analyzer can refine the evidence
while the existing tags keep their current meaning.

## Sensitivity heuristics (criterion b)

Implemented in `src/repo_viz/di_sensitivity.py` as pure functions over `ast` input.

1. **H1 — concrete construction site.** A call target is a candidate when the shared
   `is_likely_class_instantiation` probe accepts it (PascalCase, no underscore, not in
   the existing value-type exclusion list). The shared probe is reused rather than
   re-declared, so the two detectors cannot drift.
2. **H2 — port injection.** A parameter is a port when its terminal name is a class
   declared in the same source as `Protocol`, `ABC`/`ABCMeta`, or carrying an
   `@abstractmethod`. Cross-module ports are supplied by the caller via `known_ports`.
   Annotation unions and generic wrappers are unwrapped; the wrapper itself is never a
   collaborator. A `StrEnum` named `*Protocol` is *not* a port — the base class is the
   evidence, not the suffix.
3. **H3 — concrete injection.** A parameter typed as a non-excluded PascalCase class
   that is not a known port is a partial mitigation, not a full one.
4. **H4 — scope isolation.** Only the symbol's *own* signature supplies injection
   credit. A constructor port does not excuse a new concrete collaborator built in a
   sibling method; this closes the false negative identified in the audit.
5. **H5 — domain role.** A site is a domain service when the enclosing class or
   function name ends in `Service`, `UseCase`, `Handler`, `Interactor` or `Manager`, or
   the module id contains `domain`, `service(s)`, `usecase(s)` or `application`. This
   is a naming convention, not a semantic claim; `role_suffixes` and
   `domain_path_parts` are caller parameters. Non-domain sites can never be promoted
   to `opportunity`.
6. **H6 — resolution guard.** `known_collaborators` lets a graph-aware caller restrict
   construction sites to classes it can resolve, dropping stdlib primitives such as
   `Popen` and `Lock`. The default is empty, so standalone use stays conservative and
   deterministic.

## Scoring rubric (criterion c)

| Signal | Points |
|---|---|
| At least one distinct direct concrete instantiation in the symbol | `+3` |
| Two or more distinct instantiations (construction evidence capped) | `+1` |
| Protocol / abstract port injected in the symbol's own signature | `−4` |
| Concrete collaborator injected in the symbol's own signature | `−2` |
| No construction evidence | `0` |

Score is clamped to `0..4`. `opportunity` = domain role and `score >= 3`; `watch` =
`score >= 1`; otherwise `clear`. A non-domain site is capped at `2` so it can only be
`watch`. Scores rank human review order; they are not a verdict and do not trigger a
code change.

### Empirical validation (2026-11-28)

The rubric was run read-only over the `src/` trees of four representative repositories.
"Resolved" supplies every class declared in that repository as `known_collaborators`.

| Repository | Files | Symbols | Opportunities (raw → resolved) | Watch (raw → resolved) | Protocol-typed symbols |
|---|---:|---:|---:|---:|---:|
| `fleet-ops` | 490 | 3102 | 87 → 82 | 992 → 703 | 12 |
| `fleet-coordination` | 39 | 189 | 0 → 0 | 52 → 44 | 0 |
| `repo-viz` (this worktree) | 43 | 329 | 0 → 0 | 99 → 67 | 0 |
| `tool-core` | 13 | 36 | 0 → 0 | 12 → 9 | 0 |

Representative opportunities include
`fleet_ops/cli/commands/queue_notifications::NotificationManager::_setup_default_handlers`
(constructs `LoggingHandler` and `FileHandler`, score `4`) and
`fleet_ops/execution/worktree_manager::WorktreeManager::create_worktree` (constructs
`WorktreeInfo`, score `3`). `repo-viz` and `tool-core` are negative controls: no
service-named domain classes, no opportunities. The resolver removed five `fleet-ops`
opportunities that were stdlib constructors (`Popen`, `Lock`).

**Known false positives.** In-repo value objects still score: `StructuredNotification`,
`WorktreeInfo` and `Message` are dataclass-like payloads, not injectable services. The
rubric deliberately keeps them visible as `watch`/`opportunity` evidence rather than
guessing from name suffixes; a graph producer that knows a class is a dataclass should
exclude it. **Known false negatives.** Ports imported from another module are invisible
without `known_ports`, and factories or service locators are not treated as construction
sites. Both are documented limits, not silent omissions.

## Proposed detection schema (criterion d)

A future opt-in producer may emit this shape. It is **not** implemented here and is
not added to `schemas/`: graph, assessment and indicator contracts are unchanged.

```json
{
  "schema": "repo-viz/di-sensitivity@1",
  "source_repo": "fleet-ops",
  "source_commit": "<sha>",
  "resolved_collaborators": true,
  "findings": [
    {
      "site": "fleet_ops/...::NotificationManager::_setup_default_handlers",
      "domain_role": true,
      "instantiations": [{ "name": "LoggingHandler", "line": 214 }],
      "injection": { "kind": "none", "names": [] },
      "score": 4,
      "band": "opportunity",
      "reasons": ["direct_concrete_instantiation", "multiple_instantiations"]
    }
  ]
}
```

The caller supplies `known_ports`, `known_collaborators`, `role_suffixes` and
`domain_path_parts`; those inputs are recorded with the artifact so a score is
reproducible. No target source is modified or executed to produce it.

## Consequences

- `src/repo_viz/di_sensitivity.py` is additive and opt-in; `parse_source`, the CLI,
  MCP surface, graph schema, assessment tiers and generated endpoints are untouched.
- The name collision between the `god_component` tag and antipattern remains; renaming
  either is a public-contract decision and is deferred.
- `ADR-013` stays authoritative for the original conservative tag rubric; this ADR
  adds the audited distinction between size/degree metrics and instantiation evidence.
- Scope overlaps with `work-b781404a` only at the shared tag vocabulary in
  `python_ast.py`. This pass does not edit that file or the generic antipattern list.

## Review triggers and owner decisions

1. **Owner decision:** whether to wire these findings into the default `parse_source`
   traversal as a new tag (changes emitted graph content) or keep them as a separate
   opt-in producer. Recommendation: keep opt-in until the value-object false-positive
   rate is measured with a graph-aware producer.
2. **Owner decision:** whether to rename the `god_component` tag or the antipattern to
   remove the collision. Recommendation: rename in a schema-versioned change, not here.
3. Re-run the four-repository scan if role suffixes, domain path parts, the exclusion
   list or the scoring thresholds change.
4. Reassess if an injected port convention outside local `Protocol`/`ABC` declarations
   becomes standard in the fleet.
