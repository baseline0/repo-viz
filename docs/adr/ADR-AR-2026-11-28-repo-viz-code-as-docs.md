# ARCHITECTURAL BLUEPRINT: repo-viz | L2_CAPABILITY_TOOLS | CA violation (duplicated markdown spec) | 2026-11-28

## AR-2.1: Repository Structural Classification
- **Layer:** L2_CAPABILITY_TOOLS
- **Complexity Class:** Moderate
- **Current Debt Source:** CA violation (duplicated markdown spec)
- **Subject:** Root prose and one advisory ledger restate the indicator roster, tool roster, generated route and recipe names, digest algorithm, and cross-repo deployment paths that already have executable or canonical homes.
- **Target:** One informational root index plus a small executable documentation contract; no change to analysis, evaluation, rendering, service, or tool behavior.
- **Design intent that must survive (do not delete):**
  - The snapshot is derived and regenerated; no hand-edited artifacts.
  - Evaluators are pure and never fabricate a result when producer data is absent.
  - Generated routes and recipes come from one declared source and are verified by a check.
  - Tool registration is declared once, defaults to read-only, and grants write effects explicitly.
  - Audit and work-item requests are human-authorized and never auto-dispatched.
  - ADRs and the deferral ledger are advisory rationale and remain as history.
  - Threshold policy stays context-specific and owner-approved; no universal constants.

## AR-2.2: Architectural Intake
- **Module Inventory:** README.md, CONTRIBUTING.md, docs/refactor-deferrals.md, docs/adr/, src/repo_viz/docs_contract.py, tests/integration/test_docs_contract.py, config/indicators.toml, src/repo_viz/mcp_server.py, src/repo_viz/api_routes_autogen.py, just/generated.just, schemas/review-digests.schema.json
- **Dependency Graph:** README.md -> config/indicators.toml (indicator roster); README.md -> src/repo_viz/mcp_server.py (tool roster); README.md -> src/repo_viz/api_routes_autogen.py and just/generated.just (generated names); README.md -> schemas/review-digests.schema.json and the digest implementation (algorithm); README.md -> infrastructure overlays (deployment paths); README.md -> CONTRIBUTING.md (test tiers and workflow); docs/refactor-deferrals.md -> docs/adr/ (rationale); no executable module imports documentation
- **State Boundaries:** contract lives in src/ with no I/O; verification test lives in tests/integration/ and reads a copied tree under a temporary path; no network, git subprocess, GPU, or sibling-repo access; graph, indicator, audit, and work-item state untouched

## AR-2.3: The 20% Core Business Invariants
| Component | Invariant | Critical? |
|:---|:---|:---|
| config/indicators.toml | Indicator roster and enablement have one declared home | Yes |
| src/repo_viz/mcp_server.py | Tool roster has one declared home and defaults to read-only | Yes |
| src/repo_viz/api_routes_autogen.py | Route names are generated from one declared application | Yes |
| just/generated.just | Recipe names are generated and checked against the application | Yes |
| schemas/review-digests.schema.json | Digest shape and volatility exclusions are schema- and code-defined | Yes |
| docs/adr/ | Decision rationale is advisory history and is never deleted | Yes |
| docs/refactor-deferrals.md | Accepted deferrals are advisory records, not rule sources | Yes |
| CONTRIBUTING.md | Normative directives name a guard, test, or named gate | Yes |
| README.md | Root index contains pointers only and no duplicated rosters | Yes |
| src/repo_viz/docs_contract.py | The documentation contract captures header and pointer rules in code | Yes |
| tests/integration/test_docs_contract.py | Valid and invalid documentation cases are both decided deterministically | Yes |

## AR-2.4: Failure Mode Ledger (Unhappy Paths)
1. **[Over-deletion of rationale]**
   - **Trigger:** An ablation pass removes a why-not decision along with the duplicated prose that carried it
   - **Current Test Coverage:** None; ADR preservation is verified only by review
   - **Remediation:** Keep every ADR and every deferral entry; replace only restated rules with pointers, and assert that the rationale files still exist

2. **[Roster drift]**
   - **Trigger:** The root index lists an indicator, tool, route, or recipe that its declared source no longer contains
   - **Current Test Coverage:** Existing generator checks cover routes and recipes, not prose rosters
   - **Remediation:** Remove rosters from prose; assert that the index names only canonical homes and the generation checks

3. **[Ratchet violation]**
   - **Trigger:** A documentation test that reads files is placed in the hermetic unit tier
   - **Current Test Coverage:** Tier markers are folder-derived; no assertion on where a file-reading test lives
   - **Remediation:** Keep the verification test in the integration tier and assert its location in the contract test

4. **[Gate blindness]**
   - **Trigger:** A documentation contract exists but the standard check recipe never runs its test
   - **Current Test Coverage:** The repository check recipe covers lint, format, and types only
   - **Remediation:** Verify that the full test recipe includes the new integration test before any prose is removed

5. **[Missing specification map]**
   - **Trigger:** A new contract module has no Specification Map, so its rules cannot be traced to authority
   - **Current Test Coverage:** No repository-level assertion on module docstrings
   - **Remediation:** Include the Specification Map in the new module docstring and assert its required heading before ablation

6. **[Broken pointer after ablation]**
   - **Trigger:** A replacement link points at a missing file or renamed section
   - **Current Test Coverage:** Fleet has a link checker; this repository does not invoke it in its gate
   - **Remediation:** Assert that every relative link target in the changed files exists, using only the copied tree

## AR-2.5: Implementation Constraints
- Non-negotiable order: contract first, valid and invalid tests second, gates green, deletion last
- Contract is a frozen data structure with invariants in src/ and performs no I/O
- Verification test is hermetic, lives in the integration tier because it reads files, and uses only a temporary copied tree
- Negative cases prove each assertion rejects a synthetic violation
- No ADR, deferral entry, or rationale is deleted; only duplicated restatements are replaced with pointers
- Generated artifacts and schemas are never hand-edited; their existing check recipes remain authoritative
- Root index and deferral ledger carry the four-line document header; ADRs keep their existing headers
- Run just fmt, just check, and just test before and after ablation; both runs must be green
- Commit with just commit on agent/repoviz-code-as-docs; push only that branch under GIT-7; no merge to main; no Co-Authored-By trailer
