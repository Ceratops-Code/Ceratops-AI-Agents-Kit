# Promote Change Action

## Goal

Merge the selected task commits with current `integ` in the promoting
chat's task worktree. Run the required SDLC checks and builds there, then advance
`integ` to that commit. Promote brings the submitted branches and the task
branch up to the accepted commit before any requested deployment or Ship.
For `promote-and-deploy`, installation uses the selected `deploy-local` actions.
Composed shipping owns
its GitHub gates, synchronization and shipped-task cleanup.

## Context

### Script Bundle

- (D) Invocation contract: bind `<skill-root>` to the directory containing this
  action's parent `SKILL.md`; require
  `<skill-root>/scripts/promote-repository.py` once before the first call.
  Pass the promoting chat's selected task worktree as `--repo-root`.
  For `--ship-after-promotion`, launch the command from the primary checkout
  so the calling shell releases the task directory for Ship's cleanup.
  Local promotion can be launched from the task worktree.
  The helper merges and checks there; only its guarded release update and
  installation use the primary checkout. Repo-owned contract paths follow
  the checkout where that phase runs.
- (D) Promotion helper:
  `python
  "<skill-root>/scripts/promote-repository.py" --repo-root TASK_WORKTREE
  --source-branch BRANCH [--source-branch BRANCH...] --main-branch main
  --release-branch integ --remote-name origin --no-run-operation
  [--parameter name=value ...]`.
- (D) Promotion plus deployment:
  `python
  "<skill-root>/scripts/promote-repository.py" --repo-root TASK_WORKTREE
  --source-branch BRANCH [--source-branch BRANCH...] --main-branch main
  --release-branch integ --remote-name origin
  --run-operation ID [--run-operation ID...]
  [--parameter name=value ...]`.
- Use `integ` as the only promotion branch.
- (D) Promotion followed by terminal shipping uses the same command with
  `--ship-after-promotion` as its complete operation choice. Do not add
  `--run-operation` or `--no-run-operation`; Ship merges the accepted
  candidate and can perform the requested local deployment after merge.
  Supply `--include-unpublished-release COMMIT` for any separately authorized
  incoming staging history. The value is its full Git commit, and the option
  can be repeated. The repository's GitHub Actions Release workflow publishes
  a version.
- (D) Fast-change callers may prepare a clean release checkout without
  promotion or deployment:
  `python
  "<skill-root>/scripts/promote-repository.py" --repo-root PATH
  --main-branch main --release-branch integ --remote-name origin
  --prepare-release-only`.

### Callable implementation and lock lifetime

Promotion waits inside Python for up to 60 seconds when the release lock is
busy. Acquisition proceeds through normal preconditions; timeout returns the
elapsed wait and current operation/chat/PID, or `owner unknown`, in the command
result. Owner information never permits recovery or bypasses the unfinished flag.

The current helper calls `github_pr_workflow.ship_repository.ship_repository()`
directly for composed shipping, passing `ShipOptions` and the repository path.
The standalone Ship CLI uses that same implementation. Ship calls the shared
Git-based cleanup directly while holding the release lock.
The outer release lock covers the automatic attempt, including composed Ship's
CI wait. Once local commands are known to have stopped, it unlocks before a
failure or decision reaches the model. Corrections therefore run unlocked; the
next normal call reads current inputs. Unknown shutdown retains `unfinished_run`
and the existing explicit recovery requirement. Clearing it neither accepts
failed work nor deletes checkpoints. Complete report forwarding is implemented;
receipt-driven remote work remains a later step.

The public `promote()` owns the complete locked attempt.
`execute_worktree_build.execute_build()` prepares declared work, expands required
builds, and uses `run_build_operations.execute_sdlc_operations()` to run checks
and builders in dependency order. Applicable accepted packages and passing
results are reused. A failure before the guarded release update leaves release
unchanged. Direct Build and Ship use that same Build implementation.

After success, `fast_forward_branch(expected_old_commit=...)` advances release
only from the commit read before integration. If another writer changed release,
the helper incorporates that commit in the task worktree and checks the affected
work before another update. It never rolls release back over another writer.
Original task commits remain intact. Each participating branch receives the
accepted revision once. A later local commit stays on its own branch.
Unselected branches keep their previous state.

`_deploy_completed_promotion()` receives the accepted files, receipts and prepared
installation operations. It runs those installation operations only. A failed
installation retains completed promotion and reports its original cause.
Promote-and-deploy retains the release lock while current installers read that
checkout. Artifact-only installer conversion and earlier unlock remain separate.
Composed Ship keeps the outer lock through its installation and cleanup.
Installers acquire destination protection after release protection and never
invoke Promote or Ship inside it. Explicit Python action declarations call the
same installer as its CLI.

Each task worktree belongs to one thread; ordinary editing, checks and builds
take no worktree or checkpoint lock. Shared request storage now removes only
its own completed request, never another worktree's records. Release locks,
short shared-store locks and installation locks keep their separate purposes.
20C still connects dedicated worktree cleanup; 4D removes the empty artifact
checkpoint wrapper/directory. Old `skill-updates` and `artifact-versions`
per-worktree files under `<git-common-dir>/ceratops/locks/` await one-time
retirement at the next authorized deployment after old invocations stop.
Files still in use are retained and reported; other locks and requests remain.

4F supplies internal scoped retention functions in `retain_artifact_versions.py`,
with store protection supplied by `store_artifacts.retain_completed_artifacts()`.
They retain complete unchanged packages for one unit/target and named worktree
or destination. Shared beta/stable storage keeps two successfully deployed
versions and the latest approved build; a destination keeps current/previous
installations and its latest deployed beta/stable version. A worktree keeps its
own latest approved build. Existing receipts and successful-result identities
remain unchanged. Readers report the actual retained paths. Build, Promote and
Deploy connect these functions in their later adoption steps; their availability
does not change this action's current installation route.

### Complete failure details

Promote and Deploy each save failures for the checkout that started the command,
including when the installer runs in the primary checkout. The path is
`<common-git-dir>/ceratops/_operation-reports/<checkout>/<action>/failures.json`.
The primary checkout uses `primary`. A linked checkout uses `worktree-` followed
by its Git registration name. The action is `promote` or `deploy`.

Each report holds the original redacted errors and references to existing test
and build results. Promote clears its report after acceptance and successful
branch updates. Successful deployment, including a standalone repository Deploy,
clears that checkout's deployment report even if another package failed earlier.
Passing individual checks and requests for a version or runtime leave the
reports in place. Empty report directories are removed. Ship retires both
reports when the checkout's Git registration has gone.

The command returns the report path. `--report-directory` enables progress
output and supplies the task folder for other requested operations.

### Inputs To Capture

- Repository checkout, selected committed source branches, main branch, local
  `integ` branch, and remote.
- Whether the selected action is `promote`, `promote-and-deploy`, or composed
  promotion and shipping.
- Optional PR `--title` and `--body` require `--ship-after-promotion` and pass
  unchanged to shipping.
- Ordered complete `deploy-local` locations for `promote-and-deploy`, and
  optional `publish` and `deploy-local` locations for composed shipping.
- Read the parameter names from the selected SDLC actions and get their values
  from the request. Repeat `--parameter name=value` once per supplied name.
  Each build, pre-build check, post-build check and requested installer
  receives the values it declares. Promote reports a missing required value
  or an unused name before advancing `integ`.
- Optional ordered `--validation-operation LOCATION` flags name pre-build
  phases or groups. Required repository and deliverable groups remain included.
  The helper passes their complete locations to the operation runner.

## Constraints

### Boundaries

- Promote only explicitly selected task branches.
- Keep unselected branches and worktrees outside promotion checks; Ship owns
  repository-wide cleanup through its cleanup helper's eligibility gates.
- Promote passes the task branch and exact assembled commit to the SDLC test
  phase internally. The repository runner checks both against Git and selects tests.
- Use the promoting chat's task worktree for all submitted commits and the
  current release commit. Preserve those commits through normal merges.
  Conflicts return their filenames after aborting only the helper's unfinished
  merge. Corrections run in the owning task; the next normal call reads current
  Git state and reuses applicable results.

### Workflow

1. Require clean selected worktrees and pass the promoting task's path.
   The helper merges submitted commits and current release, runs required
   checks and builds, and commits reusable repository passes to
   `.ceratops/check_summary.json` before advancing `integ`.
2. For `promote`, run the helper with `--no-run-operation`.
   Supply parameters for the checks and builds this promotion will run.
3. For `promote-and-deploy`, repeat `--run-operation LOCATION` in order.
   Each location names a `deliverables.<kind>.<name>.actions.deploy` action.
   The helper completes the checks and builds in the task worktree
   and installs only after the guarded release update. Installation uses the
   accepted commit and exact returned artifacts. For a deploy command, read
   its one `parameters` list. Supply caller values with `--parameter NAME=VALUE`.
   Ceratops resolves built-in values from the checkout and accepted build.
   The runner expands `{{parameters.name}}` inside each parsed argument.
   Handoffs retain the receiving lifecycle's own action name.
   For standalone deployment of an accepted package, run `uv run --no-project
   --python "PYTHON_RUNTIME" python "SKILL_ROOT/scripts/repository_operation.py"
   --repo-root REPO --operation LOCATION --parameter version=VERSION` with
   `PYTHON_RUNTIME` from this skill's runtime manifest, `LOCATION` from the
   deploy declaration and `VERSION` from the requested accepted build.
   A matching `--parameter tag=TAG` can replace the version selector. Include
   the requested target if needed and each declared caller input, such as
   `--parameter destination=DESTINATION` for a requested installation folder.
   An unavailable or mismatched receipt stops the command before deployment.
   No build or test is repeated. A plain command returns its exit outcome.
   A missing required structured result can follow a completed installation.
4. For composed shipping, use `--ship-after-promotion` and optional repeated
   `--deploy-operation LOCATION` for requested installation after merge.
   Promote passes its accepted commit directly to Ship. After merge and synchronization,
   Ship retires local work whose current tip is in the GitHub default branch.
   Use the Release action for version publication from GitHub main.
5. Let the SDLC engine execute registered deterministic skill actions for
   v4/v5 structured handoffs. Resolve any returned judgment-required route
   within the selected skill action; dependent mutation remains blocked. SDLC
   v1-v3 contracts are rejected before this workflow executes.
6. A shipping blocker leaves the task branches and worktrees available. After merge,
   Ship and standalone cleanup use the same Git branch and worktree rules.

Local-only Promote uses an existing release batch without fetching main.
If release is absent, it fetches current remote main, advances main through the
same expected-old-commit guard and creates release. Setup repair undoes only
changes made by that setup while their refs still have the values it wrote.
`--prepare-release-only` requires clean main and stops after this baseline setup.

For shipping, both commands fetch the remote release and main together.
Promote uses the caller's task worktree for every attempt. It merges authorized
history there and runs bootstrap before the candidate checks. A conflict
preserves both staging branches. After acceptance, fetch both branches again.
When the task and local release still match the accepted commit and it contains
both remote tips, Ship publishes it from the primary checkout under the same
lock without repeating checks. A changed remote tip returns to the same loop.
The push remains conditional on the observed staging tip.
Dependency finalization checks the selected PRs against GitHub and checks
unpublished work on local and remote `integ` separately. Under the release
lock, Promote reads the selected task branch's current tip from Git and takes
the whole branch, including committed conflict resolutions, version changes,
and package preparation. Unrelated staging work requires explicit authority.
The same release checks apply to selected security updates. Dependency review
reports GitHub's alert status for the published default branch.

Every submitted commit enters the task worktree before checks start. A failure
before acceptance leaves the release unchanged. The result identifies the
operation, cause and task worktree. An isolated failure belongs to a source
branch only when the evidence identifies it. Combined failures and conflicts
remain with the promoting chat. A fresh call incorporates corrections and the
current release. Installation uses repository-declared operations.

After acceptance, `branch_sync_incomplete` means the release succeeded and
deployment and shipping have not started. The result identifies the affected
branch, cause, remaining work and `next_command`. For a conflict, the helper
has aborted its own merge. The model or CLI operator merges the reported
`accepted_commit` into the affected branch, resolves and commits there,
then repeats the original Promote command. A retry for the same accepted
work finishes missing updates without repeating checks or moving `integ`.
Ambiguous results stop the retry. If `integ` has moved, Promote cannot deploy
or ship the newer release as part of that repair.

Promote returns the accepted commit, check outcomes and elapsed times to its caller.
Build receipts and saved check results retain their existing identities.

For a skill or MCP installation declared with `handoff`, Promote calls the
installer and receives its result directly. If the installer fails or cannot
start, fix the reported cause and run the Deploy command in `next_command`.
It uses the original checkout, commit and installation inputs.
The remaining operations in `pending_operations` still need to run.
A successful repository Deploy clears the deployment report for that checkout.
An independently run installer
returns its result to its own caller.

## Done When

### Completion Gate

- The checkout is clean on the reported local promotion branch.
- The release contains every submitted commit. Before delivery, each
  participating branch contains the accepted revision.
- Original task commits remain intact. Failed checks or integration do not move
  release; a completed release update is not undone by installation failure.
- The assembled commit passed its required checks and tests. In composed mode,
  Ship published that commit after its GitHub gates passed and ran the
  requested post-merge operations.
  Advisory routing alone was never reported as completed domain work.
- Ship reports the branches and worktrees it removed and explains which ones
  it kept.

### Output Contract

On local success the CLI prints a final `ready` JSON object with the accepted
revision, elapsed time, build decisions, and installation outcomes when requested.
`branch_updates` gives each participant's branch, worktree (null if absent),
`before` and `after` commits and status. Completed entries are `updated` or
`already_current`. A stopped update shows `needs_attention` and leaves later
entries `pending`. The CLI prints the JSON for its caller, including Codex.
`check_totals.passed` counts individual passing checks and `check_totals.reused`
counts how many of those passes came from earlier runs. A group with individual
results contributes its children. A completed check without children counts
once. `check_summary_path` locates the portable results at `accepted_commit`
when this promotion saved them. Otherwise the field is null.

Report only:

- local promotion branch, submitted commits, tested/accepted commit and
  promoted branches
- ordered operation outcomes and advisory handoffs when selected
- blockers or intentionally retained state
