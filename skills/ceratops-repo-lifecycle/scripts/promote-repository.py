#!/usr/bin/env python3
"""Merge and check submitted task commits before advancing integ.

Promotion keeps original commits, protects the automatic attempt with the release
lock, and installs only after its guarded release update. A later installation or
reporting failure never rolls back an accepted release.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import time
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from functools import partial
from typing import Any, NamedTuple

import git_branch_operations as git_branches
from complete_artifact_builds import compose_check_summary
from execute_worktree_build import execute_build
from git_branch_operations import PromotionError, SourceState
from github_pr_workflow import ship_repository as repository_ship
from github_pr_workflow.command import (
    CommandError,
    capture_failure_report,
    describe_command_failure,
    release_write_context,
    remove_resolved_failures,
    report_phase,
    require_output,
    require_success,
    write_operation_report,
)
from repository_operation import (
    OperationError,
    OperationRequest,
    PreparedOperation,
    execute_prepared_operations,
    operation_category,
    parse_parameters,
    prepare_operations,
    require_clean_commit,
)
from retain_check_results import canonical
from sdlc_results import (
    CHECK_SUMMARY_BYTES,
    REPOSITORY_CHECK_SUMMARY_PATH,
    _build_blob,
    create_result_commit,
    parse_check_summary,
)

SCRIPT_ROOT = pathlib.Path(__file__).resolve().parent
RELEASE_BRANCH = "integ"
DEFAULT_SDLC_CONTRACT = pathlib.Path(".ceratops/sdlc/sdlc.yml")


class CompletedPromotion(NamedTuple):
    """Accepted release and its frozen installation selection, not a new request."""

    result: dict[str, object]
    repo_root: pathlib.Path
    operations: list[PreparedOperation]
    source_checks: dict[str, Any]


def _remap_repo_owned_path(
    path: pathlib.Path,
    *,
    requested_root: pathlib.Path,
    effective_root: pathlib.Path,
) -> pathlib.Path:
    """Keep a repo-relative target valid after linked-worktree routing.

    Callers may supply an absolute path inside the task worktree. Promotion
    executes against the primary checkout, so the same repository-owned target
    must be addressed at the corresponding relative path there. Paths outside
    the requested checkout retain their original identity.
    """

    expanded = path.expanduser()
    if not expanded.is_absolute():
        return expanded
    absolute = expanded.resolve()
    if requested_root == effective_root:
        return absolute
    try:
        relative = absolute.relative_to(requested_root)
    except ValueError:
        return absolute
    return effective_root / relative


def _operation_ids(value: object, category: str) -> list[str]:
    """Require explicit complete YAML locations in the lifecycle-owned category."""

    selected = [] if value is None else value
    if not isinstance(selected, list):
        raise PromotionError("SDLC operations must be an ordered list.")
    for operation in selected:
        if operation_category(operation) != category:
            raise PromotionError(f"Expected {category} operation: {operation}")
    return list(selected)


def _ship_after_promotion(
    args: argparse.Namespace,
    repo_root: pathlib.Path,
    *,
    target_commit: str,
    timings: dict[str, float] | None = None,
) -> dict[str, object]:
    """Ship the commit just promoted while the release lock is still held."""
    request = repository_ship.ShipOptions(
        repo_root=repo_root,
        prepared_remote_heads=getattr(args, "prepared_remote_heads", None),
        head_branch=args.release_branch,
        base_branch=args.main_branch,
        remote_name=args.remote_name,
        commit=target_commit,
        reusable_head=True,
        sdlc_contract=_remap_repo_owned_path(args.sdlc_contract, requested_root=args.repo_root, effective_root=repo_root),
        title=getattr(args, "title", None),
        body=getattr(args, "body", None),
        deploy_operation=_operation_ids(args.deploy_operation, "deploy-local"),
        parameter=getattr(args, "parameter", None),
        deployment_timer=partial(_timed_phase, timings, "deployment") if timings is not None and args.deploy_operation else None,
        report_directory=getattr(args, "report_directory", None),
        diagnostic_owner=(args.repo_root, "ship"),
    )
    # Keep the lock in this process while Ship removes the source worktree.
    caller_directory = pathlib.Path.cwd()
    try:
        os.chdir(repo_root)
        shipped = repository_ship.ship_repository(request)
    except (repository_ship.RepositoryShipError, CommandError, OperationError, OSError, ValueError) as exc:
        raise PromotionError(str(exc), {"phase": "shipping", **describe_command_failure(exc)}) from exc
    finally:
        if caller_directory != repo_root and caller_directory.is_dir():
            os.chdir(caller_directory)
    if shipped.get("status") in {"version_decision_required", "decision_required", "release_preparation_required"}:
        return shipped
    if shipped.get("status") == "pending_work":
        if not isinstance(shipped.get("findings"), list):
            raise PromotionError("Shipping returned an incomplete pending-work blocker.")
        return shipped
    if (
        shipped.get("status") not in {"shipped", "already_shipped"}
        or shipped.get("commit") != target_commit
        or not isinstance(shipped.get("synchronized_head"), str)
        or not isinstance(shipped.get("deployment"), dict)
        or "finalization" not in shipped
    ):
        raise PromotionError("Shipping returned an incomplete terminal result.")
    return shipped


def _promotion_inputs(args: argparse.Namespace) -> tuple[pathlib.Path, list[str], bool, dict[str, str]]:
    """Reject invalid argument combinations without starting a release operation."""
    requested_root = args.repo_root.expanduser().resolve(strict=True)
    if not requested_root.is_dir():
        raise PromotionError("Repository root is not a directory.")
    if args.release_branch != RELEASE_BRANCH:
        raise PromotionError(f"release_branch must be {RELEASE_BRANCH}.")
    branches = list(dict.fromkeys(args.source_branch or []))
    ship_after_promotion = bool(getattr(args, "ship_after_promotion", False))
    if not ship_after_promotion and (getattr(args, "reviewed_pr_commit", None) or getattr(args, "include_unpublished_release", None)):
        raise PromotionError("Publication inputs require --ship-after-promotion.")
    if not ship_after_promotion and any(
        getattr(args, field, None) is not None for field in ("title", "body")
    ):
        raise PromotionError("PR metadata requires --ship-after-promotion.")
    shipping_operations_selected = args.deploy_operation is not None
    if len(branches) != len(args.source_branch or []):
        raise PromotionError("Source branches must be unique.")
    if args.prepare_release_only:
        if args.parameter:
            raise PromotionError("--prepare-release-only runs no SDLC actions that can receive parameters.")
        if (
            branches
            or args.run_operation is not None
            or args.no_run_operation
            or ship_after_promotion
            or shipping_operations_selected
        ):
            raise PromotionError(
                "Prepare-only cannot select source branches or deployment."
            )
    else:
        if not branches:
            raise PromotionError("Promotion requires at least one source branch.")
        if ship_after_promotion and (
            args.run_operation is not None or args.no_run_operation
        ):
            raise PromotionError(
                "Ship-after-promotion is mutually exclusive with operation flags."
            )
        if shipping_operations_selected and not ship_after_promotion:
            raise PromotionError(
                "Shipping operation selections require --ship-after-promotion."
            )
        if (
            args.run_operation is None
            and not args.no_run_operation
            and not ship_after_promotion
        ):
            raise PromotionError("Promotion requires an explicit deployment choice.")
        if args.release_branch in branches or args.main_branch in branches:
            raise PromotionError("Source branches cannot be release or main.")
    _operation_ids(args.run_operation, "deploy-local")
    _operation_ids(args.validation_operation, "pre-build-checks")
    _operation_ids(args.deploy_operation, "deploy-local")
    parameters = parse_parameters(args.parameter or [])
    return requested_root, branches, ship_after_promotion, parameters


def promote(
    args: argparse.Namespace, *, timings: dict[str, float] | None = None,
    ship_request: argparse.Namespace | None = None,
) -> dict[str, object]:
    """Prepare the release under one lock, preserving an unchanged accepted tip.

    A standalone Ship enters with a selected local release and no task. A
    composed promotion enters with an existing task and no accepted candidate.
    """
    started = time.monotonic()
    standalone = ship_request is not None
    inputs: tuple[pathlib.Path, list[str], bool, dict[str, str]]
    if ship_request is not None:
        inputs = (args.repo_root.resolve(strict=True), [], True, parse_parameters(args.parameter or []))
    else:
        inputs = _promotion_inputs(args)
    timings = {} if timings is None else timings
    # Standalone Ship already owns the failure report for the whole operation.
    failures = nullcontext() if standalone else capture_failure_report(
        getattr(args, "report_directory", None), repo_root=args.repo_root, action="promote",
    )
    with release_write_context(
        args.repo_root, operation="promotion", wait_seconds=60,
        confirm_stopped=getattr(args, "confirm_previous_commands_stopped", False),
    ), _timed_phase(timings, "total", started=started), failures:
        requested_root, branches, ship_after_promotion, parameters = inputs
        args.repo_root = requested_root
        repo_root = git_branches._primary_checkout(requested_root)

        if args.prepare_release_only:
            current_branch = require_output(
                git_branches._git(repo_root, "branch", "--show-current"),
                cwd=repo_root,
            ).strip()
            if current_branch != args.main_branch:
                raise PromotionError(
                    f"Prepare-only requires branch {args.main_branch}, "
                    f"got {current_branch or 'detached HEAD'}."
                )
        if not args.prepare_release_only and not standalone:
            checked_out = require_output(git_branches._git(
                repo_root, "branch", "--show-current"), cwd=repo_root).strip()
            if checked_out in {args.main_branch, args.release_branch}:
                current = git_branches._branch_head(repo_root, checked_out)
                # The shared updater checks current Git/index/file state before
                # finishing an interrupted checkout; it never resets this ref.
                git_branches.fast_forward_branch(repo_root, current, expected_old_commit=current)
        if not standalone:
            git_branches._clean(repo_root, "before promotion")
        checkout_state = git_branches._preflight_release_checkout(
            repo_root,
            args.main_branch,
            args.release_branch,
        )
        participants: dict[str, SourceState] = {}
        resume_target = None
        task_branch = ""
        if not args.prepare_release_only and not standalone:
            if requested_root == repo_root:
                raise PromotionError("Promotion requires the promoting chat's task-worktree path.")
            task_branch = require_output(
                git_branches._git(requested_root, "branch", "--show-current"), cwd=requested_root).strip()
            if not task_branch or task_branch in {args.main_branch, args.release_branch}:
                raise PromotionError("Promotion requires a checked-out task branch.")
            participants, resume_target = git_branches._preflight_sources(
                repo_root, branches, task_branch=task_branch, release_head=checkout_state.release_head,
            )
            if participants[task_branch].worktree != requested_root:
                raise PromotionError("The promoting worktree changed before integration.")
        source_states = {name: participants[name] for name in branches}
        remote_main = f"refs/remotes/{args.remote_name}/{args.main_branch}"
        if checkout_state.release_head is None and not ship_after_promotion:
            # An offline local preview needs a fetched baseline only for its first batch.
            require_success(
                git_branches._git(repo_root, "remote", "get-url", args.remote_name),
                cwd=repo_root,
            )
            require_success(
                git_branches._git(repo_root, "fetch", "--prune", args.remote_name),
                cwd=repo_root,
            )
            if not git_branches._ref_exists(repo_root, remote_main):
                raise PromotionError(f"Remote main branch does not exist: {remote_main}")
        # Publication fetches and qualifies in the task worktree first. Even
        # the primary checkout can keep its current branch if there is a conflict.
        new_release = checkout_state.release_head is None and ship_after_promotion and not standalone
        if not ship_after_promotion:
            git_branches._prepare_release_checkout(repo_root, args.main_branch, args.release_branch, remote_main, checkout_state)
        if args.prepare_release_only:
            return {
                "status": "prepared",
                "release_branch": args.release_branch,
                "head": git_branches._branch_head(repo_root, args.release_branch),
            }

        task_root = requested_root
        contract = _remap_repo_owned_path(args.sdlc_contract, requested_root=requested_root, effective_root=task_root)
        for branch in branches:
            state = source_states[branch]
            if git_branches._branch_head(repo_root, branch) != state.head:
                raise PromotionError(f"Source branch changed before integration: {branch}")
        previous_results = ()
        release_start: str | None = None
        install_requests = [OperationRequest(name, parameters_if_declared=parameters) for name in (args.run_operation or [])]
        authorities = list(getattr(args, "include_unpublished_release", ()) or ())
        reviewed = list(getattr(args, "reviewed_pr_commit", ()) or ())
        if any(len(commit) != 40 or any(c not in "0123456789abcdefABCDEF" for c in commit) for commit in [*authorities, *reviewed]):
            raise PromotionError("Release authority requires the full commit of the incoming work.")
        reviewed_inputs = sorted({commit.lower() for commit in [*reviewed, *authorities]}) if reviewed else []
        incoming: list[str] = []
        accepted = ship_request.commit if ship_request is not None else None
        retry_heads: dict[str, str | None] | None = None
        retry_reason: dict[str, object] | None = None
        previous_acceptance: str | None = None
        branch_updates: list[dict[str, Any]] = []
        while True:
            if ship_after_promotion:
                require_success(git_branches._git(repo_root, "fetch", "--atomic", "--prune", args.remote_name,
                                f"+refs/heads/*:refs/remotes/{args.remote_name}/*"), cwd=repo_root)
                base = git_branches._branch_head(repo_root, remote_main)
            if release_start is None:
                # A new release starts at the main commit fetched for this candidate.
                # Subsequent attempts retain the head observed by the attempted update.
                observed_release = accepted or (base if new_release else git_branches._branch_head(repo_root, args.release_branch))
                release_start = observed_release
            if ship_after_promotion:
                remote_release = f"refs/remotes/{args.remote_name}/{args.release_branch}"
                staging = git_branches._branch_head(repo_root, remote_release) if git_branches._ref_exists(repo_root, remote_release) else None
                args.prepared_remote_heads = {args.main_branch: base, args.release_branch: staging}
                if retry_reason is not None and retry_heads == args.prepared_remote_heads:
                    # Do not re-push the same release to resolve stale PR state.
                    return retry_reason
                retry_reason = None
                shipped_already = accepted is not None and git_branches._is_ancestor(repo_root, accepted, base)
                if reviewed_inputs and observed_release != previous_acceptance:
                    # Bind a reviewed subset under the release lock, including
                    # any local ref that moved since the report or last attempt.
                    permitted = [base, *reviewed_inputs, *([previous_acceptance] if previous_acceptance else [])]
                    git_branches.require_authorized_release_history(
                        task_root, observed_release, permitted,
                    )
                    for state in source_states.values():
                        git_branches.require_authorized_release_history(task_root, state.head, [*permitted, observed_release])
                # An explicit staging selection may be newer than a fully shipped
                # local branch. A cleanup retry must never adopt that other work.
                if shipped_already and staging and authorities and not git_branches._is_ancestor(repo_root, staging, base):
                    shipped_already = False
                if staging and not shipped_already:
                    allowed = [observed_release, base, *(state.head for state in source_states.values()), *authorities, *reviewed]
                    git_branches.require_authorized_release_history(task_root, staging, allowed)
                    incoming.extend(require_output(git_branches._git(task_root, "rev-list", staging, "--not",
                                           observed_release, base), cwd=task_root).splitlines())
                if accepted is not None:
                    local_tip = git_branches._local_branch_head(repo_root, args.release_branch)
                    if local_tip != accepted and not (standalone and shipped_already):
                        raise PromotionError("Local release changed after selection. Retry with the current release.")
                    if task_branch and (git_branches._selected_worktree(repo_root, task_branch) != task_root
                                        or git_branches._branch_head(task_root, "HEAD") != accepted):
                        raise PromotionError("The promoting task changed after acceptance. Prepare its current tip.")
                    if shipped_already or (git_branches._is_ancestor(repo_root, base, accepted)
                                           and (not staging or git_branches._is_ancestor(repo_root, staging, accepted))):
                        if ship_request is None:
                            shipped = _ship_after_promotion(args, repo_root, target_commit=accepted, timings=timings)
                        else:
                            ship_request.commit = accepted
                            ship_request.prepared_remote_heads = args.prepared_remote_heads
                            shipped = repository_ship.github_ship.ship(ship_request)
                        if shipped.get("status") != "release_preparation_required":
                            if incoming:
                                shipped["incoming_release_commits"] = list(dict.fromkeys(incoming))
                            if branch_updates:
                                shipped["branch_updates"] = branch_updates
                            return shipped
                        retry_heads, retry_reason = args.prepared_remote_heads, shipped
                        continue
                    if ship_request is not None and ship_request.pinned_commit:
                        raise PromotionError("The pinned retry commit needs additional history. Start a fresh Ship to combine it.",
                                             {"status": "release_preparation_required", "commit": accepted,
                                              "message": "The exact retry commit cannot be replaced. Start a fresh Ship."})
                    if standalone and not task_branch:
                        if checkout_state.branch != args.release_branch or repo_root != requested_root:
                            raise PromotionError("Start Ship from the primary release checkout before combining changes.")
                        git_branches._clean(repo_root, "before preparing Ship")
                        task_branch = git_branches.SHIP_TASK_BRANCH
                        worktree = git_branches._selected_worktree(
                            repo_root, task_branch, task_start=accepted, authorized=(base, staging) if staging else (base,),
                        )
                        if worktree is None:
                            raise PromotionError("Ship could not obtain its integration worktree.")
                        task_root = worktree
                        participants[task_branch] = SourceState(git_branches._branch_head(task_root, "HEAD"), task_root)
                        contract = _remap_repo_owned_path(args.sdlc_contract, requested_root=repo_root, effective_root=task_root)
                    accepted = None
            if resume_target is not None:
                # Acceptance is durable in Git even when no result made it back
                # to the caller. Recreate only what the remaining actions need.
                target_commit, tested_commit = resume_target
                resume_target = None
                summary: dict[str, Any] = {"checks": []}
                if target_commit != tested_commit:
                    summary = parse_check_summary(_build_blob(
                        repo_root, target_commit, REPOSITORY_CHECK_SUMMARY_PATH, CHECK_SUMMARY_BYTES,
                    ))
                    if not summary["checks"] or any(
                        row.get("required", True) and row["status"] != "passed" for row in summary["checks"]
                    ):
                        raise PromotionError("The accepted results do not establish a completed promotion.")
                validation: dict[str, Any] = {
                    "status": "completed", "accepted_commit": tested_commit, "results": [],
                    "checks": [], "builds": [], "resumed": True,
                }
            else:
                git_branches.merge_release_into_task(task_root, observed_release)
                if ship_after_promotion:
                    if staging:
                        git_branches.merge_release_into_task(task_root, staging)
                    git_branches.merge_release_into_task(task_root, base)
                for state in source_states.values():
                    git_branches.merge_release_into_task(task_root, state.head)
                with _timed_phase(timings, "checks-and-builds", report_directory=getattr(args, "report_directory", None)):
                    validation = execute_build(
                        task_root, install_requests, contract, qualification_level="beta",
                        test_context={"trigger": "promotion", "branch": task_branch,
                                      "commit": git_branches._branch_head(task_root, task_branch)},
                        validation_operations=args.validation_operation, run_delivery=False,
                        successful_results=previous_results,
                        bundles=getattr(args, "bundle", ()) or (),
                        version_choices=getattr(args, "version_choices", None),
                        version_source_commit=getattr(args, "version_source_commit", None),
                        check_answers=getattr(args, "check_answers", None),
                        compare_builds_from=observed_release if not install_requests else None,
                        promotion_parameters=parameters, prepare_environment=ship_after_promotion,
                        deferred_installs=args.deploy_operation or (),
                        report_directory=getattr(args, "report_directory", None),
                        diagnostic_owner=(task_root, "promote"),
                    )
                if validation["status"] in {"version_decision_required", "decision_required"}:
                    command_arguments = getattr(args, "command_arguments", None)
                    if command_arguments is not None:
                        owner = "ship-repository.py" if standalone else "promote-repository.py"
                        command = [sys.executable, str(SCRIPT_ROOT / owner), *command_arguments]
                        if validation["status"] == "version_decision_required":
                            command.extend(["--version-source-commit", validation["source_commit"], "--version-choices",
                                            json.dumps(validation["answer_schema"]["version_choices"])])
                        else:
                            command.extend(["--check-answers", json.dumps({validation["decision_id"]: "<answer matching answer_schema>"})])
                        validation["next_command"] = command
                    return {**validation, "release_branch": args.release_branch,
                            "head": observed_release, "task_worktree": str(task_root),
                            "remote_mutation": False}
                if validation["status"] != "completed" or validation.get("deferred_handoffs"):
                    failed_commit = git_branches._branch_head(task_root, task_branch)
                    matching_sources = [name for name, state in source_states.items() if state.head == failed_commit]
                    raise PromotionError(validation.get("message", "Required checks or builds did not finish."), {
                        **validation, "phase": "promotion_checks", "release_branch": args.release_branch,
                        "head": observed_release, "remote_mutation": False,
                        "task_worktree": str(task_root),
                        "submitted_commits": {name: state.head for name, state in source_states.items()},
                        "correction_owner": "source_branch" if len(matching_sources) == 1 else "promoting_chat",
                        "correction_branch": matching_sources[0] if len(matching_sources) == 1 else None,
                    })
                tested_commit = validation["accepted_commit"]
                try:
                    require_clean_commit(task_root, tested_commit)
                except OperationError as exc:
                    raise PromotionError(str(exc), {
                        "status": "state_changed", "phase": "promotion_checks",
                        "tested_commit": tested_commit, "head": observed_release,
                        "task_worktree": str(task_root), "remote_mutation": False,
                    }) from exc
                summary = compose_check_summary(None, [
                    result["check_summary"] for result in validation.get("results", ())
                    if result.get("check_summary")
                ])
                target_commit = tested_commit
                if summary["checks"]:
                    target_commit = create_result_commit(
                        task_root, tested_commit, {REPOSITORY_CHECK_SUMMARY_PATH: canonical(summary)},
                        message="Record promotion check results",
                    )
                if ship_after_promotion:
                    checkout_state = git_branches._preflight_release_checkout(repo_root, args.main_branch, args.release_branch)
                    if checkout_state.release_head is None and not new_release:
                        raise PromotionError("The local release branch was removed during candidate checks.")
                    if checkout_state.release_head is not None and checkout_state.release_head != observed_release:
                        observed_release = checkout_state.release_head
                        new_release = False
                        previous_results = validation.get("results", ())
                        continue
                    git_branches._prepare_release_checkout(repo_root, args.main_branch, args.release_branch, base, checkout_state)
                    new_release = False
                try:
                    git_branches.fast_forward_branch(repo_root, target_commit, expected_old_commit=observed_release)
                except (PromotionError, CommandError):
                    current = git_branches._branch_head(repo_root, args.release_branch)
                    # Retry only an observed outside ref change. A completed update
                    # followed by checkout failure retains that effect and its cause.
                    if current in {observed_release, target_commit}:
                        raise
                    observed_release = current
                    previous_results = validation.get("results", ())
                    continue
            # Release acceptance and branch synchronization have different
            # failure boundaries. Keep the accepted tree even if B cannot move.
            branch_updates = [
                {"branch": name, "worktree": str(state.worktree) if state.worktree else None,
                 "before": state.head, "after": state.head, "status": "pending"}
                for name, state in participants.items()
            ]
            result: dict[str, object] = {
                "status": "ready",
                "release_branch": args.release_branch,
                "head": target_commit,
                "submitted_commits": {name: state.head for name, state in source_states.items()},
                "tested_commit": tested_commit, "accepted_commit": target_commit,
                "release_start": release_start,
                "merged_branches": branches,
                "branch_updates": branch_updates,
                "incoming_release_commits": list(dict.fromkeys(incoming)),
                "operations": None,
                "checks": validation.get("checks", []),
            }
            for index, update in enumerate(branch_updates):
                name = update["branch"]
                worktree_path = participants[name].worktree
                try:
                    current = git_branches._branch_head(repo_root, f"refs/heads/{name}")
                    update.update(before=current, after=current)
                    if not git_branches._is_ancestor(repo_root, participants[name].head, current):
                        raise PromotionError(f"Branch history changed during promotion: {name}")
                    after = git_branches.merge_release_into_task(
                        repo_root, target_commit, expected_branch=name,
                        participant=SourceState(current, worktree_path),
                    )
                    if (git_branches._local_branch_head(repo_root, name) != after
                            or git_branches._selected_worktree(repo_root, name) != worktree_path
                            or not git_branches._is_ancestor(repo_root, target_commit, after)):
                        raise PromotionError(f"Branch or checkout changed while updating {name}.")
                    update.update(after=after, status="updated" if current != after else "already_current")
                except (PromotionError, CommandError, OSError, git_branches.SyncError, git_branches.ShipError) as exc:
                    cause = describe_command_failure(exc)
                    message = f"Promotion succeeded. Could not finish updating {name}: {exc}"
                    update.update(after=git_branches._local_branch_head(repo_root, name),
                                  status="needs_attention", message=str(exc))
                    failure = {
                        **cause, "status": "branch_sync_incomplete", "phase": "branch_sync",
                        "message": message, "accepted_commit": target_commit, "tested_commit": tested_commit,
                        "release_branch": args.release_branch, "branch": name, "branch_updates": branch_updates,
                        "remaining_branches": [row["branch"] for row in branch_updates[index:]],
                        "remote_mutation": False, "deployment_started": False, "shipping_started": False,
                        "cause": cause,
                    }
                    if getattr(args, "command_arguments", None) is not None:
                        failure["next_command"] = [sys.executable, str(SCRIPT_ROOT / "promote-repository.py"),
                                                   *args.command_arguments]
                    raise PromotionError(message, failure) from exc
            if validation.get("resumed"):
                result["resumed"] = True
            if (ship_after_promotion or args.run_operation) and git_branches._branch_head(
                    repo_root, args.release_branch) != target_commit:
                raise PromotionError("The accepted branches are synchronized, but integ has since moved.", {
                    **result, "status": "state_changed", "phase": "branch_sync", "remote_mutation": False,
                    "message": "Select the current release explicitly before deploying or shipping.",
                })
            remove_resolved_failures(result, report_directory=getattr(args, "report_directory", None),
                                     repo_root=task_root, action="promote", action_finished=True)
            if ship_after_promotion:
                # Fetch again even when the checks did not create a result commit.
                accepted = previous_acceptance = observed_release = target_commit
                previous_results = validation.get("results", ())
                continue
            try:
                prepared_operations = prepare_operations(
                    repo_root, install_requests,
                    _remap_repo_owned_path(contract, requested_root=task_root, effective_root=repo_root),
                    context="skill", artifacts=validation.get("artifacts", {}),
                    accepted_builds=validation.get("accepted_builds", ()),
                    accepted_revision=target_commit if validation.get("resumed") else None,
                ) if args.run_operation else []
            except (OperationError, OSError, ValueError) as exc:
                raise PromotionError(str(exc), {
                    "status": "error", "phase": "deployment", "remote_mutation": False,
                    "promotion": result,
                    "operations": {"status": "error", "message": str(exc), "completed_operations": [],
                                   "pending_operations": list(args.run_operation or []), "results": []},
                }) from exc
            prepared_operations = [replace(item, qualification_level="beta") for item in prepared_operations
                                   if item.category in {"deploy-local", "publish", "verify-publish"}]
            validation_handoffs = validation.get("deferred_handoffs", [])
            if validation_handoffs:
                result["validation_handoffs"] = validation_handoffs
            if args.run_operation is not None:
                result = _deploy_completed_promotion(args, CompletedPromotion(result, repo_root, prepared_operations, validation), timings=timings)

            # Only this attempt knows which passes were reused. A suite with
            # children is a container, and a no-op has no passing result.
            passed = reused = sum(1 for row in summary["checks"]
                                  if row["status"] == "passed" and not row.get("children")) if validation.get("resumed") else 0
            builds = []
            for batch in validation.get("target_results", [validation]):
                checked_operations = {group["operation"] for group in batch.get("checks", ())}
                for item in batch.get("results", ()):
                    if item.get("operation") not in checked_operations or item["status"] != "completed":
                        continue
                    group_reused = item.get("check_decision") == "reused"
                    outcomes = item.get("check_summary", {}).get("checks")
                    if not outcomes:
                        outcomes = [item.get("check_outcome", {"status": "passed"})]
                    for outcome in outcomes:
                        if outcome["status"] == "passed" and not outcome.get("children"):
                            passed += 1
                            reused += bool(group_reused or outcome.get("reused"))
                no_ops = {item["operation"] for item in batch.get("results", ()) if item.get("status") == "no_op"}
                for build in batch.get("builds", ()):
                    operation = build["deliverable"] + ".actions.build"
                    builds.append({"deliverable": build["deliverable"], "target": build["target"],
                                   "decision": "no_op" if operation in no_ops else build["decision"]})
            result.update(check_totals={"passed": passed, "reused": reused}, builds=builds,
                          check_summary_path=REPOSITORY_CHECK_SUMMARY_PATH if summary["checks"] else None)
            return result


def _deploy_completed_promotion(
    args: argparse.Namespace, accepted: CompletedPromotion,
    *, timings: dict[str, float] | None = None,
) -> dict[str, object]:
    """Install the accepted commit once; failures retain completed promotion."""

    repo_root = accepted.repo_root
    target_commit = str(accepted.result["head"])
    prepared_operations = accepted.operations
    validation = accepted.source_checks
    validation_handoffs = accepted.result.get("validation_handoffs", [])
    timings = {} if timings is None else timings
    with _timed_phase(timings, "deployment", report_directory=getattr(args, "report_directory", None)):
        try:
            require_clean_commit(repo_root, target_commit)
            operations = execute_prepared_operations(
                prepared_operations, report_directory=getattr(args, "report_directory", None),
                diagnostic_owner=(args.repo_root, "deploy"), successful_results=validation.get("results", []),
            )
            if validation_handoffs:
                operations["validation_handoffs"] = validation_handoffs
        except (OperationError, OSError, ValueError) as exc:
            operations = describe_command_failure(exc)
    if operations["status"] != "completed":
        raise PromotionError(
            str(operations.get("message", "Deployment failed.")),
            {
                **operations,
                "phase": "deployment",
                "remote_mutation": False,
                "promotion": dict(accepted.result),
                "operations": operations,
            },
        )
    for operation_result in operations.get("results", []):
        if operation_result.get("status") not in {"completed", "no_op"} or (
            operation_result.get("handoff") and not operation_result.get("handoff_completed")
        ):
            raise PromotionError("Deployment operation did not complete.", {
                **operations, "phase": "deployment", "promotion": dict(accepted.result),
                "remote_mutation": False,
            })
    delivery_names = {item.operation for item in prepared_operations}
    operations["build_results"] = [*validation.get("results", []), *operations.get("build_results", []), *(
        item for item in operations.get("results", []) if item["operation"] not in delivery_names
    )]
    operations["results"] = [
        item for item in operations.get("results", []) if item["operation"] in delivery_names
    ]
    operations["completed_operations"] = [
        operation_result["operation"]
        for operation_result in operations.get("results", [])
    ]
    operations.pop("deferred_handoffs", None)

    try:
        git_branches._clean(repo_root, "before reporting ready state")
    except PromotionError as exc:
        raise PromotionError(str(exc), {
            **describe_command_failure(exc), "phase": "deployment",
            "promotion": dict(accepted.result), "operations": operations,
            "remote_mutation": False,
        }) from exc
    result = {**accepted.result, "operations": operations}
    if any(item.get("status") == "completed" for item in operations["results"]):
        remove_resolved_failures(result, report_directory=getattr(args, "report_directory", None),
                                repo_root=args.repo_root, action="deploy", action_finished=True)
    return result


@contextmanager
def _timed_phase(timings: dict[str, float], phase: str, *, report_directory=None,
                 started: float | None = None):
    """Record actual elapsed work even when a phase fails; never repeat it."""
    started = time.monotonic() if started is None else started
    if report_directory is not None:
        report_phase(phase, enabled=True)
    try:
        yield
    finally:
        timings[phase] = round(time.monotonic() - started, 6)


def build_parser(*, publication_parser: argparse.ArgumentParser | None = None) -> argparse.ArgumentParser:
    """Declare release preparation inputs once for the two public commands."""
    parser = publication_parser or argparse.ArgumentParser(
        description="Promote selected branches into a local release branch."
    )
    parser.add_argument("--include-unpublished-release", action="append", metavar="COMMIT",
                        help="Include this exact incoming release commit and its ancestry in publication.")
    parser.add_argument("--version-choices", type=json.loads)
    parser.add_argument("--check-answers", type=json.loads)
    parser.add_argument("--version-source-commit")
    parser.add_argument("--parameter", action="append",
                        help="Pass name=value to the builds, checks or installs that declare it. Repeat for other names.")
    if publication_parser is not None:
        return parser
    parser.add_argument("--repo-root", type=pathlib.Path, default=pathlib.Path.cwd())
    parser.add_argument("--source-branch", action="append")
    parser.add_argument("--reviewed-pr-commit", action="append", default=[], metavar="COMMIT",
                        help="Exact source commit selected in a dependency PR review.")
    parser.add_argument("--bundle", action="append")
    parser.add_argument("--report-directory", type=pathlib.Path,
                        help="Task temporary directory; the writer chooses files under _operation-reports/<operation>/.")
    parser.add_argument("--main-branch", default="main")
    parser.add_argument(
        "--release-branch",
        default=RELEASE_BRANCH,
        help="required local promotion branch: integ",
    )
    parser.add_argument("--remote-name", default="origin")
    parser.add_argument("--confirm-previous-commands-stopped", action="store_true",
                        help="Recover an unfinished release run after confirming its commands stopped.")
    parser.add_argument("--title", help="PR title override for composed shipping.")
    parser.add_argument("--body", help="PR body override for composed shipping.")
    parser.add_argument(
        "--prepare-release-only",
        action="store_true",
        help="Prepare the release branch from a clean main checkout and stop.",
    )
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument(
        "--run-operation",
        action="append",
        help="Complete deploy-local YAML location; repeat in order.",
    )
    operation.add_argument(
        "--no-run-operation",
        action="store_true",
        help="Promote without running a deployment operation.",
    )
    operation.add_argument(
        "--ship-after-promotion",
        action="store_true",
        help=(
            "Promote, then invoke terminal shipping with release publication "
            "and local deployment only after merge."
        ),
    )
    parser.add_argument(
        "--sdlc-contract",
        type=pathlib.Path,
        default=DEFAULT_SDLC_CONTRACT,
    )
    parser.add_argument(
        "--validation-operation",
        action="append",
        help="Validate YAML location; repeats replace repository check discovery.",
    )
    parser.add_argument(
        "--deploy-operation",
        action="append",
        help="Deploy-local YAML location for composed shipping; repeat in order.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run promotion and emit one compact result."""

    parser = build_parser()
    args = parser.parse_args(argv)
    args.command_arguments = argv if argv is not None else sys.argv[1:]
    started = time.monotonic()
    timings: dict[str, float] = {}
    failed = False
    try:
        result = promote(args, timings=timings)
        if result.get("status") == "ready":
            # Keep full operation records available to Python callers and on
            # failure. The terminal success message carries the outcomes only.
            result = {key: value for key, value in result.items() if key != "checks"}
            operations = result.get("operations")
            if isinstance(operations, dict):
                installations = []
                for item in operations["results"]:
                    installation = {key: item[key] for key in
                                    ("operation", "status", "no_op", "handoff", "handoff_completed") if key in item}
                    step_results = []
                    for step in item.get("step_results", ()):
                        receipt = step.get("result")
                        if isinstance(receipt, dict):
                            outcome = {key: receipt[key] for key in ("schema", "status") if key in receipt}
                            step_results.append({"step": step["step"], "result": outcome})
                    if step_results:
                        installation["step_results"] = step_results
                    installations.append(installation)
                result["operations"] = {
                    **{key: operations[key] for key in (
                        "status", "completed_operations", "pending_operations", "report_cleanup_error", "report_cleanup_errors"
                    ) if key in operations},
                    "results": installations,
                }
    except (
        CommandError,
        OperationError,
        PromotionError,
        OSError,
        ValueError,
        subprocess.SubprocessError,
    ) as exc:
        failed = True
        if getattr(exc, "release_not_started", False):
            args.report_directory = None
        result = (
            exc.payload
            if isinstance(exc, PromotionError) and exc.payload is not None
            else describe_command_failure(exc)
        )
    timings.setdefault("total", round(time.monotonic() - started, 6))
    result["timings_seconds"] = timings
    if failed and not (result.get("release_not_started") or result.get("operation_report") or result.get("report_write_error")):
        try:
            action = {"deployment": "deploy", "shipping": "ship"}.get(str(result.get("phase") or ""), "promote")
            report = write_operation_report(args.report_directory, result, repo_root=args.repo_root, action=action) if action != "ship" or args.report_directory is not None else None
            if report is not None:
                result["operation_report"] = str(report)
        except (OSError, ValueError, CommandError) as exc:
            result["report_write_error"] = str(exc)
    print(
        json.dumps(result, separators=(",", ":")),
        file=sys.stderr if failed else sys.stdout,
    )
    return 1 if failed else (2 if result.get("status") in {"pending_work", "version_decision_required", "decision_required"} else 0)


if __name__ == "__main__":
    raise SystemExit(main())
