from __future__ import annotations

import argparse
import importlib
import json
import pathlib
import runpy
import subprocess
import sys
from functools import partial
from typing import Any
from unittest.mock import Mock

import pytest

from tests.repository_lifecycle.support import (
    MANAGE_PENDING_WORK,
    PROMOTE_REPOSITORY,
    SHIP_REPOSITORY,
    load_pr_workflow_module,
    run_pending_work,
)
from tests.support.repositories import run_git, write_sdlc_contract

LOCAL = "deliverables.apps.fixture.actions.install"


def _load_ship() -> dict[str, Any]:
    """Load the callable implementation; keep parser tests at the real CLI."""
    module = importlib.reload(importlib.import_module("github_pr_workflow.ship_repository"))
    return {**runpy.run_path(str(SHIP_REPOSITORY)), **vars(module)}


def _commit(repo: pathlib.Path) -> str:
    assert run_git(repo, "add", ".").returncode == 0
    assert run_git(repo, "commit", "--allow-empty", "-m", "test state").returncode == 0
    return run_git(repo, "rev-parse", "HEAD").stdout.strip()


def _setup(
    tmp_path: pathlib.Path,
    *,
    contract: bool = True,
    head_branch: str = "release/local",
) -> tuple[Any, ...]:
    """Use real SDLC execution and Git identity, simulating only GitHub and cleanup."""

    repo = tmp_path / "repo"
    repo.mkdir()
    log = tmp_path / "order.txt"
    external_failure = tmp_path / "publication-unavailable"
    assert run_git(repo, "init", "-b", head_branch).returncode == 0
    assert run_git(repo, "config", "user.name", "Tests").returncode == 0
    assert (
        run_git(repo, "config", "user.email", "tests@example.invalid").returncode == 0
    )
    (repo / "code.txt").write_text("good", encoding="utf-8")
    for script, label in (
        ("quality-check.py", "check"),
        ("install-local.py", "deploy"),
    ):
        (repo / script).write_text(
            "import pathlib, sys\n"
            f"label = {label!r}\n"
            f"log = pathlib.Path({str(log)!r})\n"
            "with log.open('a') as out: out.write(label + '\\n')\n"
            "if label == 'check' and pathlib.Path('code.txt').read_text() != 'good':\n"
            "    print('ordinary check failure', file=sys.stderr)\n"
            "    raise SystemExit(7)\n"
            f"if label == 'deploy' and pathlib.Path({str(external_failure)!r}).exists():\n"
            "    print('installation unavailable', file=sys.stderr)\n"
            "    raise SystemExit(8)\n",
            encoding="utf-8",
        )
    if contract:
        write_sdlc_contract(
            repo,
            repository={
                "capabilities": {},
                "actions": {"pre-build-checks": {"check-groups": {'source': {
                        "requires": {"capabilities": []},
                        "steps": [{"run": [sys.executable, "quality-check.py"]}],
                    }, 'tests': {
                        "requires": {"capabilities": []},
                        "no-op": "No repository tests in this fixture.",
                    }}}, },
            },
            deliverables={
                "apps": {
                    "fixture": {
                        "root-dir": ".",
                        "manifest": "code.txt",
                        "build-after": [],
                        "actions": {"pre-build-checks": {"check-groups": {'source': {
                                "requires": {"capabilities": []},
                                "no-op": "Repository validation covers this fixture.",
                            }}}, "install": {
                                "requires": {"capabilities": []},
                                "steps": [
                                    {"run": [sys.executable, "install-local.py"]}
                                ],
                            }},
                    }
                },
            },
        )
    _commit(repo)
    loaded = _load_ship()
    original = loaded["run_command_for_json"]
    commands: list[list[str]] = []
    scope = tmp_path / "scope.json"
    state: dict[str, Any] = {
        "scope": True,
        "late_block": None,
        "remote_error": None,
        "calls": 0,
        "break_after_remote": False,
        "external_failure": external_failure,
        "target_commit_override": None,
    }

    def call_github_ship(_args, repo_root, candidate_commit):
        assert repo_root == repo
        state["github_request"] = (_args, candidate_commit)
        head = run_git(repo, "rev-parse", "HEAD").stdout.strip()
        if state["remote_error"]:
            raise loaded["RepositoryShipError"](
                state["remote_error"]["message"], state["remote_error"],
            )
        with log.open("a") as out:
            out.write("remote\n")
        state["calls"] += 1
        if state.get("synchronize_main"):
            assert candidate_commit == head
            assert run_git(repo, "switch", "main").returncode == 0
            assert run_git(repo, "merge", "--ff-only", candidate_commit).returncode == 0
        if state["break_after_remote"]:
            (repo / "code.txt").write_text("broken", encoding="utf-8")
            if state["break_after_remote"] != "dirty":
                head = _commit(repo)
        return {
            "status": "shipped" if state["calls"] == 1 else "already_shipped",
            "repository": "example/repository",
            "commit": head,
            "synchronized_head": head,
            "merge_commit": head,
            "pr": 24,
            "url": "https://example.invalid/pull/24",
        }

    def run_json(command: list[str], **kwargs: Any) -> tuple[int, dict[str, Any]]:
        assert kwargs.get("cwd") == repo
        commands.append(command)
        if state["scope"] == "real" and ("prepare" in command or state.get("synchronize_main")):
            return original(command, **kwargs)
        head = run_git(repo, "rev-parse", "HEAD").stdout.strip()
        prepared = {
            "status": "ready",
            "source_branches": ["selected"] if state["scope"] else [],
            "pending_work_scope": str(scope) if state["scope"] else "",
            "target_commit": state["target_commit_override"] or head,
        }
        if "prepare" in command:
            assert state["calls"] > 0
            if state["late_block"] == "select_cleanup":
                return 2, {"status": "pending_work", "findings": ["unfinished removal"]}
            return 0, prepared
        if "finalize" in command:
            if state["late_block"] == "post_finalize":
                return 2, {"status": "pending_work", "findings": ["advanced source"]}
            with log.open("a") as out:
                out.write("finalize\n")
            return 0, {"status": "finalized"}
        raise AssertionError(command)

    loaded["ship_repository"].__globals__["run_command_for_json"] = run_json
    loaded["ship_repository"].__globals__["_call_github_ship"] = call_github_ship
    loaded["ship_repository"].__globals__["_branch_worktree"] = lambda *args: None
    # Cleanup path eligibility itself has separate real-path coverage below.
    loaded["ship_repository"].__globals__["_require_cleanup_safe_caller"] = (
        lambda *args: None
    )
    args = loaded["build_parser"]().parse_args(
        [
            "--repo-root",
            str(repo),
            "--head-branch",
            head_branch,
            "--reusable-head",
            "--confirm-previous-commands-stopped",
            *(
                ["--deploy-operation", LOCAL]
                if contract
                else []
            ),
        ]
    )
    return repo, loaded, args, log, state, commands


@pytest.mark.parametrize(
    "metadata",
    [
        [],
        ["--title", "Complete Dev Tools catalog"],
        ["--body", "Collection policy.\n\nDeploy configuration.\n"],
        ["--title", "Caller title", "--body", "Exact description"],
        ["--body", ""],
    ],
)
def test_repository_ship_metadata_reaches_shared_pr_producer(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    metadata: list[str],
) -> None:
    repo, loaded, _, _, _, _ = _setup(tmp_path, contract=False)
    ship = load_pr_workflow_module(monkeypatch, "ship")
    args = loaded["build_parser"]().parse_args(
        ["--repo-root", str(repo), "--head-branch", "release/local", *metadata]
    )
    events: list[str] = []
    monkeypatch.setattr(ship.wait_pr_checks, "resolve_repository_name", lambda *args: "example/repository")
    monkeypatch.setattr(ship, "_resolve_commit", lambda *args: "a" * 40)
    monkeypatch.setattr(ship, "_fresh_remote_base_head", lambda *args: "b"*40)
    monkeypatch.setattr(ship.git_branches, "_is_ancestor", lambda *args: False)
    monkeypatch.setattr(ship, "require_output", lambda argv, **kwargs: "release/local" if "--show-current" in argv else "a"*40)
    monkeypatch.setattr(
        ship,
        "_enforce_actions_availability",
        lambda *args: events.append("availability"),
    )

    class ProducerReached(Exception):
        pass

    def ensure(arguments: argparse.Namespace) -> None:
        assert events == ["availability"]
        assert arguments.title == args.title
        assert arguments.body == args.body
        assert arguments.head_branch == "release/local"
        assert arguments.base_branch == "main"
        assert arguments.remote_name == "origin"
        events.append("producer")
        raise ProducerReached

    monkeypatch.setattr(ship.ensure_pr, "ensure_pr", ensure)
    with pytest.raises(ProducerReached):
        loaded["_call_github_ship"](args, repo, "a" * 40)
    assert events == ["availability", "producer"]


def test_repository_ship_rejects_release_namespace_conflict(
    tmp_path: pathlib.Path,
) -> None:
    _, loaded, args, log, state, _ = _setup(
        tmp_path,
        contract=False,
        head_branch="release",
    )
    args.head_branch = "release/local"

    with pytest.raises(
        loaded["RepositoryShipError"],
        match="refs/heads/release blocks the required release/local branch namespace",
    ):
        loaded["ship_repository"](args)
    assert state["calls"] == 0 and not log.exists()


def test_repository_ship_rejects_noncanonical_legacy_promotion_branch(
    tmp_path: pathlib.Path,
) -> None:
    repo, loaded, args, _, _, _ = _setup(tmp_path, contract=False)
    legacy_branch = "promote/local"
    assert run_git(repo, "branch", "-m", legacy_branch).returncode == 0
    args.head_branch = legacy_branch

    with pytest.raises(
        loaded["RepositoryShipError"],
        match="Head branch must be release/local",
    ):
        loaded["ship_repository"](args)


@pytest.mark.parametrize("record", ["none", "matching", "older", "divergent", "damaged"])
def test_repository_ship_uses_release_tip_and_cleans_only_shipped_promotions(tmp_path, record):
    repo, loaded, args, log, state, commands = _setup(tmp_path, contract=False)
    args.deploy_operation = None
    base = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    assert run_git(repo, "branch", "main", base).returncode == 0
    recorded = base
    if record == "divergent":
        recorded = run_git(repo, "commit-tree", "HEAD^{tree}", "-m", "separate history").stdout.strip()
    for branch in ("codex/selected", "codex/changed", "codex/dirty", "codex/unrelated"):
        assert run_git(repo, "branch", branch, recorded).returncode == 0
    manager = runpy.run_path(str(MANAGE_PENDING_WORK))
    path = manager["_scope_path"](repo, "release/local")
    if record != "none":
        if record == "divergent":
            assert run_git(repo, "update-ref", "refs/heads/release/local", recorded, base).returncode == 0
        manager["record_scope"](repo, target_branch="release/local", target_commit=recorded,
                                source_branches=["codex/selected", "codex/changed", "codex/dirty"])
        if record == "divergent":
            assert run_git(repo, "update-ref", "refs/heads/release/local", base, recorded).returncode == 0
    dirty = tmp_path / "worktrees" / repo.name / "dirty"
    assert run_git(repo, "worktree", "add", str(dirty), "codex/dirty").returncode == 0
    (dirty / "unfinished.txt").write_text("keep my work", encoding="utf-8")
    later = run_git(repo, "commit-tree", "HEAD^{tree}", "-p", recorded, "-m", "new work").stdout.strip()
    assert run_git(repo, "update-ref", "refs/heads/codex/changed", later, recorded).returncode == 0
    if record != "matching":
        (repo / "README.md").write_text("direct release edit", encoding="utf-8")
        _commit(repo)
    if record == "damaged":
        path.write_text("{", encoding="utf-8")
    target = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    original = path.read_bytes() if path.exists() else None
    state.update(scope="real", synchronize_main=True)
    for _ in range(2):
        if record == "damaged":
            with pytest.raises(loaded["RepositoryShipError"]) as failure:
                loaded["ship_repository"](args)
            assert failure.value.payload["remote_mutation"] and failure.value.payload["phase"] == "finalization"
        else:
            result = loaded["ship_repository"](args)
            assert result["commit"] == target and result["status"] in {"shipped", "already_shipped"}
        assert state["github_request"][1] == target
        assert run_git(repo, "rev-parse", "main").stdout.strip() == target
        args.commit = target  # Exact post-merge retry from the synchronized checkout.
    assert log.read_text().splitlines() == ["remote", "remote"]
    assert commands and all("check" not in command for command in commands)
    included = record in {"older", "matching"}
    assert (run_git(repo, "show-ref", "--verify", "--quiet", "refs/heads/codex/selected").returncode == 0) != included
    assert run_git(repo, "rev-parse", "codex/changed").stdout.strip() == later
    assert run_git(repo, "rev-parse", "codex/unrelated").stdout.strip() == recorded
    assert (dirty / "unfinished.txt").read_text() == "keep my work"
    if record in {"divergent", "damaged"}:
        assert path.read_bytes() == original
    else:
        assert not path.exists()


def test_repository_ship_deploy_failure_preserves_merge_and_cleanup_scope(
    tmp_path: pathlib.Path,
) -> None:
    repo, loaded, args, log, state, _ = _setup(tmp_path)
    state["external_failure"].touch()
    args.report_directory = repo.parent / "tmp" / repo.name / repo.name
    timed_phase = runpy.run_path(str(PROMOTE_REPOSITORY))["_timed_phase"]
    timings: dict[str, float] = {}
    args.deployment_timer = partial(timed_phase, timings, "deployment")
    with pytest.raises(loaded["RepositoryShipError"]) as failure:
        loaded["ship_repository"](args)
    payload = failure.value.payload
    assert payload["phase"] == "deployment"
    assert timings["deployment"] >= 0
    report = pathlib.Path(payload["operation_report"])
    assert report.name == "failures.json" and list(report.parent.iterdir()) == [report]
    details = json.loads(report.read_bytes())
    assert set(details["unresolved_operations"]) == set(payload["pending_operations"])
    assert any("installation unavailable" in json.dumps(failure) for failure in details["failures"].values())
    assert payload["remote_mutation"] is True
    assert "check" not in log.read_text() and "finalize" not in log.read_text()
    assert pathlib.Path(payload["resume_action"]["cwd"]) == repo
    state["external_failure"].unlink()
    result = loaded["ship_repository"](args)
    assert result["status"] == "already_shipped"
    assert log.read_text().splitlines()[-2:] == ["deploy", "finalize"]
    assert timings["deployment"] >= 0 and not report.parent.parent.exists()


def test_synchronized_dirty_state_preserves_remote_recovery(
    tmp_path: pathlib.Path,
) -> None:
    repo, loaded, args, log, state, _ = _setup(tmp_path)
    state["break_after_remote"] = "dirty"
    with pytest.raises(loaded["RepositoryShipError"]) as failure:
        loaded["ship_repository"](args)
    payload = failure.value.payload
    assert payload["status"] == "state_changed"
    assert payload["remote_mutation"] is True
    assert payload["phase"] == "deployment"
    assert pathlib.Path(payload["resume_action"]["cwd"]) == repo
    assert log.read_text().splitlines() == ["remote"]


@pytest.mark.parametrize("late_phase", ["select_cleanup", "post_finalize"])
def test_repository_ship_late_pending_work_reports_remote_mutation(
    tmp_path: pathlib.Path,
    late_phase: str,
) -> None:
    repo, loaded, args, log, state, _ = _setup(tmp_path)
    state["scope"] = True
    state["late_block"] = late_phase
    result = loaded["ship_repository"](args)
    assert result["status"] == "pending_work"
    assert result["remote_mutation"] is True
    assert result["remaining"] == "finalization"
    assert result["resume_action"]["argv"][:2] == [sys.executable, str(SHIP_REPOSITORY)]
    assert log.read_text().splitlines() == ["remote", "deploy"]
    assert loaded["_operation_checkpoint_directory"](repo).is_dir()
    state["late_block"] = None
    resumed = loaded["ship_repository"](args)
    assert resumed["status"] == "already_shipped"
    assert log.read_text().splitlines().count("deploy") == 1
    assert not list(loaded["_operation_checkpoint_directory"](repo).glob("*.json"))


@pytest.mark.parametrize("capture_receipt", [False, True])
def test_repository_ship_checkpoints_each_operation_before_the_next(
    tmp_path: pathlib.Path, capture_receipt: bool,
) -> None:
    repo, loaded, args, log, _state, _ = _setup(tmp_path)
    receipt = {"schema": "test.operation-receipt.v1", "status": "OK", "kind": "deploy"}
    if capture_receipt:
        with (repo / "install-local.py").open("a", encoding="utf-8") as stream:
            stream.write(f"print({json.dumps(receipt)!r})\n")
        _commit(repo)
    expected_results = [{"step": 1, "result": receipt}] if capture_receipt else []
    args.deploy_operation = [LOCAL, LOCAL]
    original = loaded["execute_prepared_operations"]
    count = 0

    def execute(prepared: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal count
        count += 1
        if count == 2:
            records = [json.loads(path.read_text())
                       for path in loaded["_operation_checkpoint_directory"](repo).glob("*.json")]
            assert len(records) == 1 and records[0]["position"] == 1
            assert records[0]["result"].get("step_results", []) == expected_results
            raise RuntimeError("interrupted between operations")
        return original(prepared, **kwargs)

    namespace = loaded["_checkpointed_operation_batch"].__globals__
    namespace["execute_prepared_operations"] = execute
    try:
        with pytest.raises(RuntimeError, match="interrupted"):
            loaded["ship_repository"](args)
    finally:
        namespace["execute_prepared_operations"] = original
    assert log.read_text().splitlines().count("deploy") == 1
    resumed = loaded["ship_repository"](args)
    assert resumed["status"] == "already_shipped"
    assert log.read_text().splitlines().count("deploy") == 2
    for operation in resumed["deployment"]["results"]:
        assert operation.get("step_results", []) == expected_results


def test_repository_ship_rejects_malformed_deployment_checkpoint(
    tmp_path: pathlib.Path,
) -> None:
    _, loaded, _, _, _, _ = _setup(tmp_path)
    path = tmp_path / "checkpoint.json"
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(loaded["RepositoryShipError"], match="invalid structure"):
        loaded["_read_operation_checkpoint"](
            path, {"version": 2, "phase": "deployment"}
        )


def test_repository_ship_rejects_noncanonical_release_branch_before_remote_process(
    tmp_path: pathlib.Path,
) -> None:
    _, loaded, args, log, state, _ = _setup(tmp_path)
    args.head_branch = "release/task"
    with pytest.raises(
        loaded["RepositoryShipError"], match="Head branch must be release/local"
    ):
        loaded["ship_repository"](args)
    assert state["calls"] == 0 and not log.exists()


def test_remote_gate_failure_remains_a_terminal_external_blocker(
    tmp_path: pathlib.Path,
) -> None:
    _, loaded, args, log, state, _ = _setup(tmp_path)
    blocker = {
        "status": "blocked",
        "message": "Code review needs authorization",
        "phase": "gates",
    }
    state["remote_error"] = blocker
    with pytest.raises(loaded["RepositoryShipError"]) as failure:
        loaded["ship_repository"](args)
    assert failure.value.payload == blocker
    assert not log.exists()


def test_repository_ship_finalization_runs_outside_selected_worktree(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded = _load_ship()
    repo = tmp_path / "repo"
    repo.mkdir()
    command = ["python", "manage-pending-work.py", "finalize"]
    events: list[tuple[str, object]] = []
    original_directory = pathlib.Path.cwd().resolve()

    def change_directory(path: pathlib.Path) -> None:
        events.append(("chdir", path))

    def run_json(
        child_command: list[str], *, cwd: pathlib.Path
    ) -> tuple[int, dict[str, Any]]:
        events.append(("run", (child_command, cwd)))
        return 0, {"status": "finalized"}

    monkeypatch.setattr(loaded["os"], "chdir", change_directory)
    loaded["_run_finalization"].__globals__["run_command_for_json"] = run_json

    result = loaded["_run_finalization"](command, repo_root=repo)

    assert result == (0, {"status": "finalized"})
    assert events == [
        ("chdir", repo),
        ("run", (command, repo)),
        ("chdir", original_directory),
    ]


def test_repository_ship_reports_pinned_cleanup_after_remote_merge(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded = _load_ship()
    repo = tmp_path / "repo"
    selected = tmp_path / "worktrees" / "repo" / "thread"
    selected.mkdir(parents=True)
    repo.mkdir()
    assert run_git(repo, "init").returncode == 0
    scope = tmp_path / "scope.json"
    scope.write_text(
        json.dumps(
            {
                "version": 2,
                "target_branch": "release/local",
                "target_commit": "a" * 40,
                "sources": [
                    {
                        "branch": "selected",
                        "commit": "a" * 40,
                        "state": "retained",
                    }
                ],
            }
        ),
        encoding="utf-8",
        newline="\n",
    )
    child_calls: list[list[str]] = []
    selected_path = {"value": selected}

    def branch_worktree(repo_root: pathlib.Path, branch: str) -> pathlib.Path:
        assert repo_root == repo
        assert branch == "selected"
        return selected_path["value"]

    def run_json(
        command: list[str], *, cwd: pathlib.Path
    ) -> tuple[int, dict[str, Any]]:
        assert cwd == repo
        child_calls.append(command)
        return 0, {
            "status": "ready",
            "source_branches": ["selected"],
            "pending_work_scope": str(scope),
        }

    ship_repository = loaded["ship_repository"]
    ship_repository.__globals__["_branch_worktree"] = branch_worktree
    ship_repository.__globals__["run_command_for_json"] = run_json
    ship_repository.__globals__["_local_branch_exists"] = lambda *_args: False
    ship_repository.__globals__["_prepare_operation_batch"] = lambda *args, **kwargs: (
        None
    )
    monkeypatch.chdir(selected)
    remote = Mock(return_value={"status": "shipped", "commit": "a" * 40, "synchronized_head": "a" * 40})
    ship_repository.__globals__["_call_github_ship"] = remote

    with pytest.raises(
        loaded["RepositoryShipError"],
        match="outside selected worktree",
    ):
        ship_repository(
            argparse.Namespace(
                repo_root=repo,
                repo="example/repository",
                head_branch="release/local",
                base_branch="main",
                remote_name="origin",
                commit="a" * 40,
                title=None,
                body=None,
                merge_method="merge",
                delete_branch=False,
                reusable_head=True,
                sdlc_contract=pathlib.Path(".ceratops/sdlc/sdlc.yml"),
                deploy_operation=None,
                ci_wait_seconds=1,
                review_wait_seconds=1,
                interval_seconds=1,
            )
        )

    assert remote.call_count == 1
    assert len(child_calls) == 1
    assert "prepare" in child_calls[0]

    preserved = tmp_path / "custom" / "repo" / "thread"
    preserved.mkdir(parents=True)
    selected_path["value"] = preserved
    monkeypatch.chdir(preserved)
    loaded["_require_cleanup_safe_caller"](
        repo,
        scope,
        [
            {
                "branch": "selected",
                "path": str(preserved.resolve()),
                "reason": "resolved parent chain has no 'worktrees' directory",
            }
        ],
    )


@pytest.mark.parametrize("caller_suffix", ["", "scripts", "scripts/nested"])
def test_repository_ship_rejects_runtime_directory_caller(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    caller_suffix: str,
) -> None:
    loaded = _load_ship()
    repo = tmp_path / "repo"
    runtime = tmp_path / "installed-skill"
    caller = runtime / caller_suffix
    repo.mkdir()
    caller.mkdir(parents=True)
    ship_repository = loaded["ship_repository"]
    monkeypatch.setitem(ship_repository.__globals__, "SCRIPT_ROOT", runtime / "scripts")

    def unexpected_run(*_args: object, **_kwargs: object) -> None:
        pytest.fail("An unsafe caller must be rejected before any lifecycle child")

    monkeypatch.setitem(ship_repository.__globals__, "run_command_for_json", unexpected_run)
    monkeypatch.chdir(caller)
    args = loaded["build_parser"]().parse_args(
        ["--repo-root", str(repo), "--head-branch", "release/local"]
    )
    with pytest.raises(
        loaded["RepositoryShipError"], match="from the target repository directory"
    ) as captured:
        ship_repository(args)
    assert str(repo) in str(captured.value)
    assert list(repo.iterdir()) == []


def _publish_pr_setup(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, ...]:
    """Exercise real Git preparation/push, replacing only remote GitHub responses."""

    module = load_pr_workflow_module(monkeypatch, "ensure_pr")
    repo, remote = tmp_path / "repo", tmp_path / "remote.git"
    repo.mkdir()
    remote.mkdir()
    assert run_git(repo, "init", "-b", "main").returncode == 0
    assert run_git(remote, "init", "--bare", "-b", "main").returncode == 0
    for key, value in (
        ("user.name", "Tests"),
        ("user.email", "tests@example.invalid"),
        ("core.autocrlf", "false"),
    ):
        assert run_git(repo, "config", key, value).returncode == 0
    (repo / "code.txt").write_text("before\n", encoding="utf-8")
    (repo / "removed.txt").write_text("old\n", encoding="utf-8")
    _commit(repo)
    assert run_git(repo, "remote", "add", "origin", str(remote)).returncode == 0
    assert run_git(repo, "push", "origin", "main", "HEAD:refs/heads/release/local").returncode == 0
    args = module.build_parser().parse_args(
        [
            "--repo-root",
            str(repo),
            "--head-branch",
            "codex/publish",
            "--base-branch",
            "release/local",
            "--prepare",
            "--path",
            "code.txt",
            "--commit-message",
            "Publish selected change",
            "--draft",
        ]
    )
    state: dict[str, Any] = {
        "commands": [],
        "api": [],
        "pr": None,
        "creates": 0,
        "fail": None,
        "urls": {},
        "repo": "example/repository",
        "push_repo": "example/repository",
        "extra_records": [],
    }
    original = module.require_output

    def pr_record() -> dict[str, Any]:
        assert state["pr"] is not None
        head = run_git(remote, "rev-parse", f"refs/heads/{args.head_branch}")
        assert head.returncode == 0
        return {
            "number": 24,
            "url": "https://github.com/example/repository/pull/24",
            "headRefOid": state.get("head_override", head.stdout.strip()),
            "changedFiles": 1,
            "state": state.get("pr_state", "OPEN"),
            "isDraft": state["pr"]["draft"],
            "statusCheckRollup": [],
        }

    def create(metadata: dict[str, Any]) -> None:
        if state["fail"] == "create":
            raise module.EnsurePrError("simulated PR creation failure")
        state["pr"] = metadata
        state["creates"] += 1
        if state["fail"] == "create-after-write":
            raise module.EnsurePrError("simulated lost response after PR creation")

    def output(command: list[str], *, cwd: pathlib.Path) -> str:
        state["commands"].append(command)
        if command[0] == "git":
            git_args = command[3:]
            if git_args[:2] == ["remote", "get-url"] and state["urls"]:
                return state["urls"][git_args[-1]]
            if git_args[0] in {"commit", "push"} and state["fail"] == git_args[0]:
                raise module.CommandError("simulated " + git_args[0] + " failure")
        if command[:3] == ["gh", "auth", "status"]:
            if state["fail"] == "auth":
                raise module.CommandError("simulated authentication failure")
            return ""
        if command[:3] == ["gh", "pr", "list"]:
            return json.dumps([pr_record()] if state["pr"] else [])
        if command[:3] == ["gh", "pr", "view"]:
            return json.dumps(pr_record())
        if command[:3] in (["gh", "pr", "create"], ["gh", "pr", "edit"]):
            metadata = {}
            if "--title" in command:
                metadata["title"] = command[command.index("--title") + 1]
            if "--body-file" in command:
                metadata["body"] = pathlib.Path(
                    command[command.index("--body-file") + 1]
                ).read_text(encoding="utf-8")
            if command[2] == "create":
                create({**metadata, "draft": "--draft" in command})
            else:
                state["pr"].update(metadata)
            return ""
        assert command[0] != "gh", command
        return original(command, cwd=cwd)

    def api(
        method: str, endpoint: str, body: Any = None, **kwargs: Any
    ) -> argparse.Namespace:
        state["api"].append((method, endpoint, body))
        if method == "POST":
            create(body)
            data: Any = {"number": 24}
        elif "/pulls?" in endpoint:
            data = list(state["extra_records"])
            if state["pr"]:
                data.append(
                    {
                        "number": 24,
                        "head": {
                            "ref": args.head_branch,
                            "repo": {"full_name": state["push_repo"]},
                        },
                        "base": {
                            "ref": args.base_branch,
                            "repo": {"full_name": state["repo"]},
                        },
                    }
                )
        else:
            data = {"full_name": state["repo"]}
        return argparse.Namespace(ok=True, data=data, message=None)

    monkeypatch.setattr(module, "require_output", output)
    monkeypatch.setattr(
        module, "require_success", lambda command, **kwargs: output(command, **kwargs)
    )
    monkeypatch.setattr(module, "run_gh_api", api)
    monkeypatch.setattr(module.time, "sleep", lambda seconds: None)
    return module, args, repo, remote, state


def test_publish_pr_prepares_literal_files_validates_and_reuses_draft(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, args, repo, remote, state = _publish_pr_setup(tmp_path, monkeypatch)
    (repo / "code.txt").write_text("after\n", encoding="utf-8")
    (repo / "removed.txt").rename(repo / " [new].txt")
    args.path += ["removed.txt", " [new].txt"]
    args.title, args.body = "Selected change", "Why it matters.\n\nChecked locally.\n"
    args.check_command = [
        [
            sys.executable,
            "-c",
            "from pathlib import Path; assert Path('code.txt').read_text() == 'after\\n'",
        ]
    ]
    result = module.ensure_pr(args)
    head = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    assert (
        result["status"] == "pr_ready"
        and result["head"] == head
        and result["draft"] is True
    )
    assert run_git(remote, "rev-parse", args.head_branch).stdout.strip() == head
    assert run_git(repo, "status", "--porcelain").stdout == ""
    assert run_git(repo, "rev-list", "--count", "main..HEAD").stdout.strip() == "1"
    assert state["pr"] == {"title": args.title, "body": args.body, "draft": True}
    check = next(
        i
        for i, command in enumerate(state["commands"])
        if command == args.check_command[0]
    )
    push = next(
        i for i, command in enumerate(state["commands"]) if command[3:4] == ["push"]
    )
    assert check < push
    args.title = args.body = None
    # Retrying with the original deleted filename must not create another commit.
    assert module.ensure_pr(args)["head"] == head
    assert state["creates"] == 1
    assert run_git(repo, "rev-list", "--count", "main..HEAD").stdout.strip() == "1"


@pytest.mark.parametrize(
    "kind",
    [
        "dirty",
        "staged",
        "unknown",
        "directory",
        "escape",
        "ignored",
        "message",
        "base",
        "detached",
        "operation",
        "existing",
        "auth",
    ],
)
def test_publish_pr_rejects_unsafe_preparation_before_local_writes(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    module, args, repo, remote, state = _publish_pr_setup(tmp_path, monkeypatch)
    (repo / "code.txt").write_text("after\n", encoding="utf-8")
    if kind in {"dirty", "staged"}:
        (repo / "unrelated.txt").write_text("keep", encoding="utf-8")
        if kind == "staged":
            assert run_git(repo, "add", "unrelated.txt").returncode == 0
    elif kind == "unknown":
        args.path.append("missing.txt")
    elif kind == "directory":
        args.path = ["."]
    elif kind == "escape":
        args.path.append("../outside.txt")
    elif kind == "ignored":
        (repo / ".git" / "info" / "exclude").write_text(
            "ignored.txt\n", encoding="utf-8"
        )
        (repo / "ignored.txt").write_text("keep", encoding="utf-8")
        args.path.append("ignored.txt")
    elif kind == "message":
        args.commit_message = " "
    elif kind == "base":
        args.head_branch = args.base_branch
    elif kind == "detached":
        assert run_git(repo, "checkout", "--detach").returncode == 0
    elif kind == "operation":
        (repo / ".git" / "CHERRY_PICK_HEAD").write_text(
            run_git(repo, "rev-parse", "HEAD").stdout, encoding="utf-8"
        )
    elif kind == "existing":
        assert run_git(repo, "branch", args.head_branch).returncode == 0
    elif kind == "auth":
        state["fail"] = "auth"
    before = [
        run_git(repo, *command).stdout
        for command in (
            ("rev-parse", "HEAD"),
            ("branch", "--show-current"),
            ("status", "--porcelain"),
            ("diff", "--cached"),
        )
    ]
    with pytest.raises((module.EnsurePrError, module.CommandError)):
        module.ensure_pr(args)
    after = [
        run_git(repo, *command).stdout
        for command in (
            ("rev-parse", "HEAD"),
            ("branch", "--show-current"),
            ("status", "--porcelain"),
            ("diff", "--cached"),
        )
    ]
    assert before == after
    assert (
        run_git(
            remote, "show-ref", "--verify", f"refs/heads/{args.head_branch}"
        ).returncode
        != 0
        or kind == "base"
    )
    assert not any(
        command[3:4] in (["switch"], ["commit"], ["push"])
        for command in state["commands"]
    )
    assert state["creates"] == 0


@pytest.mark.parametrize(
    "failure,phase",
    [
        ("commit", "preparation_pending"),
        ("validation", "prepared"),
        ("push", "validated"),
        ("create", "pushed"),
        ("create-after-write", "pushed"),
    ],
)
def test_publish_pr_failure_retains_work_and_retry_does_not_duplicate(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    phase: str,
) -> None:
    module, args, repo, remote, state = _publish_pr_setup(tmp_path, monkeypatch)
    (repo / "code.txt").write_text("after\n", encoding="utf-8")
    state["fail"] = failure
    if failure == "validation":
        args.check_command = [[sys.executable, "-c", "raise SystemExit(7)"]]
    with pytest.raises((module.EnsurePrError, module.CommandError)):
        module.ensure_pr(args)
    assert args.publication_phase == phase
    assert (repo / "code.txt").read_text() == "after\n"
    assert run_git(repo, "branch", "--show-current").stdout.strip() == args.head_branch
    if failure == "commit":
        assert (
            run_git(repo, "diff", "--cached", "--name-only").stdout.strip()
            == "code.txt"
        )
        assert run_git(repo, "rev-list", "--count", "main..HEAD").stdout.strip() == "0"
    else:
        assert run_git(repo, "rev-list", "--count", "main..HEAD").stdout.strip() == "1"
    if failure in {"commit", "validation", "push"}:
        assert (
            run_git(
                remote, "show-ref", "--verify", f"refs/heads/{args.head_branch}"
            ).returncode
            != 0
        )
    state["fail"] = None
    args.check_command = []
    args.confirm_previous_commands_stopped = True
    assert module.ensure_pr(args)["status"] == "pr_ready"
    assert run_git(repo, "rev-list", "--count", "main..HEAD").stdout.strip() == "1"
    assert state["creates"] == 1


@pytest.mark.parametrize("mutation", ["worktree", "head", "branch"])
def test_publish_pr_validation_drift_blocks_push(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    module, args, repo, remote, _ = _publish_pr_setup(tmp_path, monkeypatch)
    (repo / "code.txt").write_text("after\n", encoding="utf-8")
    args.check_command = {
        "worktree": [
            [
                sys.executable,
                "-c",
                "from pathlib import Path; Path('code.txt').write_text('drift')",
            ]
        ],
        "head": [["git", "commit", "--allow-empty", "-m", "Drift"]],
        "branch": [["git", "switch", "-c", "other"]],
    }[mutation]
    with pytest.raises(module.EnsurePrError, match="Validation changed"):
        module.ensure_pr(args)
    assert (
        run_git(
            remote, "show-ref", "--verify", f"refs/heads/{args.head_branch}"
        ).returncode
        != 0
    )


@pytest.mark.parametrize("fork", [False, True])
def test_publish_pr_explicit_target_and_organization_fork_identity(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    fork: bool,
) -> None:
    module, args, repo, remote, state = _publish_pr_setup(tmp_path, monkeypatch)
    (repo / "code.txt").write_text("after\n", encoding="utf-8")
    args.repo = state["repo"]
    state["urls"] = {"origin": "git@github.com:example/repository.git"}
    if fork:
        assert run_git(repo, "remote", "add", "upstream", str(remote)).returncode == 0
        args.base_remote = "upstream"
        state["push_repo"] = "example/fork"
        state["urls"] = {
            "origin": "https://github.com/example/fork.git",
            "upstream": "git@github.com:example/repository.git",
        }
        state["extra_records"] = [
            {
                "number": 19,
                "head": {
                    "ref": args.head_branch,
                    "repo": {"full_name": "example/other-fork"},
                },
                "base": {"ref": args.base_branch, "repo": {"full_name": args.repo}},
            }
        ]
    result = module.ensure_pr(args)
    assert result["status"] == "pr_ready"
    post = next(call for call in state["api"] if call[0] == "POST")
    assert post[1] == "/repos/example/repository/pulls"
    assert post[2]["head"] == "example:codex/publish" and post[2]["draft"] is True
    assert post[2].get("head_repo") == ("fork" if fork else None)
    assert module.ensure_pr(args)["head"] == result["head"]
    assert state["creates"] == 1
    assert all(
        "--repo" in command
        for command in state["commands"]
        if command[:3] == ["gh", "pr", "view"]
    )


def test_publish_pr_target_mismatch_blocks_before_preparation(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, args, repo, _, state = _publish_pr_setup(tmp_path, monkeypatch)
    (repo / "code.txt").write_text("after\n", encoding="utf-8")
    args.repo = "expected/repository"
    state["urls"] = {"origin": "https://github.com/wrong/repository.git"}
    with pytest.raises(module.EnsurePrError, match="base remote does not match"):
        module.ensure_pr(args)
    assert run_git(repo, "branch", "--show-current").stdout.strip() == "main"
    assert state["api"] == [] and state["creates"] == 0


def test_publish_pr_existing_ready_pr_is_not_downgraded_or_rewritten(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, args, repo, _, state = _publish_pr_setup(tmp_path, monkeypatch)
    (repo / "code.txt").write_text("after\n", encoding="utf-8")
    state["pr"] = {"draft": False, "title": "Keep title", "body": "Keep body"}
    result = module.ensure_pr(args)
    assert result["draft"] is False and state["creates"] == 0
    assert state["pr"] == {"draft": False, "title": "Keep title", "body": "Keep body"}


def test_publish_pr_head_readback_failure_reports_retained_push(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module, args, repo, remote, state = _publish_pr_setup(tmp_path, monkeypatch)
    (repo / "code.txt").write_text("after\n", encoding="utf-8")
    state["head_override"] = "0" * 40
    assert (
        module.main(
            [
                "--repo-root",
                str(repo),
                "--head-branch",
                args.head_branch,
                "--base-branch",
                args.base_branch,
                "--prepare",
                "--path",
                "code.txt",
                "--commit-message",
                "Change",
                "--draft",
            ]
        )
        == 1
    )
    result = json.loads(capsys.readouterr().err)
    assert result["status"] == "error" and result["phase"] == "pushed"
    assert (
        result["head"] == run_git(remote, "rev-parse", args.head_branch).stdout.strip()
    )
    assert state["creates"] == 1


@pytest.mark.parametrize("value", ["not-json", "[]", '[""]', '["git", 2]', "{}"])
def test_publish_pr_validation_requires_shell_free_argv(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
) -> None:
    module = load_pr_workflow_module(monkeypatch, "ensure_pr")
    with pytest.raises(argparse.ArgumentTypeError):
        module._check_argv(value)
    assert module._check_argv('["python", "check.py", "two words"]') == [
        "python",
        "check.py",
        "two words",
    ]


def test_publish_pr_preparation_flags_are_opt_in(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, args, repo, _, state = _publish_pr_setup(tmp_path, monkeypatch)
    args.prepare = False
    with pytest.raises(module.EnsurePrError, match="require --prepare"):
        module.ensure_pr(args)
    assert run_git(repo, "branch", "--show-current").stdout.strip() == "main"
    assert state["creates"] == 0


def test_repository_ship_preserves_the_promoted_summary(tmp_path: pathlib.Path) -> None:
    from sdlc_results import REPOSITORY_CHECK_SUMMARY_PATH, commit_check_summary

    repo, loaded, args, log, state, _ = _setup(tmp_path)
    source = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    summary = {"schema": "ceratops-check-summary.v1", "checks": [], "inputGroups": {}, "checkGroups": {}}
    target = commit_check_summary(repo, source, summary, message="Record promotion check results")
    assert run_git(repo, "merge", "--ff-only", target).returncode == 0
    assert run_git(repo, "branch", "selected", target).returncode == 0
    recorded = run_pending_work(repo, "record", "--target-branch", "release/local",
                                "--target-commit", target, "--source-branch", "selected")
    assert recorded.returncode == 0, recorded.stderr
    state["scope"] = "real"
    for _ in range(2):
        assert loaded["ship_repository"](args)["commit"] == target
        assert json.loads((repo / REPOSITORY_CHECK_SUMMARY_PATH).read_bytes()) == summary
        assert state["github_request"][1] == target
    assert "check" not in log.read_text()


def _saved_stage_fixture(
    root: pathlib.Path,
    repository_name: str = "stage repository",
) -> tuple[pathlib.Path, str]:
    """Use real subprocesses and Git identities without any remote or app effects."""
    repo = root / repository_name
    (repo / ".ceratops/sdlc").mkdir(parents=True)
    (repo / ".gitignore").write_text("_ship-output/\n", encoding="utf-8")
    (repo / "probe.py").write_text(
        "import pathlib,sys\n"
        "root=pathlib.Path('_ship-output'); root.mkdir(exist_ok=True)\n"
        "with (root/'events').open('a') as stream: stream.write(sys.argv[1]+'\\n')\n"
        "raise SystemExit(7 if sys.argv[1]=='tests' and (root/'fail').exists() else 0)\n",
        encoding="utf-8",
    )

    def command(phase: str) -> dict[str, object]:
        return {"steps": [{"run": [sys.executable, "probe.py", phase]}]}

    # Groups within one phase follow their declared order. Their names do not
    # classify the commands or move source scans ahead of tests automatically.
    contract = {
        "version": 4,
        "kind": "ceratops-sdlc",
        "repository": {
            "capabilities": {},
            "actions": {"pre-build-checks": {"check-groups": {
                "source": {**command("validation"), "requires": {"capabilities": []}},
                "tests": {**command("tests"), "requires": {"capabilities": []}},
            }}},
        },
        "deliverables": {
            "apps": {
                "fixture": {
                    "root-dir": "apps/fixture",
                    "manifest": "apps/fixture/app.json",
                    "build-after": [],
                    "actions": {"pre-build-checks": {"check-groups": {'tests': {
                            "requires": {"capabilities": []},
                            "no-op": "Repository tests cover this deliverable.",
                        }, 'source': {
                            "requires": {"capabilities": []},
                            "no-op": "Repository validation covers this deliverable.",
                        }}}, "install": {
                            **command("deploy"),
                            "requires": {"capabilities": []},
                        }},
                }
            }
        },
    }
    (repo / "apps/fixture").mkdir(parents=True)
    (repo / ".ceratops/sdlc/sdlc.yml").write_text(json.dumps(contract), encoding="utf-8")
    assert run_git(repo, "init", "--quiet").returncode == 0
    assert run_git(repo, "add", ".").returncode == 0
    assert (
        run_git(
            repo,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "--quiet",
            "-m",
            "stage fixture",
        ).returncode
        == 0
    )
    return repo, "deliverables.apps.fixture.actions.install"


@pytest.mark.parametrize(
    "repository_name",
    ["Codex-Desktop-App-Code", "Codex-Desktop-App-Patcher"],
)
def test_promotion_skips_rechecks_only_for_codex_desktop_repositories(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    repository_name: str,
) -> None:
    import importlib

    runner = importlib.import_module("repository_operation")
    repo, _deploy = _saved_stage_fixture(tmp_path, repository_name)
    head = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    base = ["--repo-root", str(repo)]

    assert runner.main(
        [
            *base,
            "--operation", "repository.actions.pre-build-checks",
            "--commit",
            head,
            "--test-trigger",
            "promotion",
        ]
    ) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "completed"
    assert result["results"] == []
    assert not (repo / "_ship-output/events").exists()

    assert runner.main([*base, "--operation", "repository.actions.pre-build-checks.check-groups.source"]) == 0
    capsys.readouterr()
    assert (repo / "_ship-output/events").read_text().splitlines() == ["validation"]


@pytest.mark.parametrize("repository_ignores_build", [False, True])
def test_delivery_uses_saved_stages_without_running_checks(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    repository_ignores_build: bool,
) -> None:
    """Repository scripts may reuse results; the lifecycle still invokes them."""
    import importlib

    runner = importlib.import_module("repository_operation")
    repo, deploy = _saved_stage_fixture(tmp_path)
    if not repository_ignores_build:
        (repo / ".gitignore").write_text("_ship-output/events\n_ship-output/fail\n")
        assert run_git(repo, "add", "-u").returncode == 0
        assert (
            run_git(
                repo,
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@invalid",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "core.hooksPath=/dev/null",
                "commit",
                "--quiet",
                "-m",
                "only repository-owned exclusions",
            ).returncode
            == 0
        )
    base = ["--repo-root", str(repo)]
    assert runner.main([*base, "--operation", "repository.actions.pre-build-checks.check-groups.source"]) == 0
    assert runner.main([*base, "--operation", "repository.actions.pre-build-checks.check-groups.tests"]) == 0
    assert runner.main([*base, "--operation", "repository.actions.pre-build-checks.check-groups.tests"]) == 0
    assert (repo / "_ship-output/events").read_text().splitlines() == [
        "validation",
        "tests",
        "tests",
    ]
    assert runner.main([*base, "--operation", deploy]) == 0
    assert (repo / "_ship-output/events").read_text().splitlines() == [
        "validation",
        "tests",
        "tests",
        "validation",
        "tests",
        "deploy",
    ]
    assert not (repo / "_ship-output/sdlc").exists()
    assert run_git(repo, "status", "--porcelain").stdout == ""
    capsys.readouterr()


@pytest.mark.parametrize(
    "change",
    ["missing", "failed", "corrupt", "running", "source", "commit", "environment"],
)
def test_delivery_rejects_inapplicable_latest_stage_without_retesting(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    """The repository owns stale-result policy; its nonzero exit stops delivery."""
    import importlib

    runner = importlib.import_module("repository_operation")
    repo, deploy = _saved_stage_fixture(tmp_path)
    base = ["--repo-root", str(repo)]
    assert runner.main([*base, "--operation", "repository.actions.pre-build-checks"]) == 0
    if change == "source":
        (repo / "probe.py").write_text("changed source")
        assert runner.main([*base, "--operation", deploy]) == 1
        assert (repo / "_ship-output/events").read_text().splitlines() == [
            "validation",
            "tests",
        ]
        return
    # Model the repository deciding that its saved result is unusable. Generic
    # orchestration receives only the exit code, never the result schema.
    (repo / "_ship-output/fail").write_text(change)
    assert runner.main([*base, "--operation", deploy]) == 1
    assert (repo / "_ship-output/events").read_text().splitlines() == [
        "validation",
        "tests",
        "validation",
        "tests",
    ]
    (repo / "_ship-output/fail").unlink()
    assert runner.main([*base, "--operation", deploy]) == 0
    assert (repo / "_ship-output/events").read_text().splitlines()[-3:] == [
        "validation",
        "tests",
        "deploy",
    ]
    assert not (repo / "_ship-output/sdlc").exists()
