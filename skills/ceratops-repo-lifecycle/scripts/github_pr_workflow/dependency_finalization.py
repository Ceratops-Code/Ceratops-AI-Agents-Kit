"""Publish approved dependency updates through guarded release/local batches."""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import runpy
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import git_branch_operations as git_branches
from github_contract_engine.format_report import sanitize_for_output

from .dependency_common import (
    RELEASE_BRANCH,
    REPO_FIELDS,
    TERMINAL_MERGE_STATES,
    WorkflowError,
    as_list,
    as_object,
    blocker_applies_to_pr,
    compact_error,
    emit_result,
    load_json,
    parse_pr_identifiers,
    refresh_snapshot,
    run_command,
    scoped_blocker,
    snapshot_failure_message,
    utc_now,
    write_json,
)
from .dependency_evidence import fetch_pr_batch
from .preserve_check_references import parse_promotion_scope, scope_path


def review_pr_index(review_result: dict[str, Any]) -> dict[tuple[str, int], dict[str, Any]]:
    index: dict[tuple[str, int], dict[str, Any]] = {}
    for repo in review_result.get("repositories", []):
        if not isinstance(repo, dict):
            continue
        full_name = str(repo.get("repo") or "")
        for pr in repo.get("pull_requests", []):
            if isinstance(pr, dict) and isinstance(pr.get("number"), int):
                index[(full_name.lower(), int(pr["number"]))] = {"repository": repo, "pr": pr}
    return index


def review_approved_head(approved_item: dict[str, Any]) -> str | None:
    """Return the exact PR head whose dependency evidence was approved."""

    pr = approved_item.get("pr")
    live = pr.get("live") if isinstance(pr, dict) else None
    head = live.get("head_oid") if isinstance(live, dict) else None
    return head if isinstance(head, str) and head else None


def head_binding_blocker(
    repo: str,
    number: int,
    approved_head: str,
    live: dict[str, Any],
) -> dict[str, Any] | None:
    """Block live dependency content that differs from review approval."""

    live_head = live.get("head_oid")
    if live_head != approved_head:
        return {"repo": repo, "pr": number, "check": "review_head", "message": (
            f"PR head changed from review-approved commit {approved_head!r} "
            f"to {live_head!r}; run a new review and approval"
        )}
    if live.get("base_ref") != RELEASE_BRANCH:
        return {"repo": repo, "pr": number, "check": "dependabot_release_target", "message": (
            f"PR targets {live.get('base_ref')!r}; retarget to {RELEASE_BRANCH} and run review again"
        )}
    return None


def fetch_repo_policy(repo: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    completed = run_command(["gh", "repo", "view", repo, "--json", REPO_FIELDS])
    if completed.returncode != 0:
        return None, {"repo": repo, "check": "repository_policy", "message": compact_error(completed)}
    try:
        value = json.loads(completed.stdout or "{}")
    except json.JSONDecodeError as exc:
        return None, {"repo": repo, "check": "repository_policy", "message": f"invalid JSON: {exc}"}
    if not isinstance(value, dict):
        return None, {"repo": repo, "check": "repository_policy", "message": "expected JSON object"}
    return value, None


def check_summary(live: dict[str, Any]) -> dict[str, Any]:
    checks = [
        item for item in as_list(live.get("checks")) if isinstance(item, dict)
    ]
    return {
        "total": len(checks),
        "failed": [item.get("name") for item in checks if item.get("classification") == "failed"],
        "pending": [item.get("name") for item in checks if item.get("classification") == "pending"],
    }


def readiness_reasons(live: dict[str, Any], policy: dict[str, Any], admin: bool) -> list[str]:
    reasons: list[str] = []
    if str(live.get("state") or "").upper() in {"MERGED", "CLOSED"}:
        # Publication requires Git ancestry for a terminal PR. Only an open
        # PR can acquire a new source review or be merged individually.
        return []
    if str(live.get("state") or "").upper() != "OPEN":
        reasons.append(f"state:{live.get('state')}")
    if live.get("is_draft"):
        reasons.append("draft")
    checks = check_summary(live)
    if checks["failed"]:
        reasons.append("checks_failed")
    if checks["pending"]:
        reasons.append("checks_pending")
    if str(live.get("mergeable") or "").upper() != "MERGEABLE":
        reasons.append(f"mergeable:{live.get('mergeable')}")
    review = str(live.get("review_decision") or "").upper()
    if review == "CHANGES_REQUESTED":
        reasons.append("changes_requested")
    elif review == "REVIEW_REQUIRED" and not admin:
        reasons.append("review_required")
    merge_state = str(live.get("merge_state") or "").upper()
    if merge_state in TERMINAL_MERGE_STATES and not (
        merge_state == "BLOCKED" and admin and not checks["failed"] and not checks["pending"]
    ):
        reasons.append(f"merge_state:{merge_state.lower()}")
    if policy.get("isArchived"):
        reasons.append("repository_archived")
    if str(policy.get("viewerPermission") or "").upper() not in {"ADMIN", "MAINTAIN", "WRITE"}:
        reasons.append(f"viewer_permission:{policy.get('viewerPermission')}")
    return sorted(set(reasons))


def fingerprint(
    repo: str,
    number: int,
    live: dict[str, Any],
    policy: dict[str, Any],
    admin: bool,
    reasons: list[str],
) -> str:
    state = {
        "repo": repo.lower(),
        "pr": number,
        "head": live.get("head_oid"),
        "checks": live.get("checks"),
        "review": live.get("review_decision"),
        "mergeable": live.get("mergeable"),
        "merge_state": live.get("merge_state"),
        "state": live.get("state"),
        "draft": live.get("is_draft"),
        "policy": {
            key: policy.get(key)
            for key in (
                "isArchived",
                "mergeCommitAllowed",
                "rebaseMergeAllowed",
                "squashMergeAllowed",
                "viewerPermission",
            )
        },
        "admin": admin,
        "reasons": reasons,
    }
    canonical = json.dumps(state, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def prior_fingerprints(path: pathlib.Path) -> dict[tuple[str, int], str]:
    if not path.is_file():
        return {}
    try:
        prior = load_json(path)
    except WorkflowError:
        return {}
    result = {}
    for item in prior.get("pull_requests", []):
        if not isinstance(item, dict):
            continue
        repo = item.get("repo")
        number = item.get("pr")
        value = item.get("fingerprint")
        if isinstance(repo, str) and isinstance(number, int) and isinstance(value, str):
            result[(repo.lower(), number)] = value
    return result


def snapshot_open_pr_keys(
    snapshot: dict[str, Any],
) -> set[tuple[str, int]] | None:
    """Return open Dependabot PR keys, or ``None`` when evidence is malformed.

    A missing or malformed membership list must never prove that an approved PR
    was resolved. Callers conservatively require another review in that case.
    """

    raw = snapshot.get("open_dependabot_prs")
    if not isinstance(raw, list):
        return None
    keys: set[tuple[str, int]] = set()
    for item in raw:
        if not isinstance(item, dict):
            return None
        repo = item.get("repo")
        number = item.get("number")
        if not isinstance(repo, str) or not repo or not isinstance(number, int):
            return None
        keys.add((repo.lower(), number))
    return keys


def choose_merge_method(policy: dict[str, Any], requested: str) -> str | None:
    """Match Ship's merge commit and preserve every approved source ancestor."""
    return "merge" if requested in {"auto", "merge"} and policy.get("mergeCommitAllowed") else None


def merge_helper_directory() -> pathlib.Path:
    path = pathlib.Path(__file__).resolve().parents[1]
    if not (path / "github_pr_workflow").is_dir():
        raise WorkflowError(f"GitHub PR workflow package not found at {path}")
    return path


def review_dependency_source(
    repo: str, number: int, checkout: pathlib.Path, expected_head: str,
    *, admin: bool, wait_seconds: int, interval_seconds: int,
) -> dict[str, Any]:
    """Apply the merge action's read-only gates without merging the bot branch."""
    from . import codex_review, merge, readiness

    url = f"https://github.com/{repo}/pull/{number}"
    first = merge._validate_readiness(url, checkout, allow_admin_review_bypass=admin)
    if first.get("head_oid") != expected_head or first.get("base") != RELEASE_BRANCH:
        raise WorkflowError("dependency PR head or release target changed before its review gate")
    review = codex_review.wait_for_codex_threads(
        url, repo, wait_seconds=wait_seconds, interval_seconds=interval_seconds,
        authors=codex_review.DEFAULT_CODEX_AUTHORS, cwd=checkout,
    )
    final = merge._validate_readiness(url, checkout, allow_admin_review_bypass=admin)
    if final.get("base") != RELEASE_BRANCH or any(
        item.get("head_oid") != expected_head for item in (review, final)
    ):
        raise WorkflowError("dependency PR head or release target changed during its review gate")
    if int(review.get("active_codex_thread_count") or 0):
        raise WorkflowError("dependency PR has active Codex review threads")
    if int(review.get("unresolved_review_thread_count") or 0):
        base = final.get("base")
        if not isinstance(base, str) or readiness.review_thread_resolution_required(base, checkout):
            raise WorkflowError("dependency PR has unresolved required review threads")
    return final


def review_dependency_batches(
    batches: dict[str, list[dict[str, Any]]], args: argparse.Namespace,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Overlap read-only review windows, retaining every exact-head gate.

    No publication starts until every worker stops. Each source keeps the full
    configured wait and its before/after readiness checks; a failed source does
    not consume independent approvals. Bound network concurrency for large queues.
    """
    candidates = []
    reviewed: dict[str, list[dict[str, Any]]] = {}
    for repo, items in batches.items():
        for item in items:
            if item.get("live", {}).get("state") in {"MERGED", "CLOSED"}:
                reviewed.setdefault(repo, []).append(item)
            else:
                candidates.append(item)
    blockers: list[dict[str, Any]] = []
    if not candidates:
        return reviewed, blockers
    with ThreadPoolExecutor(max_workers=min(32, len(candidates))) as executor:
        pending = [executor.submit(
            review_dependency_source, item["repo"], item["pr"],
            pathlib.Path(item["checkout"]), item["approved_head"],
            admin=args.admin, wait_seconds=args.wait_seconds,
            interval_seconds=args.interval_seconds,
        ) for item in candidates]
        # Keep output ordering stable while the independent reads run together.
        for item, future in zip(candidates, pending, strict=True):
            try:
                future.result()
            except (OSError, RuntimeError, ValueError) as exc:
                blockers.append({
                    "repo": item["repo"], "pr": item["pr"],
                    "check": "source_review", "message": str(exc),
                })
            else:
                reviewed.setdefault(item["repo"], []).append(item)
    return reviewed, blockers


def dependency_command(root: pathlib.Path, *command: str) -> str:
    """Preserve child failures in the caller's bounded current JSON report."""
    completed = run_command(list(command), cwd=root)
    if completed.returncode:
        raise WorkflowError(json.dumps({
            "operation": "dependency_release", "target": str(root),
            "command": list(command), "runtime": sys.executable,
            "exit_status": completed.returncode,
            "stdout": completed.stdout or "<absent>", "stderr": completed.stderr or "<absent>",
        }))
    return completed.stdout.strip()


def dependency_ancestor(root: pathlib.Path, commit: str, target: str) -> bool:
    completed = run_command(["git", "merge-base", "--is-ancestor", commit, target], cwd=root)
    if completed.returncode not in (0, 1):
        dependency_command(root, "git", "merge-base", "--is-ancestor", commit, target)
    return completed.returncode == 0


def publish_dependency_batch(
    repo: str, items: list[dict[str, Any]], checkout: pathlib.Path, args: argparse.Namespace,
) -> tuple[dict[str, Any], str | None]:
    """Stage approved heads in one thread worktree and delegate publication.

    Promotion/Ship owns release locks, SDLC checks, reviews, remote merge and
    cleanup. Current Git/GitHub state supports fresh calls after completed
    effects. An unresolved Git operation blocks without discarding work.
    Unrelated unpublished content needs exact caller-authorized release ancestry.

    Promote and Ship own their failure reports under the canonical task temp
    directory and remove resolved diagnostics on success. Snapshot/final/sync
    outputs retain their existing adapter owners and bounded retention.
    """
    from .command import run_command_for_json

    result: dict[str, Any] = {"repo": repo, "status": "blocked", "pull_requests": []}
    try:
        common = pathlib.Path(dependency_command(
            checkout, "git", "rev-parse", "--path-format=absolute", "--git-common-dir",
        )).resolve()
        primary = common.parent
        if common.name != ".git":
            raise WorkflowError("dependency publication requires a primary Git repository")
        if dependency_command(primary, "git", "status", "--porcelain"):
            raise WorkflowError(f"primary checkout contains uncommitted work: {primary}")
        task = getattr(args, "task_name", "dependency-maintenance")
        if not task or any(char not in "abcdefghijklmnopqrstuvwxyz0123456789-_" for char in task):
            raise WorkflowError("invalid dependency task name")
        worktree = primary.parent / "worktrees" / primary.name / task
        result.update(worktree=str(worktree), release_branch="release/local")
        dependency_command(primary, "git", "fetch", "--prune", "origin")
        base_ref = items[0]["default_branch"]
        if not base_ref or base_ref == RELEASE_BRANCH or any(
            item["default_branch"] != base_ref for item in items
        ):
            raise WorkflowError("approved updates require one default branch distinct from release/local")
        base = dependency_command(primary, "git", "rev-parse", f"origin/{base_ref}")
        release = git_branches._local_branch_head(primary, RELEASE_BRANCH) or base
        allowed = [base]
        authorities = []
        staging_ref = "refs/remotes/origin/release/local"
        staging = git_branches._branch_head(primary, staging_ref) if git_branches._ref_exists(primary, staging_ref) else None
        for authority in getattr(args, "include_unpublished_release", []):
            identity, separator, commit = authority.partition("=")
            if not separator or len(commit) != 40 or any(
                char not in "0123456789abcdefABCDEF" for char in commit
            ):
                raise WorkflowError("release authority must be OWNER/REPO=40-character-commit")
            if identity.lower() == repo.lower():
                if not any(dependency_ancestor(primary, commit, tip) for tip in (release, staging) if tip):
                    raise WorkflowError(f"authorized release commit is absent: {commit}")
                allowed.append(commit)
                authorities.append(commit)
        remaining_open = []
        published_heads = set()
        for item in items:
            number, head = item["pr"], item["approved_head"]
            available = run_command(["git", "cat-file", "-e", f"{head}^{{commit}}"], cwd=primary).returncode == 0
            if available and dependency_ancestor(primary, head, base):
                published_heads.add(head)
                allowed.append(head)
                continue
            if item.get("live", {}).get("state") == "CLOSED":
                raise WorkflowError(f"PR #{number} was closed and its reviewed commit has not been published.")
            if item.get("live", {}).get("state") == "MERGED":
                if not any(dependency_ancestor(primary, head, tip) for tip in (base, staging) if tip):
                    raise WorkflowError(f"PR #{number} is merged but its approved commit is absent from the remote branches")
                allowed.append(head)
                continue
            dependency_command(primary, "git", "fetch", "origin", f"refs/pull/{number}/head")
            fetched = dependency_command(primary, "git", "rev-parse", "FETCH_HEAD")
            if fetched != head:
                raise WorkflowError(f"PR #{number} changed from approved head {head} to {fetched}")
            allowed.append(head)
            remaining_open.append(head)
        reviewed_heads = {item["approved_head"] for item in items}
        already_published = published_heads == reviewed_heads and all(dependency_ancestor(primary, commit, base) for commit in authorities)
        report_directory = primary.parent / "tmp" / primary.name / task
        invocation = []
        if already_published:
            result["publication"] = {"status": "already_published"}
            # A previous Ship may have merged and exited before local cleanup.
            # Only its matching, already-published acceptance can resume Ship.
            path = scope_path(primary, RELEASE_BRANCH)
            if path.is_file():
                record = load_json(path)
                target = record.get("target_commit")
                if isinstance(target, str) and dependency_ancestor(primary, target, base):
                    scope = parse_promotion_scope(record, primary, RELEASE_BRANCH, target)
                    branch = (dependency_command(worktree, "git", "branch", "--show-current")
                              if (worktree / ".git").is_file() else f"codex/{task}")
                    if (any(source["branch"] == branch for source in scope["sources"])
                            and all(dependency_ancestor(primary, head, target) for head in reviewed_heads)):
                        invocation = [
                            sys.executable, str(merge_helper_directory() / "ship-repository.py"),
                            "--repo-root", str(primary), "--head-branch", RELEASE_BRANCH,
                            "--base-branch", base_ref, "--commit", target, "--reusable-head",
                            "--report-directory", str(report_directory),
                        ]
        else:
            git_branches.require_authorized_release_history(primary, release, allowed, reviewed_branch=RELEASE_BRANCH)
            branch = f"codex/{task}"
            if worktree.exists():
                actual_root = pathlib.Path(dependency_command(
                    worktree, "git", "rev-parse", "--show-toplevel",
                )).resolve()
                actual_common = pathlib.Path(dependency_command(
                    worktree, "git", "rev-parse", "--path-format=absolute", "--git-common-dir",
                )).resolve()
                if actual_root != worktree or actual_common != common:
                    raise WorkflowError(f"task path is not this repository's registered worktree: {worktree}")
                branch = dependency_command(worktree, "git", "branch", "--show-current")
                if not branch or branch in {base_ref, "release/local"}:
                    raise WorkflowError("dependency staging requires an attached task branch")
                if dependency_command(worktree, "git", "status", "--porcelain"):
                    raise WorkflowError(f"task worktree contains uncommitted work: {worktree}")
                git_branches.require_authorized_release_history(worktree, "HEAD", [release, *allowed])
            else:
                dependency_command(primary, "git", "worktree", "add", "-b", branch, str(worktree), release)
            result["source_branch"] = branch
            for head in remaining_open:
                git_branches.merge_release_into_task(worktree, head)
            for item in items:
                live, error = fresh_live(repo, item["pr"])
                if error or live is None:
                    raise WorkflowError(str(error or "source PR was not returned"))
                if blocker := head_binding_blocker(repo, item["pr"], item["approved_head"], live):
                    raise WorkflowError(blocker["message"])
                original_state = item.get("live", {}).get("state")
                if original_state and live.get("state") != original_state:
                    raise WorkflowError(f"PR #{item['pr']} changed from {original_state} to {live.get('state')}; prepare using its current state.")
            body = "Publish approved dependency updates through release/local.\n\n" + "\n".join(
                f"- https://github.com/{repo}/pull/{item['pr']} at {item['approved_head']}" for item in items
            )
            invocation = [
                sys.executable, str(merge_helper_directory() / "promote-repository.py"),
                "--repo-root", str(worktree), "--source-branch", branch,
                "--main-branch", base_ref, "--release-branch", "release/local",
                "--remote-name", "origin", "--ship-after-promotion",
                "--title", "Update approved dependencies", "--body", body,
                "--report-directory", str(report_directory),
                *(arg for commit in sorted(reviewed_heads) for arg in ("--reviewed-pr-commit", commit)),
                *(arg for commit in dict.fromkeys(authorities) for arg in ("--include-unpublished-release", commit)),
            ]
        if invocation:
            code, publication = run_command_for_json(invocation, cwd=primary)
            result.update(publication=publication, invocation=invocation)
            if code or publication.get("status") not in {"shipped", "already_shipped"}:
                raise WorkflowError(f"release publication incomplete; see result (exit {code})")
        dependency_command(primary, "git", "fetch", "origin")
        for item in items:
            number, head = item["pr"], item["approved_head"]
            if not dependency_ancestor(primary, head, f"origin/{base_ref}"):
                raise WorkflowError(f"published default branch lacks approved PR #{number} at {head}")
            live, error = fresh_live(repo, number)
            if error or live is None:
                raise WorkflowError(str(error or "published source PR was not returned"))
            if live.get("head_oid") != head:
                raise WorkflowError(f"PR #{number} advanced after publication; newer work retained")
            state = str(live.get("state") or "").upper()
            if state == "OPEN":
                dependency_command(
                    primary, "gh", "api", "--method", "PATCH",
                    f"repos/{repo}/pulls/{number}", "-f", "state=closed",
                )
                state = "CLOSED"
            result["pull_requests"].append({
                "repo": repo, "pr": number, "approved_head": head,
                "status": "merged" if state == "MERGED" else "published",
                "reason": "approved commit is contained in the published default branch",
            })
        result["status"] = "published"
        return result, None
    except (OSError, RuntimeError, ValueError) as exc:
        result["message"] = str(exc)
        failure = getattr(exc, "payload", None)
        if isinstance(failure, dict):
            result["failure"] = failure
        return result, str(exc)


def run_sync(
    helper: pathlib.Path,
    snapshot: pathlib.Path,
    output: pathlib.Path,
    workspace_root: pathlib.Path,
    reviewed_checkout_paths: dict[str, str],
) -> tuple[dict[str, Any] | None, str | None]:
    """Keep each reviewed repository bound to its exact checkout during sync."""
    invocation = [
        sys.executable,
        str(helper),
        "--snapshot",
        str(snapshot),
        "--output",
        str(output),
        "--workspace-root",
        str(workspace_root),
    ]
    for repo, path in sorted(reviewed_checkout_paths.items()):
        invocation.extend(["--checkout", f"{repo}={path}"])
    completed = run_command(invocation)
    if completed.returncode != 0:
        return None, json.dumps(sanitize_for_output({
            "operation": "local_checkout_sync", "target": str(workspace_root),
            "command": invocation, "runtime": sys.executable,
            "exit_status": completed.returncode,
            "stdout": completed.stdout or "<absent>",
            "stderr": completed.stderr or "<absent>",
        }, retain_diagnostics=True))
    try:
        return load_json(output), None
    except WorkflowError as exc:
        return None, str(exc)


def fresh_live(repo: str, number: int) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    details, blockers = fetch_pr_batch({repo: {number}})
    if blockers:
        return None, blockers[0]
    value = details.get((repo.lower(), number))
    if value is None:
        return None, {"repo": repo, "pr": number, "check": "pr_query", "message": "PR not returned"}
    return value, None


def _git_value(root: pathlib.Path, *arguments: str) -> str:
    completed = run_command(["git", *arguments], cwd=root)
    if completed.returncode:
        raise WorkflowError(compact_error(completed))
    return completed.stdout.strip()


def selected_worktree_cleanup(
    checkout: dict[str, Any], approved_head: str, base_ref: str
) -> tuple[dict[str, str] | None, str | None]:
    """Pin cleanup to an explicit checkout at the approved PR commit.

    Primary checkouts are never cleanup candidates. The existing pending-work
    manager owns deletion after merge and sync; this function only records the
    selected branch and canonical task-worktree identity before the merge.
    """

    if not checkout.get("explicit"):
        return None, None
    try:
        worktree = pathlib.Path(str(checkout["path"])).resolve()
        common = pathlib.Path(_git_value(
            worktree, "rev-parse", "--path-format=absolute", "--git-common-dir"
        )).resolve()
        primary = common.parent
        if worktree == primary:
            return None, None
        expected_parent = primary.parent / "worktrees" / primary.name
        if common.name != ".git" or worktree.parent != expected_parent:
            raise WorkflowError("selected checkout is outside the managed task-worktree root")
        branch = _git_value(worktree, "branch", "--show-current")
        if not branch or not base_ref or branch == base_ref:
            raise WorkflowError("cleanup requires a selected source branch and a distinct base")
        if _git_value(worktree, "rev-parse", "HEAD") != approved_head:
            raise WorkflowError("selected worktree is not at the review-approved PR head")
        registered = _git_value(
            primary, "for-each-ref", "--format=%(worktreepath)", f"refs/heads/{branch}"
        )
        if not registered or pathlib.Path(registered).resolve() != worktree:
            raise WorkflowError("selected source branch is registered in another worktree")
        if _git_value(worktree, "status", "--porcelain"):
            raise WorkflowError("selected worktree contains uncommitted work")
        return {
            "repo_root": str(primary), "worktree": str(worktree),
            "branch": branch, "head": approved_head, "base_ref": base_ref,
        }, None
    except (OSError, WorkflowError) as exc:
        return None, str(exc)


def finalize_worktree_cleanup(
    plan: dict[str, str],
) -> tuple[dict[str, Any], str | None]:
    """Delegate removal and residual-folder verification to the cleanup owner.

    A scope containing another task's source is preserved. On failure the
    manager's checkpoint and exact selected identity remain in the result for
    recovery; no alternate recursive-delete implementation is used here.
    """

    result: dict[str, Any] = {"plan": plan}
    try:
        primary = pathlib.Path(plan["repo_root"])
        worktree = pathlib.Path(plan["worktree"])
        current_plan, error = selected_worktree_cleanup(
            {"explicit": True, "path": str(worktree)}, plan["head"], plan["base_ref"]
        )
        if error or current_plan != plan:
            raise WorkflowError(error or "selected worktree identity changed after merge")
        base = plan["base_ref"]
        if _git_value(primary, "branch", "--show-current") != base:
            raise WorkflowError("primary checkout is not on the synchronized PR base")
        target = _git_value(primary, "rev-parse", "HEAD")
        if target != _git_value(primary, "rev-parse", f"refs/remotes/origin/{base}"):
            raise WorkflowError("primary checkout is not synchronized with origin")
        if _git_value(primary, "status", "--porcelain"):
            raise WorkflowError("primary checkout contains uncommitted work")
        manager = runpy.run_path(str(merge_helper_directory() / "manage-pending-work.py"))
        scope = manager["_scope_path"](primary, base)
        if scope.exists():
            sources = load_json(scope).get("sources")
            if not isinstance(sources, list) or not sources or any(
                not isinstance(source, dict)
                or source.get("branch") != plan["branch"]
                or source.get("commit") != plan["head"]
                for source in sources
            ):
                raise WorkflowError("pending-work scope contains another task; cleanup preserved")
        recorded = manager["record_scope"](
            primary, target_branch=base, target_commit=target,
            source_branches=[plan["branch"]],
        )
        result["record"] = recorded
        if recorded.get("status") != "ready":
            raise WorkflowError("selected worktree is not ready for cleanup; see recorded findings")
        if recorded.get("source_branches") != [plan["branch"]]:
            raise WorkflowError("pending-work selection changed during recording; cleanup preserved")
        finalized = manager["remove_completed_task_work"](
            primary, scope, target_branch=base, target_commit=target,
            current_branch=base, current_commit=target,
        )
        result["result"] = finalized
        if (
            finalized.get("status") != "finalized"
            or finalized.get("preserved")
            or finalized.get("preserved_worktrees")
            or worktree.exists()
        ):
            raise WorkflowError("selected worktree cleanup is incomplete; see retained state")
        result["status"] = "cleaned"
        return result, None
    except (OSError, RuntimeError, ValueError) as exc:
        result["status"] = "blocked"
        result["message"] = str(exc)
        return result, str(exc)


def finalize(args: argparse.Namespace) -> int:
    """Finalize only explicitly approved PRs and persist every blocker."""

    workspace_root = args.workspace_root.resolve()
    review_result = load_json(args.review)
    if "failure" in review_result:
        raise WorkflowError(f"Dependency review failed: {as_object(review_result['failure']).get('message')}")
    saved_urls = review_result.get("selected_prs", [])
    if ("selected_prs" in review_result
            and not (isinstance(saved_urls, list) and saved_urls and all(isinstance(url, str) for url in saved_urls))):
        raise WorkflowError("The review's PR selection is unreadable. Run dependency-review again.")
    saved = parse_pr_identifiers(saved_urls, urls_only=True)
    selection = parse_pr_identifiers(getattr(args, "pr", ()), urls_only=True) or saved
    args.pr = list(selection.values())
    if saved and (outside := [url for key, url in selection.items() if key not in saved]):
        raise WorkflowError(f"Selected PRs outside the supplied review: {', '.join(outside)}")
    review_index = review_pr_index(review_result)
    reviewed_alert_prs = {
        (repository["repo"].lower(), alert["number"]): set(as_object(alert.get("review")).get("candidate_pull_requests", []))
        for repository in review_result.get("repositories", []) for alert in repository.get("alerts", [])
    } if selection else {}
    if selection and not saved:
        for key, url in selection.items():
            if key not in review_index:
                raise WorkflowError(f"Selected PR {url} was not found in the supplied review.")
    review_blockers = [
        scoped_blocker(item)
        for item in as_list(review_result.get("blockers"))
    ]
    if (
        bool(as_object(review_result.get("outcome")).get("blocked"))
        and not review_blockers
    ):
        review_blockers.append(
            scoped_blocker(
                {
                    "check": "review_gate",
                    "message": "blocked review has no scoped blocker records",
                }
            )
        )
    if selection:
        review_blockers = [item for item in review_blockers
                           if any(blocker_applies_to_pr(item, repo, number) for repo, number in selection)]
    # A saved review can outlive the check that wrote it. An upstream version
    # query in an older PR report cannot prevent the locked install and tests.
    review_blockers = [item for item in review_blockers if not (
        item.get("scope") == "pull_request" and item.get("check") == "registry_review"
        and (str(item.get("repo", "")).lower(), item.get("pr")) in review_index
    )]
    approved: dict[tuple[str, int], str] = {}
    blockers: list[dict[str, Any]] = list(review_blockers)
    for raw in args.approved_pr:
        try:
            approved.update(parse_pr_identifiers([raw]))
        except WorkflowError as exc:
            if selection:
                raise
            blockers.append({"check": "approved_pr", "message": str(exc)})
    for key, url in approved.items():
        if selection and key not in selection:
            raise WorkflowError(f"Approval for {url} is outside the selected PRs.")
    previous = prior_fingerprints(args.output)

    review_summary = as_object(review_result.get("summary"))
    org = str(review_summary.get("org") or args.org)
    if not org:
        raise WorkflowError("organization is absent from review and --org")
    snapshot_meta = as_object(review_result.get("snapshot"))
    snapshot_summary = as_object(snapshot_meta.get("summary"))
    exclusions = snapshot_summary.get("excluded_repositories")
    exclusion_list = [str(item) for item in exclusions] if isinstance(exclusions, list) else []
    results: list[dict[str, Any]] = []
    policies: dict[str, dict[str, Any]] = {}
    merged_count = 0
    ready_batches: dict[str, list[dict[str, Any]]] = {}
    batch_results: list[dict[str, Any]] = []
    # Resolve the entire selection before reviewing or publishing the first approval.
    # A PR already closed by a previous attempt still exists and can be reported.
    initial_snapshot = None
    if selection:
        initial_snapshot = refresh_snapshot(args.snapshot_helper, org, exclusion_list, args.snapshot,
                                            selection, include_closed=True, reviewed_alert_prs=reviewed_alert_prs)

    for repo, number in approved:
        key = (repo.lower(), number)
        approved_item = review_index.get(key)
        if approved_item is not None:
            repo = approved_item["repository"]["repo"]
        applicable_review_blockers = [
            item
            for item in review_blockers
            if blocker_applies_to_pr(item, repo, number)
        ]
        if applicable_review_blockers:
            scopes = sorted(
                {str(item.get("scope") or "global") for item in applicable_review_blockers}
            )
            blocker = {
                "scope": "pull_request",
                "repo": repo,
                "pr": number,
                "check": "review_gate",
                "message": (
                    f"{len(applicable_review_blockers)} applicable review "
                    f"blocker(s): {', '.join(scopes)}"
                ),
            }
            results.append({**blocker, "status": "blocked"})
            continue
        if approved_item is None:
            blocker = {
                "repo": repo,
                "pr": number,
                "check": "approved_pr",
                "message": "PR was not present in the current review queue",
            }
            blockers.append(blocker)
            results.append({**blocker, "status": "blocked"})
            continue
        approved_head = review_approved_head(approved_item)
        if approved_head is None:
            blocker = {
                "repo": repo,
                "pr": number,
                "check": "review_head",
                "message": "review approval is missing an exact PR head",
            }
            blockers.append(blocker)
            results.append({**blocker, "status": "blocked"})
            continue
        repository = approved_item["repository"]
        approved_live = as_object(as_object(approved_item.get("pr")).get("live"))
        if as_object(approved_live.get("rebase_wait")).get("status") == "timed_out":
            blocker = {
                "repo": repo, "pr": number, "check": "dependabot_rebase",
                "message": "review rebase wait expired; repair and run a new review and approval",
            }
            blockers.append(blocker)
            results.append({**blocker, "status": "blocked"})
            continue
        if repository.get("archived") or repository.get("requires_report_only"):
            blocker = {
                "repo": repo,
                "pr": number,
                "check": "archived_repository",
                "message": "archived repositories are report-only",
            }
            blockers.append(blocker)
            results.append({**blocker, "status": "blocked"})
            continue
        policy = policies.get(repo.lower())
        if policy is None:
            policy, policy_blocker = fetch_repo_policy(repo)
            if policy_blocker:
                blockers.append(policy_blocker)
                results.append({**policy_blocker, "pr": number, "status": "blocked"})
                continue
            assert policy is not None
            policies[repo.lower()] = policy
        method = choose_merge_method(policy, args.merge_method)
        if method is None:
            blocker = {
                "repo": repo,
                "pr": number,
                "check": "merge_method",
                "message": "release publication requires merge commits; squash and rebase discard approved source ancestry",
            }
            blockers.append(blocker)
            results.append({**blocker, "status": "blocked"})
            continue

        live, live_blocker = fresh_live(repo, number)
        if live_blocker:
            if selection:
                raise WorkflowError(f"Cannot read selected PR {selection[key]}: {live_blocker.get('message')}")
            blockers.append(live_blocker)
            results.append({**live_blocker, "status": "blocked"})
            continue
        assert live is not None
        head_blocker = head_binding_blocker(
            repo, number, approved_head, live
        )
        if head_blocker is None and approved_live.get("base_ref") != RELEASE_BRANCH:
            head_blocker = {
                "repo": repo, "pr": number, "check": "dependabot_release_target",
                "message": "approval is missing review evidence against release/local",
            }
        if head_blocker:
            blockers.append(head_blocker)
            results.append({**head_blocker, "status": "blocked"})
            continue
        reasons = readiness_reasons(live, policy, args.admin)
        current_fingerprint = fingerprint(repo, number, live, policy, args.admin, reasons)
        if reasons and previous.get(key) == current_fingerprint:
            item = {
                "repo": repo,
                "pr": number,
                "url": live.get("url"),
                "status": "unchanged_blocker",
                "reasons": reasons,
                "fingerprint": current_fingerprint,
                "live": live,
                "policy": policy,
            }
            results.append(item)
            blockers.append(
                {
                    "repo": repo,
                    "pr": number,
                    "check": "unchanged_blocker",
                    "message": ", ".join(reasons),
                }
            )
            continue

        deadline = time.monotonic() + max(0, args.wait_seconds)
        while "checks_pending" in reasons and time.monotonic() < deadline:
            remaining = max(0.0, deadline - time.monotonic())
            time.sleep(min(max(1, args.interval_seconds), remaining))
            live, live_blocker = fresh_live(repo, number)
            if live_blocker:
                if selection:
                    raise WorkflowError(f"Cannot read selected PR {selection[key]}: {live_blocker.get('message')}")
                blockers.append(live_blocker)
                results.append({**live_blocker, "status": "blocked"})
                live = None
                break
            assert live is not None
            head_blocker = head_binding_blocker(
                repo, number, approved_head, live
            )
            if head_blocker:
                blockers.append(head_blocker)
                results.append({**head_blocker, "status": "blocked"})
                live = None
                break
            reasons = readiness_reasons(live, policy, args.admin)
            current_fingerprint = fingerprint(repo, number, live, policy, args.admin, reasons)
        if live is None:
            continue
        if reasons:
            status = "unchanged_blocker" if previous.get(key) == current_fingerprint else "blocked"
            item = {
                "repo": repo,
                "pr": number,
                "url": live.get("url"),
                "status": status,
                "reasons": reasons,
                "fingerprint": current_fingerprint,
                "live": live,
                "policy": policy,
            }
            results.append(item)
            blockers.append(
                {
                    "repo": repo,
                    "pr": number,
                    "check": status,
                    "message": ", ".join(reasons),
                }
            )
            continue

        checkout_info = repository.get("checkout") if isinstance(repository.get("checkout"), dict) else {}
        checkout_path = checkout_info.get("path")
        if checkout_info.get("status") != "found" or not checkout_path:
            blocker = {
                "repo": repo,
                "pr": number,
                "check": "local_checkout",
                "message": "matching local checkout is required by the merge workflow",
            }
            blockers.append(blocker)
            results.append({**blocker, "status": "blocked", "fingerprint": current_fingerprint})
            continue
        ready_batches.setdefault(repo, []).append({
            "repo": repo, "pr": number, "approved_head": approved_head,
            "live": live, "checkout": str(checkout_path),
            "default_branch": as_object(policy.get("defaultBranchRef")).get("name"),
        })

    ready_batches, review_blockers = review_dependency_batches(ready_batches, args)
    blockers.extend(review_blockers)
    results.extend({**item, "status": "blocked"} for item in review_blockers)
    for repo, items in ready_batches.items():
        batch, error = publish_dependency_batch(repo, items, pathlib.Path(items[0]["checkout"]), args)
        batch_results.append(batch)
        completed = {item["pr"]: item for item in batch.get("pull_requests", [])}
        for item in items:
            if item["pr"] in completed:
                results.append(completed[item["pr"]])
                if completed[item["pr"]]["status"] == "merged":
                    merged_count += 1
            else:
                blocker = {
                    "repo": repo, "pr": item["pr"], "check": "release_publication",
                    "message": error or "release publication returned no PR outcome",
                }
                blockers.append(blocker)
                results.append({**blocker, "status": "blocked"})


    sync_result = None
    sync_error = None
    try:
        if initial_snapshot is not None and not ready_batches:
            final_snapshot, snapshot_process = initial_snapshot
        else:
            final_snapshot, snapshot_process = refresh_snapshot(
                args.snapshot_helper, org, exclusion_list, args.snapshot, selection, include_closed=True,
                reviewed_alert_prs=reviewed_alert_prs,
            )
        snapshot_fresh = snapshot_process.returncode == 0 and not bool(final_snapshot.get("outcome", {}).get("blocked"))
        if not snapshot_fresh:
            blockers.append(
                {
                    "check": "final_snapshot",
                    "message": snapshot_failure_message(
                        final_snapshot,
                        snapshot_process,
                    ),
                }
            )
        if snapshot_fresh or not selection:
            reviewed_checkout_paths = {
                repository["repo"]: as_object(repository.get("checkout"))["path"]
                for repository in as_list(review_result.get("repositories"))
                if isinstance(repository, dict) and isinstance(repository.get("repo"), str)
                and isinstance(as_object(repository.get("checkout")).get("path"), str)
                and as_object(repository.get("checkout"))["path"]
            }
            sync_result, sync_error = run_sync(
                args.sync_helper, args.snapshot, args.sync_output, workspace_root,
                reviewed_checkout_paths,
            )
    except WorkflowError as exc:
        if not selection:
            raise
        final_snapshot = {"outcome": {"blocked": True}, "summary": {}}
        blockers.append({"check": "final_snapshot", "message": str(exc)})
    if sync_error:
        blockers.append({"check": "local_checkout_sync", "message": sync_error})
    elif sync_result:
        for item in sync_result.get("repositories", []):
            if isinstance(item, dict) and item.get("status") in {"blocked", "dirty"}:
                blockers.append(
                    {
                        "repo": item.get("repo"),
                        "check": f"checkout_sync_{item.get('status')}",
                        "message": str(item.get("blocker") or item.get("reason") or item.get("path")),
                    }
                )

    final_summary = as_object(final_snapshot.get("summary"))
    sync_summary = as_object(sync_result.get("summary")) if sync_result else {}
    unchanged_count = sum(1 for item in results if item.get("status") == "unchanged_blocker")
    blocked_count = sum(1 for item in results if item.get("status") == "blocked")
    published_count = sum(1 for item in results if item.get("status") == "published")
    resolved_count = sum(1 for item in results if item.get("status") == "resolved_after_refresh")
    queue_present = bool(as_object(final_snapshot.get("outcome")).get("queue_present"))
    findings = review_summary.get("dependency_findings", []) if saved or not selection else []
    finding_needs_action = any(item.get("kind") != "information" for item in findings)
    summary = {
        "dependency_findings": findings,
        "approved_prs": len(approved),
        "merged": merged_count,
        "blocked": len(blockers),
        "blocked_prs": blocked_count,
        "unchanged_blockers": unchanged_count,
        "published": published_count,
        "resolved_after_refresh_prs": resolved_count,
        "open_dependabot_alerts": final_summary.get("open_dependabot_alerts"),
        "open_dependabot_prs": final_summary.get("open_dependabot_prs"),
        "repositories_with_work": final_summary.get("repositories_with_work"),
        "sync": {
            key: sync_summary.get(key)
            for key in ("updated", "current", "skipped", "dirty", "missing", "not_git", "blocked")
            if key in sync_summary
        },
    }
    blocked = bool(blockers)
    payload = {
        "schema": "ceratops-repo-lifecycle/dependency-finalize.v1",
        **({"selected_prs": list(selection.values())} if selection else {}),
        "generated_at": utc_now(),
        "outcome": {
            "routine": not blocked and not queue_present and not finding_needs_action and merged_count + published_count == 0,
            "changed": merged_count + published_count > 0,
            "blocked": blocked,
            "queue_present": queue_present,
            "attention_required": (
                blocked or queue_present or finding_needs_action or merged_count + published_count > 0
            ),
        },
        "summary": summary,
        "review": str(args.review),
        "snapshot": {"path": str(args.snapshot), "outcome": final_snapshot.get("outcome"), "summary": final_summary},
        "sync": {"path": str(args.sync_output), "result": sync_result},
        "pull_requests": results,
        "release_batches": batch_results,
        "blockers": blockers,
    }
    write_json(args.output, payload)
    status = "blocked" if blocked else ("changed" if merged_count + published_count else ("attention" if queue_present or finding_needs_action else "routine"))
    emit_result(status, args.output, summary, blockers)
    return 0
