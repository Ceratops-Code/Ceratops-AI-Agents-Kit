# Dependency Maintenance Action

## Goal

Handle dependency-bot PRs and security alerts end to end. Select updates using
the criteria below. Ground queue handling and merge decisions in the bundled
GitHub helpers. Stop on ambiguous major upgrades, production risk, unavailable
credentials, or paid requirements.

## Context

### Script Bundle

- (D) Dependency/security posture check, run from the lifecycle skill's
  `scripts` folder: `python -m github_contract_engine validate repo
  --repo OWNER/REPO --select repo:dependency --select code:dependency
  --local-repo-path PATH`
- (D) PR readiness contract check, run from the same folder:
  `python -m github_pr_workflow validate
  --pr NUMBER_OR_URL --cwd PATH`
- (D) Dependency-queue review, when the caller owns a complete snapshot
  adapter: `python -m github_pr_workflow dependency-review --org ORG
  --snapshot-helper PATH --snapshot PATH --output PATH
  --workspace-root PATH [--checkout OWNER/REPO=PATH] [--pr PR_URL]`
- (D) Dependency-queue finalization: `python -m github_pr_workflow
  dependency-finalize --snapshot-helper PATH --sync-helper PATH
  --review PATH --snapshot PATH --sync-output PATH --output PATH
  [--pr PR_URL] [--approved-pr PR]`
- (D) Automation review, from this skill's root:
  `python scripts/github_pr_workflow/__main__.py dependency-review
  --automation-dir PATH [--pr PR_URL]`.
- (D) Automation finalization, from this skill's root:
  `python scripts/github_pr_workflow/__main__.py dependency-finalize
  --automation-dir PATH [--pr PR_URL] [--approved-pr PR]`.
- `PATH` is the caller's installed automation directory. The entrypoint
  reads its repository-scope configuration and binds its independent adapters;
  explicit options override defaults. It owns current-report retirement and
  dated unavailable-state reports, preserving genuine blocked queue results.
- Review the whole queue by omitting `--pr`. To review only Android-Automations
  PR #60, add `--pr https://github.com/RomanOstr/Android-Automations/pull/60`.
  Repeat the option to select several PRs. Review stops before changing any PR
  if a selected dependency PR cannot be found. The saved review carries its
  selection into finalization and checkout sync. Supply `--approved-pr` for
  each selected PR authorized for publication. An approval outside the
  selection stops the command before publication.
- Review with `--retarget-dependency-prs` moves eligible open Dependabot
  and Renovate PRs
  from the default branch to the repository's published `integ`.
  It refreshes the moved PRs before collecting readiness evidence. Use this
  option when the caller authorizes the target changes.
  The weekly job passes this option explicitly. A manual review with only
  `--automation-dir` reads GitHub. The retargeting option also closes
  an existing bot PR when GitHub's complete list of changes consists of known
  upstream imports. It checks both names of a renamed file, posts one
  explanation on the PR, and includes the closure in the report. A PR that
  also changes maintained files or whose paths are uncertain stays open.
- Queue review owns dependency and exact-CI evidence. Finalization binds
  each approval to its exact PR head, stages eligible updates through
  `integ`, and delegates publication to the repository's shipping
  workflow. It preserves readiness and review gates, refreshes the queue,
  synchronizes checkouts, and reports completed effects and blockers.

### Inputs To Capture

- Target repo, branch, dependency PRs, package-manager ecosystems, and whether
  security updates are priority-only, security-only, or part of a full
  dependency PR queue.
- Release policy, changelog expectations, local verification commands, branch
  protection, required checks, code scanning, vulnerability alerts, auto-merge
  policy, and delete-branch policy.
- Whether `github-actions` updates are in scope and whether the repo enforces
  SHA pinning.

## Constraints

### Boundaries

- Use this action when the work is primarily dependency updates, alert cleanup,
  or dependency-bot PR processing.
- If the repo is not published, lacks a usable remote, needs substantial
  non-dependency code changes, or only needs PR finalization, return to the
  parent skill and select the owning action.

### Workflow

#### 1. Inspect queue and risk

- Inspect Git state, dependency-bot PRs, alerts, bot config, the changed
  declarations and locks, CI, and security settings.
- Check access to GitHub when review needs it. Diagnose package registry
  access if the repository's locked install or a standalone alert lookup fails.
- Build the update queue from live Dependabot and Renovate PRs and security
  alerts. Use local manifests and locks to identify affected dependencies and
  versions. Classify each queued update by risk.
- When a caller supplies a complete queue-snapshot adapter, use its review
  as the queue and evidence gate for repository edits and PR finalization.
- Block only actions whose required evidence is missing, invalid, or failed;
  continue authorized independent actions whose evidence passes. When the
  helper cannot establish the affected scope, block all edits and merges.
  Keep unresolved alerts visible, including those with no patched version.
- The weekly review reads Renovate's GitHub Dependency Dashboard for the files
  it detected and any lookup or configuration errors. An unchanged dashboard
  can describe an up-to-date repository. The report includes an informational
  finding when the owner policy ignores a repository's own settings.
- Once per weekly run, the report compares GitHub's published package ecosystems
  with the repository setup rules. It also identifies native Renovate managers
  that need enabling or filename patterns in the shared policy. A newly added
  manager with working defaults is picked up automatically. For maintained
  manifests listed on a dashboard, the report uses GitHub’s Dependabot settings
  and workspace declarations to name projects without a matching version-update
  entry. An unavailable catalog appears in the report and PR
  processing continues.
- In the managed repositories, the shared Renovate policy enables supported
  language and toolchain upgrades. Dependabot handles supported libraries and
  security updates. The fork-specific rules exclude upstream files from routine
  update PRs.
- Treat Dependabot or Renovate PRs as first-class queue items even when no
  security alert is open.
- Read the Git diff from the common ancestor of the PR and its base to the
  reviewed head. Use the diff, GitHub alerts and check results to assess what
  changed, compatibility risks and the tests needed. The helper reports the
  exact patch and any Git read failure. A readable patch can be reviewed in
  any file format.
- Report GitHub's alert links separately from any fixes you infer from the
  diff. Apply the usual release checks to selected PRs and report the alert's
  status from GitHub after publication.
- For each queued PR or alert, capture whether it is security-linked or routine,
  severity, affected package or action, ecosystem, path, patched or target
  versions, update size, exploitability, reachability when relevant, branch
  freshness, checks, review state, mergeability, and policy fit.

#### 2. Select updates and research evidence

- Select an update when it meets one of these criteria.
  - Fixes a security advisory that applies to the pinned version. Use the
    smallest compatible fix and keep unresolved alerts visible.
  - Moves off a dependency or release that is unsupported, deprecated, retiring,
    or within 90 days of losing support.
  - Moves a runtime from short-term support to LTS or to a newer LTS generation.
    Preserve older test targets that deliberately cover supported versions.
  - Moves from prerelease to stable.
  - Moves from major version zero to version 1 or later.
- Read bot evidence first. Consult the vendor for missing support dates or LTS
  status when the dependency has a published support policy. Use the incoming
  queue and avoid independent searches for updates or speculative benefits.
- In a grouped PR, retain qualifying updates and their required dependencies.
  Close an update that meets no criterion with a short reason when authorized.
  Reconsider a rejected proposal only when new qualifying evidence appears.
- Review compatibility and security using the committed changes, advisories
  and migration notes as applicable. For every version proposed by either bot,
  the repository's locked setup, build, tests and required CI exercise that
  version. A separate query to a registry, release API or upstream tag to
  establish its existence is outside PR review and finalization.
  Research an alert without a matching PR unless the review reports
  `file_missing`. Report that status as information and leave the alert open.
- Use strong current reference repos only when ecosystem-specific update
  patterns are unclear and comparison will reduce risk.
- Do not infer that an update is safe from version number alone.

#### 3. Re-check dependency posture

- Publish dependency updates through `integ` in every repository.
  Preserve the source PR readiness and Codex review gates, then use the
  repository shipping workflow for the assembled release.
- Finalization checks each selected open PR against its reviewed GitHub head
  and merges that commit into the task worktree. Promote takes the whole
  prepared branch, including local commits needed to resolve conflicts,
  set versions, or prepare packages. Finalization checks unpublished work
  on both local and remote `integ` separately. A PR already merged into
  GitHub's `integ` arrives with the staging history. Publication completes
  when the approved changes reach the default branch and Ship finishes
  local cleanup.
  Repeating finalization after the merge uses the recorded acceptance to finish
  that cleanup from the primary checkout, even when GitHub has removed the PR ref.
- Pass every model-approved PR to queue finalization. Process all eligible
  updates without a per-repository merge limit; changed PR heads require fresh
  review and approval.
- Include unrelated unpublished work only with explicit authorization bound
  to that repository's release commit. Repeat review, decisions, and
  finalization while actionable work remains.
- Include live repo dependency selection only when the queue changes or
  explicitly verifies GitHub dependency/security posture.
- Include code dependency selection only when explicitly verifying Dependabot
  config, workflow SHA pinning, manifests, lockfiles, local secret-pattern
  posture, or other repo-content dependency posture.
- Do not run broader GitHub, code, or artifact contract checks for ordinary
  dependency PRs whose only moving parts are manifests, lockfiles, tests, CI
  results, and PR readiness.

#### 4. Process updates recursively

- Prioritize security and low-risk updates unless ordering constraints require
  otherwise.
- Group fixes only when their dependency or validation behavior is clearly
  coupled and testable together.
- Process eligible open PRs through the same checks as new PRs.
- Inspect the diff, manifest changes, lockfile changes, transitive changes, CI
  impact, and release impact for each update.
- Refresh lockfiles or generated dependency metadata using the project package
  manager unless the ecosystem expects manual edits.
- For `github-actions` updates, keep external action refs on full commit SHAs
  with same-line version comments when the repo enforces or already uses SHA
  pinning.
- Run targeted tests first, then full required checks before merge finalization.
- After each merge, sync the default branch, re-check open dependency-bot PRs
  and dependency alerts, and continue until no actionable update remains or a
  real blocker is reached.

#### 5. Publish and cleanup

- Execute the artifact contract when merged dependency updates require a release
  or artifact publish under repo policy.
- Close or classify stale, superseded, duplicate, or blocked dependency PRs only
  when the reason is proven.
- Delete merged branches when safe and allowed, sync the local default branch,
  and prune stale refs.

## Done When

### Completion Gate

- Every dependency PR decision is backed by a fresh
  `python -m github_pr_workflow validate` run.
- Dependency/security posture is verified with
  `python -m github_contract_engine validate repo --select repo:dependency --select
  code:dependency --local-repo-path PATH` when queue, alert, label,
  security-setting, config, workflow ref, manifest, lockfile, or local file
  posture was part of the run.
- Every dependency-bot PR and dependency alert in the inspected scope is
  resolved, merged, blocked, out of scope, or intentionally retained with a
  concrete reason.
- Caller-scoped queues have a valid finalization result whose refreshed
  queue and checkout-sync state account for every approved PR and blocker.
- Local state is verified: default branch, worktree, remotes, refs, lockfiles,
  generated files, temp paths, caches, credentials, and retained branches.

### Output Contract

Report only:

- dependency updates applied
- dependency updates skipped, retained, or blocked with exact reasons
- released or published artifact details when materially relevant
- exact paid requirement if blocked
