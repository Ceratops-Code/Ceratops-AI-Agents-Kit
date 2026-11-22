# Ceratops-AI-Agents-Kit

Reusable Ceratops skills for Codex and other agents compatible with `SKILL.md`.

The [design draft](docs/design-draft.md) records decisions from the repository
lifecycle discussion. It is a thread-scoped draft, not an architecture review
or another governing contract.

## Skills

| Skill | Purpose |
| --- | --- |
| `codex-desktop-upgrade` | Check official Codex desktop releases and release notes, recommend patch-retirement candidates, or assess and reconcile a selected upgrade through the patcher helpers. |
| `ceratops-design-document-lifecycle` | Create or review an authoritative software design document using a tailored arc42 contract, C4 views, scoped implementation evidence, and mechanical validation. |
| `ceratops-repo-lifecycle` | Route repository lifecycle work across compatibility, local promotion, structured deployment, guarded shipping, GitHub creation and inspection, PR publication, review follow-up, CI repair, contracts, health, dependencies, and PR merge actions. |
| `ceratops-governance-lifecycle` | Route prompt optimization, advisory skill optimization, regression-safe instruction updates, and cross-scope governance consistency audits across action references. |
| [`ceratops-credit-savings-analysis`](skills/ceratops-credit-savings-analysis/README.md) | Analyze one credit-waste surface or run fixed per-thread analyses for the current, named, or recent project-filtered threads while preserving every confirmed finding. |
| `ceratops-misunderstanding-audit` | Audit N days of misunderstandings or one exchange, preserve exact evidence and repeated clarifications, and propose targeted communication or workflow repairs without applying them. |
| `ceratops-skill-lifecycle` | Route skill-domain work across create, source-validate, deploy, preferred eligible fast-change, update, skills-contract-review, and skills-consistency-review actions. |
| `ceratops-mcp-server-lifecycle` | Create and package local Python MCP servers, bootstrap the deployment manager, install exact releases, update servers, and inspect versions. |
| `ceratops-automation-run` | Run recurring automations with shared Ceratops alert, memory, and completion policy. |
| `ceratops-task-lifecycle` | Route failed-fix-loop breaks, same-thread task resume, whole-task handoff, aggregate worktree status tables, and closure checks across action references. |
| `ceratops-code-consistency-audit` | Audit merged refactors for contradictions, docs drift, comment sufficiency, stale follow-through, and merged-only edge cases, with skill-owned repository preflight and cleanup. |

Repository health audits accept one repository, an explicit list, or all
repositories in caller-supplied scope data. The repository-lifecycle skill owns
scope collection and bounded batch execution through
`scripts/audit_repository_health.py` in that skill. Its current evidence lives
under `<projects-root>/tmp/Ceratops-AI-Agents-Kit/<task-id>` until the model
finishes result handling and any requested code-consistency handoff; the health
cleanup entrypoint then removes only its declared files and empty task root.

The code-consistency skill owns `scripts/prepare_repository_audit.{cmd,py}` in
its own bundle. Preflight discovers the selected Git root, runtime commands and
declared checks without running them. Linked worktrees and their subdirectories
keep that source identity; Git's primary checkout determines the returned
`<repo-parent>/tmp/<repo-name>/<task-id>` storage root. Cleanup removes matching
evidence and empty directories. A run without requested evidence leaves an
existing nonempty task directory untouched; otherwise unknown contents or links
block cleanup. Both operations support fresh calls after an
interruption and preserve unrelated output. The two skills exchange repository
results through the model; their scripts remain inside their own skill.

Dependency queue finalization stages approved PR heads together in a thread
worktree and publishes through `release/local` using the existing promotion
and shipping workflow. Preflight keeps package/version identification from PR
titles and reads dependency files from each exact PR commit, including when
local unpublished work moved or deleted them. A missing commit is fetched
without changing the checkout; read failures block review and retain their
Git diagnostics. This source collection does not replace compatibility review
or release checks. It processes every eligible update in a repository;
changed PR heads still need new preflight approval. The
`--include-unpublished-release OWNER/REPO=COMMIT` option carries explicit
authority for unrelated work at that exact release commit. Fresh calls inspect
current Git and GitHub state after interruption, without replaying a completed
publication. Automation scope, snapshot/sync adapters and report paths remain
caller-owned through `--automation-dir`.

## Layout

The independent [MCP server deployment manager](mcp-servers/ceratops_mcp_server_manager/README.md)
keeps its editable source under `mcp-servers/`. Every deployed MCP server owns
`%USERPROFILE%\.codex\mcp\<mcp-server-name>` with its packages, environments,
and state; Python and uv are validated global prerequisites. Its CLI and local
MCP adapters share
one engine. The MCP server lifecycle skill supplies its action instructions and
`scripts/install-mcp-server.py`, which calls that manager and reports completion;
the existing skill installer continues to own `.codex` skill deployment.

The manager's shared MCP launcher announces selected-version changes to connected
clients without waiting for a tool call. Codex uses its existing
`[features] mcp_tool_list_changed = true` setting to fetch the new definitions
when it next needs the catalog. Active calls and background work finish on their
original server. This requires the changed launcher to be installed and a
connection with the setting loaded; saving source or config does not refresh a
live chat. No desktop patch is required. See the manager's
[activation details](mcp-servers/ceratops_mcp_server_manager/README.md#activation-and-self-update).

The MCP installation callable returns failure JSON; its CLI writes the same JSON
to stderr and exits 1. `diagnostics` names the selected server, command arguments,
Python runtime, working directory, exit status, causes and separate stdout/stderr.
Empty streams and unavailable information are explicit; secrets are redacted.
Malformed completion output, even after exit 0, means the installation outcome
is unknown, not that installation did nothing. The helper never retries it.
If installation receipts already matched but writing the completion output fails,
the error reports installation as completed. Successful receipt fields are unchanged.
No new diagnostic files are created here; the repository operation owns any saved
failure report.

```text
skills/
  skill-sections.json
  sections/
    core.md
    multi-action-skill.md
    evidence-analysis.md
    bounded-model-analysis.md
  ceratops-*/
    SKILL.md
    agents/openai.yaml
    assets/
      ceratops-logo-500.png
    scripts/
    references/
      <action-or-contract-reference>
.ceratops/sdlc/
  sdlc.yml
skills/ceratops-repo-lifecycle/references/templates/
  sdlc.yml.tmpl
  deploy-skills.py.tmpl
  skill-sections.json.tmpl
skills/ceratops-skill-lifecycle/references/templates/
  ceratops-logo-500.png
mcp-servers/
  ceratops_mcp_server_manager/
    mcp-server.json
    pyproject.toml
hooks/
  bounded-source-search.py
  command-probe.py
  preserve-eol-for-apply-patch-tool.py
  windows-shell-sanity.py
  README.md
tools/
  source_search_mcp.py
  pyproject.toml
  mcp-server.json
  uv.lock
```

Source `SKILL.md` and action-reference files are portable, delta-only
definitions. Their installed copies expand the shared section assignments from
`skills/skill-sections.json`. Rendering removes complete
internal author comments, including multiline notes.
That manifest also declares a stable `runtime_source_id`, unique among source
repos that share an install root, and a
`validation_profile`. Compatible external repos use `ceratops-compatible`;
this repo uses `ceratops`, which adds Ceratops icon, contract,
retired-artifact, and repository-governance checks to the common full checks.
Skill names are independent of the profile and need no `ceratops-` prefix.
`core` is assigned to every skill; `multi-action-skill` is assigned only to
skills that select among multiple action references. `evidence-analysis` is
assigned to skills whose primary output is evidence-backed findings, while
`bounded-model-analysis` is assigned to skills that invoke bounded
analysis-only child models.
The `skills/` tree is authoritative skill source for this repository.
`.ceratops/sdlc/sdlc.yml` declares repository setup, checks, and deliverable actions
and the tools they require. SDLC v5 calls these prerequisites `tools`.
Executable tool requirements in SDLC declare versions only through
`version-from`: `file` names repository-relative native metadata, and `key`
names its dotted field when the file is a structured manifest. A single-value
file needs no key. Here Python references `scripts/pyproject.toml` at
`project.requires-python`; Node references `scripts/.nvmrc`, whose `lts/*`
keeps the existing LTS requirement. An npm requirement would reference the
owning `package.json` field `engines.node`. Inline `version` and `channel` are
rejected for every tool. Omit `version-from` for an unversioned tool. These
references report requirements without downloading, installing or choosing
runtimes. Artifact, package and release versions are separate data.
The repository-compatibility templates under
`skills/ceratops-repo-lifecycle/references/templates/` are reusable skeletons
to copy into other repositories, not live configuration.
`generate_repository_checks.py` plans check commands and CI setup; the
compatibility application module owns file changes and rollback. Managed
project files select .NET checks; native C++ solution containers do not.
Shell repositories receive an executable ShellCheck check and matching SDLC
capability requirements together. Git's `linguist-vendored` and
`linguist-generated` attributes identify captured dependencies and generated
outputs consistently for check selection and language coverage.
The repository text collector honors declared HTML encodings in legacy
documentation while retaining strict UTF-8 reads for executable/configuration files.
`SKILL.md` uses Agent Skills frontmatter and free-form Markdown instructions.
`agents/openai.yaml` is optional Codex metadata. Ceratops skills use the
enabled implicit-invocation default or set it to `true` explicitly.
A supplied Ceratops icon uses the runtime-local path
`./assets/ceratops-logo-500.png` and matches the canonical
`skills/ceratops-skill-lifecycle/references/templates/ceratops-logo-500.png`.
Reusable skill-runtime helper logic lives in skill-local lifecycle scripts
under `skills/*/scripts/`, not in an installed Python package. User-global
operational hooks that are not owned by one managed skill live under `hooks/`.
Contract sources live inside their owning lifecycle skill.
`skills/ceratops-repo-lifecycle/references/` owns GitHub org, GitHub repo,
repo-code, PR readiness, artifact, release, code-comment, and CodeQL disposition
contracts. Publication and health checks require enabled CodeQL for active public
repositories and skip private repositories. They accept configured default setup
or an active repository workflow running CodeQL. The opt-in repair command enables
default setup only after fresh reads establish that neither setup is enabled.
`skills/ceratops-skill-lifecycle/references/` owns
skill-design contracts and skill source-doc tracking. The
`skills-contract-review` action refreshes those contracts against registered
best-practice evidence; it does not audit skills or run the source validator.
The `source-validate` action checks source through the existing helper in its
skill bundle, with `full`, selected `skill`, and shared `sections` modes.
The managed installer runs that source check itself before installation: `full`
for all managed skills, or `skill` for the exact selected or base-derived set.
Removal-only, empty affected-set and inventory requests do not install source
and do not run that check. The separate `skills-consistency-review` action audits
one direct manifest-backed
installed skill, regardless of its name, against the contracts and checks its
coupled metadata, action references, automation consumers, helpers, installer,
generated runtime, source, and docs. Each runtime manifest records schema,
skill, source identity, source path, local source-repository root, and
validation profile. Bootstrap synchronization compares only parsed
`INSTALLER_VERSION` values; ordinary runtime compatibility uses the manifest
schema.
The `global-skills-consistency-review` automation uses the lifecycle runtime
inventory helper to enumerate every direct manifest-backed skill under
`$CODEX_HOME/skills`, then invokes the single-skill action once per valid entry
without repository deduplication.

## Scripts

| Script | Caller And Timing |
| --- | --- |
| `skills/ceratops-design-document-lifecycle/scripts/validate_design_document.py` | Validates document metadata, mapped sections, fences, local paths, and Mermaid through an existing official CLI; generates the human contract and minimal template from its skill-owned JSON contract. Mermaid checks require the CLI/browser and a caller-selected task temp root. |
| `hooks/bounded-source-search.py` | Owns bounded source-search logic and complete MCP inventory pages; denies recognizable broad ripgrep content commands in PreToolUse and bounds oversized successful PostToolUse output. |
| `tools/source_search_mcp.py` | Read-only local STDIO `source_search` adapter using the pinned MCP SDK; exposes overview, complete paginated files, and selected-file inspect within an 8,000-byte tool-result ceiling. The MCP lifecycle skill packages and installs its declared release. See [installation and search semantics](hooks/README.md#bounded-source-search). |
| `hooks/preserve-eol-for-apply-patch-tool.py` | Preserves each updated text file's existing encoding and uniform line-ending convention around `apply_patch`. |
| `hooks/windows-shell-sanity.py` | Repository-owned source for the user-global Windows PowerShell preflight; rewrites exact command defects, annotates ordinary failures, and blocks unreliable or policy-prohibited forms. |
| `scripts/deploy-skills.py` | Independent installation and updates; renders selected skills, overlays their files, and adds missing native command roots. See [native command roots](#native-command-roots). |
| `scripts/deploy-hooks.py` | Independent hook installation and updates; copies the repository hook payloads and merges their registrations while preserving unrelated files and configuration. Does not grant trust or restart Codex. |
| `scripts/deploy-mcp-server-manager.py` | Install the checkout's declared MCP server manager version, including over an existing installation, from the scripts environment; uses the manager's global Python and uv prerequisites, temporary locked libraries, and packaging and deployment code. Never changes Codex settings. |
| `scripts/testing/run-tests.py` | Public test entry point. Uses the input map to select tests, runs one pytest collection/execution for the selected targets, preserves collection-snapshot/node-mapping modes and reports missing ownership before execution. Failed streams go to `--diagnostic-output`; console output stays bounded with current test names and counts on stderr. |
| `scripts/testing/select_test_groups.py` | Reads `tests/test-impact.json`, maps changed inputs to check groups, follows dependencies toward consumers and separates selection/reporting options from options affecting test behavior. For removed paths, the runner reads ownership from the diff's previous commit; current rules need no obsolete filenames. The map selects checks, not editable files. |
| `scripts/testing/report_test_progress.py` | Pytest hook plugin and execution transport; reports collection, rate-limited current-test/count updates, sixty-second liveness, the actual pytest exit code, and bounded executed/reused check counts. Missing or malformed summaries preserve the original exit and both output streams and cannot authorize acceptance. |
| `scripts/testing/read_check_environment.py` | Generated from the repo-lifecycle helper of the same name. Records actual declared tool/runtime versions and relevant environment values. Test and command reuse ignore Git and tool patch versions; missing readable versions cause execution with a specific reason. |
| `scripts/testing/reuse_test_results.py` | Saves each finished pytest outcome in the current worktree's `check_results.json`. Reuses passes on matching inputs and eligible tagged build summaries. Explicit old-file conversion keeps original outcomes and identities, saves the latest result per test/target, then deletes superseded files. Skips never become passes. |
| `skills/sections/scripts/store_check_results.py` | Shares the current-results reader/writer between repository and skill lifecycle. Each worktree has one JSON Lines file. A finished outcome appends only its record and new shared inputs; command startup and final cleanup compact it to current outcomes. Command records reference their child results once. Build summaries in Git remain independent. |
| `scripts/testing/pytest-diagnostics.py` | Extracts bounded failure summaries using exact pytest and unittest-subtest identities and source-file evidence, including parameter names containing summary separators; reports terminal import errors, nested exception-group messages and assertion differences over source context, excluding captured output. Native stderr failures before collection use the explicit `<pytest startup>` identity. Ambiguous or missing test tracebacks use only that test's summary reason. Full diagnostic files remain owned by the runner. |
| `scripts/run-actionlint.py` | Provisions the pinned, checksum-verified actionlint release inside the scripts environment and validates every GitHub Actions workflow. |
| `.ceratops/sdlc/sdlc.yml` | Declares the native source checks. Ceratops records each command result. Tests run separately through `scripts/testing/run-tests.py`. |
| `skills/ceratops-repo-lifecycle/references/templates/deploy-skills.py.tmpl` | Authoritative standalone installer copied into compatible skill repositories as `scripts/deploy-skills.py`; invoke it through uv using the scripts project. |
| `skills/ceratops-repo-lifecycle/references/templates/run-tests.py.tmpl` | Standard Python runner with an explicit temporary root, exact successful-result reuse and direct final writes. Its compatibility probe uses its own command identity and result directory without running repository tests. |
| `skills/ceratops-repo-lifecycle/references/contracts/repository-validation-contract.json` | Schema-validated repository checks used by compatibility generation and included in repository contract review and validator discovery. |
| `skills/ceratops-repo-lifecycle/references/contracts/ceratops-compatibility-*-contract.json` | Internal structural contract consumed by compatibility generation/checking, plus a behavioral review rubric for environment setup, tests, and lifecycle orchestration; no external source registry. |
| `skills/ceratops-repo-lifecycle/references/templates/sdlc.yml.tmpl`, `validate.yml.tmpl`, and `run-actionlint.py.tmpl` | Compatibility generates individual source check groups from the shared check contract. The templates supply SDLC and CI scaffolding and a pinned Actionlint runner. Existing check commands, tooling and Markdown settings are preserved. |
| `skills/ceratops-repo-lifecycle/scripts/ceratops_repo_compatibility_engine/` | Skill-owned package with the shared compatibility-contract loader, read-only compatibility checks, SDLC-contract validation, rollback-protected Ceratops compatibility application, and version-only bootstrap synchronization; it operates on explicit target repositories and is never copied into them. |
| `skills/ceratops-repo-lifecycle/scripts/github_pr_workflow/dependency_evidence.py` | Collects exact-commit dependency context and official release metadata, including Android application-plugin POM coordinates from Google Maven and literal Kotlin plugin declarations. Dynamic or ambiguous declarations remain blocked; candidate builds own compatibility checks. |
| `skills/ceratops-repo-lifecycle/scripts/github_pr_workflow/dependency_finalization.py` | Reviews approved dependency heads against `release/local` with at most 32 concurrent read-only workers. After all workers stop, publishes each eligible release batch to its default branch and checks that it contains the approved commits. |
| `skills/ceratops-repo-lifecycle/references/templates/skill-sections.json.tmpl` | Repository-neutral template for creating a target repository's live `skills/skill-sections.json`; never a live manifest. |
| `skills/ceratops-skill-lifecycle/scripts/runtime/install-managed-skills.py` | Owns the managed deployment callable and its CLI: checks installation inputs and the exact source selection before one runtime transaction; handles inventory and explicit prior-owner migration; returns the actual installed/removed skills, source commit, transaction and runtime-cleanup debt. It receives no promotion report and never calls repository cleanup. |
| `skills/ceratops-skill-lifecycle/scripts/runtime/managed_runtime_builder.py` | Renders desired files before copying, leaves current skills in place, atomically applies manifest-only changes, and stages, activates, rolls back, recovers, and cleans changed skills in one locked transaction. |
| `skills/ceratops-skill-lifecycle/scripts/runtime/prepare_python_runtime.py` | Prepares the pinned Python environment and prunes unreferenced older environments; the builder calls it inside the existing installation transaction. |
| `skills/ceratops-skill-lifecycle/scripts/skill-update-workflow.py` | Prints normal results and errors as UTF-8 under Windows legacy output encodings. Initializes updates from selected skills and non-test checks, or opens caller-owned requests. Git supplies changed files; no file allowlist, change groups or scope-expansion command is needed. It preserves the initial commit and pre-existing edits, records immutable check results, and returns one next action. Additional checks keep that original baseline; matching passes are reused, and close consumes saved success without rechecking source. Editing, committing and requested promotion/deployment remain caller actions; repository tests stay with the SDLC runner. |
| `skills/ceratops-skill-lifecycle/scripts/skill_update_checks.py` | Runs declared checks without a shell, records deterministic search applicability for safe reuse, and carries failure evidence to the update workflow. Failed pytest checks print test identities and reported errors from the same run, preserve complete structured failure details before scratch cleanup, mark bounded output, and use the captured terminal diagnostic when the native report is unavailable. |
| `skills/ceratops-skill-lifecycle/scripts/skill_update_scratch.py` | Supplies subprocess-only temporary-directory settings under the verified task-temp root and removes its unique check folder after success or failure; cleanup errors block verification while preserving check evidence, and recorded residue is retried before new checks. Explicit paths in check arguments remain caller-owned. |
| `skills/ceratops-credit-savings-analysis/scripts/credit_analysis/session_evidence_collector.py` | Resolves current, named, indexed, and project-identified sessions and collects one complete prepared traversal per analysis, preserving formatted messages, canonical current-source references, bounded nested-command failure provenance, tool and process telemetry, fingerprints, usage, closure, and classification modes. |
| `skills/ceratops-misunderstanding-audit/scripts/audit.py` and `audit_sources.py` | Read selected local history or exported maintained-reader pages, freeze N-day or single-case scope, separate user wording from annotations, preserve timestamp and lineage evidence, validate semantic-review accounting, and publish a report and ledger with scoped temporary-input cleanup; no model calls or automatic rule edits. |
| `skills/ceratops-credit-savings-analysis/scripts/credit_analysis/execution_outcomes.py` | Shared interpretation of tool-result envelopes and runtime failure headers for collection, model-input preparation, and review routing; printed content stays separate and nonzero process results do not imply semantic failure. |
| `skills/ceratops-credit-savings-analysis/scripts/credit-analysis-workflow.py` and `scripts/credit_analysis/` | Keep one stable CLI over explicitly named single-thread analysis, multi-thread analysis, model-capacity planning, Luna/Sol analysis, prior-analysis runs, session-evidence collection, contract snapshots, and command-line dispatch modules. Each holistic run retains its own immutable contract file so runtime deployment cannot replace that recorded input. |
| `skills/ceratops-credit-savings-analysis/scripts/credit_analysis/orchestration_execution.py` | Owns the finite concurrent reviewer queue and corrective attempts. One controller validates and durably checkpoints completed siblings while others run; replay uses retained attempts and accepted results. Bounded correction requests retain the rejected response and exact validation errors, while retries return only permitted edits. Recovery can extract those edits from a recorded full-response retry after verifying its original artifacts. Reconstructed results still pass full validation and byte limits; prompts, schemas, and raw responses remain unchanged evidence. |
| `skills/ceratops-credit-savings-analysis/scripts/credit_analysis/model_response_contract.py` | Owns shared model-facing schemas, structural checks, and the closed correction-edit contract. Final synthesis schemas require an empty helper-category review transport so the controller owns inherited record assembly. Code copies protected fields from the first rejected response and derives dependent links for explicitly withdrawn findings. Unknown targets, changed baselines, duplicate edits, and unsupported judgment changes are rejected; evidence references, completeness, and semantic checks remain independent. |
| `skills/ceratops-credit-savings-analysis/scripts/credit_analysis/report_rendering.py` | Renders full-analysis reports as runs tables with UTC start times, combined avoidable counts, separate unassessed counts, exact omission labels, and token percentages. Direct-result delivery uses retained per-call evidence for the same table. Chat guidance comes from the parent skill Output Contract; the caller selects useful findings across the requested audit while complete findings, risks, accounting, and reviewer records stay in machine evidence. |
| `skills/ceratops-credit-savings-analysis/scripts/credit_analysis/report_bookkeeping.py` | Owns result-shape validation, surface ordering, temporary-control links, category consolidation, and reviewer-record preservation. Final results retain complete original confirmed findings, risks, control reviews, and category assessments in controller-generated `source_findings`, `source_risks`, and `source_reviews`, checked against accepted reviewer records. Candidate links identify each finding's destination, which must cover its original calls and evidence; retained source findings do not add to savings or finding totals. The controller assembles category summaries from exact accepted checklists, including when resuming a retained older response, and aggregates applicability across reviewed portions without discarding differing assessments. Every distinct risk uncertainty remains in machine evidence. The controller revalidates saved final output before enforcing limits on new attempts and selects the highest-priority complete audit window that fits the reserved review slot. |
| `skills/ceratops-task-lifecycle/scripts/closure_snapshot.py` | Emits one compact snapshot for explicitly named closure targets, inspects temp-root metadata without traversal unless `--count-temp-files` is requested, and optionally removes exact task-created files validated inside the task temp root. |
| `skills/ceratops-task-lifecycle/scripts/collect-worktree-status.py` | Collects requested Git worktrees and remaining branches once per repository. Uses the installed Codex CLI app-server API to page through unarchived local Codex chats, ignores runtime status, and joins every exact worktree path match; no ChatGPT conversations or private app storage are read. Retains coverage gaps and prepares fixed Markdown tables. Owns one caller-selected report and bounded `.pending`/`.lock` companions; only an explicitly selected fetch changes remote refs. |
| `skills/ceratops-governance-lifecycle/scripts/apply_rules_update.py` | Prepares complete rule, history and TOML outputs, embeds acceptance in one application request, and applies its saved bytes using integrity comparisons and rollback. Completed-write retries perform no writes or content checks; successful application removes only the declared disposable request. |
| `skills/ceratops-governance-lifecycle/scripts/governance-snapshot.py` | Inventories governance once into caller-owned temporary evidence. Compares parsed prompts and directly referenced helper contents, reports missing helper evidence, applies inherited enforcement, and reads unpublished `release/local` commits even with `main` checked out. Compact decisions include flagged rule IDs, separate approved debt, automation differences and absolute control paths. `--summarize-evidence FILE` returns the same review clusters from a saved snapshot without rescanning projects or changing files; unreadable or malformed evidence reports its path and cause with a nonzero exit status. |
| `skills/ceratops-governance-lifecycle/scripts/validate_rule_candidate.py` | Checks new candidate text once; formatting stability, protected-token preservation and untouched source slices are producer invariants covered by behavior tests. `--accept` freezes complete outputs and original check results, including history-only repairs. |
| `skills/ceratops-governance-lifecycle/scripts/rule_candidate_source.py` | Owns exact UTF-8 source loading, encoding and line-ending preservation, shared candidate data, and input-integrity checks used by governance validation and application. |
| `skills/ceratops-governance-lifecycle/scripts/proposal-workflow.py` | Initializes exact proposals and records semantic decisions. Pending review output includes candidate edit fields, applicable history-entry examples, the assessment format, and a submission command. At convergence, its driver generates one application request and invokes the updater when authorized. Proposal-only runs retain that file for approval; generation or application failures retain recovery inputs. Successful completion cleans owned iteration artifacts and preserves caller inputs. |
| `skills/ceratops-governance-lifecycle/scripts/read_proposal_requests.py` | Owns proposal request and construction-source input checks, exact source reading, and task-temp path boundaries. The command driver owns iteration effects, publication, acceptance, and cleanup. |
| `skills/ceratops-governance-lifecycle/scripts/iteration_controller.py` | Opens structured candidates, invokes mechanical validation before recording, retains the exact validated champion, enforces stopping, and safely finalizes owned artifacts. |
| `skills/ceratops-governance-lifecycle/scripts/rule_graph.py` | Parses canonical AGENTS rules and rejects structural syntax or rule-local explicit-user override escape clauses. |
| `skills/ceratops-repo-lifecycle/scripts/github_contract_engine/` | Package CLI for compact local audit snapshots, contract evaluation, shared GitHub API access, sanitized evidence, and evidence-gated CodeQL disposition. |
| `skills/ceratops-repo-lifecycle/scripts/github_pr_workflow/` | Package CLI for individual PR operations, opt-in scoped branch/stage/commit preparation and checked draft or fork PR publication in `ensure_pr.py`, bounded standalone review and CI inspectors with caller-owned evidence files, shared readiness-owned CI diagnostics, one-call retry-safe review replies and resolutions, decision-complete gate blockers, single-snapshot terminal Actions outage detection, exact-commit checkpointed shipping, four-proof obsolete-prepared-checkpoint cleanup before automatic resume, scoped pending-work checks, concurrent gates, integrated admin merge, reusable-branch restoration, and terminal cleanup. Dependency preflight reads exact-head CheckRun annotations even for successful jobs, counts notices separately, retains up to fifty warning/failure messages per PR in its current report, reports omitted-message counts, and blocks the affected PR when annotation reads are unavailable. Dependency release batches require merge commits so every approved update remains an ancestor of the published branch. |
| `skills/ceratops-repo-lifecycle/scripts/promote-repository.py` | Reuses an existing `release/local` without fetching or updating/checking out `main`; only a missing release branch is created from refreshed `main`. Prepares the required local `release/local` promotion branch and rejects repositories where `refs/heads/release` occupies that namespace; promotes selected branches with no deployment or an explicit ordered operation selection; or composes promotion into exact-head shipping with ordered release and deploy selections, finalization, and cleanup, automatically retaining the requesting linked worktree and its task files; merges submitted commits with release in the task worktree, runs required checks/builds there, and advances release with an expected-old-commit update; records outcomes, recreating the output directory at save time when needed, and finalizes verified promotion-only or bound deployment results within the task temp root without replay. |
| `skills/ceratops-repo-lifecycle/scripts/git_branch_operations.py` | Imported local branch/worktree lookup, initial-checkout repair, task merges, guarded fast-forward and alignment functions shared by promotion, sync and Ship; no CLI or lock acquisition. |
| `skills/ceratops-repo-lifecycle/scripts/check_deployment_receipts.py` | Checks closed deployment receipts for promotion finalization, preserving MCP server underscores while keeping skill identities unchanged; rejects mismatched records, unfinished cleanup and duplicate identities without running installation or publication. |
| `skills/ceratops-repo-lifecycle/scripts/manage-pending-work.py` | Records, checks, automatically resumes the retained target commit, and progressively finalizes the exact selected scope; preflight preserves and reports non-cleanup-eligible worktrees, while eligible residual-worktree and identity-matched task-temp cleanup delegates bounded removal to `pending-work-cleanup.py`. |
| `skills/ceratops-repo-lifecycle/scripts/pending-work-cleanup.py` | Checks named directory boundaries, preserves active skill-update state, and removes selected residual and task-temp trees after clearing read-only Windows files and directories without traversing links. |
| `skills/ceratops-repo-lifecycle/scripts/repository_operation.py` | Runs named SDLC operations and keeps their structured results separate from command completion. Skill callers execute registered handoffs and use the repository's declared commands. |
| `skills/ceratops-repo-lifecycle/scripts/execute_skill_actions.py` | Runs a skill action's declared commands for the repository runner. Selects ordinary, named-skill or package-backed MCP arguments before any command starts. MCP package selection uses the SDLC prerequisites, exact project pin, one existing wheel and its canonical package lock; it never builds or tests an artifact. Preserves installed/source agreement and pinned Python execution, and returns step results and complete failure-report paths. It calls the owning skill's implementation; it does not install skills itself. |
| `skills/ceratops-repo-lifecycle/scripts/ship-repository.py` | Public Ship argument parser and JSON/exit-code adapter; calls `github_pr_workflow/ship_repository.py`. |
| `skills/ceratops-repo-lifecycle/scripts/github_pr_workflow/ship_repository.py` | Callable Ship orchestration and shared inputs/errors, used by both the CLI and Promote: SDLC checks, direct GitHub workflow calls, publication, installation and cleanup. |
| `skills/ceratops-repo-lifecycle/scripts/rename-repository-path.py` | Plans or applies tracked file renames and exact filename references; accepts explicit or Git-detected rename pairs, updates relative Markdown links, blocks ambiguous references, preserves the index and text bytes outside replacements, and compensates caught file errors. |
| `skills/ceratops-skill-lifecycle/scripts/skills-consistency-source-validator.py` | Source, metadata, runtime-input, contract, and portability validator invoked by source-validate and explicit skill workflows. It accepts optional skill-local `README.md` design documentation and a matching relative README Skills-table link. Full validation and selected skill-lifecycle validation check the deterministic contract against its closed schema, supported command arguments, and existing helper paths. The schema identifies descriptive fields as annotations; validation never executes contract-supplied commands. |
| `skills/ceratops-skill-lifecycle/scripts/check_skill_runtime_inputs.py` | Checks runtime payload paths, shared Python declarations, and source files destined for installed skills. Imported by the source checker with an explicit repository and skill selection; writes no files and adds no separate command. |
| `skills/ceratops-skill-lifecycle/scripts/skill_update_state.py` | Owns update state, filesystem boundaries and cleanup-record validation; successful successor finalization removes only unchanged inherited disposable records and preserves protected inputs. |
| `skills/ceratops-skill-lifecycle/scripts/fast-change.py` | Classifies exact structured replacements, generates their diff, and owns the eligible direct-release change through declared Markdown lint, exact helper tests, targeted installation, commit, and failure compensation. |

Lifecycle helpers suppress successful subcommand output and return `OK` or
compact structured results. This repo keeps scripts only where they add
reusable safety logic or bundle nontrivial evidence collection.

With promotion's `--result-file`, the complete outcome stays in the selected
task-temp report; command output contains its status, target, report path and
SHA-256. Failure summaries also retain a bounded cause excerpt and any supplied
check name and diagnostic path. Full command output stays in the report.
If recording fails, command output preserves the complete outcome.
Per-check test-selection records stay in captured diagnostics while live
progress remains visible. Result cleanup accepts primary checkout, linked
worktree and source subdirectory paths, checks receipt ownership against the
primary checkout, and removes only the selected report without replaying work.

New shipping PRs use non-merge commit subjects from the base-to-head range for
their title, shortened to 120 characters. The generated description is capped
at 65,536 UTF-8 bytes and points to the PR commits when shortened. Both direct
shipping and promotion with
`--ship-after-promotion` accept independent `--title` and `--body` overrides.
Supplied text, including an empty body, is preserved; existing PR fields change
only when explicitly supplied. A range without change commits requires both
fields. The PR helper owns its temporary UTF-8 body file and removes it after
the GitHub command succeeds or fails.

`fast-change` is the preferred skill-maintenance path whenever one exact
coherent change stays within declared files under existing selected skills,
preserves helper boundaries, and has sufficient targeted checks. It may cover
multiple files and skills. The repository lifecycle helper prepares
`release/local`; one `fast-change.py` request then classifies the complete
scope before mutation and owns exact-match validation, diff generation,
application, repository-declared Markdown lint, exact helper tests when
required, targeted installation, staging, commit, and compensation.

Promotion merges the current release into the task worktree and runs the
required checks and affected builds there before advancing `release/local`.
The final update requires release to still name the commit seen at the start.
A failed check or pending decision leaves release unchanged. Checks reuse
applicable passing results; accepted packages keep their original acceptance.
Promotion compares build sources before asking for builder-only parameters,
so a workflow-only edit does not require an unrelated installer build.
Explicit installation requests still require the corresponding package.
`promote-and-deploy` installs the requested accepted outputs after promotion.
Ship uses the same Build operation before its GitHub publication work.
The current promotion command still requires a configured remote. A repository
with `refs/heads/release` must repair that namespace; the helper never substitutes
another promotion branch.

Operations are identified by their YAML location, such as
`repository.actions.pre-build-checks.check-groups.source` or
`deliverables.skills.ceratops-managed.actions.install`.
There are no extra IDs, defaults or full flows in the contract. Prerequisites
are setup metadata; declaring them does not install dependencies. Bootstrap
operations perform declared setup, and uv prepares the environment for commands
invoked through it. SDLC handoffs name a skill/action. For skill callers,
the engine resolves the installed skill's `references/action-executors.json` and
runs its declared argv or ordered steps through `execute_skill_actions.py`.
Each action declares `run`, ordered `steps`, or an explicit Python `call`.
A `call` names its skill-relative `path`, public `function`, `request` type and
CLI `args`; the existing parser supplies that request, and the same callable
serves the standalone CLI. This form shares the caller's release lock instead
of starting an installer process that would compete with its parent.
Installed calls require the caller's interpreter to match the skill's pinned
runtime. An optional `selected-skill` object declares a separate form for
requests containing `inputs.skill`; `selected-mcp-server` supplies
`{mcp_server}` for MCP installation.
Only that explicit input supplies `{skill}`. Missing or malformed selected-skill
commands return `handoff_required` before any command runs, never an all-skills
fallback. The runner checks every selected command first and does not recognize
skill script filenames or inject selection flags. Unresolved routes block
dependent work. Deployment still performs its source check inside the installer;
receipt-only installation is planned in refactor step 19, not implemented here.
CI uses `--ci`, never dispatches skills, and reports deferred handoffs
separately. SDLC versions 1 through 3 are rejected and must be upgraded before
lifecycle execution.
An SDLC `build` may declare `result-commit-field: resultCommit` when its
final command commits native build records. Its complete JSON stdout must have
a nonempty `schema`, status `OK` or `passed`, and that field naming the exact
clean final Git HEAD descended from the prepared commit. The operation keeps
`commit` as its input identity and reports `result_commit` separately; existing
check acceptance keeps its original identities. Such a build must be the last
selected operation, so later work needs a fresh call with current Git inputs.
A missing supported starting Git HEAD stops the build before any command runs.
Malformed output retains completed effects and blocks continuation; it never
causes automatic replay. Other actions retain the frozen-HEAD guard. This narrow
contract does not allocate versions or replace native package records.
Ceratops skill handoffs are declared on each named skill. Skill source
checks at
`deliverables.skills.<name>.actions.pre-build-checks.check-groups.source`
hand off to
`ceratops-skill-lifecycle/source-validate`; its skill-owned binding invokes the
validator. The corresponding `actions.install` handoff runs the transactional
installer. The compatible-repository producer adds these actions only for
source skills in v4 contracts;
the generic template declares repository setup, checks and an explicit test no-op.
SDLC supports packages, apps, MCP servers, skills, and hooks. The operation
runner's `--prepare-only` reports `build-after`, tool capabilities, and artifact
requirements separately. The runner completes or reuses required builds before
their consumers. Registered skill handoffs pass the exact requested skill to
the lifecycle CLI. CI defers skill handoffs and reports them as pending.

Declare the files that belong to a deliverable under `root-dir`. Use
`additional-source-files` for shared assets and native manifests or lockfiles
outside that directory. The runner includes tracked and nonignored new files
and counts overlapping matches once. Native manifests still own package
versions and dependency pins. Declare `uses-artifacts` on the build or check
that reads those files. Delivery actions obtain accepted files through their
existing installation or publication contract.

```yaml
root-dir: packages/report-tool
additional-source-files: [shared/report-template.html, uv.lock]
build-after: [deliverables.packages.bootstrap-tool]
actions:
  pre-build-checks:
    check-groups:
      source-tests:
        uses-artifacts: [deliverables.packages.text-engine]
  build:
    uses-artifacts: [deliverables.packages.ui-assets]
    checks:
      package-contents: {}
  post-build-checks:
    check-groups:
      tool-with-engine:
        uses-artifacts: [deliverables.packages.text-engine]
```

This excerpt omits command and result declarations. The engine is available
before the source tests, and the builder receives the UI assets. The bootstrap
tool only establishes build order. The final check receives the report tool's
own output automatically, plus the engine it declares.
This repository keeps its existing SDLC declaration version. Configuration
updates do not convert unsupported formats.

A release bundle groups deliverables released together. A deliverable is one
package, application, skill, MCP server or hook; its artifacts are the built files.
The schema declares groups under `repository.release-bundles`, each with a
nonempty `members` list of full references such as `deliverables.apps.desktop`.
Each member has a build action and artifact metadata and belongs to at most one
bundle. A required deliverable may belong to another bundle or stand on its
own. Ambiguous ownership and dependency cycles are reported before commands run.

`sdlc_contract_validation.py::release_bundle_entries()` returns member metadata,
action locations and required deliverables. An external dependency includes its
bundle name when one exists. `_find_release_bundle_errors()` checks ownership
and cycles without running commands.
Build APIs accept `release_bundle`; the receipt inspection command is
`verify-release-bundle-build --release-bundle NAME`. The former public group
name is no longer accepted as an SDLC field, Python parameter or CLI option.

The installed skill's `references/schemas/sdlc.*.schema.json` files define its
supported format numbers. One set of readers and action checks handles those
formats, without numbered Python functions or version-number branches. A newer
repository format reports its number and the newest installed schema before any
action runs. An older format works when its schema is installed and its fields
meet that schema and the shared checks. New configuration uses the newest
installed schema; updates preserve an existing supported version. There is one
SDLC template and no separate generation-version setting.

Completed builds use `ceratops-build-result.v4`; native builders return
`ceratops-builder-output`. There is one completed-build format. Historical
unsupported records remain in Git but cannot supply accepted package files.
The runner can still reuse applicable individual test passes.

`commandsAndSettings` records the build action, command templates, working
directories, relevant parameters and fingerprints of declared environment values.
`platformAndTools` records the actual OS, architecture and runtime/tool identities
used by the builder. Unset and empty environment values differ; secret values are
not stored. `sourceDefinition` names the SDLC file and deliverable at
`preTestCommit`; filenames are expanded in memory from that Git tree.
`artifactInputs` retains exact non-Git inputs, while `dependencies` records
consumed artifacts with their original versions and acceptance identities.
Older accepted receipts keep their original file records and check identities.
For a build using `--artifacts`, supplied dependency files stay beside their
completed artifact receipt. Build reads that receipt before running commands and
records the dependency's original version and acceptance without rebuilding it.
Files without that completed receipt cannot supply a build dependency.
`installationArtifactPath` identifies one entry in `artifacts`; that entry alone
owns its size and hash.

Versioned builders declare `version` on their deliverable; release bundles use
the same declaration under `repository.release-bundles.NAME.version`. A native
field uses `{file: packages/tool/pyproject.toml, field: project.version}`, or
`{file: packages/tool/package.json, field: version}`. A repository command uses
`read` and `write` argument arrays and a `files` array naming the tracked files
the writer owns. `write` receives a separate `{version}` argument; `{python}`
means the current Python environment. Explicit shell commands are supported.
`version: {mode: receipt-only}` uses completed Git receipts when no native file
owns the version.

`read_declared_version()` reads that source for either a member or a bundle.
`write_declared_version()` updates it and returns its owned paths. JSON/TOML
writes replace the file after flushing one adjacent `.in_process` file; the
writer removes that temporary file after success or at its next write.
Repository write commands must finish all their declared files on repeated
calls. `prepare_build_or_reuse()` first reuses applicable accepted output; only
new output gets an allocated version and a commit of its relevant source files.

The public Build command accepts repeated `--bundle NAME` arguments. A bundle
versions its member list independently; an unchanged member keeps its original
version and accepted output. `--version-choices` is a JSON object keyed by
`deliverables.KIND.NAME` or `repository.release-bundles.NAME`, with either
`{"version":"2.0.0b1"}` or `{"bump":"minor","base_version":"1.4.2"}` per entry.
A missing choice returns `version_decision_required`, current versions and the
changes since each previous final release, before allocation or file edits.
The returned `next_command` accepts the model's answer together with
`--version-source-commit`. Unchanged builds reuse accepted versions; a new
candidate on an already chosen alpha/beta base increments its suffix.

A declared check can pause for an answer by printing a JSON result with
`schema: "ceratops-check-decision"`, `status: "decision_required"`, `question`
and an `answer_schema` (JSON Schema), then exiting successfully. Its optional
`payload` is returned unchanged. It declares `check-results` so the question
is bound to its source, package and check inputs, and must not save a passing
result while awaiting an answer. Build, Promote and Ship return the question,
`decision_id` and `next_command`, with exit code 2 and no release update or
installation. This is a pending decision, not a failed assertion.

Run that same command with `--check-answers '{"DECISION_ID":{"approve":true}}'`,
using the answer shape the check requested. The check receives
`CERATOPS_CHECK_ANSWER` containing `decision_id` and `answer`. An unchanged
question is returned without running the check again until its answer arrives.
The package stays in this checkout's `_in-test` directory; its current record
and question use `pending-build` and `check-decision` entries in this checkout's
existing results file. Matching packages are reused on continuation. Changed
package bytes or relevant inputs cause a fresh question before an old answer
can be applied. Required checks must pass before the package is accepted.
Completion removes the pending entries and temporary package; abandonment
lets the next build replace only that item's unfinished output.

Member identities use `storageKey: members/<kind>/<name>`. Bundle identities use
`storageKey: bundles/<name>` and have their own versions. A bundle records exact
member versions, tags, receipt hashes, outputs and dependencies. It can retain
an unchanged member alongside a newly built member. Bundle membership alone
does not rebuild a member.
All test-result readers recognize both member and bundle folders when reading
the tagged check summaries, even after local test-result files are removed.

The committed receipt and its check summary use canonical UTF-8 JSON with one
LF terminator. The artifact receipt beside the package links to those exact
Git bytes and the final result commit. It does not duplicate test acceptance.

New committed receipts use
`.ceratops/build/<unit>/<version>/build_receipt.json`, adding
`<target>` below the version for separately qualified targets. Artifact
receipts live beside retained output under
`<shared-git-directory>/ceratops/artifacts/worktrees/<checkout>/<unit>/<version>/<target>/artifact-receipt.json`.
`<checkout>` is the registered worktree name, or `release-local` for that branch.
Versions such as
`1.2.3a1` and `1.2.3b1` identify separate builds rather than channel aliases.
Record fields allow only logical repository, tool and runtime identities plus
`git`- or `store`-rooted safe relative file references; they do not accept
credentials, raw logs, temporary paths, mutable installation paths or
machine-specific absolute paths.

The internal `read_artifact_receipt_chain` reader accepts either an explicitly
selected absolute artifact-receipt path or an independently supplied
repository/unit/version/target, optional tag name, or saved completed-operation
identity. It never selects a latest version. Every selection reads the receipt,
derives immutable tag `<unit>/<version>`, resolves that tag to C in Git, and
requires the receipt's `finalCommit` to equal C. An explicitly supplied tag name
must equal the derived name; completed-operation selection additionally requires
its saved C and acceptance identity to match. Every supplied field must match the
receipt.

The verified chain is artifact receipt -> Git commit C -> exact committed build
receipt bytes -> recorded hashes -> retained files. The reader obtains the build
receipt, source and check inputs, locks and Git evidence as blobs at C, never from
the current checkout. It reads artifacts, dependency artifacts and retained
store evidence only below the selected version/target directory, comparing every
recorded size and SHA-256. It returns the selected identity, C, exact retained
paths and the original required checks/results without consulting today's check
definitions. Missing or modified retained bytes make that local delivery
unavailable; they do not rewrite its historical acceptance.

Malformed records, unsafe or linked paths, missing files, wrong identities or
commits, and size/hash mismatches fail closed. This reader runs no validators,
source checks, artifact tests, coverage, builds or repairs. The common Build
flow and its Promote/Ship callers use these records.
Current skill/MCP installers retain their declared installation contracts. The
producer may
retain a sanitized supporting log only when a recorded result needs it:
completed logs belong inside that version's artifact directory and use its
bounded artifact-store lifetime. The internal route creates no temporary log;
future callers that create one must own and remove it. The readers create,
rotate and clean up nothing.

The versioned build route writes unfinished output under
`<git-common-dir>/ceratops/artifacts/worktrees/<checkout>/_in-test/<unit>/<version>/`.
`<checkout>` is the linked worktree's Git registration name, `release-local`
for the release branch, or `primary` for another primary checkout.
Multiple targets use separate target subdirectories there. Promotion builds and
tests in its task worktree before updating `release/local`; direct release builds
use the sibling `worktrees/release-local/_in-test/` directory.

`store_artifacts.allocate_artifact_version()` uses a short allocation lock
while choosing a repository-wide version and creating its directory. It checks
only that exact version's paths in the worktree folders; no other worktree's
history is read or cleaned. Builders and tests run outside that store lock.
Each task worktree runs one build at a time. Independent worktrees use separate
temporary directories; release builds retain the existing release lock.
An occupied directory or version tag advances an alpha/beta number; an occupied
final version requires a new version choice. There is no reservation file.

The caller prepares source versions and commits them before writing artifacts.
At the start of each new build, allocation deletes every unfinished build of
that item from this checkout's `_in-test` folder, including an earlier attempt
at the same version. Build identity stays in memory; no request file or source
inventory file is created. A crash leaves temporary output until
the same checkout next builds that item. Successful completion removes its
temporary output. Uncommitted receipts for discarded attempts are removed too;
committed build history keeps its version. Other items, other checkouts and
accepted artifacts are outside this cleanup. Passing receipts and completed
check outcomes in the existing result store preserve checked packages while
their receipt, retained copy or tags still need completion.

After the required checks pass, `complete_artifact_builds.py` copies the measured
files to `worktrees/<checkout>/<unit>/<version>/<target>/` for a task checkout,
or directly to `beta-stable/<unit>/<version>/<target>/` for `release/local`.
It records the completed receipt and tag, then deletes that version's temporary
directory. An interrupted
copy can finish from the temporary files. An interruption after the tag needs
only the remaining cleanup; it does not repeat the build or tests. A new release
build preserves the two successful deployment versions recorded in that
deliverable's retention record while replacing its latest approved-build slot.
Old flat artifact-store locations are no longer read.
`.build/` receipts and check summaries remain committed in Git.

Cleanup examines only the requested checkout, deliverable or bundle, and target.
It never asks for file-usage information. Retained-output rotation uses the short
store lock; Promote/Ship and installers keep their existing release/destination
locks.

The internal `retain_artifact_versions.py` library implements 4F's scoped policy.
`store_artifacts.retain_completed_artifacts()` supplies the existing cleanup lock
for one unit, target and worktree or shared pool. The caller supplies accepted
builds and successful installations in completion order. Cleanup does not detect
file usage or scan other worktrees, destinations or units.

- Shared `artifacts/beta-stable/<unit>/<version>/<target>/`: two most recently
  successfully deployed distinct beta/stable versions plus the latest approved
  beta/stable build.
- `<destination>/deployed/<unit>/<existing-generation>/<target>/`: current and
  previous successful installations plus the latest successfully deployed
  beta/stable version, including the installer's recorded runnable files.
- `artifacts/worktrees/<checkout>/<unit>/<version>/<target>/`: that checkout's
  latest approved build, including alpha. Other checkouts have separate folders.

A bundle uses its release-bundle directory instead of separate member directories.
Slot overlaps keep one copy. Original receipt bytes, commit, check versions and
result identities remain unchanged; readers return the retained package paths.
Copying goes directly to the final directory and finishes before prior copies
are deleted. Obsolete directories are removed within the requested folder;
cleanup requires no ownership or usage record. Later calls finish incomplete
copying or deletion, without rebuilding or rerunning checks. Successful results
and Git receipts are not pruned.
Build approval (7/16), installation (17–19), promotion replacement (22), and Codex
adoption (31) connect these internal functions in their own steps; 4F does not
activate those public flows early.

Allocation creates the final version directory exclusively. It uses no
reservation file, per-worktree lock, staging publication or alternate writer.

### Exact-artifact foundation and update methodology

The common `execute_worktree_build.execute_build()` prepares versions and source,
calls `run_build_operations.execute_sdlc_operations()` for dependency-ordered
checks/builds and requested delivery, then uses `complete_artifact_builds.py`
for receipts, one result commit and tags. `store_artifacts.py` owns allocation,
file measurement and scoped retention. Native builders return their actual files
and designated installation artifact; callers no longer assemble a second
completed-build receipt. No legacy bundle callback or forwarding Build route
remains.

`recorded_build()` compares this worktree's latest eligible completed build with
current root-directory/additional-source files, command settings, actual tools
and consumed artifacts. Git identifies tracked edits, deletions and renames;
nonignored new files join the source inventory. Unchanged accepted outputs keep
their version and original passing results. Source changes allocate a new version;
check-only edits do not revoke package acceptance. Required checks use the same
test/check reuse engines as direct requests. Returned build reasons identify the
changed source, setting, tool or consumed artifact.

The storage module is packaged automatically with the owning skill's scripts.
Skill lifecycle includes its own `scripts/manage_checkpoints.py` directly;
it no longer uses a shared payload mapping. Artifact storage has no
checkpoint-helper dependency. No
receipt schema, index or artifact-search command is introduced.
Dependency locking remains separate from first-party artifact identity.

For skill maintenance, prepare one update record before edits. Keep its explicit
allowed file list, amend it for approved scope extensions, and repeat corrections
and checks in the same record. A passed verification becomes pending when scope
or checked inputs change. Finalize only at the real end of the requested work;
do not finalize/reopen between corrections. Finalization consumes the saved
successful verification, so later source advancement does not repeat its checks.
The generated-runner result contract and compatibility probe are implemented in
1e.3. Release invocation locking is connected in 2B and clean unsuccessful exits
in 3A; 3B supplies reports and 4B connects success cleanup. Affected-check reuse
remains step 6, with general ownership
derivation and an optional Nx trial later.

The 1c preservation checkpoint reverified the unchanged `prepare`, `amend`,
`verify`, `supersede` and `finalize` contracts against their existing behavior
tests. It adds no helper implementation, state-schema revision or test-selection
path: the active record, original baseline, approved monotonic scope additions,
repeated correction generations and recorded-success finalizer remain the
implemented behavior.

### Skill-update checkpoint storage (1e.1, corrected in 4D)

The imported helper
[`manage_checkpoints.py`](skills/ceratops-skill-lifecycle/scripts/manage_checkpoints.py)
stores disposable records for the code that writes them, called their
**producer**. Skill changes use the fixed owner name `skill-updates`.
Artifact operations no longer open an empty checkpoint directory. It is not a separate
command or a saved program counter.

Every worktree in the repository shares the Git common directory. The helper
derives this path without a caller-supplied operation ID:

```text
<git-common-dir>/ceratops/operations/<owner>/<worktree-id>/
```

The primary checkout uses `main` as its directory ID regardless of branch name.
A linked worktree's ID comes from its Git registration name, so another process
finds the same records even after the worktree moves. One directory holds one
unfinished request; producers bind it before recording additional essentials.

Each task worktree belongs to one thread. Ordinary edits, checks, builds and
saved requests take no worktree or checkpoint lock. `open_checkpoints` resolves
the request directory and keeps its context active until exit.
`read_checkpoint` reads a record; `write_checkpoint` writes immutable JSON
directly to its final path, reusing identical data and refusing conflicting or
unreadable data. Same-thread nested calls share the context. Opening or leaving
it does not delete records. `finish_checkpoints`, called by the outermost
caller after durable success, removes only its own records. Completion does
not list worktrees or inspect sibling requests, whether their worktrees still
exist or have been removed. Interrupted own-request deletion can be repeated
without rerunning accepted checks or builds.

`close_skill_change` treats an absent or empty request as already closed. This
covers interruption after deleting the last receipt and repeated close calls;
it records no acceptance and leaves unfinished, nonempty requests subject to
their existing successful-check requirements.

`discard_worktree_checkpoints` provides the corresponding cleanup across
owners after confirmed worktree removal. Step 20C connects it to the dedicated
cleanup script after ownership and stopped-command checks; until then, absent
worktrees' records stay. A still-present worktree or failed Git lookup prevents
that explicit deletion. Neither cleanup follows redirected paths or deletes
artifacts, build requests, installations or accepted results. There is no
scheduled cleaner, startup sweep or successful-command orphan sweep. Artifact operations
keep desired inputs and acceptance in build requests/receipts, not duplicate
checkpoint JSON.

The next authorized deployment must retire the exact obsolete
`ceratops/locks/skill-updates/<worktree-id>.lock` and
`ceratops/locks/artifact-versions/<worktree-id>.lock` files, relative to the Git
common directory, after old helper invocations stop. Until then those files
remain; the new helper neither creates, acquires nor removes them. Report any
still used by old helpers and leave them in place. This is one-time retirement,
not a recurring scan. Preserve saved requests and release/store/destination
locks: those protect shared release updates, store metadata and installations,
not ordinary work in a task worktree.

See the design's [five-function interface table and caller responsibilities](docs/design-draft.md#skill-update-checkpoint-storage-implemented)
for arguments, errors, storage limits and cleanup-only retries.

### Working-folder lifecycle refactor status

The agreed target methodology is documented in
[Working-folder acceptance methodology](docs/design-draft.md#working-folder-acceptance-methodology-planned).
It uses the existing worktree, pre-test and final receipt commits, separate
committed build and stored artifact receipts, and merge-back. Standalone Build
produces alpha versions; Promote qualifies beta versions. Delivery consumes
the selected version's recorded acceptance and bytes.

The `hold_write_lock.py` helper is implemented in 2A and mapped
into repository and skill lifecycle runtimes. It finds one shared lock at
`<git-common-dir>/ceratops/locks/release-local` from any repository worktree,
without requiring a remote. The pinned library's `lock_descriptor` function uses
native Windows/Linux locking without truncating the file or falling back to a
file-existence lock. Promotion, Ship and declared builds from the release checkout
wait up to 60 seconds for another holder,
using a monotonic deadline inside Python. After acquisition they run their normal
preconditions against the current repository. Other callers still try once.
The waiting limit does not limit the duration of the operation holding the lock.

Declared builds enter `execute_worktree_build.execute_build()` before
reading the release commit or SDLC contract. Its implementation in
`run_build_operations.py` follows `build-after` and `uses-artifacts` across
deliverable types. It completes prerequisite builds, runs each ready check
with its declared files, and passes the exact produced files to consumers,
then passes those files to requested delivery operations. A direct Build,
Promote-and-deploy and Ship's local build phase use this same call. Promotion
keeps its required source checks; applicable passing results remain reusable.
Independent task-worktree builds take no release lock.
Installations without a declared build keep their existing operation reports.
Repeated delivery requests retain their requested order; dependency builds run
once per target.

The runner consumes matching successful build results and existing tagged
receipts with the same recorded source, target and release level. Native builders
retain ownership of their existing artifacts, receipts and interrupted-output
cleanup. No new build history or checkpoint folder is created. A failed build
starts no dependent installation and never rolls back a completed promotion.
The MCP adapter receives the accepted wheel path and canonical native lock; it
does not search an output folder for an alternative wheel.

The retained lock file stores one Boolean, `unfinished_run`: its first byte
is `1` during work and `0` after explicit clean completion. Before allowing
protected work, the helper writes and flushes `1` in place. The outer owner
calls `complete(commands_stopped=True)` once its commands have stopped, whether
the attempt succeeded, failed or needs a model decision. `finally` writes and
flushes `0` before unlocking, including when propagating an exception. A crash
or unknown command shutdown leaves uncertainty. A later caller must acquire
the native
lock and explicitly confirm that the previous commands stopped before retrying.
Confirmation cannot bypass a busy lock or a caller-known running command.
The helper does not manage processes or infer recovery from a process exit.
Its sibling `release-local.owner.json` reports the current operation, PID and
process creation time, operation start time and optional `CODEX_THREAD_ID`.
The helper atomically replaces that one diagnostic using
`.release-local.owner.json.in_process`, then removes both before unlocking.
Startup under the native lock removes leftovers. Timeout results include the
elapsed wait and owner only when the process identity and lock holding interval
still match; otherwise they say `owner unknown`. These details never clear the
unfinished flag or permit skipping work. No background service is involved.
Keep this one fixed-size lock file outside checkpoint cleanup.

2B connects promotion, Ship, release synchronization, release PR preparation and
direct-release `fast-change` to this lock. Each current invocation holds it from
before selecting release work until its synchronous commands finish. Promotion
calls `github_pr_workflow.ship_repository.ship_repository(ShipOptions(...))`,
and Ship calls `github_pr_workflow.ship.ship()` directly. Neither call builds
CLI arguments or captures printed JSON; nested calls retain the same lock.
The public Ship CLI calls that same implementation. Independent processes cannot
borrow it. The lock
also covers today's CI/review wait, publication and installation calls.
Synchronization and PR preparation also take it when they can change the primary
checkout, even while it is on `main`: promotion may switch that checkout to
`release/local`. Commands confined to other non-release worktrees stay unlocked.

A waiting promotion or Ship performs no candidate work. On timeout its existing
command result reports `Release busy`, owner details and elapsed seconds.
An uncertain exit leaves the flag set. After establishing
that the previous commands stopped, repeat the same command with
`--confirm-previous-commands-stopped`; this cannot override a busy lock.
Commands must remain foreground commands, including their workers: a command
that detaches a writer is outside this guarantee. Manual Git does not participate.

The shared imported module
`skills/ceratops-repo-lifecycle/scripts/git_branch_operations.py` now owns local
branch/worktree lookup, normal task merges, guarded fast-forwards and branch
alignment. It takes no locks. Workflow callers still
choose branches, fetch remotes, run checks and acquire the release lock.
An existing release batch needs no fetch. Creating a batch still refreshes main.

3A ends an automatic attempt before handing corrections to the model. The shared
`command.py::release_write_context()` clears the flag after existing synchronous
command waits finish, then unlocks on return or exception. A failed check or
expired remote CI wait does not itself mean local commands remain running.
A launcher exception with unknown shutdown retains the flag even if caught.
Cleanup errors accompany the original cause. Corrections take place unlocked;
a fresh invocation takes the lock and reads current inputs. Clearing the flag
neither accepts failed work nor deletes checkpoints.

`command.py::run_command_for_json()` always starts the supplied external program,
such as pending-work management or `repository_operation.py`, and reads its JSON.
It does not dispatch by filename. Existing environment, working-directory and
GitHub retry behavior remain unchanged; malformed output keeps its captured
diagnostics. With `--report-directory`, phase events are flushed as JSON lines
before the terminal result; the JSON command reader forwards those events.

#### Complete failure reports and successful-work cleanup (3B/4B)

`promote-repository.py`, `ship-repository.py` and
`python -m github_pr_workflow ship` accept `--report-directory TASK_TEMP`.
The caller supplies `<shared-temp-base>/<repo-name>/<calling-worktree-name>/`.
The writer chooses `TASK_TEMP/_operation-reports/<action>/failures.json` and
replaces it on retries. It owns that dedicated directory and needs no file
ownership marker. Promotion's `--result-file` names a separate explicit export
outside `_operation-reports`.

`CERATOPS_TASK_TEMP_ROOT` supplies the shared temporary base. Without it,
`command.py::project_task_temp_root()` uses `<projects-root>/tmp`, where
`CERATOPS_PROJECTS_ROOT` overrides the primary checkout's parent directory.
Reports add the primary repository name and calling task's name. The supplied
task directory stays the same when execution moves to the primary checkout or
Ship removes the source worktree. Report cleanup looks only inside that task's
`_operation-reports` directory and does not follow redirected paths. The
environment does not carry task identity.

`command.py` atomically writes complete secret-redacted failures to that file
before returning a short error with `diagnostic_output`. It references existing
successful test/build result files without copying them. An existing complete
child report is referenced unchanged and remains owned by that child's helper.
Both `status` and `result` outcome fields identify successful evidence, including
reused passes; an explicit failed `status` takes precedence over a conflicting
passing `result`. A successful receipt cannot become a child's failure report.
Without a selected path, or when writing it fails, the complete diagnostics
remain in the returned error instead of being silently shortened.

Promote and Ship now pass actual successful operation results to
`repository_operation.py::remove_operation_failures()`. The executor also does
this after each successful command or exact reused check, before starting later
work. `command.py::remove_resolved_failures()` removes only those command/check
IDs from the report; it does not interpret individual error messages. Remaining
failures and successful-result paths stay in the same file. Once none remain,
`remove_failure_report()` deletes that exact managed file after commands stop.
Thus corrected tests can clear their report while promotion is still unfinished.
An unrelated pass, no-op, pending handoff, restart or phase change clears nothing.
Successful or mixed test/build results, receipts, acceptance logs, other
actions' files and user-retained files outside managed storage are not cleanup
targets. A malformed existing file is retained; the current error stays complete
in the response.

The direct workflows and both operation execution functions forward the task
directory. The unnecessary single-operation wrapper is removed. GitHub Ship's CLI
adapter is now `github_pr_workflow/ship_pull_request.py`; its command is unchanged.
GitHub check waiting now lives in `github_pr_workflow/wait_pr_checks.py`; its
behavior is unchanged. Ship retires a matching PR's CI failure after its checks
pass, even if review still needs attention. Saved successful delivery results
also permit cleanup without executing publication or installation again.
This includes completed release publication without local installation.
Cleanup errors accompany the successful result without changing it into failure.
Step 6E handles test-runner-owned reports; 20C/21 connect explicit request
abandonment/replacement and worktree removal, which are separate cleanup triggers.
No scheduled cleaner or additional acceptance checks are introduced.

4C places installation after completed promotion, outside the code that can
restore the previous release commit. Plain Promote unlocks after its local
cleanup. Promote-and-deploy retains release protection while the current
installer reads that exact selected commit; installation failure reports the
completed promotion and never reverses it or retries installation. Ship retains
its outer lock through its current installation and cleanup. Standalone skill/MCP
installation protects the release source too, but never locks a task worktree.
Plain source directories without Git metadata skip Git lock discovery entirely.
The existing installer takes its destination lock inside release protection;
it cannot start Promote/Ship while holding that destination lock. Explicit
in-process installer calls share ownership with Promote, Ship and fast-change.
The 2B/3A–3C/4A–4E batch is implemented, locally promoted and deployed.
Local Promote-and-deploy prepares operations in skill mode and executes their
declared installers. CI mode still defers installation; a deferred handoff is
never reported as an installed result. No-op declarations remain no-ops.
Artifact-only installation remains steps 17–19/22/27B: only then can deployment
stop reading the checkout and release protection end before installation.
4A removes checkpoint locks and scans of other worktrees' requests; optional
automatic child cleanup remains later work.
See [Release locking and unfinished operations](docs/design-draft.md#release-locking-and-unfinished-operations).

`uv run --locked` is unrelated: it requires the existing dependency versions
in `uv.lock` rather than updating that file. It does not lock a worktree or
serialize commands.

| Area | Current status | Next boundary |
| --- | --- | --- |
| 1a release declarations | Implemented | Keep shared SDLC readers; connect exact-output producers later |
| 1b receipt verification | Implemented v2 verifier plus internal v3/v1 receipt definitions and saved-chain reader | Connect public lifecycle callers in later steps |
| 1c correction continuity | Implemented and preservation-verified; finalization consumes recorded success without rechecking the checkout | Reports and matching-success cleanup connected in 3B/4B |
| 1d/4D/4E build/test/store | Implemented v2 transaction and internal directory-first production with version-local requests, exact B-to-C receipts and immutable tags | Public Build and receipt-driven Promote remain in 16/22 |
| 4F scoped artifact retention | Internal unit/target/worktree-or-destination selection, direct retained copies and interrupted cleanup; readers report actual retained paths | Build, installer, promotion and Codex connections remain in their adoption steps |
| 4G repository report cleanup | Installers return installation results only; repo lifecycle consumes its recorded outcomes and removes its exact completed report; missed failure-report deletion finishes on a matching-success call without repeating accepted work | Artifact-only installation and the separate repo cleanup entrypoint remain in their later steps |
| 1e.1/4A shared checkpoints | Implemented storage and fresh-invocation discovery without request locks; completion deletes only its own request; 4D removed the artifact checkpoint wrapper | 20C connects dedicated worktree cleanup; the one-time retirement removed 26 orphan lock files and retained five belonging to present worktrees |
| 1e.2 skill-change generations | Implemented immutable approvals, states and check results, five descriptive commands, interrupted-write recovery and completion cleanup; new committed receipts use `build_receipt.json` | 2B protects direct-release changes; historical committed receipts retain their recorded names |
| 1e.3/6A test-result contract | Implemented generated-runner contract, compatibility probe and standalone repository-runner adoption | 6B–6E connect result ownership, retention and affected-check orchestration |
| Completed-build consumption | Implemented internal v2 reader; recorded acceptance and exact stored paths survive current test/input changes | Connect public receipt-based Deploy in later steps |
| 2A release-lock helper | Native release lock, nested ownership and durable unfinished-run flag; promotion/Ship now wait up to 60 seconds and report the current owner, while other callers retain immediate refusal | Windows checks passed; Linux execution and optional automatic process cleanup remain separate |
| 2B Git separation and release writers | Shared `git_branch_operations.py`; promotion, Ship, release sync, PR preparation and fast-change use the native release lock | Implemented, locally promoted and deployed with 3A–3C/4A–4E |
| 3A direct Ship calls and stopped-attempt release | One callable Ship implementation, external-command-only JSON helper and exception-safe clean lock exits; model corrections run unlocked | Standalone installers and fast-change share command-stop tracking; optional process supervision remains deferred |
| 3B/4B failure reports and cleanup | Caller-selected paths, complete redacted diagnostics and successful-result references; actual command/check/delivery successes remove matching failures without repeating accepted work | 6E/20C/21 connect child-report and abandonment/removal cleanup |
| Working-folder attempts and result reuse | Planned | 6/7 connect qualification-level baselines, successful-result reuse, success-only receipts and receipt commits; 8 selects affected units |
| Merge-back and beta qualification | Planned | 9/22 remove the remote prerequisite for local promotion and activate merge-back, incremental qualification and guarded fast-forward |
| Public Build and receipt Deploy | Planned | Connect producers/consumers before repository adoption; installation does not rebuild or repeat acceptance tests |
| CI receipts and GitHub delivery | Planned | 24–27 connect CI-owned builds/receipts/checks/publication, protected PR merge, exact published-or-CI artifact installation and completion cleanup |

The completed-build readers remain internal capabilities; they do not activate
public Build or receipt-based Deploy. Each subsequent implementation step must
update this table, actual command guidance and affected output-lifecycle rows in
the same working revision. Unused internal additions stay labeled
internal/planned until their consumers are connected. Existing supported
commands remain usable.

The approved changes below are **planned**, not new behavior of today's commands:

- Promotion reuses applicable passes from the same or a higher qualification
  level: alpha can reuse alpha/beta/rc/final; beta can reuse beta/rc/final; rc can
  reuse rc/final; final can reuse only final. Receipts, exact inputs and compatible
  execution context are required; a tag alone proves no test ran.
- Ship compares each release bundle with its last published final version, or its
  last accepted final CI version when publication is not configured. A changed
  unit initially runs its full final suite; corrections retain applicable passes.
  Unchanged final units retain their versions and do no build/test work. The
  existing input/dependency graph selects changed units, affected consumers and
  checks without rebuilding unchanged upstream prerequisites.
- High-level receipts record successful effects only. Specific failed tests,
  cause diagnostics and essential unfinished-request information remain useful;
  there is no aggregate failed-candidate receipt or second validation of a newly
  constructed successful receipt.
- CI builds/tests the exact candidate, then a separate trusted job appends the
  receipt-only commit to remote `release/local` only if its tip is still that
  candidate. Required checks report the existing acceptance on the new commit
  without rebuilding, retesting or creating a receipt loop. Local Ship fetches
  **and fast-forwards** its release branch; it does not carry receipts to GitHub.
- Ship refreshes remote `main` before merge, prefers local fast-forward and
  merges only divergent histories. GitHub's final PR merge commit is allowed;
  required checks, reviews and the up-to-date requirement cannot be bypassed.
- After merge, trusted GitHub Actions publishes the accepted bytes when selected.
  With no publication configured, installation uses the exact accepted Actions
  artifacts instead. A failed configured publication cannot choose that fallback.
  Expired artifacts without an exact trusted cached copy are unavailable, not
  permission to rebuild an accepted version.
- Local installation failure stops for diagnosis, with no automatic retry.
  Report publication/CI success separately; a local fix permits explicit resume
  from the same files. An artifact fix requires a new version; ordinary compatible
  bug fixes use a patch version. Successful completion removes only its own
  checkpoints. The dedicated worktree cleanup script removes abandoned records
  after its ownership and stopped-command checks; 20C connects that path.

See [test reuse and affected checks](docs/design-draft.md#acceptance-reuse-and-affected-checks),
[the complete Ship sequence](docs/design-draft.md#ship-ci-receipts-and-local-installation)
and [completion cleanup](docs/design-draft.md#shipped-task-work-and-planned-abandoned-work-cleanup).
GitHub workflows call the repository commands directly. Ship executes the
same declared commands from outside the repository.

After its local checks pass, Ship commits reusable source test results to
`.ceratops/results/check_summary.json` on `release/local` and includes that
commit in the same pull request. Each later Ship replaces that file when it
has fresh results to share. New worktrees inherit the summary through Git and
match its original passes against their own inputs. The summary itself is
excluded from check inputs and changed-file test selection.

### Generated-output lifecycle

Persistent means intentionally retained, not necessarily overwritten. The owner
of each new output defines its lifetime; an ignored directory is not a cleanup
policy. These are the runtime paths used by the foundation and update workflow:

| Runtime path | Class and owner | Rewrite, retention, or cleanup trigger |
| --- | --- | --- |
| `<automation-dir>/dependabot-repository-{preflight,finalize}.json` and the selected output's `.<name>.failed.tmp` | One current report per phase and its temporary failure write; the lifecycle skill's dependency queue entrypoint | `--automation-dir` reads the caller-owned repository scopes and binds the independent snapshot/sync adapters. Preflight retires the preceding final report; each phase retires its selected report and partial before execution. Missing results or operational failures produce dated unavailable-state reports. Atomic failure writing and the next ordinary call remove only that report's partial. Explicit output overrides retain unrelated reports. |
| `<shared-git-directory>/ceratops/artifacts/worktrees/<checkout>/_in-test/<unit>/<version>/` | Temporary build/test output; `store_artifacts.py` and build completion | One build runs per worktree. Allocation removes unfinished output only for that checkout/item. Passing receipts or saved check outcomes preserve checked files until completion; success removes the temporary copy. |
| `.ceratops/build/<unit>/<version>/build_receipt.json` with an optional `<target>/` | Direct final worktree result; operation runner | Qualification validates the final artifact/evidence bytes and writes the canonical receipt directly. A byte-identical valid file is reused, an invalid interrupted write is replaced, and a different valid receipt blocks. C commits these exact result paths without including unrelated staged work. Historical versions are read at the exact saved path/hash, including `receipt.json`; no old tag or receipt is rewritten. |
| Sibling `check_summary.json` | Compact original check outcomes and input facts; build completion | Written directly after required checks pass and committed with the receipt that names its hash. An interrupted partial is repaired from the same accepted outcomes; exact bytes are reused. Git retains completed historical versions. Check reuse reads the tagged blob without needing packages or full logs. |
| `artifacts/<unit>/<version>/.diagnostics/<target>.json` | One bounded current failure report per version/target; `complete_artifact_builds.py` | Direct writes replace older or interrupted diagnostics. Receipt/tag completion removes resolved reports. No temporary copy or cross-version write lock. |
| `artifacts/<unit>/<version>/` with optional `<target>/` | Final output; allocator, builder and completion owner | Exclusive directory creation selects the version before source version preparation and B. Existing tags stay occupied after byte pruning. Untagged directories and outstanding requests stay out of retention. Scoped originals keep the named worktree's latest approved build. |
| `artifacts/beta-stable/<unit>/<version>/<target>/` and `<destination>/deployed/<unit>/<existing-generation>/<target>/` | Complete retained copies; `retain_artifact_versions.py`, called by the store or installer owner | At scoped retention calls, keep the finite slots above within the requested group; no file-use information is required. Copy first, record the complete choice, then remove obsolete owned copies. No scan of unrelated groups and no deletion of historical Git acceptance. |
| Each managed copy's `.retained-files.json`, `.build_receipt.json`, and deployed `.installation_receipt.json`; each group's `.retention/<target>/<pool-or-worktree>.json` | Exact file inventory, original receipt bytes and current selection; scoped retention library | Written directly, without temporary copies or generations. Inventory survives interrupted deletion until that copy is gone. Selection lists only retained copies and unresolved deletion candidates; ordinary calls retry those candidates. Original receipt bytes and identities are never regenerated. Worktree-removal cleanup remains in 21. |
| `artifacts/.locks/store.lock` | Persistent native cross-version cleanup lock; `store_artifacts.py` and `filelock` | Protects retention selection/deletion only. Allocation never waits on it; request, receipt and tag writes do not hold it. Not a worktree lock or allocation reservation. |
| `<shared-git-directory>/ceratops/operations/skill-updates/<worktree-id>/` | Disposable skill-change records; `manage_checkpoints.py` | One unfinished request per worktree, without a request lock. Immutable direct records retain the original baseline and successful checks; outermost completion deletes only its own records. Dedicated removed-worktree cleanup is connected in 20C. Artifact operations do not use this directory. |
| `<shared-git-directory>/ceratops/locks/{skill-updates,artifact-versions}/<worktree-id>.lock` | Obsolete files from the old checkpoint helper | No new creation or use. One-time retirement removed 26 files for absent worktrees after Git-registration and native-lock checks; five present-worktree files remain. Dedicated worktree cleanup owns their later removal, not another task's startup. Other locks and saved requests stay untouched. |
| `operations/skill-updates/<worktree-id>/update_request.json`, `states/<generation>.json`, `check_results/<generation>.json`, `completion_receipt.json` under the shared Git directory's `ceratops/` | Disposable update continuity; `skill-update-workflow.py` | Keep the original request/baseline, current state plus two predecessors and their referenced check results. Write new generations directly; repair only malformed unreferenced tails, never valid conflicts or changed accepted results. Explicit `close_skill_change` consumes saved success, writes the completion receipt, then removes only that request's checkpoints. The receipt survives interrupted cleanup and is deleted last. Caller input requests remain caller-owned. |
| Update check scratch directories and cleanup records | Temporary check work; `skill_update_scratch.py` | Removed when each check scope exits; recorded unfinished cleanup is retried before another check. Explicit check-output paths remain caller-owned. |
| Existing test-runner scratch and `.build/test-diagnostics/pytest-failure.json` | Temporary execution scratch and persistent latest-failure report; repository test runner | Scratch is removed when the subprocess exits; failure evidence is rewritten on failure and removed by a successful run at that selected path. The existing runner remains its owner. |
| Configured `.venv`/dependency environments, `__pycache__`, `.pytest_cache`, `.mypy_cache` and `.ruff_cache` | Persistent reusable development data; uv/Python and the owning check tool | Environments are synchronized to their project lock; cache entries are refreshed or invalidated by their owning tool. They are not bundle inputs or proof of passing artifact tests, and this flow does not purge them. |

No new rotated history is introduced. Test evidence and dependency locks inside
a completed bundle have the bundle's persistent lifetime, not the scratch
environment's lifetime. Transaction details and recovery limits are documented
in [the existing design draft](docs/design-draft.md#exact-artifact-bundle-transaction).

Checkpoint IDs come from Git registration: `main` for the primary checkout and
`linked-<SHA-256 of registration name>` for a linked worktree. They survive
`git worktree move`; callers supply no operation UUID. Externally abandoned
checkpoints stay until the dedicated worktree cleanup script removes them. The shared
`discard_worktree_checkpoints` interface can remove them across owners after
confirmed worktree removal; its controlled-removal caller is planned in step 20C.
See [checkpoint interfaces and limits](docs/design-draft.md#shared-checkpoint-storage-implemented).

The test runner writes collection snapshots and failure diagnostics directly to
their selected final paths, reads the bytes back, and reuses an exact existing
file. A later owning run overwrites an interrupted or different file; it does
not create a sibling publication file or move another copy into place.

MCP server deployment at
`deliverables.mcp-servers.<name>.actions.install` routes to
`ceratops-mcp-server-lifecycle/install`. That skill's installed executable
binding calls the installed MCP server manager with `--source` set to the
selected repository.
The manager reads the MCP server name and version from that checkout's `pyproject.toml`.
There is no separate command named "SDLC install."

The current `ship` implementation derives its optional pending-work scope from
the staged branch. When present, the same generic scope is checked before the
first remote push, after synchronization before release publication and local
deployment,
and again before cleanup because local state can change while CI or operations
run. Pre-push detection returns compact `pending_work` output with
`remote_mutation: false`; later detection reports `remote_mutation: true`
because the merge already occurred. The initial integrated ship request
authorizes the complete workflow. Its final merge uses admin only after
readiness, CI, Codex-review, and exact-head gates pass; standalone merge
behavior remains unchanged.

Ship cleanup discovers task worktrees and local `codex/` task branches across
the repository, including older batches absent from the pending-work scope.
Removal requires clean Git state including untracked files and the exact head
included in the synchronized shipped commit. Thread archive status and catalog
availability do not block removal. Dirty or unshipped work, locked worktrees,
and protected checkouts stay. Run shipping from outside the task worktrees
selected for cleanup so the parent shell does not keep a worktree open.
The repository lifecycle helper `retire_shipped_work.py` optionally reads the
existing Codex thread catalog without writing it, rechecks current Git and path
conditions, and retains only unfinished removal records under
`<common-git-dir>/codex/repository-lifecycle/shipped-cleanup/`. A persistent native
lock serializes cleanup; successful removal deletes its record and atomic-write
sibling. Recovery never repeats completed publication or deployment.
Worktree removal also clears matching task directories under
`<repo-parent>/tmp/<repo-name>` by exact worktree name or a thread UUID proven by
its worktree marker or exact recorded working directory. Broad name/branch hints
never authorize deleting another thread's files. Missing metadata leaves
unidentified thread-temp directories untouched. Unrelated task directories
remain; a temp-removal failure keeps its removal
record for the next cleanup attempt.
Standalone `cleanup` accepts `--worktree <absolute-path>` to select one canonical
task worktree and its associated branch. Preview, removal, unfinished-record
handling and atomic scratch cleanup stay within that selection; sibling
worktrees and unchecked-out branches remain outside it. Omitting the option
keeps repository-wide discovery, including during Ship.
Before Git removal, exact matching promotion sources become `deleting`; after
their branch is gone, cleanup retires those entries through the promotion owner.
Unrelated entries stay intact, and interrupted removal cannot leave a missing
`retained` source blocking the next Ship.
If a selected source head has moved since promotion, scoped cleanup retires
its stale entry and leaves the branch to repository-wide cleanup, which checks
the live head independently. An unfinished worktree cleanup record still
blocks retirement of the stale entry.

### Governance proposal construction

For an ordinary proposal, run `proposal-workflow.py init` with a verified task
root, UTF-8 failure and regression files, repeated `--context RULES HISTORY
RULE_IDS`, and repeated `--replacement RULES HISTORY EXPECTED_FILE
REPLACEMENT_FILE`. Use `-` for a source without history. For an `AGENTS.md`
target this selects its adjacent `AGENTS.history.json`, even when absent;
the review template requests the first decision and acceptance freezes both
outputs. Context declarations are optional for a first-history-only proposal.
The helper constructs
and prepares the closed request and emits the candidate paths plus one
`next_action`. Pending review responses also include the annotation-only
`review_input_template` for the caller:
editable candidate fields, append-entry examples for target companion histories,
nonempty UTF-8 assessment text, and the next submission command with its allowed
choices. This description comes from the saved target context, remains available
while a candidate is unfinished, and omits frozen acceptance outputs. Reading it
does not change proposal files. Completed and interrupted responses omit it.
Run `proposal-workflow.py run --state STATE` to inspect that
action, or add `--assessment-file FILE --outcome OUTCOME --regressions RESULT`
to submit the semantic decision without writing workflow JSON by hand.

For a caller-owned complete specification, run `uv run --project scripts
--locked python skills/ceratops-governance-lifecycle/scripts/proposal-workflow.py
construct --spec SPEC` from the repository root. The UTF-8 JSON shape is:

```json
{
  "schema": "ceratops-governance-proposal-spec.v1",
  "task_temp_root": "<absolute existing task-temp directory>",
  "sources": [
    {
      "rules": "AGENTS.md",
      "history": "AGENTS.history.json",
      "rule_ids": ["SKILLS-HELP-01"],
      "replacements": []
    },
    {
      "rules": "skills/skill-name/references/action.md",
      "history": null,
      "rule_ids": [],
      "replacements": [
        {
          "expected_old": "<exact current text>",
          "replacement": "<approved replacement text>"
        }
      ]
    }
  ],
  "failure": "<observed failure and relevant evidence>",
  "regressions": "<behavior and scope to preserve>",
  "max_iterations": 200,
  "mutation_authorized": false,
  "expected_side_effects": ["write proposal artifacts in task-temp"]
}
```

List the complete applicable sources in precedence order, including the global
source when applicable. Paths to sources resolve from the working directory.
Context sources require history and selected rule IDs; the helper captures their
current rule text. Targets require exact replacements, with null history only
when none exists. The existing preparation checks validate histories, exact
matches, source integrity and skill-owned Markdown policy; JSON and TOML are parsed
without reformatting. The constructor never changes governed sources, including
when mutation is authorized.

Inside the verified task-temp root, construction creates `proposal-request.json`,
`proposal-original.json`, `proposal-regressions.md`, `proposal-state.json`,
`proposal-context.json` and `iterations/`. It refuses existing output paths.
Stdout returns the pending iteration paths plus `state` and `champion_output`.
Continue with `run`, which generates the request at convergence. After the
lower-level `advance`, call `generate-update-request`. Completion removes
generated inputs and controller artifacts, retaining the proposal's
`update-request.json` when awaiting approval and preserving the caller's spec.
A failure before state creation
removes only unchanged generated inputs; a later failure reports the preserved
state path for recovery. Callers needing explicit output paths or ownership can
continue using `prepare --request REQUEST` with the complete request format.

Pending candidates use `ceratops-rule-candidate.v2`: `schema`, `rule_stack`,
`targets`, `history_operations`, and `acceptance`. Initially `acceptance` is
null and history operations are empty. Supply proposed history appends or exact
ID migrations alongside the replacement text, before advancing. Non-rule
Markdown and TOML edits do not need a companion history. Each accepted candidate
contains the complete prepared output, destination base hashes, original check
results and check-version identities. The controller adds the semantic assessment
and regression result; the generator embeds this exact acceptance in one request.

Passing checks does not end optimization. Each accepted improvement resets the
consecutive-no-improvement count; three completed non-improving reviews converge.
An iteration cap reports `interrupted: true`, never successful completion.
Mechanical errors retain the pending iteration. An identical accepted candidate
retains its original acceptance even if a validator or policy later changes.

At convergence, `run` invokes `generate-update-request` automatically. For a
completed state reached through lower-level commands or a recoverable failure,
use `proposal-workflow.py generate-update-request --state STATE`. Its ordinary
output is the single task-owned `update-request.json`, with version 6 fields
`version`, `task_temp_root`, `request_disposable`, `accepted_candidate`, and
`accepted_candidate_sha256`. The accepted candidate is embedded, including exact
destination bytes, original-file identities and original check evidence; no
pointer file or candidate file is needed for application.

Set `--mutation-authorized` at initialization only when the user has authorized
application. The driver invokes `apply_rules_update.py --request REQUEST` in the
same Python environment and returns `OK` after application and cleanup. A
proposal-only run returns `status: awaiting_approval`, the request path and the
next approval action. After approval, invoke the updater with that retained
request. Explicit generation also accepts `--mutation-authorized` for approval
received after the proposal was initialized.

Application consumes the frozen output; it does not format, reconstruct history,
or rerun Markdown, TOML, graph or candidate validation. It compares the supplied
artifact identity and destination base identities, writes with rollback, and
checks only write integrity. A destination edit requires a new proposal, not
revalidation of the unchanged winner. The original tests remain part of its
acceptance regardless of later checker versions.

For a supplied candidate, including history-only repairs with no targets, use
`proposal-workflow.py generate-update-request --candidate CANDIDATE
--task-temp-root ROOT`, adding `--mutation-authorized` for authorized application.
New candidates are accepted once; unchanged accepted candidates reuse their
original evidence. The supplied candidate remains caller-owned. Temporary
acceptance evidence is removed on exit.

The proposal workflow owns its state, iterations and declared inputs beneath
the verified task-temp root. It retains those while unfinished or failed, then
removes them after exporting a proposal or completing an authorized application.
Each root has one retained application request; conflicting existing output is
rejected. The updater deletes that request after success when declared
disposable. A retry after completed writes verifies the exact saved bytes and
finishes cleanup without writing again. Foreign or mixed destination contents
block recovery. Caller-owned inputs and unrelated files are preserved. No
additional receipt, application log or background cleanup process is created.

## Contracts

Each repository owns one lifecycle contract:

- Applying current compatibility creates `.ceratops/sdlc/sdlc.yml` version 4
  from the
  repository-neutral schema and template under
  `skills/ceratops-repo-lifecycle/references/`. It separates package build
  outputs from MCP servers and skills, places structured lifecycle handoffs in
  ordered steps, and exposes declared package prerequisites without executing
  their build or installation actions. MCP server installation can also run a
  repository-owned script directly. An MCP server may declare one package prerequisite
  or none. Version 5 adds release-bundle declarations. The shared loader supports
  only v4 and v5; v1 through v3 require an explicit repository-owned upgrade.
- Operation `status: completed` records command completion. A successful step
  whose entire stdout is a JSON object with nonempty string `schema` and
  `status` fields is retained unchanged in `step_results` as
  `{"step": POSITION, "result": OBJECT}`. `POSITION` is the step's one-based
  position in the selected action. Domain success still
  requires the producer's schema, status and evidence checks; `OK` is not
  translated to `deployed`. Capture does not validate that domain schema.
  Stdout above 65,536 UTF-8 bytes yields
  `{"step": POSITION, "result_omitted": "stdout_limit"}` without content.
  Logs, mixed output, non-object JSON, malformed JSON, duplicate members and
  non-finite numbers or container depth above 64 are suppressed; successful
  stderr is never forwarded.
  Earlier captured results survive later step failure or commit drift.
  Promotion returns them and shipping persists them in existing operation
  checkpoints for resume. Missing results, including older saved operation
  metadata, do not authorize replaying a completed mutation to recover output.
- On command failure, diagnostics include a concise error excerpt and preserve
  bounded structured errors from each output stream. Excerpts extract error
  details before shortening the output and retain reported diagnostic-file
  locations. CI log retrieval may fall back to the raw log of the completed
  job; it never reruns the failed command.
- `skills/ceratops-repo-lifecycle/references/contracts/github-contract-source-docs.json`
  records official source documents and reference repositories used by GitHub,
  repo, PR readiness, code, artifact, and repository-validation contracts. Its
  `repository_validation` scope includes tool documentation and discovery
  indexes; contract review also performs bounded web searches for missing tools.
- `skills/ceratops-repo-lifecycle/references/contracts/ceratops-compatibility-deterministic-contract.json`
  owns compatibility destination/template mappings, required-file conditions,
  accepted manifest profiles, CI arguments, and managed-skill routing defaults.
  Its closed schema and loader validate the internal companion review contract
  and SDLC defaults before target mutation. Contract review checks both
  documents;
  compatibility application and health review apply the companion requirements
  from local declarations and execution results, without an external registry.
  It also owns the isolated uv runtime, Python-test discovery and required
  runner, SDLC version and CI execution boundary. Structural success alone
  does not prove test coverage or custom-validator separation.
- `skills/ceratops-repo-lifecycle/references/contracts/repository-validation-contract.json`
  owns the conditional checks used to generate missing repository validators
  and CI workflows. Its closed schema and loader validate all entries and
  evidence scopes before selection. It contains validation behavior only;
  tests and dependency versions belong to repository declarations.
- `skills/ceratops-repo-lifecycle/references/contracts/github-org-deterministic-contract.json`
  defines deterministic organization settings, policy, identity, security,
  Dependabot, and default-logo/custom-logo checks.
- `skills/ceratops-repo-lifecycle/references/contracts/github-repo-deterministic-contract.json`
  defines deterministic live GitHub repository settings, security,
  branch/ruleset, Actions policy, queues, releases, and stale GitHub state
  checks.
- `skills/ceratops-repo-lifecycle/references/contracts/github-pr-readiness-deterministic-contract.json`
  defines deterministic live PR readiness checks used before merge and
  auto-merge decisions.
- `skills/ceratops-repo-lifecycle/references/contracts/code-repo-deterministic-contract.json`
  defines deterministic repository-content checks for files, workflow text,
  Dependabot config, community templates, CODEOWNERS, local git state, local path
  references, and secret-pattern scans. Dependabot checks parse YAML and match
  detected manifest directories to update entries, including directory globs,
  GitHub Actions' root, and declared workspace/module membership. Unresolved
  dynamic build membership requires explicit directory coverage.
- `skills/ceratops-repo-lifecycle/references/contracts/artifact-deterministic-contract.json`
  defines external artifact checks for PyPI, npm, DockerHub or OCI registries,
  GitHub Container Registry, GitHub releases, docs sites, and other package
  registries. npm runtime requirements use the declarations preceding each
  publishing command in its own job; unrelated jobs and later setup steps do
  not supply version evidence. Unresolved versions remain blocking findings.
- `skills/ceratops-skill-lifecycle/references/contracts/skill-contract-source-docs.json`
  records official skill-standard documents and installed OpenAI skill
  references used by skill-design contracts.
- `skills/ceratops-skill-lifecycle/references/contracts/skill-deterministic-contract.json`
  defines deterministic Ceratops skill checks for source structure, resource
  layout, metadata, shared-section generation, runtime payloads, public docs,
  portability, and contract presence.
- `skills/ceratops-repo-lifecycle/references/contracts/*-nondeterministic-contract.json`
  and
  `skills/ceratops-skill-lifecycle/references/contracts/*-nondeterministic-contract.json`
  files capture checks that need intent judgment, prose review, browser
  confirmation, or current-doc interpretation after bundled evidence is
  collected.
- `skills/ceratops-repo-lifecycle/references/schemas/` contains shared closed
  schemas for state, repository operations, PR-readiness, non-deterministic,
  and source-registry contract families.

Run deterministic checks with bundled selections instead of one command per
setting:

```powershell
Push-Location .\skills\ceratops-repo-lifecycle\scripts
python -m github_contract_engine audit-snapshot --repo-root ..\..\..
python -m github_contract_engine validate org --org ORG --subset all --params-file PATH
python -m github_contract_engine validate repo --repo OWNER/REPO --surface repo --subset settings --local-repo-path PATH
python -m github_contract_engine validate repo --repo OWNER/REPO --surface code --subset content --local-repo-path PATH
python -m github_contract_engine validate repo --repo OWNER/REPO --select repo:dependency --select code:dependency --local-repo-path PATH
python -m github_contract_engine validate repo --repo OWNER/REPO --surface artifact --subset artifact --local-repo-path PATH
python -m github_contract_engine validate repo --repo OWNER/REPO --surface all --subset health --local-repo-path PATH --evidence-file EVIDENCE --summary-json --levels ERROR,WARN,NEEDS_AI_AGENT_REVIEW
python -m github_pr_workflow validate --pr NUMBER_OR_URL --cwd PATH
python -m github_pr_workflow ship --help
python -m github_contract_engine codeql-disposition --help
python -m github_contract_engine validate consistency
Pop-Location
uv run --project scripts --locked python skills/ceratops-skill-lifecycle/scripts/skills-consistency-source-validator.py --mode full
```

The organization and repository/artifact commands are package operations over
 the shared `scripts/github_contract_engine/` state engine.
`compose_desired_state.py`
selects and parameterizes the JSON contract assertions;
`collect_observed_states.py` calls reusable collectors once and composes one
observed-states JSON document; `compare_states.py` applies generic operators;
and `format_report.py` renders the result. Collectors produce facts rather than
per-check verdicts. GitHub remediations are separately registered under
`remediations/`; Docker Hub, PyPI, npm, Maven Central, NuGet, crates.io,
RubyGems, and PowerShell Gallery collectors are read-only.
Organization parameters resolve from contract defaults, the `--params-file`
(default `$CODEX_HOME/gh-contract-params.json`), named flags, then repeatable
`--param KEY=VALUE` overrides.

GH lifecycle validators use `ERROR`, `WARN`, and `NEEDS_AI_AGENT_REVIEW` for
actionable findings. `ERROR` and `WARN` are blocking;
`NEEDS_AI_AGENT_REVIEW` is judgment-required evidence that the review owner must
classify before closure. Repo-health summary JSON includes compact stale-state
inventory counts and samples for PRs, branches, tags, releases, and local path
references when present. It also reports the observed community-profile health
percentage and its 100% contract target; inventory alone is not a finding.
Local health validates each present `.ceratops/sdlc/sdlc.yml` against its
installed schema
and checks generic repository compatibility. It rejects v1 through v3 instead
of proposing an in-place migration. Ship validates selected publication
operations before remote mutation. Local health records structural
compatibility and validation readiness, but does not execute repository
validators, SDLC actions, or tests.

Collect review evidence for non-deterministic checks with:

```powershell
Push-Location .\skills\ceratops-repo-lifecycle\scripts
python -m github_contract_engine collect --surface org --org ORG --json
python -m github_contract_engine collect --surface repo --repo OWNER/REPO --local-repo-path PATH --json
python -m github_contract_engine collect --surface code --repo OWNER/REPO --local-repo-path PATH --json
python -m github_contract_engine collect --surface artifact --repo OWNER/REPO --local-repo-path PATH --json
python -m github_contract_engine collect --surface pr --pr NUMBER_OR_URL --local-repo-path PATH --json
Pop-Location
```

Contract surfaces select the area being checked. GitHub, code, artifact, and PR
surfaces are read by `github_contract_engine` and `github_pr_workflow` package
commands.
The skill surface is represented by
`skills/ceratops-skill-lifecycle/references/skill-*` and
`skills/ceratops-skill-lifecycle/scripts/skills-consistency-source-validator.py`.
Skills pass or choose a surface only when they are doing an explicit audit,
drift check, uncertain-state check, or broad closeout claim.

| Surface | Runs When |
| --- | --- |
| `org` | GitHub organization settings, org security policy, org Actions policy, teams, roles, identity, and org-level Dependabot posture need an audit. |
| `repo` | Live GitHub repository settings, Actions policy, security toggles, rulesets, labels, releases, queues, and other GitHub-hosted repo state need an audit. |
| `code` | Repository contents, workflows, Dependabot config, CODEOWNERS, local git state, local path references, or local secret-pattern posture need an audit. |
| `artifact` | External deliverables or registry state such as PyPI, npm, DockerHub, GHCR, release assets, or docs publishing need an audit. |
| `skill` | Skill-design standards need contract refresh, or a skills repository and its metadata, actions, helpers, runtime, docs, and automation consumers need contract-compliance review. |
| `pr` | A live PR merge or auto-merge decision needs fresh readiness evidence. |
| `all` | Full repo health, repo creation, or explicitly broad governance review is in scope. |

When one workflow needs both live GitHub repository state and repository
contents, use repeatable `--select surface:subset` entries in one validator
process. Do not rely on a combined repo-plus-code surface.

Subsets are optional audit filters for explicit contract runs. They narrow
check IDs inside the selected surface. They do not mean regular skill
maintenance
should run contract checks after every change.

| Subset | Runs When |
| --- | --- |
| `settings` | Only GitHub repo settings or process settings are in scope. |
| `dependency` | Dependabot, vulnerability alerts, dependency-review, dependency labels, or dependency update posture is in scope. |
| `content` | Repo files and workflow policy are in scope without live GitHub settings or artifacts. |
| `artifact` | Artifact classification, publish workflow, registry metadata, provenance, and consumer evidence are in scope. |
| `create` | Initial repo creation or production hardening is in scope; stale-state-only checks are skipped. |
| `health` | Full health audit is in scope. |
| `all` | No workflow narrowing is applied. |

Common intended combinations:

| Command Surface | Command Subset | Who Runs It |
| --- | --- | --- |
| org validator, implicit org surface | `settings` | `$ceratops-repo-lifecycle` repo-contracts-review for contract governance; health-audit only when org posture is part of a live health audit. |
| org validator, implicit org surface | `actions` | `$ceratops-repo-lifecycle` repo-contracts-review for contract governance; health-audit only when org Actions posture is part of a live health audit. |
| org validator, implicit org surface | `dependabot` | `$ceratops-repo-lifecycle` repo-contracts-review for contract governance; health-audit only when org Dependabot posture is part of a live health audit. |
| org validator, implicit org surface | `security` | `$ceratops-repo-lifecycle` repo-contracts-review for contract governance; health-audit only when org security posture is part of a live health audit. |
| org validator, implicit org surface | `all` | `$ceratops-repo-lifecycle` repo-contracts-review for contract governance; health-audit only for explicit broad org health. |
| `repo` | `settings` | `$ceratops-repo-lifecycle` repo-contracts-review for contract governance; health-audit when live repo state is part of the task. |
| `repo` + `code` via `--select repo:dependency --select code:dependency` | `dependency` | `$ceratops-repo-lifecycle` dependency-maintenance action when both live GitHub dependency/security posture and repo-content dependency posture are in scope; health-audit action for dependency posture audits. |
| `code` | `content` | `$ceratops-repo-lifecycle` repo-contracts-review for contract governance; health-audit or create-or-publish when repo contents are part of the task. |
| `artifact` | `artifact` | `$ceratops-repo-lifecycle` repo-contracts-review for contract governance; health-audit or create-or-publish when a published artifact is part of the task. |
| `all` | `create` | `$ceratops-repo-lifecycle` create-or-publish action. |
| `all` | `health` | `$ceratops-repo-lifecycle` health-audit action; repo-contracts-review only for broad contract governance. |
| PR validator, implicit PR surface | none | `$ceratops-repo-lifecycle` ship, merge-pr, or dependency-maintenance action before merge or auto-merge decisions. |

A successful mutation command is enough evidence for that exact mutation. Re-run
a validator only for drift/audit work, uncertain state, broader closure claims,
or checks not already proven by the successful command.

`skills/ceratops-repo-lifecycle/references/contracts/code-comment-nondeterministic-contract.json`
is a non-deterministic local review rubric for comment sufficiency. It avoids
repeated live research during code-consistency audits and is not part of routine
ongoing-work validation.
`skills/ceratops-skill-lifecycle/references/contracts/skill-nondeterministic-contract.json`
is the local review rubric for high-quality skill design. It uses installed
OpenAI skills from `$CODEX_HOME/plugins/cache/` as pattern examples only and
keeps durable Ceratops obligations in the deterministic skill contract, shared
sections, validator, or skill-local source.

## Reusable Repository Tooling

Compatibility templates create `scripts/pyproject.toml`, `scripts/uv.lock`
 and an ignored `scripts/.venv` with a Python matching `requires-python`. This
separate
uv project owns tooling dependencies. Python dependencies use `pyproject.toml`
and `uv.lock`, not requirements files. Package metadata and tool configuration
belong below the repository root: tooling under `scripts`, applications in their
own directories. Compatibility reports misplaced files before writing and never
moves or deletes them automatically. Nested application projects retain their
owners, dependencies and locks. Dependabot gets a `uv` entry for `/scripts`
without removing other entries.

The compatibility contract's `configuration_layout` owns the filename patterns
and excluded dependency/output directories. The runtime planner and structural
checker share the same read-only layout check. Existing environment checks own
their locks; an application workspace can share one `uv.lock` across its member
packages. Git supplies tracked and unignored inputs; isolated non-Git targets
use a pruned filesystem walk. Custom filenames, application dependency ownership
and command behavior still require the compatibility review; structural success
is not proof of their policy fit.

The same project template supplies Ruff lint rules and mypy checking defaults.
Generated checks select the scripts project's settings explicitly. Existing
settings in that project remain authoritative; compatibility adds only absent
tool tables. Root-level settings are reported, not silently shadowed.

Initial application resolves the lock and syncs the environment. Later runs
use the lock; missing dependencies are installed by uv before Python starts,
while stale locks fail instead of changing dependency decisions during checks.

SDLC execution and schemas stay in the repository-lifecycle skill. The
compatibility template creates a workflow that runs the repository's own
check and test commands in their declared environments. Existing workflows
keep their job definitions. Compatibility checks that required commands are
present and that command failures fail the job.

Skill callers invoke their bundled engine directly:

```powershell
uv run --no-project --python <python_runtime> python "$env:CODEX_HOME/skills/ceratops-repo-lifecycle/scripts/repository_operation.py" --repo-root <repo> --operation repository.actions.pre-build-checks
```

Repeat `--operation LOCATION` to name a whole phase or one group, such as
`repository.actions.pre-build-checks.check-groups.source`. Only requested
groups run; group names do not imply scan or test behavior. A build or delivery
request still brings in its required checks and prerequisite builds. Promote
and Ship pass their required group locations explicitly. CI's `operations`
input takes those same locations, one per line. `--return-handoffs` exposes
unresolved routes to a skill caller.
When resolving a published CI action, compatibility setup checks that it declares
the required inputs before writing a new workflow.
New repository validators never select test runners. Conventional Python tests
or pytest configuration generate `scripts/run-tests.py` from its template when
absent, using `generate_test_script.py`. Setup records
`[tool.ceratops.test-runner] managed = true` in `scripts/pyproject.toml`, refreshes
only such explicitly managed scripts, and probes their result protocol after
environment setup. Remove that declaration or set `managed = false` before
customizing. Unmarked existing scripts remain untouched. The generated script
uses the scripts project, owns its disposable pytest directories, and streams
pytest's failure details directly.
From the repository root, invoke Python entrypoints with
`uv run --project scripts --locked python <path-to-script.py>`. From elsewhere,
give `--project` the repository's absolute `scripts` path. uv prepares
`scripts/.venv`; Python subprocesses use `sys.executable` to stay in that
environment. Repository check scripts contain no package-installation logic. Existing
test implementations and non-Python test commands remain repository-owned.

For a repository that needs only newer test support, the installed compatibility
command accepts `apply --target-repo-root REPO --test-support-only`, with
`--allow-primary-checkout` for an authorized direct edit. It refreshes owned
runners and reuse modules while preserving custom runners, skill manifests,
dependencies and environments. For managed runners, it adds their required
temporary-directory argument to existing SDLC and CI calls in the same transaction.
Other SDLC and CI commands remain intact. On first opt-in, their generated
writer is `scripts/write_check_results.py`, recorded as
`tool.ceratops.test-support.result-module` in the existing scripts project;
repository-specific `scripts/result_records.py` APIs remain intact. Custom callers
must use the generated writer for shared check records. This command reports a
test-support refresh, not full repository compatibility. Caught failures restore
the previous files, and repeating the command converges on the same contents.

For dependency maintenance alone, use the same command with
`--dependency-policy-only` instead. It updates the existing Dependabot entries
and adds coverage for discovered package directories. Where Renovate is needed,
it references the owner's shared preset. It adds configuration checks to the
existing CI workflow while preserving application commands, package locations,
SDLC and test runners. A failed write restores the previous files; a repeated
call leaves current contents unchanged. Native Renovate reads tracked or staged
configuration files. Private presets use the existing GitHub login only in the
Renovate process environment; credentials are not saved in its reports or cache.

The lifecycle runner invokes the declared repository validation and test
scripts before deployment and continues only when they succeed. It does not
store another results cache or interpret repository reports. A script's zero
exit code means its complete requested scope passed, either through execution
or through applicable saved results verified by that script.

The validator owns validation checks and reporting. The test runner owns test
execution and result recording. The 1e.3 standard runner accepts:

```text
uv run --project scripts --locked python scripts/run-tests.py --temporary-root .build/test-tmp [TEST_TARGET ...] --result-file RESULT --result-id RESULT_ID --candidate-id CANDIDATE_ID --check-id CHECK_ID --check-version CHECK_VERSION
```

The caller chooses the final `RESULT` path and binds the four nonempty identities
to exact work and the check definition it selected. All five options are supplied
together. Without them, the runner executes tests without retained acceptance.
It writes canonical UTF-8 JSON directly to the final file, flushes/fsyncs and
reads it back. The fields are `schema`, `result_id`, `candidate_id`, `check_id`,
`check_version`, `invocation`, `status` and `exit_code`.

An exact canonical passed result returns success without executing tests or
rewriting the file. A different identity, invocation or valid record blocks.
Failed/interrupted results remain unchanged; another execution needs a new result
ID and path. A `running` record left by a terminated process is also not acceptance.
Only the invocation that wrote that record can complete it. The caller may add
`--repair-unaccepted-result` to recreate malformed bytes it owns and knows were
never accepted; corruption of previously accepted evidence must not authorize a
rerun. There are no sibling result files or publication moves.

Before treating a custom runner's records as reusable, invoke the lifecycle
bundle's observable contract probe from its `scripts/` directory and managed
Python environment:

```text
python -m ceratops_repo_compatibility_engine check-test-results --repo-root WORKTREE --runner-command RUNNER_ARGV_JSON --result-directory PROBE_DIRECTORY
```

`RUNNER_ARGV_JSON` is the caller's JSON argument array for the runner in its
declared environment. `PROBE_DIRECTORY` is an existing caller-owned directory.
The probe uses an isolated child and removes it afterward, preserving other
files. It checks the `--describe-test-results` declaration and executes a tiny
`--probe-command` through the real result writer to test direct output, reuse,
malformed recovery, conflicts, failed/interrupted identity preservation and
absence of leftover siblings. It does not run repository tests or prove that a
custom implementation never briefly created an internal file. Structural-only
compatibility success is not proof that results are reusable.

Compatibility probes scratch recovery before writing a new or changed managed
Python runner to the target. A synthetic worker keeps its scratch after the
launcher is killed. A fresh invocation reclaims that scratch after the worker
exits and preserves the caller's other files.

The kit's test runner owns scratch under `.aa` in the selected pytest temp
parent. The standard generated runner owns `.repo-tests` in the system temp
parent. Outside Windows these namespaces include the user ID. Each namespace
keeps one registry lock and one lease for each run with remaining scratch.
The runner reclaims its idle leases at startup and retires its own scratch on
exit. A still-running child holds its lease independently. Removal failures
report the affected path and cause, and a later invocation can finish cleanup.

Result paths stay outside disposable operation checkpoints. 1e.3 defines this
runner protocol; implemented plan 6A connects production selection, ownership
and bounded retention under
`<git-common-dir>/ceratops/results/repository-checks/`. Disposable
pytest caches and basetemp directories remain scratch, not acceptance. Cheap
diagnostics/collection snapshots may be regenerated at their own final paths.

Pytest now saves every completed pass, failure or skip in the worktree's one
`<git-common-dir>/ceratops/results/repository-checks/<worktree-id>/check_results.json`.
The ID is SHA-256 of its resolved path with OS case handling. Each test/target has
one latest outcome; partial runs preserve other tests. Reused passes keep their
original result IDs and alpha/beta/rc/final level. `release/local` requests beta
or higher. Previous builds still come from this worktree's `.ceratops/build`
records and
their tagged summaries, and a newer applicable failure blocks an older pass.
The fixed `.check_results.in_process.json` sibling protects the last saved file
during a write; startup removes an unfinished sibling. No timestamped files or
worktree lock are used. Completed builds keep this working file, while Git keeps
their historical summaries independently. Complete collection may remove deleted
tests, not unselected tests; worktree retirement owns eventual file deletion.
Repository checks and skill-update checks use this same file. Skill-update request
reports remain request diagnostics; closing a request keeps its saved check
outcomes. References to current results name the original entry ID and hash,
so another check can update the file without changing that entry's identity.
Completed build receipts reference `.ceratops/build/<unit>/<version>[/<target>]/check_summary.json`
by Git path and hash in the tagged commit. Failed/test-only calls create no
completed build receipt or tag. Deleting local results does not change a tag.

Run `uv run --project scripts --locked python scripts/testing/run-tests.py
--consolidate-results [WORKTREE]`
once to combine the named worktree's former `pytest-pass-*.json`,
`pytest-attempt-*.json`, imported baselines and whole-check files. It saves the
latest actual outcomes before deleting superseded files, can finish interrupted
deletion, and reports unknown ownership or missing facts without guessing.
Omit `WORKTREE` for this checkout. Normal test calls do not scan those files or
other worktrees. Retained packages and old report references do not retain local
execution history. For an older promotion scope, explicitly run the repo-lifecycle
entrypoint `manage-pending-work.py --repo-root <worktree> discard-check-references
--target-branch <branch>`;
it removes only the old result-reference list, keeping source cleanup records.
After matching requested checks succeed, their failure report is removed only
after outcomes are saved. A fresh call can finish interrupted report deletion
using that success. Reports for different requested checks remain untouched.

Generated Python runners receive `scripts/testing/select_test_groups.py` and
`scripts/testing/reuse_test_results.py` from the corresponding repo-lifecycle
templates. Ceratops uses those same support files. A repository's existing
`tests/test-impact.json` supplies test dependencies; without that map the generated
runner executes tests but cannot reuse individual passes.
Tool versions come from both suite declarations and individual `reuse_inputs`;
each saved test result includes only the tools declared for that test.
A custom runner stays custom; `[tool.ceratops.test-support] managed = true`
opts its support files into
generation, including `scripts/result_records.py` from the standard runner's
result interface and `scripts/testing/read_check_environment.py`. Its command
implementation stays unchanged. Compatibility checks require the declared
support to be present. Dependency setup expands an existing release-branch
Dependabot entry instead of adding another updater for the same directory;
default-branch security-only entries remain separate.

Generated support preserves exact-test `reuse_inputs` declarations, failure
cleanup within the requested scope, and failed unittest subtests. A later passing
subtest cannot turn its failed parent into a reusable pass. `CODEX_TOOL_CALL_ID`
identifies a caller and does not affect test reuse.

SDLC actions run in this order: `pre-build-checks`, `build`, then
`post-build-checks`, even when YAML keys appear in another order. This replaces
the former per-group `phase` layout. Each before/after `check-groups` entry owns
its command or handoff, runtime requirements and result declaration. Source scans
and tests remain separate groups; requesting one group runs only that group.
Groups inside `build` name checks performed and reported by the builder, without
starting another command. A failed source check prevents dependent builds.

A deliverable's post-build groups automatically receive its own exact files.
Their optional `uses-artifacts` lists only additional deliverables; explicit
self-references are errors. Repository-wide post-build groups must list every
required deliverable. Pre-build groups can receive files from other
deliverables. Their required builds finish first. A missing or changed file
blocks the dependent check.
Installed copies never stand in for the requested build's files.

Commands that accept the runner interface declare `--check-group {check_group}`
and `--artifacts {artifacts}` in `steps.run`. The executor replaces those arguments
with the group name and that command's artifact map. The command also receives
the map in `CERATOPS_TEST_ARTIFACTS`. Builders read the separate maps for their
internal checks from `CERATOPS_BUILD_CHECK_ARTIFACTS`. Native commands receive
only arguments their declarations request.
File paths and byte hashes remain part of the saved reuse inputs.
`prepare_sdlc_configuration()` prepares configuration during compatibility setup;
its caller writes the YAML. Before a check runs, `collect_check_inputs()` records
its command, relevant files, runtime, target and artifacts; `decide_check_reuse()`
compares those facts with saved results. Moving an unchanged command to a new
phase/group address preserves an applicable result's original identity. Saved
build summaries are searched by command before checking their input records;
an unrelated command's result cannot block the requested check. Whole
command reuse and the test runner's individual-test reuse remain in place.

SDLC build actions can require a v1, v2 or v3 result. Build receipts
supply every produced file: v1 paths are repository-relative,
v2 paths belong to their recorded shared build bundle, and v3 paths belong to
their allocated version/target directory. Missing or changed files block only
dependent work; dependent builds receive their selected files in the same
environment mapping as tests.

Test errors are saved in `.build/test-diagnostics/pytest-failure.json` or the
caller-selected diagnostic path. Repeated errors replace that request's current
details; shared output is stored once per diagnostic, rather than copied into
every failed test entry. Newer passes remove the corresponding failures from
the managed report. After a successful run with complete collection, the runner
also removes deleted or renamed test cases from this worktree's current results
and report. This includes old parameter cases inside a file that still exists.
Filtered, failed, interrupted or skipped collection cannot establish that a
case disappeared. Cleanup covers only the requested files and target; another
file's unresolved failures remain. Once none remain, the report is deleted.
At startup, saved passes finish missed report cleanup without rerunning tests.
Report replacement uses one `.in_process.json` sibling, removed after writing
or at the next startup, even if the first report was never published.
Caller-retained reports outside managed storage stay untouched; the writer
still removes its own partial-write file beside them.
Lifecycle commands separately retire their own operation reports after consuming
successful command results. Cleanup preserves the other entries in
`check_results.json` and never changes completed builds' Git summaries.

`github_pr_workflow.command` also writes operation outcomes inside
`TASK_TEMP/_operation-reports/<action>/`. Successful outcomes replace
`result.json`; unfinished outcomes replace `result-<operation-set-digest>.json`.
The digest comes from the original unresolved operation names, so repeated
attempts for the same work replace one file. Successful SDLC operations remove
matching failed reports from this directory. Partial success updates
`unresolved_operations` and retains the original error; a whole-operation
success also retires failed steps removed from the current contract.
Successful snapshots stay until replaced or the task temp folder is removed.
Accepted results and files elsewhere in the task folder are never scanned.
Cleanup errors remain observational and do not replay work.
Each report reserves `.<report-name>.operation-report.tmp` for atomic writes;
stopped-writer startup and completion discard unpublished staging bytes.
Cleanup errors retain their affected paths across independent suboperations.
Explicit `--result-file` exports retain their original payload and remain outside
automatic deletion regardless of the temp-folder setting. The operation CLI's
`--evidence-file` is likewise an explicit export, replaced on failure and removed
by that CLI on success. Neither export carries an ownership marker.
For a single-step installation handed back to the caller, `report_completion`
provides the normal helper call and answer schema. Compact promotion/shipping
responses keep these calls in `report_completions`, including nested deployment
and publication results. Its
`--retire-handoff-reports PATH` mode consumes the actual installer's completion
JSON from the same task temp tree. It checks the current registered operation,
source commit, producer and selected target, retires obsolete unsuccessful
reports and removes the consumed temporary input without installing again.
The operation, source commit and receipt's checkout path come from the original
`--repo-root`, including a linked worktree. The primary checkout identifies shared
report storage only; its code and SDLC declaration do not replace the source's.
An interrupted return call can be repeated through the same public entry point.

The compatibility review `ND.COMPATIBILITY.TEST_RESULT_REUSE` checks observed
reuse and interruption behavior. It accepts different storage formats and asks
what completed work a repository loses if it can reuse only a whole run.

The common Build flow commits only its declared source changes before checks.
Its completion call writes one result-only commit for all required member and
bundle receipts, then creates their immutable tags. A fresh call finishes missing
receipt/tag/cleanup effects from current files and Git state without rebuilding
accepted targets. A failed pre-build check blocks its builder; a failed internal
or post-build check prevents that package's acceptance. Individual passing test
results survive for the next attempt.

Promotion merges submitted commits and current release in the task worktree,
then runs required checks/builds there. Only success permits the expected-old-ref
update of `release/local`. Another writer's newer release is incorporated before
another attempt. Installation receives the accepted files afterward and cannot
undo promotion. Original task commits remain intact.

Repository scripts own their output paths and Git ignore rules. Saved results
are local working data and do not authorize deployment. Deployment retains its
immediate destination checks and producer-specific completion result.

This source repository uses `scripts/pyproject.toml` and `scripts/uv.lock` for
its maintenance scripts, Python tests, and Ruff and mypy settings. CI calls
the commands declared for repository pre-build checks in `.ceratops/sdlc/sdlc.yml`.
The test launcher owns PR test selection.

Repository-wide Markdown and YAML lint settings live in
`scripts/.markdownlint.json` and `scripts/.yamllint.yml`. The npm Markdown
command and repository validator select these files explicitly while checking
the whole repository; CI uses the same commands. Node tooling is declared in
`scripts/package.json` and `scripts/package-lock.json`; invoke it with
`npm --prefix scripts run lint:markdown`. Compatibility
generation puts its default npm manifests and Markdown configuration under
`scripts`, preserves existing settings, and selects nested YAML configurations
explicitly.

## Shared Skill Python Environment

The sole dependency declarations for managed skill helpers are
`scripts/pyproject.toml` and `scripts/uv.lock` in the source repository.
Shared helper libraries belong in `project.dependencies`; repository-only tools
belong in `dependency-groups.dev`. Add a helper library once to the former and
run `uv lock --project scripts`: both repository commands and the next managed
installation use that declaration. Dependabot maintains this common project.
The independently packaged products in `tools/` and
`mcp-servers/ceratops_mcp_server_manager/` are uv workspace members. Their native
metadata still owns each product's name, version, requirements and entry points;
the common lock resolves them without separate development environments.
Compatibility setup requires repositories with Python helper skills to supply
their own project and lock at these paths. It reports missing files before
changing the repository and does not copy Ceratops dependencies. Deployment
uses uv to prepare an environment under `$CODEX_HOME/runtimes/ceratops/versions/`.
`python_runtime_skills` in the section manifest selects its users. Only their
installed `.runtime-manifest.json` files record the exact interpreter path.
Runtime export, installation and existing-environment checks use uv's
`--no-editable` mode. Local path packages are installed as wheels even when the
source project requests editable development installs. Installed imports remain
available after the source checkout or disposable installation view is removed.
An older editable environment is replaced at a fresh path rather than rewritten.
After successful manifest activation, deployment retains the selected runtime
and two predecessors. It also preserves any version still referenced by an
installed manifest or running interpreter; a later successful deployment
retries deferred cleanup. Failed or damaged version directories do not consume
predecessor slots. No launcher or per-skill environment is installed.

Run an installed Python helper with that interpreter, preserving its arguments:

```text
uv run --no-project --python <python_runtime> python <skill-root>/scripts/<helper>.py
```

The command preserves the caller's working directory and the helper's output
and exit status. Repository uv commands select their own projects because the
deployment-only `UV_PROJECT_ENVIRONMENT` override is not forwarded.
Deployment checks an existing version without modifying it; if it is damaged
or its resolved runtime dependencies change, deployment builds a new version and
pins newly
installed skills to it. A development-tool or unrelated workspace dependency
change does not change the installed skill runtime's identity. Running helpers
retain their original environment.
Old versions remain until an idle cleanup. External MCP servers retain their own
installer-managed environments.

## Install For Codex

Codex discovers personal skills from:

```text
$CODEX_HOME/skills/<skill-name>/SKILL.md
```

Install uv. It selects a Python matching `scripts/pyproject.toml`, obtaining
the interpreter when needed, and prepares `scripts/.venv` from `scripts/uv.lock`.
Run the repository installer with that locked project:

```powershell
uv run --project scripts --locked python scripts/deploy-skills.py
```

The common project includes timezone data for installed date-based helpers on
Windows. The standalone installer uses the scripts environment and
never calls installed lifecycle code. It
renders the selected batch in a hidden staging directory and copies its files
over existing installations without source or staged-content validation.
Destination-only files and unselected or retired skills remain untouched.
Input parsing and path-safety checks remain necessary for copying. Copy errors
can leave partial updates; staging and locks created by this run are cleaned.
For validated deployment with managed retirement and rollback, use
`$ceratops-skill-lifecycle` `deploy`.

The managed installer reads selected targets against the desired rendered files
before creating staging folders. Identical skills produce no filesystem effects;
runtime caches do not require replacement. A manifest-only change, such as the
source checkout or pinned interpreter, atomically replaces
`.runtime-manifest.json` while retaining the skill directory. This avoids Windows
denying a redundant directory rename when Codex
holds a child directory open. Missing, extra, or changed deployable content still
uses complete-tree staging and rollback. Metadata-only staging folders use the
same ownership and crash recovery as payload stages; their pending manifest file
is removed with the stage after success or on the next matching fresh call.

Both installers build Python packages and render skills directly from the
selected checkout. Builds and installation from the primary or release checkout
stay inside the managed installer's existing release-source lock. Completed
files use temporary deployment staging. Runtime manifests record the repository
identity, primary checkout path, relative skill path and the full Git commit
when the installed source has no local changes. Uncommitted and non-Git source
can still be installed, but has no exact commit for later source comparison.

`read_skill_sources.py` reads the recorded commit from the repository named by
the comparison request. It reads Git blobs directly without changing the branch
or index. Its temporary comparison files live beside the caller's report at
`.<packet-name>.source` and are removed by `--cleanup-output <packet>`.
An unavailable commit or an installation with no recorded clean commit blocks
exact comparison; the current checkout never substitutes for the installed
source. Installers create no source archives or additional source-history store.

For another Ceratops-compatible repo, run its versioned repository installer:

```powershell
uv run --project <target-repo>/scripts --locked python <target-repo>/scripts/deploy-skills.py --repo-root <target-repo>
```

An external repository's standalone installer is independent: it uses the
repository's locked scripts environment, reads declared skills, resolves shared
sections and payloads, and overlays the requested output under the install root.
It retains destination-only files and other skills. It does not locate or run
Ceratops, validate skill or repository content, negotiate compatibility, or fall
back after an error.

For report-only global routing, the runtime installer can write direct managed
manifest entries and malformed-entry blockers without comparing runtime files
to source:

```powershell
uv run --project scripts --locked python skills/ceratops-skill-lifecycle/scripts/runtime/install-managed-skills.py --inventory-output <file>
```

Installed Ceratops skills should be generated from the skills repo checkout: the
local skills repo checkout used as the input path for the runtime installer.
The active branch only selects which repo snapshot is installed: synced `main`
for normal use, or `release/local` for an active unpublished preview.
After changing the installed source snapshot, use the installed lifecycle
skill's `deploy` action for managed updates or the independent installer for
an explicit overlay without validation or retirement.
When shipping a staged batch, reuse the selected promotion branch locally and
remotely as `release/local`; an existing `refs/heads/release` blocks the
workflow instead of selecting another branch. Use `$ceratops-repo-lifecycle`
`promote` to assemble selected reviewed branches without installation, or
`promote-and-deploy` to run an explicit ordered deploy-operation selection and
any returned handoffs. Use
`ship` for
the complete
scoped pre-push check, exact-commit PR publication, readiness and review gates,
final merge, main synchronization, optional repository deployment,
returned-handoff handling, late recheck, and selected-source cleanup workflow.

Restart Codex after adding new skill folders if the app does not pick them up
automatically.

## Install For Claude Code

Claude Code uses the same core `SKILL.md` folder format. Copy or link a skill
folder into:

```text
$HOME/.claude/skills/<skill-name>/SKILL.md
```

Invoke skills directly with `/skill-name` in Claude Code. In Codex, invoke them
with `$skill-name`.

## Bounded Source Search

The local STDIO MCP tool `source_search` provides read-only source searches
through the existing `hooks/bounded-source-search.py` implementation.

| Mode | Use |
| --- | --- |
| `overview` | Exact match counts and bounded snippets from ranked files. |
| `files` | A complete, deterministically paginated inventory of matching paths. |
| `inspect` | Bounded context from explicitly selected relative files. |

Each complete MCP tool result, including SDK fields and JSON escaping, fits
within **8,000 UTF-8 bytes**. Results report totals, omitted files and matches,
remaining files, clipped lines, and `next_cursor`. For exhaustive rename
discovery, use `files` and repeat the same arguments with that cursor until it
is null; a bounded overview alone is not an exhaustive inventory. Inspect
selected candidates before changing references.

```json
{"query":"old_name","mode":"files","page_size":100}
{"query":"old_name","mode":"files","page_size":100,"cursor":"RETURNED_NEXT_CURSOR"}
{"query":"old_name","mode":"inspect","paths":["src/example.py"],"context":3}
```

The server validates roots and literal file paths inside its fixed startup
boundary. It uses ripgrep's ordinary ignore and hidden-file rules, excludes
binary content, and disables personal ripgrep configuration. Pagination freezes
the matching inventory in memory; expired or mismatched cursors and changed
context files fail explicitly. Restart discovery to observe source changes.

`ceratops-mcp-server-lifecycle` owns packaging and installation from `tools/`,
including the pinned MCP SDK, search helper, and isolated ripgrep executable.
The installed release runs without its source checkout. Register its stable
launcher with Codex before deploying the guard; installation, client
registration, and hook deployment are separate steps. The repository's hook
install action is `deliverables.hooks.codex-hooks.actions.install` in
`.ceratops/sdlc/sdlc.yml`. See [hook interfaces and installation](hooks/README.md#bounded-source-search)
for the exact commands and retention boundaries.

The `PreToolUse` guard denies recognizable broad, content-producing `rg`
commands before execution and directs the model to `source_search`. Concrete
file searches and file-list discovery remain allowed. The guard neither calls
MCP nor rewrites searches; direct search and `PostToolUse` output bounding
remain available. Changed hooks may require Codex's hook trust review, and
registration alone does not establish that an existing session has connected.

## Rename Files And References

From the installed `ceratops-repo-lifecycle` skill directory, preview a rename:

```powershell
uv run --no-project --python <python_runtime> python scripts/rename-repository-path.py --repo-root PATH --rename scripts/old.py scripts/new.py
```

Add `--apply` to change files. Repeat `--rename OLD NEW` for independent pairs.
 Use `--from-git` for staged renames, or add `--base BASE --head HEAD` for
committed
renames. Git's similarity detection can miss a heavily rewritten file; supply
the explicit pair in that case. The helper creates no permanent rename catalog
and leaves staging and committing to the caller.

The plan lists exact reference edits and unresolved filenames. It updates
repository-relative path tokens, including backslash forms, and local Markdown
links, preserving quotation marks and line endings. Moving a Markdown document
also adjusts its links to tracked local files. Ambiguous bare names, computed
paths and non-UTF-8 references block application. Resolve them with an explicit
`--reference OLD NEW` replacement, or preserve an entire historical reference
file with `--exclude FILE`. This does not perform language-symbol refactoring.
Only tracked regular files and already-moved destinations are included; links,
case-only renames, overlapping pairs and existing destinations are rejected.
Case-only renames need an explicitly staged intermediate filename.
An existing worktree's edited content is preserved outside the planned changes.

Use `--report PATH` for a new report outside the repository; the caller owns its
 retention and cleanup. Without a report, preview prints the plan and a
successful
 apply prints `OK`. Caught file errors restore original bytes and paths and
remove
only newly created empty directories. After process termination, inspect Git's
working-tree diff before retrying; no crash-recovery journal is maintained.

## Validate

Install the declared Python and Node development dependencies and run the
source check commands and test runner used by CI.

```powershell
npm --prefix scripts ci
npm --prefix scripts run lint:markdown
uv run --project scripts --locked python scripts/run-actionlint.py
uv run --project scripts --locked python -m yamllint --config-file scripts/.yamllint.yml . skills/ceratops-repo-lifecycle/references/templates/sdlc.yml.tmpl
uv run --project scripts --locked python -m ruff check --config scripts/pyproject.toml scripts mcp-servers skills/ceratops-repo-lifecycle/references/templates/deploy-skills.py.tmpl
uv run --project scripts --locked python -m mypy --config-file scripts/pyproject.toml --platform linux
uv run --project scripts --locked python -m mypy --config-file scripts/pyproject.toml --platform win32
uv run --project scripts --locked python scripts/testing/run-tests.py --all
```

CI runs `uv sync --project scripts --locked`; local commands use
`uv run --project scripts --locked python <script.py>`.
uv selects and maintains `scripts/.venv`. In both cases uv selects Python from
`scripts/pyproject.toml` and synchronizes its locked dependencies before
execution. The validator checks the selected interpreter against the project's
requirement before repository checks; mypy uses that interpreter. Ruff and mypy
explicitly select `scripts/pyproject.toml` while running from the repository root.

Without the flag, evidence defaults to
`.build/deploy-validation/repository-validation.log`.
Failure evidence remains available for diagnosis until the next successful run,
which removes the selected evidence file and prunes the dedicated default
directory when it is empty.
The source checks run Markdown and YAML lint, Ruff, and mypy for Linux and Win32.
it never runs tests.
SDLC separately runs `scripts/testing/run-tests.py --auto`: exact PR base/head
impact selection in GitHub, build-summary reuse locally, and all-group scope on
push. Every deliverable
declares its tests, using a no-op when the repository test phase covers them.
Promotion supplies `--test-trigger promotion` and the assembled commit to the
SDLC runner. SDLC binds the current release branch and passes
`CERATOPS_SDLC_TEST_CONTEXT` only to test commands. The test runner verifies
that branch and commit before collection, accounts for every required group,
and executes only checks without applicable passing results.
PR results record source and destination branches from the GitHub event;
the CI checkout may be a detached merge commit. Promotion context is removed
from pytest's environment so nested runner calls cannot inherit it.
Promotion checks the assembled release commit before requested deployment;
shipping repeats the applicable checks before remote mutation.
Run an individual case with
`uv run --project scripts --locked python scripts/testing/run-tests.py tests/path.py::test_name`.
Local uncommitted selection is explicit
through `uv run --project scripts --locked python scripts/testing/run-tests.py --worktree`.
The runner's internal `scripts/testing/runner_requests.py` module owns argument
validation and the explicitly requested GitHub context selection.
Add `--select-only` to either diff or worktree mode to validate the same mapping
without collecting or running pytest; success reports `selection-valid` and
pytest `not-run`, including when no tests are selected. Failures retain the
normal diagnostics.
Shipping runs optional `repository.test-selection` entries from `.ceratops/sdlc/sdlc.yml`
before pushing, independently of `repository.validate`. Each entry declares
`parameters: [base, head]` and executable steps using whole-argument `{base}`
and `{head}` placeholders. The helper supplies the freshly fetched remote base
and exact staged head commits. Entries without both arguments, failed checks,
fetch failures and changed source state block the push. Other lifecycle actions
keep their existing validation discovery. A base branch that advances after
this check is still evaluated by GitHub CI.
Manifest validation
is available through
`uv run --project scripts --locked python scripts/testing/run-tests.py --validate-manifest`.
The validator does not invoke skill-local validators. Generic compatibility and
health validate lifecycle definitions through the repository-lifecycle
`ceratops_repo_compatibility_engine.sdlc_contract_validation` module. Runtime
rendering is owned only by standalone installation and managed deployment under
the selected install root.

Each pytest subprocess gets temporary-directory defaults in its own disposable
directory beneath `PYTEST_DEBUG_TEMPROOT` when set, otherwise the system
temporary directory. The runner removes it when the subprocess exits and
keeps failure diagnostics at the selected output path. On Windows it enables
Git long-path handling for the child process and repositories initialized
from a private copy of Git's selected template, preserving the template's
other files and configuration.

Failed pytest runs write complete stdout and stderr to
`.build/test-diagnostics/pytest-failure.json` by default. Use
`--diagnostic-output PATH` to select another file; the terminal JSON contains a
bounded failing-test summary plus the file path, byte count, and SHA-256 hash.
Compact summaries prioritize pytest's reported assertion differences and
exceptions; passing setup assertions cannot displace them. Each selected line
gets a share of the byte budget so a long value cannot hide later differences.
Nested exception groups retain their leaf error messages. Failed unittest
subtests count separately and preserve their context in each test identity.
A successful pytest run removes stale evidence at the selected path.

For a structural test migration, capture the pre-migration collection and
reconcile it after moving tests:

```powershell
$collection = Join-Path $env:TEMP "pytest-collection.json"
uv run --project scripts --locked python scripts/testing/run-tests.py --write-collection $collection
uv run --project scripts --locked python scripts/testing/run-tests.py --reconcile-collection $collection
```

Reconciliation preserves complete pytest identities, including parameter IDs,
automatically matches unique path moves, reports additive tests, and exits `4`
for missing or ambiguous legacy nodes. Supply a versioned explicit map with
`--node-map PATH` only when multiple current nodes share one legacy identity.
The map format is:

```json
{
  "schema": "ceratops-ai-agents-kit-pytest-node-map.v1",
  "mappings": {
    "tests/old/test_flow.py::test_case[id]": "tests/new/test_flow.py::test_case[id]"
  }
}
```

Use `ceratops-skill-lifecycle/source-validate` for deterministic source
validation. Its bundle owns the helper invocation and requires an explicit
source repository. During source maintenance, the equivalent full-mode command
from the source checkout is:

```powershell
uv run --project scripts --locked python skills/ceratops-skill-lifecycle/scripts/skills-consistency-source-validator.py --mode full
```

To explicitly validate selected skill sources and their rendering inputs,
run the source validator separately from installation:

```powershell
uv run --project scripts --locked python skills/ceratops-skill-lifecycle/scripts/skills-consistency-source-validator.py --mode skill --skill <skill-name>
```

Run section validation only when shared section source files or
`skills/skill-sections.json` assignments changed:

```powershell
uv run --project scripts --locked python skills/ceratops-skill-lifecycle/scripts/skills-consistency-source-validator.py --mode sections
```

The section mode validates that source skills are delta-only;
`skills/ceratops-skill-lifecycle/scripts/runtime/managed_runtime_builder.py`
performs runtime shared-section expansion during install.
`skills/skill-sections.json` records the source validation commands selected
by each maintenance workflow.
The runtime builder composes each runtime skill's shared block from
`skills/skill-sections.json` and `skills/sections/`, and each generated
runtime `SKILL.md` block includes section-source comments so the origin of every
shared section stays visible in the installed skill copy.

The optional `actions` object maps skill names to direct action-reference paths
and ordered section-ID lists, independently of existing `skills` assignments:

```json
{
  "actions": {
    "ceratops-repo-lifecycle": {
      "references/repo-contracts-review.md": ["contract-review"]
    }
  }
}
```

Each target must exist, have an H1 of `# <Action Name> Action`, and appear once
in its parent's `### Action References` index. Installation inserts one shared
block immediately after that H1; unassigned actions remain unchanged. Unknown
skills or sections, unsafe or unrouted paths, malformed or empty assignments,
repeated sections (including source aliases), inherited skill-level sections,
and generated markers in source actions are rejected. An absent or empty
`actions` object preserves existing skill-only manifests. The reusable template
starts with an empty action map.

`skills/sections/contract-review.md` is assigned only to
`ceratops-repo-lifecycle: repo-contracts-review` and
`ceratops-skill-lifecycle: skills-contract-review`. Routing and instruction
inspection identifies these as the contract-standards review actions.
`skills-consistency-review` and design-document `review` check compliance;
credit-savings helper-contract analysis reviews execution costs. Those actions
do not receive the section. Core rules remain in `core.md`; domain-specific
requirements, including repository validator discovery, remain in their action
references. Scripts, checkers, contracts, and evidence registries retain their
owning skill paths and remain available to other actions.

The managed renderer and standalone installer produce identical action content;
the installer and its template remain independent of installed lifecycle code.
The compatibility checker uses its own bundled parser and preserves
action assignments during compatibility application. Source validation checks action
assignments in skill, sections, and full modes. Changes to an action assignment
or its section source select its skill in both the old and new manifest; they
do not select unrelated skills.

 Runtime payload strings preserve their repository-relative installed paths; an
exact
`{"source": "...", "target": "..."}` entry maps one shared source file to
an installed-skill-relative target. Single-skill executable sources belong to
that skill, while multi-skill executable sources belong under
`skills/sections/scripts`. Full validation
always checks manifest identity and profile, source skill structure,
shared-section assignments and rendering, payload portability, Codex metadata
and relative icon existence, the README Skills table, cross-skill references,
and high-confidence secret or private-path patterns. The `ceratops` profile
additionally checks the shared Ceratops icon, lifecycle contracts, retired
Ceratops artifacts, and repository-specific governance; the
`ceratops-compatible` profile skips only those Ceratops-specific additions.
Outside the full repository validator, run helper `--help` smoke checks only
for touched helper scripts or touched helper claims. Full source validation is
for explicit broad verification, not every regular skill update. A successful
targeted or all-managed transaction is the post-install runtime evidence;
`skills-consistency-review` reads the selected runtime manifest as structured
identity evidence. With working GitHub auth, run
`python -m github_contract_engine validate org` and
`python -m github_contract_engine validate repo` from
`skills/ceratops-repo-lifecycle/scripts/` for deterministic GitHub, code,
and artifact contract checks.

## Releases

Releases use `vMAJOR.MINOR.PATCH` tags. See `CHANGELOG.md` for release notes.

## Artifact Publishing

This repository publishes source files only. It does not publish Docker images,
PyPI packages, npm packages, or other runtime artifacts.

## Durable repository check results

The 5B input map groups production/data files, transitive prerequisites, packages,
tools and environment variables independently. If A uses B, changing B affects
B and A; changing only A does not select B. Python test bodies and their imported
helpers/ancestor fixtures are tracked separately. New, removed and renamed inputs
participate; an unknown executable input reports its missing mapping rather than
silently selecting everything. Explicitly shared inputs still affect all groups.
Undeclared package/tool/environment lists conservatively include the complete
corresponding inventory. Pytest selectors and progress options do not erase a
pass; behavior options do.

A full-suite selection does not require every selected test to execute. Explicit
file ownership limits dependency comparisons even for a full-suite trigger.
Repository lifecycle tests have separate groups for artifact storage, check reuse,
compatibility, GitHub contracts, commands, promotion, shipping and other owners;
the test runner, shell hook and source-search tools also have separate groups.
Shared files name their consuming groups explicitly. Changing build-receipt code
does not by itself rerun unrelated GitHub-contract tests. Splitting or renaming
a group does not erase a pass: every input required by the current group must
match the original recorded facts, and a newer applicable failure still blocks
reuse. Original result files and identities are not rewritten. The reporting
helper version stays in each result, but is not compared as a dependency of
every test. Tests that exercise that helper still rerun when its inputs change.
Reused summaries retain the original inputs and use `applicableInputGroup` for
the current dependency scope, so build completion needs no rewritten test pass.

For each test that executes, `pytest.execution_reasons` names the changed
source/dependency and test/fixture paths, or the package, tool, environment
variable or execution setting that prevents reuse. Equal explanations share one
list of test IDs; none are dropped by the 32-item `pytest.decisions` sample.
Missing prior facts, insufficient qualification and newer failures have distinct
reasons. File differences use the newest eligible prior pass when available;
the sample includes its `compared_result_id`. Values of environment variables,
arguments and runtime settings are omitted. These explanations use the same
input comparison as reuse and do not change accepted results or run extra tests.

`ceratops-check-summary.v1` carries `inputGroups`, `checkGroups` and `checks`.
Tables store repeated input facts once. Exported pytest outcomes omit local
result-file paths and file hashes when their complete input facts are embedded;
original local observations keep those references. This avoids repeating local
links in full-suite result records. Outcomes retain original result IDs,
check versions, qualification levels, required/optional scope and phase facts;
reused passes remain distinct from execution. Skips keep their reason, not a
fabricated pass. Repository checks export the same envelope from the canonical
`docs/result_records.py.tmpl` contract. Full reports are unnecessary to interpret
these facts. Summaries travel with existing bounded result records and are also
committed beside completed build receipts. No build tag is created by tests alone.

Local `--auto` and promotion checks read the current worktree's
`.ceratops/build/<unit>/<version>/build_receipt.json` records, with `<target>/`
below the
version where required. For each unit/target they choose the newest completed
eligible version, then read that version's receipt and `check_summary.json`
directly from its `<unit>/<version>` Git tag. They do not walk commit ancestry,
search another worktree or select by deployment. Alpha may reuse alpha/beta/rc/final,
beta may reuse beta/rc/final, rc may reuse rc/final, and final uses final only.
Each result keeps the level it actually earned: the tag cannot upgrade it.

The build receipt now names `tag` and `checkSummary` (Git path, size and SHA-256).
The existing completion code commits both files together, binds the artifact
receipts, and creates the tag last. These compact facts live in Git; packages and
full reports stay in Git-common storage and are unnecessary for reuse. Historical
receipts are not rewritten. An absent or partial summary supplies no coverage for
the missing checks, so those checks run; a broken committed hash/link stops reuse.

One collection discovers all current required tests, including new cases. Before
test bodies run, stderr names each reuse/execution reason and the original result
ID for a reused pass. The final JSON includes the first 32 decisions and an omitted
count. Only affected or uncovered tests execute. Current-worktree results support
corrections between builds; a newer matching failure takes precedence over an
older tagged pass. `.ceratops/build/**` is a declared result-only input
exclusion, allowed
to be absent before the first build. Explicit targets, `--all`, push and PR
base/head selection keep their existing scope.

Before discarding a failed result, retention also considers the selected build at
each qualification level (at most four per unit/target). A later alpha pass cannot
erase a failure that still blocks beta reuse. This reads compact Git summaries,
not packages, full logs, other worktrees or all historical builds.

The current SDLC and promotion callers consume these summaries. Build completion
saves the runner's `check_summaries` beside its receipt. Running tests alone
does not create a build tag.

Normal execution uses one pytest collection, including empty-target checks before
test bodies run. Returned counts distinguish collected, executed and reused cases;
`pytest.timings` reports collection and execution seconds. The startup change also
avoids opening unrelated histories: on the current 37,000-file result directory,
the initial focused run waited over 300 seconds before collection; scoped reads
reached collection within the first progress interval. This is a startup
measurement, not a claim that test bodies themselves became faster.
In a 33-case impact-suite sample, the fresh run collected in 0.43 seconds and
executed in 12.44 seconds. After an unrelated test-file edit, all 33 original
passes were reused: 0.17 seconds collection, 0.002 seconds execution. These are
local observations, not a whole-suite speed guarantee.

SDLC v5 declares executable prerequisites under `tools` and
`requires.tools`. Declare each applicable source check in its own
`pre-build-checks` group. With `check-results.result-owner: operation`,
Ceratops runs that command as written and saves its outcome and JUnit case.
A failing source check blocks the dependent build and tests. Select one check
by its group address, or select the pre-build action to run all its groups.

A test runner that reports individual cases keeps the existing five-argument
result interface. Later promotion and build calls reuse eligible passes with
matching inputs. Corrupt evidence blocks the operation. Actual Ceratops-owned
source attempts remain in `<git-common-dir>/ceratops/results/test-history/`
for 30 days, pruned when Ceratops records another source attempt.

Results live in each worktree's `results/repository-checks/<worktree-id>/check_results.json`
under `<git-common-dir>/ceratops/`. Source cleanup scopes do not retain check
history. Each check/target has one latest outcome; a corrected pass replaces its
failure. Checkpoints and disposable reports are not acceptance authorities.
Checks marked `no_result_reuse`, distributed execution and unrepresented child
scope also prevent aggregate reuse; ordinary child passes keep their identities.

`--qualification-level` selects required alpha/beta/rc/final eligibility;
ordinary checks default to alpha and promotion tests to beta. The portable
producer, custom runner and scope/retention ownership are described in
`docs/design-draft.md`, section "Durable unchanged-input check reuse".
This implements plan 6A and its limited Docs-and-Claims runner adoption;
5B/5C add affected-check and Git-summary reuse; the later release/build routing
adoption stays pending.

## Native command roots

The standalone bootstrap (`scripts/deploy-skills.py` and its authoritative
template) owns two entries in the selected profile's
`config.toml`, under `shell_environment_policy.set`:

| Variable | Default on a local PC | GitHub CI value |
| --- | --- | --- |
| `CERATOPS_PROJECTS_ROOT` | Parent of the primary Git checkout | Parent of `GITHUB_WORKSPACE` |
| `CERATOPS_TASK_TEMP_ROOT` | `<projects-root>/tmp` | `RUNNER_TEMP` |

The installer identifies the primary checkout through Git when started in a
linked worktree. An unpacked source uses its selected source directory.
Existing absolute settings take precedence; otherwise inherited values take
precedence over derived defaults. Only missing keys are written. Comments,
line endings and unrelated settings are retained. Malformed configuration or
relative roots stop installation before skill copies. Roots cannot place a
project's temporary namespace inside its source checkout.

The selected profile is the parent of the skill installation root, normally
`$CODEX_HOME`. It retains one current configuration document and no backup
history. Publication uses a temporary file in the installer's reserved staging
directory and an atomic replacement. A configuration change detected before
publication stops installation. Success and failure remove current
staging; startup removes abandoned reserved staging under the bootstrap lock.

Codex supplies the saved variables to shell commands. CI supplies them to its
SDLC step directly; fixture test processes discard inherited host roots.
Producers own `<shared-temp-base>/<project>/<worktree>` and their contents.
The installer creates no project temp directories, and no hook initializes
these variables. Worktree retirement uses the same configured base.

The skills consistency review packet reads both values directly from the
selected installed skill's profile `config.toml`. Missing, unreadable, empty,
relative or non-string settings are blockers even when inherited environment
variables happen to be present. The audit never edits the profile.
