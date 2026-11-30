from __future__ import annotations

import argparse
import json
import pathlib
import runpy
import subprocess
import sys
from importlib import import_module
from typing import Any, Self
from unittest.mock import Mock

import pytest

from tests.repository_lifecycle.support import (
    PR_WORKFLOW_ENTRYPOINT,
    PR_WORKFLOW_SCRIPTS,
    load_pr_workflow_module,
    merge_args,
    merged_pr_state,
)
from tests.support.repositories import (
    run_git,
)


@pytest.mark.parametrize(
    ("check", "expected"),
    [
        ({"status": "IN_PROGRESS", "conclusion": "SUCCESS"}, "pending"),
        ({"status": "COMPLETED", "conclusion": "FAILURE"}, "failed"),
        ({"status": "COMPLETED", "conclusion": "SUCCESS"}, "passed"),
        ({"status": "COMPLETED", "conclusion": "NEUTRAL"}, "passed"),
        ({"status": "COMPLETED", "conclusion": "SKIPPED"}, "passed"),
        ({"status": "COMPLETED"}, "passed"),
        ({"state": "PENDING"}, "pending"),
        ({"state": "SUCCESS"}, "passed"),
        ({"state": "ERROR"}, "failed"),
        ({}, "pending"),
    ],
)
def test_dependency_check_projection_preserves_pending_and_failed_gates(
    monkeypatch: pytest.MonkeyPatch, check: dict[str, str], expected: str,
) -> None:
    evidence = load_pr_workflow_module(monkeypatch, "dependency_evidence")
    assert evidence.project_check(check)["classification"] == expected


@pytest.mark.parametrize("payload", [{"version": "2.0.1"}, [{"version": "2.0.1"}]])
def test_registry_object_fetch_keeps_existing_object_contract(
    monkeypatch: pytest.MonkeyPatch, payload: Any,
) -> None:
    evidence = load_pr_workflow_module(monkeypatch, "dependency_evidence")

    class Response:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(payload).encode("utf-8")

    monkeypatch.setattr(evidence.urllib.request, "urlopen", lambda *args, **kwargs: Response())
    for _ in range(2):
        if isinstance(payload, dict):
            assert evidence.fetch_url_json("https://registry.example/package") == payload
        else:
            with pytest.raises(evidence.WorkflowError, match="non-object JSON"):
                evidence.fetch_url_json("https://registry.example/package")


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ({"base_oid": "a" * 40, "behind_by": 0}, "current"),
        ({"base_oid": "a" * 40, "behind_by": 2}, "behind"),
        ({"base_oid": "b" * 40, "behind_by": 0}, "failed"),
        ({"base_oid": "a" * 40, "behind_by": True}, "failed"),
        ({"base_oid": "a" * 40, "behind_by": -1}, "failed"),
        ({}, "failed"),
        ([], "failed"),
        ("invalid JSON", "failed"),
        ("timeout", "failed"),
    ],
)
def test_dependency_branch_comparison_requires_exact_evidence(
    monkeypatch: pytest.MonkeyPatch, response: Any, expected: str,
) -> None:
    evidence = load_pr_workflow_module(monkeypatch, "dependency_evidence")
    calls = []

    def query(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((command, kwargs))
        if response == "timeout":
            raise subprocess.TimeoutExpired(command, 1)
        return subprocess.CompletedProcess(
            command, 0,
            response if isinstance(response, str) else json.dumps(response), "",
        )

    monkeypatch.setattr(evidence, "run_command", query)
    result = evidence.branch_freshness(
        "owner/repo", {"base_oid": "a" * 40, "head_oid": "c" * 40, "merge_state": "CLEAN"}
    )
    assert result["status"] == expected
    assert calls[0][0][2] == f"repos/owner/repo/compare/{'a' * 40}...{'c' * 40}"
    assert calls[0][1]["timeout"] == 30
    assert evidence.branch_freshness("owner/repo", {})["status"] == "failed"
    assert len(calls) == 1
    projected = evidence.project_pr({"baseRefOid": "a" * 40, "headRefOid": "c" * 40})
    assert projected["base_oid"] == "a" * 40


@pytest.mark.parametrize("ending", ["rebased", "timeout", "query_failure", "closed"])
def test_dependency_rebase_wait_batches_and_reuses_commit_comparisons(
    monkeypatch: pytest.MonkeyPatch, ending: str,
) -> None:
    queue = load_pr_workflow_module(monkeypatch, "dependency_queue")
    now = [0.0]
    probes, polls = [], []
    old = {
        "state": "OPEN", "author": "app/dependabot",
        "head_oid": "b" * 40, "base_oid": "a" * 40,
    }
    current = {**old, "head_oid": "c" * 40}
    human = {**old, "author": "human"}
    details = {("owner/repo", 1): old.copy(), ("owner/repo", 2): current, ("owner/repo", 3): human}

    def compare(repo: str, live: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        probes.append((repo, live["base_oid"], live["head_oid"]))
        return {
            "status": "behind" if live["head_oid"] == "b" * 40 else "current",
            "behind_by": 1 if live["head_oid"] == "b" * 40 else 0,
        }

    def refresh(requested: dict[str, set[int]], **kwargs: Any):
        polls.append(requested)
        assert requested == {"owner/repo": {1}}
        if ending == "query_failure":
            return {}, [{"repo": "owner/repo", "pr": 1, "check": "pr_query", "message": "denied"}]
        live = old.copy()
        if len(polls) == 2:
            if ending == "rebased":
                live.update(head_oid="d" * 40, base_oid="e" * 40)
            elif ending == "closed":
                live["state"] = "CLOSED"
        return {("owner/repo", 1): live}, []

    monkeypatch.setattr(queue.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(queue.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(queue, "branch_freshness", compare)
    monkeypatch.setattr(queue, "fetch_pr_batch", refresh)
    result, blockers = queue.wait_for_dependency_rebases(
        details, wait_seconds=30, interval_seconds=15
    )
    assert now[0] <= 30
    assert result[("owner/repo", 2)]["rebase_wait"]["status"] == "ready"
    assert "branch_freshness" not in result[("owner/repo", 3)]
    assert len(probes) == (3 if ending == "rebased" else 2)
    if ending == "rebased":
        assert result[("owner/repo", 1)]["head_oid"] == "d" * 40
        assert result[("owner/repo", 1)]["rebase_wait"]["status"] == "ready"
    elif ending == "timeout":
        assert result[("owner/repo", 1)]["rebase_wait"]["status"] == "timed_out"
    elif ending == "closed":
        assert result[("owner/repo", 1)]["state"] == "CLOSED"
    else:
        assert blockers[0]["message"] == "denied"
    assert bool(blockers) == (ending == "query_failure")


def test_dependency_rebase_wait_skips_sleep_for_current_or_failed_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = load_pr_workflow_module(monkeypatch, "dependency_queue")
    monkeypatch.setattr(queue.time, "sleep", lambda _: pytest.fail("unexpected sleep"))
    monkeypatch.setattr(queue, "fetch_pr_batch", lambda *_: pytest.fail("unexpected refresh"))
    for status in ("current", "failed"):
        monkeypatch.setattr(
            queue, "branch_freshness",
            lambda *_, status=status, **kwargs: {"status": status, "message": "comparison unavailable"},
        )
        _, blockers = queue.wait_for_dependency_rebases({
            ("owner/repo", 1): {"state": "OPEN", "author": "dependabot[bot]"},
        })
        assert bool(blockers) == (status == "failed")


@pytest.mark.parametrize("mode", ["timeout", "published", "release_blocked"])
def test_dependency_finalization_preserves_rebase_gate_and_release_failure(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    from tests.repository_lifecycle.test_dependency_finalization import (
        DependencyFinalizationTests,
    )

    load_pr_workflow_module(monkeypatch, "dependency_finalization")
    fixture = DependencyFinalizationTests()
    payload, publications = fixture.finalize_case(
        [("owner/repo", 1)],
        rebase_timeout=mode == "timeout",
        publication_failure="owner/repo" if mode == "release_blocked" else None,
    )
    if mode == "timeout":
        assert not publications
        assert payload["blockers"][0]["check"] == "dependabot_rebase"
    else:
        assert publications == [("owner/repo", [1])]
        assert payload["release_batches"][0]["status"] == (
            "blocked" if mode == "release_blocked" else "published"
        )
    assert payload["outcome"]["blocked"] == (mode != "published")

@pytest.mark.parametrize(
    "mode", ["clean", "residual", "dirty", "changed_head", "other_scope", "interrupted", "unmerged"]
)
def test_dependency_selected_cleanup_reuses_manager_and_preserves_unapproved_work(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    finalization = load_pr_workflow_module(monkeypatch, "dependency_finalization")
    repo = tmp_path / "Repository"
    repo.mkdir()
    for arguments in (
        ("init", "-b", "main"),
        ("config", "user.email", "test@example.invalid"),
        ("config", "user.name", "Test Agent"),
    ):
        assert run_git(repo, *arguments).returncode == 0
    (repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    (repo / "file.txt").write_text("base\n", encoding="utf-8")
    assert run_git(repo, "add", ".").returncode == 0
    assert run_git(repo, "commit", "-m", "base").returncode == 0
    worktree = tmp_path / "worktrees" / repo.name / "selected"
    assert run_git(repo, "worktree", "add", "-b", "selected", str(worktree)).returncode == 0
    (worktree / "file.txt").write_text("change\n", encoding="utf-8")
    assert run_git(worktree, "commit", "-am", "change").returncode == 0
    head = run_git(worktree, "rev-parse", "HEAD").stdout.strip()
    assert finalization.selected_worktree_cleanup({"path": str(worktree)}, head, "main") == (None, None)
    assert finalization.selected_worktree_cleanup(
        {"explicit": True, "path": str(repo)}, head, "main"
    ) == (None, None)
    plan, error = finalization.selected_worktree_cleanup(
        {"explicit": True, "path": str(worktree)}, head, "main"
    )
    assert error is None and plan is not None
    if mode != "unmerged":
        assert run_git(repo, "merge", "--ff-only", "selected").returncode == 0
    target = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    assert run_git(repo, "update-ref", "refs/remotes/origin/main", target).returncode == 0

    manager = runpy.run_path(str(PR_WORKFLOW_SCRIPTS / "manage-pending-work.py"))
    monkeypatch.setattr(finalization.runpy, "run_path", lambda _: manager)
    scope = manager["_scope_path"](repo, "main")
    original_scope = None
    if mode == "other_scope":
        assert run_git(repo, "branch", "unrelated").returncode == 0
        assert manager["record_scope"](
            repo, target_branch="main", target_commit=target, source_branches=["unrelated"]
        )["status"] == "ready"
        original_scope = scope.read_bytes()
    if mode in {"dirty", "changed_head"}:
        (worktree / "file.txt").write_text("later work\n", encoding="utf-8")
        if mode == "changed_head":
            assert run_git(worktree, "commit", "-am", "later work").returncode == 0
    if mode in {"residual", "interrupted"}:
        namespace = manager["_remove_selected_worktree"].__globals__
        original_run = namespace["run_command"]

        def leave_residue(command: list[str], **kwargs: Any):
            completed = original_run(command, **kwargs)
            if command[-3:] == ["worktree", "remove", str(worktree.resolve())]:
                assert completed.returncode == 0
                folder = worktree / "node_modules" / "leftover"
                folder.mkdir(parents=True)
                (folder / "index.js").write_text("generated", encoding="utf-8")
            return completed

        monkeypatch.setitem(namespace, "run_command", leave_residue)
        if mode == "interrupted":
            def interrupt(*_: Any):
                raise manager["PendingWorkError"]("simulated cleanup interruption")
            monkeypatch.setitem(namespace, "_finish_recorded_residual_cleanup", interrupt)

    result, error = finalization.finalize_worktree_cleanup(plan)
    if mode in {"clean", "residual"}:
        assert error is None, result
        assert result["status"] == "cleaned"
        assert not worktree.exists()
        assert run_git(repo, "show-ref", "--verify", "--quiet", "refs/heads/selected").returncode == 1
        assert not scope.exists()
    else:
        assert error and result["status"] == "blocked"
        assert worktree.exists()
        assert run_git(repo, "show-ref", "--verify", "--quiet", "refs/heads/selected").returncode == 0
        if mode == "other_scope":
            assert scope.read_bytes() == original_scope
        if mode == "interrupted":
            assert scope.exists()
            assert result["record"]["pending_work_scope"] == str(scope)


@pytest.mark.parametrize("initial", [True, False])
@pytest.mark.parametrize("merge_fails", [False, True])
def test_admin_merge_requests_exact_head_without_changing_protection(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    initial: bool,
    merge_fails: bool,
) -> None:
    merge = load_pr_workflow_module(monkeypatch, "merge")
    head = "a" * 40
    calls = []
    def require_success(argv, *, cwd):
        calls.append(argv)
        if merge_fails:
            raise merge.CommandError("merge failed")
    monkeypatch.setattr(merge, "require_success", require_success)
    monkeypatch.setattr(merge, "require_output", lambda argv, **kwargs: merged_pr_state(head) if argv[:3] == ["gh", "pr", "view"] else pytest.fail(str(argv)))
    args = merge_args(tmp_path, admin=True)
    summary = {"base": "main", "head_oid": head, "review_required": initial}
    if merge_fails:
        with pytest.raises(merge.CommandError, match="merge failed"):
            merge.merge_verified_pr(args, expected_head=head, readiness_summary=summary)
    else:
        assert merge.merge_verified_pr(args, expected_head=head, readiness_summary=summary)["status"] == "merged"
    assert len(calls) == 1 and calls[0][:3] == ["gh", "pr", "merge"]
    assert calls[0][calls[0].index("--match-head-commit") + 1] == head and "--admin" in calls[0]


@pytest.mark.parametrize(
    ("admin", "auto", "review_required"),
    [(False, False, False), (True, True, True)],
)
def test_non_admin_and_auto_merge_never_toggle_protection(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    admin: bool,
    auto: bool,
    review_required: bool,
) -> None:
    merge = load_pr_workflow_module(monkeypatch, "merge")
    repo = tmp_path / "repo"
    repo.mkdir()
    head = "a" * 40
    commands: list[tuple[str, ...]] = []

    def require_success(command: list[str], *, cwd: pathlib.Path) -> None:
        commands.append(tuple(command))

    def require_output(command: list[str], *, cwd: pathlib.Path) -> str:
        commands.append(tuple(command))
        return merged_pr_state(head)

    monkeypatch.setattr(merge, "require_success", require_success)
    monkeypatch.setattr(merge, "require_output", require_output)
    merge.merge_verified_pr(
        merge_args(repo, admin=admin, auto=auto),
        expected_head=head,
        readiness_summary={
            "base": "main",
            "head_oid": head,
            "review_required": review_required,
        },
    )

    assert not any(command[:2] == ("gh", "api") for command in commands)
    assert [command[:3] for command in commands] == [
        ("gh", "pr", "merge"),
        ("gh", "pr", "view"),
    ]


def test_admin_bypass_accepts_only_review_required_readiness(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    merge = load_pr_workflow_module(monkeypatch, "merge")
    readiness = load_pr_workflow_module(monkeypatch, "readiness")
    head = "a" * 40
    summary = {"base": "main", "head_oid": head}
    review = readiness.Finding(
        "WARN",
        "pr.review_decision",
        "Required review.",
        actual="REVIEW_REQUIRED",
    )
    pending = readiness.Finding(
        "WARN",
        "pr.status_checks",
        "Pending checks.",
        actual=["CI"],
    )
    requested = readiness.Finding(
        "ERROR",
        "pr.review_decision",
        "Changes requested.",
        actual="CHANGES_REQUESTED",
    )

    monkeypatch.setattr(
        merge.readiness,
        "validate_readiness",
        lambda *args, **kwargs: (summary, [review]),
    )
    accepted = merge._validate_readiness(
        "24", tmp_path, allow_admin_review_bypass=True
    )
    assert accepted["review_required"] is True

    for blocker in (pending, requested):
        monkeypatch.setattr(
            merge.readiness,
            "validate_readiness",
            lambda *args, blocker=blocker, **kwargs: (
                summary,
                [review, blocker],
            ),
        )
        with pytest.raises(merge.WorkflowError, match="PR readiness failed"):
            merge._validate_readiness(
                "24", tmp_path, allow_admin_review_bypass=True
            )

    queries: list[str] = []

    def branch_rules(
        query: str,
        variables: dict[str, Any],
        cwd: pathlib.Path,
    ) -> dict[str, Any]:
        queries.append(query)
        assert variables["qualifiedName"] == "refs/heads/main"
        assert cwd == tmp_path
        return {
            "data": {
                "repository": {
                    "ref": {
                        "name": "main",
                        "branchProtectionRule": {
                            "requiresApprovingReviews": False,
                            "requiredApprovingReviewCount": 0,
                            "requiresConversationResolution": False,
                            "requiresStatusChecks": True,
                            "requiredStatusChecks": [{"context": "classic-ci"}],
                        },
                        "rules": {
                            "nodes": [
                                {
                                    "type": "REQUIRED_STATUS_CHECKS",
                                    "parameters": {
                                        "__typename": (
                                            "RequiredStatusChecksParameters"
                                        ),
                                        "requiredStatusChecks": [
                                            {"context": "ruleset-ci"}
                                        ],
                                    },
                                }
                            ],
                            "pageInfo": {
                                "hasNextPage": False,
                                "endCursor": None,
                            },
                        },
                    }
                }
            }
        }

    monkeypatch.setattr(readiness, "current_repository", lambda cwd: ("acme", "repo"))
    monkeypatch.setattr(readiness, "gh_graphql", branch_rules)
    policy = readiness.branch_rule_policy("main", tmp_path)
    assert policy == {
        "required_approving_review_count": 0,
        "required_review_thread_resolution": False,
        "required_status_checks": ["classic-ci", "ruleset-ci"],
    }
    assert "RequiredStatusChecksParameters" in queries[0]
    assert "requiredStatusChecks" in queries[0]

    pr_data = {
        "number": 24,
        "url": "https://example.invalid/pull/24",
        "state": "OPEN",
        "isDraft": False,
        "mergeable": "MERGEABLE",
        "reviewDecision": "APPROVED",
        "statusCheckRollup": [],
        "headRefName": "release/local",
        "headRefOid": head,
        "baseRefName": "main",
        "autoMergeRequest": None,
    }
    monkeypatch.setattr(readiness, "gh_pr_view", lambda *args: pr_data)
    monkeypatch.setattr(readiness, "branch_rule_policy", lambda *args: policy)
    _, findings = readiness.pr_readiness("24", tmp_path)
    status_finding = next(
        finding for finding in findings if finding.check == "pr.status_checks"
    )
    assert status_finding.message == readiness.REQUIRED_STATUS_CHECKS_MISSING_MESSAGE
    assert status_finding.actual == ["classic-ci", "ruleset-ci"]

    pr_data["statusCheckRollup"] = [
        {
            "name": "classic-ci",
            "status": "COMPLETED",
            "conclusion": "SUCCESS",
        }
    ]
    _, findings = readiness.pr_readiness("24", tmp_path)
    status_finding = next(
        finding for finding in findings if finding.check == "pr.status_checks"
    )
    assert status_finding.message == readiness.REQUIRED_STATUS_CHECKS_MISSING_MESSAGE
    assert status_finding.actual == ["ruleset-ci"]

    no_ci_policy = {**policy, "required_status_checks": []}
    pr_data["statusCheckRollup"] = []
    monkeypatch.setattr(
        readiness,
        "branch_rule_policy",
        lambda *args: no_ci_policy,
    )
    _, findings = readiness.pr_readiness("24", tmp_path)
    status_finding = next(
        finding for finding in findings if finding.check == "pr.status_checks"
    )
    assert status_finding.message == readiness.NO_STATUS_CHECKS_MESSAGE
    assert status_finding.actual is None

    findings = []
    readiness.status_rollup_findings(
        {
            "statusCheckRollup": [
                {"name": "future-ci", "status": "FUTURE_STATE"}
            ]
        },
        findings,
    )
    assert findings[0].message == readiness.UNKNOWN_STATUS_CHECK_MESSAGE
    assert findings[0].actual == {
        "index": 0,
        "name": "future-ci",
        "conclusion": None,
        "status": "FUTURE_STATE",
        "state": None,
    }


def test_merge_pr_runs_all_gates_before_shared_merge(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    merge = load_pr_workflow_module(monkeypatch, "merge")
    repo = tmp_path / "repo"
    repo.mkdir()
    head = "a" * 40
    events: list[str] = []


    def validate(*args: Any, **kwargs: Any) -> dict[str, object]:
        events.append("readiness")
        return {
            "base": "main",
            "head_oid": head,
            "review_required": True,
        }

    monkeypatch.setattr(merge, "_validate_readiness", validate)
    def codex_gate(*args: Any, **kwargs: Any) -> dict[str, object]:
        events.append("codex")
        return {
            "head_oid": head,
            "active_codex_thread_count": 0,
            "unresolved_review_thread_count": 0,
        }

    monkeypatch.setattr(
        merge.codex_review,
        "wait_for_codex_threads",
        codex_gate,
    )

    def delegated(*args: Any, **kwargs: Any) -> dict[str, Any]:
        events.append("merge")
        assert kwargs["readiness_summary"]["review_required"] is True
        return {"status": "merged"}

    monkeypatch.setattr(merge, "merge_verified_pr", delegated)
    result = merge.merge_pr(
        argparse.Namespace(
            **vars(merge_args(repo, admin=True)),
            expected_head=head,
            wait_seconds=0,
            interval_seconds=0,
        )
    )

    assert result["status"] == "merged"
    assert events == ["readiness", "codex", "readiness", "merge"]


def test_unresolved_required_conversation_blocks_before_shared_merge(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    merge = load_pr_workflow_module(monkeypatch, "merge")
    repo = tmp_path / "repo"
    repo.mkdir()
    head = "a" * 40
    monkeypatch.setattr(
        merge,
        "_validate_readiness",
        lambda *args, **kwargs: {
            "base": "main",
            "head_oid": head,
            "review_required": True,
        },
    )
    monkeypatch.setattr(
        merge.codex_review,
        "wait_for_codex_threads",
        lambda *args, **kwargs: {
            "head_oid": head,
            "active_codex_thread_count": 0,
            "unresolved_review_thread_count": 1,
        },
    )
    monkeypatch.setattr(
        merge.readiness,
        "review_thread_resolution_required",
        lambda *args: True,
    )
    monkeypatch.setattr(
        merge,
        "merge_verified_pr",
        lambda *args, **kwargs: pytest.fail("merge must remain gated"),
    )

    with pytest.raises(merge.WorkflowError, match="require resolution"):
        merge.merge_pr(
            argparse.Namespace(
                **vars(merge_args(repo, admin=True)),
                expected_head=head,
                wait_seconds=0,
                interval_seconds=0,
            )
        )


def test_merge_cli_returns_github_error(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    merge = load_pr_workflow_module(monkeypatch, "merge")
    failure = merge.WorkflowError("GitHub rejected the exact-head merge")

    def fail(args: argparse.Namespace) -> dict[str, Any]:
        raise failure

    monkeypatch.setattr(merge, "merge_pr", fail)
    assert merge.main(["--pr", "24"]) == 1
    output = capsys.readouterr().err.strip()
    assert json.loads(output)["status"] == "error"
    assert '": "' not in output
    assert '", "' not in output

    direct = subprocess.run(
        [sys.executable, str(PR_WORKFLOW_ENTRYPOINT), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert direct.returncode == 0, direct.stderr
    assert "GitHub PR workflows" in direct.stdout

    module = subprocess.run(
        [sys.executable, "-m", "github_pr_workflow", "--help"],
        cwd=PR_WORKFLOW_SCRIPTS,
        capture_output=True,
        text=True,
        check=False,
    )
    assert module.returncode == 0, module.stderr
    assert "GitHub PR workflows" in module.stdout


@pytest.fixture
def dependency_automation(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    queue = load_pr_workflow_module(monkeypatch, "dependency_queue")
    cli = load_pr_workflow_module(monkeypatch, "cli")
    root = tmp_path / "automation"
    root.mkdir()
    (root / "github-repository-scopes.json").write_text(json.dumps({"default_owner": "scope-owner"}))
    record = {"generated_at": queue.utc_now(), "outcome": {"blocked": True}, "summary": {"open_alerts": 3}}
    def report(phase: str) -> dict[str, Any]:
        return {**record, "schema": f"ceratops-repo-lifecycle/dependency-{phase}.v1"}
    def call(phase: str, *options: str) -> int:
        return cli.main([f"dependency-{phase}", "--automation-dir", str(root), *options])
    return queue, root, report, call


@pytest.mark.parametrize("phase", ["review", "finalize", "selected"])
@pytest.mark.parametrize("custom", [False, True])
def test_dependency_automation_public_entrypoint_keeps_scope_options_and_reports(dependency_automation: Any, monkeypatch: pytest.MonkeyPatch, phase: str, custom: bool) -> None:
    queue, root, report, call = dependency_automation
    if phase == "selected":
        common = load_pr_workflow_module(monkeypatch, "dependency_common")
        evidence = load_pr_workflow_module(monkeypatch, "dependency_evidence")
        finalizer = load_pr_workflow_module(monkeypatch, "dependency_finalization")
        repo = "RomanOstr/Android-Automations"
        targets = [(repo, 60), ("scope-owner/other", 61)] if custom else [(repo, 60)]
        urls = [f"https://github.com/{name}/pull/{n}" for name, n in targets]
        url44 = f"https://github.com/{repo}/pull/44"
        snap_path = root / "dependabot-repository-queue-snapshot.json"
        review_path = root / "dependabot-repository-review.json"
        full_snapshot = {"summary": {"org": "scope-owner"}, "outcome": {"blocked": False, "queue_present": True},
            "repositories": [{"full_name": name, "default_branch": "main"}
                             for name in (repo, "scope-owner/other", "scope-owner/unrelated")],
            "open_dependabot_prs": [{"repo": repo, "number": 44, "title": "Upgrade Python"},
                                    {"repo": repo, "number": 60, "title": "Update Gradle"}],
            "open_dependabot_alerts": [
                {"repo": repo, "number": 7, "package": "demo", "ecosystem": "npm", "manifest_path": "package.json"},
                {"repo": repo, "number": 8, "package": "vite", "ecosystem": "npm", "manifest_path": "package-lock.json",
                 "patched_versions": "8.4.0"},
                {"repo": repo, "number": 9, "package": "vite", "ecosystem": "npm", "manifest_path": "other/package.json"}],
            "queue": [{"repo": repo, "open_dependabot_prs": [44, 60], "open_alerts": [7, 8, 9]}]}
        snap_path.write_text(json.dumps(full_snapshot))
        adapter = Mock(return_value=subprocess.CompletedProcess([], 0, "OK", ""))
        monkeypatch.setattr(common, "run_command", adapter)
        issues = [{"number": n, "state": "open", "pull_request": {}, "title": "Bump demo from 1.0 to 1.1",
                   "user": {"login": "dependabot[bot]" if n == 60 else "renovate[bot]"}} for _, n in targets]
        lookup = Mock(side_effect=[Mock(ok=True, data=item) for item in issues])
        monkeypatch.setattr(common, "run_gh_api", lookup)
        checkout = root / "selected-repository"
        checkout.mkdir()
        assert run_git(checkout, "init", "-b", "release/local").returncode == 0
        assert run_git(checkout, "config", "user.name", "Test").returncode == 0
        assert run_git(checkout, "config", "user.email", "review@example.invalid").returncode == 0
        tips = []
        for version in ("8.3.8", "8.4.0"):
            (checkout / "package.json").write_text(json.dumps({"devDependencies": {"vite": "^" + version}}))
            (checkout / "package-lock.json").write_text(json.dumps({"packages": {"node_modules/vite": {"version": version}}}))
            assert run_git(checkout, "add", ".").returncode == 0
            assert run_git(checkout, "commit", "-m", "Package change").returncode == 0
            tips.append(run_git(checkout, "rev-parse", "HEAD").stdout.strip())
        base_commit, head = tips
        detailed = Mock(side_effect=[subprocess.CompletedProcess([], 0, json.dumps({
            "number": item["number"], "state": "OPEN", "author": item["user"], "title": "" if custom else "Update unrelated demo",
            "url": url, "baseRefName": base, "headRefOid": head, "baseRefOid": base_commit,
            "headRefName": "update/demo", "files": [{"path": "package.json"}], "isCrossRepository": False,
        }), "") for base in ("main", "release/local") for item, url in zip(issues, urls, strict=True)])
        monkeypatch.setattr(evidence, "_pr_query", detailed)
        monkeypatch.setattr(evidence, "run_command", Mock(side_effect=AssertionError("unexpected GitHub read")))
        responses = []
        for (name, _), item in zip(targets, issues, strict=True):
            responses.extend([Mock(ok=True, data={"ref": "refs/heads/release/local"}),
                              Mock(ok=True, data={"state": "open", "user": item["user"],
                                   "head": {"repo": {"full_name": name}, "sha": head},
                                   "base": {"repo": {"full_name": name}, "ref": "main"}}),
                              Mock(ok=True)])
        api = Mock(side_effect=responses)
        monkeypatch.setattr(queue, "run_gh_api", api)
        monkeypatch.setattr(queue, "read_renovate_configuration", Mock(return_value={"status": "ok"}))
        monkeypatch.setattr(queue, "branch_freshness", Mock(return_value={"status": "current"}))
        monkeypatch.setattr(queue, "resolve_checkout", Mock(return_value={"status": "found", "path": str(checkout)}))
        monkeypatch.setattr(queue, "fetch_default_branch_head", Mock(return_value={"status": "ok", "commit": base_commit}))
        monkeypatch.setattr(queue, "exact_ci_evidence", Mock(return_value={"status": "ok"}))
        monkeypatch.setattr(queue, "alert_registry_evidence", Mock(side_effect=AssertionError("Security PR lookup")))
        monkeypatch.setattr(queue, "fetch_ci_annotations", Mock(return_value={"status": "ok",
                            "counts": {"warning": 0, "failure": 0}}))
        opts = [arg for url in urls + [urls[0].lower() + "/"] for arg in ("--pr", url)]
        assert call("review", "--retarget-dependency-prs", *opts) == 0
        reviewed = json.loads(review_path.read_text())
        assert reviewed["selected_prs"] == urls and not reviewed["outcome"]["blocked"], reviewed["blockers"]
        assert [(row["repo"], pr["number"]) for row in reviewed["repositories"] for pr in row["pull_requests"]] == targets
        for record in reviewed["repositories"]:
            pull = record["pull_requests"][0]
            assert (pull["update"]["package"], pull["update"]["update_type"]) == ("vite", "minor")
            assert {item["file"] for item in pull["update"]["sources"]} == {"package.json", "package-lock.json"}
        assert [(entry.args[0][1:4], entry.args[0][5].lower()) for entry in detailed.call_args_list] == [
            (["pr", "view", str(n)], name.lower()) for name, n in targets] * 2
        assert [entry.args for entry in lookup.call_args_list] == [("GET", f"repos/{name.lower()}/issues/{n}") for name, n in targets]
        assert [entry.args for entry in api.call_args_list if entry.args[0] == "PATCH"] == [
            ("PATCH", f"repos/{name.lower()}/pulls/{n}", {"base": "release/local"}) for name, n in targets]
        scoped = json.loads(snap_path.read_text())
        assert [alert["number"] for alert in scoped["open_dependabot_alerts"]] == [8]
        assert scoped["summary"]["open_dependabot_alerts"] == 1
        assert next(row for row in scoped["queue"] if row["repo"] == repo)["open_alerts"] == [8]
        owner = next(row for row in reviewed["repositories"] if row["repo"] == repo)
        assert [(alert["number"], alert["review"]["candidate_pull_requests"]) for alert in owner["alerts"]] == [(8, [60])]

        sync = Mock(return_value=({"summary": {}, "repositories": []}, None))
        monkeypatch.setattr(finalizer, "run_sync", sync)
        assert call("finalize", "--pr", url44) == 1
        assert call("finalize", "--approved-pr", urls[0], "--approved-pr", url44) == 1
        assert url44 in json.loads((root / "dependabot-repository-finalize.json").read_text())["failure"]["message"]
        sync.assert_not_called()
        assert adapter.call_count == 1
        snap_path.write_text(json.dumps(full_snapshot))
        lookup.side_effect = [Mock(ok=True, data=item) for item in issues]
        assert call("finalize") == 0
        assert [alert["number"] for alert in json.loads(snap_path.read_text())["open_dependabot_alerts"]] == [8]
        sync.assert_called_once()
        sync.reset_mock()
        # GitHub has closed the selected PRs. The checkout adapter sees only their repo,
        # even though the repository still has open alerts and a different open PR.
        snap_path.write_text(json.dumps(full_snapshot))
        lookup.side_effect = [Mock(ok=True, data={**item, "state": "closed"}) for item in issues]
        assert call("finalize") == 0
        sync.assert_called_once()
        final_snapshot = json.loads(sync.call_args.args[1].read_text())
        assert final_snapshot["selected_prs"] == urls and not final_snapshot["outcome"]["queue_present"]
        assert final_snapshot["open_dependabot_alerts"] == []
        assert [row["full_name"] for row in final_snapshot["repositories"]] == [name for name, _ in targets]

        snap_path.write_text(json.dumps(full_snapshot))
        lookup.side_effect = [Mock(ok=True, data=issues[0]), Mock(ok=False, data=None, message="HTTP 404")]
        missing = f"https://github.com/{repo}/pull/999"
        assert call("review", "--pr", urls[0], "--pr", missing) == 1
        assert missing in json.loads(review_path.read_text())["failure"]["message"]
        assert api.call_count == len(responses) and detailed.call_count == 2 * len(targets)
        assert json.loads(snap_path.read_text())["queue"] == []
        assert call("finalize", "--approved-pr", url44) == 1
        assert sync.call_count == 1
        return
    selected = root / ("chosen.json" if custom else f"dependabot-repository-{phase}.json")
    final = root / "dependabot-repository-finalize.json"
    options = ["--output", str(selected)] if custom else []
    if phase == "finalize":
        options += ["--approved-pr", "https://github.com/scope-owner/repo/pull/1", "--admin", "--wait-seconds", "7"]
    elif custom:
        options.append("--retarget-dependency-prs")
    def handler(args: argparse.Namespace) -> int:
        assert args.org == "scope-owner" and args.output == selected
        assert args.snapshot_helper == root / "dependabot-repository-queue-snapshot.py"
        assert args.snapshot == root / "dependabot-repository-queue-snapshot.json"
        assert not selected.exists() and not queue.failure_partial_path(selected).exists()
        if phase == "finalize":
            assert args.admin and args.wait_seconds == 7 and len(args.approved_pr) == 1
            assert args.sync_helper == root / "sync-local-repo-checkouts.py"
        else:
            assert not final.exists()
            assert args.retarget_dependency_prs is custom
        selected.write_text(json.dumps(report(phase)))
        return 0
    monkeypatch.setattr(queue, "prepare_dependency_review" if phase == "review" else phase, handler)
    for _ in range(2):
        selected.write_text("stale selected result")
        queue.failure_partial_path(selected).write_text("stale partial")
        if phase == "review":
            final.write_text("stale final result")
        assert call(phase, *options) == 0
        assert json.loads(selected.read_text()) == report(phase)


@pytest.mark.parametrize("phase", ["review", "finalize"])
@pytest.mark.parametrize("failure", ["absent", "malformed", "error", "blocked", "before", "after", "scope", "arguments", "unwritable"])
def test_dependency_automation_failure_boundaries_preserve_current_results(dependency_automation: Any, monkeypatch: pytest.MonkeyPatch, phase: str, failure: str, capsys: pytest.CaptureFixture[str]) -> None:
    queue, root, report, call = dependency_automation
    output = root / f"dependabot-repository-{phase}.json"
    def handler(args: argparse.Namespace) -> int:
        if failure == "before":
            raise KeyboardInterrupt
        if failure in {"blocked", "after"}:
            output.write_text(json.dumps(report(phase)))
        if failure == "after":
            raise KeyboardInterrupt
        if failure == "malformed":
            output.write_text("{")
        if failure == "error":
            raise OSError("specific failure evidence")
        return 1 if failure == "blocked" else 0
    monkeypatch.setattr(queue, "prepare_dependency_review" if phase == "review" else phase, handler)
    if failure == "scope":
        (root / "github-repository-scopes.json").write_text("{}")
    if failure == "unwritable":
        monkeypatch.setattr(queue, "write_automation_failure", Mock(side_effect=OSError("disk full")))
    for _ in range(2):
        output.write_text(json.dumps(report(phase)))
        assert call(phase, *(["--unknown-option"] if failure == "arguments" else [])) == (130 if failure in {"before", "after"} else 2 if failure == "arguments" else 1)
        if failure == "unwritable":
            assert not output.exists() and "disk full" in capsys.readouterr().err
            continue
        result = json.loads(output.read_text())
        if failure in {"blocked", "after"}:
            assert result == report(phase)
        else:
            assert result["summary"]["queue_state"] == "unavailable"
            assert result["failure"]["phase"] == phase and result["failure"]["target"] == str(output)
        assert not queue.failure_partial_path(output).exists()


@pytest.mark.parametrize("phase", ["review", "finalize"])
@pytest.mark.parametrize("target_name", ["output", "partial", "final", "final_partial"])
@pytest.mark.parametrize("after", [False, True])
def test_dependency_automation_interrupted_retirement_converges(dependency_automation: Any, monkeypatch: pytest.MonkeyPatch, phase: str, target_name: str, after: bool) -> None:
    queue, root, report, call = dependency_automation
    output = root / f"dependabot-repository-{phase}.json"
    final = root / "dependabot-repository-finalize.json"
    target = {"output": output, "partial": queue.failure_partial_path(output), "final": final, "final_partial": queue.failure_partial_path(final)}[target_name]
    original = pathlib.Path.unlink
    output.write_text(json.dumps(report(phase)))
    target.write_text("stale")
    interrupted = False
    def unlink(path: pathlib.Path, *args: Any, **kwargs: Any) -> None:
        nonlocal interrupted
        if path == target and not interrupted:
            interrupted = True
            if after:
                original(path, *args, **kwargs)
            raise KeyboardInterrupt
        original(path, *args, **kwargs)
    monkeypatch.setattr(queue, "prepare_dependency_review" if phase == "review" else phase, lambda args: 0)
    with monkeypatch.context() as scoped:
        scoped.setattr(pathlib.Path, "unlink", unlink)
        assert call(phase) == 130
    assert json.loads(output.read_text())["summary"]["queue_state"] == "unavailable"
    assert call(phase) == 1 and not queue.failure_partial_path(output).exists()


@pytest.mark.parametrize("effect", ["mkdir", "write", "replace", "cleanup"])
@pytest.mark.parametrize("after", [False, True])
def test_dependency_automation_interrupted_failure_publication_converges(dependency_automation: Any, monkeypatch: pytest.MonkeyPatch, effect: str, after: bool) -> None:
    queue, root, _report, call = dependency_automation
    output = root / "report" / "final.json"
    owner, name = (queue.os, "replace") if effect == "replace" else (pathlib.Path, {"mkdir": "mkdir", "write": "write_text", "cleanup": "unlink"}[effect])
    original = getattr(owner, name)
    interrupted = False
    def operation(*args: Any, **kwargs: Any) -> Any:
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            if after:
                original(*args, **kwargs)
            raise KeyboardInterrupt
        return original(*args, **kwargs)
    with monkeypatch.context() as scoped:
        scoped.setattr(owner, name, operation)
        with pytest.raises(KeyboardInterrupt):
            queue.write_automation_failure(output, "finalize", queue.utc_now(), 1, "failed")
    monkeypatch.setattr(queue, "finalize", lambda args: 0)
    assert call("finalize", "--output", str(output)) == 1
    assert json.loads(output.read_text())["failure"]["exit_code"] == 1
    assert not queue.failure_partial_path(output).exists()


@pytest.mark.parametrize("setting", ["allow_merge_commit", "allow_squash_merge", "allow_rebase_merge"])
def test_contract_requires_merge_only_and_remediates_exact_flags(
    monkeypatch: pytest.MonkeyPatch, setting: str,
) -> None:
    monkeypatch.syspath_prepend(str(PR_WORKFLOW_SCRIPTS))
    from github_contract_engine.compare_states import compare_states
    from github_contract_engine.compose_desired_state import compose_desired_state
    from github_contract_engine.github_api import ApiResult
    from github_contract_engine.remediations import HANDLERS

    contract = PR_WORKFLOW_SCRIPTS.parent / "references/contracts/github-repo-deterministic-contract.json"
    desired = compose_desired_state(
        {"repo": str(contract)}, {"owner": "owner", "repo": "repo"},
        {"repo": {"repo.merge_settings"}},
    )
    expected = {"allow_merge_commit": True, "allow_squash_merge": False, "allow_rebase_merge": False}
    rule = desired["rules"][0]
    for name, value in expected.items():
        assertion = next(a for a in rule["assertions"] if a["path"].endswith("/" + name))
        assert assertion["expected"] is value and "when" not in assertion
    repo = {"fork": True, "archived": False, "delete_branch_on_merge": False, **expected}
    observed = {"repo": repo, "repository": {"repo": repo}}
    assert compare_states(observed, desired)["findings"][0]["level"] == "PASS"
    repo[setting] = not expected[setting]
    finding = compare_states(observed, desired)["findings"][0]
    assert finding["path"] == "/repository/repo/" + setting
    writes = []
    def update(method: str, endpoint: str, payload: dict[str, Any]) -> ApiResult:
        writes.append((method, endpoint, payload))
        return ApiResult(True, method, endpoint, status=200)
    monkeypatch.setattr("github_contract_engine.remediations.repository.run_gh_api", update)
    assert HANDLERS["repository.update_settings"](
        [{**rule, "_mismatch_paths": [finding["path"]]}], {"owner": "owner", "repo": "repo"},
    )[0]["ok"]
    assert writes == [("PATCH", "/repos/owner/repo", {setting: expected[setting]})]


@pytest.mark.parametrize(("rules", "compatible"), [
    ([], True),
    ([{"type": "pull_request", "parameters": {"allowed_merge_methods": ["merge"]}}], True),
    ([{"type": "pull_request", "parameters": {"allowed_merge_methods": ["squash"]}}], False),
    ([{"type": "pull_request", "parameters": {"allowed_merge_methods": ["merge", "rebase"]}}], False),
    ([{"type": "pull_request", "parameters": {}}], None),
    ([{"type": "required_linear_history"}], False),
    ([{"type": "merge_queue", "parameters": {"merge_method": "MERGE"}}], True),
    ([{"type": "merge_queue", "parameters": {"merge_method": "SQUASH"}}], False),
    ([{"type": "pull_request"}, {"type": "required_linear_history"}], False),
    ([{}], None),
    ({}, None),
])
def test_effective_merge_rules_keep_conflicts_and_unknowns(
    monkeypatch: pytest.MonkeyPatch, rules: Any, compatible: bool | None,
) -> None:
    monkeypatch.syspath_prepend(str(PR_WORKFLOW_SCRIPTS))
    from github_contract_engine.collectors.repository import _merge_policy_facts
    from github_contract_engine.github_api import ApiResult

    inputs = (ApiResult(True, "GET", "rules", data=rules),
              ApiResult(False, "GET", "protection", status=404, message="Branch not protected"))
    for _ in range(2):
        facts = _merge_policy_facts(*inputs)
        assert facts["compatible"] is compatible
        assert facts["classic_protection_compatible"] is True


@pytest.mark.parametrize(("payload", "status", "message", "compatible", "supported"), [
    ({"required_linear_history": {"enabled": False}}, 200, None, True, True),
    ({"required_linear_history": {"enabled": True}}, 200, None, False, True),
    ({}, 200, None, None, True),
    (None, 404, "Branch not protected", True, True),
    (None, 404, "Not Found", None, None),
    (None, 403, "Resource not accessible by integration", None, None),
    (None, 403, "Upgrade to GitHub Pro or make this repository public to enable this feature.", None, False),
    (None, 503, "Service unavailable", None, None),
])
def test_classic_merge_protection_requires_conclusive_evidence(
    monkeypatch: pytest.MonkeyPatch, payload: Any, status: int, message: str | None,
    compatible: bool | None, supported: bool | None,
) -> None:
    monkeypatch.syspath_prepend(str(PR_WORKFLOW_SCRIPTS))
    from github_contract_engine.collectors.repository import _merge_policy_facts
    from github_contract_engine.github_api import ApiResult

    facts = _merge_policy_facts(
        ApiResult(True, "GET", "rules", data=[]),
        ApiResult(status == 200, "GET", "protection", data=payload, status=status, message=message),
    )
    assert facts["classic_protection_compatible"] is compatible
    assert facts["classic_protection_supported"] is supported


@pytest.mark.parametrize("mode", ["merge", "conflict", "unknown", "unsupported", "slurped_unsupported"])
def test_merge_contract_collects_effective_rules_and_skips_only_plan_limits(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    monkeypatch.syspath_prepend(str(PR_WORKFLOW_SCRIPTS))
    from github_contract_engine.collectors.repository import collect_repository
    from github_contract_engine.compare_states import compare_states
    from github_contract_engine.compose_desired_state import compose_desired_state
    from github_contract_engine.github_api import ApiResult

    contract = PR_WORKFLOW_SCRIPTS.parent / "references/contracts/github-repo-deterministic-contract.json"
    ids = {"process.default_branch_merge_only_rulesets", "process.default_branch_merge_commit_classic_protection"}
    desired = compose_desired_state({"repo": str(contract)}, {"owner": "owner", "repo": "repo"}, {"repo": ids})
    endpoint = "/repos/owner/repo/rules/branches/main?per_page=100"
    request = next(r for r in desired["requests"] if "/rules/branches/" in r["endpoint"])
    assert request["paginate"] is True
    message = "Upgrade to GitHub Pro or make this repository public to enable this feature."
    methods = ["squash"] if mode == "conflict" else ["merge"]
    data = [{"type": "pull_request", "parameters": {"allowed_merge_methods": methods}}]
    response = ApiResult(mode in {"merge", "conflict"}, "GET", endpoint, data=data, status=200)
    if mode == "unknown":
        response.status, response.message = 503, "Service unavailable"
    if "unsupported" in mode:
        response.status, response.message = 403, message
        if mode == "slurped_unsupported":
            response.message, response.raw_stdout = "gh: rejected (HTTP 403)", json.dumps([{"message": message}])
    protection = ApiResult(False, "GET", "protection", status=404, message="Branch not protected")
    fetched = {
        ("GET", "/repos/owner/repo"): ApiResult(True, "GET", "repo", data={"default_branch": "main"}),
        ("GET", endpoint): response,
        ("GET", "/repos/owner/repo/branches/main/protection"): protection,
    }
    repo = collect_repository(fetched, {"owner": "owner", "repo": "repo", "default_branch": "main"}, {"available": False, "root": None, "files": [], "texts": {}, "workflows": {}}, desired["rules"])
    findings = compare_states({"repository": repo}, desired)["findings"]
    levels = {f["check_id"]: f["level"] for f in findings}
    assert levels["process.default_branch_merge_only_rulesets"] == ("SKIP" if "unsupported" in mode else "ERROR" if mode in {"conflict", "unknown"} else "PASS")
    assert levels["process.default_branch_merge_commit_classic_protection"] == "PASS"
    if mode == "unknown" or "unsupported" in mode:
        assert repo["rulesets"]["merge_policy"]["errors"]


@pytest.mark.parametrize(("repo", "applies"), [
    ({"archived": False, "fork": False, "visibility": "public"}, True),
    ({"archived": False, "fork": False, "visibility": "private"}, False),
    ({"archived": False, "fork": True, "visibility": "public"}, False),
    ({"archived": True, "fork": False, "visibility": "public"}, False),
])
def test_auto_merge_applicability_survives_merge_only_contract(
    monkeypatch: pytest.MonkeyPatch, repo: dict[str, Any], applies: bool,
) -> None:
    monkeypatch.syspath_prepend(str(PR_WORKFLOW_SCRIPTS))
    from github_contract_engine.compare_states import compare_states

    contract = PR_WORKFLOW_SCRIPTS.parent / "references/contracts/github-repo-deterministic-contract.json"
    rule = next(r for r in json.loads(contract.read_text())["checks"] if r["id"] == "repo.merge_settings")
    auto = next(a for a in rule["assertions"] if a["path"].endswith("/allow_auto_merge"))
    repo = {**repo, "allow_auto_merge": False}
    observed = {"repo": repo, "repository": {"repo": repo}, "owner": {"plan": {"name": "free"}}}
    desired = {"rules": [{**rule, "assertions": [auto]}], "contracts": []}
    assert compare_states(observed, desired)["findings"][0]["level"] == ("WARN" if applies else "PASS")


@pytest.mark.parametrize(("automatic", "branch_status", "rules_status", "rules", "archived", "level", "interrupt"), [
    (False, 200, 200, [], False, "PASS", None),
    (True, 200, 200, [{"type": "deletion"}], False, "SKIP", None),
    (True, 200, 200, [{"type": "non_fast_forward"}], False, "ERROR", None),
    (True, 404, 200, [], False, "SKIP", None),
    (True, 503, 503, [], False, "ERROR", None),
    (True, 200, 403, [], False, "ERROR", "before"),
    (True, 200, 403, [], False, "ERROR", "after"),
    (True, 200, 200, [], True, "SKIP", None),
])
def test_create_contract_keeps_release_branch_after_merges(
    monkeypatch: pytest.MonkeyPatch, automatic: bool, branch_status: int,
    rules_status: int, rules: list[dict[str, str]], archived: bool,
    level: str, interrupt: str | None,
) -> None:
    monkeypatch.syspath_prepend(str(PR_WORKFLOW_SCRIPTS))
    from github_contract_engine.compare_states import compare_states
    from github_contract_engine.compose_desired_state import (
        compose_desired_state,
        repo_subset_ids,
    )
    from github_contract_engine.github_api import ApiResult
    from github_contract_engine.remediations import apply_remediations

    collector = import_module("github_contract_engine.collect_observed_states")
    contract = PR_WORKFLOW_SCRIPTS.parent / "references/contracts/github-repo-deterministic-contract.json"
    check = "process.release_branch_retention"
    contracts = {"repo": json.loads(contract.read_text(encoding="utf-8")), "code": {}, "artifact": {}}
    create_checks = repo_subset_ids(contracts, "create")["repo"]
    assert create_checks is not None and check in create_checks
    desired = compose_desired_state(
        {"repo": str(contract)}, {"owner": "owner", "repo": "repo"}, {"repo": {check}},
    )
    endpoint = "/repos/owner/repo"
    settings = {"default_branch": "main", "archived": archived, "delete_branch_on_merge": automatic}
    writes: list[dict[str, Any]] = []

    def api(
        method: str, path: str, body: dict[str, Any] | None = None,
        *, paginate: bool = False,
    ) -> ApiResult:
        nonlocal interrupt
        if method == "PATCH":
            assert path == endpoint and body is not None
            assert body == {"delete_branch_on_merge": False}
            fault, interrupt = interrupt, None
            if fault == "before":
                raise OSError("interrupted setting update")
            writes.append(body)
            settings.update(body)
            if fault == "after":
                raise OSError("interrupted setting update")
            return ApiResult(True, method, path, status=200)
        if path == endpoint:
            return ApiResult(True, method, path, data=dict(settings), status=200)
        assert settings["delete_branch_on_merge"] and not archived
        if path == endpoint + "/branches/release%2Flocal":
            return ApiResult(
                branch_status == 200, method, path,
                data={"name": "release/local"}, status=branch_status,
            )
        assert path == endpoint + "/rules/branches/release%2Flocal?per_page=100"
        assert paginate
        return ApiResult(rules_status == 200, method, path, data=rules, status=rules_status)

    monkeypatch.setattr(collector, "run_gh_api", api)
    monkeypatch.setattr("github_contract_engine.remediations.repository.run_gh_api", api)

    def findings() -> list[dict[str, Any]]:
        return compare_states(collector.collect_observed_states(desired), desired)["findings"]

    initial = findings()
    assert [item["level"] for item in initial] == [level]
    if interrupt is not None:
        with pytest.raises(OSError, match="interrupted setting update"):
            apply_remediations(desired, initial)
    for _ in range(2):
        apply_remediations(desired, findings())
    assert writes == ([{"delete_branch_on_merge": False}] if level == "ERROR" else [])
    assert [item["level"] for item in findings()] == ["PASS" if level == "ERROR" else level]
