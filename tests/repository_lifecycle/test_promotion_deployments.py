from __future__ import annotations

import hashlib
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
from tests.support.repositories import run_git


@pytest.mark.parametrize("main_state", ["remote-advanced", "missing", "other-worktree", "offline"])
@pytest.mark.parametrize("initial_branch", ["parked", "integ"])
def test_existing_release_promotes_without_refreshing_main(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
    main_state: str, initial_branch: str,
) -> None:
    repo, approved_head, _log, _environment = prepare_repository_lifecycle_repo(tmp_path)
    main_head = run_git(repo, "rev-parse", "main").stdout.strip()
    assert run_git(repo, "switch", "-c", "parked", "main").returncode == 0
    task = tmp_path / "task"
    assert run_git(repo, "worktree", "add", str(task), "approved").returncode == 0
    assert run_git(repo, "branch", "integ", "main").returncode == 0
    main_worktree = tmp_path / "main-worktree"
    if main_state == "remote-advanced":
        assert run_git(repo, "push", "origin", "approved:main").returncode == 0
    elif main_state == "missing":
        assert run_git(repo, "branch", "-D", "main").returncode == 0
        assert run_git(repo, "remote", "remove", "origin").returncode == 0
    elif main_state == "other-worktree":
        assert run_git(repo, "worktree", "add", str(main_worktree), "main").returncode == 0
        (main_worktree / "README.md").write_text("unrelated main edits", encoding="utf-8")
    else:
        assert run_git(repo, "remote", "set-url", "origin", str(tmp_path / "offline.git")).returncode == 0
    assert run_git(repo, "switch", initial_branch).returncode == 0
    loaded = runpy.run_path(str(PROMOTE_REPOSITORY))
    branches = loaded["git_branches"]
    original_git = branches._git
    calls: list[tuple[str, ...]] = []

    def track_git(repo_root: pathlib.Path, *arguments: str) -> list[str]:
        calls.append(arguments)
        return original_git(repo_root, *arguments)

    monkeypatch.setattr(branches, "_git", track_git)
    args = loaded["build_parser"]().parse_args([
        "--repo-root", str(task), "--source-branch", "approved", "--no-run-operation",
    ])
    for _ in range(2):
        result = loaded["promote"](args)
        assert result["status"] == "ready"
        assert result["head"] == approved_head
        assert run_git(task, "rev-parse", "HEAD").stdout.strip() == approved_head
        assert run_git(repo, "branch", "--show-current").stdout.strip() == "integ"
        assert run_git(repo, "status", "--porcelain").stdout == ""
        if main_state == "missing":
            assert run_git(repo, "show-ref", "--verify", "refs/heads/main").returncode != 0
        else:
            assert run_git(repo, "rev-parse", "main").stdout.strip() == main_head
    assert not any(call[0] == "fetch" or call == ("switch", "main") for call in calls)
    assert not any(call[:3] == ("branch", "--force", "main") for call in calls)
    if main_state == "other-worktree":
        assert (main_worktree / "README.md").read_text(encoding="utf-8") == "unrelated main edits"


@pytest.mark.parametrize("effect", [
    "existing-switch", "existing-advance", "existing-missing-main",
    "new-fetch", "new-switch", "new-main-advance", "new-release",
    "participant-task", "participant-worktree", "participant-branch",
    "participant-later-release", "participant-ship", "participant-deploy",
])
@pytest.mark.parametrize("after", [False, True])
def test_promotion_repeats_interrupted_git_effects(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, effect: str, after: bool,
) -> None:
    repo, approved_head, _log, _environment = prepare_repository_lifecycle_repo(tmp_path)
    main_head = run_git(repo, "rev-parse", "main").stdout.strip()
    assert run_git(repo, "switch", "-c", "parked", "main").returncode == 0
    task = tmp_path / "task"
    assert run_git(repo, "worktree", "add", str(task), "approved").returncode == 0
    participant = effect.startswith("participant-")
    existing = participant or effect.startswith("existing-")
    if existing:
        assert run_git(repo, "branch", "integ", "main").returncode == 0
    if effect == "existing-missing-main":
        assert run_git(repo, "branch", "-D", "main").returncode == 0
    if effect == "new-main-advance":
        assert run_git(repo, "push", "origin", "approved:main").returncode == 0
    advance = ("update-ref", "-m", "ceratops: accepted fast-forward")
    commands = {
        "existing-switch": ("switch", "integ"),
        "existing-advance": (*advance, "refs/heads/integ", approved_head, main_head),
        "existing-missing-main": (*advance, "refs/heads/integ", approved_head, main_head),
        "new-fetch": ("fetch", "--prune", "origin"),
        "new-switch": ("switch", "main"),
        "new-main-advance": (*advance, "refs/heads/main", approved_head, main_head),
        "new-release": ("switch", "-c", "integ", "main"),
    }
    loaded = runpy.run_path(str(PROMOTE_REPOSITORY))
    branches = loaded["git_branches"]
    if participant:
        peer = tmp_path / "peer"
        assert run_git(repo, "worktree", "add", "-b", "peer", str(peer), "main").returncode == 0
        assert run_git(repo, "branch", "branch-only", "main").returncode == 0
        monkeypatch.setenv("DEPLOY_TEST_LOG", str(_log))
        inputs = hashlib.sha256(b"{}").hexdigest()
        operation = "repository.actions.pre-build-checks.check-groups.source"
        summary = {
            "schema": "ceratops-check-summary.v1", "inputGroups": {inputs: {}}, "checkGroups": {},
            "checks": [{"id": operation, "kind": "repository-check", "status": "passed",
                        "result_id": "one-pass", "check_version": "v1", "completed_ns": 1,
                        "inputGroup": inputs, "inputs_digest": inputs}],
        }
        check = Mock(return_value={
            "status": "completed", "accepted_commit": approved_head,
            "checks": [{"operation": operation}], "results": [
                {"operation": operation, "status": "completed", "check_summary": summary}],
        })
        ship = Mock(return_value={"status": "shipped"})
        monkeypatch.setitem(loaded["promote"].__globals__, "execute_build", check)
        monkeypatch.setitem(loaded["promote"].__globals__, "_ship_after_promotion", ship)
        target = {"participant-task": "approved", "participant-branch": "branch-only"}.get(effect, "peer")
        commands[effect] = (("update-ref", "refs/heads/branch-only") if target == "branch-only"
                            else (*advance, "refs/heads/" + target))
    armed = True
    original_run = branches.require_success

    def interrupt(command: list[str], **kwargs: Any) -> Any:
        nonlocal armed
        if armed and tuple(command[3:3 + len(commands[effect])]) == commands[effect]:
            armed = False
            if after:
                original_run(command, **kwargs)
            raise loaded["PromotionError"]("interrupted Git effect")
        return original_run(command, **kwargs)

    monkeypatch.setattr(branches, "require_success", interrupt)
    monkeypatch.setitem(loaded["promote"].__globals__, "require_success", interrupt)
    if participant:
        choice = ["--no-run-operation"]
        if effect == "participant-ship":
            choice = ["--ship-after-promotion"]
        elif effect == "participant-deploy":
            choice = ["--run-operation", "deliverables.apps.sample.actions.deploy"]
        invocation = ["--repo-root", str(task), "--source-branch", "approved", "--source-branch",
                      "peer", "--source-branch", "branch-only", *choice]
        with pytest.raises(loaded["PromotionError"], match="interrupted Git effect") as stopped:
            loaded["promote"](loaded["build_parser"]().parse_args(invocation))
        assert not armed and not _log.exists() and not ship.called
        accepted = run_git(repo, "rev-parse", "integ").stdout.strip()
        assert stopped.value.payload["accepted_commit"] == accepted != approved_head
        assert stopped.value.payload["branch"] == target
        assert (run_git(repo, "rev-parse", target).stdout.strip() == accepted) == after
        if effect == "participant-later-release":
            assert run_git(repo, "commit", "--allow-empty", "-m", "later acceptance").returncode == 0
        latest = run_git(repo, "rev-parse", "integ").stdout.strip()
        # A new Python invocation has only the branch selection and Git.
        retry = runpy.run_path(str(PROMOTE_REPOSITORY))
        monkeypatch.setitem(retry["promote"].__globals__, "execute_build", check)
        monkeypatch.setitem(retry["promote"].__globals__, "_ship_after_promotion", ship)
        check.side_effect = AssertionError("repeated an accepted check")
        done = retry["promote"](retry["build_parser"]().parse_args(invocation))
        assert check.call_count == 1
        assert run_git(repo, "rev-parse", "integ").stdout.strip() == latest
        assert [item["branch"] for item in done["branch_updates"]] == ["approved", "peer", "branch-only"]
        for item in done["branch_updates"]:
            assert item["after"] == accepted == run_git(repo, "rev-parse", item["branch"]).stdout.strip()
            assert item["status"] == ("already_current" if item["before"] == accepted else "updated")
        for checkout in (task, peer):
            assert run_git(checkout, "status", "--porcelain").stdout == ""
            assert (checkout / ".ceratops/check_summary.json").read_bytes() == (repo / ".ceratops/check_summary.json").read_bytes()
        if effect == "participant-ship":
            assert done["status"] == "shipped" and ship.call_count == 1
            assert ship.call_args.kwargs["target_commit"] == accepted
        else:
            assert done["resumed"] and done["accepted_commit"] == accepted
            assert done["check_totals"] == {"passed": 1, "reused": 1}
            if effect == "participant-deploy":
                assert _log.read_text() == "no-base\n"
        return
    args = loaded["build_parser"]().parse_args([
        "--repo-root", str(task), "--source-branch", "approved", "--no-run-operation",
    ])
    with pytest.raises(loaded["PromotionError"], match="interrupted Git effect"):
        loaded["promote"](args)
    assert not armed
    assert run_git(task, "branch", "--show-current").stdout.strip() == "approved"
    assert run_git(task, "rev-parse", "HEAD").stdout.strip() == approved_head
    assert run_git(task, "status", "--porcelain").stdout == ""
    if effect == "existing-missing-main":
        assert run_git(repo, "show-ref", "--verify", "refs/heads/main").returncode != 0
    else:
        assert run_git(repo, "rev-parse", "main").stdout.strip() == main_head
    release = run_git(repo, "rev-parse", "--verify", "refs/heads/integ")
    if existing:
        expected = approved_head if after and effect != "existing-switch" else main_head
        assert release.stdout.strip() == expected
    else:
        assert release.returncode != 0
    for _ in range(2):
        result = loaded["promote"](args)
        assert result["status"] == "ready"
        assert result["head"] == approved_head
        assert run_git(repo, "branch", "--show-current").stdout.strip() == "integ"
        assert run_git(repo, "status", "--porcelain").stdout == ""
        assert run_git(task, "rev-parse", "HEAD").stdout.strip() == approved_head


@pytest.mark.parametrize(
    (
        "operation_arguments",
        "declares_base_revision",
        "managed_skills",
        "declared_handoff",
        "expected_operation",
        "expected_managed_skills",
        "expected_handoff",
        "expects_base_revision",
    ),
    [
        (["--no-run-operation"], False, False, None, None, None, None, None),
        (
            ["--run-operation", "deliverables.apps.sample.actions.deploy"],
            False,
            False,
            None,
            {
                "status": "completed",
                "operation": "deliverables.apps.sample.actions.deploy",
                "steps": [1],
            },
            False,
            None,
            False,
        ),
        (
            ["--run-operation", "deliverables.apps.sample.actions.deploy"],
            False,
            True,
            None,
            {
                "status": "completed",
                "operation": "deliverables.apps.sample.actions.deploy",
                "steps": [1],
            },
            True,
            None,
            False,
        ),
        (
            ["--run-operation", "deliverables.apps.sample.actions.deploy"],
            False,
            True,
            "ceratops-skill-lifecycle/deploy",
            {
                "status": "completed",
                "operation": "deliverables.apps.sample.actions.deploy",
                "steps": [1],
                "handoff": "ceratops-skill-lifecycle/deploy",
                "handoff_inputs": {},
            },
            True,
            "ceratops-skill-lifecycle/deploy",
            False,
        ),
    ],
)
def test_promote_repository_requires_an_explicit_deployment_choice(
    tmp_path: pathlib.Path,
    operation_arguments: list[str],
    declares_base_revision: bool,
    managed_skills: bool,
    declared_handoff: str | None,
    expected_operation: dict[str, object] | None,
    expected_managed_skills: bool | None,
    expected_handoff: str | None,
    expects_base_revision: bool | None,
) -> None:
    repo, approved_head, log, environment = prepare_repository_lifecycle_repo(
        tmp_path,
        declares_base_revision=declares_base_revision,
        managed_skills=managed_skills,
        handoff=declared_handoff,
    )
    assert run_git(repo, "switch", "main").returncode == 0
    task = tmp_path / "task"
    assert run_git(repo, "worktree", "add", str(task), "approved").returncode == 0
    release_start = run_git(repo, "rev-parse", "main").stdout.strip()
    task_temp = repo.parent / "tmp" / repo.name / task.name

    promoted = subprocess.run(
        [
            sys.executable,
            str(PROMOTE_REPOSITORY),
            "--report-directory",
            str(task_temp),
            "--repo-root",
            str(task),
            "--source-branch",
            "approved",
            *operation_arguments,
        ],
        capture_output=True,
        text=True,
        check=False,
        env=environment,
    )

    if declared_handoff is not None:
        assert promoted.returncode == 1
        failure = json.loads(promoted.stderr.splitlines()[-1])
        assert failure["status"] == "handoff_required"
        assert failure["phase"] == "deployment"
        assert failure["next_command"]
        assert "operation_report" not in failure
        assert failure["completed_operations"] == []
        assert failure["pending_operations"] == [
            "deliverables.apps.sample.actions.deploy"
        ]
        assert failure["results"][0]["steps"] == [1]
        assert not failure["results"][0].get("handoff_completed")
        assert "No deterministic binding" in failure["message"]
        result = failure["promotion"]
    else:
        assert promoted.returncode == 0, promoted.stderr
        result = json.loads(promoted.stdout.splitlines()[-1])
    assert result["status"] == "ready"
    assert result["release_branch"] == "integ"
    assert result["merged_branches"] == ["approved"]
    assert result["head"] == approved_head
    assert result["release_start"] == release_start
    if expected_operation is None or declared_handoff is not None:
        assert result["operations"] is None
    else:
        operations = result["operations"]
        assert {key: operations[key] for key in (
            "status", "completed_operations", "pending_operations", "results"
        )} == {
            "status": "completed",
            "completed_operations": [expected_operation["operation"]],
            "pending_operations": [],
            "results": [{"operation": expected_operation["operation"], "status": expected_operation["status"]}],
        }
        assert "build_results" not in operations
    assert "managed_skills" not in result
    expected_handoffs = []
    if expected_handoff is not None and declared_handoff is None:
        assert expected_operation is not None
        expected_handoffs = [
            {"operation": expected_operation["operation"], "handoff": expected_handoff}
        ]
    assert result.get("handoffs", []) == expected_handoffs
    assert not (repo / ".git/ceratops/repository-lifecycle/promotions").exists()
    assert run_git(repo, "branch", "--show-current").stdout.strip() == "integ"
    assert run_git(repo, "status", "--porcelain").stdout == ""
    if expects_base_revision is None:
        assert not log.exists()
    elif expects_base_revision:
        assert log.read_text(encoding="utf-8") == f"{release_start}\n"
    else:
        assert log.read_text(encoding="utf-8") == "no-base\n"

    if declared_handoff is None:
        assert not (task_temp / "_operation-reports").exists()
    assert run_git(repo, "rev-parse", "HEAD").stdout.strip() == approved_head


def test_promote_and_deploy_does_not_inject_base_revision(
    tmp_path: pathlib.Path,
) -> None:
    repo, approved_head, log, environment = prepare_repository_lifecycle_repo(
        tmp_path,
        managed_skills=True,
    )
    assert run_git(repo, "switch", "main").returncode == 0
    task = tmp_path / "task"
    assert run_git(repo, "worktree", "add", str(task), "approved").returncode == 0
    first = subprocess.run(
        [
            sys.executable,
            str(PROMOTE_REPOSITORY),
            "--repo-root",
            str(task),
            "--source-branch",
            "approved",
            "--no-run-operation",
        ],
        capture_output=True,
        text=True,
        check=False,
        env=environment,
    )
    assert first.returncode == 0, first.stderr
    assert not log.exists()

    retained_worktree = task
    retained_file = retained_worktree / "uncommitted.txt"
    retained_file.write_text("preserve me\n", encoding="utf-8", newline="\n")

    assert (
        run_git(repo, "switch", "-c", "approved-second", "integ").returncode
        == 0
    )
    (repo / "README.md").write_text(
        "base\napproved\napproved second\n",
        encoding="utf-8",
        newline="\n",
    )
    assert run_git(repo, "add", "README.md").returncode == 0
    assert run_git(repo, "commit", "-m", "approved second change").returncode == 0
    assert run_git(repo, "switch", "integ").returncode == 0
    second_task = tmp_path / "second-task"
    assert run_git(repo, "worktree", "add", str(second_task), "approved-second").returncode == 0
    second = subprocess.run(
        [
            sys.executable,
            str(PROMOTE_REPOSITORY),
            "--repo-root",
            str(second_task),
            "--source-branch",
            "approved-second",
            "--run-operation",
            "deliverables.apps.sample.actions.deploy",
        ],
        capture_output=True,
        text=True,
        check=False,
        env=environment,
    )

    assert second.returncode == 0, second.stderr
    second_result = json.loads(second.stdout)
    assert second_result["release_start"] == approved_head
    assert "handoffs" not in second_result
    assert second_result["merged_branches"] == ["approved-second"]
    assert not (repo / ".git/ceratops/repository-lifecycle/promotions").exists()
    assert retained_file.read_text(encoding="utf-8") == "preserve me\n"
    assert log.read_text(encoding="utf-8") == "no-base\n"

    divergent = tmp_path / "divergent-promotion"
    (
        merge_repo,
        source_worktree,
        source_head,
        release_head,
        merge_environment,
    ) = prepare_divergent_promotion_repo(divergent)
    promoted = subprocess.run(
        [
            sys.executable,
            str(PROMOTE_REPOSITORY),
            "--repo-root",
            str(source_worktree),
            "--source-branch",
            "approved",
            "--no-run-operation",
        ],
        capture_output=True,
        text=True,
        check=False,
        env=merge_environment,
    )

    assert promoted.returncode == 0, promoted.stderr
    merge_result = json.loads(promoted.stdout)
    new_source_head = run_git(source_worktree, "rev-parse", "HEAD").stdout.strip()
    assert new_source_head != source_head
    assert merge_result["head"] == new_source_head
    assert run_git(source_worktree, "merge-base", "--is-ancestor", source_head, new_source_head).returncode == 0
    assert (
        run_git(
            merge_repo,
            "merge-base",
            "--is-ancestor",
            release_head,
            "approved",
        ).returncode
        == 0
    )
    assert run_git(source_worktree, "status", "--porcelain").stdout == ""
    assert (source_worktree / "release.txt").read_text(encoding="utf-8") == (
        "release\n"
    )
    assert "approved" in (source_worktree / "README.md").read_text(encoding="utf-8")


def test_promote_and_deploy_rejects_operation_created_repository_work(
    tmp_path: pathlib.Path,
) -> None:
    repo, _, _, environment = prepare_repository_lifecycle_repo(tmp_path)
    probe = repo / "deploy-probe.py"
    probe.write_text(
        "import pathlib\n"
        "pathlib.Path('generated-by-deploy.txt').write_text("
        "'untracked\\n', encoding='utf-8')\n",
        encoding="utf-8",
        newline="\n",
    )
    assert run_git(repo, "add", "deploy-probe.py").returncode == 0
    assert run_git(repo, "commit", "-m", "create deploy output").returncode == 0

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
    assert result["status"] == "error"
    assert "dirty" in result["message"].lower()
    assert "ready" in result["message"].lower()
    assert (repo / "generated-by-deploy.txt").is_file()


@pytest.mark.parametrize("caller", ["primary", "worktree", "subdirectory"])
@pytest.mark.parametrize("outcome", ["shipped", "failed", "interrupted"])
def test_composed_shipping_preserves_caller_identity_at_delegation(tmp_path, monkeypatch, caller, outcome):
    repo, _head, _log, _environment = prepare_repository_lifecycle_repo(tmp_path)
    workspace = tmp_path / "worktrees" / repo.name / "active-task"
    assert run_git(repo, "worktree", "add", "-b", "active-task", str(workspace), "approved").returncode == 0
    nested = workspace / "source-subdirectory"
    nested.mkdir()
    task = tmp_path / "tmp" / repo.name / "active-task"
    task.mkdir(parents=True)
    retained = task / "accepted-output"
    retained.write_bytes(b"accepted product and original checks")
    module = runpy.run_path(str(PROMOTE_REPOSITORY))
    requested = repo if caller == "primary" else nested if caller == "subdirectory" else workspace
    args = module["build_parser"]().parse_args([
        "--repo-root", str(requested), "--source-branch", "active-task", "--ship-after-promotion",
        "--deploy-operation", "deliverables.apps.sample.actions.deploy", "--parameter", "destination=local path",
    ])
    commit = run_git(workspace, "rev-parse", "HEAD").stdout.strip()
    original_branch = run_git(workspace, "branch", "--show-current").stdout.strip()
    owner = module["repository_ship"]
    timings: dict[str, float] = {}

    def ship(request):
        assert request.repo_root == repo
        assert request.commit == commit
        assert request.diagnostic_owner == (requested, "ship")
        assert not hasattr(request, "preserve_worktree")
        with request.deployment_timer():
            assert request.deploy_operation == ["deliverables.apps.sample.actions.deploy"]
            assert request.parameter == ["destination=local path"]
        if outcome == "failed":
            raise owner.RepositoryShipError("remote gate refused")
        if outcome == "interrupted":
            raise KeyboardInterrupt("interrupted before remote effect")
        return {"status": "shipped", "commit": commit, "synchronized_head": commit,
                "release_publication": {}, "deployment": {}, "finalization": {}}

    monkeypatch.setattr(owner, "ship_repository", ship)
    monkeypatch.chdir(requested)
    for _ in range(2):
        def call():
            return module["_ship_after_promotion"](args, repo, target_commit=commit, timings=timings)
        if outcome == "shipped":
            assert call()["status"] == "shipped"
        else:
            expected = KeyboardInterrupt if outcome == "interrupted" else module["PromotionError"]
            with pytest.raises(expected):
                call()
        assert timings["deployment"] >= 0
        assert pathlib.Path.cwd() == requested
        assert retained.read_bytes() == b"accepted product and original checks"
        assert run_git(workspace, "rev-parse", "HEAD").stdout.strip() == commit
        assert run_git(workspace, "branch", "--show-current").stdout.strip() == original_branch


def _prepare_failed_install(tmp_path, monkeypatch, *, linked=False, action="deploy"):
    """Produce the pending report through the production executor with an unavailable installer."""
    import importlib

    from tests.repository_lifecycle.test_execute_skill_actions import (
        _registered_skill_fixture,
    )
    from tests.repository_lifecycle.test_sdlc_actions import _typed_contract

    runner = importlib.import_module("repository_operation")
    command = importlib.import_module("github_pr_workflow.command")
    primary = _registered_skill_fixture(tmp_path, monkeypatch)
    contract = primary / ".ceratops/sdlc/sdlc.yml"
    data = json.loads(contract.read_bytes())
    data["version"] = 6
    skill = data["deliverables"]["skills"]["claims-catalog-invoice"]
    skill["build-after"] = []
    del skill["actions"]["deploy"]["steps"][0]["handoff"]["inputs"]["prerequisite-packages"]
    config_path = ".ceratops/sdlc/sdlc.yml"
    del skill["actions"]["pre-build-checks"]["check-groups"]["source"]["steps"][0]["handoff"]["inputs"]["prerequisite-packages"]
    data["repository"]["actions"]["pre-build-checks"]["check-groups"]["source"] = {
        "requires": {"tools": []},
        "steps": [{"run": [sys.executable, "-c",
                           "from pathlib import Path; p = Path('ran.txt'); p.write_text(p.read_text() + 'x' if p.exists() else 'x')"]}],
        "result-reusal": {"tracked-files": [config_path],
                          "tracked-setup-files": [config_path], "tracked-tools": []},
    }
    contract.write_text(json.dumps(data))
    assert run_git(primary, "commit", "-am", "Use a standalone skill installer").returncode == 0
    source = primary
    if linked:
        source = tmp_path / "worktrees" / primary.name / "installer-source"
        assert run_git(primary, "worktree", "add", "-b", "installer-source", str(source)).returncode == 0
        _typed_contract(source)  # Git omits empty fixture directories.
        del skill["actions"]["deploy"]
        contract.write_text(json.dumps(data))
        assert run_git(primary, "commit", "-am", "Change the primary checkout only").returncode == 0

    operation = "deliverables.skills.claims-catalog-invoice.actions.deploy"
    task = tmp_path / "tmp" / primary.name / source.name
    task.mkdir(parents=True)
    monkeypatch.setenv("CERATOPS_TASK_TEMP_ROOT", str(tmp_path / "tmp"))
    binding = tmp_path / "codex/skills/ceratops-skill-lifecycle/references/action-executors.json"
    registry = json.loads(binding.read_bytes())
    # The subprocess check and in-process installer share this test interpreter.
    registry["actions"]["source-validate"]["selected-skill"]["run"][0] = sys.executable
    original = json.dumps(registry).encode()
    check = runner.OperationRequest("repository.actions.pre-build-checks.check-groups.source")
    qualified = runner.execute_prepared_operations(runner.prepare_operations(source, [check]))
    assert qualified["status"] == "completed", qualified
    assert (source / "ran.txt").read_text() == "x"
    binding.unlink()
    prepared = runner.prepare_operations(source, [runner.OperationRequest(operation)])
    failed = runner.execute_prepared_operations(prepared, report_directory=task, diagnostic_owner=(source, action))
    assert failed["status"] == "handoff_required" and "no executor binding" in failed["message"]
    assert failed["pending_operations"] == [operation]
    assert not (source / "calls.jsonl").exists()
    assert command.write_operation_report(task, failed, repo_root=source, action=action) is None
    report = command.write_operation_report(task, {
        "status": "operation_failed", "operation": "deliverables.skills.previous.actions.deploy",
        "message": "Earlier deployment failed",
    }, repo_root=source, action=action)
    unrelated = command.write_operation_report(task, {
        "status": "operation_failed", "operation": "deliverables.skills.other.actions.deploy",
    }, repo_root=source, action="promote")
    assert report != unrelated
    binding.write_bytes(original)
    return runner, source, operation, report, unrelated, failed["next_command"]


@pytest.mark.parametrize("interruption", [None, "before", "after"])
def test_install_clears_deployment_failures_only(tmp_path, monkeypatch, interruption):
    runner, source, operation, report, unrelated, _ = _prepare_failed_install(tmp_path, monkeypatch)
    task = tmp_path / "tmp" / "install"
    retained = unrelated.read_bytes()
    original_unlink = pathlib.Path.unlink
    interrupted = False

    def unlink(path, *args, **kwargs):
        nonlocal interrupted
        if interruption and path == report and not interrupted:
            interrupted = True
            if interruption == "after":
                original_unlink(path, *args, **kwargs)
            raise KeyboardInterrupt("interrupted report removal")
        return original_unlink(path, *args, **kwargs)

    requests = [runner.OperationRequest(operation)]
    if interruption:
        with monkeypatch.context() as scoped:
            scoped.setattr(pathlib.Path, "unlink", unlink)
            with pytest.raises(KeyboardInterrupt):
                runner.execute_build(source, requests, report_directory=task, diagnostic_owner=(source, "deploy"))
        assert interrupted
    result = runner.execute_build(source, requests, report_directory=task, diagnostic_owner=(source, "deploy"))
    assert result["status"] == "completed", result
    assert result["results"][0]["handoff_completed"]
    assert not report.exists()
    assert unrelated.read_bytes() == retained


@pytest.mark.parametrize("linked,action", [(False, "deploy"), (True, "deploy")])
def test_install_retry_uses_its_checkout_and_reporting_scope(tmp_path, monkeypatch, linked, action):
    _, source, operation, report, unrelated, retry = _prepare_failed_install(tmp_path, monkeypatch, linked=linked, action=action)
    retained = unrelated.read_bytes()
    assert retry[retry.index("--repo-root") + 1] == str(source)
    assert retry[retry.index("--operation") + 1] == operation
    result = subprocess.run(retry, cwd=source, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    result_data = json.loads(result.stdout.splitlines()[-1])
    assert result_data["status"] == "completed", result_data
    calls = [json.loads(line) for line in (source / "calls.jsonl").read_text().splitlines()]
    assert calls == [{"mode": "skill", "skill": "claims-catalog-invoice"},
                     {"mode": None, "skill": "claims-catalog-invoice"}]
    assert (source / "ran.txt").read_text() == "x"
    assert not report.exists()
    assert unrelated.read_bytes() == retained

    assert run_git(source, "commit", "--allow-empty", "-m", "Advance the installation source").returncode == 0
    calls_before = (source / "calls.jsonl").read_bytes()
    stale = subprocess.run(retry, cwd=source, capture_output=True, text=True, check=False)
    assert stale.returncode == 1
    assert (source / "calls.jsonl").read_bytes() == calls_before
    assert unrelated.read_bytes() == retained


def test_standalone_success_cannot_clear_a_later_install_failure(tmp_path, monkeypatch):
    import importlib

    runner, source, operation, report, unrelated, _ = _prepare_failed_install(tmp_path, monkeypatch)
    prepared = runner.prepare_operations(source, [runner.OperationRequest(operation)])[0]
    step = prepared.steps[-1].handoff
    actions = importlib.import_module("execute_skill_actions")
    original = actions.execute_handoff(step["lifecycle"] + "/" + step["action"], source, inputs=step["inputs"])
    assert original["status"] == "completed"
    assert report.exists()
    retained = unrelated.read_bytes()
    task = tmp_path / "tmp" / "install"
    target = source / "calls.jsonl"
    target.unlink()
    target.mkdir()
    failed = runner.execute_build(source, [runner.OperationRequest(operation)], report_directory=task, diagnostic_owner=(source, "deploy"))
    assert failed["status"] == "operation_failed", failed
    failures = report.with_name("failures.json")
    assert failures.exists() and report.exists()
    target.rmdir()
    result = runner.execute_build(source, [runner.OperationRequest(operation)], report_directory=task, diagnostic_owner=(source, "deploy"))
    assert result["status"] == "completed", result
    assert not failures.exists() and not report.exists()
    assert unrelated.read_bytes() == retained


@pytest.mark.parametrize("deployment", ["package", "mcp"])
def test_promotion_passes_accepted_package_to_deploy(tmp_path, monkeypatch, deployment):
    """Plain Promote builds; deployment and standalone Deploy use that receipt."""
    from unittest.mock import Mock

    from tests.repository_lifecycle.support import run_operation_cli
    from tests.repository_lifecycle.test_completed_builds import (
        _worktree_build_case,
        runner,
    )
    from tests.repository_lifecycle.test_operations import INSTALLER_PROBE

    repo, _options = _worktree_build_case(tmp_path)
    assert run_git(repo, "restore", "--staged", "--worktree", "unrelated.txt").returncode == 0
    (repo / "scripts/install.py").write_text(INSTALLER_PROBE, encoding="utf-8")
    contract_path = repo / ".ceratops/sdlc/sdlc.yml"
    contract = json.loads(contract_path.read_text())
    operation = "deliverables.packages.claims.actions.deploy"
    package_actions = contract["deliverables"]["packages"]["claims"]["actions"]
    for action, parameter, expected_value in (
        (contract["repository"]["actions"]["pre-build-checks"]["check-groups"]["source"], "source_profile", "lint"),
        (package_actions["build"], "build_profile", "beta build"),
        (package_actions["post-build-checks"]["check-groups"]["contents"], "package_profile", "installed contents"),
    ):
        action.setdefault("parameters", []).append(parameter)
        action["steps"].insert(0, {"run": [sys.executable, "-c", "import sys; assert sys.argv[1] == sys.argv[2]",
                                           "{" + parameter + "}", expected_value]})
    inputs = ["artifact_receipt", "artifact_path", "installer_dependencies", "destination", "version", "tag", "target"]
    package_actions["deploy"] = {
        "requires": {"tools": []}, "parameters": inputs, "result-schema": "ceratops-deployment-result.v1",
        "steps": [{"run": [sys.executable, "scripts/install.py", *[
            "/DIR={{parameters.destination}}" if name == "destination" else "{{parameters." + name + "}}"
            for name in inputs]]}],
    }
    app_install = "deliverables.apps.viewer.actions.deploy"
    contract["deliverables"].setdefault("apps", {})["viewer"] = {
        "root-dir": "src", "manifest": "pyproject.toml",
        "build-after": ["deliverables.packages.claims"],
        "actions": {
            "pre-build-checks": {"check-groups": {
                "source": {"requires": {"tools": []}, "no-op": "The package build checks the source."}}},
            "deploy": {
                "requires": {"tools": []}, "parameters": ["artifacts", "destination"],
                "steps": [{"run": [sys.executable, "-c",
                    "import json,pathlib,sys\n"
                    "files=json.loads(sys.argv[1])\n"
                    "inputs=json.loads((pathlib.Path(sys.argv[2])/'inputs.json').read_text())\n"
                    "assert files == {'deliverables.packages.claims': [inputs['artifact_path']]}, files\n"
                    "assert pathlib.Path(inputs['artifact_path']).is_file()",
                    "{{parameters.artifacts}}", "{{parameters.destination}}"]}],
            },
        },
    }
    server = "deliverables.mcp-servers.claims-server"
    supplier = "deliverables.packages.claims"
    if deployment == "mcp":
        (repo / "server").mkdir()
        (repo / "server/mcp-server.json").write_text('{"schema":2,"module":"claims_server"}')
        (repo / "server/pyproject.toml").write_text(
            '[project]\nname="claims-server"\nversion="0.1.56"\ndependencies=["claims==1.2.19"]\n')
        contract["deliverables"]["mcp-servers"] = {"claims-server": {
            "root-dir": "server", "manifest": "server/mcp-server.json", "build-after": [supplier],
            "actions": {"pre-build-checks": {"check-groups": {"source": {"requires": {"tools": []},
                "steps": [{"run": [sys.executable, "-c",
                    "import pathlib,tomllib\n"
                    "p=tomllib.loads(pathlib.Path('server/pyproject.toml').read_text())['project']\n"
                    "assert p['version'] in ('0.1.57','0.2.0') and p['dependencies']==['claims==1.2.20']"]}]}}},
                "deploy": {"requires": {"tools": []}, "parameters": [],
                           "steps": [{"run": [sys.executable, "-c", "print('OK')"]}]}},
        }}
    contract_path.write_text(json.dumps(contract), encoding="utf-8")
    assert run_git(repo, "add", ".").returncode == 0
    assert run_git(repo, "commit", "-m", "package Install").returncode == 0
    assert run_git(repo, "branch", "integ").returncode == 0
    task = tmp_path / "task"
    assert run_git(repo, "worktree", "add", "-b", "approved", str(task)).returncode == 0
    command = [sys.executable, str(PROMOTE_REPOSITORY), "--repo-root", str(task), "--source-branch", "approved"]
    before = run_git(repo, "rev-parse", "integ").stdout.strip()
    destination = tmp_path / "installed package"
    check_parameters = ["--parameter", "source_profile=lint", "--parameter", "package_profile=installed contents"]
    build_parameters = ["--parameter", "build_profile=beta build", *check_parameters]
    parameters = [*build_parameters, "--parameter", "target=native", "--parameter", "destination=" + str(destination)]
    if deployment == "mcp":
        import tomllib

        command.extend(["--run-operation", server + ".actions.deploy", *build_parameters])
        (task / "src/claims.py").write_text("print('corrected claim totals')\n")
        assert run_git(task, "commit", "-am", "change only the wheel").returncode == 0
        for edit, bump, expected_server in (("wheel", "patch", "0.1.57"), ("server", "minor", "0.2.0")):
            if edit == "server":
                (task / "server/api.py").write_text("NEW_OPTION = True\n")
                assert run_git(task, "add", "server/api.py").returncode == 0
                assert run_git(task, "commit", "-m", "add an optional argument").returncode == 0
            before = run_git(repo, "rev-parse", "integ").stdout.strip()
            review = subprocess.run(command, capture_output=True, text=True, check=False)
            assert review.returncode == 2, review.stderr or review.stdout
            decision = json.loads(review.stdout)
            assert decision["status"] == "version_decision_required"
            questions = {row["reference"]: row for row in decision["version_decisions"]}
            answers = decision["answer_schema"]["version_choices"]
            assert questions[server]["choices"] == ["patch", "minor", "major"]
            assert set(answers[server]) == {"bump", "reason"}
            assert run_git(repo, "rev-parse", "integ").stdout.strip() == before
            if edit == "wheel":
                assert questions[server]["current_version"] == "0.1.56"
                assert questions[server]["wheel_changes"][supplier]["requirement"] == "claims==1.2.19"
                assert "corrected claim totals" in questions[server]["diff"]
                assert questions[supplier]["current_version"] == "1.2.19"
                assert not (task / ".build-count").exists()
                answers[supplier] = {"version": "1.2.20"}
            else:
                assert set(questions) == {server}
                assert questions[server]["current_version"] == "0.1.57"
                assert "NEW_OPTION" in questions[server]["diff"]
            answers[server] = {"bump": bump, "reason": "Existing clients keep the same arguments."}
            promoted = subprocess.run([*command, "--version-source-commit", decision["source_commit"],
                "--version-choices", json.dumps(answers)], capture_output=True, text=True, check=False)
            assert promoted.returncode == 0, promoted.stderr or promoted.stdout
            assert json.loads(promoted.stdout)["status"] == "ready"
            project = tomllib.loads((task / "server/pyproject.toml").read_text())["project"]
            assert (project["version"], project["dependencies"]) == (expected_server, ["claims==1.2.20"])
            assert (task / ".build-count").read_text() == "x"
        repeated = subprocess.run(command, capture_output=True, text=True, check=False)
        assert repeated.returncode == 0, (repeated.stdout, repeated.stderr)
        assert (task / ".build-count").read_text() == "x"
        return
    review = subprocess.run([*command, "--run-operation", operation, *parameters], capture_output=True, text=True, check=False)
    assert review.returncode == 2, (review.stdout, review.stderr)
    decision = json.loads(review.stdout)
    assert decision["status"] == "version_decision_required"
    assert decision["version_decisions"][0]["current_version"] == "1.2.19"
    assert run_git(repo, "rev-parse", "integ").stdout.strip() == before
    assert not (task / ".build-count").exists()
    assert "next_command" in decision
    command.extend(["--version-choices", json.dumps({"deliverables.packages.claims": {"version": "1.2.19b1"}})])
    plain = subprocess.run([*command, "--no-run-operation", "--parameter", "source_profile=lint"],
                           capture_output=True, text=True, check=False)
    assert plain.returncode == 0, plain.stderr
    assert json.loads(plain.stdout)["operations"] is None
    assert not (task / ".build-count").exists()
    (task / "src/claims.py").write_text("print('updated claims')\n", encoding="utf-8")
    assert run_git(task, "commit", "-am", "change the package source").returncode == 0
    before_build = run_git(repo, "rev-parse", "integ").stdout.strip()
    missing = subprocess.run([*command, "--no-run-operation", *check_parameters], capture_output=True, text=True, check=False)
    assert missing.returncode == 1, missing.stdout
    message = json.loads(missing.stderr)["message"]
    assert "deliverables.packages.claims.actions.build" in message and "missing build_profile" in message
    assert run_git(repo, "rev-parse", "integ").stdout.strip() == before_build
    assert not (task / ".build-count").exists()
    built = subprocess.run([*command, "--no-run-operation", *build_parameters], capture_output=True, text=True, check=False)
    assert built.returncode == 0, built.stderr
    assert json.loads(built.stdout)["operations"] is None
    assert (task / ".build-count").read_text() == "x"
    assert not destination.exists()
    both_installs = ["--run-operation", operation, "--run-operation", app_install]
    promoted = subprocess.run([*command, *both_installs, *parameters, "--parameter", "version=1.2.19b1"],
                              capture_output=True, text=True, check=False)
    assert promoted.returncode == 0, promoted.stderr
    payload = json.loads(promoted.stdout)
    assert payload["status"] == "ready"
    assert app_install in payload["operations"]["completed_operations"]
    expected = json.loads((destination / "inputs.json").read_text())
    prepared_app, = runner.prepare_operations(repo, [runner.OperationRequest(
        app_install, {"target": "native", "version": expected["version"], "destination": str(destination)})],
        artifacts={"deliverables.packages.unrelated": ["other.exe"]})
    assert prepared_app.selected_artifacts == {"deliverables.packages.claims": [expected["artifact_path"]]}
    assert expected["version"] == "1.2.19b1"
    assert (task / ".build-count").read_text() == "x"
    assert (destination / "effects").read_text() == "x"
    # Recover a deployment from an accepted promotion without an in-memory
    # version selection. Plain standalone Deploy still needs an explicit version.
    assert run_git(repo, "branch", "additional", before_build).returncode == 0
    resumed = subprocess.run([*command, "--source-branch", "additional", *both_installs, *parameters],
                             capture_output=True, text=True, check=False)
    assert resumed.returncode == 0, resumed.stderr
    assert json.loads(resumed.stdout)["resumed"]
    assert run_git(repo, "rev-parse", "additional").stdout == run_git(repo, "rev-parse", "integ").stdout
    assert json.loads((destination / "inputs.json").read_text()) == expected
    assert (task / ".build-count").read_text() == "x"
    assert (destination / "effects").read_text() == "x"
    standalone = run_operation_cli(repo, operation, parameters=(
        "tag=" + expected["tag"], "target=native", "destination=" + str(destination)))
    assert standalone.returncode == 0, standalone.stderr
    assert json.loads((destination / "inputs.json").read_text()) == expected
    assert (destination / "effects").read_text() == "x"
    assert not (repo / ".build-count").exists()
    module = runpy.run_path(str(PROMOTE_REPOSITORY))
    args = module["build_parser"]().parse_args(["--repo-root", str(task), "--source-branch", "approved",
        "--run-operation", operation, *parameters])
    with monkeypatch.context() as scoped:
        scoped.setitem(module["promote"].__globals__, "prepare_operations",
                       Mock(side_effect=runner.OperationError("Install receipt unavailable")))
        with pytest.raises(module["PromotionError"]) as error:
            module["promote"](args)
    assert error.value.payload["promotion"]["status"] == "ready"
    assert error.value.payload["phase"] == "deployment"
    assert run_git(repo, "rev-parse", "integ").stdout.strip() == error.value.payload["promotion"]["head"]
    assert (destination / "effects").read_text() == "x"
