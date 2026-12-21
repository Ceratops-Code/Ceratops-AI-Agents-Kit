"""Local Git branch/worktree operations shared by promotion and synchronization.

Imported code, not a command. Callers choose branches, fetch remotes, run checks
and hold the release lock; these functions never acquire or release that lock.
The caller-specific error classes preserve each workflow's failure contract.
"""

from __future__ import annotations

import pathlib
import re
import subprocess
from dataclasses import dataclass
from typing import Any

from github_pr_workflow.command import (
    require_output,
    require_success,
    run_command,
)


SHIP_TASK_BRANCH = "codex/ship-release"


class PromotionError(RuntimeError):
    """Raised when a local promotion invariant is not satisfied."""

    def __init__(
        self,
        message: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.payload = payload


@dataclass(frozen=True)
class SourceState:
    """Immutable preflight identity for one selected source branch."""

    head: str
    worktree: pathlib.Path | None


@dataclass(frozen=True)
class ReleaseCheckoutState:
    """Exact clean checkout state restored when release preparation fails."""

    branch: str
    head: str
    main_head: str | None
    release_head: str | None


def _git(repo_root: pathlib.Path, *args: str) -> list[str]:
    return ["git", "-C", str(repo_root), *args]


def _clean(repo_root: pathlib.Path, phase: str) -> None:
    if require_output(_git(repo_root, "status", "--porcelain"), cwd=repo_root).strip():
        raise PromotionError(f"Repository is dirty {phase}.")


def _ref_exists(repo_root: pathlib.Path, ref: str) -> bool:
    result = run_command(
        _git(repo_root, "show-ref", "--verify", "--quiet", ref),
        cwd=repo_root,
    )
    if result.returncode not in {0, 1}:
        raise PromotionError(f"Could not inspect Git ref: {ref}")
    return result.returncode == 0


def _branch_head(repo_root: pathlib.Path, branch: str) -> str:
    return require_output(
        _git(repo_root, "rev-parse", f"{branch}^{{commit}}"),
        cwd=repo_root,
    ).splitlines()[0]


def _selected_worktree(
    repo_root: pathlib.Path, branch: str, *, task_start: str | None = None,
    authorized: tuple[str, ...] = (),
) -> pathlib.Path | None:
    """Find the branch owner, optionally preparing a clean integration task.

    Creation is limited to the named task location. Never repurpose an unrelated
    branch, a locked checkout, or a directory left by a different repository.
    """
    if task_start is None:
        raw = require_output(_git(repo_root, "for-each-ref", "--format=%(worktreepath)",
                                  f"refs/heads/{branch}"), cwd=repo_root).strip()
        return pathlib.Path(raw).resolve() if raw else None
    owner = _branch_worktrees(repo_root, require_available=branch).get(branch)
    if not re.fullmatch(r"codex/[a-z0-9_-]+", branch):
        raise PromotionError(f"Invalid integration branch: {branch}")
    task = repo_root.parent / "worktrees" / repo_root.name / branch.removeprefix("codex/")
    if task.resolve() != task or (owner is not None and owner != task):
        raise PromotionError(f"Unexpected worktree for {branch}: {owner or task}")
    if owner is None:
        if task.exists() or _ref_exists(repo_root, f"refs/heads/{branch}"):
            raise PromotionError(f"Integration branch or task path is already in use: {branch} at {task}")
        require_success(_git(repo_root, "worktree", "add", "-b", branch, str(task), task_start), cwd=repo_root)
    else:
        if (not task.is_dir() or _primary_checkout(task) != repo_root
                or require_output(_git(task, "branch", "--show-current"), cwd=task).strip() != branch):
            raise PromotionError(f"Task path is not this repository's registered worktree: {task}")
        if _worktree_status(task, repo_root):
            tip = _branch_head(task, "HEAD")
            fast_forward_branch(task, tip, expected_old_commit=tip)
        pending = None
        if branch == SHIP_TASK_BRANCH:
            from retain_check_results import CurrentCheckResults

            pending = CurrentCheckResults(task).records("pending-build")
        # Standalone Ship owns a generated merge workspace. A caller-selected
        # source branch can also contain its own committed preparation work.
        if branch == SHIP_TASK_BRANCH or authorized:
            require_authorized_release_history(task, "HEAD", [task_start, *authorized], pending_builds=pending)
    return task


def _primary_checkout(repo_root: pathlib.Path) -> pathlib.Path:
    """Resolve a linked-worktree invocation to its primary checkout.

    Promotion keeps the caller's task worktree as the source-branch owner. Git
    permits ``main`` and ``integ`` switching only in the checkout that
    owns those branches, so the helper performs release preparation from the
    primary checkout instead of asking the caller or model to rerun there.
    """

    common_dir = pathlib.Path(
        require_output(
            _git(
                repo_root,
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ),
            cwd=repo_root,
        ).strip()
    ).resolve()
    if common_dir.name != ".git":
        raise PromotionError(
            "Promotion requires a non-bare repository with a primary checkout."
        )
    primary_root = common_dir.parent.resolve()
    if not primary_root.is_dir():
        raise PromotionError("The repository primary checkout is unavailable.")
    primary_git_dir = pathlib.Path(
        require_output(
            _git(primary_root, "rev-parse", "--absolute-git-dir"),
            cwd=primary_root,
        ).strip()
    ).resolve()
    if primary_git_dir != common_dir:
        raise PromotionError("Could not verify the repository primary checkout.")
    return primary_root


def _preflight_release_checkout(
    repo_root: pathlib.Path,
    main_branch: str,
    release_branch: str,
) -> ReleaseCheckoutState:
    """Reject an ineligible primary checkout before any branch is switched."""

    git_dir = pathlib.Path(
        require_output(
            _git(repo_root, "rev-parse", "--absolute-git-dir"),
            cwd=repo_root,
        ).strip()
    ).resolve()
    common_dir = pathlib.Path(
        require_output(
            _git(
                repo_root,
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ),
            cwd=repo_root,
        ).strip()
    ).resolve()
    if git_dir != common_dir:
        raise PromotionError("Promotion did not resolve to the primary checkout.")

    current_branch = require_output(
        _git(repo_root, "branch", "--show-current"),
        cwd=repo_root,
    ).strip()
    if not current_branch:
        raise PromotionError("Promotion --repo-root must be on a local branch.")

    release_head = (
        _branch_head(repo_root, release_branch)
        if _ref_exists(repo_root, f"refs/heads/{release_branch}")
        else None
    )
    if release_head is None and not _ref_exists(repo_root, f"refs/heads/{main_branch}"):
        raise PromotionError(f"Local main branch does not exist: {main_branch}")
    # An existing batch owns only its release checkout. Main may belong to
    # another worktree or be absent; promotion will not write it.
    owned_branches = (main_branch, release_branch) if release_head is None else (release_branch,)
    for branch in dict.fromkeys(owned_branches):
        owner = _selected_worktree(repo_root, branch)
        if owner is not None and owner != repo_root:
            raise PromotionError(
                f"Promotion branch is checked out in another worktree: "
                f"{branch} at {owner}"
            )

    return ReleaseCheckoutState(
        branch=current_branch,
        head=_branch_head(repo_root, current_branch),
        main_head=(
            _branch_head(repo_root, main_branch)
            if _ref_exists(repo_root, f"refs/heads/{main_branch}")
            else None
        ),
        release_head=release_head,
    )


def _restore_release_checkout(
    repo_root: pathlib.Path, main_branch: str, release_branch: str,
    state: ReleaseCheckoutState, *, written_heads: dict[str, str],
) -> None:
    """Undo only initial checkout setup while its exact ref values still hold.

    Another writer's newer ref is never reset or deleted. A failed compare or
    dirty checkout leaves repair to the caller with the original cause intact.
    This function does not surround task checks or completed promotion.
    """
    originals = {main_branch: state.main_head, release_branch: state.release_head}
    current = {}
    for branch, previous in originals.items():
        head = _branch_head(repo_root, branch) if _ref_exists(repo_root, f"refs/heads/{branch}") else None
        current[branch] = head
        if head != previous and (branch not in written_heads or head != written_heads[branch]):
            raise PromotionError(f"Checkout setup cannot undo another writer's change to {branch}.")
    checked_out = require_output(_git(repo_root, "branch", "--show-current"), cwd=repo_root).strip()
    previous_head = originals.get(checked_out)
    written_head = written_heads.get(checked_out)
    if (previous_head is not None and written_head is not None
            and current.get(checked_out) == written_head):
        # Finish our interrupted ref/index update before undoing initial setup.
        # The shared updater refuses changed working files or an outside ref.
        fast_forward_branch(repo_root, written_head, expected_old_commit=previous_head)
    _clean(repo_root, "before undoing failed release setup")
    if checked_out != state.branch:
        require_success(_git(repo_root, "switch", state.branch), cwd=repo_root)
    for branch, old in originals.items():
        new = current[branch]
        if new == old:
            continue
        if new is None:
            raise PromotionError(f"Checkout setup lost the branch it changed: {branch}")
        if old is None:
            require_success(_git(repo_root, "update-ref", "-d", f"refs/heads/{branch}", new), cwd=repo_root)
        else:
            require_success(_git(repo_root, "update-ref", f"refs/heads/{branch}", old, new), cwd=repo_root)
            if branch == state.branch:
                require_success(_git(repo_root, "read-tree", "-u", "-m", new, old), cwd=repo_root)
    _clean(repo_root, "after undoing failed release setup")


def _prepare_release_checkout(
    repo_root: pathlib.Path,
    main_branch: str,
    release_branch: str,
    remote_main: str,
    state: ReleaseCheckoutState,
) -> None:
    """Prepare the initial checkout; preserve independent writers on failure."""
    written_heads: dict[str, str] = {}
    try:
        if state.release_head is not None:
            if state.branch != release_branch:
                require_success(
                    _git(repo_root, "switch", release_branch),
                    cwd=repo_root,
                )
        else:
            require_success(
                _git(repo_root, "switch", main_branch),
                cwd=repo_root,
            )
            if state.main_head is None:
                raise PromotionError("Initial release setup requires an existing main branch.")
            written_heads[main_branch] = _branch_head(repo_root, remote_main)
            fast_forward_branch(repo_root, remote_main, expected_old_commit=state.main_head)
            written_heads[release_branch] = written_heads[main_branch]
            require_success(
                _git(
                    repo_root,
                    "switch",
                    "-c",
                    release_branch,
                    main_branch,
                ),
                cwd=repo_root,
            )
        _clean(repo_root, f"after preparing {release_branch}")
    except Exception as exc:
        try:
            _restore_release_checkout(
                repo_root,
                main_branch,
                release_branch,
                state, written_heads=written_heads,
            )
        except Exception as restore_exc:  # noqa: BLE001 - preserve rollback evidence
            raise PromotionError(
                f"Release checkout preparation failed: {exc}; restoring the "
                f"original checkout also failed: {restore_exc}"
            ) from exc
        raise


def _preflight_sources(
    repo_root: pathlib.Path, branches: list[str], *, task_branch: str, release_head: str | None,
) -> tuple[dict[str, SourceState], tuple[str, str] | None]:
    """Snapshot participants and recognize an already accepted integration.

    The task points either at the tested tree or at its results-only child.
    An unrelated later release must not become the target of a repair.
    """

    states: dict[str, SourceState] = {}
    for branch in dict.fromkeys([task_branch, *branches]):
        require_success(
            ["git", "check-ref-format", "--branch", branch],
            cwd=repo_root,
        )
        if not _ref_exists(repo_root, f"refs/heads/{branch}"):
            raise PromotionError(f"Source branch does not exist: {branch}")
        worktree = _selected_worktree(repo_root, branch)
        states[branch] = SourceState(_branch_head(repo_root, f"refs/heads/{branch}"), worktree)

    task = states[task_branch].head
    accepted = None
    tested = task
    if release_head and _is_ancestor(repo_root, task, release_head):
        from complete_artifact_builds import _git_diff_paths
        from sdlc_results import REPOSITORY_CHECK_SUMMARY_PATH

        # Only a direct results-only child can bridge an interruption between
        # updating integ and updating the integration worktree. Never choose the
        # newest results commit just because it is reachable from integ.
        results = []
        if task != release_head:
            children = require_output(_git(
                repo_root, "log", "--ancestry-path", "--format=%H %P", "--no-merges",
                "--grep=^Record promotion check results$", f"{task}..{release_head}",
            ), cwd=repo_root)
            results = [commit for commit, parent in (row.split() for row in children.splitlines())
                       if parent == task and _git_diff_paths(repo_root, task, commit) == {REPOSITORY_CHECK_SUMMARY_PATH}]
        if len(results) > 1:
            raise PromotionError("More than one accepted result matches the task. Cannot choose a revision safely.", {
                "status": "ambiguous_acceptance", "phase": "branch_sync", "task_branch": task_branch,
                "message": "Multiple accepted result commits have the same tested parent.",
                "candidates": results, "release_head": release_head,
            })
        if results:
            accepted = results[0]
        else:
            subject, _, parent_line = require_output(
                _git(repo_root, "show", "-s", "--format=%s%n%P", task), cwd=repo_root,
            ).partition("\n")
            parents = parent_line.split()
            if (subject == "Record promotion check results" and len(parents) == 1
                    and _git_diff_paths(repo_root, parents[0], task) == {REPOSITORY_CHECK_SUMMARY_PATH}):
                accepted, tested = task, parents[0]
            elif len(states) > 1:
                # Without portable rows the tested commit is the only possible
                # retry target. First distinguish a genuinely new submission.
                accepted = task
        if accepted:
            # A new source requires a normal promotion. A contributor may have
            # continued from the exact side parent we already integrated, or
            # resolved the interrupted merge by committing it on their branch.
            for name, state in states.items():
                if name == task_branch or _is_ancestor(repo_root, state.head, accepted):
                    continue
                parents = require_output(_git(repo_root, "show", "-s", "--format=%P", state.head), cwd=repo_root).split()
                if len(parents) == 2 and parents[1] == accepted:
                    continue
                if _is_ancestor(repo_root, accepted, state.head):
                    accepted = None
                    break
                bases = run_command(_git(repo_root, "merge-base", "--all", accepted, state.head), cwd=repo_root)
                if bases.returncode not in {0, 1}:
                    raise PromotionError(f"Could not identify prior work from {name}.")
                shared = bases.stdout.split()
                if len(shared) != 1:
                    raise PromotionError(f"Cannot identify a unique common commit for {name}.")
                merges = require_output(_git(repo_root, "log", "--first-parent", "--merges", "--format=%P",
                                              f"{shared[0]}..{accepted}"), cwd=repo_root)
                if not any(shared[0] in line.split()[1:] for line in merges.splitlines()):
                    accepted = None
                    break
            if accepted == tested and accepted != release_head:
                # An older ancestor, even a merge, does not prove where
                # promotion finished. Never substitute a later release.
                message = "The release advanced and no recorded check results identify the original accepted revision."
                raise PromotionError(message, {
                    "status": "ambiguous_acceptance", "phase": "branch_sync", "task_branch": task_branch,
                    "message": message, "task_head": task, "release_head": release_head,
                })
    if accepted is None:
        for name, state in states.items():
            if state.worktree and _worktree_status(state.worktree, repo_root):
                raise PromotionError(f"Source worktree is dirty: {name}")
    return states, (accepted, tested) if accepted else None


def _worktree_status(worktree: pathlib.Path, repo_root: pathlib.Path) -> str:
    """Return porcelain state for one known worktree."""

    return require_output(
        _git(worktree, "status", "--porcelain"),
        cwd=repo_root,
    ).strip()


def _command_detail(result: subprocess.CompletedProcess[str]) -> str:
    """Return one bounded single-line command diagnostic."""

    raw = result.stderr.strip() or result.stdout.strip()
    detail = " ".join(raw.split()) if raw else f"exit {result.returncode}"
    return detail if len(detail) <= 500 else detail[:500] + " [truncated]"


def _is_ancestor(repo_root: pathlib.Path, older: str, newer: str) -> bool:
    """Distinguish a negative ancestry answer from a failed Git query."""
    result = run_command(
        _git(repo_root, "merge-base", "--is-ancestor", older, newer), cwd=repo_root
    )
    if result.returncode not in {0, 1}:
        raise PromotionError("Could not inspect source ancestry.")
    return result.returncode == 0


def _conflicting_paths(
    worktree: pathlib.Path,
    repo_root: pathlib.Path,
) -> list[str]:
    """Return sorted unmerged paths from an unsuccessful merge."""

    result = run_command(
        _git(worktree, "diff", "--name-only", "--diff-filter=U"),
        cwd=repo_root,
    )
    if result.returncode:
        return []
    return sorted({line for line in result.stdout.splitlines() if line})


class SyncError(RuntimeError):
    """Raised when local sync safety conditions are not satisfied."""


def _branch_worktrees(repo_root: pathlib.Path, *, require_available: str | None = None) -> dict[str, pathlib.Path]:
    """Map each checked-out local branch to the worktree that owns it."""

    output = require_output(
        _git(repo_root, "worktree", "list", "--porcelain", "-z"),
        cwd=repo_root,
    )
    worktrees: dict[str, pathlib.Path] = {}
    current_path: pathlib.Path | None = None
    for field in output.split("\0"):
        if not field:
            current_path = None
            continue
        key, _, value = field.partition(" ")
        if key in {"locked", "prunable"} and require_available and worktrees.get(require_available) == current_path:
            raise PromotionError(f"Task worktree is locked or unavailable: {current_path}")
        if key == "worktree":
            current_path = pathlib.Path(value).resolve(strict=False)
        elif key == "branch" and current_path is not None:
            branch = value.removeprefix("refs/heads/")
            existing = worktrees.get(branch)
            if existing is not None and existing != current_path:
                raise SyncError(
                    f"Branch {branch!r} is checked out in multiple worktrees."
                )
            worktrees[branch] = current_path
    return worktrees


def _required_worktree(
    worktrees: dict[str, pathlib.Path],
    branch: str,
) -> pathlib.Path | None:
    """Strictly resolve a selected branch owner without touching unrelated entries."""

    worktree = worktrees.get(branch)
    if worktree is None:
        return None
    try:
        resolved = worktree.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise SyncError(
            f"Required worktree for branch {branch!r} is unavailable: {worktree}"
        ) from exc
    if not resolved.is_dir():
        raise SyncError(
            f"Required worktree for branch {branch!r} is not a directory: {resolved}"
        )
    return resolved


class ShipError(RuntimeError):
    """Raised when an exact-state shipping invariant is not satisfied."""


def _local_branch_head(repo_root: pathlib.Path, branch: str) -> str | None:
    """Return one local branch head, or ``None`` when the ref is absent."""

    result = run_command(
        _git(
            repo_root,
            "rev-parse",
            "--verify",
            f"refs/heads/{branch}^{{commit}}",
        ),
        cwd=repo_root,
    )
    if result.returncode:
        return None
    lines = result.stdout.strip().splitlines()
    if len(lines) != 1 or not re.fullmatch(r"^[0-9a-f]{40}$", lines[0]):
        raise ShipError(f"Local branch {branch!r} resolved to an invalid commit.")
    return lines[0]


def fast_forward_branch(
    worktree: pathlib.Path, revision: str, *, expected_old_commit: str, expected_branch: str | None = None,
) -> None:
    """Advance exactly the observed branch, then bring its clean files along.

    Git's compare-and-swap prevents an external writer from being overwritten.
    If checkout fails after the ref moves, report that completed effect; never
    reset the branch or discard the other writer's changes.
    """
    branch = require_output(_git(worktree, "symbolic-ref", "--quiet", "HEAD"), cwd=worktree).strip()
    if expected_branch is not None and branch != f"refs/heads/{expected_branch}":
        raise PromotionError(f"Checkout changed before updating {expected_branch}: {worktree}")
    head = _branch_head(worktree, branch)
    target = _branch_head(worktree, revision)
    if head == target:
        if head == expected_old_commit:
            # A fresh caller knows the current ref, not the interrupted old ref.
            # Git identifies our own last ref update; the index and working-file
            # comparisons below establish that only its checkout is unfinished.
            entry = run_command(_git(worktree, "reflog", "-1", "--format=%gs", branch), cwd=worktree)
            if entry.returncode == 0 and entry.stdout.strip() == "ceratops: accepted fast-forward":
                previous = run_command(_git(worktree, "rev-parse", f"{branch}@{{1}}"), cwd=worktree)
                if previous.returncode == 0:
                    expected_old_commit = previous.stdout.strip()
        if head != expected_old_commit:
            # Complete a ref update interrupted before read-tree only when the
            # caller's exact old tree still owns the index and working files.
            old_tree = require_output(_git(worktree, "rev-parse", f"{expected_old_commit}^{{tree}}"), cwd=worktree).strip()
            index_tree = require_output(_git(worktree, "write-tree"), cwd=worktree).strip()
            unchanged = run_command(_git(worktree, "diff-files", "--quiet"), cwd=worktree)
            if index_tree == old_tree and unchanged.returncode == 0 and _is_ancestor(worktree, expected_old_commit, target):
                require_success(_git(worktree, "read-tree", "-u", "-m", expected_old_commit, target), cwd=worktree)
        _clean(worktree, "after completed fast-forward")
        return
    if head != expected_old_commit:
        raise PromotionError("Branch changed before fast-forward.", {
            "status": "state_changed", "expected_head": expected_old_commit, "actual_head": head})
    if not _is_ancestor(worktree, head, target):
        raise PromotionError("Fast-forward requires the current branch to be an ancestor.")
    _clean(worktree, "before fast-forward")
    require_success(_git(worktree, "update-ref", "-m", "ceratops: accepted fast-forward", branch, target, expected_old_commit), cwd=worktree)
    if require_output(_git(worktree, "symbolic-ref", "--quiet", "HEAD"), cwd=worktree).strip() != branch:
        raise PromotionError(f"Checkout changed after advancing {branch}: {worktree}")
    copied = run_command(_git(worktree, "read-tree", "-u", "-m", head, target), cwd=worktree)
    current = _branch_head(worktree, branch)
    if copied.returncode or current != target:
        raise PromotionError("Branch advanced but checkout did not finish; inspect the current checkout before retrying.", {
            "status": "state_changed", "ref_updated_to": target, "actual_head": current,
            "checkout_error": _command_detail(copied) if copied.returncode else None})
    _clean(worktree, "after fast-forward")


def remote_branch_heads(
    repo_root: pathlib.Path, remote_name: str, *branches: str,
) -> dict[str, str]:
    """Read the requested live refs together, omitting absent branches."""
    output = require_output(_git(repo_root, "ls-remote", "--heads", remote_name,
                                 *(f"refs/heads/{branch}" for branch in branches)), cwd=repo_root)
    return {ref.removeprefix("refs/heads/"): oid
            for oid, ref in (line.split() for line in output.splitlines())}


def require_authorized_release_history(
    root: pathlib.Path, tip: str, allowed: list[str], *,
    pending_builds: list[dict[str, Any]] | None = None,
) -> None:
    """Check each extra commit independently, including parents of generated work.

    Only the local Ship task can supply build evidence. A commit message alone
    cannot authorize additional staging history.
    """
    extra = require_output(_git(root, "rev-list", "--topo-order", tip, "--not", *allowed), cwd=root).splitlines()
    prepared_sources = {record["source_commit"] for record in pending_builds or () if "source_commit" in record}
    unapproved = []
    for commit in extra:
        parents = require_output(_git(root, "show", "-s", "--format=%P", commit), cwd=root).split()
        if len(parents) == 2:
            merged = run_command(_git(root, "merge-tree", "--write-tree", *parents), cwd=root)
            if not merged.returncode and merged.stdout.splitlines()[0] == require_output(
                _git(root, "show", "-s", "--format=%T", commit), cwd=root
            ).strip():
                continue
        if pending_builds is None or len(parents) != 1:
            unapproved.append(commit)
            continue
        tree, _, message = require_output(_git(root, "show", "-s", "--format=%T%n%B", commit), cwd=root).partition("\n")
        source = re.search(r"^Ceratops-Source-Build: \S+ (\S+)$", message, re.MULTILINE)
        if source and (commit in prepared_sources or any(
            (item.get("source_parent"), item.get("source_tree"), item.get("source_attempt"))
            == (parents[0], tree, source[1]) for item in pending_builds
        )):
            continue
        # Completed builds retire the pending entry. Their immutable tag
        # binds the receipt commit and the source it was built from.
        attempt = re.search(r"^Ceratops-Attempt: (\S+)$", message, re.MULTILINE)
        if not attempt:
            unapproved.append(commit)
            continue
        from complete_artifact_builds import _git_diff_paths
        from sdlc_results import _build_blob, parse_committed_build_receipt, read_build_check_summary

        paths = _git_diff_paths(root, parents[0], commit)
        recorded: set[str] = set()
        attempts = set()
        # Git can have the result commit before all group tags exist.
        # Each pending member still owns both exact byte strings.
        for item in pending_builds:
            files = item.get("commit_files")
            if not files or files["path"] not in paths:
                continue
            pending = parse_committed_build_receipt(files["receipt"].encode())
            summary = pending.value.get("checkSummary")
            if pending.value["receiptPath"] != files["path"] or not summary or summary["path"] not in paths:
                continue
            pair = {files["path"]: pending.raw, summary["path"]: files["summary"].encode()}
            if all(_build_blob(root, commit, path, len(raw)) == raw for path, raw in pair.items()):
                attempts.add(files["attempt"])
                recorded.update(pair)
        tags = require_output(_git(root, "tag", "--points-at", commit), cwd=root).splitlines()
        for path in paths - recorded:
            if not path.endswith("/build_receipt.json"):
                continue
            tag = next((name for name in tags if path.startswith(f".ceratops/build/{name}/")), None)
            if tag:
                receipt = read_build_check_summary(root, tag, path, revision=commit)["receipt"]
                attempts.add(receipt["identity"].get("attemptId"))
                recorded.update(receipt["committedResultPaths"])
                prepared_sources.add(receipt["preTestCommit"])
        if attempt[1] not in attempts or recorded != paths:
            unapproved.append(commit)
    if unapproved:
        message = f"Unapproved unpublished commits in {tip}: {', '.join(unapproved)}"
        raise PromotionError(message, {"status": "release_authority_required", "message": message,
                             "release_tip": tip, "unapproved_commits": unapproved})


def merge_release_into_task(
    worktree: pathlib.Path, release_commit: str, *, expected_branch: str | None = None,
    participant: SourceState | None = None,
) -> str:
    """Merge an exact commit, including into a participant without a checkout.

    For a participant the caller supplies the primary checkout and the state
    just observed. Never switch that checkout to perform a branch-only merge.
    """
    if participant is not None:
        if not expected_branch:
            raise PromotionError("A participating branch must be named.")
        owners = _branch_worktrees(worktree, require_available=expected_branch)
        if _required_worktree(owners, expected_branch) != participant.worktree:
            raise PromotionError(f"Worktree changed for {expected_branch}.")
        head = participant.head
        if participant.worktree is None:
            if _is_ancestor(worktree, release_commit, head):
                return head
            target = release_commit
            if not _is_ancestor(worktree, head, release_commit):
                # Git computes the merge without writing an index or touching
                # local files. A conflicting tree must never become a commit.
                merge = run_command(_git(worktree, "merge-tree", "--write-tree", "--name-only",
                                         "--no-messages", "-z", head, release_commit), cwd=worktree)
                tree, *paths = merge.stdout.rstrip("\0").split("\0")
                if merge.returncode:
                    raise PromotionError(f"Cannot merge into {expected_branch}.", {
                        "status": "merge_conflict" if merge.returncode == 1 else "operation_failed",
                        "conflict_paths": paths, "message": _command_detail(merge),
                    })
                target = require_output(_git(worktree, "commit-tree", "--no-gpg-sign", tree,
                                             "-p", head, "-p", release_commit,
                                             "-m", f"Merge accepted changes into {expected_branch}"), cwd=worktree).strip()
            if _selected_worktree(worktree, expected_branch) is not None:
                raise PromotionError(f"Branch was checked out during promotion: {expected_branch}")
            require_success(_git(worktree, "update-ref", f"refs/heads/{expected_branch}", target, head), cwd=worktree)
            return target
        primary = worktree
        worktree = participant.worktree
        if (_primary_checkout(worktree) != primary
                or require_output(_git(worktree, "branch", "--show-current"), cwd=worktree).strip() != expected_branch):
            raise PromotionError(f"Branch changed in {worktree}.")
        if head == release_commit and _worktree_status(worktree, primary):
            # An interruption may have moved the ref without its checkout.
            # Only the known original index and files qualify for repair.
            fast_forward_branch(worktree, head, expected_old_commit=head, expected_branch=expected_branch)
    _clean(worktree, "before merging required history")
    head = _branch_head(worktree, "HEAD")
    if participant is not None and participant.head != head:
        raise PromotionError(f"Branch changed before merging into {worktree}.")
    if _is_ancestor(worktree, release_commit, head):
        return head
    if _is_ancestor(worktree, head, release_commit):
        fast_forward_branch(worktree, release_commit, expected_old_commit=head, expected_branch=expected_branch)
        return release_commit
    if run_command(_git(worktree, "rev-parse", "--verify", "MERGE_HEAD"), cwd=worktree).returncode == 0:
        raise PromotionError("An existing merge must be completed before promotion.")
    if expected_branch and require_output(_git(worktree, "branch", "--show-current"), cwd=worktree).strip() != expected_branch:
        raise PromotionError(f"Checkout changed before merging into {expected_branch}: {worktree}")
    merged = run_command(_git(worktree, "merge", "--no-edit", "--no-gpg-sign", "--no-overwrite-ignore",
                              release_commit), cwd=worktree)
    if merged.returncode:
        conflicts = _conflicting_paths(worktree, worktree)
        active = run_command(_git(worktree, "rev-parse", "--verify", "MERGE_HEAD"), cwd=worktree)
        if (active.returncode == 0 and active.stdout.strip() == release_commit
                and _branch_head(worktree, "HEAD") == head
                and (not expected_branch or _selected_worktree(worktree, expected_branch) == worktree)):
            require_success(_git(worktree, "merge", "--abort"), cwd=worktree)
        shared = run_command(_git(worktree, "merge-base", head, release_commit), cwd=worktree)
        raise PromotionError(f"Could not merge the requested commit into {worktree}.", {
            "task_worktree": str(worktree), "task_head": head, "incoming_commit": release_commit,
            "common_ancestor": shared.stdout.strip() if shared.returncode == 0 else None,
            "status": "merge_conflict" if conflicts else "operation_failed",
            "conflict_paths": conflicts, "message": _command_detail(merged)})
    return _branch_head(worktree, "HEAD")


def align_branch(
    repo_root: pathlib.Path, branch: str, revision: str,
    worktree: pathlib.Path | None,
) -> None:
    """Align an explicitly selected ref, updating its checkout when it has one."""
    if _local_branch_head(repo_root, branch) == revision:
        return
    if worktree is None:
        require_success(_git(repo_root, "branch", "-f", branch, revision), cwd=repo_root)
    else:
        require_success(_git(worktree, "switch", "--no-overwrite-ignore", "-C", branch, revision), cwd=worktree)
