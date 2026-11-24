# Promote Change Action

## Goal

Merge the selected task commits with current `release/local` in the promoting
chat's task worktree. Run the required SDLC checks and builds there, then advance
release to that accepted commit. Reject `refs/heads/release` occupying the branch
namespace. For `promote-and-deploy`, install the accepted files through the
requested `deploy-local` actions after release advances. Composed shipping owns
its GitHub gates, synchronization and shipped-task cleanup.

## Context

### Script Bundle

- (D) Invocation contract: bind `<skill-root>` to the directory containing this
  action's parent `SKILL.md`; require
  `<skill-root>/scripts/promote-repository.py` once before the first call.
  Invoke that exact path with the working directory equal to its `--repo-root`
  value; stop if it is absent and never resolve it relative to that repository.
  Pass the promoting chat's selected task worktree as `--repo-root`.
  The helper merges and checks there; only its guarded release update and
  installation use the primary checkout. Repo-owned contract paths follow
  the checkout where that phase runs.
- (D) Promotion helper:
  `python
  "<skill-root>/scripts/promote-repository.py" --repo-root TASK_WORKTREE
  --source-branch BRANCH [--source-branch BRANCH...] --main-branch main
  --release-branch release/local --remote-name origin --no-run-operation`.
- (D) Promotion plus deployment:
  `python
  "<skill-root>/scripts/promote-repository.py" --repo-root TASK_WORKTREE
  --source-branch BRANCH [--source-branch BRANCH...] --main-branch main
  --release-branch release/local --remote-name origin
  --run-operation ID [--run-operation ID...]
  [--parameter name=value ...]`.
- When `refs/heads/release` exists, stop before mutation and report that the
  repository must free the `release/local` branch namespace; never substitute a
  different promotion branch.
- (D) Promotion followed by terminal shipping uses the same command with
  `--ship-after-promotion` as its complete operation choice. Do not add
  `--run-operation` or `--no-run-operation`; Ship merges the accepted
  candidate and can perform the requested local deployment after merge.
  The repository's GitHub Actions Release workflow publishes a version.
- (D) Fast-change callers may prepare a clean release checkout without
  promotion or deployment:
  `python
  "<skill-root>/scripts/promote-repository.py" --repo-root PATH
  --main-branch main --release-branch release/local --remote-name origin
  --prepare-release-only`.

### Callable implementation and lock lifetime

Promotion waits inside Python for up to 60 seconds when the release lock is
busy. Acquisition proceeds through normal preconditions; timeout returns the
elapsed wait and current operation/chat/PID, or `owner unknown`, in the command
result. Owner information never permits recovery or bypasses the unfinished flag.

The current helper calls `github_pr_workflow.ship_repository.ship_repository()`
directly for composed shipping, passing `ShipOptions` and the repository path.
The standalone Ship CLI uses that same implementation. External pending-work
commands use `command.py::run_command_for_json()`, which
always launches a program; no filename selects a different calling mechanism.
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
Original task commits remain intact; no automatic rebase is performed.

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

Add `--report-directory TASK_TEMP` to the promotion command. TASK_TEMP is
`<repo-parent>/tmp/<repo-name>/<calling-worktree-name>/`. The writer chooses
`TASK_TEMP/_operation-reports/promote/failures.json`. Separate top-level Ship
reports use their own operation directory; composed Ship retains the original
request's directory and operation. Retries replace the same report.
`--result-file PATH` is a separate explicit export outside `_operation-reports`.

The direct workflow and both operation execution functions forward TASK_TEMP.
`command.py` atomically writes complete secret-redacted failure details before
returning a short error and `diagnostic_output`. Successful test/build result
files are referenced, never copied or deleted by report cleanup. Existing
complete child reports are referenced unchanged; the child's helper owns their
deletion. Without a selected path, or after a write error, diagnostics remain
complete in the returned failure. Report-enabled commands flush phase JSON lines
to stdout before the terminal result; phase events do not signal completion.

The requesting workflow decides from matching successful results when every
failure in a report is resolved; the writing helper removes its exact managed
file after commands stop. Tests passing can resolve their report before the
whole promotion finishes. Partial success retains the report; same-work
replacement carries other unresolved failures forward. Restart, phase advance
and unlock alone remove nothing. Successful/mixed results, receipts, acceptance
logs, other actions' reports and unmanaged retained files are excluded.
4B connects those calls after successful commands, exact reused checks and
completed operations, before later promotion work. The helper matches
command/check IDs, not individual error messages. Partial success rewrites only
the same report, retaining the other failures and successful-result paths.
Cleanup errors are reported without changing an accepted result into failure.
6D handles child test-runner reports; 20C/21 connect explicit request
abandonment/replacement and worktree removal rather than matching-work success.

### Inputs To Capture

- Repository checkout, selected committed source branches, main branch, local
  `release/local` branch, and remote. Treat an existing `refs/heads/release` as
  an incompatible repository state requiring an explicit repository repair.
- Whether the selected action is `promote`, `promote-and-deploy`, or composed
  promotion and shipping.
- Optional PR `--title` and `--body` require `--ship-after-promotion` and pass
  unchanged to shipping.
- Ordered complete `deploy-local` locations for `promote-and-deploy`, and
  optional `publish` and `deploy-local` locations for composed shipping.
- Required `--parameter name=value` values for promotion-time deploy-local
  operations; the helper forwards them to the declared operation and applies
  them only when declared by a validation or test check.
- Optional ordered `--validation-operation LOCATION` flags name pre-build
  phases or groups. Required repository and deliverable groups remain included.
  The helper passes their complete locations to the operation runner.

## Constraints

### Boundaries

- Promote only explicitly selected task branches.
- Keep unselected branches and worktrees outside promotion checks; Ship owns
  repository-wide cleanup through its cleanup helper's eligibility gates.
- Supply the promotion trigger, tested release branch, and exact assembled
  commit to the SDLC test phase; leave test selection to the repository runner.
- Use the promoting chat's task worktree for all submitted commits and the
  current release commit. Preserve those commits through normal merges.
  Conflicts return their filenames after aborting only the helper's unfinished
  merge. Corrections run in the owning task; the next normal call reads current
  Git state and reuses applicable results.

### Workflow

1. Require clean selected worktrees and pass the promoting task's path.
   The helper merges submitted commits and current release, runs required
   checks and builds, and commits reusable repository passes to
   `.ceratops/check_summary.json` before advancing `release/local`.
2. For `promote`, run the helper with `--no-run-operation`.
3. For `promote-and-deploy`, repeat `--run-operation LOCATION` in order.
   Repeat `--parameter name=value` for required operation inputs; it is invalid
   without `--run-operation`.
   The helper accepts only `deliverables.<kind>.<name>.actions.install`,
   prepares the requested work, completes its checks/builds in the task worktree,
   and installs only after the guarded release update. Installation uses the
   accepted commit and exact returned artifacts. For an Install action
   declaring `install-inputs: accepted-build`, Build also returns the accepted
   receipt identity. Promotion passes it to Install automatically along with
   `--parameter target=TARGET --parameter destination=DESTINATION`; these values
   come from the requested build platform and installation directory. The
   installer receives that receipt's package and recorded dependency files.
   A standalone installation of the same version uses `uv run --no-project
   --python "PYTHON_RUNTIME" python "SKILL_ROOT/scripts/repository_operation.py"
   --repo-root REPO --operation INSTALL --parameter version=VERSION
   --parameter target=TARGET --parameter destination=DESTINATION`, with
   `PYTHON_RUNTIME` from this skill's runtime manifest, `INSTALL` from the
   repository's Install declaration, and `VERSION` from the requested completed
   build. `--parameter tag=TAG` can replace `version=VERSION`. This path consumes
   accepted files without invoking a builder or test runner. An unavailable or
   mismatched receipt stops before the destination changes. Installer results
   include the installed version and destination; failure to report them does
   not establish that installation failed.
   Explicit missing locations are errors;
   v4/v5 tests require declared commands, handoffs, or reasoned no-ops.
4. For composed shipping, use `--ship-after-promotion` and optional repeated
   `--deploy-operation LOCATION` for requested installation after merge.
   Promote passes the commit it just accepted to Ship. Ship uses the saved list
   of promoted branches only for local cleanup after GitHub merges that commit.
   Use the Release action for version publication from GitHub main.
5. Let the SDLC engine execute registered deterministic skill actions for
   v4/v5 structured handoffs. Resolve any returned judgment-required route
   within the selected skill action; dependent mutation remains blocked. SDLC
   v1-v3 contracts are rejected before this workflow executes.
6. Atomically normalize an exact version-1 pending-work scope to version 2
   before reuse. Retire a missing legacy source, keep a clean source contained
   in the legacy target as `retained`, and mark a dirty, unavailable, or
   advanced source `preserved` so stale cleanup cannot block the new promotion
   or delete evolved work. Treat the normalized version-2 scope as the only
   source scope later passed to ship. Persist each selected source's exact tip
   and helper-owned state. When a recorded target diverges from the new target,
   preserve every prior unselected source without cleanup authority and begin
   the new scope; a same-name source explicitly selected at the new target may
   replace its old record after the normal containment checks. The
   pending-work manager removes saved entries for absent branches
   automatically, without warnings or filesystem cleanup. Existing changed or
   dirty branches retain their current checks.
   A Git lookup failure leaves the record unchanged
   and remains an error.
7. On a shipping blocker, retain the scope, branches, worktrees, and checkpoints
   for resume. Terminal shipping owns finalization and selected-work cleanup;
   it leaves a worktree and branch untouched when the worktree's parent chain
   has no `worktrees` directory component and reports the exact preserved path.

The helper uses an existing release batch without fetching or updating main.
If release is absent, it fetches current remote main, advances main through the
same expected-old-commit guard and creates release. Setup repair undoes only
changes made by that setup while their refs still have the values it wrote.
`--prepare-release-only` requires clean main and stops after this baseline setup.

Every submitted branch is merged into the task worktree before checks start.
The returned result distinguishes submitted commits, the tested commit and the
accepted commit. A failure returns its operation, cause and promoting worktree;
an isolated branch failure can be assigned to that branch's owner only when
evidence identifies that branch. Combined failures and merge conflicts remain
with the promoting chat. A fresh call incorporates corrections and current
release. Installation uses repository-declared operations, never a guessed script.

Use `--result-file PATH` outside the repository to atomically retain the
JSON outcome, operation receipts and phase durations. The
helper records successful and failed attempts without replaying operations.

With `--report-directory`, the writer also saves the operation outcome in its
dedicated directory. Successful outcomes replace `result.json`. Unfinished
outcomes use `result-<operation-set-digest>.json`, so another attempt for the same
work replaces that file. No ownership marker or scan of other task files is used.
Normal successful SDLC operations remove matching unsuccessful reports from
`_operation-reports` only. Partial completion updates `unresolved_operations`
and preserves the original error. The writer removes abandoned staging files
after writers stop. Accepted test/build records remain in their own stores.
Explicit `--result-file` exports are never included in this automatic cleanup,
regardless of the temporary-folder setting; their explicit finalizer is unchanged.
Cleanup never substitutes a model judgment or replays an effect.

When a single-step installation is handed back to the caller, the result's
`report_completion` descriptor supplies its normal return command and answer
schema; compact promotion/shipping responses include these in
`report_completions`. `repository_operation.py --repo-root REPO --operation OPERATION
--retire-handoff-reports PATH` consumes the actual installer's completion JSON
inside this task's temp tree. It checks the current operation, source commit,
producer and selected target before retiring obsolete unsuccessful reports and
the consumed temporary input. It never installs again; an interrupted return
can use the same call. Other handoff types do not advertise this receiver.

Validate completed operations and their recorded steps. Steps without structured
output use the recorded command completion evidence.

Finalize a saved result with `--finalize-result --result-file PATH
--task-temp-root ROOT --expected-commit COMMIT --verified-result-sha256 SHA256`.
ROOT must be one task directory under `<repo-parent>/tmp/<repo-name>/`.
The digest binds cleanup to the exact saved bytes. Ordinary command receipts
still require caller validation against their producer contracts.

For a promotion run with `--no-run-operation`, add `--promotion-only` and supply
the verified digest. Validate the saved promotion status, release head, selected
branches, and pending-work scope before finalization. The helper requires a
ready result for the expected commit with no deployment operations or evidence.
Without `--promotion-only`, deployment completion checks still apply.

The operation runner records the result returned by each requested installation.
Installers receive installation inputs only; they do not read this report, bind
its path/hash/file identity, or invoke the repo finalizer. Completion consumes
those recorded actual outcomes without another promotion-matching stage. A
pending or failed installation keeps the needed report; no external receipt can
turn a pending handoff into completion. Use the repo cleanup command above after
all requested work completes, without reinstalling or replaying promotion.
Repeating cleanup after the owned report is already absent succeeds without effects.

Finalization deletes only the named promotion record. It preserves failed,
incomplete, mismatched, changed, linked, and out-of-scope records, other task
artifacts, and pending-work state. Success prints `OK`; failure reports
`replay_required: false`. Finalization never executes lifecycle operations.

## Done When

### Completion Gate

- The checkout is clean on the reported local promotion branch.
- Every selected branch is contained in the reported release commit.
- Original task commits remain intact. Failed checks or integration do not move
  release; a completed release update is not undone by installation failure.
- The final assembled commit passed applicable validation and tests before continuation;
  deployment ran during promotion only when requested. In composed mode,
  shipping repeated both gates and ran only the selected post-merge work.
  Advisory routing alone was never reported as completed domain work.
- The exact pending-work scope is retained for standalone promotion or a
  shipping blocker; successful composed shipping finalizes it, removes eligible
  shipped task work throughout the repository, and reports retained work with
  reasons.

### Output Contract

The promotion result carries checks from the existing runner: each check
names its operation, status and original saved result reference. Reused local
results retain their original result identity and execution date. A ready
promotion-only result confirms the release update; it does not claim installation.

Report only:

- local promotion branch, submitted commits, tested/accepted commit and
  promoted branches
- ordered operation outcomes and advisory handoffs when selected
- pending-work scope
- blockers or intentionally retained state
