"""Subprocess handling and failure diagnostics shared by repository helpers."""

from __future__ import annotations

import errno
import importlib
import json
import os
import pathlib
import re
import subprocess
import sys
import threading
from collections.abc import Mapping
from contextlib import contextmanager
from functools import cache
from typing import Any

from github_contract_engine.format_report import sanitize_for_output
from github_contract_engine.github_api import github_read_command, run_github_command

_ANSI_RE = re.compile(
    r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[@-_])"
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_TIMESTAMP_RE = re.compile(
    r"^(?:[^\t]*\t){0,2}\d{4}-\d\d-\d\dT[\d:.]+Z\s*"
)
_FAILURE_RE = re.compile(
    r"\b(?:failed|failure|error|traceback|exception|panic|fatal|timeout|"
    r"segmentation fault)\b(?=$|[\s:])|\b\w+(?:Error|Exception):",
    re.IGNORECASE,
)
_DETAIL_FIELDS = (
    "status", "check", "message", "error", "reason", "evidence_file",
    "diagnostic_output", "mapping_gaps", "manifest_errors", "pytest",
    "failures", "failed_tests", "errors", "details", "diagnostic", "exit_code",
)
_SUCCESS_STATES = {
    "ok", "success", "passed", "completed", "prepared", "pending", "running",
    "skipped", "not-run", "no_op", "advisory",
}


class CommandError(RuntimeError):
    """A required command failed; its complete captured result remains available."""

    cleanup_errors: list[str]
    release_not_started: bool
    payload: dict[str, Any]

    def __init__(
        self, message: str, *, completed: subprocess.CompletedProcess[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.completed = completed


@cache
def release_lock_module() -> Any:
    """Load the installed sibling, or the declared shared source in development."""
    skill = pathlib.Path(__file__).resolve().parents[2]
    if not (skill / ".runtime-manifest.json").is_file():
        source = str(skill.parent / "sections" / "scripts")
        if source not in sys.path:
            sys.path.insert(0, source)
    return importlib.import_module("hold_write_lock")


@contextmanager
def release_write_context(
    repo_root, *, required=True, confirm_stopped=False, affected_worktrees=(),
    operation="release update", wait_seconds=0,
):
    """Let the workflow own release exclusion; never pass ownership to a child.

    Foreground launchers finish their synchronous waits before this context
    exits. Stopped unsuccessful work clears the flag too; a launcher that did
    not establish shutdown keeps it. Protect the primary checkout even on main: a
    promotion can switch it to release/local while another workflow is running.
    Operations confined to other non-release worktrees need no lock.
    """
    locks = release_lock_module()
    try:
        lock_path = locks.release_lock_path(repo_root)
        primary = lock_path.parents[3]  # <primary>/.git/ceratops/locks/release-local
        if not required and all(
            pathlib.Path(path).resolve() != primary
            for path in (repo_root, *affected_worktrees) if path is not None
        ):
            yield None
            return
        with locks.hold_write_attempt(
            lock_path, confirm_previous_commands_stopped=confirm_stopped,
            operation=operation, wait_seconds=wait_seconds,
        ) as owned:
            yield owned
    except locks.WriteLockError as exc:
        error = CommandError(str(exc))
        if failures := getattr(exc, "cleanup_errors", None):
            error.cleanup_errors = list(failures)
        error.release_not_started = isinstance(
            exc, (locks.WriteLockBusy, locks.WriteLockRecoveryRequired),
        )
        if isinstance(exc, locks.WriteLockBusy):
            error.args = (str(exc).replace("Write lock busy:", "Release busy:", 1),)
            error.payload = {
                "status": "error", "message": str(error),
                "release_not_started": True, "waited_seconds": exc.waited_seconds,
                "lock_owner": exc.owner if exc.owner is not None else "owner unknown",
            }
        raise error from exc


def clean_log(value: str) -> str:
    """Remove terminal controls before displaying untrusted command output."""

    return _CONTROL_RE.sub("", _ANSI_RE.sub("", value))


def _clip(value: str, limit: int) -> str:
    encoded = value.encode("utf-8")
    if len(encoded) <= limit:
        return value
    if limit <= 3:
        return "." * max(0, limit)
    return encoded[:limit - 3].decode("utf-8", errors="ignore").rstrip() + "..."


def _detail_value(value: Any, depth: int = 0) -> Any:
    """Bound displayed JSON values without changing the retained child record."""

    if isinstance(value, str):
        return _clip(clean_log(value), 500)
    if isinstance(value, (dict, list)):
        if depth >= 3:
            return "..."
        if isinstance(value, dict):
            keys = list(dict.fromkeys([*(_ for _ in _DETAIL_FIELDS if _ in value), *value]))
            return {key: _detail_value(value[key], depth + 1) for key in keys[:8]}
        result = [_detail_value(item, depth + 1) for item in value[:8]]
        return [*result, f"... {len(value) - 8} more"] if len(value) > 8 else result
    return value


def _json_error_lines(value: str, depth: int = 0) -> list[str]:
    """Extract error fields before a large JSON line can hide them by truncation."""

    if depth >= 4 or not value.startswith("{") or len(value.encode("utf-8")) > 2_000_000:
        return []
    try:
        data = json.loads(value)
    except (ValueError, RecursionError):
        return []
    if not isinstance(data, dict):
        return []
    status = str(data.get("status") or data.get("result") or "").casefold()
    failed = (
        bool(status and status not in _SUCCESS_STATES)
        or any(data.get(key) not in (None, 0, "0") for key in ("exit_code", "exit_status", "returncode"))
        or any(data.get(key) for key in
               ("error", "errors", "failures", "mapping_gaps", "manifest_errors"))
    )
    if not failed:
        return []
    # Child runners often encode their complete command failure as an error
    # string inside another JSON result. Read that cause before clipping a
    # field: its beginning is usually argv, while the useful test/exception is
    # much later in stdout. Bound recursion and bytes; never open report paths.
    causes: list[str] = []
    for key in ("error", "message", "details", "diagnostic"):
        child = data.get(key)
        if isinstance(child, str):
            causes.extend(_json_error_lines(child.strip(), depth + 1))
        elif isinstance(child, dict):
            causes.extend(_json_error_lines(json.dumps(child), depth + 1))
    for key in ("stdout", "stderr"):
        output = data.get(key)
        if isinstance(output, str) and output:
            lines, decisive = _failure_lines(output, depth + 1)
            selected = sorted({*decisive[:6], *decisive[-6:], *range(max(0, len(lines) - 4), len(lines))})
            causes.extend(lines[index] for index in selected)
    return [*causes, *[
        f"{key}: {json.dumps(_detail_value(data[key]), ensure_ascii=False)}"
        for key in _DETAIL_FIELDS
        if key in data and data[key] not in (None, "", [], {})
    ]]


def _failure_lines(value: str, depth: int = 0) -> tuple[list[str], list[int]]:
    cleaned = clean_log(value)
    whole = _json_error_lines(cleaned.strip(), depth)
    if whole:
        return whole, list(range(len(whole)))
    lines: list[str] = []
    decisive: list[int] = []
    for raw in cleaned.splitlines():
        line = _TIMESTAMP_RE.sub("", raw.strip())
        if not line:
            continue
        brace = line.find("{")
        structured = _json_error_lines(line[brace:], depth) if brace >= 0 else []
        if structured:
            decisive.extend(range(len(lines), len(lines) + len(structured)))
            lines.extend(structured)
            continue
        setup = line.startswith(("##[group]", "##[endgroup]", "shell:", "env:", "Run "))
        generic_exit = "process completed with exit code" in line.casefold()
        if not setup and not generic_exit and (
            line.startswith(("FAILED ", "ERROR ", "E ", "assert "))
            or _FAILURE_RE.search(line)
        ):
            decisive.append(len(lines))
        lines.append(line)
    return lines, decisive


def has_failure_evidence(value: str) -> bool:
    """Distinguish an error from setup output or a generic nonzero-exit footer."""

    return bool(_failure_lines(value)[1])


def failure_excerpt(value: str, *, limit: int = 2_000) -> str | None:
    """Keep error details and recent context within a UTF-8 byte limit."""

    lines, decisive = _failure_lines(value)
    recent = range(max(0, len(lines) - 8), len(lines))
    selected: dict[int, str] = {}
    used = 0
    for index in [*decisive[:12], *reversed(recent)]:
        if index in selected:
            continue
        remaining = limit - used - bool(selected)
        if remaining <= 0:
            break
        compact = _clip(lines[index], min(500 if index in decisive else 220, remaining))
        used += len(compact.encode("utf-8")) + bool(selected)
        selected[index] = compact
    return "\n".join(selected[index] for index in sorted(selected)) or None


def run_command(
    args: list[str],
    *,
    cwd: pathlib.Path,
) -> subprocess.CompletedProcess[str]:
    """Run one command without shell expansion or inherited noisy output."""

    with release_lock_module().track_command_completion():
        return run_github_command(
            args,
            retry_safe=github_read_command(args),
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )


def run_command_for_json(
    command: list[str], cwd: pathlib.Path,
) -> tuple[int, dict[str, Any]]:
    """Start exactly the supplied external command and decode its JSON object.

    No program name or argument changes this into a Python function call.
    Invalid output retains the complete captured result on the exception and
    the existing bounded public diagnostic in its structured payload.
    """
    with release_lock_module().track_command_completion():
        result = run_progress_command(command, cwd=cwd)
    error_result = "\n".join(
        line for line in result.stderr.splitlines() if not line.startswith("[tests] ")
    ).strip()
    raw = result.stdout.strip() or error_result
    # Report-enabled helpers use JSON lines for observational phase messages.
    # Forward these events, then decode the terminal result; no filename decides
    # how a program is executed.
    lines = raw.splitlines()
    while lines:
        try:
            event = json.loads(lines[0])
        except ValueError:
            break
        if not isinstance(event, dict) or event.get("schema") != "ceratops-lifecycle-progress.v1":
            break
        report_phase(str(event.get("phase", "")), enabled=True)
        lines.pop(0)
    raw = "\n".join(lines).strip() or error_result
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        problem = "invalid JSON"
        output_error = f"{exc.msg} at line {exc.lineno}, column {exc.colno}"
    else:
        if isinstance(payload, dict):
            return result.returncode, payload
        problem = "a non-object result"
        output_error = f"expected an object, received {type(payload).__name__}"
    error = CommandError(
        f"Lifecycle helper returned {problem} (exit code {result.returncode}).",
        completed=result,
    )
    error.payload = {
        "status": "error", "message": str(error),
        "diagnostic": {
            "command": [
                "<redacted>" if index and command[index - 1] == "--body"
                else argument[:512]
                for index, argument in enumerate(command)
            ],
            "exit_code": result.returncode,
            "stderr_tail": result.stderr[-2048:].splitlines()[-20:],
            "stdout_tail": result.stdout[-2048:].splitlines()[-20:],
            "output_error": output_error,
        },
    }
    raise error


def describe_command_failure(error: BaseException) -> dict[str, Any]:
    """Preserve an existing structured cause and any secondary cleanup errors."""
    existing = getattr(error, "payload", None)
    payload = dict(existing) if isinstance(existing, dict) else {
        "status": "error", "message": str(error),
    }
    if failures := getattr(error, "cleanup_errors", None):
        payload["cleanup_errors"] = list(failures)
    return payload


def project_task_temp_root(primary_repo_root: pathlib.Path) -> pathlib.Path:
    """Select this project's temp namespace beneath the configured shared base.

    Callers supply the primary checkout, even when work executes in a linked
    worktree. The environment contains base directories, never task identity.
    Reading these settings creates no folders and follows no redirected output.
    """
    primary = primary_repo_root.resolve(strict=True)
    configured = os.environ.get("CERATOPS_TASK_TEMP_ROOT")
    if configured is None:
        projects = pathlib.Path(os.environ.get("CERATOPS_PROJECTS_ROOT", str(primary.parent)))
        if not projects.is_absolute():
            raise ValueError("CERATOPS_PROJECTS_ROOT must be an absolute directory.")
        base = projects.resolve() / "tmp"
    else:
        base = pathlib.Path(configured)
    project = base / primary.name
    if project == primary or project in primary.parents or primary in project.parents:
        raise ValueError("CERATOPS_TASK_TEMP_ROOT must not overlap the source checkout.")
    if (not base.is_absolute() or any(
        candidate.resolve() != candidate or (candidate.exists() and not candidate.is_dir())
        for candidate in (base, project)
    )):
        raise ValueError(f"CERATOPS_TASK_TEMP_ROOT must be an absolute, unredirected directory: {base}.")
    return project


def operation_report_directory(
    task_root: pathlib.Path | None, repo_root: pathlib.Path, action: str,
    *, project_roots: tuple[pathlib.Path, pathlib.Path] | None = None,
) -> pathlib.Path:
    """Keep Promote and Deploy failures in shared Git storage, scoped to the invoking checkout.

    Other operations write diagnostics only in their selected task directory.
    Ship captures the primary checkout and its project temp directory before
    retirement. The selected path is still checked for redirection at use.
    Git's registration name distinguishes linked worktrees even when their directory names match.
    """
    if action in {"promote", "deploy"}:
        raw = require_output(["git", "rev-parse", "--path-format=absolute", "--git-common-dir", "--git-dir"],
                             cwd=repo_root).splitlines()
        if len(raw) != 2:
            raise ValueError("Git did not identify the checkout for its failure report.")
        common, checkout = (pathlib.Path(value).resolve(strict=True) for value in raw)
        if checkout == common:
            scope = "primary"
        elif checkout.parent == common / "worktrees":
            scope = "worktree-" + checkout.name
        else:
            raise ValueError("Git reported a checkout outside its registered worktrees.")
        directory = common / "ceratops" / "_operation-reports" / scope / action
        if directory.resolve() != directory:
            raise ValueError(f"Checkout report directory is redirected: {directory}")
        return directory
    if project_roots is None:
        primary = operation_report_root(repo_root)
        project = project_task_temp_root(primary)
    else:
        primary, project = project_roots
    task = (task_root or project / repo_root.name).expanduser().absolute()
    if task.parent != project:
        raise ValueError(f"Report directory must be one task directory under {project}.")
    if repo_root.resolve() != primary and task.name != repo_root.name:
        raise ValueError("Report directory belongs to another worktree.")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", action):
        raise ValueError("Report operation must be a single named directory.")
    directory = task / "_operation-reports" / action
    if directory.resolve() != directory or any(
        item.exists() and not item.is_dir() for item in (task, directory.parent, directory)
    ):
        raise ValueError(f"Report directory must be an unredirected directory: {directory}")
    return directory


def _read_failure_report(path: pathlib.Path) -> dict[str, Any]:
    """Read unresolved failures to retain them when another check fails."""
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
        raise ValueError(f"Failure report is redirected or not a regular file: {path}")
    try:
        report = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    if (
        not isinstance(report, dict)
        or set(report) - {"unresolved_operations"} != {"schema", "failures", "successful_result_paths"}
        or report["schema"] != "ceratops-lifecycle-failure-report.v1"
        or not isinstance(report["failures"], dict)
        or not isinstance(report.get("unresolved_operations", {}), dict)
        or not (report["failures"] or report.get("unresolved_operations"))
        or not isinstance(report["successful_result_paths"], list)
    ):
        raise ValueError(f"Cannot read unresolved failures from {path}.")
    return report


def write_failure_report(
    task_root: pathlib.Path | None, *, repo_root: pathlib.Path, action: str,
    failures: dict[str, Any], successful_result_paths: tuple[str, ...] = (),
    resolved_failures: tuple[str, ...] = (), unfinished: dict[str, Any] | None = None,
) -> pathlib.Path:
    """Keep one current report, carrying unfixed failures into its replacement.

    Failure keys are existing command/check IDs, never attempt IDs. A requesting
    workflow may supply IDs whose work has succeeded; advancing a phase does
    not resolve anything. Successful results are referenced, not copied.
    The writer chooses failures.json. Atomic replacement preserves the previous
    failures if writing is interrupted; no report ownership label is needed.
    """
    selected = operation_report_directory(task_root, repo_root, action) / "failures.json"
    if not (failures or unfinished) or any(not isinstance(key, str) or not key for key in failures):
        raise ValueError("A failure report requires named failed work.")
    previous = _read_failure_report(selected)
    remaining = {
        key: value for key, value in previous.get("failures", {}).items()
        if key not in resolved_failures
    }
    outstanding = {**(unfinished or {}), **previous.get("unresolved_operations", {})}
    report = sanitize_for_output({
        "schema": "ceratops-lifecycle-failure-report.v1",
        **({"unresolved_operations": outstanding} if outstanding else {}),
        "failures": {**remaining, **failures},
        "successful_result_paths": sorted({
            *previous.get("successful_result_paths", []), *successful_result_paths,
        }),
    }, retain_diagnostics=True)
    _write_report_bytes(selected, (json.dumps(report, ensure_ascii=True, indent=2) + "\n").encode("utf-8"))
    return selected


def successful_result_paths(value: Any) -> tuple[str, ...]:
    """Extract existing result references, without reading or copying accepted files."""
    paths: set[str] = set()
    if isinstance(value, dict):
        if str(value.get("status", value.get("result", ""))).lower() in {"ok", "passed", "completed", "success", "reused"}:
            for key in ("path", "result_path", "receipt_path", "evidence_file"):
                if isinstance(value.get(key), str):
                    paths.add(value[key])
            # Reusable checks retain their original reference without adding a
            # status to it; the completed operation supplies that status.
            reference = value.get("check_result")
            if isinstance(reference, dict) and isinstance(reference.get("path"), str):
                paths.add(reference["path"])
        for key in ("successful_result_paths", "committedResultPaths"):
            paths.update(item for item in value.get(key, []) if isinstance(item, str))
        for item in value.values():
            paths.update(successful_result_paths(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            paths.update(successful_result_paths(item))
    return tuple(sorted(paths))


_FINISHED_REPORT_STATES = {"completed", "passed", "ok", "success", "reused", "ready", "shipped", "already_shipped", "no_op"}
_OPERATION_REPORT_CONTAINERS = ("results", "operations", "promotion", "deployment", "release_publication", "deferred_handoffs")


def _operation_report_work(value: Any, *, pending: bool) -> set[str]:
    """Read operation identities, never infer completion from a nested receipt."""
    found: set[str] = set()
    if not isinstance(value, dict):
        return found
    if pending:
        found.update(item for item in value.get("pending_operations", [])
                     if isinstance(item, str) and item)
    operation = value.get("operation")
    finished = value.get("status") in _FINISHED_REPORT_STATES
    if value.get("handoff") and not value.get("handoff_completed"):
        finished = False
    if (isinstance(operation, str) and operation and finished != pending
            and value.get("status") != "no_op"):
        found.add(operation + ("#" + value["check_group"] if value.get("check_group") else ""))
    for key in _OPERATION_REPORT_CONTAINERS:
        child = value.get(key)
        for item in child if isinstance(child, list) else [child]:
            found.update(_operation_report_work(item, pending=pending))
    if not pending and finished and not value.get("deferred_handoffs"):
        for operation in value.get("completed_operations", []):
            matching = [item for item in value.get("results", [])
                        if isinstance(item, dict) and item.get("operation") == operation]
            if matching and all(item.get("status") == "completed" and not (
                item.get("handoff") and not item.get("handoff_completed")
            ) for item in matching):
                found.add(operation)
    return found


def completed_operation_report_ids(result: dict[str, Any]) -> tuple[str, ...]:
    """Return actual completed work, including complete grouped-check operations."""
    return tuple(_operation_report_work(result, pending=False))


def _remove_report_staging(path: pathlib.Path) -> None:
    """Remove only this output's reserved staging file after writers stop."""
    # The selected report owns this reserved staging name. A fresh call may
    # discard unpublished bytes only after all local writers are known stopped.
    staging = path.with_name("." + path.name + ".operation-report.tmp")
    if staging.exists():
        if (not release_lock_module().local_commands_stopped() or staging.is_symlink()
                or staging.is_junction() or not staging.is_file() or staging.stat().st_nlink != 1):
            raise ValueError(f"Report staging file is busy or redirected: {staging}")
        staging.unlink()


def _write_report_bytes(path: pathlib.Path, data: bytes) -> None:
    """Publish one complete snapshot; interruption leaves the previous one usable."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _remove_report_staging(path)
    staging = path.with_name("." + path.name + ".operation-report.tmp")
    created = False
    try:
        with staging.open("xb") as stream:
            created = True
            stream.write(data)
        staging.replace(path)
    finally:
        if created:
            staging.unlink(missing_ok=True)


def update_failure_export(path: pathlib.Path, result: dict[str, Any], *, failed: bool) -> None:
    """Maintain the operation CLI's explicitly requested failure export.

    Failure atomically replaces the raw result; success removes that output.
    The caller owns the path and lifetime. Its location relative to task-temp
    settings does not change this behavior; sibling files are never scanned.
    An interrupted save's staging is retired even when current evidence already
    matches or the new run succeeds.
    """
    selected = path.expanduser().absolute()
    if (selected.resolve() != selected or selected.is_symlink() or selected.is_junction()
            or (selected.exists() and (not selected.is_file() or selected.stat().st_nlink != 1))):
        raise ValueError(f"Failure export must be a regular unredirected file: {selected}")
    _remove_report_staging(selected)
    if failed:
        data = (json.dumps(result, indent=2) + "\n").encode("utf-8")
        if selected.is_file() and selected.read_bytes() == data:
            return
        _write_report_bytes(selected, data)
    else:
        selected.unlink(missing_ok=True)


def operation_report_root(repo_root: pathlib.Path) -> pathlib.Path:
    """Capture the primary checkout before a successful workflow removes sources.

    Recording a preflight failure also works for an existing non-Git directory;
    that logical repository owns only its own external task-temp namespace.
    """
    root = repo_root.expanduser().resolve()
    if root.is_dir():
        try:
            response = run_command(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=root)
        except OSError:
            return root  # A missing Git executable must not hide a preflight error.
        if response.returncode == 0:
            common = pathlib.Path(response.stdout.strip()).resolve()
            if common.name == ".git":
                return common.parent
    return root


def retire_checkout_failures(repo_root: pathlib.Path, action: str | None = None) -> None:
    """An action retires its checkout's report. Ship retires both reports only for vanished checkouts."""
    if action is not None:
        directories = [operation_report_directory(None, repo_root, action)]
        root = directories[0].parents[1]
    else:
        common = pathlib.Path(require_output(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=repo_root,
        ).strip()).resolve(strict=True)
        root = common / "ceratops" / "_operation-reports"
        if root.resolve() != root:
            raise ValueError(f"Checkout report root is redirected: {root}")
        if not root.is_dir():
            return
        directories = []
        for scope in root.glob("worktree-*"):
            if not scope.is_dir() or scope.is_symlink() or scope.is_junction():
                continue
            name = scope.name.removeprefix("worktree-")
            if not name or name in {".", ".."}:
                continue
            # Git retains registrations for locked and temporarily unavailable worktrees.
            registration = common / "worktrees" / name
            try:
                registration.lstat()
            except FileNotFoundError:
                directories.extend(scope / kind for kind in ("promote", "deploy"))
    for directory in directories:
        if directory.resolve() != directory:
            raise ValueError(f"Checkout report directory is redirected: {directory}")
        path = directory / "failures.json"
        _remove_report_staging(path)
        if path.is_symlink() or path.is_junction() or (path.exists() and not path.is_file()):
            raise ValueError(f"Cannot remove redirected failure report: {path}")
        path.unlink(missing_ok=True)
        for folder in (directory, directory.parent, root):
            try:
                folder.rmdir()
            except FileNotFoundError:
                continue
            except OSError as exc:
                if exc.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                    break
                raise


def _publish_report_cleanup_errors(result: dict[str, Any], errors: dict[str, str]) -> None:
    """Keep path-scoped cleanup debt across independent successful suboperations."""
    if errors:
        result["report_cleanup_errors"] = errors
        result["report_cleanup_error"] = "; ".join(f"{path}: {message}" for path, message in errors.items())
    else:
        result.pop("report_cleanup_errors", None)
        result.pop("report_cleanup_error", None)


def write_operation_report(
    task_root: pathlib.Path | None, result: dict[str, Any], *, repo_root: pathlib.Path,
    action: str, pending_operations: tuple[str, ...] = (),
) -> pathlib.Path | None:
    """Record unfinished operations in the failure report. Success needs no file."""
    if action in {"promote", "deploy"}:
        if result.get("status") in _FINISHED_REPORT_STATES | {
            "decision_required", "version_decision_required", "pending_work", "handoff_required", "deferred_handoff",
        }:
            return None
        directory = operation_report_directory(task_root, repo_root, action)
        path = directory / "failures.json"
        if str(path) in (result.get("diagnostic_output"), result.get("operation_report")):
            return path
        return write_failure_report(task_root, repo_root=repo_root, action=action, failures={action: result},
                                    successful_result_paths=successful_result_paths(result))
    unresolved = _operation_report_work(result, pending=True)
    if not unresolved and not pending_operations and result.get("status") in {
        "decision_required", "version_decision_required", "pending_work", "handoff_required", "deferred_handoff",
    }:
        return None
    if not unresolved and result.get("status") not in _FINISHED_REPORT_STATES:
        unresolved.update(pending_operations or (action,))
    completed = set(completed_operation_report_ids(result))
    if result.get("status") in _FINISHED_REPORT_STATES and not unresolved:
        completed.add(action)
    remove_resolved_failures(
        result, report_directory=task_root, repo_root=repo_root, action=action,
        resolved_failures=tuple(completed),
        resolved_prefixes=tuple(key + ":" for key in completed),
    )
    if not unresolved:
        return None
    cause_fields = ("status", "message", "phase", "failed_step", "command", "exit_code", "causes",
                    "diagnostic", "diagnostic_output", "diagnostic_outputs", "command_output", "next_command")
    cause = {key: result[key] for key in cause_fields if key in result}
    return write_failure_report(task_root, repo_root=repo_root, action=action, failures={},
                                successful_result_paths=successful_result_paths(result),
                                unfinished=dict.fromkeys(sorted(unresolved), cause))


def remove_resolved_failures(
    result: dict[str, Any], *, report_directory: pathlib.Path | None,
    repo_root: pathlib.Path, action: str, resolved_failures: tuple[str, ...] = (),
    resolved_prefixes: tuple[str, ...] = (), action_finished: bool = False,
    project_roots: tuple[pathlib.Path, pathlib.Path] | None = None,
) -> None:
    """Only completing the owning Promote or Deploy clears its entire report."""
    if action in {"promote", "deploy"}:
        if action_finished:
            try:
                retire_checkout_failures(repo_root, action)
            except (OSError, ValueError, CommandError) as exc:
                _publish_report_cleanup_errors(result, {action: sanitize_for_output(str(exc))})
        return
    if not release_lock_module().local_commands_stopped():
        return
    errors = dict(result.get("report_cleanup_errors", {}))
    failed_path = report_directory or repo_root
    try:
        directory = operation_report_directory(report_directory, repo_root, action, project_roots=project_roots)
        task_root = directory.parent.parent
        owned = directory.parent
        for path in ([directory / "failures.json", directory / ".failures.json.operation-report.tmp"] if directory.is_dir() else []):
            failed_path = path
            if path.name.endswith(".operation-report.tmp"):
                path.unlink(missing_ok=True)
                errors.pop(str(path), None)
                continue
            document = _read_failure_report(path)
            if not document:
                continue
            unfinished = document.get("unresolved_operations", {})
            completed = {key for key in unfinished if key in resolved_failures or key.startswith(resolved_prefixes)}
            # A standalone retry may finish an operation reported by Promote.
            # Unrelated failures of another action keep their own lifecycle.
            cleared = {key for key in document["failures"]
                       if (path.parent == directory and (key in resolved_failures or key.startswith(resolved_prefixes)))
                       or key in completed or key.startswith(tuple(operation + ":" for operation in completed))}
            if not completed and not cleared:
                continue
            document["failures"] = {key: value for key, value in document["failures"].items() if key not in cleared}
            remaining = {key: value for key, value in unfinished.items() if key not in completed}
            if remaining:
                document["unresolved_operations"] = remaining
            else:
                document.pop("unresolved_operations", None)
            if document["failures"] or remaining:
                document["successful_result_paths"] = sorted({
                    *document["successful_result_paths"], *successful_result_paths(result),
                })
                _write_report_bytes(path, (json.dumps(document, indent=2) + "\n").encode("utf-8"))
            else:
                path.unlink(missing_ok=True)
            errors.pop(str(path), None)
        if owned.is_dir():
            for folder in (directory, owned):
                if folder.is_dir() and not folder.is_symlink() and not folder.is_junction():
                    try:
                        folder.rmdir()
                    except FileNotFoundError:
                        pass
                    except OSError as exc:
                        if exc.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
                            raise
        for path in tuple(errors):
            previous = pathlib.Path(path)
            if previous == task_root or (previous.is_relative_to(task_root / "_operation-reports") and not previous.exists()):
                errors.pop(path)
        _publish_report_cleanup_errors(result, errors)
    except (OSError, ValueError, CommandError) as exc:
        errors[str(failed_path)] = sanitize_for_output(str(exc))
        _publish_report_cleanup_errors(result, errors)


def report_phase(phase: str, *, enabled: bool) -> None:
    """Flush an observational phase event; the terminal result remains separate."""
    if enabled:
        print(json.dumps({
            "schema": "ceratops-lifecycle-progress.v1",
            "phase": _clip(sanitize_for_output(phase), 500),
        }, separators=(",", ":")), flush=True)


def _child_report_paths(value: Any, repo_root: pathlib.Path) -> list[str]:
    """Use only explicit child diagnostic references; never mistake a receipt for one."""
    paths: set[str] = set()
    if isinstance(value, dict):
        if str(value.get("status", value.get("result", ""))).lower() in {"ok", "passed", "completed", "success", "reused"}:
            return []
        for key in ("diagnostic_output", "evidence_file"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate:
                selected = (repo_root / candidate).resolve()
                if selected.is_file():
                    paths.add(str(selected))
        diagnostic = value.get("diagnostic")
        if isinstance(diagnostic, dict) and isinstance(diagnostic.get("path"), str):
            selected = (repo_root / diagnostic["path"]).resolve()
            if selected.is_file():
                paths.add(str(selected))
        for item in value.values():
            paths.update(_child_report_paths(item, repo_root))
    elif isinstance(value, (list, tuple)):
        for item in value:
            paths.update(_child_report_paths(item, repo_root))
    return sorted(paths)


def report_failure(
    payload: dict[str, Any], *, report_directory: pathlib.Path | None,
    repo_root: pathlib.Path, action: str, failure_id: str | None = None,
    stdout: str | None = None, stderr: str | None = None,
    successful_results: Any = (),
    output_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Save full diagnostics before shortening a failure, or return them intact.

    Without a selected path (or if its write fails), the response stays complete.
    Child commands that already supply a complete report keep their own file
    and cleanup owner. Observational reports never select or resume execution.
    """
    full = dict(payload)
    if stdout is not None or stderr is not None:
        full["command_output"] = {"stdout": stdout or "", "stderr": stderr or ""}
    structured_output = []
    for output in (stdout, stderr):
        try:
            structured_output.append(json.loads(output or ""))
        except (ValueError, RecursionError):
            pass
    paths = successful_result_paths((full, successful_results, structured_output))
    if paths:
        full["successful_result_paths"] = list(paths)
    full = sanitize_for_output(full, retain_diagnostics=True)
    child_paths = _child_report_paths((payload, structured_output), output_root or repo_root)
    if action in {"promote", "deploy"} and child_paths:
        try:
            own_path = operation_report_directory(report_directory, repo_root, action) / "failures.json"
            if str(own_path) not in child_paths:
                full["diagnostic_outputs"] = list(child_paths)
                child_paths = []
        except (OSError, ValueError, CommandError) as exc:
            full["report_write_error"] = sanitize_for_output(str(exc))
            return full
    if not child_paths:
        if report_directory is None and action not in {"promote", "deploy"}:
            return full
        try:
            child_paths = [str(write_failure_report(
                report_directory, repo_root=repo_root, action=action,
                failures={failure_id or action: full}, successful_result_paths=paths,
            ))]
        except (OSError, ValueError, CommandError) as exc:
            full["report_write_error"] = sanitize_for_output(str(exc))
            return full
    # Keep routing/decision context and accepted-result identities intact. Only
    # bulk diagnostics are replaced with a path to their complete contents.
    response = {
        key: value for key, value in full.items()
        if key not in {"command_output", "diagnostic", "stdout_tail", "stderr_tail", "causes"}
    }
    message = str(full.get("message", "Required command failed."))
    diagnostic = full.get("diagnostic")
    cause = diagnostic.get("message") if isinstance(diagnostic, dict) else None
    if isinstance(cause, str) and cause.strip() and cause not in message:
        message += "\n" + cause
    response["message"] = _clip(message, 2000)
    if "diagnostic" in full:
        response["diagnostic"] = {
            "message": response["message"],
            **({"exit_code": full["diagnostic"]["exit_code"]}
               if isinstance(full["diagnostic"], dict) and "exit_code" in full["diagnostic"] else {}),
        }
    response["diagnostic_output"] = child_paths[0]
    if len(child_paths) > 1:
        response["diagnostic_outputs"] = child_paths
    return response


@contextmanager
def capture_failure_report(
    report_directory: pathlib.Path | None, *, repo_root: pathlib.Path, action: str,
    failure_id: str | None = None,
):
    """Enrich failures from direct workflow calls without changing their exception types."""
    try:
        yield
    except Exception as exc:
        if not getattr(exc, "release_not_started", False):
            payload = describe_command_failure(exc)
            if action == "promote":
                action = {"deployment": "deploy", "shipping": "ship"}.get(str(payload.get("phase") or ""), action)
            if payload.get("status") in {"pending_work", "handoff_required", "deferred_handoff",
                                          "decision_required", "version_decision_required"}:
                raise
            if isinstance(payload.get("blocker"), dict) and payload["blocker"].get("kind") == "review_threads":
                raise
            cause: BaseException | None = exc
            seen = set()
            causes = []
            completed = None
            while cause is not None and id(cause) not in seen:
                seen.add(id(cause))
                result = getattr(cause, "completed", None)
                if result is not None:
                    completed = result
                    causes.append({
                        "message": str(cause), "command": result.args,
                        "exit_code": result.returncode,
                        "stdout": result.stdout, "stderr": result.stderr,
                    })
                cause = cause.__cause__
            if causes:
                payload["causes"] = causes
            if completed is not None:
                payload["command"] = completed.args
                payload["exit_code"] = completed.returncode
            exc.__dict__["payload"] = report_failure(
                payload, report_directory=report_directory, repo_root=repo_root,
                action=action, failure_id=failure_id,
                stdout=completed.stdout if completed else None,
                stderr=completed.stderr if completed else None,
            )
        raise


def _tail(completed: subprocess.CompletedProcess[str]) -> str:
    return failure_excerpt(
        "\n".join((completed.stdout or "", completed.stderr or "")),
    ) or ""


def require_output(args: list[str], *, cwd: pathlib.Path) -> str:
    """Return stdout or preserve the failed result with a concise explanation."""

    try:
        completed = run_command(args, cwd=cwd)
    except OSError as exc:
        raise CommandError(f"{args[0]} could not start: {type(exc).__name__}: {exc}") from exc
    if completed.returncode:
        detail = _tail(completed)
        suffix = f"\n{detail}" if detail else ""
        raise CommandError(
            f"{_clip(' '.join(args), 300)} failed (exit {completed.returncode}){suffix}",
            completed=completed,
        )
    return completed.stdout.strip()


def require_success(args: list[str], *, cwd: pathlib.Path) -> None:
    """Require a successful native command while suppressing routine output."""

    require_output(args, cwd=cwd)


def run_progress_command(
    args: list[str],
    *,
    cwd: pathlib.Path,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Capture command results and immediately forward declared test-status lines.

    stdout remains exclusively the child's result. stderr is drained concurrently
    and retained in full for diagnostics. Runner status lines reach the live
    display; per-check selection records stay captured with the result instead
    of flooding the observer. No status controls execution or acceptance.
    """
    stderr: list[str] = []
    read_errors: list[OSError] = []
    with subprocess.Popen(
        args, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
    ) as process:
        assert process.stdout is not None and process.stderr is not None

        def drain() -> None:
            assert process.stderr is not None
            try:
                for line in process.stderr:
                    stderr.append(line)
                    if line.startswith("[tests] ") and not line.startswith("[tests] selection "):
                        try:
                            sys.stderr.write(line)
                            sys.stderr.flush()
                        except (OSError, ValueError):
                            pass  # A closed observer must not block pipe drainage.
            except OSError as exc:
                read_errors.append(exc)

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        try:
            stdout = process.stdout.read()
            code = process.wait()
        except BaseException:
            process.kill()
            process.wait()
            raise
        finally:
            reader.join()
        if read_errors:
            raise read_errors[0]
    return subprocess.CompletedProcess(args, code, stdout, "".join(stderr))
