"""Safely fast-forward local main and align explicitly named reusable branches."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
from typing import Any

import git_branch_operations as git_branches
from git_branch_operations import SyncError

from .command import (
    CommandError,
    release_lock_module,
    release_write_context,
    require_output,
    require_success,
)


def _git(repo_root: pathlib.Path, *args: str) -> list[str]:
    return ["git", "-C", str(repo_root), *args]


def _require_clean_tracked_files(repo_root: pathlib.Path) -> None:
    status = require_output(
        _git(repo_root, "status", "--porcelain", "--untracked-files=no"), cwd=repo_root,
    )
    if status:
        raise SyncError(f"Cannot synchronize {repo_root} with staged or unstaged changes to tracked files.")


def sync_main(args: argparse.Namespace) -> dict[str, Any]:
    """Own the release lock when alignment or checkout switching affects it."""
    current = require_output(_git(args.repo_root, "branch", "--show-current"), cwd=args.repo_root)
    required = "release/local" in [args.main_branch, current, *args.align_branch]
    affected_worktrees = [
        git_branches._selected_worktree(args.repo_root, branch)
        for branch in (args.main_branch, *args.align_branch)
    ]
    with release_write_context(
        args.repo_root, required=required, operation="branch synchronization",
        affected_worktrees=affected_worktrees,
        confirm_stopped=getattr(args, "confirm_previous_commands_stopped", False),
    ) as owned:
        repo_root = args.repo_root.expanduser().resolve(strict=True)
        if not repo_root.is_dir():
            raise SyncError(f"repository root is not a directory: {repo_root}")
        worktrees = git_branches._branch_worktrees(repo_root)
        for branch in args.align_branch:
            if not branch.strip():
                raise SyncError("--align-branch entries must not be empty.")
            if branch == args.main_branch:
                raise SyncError("--align-branch must not include the main branch.")

        main_worktree = git_branches._required_worktree(worktrees, args.main_branch)
        checked_worktrees = [repo_root]
        for branch in args.align_branch:
            branch_worktree = git_branches._required_worktree(worktrees, branch)
            if branch_worktree is not None:
                worktrees[branch] = branch_worktree
            if branch_worktree is not None and branch_worktree not in checked_worktrees:
                checked_worktrees.append(branch_worktree)
        if main_worktree is not None and main_worktree not in checked_worktrees:
            checked_worktrees.append(main_worktree)
        for worktree in checked_worktrees:
            _require_clean_tracked_files(worktree)

        require_success(_git(repo_root, "fetch", "--prune", args.remote_name), cwd=repo_root)
        main_ref = f"refs/heads/{args.main_branch}"
        remote_ref = f"refs/remotes/{args.remote_name}/{args.main_branch}"
        target = git_branches._branch_head(repo_root, remote_ref)
        local_head = git_branches._local_branch_head(repo_root, args.main_branch)
        if main_worktree is None:
            if local_head is None:
                require_success(
                    _git(repo_root, "branch", "--track", args.main_branch, remote_ref), cwd=repo_root,
                )
            elif local_head != target:
                # Fetch from this repository, without forcing: Git advances only
                # an unused branch and refuses to discard any local commits.
                require_success(
                    _git(repo_root, "fetch", "--no-tags", "--no-write-fetch-head",
                         "--no-recurse-submodules", ".", f"{target}:{main_ref}"),
                    cwd=repo_root,
                )
        elif local_head != target and (
            local_head is None or not git_branches._is_ancestor(main_worktree, local_head, target)
        ):
            raise SyncError(f"Cannot fast-forward {args.main_branch!r} to {args.remote_name}/{args.main_branch}.")

        if main_worktree is None or local_head != target:
            checkout = main_worktree or repo_root
            # Only newly tracked paths can collide with local-only files. Let Git
            # keep its tracked-edit, nested-repository and fast-forward protections.
            diff = _git(
                checkout, "diff", "--name-only", "-z", "--no-renames", "--diff-filter=A",
                "--ignore-submodules=all", "HEAD", target, "--",
            )
            with release_lock_module().track_command_completion():
                changes = subprocess.run(diff, cwd=checkout, capture_output=True, check=False)
            if changes.returncode:
                raise CommandError(
                    f"{subprocess.list2cmdline(diff)} failed (exit {changes.returncode})\n"
                    f"stdout: {changes.stdout.decode(errors='replace') or '(empty)'}\n"
                    f"stderr: {changes.stderr.decode(errors='replace') or '(empty)'}"
                )
            obstructions: set[pathlib.Path] = set()
            for raw_path in changes.stdout.split(b"\0")[:-1]:
                name = os.fsdecode(raw_path)
                incoming = pathlib.Path(name)
                if incoming.anchor or ".." in incoming.parts or incoming.as_posix() != name:
                    continue
                path = checkout
                for part in incoming.parts:
                    path /= part
                    if path.is_junction():
                        break
                    if path.is_dir(follow_symlinks=False):
                        if os.path.lexists(path / ".git"):
                            break
                        continue
                    if os.path.lexists(path):
                        obstructions.add(path.relative_to(checkout))
                    break
            for obstruction in sorted(obstructions):
                require_success(
                    _git(checkout, "--literal-pathspecs", "clean", "-fx", "--", obstruction.as_posix()),
                    cwd=checkout,
                )

        if main_worktree is None:
            require_success(_git(repo_root, "switch", "--no-overwrite-ignore", args.main_branch), cwd=repo_root)
            worktrees = {
                branch: worktree
                for branch, worktree in worktrees.items()
                if worktree != repo_root
            }
        elif local_head != target:
            require_success(
                _git(main_worktree, "merge", "--ff-only", "--no-overwrite-ignore", target), cwd=main_worktree,
            )

        # Other Git clients can move main independently of the Ceratops lock.
        # Do not align the release branch or report success for a different tip.
        if git_branches._branch_head(repo_root, main_ref) != target:
            raise SyncError(f"Local {args.main_branch!r} moved during synchronization.")
        aligned: list[str] = []
        for branch in args.align_branch:
            branch_worktree = worktrees.get(branch)
            git_branches.align_branch(repo_root, branch, target, branch_worktree)
            aligned.append(branch)
        result = {
            "status": "synced",
            "main": args.main_branch,
            "remote": args.remote_name,
            "head": target,
            "aligned_branches": aligned,
        }
        if owned is not None and owned.outermost:
            owned.complete(commands_stopped=True)
        return result




def build_parser() -> argparse.ArgumentParser:
    """Create the sync command parser with the former helper's options."""

    parser = argparse.ArgumentParser(
        prog="python -m github_pr_workflow sync",
        description="Fast-forward local main and optionally align reusable branches."
    )
    parser.add_argument("--repo-root", type=pathlib.Path, default=pathlib.Path.cwd())
    parser.add_argument("--main-branch", default="main")
    parser.add_argument("--remote-name", default="origin")
    parser.add_argument("--confirm-previous-commands-stopped", action="store_true",
                        help="Recover an unfinished release run after confirming its commands stopped.")
    parser.add_argument("--align-branch", action="append", default=[])
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run local synchronization and emit one compact JSON result."""

    args = build_parser().parse_args(argv)
    try:
        print(json.dumps(sync_main(args), separators=(",", ":"), ensure_ascii=True))
        return 0
    except (CommandError, SyncError, OSError, ValueError) as exc:
        print(
            json.dumps(
                {"status": "error", "message": str(exc)},
                separators=(",", ":"),
                ensure_ascii=True,
            ),
            file=sys.stderr,
        )
        return 1
