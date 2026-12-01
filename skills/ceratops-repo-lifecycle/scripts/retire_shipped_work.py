#!/usr/bin/env python3
"""Retire clean shipped task work regardless of its threads' archive status.

Git owns worktree registration and ref changes. Codex's existing state database
is optional read-only metadata for exact task-temp ownership, never a removal
gate. Missing thread metadata cannot prevent retirement of clean shipped work.
The cleanup owner keeps one unfinished JSON record per exact path/ref below
``<git-common-dir>/ceratops/repository-lifecycle/shipped-cleanup``. Records disappear
after removal. Standalone cleanup shares the release lock with Ship.
After worktree removal, the same record owns matching task directories under
``<CERATOPS_TASK_TEMP_ROOT>/<repo-name>`` until temporary data and refs are both
retired; the default base is ``<projects-root>/tmp``.
No remote refs, accepted artifacts, installations or unrelated temp files change.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import runpy
import sqlite3
import subprocess
import sys
from contextlib import closing, nullcontext
from typing import Any

from github_pr_workflow.command import release_write_context, retire_checkout_failures

SCRIPT_ROOT = pathlib.Path(__file__).resolve().parent
_paths = runpy.run_path(str(SCRIPT_ROOT / "pending-work-cleanup.py"))
CleanupError = _paths["PendingWorkError"]
SHA = re.compile(r"[0-9a-f]{40}")
THREAD_PREFIX = re.compile(r"(?:^|-)([0-9a-f]{8})(?:-|$)")
SCHEMA = "ceratops-shipped-cleanup.v1"


def _git(repo: pathlib.Path, *args: str, allowed: tuple[int, ...] = (0,)) -> str:
    """Run Git without refreshing indexes or invoking a shell."""
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        check=False,
    )
    if result.returncode not in allowed:
        detail = (result.stderr or result.stdout).strip()[-2000:]
        raise CleanupError(f"Git {args[0]} failed: {detail}")
    return result.stdout.strip()


def _path_key(value: str) -> str:
    """Keep POSIX case distinctions; compare Windows extended paths equally."""
    if os.name == "nt":
        return value.replace("\\", "/").removeprefix("//?/").rstrip("/").casefold()
    return value.rstrip("/")


def _slug(value: str) -> str:
    return re.sub(r"[\W_]+", "-", value.casefold()).strip("-")


class ThreadCatalog:
    """Read thread metadata without treating archive status as a cleanup gate."""

    def __init__(self, codex_home: pathlib.Path | None = None) -> None:
        home = (
            codex_home
            or pathlib.Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()
        )
        databases = sorted(
            (
                p
                for p in home.glob("state_*.sqlite")
                if re.fullmatch(r"state_\d+\.sqlite", p.name)
            ),
            key=lambda p: int(p.stem.split("_")[1]),
            reverse=True,
        )
        if not databases:
            raise CleanupError("Codex thread database is unavailable.")
        try:
            with closing(
                sqlite3.connect(databases[0].resolve().as_uri() + "?mode=ro", uri=True)
            ) as db:
                self.rows = db.execute(
                    "SELECT id, cwd, archived, git_branch, name FROM threads"
                ).fetchall()
        except (OSError, sqlite3.Error) as exc:
            raise CleanupError(f"Could not read Codex thread state: {exc}") from exc
        if any(
            not isinstance(row[0], str) or row[2] not in (0, 1) for row in self.rows
        ):
            raise CleanupError("Codex thread state has unsupported records.")

    def state(
        self, branch: str | None, worktree: pathlib.Path | None
    ) -> dict[str, Any]:
        """Report archive metadata and capture exact owners for task-temp cleanup.

        Name, branch and short-ID hints describe possible associations only.
        For worktrees, destructive temp ownership requires the marker ID or an
        exact working-directory match; a similarly named chat owns no files here.
        """
        marker_id = (
            _paths["_worktree_thread_id"](worktree)
            if worktree and worktree.exists()
            else None
        )
        names = {worktree.name.casefold()} if worktree else set()
        if branch:
            names.add(branch.removeprefix("codex/").casefold())
        prefixes = {
            match.group(1) for name in names for match in THREAD_PREFIX.finditer(name)
        }
        slugs = {_slug(name) for name in names}
        cwd = _path_key(str(worktree)) if worktree else None
        matched: list[tuple[Any, ...]] = []
        owner_ids = {marker_id} if marker_id else set()
        for row in self.rows:
            thread_id, raw_cwd, _, recorded_branch, name = row
            recorded_cwd = _path_key(raw_cwd or "")
            # Broad associations are observational, never deletion authority.
            leaf = recorded_cwd.rsplit("/", 1)[-1].casefold()
            exact_owner = thread_id == marker_id or (
                cwd is not None and recorded_cwd == cwd
            )
            if exact_owner:
                owner_ids.add(thread_id)
            if (
                thread_id == marker_id
                or (cwd is not None and recorded_cwd == cwd)
                or leaf in names
                or (branch is not None and recorded_branch == branch)
                or any(thread_id.casefold().startswith(prefix) for prefix in prefixes)
                or (isinstance(name, str) and len(name) <= 200 and _slug(name) in slugs)
            ):
                matched.append(row)
        status = (
            "active"
            if any(not row[2] for row in matched)
            else "archived"
            if matched
            else "missing"
        )
        return {
            "status": status,
            "ids": sorted(owner_ids) if worktree else sorted(row[0] for row in matched),
        }


def _worktrees(repo: pathlib.Path) -> list[dict[str, str]]:
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for token in _git(repo, "worktree", "list", "--porcelain", "-z").split("\0"):
        if not token:
            if current:
                records.append(current)
                current = {}
            continue
        name, _, value = token.partition(" ")
        current[name] = value
    if current:
        records.append(current)
    return records


def _contained(repo: pathlib.Path, head: str, shipped: str) -> bool:
    result = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", head, shipped],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode not in (0, 1):
        raise CleanupError("Could not establish shipped commit ancestry.")
    return result.returncode == 0


def _primary(repo: pathlib.Path) -> pathlib.Path:
    records = _worktrees(repo)
    if not records or "bare" in records[0]:
        raise CleanupError("Cleanup requires a non-bare primary checkout.")
    return pathlib.Path(records[0]["worktree"]).resolve(strict=True)


def _selected_worktree_path(
    root: pathlib.Path, selected: pathlib.Path | None
) -> pathlib.Path | None:
    """Bind cleanup to one absolute canonical child of its task root.

    Removed paths remain selectable so fresh calls can finish remaining ref
    and task-temp effects without adding sibling or branch-only candidates.
    """
    if selected is None:
        return None
    path = selected.expanduser()
    if not path.is_absolute() or path != path.resolve() or path.parent != root:
        raise CleanupError(
            "Selected worktree must be one absolute canonical child of the "
            "repository worktree root."
        )
    return path


def _record_selects_worktree(record: Any, selected: pathlib.Path | None) -> bool:
    """Leave other targets' unfinished identity records outside this invocation."""
    if selected is None:
        return True
    item = record.get("candidate") if isinstance(record, dict) else None
    path = item.get("path") if isinstance(item, dict) else None
    return isinstance(path, str) and _path_key(path) == _path_key(str(selected))


def plan_cleanup(
    repo_root: pathlib.Path,
    shipped_ref: str,
    *,
    worktree_root: pathlib.Path | None = None,
    protected_branches: tuple[str, ...] = (),
    codex_home: pathlib.Path | None = None,
    include_branch_only: bool = True,
    selected_worktree: pathlib.Path | None = None,
    directory_ids: dict[pathlib.Path, tuple[int, int]] | None = None,
) -> dict[str, Any]:
    """Plan retirement against the immutable commit fetched by the caller."""
    repo = _primary(repo_root.resolve(strict=True))
    root = (worktree_root or repo.parent / "worktrees" / repo.name).absolute()
    if root != root.resolve():
        raise CleanupError("Worktree cleanup root contains a link or redirected path.")
    selected = _selected_worktree_path(root, selected_worktree)
    shipped = _git(repo, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{shipped_ref}^{{commit}}", allowed=(0, 1))
    if not SHA.fullmatch(shipped):
        raise CleanupError("Published commit is unavailable after fetch. Retry cleanup against the current default branch.")
    protected = {"main", "master", "release/local", *protected_branches}
    current = _git(repo, "branch", "--show-current")
    if current:
        protected.add(current)
    records = _worktrees(repo)
    checked_out = {
        record["branch"].removeprefix("refs/heads/")
        for record in records
        if "branch" in record
    }
    try:
        catalog: ThreadCatalog | None = ThreadCatalog(codex_home)
        catalog_error = None
    except CleanupError as exc:
        catalog, catalog_error = None, str(exc)
    candidates: list[dict[str, Any]] = []

    def candidate(
        branch: str | None, head: str, path: pathlib.Path | None, locked: bool = False
    ) -> None:
        reason = None
        thread: dict[str, Any] = {"status": "unavailable", "ids": []}
        try:
            if branch in protected or path == repo:
                reason = "protected_checkout_or_branch"
            elif locked:
                reason = "locked_worktree"
            elif path is not None:
                _, reason = _paths["_classify_worktree_cleanup"](path)
                if reason is None and (
                    path.parent != root or _paths["_common_git_dir"](path) != _paths["_common_git_dir"](repo)
                ):
                    raise CleanupError(
                        "Worktree path does not belong to the selected repository root."
                    )
                if reason is None and _git(path, "status", "--porcelain=v1", "--untracked-files=all"):
                    reason = "dirty_worktree"
            if reason is None and not _contained(repo, head, shipped):
                reason = "head_not_shipped"
            if reason is None:
                if path is not None and directory_ids is not None:
                    attributes = path.stat(follow_symlinks=False)
                    directory_ids[path] = (attributes.st_dev, attributes.st_ino)
                if catalog is None:
                    marker_id = _paths["_worktree_thread_id"](path) if path else None
                    thread["ids"] = [marker_id] if marker_id else []
                else:
                    thread = catalog.state(branch, path)
        except (OSError, CleanupError) as exc:
            reason = str(exc)
        candidates.append(
            {
                "branch": branch,
                "head": head,
                "path": str(path) if path else None,
                "eligible": reason is None,
                "reason": reason,
                "thread": thread,
            }
        )

    for record in records:
        path = pathlib.Path(record["worktree"]).absolute()
        if selected is not None and path != selected:
            continue
        if path != repo:
            branch = record.get("branch", "").removeprefix("refs/heads/") or None
            candidate(branch, record.get("HEAD", ""), path, "locked" in record)
    if include_branch_only and selected is None:
        for line in _git(
            repo,
            "for-each-ref",
            "--format=%(refname:lstrip=2)%09%(objectname)",
            "refs/heads/",
        ).splitlines():
            branch, head = line.split("\t")
            if branch not in checked_out:
                candidate(branch, head, None)
    # Stores of unregistered worktrees have no branch or tip to discover in Git.
    # Complete result records identify the checkout that owns each store.
    kept_stores: list[dict[str, str]] = []
    stores = _paths["_common_git_dir"](repo) / "ceratops/results/repository-checks"
    if stores != stores.resolve():
        raise CleanupError(f"Worktree check-result storage is redirected: {stores}")
    registered_ids = {
        hashlib.sha256(os.path.normcase(str(pathlib.Path(row["worktree"]))).encode()).hexdigest()
        for row in records
    }
    selected_id = hashlib.sha256(os.path.normcase(str(selected)).encode()).hexdigest() if selected else None
    for directory in sorted(stores.iterdir()) if stores.is_dir() else ():
        if (not re.fullmatch(r"[0-9a-f]{64}", directory.name) or directory.name in registered_ids
                or (selected_id is not None and directory.name != selected_id)):
            continue
        try:
            attributes = directory.lstat()
            worktree = _paths["_retire_worktree_check_results"](
                repo, None, directory=directory, apply=False,
                expected_directory=(attributes.st_dev, attributes.st_ino),
            )
            if worktree is None:
                continue
            if directory_ids is not None:
                directory_ids[worktree] = (attributes.st_dev, attributes.st_ino)
            candidates.append({
                "branch": None, "head": None, "path": str(worktree), "eligible": True,
                "reason": None, "thread": {"status": "unavailable", "ids": []},
            })
        except (OSError, ValueError, CleanupError) as exc:
            kept_stores.append({"directory": str(directory), "reason": str(exc)})
    return {
        "schema": SCHEMA,
        "status": "planned",
        "retained_result_stores": kept_stores,
        "repo_root": str(repo),
        "worktree_root": str(root),
        "shipped_commit": shipped,
        "protected_branches": sorted(protected),
        "candidates": candidates,
        "thread_state_error": catalog_error,
    }


def _record_path(directory: pathlib.Path, candidate: dict[str, Any]) -> pathlib.Path:
    identity = candidate["path"] or f"refs/heads/{candidate['branch']}"
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return directory / f"{digest}.json"


def _save_record(path: pathlib.Path, record: dict[str, Any]) -> None:
    """One atomic current record; successful retirement removes both siblings."""
    _paths["_write_removal_record"](path, record)


def _remove_branch(repo: pathlib.Path, branch: str, expected: str) -> str | None:
    """Ref deletion is conditional on the exact checked head and no checkout."""
    if any(
        record.get("branch") == f"refs/heads/{branch}" for record in _worktrees(repo)
    ):
        return "branch_acquired_worktree"
    actual = _git(
        repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", allowed=(0, 1)
    )
    if actual:
        if actual != expected:
            return "branch_advanced"
        # A ref may be shipped even when this primary checkout is behind its
        # remote. Git's expected-old-value transaction guards that exact ref.
        try:
            _git(repo, "update-ref", "-d", f"refs/heads/{branch}", expected)
        except CleanupError:
            current = _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", allowed=(0, 1))
            if current and current != expected:
                return "branch_advanced"
            raise
    config = _git(
        repo,
        "config",
        "--local",
        "--get-regexp",
        "^branch\\." + re.escape(branch) + "\\.",
        allowed=(0, 1),
    )
    if config:
        if _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}", allowed=(0, 1)):
            return "branch_recreated"
        _git(repo, "config", "--local", "--remove-section", f"branch.{branch}")
    return None


def _finish_record(
    repo: pathlib.Path,
    record_path: pathlib.Path,
    record: dict[str, Any],
    root: pathlib.Path,
    shipped: str,
    protected_branches: tuple[str, ...] = (),
    include_branch_only: bool = True,
    selected_worktree: pathlib.Path | None = None,
) -> str | None:
    """Finish an exact shipped target using current Git and directory identity."""
    required = {
        "version",
        "repo_root",
        "worktree_root",
        "shipped_commit",
        "candidate",
        "device",
        "inode",
    }
    if (
        not isinstance(record, dict)
        or set(record) != required
        or record.get("version") != 1
    ):
        raise CleanupError("Shipped cleanup record has unsupported structure.")
    if record["repo_root"] != str(repo):
        raise CleanupError("Shipped cleanup record belongs to another repository.")
    if not isinstance(record["shipped_commit"], str) or not SHA.fullmatch(
        record["shipped_commit"]
    ):
        raise CleanupError("Shipped cleanup record lacks its shipped commit.")
    item = record["candidate"]
    results_only = isinstance(item, dict) and item.get("branch") is None and item.get("head") is None
    if (
        not isinstance(item, dict)
        or set(item) != {"branch", "head", "path", "eligible", "reason", "thread"}
        or (not results_only and (not isinstance(item.get("head"), str) or not SHA.fullmatch(item["head"])))
        or item["eligible"] is not True
        or item["reason"] is not None
        or not isinstance(item["thread"], dict)
        or set(item["thread"]) != {"status", "ids"}
        or item["thread"]["status"] not in {"active", "archived", "missing", "unavailable"}
        or not isinstance(item["thread"].get("ids"), list)
        or any(not isinstance(value, str) for value in item["thread"]["ids"])
        or (item["branch"] is not None and not isinstance(item["branch"], str))
        or (item["path"] is not None and not isinstance(item["path"], str))
        or not (item["path"] or item["branch"])
    ):
        raise CleanupError("Shipped cleanup record lacks its exact head.")
    if _record_path(record_path.parent, item) != record_path:
        raise CleanupError("Shipped cleanup record has an unexpected identity.")
    if record["worktree_root"] != str(root):
        raise CleanupError("Shipped cleanup record is outside the selected root.")
    if root != root.resolve() or not any(
        part.casefold() == "worktrees" for part in root.parts
    ):
        raise CleanupError("Shipped cleanup record has an unsafe root.")
    path = pathlib.Path(item["path"]) if item["path"] else None
    if selected_worktree is not None and path != selected_worktree:
        raise CleanupError("Cleanup record is outside the selected worktree.")
    if path is None and not include_branch_only:
        raise CleanupError(
            "Recorded branch-only cleanup is outside the current selection."
        )
    if path is not None and (
        not isinstance(record["device"], int) or not isinstance(record["inode"], int)
    ):
        raise CleanupError("Recorded worktree lacks its original directory identity.")
    if results_only:
        if path is None or not path.is_absolute() or path != path.resolve() or item["thread"]["ids"]:
            raise CleanupError("Result cleanup record does not name one canonical checkout.")
        if _paths["_lstat"](path) is not None or path in _paths["_registered_worktree_paths"](repo):
            _paths["_remove_completed_state_file"](record_path)
            return "check_results_have_live_owner"
        _paths["_retire_worktree_check_results"](
            repo, path, expected_directory=(record["device"], record["inode"]),
        )
        _paths["_remove_completed_state_file"](record_path)
        return None
    if path is not None and (path.parent != root or path != path.resolve()):
        raise CleanupError("Shipped cleanup record escaped its worktree root.")
    if item["branch"] in {
        "main",
        "master",
        "release/local",
        _git(repo, "branch", "--show-current"),
        *protected_branches,
    }:
        raise CleanupError("Shipped cleanup record selects a protected branch.")
    if not _contained(repo, item["head"], record["shipped_commit"]) or not _contained(
        repo, item["head"], shipped
    ):
        raise CleanupError("Recorded head is outside its shipped commit.")
    original_ids = set(item.get("thread", {}).get("ids", []))
    registered = next(
        (
            value
            for value in _worktrees(repo)
            if path is not None and _path_key(value["worktree"]) == _path_key(str(path))
        ),
        None,
    )
    if registered is not None:
        assert path is not None
        attributes = _paths["_lstat"](path)
        if attributes is None:
            _paths["_remove_completed_state_file"](record_path)
            return "unavailable_worktree"
        if _paths["_is_reparse"](path, attributes) or (attributes.st_dev, attributes.st_ino) != (
            record["device"],
            record["inode"],
        ):
            raise CleanupError("Recorded worktree directory was replaced.")
        branch = registered.get("branch", "").removeprefix("refs/heads/")
        reason = None
        if branch != (item["branch"] or ""):
            reason = "worktree_changed_branch"
        elif registered.get("HEAD") != item["head"]:
            reason = "branch_advanced"
        elif "locked" in registered:
            reason = "locked_worktree"
        else:
            _, reason = _paths["_classify_worktree_cleanup"](path)
            if reason is None and _git(path, "status", "--porcelain=v1", "--untracked-files=all"):
                reason = "dirty_worktree"
        if reason:
            _paths["_remove_completed_state_file"](record_path)
            return reason
        _paths["_validate_worktree_path"](path, root, allow_inaccessible=False)
    task_temp_root = _paths["project_task_temp_root"](repo)
    if path is not None and task_temp_root != task_temp_root.resolve():
        raise CleanupError("Task-temp root is redirected.")
    if registered is not None:
        _git(repo, "worktree", "remove", str(path))
    if path is not None and path.exists():
        if any(
            _path_key(value["worktree"]) == _path_key(str(path))
            for value in _worktrees(repo)
        ):
            raise CleanupError("Git retained the worktree registration.")
        _paths["_validate_worktree_path"](path, root, allow_inaccessible=False)
        attributes = path.stat()
        if (attributes.st_dev, attributes.st_ino) != (
            record["device"],
            record["inode"],
        ):
            raise CleanupError("Residual path was replaced after cleanup started.")
        _paths["_remove_tree"](path)
    if path is not None:
        # Only the retired checkout's immediate project folder belongs to this
        # removal. Its existing recovery record covers an interrupted rmdir.
        if any(parent.name.casefold() == "worktrees" for parent in root.parents):
            _paths["_remove_empty_project_directory"](path.parent, repo)
        _paths["_retire_worktree_check_results"](repo, path)
        # Keep the existing removal record through temp failures. Its captured
        # exact owners still identify UUID-named scratch after Git removal.
        for thread_id in sorted(original_ids) or [None]:
            _paths["_remove_matching_task_temp_directories"](
                repo,
                task_temp_root,
                worktree_name=path.name,
                thread_id=thread_id,
            )
    reason = _remove_branch(repo, item["branch"], item["head"]) if item["branch"] else None
    _paths["_remove_completed_state_file"](record_path)
    return reason


def retire_shipped_work(
    repo_root: pathlib.Path,
    shipped_ref: str | None = None,
    *,
    remote_name: str = "origin",
    apply: bool = False,
    worktree_root: pathlib.Path | None = None,
    protected_branches: tuple[str, ...] = (),
    codex_home: pathlib.Path | None = None,
    include_branch_only: bool = True,
    selected_worktree: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Preview or remove eligible work, preserving unfinished removal evidence."""
    removed: list[dict[str, Any]] = []
    retained: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    with release_write_context(repo_root, operation="shipped work cleanup", wait_seconds=60) if apply else nullcontext():
        # Fetch the actual default first, then obtain its current name and tip.
        # A newer advertised tip must be available locally before any removal.
        # Neither operation rewrites FETCH_HEAD.
        _git(repo_root, "fetch", "--no-tags", "--no-write-fetch-head", "--", remote_name, "HEAD")
        advertisement = _git(repo_root, "ls-remote", "--symref", "--", remote_name, "HEAD").splitlines()
        refs = [line.removeprefix("ref: refs/heads/").removesuffix("\tHEAD") for line in advertisement
                if line.startswith("ref: refs/heads/") and line.endswith("\tHEAD")]
        heads = [line.split("\t")[0] for line in advertisement if re.fullmatch(r"[0-9a-f]{40}\tHEAD", line)]
        if len(refs) != 1 or len(heads) != 1:
            raise CleanupError(f"Remote {remote_name} did not identify one default branch and commit.")
        default, shipped = refs[0], heads[0]
        if shipped_ref and shipped_ref not in {default, f"{remote_name}/{default}", f"refs/remotes/{remote_name}/{default}"}:
            selected_tip = _git(repo_root, "rev-parse", "--verify", "--end-of-options", f"{shipped_ref}^{{commit}}")
            if not _contained(repo_root, selected_tip, shipped):
                raise CleanupError("Selected revision is outside the freshly fetched default branch.")
            shipped = selected_tip
        protected_branches = (*protected_branches, default)
        directory_ids: dict[pathlib.Path, tuple[int, int]] = {}
        options: dict[str, Any] = {
            "directory_ids": directory_ids,
            "worktree_root": worktree_root,
            "protected_branches": protected_branches,
            "codex_home": codex_home,
            "include_branch_only": include_branch_only,
            "selected_worktree": selected_worktree,
        }
        plan = plan_cleanup(repo_root, shipped, **options)
        if not apply:
            return plan
        repo = pathlib.Path(plan["repo_root"])
        selected = _selected_worktree_path(pathlib.Path(plan["worktree_root"]), selected_worktree)
        owner = _paths["_common_git_dir"](repo) / "ceratops" / "repository-lifecycle"
        directory = owner / "shipped-cleanup"
        directory.mkdir(parents=True, exist_ok=True)
        if directory.is_symlink() or _paths["_is_reparse"](
            directory, directory.stat()
        ):
            raise CleanupError("Shipped cleanup record directory is redirected.")
        # Git mutation starts only after the final JSON record exists. An
        # orphan atomic-write sibling therefore carries no deletion debt.
        selected_atomic_names = {
            _record_path(directory, item).with_suffix(".tmp").name
            for item in plan["candidates"]
        }
        for temporary in directory.glob("*.tmp"):
            if (
                re.fullmatch(r"[0-9a-f]{64}\.tmp", temporary.name)
                and not temporary.with_suffix(".json").exists()
                and (selected is None or temporary.name in selected_atomic_names)
            ):
                temporary.unlink()
        # Finish recorded work before discovering another use of its path.
        for record_path in sorted(directory.glob("*.json")):
            try:
                attributes = record_path.lstat()
                if _paths["_is_reparse"](record_path, attributes) or not record_path.is_file() or attributes.st_nlink != 1:
                    raise CleanupError("Cleanup record is not a regular file.")
                record = json.loads(record_path.read_text(encoding="utf-8"))
                if not _record_selects_worktree(record, selected):
                    continue
                reason = _finish_record(
                    repo,
                    record_path,
                    record,
                    pathlib.Path(plan["worktree_root"]),
                    plan["shipped_commit"],
                    protected_branches,
                    include_branch_only,
                    selected_worktree=selected,
                )
                if reason:
                    retained.append({**record["candidate"], "eligible": False, "reason": reason})
                else:
                    removed.append(record["candidate"])
            except (OSError, ValueError, CleanupError) as exc:
                errors.append({"record": str(record_path), "reason": str(exc)})
        if not errors:
            finished = {_record_path(directory, item) for item in [*retained, *removed]}
            for item in plan["candidates"]:
                if not item["eligible"] or _record_path(directory, item) in finished:
                    continue
                record_path = _record_path(directory, item)
                path = pathlib.Path(item["path"]) if item["path"] else None
                device, inode = directory_ids[path] if path is not None else (None, None)
                record = {
                    "version": 1,
                    "repo_root": str(repo),
                    "worktree_root": plan["worktree_root"],
                    "shipped_commit": plan["shipped_commit"],
                    "candidate": item,
                    "device": device,
                    "inode": inode,
                }
                try:
                    _save_record(record_path, record)
                    reason = _finish_record(
                        repo,
                        record_path,
                        record,
                        pathlib.Path(plan["worktree_root"]),
                        plan["shipped_commit"],
                        protected_branches,
                        include_branch_only,
                        selected_worktree=selected,
                    )
                    if reason:
                        retained.append({**item, "eligible": False, "reason": reason})
                    else:
                        removed.append(item)
                except (OSError, ValueError, CleanupError) as exc:
                    errors.append({"record": str(record_path), "reason": str(exc)})
                    break
        if not any(directory.iterdir()):
            directory.rmdir()
        retire_checkout_failures(repo)
    return {
        **plan,
        "status": "blocked" if errors else "completed",
        "removed": removed,
        "retained_result_stores": [entry for entry in plan["retained_result_stores"]
                                   if _paths["_lstat"](pathlib.Path(entry["directory"])) is not None],
        "retained": [*retained, *(item for item in plan["candidates"] if not item["eligible"])],
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=pathlib.Path, required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    cleanup = commands.add_parser(
        "cleanup", help="Preview or apply shipped work retirement."
    )
    cleanup.add_argument("--shipped-ref", help="Optional narrower revision within the published history.")
    cleanup.add_argument("--remote-name", default="origin")
    cleanup.add_argument("--worktree-root", type=pathlib.Path)
    cleanup.add_argument("--protected-branch", action="append", default=[])
    cleanup.add_argument("--worktrees-only", action="store_true")
    cleanup.add_argument(
        "--worktree",
        type=pathlib.Path,
        help=(
            "Clean up only this absolute canonical task-worktree path, "
            "leaving other worktrees, branches and cleanup records untouched."
        ),
    )
    cleanup.add_argument("--apply", action="store_true")
    cleanup.add_argument("--codex-home", type=pathlib.Path)
    cleanup.add_argument("--report", type=pathlib.Path)
    args = parser.parse_args(argv)
    try:
        result = retire_shipped_work(
            args.repo_root, args.shipped_ref, remote_name=args.remote_name, apply=args.apply,
            worktree_root=args.worktree_root, protected_branches=tuple(args.protected_branch),
            codex_home=args.codex_home, include_branch_only=not args.worktrees_only,
            selected_worktree=args.worktree,
        )
        if args.report:
            args.report.write_text(
                json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        print(json.dumps(result, separators=(",", ":")))
        return 1 if result["status"] in {"error", "blocked"} else 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(
            json.dumps({"schema": SCHEMA, "status": "error", "message": str(exc)}),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
