"""Ship the selected Git branch using the pull request and its live checks."""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import pathlib
import re
from collections.abc import Mapping
from typing import Any

import git_branch_operations as git_branches
from git_branch_operations import ShipError
from github_contract_engine.github_api import run_gh_graphql, run_json_command

from . import (
    actions_availability,
    codex_review,
    ensure_pr,
    merge,
    readiness,
    sync,
    wait_pr_checks,
)
from .command import (
    CommandError,
    capture_failure_report,
    project_task_temp_root,
    release_write_context,
    remove_resolved_failures,
    report_phase,
    require_output,
    require_success,
    run_command,
)

FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _git(repo_root: pathlib.Path, *args: str) -> list[str]:
    return ["git", "-C", str(repo_root), *args]


def _require_api_data(result: Any, operation: str) -> Any:
    if not result.ok:
        detail = result.message or result.status or "unknown GitHub error"
        raise ShipError(f"{operation} failed: {detail}")
    return result.data


def _enforce_actions_availability(repository: str, commit: str) -> None:
    """Stop before remote mutation when GitHub confirms an Actions outage."""

    outage = actions_availability.confirmed_actions_outage()
    if outage is None:
        return
    raise wait_pr_checks.ShipBlocked(
        "GitHub Actions has a confirmed outage; shipping stopped.",
        {
            "phase": "gates",
            "remote_mutation": False,
            "blocker": {
                "kind": "external_service_outage",
                "service": "github_actions",
                "repository": repository,
                "head_oid": commit,
                "evidence": outage,
            },
        },
    )


def _fresh_remote_base_head(
    repo_root: pathlib.Path,
    remote_name: str,
    base_branch: str,
) -> str:
    """Fetch and return the exact remote base head used for containment."""

    require_success(
        _git(
            repo_root,
            "fetch",
            "--no-tags",
            remote_name,
            f"refs/heads/{base_branch}",
        ),
        cwd=repo_root,
    )
    lines = require_output(
        _git(repo_root, "rev-parse", "--verify", "FETCH_HEAD^{commit}"),
        cwd=repo_root,
    ).splitlines()
    if len(lines) != 1 or not FULL_SHA_RE.fullmatch(lines[0]):
        raise ShipError(
            f"Fresh remote branch {remote_name}/{base_branch} has an invalid head."
        )
    return lines[0]


def _resolve_commit(args: argparse.Namespace, repo_root: pathlib.Path) -> str:
    """Select the named branch tip, or the exact locally available requested commit."""
    if args.commit and not FULL_SHA_RE.fullmatch(args.commit.lower()):
        raise ShipError("--commit must be a full 40-character Git commit SHA.")
    ref = args.commit or f"refs/heads/{args.head_branch}"
    return require_output(_git(repo_root, "rev-parse", "--verify", f"{ref}^{{commit}}"), cwd=repo_root).strip()


def _pending_work_findings(
    repo_root: pathlib.Path,
    scope: dict[str, Any],
) -> list[dict[str, str]]:
    """Check only cleanup-selected branches in one normalized scope."""

    target_commit = str(scope["target_commit"])
    findings: list[dict[str, str]] = []
    for source in scope["sources"]:
        branch = str(source["branch"])
        source_state = str(source["state"])
        if source_state == "preserved":
            continue
        branch_ref = f"refs/heads/{branch}"
        exists = run_command(
            [
                "git",
                "-C",
                str(repo_root),
                "show-ref",
                "--verify",
                "--quiet",
                branch_ref,
            ],
            cwd=repo_root,
        )
        if exists.returncode == 1:
            # The record owner removes obsolete branch entries. Their absence
            # cannot make unrelated live branches unready or authorize cleanup.
            continue
        if exists.returncode:
            raise CommandError(
                f"Could not read pending-work branch {branch!r}.",
                completed=exists,
            )

        worktree = require_output(
            _git(
                repo_root,
                "for-each-ref",
                "--format=%(worktreepath)",
                branch_ref,
            ),
            cwd=repo_root,
        ).strip()
        if worktree:
            status = run_command(
                _git(pathlib.Path(worktree), "status", "--porcelain"),
                cwd=repo_root,
            )
            if status.returncode:
                findings.append(
                    {
                        "kind": "worktree_unavailable",
                        "subject": branch,
                        "detail": "registered worktree could not be inspected",
                    }
                )
            else:
                dirty_count = sum(
                    1 for line in status.stdout.splitlines() if line.strip()
                )
                if dirty_count:
                    findings.append(
                        {
                            "kind": "dirty_worktree",
                            "subject": branch,
                            "detail": f"{dirty_count} status entr"
                            + ("y" if dirty_count == 1 else "ies"),
                        }
                    )

        ancestor = run_command(
            _git(
                repo_root,
                "merge-base",
                "--is-ancestor",
                branch_ref,
                target_commit,
            ),
            cwd=repo_root,
        )
        if ancestor.returncode == 1:
            ahead = require_output(
                _git(
                    repo_root,
                    "rev-list",
                    "--count",
                    f"{target_commit}..{branch_ref}",
                ),
                cwd=repo_root,
            ).strip()
            findings.append(
                {
                    "kind": "unmerged_branch_commits",
                    "subject": branch,
                    "detail": f"{int(ahead)} commit"
                    + ("" if int(ahead) == 1 else "s")
                    + " not in target commit",
                }
            )
        elif ancestor.returncode:
            raise ShipError(
                f"Could not compare pending-work branch {branch!r}."
            )
    return findings


def _find_merged_pull_request(
    args: argparse.Namespace, repo_root: pathlib.Path, repository: str, commit: str,
) -> dict[str, Any] | None:
    """Find a merged PR by its original head or GitHub's resulting merge commit."""
    query = """
        query MergedPullRequestForCommit($owner: String!, $name: String!, $commit: GitObjectID!, $cursor: String) {
          repository(owner: $owner, name: $name) {
            object(oid: $commit) {
              ... on Commit {
                associatedPullRequests(first: 100, after: $cursor) {
                  nodes {
                    number url state headRefName headRefOid baseRefName
                    headRepository { nameWithOwner }
                    repository { nameWithOwner }
                    mergeCommit { oid }
                  }
                  pageInfo { hasNextPage endCursor }
                }
              }
            }
          }
        }
    """
    owner, name = repository.split("/")
    variables = {"owner": owner, "name": name, "commit": commit}
    expected_repository = repository.casefold()
    match = None
    cursor = None
    seen_cursors: set[str] = set()
    while True:
        response = _require_api_data(run_gh_graphql(
            query, {**variables, "cursor": cursor}, "merged pull request lookup", cwd=repo_root,
        ), "merged pull request lookup")
        try:
            connection = response["data"]["repository"]["object"]["associatedPullRequests"]
            nodes, page = connection["nodes"], connection["pageInfo"]
            has_next = page["hasNextPage"]
        except (KeyError, TypeError) as exc:
            raise ShipError(f"GitHub did not return the pull requests associated with {repository} commit {commit}.") from exc
        if not isinstance(nodes, list) or not isinstance(has_next, bool):
            raise ShipError("GitHub returned an incomplete page of associated pull requests.")
        for pr in nodes:
            if not isinstance(pr, dict):
                raise ShipError("GitHub returned an unreadable associated pull request.")
            if (pr["state"] != "MERGED" or pr["baseRefName"] != args.base_branch
                    or pr["headRefName"] != args.head_branch or pr["headRepository"] is None
                    or pr["headRepository"]["nameWithOwner"].casefold() != expected_repository
                    or pr["repository"]["nameWithOwner"].casefold() != expected_repository):
                continue
            merge_oid = (pr.get("mergeCommit") or {}).get("oid")
            if not isinstance(merge_oid, str) or not FULL_SHA_RE.fullmatch(merge_oid):
                raise ShipError(f"GitHub did not return the merge commit for {repository} PR #{pr['number']}.")
            if commit in (pr["headRefOid"], merge_oid):
                if match is not None and pr["number"] != match["number"]:
                    raise ShipError("Multiple merged pull requests match the selected branch and commit.")
                match = pr
        if not has_next:
            return match
        cursor = page.get("endCursor")
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            raise ShipError("GitHub did not return a new cursor for the next page of associated pull requests.")
        seen_cursors.add(cursor)


def _review_thread_ids(
    review_result: dict[str, Any], key: str
) -> list[str]:
    """Return compact exact IDs from a review-gate thread collection."""

    threads = review_result.get(key)
    if not isinstance(threads, list):
        return []
    return [
        thread_id
        for thread in threads
        if isinstance(thread, dict)
        and isinstance((thread_id := thread.get("id")), str)
        and thread_id
    ]


def _review_blocker(
    review_result: dict[str, Any],
    key: str,
    message: str,
    *,
    policy: str,
) -> wait_pr_checks.ShipBlocked:
    """Construct one reply-ready review-thread blocker."""

    raw_threads = review_result.get(key)
    threads = raw_threads if isinstance(raw_threads, list) else []
    compact = [
        {
            "thread_id": thread.get("thread_id") or thread.get("id"),
            "path": thread.get("path"),
            "line": thread.get("line"),
            "is_outdated": bool(thread.get("is_outdated")),
            "body": thread.get("body"),
            "top_comment_database_id": thread.get("top_comment_database_id"),
            "comment_url": thread.get("comment_url"),
        }
        for thread in threads
        if isinstance(thread, dict)
    ]
    return wait_pr_checks.ShipBlocked(
        message,
        {
            "phase": "gates",
            "blocker": {
                "kind": "review_threads",
                "policy": policy,
                "repository": review_result.get("repo"),
                "pr": review_result.get("pr"),
                "url": review_result.get("url"),
                "head_oid": review_result.get("head_oid"),
                "threads": compact,
            },
        },
    )


def _enforce_review_thread_gate(
    args: argparse.Namespace,
    review_result: dict[str, Any],
    commit: str,
    *,
    base_branch: object,
) -> tuple[int, int]:
    """Reject blocking review state at one exact head and return gate counts."""

    if review_result.get("head_oid") != commit:
        raise ShipError(
            f"Codex review head {review_result.get('head_oid')!r} does not "
            f"match shipped commit {commit!r}."
        )
    active_count = int(review_result.get("active_codex_thread_count") or 0)
    if active_count:
        thread_ids = _review_thread_ids(
            review_result, "active_codex_threads"
        )
        detail = f": {', '.join(thread_ids)}" if thread_ids else ""
        message = (
            f"Codex review gate found {active_count} active thread(s){detail}."
        )
        raise _review_blocker(
            review_result,
            "active_codex_threads",
            message,
            policy="codex",
        )
    unresolved_count = int(
        review_result.get("unresolved_review_thread_count") or 0
    )
    if unresolved_count:
        if not isinstance(base_branch, str) or not base_branch:
            raise ShipError(
                "PR readiness did not return a base branch for unresolved "
                "review-thread policy."
            )
        if readiness.review_thread_resolution_required(
            base_branch, args.repo_root
        ):
            thread_ids = _review_thread_ids(
                review_result, "unresolved_review_threads"
            )
            detail = f": {', '.join(thread_ids)}" if thread_ids else ""
            message = (
                "GitHub branch rules require resolution of "
                f"{unresolved_count} unresolved review thread(s){detail}."
            )
            raise _review_blocker(
                review_result,
                "unresolved_review_threads",
                message,
                policy="branch_rule",
            )
    return active_count, unresolved_count


def run_parallel_gates(
    args: argparse.Namespace,
    pr: str,
    repository: str,
    commit: str,
    *,
    ci_wait_seconds: int,
    review_wait_seconds: int,
) -> dict[str, Any]:
    """Wait on independent CI/readiness and Codex-review reads concurrently."""

    if ci_wait_seconds > 0 or review_wait_seconds > 0:
        preflight = codex_review.wait_for_codex_threads(
            pr,
            repository,
            wait_seconds=0,
            interval_seconds=args.interval_seconds,
            authors=codex_review.DEFAULT_CODEX_AUTHORS,
            cwd=args.repo_root,
        )
        _enforce_review_thread_gate(
            args,
            preflight,
            commit,
            base_branch=args.base_branch,
        )

    owner_root, action = getattr(args, "diagnostic_owner", None) or (args.repo_root, "ship")
    report_directory = getattr(args, "report_directory", None)
    ci_id, review_id = f"github_checks:{repository}:{pr}", f"github_review:{repository}:{pr}"
    ci_result = None
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
            ci_future = executor.submit(
                wait_pr_checks.wait_for_ci_gate,
                pr,
                args.repo_root,
                commit,
                repository=repository,
                wait_seconds=ci_wait_seconds,
                interval_seconds=args.interval_seconds,
            )
            review_future = executor.submit(
                codex_review.wait_for_codex_threads,
                pr,
                repository,
                wait_seconds=review_wait_seconds,
                interval_seconds=args.interval_seconds,
                authors=codex_review.DEFAULT_CODEX_AUTHORS,
                cwd=args.repo_root,
            )
            with capture_failure_report(
                report_directory, repo_root=owner_root, action=action, failure_id=ci_id,
            ):
                ci_result = ci_future.result()
            with capture_failure_report(
                report_directory, repo_root=owner_root, action=action, failure_id=review_id,
            ):
                review_result = review_future.result()
    finally:
        # The executor has joined both waits before report deletion. A successful
        # CI result can resolve its old failure even if review still needs work.
        if ci_result is not None:
            remove_resolved_failures(
                ci_result, report_directory=report_directory, repo_root=owner_root,
                action=action, resolved_failures=(ci_id,),
            )
    base_branch = ci_result.get("base")
    active_count, unresolved_count = _enforce_review_thread_gate(
        args,
        review_result,
        commit,
        base_branch=base_branch,
    )
    review_authorization_required = bool(
        ci_result.get("review_authorization_required")
    )
    remove_resolved_failures(
        review_result, report_directory=report_directory, repo_root=owner_root,
        action=action, resolved_failures=(review_id,),
    )
    return {
        "disposition": (
            "admin_authorized"
            if review_authorization_required
            else "passed"
        ),
        "authorization_required": False,
        "ci": ci_result,
        "codex": {
            "head_oid": review_result.get("head_oid"),
            "active_threads": active_count,
            "unresolved_threads": unresolved_count,
            **({"report_cleanup_error": review_result["report_cleanup_error"]}
               if "report_cleanup_error" in review_result else {}),
        },
    }


def _live_pr(
    repo_root: pathlib.Path, repository: str, pr: str
) -> dict[str, Any]:
    result = run_json_command(
        [
            "gh",
            "pr",
            "view",
            pr,
            "--repo",
            repository,
            "--json",
            "number,url,state,headRefOid,mergedAt,mergeCommit",
        ],
        "gh pr view",
        cwd=repo_root,
    )
    data = _require_api_data(result, "PR state read")
    if not isinstance(data, dict):
        raise ShipError("GitHub returned an invalid PR state.")
    return data


def restore_reusable_branch(
    repo_root: pathlib.Path,
    *,
    remote_name: str,
    branch: str,
    shipped_commit: str,
    synchronized_head: str,
    merged_pr_head: str | None = None,
) -> dict[str, Any]:
    """Align a reusable branch only from a known shipped state, using a Git lease."""

    local_head = require_output(
        _git(repo_root, "rev-parse", f"refs/heads/{branch}"), cwd=repo_root
    ).splitlines()[0]
    if local_head != synchronized_head:
        raise ShipError(
            f"Reusable local branch {branch!r} is not at synchronized main."
        )
    remote_head = git_branches.remote_branch_head(repo_root, remote_name, branch)
    if remote_head == synchronized_head:
        return {"branch": branch, "status": "already_aligned", "head": remote_head}
    if remote_head is None:
        require_success(
            _git(
                repo_root,
                "push",
                "-u",
                remote_name,
                f"{branch}:{branch}",
            ),
            cwd=repo_root,
        )
        return {"branch": branch, "status": "restored", "head": synchronized_head}
    if remote_head not in (shipped_commit, merged_pr_head):
        raise ShipError(
            f"Reusable remote branch {branch!r} moved to {remote_head!r}; "
            "refusing to overwrite it."
        )
    require_success(
        _git(
            repo_root,
            "push",
            f"--force-with-lease=refs/heads/{branch}:{remote_head}",
            remote_name,
            f"{branch}:{branch}",
        ),
        cwd=repo_root,
    )
    return {"branch": branch, "status": "aligned", "head": synchronized_head}


def _review_request_scope(
    request_path: pathlib.Path,
    repo_root: pathlib.Path,
    *,
    require_file: bool,
) -> tuple[pathlib.Path, pathlib.Path]:
    """Bind one review request to the repository's direct task-temp owner."""

    expanded = request_path.expanduser()
    if expanded.is_symlink() or expanded.parent.is_symlink():
        raise ShipError("Review replies request must be a regular task-temp file.")
    try:
        resolved = expanded.resolve(strict=require_file)
    except OSError as exc:
        raise ShipError(f"Review replies request is unavailable: {exc}") from exc
    canonical_path = project_task_temp_root(repo_root)
    if canonical_path.is_symlink():
        raise ShipError("Canonical review-request root must not be a link.")
    canonical_root = canonical_path.resolve()
    task_temp_root = resolved.parent
    if task_temp_root.parent != canonical_root:
        raise ShipError(
            "Review replies request must be directly under "
            "<repo-parent>/tmp/<repo-name>/<task>/."
        )
    if require_file and not resolved.is_file():
        raise ShipError("Review replies request must be a regular file.")
    return resolved, task_temp_root


def _consume_review_request(
    record: Mapping[str, Any],
    repo_root: pathlib.Path,
) -> str:
    """Remove one addressed request and only its empty direct task root."""

    path, task_temp_root = _review_request_scope(
        pathlib.Path(str(record["path"])),
        repo_root,
        require_file=False,
    )
    if path.exists():
        if path.is_symlink() or not path.is_file():
            raise ShipError("Addressed review replies request changed type.")
        if hashlib.sha256(path.read_bytes()).hexdigest() != record["sha256"]:
            raise ShipError("Addressed review replies request changed content.")
        path.unlink()
    if path.exists():
        raise ShipError("Review replies request cleanup did not remove the file.")
    if not task_temp_root.exists():
        return "removed"
    if task_temp_root.is_symlink() or not task_temp_root.is_dir():
        raise ShipError("Review replies task-temp root changed type.")
    try:
        task_temp_root.rmdir()
        return "removed"
    except OSError as exc:
        if any(task_temp_root.iterdir()):
            return "retained_nonempty"
        raise ShipError("Empty review replies task-temp root could not be removed.") from exc


def _address_review_replies(
    args: argparse.Namespace,
    *, repo_root: pathlib.Path, repository: str, pr: str, commit: str,
) -> dict[str, Any] | None:
    """Address the selected PR's replies and retire the request that was used."""
    supplied = getattr(args, "review_replies_request", None)
    if supplied is None:
        return None
    path, _ = _review_request_scope(pathlib.Path(supplied), repo_root, require_file=False)
    if not path.exists():
        # The previous attempt may have consumed this request before its local
        # sync finished. GitHub owns the threads and their current resolutions.
        discussion = codex_review.wait_for_codex_threads(
            pr, repository, wait_seconds=0, interval_seconds=args.interval_seconds,
            authors=codex_review.DEFAULT_CODEX_AUTHORS, cwd=repo_root,
        )
        if discussion.get("head_oid") != commit:
            raise ShipError("The pull request head changed before checking the missing replies request.")
        if discussion["active_codex_thread_count"] or discussion["unresolved_review_thread_count"]:
            raise ShipError(f"Review replies are still required for PR {pr}; the supplied request is missing: {path}")
        return None
    if not path.is_file():
        raise ShipError("Review replies request must be a regular file.")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    result = codex_review.address_request(path, cwd=repo_root, expected=(repository.casefold(), pr, commit))
    cleanup = _consume_review_request({"path": str(path), "sha256": digest}, repo_root)
    return {key: result[key] for key in ("status", "reply_count", "posted", "resolved", "already_addressed")} | {"cleanup": cleanup}


def ship(args: argparse.Namespace) -> dict[str, Any]:
    """Keep release ownership across the existing GitHub gates and local sync."""
    owner_root, action = getattr(args, "diagnostic_owner", None) or (args.repo_root, "ship")
    with release_write_context(
        args.repo_root, required=args.head_branch == "release/local",
        operation="Ship", wait_seconds=60,
        confirm_stopped=getattr(args, "confirm_previous_commands_stopped", False),
    ), capture_failure_report(
        getattr(args, "report_directory", None), repo_root=owner_root, action=action,
        failure_id="github_ship",
    ):
        report_phase("github_ship", enabled=getattr(args, "report_directory", None) is not None)
        completed_result = None
        publish = None
        try:
            repo_root = args.repo_root.expanduser().resolve(strict=True)
            if not repo_root.is_dir():
                raise ShipError(f"Repository root is not a directory: {repo_root}")
            args.repo_root = repo_root
            repository = wait_pr_checks.resolve_repository_name(repo_root, args.repo)
            commit = _resolve_commit(args, repo_root)
            base = _fresh_remote_base_head(repo_root, args.remote_name, args.base_branch)
            contained = git_branches._is_ancestor(repo_root, commit, base)
            changes: list[str] = []
            gate_disposition = None
            review_replies = None
            pr_number = url = merge_commit = None
            merged_pr_head = None
            if contained:
                merged = _find_merged_pull_request(args, repo_root, repository, commit)
                if (merged is None and getattr(args, "commit", None) and
                        commit != require_output(_git(repo_root, "rev-parse", f"refs/heads/{args.head_branch}"), cwd=repo_root).strip()):
                    raise ShipError("The selected commit is neither the release branch tip nor an exact merged pull request.")
                if merged is not None:
                    pr_number, url = merged["number"], merged["url"]
                    merge_commit = merged["mergeCommit"]["oid"]
                    merged_pr_head = merged["headRefOid"]
                if getattr(args, "review_replies_request", None) is not None:
                    if merged is None:
                        raise ShipError("No merged pull request matches the review replies.")
                    review_replies = _address_review_replies(
                        args, repo_root=repo_root, repository=repository, pr=str(pr_number),
                        commit=merged["headRefOid"],
                    )
            else:
                if (require_output(_git(repo_root, "branch", "--show-current"), cwd=repo_root).strip() != args.head_branch
                        or require_output(_git(repo_root, "rev-parse", "HEAD"), cwd=repo_root).strip() != commit):
                    raise ShipError("Publishing requires the selected branch checked out at its current tip.")
                _enforce_actions_availability(repository, commit)
                publish = argparse.Namespace(
                    repo_root=repo_root, repo=repository, head_branch=args.head_branch, base_branch=args.base_branch,
                    remote_name=args.remote_name, title=args.title, body=args.body,
                    accepted_commit=commit, prepared_remote_heads=getattr(args, "prepared_remote_heads", None),
                    require_base_in_source=getattr(args, "require_base_in_source", False),
                )
                published = ensure_pr.ensure_pr(publish)
                if published.get("status") == "release_preparation_required":
                    return published
                publish.publication_phase = "pr_ready"
                pr_number, url = published["pr"], published["url"]
                pr = str(pr_number)
                live = _live_pr(repo_root, repository, pr)
                if live.get("headRefOid") != commit:
                    if publish.prepared_remote_heads is not None:
                        return {"status": "release_preparation_required", "branch": args.head_branch,
                                "expected": commit, "observed": live.get("headRefOid"), "commit": commit}
                    raise ShipError("The pull request head changed before Ship ran its checks.")
                review_replies = _address_review_replies(
                    args, repo_root=repo_root, repository=repository, pr=pr, commit=commit,
                )
                if live.get("state") == "OPEN":
                    changes.append("pr_ready")
                    if review_replies:
                        changes.append("review_replies_addressed")
                    run_parallel_gates(args, pr, repository, commit, ci_wait_seconds=args.ci_wait_seconds,
                                       review_wait_seconds=args.review_wait_seconds)
                    # The two independent waits may finish at different times.
                    gates = run_parallel_gates(args, pr, repository, commit, ci_wait_seconds=0, review_wait_seconds=0)
                    gate_disposition = gates["disposition"]
                    if getattr(args, "require_base_in_source", False):
                        latest_base = _fresh_remote_base_head(repo_root, args.remote_name, args.base_branch)
                        if not git_branches._is_ancestor(repo_root, latest_base, commit):
                            return {"status": "release_preparation_required", "branch": args.base_branch,
                                    "observed": latest_base, "commit": commit}
                    outcome = merge.merge_verified_pr(argparse.Namespace(
                        pr=pr, repo_root=repo_root, repo=repository, merge_method=args.merge_method,
                        admin=True, auto=False, delete_branch=args.delete_branch, wait_seconds=0,
                        interval_seconds=args.interval_seconds,
                    ), expected_head=commit, readiness_summary=gates["ci"])
                    if outcome.get("status") != "merged":
                        raise ShipError("GitHub did not report the pull request as merged.")
                    merge_commit = outcome.get("merge_commit")
                    changes.extend(("gates_passed", "merged"))
                elif live.get("state") == "MERGED":
                    merge_commit = (live.get("mergeCommit") or {}).get("oid")
                else:
                    raise ShipError(f"Pull request {pr} is {live.get('state')!r}.")
            publish = None  # GitHub has merged; remaining failures belong to local synchronization.
            synchronized = sync.sync_main(argparse.Namespace(
                repo_root=repo_root, main_branch=args.base_branch, remote_name=args.remote_name,
                align_branch=[args.head_branch] if args.reusable_head else [],
            ))
            if args.reusable_head:
                restored = restore_reusable_branch(repo_root, remote_name=args.remote_name, branch=args.head_branch,
                    shipped_commit=commit, synchronized_head=synchronized["head"], merged_pr_head=merged_pr_head)
                if restored["status"] in {"restored", "aligned"}:
                    changes.append(f"reusable_branch_{restored['status']}")
            completed_result = {
                "status": "already_shipped" if contained else "shipped", "phase": "synchronized",
                "repository": repository, "commit": commit, "pr": pr_number, "url": url,
                "gate_disposition": gate_disposition or "already_merged", "authorization_required": False,
                "merge_commit": merge_commit, "synchronized_head": synchronized["head"],
                "review_replies": review_replies, "changes": [*changes, "synchronized"],
            }
            return completed_result
        except (CommandError, ShipError, ensure_pr.EnsurePrError, merge.WorkflowError):
            # A rejected lease or a changed PR while CI was running requires
            # preparation. Keep the original failure when its inputs still match.
            expected = getattr(publish, "prepared_remote_heads", None)
            phase = getattr(publish, "publication_phase", None)
            if expected is None or phase not in {"pushing", "pushed", "pr_ready"}:
                raise
            expected_tip = expected[args.head_branch] if phase == "pushing" else commit
            remote_head = git_branches.remote_branch_head(repo_root, args.remote_name, args.head_branch)
            if remote_head != expected_tip:
                return {"status": "release_preparation_required", "branch": args.head_branch,
                        "expected": expected_tip, "observed": remote_head, "commit": commit}
            latest_base = _fresh_remote_base_head(repo_root, args.remote_name, args.base_branch)
            if latest_base != expected[args.base_branch] and not git_branches._is_ancestor(repo_root, latest_base, commit):
                return {"status": "release_preparation_required", "branch": args.base_branch,
                        "observed": latest_base, "commit": commit}
            raise
        finally:
            if completed_result is not None and completed_result.get("status") in {"shipped", "already_shipped"}:
                remove_resolved_failures(
                    completed_result, report_directory=getattr(args, "report_directory", None),
                    repo_root=owner_root, action=action, resolved_failures=("github_ship",),
                )
