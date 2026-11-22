"""Callable repository Ship: checks, GitHub delivery, selected operations and cleanup.

The GitHub helper retains ownership of publication, gates, exact-head merge,
and synchronization. This wrapper adds checkpointed remote release-publication
and local-deployment sections from the repository SDLC contract, plus the late
selected-work recheck and cleanup.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
from dataclasses import dataclass
from typing import Any

from ceratops_repo_compatibility_engine.sdlc_contract_validation import (
    operation_entries,
)
from complete_artifact_builds import compose_check_summary
from git_branch_operations import PromotionError, fast_forward_branch
from repository_operation import (
    FAILED_STATUSES,
    OperationError,
    OperationRequest,
    execute_build,
    execute_prepared_operations,
    operation_category,
    prepare_operations,
    read_repository_contract,
    remove_operation_failures,
    repository_commit,
    require_clean_commit,
)
from repository_operation import (
    validation_operations as resolve_validations,
)
from retain_check_results import canonical
from sdlc_results import (
    CHECK_SUMMARY_BYTES,
    SHIP_CHECK_SUMMARY_PATH,
    SHIP_CHECK_SUMMARY_SUBJECT,
    _result_git,
)

from github_pr_workflow import preserve_check_references
from github_pr_workflow import ship as github_ship
from github_pr_workflow.command import (
    CommandError,
    capture_failure_report,
    describe_command_failure,
    release_write_context,
    remove_resolved_failures,
    report_phase,
    run_command_for_json,
)

SCRIPT_ROOT = pathlib.Path(__file__).resolve().parents[1]
OPERATION_RUNNER = SCRIPT_ROOT / "repository_operation.py"
PENDING_MANAGER = SCRIPT_ROOT / "manage-pending-work.py"
SHIPPED_CLEANUP = SCRIPT_ROOT / "retire_shipped_work.py"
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
    validation_operation: list[str] | None = None
    publish_operation: list[str] | None = None
    deploy_operation: list[str] | None = None
    version_choices: dict[str, dict[str, str]] | None = None
    version_source_commit: str | None = None
    check_answers: dict[str, Any] | None = None
    ci_wait_seconds: int = 1800
    review_wait_seconds: int = 260
    review_replies_request: pathlib.Path | None = None
    interval_seconds: int = 10
    confirm_previous_commands_stopped: bool = False
    report_directory: pathlib.Path | None = None
    diagnostic_owner: tuple[pathlib.Path, str] | None = None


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


def _operation_command(
    *,
    repo_root: pathlib.Path,
    contract: pathlib.Path,
    operations: list[str],
    prepare_only: bool = False,
) -> list[str]:
    """Build one exact ordered operation-runner invocation."""

    command = [
        sys.executable,
        str(OPERATION_RUNNER),
        "--repo-root",
        str(repo_root),
        "--sdlc-contract",
        str(contract),
    ]
    for operation in operations:
        command.extend(("--operation", operation))
    if prepare_only:
        command.append("--prepare-only")
    return command




def _prepare_operation_batch(
    *,
    repo_root: pathlib.Path,
    contract: pathlib.Path,
    operations: list[str],
    validation_operations: list[str] | None = None,
) -> None:
    """Prepare requested work inside Ship's already-held source lock."""

    names = list(dict.fromkeys(operations))
    result = execute_build(
        repo_root, [OperationRequest(name) for name in names], contract,
        qualification_level="beta", validation_operations=validation_operations,
        prepare_only=True,
    )
    if result["status"] in FAILED_STATUSES:
        raise RepositoryShipError(
            str(result.get("message", "Operation preparation failed.")),
            {
                **result,
                "phase": "operation_preparation",
                "remote_mutation": False,
            },
        )
    if result.get("status") != "prepared" or result.get("operations") != names:
        raise RepositoryShipError("Operation preparation returned an invalid result.")


def _run_finalization(
    command: list[str], *, repo_root: pathlib.Path
) -> tuple[int, dict[str, Any]]:
    """Run cleanup outside any selected worktree that it may remove.

    Windows will not delete a directory used as a process working directory, so
    both this wrapper and the cleanup child must leave the selected worktree.
    """

    previous_cwd = pathlib.Path.cwd().resolve()
    os.chdir(repo_root)
    try:
        return run_command_for_json(command, cwd=repo_root)
    finally:
        if previous_cwd.exists():
            os.chdir(previous_cwd)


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
    return common_dir.resolve() / "codex" / "repository-lifecycle" / "operations"


def _operation_checkpoint_path(
    repo_root: pathlib.Path,
    target_commit: str,
    phase: str,
    operation: str,
    position: int,
) -> pathlib.Path:
    """Return one exact-target, phase, and operation checkpoint path."""

    phase_names = {
        "release_publication": "release-publication",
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


def _branch_worktree(repo_root: pathlib.Path, branch: str) -> pathlib.Path | None:
    """Return the registered worktree for one selected source branch."""

    result = subprocess.run(
        [
            "git",
            "-C",
            str(repo_root),
            "for-each-ref",
            "--format=%(worktreepath)",
            f"refs/heads/{branch}",
        ],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        raise RepositoryShipError(f"Could not locate selected branch {branch!r}.")
    raw = result.stdout.strip()
    return pathlib.Path(raw).resolve() if raw else None


def _require_cleanup_safe_caller(
    repo_root: pathlib.Path,
    scope: pathlib.Path | None,
    preserved_worktrees: list[dict[str, str]],
) -> None:
    """Block publication when the parent shell pins a selected worktree.

    A child process cannot change its parent shell's working directory. On
    Windows that shell would prevent finalization from deleting the worktree.
    Paths preflight has classified for preservation are never cleanup targets.
    """

    if scope is None:
        return
    try:
        value = json.loads(scope.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RepositoryShipError(f"Could not read pending-work scope: {exc}") from exc
    if not isinstance(value, dict):
        raise RepositoryShipError("Pending-work scope has invalid sources.")
    _, selected = preserve_check_references.load_pending_work_scope(
        argparse.Namespace(pending_work_check=True, pending_work_scope=scope,
                           head_branch=value.get("target_branch")),
        repo_root, value.get("target_commit", ""), RepositoryShipError,
    )
    assert selected is not None
    branches = [source["branch"] for source in selected["sources"]]

    preserved = {
        (item["branch"], pathlib.Path(item["path"]).resolve())
        for item in preserved_worktrees
    }
    caller = pathlib.Path.cwd().resolve()
    for branch in branches:
        worktree = _branch_worktree(repo_root, branch)
        if worktree is None:
            continue
        if (branch, worktree) in preserved:
            continue
        try:
            caller.relative_to(worktree)
        except ValueError:
            continue
        raise RepositoryShipError(
            "Run ship-repository.py from outside selected worktree "
            f"{branch!r} so finalization can remove it."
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
) -> dict[str, object]:
    """Bind reusable phase evidence to one exact synchronized release."""

    resolved_contract = (
        contract if contract.is_absolute() else repo_root / contract
    ).resolve(strict=True)
    return {
        "version": 2,
        "phase": phase,
        "target_branch": target_branch,
        "target_commit": target_commit,
        "synchronized_commit": synchronized_commit,
        "contract": str(resolved_contract),
        "operation": operation,
        "position": position,
    }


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
        or set(value) != {*identity, "result"}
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
    if any(value.get(key) != expected for key, expected in identity.items()):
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
    phase: str,
    target_branch: str,
    target_commit: str,
    synchronized_commit: str,
    version_choices: dict[str, dict[str, str]] | None = None,
    version_source_commit: str | None = None,
    check_answers: dict[str, Any] | None = None,
    validation_operations: list[str] | None = None,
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
            batch = execute_build(
                repo_root, [OperationRequest(operation)], contract,
                expected_commit=synchronized_commit, qualification_level="beta",
                validation_operations=validation_operations,
                report_directory=report_directory, diagnostic_owner=diagnostic_owner,
                successful_results=completed_results,
                version_choices=version_choices, version_source_commit=version_source_commit,
                check_answers=check_answers,
            )
            if batch["status"] in {"version_decision_required", "decision_required"}:
                return 2, {**batch, "completed_operations": operations[:first_pending + offset],
                           "pending_operations": operations[first_pending + offset:]}, checkpoints
            if batch["status"] in FAILED_STATUSES:
                return 1, {**batch, "completed_operations": operations[:first_pending + offset],
                           "pending_operations": operations[first_pending + offset:]}, checkpoints
            result = next(item for item in batch["results"] if item["operation"] == operation)
            result = {**result, "build_results": [item for item in batch["results"]
                                                if item["operation"] != operation]
                      + batch.get("build_results", [])}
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
            synchronized_commit = batch.get("final_commit", synchronized_commit)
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
    pending_scope: pathlib.Path | None,
    target_commit: str | None,
) -> dict[str, Any]:
    """Call the GitHub workflow directly with the same options as the CLI."""
    request = argparse.Namespace(**vars(args))
    request.repo_root = repo_root
    request.commit = target_commit
    request.pending_work_check = pending_scope is not None
    request.pending_work_scope = pending_scope
    try:
        return github_ship.ship(request)
    except github_ship.wait_pr_checks.ShipBlocked as exc:
        raise RepositoryShipError(str(exc), describe_command_failure(exc)) from exc
    except (
        CommandError, github_ship.ShipError, github_ship.ensure_pr.EnsurePrError,
        github_ship.merge.WorkflowError, github_ship.sync.SyncError,
        github_ship.readiness.CommandError, github_ship.codex_review.CommandError,
        OSError, ValueError,
    ) as exc:
        payload = describe_command_failure(exc)
        raise RepositoryShipError(str(exc), payload) from exc


def _prepare_pending_command(
    *,
    repo_root: pathlib.Path,
    target_branch: str,
    target_commit: str | None,
) -> list[str]:
    """Build canonical optional-scope preparation before remote mutation."""

    command = [
        sys.executable,
        str(PENDING_MANAGER),
        "--repo-root",
        str(repo_root),
        "prepare",
        "--target-branch",
        target_branch,
    ]
    if target_commit:
        command.extend(("--target-commit", target_commit))
    return command


def _prepared_scope(result: dict[str, Any]) -> pathlib.Path | None:
    """Normalize the pending manager's compact optional-scope result."""

    if result.get("status") != "ready":
        raise RepositoryShipError(
            "Pending-work preparation returned an invalid status."
        )
    value = result.get("pending_work_scope")
    if not isinstance(value, str):
        raise RepositoryShipError("Pending-work preparation lacks its scope result.")
    return pathlib.Path(value).resolve() if value else None


def _prepared_preserved_worktrees(
    result: dict[str, Any],
) -> list[dict[str, str]]:
    """Validate exact non-blocking worktree paths returned by preflight."""

    raw = result.get("preserved_worktrees", [])
    if not isinstance(raw, list):
        raise RepositoryShipError("Pending-work preservation result is invalid.")
    normalized: list[dict[str, str]] = []
    for index, item in enumerate(raw):
        if (
            not isinstance(item, dict)
            or set(item) != {"branch", "path", "reason"}
            or any(
                not isinstance(item.get(field), str) or not item[field]
                for field in ("branch", "path", "reason")
            )
            or not pathlib.Path(item["path"]).is_absolute()
        ):
            raise RepositoryShipError(
                f"Pending-work preservation item {index} is invalid."
            )
        normalized.append(
            {
                "branch": item["branch"],
                "path": str(pathlib.Path(item["path"]).resolve()),
                "reason": item["reason"],
            }
        )
    return normalized


def _with_preserved_worktrees(
    result: dict[str, Any],
    preserved_worktrees: list[dict[str, str]],
) -> dict[str, Any]:
    """Attach preflight preservation evidence to one later phase result."""

    if preserved_worktrees and "preserved_worktrees" not in result:
        return {**result, "preserved_worktrees": preserved_worktrees}
    return result


def _prepared_target_commit(
    result: dict[str, Any],
    pending_scope: pathlib.Path | None,
    explicit_commit: str | None,
) -> str | None:
    """Select the retained scope commit without requiring manual repetition."""

    normalized_explicit = explicit_commit.lower() if explicit_commit else None
    if pending_scope is None:
        return normalized_explicit
    recorded = result.get("target_commit")
    if recorded is None and normalized_explicit is not None:
        return normalized_explicit
    if (
        not isinstance(recorded, str)
        or len(recorded) != 40
        or any(character not in "0123456789abcdef" for character in recorded)
    ):
        raise RepositoryShipError(
            "Pending-work preparation lacks its recorded target commit."
        )
    if normalized_explicit is not None and normalized_explicit != recorded:
        raise RepositoryShipError(
            "Explicit commit does not match the retained pending-work scope."
        )
    return recorded


def _pending_command(
    action: str,
    *,
    repo_root: pathlib.Path,
    scope: pathlib.Path | None,
    target_branch: str,
    target_commit: str,
    current_branch: str | None = None,
    current_commit: str | None = None,
) -> list[str]:
    command = [
        sys.executable,
        str(SHIPPED_CLEANUP if action == "finalize" else PENDING_MANAGER),
        "--repo-root",
        str(repo_root),
        action,
        "--target-branch",
        target_branch,
        "--target-commit",
        target_commit,
    ]
    if scope is not None:
        command.extend(("--scope", str(scope)))
    if action == "finalize":
        if current_branch is None or current_commit is None:
            raise RepositoryShipError("Finalization requires synchronized identity.")
        command.extend(
            (
                "--current-branch",
                current_branch,
                "--current-commit",
                current_commit,
            )
        )
    return command


def _resume_ship_command(
    args: ShipOptions,
    repo_root: pathlib.Path,
    target_commit: str,
) -> list[str]:
    """Return the exact idempotent owner command for post-mutation recovery.

    A direct pending-work command would bypass release and deployment checkpoint
    cleanup. The recovery action therefore reruns this wrapper with the stable
    operation inputs while omitting any consumed review-reply request.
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
    for flag, operations in (
        (
            "--validation-operation",
            _operation_ids(args.validation_operation, "pre-build-checks"),
        ),
        (
            "--publish-operation",
            _operation_ids(args.publish_operation, "publish"),
        ),
        (
            "--deploy-operation",
            _operation_ids(args.deploy_operation, "deploy-local"),
        ),
    ):
        for operation in operations:
            command.extend((flag, operation))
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
    release_publication: dict[str, Any] | None = None,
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
    if release_publication is not None and release_publication.get("status") == "completed":
        completed["release_publication"] = release_publication
    if deployment is not None and deployment.get("status") == "completed":
        completed["deployment"] = deployment
    completed_operations: list[dict[str, object]] = []
    pending_operations: list[dict[str, object]] = []
    for operations, result in (
        (
            _operation_ids(args.publish_operation, "publish"),
            release_publication,
        ),
        (
            _operation_ids(args.deploy_operation, "deploy-local"),
            deployment,
        ),
    ):
        completed_count = (
            len(result.get("completed_operations", []))
            if isinstance(result, dict)
            and isinstance(result.get("completed_operations"), list)
            else 0
        )
        for position, operation in enumerate(operations, start=1):
            reference = {
                "operation": operation,
                "position": position,
            }
            target = (
                completed_operations
                if position <= completed_count
                else pending_operations
            )
            target.append(reference)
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


def _validate_phase(
    args: ShipOptions,
    repo_root: pathlib.Path,
    operations: list[str],
    *,
    phase: str,
    remote_mutation: bool,
    release_commit: str | None = None,
) -> dict[str, Any]:
    """Recheck the current committed checkout at each safe lifecycle boundary.

    Each pre-build group runs its declared command; matching outcomes can be reused. The
    calling agent repairs ordinary failures and restarts the lifecycle.
    """

    command = _operation_command(
        repo_root=repo_root, contract=args.sdlc_contract,
        operations=[name for name in resolve_validations(
            repo_root, operations, args.validation_operation, args.sdlc_contract
        ) if operation_category(name) == "pre-build-checks"],
    )
    if report_directory := getattr(args, "report_directory", None):
        owner_root, action = getattr(args, "diagnostic_owner", None) or (args.repo_root, "ship")
        command.extend((
            "--report-directory", str(report_directory),
            "--diagnostic-repo-root", str(owner_root), "--diagnostic-action", action,
        ))
    commit = release_commit or repository_commit(repo_root)
    if commit:
        command.extend(("--commit", commit))
    if release_commit:
        command.extend(("--qualification-level", "beta"))
    if args.check_answers:
        command.extend(("--check-answers", json.dumps(args.check_answers)))
    code, result = run_command_for_json(command, cwd=repo_root)
    if code == 2 and result.get("status") == "decision_required":
        return {**result, "phase": phase, "remote_mutation": remote_mutation}
    if code:
        raise RepositoryShipError(
            str(result.get("message", "Repository validation failed.")),
            {**result, "phase": phase, "remote_mutation": remote_mutation},
        )
    if result.get("status") != "completed":
        raise RepositoryShipError("Validation runner returned an incomplete result.")
    remove_operation_failures(
        result, report_directory=getattr(args, "report_directory", None),
        diagnostic_owner=getattr(args, "diagnostic_owner", None) or (args.repo_root, "ship"),
    )
    return result


def _test_selection_phase(
    args: ShipOptions, repo_root: pathlib.Path, expected_head: str | None,
) -> dict[str, Any] | None:
    """Check the repository's CI diff selection immediately before GitHub work.

    The optional capability uses the existing operation executor, never a
    hard-coded test runner. Fetch changes only local Git metadata; no remote
    write occurs here. No configured capability means no fetch or extra command.
    """
    entries = operation_entries(read_repository_contract(repo_root, args.sdlc_contract))
    selected = [name for name in entries if operation_category(name) == "test-selection"]
    if not selected:
        return None
    try:
        head = repository_commit(repo_root)
        if head is None:
            raise OperationError("Test selection requires a committed repository.")
        require_clean_commit(repo_root, expected_head or head)

        def git_value(*arguments: str) -> str:
            result = subprocess.run(
                ["git", *arguments], cwd=repo_root, capture_output=True,
                text=True, encoding="utf-8", errors="replace", check=False,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
            if result.returncode:
                raise OperationError(result.stderr.strip() or "Git comparison resolution failed.")
            return result.stdout.strip()

        git_value("check-ref-format", f"refs/heads/{args.base_branch}")
        if not args.remote_name or args.remote_name.startswith("-"):
            raise OperationError("Test selection requires a valid remote name.")
        branch_head = git_value("rev-parse", "--verify", f"refs/heads/{args.head_branch}^{{commit}}")
        if branch_head != head:
            raise OperationError("Test selection must run from the exact staged release checkout.")
        for name in selected:
            placeholders = {argument for step in entries[name]["steps"] for argument in step["run"]}
            if not {"{base}", "{head}"}.issubset(placeholders):
                raise OperationError(f"Test selection must consume both base and head: {name}")
        git_value("fetch", "--no-tags", "--", args.remote_name, f"refs/heads/{args.base_branch}")
        base = git_value("rev-parse", "--verify", "FETCH_HEAD^{commit}")
        prepared = prepare_operations(repo_root, [
            OperationRequest(name, parameters={"base": base, "head": head}) for name in selected
        ], args.sdlc_contract)
        require_clean_commit(repo_root, head)
        result = execute_prepared_operations(
            prepared, report_directory=getattr(args, "report_directory", None),
            diagnostic_owner=getattr(args, "diagnostic_owner", None) or (args.repo_root, "ship"),
        )
        if result["status"] in FAILED_STATUSES:
            raise RepositoryShipError(
                str(result.get("message", "CI test selection failed.")),
                {**result, "base": base, "head": head,
                 "phase": "before_remote", "remote_mutation": False},
            )
        require_clean_commit(repo_root, head)
        return {**result, "base": base, "head": head}
    except (OperationError, OSError) as exc:
        raise RepositoryShipError(str(exc), {
            "phase": "before_remote", "remote_mutation": False,
        }) from exc


def _synchronized_post_merge_resume(
    args: ShipOptions, repo_root: pathlib.Path, target_commit: str | None,
) -> bool:
    """Recognize a recorded merge already synchronized to both local branches.

    A synchronized checkpoint or the exact merged PR can waive staged-head
    test selection. The child independently reconciles the merged PR.
    """
    head = repository_commit(repo_root)
    if not args.commit or not target_commit or not head or head == target_commit:
        return False
    repository = github_ship.wait_pr_checks.resolve_repository_name(repo_root, args.repo)
    checkpoint_path = github_ship._checkpoint_path(repo_root, repository, target_commit)
    checkpoint: dict[str, Any] | None
    if checkpoint_path.is_file():
        checkpoint = github_ship._read_checkpoint(checkpoint_path)
        synchronized = (
            checkpoint.get("phase") == "synchronized"
            and checkpoint.get("synchronized_head") == head
        )
    else:
        # The child removes its terminal checkpoint before wrapper publication,
        # deployment, and finalization; recover from its exact-PR evidence.
        try:
            checkpoint = github_ship._merged_pr_checkpoint(
                argparse.Namespace(**vars(args)), repo_root, repository, target_commit, {},
            )
        except github_ship.ShipError as exc:
            raise RepositoryShipError(str(exc)) from exc
        synchronized = (
            checkpoint is not None and checkpoint.get("merge_commit") == head
        )
    if checkpoint is None:
        return False
    if (
        checkpoint.get("repository") != repository
        or checkpoint.get("commit") != target_commit
        or checkpoint.get("head_branch") != args.head_branch
        or checkpoint.get("base_branch") != args.base_branch
        or not synchronized
        or not isinstance(checkpoint.get("merge_commit"), str)
    ):
        return False
    require_clean_commit(repo_root, head)
    active = subprocess.run(
        ["git", "branch", "--show-current"], cwd=repo_root,
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        check=False,
    )
    if active.returncode or active.stdout.strip() != args.base_branch:
        return False
    expected_branches = (
        (args.base_branch, head),
        (args.head_branch, head if args.reusable_head else target_commit),
    )
    for branch, expected in expected_branches:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}"],
            cwd=repo_root, capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=False,
        )
        if result.returncode or result.stdout.strip() != expected:
            return False
    return True


def ship_repository(args: ShipOptions) -> dict[str, object]:
    """Hold the release lock through this complete synchronous Ship invocation."""
    repo_root = args.repo_root.expanduser().resolve(strict=True)
    if args.head_branch != RELEASE_BRANCH:
        raise RepositoryShipError(f"Head branch must be {RELEASE_BRANCH}.")
    # Moving this process cannot release its parent shell's directory handle.
    # Reject the unsafe caller before any shipping or deployment phase starts.
    if pathlib.Path.cwd().resolve().is_relative_to(SCRIPT_ROOT.parent):
        raise RepositoryShipError(
            "Run ship-repository.py from the target repository directory "
            f"{repo_root} so deployment can replace the installed skill."
        )
    owner_root, action = getattr(args, "diagnostic_owner", None) or (repo_root, "ship")
    with release_write_context(
        args.repo_root,
        operation="Ship", wait_seconds=60,
        confirm_stopped=getattr(args, "confirm_previous_commands_stopped", False),
    ), capture_failure_report(
        getattr(args, "report_directory", None), repo_root=owner_root, action=action,
        failure_id="ship_repository",
    ):
        completed_result = None
        try:
            repo_root = args.repo_root.expanduser().resolve(strict=True)
            if _local_branch_exists(repo_root, "release"):
                raise RepositoryShipError(
                    "refs/heads/release blocks the required release/local branch namespace."
                )
            release_commit = None
            summary_parent = None
            requested_commit = args.commit
            current_branch = _result_git(repo_root, "branch", "--show-current").decode().strip()
            if current_branch == args.head_branch:
                release_commit = repository_commit(repo_root)
                if release_commit:
                    parent, _, subject = _result_git(
                        repo_root, "show", "-s", "--format=%P%n%s", release_commit,
                    ).decode().strip().partition("\n")
                    if (github_ship.FULL_SHA_RE.fullmatch(parent)
                            and subject == SHIP_CHECK_SUMMARY_SUBJECT
                            and _result_git(
                                repo_root, "diff-tree", "--no-commit-id", "--name-only",
                                "--no-renames", "-r", "-z", release_commit,
                            ) == SHIP_CHECK_SUMMARY_PATH.encode() + b"\0"):
                        summary_parent = parent
                        # Finish a checkout interrupted after the Git ref moved.
                        fast_forward_branch(repo_root, release_commit, expected_old_commit=parent)
                    if requested_commit is None or (
                        summary_parent is not None and requested_commit.lower() == summary_parent
                    ):
                        requested_commit = release_commit
            _operation_ids(args.validation_operation, "pre-build-checks")
            release_operations = _operation_ids(args.publish_operation, "publish")
            deploy_operations = _operation_ids(args.deploy_operation, "deploy-local")
            _prepare_operation_batch(
                repo_root=repo_root, contract=args.sdlc_contract,
                operations=[*release_operations, *deploy_operations,
                            *(args.validation_operation or [])],
                validation_operations=args.validation_operation,
            )
            release_publication: dict[str, Any] | None = (
                None if release_operations else _no_op_operations([], "not_selected")
            )
            deployment: dict[str, Any] | None = (
                None if deploy_operations else _no_op_operations([], "not_selected")
            )
            prepare_code, prepared = run_command_for_json(
                _prepare_pending_command(
                    repo_root=repo_root,
                    target_branch=args.head_branch,
                    target_commit=requested_commit,
                ),
                cwd=repo_root,
            )
            if prepare_code == 2:
                completed_result = prepared
                return completed_result
            if prepare_code:
                raise RepositoryShipError(
                    str(prepared.get("message", "Pending-work preparation failed.")),
                    prepared,
                )
            pending_scope = _prepared_scope(prepared)
            preserved_worktrees = _prepared_preserved_worktrees(prepared)
            prepared_target_commit = _prepared_target_commit(
                prepared,
                pending_scope,
                requested_commit,
            )
            _require_cleanup_safe_caller(
                repo_root,
                pending_scope,
                preserved_worktrees,
            )
            if release_commit:
                require_clean_commit(repo_root, prepared_target_commit or release_commit)
            validation = _validate_phase(
                args, repo_root, [*release_operations, *deploy_operations],
                phase="before_remote", remote_mutation=False,
                release_commit=release_commit,
            )
            if validation.get("status") == "decision_required":
                return validation
            if release_commit and summary_parent is None and validation.get("check_summaries"):
                summary = compose_check_summary(None, validation["check_summaries"])
                if summary["checks"]:
                    raw = canonical(summary)
                    if len(raw) > CHECK_SUMMARY_BYTES:
                        raise RepositoryShipError("Ship check summary exceeds its 16 MiB size limit.")
                    require_clean_commit(repo_root, release_commit)
                    blob = _result_git(repo_root, "hash-object", "-w", "--stdin", stdin=raw).strip()
                    # Prepare Git objects before advancing the branch. A stopped
                    # command cannot leave an untracked or half-written summary.
                    tree = release_commit
                    parents: list[tuple[bytes, list[bytes]]] = []
                    parts = SHIP_CHECK_SUMMARY_PATH.encode().split(b"/")
                    previous = b""
                    for depth, name in enumerate(parts):
                        entries = _result_git(repo_root, "ls-tree", "-z", tree).split(b"\0")[:-1] if tree else []
                        siblings = []
                        previous = b""
                        for entry in entries:
                            metadata, _, filename = entry.partition(b"\t")
                            if filename == name:
                                previous = metadata
                            else:
                                siblings.append(entry)
                        if previous:
                            mode, _, oid = previous.split()
                            allowed = {b"100644", b"100755"} if depth == len(parts) - 1 else {b"040000"}
                            if mode not in allowed:
                                raise RepositoryShipError("Ship check summary requires a regular file in Git.")
                            tree = oid.decode("ascii")
                        else:
                            tree = ""
                        parents.append((name, siblings))
                    entry = b"100644 blob " + blob
                    if entry != previous:
                        for name, siblings in reversed(parents):
                            listing = b"\0".join([*siblings, entry + b"\t" + name, b""])
                            oid = _result_git(repo_root, "mktree", "-z", stdin=listing).strip()
                            entry = b"040000 tree " + oid
                        prepared_target_commit = _result_git(
                            repo_root, "commit-tree", "--no-gpg-sign", oid.decode("ascii"),
                            "-p", release_commit, "-m", SHIP_CHECK_SUMMARY_SUBJECT,
                        ).decode("ascii").strip()
                        fast_forward_branch(
                            repo_root, prepared_target_commit, expected_old_commit=release_commit,
                        )
            test_selection = (
                None if _synchronized_post_merge_resume(args, repo_root, prepared_target_commit)
                else _test_selection_phase(args, repo_root, prepared_target_commit)
            )
            shipped = _call_github_ship(args, repo_root, pending_scope, prepared_target_commit)
            if shipped.get("status") == "pending_work":
                completed_result = _with_preserved_worktrees(shipped, preserved_worktrees)
                return completed_result
            if shipped.get("status") not in {"shipped", "already_shipped"}:
                raise RepositoryShipError("GitHub ship returned a non-terminal result.")
            target_commit = shipped.get("commit")
            synchronized_head = shipped.get("synchronized_head")
            if not isinstance(target_commit, str) or not isinstance(synchronized_head, str):
                raise RepositoryShipError("Shipping result lacks exact commit identity.")
            if (
                prepared_target_commit is not None
                and target_commit.lower() != prepared_target_commit
            ):
                raise RepositoryShipError(
                    "Shipping result does not match the prepared target commit."
                )

            if pending_scope is not None:
                check_code, checked = run_command_for_json(
                    _pending_command(
                        "check",
                        repo_root=repo_root,
                        scope=pending_scope,
                        target_branch=args.head_branch,
                        target_commit=target_commit,
                    ),
                    cwd=repo_root,
                )
                if check_code == 2:
                    completed_result = _with_preserved_worktrees({
                        **checked,
                        "phase": "post_sync",
                        "repository": shipped.get("repository"),
                        "commit": target_commit,
                        "pr": shipped.get("pr"),
                        "url": shipped.get("url"),
                        "remote_mutation": True,
                        **_phase_recovery(
                            args,
                            repo_root=repo_root,
                            shipped=shipped,
                            target_commit=target_commit,
                            synchronized_head=synchronized_head,
                            remaining="selected_work_recheck",
                            release_publication=release_publication,
                            deployment=deployment,
                        ),
                    }, preserved_worktrees)
                    return completed_result
                if check_code:
                    raise RepositoryShipError(
                        str(checked.get("message", "Late pending-work check failed.")),
                        checked,
                    )
                pending_scope = _prepared_scope(checked)

            operation_checkpoints: list[pathlib.Path] = []
            if release_publication is None:
                release_code, release_publication, release_checkpoints = (
                    _checkpointed_operation_batch(
                        repo_root=repo_root,
                        contract=args.sdlc_contract,
                        operations=release_operations,
                        phase="release_publication",
                        target_branch=args.head_branch,
                        target_commit=target_commit,
                        synchronized_commit=synchronized_head,
                        version_choices=args.version_choices, version_source_commit=args.version_source_commit,
                        check_answers=args.check_answers,
                        validation_operations=args.validation_operation,
                        report_directory=getattr(args, "report_directory", None),
                        diagnostic_owner=getattr(args, "diagnostic_owner", None) or (args.repo_root, "ship"),
                    )
                )
                operation_checkpoints.extend(release_checkpoints)
                if release_code == 2:
                    return {**release_publication, "phase": "release_publication", "remote_mutation": True}
                if release_code:
                    raise RepositoryShipError(
                        str(
                            release_publication.get(
                                "message", "Release publication failed."
                            )
                        ),
                        {
                            **release_publication,
                            "phase": "release_publication",
                            "remote_mutation": True,
                            **_phase_recovery(
                                args,
                                repo_root=repo_root,
                                shipped=shipped,
                                target_commit=target_commit,
                                synchronized_head=synchronized_head,
                                remaining="release_publication",
                                release_publication=release_publication,
                                deployment=deployment,
                            ),
                        },
                    )

            if deployment is None:
                deploy_code, deployment, deployment_checkpoints = (
                    _checkpointed_operation_batch(
                        repo_root=repo_root,
                        contract=args.sdlc_contract,
                        operations=deploy_operations,
                        phase="deployment",
                        target_branch=args.head_branch,
                        target_commit=target_commit,
                        synchronized_commit=synchronized_head,
                        version_choices=args.version_choices, version_source_commit=args.version_source_commit,
                        check_answers=args.check_answers,
                        validation_operations=args.validation_operation,
                        report_directory=getattr(args, "report_directory", None),
                        diagnostic_owner=getattr(args, "diagnostic_owner", None) or (args.repo_root, "ship"),
                    )
                )
                operation_checkpoints.extend(deployment_checkpoints)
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
                                release_publication=release_publication,
                                deployment=deployment,
                            ),
                        },
                    )

            finalized: dict[str, Any] | None = None
            finalize_code, finalized = _run_finalization(
                _pending_command(
                    "finalize",
                    repo_root=repo_root,
                    scope=pending_scope,
                    target_branch=args.head_branch,
                    target_commit=target_commit,
                    current_branch=args.base_branch,
                    current_commit=synchronized_head,
                ),
                repo_root=repo_root,
            )
            if finalize_code == 2:
                completed_result = _with_preserved_worktrees({
                    **finalized,
                    "phase": "post_operations",
                    "repository": shipped.get("repository"),
                    "commit": target_commit,
                    "pr": shipped.get("pr"),
                    "url": shipped.get("url"),
                    "release_publication": release_publication,
                    "deployment": deployment,
                    "remote_mutation": True,
                    **_phase_recovery(
                        args,
                        repo_root=repo_root,
                        shipped=shipped,
                        target_commit=target_commit,
                        synchronized_head=synchronized_head,
                        remaining="finalization",
                        release_publication=release_publication,
                        deployment=deployment,
                    ),
                }, preserved_worktrees)
                return completed_result
            if finalize_code:
                raise RepositoryShipError(
                    str(finalized.get("message", "Selected-work cleanup failed.")),
                    {
                        **finalized,
                        "phase": "finalization",
                        "repository": shipped.get("repository"),
                        "commit": target_commit,
                        "pr": shipped.get("pr"),
                        "url": shipped.get("url"),
                        "release_publication": release_publication,
                        "deployment": deployment,
                        "remote_mutation": True,
                        **_phase_recovery(
                            args,
                            repo_root=repo_root,
                            shipped=shipped,
                            target_commit=target_commit,
                            synchronized_head=synchronized_head,
                            remaining="finalization",
                            release_publication=release_publication,
                            deployment=deployment,
                        ),
                    },
                )
            for checkpoint in operation_checkpoints:
                _remove_completed_operation_checkpoint(checkpoint)

            result: dict[str, Any] = {
                "status": shipped["status"],
                "repository": shipped.get("repository"),
                "commit": target_commit,
                "pr": shipped.get("pr"),
                "url": shipped.get("url"),
                "merge_commit": shipped.get("merge_commit"),
                "synchronized_head": synchronized_head,
                "release_publication": release_publication,
                "deployment": deployment,
                "finalization": finalized,
            }
            if test_selection is not None:
                result["test_selection"] = test_selection
            validation_handoffs = [item for item in validation["results"] if item.get("handoff") and not item.get("handoff_completed")]
            if validation_handoffs:
                result["validation_handoffs"] = validation_handoffs
            completed_result = _with_preserved_worktrees(result, preserved_worktrees)
            return completed_result
        except PromotionError as exc:
            raise RepositoryShipError(str(exc), exc.payload) from exc
        finally:
            if completed_result is not None and completed_result.get("status") in {"shipped", "already_shipped"}:
                remove_resolved_failures(
                    completed_result, report_directory=getattr(args, "report_directory", None),
                    repo_root=owner_root, action=action, resolved_failures=("ship_repository",),
                )
