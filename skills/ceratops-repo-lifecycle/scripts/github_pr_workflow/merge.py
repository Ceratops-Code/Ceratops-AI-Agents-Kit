"""Orchestrate validated GitHub PR merge and live result verification."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
from typing import Any

from github_contract_engine.levels import ERROR, WARN, count_by_level

from . import codex_review, readiness
from .command import CommandError, require_output, require_success


class WorkflowError(RuntimeError):
    """Raised when a merge safety gate or live verification fails."""


def error_payload(exc: BaseException) -> dict[str, Any]:
    """Return the compact public error document for one workflow failure."""

    return {"status": "error", "message": str(exc)}


def _validate_readiness(
    pr: str,
    repo_root: pathlib.Path,
    *,
    allow_admin_review_bypass: bool,
    allow_pending_checks: bool = False,
) -> dict[str, object]:
    contract_path = readiness.default_contract_path().resolve()
    summary, findings = readiness.validate_readiness(
        pr,
        repo_root,
        contract_path,
        allow_admin_review_bypass=allow_admin_review_bypass,
    )
    counts = count_by_level(findings)
    pending_checks = [
        finding
        for finding in findings
        if finding.check == "pr.status_checks"
        and finding.level == WARN
        and isinstance(finding.actual, list)
        and bool(finding.actual)
    ]
    if counts.get(ERROR, 0) or (pending_checks and not allow_pending_checks):
        failures = [
            f"{finding.check}: {finding.message}"
            for finding in findings
            if finding.level == ERROR
        ]
        if pending_checks and not allow_pending_checks:
            failures.append("pr.status_checks: Status checks are still pending.")
        raise WorkflowError("PR readiness failed: " + "; ".join(failures[:8]))
    result = dict(summary)
    result["review_required"] = any(
        finding.check == "pr.review_decision"
        and finding.actual == "REVIEW_REQUIRED"
        for finding in findings
    )
    return result


def _merge_working_directory(repo: str | None, repo_root: pathlib.Path) -> pathlib.Path:
    codex_home = os.environ.get("CODEX_HOME")
    if repo and codex_home:
        candidate = pathlib.Path(codex_home).expanduser()
        if candidate.is_dir():
            return candidate.resolve()
    return repo_root


def _merge_exact_head(
    args: argparse.Namespace,
    *,
    expected_head: str,
    repo_root: pathlib.Path,
) -> dict[str, Any]:
    """Run the exact-head merge command and verify the live PR result."""

    gh_args = [
        "gh",
        "pr",
        "merge",
        args.pr,
        f"--{args.merge_method}",
        "--match-head-commit",
        expected_head,
    ]
    if args.admin:
        gh_args.append("--admin")
    if args.auto:
        gh_args.append("--auto")
    if args.delete_branch:
        gh_args.append("--delete-branch")
    if args.repo:
        gh_args.extend(["--repo", args.repo])
    working_directory = _merge_working_directory(args.repo, repo_root)
    require_success(gh_args, cwd=working_directory)

    view_args = [
        "gh",
        "pr",
        "view",
        args.pr,
        "--json",
        "number,url,state,headRefOid,mergedAt,mergeCommit",
    ]
    if args.repo:
        view_args.extend(["--repo", args.repo])
    pr_state = json.loads(require_output(view_args, cwd=working_directory))
    if pr_state.get("headRefOid") != expected_head:
        raise WorkflowError(
            f"PR head changed from expected commit {expected_head!r}."
        )
    if not args.auto and pr_state.get("state") != "MERGED":
        raise WorkflowError(
            f"PR merge was not verified; live state is {pr_state.get('state')}."
        )
    merge_commit = pr_state.get("mergeCommit")
    result = {
        "status": (
            "merged" if pr_state.get("state") == "MERGED" else "auto_merge_enabled"
        ),
        "pr": pr_state.get("number"),
        "url": pr_state.get("url"),
        "state": pr_state.get("state"),
        "head": pr_state.get("headRefOid"),
        "merged_at": pr_state.get("mergedAt"),
        "merge_commit": (
            merge_commit.get("oid") if isinstance(merge_commit, dict) else None
        ),
    }
    return result


def merge_verified_pr(
    args: argparse.Namespace,
    *,
    expected_head: str,
    readiness_summary: dict[str, object] | None = None,
) -> dict[str, Any]:
    """Merge one already-gated exact head and verify the live result."""

    repo_root = args.repo_root.expanduser().resolve(strict=True)
    if not repo_root.is_dir():
        raise WorkflowError(f"repository root is not a directory: {repo_root}")

    immediate_admin = bool(args.admin and not args.auto)
    if readiness_summary is None and immediate_admin:
        readiness_summary = _validate_readiness(
            args.pr,
            repo_root,
            allow_admin_review_bypass=True,
        )
    if readiness_summary is not None:
        if readiness_summary.get("head_oid") != expected_head:
            raise WorkflowError(
                f"PR head changed from expected commit {expected_head!r}."
            )
    return _merge_exact_head(
        args,
        expected_head=expected_head,
        repo_root=repo_root,
    )


def merge_pr(args: argparse.Namespace) -> dict[str, Any]:
    """Run readiness, review wait, merge mutation, and live verification."""

    repo_root = args.repo_root.expanduser().resolve(strict=True)
    if not repo_root.is_dir():
        raise WorkflowError(f"repository root is not a directory: {repo_root}")

    first_readiness = _validate_readiness(
        args.pr,
        repo_root,
        allow_admin_review_bypass=args.admin,
        allow_pending_checks=args.auto,
    )
    externally_expected_head = getattr(args, "expected_head", None)
    if (
        externally_expected_head is not None
        and first_readiness.get("head_oid") != externally_expected_head
    ):
        raise WorkflowError(
            "PR head changed from externally approved commit "
            f"{externally_expected_head!r}."
        )
    review = codex_review.wait_for_codex_threads(
        args.pr,
        args.repo,
        wait_seconds=args.wait_seconds,
        interval_seconds=args.interval_seconds,
        authors=codex_review.DEFAULT_CODEX_AUTHORS,
        cwd=repo_root,
    )
    if review.get("head_oid") != first_readiness.get("head_oid"):
        raise WorkflowError("PR head changed during the Codex review wait.")

    # The PR head and checks can change during the review wait.
    final_readiness = _validate_readiness(
        args.pr,
        repo_root,
        allow_admin_review_bypass=args.admin,
        allow_pending_checks=args.auto,
    )
    expected_head = final_readiness.get("head_oid")
    if not isinstance(expected_head, str) or not expected_head:
        raise WorkflowError("PR readiness did not return an exact head commit.")
    if (
        externally_expected_head is not None
        and expected_head != externally_expected_head
    ):
        raise WorkflowError(
            "PR head changed from externally approved commit "
            f"{externally_expected_head!r}."
        )
    if review.get("head_oid") != expected_head:
        raise WorkflowError("PR head changed after the Codex review gate.")
    active_count = int(review.get("active_codex_thread_count") or 0)
    if active_count:
        raise WorkflowError(
            f"Codex review gate found {active_count} active thread(s)."
        )
    unresolved_count = int(review.get("unresolved_review_thread_count") or 0)
    base_branch = final_readiness.get("base")
    if unresolved_count:
        if not isinstance(base_branch, str) or not base_branch:
            raise WorkflowError(
                "PR readiness did not return a base branch for conversation policy."
            )
        if readiness.review_thread_resolution_required(base_branch, repo_root):
            raise WorkflowError(
                "GitHub branch rules require resolution of "
                f"{unresolved_count} unresolved review thread(s)."
            )
    return merge_verified_pr(
        args,
        expected_head=expected_head,
        readiness_summary=final_readiness,
    )


def build_parser() -> argparse.ArgumentParser:
    """Create the merge command parser with the former helper's options."""

    parser = argparse.ArgumentParser(
        prog="python -m github_pr_workflow merge",
        description="Validate, merge, and live-verify one GitHub pull request."
    )
    parser.add_argument("--pr", required=True)
    parser.add_argument("--repo-root", type=pathlib.Path, default=pathlib.Path.cwd())
    parser.add_argument("--repo")
    parser.add_argument(
        "--expected-head",
        help="exact head already approved by an external preflight",
    )
    parser.add_argument(
        "--merge-method", choices=("merge", "squash", "rebase"), default="merge"
    )
    parser.add_argument(
        "--admin",
        action="store_true",
        help=(
            "Explicitly authorize immediate admin merge and the checkpointed "
            "enforce_admins bypass when REVIEW_REQUIRED is the sole blocker."
        ),
    )
    parser.add_argument("--auto", action="store_true")
    parser.add_argument("--delete-branch", action="store_true")
    parser.add_argument("--wait-seconds", type=int, default=260)
    parser.add_argument("--interval-seconds", type=int, default=10)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run merge orchestration and emit exactly one compact JSON result."""

    args = build_parser().parse_args(argv)
    try:
        print(json.dumps(merge_pr(args), separators=(",", ":"), ensure_ascii=True))
        return 0
    except (
        CommandError,
        WorkflowError,
        readiness.CommandError,
        codex_review.CommandError,
        OSError,
        ValueError,
        json.JSONDecodeError,
    ) as exc:
        print(
            json.dumps(
                error_payload(exc),
                separators=(",", ":"),
                ensure_ascii=True,
            ),
            file=sys.stderr,
        )
        return 1
