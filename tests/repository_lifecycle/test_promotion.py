from __future__ import annotations

import json
import pathlib
import runpy
import subprocess
import sys
from typing import Any
from unittest.mock import Mock

import pytest

from tests.repository_lifecycle.support import (
    PROMOTE_REPOSITORY,
    prepare_divergent_promotion_repo,
    prepare_repository_lifecycle_repo,
)
from tests.support.repositories import (
    run_git,
    write_sdlc_contract,
)


@pytest.mark.parametrize(
    "validation_mode",
    ["absent", "discovered", "explicit", "invalid-selection", "parameter", "checks-only"],
)
def test_promote_repository_runs_explicit_operation_ids_in_order(
    tmp_path: pathlib.Path,
    validation_mode: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _, _, environment = prepare_repository_lifecycle_repo(tmp_path)
    log = tmp_path / "operation-order.txt"
    (repo / "ordered-operation.py").write_text(
        "import json, pathlib, sys\n"
        "with pathlib.Path(sys.argv[2]).open('a', encoding='utf-8') as stream:\n"
        "    stream.write(sys.argv[1] + (':' + sys.argv[3] if len(sys.argv) > 3 else '') + '\\n')\n"
        "print(json.dumps({'schema': 'test.deploy-receipt.v1', 'status': 'OK', 'name': sys.argv[1]}))\n",
        encoding="utf-8",
        newline="\n",
    )

    def operation(name: str, parameter: str | None = None, *, deploy: bool = False) -> dict[str, Any]:
        arguments = [sys.executable, "ordered-operation.py", name, str(log)]
        if parameter:
            arguments.append("{{parameters." + parameter + "}}" if deploy else "{" + parameter + "}")
        selected: dict[str, Any] = {
            "requires": {"tools": []},
            "steps": [{"run": arguments}],
            "parameters": [parameter] if parameter else [],
        }
        return selected

    no_op = {
        "requires": {"tools": []},
        "no-op": "No action in this fixture.",
    }
    repository: dict[str, Any] = {
        "tools": {},
        "actions": {"pre-build-checks": {"check-groups": {'source': no_op, 'tests': no_op}}, },
    }
    deliverables: dict[str, Any] = {
        "apps": {
            name: {
                "root-dir": ".",
                "manifest": "ordered-operation.py",
                "build-after": [],
                "actions": {"pre-build-checks": {"check-groups": {'source': no_op}}, "deploy": operation(
                        name,
                        ("generation_id" if name == "promotion-check" else "destination_id")
                        if validation_mode == "parameter" else None,
                        deploy=True,
                    )},
            }
            for name in ("promotion-check", "custom-deploy")
        }
    }
    selection: list[str] = []
    checks: list[str] = []
    if validation_mode != "absent":
        repository["actions"]["pre-build-checks"]["check-groups"]["source"] = operation(
            "repository-check", "check_profile" if validation_mode in {"parameter", "checks-only"} else None)
        deliverables["apps"]["custom-deploy"]["actions"]["pre-build-checks"]["check-groups"]["source"] = operation(
            "deliverable-check"
        )
        checks = ["repository-check", "deliverable-check"]
    if validation_mode in {"explicit", "checks-only"}:
        selection = [
            "--validation-operation",
            "repository.actions.pre-build-checks.check-groups.source",
            "--validation-operation",
            "deliverables.apps.custom-deploy.actions.pre-build-checks.check-groups.source",
        ]
        if validation_mode == "checks-only":
            selection.extend(["--parameter", "check_profile=full"])
            checks[0] = "repository-check:full"
    elif validation_mode == "invalid-selection":
        selection = ["--run-operation", "deliverables.apps.missing.actions.deploy"]
    elif validation_mode == "parameter":
        selection = ["--parameter", "generation_id=generation-123", "--parameter", "destination_id=local",
                     "--parameter", "check_profile=full"]
        checks[0] = "repository-check:full"
    write_sdlc_contract(repo, repository=repository, deliverables=deliverables)
    assert run_git(repo, "add", ".").returncode == 0
    assert run_git(repo, "commit", "-m", "add ordered operations").returncode == 0

    assert run_git(repo, "switch", "main").returncode == 0
    task = tmp_path / "task"
    assert run_git(repo, "worktree", "add", str(task), "approved").returncode == 0
    task_temp = repo.parent / "tmp" / repo.name / task.name
    if validation_mode == "parameter":
        baseline = run_git(repo, "rev-parse", "main").stdout.strip()
        for options, expected_error in (
            ([], "missing check_profile"),
            (selection, "No selected SDLC action declares: destination_id, generation_id"),
        ):
            rejected = subprocess.run(
                [sys.executable, str(PROMOTE_REPOSITORY), "--repo-root", str(task),
                 "--source-branch", "approved", "--no-run-operation", *options],
                capture_output=True, text=True, check=False, env=environment,
            )
            assert rejected.returncode == 1, rejected.stdout
            assert expected_error in json.loads(rejected.stderr)["message"]
            assert run_git(repo, "rev-parse", "integ").stdout.strip() == baseline
        malformed_parameter = subprocess.run(
            [
                sys.executable,
                str(PROMOTE_REPOSITORY),
                "--repo-root",
                str(repo),
                "--source-branch",
                "approved",
                "--run-operation",
                "deliverables.apps.custom-deploy.actions.deploy",
                "--parameter",
                "generation_id",
            ],
            capture_output=True,
            text=True,
            check=False,
            env=environment,
        )
        assert malformed_parameter.returncode == 1
        assert (
            "SDLC parameters must use name=value"
            in json.loads(malformed_parameter.stderr)["message"]
        )
        assert not log.exists()
    operation_choice = ["--no-run-operation"] if validation_mode == "checks-only" else [
        "--run-operation", "deliverables.apps.promotion-check.actions.deploy",
        "--run-operation", "deliverables.apps.custom-deploy.actions.deploy",
    ]
    promoted = subprocess.run(
        [
            sys.executable,
            str(PROMOTE_REPOSITORY),
            "--repo-root",
            str(task),
            "--source-branch",
            "approved",
            *operation_choice,
            "--report-directory", str(task_temp),
            *selection,
        ],
        capture_output=True,
        text=True,
        check=False,
        env=environment,
    )

    if validation_mode == "invalid-selection":
        assert promoted.returncode == 1
        failure = json.loads(promoted.stderr)
        assert failure["phase"] == "promotion_checks"
        assert "deliverables.apps.missing.actions.deploy" in failure["message"]
        assert not log.exists()
        return
    assert promoted.returncode == 0, promoted.stderr
    result = json.loads(promoted.stdout.splitlines()[-1])
    assert "checks" not in result
    assert result["check_totals"] == {"passed": len(checks), "reused": 0}
    assert result["check_summary_path"] is None
    assert result["builds"] == []
    if validation_mode == "checks-only":
        assert result["status"] == "ready" and result["operations"] is None
        assert log.read_text(encoding="utf-8").splitlines() == checks
        return
    assert set(result["timings_seconds"]) == {"checks-and-builds", "deployment", "total"}
    assert all(
        0 <= value <= result["timings_seconds"]["total"]
        for value in result["timings_seconds"].values()
    )
    assert "pending_work_scope" not in result
    assert result["operations"]["completed_operations"] == [
        "deliverables.apps.promotion-check.actions.deploy",
        "deliverables.apps.custom-deploy.actions.deploy",
    ]
    assert log.read_text(encoding="utf-8").splitlines() == [
        *checks,
        "promotion-check:generation-123" if validation_mode == "parameter" else "promotion-check",
        "custom-deploy:local" if validation_mode == "parameter" else "custom-deploy",
    ]
    assert result["operations"]["status"] == "completed"
    assert "validation_handoffs" not in result
    assert "validation_handoffs" not in result["operations"]
    assert "build_results" not in result["operations"]
    for operation_result in result["operations"]["results"]:
        assert operation_result["status"] == "completed"
        assert operation_result["step_results"] == [
            {
                "step": 1,
                "result": {
                    "schema": "test.deploy-receipt.v1",
                    "status": "OK",
                },
            }
        ]

    assert not (task_temp / "_operation-reports").exists()
    assert run_git(repo, "rev-parse", "HEAD").stdout.strip() == result["head"]
    assert run_git(repo, "show-ref", "--verify", "refs/heads/approved").returncode == 0


@pytest.mark.parametrize("mode", ["--prepare-release-only", "--no-run-operation"])
@pytest.mark.parametrize("metadata", [["--title", "Custom title"], ["--body", ""]])
def test_promote_repository_metadata_requires_composed_shipping_before_mutation(
    tmp_path: pathlib.Path,
    mode: str,
    metadata: list[str],
) -> None:
    loaded = runpy.run_path(str(PROMOTE_REPOSITORY))
    args = loaded["build_parser"]().parse_args(
        ["--repo-root", str(tmp_path), mode, *metadata]
    )

    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("metadata misuse must block before repository commands")

    promote = loaded["promote"]
    for name in ("require_output", "require_success"):
        promote.__globals__[name] = unexpected
    with pytest.raises(
        loaded["PromotionError"], match="PR metadata requires --ship-after-promotion"
    ):
        promote(args)


def test_promote_repository_routes_linked_repo_root_without_branch_drift(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _approved_head, _log, environment = prepare_repository_lifecycle_repo(
        tmp_path
    )
    assert run_git(repo, "switch", "-c", "integ", "main").returncode == 0
    release_head = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    task_worktree = tmp_path / "task-worktree"
    assert (
        run_git(
            repo,
            "worktree",
            "add",
            "-b",
            "task-runner",
            str(task_worktree),
            "approved",
        ).returncode
        == 0
    )
    task_head = run_git(task_worktree, "rev-parse", "HEAD").stdout.strip()

    result = subprocess.run(
        [
            sys.executable,
            str(PROMOTE_REPOSITORY),
            "--repo-root",
            str(task_worktree),
            "--source-branch",
            "task-runner",
            "--sdlc-contract",
            str(task_worktree / ".ceratops/sdlc/sdlc.yml"),
            "--no-run-operation",
        ],
        capture_output=True,
        text=True,
        check=False,
        env=environment,
    )

    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["status"] == "ready"
    assert payload["merged_branches"] == ["task-runner"]
    assert run_git(task_worktree, "branch", "--show-current").stdout.strip() == (
        "task-runner"
    )
    assert run_git(task_worktree, "rev-parse", "HEAD").stdout.strip() == task_head
    assert run_git(task_worktree, "status", "--porcelain").stdout == ""
    assert run_git(repo, "branch", "--show-current").stdout.strip() == "integ"
    assert run_git(repo, "rev-parse", "HEAD").stdout.strip() == task_head
    assert run_git(repo, "merge-base", "--is-ancestor", release_head, "HEAD").returncode == 0

    # A saved suite advances both refs to its result commit. The CLI reports
    # the totals and location, even for thousands of individual results.
    group = "repository.actions.pre-build-checks.check-groups.tests"
    rows = [
        {"kind": "pytest", "id": f"test_example[{i}]", "status": "passed", "reused": i % 2 == 0,
         "result_id": f"{i:032x}", "completed_ns": i + 1, "inputs_digest": "inputs",
         "check_version": "v1", "inputGroup": "inputs", "checkGroup": "tests", "phases": {"call": "passed"}}
        for i in range(4000)
    ]
    suite = {"schema": "ceratops-check-summary.v1", "inputGroups": {"inputs": {}}, "checkGroups": {"tests": {}},
             "checks": [*rows, {"kind": "repository-check", "id": group, "status": "passed",
                                "children": [{"kind": "pytest", "id": row["id"]} for row in rows]}]}
    loaded = runpy.run_path(str(PROMOTE_REPOSITORY))
    loaded["promote"].__globals__["execute_build"] = Mock(return_value={
        "status": "completed", "accepted_commit": task_head,
        "checks": [{"operation": group, "status": "completed", "outcomes": rows}],
        "results": [{"operation": group, "status": "completed", "check_summary": suite},
                    {"operation": "deliverables.apps.sample.actions.build", "status": "no_op"}],
        "builds": [{"deliverable": "deliverables.apps.sample", "target": "native", "decision": "built"}],
    })
    assert loaded["main"](["--repo-root", str(task_worktree), "--source-branch", "task-runner", "--no-run-operation"]) == 0
    output = capsys.readouterr().out
    accepted = json.loads(output)
    assert accepted["check_totals"] == {"passed": 4000, "reused": 2000}
    assert accepted["builds"] == [{"deliverable": "deliverables.apps.sample", "target": "native", "decision": "no_op"}]
    assert "test_example" not in output and "checks" not in accepted
    assert len(output.encode("utf-8")) < 2048
    assert accepted["check_summary_path"] == ".ceratops/check_summary.json"
    assert accepted["accepted_commit"] == run_git(task_worktree, "rev-parse", "HEAD").stdout.strip()
    saved = run_git(repo, "show", f'{accepted["accepted_commit"]}:{accepted["check_summary_path"]}')
    assert {check["id"] for check in json.loads(saved.stdout)["checks"]} == {row["id"] for row in rows}

    # A later merge can make two different results children of the same
    # tested tree reachable. Neither the newest child nor integ is a safe guess.
    other = run_git(repo, "commit-tree", "integ^{tree}", "-p", task_head,
                    "-m", "Record promotion check results", "-m", "independent result")
    assert other.returncode == 0
    assert run_git(repo, "merge", "--no-edit", other.stdout.strip()).returncode == 0
    later = run_git(repo, "rev-parse", "integ").stdout.strip()
    original = tmp_path / "original"
    assert run_git(repo, "worktree", "add", "-b", "original", str(original), task_head).returncode == 0
    loaded["promote"].__globals__["execute_build"] = Mock(side_effect=AssertionError("ambiguous work was rechecked"))
    with pytest.raises(loaded["PromotionError"]) as ambiguous:
        loaded["promote"](loaded["build_parser"]().parse_args([
            "--repo-root", str(original), "--source-branch", "original", "--no-run-operation",
        ]))
    assert ambiguous.value.payload["status"] == "ambiguous_acceptance"
    assert set(ambiguous.value.payload["candidates"]) == {other.stdout.strip(), accepted["accepted_commit"]}
    assert run_git(repo, "rev-parse", "integ").stdout.strip() == later
    assert run_git(original, "rev-parse", "HEAD").stdout.strip() == task_head


def test_release_preparation_failure_restores_original_checkout_and_refs(
    tmp_path: pathlib.Path,
) -> None:
    repo, approved_head, _log, _environment = prepare_repository_lifecycle_repo(
        tmp_path
    )
    assert run_git(repo, "switch", "main").returncode == 0
    task = tmp_path / "task"
    assert run_git(repo, "worktree", "add", str(task), "approved").returncode == 0
    original_main = run_git(repo, "rev-parse", "main").stdout.strip()
    remote = run_git(repo, "remote", "get-url", "origin").stdout.strip()
    writer = tmp_path / "remote-writer"
    cloned = subprocess.run(
        ["git", "clone", "--branch", "main", remote, str(writer)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert cloned.returncode == 0, cloned.stderr
    assert (
        run_git(writer, "config", "user.email", "tests@example.invalid").returncode == 0
    )
    assert run_git(writer, "config", "user.name", "Tests").returncode == 0
    (writer / "remote.txt").write_text("remote advance\n", encoding="utf-8")
    assert run_git(writer, "add", "remote.txt").returncode == 0
    assert run_git(writer, "commit", "-m", "remote advance").returncode == 0
    assert run_git(writer, "push", "origin", "main").returncode == 0

    loaded = runpy.run_path(str(PROMOTE_REPOSITORY))
    promote = loaded["promote"]
    promotion_error = loaded["PromotionError"]
    original_clean = loaded["git_branches"]._clean

    def fail_after_preparation(repo_root: pathlib.Path, phase: str) -> None:
        if phase == "after preparing integ":
            raise promotion_error("forced release preparation failure")
        original_clean(repo_root, phase)

    loaded["git_branches"]._clean = fail_after_preparation
    args = loaded["build_parser"]().parse_args(
        [
            "--repo-root",
            str(task),
            "--source-branch",
            "approved",
            "--no-run-operation",
        ]
    )

    with pytest.raises(promotion_error, match="forced release preparation failure"):
        try:
            promote(args)
        finally:
            loaded["git_branches"]._clean = original_clean

    assert run_git(repo, "branch", "--show-current").stdout.strip() == "main"
    assert run_git(repo, "rev-parse", "HEAD").stdout.strip() == original_main
    assert run_git(task, "rev-parse", "HEAD").stdout.strip() == approved_head
    assert run_git(repo, "rev-parse", "main").stdout.strip() == original_main
    assert (
        run_git(repo, "show-ref", "--verify", "refs/heads/integ").returncode
        != 0
    )
    assert run_git(repo, "status", "--porcelain").stdout == ""


@pytest.mark.parametrize("status", ["validation_failed", "decision_required"])
def test_unfinished_checks_leave_release_unchanged(tmp_path: pathlib.Path, status: str) -> None:
    repo, approved_head, _, _ = prepare_repository_lifecycle_repo(tmp_path)
    original_main = run_git(repo, "rev-parse", "main").stdout.strip()
    assert run_git(repo, "switch", "main").returncode == 0
    task = tmp_path / "task"
    assert run_git(repo, "worktree", "add", str(task), "approved").returncode == 0
    loaded = runpy.run_path(str(PROMOTE_REPOSITORY))
    promote = loaded["promote"]
    promote.__globals__["execute_build"] = Mock(return_value={
        "status": status, "message": "forced failure", "question": "Review this package?",
        "decision_id": "review-package", "answer_schema": {"type": "boolean"}})
    args = loaded["build_parser"]().parse_args([
        "--repo-root", str(task), "--source-branch", "approved", "--no-run-operation"])
    if status == "decision_required":
        outcome = promote(args)
        assert outcome["status"] == status and outcome["decision_id"] == "review-package", outcome
    else:
        with pytest.raises(loaded["PromotionError"], match="forced failure"):
            promote(args)
    assert run_git(repo, "branch", "--show-current").stdout.strip() == "integ"
    assert run_git(repo, "rev-parse", "integ").stdout.strip() == original_main
    assert run_git(task, "rev-parse", "HEAD").stdout.strip() == approved_head
    assert run_git(repo, "status", "--porcelain").stdout == ""


@pytest.mark.parametrize("remote_advanced", [False, True])
def test_promote_repository_prepare_only_mode_remains_unchanged(
    tmp_path: pathlib.Path, remote_advanced: bool,
) -> None:
    repo, approved_head, log, _ = prepare_repository_lifecycle_repo(tmp_path)
    assert run_git(repo, "switch", "main").returncode == 0
    main_head = run_git(repo, "rev-parse", "main").stdout.strip()
    if remote_advanced:
        assert run_git(repo, "push", "origin", "approved:main").returncode == 0
        main_head = approved_head
    loaded = runpy.run_path(str(PROMOTE_REPOSITORY))
    promote = loaded["promote"]

    promote.__globals__["execute_build"] = Mock(side_effect=AssertionError("prepare-only ran a build"))
    result = promote(
        loaded["build_parser"]().parse_args(
            [
                "--repo-root",
                str(repo),
                "--prepare-release-only",
            ]
        )
    )

    assert result == {
        "status": "prepared",
        "release_branch": "integ",
        "head": main_head,
    }
    assert run_git(repo, "branch", "--show-current").stdout.strip() == "integ"
    assert run_git(repo, "status", "--porcelain").stdout == ""
    assert not log.exists()
    assert run_git(repo, "rev-parse", "main").stdout.strip() == main_head


def test_promote_repository_rejects_noncanonical_release_branch_before_mutation(
    tmp_path: pathlib.Path,
) -> None:
    repo, _, _, environment = prepare_repository_lifecycle_repo(tmp_path)

    result = subprocess.run(
        [
            sys.executable,
            str(PROMOTE_REPOSITORY),
            "--repo-root",
            str(repo),
            "--source-branch",
            "approved",
            "--release-branch",
            "release/task",
            "--no-run-operation",
        ],
        capture_output=True,
        text=True,
        check=False,
        env=environment,
    )

    assert result.returncode == 1
    assert json.loads(result.stderr)["message"] == (
        "release_branch must be integ."
    )
    assert run_git(repo, "branch", "--show-current").stdout.strip() == "approved"
    assert run_git(repo, "branch", "--list", "release/task").stdout == ""


@pytest.mark.parametrize("participant", ["checked-out", "branch-only", "separate-task", "new-side-branch"])
def test_promote_repository_leaves_unrelated_release_branch_untouched(
    tmp_path: pathlib.Path, participant: str,
) -> None:
    repo, _, _, environment = prepare_repository_lifecycle_repo(tmp_path)
    main_head = run_git(repo, "rev-parse", "main").stdout.strip()
    assert run_git(repo, "branch", "release", "main").returncode == 0

    assert run_git(repo, "switch", "-c", "contributor", "main").returncode == 0
    (repo / "search.txt").write_text("search")
    assert run_git(repo, "add", "search.txt").returncode == 0
    assert run_git(repo, "commit", "-m", "add search").returncode == 0
    contributor = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    assert run_git(repo, "switch", "main").returncode == 0
    task = tmp_path / "task"
    assert run_git(repo, "worktree", "add", str(task), "approved").returncode == 0
    other = tmp_path / "contributor worktree"
    if participant != "branch-only":
        assert run_git(repo, "worktree", "add", str(other), "contributor").returncode == 0

    result = subprocess.run(
        [
            sys.executable,
            str(PROMOTE_REPOSITORY),
            "--repo-root",
            str(task),
            *([] if participant == "separate-task" else ["--source-branch", "approved"]),
            "--source-branch", "contributor",
            "--no-run-operation",
        ],
        capture_output=True,
        text=True,
        check=False,
        env=environment,
    )

    assert result.returncode == 0, result.stderr
    accepted = json.loads(result.stdout)["accepted_commit"]
    updates = json.loads(result.stdout)["branch_updates"]
    assert [item["branch"] for item in updates] == ["approved", "contributor"]
    assert updates[1] == {
        "branch": "contributor", "worktree": None if participant == "branch-only" else str(other.resolve()),
        "before": contributor, "after": accepted, "status": "updated",
    }
    assert run_git(repo, "rev-parse", "contributor").stdout.strip() == accepted
    assert run_git(task, "rev-parse", "HEAD").stdout.strip() == accepted
    assert (task / "search.txt").read_text() == "search"
    if participant != "branch-only":
        assert (other / "README.md").read_text() == (task / "README.md").read_text()
        assert run_git(other, "status", "--porcelain").stdout == ""
    assert run_git(repo, "rev-parse", "integ").stdout.strip() == accepted
    assert run_git(repo, "rev-parse", "release").stdout.strip() == main_head
    if participant == "new-side-branch":
        # A new branch can start at an old merge parent without containing the
        # accepted release. Its new tip must be integrated before synchronization.
        assert run_git(other, "switch", "-c", "new-source", contributor).returncode == 0
        (other / "search.txt").write_text("new work")
        assert run_git(other, "commit", "-am", "new source work").returncode == 0
        submitted = run_git(other, "rev-parse", "HEAD").stdout.strip()
        command = ["new-source" if arg == "contributor" else arg for arg in result.args]
        fresh = subprocess.run(command, capture_output=True, text=True, env=environment, check=False)
        assert fresh.returncode == 0, fresh.stderr
        assert not json.loads(fresh.stdout).get("resumed")
        assert run_git(repo, "merge-base", "--is-ancestor", submitted, "integ").returncode == 0
        assert run_git(repo, "show", "integ:search.txt").stdout == "new work"
        retry = subprocess.run(command, capture_output=True, text=True, env=environment, check=False)
        assert retry.returncode == 0, retry.stderr
        assert run_git(repo, "rev-parse", "integ").stdout.strip() == json.loads(fresh.stdout)["accepted_commit"]
    if participant == "checked-out":
        # The same branch names can be a new submission. A new commit based
        # on the synchronized result must enter the ordinary checks again.
        (other / "search.txt").write_text("new submission")
        assert run_git(other, "commit", "-am", "improve search").returncode == 0
        fresh = subprocess.run(result.args, capture_output=True, text=True, env=environment, check=False)
        assert fresh.returncode == 0, fresh.stderr
        assert not json.loads(fresh.stdout).get("resumed")
        assert run_git(repo, "show", "integ:search.txt").stdout == "new submission"

        # With no results commit a later release hides the original acceptance
        # boundary. A retry must not bring unrelated changes into either branch.
        previous = json.loads(fresh.stdout)["accepted_commit"]
        assert run_git(repo, "commit", "--allow-empty", "-m", "later release").returncode == 0
        later = run_git(repo, "rev-parse", "integ").stdout.strip()
        retry = subprocess.run(result.args, capture_output=True, text=True, env=environment, check=False)
        assert retry.returncode == 1
        assert json.loads(retry.stderr)["status"] == "ambiguous_acceptance"
        assert run_git(repo, "rev-parse", "integ").stdout.strip() == later
        for branch in ("approved", "contributor"):
            assert run_git(repo, "rev-parse", branch).stdout.strip() == previous


def test_promote_preserves_structured_operation_failure_evidence(
    tmp_path: pathlib.Path,
) -> None:
    repo, _, _, environment = prepare_repository_lifecycle_repo(tmp_path)
    (repo / "deploy-probe.py").write_text(
        "import sys\n"
        "for index in range(12):\n"
        "    print(f'failure-{index}', file=sys.stderr)\n"
        "raise SystemExit(6)\n",
        encoding="utf-8",
        newline="\n",
    )
    assert run_git(repo, "add", "deploy-probe.py").returncode == 0
    assert run_git(repo, "commit", "-m", "make deployment fail").returncode == 0
    target_commit = run_git(repo, "rev-parse", "HEAD").stdout.strip()

    assert run_git(repo, "switch", "main").returncode == 0
    task = tmp_path / "task"
    assert run_git(repo, "worktree", "add", str(task), "approved").returncode == 0
    promoted = subprocess.run(
        [
            sys.executable,
            str(PROMOTE_REPOSITORY),
            "--repo-root",
            str(task),
            "--source-branch",
            "approved",
            "--run-operation",
            "deliverables.apps.sample.actions.deploy",
        ],
        capture_output=True,
        text=True,
        check=False,
        env=environment,
    )

    assert promoted.returncode == 1
    result = json.loads(promoted.stderr)
    assert set(result["timings_seconds"]) == {"checks-and-builds", "deployment", "total"}
    assert all(
        0 <= value <= result["timings_seconds"]["total"]
        for value in result["timings_seconds"].values()
    )
    assert "pending_work_scope" not in result
    assert result["status"] == "operation_failed"
    assert result["operation"] == "deliverables.apps.sample.actions.deploy"
    assert result["commit"] == target_commit
    assert result["failed_step"] == 1
    assert result["diagnostic"]["exit_code"] == 6
    assert "failure-11" in result["message"]
    report_path = pathlib.Path(result["diagnostic_output"])
    assert report_path == repo / ".git/ceratops/_operation-reports/worktree-task/deploy/failures.json"
    recorded = json.loads(report_path.read_text())["failures"]
    assert recorded[f"{result['operation']}:1"]["diagnostic"] == {
        "exit_code": 6,
        "message": "\n".join(f"failure-{index}" for index in range(4, 12)),
        "stdout_tail": [],
        "stderr_tail": [f"failure-{index}" for index in range(4, 12)],
    }


@pytest.mark.parametrize(("gate", "mutation"), [
    *((gate, effect) for gate in ("validate", "tests") for effect in ("none", "dirty", "head")),
    ("tests", "peer-dirty"), ("tests", "peer-conflict"), ("tests", "peer-advance"),
    ("tests", "peer-bare-advance"), ("tests", "peer-bare-conflict"), ("tests", "peer-moved"),
])
def test_promotion_checks_corrected_task_and_blocks_later_changes(
    tmp_path: pathlib.Path,
    mutation: str,
    gate: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _, deployment_log, environment = prepare_repository_lifecycle_repo(tmp_path)
    checks = tmp_path / "checks.txt"
    (repo / "quality.txt").write_text("broken", encoding="utf-8")
    (repo / "custom-quality.py").write_text(
        "import pathlib, subprocess, sys\n"
        "head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()\n"
        f"with pathlib.Path({str(checks)!r}).open('a') as out: out.write(head + '\\n')\n"
        "raise SystemExit(0 if pathlib.Path('quality.txt').read_text() == 'good' else 7)\n",
        encoding="utf-8",
    )
    write_sdlc_contract(
        repo,
        repository={
            "tools": {},
            "actions": {"pre-build-checks": {"check-groups": {'source': {
                    "requires": {"tools": []},
                    "steps": [{"run": [sys.executable, "custom-quality.py"]}],
                }, 'tests': {
                    "requires": {"tools": []},
                    "no-op": "Fixture has no test command.",
                }}}, },
        },
    )
    assert run_git(repo, "add", ".").returncode == 0
    assert run_git(repo, "commit", "-m", "failing validation").returncode == 0
    if gate == "tests":
        import yaml

        path = repo / ".ceratops/sdlc/sdlc.yml"
        document = yaml.safe_load(path.read_text())
        groups = document["repository"]["actions"]["pre-build-checks"]["check-groups"]
        groups["tests"] = groups["source"]
        groups["source"] = {
            "requires": {"tools": []},
            "no-op": "Fixture has no validation command.",
        }
        path.write_text(yaml.safe_dump(document))
        assert run_git(repo, "add", ".").returncode == 0
        assert run_git(repo, "commit", "-m", "separate test gate").returncode == 0
    broken = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    assert run_git(repo, "switch", "main").returncode == 0
    task = tmp_path / "task"
    assert run_git(repo, "worktree", "add", str(task), "approved").returncode == 0
    command = [
        sys.executable,
        str(PROMOTE_REPOSITORY),
        "--repo-root",
        str(task),
        "--source-branch",
        "approved",
        "--run-operation",
        "deliverables.apps.sample.actions.deploy",
    ]
    failed = subprocess.run(
        command, env=environment, capture_output=True, text=True, check=False
    )
    evidence = json.loads(failed.stderr)
    assert failed.returncode == 1
    assert evidence["status"] == "validation_failed"
    assert evidence["phase"] == "promotion_checks"
    assert evidence["commit"] == broken
    assert "pending_work_scope" not in evidence
    assert run_git(repo, "rev-parse", "integ").stdout.strip() == run_git(repo, "rev-parse", "main").stdout.strip()
    assert not deployment_log.exists()
    (task / "quality.txt").write_text("good", encoding="utf-8")
    assert run_git(task, "add", "quality.txt").returncode == 0
    assert run_git(task, "commit", "-m", "repair").returncode == 0
    repaired = run_git(task, "rev-parse", "HEAD").stdout.strip()
    if mutation != "none":
        promotion = runpy.run_path(str(PROMOTE_REPOSITORY))
        original_execute_build = promotion["execute_build"]
        peer = tmp_path / "peer"
        peer_case = mutation.startswith("peer-")
        bare = mutation.startswith("peer-bare-")
        conflict = mutation.endswith("conflict")
        if peer_case:
            monkeypatch.setenv("DEPLOY_TEST_LOG", str(deployment_log))
            command.extend(["--source-branch", "peer"])
            assert run_git(repo, "worktree", "add", "-b", "peer", str(peer), "main").returncode == 0
            (peer / "peer.txt").write_text("included")
            assert run_git(peer, "add", ".").returncode == 0
            assert run_git(peer, "commit", "-m", "submitted work").returncode == 0
            if bare:
                assert run_git(repo, "worktree", "remove", str(peer)).returncode == 0

        def change_after_checks(*args, **kwargs):
            result = original_execute_build(*args, **kwargs)
            if peer_case:
                assert result["status"] == "completed"
                if mutation == "peer-moved":
                    assert run_git(repo, "worktree", "move", str(peer), str(tmp_path / "moved")).returncode == 0
                    return result
                if bare:
                    assert run_git(repo, "worktree", "add", str(peer), "peer").returncode == 0
                (peer / ("quality.txt" if conflict else "later.txt")).write_text("later")
                if mutation != "peer-dirty":
                    assert run_git(peer, "add", ".").returncode == 0
                    assert run_git(peer, "commit", "-m", "later local work").returncode == 0
                if bare:
                    assert run_git(repo, "worktree", "remove", str(peer)).returncode == 0
                return result
            if result["status"] == "completed":
                (task / "quality.txt").write_text("changed", encoding="utf-8")
                if mutation == "head":
                    assert run_git(task, "add", "quality.txt").returncode == 0
                    assert run_git(task, "commit", "-m", "concurrent change").returncode == 0
            return result

        promotion["promote"].__globals__["execute_build"] = change_after_checks
        args = promotion["build_parser"]().parse_args(command[2:])
        if peer_case:
            args.command_arguments = command[2:]
            if mutation.endswith("advance"):
                complete = promotion["promote"](args)
                assert complete["branch_updates"][1]["status"] == "updated"
            else:
                with pytest.raises(promotion["PromotionError"]) as interrupted:
                    promotion["promote"](args)
                failure = interrupted.value.payload
                assert failure["status"] == "branch_sync_incomplete"
                assert failure["remaining_branches"] == ["peer"]
                assert failure["branch_updates"][0]["status"] == "already_current"
                assert failure["next_command"] == command
                assert not deployment_log.exists()
                accepted = failure["accepted_commit"]
                assert run_git(repo, "rev-parse", "integ").stdout.strip() == accepted
                if conflict:
                    assert failure["conflict_paths"] == ["quality.txt"]
                    if bare:
                        assert run_git(repo, "worktree", "add", str(peer), "peer").returncode == 0
                    assert run_git(peer, "status", "--porcelain").stdout == ""
                    assert (peer / "quality.txt").read_text() == "later"
                    assert run_git(peer, "merge", "--no-edit", accepted).returncode == 1
                    (peer / "quality.txt").write_text("local resolution")
                    assert run_git(peer, "commit", "-am", "resolve in peer").returncode == 0
                elif mutation == "peer-dirty":
                    assert (peer / "later.txt").read_text() == "later"
                    (peer / "later.txt").unlink()
                else:
                    assert run_git(repo, "worktree", "move", str(tmp_path / "moved"), str(peer)).returncode == 0
                promotion["promote"].__globals__["execute_build"] = Mock(side_effect=AssertionError("repeated checks"))
                complete = promotion["promote"](args)
                assert complete["resumed"] and complete["accepted_commit"] == accepted
                assert run_git(repo, "rev-parse", "integ").stdout.strip() == accepted
            assert complete["status"] == "ready" and deployment_log.read_text() == "no-base\n"
            assert run_git(repo, "merge-base", "--is-ancestor", "integ", "peer").returncode == 0
            assert run_git(repo, "show", "integ:peer.txt").stdout == "included"
            assert run_git(repo, "show", "integ:quality.txt").stdout == "good"
            if conflict:
                assert run_git(repo, "show", "peer:quality.txt").stdout == "local resolution"
            if mutation.endswith("advance"):
                assert run_git(repo, "show", "peer:later.txt").stdout == "later"
                assert run_git(repo, "show", "integ:later.txt").returncode != 0
            return
        with pytest.raises(promotion["PromotionError"]) as caught:
            promotion["promote"](args)
        assert caught.value.payload["phase"] == "promotion_checks"
        assert caught.value.payload["status"] == "state_changed"
        assert ("HEAD changed" if mutation == "head" else "clean") in str(caught.value)
        assert checks.read_text().splitlines() == [broken, repaired]
        assert not deployment_log.exists()
        return
    succeeded = subprocess.run(
        command, env=environment, capture_output=True, text=True, check=False
    )
    assert succeeded.returncode == 0, succeeded.stderr
    assert checks.read_text().splitlines() == [broken, repaired]
    assert deployment_log.read_text() == "no-base\n"


@pytest.mark.parametrize(
    "publication",
    [
        "inherited",
        "stale-tracking",
        "branch",
        "prefix",
        "tag",
        "other-remote",
        "query-failure",
        "unfetched-unrelated",
    ],
)
def test_task_merge_preserves_published_and_unpublished_commits(
    tmp_path: pathlib.Path,
    publication: str,
) -> None:
    repo, source, old_head, release, environment = prepare_divergent_promotion_repo(
        tmp_path / "case"
    )
    assert run_git(source, "branch", "--set-upstream-to=origin/main").returncode == 0
    assert run_git(source, "config", "rebase.updateRefs", "true").returncode == 0
    assert run_git(source, "branch", "preserve-sibling").returncode == 0
    (source / "second.txt").write_text("second task commit\n")
    assert run_git(source, "add", ".").returncode == 0
    assert run_git(source, "commit", "-m", "second task commit").returncode == 0
    head = run_git(source, "rev-parse", "HEAD").stdout.strip()
    if publication == "branch":
        assert (
            run_git(source, "push", "origin", "main:refs/heads/approved").returncode
            == 0
        )
    elif publication == "prefix":
        assert (
            run_git(
                source, "push", "origin", f"{old_head}:refs/heads/another-name"
            ).returncode
            == 0
        )
    elif publication == "tag":
        assert (
            run_git(
                source,
                "tag",
                "-a",
                "published-task",
                old_head,
                "-m",
                "published prefix",
            ).returncode
            == 0
        )
        assert (
            run_git(source, "push", "origin", "refs/tags/published-task").returncode
            == 0
        )
    elif publication in {"other-remote", "query-failure", "unfetched-unrelated"}:
        remote = tmp_path / "other.git"
        if publication != "query-failure":
            assert run_git(tmp_path, "init", "--bare", str(remote)).returncode == 0
        assert run_git(repo, "remote", "add", "other", str(remote)).returncode == 0
        if publication == "other-remote":
            assert (
                run_git(
                    source, "push", "other", f"{old_head}:refs/heads/different"
                ).returncode
                == 0
            )
        elif publication == "unfetched-unrelated":
            foreign = tmp_path / "foreign"
            foreign.mkdir()
            for args in (
                ("init", "-b", "unrelated"),
                ("config", "user.email", "test@example.invalid"),
                ("config", "user.name", "Test Agent"),
            ):
                assert run_git(foreign, *args).returncode == 0
            (foreign / "file.txt").write_text("unrelated published work")
            assert run_git(foreign, "add", ".").returncode == 0
            assert run_git(foreign, "commit", "-m", "foreign commit").returncode == 0
            assert run_git(foreign, "push", str(remote), "unrelated").returncode == 0
    elif publication == "stale-tracking":
        assert (
            run_git(
                repo, "update-ref", "refs/remotes/obsolete/approved", head
            ).returncode
            == 0
        )
    result = subprocess.run(
        [
            sys.executable,
            str(PROMOTE_REPOSITORY),
            "--repo-root",
            str(source),
            "--source-branch",
            "approved",
            "--no-run-operation",
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    new_head = json.loads(result.stdout)["head"]
    assert new_head != head
    for ancestor in (release, head):
        assert run_git(source, "merge-base", "--is-ancestor", ancestor, new_head).returncode == 0
    assert run_git(source, "status", "--porcelain").stdout == ""
    assert run_git(repo, "rev-parse", "preserve-sibling").stdout.strip() == old_head
    if publication == "unfetched-unrelated":
        assert run_git(repo, "for-each-ref", "refs/remotes/other").stdout == ""


@pytest.mark.parametrize(("route", "conflict"), [
    ("local", False), ("local", True), ("remote-staging", False),
    ("remote-staging", True), ("unapproved-staging", False),
])
def test_task_merge_preserves_main_merges_and_reports_conflicts(
    tmp_path: pathlib.Path,
    conflict: bool, route: str, monkeypatch,
) -> None:
    repo, source, _, release, environment = prepare_divergent_promotion_repo(
        tmp_path / "case"
    )
    assert run_git(repo, "switch", "main").returncode == 0
    assert run_git(repo, "switch", "-c", "dependency").returncode == 0
    path = "release.txt" if conflict else "dependency.txt"
    (repo / path).write_text("new dependency\n")
    assert run_git(repo, "add", ".").returncode == 0
    assert run_git(repo, "commit", "-m", "dependency update").returncode == 0
    assert run_git(repo, "switch", "main").returncode == 0
    assert (
        run_git(
            repo, "merge", "--no-ff", "dependency", "-m", "dependency merge"
        ).returncode
        == 0
    )
    shared = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    destination = "main" if route == "local" else "refs/heads/integ"
    assert run_git(repo, "push", "origin", "HEAD:" + destination).returncode == 0
    if route == "local":
        assert run_git(source, "rebase", "main").returncode == 0
    (source / "second.txt").write_text("second task commit\n")
    assert run_git(source, "add", ".").returncode == 0
    assert run_git(source, "commit", "-m", "second task commit").returncode == 0
    old_head = run_git(source, "rev-parse", "HEAD").stdout.strip()
    assert run_git(repo, "switch", "integ").returncode == 0
    if route != "local":
        from unittest.mock import Mock
        loaded = runpy.run_path(str(PROMOTE_REPOSITORY))
        handoff = Mock(return_value={"status": "shipped"})
        monkeypatch.setitem(loaded["promote"].__globals__, "_ship_after_promotion", handoff)
        args = loaded["build_parser"]().parse_args([
            "--repo-root", str(source), "--source-branch", "approved", "--ship-after-promotion",
            *(["--include-unpublished-release", shared] if route == "remote-staging" else []),
        ])
        if conflict or route == "unapproved-staging":
            with pytest.raises(loaded["PromotionError"]) as stopped:
                loaded["promote"](args)
            assert stopped.value.payload["status"] == ("merge_conflict" if conflict else "release_authority_required")
            assert run_git(repo, "rev-parse", "integ").stdout.strip() == release
            assert run_git(source, "status", "--porcelain").stdout == ""
            handoff.assert_not_called()
        else:
            result = loaded["promote"](args)
            assert shared in result["incoming_release_commits"]
            tip = run_git(repo, "rev-parse", "integ").stdout.strip()
            assert handoff.call_args.kwargs["target_commit"] == tip
            for parent in (old_head, shared, release):
                assert run_git(repo, "merge-base", "--is-ancestor", parent, tip).returncode == 0
            assert (source / "dependency.txt").read_text() == "new dependency\n"
        assert run_git(repo, "ls-remote", "origin", destination).stdout.split()[0] == shared
        return
    result = subprocess.run(
        [
            sys.executable,
            str(PROMOTE_REPOSITORY),
            "--repo-root",
            str(source),
            "--source-branch",
            "approved",
            "--no-run-operation",
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if conflict:
        assert result.returncode != 0 and "merge_conflict" in result.stderr
        assert run_git(source, "rev-parse", "HEAD").stdout.strip() == old_head
        assert run_git(repo, "rev-parse", "HEAD").stdout.strip() == release
    else:
        assert result.returncode == 0, result.stderr
        target = json.loads(result.stdout)["head"]
        assert run_git(source, "merge-base", "--is-ancestor", old_head, target).returncode == 0
        for parent in (shared, release):
            assert (
                run_git(
                    repo, "merge-base", "--is-ancestor", parent, "approved"
                ).returncode
                == 0
            )
        assert (source / "dependency.txt").read_text() == "new dependency\n"
        assert (source / "release.txt").read_text() == "release\n"
    assert run_git(source, "status", "--porcelain").stdout == ""


@pytest.mark.parametrize("case", ["success", "failure", "outside-writer", "interrupted-checkout",
                                 "metadata-only", "product-change", "install-required",
                                 "missing-contract", "invalid-contract", "unreadable-contract",
                                 "missing-result", "lost-check", "empty-scope", "alpha-package",
                                 "Codex-Desktop-App-Code", "Codex-Desktop-App-Patcher"])
def test_checks_finish_before_release_moves(tmp_path, case, monkeypatch):
    fails = case == "failure"
    repo, task, submitted, release_head, _ = prepare_divergent_promotion_repo(
        tmp_path / "checked", task_name=case,
    )
    optional_builder = None
    if case in {"metadata-only", "product-change", "install-required"}:
        (repo / "product").mkdir()
        (repo / "product/value.txt").write_text("product source")
        optional_builder = {
            "root-dir": "product", "manifest": "product/value.txt", "build-after": [],
            "actions": {
                "pre-build-checks": {"check-groups": {"source": {
                    "requires": {"tools": []}, "no-op": "Repository checks cover this product."
                }}},
                "build": {"requires": {"tools": []}, "parameters": ["build_dir"],
                          "steps": [{"run": [sys.executable, "-c", "raise AssertionError('builder was invoked')", "{build_dir}"]}]},
                "deploy": {"requires": {"tools": []}, "no-op": "No installation side effect in this case."},
            },
        }
        write_sdlc_contract(repo, deliverables={"apps": {"sample": optional_builder}})
        assert run_git(repo, "add", ".").returncode == 0
        assert run_git(repo, "commit", "-m", "declare native product build").returncode == 0
        release_head = run_git(repo, "rev-parse", "HEAD").stdout.strip()
        assert run_git(task, "merge", "--no-edit", "integ").returncode == 0
        if case == "product-change":
            (task / "product/value.txt").write_text("changed product")
        else:
            (task / ".github/ISSUE_TEMPLATE").mkdir(parents=True, exist_ok=True)
            (task / ".github/ISSUE_TEMPLATE/bug_report.yml").write_text("name: Bug\n")
    log = tmp_path / "checks.log"
    code = (
        "import json,os,pathlib,subprocess,sys\n"
        "context=json.loads(os.environ['CERATOPS_SDLC_TEST_CONTEXT'])\n"
        "assert context['trigger']=='promotion'\n"
        "assert context['branch']==subprocess.check_output(['git','branch','--show-current'],text=True).strip()\n"
        "assert context['commit']==subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip()\n"
        "if sys.argv[5]=='alpha-package':\n"
        "    import tomllib\n"
        "    assert tomllib.loads(pathlib.Path('pyproject.toml').read_text())['project']['version']=='1.2.20b1'\n"
        "root=pathlib.Path(sys.argv[1]); p=pathlib.Path(sys.argv[3])\n"
        "head=subprocess.check_output(['git','-C',str(root),'rev-parse','integ'],text=True).strip()\n"
        "if sys.argv[5]=='outside-writer' and p.exists():\n"
        "    assert subprocess.check_output(['git','-C',str(root),'log','-1','--format=%s'],text=True).strip()=='external writer'\n"
        "else:\n"
        "    assert head==sys.argv[2], 'release moved before checks'\n"
        "if sys.argv[5]=='outside-writer' and not p.exists():\n"
        "    (root/'external.md').write_text('external source change')\n"
        "    subprocess.run(['git','-C',str(root),'add','external.md'],check=True)\n"
        "    subprocess.run(['git','-C',str(root),'commit','-m','external writer'],check=True,capture_output=True)\n"
        "p.write_text((p.read_text() if p.exists() else '')+'x')\n"
        "sys.exit(int(sys.argv[4]))"
    )
    path = task / ".ceratops/sdlc/sdlc.yml"
    contract = {
        "version": 6, "kind": "ceratops-sdlc",
        "repository": {"tools": {}, "actions": {"pre-build-checks": {"check-groups": {"release-still-unchanged": {
            "requires": {"tools": []},
            "result-reusal": {"tracked-files": ["*.md"],
                              "tracked-setup-files": [".ceratops/sdlc/sdlc.yml"]},
            "steps": [{"run": [sys.executable, "-c", code, str(repo), release_head, str(log), str(int(fails)), case]}],
        }}}}}, "deliverables": {"apps": {"sample": {
            "root-dir": ".", "manifest": "README.md", "build-after": [],
            "actions": {"pre-build-checks": {"check-groups": {"source": {
                "requires": {"tools": []}, "no-op": "The repository check covers these sources."
            }}}, "deploy": {"requires": {"tools": []}, "no-op": "No installation in this check fixture."}}
        }}},
    }
    if optional_builder is not None:
        contract["deliverables"] = {"apps": {"sample": optional_builder}}
    if case == 'alpha-package':
        from tests.repository_lifecycle.test_completed_builds import (
            _worktree_build_case,
        )
        (tmp_path / 'package-fixture').mkdir()
        fixture, _ = _worktree_build_case(tmp_path / 'package-fixture')
        contract['deliverables'] = json.loads((fixture / '.ceratops/sdlc/sdlc.yml').read_text())['deliverables']
        for relative in ('src/claims.py', 'scripts/build.py', 'pyproject.toml'):
            target = task / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((fixture / relative).read_bytes())
        (task / 'pyproject.toml').write_text('[project]\nname="claims"\nversion="1.2.20a3"\n')
        with (task / '.gitignore').open('a') as stream:
            stream.write('\n.build-count\n')
    assert isinstance(contract["repository"], dict)
    if case == "empty-scope":
        contract["repository"]["actions"]["pre-build-checks"]["check-groups"] = {
            "not-needed": {"requires": {"tools": []}, "no-op": "This fixture requires no checks."}}
    if case == "missing-result":
        contract["repository"]["actions"]["pre-build-checks"]["check-groups"]["release-still-unchanged"]["result-reusal"]["command-reports-results"] = True
    path.write_text(json.dumps(contract))
    if case == "missing-contract":
        path.unlink()
    elif case == "invalid-contract":
        path.write_text("not: [valid yaml")
    assert run_git(task, "add", ".").returncode == 0
    assert run_git(task, "commit", "-m", "checks must precede release movement").returncode == 0
    selected = run_git(task, "rev-parse", "HEAD").stdout.strip()
    module = runpy.run_path(str(PROMOTE_REPOSITORY))
    args = module["build_parser"]().parse_args([
        "--repo-root", str(task), "--source-branch", "approved", *(
            ["--run-operation", "deliverables.apps.sample.actions.deploy"]
            if case == "install-required" else ["--no-run-operation"])])
    if case == "unreadable-contract":
        monkeypatch.setattr("repository_operation.load_contract", Mock(side_effect=PermissionError("contract cannot be read")))
    if case == "lost-check":
        monkeypatch.setattr("repository_operation.prepare_operations", Mock(return_value=[]))
    if case in {"missing-contract", "invalid-contract", "unreadable-contract", "missing-result", "lost-check"}:
        for _ in range(2):
            with pytest.raises(module["PromotionError"]) as error:
                module["promote"](args)
            assert ("contract" in str(error.value).lower() or "check" in str(error.value).lower()
                    or "yaml" in str(error.value).lower())
            assert run_git(repo, "rev-parse", "integ").stdout.strip() == release_head
        if case != "missing-result":
            assert not log.exists()
        return
    if case in {"product-change", "install-required"}:
        for _ in range(2):
            with pytest.raises(module["PromotionError"], match="build_dir"):
                module["promote"](args)
            assert run_git(repo, "rev-parse", "integ").stdout.strip() == release_head
        assert not log.exists()
        return
    if fails:
        with pytest.raises(module["PromotionError"]):
            module["promote"](args)
        assert run_git(repo, "rev-parse", "integ").stdout.strip() == release_head
        assert log.read_text() == "x"
        return

    result = module["promote"](args)
    assert result["status"] == "ready", result
    head = run_git(repo, "rev-parse", "integ").stdout.strip()
    assert head == run_git(task, "rev-parse", "HEAD").stdout.strip()
    assert result["submitted_commits"] == {"approved": selected}
    assert result["tested_commit"] == result["accepted_commit"] == head
    if case == 'alpha-package':
        assert (task / '.build-count').read_text() == 'x'
        assert '1.2.20b1' in (repo / 'pyproject.toml').read_text()
        assert any(build["decision"] == "built" for build in result["builds"])
    if case != "empty-scope":
        check = next(value for value in result["checks"] if value["operation"].startswith("repository."))
        assert check["check_outcome"]["status"] == "passed"
        assert check["check_outcome"]["result_id"] == check["check_result"]["result_id"]
        assert check["check_outcome"]["execution"]["finishedAt"]
    else:
        assert all(value["status"] == "no_op" for value in result["checks"])
    for ancestor in (submitted, selected, release_head):
        assert run_git(task, "merge-base", "--is-ancestor", ancestor, head).returncode == 0
    if case == "interrupted-checkout":
        (task / "extra.txt").write_text("next source file")
        assert run_git(task, "add", "extra.txt").returncode == 0
        assert run_git(task, "commit", "-m", "source unrelated to the named check").returncode == 0
        next_head = run_git(task, "rev-parse", "HEAD").stdout.strip()
        assert run_git(repo, "update-ref", "-m", "ceratops: accepted fast-forward",
                       "refs/heads/integ", next_head, head).returncode == 0
        assert not (repo / "extra.txt").exists()
        head = next_head
    again = module["promote"](args)
    assert again["status"] == "ready" and again["head"] == head
    if case == "empty-scope":
        assert not log.exists()
        assert again["check_totals"] == {"passed": 0, "reused": 0}
    else:
        assert log.read_text() == ("xx" if case == "outside-writer" else "x")
        reused = next(value for value in again["checks"] if value["operation"].startswith("repository."))
        assert reused["check_outcome"] == check["check_outcome"]
        if case == "success":
            assert result["check_totals"] == {"passed": 1, "reused": 0}
            assert again["check_totals"] == {"passed": 1, "reused": 1}
    assert run_git(repo, "status", "--porcelain").stdout == ""
    if case == "interrupted-checkout":
        assert (repo / "extra.txt").read_text() == "next source file"
