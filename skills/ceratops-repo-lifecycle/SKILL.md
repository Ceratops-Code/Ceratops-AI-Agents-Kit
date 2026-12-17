---
name: ceratops-repo-lifecycle
description: Route Ceratops repository lifecycle work to action references for repository creation, compatibility, contracts, health, dependencies, local promotion, remote release publication, deterministic local deployment, GitHub shipping, and PR merge. Use when Codex should create or harden a repository, make it Ceratops-compatible, review its contracts, disposition CodeQL, maintain dependencies, promote selected task branches into a local release branch with or without deployment, ship a staged branch through guarded GitHub merge, publish a chosen version from GitHub main, or finalize an already-ready PR. Also use for scoped GitHub item inspection and requested item changes, standalone PR publication or review follow-up, or GitHub Actions diagnosis and repair.
---

# Ceratops Repository Lifecycle

## Goal

Route repository compatibility, local Git, GitHub, release publication, and
deployment lifecycle work to the narrowest action reference. Keep repository
state transitions in the skill while `.ceratops/sdlc/sdlc.yml` describes repository
setup, validation and tests, plus deliverable validation, tests, deployment
and publication.

## Context

### Action References

- Create or publish a repository: `references/create-or-publish.md`
- Apply Ceratops compatibility to an existing repository:
  `references/apply-ceratops-compatibility.md`
- Review Ceratops compatibility, repository-validation, GitHub, code, PR,
  artifact, registry, and release contracts:
  `references/repo-contracts-review.md`
- Validate or apply a CodeQL alert disposition:
  `references/codeql-disposition.md`
- Audit or repair repository health: `references/health-audit.md`
- Maintain dependency PRs or alerts: `references/dependency-maintenance.md`
- Promote selected branches with or without deployment:
  `references/promote-change.md`
- Ship the current release branch and clean up its recorded task branches:
  `references/ship.md`
- Qualify and publish a version from GitHub main: `references/release.md`
- Finalize an already-ready PR: `references/merge-pr.md`
- Inspect GitHub repositories, PRs, and issues: `references/github-triage.md`
- Publish selected changes as an open PR: `references/publish-pr.md`
- Address selected PR review feedback: `references/address-review.md`
- Diagnose and repair GitHub Actions checks: `references/fix-ci.md`

### Inputs To Capture

- Target repository, checkout, task worktree, branch, selected source branches,
  PR, artifact, dependency queue, compatibility gap, or creation request that
  identifies the action.
- Whether promotion stops at the selected local promotion branch, deploys
  selected deliverables, or continues into shipping; capture ordered complete
  YAML operation locations and keep these flow decisions outside the contract.
- Required live GitHub, local repository, CI, artifact, credential, and
  deployment context named by the selected action reference.

## Constraints

### Skill-Specific Rules

- Execute named SDLC entries through `scripts/repository_operation.py` with
  `--repo-root PATH --sdlc-contract PATH --operation LOCATION`; repeat the last
  flag in order. Locations use `repository.actions.ACTION` or
  `deliverables.KIND.NAME.actions.ACTION`.
- When writing SDLC `run` lists, group command arguments on readable lines and
  wrap between arguments as needed. Use one argument per line when it improves
  readability.
- Treat `--prepare-only` as preparation only. Follow pending handoffs through
  the named lifecycle before reporting the requested domain action complete.
- When Build or Promote returns `version_decision_required`, recommend
  each requested deliverable or bundle version from its current version and
  returned Git diff, stating the resulting version and reason. Ask the user only
  when compatibility intent is unclear. Run the returned `next_command`,
  replacing version placeholders with the recommendations; keep its
  `--version-source-commit` and pass choices through `--version-choices`.
  Let the command write version files.
  This status requests a model decision; report command failures separately.
- Installer release-number differences alone do not establish incompatibility.
- Use returned prerequisites for setup. Run only explicitly requested
  bootstrap, installation, or publication actions.
- Run skill-owned action bindings through the SDLC engine; resolve returned
  handoffs before dependent work.
- Run promotion, shipping, publication, and deployment through their lifecycle
  helpers; accept their gate decisions and do not independently rerun completed
  gates.
- Treat `completed` as command completion; determine domain outcomes from the
  producer's status under its declared contract. Reuse returned results; never
  replay a completed effect solely to recover missing output.
- On repository-check failure, make safe authorized repairs in the selected
  task worktree, commit, and retry the selected lifecycle operation. Report
  the cause when repair cannot proceed within scope.

### Boundaries

- Use this skill for repository creation, compatibility, local Git promotion,
  GitHub lifecycle work, deterministic deployment, dependency maintenance,
  CodeQL disposition, and PR merge decisions.
- Use `$ceratops-skill-lifecycle` for skill-domain creation, mutation, source
  validation, managed deployment, contract review, or consistency review; accept
  its promotion or shipping handoff and return the selected skill action.
- Use `references/repo-contracts-review.md` for contract review rather than
  lifecycle execution.
- Use a generic GitHub capability only when no Ceratops repository action fits
  or the selected reference explicitly requires it.

### Workflow

#### 1. Classify the action

- Use `github-triage` for general GitHub inspection and explicitly requested
  item changes; route review feedback and Actions failures to `address-review`
  and `fix-ci`, respectively, within the granted scope.

- Use `create-or-publish`, `apply-ceratops-compatibility`,
  `repo-contracts-review`, `codeql-disposition`, `health-audit`, or
  `dependency-maintenance` for their named repository surfaces.
- Use `promote` when selected committed branches should join local
  `release/local` without deployment. If `refs/heads/release` occupies that
  branch namespace, stop and report the repository as incompatible; do not
  create or use another promotion branch.
- Use `promote-and-deploy` when promotion should run explicitly selected
  `deploy-local` entries and use their advisory routing for domain work.
- Use composed promotion and shipping when selected committed branches should
  enter the complete ship workflow immediately after promotion.
- Use `ship` for GitHub delivery from the same branch selected during promotion
  and for repository-wide shipped-task cleanup. Run an explicitly requested
  local installation after synchronization.
- Use `release` for an explicitly requested version publication from GitHub
  main. The Release action owns the Ubuntu suite, release tag, and publication.
- Use `merge-pr` only when standalone PR finalization is the whole task.
- Use `publish-pr` when explicitly asked to publish selected changes as a PR;
  preserve repository branch and promotion policies, and stop after verifying
  the PR without merging or deploying.

#### 2. Close from action evidence

- Report retained branches, worktrees, scopes, PRs, artifacts, or external side
  effects only when the selected action requires them.

## Done When

### Completion Gate

- Repository, release-publication, deployment, GitHub, artifact, and
  local-state claims are limited to the checks and live data actually verified.

### Output Contract

Report only:

- selected action and final outcome
- intentionally retained branches, scopes, PRs, artifacts, worktrees, or
  external side effects with reasons

### Example Invocation

`Use $ceratops-repo-lifecycle to promote these task branches into release/local
without deployment.`
