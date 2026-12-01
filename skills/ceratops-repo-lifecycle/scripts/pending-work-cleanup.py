"""Bound selected-work directory cleanup and preserve active update state.

Callers validate a recorded worktree or task-temp identity before requesting
deletion. This module checks real directory boundaries and never follows links
while preparing a tree for removal.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import shutil
import stat
import uuid
from typing import Any

import psutil
from github_pr_workflow.command import (
    CommandError,
    project_task_temp_root,
    require_output,
)


class PendingWorkError(RuntimeError):
    """Raised when selected-scope persistence or cleanup is unsafe."""


def _inside(path: pathlib.Path, parent: pathlib.Path) -> bool:
    try:
        path.relative_to(parent)
    except ValueError:
        return False
    return True


def _lstat(path: pathlib.Path) -> os.stat_result | None:
    """Distinguish an absent path from an inaccessible cleanup target."""

    try:
        return os.lstat(path)
    except FileNotFoundError:
        return None


def _is_reparse(path: pathlib.Path, attributes: os.stat_result) -> bool:
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return path.is_symlink() or bool(
        getattr(attributes, "st_file_attributes", 0) & reparse_flag
    )


def _retire_worktree_check_results(
    repo_root: pathlib.Path, worktree: pathlib.Path | None, *,
    directory: pathlib.Path | None = None, apply: bool = True,
    expected_directory: tuple[int, int] | None = None,
) -> pathlib.Path | None:
    """Read the recorded checkout in preview and retire its disposable results on apply.

    A durable worktree removal can outlive both the checkout and its last result
    file. Its exact path (and the original store inode for a pre-existing orphan)
    lets a retry remove the empty directory. A newly discovered empty directory
    has no evidence of ownership. Accepted build receipts and tags live elsewhere.
    """
    common = _common_git_dir(repo_root)
    stores = common / "ceratops/results/repository-checks"
    if directory is None:
        assert worktree is not None
        digest = hashlib.sha256(os.path.normcase(str(worktree)).encode()).hexdigest()
        directory = stores / digest
    if directory.parent != stores or directory != directory.resolve():
        raise PendingWorkError(f"Worktree check-result directory is redirected: {directory}")
    attributes = _lstat(directory)
    if attributes is None:
        return None
    if not stat.S_ISDIR(attributes.st_mode) or _is_reparse(directory, attributes):
        raise PendingWorkError(f"Worktree check-result directory is redirected: {directory}")
    store_identity = (attributes.st_dev, attributes.st_ino)
    if expected_directory is not None and store_identity != expected_directory:
        raise PendingWorkError(f"Worktree check-result directory was replaced: {directory}")
    files = sorted(directory.iterdir())
    file_stamps = {}
    recorded_owner = None
    for path in files:
        attributes = path.lstat()
        if (path.name not in {"check_results.json", ".check_results.in_process.json"}
                or not stat.S_ISREG(attributes.st_mode)
                or _is_reparse(path, attributes) or attributes.st_nlink != 1):
            raise PendingWorkError(f"Worktree check-result path is not an owned regular file: {path}")
        file_stamps[path] = (attributes.st_dev, attributes.st_ino, attributes.st_size, attributes.st_mtime_ns)
        with path.open("rb") as stream:
            while line := stream.readline(64 * 1024 * 1024 + 1):
                if len(line) > 64 * 1024 * 1024:
                    raise PendingWorkError(f"Cannot read the full check-result ownership record: {path}")
                if not line.endswith(b"\n"):
                    break  # A torn trailing append supplies no ownership evidence.
                try:
                    record = json.loads(line)
                except (ValueError, RecursionError) as exc:
                    raise PendingWorkError(f"Cannot read the recorded check-result owner: {path}") from exc
                owner = record.get("worktree") if isinstance(record, dict) else None
                if (not isinstance(record, dict) or record.get("schema") != "ceratops-current-check-results.v1"
                        or not isinstance(owner, dict) or not isinstance(owner.get("path"), str)):
                    raise PendingWorkError(f"Check results lack a recorded checkout: {path}")
                candidate = pathlib.Path(owner["path"])
                digest = hashlib.sha256(os.path.normcase(str(candidate)).encode()).hexdigest()
                if (not candidate.is_absolute() or candidate != candidate.resolve()
                        or digest != directory.name or digest != owner.get("id")
                        or (worktree is not None and worktree != candidate)
                        or (recorded_owner is not None and recorded_owner != candidate)):
                    raise PendingWorkError(f"Check results identify a different checkout: {path}")
                recorded_owner = candidate
    if recorded_owner is None and (worktree is None or files):
        raise PendingWorkError(f"Cannot establish the checkout that owns {directory}")
    owner_path = recorded_owner or worktree
    assert owner_path is not None
    for path in [*files, directory]:
        if _lstat(owner_path) is not None or owner_path in _registered_worktree_paths(repo_root):
            if not apply:
                return None
            raise PendingWorkError(f"Worktree check results still have a live owner: {owner_path}")
        if not apply:
            return owner_path
        current = directory.lstat()
        if (current.st_dev, current.st_ino) != store_identity or _is_reparse(directory, current):
            raise PendingWorkError(f"Worktree check-result directory was replaced: {directory}")
        if path == directory:
            path.rmdir()
        else:
            attributes = _lstat(path)
            if attributes is None:
                continue
            if (attributes.st_dev, attributes.st_ino, attributes.st_size, attributes.st_mtime_ns) != file_stamps[path]:
                raise PendingWorkError(f"Worktree check-result file changed during cleanup: {path}")
            path.unlink(missing_ok=True)
    return owner_path


def _cleanup_boundary(
    path: pathlib.Path,
    boundary_names: set[str],
) -> pathlib.Path:
    """Resolve the nearest named ancestor that empty cleanup must preserve."""

    if not path.is_absolute():
        raise PendingWorkError(f"Cleanup path must be absolute: {path}")
    boundary = next(
        (
            candidate
            for candidate in (path, *path.parents)
            if candidate.name.casefold() in boundary_names
        ),
        None,
    )
    if boundary is None:
        names = ", ".join(sorted(boundary_names))
        raise PendingWorkError(f"Cleanup path has no {names} directory boundary: {path}")
    attributes = _lstat(boundary)
    if attributes is None or not stat.S_ISDIR(attributes.st_mode):
        raise PendingWorkError(f"Cleanup boundary is not a directory: {boundary}")
    if _is_reparse(boundary, attributes):
        raise PendingWorkError(f"Cleanup boundary is a reparse point: {boundary}")
    return boundary


def _remove_empty_parents(
    path: pathlib.Path,
    *,
    boundary_names: set[str],
) -> None:
    """Remove empty real directories below, but never including, a named boundary."""

    boundary = _cleanup_boundary(path, boundary_names)
    current = path
    while current != boundary:
        attributes = _lstat(current)
        if attributes is None:
            current = current.parent
            continue
        if not stat.S_ISDIR(attributes.st_mode) or _is_reparse(current, attributes):
            raise PendingWorkError(f"Empty-folder cleanup target is unsafe: {current}")
        try:
            if any(current.iterdir()):
                return
            current.rmdir()
        except OSError as exc:
            raise PendingWorkError(
                f"Could not remove empty cleanup directory {current}: {exc}"
            ) from exc
        current = current.parent


def _remove_tree(root: pathlib.Path) -> None:
    """Remove one caller-validated tree, clearing Windows read-only Git objects.

    The scoped finalizer owns this cleanup. Links inside the tree are left for
    ``shutil.rmtree`` to unlink; their targets are never traversed or changed.
    """

    attributes = _lstat(root)
    if (
        attributes is None
        or not root.is_absolute()
        or not stat.S_ISDIR(attributes.st_mode)
        or _is_reparse(root, attributes)
    ):
        raise PendingWorkError(f"Tree cleanup target is not a real directory: {root}")
    if os.name == "nt":
        canonical_root = root.resolve(strict=True)
        readonly_flag = stat.FILE_ATTRIBUTE_READONLY
        for current, directory_names, file_names in os.walk(root, followlinks=False):
            directory = pathlib.Path(current)
            current_attributes = _lstat(directory)
            if (
                current_attributes is None
                or not stat.S_ISDIR(current_attributes.st_mode)
                or _is_reparse(directory, current_attributes)
                or not _inside(directory.resolve(strict=True), canonical_root)
            ):
                raise PendingWorkError(f"Tree cleanup crossed its boundary: {directory}")
            for name in directory_names[:]:
                child = directory / name
                child_attributes = _lstat(child)
                if child_attributes is None:
                    raise PendingWorkError(f"Tree cleanup path disappeared: {child}")
                if _is_reparse(child, child_attributes):
                    directory_names.remove(name)
                    continue
                if not stat.S_ISDIR(child_attributes.st_mode):
                    raise PendingWorkError(f"Tree cleanup path is not a directory: {child}")
            for name in file_names:
                child = directory / name
                child_attributes = _lstat(child)
                if child_attributes is None:
                    raise PendingWorkError(f"Tree cleanup path disappeared: {child}")
                if _is_reparse(child, child_attributes):
                    continue
                if not stat.S_ISREG(child_attributes.st_mode):
                    raise PendingWorkError(f"Tree cleanup path is not a regular file: {child}")
                if getattr(child_attributes, "st_file_attributes", 0) & readonly_flag:
                    os.chmod(child, child_attributes.st_mode | stat.S_IWRITE)
            if getattr(current_attributes, "st_file_attributes", 0) & readonly_flag:
                os.chmod(directory, current_attributes.st_mode | stat.S_IWRITE)
    shutil.rmtree(root)


def _remove_matching_task_temp_directories(
    repo_root: pathlib.Path,
    task_temp_root: pathlib.Path,
    *,
    worktree_name: str,
    thread_id: str | None,
) -> None:
    """Remove unambiguous task directories after selected worktree retirement.

    A worktree name owns only an exact directory name. A canonical thread UUID
    may own its exact name or a ``UUID-`` suffix because the full UUID plus the
    delimiter cannot collide with another worktree-name prefix. Skill-update
    checkpoints have their own owner beneath Git's common directory.
    """

    canonical_root = project_task_temp_root(repo_root)
    if task_temp_root != canonical_root:
        raise PendingWorkError("Residual-cleanup record has an unexpected task-temp root.")
    attributes = _lstat(task_temp_root)
    if attributes is None:
        return
    _cleanup_boundary(task_temp_root, {canonical_root.parent.name.casefold()})
    if not stat.S_ISDIR(attributes.st_mode) or _is_reparse(task_temp_root, attributes):
        raise PendingWorkError(f"Task-temp root is not a real directory: {task_temp_root}")
    exact_names = {worktree_name.casefold()}
    thread_prefix = None
    if isinstance(thread_id, str) and thread_id:
        folded_thread = thread_id.casefold()
        exact_names.add(folded_thread)
        thread_prefix = f"{folded_thread}-"

    def matches_recorded_identity(candidate: pathlib.Path) -> bool:
        folded_name = candidate.name.casefold()
        return folded_name in exact_names or (
            thread_prefix is not None and folded_name.startswith(thread_prefix)
        )

    for candidate in sorted(task_temp_root.iterdir(), key=lambda item: item.name.casefold()):
        if not matches_recorded_identity(candidate):
            continue
        candidate_attributes = _lstat(candidate)
        if candidate_attributes is None:
            continue
        if _is_reparse(candidate, candidate_attributes):
            raise PendingWorkError(f"Matching task-temp directory is a reparse point: {candidate}")
        if not stat.S_ISDIR(candidate_attributes.st_mode):
            continue
        _remove_tree(candidate)
        if _lstat(candidate) is not None:
            raise PendingWorkError(f"Task-temp directory still exists after cleanup: {candidate}")
    for candidate in task_temp_root.iterdir():
        if not matches_recorded_identity(candidate):
            continue
        candidate_attributes = _lstat(candidate)
        if candidate_attributes is not None and (
            stat.S_ISDIR(candidate_attributes.st_mode)
            or _is_reparse(candidate, candidate_attributes)
        ):
            raise PendingWorkError(
                f"Matching task-temp directory still exists after cleanup: {candidate}"
            )
    _remove_empty_parents(task_temp_root, boundary_names={canonical_root.parent.name.casefold()})


def _git(repo_root: pathlib.Path, *args: str) -> list[str]:
    return ["git", "-C", str(repo_root), *args]


def _common_git_dir(repo_root: pathlib.Path) -> pathlib.Path:
    raw = require_output(
        _git(repo_root, "rev-parse", "--git-common-dir"), cwd=repo_root
    ).splitlines()[0]
    path = pathlib.Path(raw)
    if not path.is_absolute():
        path = repo_root / path
    return path.resolve()


def _atomic_temporary_path(path: pathlib.Path) -> pathlib.Path:
    """Return the exact helper-owned sibling used for one atomic write."""

    return path.with_suffix(".tmp")


def _write_removal_record(path: pathlib.Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = _atomic_temporary_path(path)
    temporary.write_text(
        json.dumps(record, separators=(",", ":"), sort_keys=True),
        encoding="utf-8",
    )
    os.replace(temporary, path)


def _remove_completed_state_file(path: pathlib.Path) -> None:
    """Retire one state file and only its exact atomic-write sibling."""

    temporary = _atomic_temporary_path(path)
    try:
        temporary.unlink(missing_ok=True)
        path.unlink(missing_ok=True)
    except OSError as exc:
        raise PendingWorkError(
            f"Could not remove completed state {path}: {exc}"
        ) from exc
    if (
        temporary.exists()
        or temporary.is_symlink()
        or path.exists()
        or path.is_symlink()
    ):
        raise PendingWorkError(f"Completed state cleanup left an artifact: {path}")


def _worktree_thread_id(worktree: pathlib.Path) -> str | None:
    """Read the canonical thread UUID before Git removes its worktree metadata."""

    marker = worktree / ".codex-thread"
    attributes = _lstat(marker)
    if attributes is None:
        return None
    if not stat.S_ISREG(attributes.st_mode) or _is_reparse(marker, attributes):
        raise PendingWorkError(f"Worktree thread marker is not a regular file: {marker}")
    try:
        value = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PendingWorkError(f"Could not read worktree thread marker {marker}: {exc}") from exc
    raw_id = value.get("id") if isinstance(value, dict) else None
    if not isinstance(raw_id, str) or not raw_id:
        raise PendingWorkError(f"Worktree thread marker has no valid ID: {marker}")
    try:
        return str(uuid.UUID(raw_id))
    except ValueError as exc:
        raise PendingWorkError(f"Worktree thread marker has an invalid ID: {marker}") from exc


def _worktree_cleanup_root(path: pathlib.Path) -> pathlib.Path | None:
    """Return the exact cleanup parent only inside a ``worktrees`` tree.

    Worktrees may be registered anywhere. Automatic deletion is deliberately
    narrower: the resolved worktree's direct parent must itself be beneath a
    directory component named ``worktrees`` (case-insensitive for Windows).
    """

    if not path.is_absolute():
        return None
    parent = path.parent
    if not any(part.casefold() == "worktrees" for part in parent.parts):
        return None
    return parent


def _validate_worktree_path(
    path: pathlib.Path,
    expected_root: pathlib.Path,
    *,
    allow_inaccessible: bool,
) -> None:
    """Confine cleanup to one normalized non-reparse ``worktrees`` child."""

    if (
        path != path.resolve()
        or expected_root != expected_root.resolve()
        or _worktree_cleanup_root(path) != expected_root
        or not _inside(path, expected_root)
        or path == expected_root
    ):
        raise PendingWorkError("Recorded worktree is outside the expected root.")
    root_attributes = _lstat(expected_root)
    if root_attributes is None:
        raise PendingWorkError("Expected worktree root does not exist.")
    if _is_reparse(expected_root, root_attributes):
        raise PendingWorkError("Expected worktree root is a reparse point.")
    try:
        attributes = _lstat(path)
    except PermissionError:
        if allow_inaccessible:
            return
        raise
    if attributes is not None and _is_reparse(path, attributes):
        raise PendingWorkError("Recorded worktree is a reparse point.")


def _classify_worktree_cleanup(
    path: pathlib.Path,
) -> tuple[pathlib.Path | None, str | None]:
    """Keep unavailable checkouts, active processes and unfinished Git operations."""
    expected_root = _worktree_cleanup_root(path)
    if expected_root is None:
        return None, "outside_repository_worktree_root"
    try:
        _validate_worktree_path(path, expected_root, allow_inaccessible=False)
        if _lstat(path) is None:
            return None, "unavailable_worktree"
        for process in psutil.process_iter(["cwd"]):
            cwd = process.info.get("cwd")
            if cwd and pathlib.Path(cwd).is_relative_to(path):
                return None, "worktree_in_use"
        git_dir = pathlib.Path(require_output(
            _git(path, "rev-parse", "--absolute-git-dir"), cwd=path,
        ).strip())
        for name in ("index.lock", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD",
                     "BISECT_START", "rebase-merge", "rebase-apply", "sequencer"):
            if _lstat(git_dir / name) is not None:
                return None, "git_operation_in_progress"
    except (OSError, CommandError, PendingWorkError) as exc:
        return None, str(exc)
    return expected_root, None


def _registered_worktree_paths(repo_root: pathlib.Path) -> set[pathlib.Path]:
    """Return every Git-registered worktree path for residual-path checks."""

    raw = require_output(
        _git(repo_root, "worktree", "list", "--porcelain", "-z"), cwd=repo_root
    )
    return {
        pathlib.Path(line.removeprefix("worktree ")).resolve()
        for line in raw.split("\0")
        if line.startswith("worktree ")
    }
