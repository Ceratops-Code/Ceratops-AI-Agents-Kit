# Ship Action

## Goal

Merge the current commit on `release/local` through the GitHub PR gates.
Synchronize local main and perform requested installation and task cleanup.

## Context

### Script Bundle

- (D) From the target repository directory, run the installed helper:
  `python "<skill-root>/scripts/ship-repository.py" --repo-root PATH
  --head-branch release/local --base-branch main --remote-name origin
  --reusable-head`.
  If `refs/heads/release` exists, stop before mutation and report that the
  repository must free the `release/local` branch namespace.
  `<skill-root>` is the installed `ceratops-repo-lifecycle` directory.
  The CI wait defaults to 30 minutes; `--ci-wait-seconds` overrides it.
- Run the helper before manual readiness or implementation inspection, without
  separate helper-existence or repository-identity checks. `--repo-root`
  identifies the target repository, and the helper infers `OWNER/REPO` from
  that checkout. Use optional `--repo OWNER/REPO` only when already supplied
  as an input or requested by a repository-discovery blocker. Never search the
  target for this helper; after a terminal blocker, inspect only the exact
  blocker-named surface.
- Repeat `--deploy-operation LOCATION` for explicitly requested installation.
  Use `--sdlc-contract PATH` for its alternate contract when supplied.
  The Release action owns GitHub version publication.
- Start a fresh Ship from the clean `release/local` checkout. The helper
  takes the commit from Git, including a commit made directly on that branch.
  An explicit `--commit` identifies the exact shipment on retry.
- Both commands fetch the remote base and staging branches together. Ship
  uses the selected local release directly when it already includes their
  history. Missing history enters normal promotion under the same lock.
  Only include other unpublished staging commits with explicit authority
  through `--include-unpublished-release COMMIT`. Use the exact commit supplied
  for that release. Supply declared build inputs through `--parameter NAME=VALUE`.
  For a check or version decision, use the returned Ship command with the
  requested answers. Leave the worktree intact while a decision is pending.
  If GitHub merges the PR but the reply is lost, an ordinary Ship retry finds
  the merged PR and finishes local synchronization and cleanup.
- After the merge, local synchronization and any requested installation, Ship
  uses the remote default branch to find local work eligible for retirement.
  The same cleanup is available independently in preview or apply mode.

### Callable implementation and lock lifetime

Both commands share the preparation loop in `promote-repository.py` and
the same authority, parameter, version and check-answer inputs. They use
`github_pr_workflow.ship_repository.ship_repository()` with `ShipOptions`
for publication, installation and cleanup. Calls share one process and
release lock without parsing console output. External commands
use `command.py::run_command_for_json()` and always start a separate program.
The outer release lock stays held during the automatic attempt and its current
CI/review waits. Confirmed local command shutdown allows a clean unlock on
success, failure, exception or a decision return; unknown shutdown retains the
unfinished flag. Model corrections happen after return, unlocked. The next
normal call reads current inputs. Local exit does not cancel remote CI, and
clearing the flag does not accept work or delete checkpoints.

The current installation call stays inside Ship's outer release protection,
including when Promote called Ship. Its prepared selection and commit remain
unchanged. The installer acquires its destination lock afterward and releases
it before the release lock; it never calls Promote/Ship while holding that
destination lock. Explicit Python action declarations share outer ownership
with the same callable used by standalone skill/MCP installation. Those direct
calls protect release sources, not task worktrees. Installation failure reports
the completed merge and the original cause without undoing
them or automatically retrying. Today's installer still reads source; the
artifact-only switch and earlier release unlock belong to 17–19/22/27B.

Each task worktree belongs to one thread; ordinary editing, checks and builds
take no worktree or checkpoint lock. Shared request completion removes only
that request, without scanning other worktrees. 20C still connects exact
removed/absent-worktree records to the dedicated cleanup script after its
ownership and stopped-command checks; 4D removes the empty artifact wrapper
and directory. Release, shared-store and installation locks remain separate.
Old `skill-updates` and `artifact-versions` per-worktree lock files under
`<git-common-dir>/ceratops/locks/` await one-time retirement at the next authorized
deployment after old invocations stop. Files still in use are retained and
reported; saved requests and unrelated locks are untouched.

### Complete failure details

Add `--report-directory TASK_TEMP` to `ship-repository.py`. The direct
`ShipOptions` field is `report_directory`. The lower-level
`python -m github_pr_workflow ship` parser accepts the same flag; that CLI
adapter now lives in `github_pr_workflow/ship_pull_request.py`.
TASK_TEMP is `<repo-parent>/tmp/<repo-name>/<calling-worktree-name>/`.
The writer chooses `_operation-reports/ship/failures.json` beneath it; the
lower-level GitHub Ship uses the same `ship` directory for the same task.
A composed Ship uses the same Ship directory for that task. Cleanup stays inside
`_operation-reports`.

Direct workflow calls and both operation execution functions forward TASK_TEMP.
`command.py` atomically writes complete secret-redacted diagnostics
before returning a short error and `diagnostic_output`, with references to
existing successful test/build result files. It references a complete child
report unchanged instead of copying it; the child helper retains deletion
authority. No report path or a failed write means the full error stays in the
response. Report-enabled commands flush observational phase JSON lines to stdout
before the terminal result; those events are not completed outcomes.

The requesting workflow decides when matching results resolve every reported
failure, then asks the writing helper to remove that exact managed file after
commands stop. Tests passing can resolve their report while Ship still has work
left. Partial success and same-work replacement preserve unresolved failures.
Restart, phase advance and unlock do not delete reports. Cleanup excludes
successful/mixed results, receipts, required acceptance logs, other actions'
files and unmanaged retained reports. 4B connects successful commands, exact
reused checks and saved delivery results to this cleanup without repeating work.
Ship also clears the matching repository/PR's CI failure after its existing
checks pass and the concurrent waits stop, even if review needs attention.
The check-waiting code lives in `github_pr_workflow/wait_pr_checks.py`; its polling
and gate policy are unchanged. The helper compares command/check IDs, not error
messages. Partial success rewrites the same report with remaining failures;
cleanup trouble accompanies the success as `report_cleanup_error`.
6D connects test-runner report cleanup, and 20C/21 connect explicit request
abandonment/replacement and worktree removal. No scheduled cleanup or high-level
failed receipt is added.

### Inputs To Capture

Ship waits inside Python for up to 60 seconds for the release lock, then runs
normal preconditions after acquisition. A timeout returns elapsed waiting and
the current operation/chat/PID, or `owner unknown`, in the existing command result.
Owner diagnostics do not replace interrupted-operation recovery requirements.

- Repository checkout, release branch, base branch, remote, merge
  method,
  and optional PR `--title`/`--body` overrides.
- New PRs derive omitted metadata from the staged commits relative to the base.
  Preserve supplied fields exactly and existing PR fields without overrides.
- Whether the head is reusable after merge.
- Optional SDLC path and ordered complete YAML locations for installation.
  Ship uses the GitHub checks required for the PR. Local source checks run
  during Promote.

## Constraints

### Boundaries

- Ship the clean `release/local` branch. Git also requires the `refs/heads/release`
  name to be free so that it can store `refs/heads/release/local`.
- If GitHub requests a correction, include it on `release/local` and retry
  with that branch's new tip. Promote integrates corrections made in task branches.
- Keep standalone merge behavior under `merge-pr`; its admin choice is
  unchanged.

### Workflow

1. Run the complete ship helper once inside the global OUT-11
   `functions.exec` pattern; keep unchanged gate waits inside that call and
   treat terminal JSON as the complete decision payload. CI blockers must name
   the exact head and failed check plus available run, job, URL, and compact log
   evidence; review blockers must include body, location, thread ID, and top
   comment database ID. After fixing review findings, rerun the complete ship
   helper with `--review-replies-request REQUEST`. Its closed
   `ceratops-review-thread-replies.v1` request binds repository, PR, head,
   thread and top-comment identities to prepared replies; the helper pushes the
   exact head and addresses the requested threads. GitHub records posted replies
   and resolved threads. The helper removes the consumed request.
2. A release already in the default branch goes straight to merged PR lookup
   and local synchronization. Otherwise, combine missing authorized history in
   the existing promotion task. Only standalone Ship creates or reuses
   `<repo-parent>/worktrees/<repo-name>/ship-release` on `codex/ship-release`,
   and only when preparation is needed. Preserve work on conflict or interruption.
   Ship retires the worktree with other merged work after synchronization.
   After promotion, fetch both branches again. Publish the accepted tip when
   the task and local release still match it and it contains both remote tips.
   Reuse unchanged results when new remote commits require more preparation.
   Reuse an open PR for this release or open one. Read its current checks.
3. Use the selected release commit for the PR. Prepare any requested Install
   declarations before opening it.
4. (D) The delegated GitHub workflow must resolve exact-head gates with bounded,
   shell-safe evidence. A confirmed Actions outage must stop shipping with
   `external_service_outage`; gates are never bypassed.
   GitHub reads that fail with HTTP 502, 503, or 504 retry once after ten
   seconds. PR creation uses the same delay and retries only after a fresh
   lookup confirms the intended PR is absent.
5. After the gates pass, compare both live remote tips with the prepared
   base and the published release. A change returns to the same preparation
   loop. Merge only the exact PR head.
   The shared merge command supplies the approved head to `gh pr merge --admin`.
6. After merge, Ship fast-forwards local main to GitHub's main. If a checkout
   already uses main, Ship updates it there. Otherwise it advances the branch
   before switching to it. Staged or unstaged edits to tracked files block the
   update. Where the merged main introduces a tracked file, its contents replace
   any untracked or ignored file in its way. Other local files stay in place.
   When Ship also aligns a separate integration checkout, a local file that
   would be overwritten there still blocks that update.
7. After synchronization and any requested installation, Ship runs the same Git-based
   retirement as standalone cleanup while holding the release lock. It fetches the
   remote's advertised default branch. Every local branch qualifies by its exact
   current tip, including branches shipped earlier, branches without a checkout
   and branches integrated directly. Primary, default, release and explicitly
   protected branches are kept. Cleanup preserves dirty, locked, unavailable
   and in-use worktrees and reports branches that advance. An interrupted local
   removal can resume after a completed merge using the ordinary Ship command.
   After removing a worktree, cleanup removes its immediate parent if the folder
   is empty and its name matches the project. The shared worktrees folder stays.
   Cleanup removes a worktree’s local check results only when their stored owner
   matches the missing checkout and Git no longer registers it. An unreadable or
   mismatched owner is reported for review. Accepted results stay with their build.
   For an independent preview use `uv run --no-project --python "PYTHON_RUNTIME"
   python "SKILL_ROOT/scripts/retire_shipped_work.py" --repo-root REPO cleanup`.
   Add `--apply` to remove the eligible work. The default remote is `origin`.
8. After each declared deployment operation succeeds,
   the helper checkpoints its result independently against the exact target,
   ordered position, operation ID, and resolved contract before continuing. A
   retry reuses the completed ordered prefix while later work remains pending
   and removes all operation checkpoints only after cleanup succeeds. Every
   terminal blocker after remote mutation returns
   the phases proven complete, the exact remaining phase, and a structured
   `resume_action` containing the owning ship helper's argv and working
   directory; consumed review-reply input is excluded. A deployment failure
   blocks finalization.
   Terminal success also removes every exact helper-owned atomic-write `.tmp`
   sibling for completed removal and delivery records; it
   never scans for or removes unrelated temporary files.
   Every selected operation must remain retry-safe across interruption.
9. Use returned advisory handoffs for requested domain work against synchronized
   main. They neither invoke another skill automatically nor require a receipt;
   do not infer completed validation, deployment or publication from the hint.

## Done When

### Completion Gate

- GitHub merged the selected release commit, local branches were synchronized
  and explicitly requested installations finished.
- Ship considered local branches against the freshly fetched GitHub default branch.
- Dirty, unavailable, or advanced work, locked worktrees, and protected checkouts
  or branches were retained with reasons.
- The freshly fetched GitHub default branch contains the exact tip of each
  retired branch. Each retired checkout was clean and available.

### Output Contract

Report only:

- PR URL and merge outcome
- synchronized main and requested local deployment outcome
- cleanup outcome for local branches, reasons and paths for preserved worktrees,
  and recovery data
  for terminal post-mutation blockers
