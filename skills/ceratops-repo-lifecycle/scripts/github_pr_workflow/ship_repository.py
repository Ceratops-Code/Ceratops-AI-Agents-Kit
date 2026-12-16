"""Publish the selected release through GitHub, synchronize, and retire shipped work."""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import pathlib
import subprocess
import sys
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from typing import Any

import git_branch_operations as git_branches
from git_branch_operations import PromotionError
from repository_operation import (
    FAILED_STATUSES,
    OperationError,
    OperationRequest,
    execute_prepared_operations,
    operation_category,
    parse_parameters,
    prepare_operations,
    remove_operation_failures,
    repository_commit,
    require_clean_commit,
)
from retire_shipped_work import retire_shipped_work
from sdlc_results import _result_git

from github_pr_workflow import ship as github_ship
from github_pr_workflow.command import (
    CommandError,
    _publish_report_cleanup_errors,
    capture_failure_report,
    describe_command_failure,
    operation_report_directory,
    operation_report_root,
    project_task_temp_root,
    release_write_context,
    remove_resolved_failures,
    report_phase,
    sanitize_for_output,
    write_operation_report,
)

SCRIPT_ROOT = pathlib.Path(__file__).resolve().parents[1]
DEFAULT_SDLC_CONTRACT = pathlib.Path(".ceratops/sdlc/sdlc.yml")
RELEASE_BRANCH = "release/local"


@dataclass
class ShipOptions:
    """Inputs shared by direct callers and the public command-line adapter.

    Direct callers name the repository and release branch explicitly. Only the
    CLI supplies its historical current-directory default for --repo-root.
    """

    repo_root: pathlib.Path
    head_branch: str
    repo: str | None = None
    base_branch: str = "main"
    remote_name: str = "origin"
    commit: str | None = None
    title: str | None = None
    body: str | None = None
    merge_method: str = "merge"
    delete_branch: bool = False
    reusable_head: bool = False
    sdlc_contract: pathlib.Path = DEFAULT_SDLC_CONTRACT
    deploy_operation: list[str] | None = None
    ci_wait_seconds: int = 1800
    review_wait_seconds: int = 260
    review_replies_request: pathlib.Path | None = None
    interval_seconds: int = 10
    confirm_previous_commands_stopped: bool = False
    report_directory: pathlib.Path | None = None
    diagnostic_owner: tuple[pathlib.Path, str] | None = None
    prepared_remote_heads: dict[str, str | None] | None = None
    include_unpublished_release: list[str] | None = None
    parameter: list[str] | None = None
    command_arguments: list[str] | None = None
    version_choices: dict[str, Any] | None = None
    version_source_commit: str | None = None
    check_answers: dict[str, Any] | None = None
    # A composed Promote times installation separately from remote CI and merge.
    deployment_timer: Callable[[], AbstractContextManager[None]] | None = None


class RepositoryShipError(RuntimeError):
    """Raised when a delegated lifecycle phase does not complete."""

    def __init__(
        self,
        message: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.payload = {"status": "error", "message": message, **(payload or {})}


def _local_branch_exists(repo_root: pathlib.Path, branch: str) -> bool:
    """Return whether one exact local branch exists, rejecting Git failures."""

    result = subprocess.run(
        ["git", "-C", str(repo_root), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode not in {0, 1}:
        raise RepositoryShipError(f"Could not inspect local branch: {branch}")
    return result.returncode == 0


def _operation_ids(value: object, category: str) -> list[str]:
    """Require complete YAML locations; omitted mutation selections do no work."""

    selected = [] if value is None else value
    if not isinstance(selected, list):
        raise RepositoryShipError("SDLC operations must be an ordered list.")
    for operation in selected:
        if operation_category(operation) != category:
            raise RepositoryShipError(f"Expected {category} operation: {operation}")
    return list(selected)


def _no_op_operations(
    operations: list[str],
    reason: str,
) -> dict[str, Any]:
    """Return one compact successful batch for an absent default contract."""

    return {
        "status": "completed",
        "completed_operations": operations,
        "pending_operations": [],
        "results": [
            {
                "status": "no_op",
                "configured": False,
                "operation": operation,
                "steps": [],
                "reason": reason,
            }
            for operation in operations
        ],
    }


def _prepare_operation_batch(
    *,
    repo_root: pathlib.Path,
    contract: pathlib.Path,
    operations: list[str],
    parameter: list[str] | None,
) -> dict[str, OperationRequest]:
    """Bind each installer's declared arguments before GitHub and reuse them after sync."""
    try:
        values = parse_parameters(parameter or [])
        prepared = prepare_operations(
            repo_root, [OperationRequest(name, parameters_if_declared=values)
                        for name in dict.fromkeys(operations)], contract, defer_install_inputs=True,
        )
        return {item.operation: OperationRequest(item.operation, parameters=dict(item.parameters))
                for item in prepared}
    except OperationError as exc:
        raise RepositoryShipError(str(exc), {"phase": "operation_preparation", "remote_mutation": False}) from exc


def _operation_checkpoint_directory(repo_root: pathlib.Path) -> pathlib.Path:
    """Return the repository-owned directory for completed operations."""

    result = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    lines = result.stdout.strip().splitlines()
    if result.returncode or not lines:
        raise RepositoryShipError("Could not resolve the repository Git directory.")
    common_dir = pathlib.Path(lines[0])
    if not common_dir.is_absolute():
        common_dir = repo_root / common_dir
    return common_dir.resolve() / "ceratops" / "repository-lifecycle" / "operations"


def _operation_checkpoint_path(
    repo_root: pathlib.Path,
    target_commit: str,
    phase: str,
    operation: str,
    position: int,
) -> pathlib.Path:
    """Return one exact-target, phase, and operation checkpoint path."""

    phase_names = {
        "deployment": "deployment",
    }
    try:
        phase_name = phase_names[phase]
    except KeyError as exc:
        raise RepositoryShipError(f"Unknown checkpoint phase: {phase}") from exc
    operation_category(operation)
    if position < 1:
        raise RepositoryShipError("Operation checkpoint position must be positive.")
    normalized_commit = target_commit.lower()
    if github_ship.FULL_SHA_RE.fullmatch(normalized_commit) is None:
        raise RepositoryShipError("Operation checkpoint requires a full commit SHA.")
    return (
        _operation_checkpoint_directory(repo_root)
        / f"{normalized_commit}.{phase_name}.{position:03d}-{operation}.json"
    )


def _operation_checkpoint_temporary_path(path: pathlib.Path) -> pathlib.Path:
    """Return one exact helper-owned atomic operation-checkpoint sibling."""

    return path.with_suffix(path.suffix + ".tmp")


def _remove_completed_operation_checkpoint(path: pathlib.Path) -> None:
    """Remove completed operation state and only its atomic-write sibling."""

    temporary = _operation_checkpoint_temporary_path(path)
    try:
        temporary.unlink(missing_ok=True)
        path.unlink(missing_ok=True)
    except OSError as exc:
        raise RepositoryShipError(
            f"Could not remove completed operation checkpoint {path}: {exc}"
        ) from exc
    if (
        temporary.exists()
        or temporary.is_symlink()
        or path.exists()
        or path.is_symlink()
    ):
        raise RepositoryShipError(
            f"Completed operation checkpoint cleanup left an artifact: {path}"
        )


def _operation_identity(
    repo_root: pathlib.Path,
    *,
    phase: str,
    target_branch: str,
    target_commit: str,
    synchronized_commit: str,
    contract: pathlib.Path,
    operation: str,
    position: int,
    request: OperationRequest,
) -> dict[str, object]:
    """Bind reusable phase evidence to one exact synchronized release."""

    resolved_contract = (
        contract if contract.is_absolute() else repo_root / contract
    ).resolve(strict=True)
    identity: dict[str, object] = {
        "version": 2,
        "phase": phase,
        "target_branch": target_branch,
        "target_commit": target_commit,
        "synchronized_commit": synchronized_commit,
        "contract": str(resolved_contract),
        "operation": operation,
        "position": position,
    }
    # A different destination or version is a different install, even at the
    # same release. Parameterless installs keep their original identity.
    if request.parameters:
        encoded = json.dumps(dict(request.parameters), sort_keys=True).encode()
        identity["parameter_digest"] = hashlib.sha256(encoded).hexdigest()
    return identity


def _read_operation_checkpoint(
    path: pathlib.Path,
    identity: dict[str, object],
) -> dict[str, Any] | None:
    """Reuse only structurally valid evidence for the exact current phase."""

    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RepositoryShipError(
            f"Could not read operation checkpoint {path}: {exc}"
        ) from exc
    if (
        not isinstance(value, dict)
        or set(value) - {"parameter_digest"} != {*identity, "result"} - {"parameter_digest"}
        or value.get("version") != 2
        or any(
            not isinstance(value.get(key), str)
            for key in (
                "phase",
                "target_branch",
                "target_commit",
                "synchronized_commit",
                "contract",
                "operation",
            )
        )
        or not isinstance(value.get("position"), int)
        or not isinstance(value.get("result"), dict)
    ):
        raise RepositoryShipError("Operation checkpoint has invalid structure.")
    if value.get("parameter_digest") != identity.get("parameter_digest") or any(
        value.get(key) != expected for key, expected in identity.items()
    ):
        return None
    return dict(value["result"])


def _write_operation_checkpoint(
    path: pathlib.Path,
    identity: dict[str, object],
    result: dict[str, Any],
) -> None:
    """Atomically persist one completed phase before later side effects."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = _operation_checkpoint_temporary_path(path)
    temporary.write_text(
        json.dumps(
            {**identity, "result": result},
            separators=(",", ":"),
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _completed_operation_batch(
    operations: list[str],
    results: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build one compact terminal result for an ordered operation phase."""

    return {
        "status": "completed",
        "completed_operations": operations,
        "pending_operations": [],
        "results": results,
    }


def _checkpointed_operation_batch(
    *,
    repo_root: pathlib.Path,
    contract: pathlib.Path,
    operations: list[str],
    requests: dict[str, OperationRequest],
    phase: str,
    target_branch: str,
    target_commit: str,
    synchronized_commit: str,
    report_directory: pathlib.Path | None = None,
    diagnostic_owner: tuple[pathlib.Path, str] | None = None,
) -> tuple[int, dict[str, Any], list[pathlib.Path]]:
    """Resume one ordered phase and checkpoint each completed operation."""

    report_phase(phase, enabled=report_directory is not None)
    checkpoints: list[pathlib.Path] = []
    identities: list[dict[str, object]] = []
    completed_results: list[dict[str, Any]] = []
    first_pending = len(operations)
    for position, operation in enumerate(operations, start=1):
        checkpoint = _operation_checkpoint_path(
            repo_root,
            target_commit,
            phase,
            operation,
            position,
        )
        identity = _operation_identity(
            repo_root,
            phase=phase,
            target_branch=target_branch,
            target_commit=target_commit,
            synchronized_commit=synchronized_commit,
            contract=contract,
            operation=operation,
            position=position,
            request=requests[operation],
        )
        checkpoints.append(checkpoint)
        identities.append(identity)
        result = _read_operation_checkpoint(checkpoint, identity)
        if result is None:
            first_pending = min(first_pending, position - 1)
        elif first_pending != len(operations):
            raise RepositoryShipError(
                "Operation checkpoints must form one completed ordered prefix."
            )
        else:
            completed_results.append(result)
            remove_operation_failures(
                result, report_directory=report_directory,
                diagnostic_owner=diagnostic_owner or (repo_root, "ship"),
            )

    if first_pending == len(operations):
        return 0, _completed_operation_batch(operations, completed_results), checkpoints

    try:
        pending = operations[first_pending:]
        require_clean_commit(repo_root, synchronized_commit)
        for offset, operation in enumerate(pending):
            batch = execute_prepared_operations(
                prepare_operations(repo_root, [requests[operation]], contract),
                report_directory=report_directory, diagnostic_owner=diagnostic_owner,
                successful_results=completed_results,
            )
            if batch["status"] in FAILED_STATUSES:
                return 1, {**batch, "completed_operations": operations[:first_pending + offset],
                           "pending_operations": operations[first_pending + offset:]}, checkpoints
            result = next(item for item in batch["results"] if item["operation"] == operation)
            index = first_pending + offset
            if result["status"] in FAILED_STATUSES:
                return 1, {
                    **result, "completed_operations": operations[:index],
                    "pending_operations": operations[index:],
                    "results": [*completed_results, result],
                }, checkpoints
            # Persist before the next side effect, not after the entire batch returns.
            _write_operation_checkpoint(checkpoints[index], identities[index], result)
            completed_results.append(result)
            require_clean_commit(repo_root, synchronized_commit)
        return 0, _completed_operation_batch(operations, completed_results), checkpoints
    except (OperationError, OSError, ValueError) as exc:
        # Keep post-remote failure and completed-operation recovery visible.
        return 1, {
            "status": "state_changed" if isinstance(exc, OperationError) else "operation_failed",
            "message": str(exc)[:4096],
            "commit": synchronized_commit,
            "completed_operations": operations[:len(completed_results)],
            "pending_operations": operations[len(completed_results):],
            "results": completed_results,
        }, checkpoints


def _call_github_ship(
    args: ShipOptions,
    repo_root: pathlib.Path,
    target_commit: str | None,
) -> dict[str, Any]:
    """Call the GitHub workflow directly with the same options as the CLI."""
    request = argparse.Namespace(**{key: value for key, value in vars(args).items() if key != "deployment_timer"})
    request.repo_root = repo_root
    request.commit = target_commit
    request.require_base_in_source = True
    try:
        if request.prepared_remote_heads is not None:
            return github_ship.ship(request)
        # Import the sibling entry point in-process so preparation and the GitHub
        # transaction share the release lock, even when Ship is called directly.
        promotion = importlib.import_module("promote-repository")
        request.commit = github_ship._resolve_commit(request, repo_root)
        request.pinned_commit = args.commit is not None
        # Reuse the promotion defaults and all shared answers without reparsing
        # the caller's command line or inventing a source branch for a normal Ship.
        inputs = argparse.Namespace(**vars(request))
        inputs.release_branch = args.head_branch
        inputs.main_branch = args.base_branch
        inputs.prepare_release_only = False
        inputs.run_operation = inputs.validation_operation = None
        result = promotion.promote(inputs, ship_request=request)
        if result.get("status") in {"shipped", "already_shipped"}:
            if result.get("commit") != request.commit:
                raise RepositoryShipError("GitHub did not ship the selected release commit.")
            result["prepared_commit"] = request.commit
        return result
    except github_ship.wait_pr_checks.ShipBlocked as exc:
        raise RepositoryShipError(str(exc), describe_command_failure(exc)) from exc
    except (
        CommandError, github_ship.ShipError, github_ship.ensure_pr.EnsurePrError,
        github_ship.merge.WorkflowError, github_ship.sync.SyncError,
        github_ship.readiness.CommandError, github_ship.codex_review.CommandError,
        OperationError, OSError, ValueError,
    ) as exc:
        payload = describe_command_failure(exc)
        raise RepositoryShipError(str(exc), payload) from exc


def _resume_ship_command(
    args: ShipOptions,
    repo_root: pathlib.Path,
    target_commit: str,
) -> list[str]:
    """Return the exact idempotent owner command for post-mutation recovery.

    Rerunning Ship also finishes local synchronization and deployment checkpoint
    cleanup. Use the same operation inputs and omit the consumed review reply.
    """

    command = [
        sys.executable,
        str(SCRIPT_ROOT / "ship-repository.py"),
        "--repo-root",
        str(repo_root),
    ]
    if args.repo:
        command.extend(("--repo", args.repo))
    command.extend(
        (
            "--head-branch",
            args.head_branch,
            "--base-branch",
            args.base_branch,
            "--remote-name",
            args.remote_name,
            "--commit",
            target_commit,
            "--merge-method",
            args.merge_method,
            "--sdlc-contract",
            str(args.sdlc_contract),
            "--ci-wait-seconds",
            str(args.ci_wait_seconds),
            "--review-wait-seconds",
            str(args.review_wait_seconds),
            "--interval-seconds",
            str(args.interval_seconds),
        )
    )
    for operation in _operation_ids(args.deploy_operation, "deploy-local"):
        command.extend(("--deploy-operation", operation))
    for parameter in args.parameter or ():
        command.extend(("--parameter", parameter))
    if args.delete_branch:
        command.append("--delete-branch")
    if args.reusable_head:
        command.append("--reusable-head")
    if report_directory := getattr(args, "report_directory", None):
        command.extend(("--report-directory", str(report_directory)))
    if owner := getattr(args, "diagnostic_owner", None):
        command.extend(("--diagnostic-repo-root", str(owner[0]), "--diagnostic-action", owner[1]))
    return command


def _phase_recovery(
    args: ShipOptions,
    *,
    repo_root: pathlib.Path,
    shipped: dict[str, Any],
    target_commit: str,
    synchronized_head: str,
    remaining: str,
    deployment: dict[str, Any] | None = None,
) -> dict[str, object]:
    """Describe proven phases, operation IDs, and one exact resume action."""

    completed: dict[str, object] = {
        "merge": {
            "status": shipped["status"],
            "pr": shipped.get("pr"),
            "commit": shipped.get("merge_commit"),
        },
        "synchronization": {
            "status": "completed",
            "commit": synchronized_head,
        },
    }
    if deployment is not None and deployment.get("status") == "completed":
        completed["deployment"] = deployment
    completed_operations: list[dict[str, object]] = []
    pending_operations: list[dict[str, object]] = []
    completed_count = len(deployment.get("completed_operations", [])) if deployment else 0
    for position, operation in enumerate(_operation_ids(args.deploy_operation, "deploy-local"), start=1):
        target = completed_operations if position <= completed_count else pending_operations
        target.append({"operation": operation, "position": position})
    return {
        "completed": completed,
        "remaining": remaining,
        "operation_ledger": {
            "completed": completed_operations,
            "pending": pending_operations,
        },
        "resume_action": {
            "cwd": str(repo_root),
            "argv": _resume_ship_command(args, repo_root, target_commit),
        },
    }


def ship_repository(args: ShipOptions) -> dict[str, object]:
    """Hold the release lock through this complete synchronous Ship invocation."""
    repo_root = args.repo_root.expanduser().resolve(strict=True)
    if args.head_branch != RELEASE_BRANCH:
        raise RepositoryShipError(f"Head branch must be {RELEASE_BRANCH}.")
    if args.merge_method != "merge":
        raise RepositoryShipError("Ship must preserve the release commit in main's history.")
    # Moving this process cannot release its parent shell's directory handle.
    # Reject the unsafe caller before any shipping or deployment phase starts.
    if pathlib.Path.cwd().resolve().is_relative_to(SCRIPT_ROOT.parent):
        raise RepositoryShipError(
            "Run ship-repository.py from the target repository directory "
            f"{repo_root} so deployment can replace the installed skill."
        )
    owner_root, action = getattr(args, "diagnostic_owner", None) or (repo_root, "ship")
    report_directory = getattr(args, "report_directory", None)
    cleanup_root, report_task = owner_root, report_directory
    report_roots = None
    cleanup_warnings: dict[str, Any] = {}
    if action == "ship":
        # Retirement can remove the task checkout. On retry, Ship still knows
        # the primary checkout and the name of the task whose report it owns.
        try:
            cleanup_root = operation_report_root(owner_root if owner_root.is_dir() else repo_root)
            report_roots = cleanup_root, project_task_temp_root(cleanup_root)
            report_task = operation_report_directory(
                report_directory, owner_root, action, project_roots=report_roots,
            ).parents[1]
        except (OSError, ValueError, CommandError) as exc:
            _publish_report_cleanup_errors(
                cleanup_warnings, {str(report_directory or owner_root): sanitize_for_output(str(exc))},
            )
        else:
            if report_directory is not None:
                report_directory, owner_root = report_task, cleanup_root
    with release_write_context(
        args.repo_root,
        operation="Ship", wait_seconds=60,
        confirm_stopped=getattr(args, "confirm_previous_commands_stopped", False),
    ), capture_failure_report(
        report_directory, repo_root=owner_root, action=action,
        failure_id="ship_repository",
    ):
        try:
            repo_root = args.repo_root.expanduser().resolve(strict=True)
            if _local_branch_exists(repo_root, "release"):
                raise RepositoryShipError(
                    "refs/heads/release blocks the required release/local branch namespace."
                )
            requested_commit = args.commit
            release_commit = None
            current_branch = _result_git(repo_root, "branch", "--show-current").decode().strip()
            if current_branch == args.head_branch:
                release_commit = repository_commit(repo_root)
                requested_commit = requested_commit or release_commit
            deploy_operations = _operation_ids(args.deploy_operation, "deploy-local")
            install_requests = _prepare_operation_batch(
                repo_root=repo_root, contract=args.sdlc_contract, operations=deploy_operations,
                parameter=args.parameter,
            ) if deploy_operations else {}
            deployment: dict[str, Any] | None = (
                None if deploy_operations else _no_op_operations([], "not_selected")
            )
            if release_commit:
                if requested_commit == release_commit and git_branches._worktree_status(repo_root, repo_root):
                    # Finish only a checkout interrupted after our guarded ref update.
                    git_branches.fast_forward_branch(repo_root, release_commit, expected_old_commit=release_commit)
                require_clean_commit(repo_root, requested_commit or release_commit)
            shipped = _call_github_ship(args, repo_root, requested_commit)
            # A standalone preparation can advance the release. Its owner binds
            # this result to the exact accepted commit before returning it.
            requested_commit = shipped.pop("prepared_commit", requested_commit)
            if shipped.get("status") in {"release_preparation_required", "version_decision_required", "decision_required"}:
                return shipped
            if shipped.get("status") not in {"shipped", "already_shipped"}:
                raise RepositoryShipError("GitHub ship returned a non-terminal result.")
            target_commit = shipped.get("commit")
            synchronized_head = shipped.get("synchronized_head")
            if not isinstance(target_commit, str) or not isinstance(synchronized_head, str):
                raise RepositoryShipError("Shipping result lacks exact commit identity.")
            if (
                requested_commit is not None
                and target_commit.lower() != requested_commit.lower()
            ):
                raise RepositoryShipError(
                    "Shipping result does not match the selected release commit."
                )

            operation_checkpoints: list[pathlib.Path] = []
            if deployment is None:
                deployment_timer = getattr(args, "deployment_timer", None) or nullcontext
                with deployment_timer():
                    deploy_code, deployment, deployment_checkpoints = _checkpointed_operation_batch(
                        repo_root=repo_root,
                        contract=args.sdlc_contract,
                        operations=deploy_operations,
                        requests=install_requests,
                        phase="deployment",
                        target_branch=args.head_branch,
                        target_commit=target_commit,
                        synchronized_commit=synchronized_head,
                        report_directory=getattr(args, "report_directory", None),
                        diagnostic_owner=getattr(args, "diagnostic_owner", None) or (args.repo_root, "ship"),
                    )
                operation_checkpoints.extend(deployment_checkpoints)
                if deploy_code and (report_directory := getattr(args, "report_directory", None)) is not None:
                    try:
                        path = write_operation_report(report_directory, deployment, repo_root=owner_root, action=action)
                        if path is not None:
                            deployment["operation_report"] = str(path)
                    except (OSError, ValueError, CommandError) as exc:
                        deployment["report_write_error"] = str(exc)
                if deploy_code == 2:
                    return {**deployment, "phase": "deployment", "remote_mutation": True}
                if deploy_code:
                    raise RepositoryShipError(
                        str(deployment.get("message", "Deployment failed.")),
                        {
                            **deployment,
                            "phase": "deployment",
                            "remote_mutation": True,
                            **_phase_recovery(
                                args,
                                repo_root=repo_root,
                                shipped=shipped,
                                target_commit=target_commit,
                                synchronized_head=synchronized_head,
                                remaining="deployment",
                                deployment=deployment,
                            ),
                        },
                    )

            # The common retirement owner inspects the remote default branch
            # after synchronization, including work shipped on earlier runs.
            try:
                finalized = retire_shipped_work(
                    repo_root, remote_name=args.remote_name, apply=True,
                    protected_branches=(args.head_branch, args.base_branch),
                )
            except (OSError, ValueError, RuntimeError) as exc:
                finalized = describe_command_failure(exc)
            if finalized.get("status") != "completed":
                raise RepositoryShipError(
                    str(finalized.get("message") or finalized.get("errors") or "Shipped work cleanup failed."),
                    {
                        **finalized,
                        "phase": "finalization",
                        "repository": shipped.get("repository"),
                        "commit": target_commit,
                        "pr": shipped.get("pr"),
                        "url": shipped.get("url"),
                        "deployment": deployment,
                        "remote_mutation": True,
                        **_phase_recovery(
                            args,
                            repo_root=repo_root,
                            shipped=shipped,
                            target_commit=target_commit,
                            synchronized_head=synchronized_head,
                            remaining="finalization",
                            deployment=deployment,
                        ),
                    },
                )
            for checkpoint in operation_checkpoints:
                _remove_completed_operation_checkpoint(checkpoint)

            result: dict[str, Any] = {
                **cleanup_warnings,
                "status": shipped["status"],
                "repository": shipped.get("repository"),
                "commit": target_commit,
                "pr": shipped.get("pr"),
                "url": shipped.get("url"),
                "merge_commit": shipped.get("merge_commit"),
                "synchronized_head": synchronized_head,
                "deployment": deployment,
                "finalization": finalized,
                **({"incoming_release_commits": shipped["incoming_release_commits"]}
                   if shipped.get("incoming_release_commits") else {}),
            }
            if not cleanup_warnings:
                remove_resolved_failures(
                    result, report_directory=report_task, repo_root=cleanup_root,
                    action=action, resolved_failures=("ship_repository",), project_roots=report_roots,
                )
            return result
        except PromotionError as exc:
            raise RepositoryShipError(str(exc), exc.payload) from exc
