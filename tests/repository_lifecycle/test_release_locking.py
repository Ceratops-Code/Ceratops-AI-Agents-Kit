"""Release writers share one native lock across repository worktrees."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import pathlib
import runpy
import subprocess
import sys
from typing import Any
from unittest.mock import Mock

import pytest
import yaml

from tests.repository_lifecycle.support import (
    PR_WORKFLOW_ENTRYPOINT,
    PROMOTE_REPOSITORY,
    SHIP_REPOSITORY,
    load_pr_workflow_module,
    prepare_divergent_promotion_repo,
    prepare_repository_lifecycle_repo,
)
from tests.skill_lifecycle.support import (
    FAST_CHANGE,
    RUNTIME_INSTALLER,
    fast_change_request,
    load_runtime_installer,
)
from tests.support.repositories import run_git

# The support module selects the source scripts before importing the workflow.
workflow_command = importlib.import_module("github_pr_workflow.command")


@pytest.mark.parametrize("interrupt", [None, "before", "after"])
def test_release_builds_hold_lock_before_preparation_through_cleanup(tmp_path, monkeypatch, interrupt):
    from tests.repository_lifecycle.test_operation_reuse import _release_build_graph
    operations = importlib.import_module("repository_operation")
    builds = importlib.import_module("run_build_operations")
    references = _release_build_graph(tmp_path, monkeypatch)
    assert run_git(tmp_path, "branch", "-m", "release/local").returncode == 0
    original_prepare, original_execute = builds.prepare_build_operations, operations.execute_prepared_operation
    original_cleanup = operations.remove_operation_failures
    events = []
    armed = bool(interrupt)

    def prepare(*args, **kwargs):
        _compete(tmp_path)
        events.append("preparation")
        return original_prepare(*args, **kwargs)

    def execute(item, **kwargs):
        nonlocal armed
        _compete(tmp_path)
        events.append(item.operation)
        if armed and item.category == "build":
            armed = False
            if interrupt == "after":
                original_execute(item, **kwargs)
            raise OSError("interrupted build effect")
        return original_execute(item, **kwargs)

    def cleanup(*args, **kwargs):
        _compete(tmp_path)
        return original_cleanup(*args, **kwargs)

    monkeypatch.setattr(builds, "prepare_build_operations", prepare)
    monkeypatch.setattr(operations, "execute_prepared_operation", execute)
    monkeypatch.setattr(operations, "remove_operation_failures", cleanup)
    request = operations.OperationRequest(references["desktop"] + ".actions.install", {"target": "one"})
    for attempt in range(2):
        result = operations.execute_build(tmp_path, [request])
        assert result["status"] == ("result_invalid" if interrupt and attempt == 0 else "completed"), result
        if interrupt and attempt == 0:
            assert "interrupted build effect" in json.dumps(result)
        assert workflow_command.release_lock_module().release_lock_path(tmp_path).read_bytes() == b"0"
        with workflow_command.release_write_context(tmp_path):
            pass
    assert events[0] == "preparation"
    for kind in ("packages", "skills", "mcp-servers", "apps"):
        assert any(value.startswith("deliverables." + kind) and value.endswith(".build") for value in events)


def test_direct_build_waits_before_reading_contract_and_task_worktree_stays_unlocked(tmp_path, monkeypatch):
    from tests.repository_lifecycle.test_operation_reuse import _fixture
    operations = importlib.import_module("repository_operation")
    _fixture(tmp_path)
    locks = workflow_command.release_lock_module()
    script = (
        "import json,pathlib,sys;sys.path.insert(0,sys.argv[1]);import repository_operation as r;"
        "print(json.dumps(r.execute_build(pathlib.Path(sys.argv[2]),"
        "[r.OperationRequest('deliverables.packages.sample.actions.build')],wait_seconds=.02)))"
    )
    with workflow_command.release_write_context(tmp_path):
        result = subprocess.run([sys.executable, "-c", script, str(PROMOTE_REPOSITORY.parent), str(tmp_path)],
                                capture_output=True, text=True, check=False, timeout=15)
        assert result.returncode == 0, result.stderr
        value = json.loads(result.stdout)
        assert value["release_not_started"] is True and "busy" in value["message"].lower()
        assert not (tmp_path / "wheel.bin").exists()
    task = tmp_path / ".task-worktree"
    assert run_git(tmp_path, "worktree", "add", "-b", "task", str(task)).returncode == 0

    def unexpected_lock(*_args, **_kwargs):
        pytest.fail("An independent task build acquired the release lock")

    monkeypatch.setattr(locks, "hold_write_attempt", unexpected_lock)
    result = operations.execute_build(task, [operations.OperationRequest("deliverables.packages.sample.actions.build")], include_checks=False)
    assert result["status"] == "completed", result


def test_protected_command_preserves_failure_streams_without_retaining_stopped_flag(tmp_path, monkeypatch):
    locks = workflow_command.release_lock_module()
    monkeypatch.setenv("FIXTURE_API_TOKEN", "environment-secret")
    command = [sys.executable, "-c", "import sys; print('environment-secret'); print('child failure',file=sys.stderr); sys.exit(7)",
               "--password", "argument-secret"]
    path = tmp_path / "release-local"
    for _ in range(2):
        with pytest.raises(subprocess.CalledProcessError) as raised:
            with locks.hold_write_attempt(path):
                locks.run_protected_command(command, cwd=tmp_path, capture_output=True, text=True, check=True)
        assert path.read_bytes() == b"0"
        detail = locks.command_failure_details(raised.value, target=tmp_path)
        assert detail["returncode"] == 7
        assert detail["command"][0] == sys.executable
        assert detail["target"] == str(tmp_path)
        assert detail["stdout"].strip() == "[REDACTED]"
        assert detail["stderr"].strip() == "child failure"
        assert "argument-secret" not in json.dumps(detail)
        assert "environment-secret" not in json.dumps(detail)
    empty = locks.command_failure_details(subprocess.CompletedProcess(command, 1, "", ""), target=tmp_path)
    assert empty["stdout"] == "[no stdout]" and empty["stderr"] == "[no stderr]"


@pytest.mark.parametrize("installer", ["skill", "mcp"])
def test_standalone_source_installation_refuses_busy_release(tmp_path, installer):
    repo, _, _, environment = prepare_repository_lifecycle_repo(tmp_path)
    script = (RUNTIME_INSTALLER if installer == "skill" else
              PROMOTE_REPOSITORY.parents[2] / "ceratops-mcp-server-lifecycle/scripts/install-mcp-server.py")
    locks = workflow_command.release_lock_module()
    with workflow_command.release_write_context(repo):
        for _ in range(2):
            result = subprocess.run(
                [sys.executable, str(script), "--repo-root", str(repo)],
                env=environment, capture_output=True, text=True, check=False, timeout=15,
            )
            assert result.returncode == 1, result.stdout + result.stderr
            assert "busy" in result.stdout + result.stderr
    assert locks.release_lock_path(repo).read_bytes() == b"0"


@pytest.mark.parametrize("installer", ["skill", "mcp"])
@pytest.mark.parametrize("ending", ["completed", "before_install", "after_install", "unknown_stop"])
def test_source_installers_share_release_and_report_stopped_commands(tmp_path, monkeypatch, installer, ending):
    repo, _, _, _ = prepare_repository_lifecycle_repo(tmp_path)
    entry = pathlib.Path.cwd()
    effects = []
    if installer == "skill":
        module = load_runtime_installer()
        call = module["deploy_managed_skills"]
        request = module["DeployOptions"](repo_root=repo, skill=["example"], install_root=tmp_path / "installed")
        monkeypatch.setitem(call.__globals__, "_deployment_scope", lambda *a: module["AffectedSet"](("example",), ()))
        monkeypatch.setitem(call.__globals__, "_check_deployment_sources", lambda *a: _compete(repo))
        target, name = module["runtime_builder"], "install_transaction"
        accepted = module["runtime_builder"].TransactionResult("ok", ("example",), (), "test")
    else:
        script = PROMOTE_REPOSITORY.parents[2] / "ceratops-mcp-server-lifecycle/scripts/install-mcp-server.py"
        module = runpy.run_path(str(script))
        call = module["install_mcp_server"]
        request = module["InstallOptions"](repo_root=repo)
        monkeypatch.setitem(call.__globals__, "_selected_transaction", lambda _: ("example", "test"))
        target, name, accepted = call.__globals__, "_install", subprocess.CompletedProcess(
            [sys.executable, "manager", "install"], 0, '{"status":"completed"}', "",
        )

    def install(*_args, **_kwargs):
        _compete(repo)  # Release precedes the installer's destination work.
        if ending in {"before_install", "unknown_stop"}:
            failure = OSError("installation stopped before activation")
            if ending == "unknown_stop":
                failure.__dict__["local_commands_stopped"] = False
            raise failure
        effects.append("installed")
        if ending == "after_install":
            raise OSError("installation lost its result after activation")
        return accepted

    if isinstance(target, dict):
        monkeypatch.setitem(target, name, install)
    else:
        monkeypatch.setattr(target, name, install)
    for attempt in range(2):
        if ending == "unknown_stop" and installer == "skill":
            with pytest.raises(OSError, match="before activation"):
                call(request)
        else:
            result = call(request)
            failure_status = "error" if installer == "skill" else "failed"
            assert result["status"] == ("completed" if ending == "completed" else failure_status), result
            if ending == "unknown_stop":
                assert result["local_commands_stopped"] is False
        assert pathlib.Path.cwd() == entry
        assert len(effects) == (attempt + 1 if ending in {"completed", "after_install"} else 0)
        locks = workflow_command.release_lock_module()
        assert locks.release_lock_path(repo).read_bytes() == (b"1" if ending == "unknown_stop" else b"0")
        if ending == "unknown_stop":
            with workflow_command.release_write_context(repo, confirm_stopped=True):
                pass


@pytest.mark.parametrize("ending", ["completed", "failed"])
def test_non_git_installation_source_needs_no_git_probe(tmp_path, monkeypatch, ending):
    locks = workflow_command.release_lock_module()
    monkeypatch.setattr(locks.subprocess, "run", lambda *args, **kwargs: pytest.fail("non-Git source queried Git"))
    for _ in range(2):
        try:
            with locks.hold_release_source(tmp_path) as owned:
                assert owned is None
                if ending == "failed":
                    raise RuntimeError("original source failure")
        except RuntimeError as exc:
            assert ending == "failed" and str(exc) == "original source failure"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("case", [
    "legacy", "maintenance", "maintenance_errors", "unknown_field", "missing_identity",
    "maintenance_null", "maintenance_extra_key", "maintenance_invalid_item",
    "selection_mismatch", "receipt_mismatch",
])
def test_mcp_installation_completion_reads_maintenance_without_reinstall(tmp_path, monkeypatch, case):
    """Report the installed selection repeatedly, retaining maintenance failures."""
    repo, _, _, _ = prepare_repository_lifecycle_repo(tmp_path)
    script = PROMOTE_REPOSITORY.parents[2] / "ceratops-mcp-server-lifecycle/scripts/install-mcp-server.py"
    module = runpy.run_path(str(script))
    call = module["install_mcp_server"]
    install_root = tmp_path / "installed"
    monkeypatch.setitem(call.__globals__, "INSTALL_ROOT", install_root)
    monkeypatch.setitem(call.__globals__, "_install", lambda *args: pytest.fail("completion repeated installation"))
    instance = "b" * 32
    server = install_root / "example"
    immutable = server / "versions/1.2.3" / instance
    immutable.mkdir(parents=True)
    selected = {"schema": 1, "mcp_server_id": "example", "version": "1.2.3",
                "manifest_sha256": "a" * 64, "instance": instance, "module": "example"}
    current = server / "current.json"
    receipt = immutable / "receipt.json"
    current.write_text(json.dumps(selected), encoding="utf-8")
    receipt.write_text(json.dumps(selected), encoding="utf-8")
    payload: dict[str, Any] = {"installed_version": "1.2.3", "manifest_sha256": "a" * 64,
               "reconnection_required": False, "running_version": None, "mcp_server_name": "example"}
    if case != "legacy":
        payload["maintenance"] = {"removed": ["old-version"], "deferred": ["leased-version"], "errors": []}
    expected_error = None
    expected_debt = []
    if case == "maintenance_errors":
        expected_debt = ["old-version removal failed"]
        payload["maintenance"]["errors"] = expected_debt
    elif case == "unknown_field":
        payload["unexpected"] = True
        expected_error = "result fields changed"
    elif case == "missing_identity":
        payload.pop("installed_version")
        expected_error = "result fields changed"
    elif case == "maintenance_null":
        payload["maintenance"] = None
        expected_error = "maintenance report is incomplete"
    elif case == "maintenance_extra_key":
        payload["maintenance"]["unexpected"] = []
        expected_error = "maintenance report is incomplete"
    elif case == "maintenance_invalid_item":
        payload["maintenance"]["errors"] = [42]
        expected_error = "maintenance report is incomplete"
    elif case == "selection_mismatch":
        payload["manifest_sha256"] = "c" * 64
        expected_error = "active MCP server selection does not match"
    elif case == "receipt_mismatch":
        receipt.write_text(json.dumps({**selected, "version": "9.9.9"}), encoding="utf-8")
        expected_error = "immutable MCP server receipt does not match"
    result_path = tmp_path / "manager-result.json"
    result_path.write_text(json.dumps(payload), encoding="utf-8")
    request = module["InstallOptions"](repo_root=repo, mcp_server_name="example", manager_result=result_path)
    before = current.read_bytes(), receipt.read_bytes()
    for _ in range(2):
        result = call(request)
        if expected_error:
            assert result["status"] == "failed", result
            assert expected_error in result["message"]
            assert result["diagnostics"]["operation"] == "install_mcp_server"
        else:
            assert result["status"] == "completed", result
            assert result["deployed"] == ["example"]
            assert result["transaction_id"] == instance
            assert result["cleanup_debt"] == expected_debt
        assert (current.read_bytes(), receipt.read_bytes()) == before


def test_git_source_probe_launch_failure_keeps_its_cause(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    locks = workflow_command.release_lock_module()
    cause = OSError("Git could not start")

    def fail(*args, **kwargs):
        raise cause

    monkeypatch.setattr(locks.subprocess, "run", fail)
    for _ in range(2):
        with pytest.raises(locks.WriteLockError, match="Git could not start") as raised:
            with locks.hold_release_source(tmp_path):
                pytest.fail("source probe failure entered installation")
        assert raised.value.__cause__ is cause
    assert list((tmp_path / ".git").iterdir()) == []


def test_source_installation_does_not_lock_a_task_worktree(tmp_path):
    repo, _, _, _ = prepare_repository_lifecycle_repo(tmp_path)
    task = tmp_path / "task"
    assert run_git(repo, "worktree", "add", "-b", "ordinary-task", str(task)).returncode == 0
    locks = workflow_command.release_lock_module()
    for _ in range(2):
        with locks.hold_release_source(task) as owned:
            assert owned is None
            with workflow_command.release_write_context(repo):
                pass


@pytest.mark.parametrize("source", [False, True])
@pytest.mark.parametrize("selected", [False, True])
@pytest.mark.parametrize("ending", ["completed", "failed", "unknown_stop"])
def test_declared_install_call_shares_outer_release_lock(tmp_path, monkeypatch, source, selected, ending):
    import execute_skill_actions as actions

    repo, _, _, _ = prepare_repository_lifecycle_repo(tmp_path)
    installed = tmp_path / "codex/skills/ceratops-skill-lifecycle"
    bundle = repo / "skills/ceratops-skill-lifecycle" if source else installed
    call: dict[str, Any] = {"path": "scripts/install_fixture.py", "function": "install_skill",
            "request": "InstallOptions", "args": ["--repo-root", "{repo_root}", "--ending", ending]}
    document = {"version": 1, "actions": {"deploy": {
        "call": call, "selected-skill": {"call": {
            **call, "args": [*call["args"], "--skill", "{skill}"],
        }},
    }}}
    for root in {bundle, installed}:
        (root / "references").mkdir(parents=True)
        (root / "references/action-executors.json").write_text(json.dumps(document))
    (installed / ".runtime-manifest.json").write_text(json.dumps({"python_runtime": sys.executable}))
    if source:
        (bundle / "scripts").mkdir()
        (bundle / call["path"]).write_text("raise AssertionError('checkout installer must not run')\n")
    (installed / "scripts").mkdir()
    (installed / call["path"]).write_text('''import argparse, pathlib
from types import SimpleNamespace as InstallOptions
from hold_write_lock import hold_release_source
def build_parser():
    parser = argparse.ArgumentParser()
    parser.add_argument('--repo-root', type=pathlib.Path)
    parser.add_argument('--skill')
    parser.add_argument('--ending')
    return parser
def install_skill(options):
    with hold_release_source(options.repo_root) as owned:
        if options.ending == 'unknown_stop':
            error = OSError('command shutdown is unknown')
            error.local_commands_stopped = False
            raise error
        return {'schema': 'fixture.install.v1', 'status': options.ending,
                'skill': options.skill, 'outermost': owned.outermost}
''')
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr(actions, "run_progress_command", lambda *a, **k: pytest.fail("call launched a subprocess"))
    for _ in range(2):
        with workflow_command.release_write_context(repo):
            result = actions.execute_handoff("ceratops-skill-lifecycle/deploy", repo,
                                             inputs={"skill": "example"} if selected else None)
            assert result["status"] == ("completed" if ending == "completed" else "operation_failed"), result
            if ending == "completed":
                steps = result["step_results"]
                assert isinstance(steps, list)
                receipt = steps[0]["result"]
                assert receipt["skill"] == ("example" if selected else None)
                assert receipt["outermost"] is False
            _compete(repo)
        locks = workflow_command.release_lock_module()
        assert locks.release_lock_path(repo).read_bytes() == (b"1" if ending == "unknown_stop" else b"0")
        if ending == "unknown_stop":
            with workflow_command.release_write_context(repo, confirm_stopped=True):
                pass


def _compete(repo):
    """A separate process must fail without waiting for the parent to unlock."""
    script = (
        "import pathlib,sys; sys.path.insert(0,sys.argv[1]); "
        "from github_pr_workflow.command import release_write_context,CommandError;\n"
        "try:\n"
        " with release_write_context(pathlib.Path(sys.argv[2])): sys.exit(8)\n"
        "except CommandError as error:\n"
        " assert 'busy' in str(error); print('busy')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script, str(PROMOTE_REPOSITORY.parent), str(repo)],
        capture_output=True, text=True, check=False, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "busy"


@pytest.mark.parametrize("ending", ["completed", "failed"])
def test_local_promotion_executes_declared_selected_skill_installer(tmp_path, monkeypatch, ending):
    """Exercise preparation, SDLC dispatch and the declared call, not a batch stub."""
    repo, _, log, _ = prepare_repository_lifecycle_repo(
        tmp_path, handoff="ceratops-skill-lifecycle/deploy",
    )
    contract = repo / ".ceratops/sdlc/sdlc.yml"
    document = yaml.safe_load(contract.read_text())
    document["deliverables"]["apps"]["sample"]["actions"]["install"]["steps"][-1]["handoff"]["inputs"] = {"skill": "example"}
    contract.write_text(yaml.safe_dump(document))
    assert run_git(repo, "add", ".ceratops/sdlc/sdlc.yml").returncode == 0
    assert run_git(repo, "commit", "-m", "Select installation").returncode == 0
    head = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    assert run_git(repo, "switch", "main").returncode == 0
    task = tmp_path / "task"
    assert run_git(repo, "worktree", "add", str(task), "approved").returncode == 0
    bundle = tmp_path / "codex/skills/ceratops-skill-lifecycle"
    (bundle / "references").mkdir(parents=True)
    (bundle / "scripts").mkdir()
    call = {"path": "scripts/install_fixture.py", "function": "install_skill",
            "request": "InstallOptions", "args": ["--repo-root", "{repo_root}", "--skill", "{skill}"]}
    (bundle / "references/action-executors.json").write_text(json.dumps({
        "version": 1, "actions": {"deploy": {"call": call, "selected-skill": {"call": call}}},
    }))
    (bundle / ".runtime-manifest.json").write_text(json.dumps({"python_runtime": sys.executable}))
    (bundle / call["path"]).write_text('''import argparse, os, pathlib
from types import SimpleNamespace as InstallOptions
from hold_write_lock import hold_release_source
def build_parser():
    parser = argparse.ArgumentParser()
    parser.add_argument('--repo-root', type=pathlib.Path)
    parser.add_argument('--skill')
    return parser
def install_skill(options):
    with hold_release_source(options.repo_root) as owned:
        assert not owned.outermost
        path = pathlib.Path(os.environ['INSTALL_TEST_LOG'])
        with path.open('a') as output:
            output.write(options.skill + '\\n')
        return {'schema': 'fixture.install.v1', 'status': os.environ['INSTALL_TEST_ENDING']}
''')
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("DEPLOY_TEST_LOG", str(log))
    monkeypatch.setenv("INSTALL_TEST_LOG", str(tmp_path / "installed.log"))
    monkeypatch.setenv("INSTALL_TEST_ENDING", ending)
    module = runpy.run_path(str(PROMOTE_REPOSITORY))
    operation = "deliverables.apps.sample.actions.install"
    args = module["build_parser"]().parse_args([
        "--repo-root", str(task), "--source-branch", "approved", "--run-operation", operation,
    ])
    for attempt in range(2):
        if ending == "completed":
            result = module["promote"](args)
            installed = next(item for item in result["operations"]["results"] if item["operation"] == operation)
            assert installed["status"] == "completed" and installed["handoff_completed"] is True
            assert installed["steps"] == [1, 2]
            assert "handoffs" not in result
        else:
            with pytest.raises(module["PromotionError"]) as raised:
                module["promote"](args)
            assert raised.value.payload["phase"] == "deployment"
            assert raised.value.payload["promotion"]["head"] == head
        assert (tmp_path / "installed.log").read_text().splitlines() == ["example"] * (attempt + 1)
        assert run_git(repo, "rev-parse", "release/local").stdout.strip() == head
        assert workflow_command.release_lock_module().release_lock_path(repo).read_bytes() == b"0"


@pytest.mark.parametrize("status", ["deferred_handoff", "handoff_required", "completed"])
def test_promotion_never_turns_an_unexecuted_handoff_into_success(tmp_path, monkeypatch, status):
    repo, head, _, _ = prepare_repository_lifecycle_repo(tmp_path)
    module = runpy.run_path(str(PROMOTE_REPOSITORY))
    deploy = module["_deploy_completed_promotion"]
    operations = {"status": "completed", "results": [{
        "operation": "fixture.install", "status": status, "steps": [],
        "handoff": "ceratops-skill-lifecycle/deploy",
    }], "deferred_handoffs": ["fixture.install"]}
    monkeypatch.setitem(deploy.__globals__, "execute_prepared_operations", Mock(return_value=operations))
    accepted = module["CompletedPromotion"]({"status": "ready", "head": head},
                                           repo, [], {"results": []})
    args = argparse.Namespace(repo_root=repo, sdlc_contract=pathlib.Path(".ceratops/sdlc/sdlc.yml"))
    for _ in range(2):
        with pytest.raises(module["PromotionError"]) as raised:
            deploy(args, accepted)
        assert raised.value.payload["results"][0]["status"] == status
        assert "completed_operations" not in operations


@pytest.mark.parametrize("launcher", ["skill_check", "skill_runtime", "mcp"])
@pytest.mark.parametrize("ending", ["timeout", "os_error", "interrupt"])
@pytest.mark.parametrize("effect", [False, True])
def test_installer_launch_failures_keep_unfinished_flag(tmp_path, monkeypatch, launcher, ending, effect):
    """Raw launchers, not manually annotated errors, must leave the warning set."""
    repo, _, _, _ = prepare_repository_lifecycle_repo(tmp_path)
    locks = workflow_command.release_lock_module()
    original_run = subprocess.run
    effects = []

    def interrupted(command, **kwargs):
        if pathlib.Path(str(command[0])).stem.lower() == "git":
            return original_run(command, **kwargs)
        if effect:
            effects.append("child effect")
        if ending == "timeout":
            raise subprocess.TimeoutExpired(command, 1, output="partial stdout", stderr="partial stderr")
        if ending == "os_error":
            raise OSError("launcher lost the command result")
        raise KeyboardInterrupt("interrupted foreground wait")

    if launcher == "mcp":
        module = runpy.run_path(str(PROMOTE_REPOSITORY.parents[2] / "ceratops-mcp-server-lifecycle/scripts/install-mcp-server.py"))
        call, request = module["install_mcp_server"], module["InstallOptions"](repo_root=repo, mcp_server_name="example")
        installed_root = tmp_path / "codex" / "mcp-servers"
        installed_root.mkdir(parents=True)
        (installed_root.parent / "config.toml").write_text("[mcp_servers.example]\ncommand='python'\nargs=[]\n")
        monkeypatch.setitem(call.__globals__, "INSTALL_ROOT", installed_root)
        manager = tmp_path / "_manager.py"
        manager.write_text("raise RuntimeError('fixture launcher must be intercepted')\n")
        monkeypatch.setitem(call.__globals__, "MANAGER", manager)
    else:
        module = load_runtime_installer()
        call = module["deploy_managed_skills"]
        request = module["DeployOptions"](repo_root=repo, skill=["example"], install_root=tmp_path / "installed")
        monkeypatch.setitem(call.__globals__, "_deployment_scope", lambda *a: module["AffectedSet"](("example",), ()))
        if launcher == "skill_runtime":
            monkeypatch.setitem(call.__globals__, "_check_deployment_sources", lambda *a: None)
            project = repo / "scripts"
            project.mkdir(parents=True)
            (project / "pyproject.toml").write_text("[project]\nname='fixture'\nversion='0.0.0'\n")
            (project / "uv.lock").write_text("fixture lock")
            environments = module["runtime_builder"].python_environments
            monkeypatch.setattr(module["runtime_builder"], "install_transaction",
                                lambda *a, **k: environments.prepare_python_runtime(repo, request.install_root))
    monkeypatch.setattr(subprocess, "run", interrupted)
    for attempt in range(2):
        try:
            outcome = call(request)
        except (OSError, subprocess.TimeoutExpired, KeyboardInterrupt):
            pass
        else:
            assert outcome["status"] in {"error", "failed"}, outcome
        assert len(effects) == (attempt + 1 if effect else 0)
        assert locks.release_lock_path(repo).read_bytes() == b"1"
        with pytest.raises(locks.WriteLockRecoveryRequired), locks.hold_release_source(repo):
            pytest.fail("interrupted installer was treated as stopped")
        with locks.hold_write_attempt(locks.release_lock_path(repo), confirm_previous_commands_stopped=True):
            pass


@pytest.mark.parametrize("command", ["sync", "sync-main", "pr", "pr-primary", "fast-change"])
def test_release_commands_refuse_busy_before_candidate_work(tmp_path, command):
    repo, _, log, environment = prepare_repository_lifecycle_repo(tmp_path)
    assert run_git(repo, "switch", "main").returncode == 0
    linked = tmp_path / "task"
    assert run_git(repo, "worktree", "add", str(linked), "approved").returncode == 0
    before = run_git(repo, "show-ref").stdout
    result_path = tmp_path / "not-created" / "promotion.json"
    commands = {
        "promote": [str(PROMOTE_REPOSITORY), "--source-branch", "approved",
                    "--no-run-operation", "--result-file", str(result_path)],
        "prepare": [str(PROMOTE_REPOSITORY), "--prepare-release-only"],
        "ship": [str(SHIP_REPOSITORY), "--head-branch", "release/local"],
        "github-ship": [str(PR_WORKFLOW_ENTRYPOINT), "ship", "--head-branch", "release/local"],
        "sync": [str(PR_WORKFLOW_ENTRYPOINT), "sync", "--align-branch", "release/local"],
        "sync-main": [str(PR_WORKFLOW_ENTRYPOINT), "sync"],
        "pr": [str(PR_WORKFLOW_ENTRYPOINT), "ensure-pr", "--head-branch", "release/local"],
        "pr-primary": [str(PR_WORKFLOW_ENTRYPOINT), "ensure-pr", "--head-branch", "main"],
    }
    if command == "fast-change":
        request = repo.parent / "tmp" / repo.name / "busy-check" / "request.json"
        request.parent.mkdir(parents=True)
        request.write_text(json.dumps(fast_change_request(repo, [], selected=["example"])), encoding="utf-8")
        argv = [str(FAST_CHANGE), "--request", str(request)]
    else:
        argv = [*commands[command], "--repo-root", str(repo if command == "pr-primary" else linked)]
    locks = workflow_command.release_lock_module()
    lock_path = locks.release_lock_path(repo)
    with locks.hold_write_lock(lock_path) as owned:
        result = subprocess.run([sys.executable, *argv], cwd=repo, env=environment,
                                capture_output=True, text=True, check=False, timeout=10)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "busy" in result.stderr, result.stderr
        assert run_git(repo, "show-ref").stdout == before
        assert run_git(repo, "status", "--porcelain").stdout == ""
        assert not log.exists()
        assert not result_path.exists()
        assert not result_path.parent.exists()
        assert not (repo / ".git/ceratops/repository-lifecycle").exists()
        owned.complete(commands_stopped=True)
    assert lock_path.read_bytes() == b"0"


@pytest.mark.parametrize("command", ["promote", "prepare", "ship", "github-ship"])
def test_release_cli_waits_sixty_seconds_and_reports_owner(tmp_path, command):
    repo, _, log, environment = prepare_repository_lifecycle_repo(tmp_path)
    commands = {
        "promote": [str(PROMOTE_REPOSITORY), "--source-branch", "approved", "--no-run-operation"],
        "prepare": [str(PROMOTE_REPOSITORY), "--prepare-release-only"],
        "ship": [str(SHIP_REPOSITORY), "--head-branch", "release/local"],
        "github-ship": [str(PR_WORKFLOW_ENTRYPOINT), "ship", "--head-branch", "release/local"],
    }
    # Accelerate only Python's waiting clock. The actual public CLI and real
    # interprocess native contention still choose the full 60-second policy.
    launcher = (
        "import pathlib,runpy,sys,types; sys.path.insert(0,sys.argv.pop(1)); import hold_write_lock as locks; "
        "clock=[0.0]; locks.time=types.SimpleNamespace(monotonic=lambda:clock[0], "
        "sleep=lambda delay:clock.__setitem__(0,clock[0]+delay)); "
        "sys.argv=sys.argv[1:]; sys.path.insert(0,str(pathlib.Path(sys.argv[0]).parent)); "
        "runpy.run_path(sys.argv[0],run_name='__main__')"
    )
    locks = workflow_command.release_lock_module()
    before = run_git(repo, "show-ref").stdout
    with locks.hold_write_attempt(locks.release_lock_path(repo), operation="promotion"):
        result = subprocess.run(
            [sys.executable, "-c", launcher, str(PROMOTE_REPOSITORY.parents[2] / "sections/scripts"),
             *commands[command], "--repo-root", str(repo)],
            cwd=repo, env=environment, capture_output=True, text=True, timeout=15, check=False,
        )
        assert result.returncode == 1, result.stdout + result.stderr
        payload = json.loads(result.stderr.strip() or result.stdout.strip())
        assert "waited 60.00 seconds" in payload["message"], payload
        assert f"PID {os.getpid()}" in payload["message"]
        assert "promotion" in payload["message"]
        assert run_git(repo, "show-ref").stdout == before
        assert not log.exists()


def test_release_timeout_result_preserves_owner_and_wait(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    repo, _, _, _ = prepare_repository_lifecycle_repo(tmp_path)
    with workflow_command.release_write_context(repo, operation="promotion"):
        def waiting_call():
            with pytest.raises(workflow_command.CommandError) as caught:
                with workflow_command.release_write_context(repo, operation="Ship", wait_seconds=0.05):
                    pytest.fail("busy release entered")
            return caught.value
        with ThreadPoolExecutor(max_workers=1) as workers:
            error = workers.submit(waiting_call).result(timeout=5)
        assert error.release_not_started
        assert error.payload["lock_owner"]["pid"] == os.getpid()
        assert error.payload["waited_seconds"] >= 0.05
        assert error.payload["message"].startswith("Release busy: promotion")


@pytest.mark.parametrize("owner", ["promotion", "ship", "github-ship", "sync", "pr", "fast-change"])
def test_workflow_owns_lock_for_preconditions_and_releases_on_failure(tmp_path, monkeypatch, owner):
    repo, _, _, _ = prepare_repository_lifecycle_repo(tmp_path)
    args = argparse.Namespace(repo_root=repo, repo=None, head_branch="release/local", base_branch="main",
                              main_branch="main", align_branch=["release/local"], patch="")
    if owner == "promotion":
        module = runpy.run_path(str(PROMOTE_REPOSITORY))
        args = module["build_parser"]().parse_args(["--repo-root", str(repo), "--prepare-release-only"])
        call, target, boundary = module["promote"], module["git_branches"], "_primary_checkout"
    elif owner == "ship":
        from github_pr_workflow import ship_repository
        args = runpy.run_path(str(SHIP_REPOSITORY))["build_parser"]().parse_args([
            "--repo-root", str(repo), "--head-branch", "release/local",
        ])
        call, target, boundary = ship_repository.ship_repository, ship_repository, "_local_branch_exists"
    elif owner == "github-ship":
        from github_pr_workflow import ship
        call, target, boundary = ship.ship, ship.wait_pr_checks, "resolve_repository_name"
    elif owner == "sync":
        from github_pr_workflow import sync
        call, target, boundary = sync.sync_main, sync.git_branches, "_branch_worktrees"
    elif owner == "pr":
        from github_pr_workflow import ensure_pr
        call, target, boundary = ensure_pr.ensure_pr, ensure_pr, "_publication_target"
    else:
        module = runpy.run_path(str(FAST_CHANGE))
        call, target, boundary = module["execute"], module["execute"].__globals__, "_git"

    def protected(*_args, **_kwargs):
        _compete(repo)
        raise RuntimeError("stopped at protected precondition")

    if isinstance(target, dict):
        monkeypatch.setitem(target, boundary, protected)
    else:
        monkeypatch.setattr(target, boundary, protected)
    with pytest.raises(RuntimeError, match="protected precondition"):
        call(args)
    locks = workflow_command.release_lock_module()
    assert locks.release_lock_path(repo).read_bytes() == b"0"
    with locks.hold_write_lock(locks.release_lock_path(repo)) as owned:
        owned.complete(commands_stopped=True)


def test_stopped_promotion_exception_allows_a_fresh_call(tmp_path, monkeypatch):
    repo, _, _, _ = prepare_repository_lifecycle_repo(tmp_path)
    module = runpy.run_path(str(PROMOTE_REPOSITORY))
    promote = module["promote"]
    args = module["build_parser"]().parse_args(["--repo-root", str(repo), "--prepare-release-only"])

    def crash(*_args, **_kwargs):
        raise RuntimeError("unexpected controller failure")

    original = module["git_branches"]._primary_checkout
    monkeypatch.setattr(module["git_branches"], "_primary_checkout", crash)
    with pytest.raises(RuntimeError, match="unexpected"):
        promote(args)
    locks = workflow_command.release_lock_module()
    assert locks.release_lock_path(repo).read_bytes() == b"0"
    monkeypatch.setattr(module["git_branches"], "_primary_checkout", original)
    assert run_git(repo, "switch", "main").returncode == 0
    assert promote(args)["status"] == "prepared"
    assert locks.release_lock_path(repo).read_bytes() == b"0"


@pytest.mark.parametrize("ending", ["completed", "failed", "before_install", "after_install"])
def test_installation_cannot_undo_completed_promotion(tmp_path, monkeypatch, ending):
    """The accepted release survives install failures; its source stays locked."""
    repo, approved_head, _, _ = prepare_repository_lifecycle_repo(tmp_path)
    assert run_git(repo, "switch", "main").returncode == 0
    task = tmp_path / "task"
    assert run_git(repo, "worktree", "add", str(task), "approved").returncode == 0
    module = runpy.run_path(str(PROMOTE_REPOSITORY))
    promote = module["promote"]
    operation = "deliverables.apps.sample.actions.install"
    args = module["build_parser"]().parse_args([
        "--repo-root", str(task), "--source-branch", "approved",
        "--run-operation", operation,
    ])
    installed = []
    calls = []

    def install(prepared, **_kwargs):
        _compete(repo)
        assert len(prepared) == 1
        assert prepared[0].operation == operation
        assert prepared[0].commit == approved_head
        assert run_git(repo, "rev-parse", "release/local").stdout.strip() == approved_head
        calls.append(prepared[0].commit)
        if ending == "before_install":
            raise OSError("installer did not start")
        installed.append(approved_head)
        if ending == "after_install":
            raise OSError("installer lost its result after activation")
        return {
            "status": "operation_failed" if ending == "failed" else "completed",
            "message": "installation result",
            "results": [{"operation": operation, "status": "completed", "steps": [1]}],
        }

    def unexpected_rollback(*_args, **_kwargs):
        pytest.fail("installation failure rolled back accepted promotion")

    monkeypatch.setitem(promote.__globals__, "execute_prepared_operations", install)
    monkeypatch.setattr(module["git_branches"], "_restore_release_checkout", unexpected_rollback)
    for attempt in range(2):
        if ending == "completed":
            result = promote(args)
            assert result["head"] == approved_head
            assert result["operations"]["completed_operations"] == [operation]
        else:
            with pytest.raises(module["PromotionError"]) as failure:
                promote(args)
            assert failure.value.payload["phase"] == "deployment"
            assert failure.value.payload["promotion"]["head"] == approved_head
            assert failure.value.payload["promotion"]["status"] == "ready"
        assert len(calls) == attempt + 1  # No automatic installation retry.
        assert len(installed) == (0 if ending == "before_install" else attempt + 1)
        assert run_git(repo, "rev-parse", "release/local").stdout.strip() == approved_head
        assert run_git(repo, "status", "--porcelain").stdout == ""
        assert workflow_command.release_lock_module().release_lock_path(repo).read_bytes() == b"0"
        with workflow_command.release_write_context(repo):
            pass


@pytest.mark.parametrize("ending", ["return", "failed_check", "exception", "timeout"])
def test_release_context_finishes_command_before_unlock(tmp_path, monkeypatch, ending):
    repo, _, _, _ = prepare_repository_lifecycle_repo(tmp_path)
    locks = workflow_command.release_lock_module()
    events: list[str] = []
    original_unlock = locks.unlock_descriptor

    def finished_unlock(fd):
        assert events[-1] == "command_stopped"
        assert locks._read_unfinished(fd) is False
        events.append("unlock")
        original_unlock(fd)

    def run(command, **_kwargs):
        _compete(repo)
        events.append("command_stopped")
        return subprocess.CompletedProcess(command, 7 if ending == "failed_check" else 0, "", "check failure")

    monkeypatch.setattr(locks, "unlock_descriptor", finished_unlock)
    monkeypatch.setattr(workflow_command, "run_github_command", run)
    for _ in range(2):
        try:
            with workflow_command.release_write_context(repo):
                completed = workflow_command.run_command(["fixture"], cwd=repo)
                if ending == "failed_check":
                    assert completed.returncode == 7
                elif ending == "exception":
                    raise ValueError("code correction needed")
                elif ending == "timeout":
                    # A CI monitoring deadline occurs after local reads finish;
                    # it is not an interrupted local writer or CI cancellation.
                    raise TimeoutError("CI is still running remotely")
        except (ValueError, TimeoutError):
            assert ending in {"exception", "timeout"}
        assert events[-2:] == ["command_stopped", "unlock"]


@pytest.mark.parametrize("caught", [False, True])
def test_uncertain_command_stop_survives_caught_errors(tmp_path, monkeypatch, caught):
    repo, _, _, _ = prepare_repository_lifecycle_repo(tmp_path)
    locks = workflow_command.release_lock_module()

    def interrupted(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(["fixture"], 1)

    monkeypatch.setattr(workflow_command, "run_github_command", interrupted)
    try:
        with workflow_command.release_write_context(repo):
            try:
                workflow_command.run_command(["fixture"], cwd=repo)
            except subprocess.TimeoutExpired:
                if not caught:
                    raise
    except subprocess.TimeoutExpired:
        assert not caught
    assert locks.release_lock_path(repo).read_bytes() == b"1"
    with (
        pytest.raises(workflow_command.CommandError, match="Confirm its commands"),
        workflow_command.release_write_context(repo),
    ):
        pytest.fail("unknown shutdown was silently cleared")
    with workflow_command.release_write_context(repo, confirm_stopped=True):
        pass
    assert locks.release_lock_path(repo).read_bytes() == b"0"


@pytest.mark.parametrize("name", ["ship-repository.py", "__main__.py", "ordinary-command.py"])
def test_json_command_always_starts_supplied_program(tmp_path, name):
    program = tmp_path / name
    program.write_text(
        "import json,os,sys; print(json.dumps({'pid':os.getpid(),'args':sys.argv[1:],'cwd':os.getcwd()}))",
        encoding="utf-8",
    )
    for _ in range(2):
        code, result = workflow_command.run_command_for_json(
            [sys.executable, str(program), "ship", "--body", "exact text"], cwd=tmp_path,
        )
        assert code == 0 and result["pid"] != os.getpid()
        assert result["args"] == ["ship", "--body", "exact text"]
        assert os.path.samefile(result["cwd"], tmp_path)


@pytest.mark.parametrize("output", ["not JSON", "[1,2]"])
def test_json_command_preserves_bad_output_and_exit_code(tmp_path, output):
    with pytest.raises(workflow_command.CommandError) as raised:
        workflow_command.run_command_for_json(
            [sys.executable, "-c", f"import sys; print({output!r}); print('original stderr',file=sys.stderr); sys.exit(9)"],
            cwd=tmp_path,
        )
    assert raised.value.completed.returncode == 9
    assert raised.value.completed.stdout.strip() == output
    assert raised.value.completed.stderr.strip() == "original stderr"
    assert raised.value.payload["diagnostic"]["exit_code"] == 9


def test_nested_ship_retains_outer_promotion_lock(tmp_path, monkeypatch):
    from github_pr_workflow import ship
    repo, head, _, _ = prepare_repository_lifecycle_repo(tmp_path)
    assert run_git(repo, "switch", "main").returncode == 0
    task = tmp_path / "task"
    assert run_git(repo, "worktree", "add", str(task), "approved").returncode == 0
    module = runpy.run_path(str(PROMOTE_REPOSITORY))
    promote = module["promote"]
    args = module["build_parser"]().parse_args([
        "--repo-root", str(task), "--source-branch", "approved", "--no-run-operation"])
    ship_args = argparse.Namespace(repo_root=task, head_branch="release/local", repo="example/repository", base_branch="main", remote_name="origin", reusable_head=False)

    def github_body(*_args):
        _compete(repo)
        return head

    def promotion_body(*_args, **_kwargs):
        assert ship.ship(ship_args)["status"] == "already_shipped"
        _compete(repo)
        return {"status": "completed", "accepted_commit": head, "results": []}

    monkeypatch.setattr(ship.wait_pr_checks, "resolve_repository_name", Mock(return_value="example/repository"))
    monkeypatch.setattr(ship, "_resolve_commit", github_body)
    monkeypatch.setattr(ship, "_fresh_remote_base_head", Mock(return_value=head))
    monkeypatch.setattr(ship.git_branches, "_is_ancestor", Mock(return_value=True))
    monkeypatch.setattr(ship, "_find_merged_pull_request", Mock(return_value=None))
    monkeypatch.setattr(ship.sync, "sync_main", Mock(return_value={"head": head}))
    monkeypatch.setattr(ship, "_address_review_replies", Mock(return_value=None))
    monkeypatch.setitem(promote.__globals__, "execute_build", promotion_body)
    assert promote(args)["status"] == "ready"
    assert workflow_command.release_lock_module().release_lock_path(repo).read_bytes() == b"0"


def test_non_release_sync_does_not_take_repository_wide_lock(tmp_path, monkeypatch):
    from github_pr_workflow import sync
    repo, _, _, _ = prepare_repository_lifecycle_repo(tmp_path)
    locks = workflow_command.release_lock_module()
    main_worktree, task_worktree = tmp_path / "main", tmp_path / "task"
    assert run_git(repo, "worktree", "add", str(main_worktree), "main").returncode == 0
    assert run_git(repo, "worktree", "add", "-b", "topic", str(task_worktree), "main").returncode == 0
    args = argparse.Namespace(repo_root=task_worktree, main_branch="main", remote_name="origin", align_branch=[])
    # Ordinary task work does not even create a release lock.
    assert sync.sync_main(args)["status"] == "synced"
    assert not locks.release_lock_path(repo).exists()


@pytest.mark.parametrize("caller", ["promotion", "ship"])
def test_ship_handoff_keeps_same_process_lock(tmp_path, monkeypatch, caller):
    """Both direct calls reuse the outer lock without entering either CLI."""
    from github_pr_workflow import ship, ship_pull_request, ship_repository
    repo, _, _, _ = prepare_repository_lifecycle_repo(tmp_path)
    locks = workflow_command.release_lock_module()
    result = {
        "status": "shipped", "commit": "a" * 40, "synchronized_head": "b" * 40,
        "release_publication": {}, "deployment": {}, "finalization": {},
    }
    if caller == "promotion":
        module = runpy.run_path(str(PROMOTE_REPOSITORY))
        args = module["build_parser"]().parse_args(["--repo-root", str(repo), "--prepare-release-only"])

        def call():
            return module["_ship_after_promotion"](
                args, repo, target_commit="a" * 40,
            )
    else:
        args = ship_repository.ShipOptions(repo_root=repo, head_branch="release/local",
                                           prepared_remote_heads={"main": "b" * 40, "release/local": None})

        def call():
            return ship_repository._call_github_ship(args, repo, "a" * 40)

    def child(request):
        assert request.repo_root == repo
        assert request.head_branch == "release/local"
        assert request.commit == "a" * 40
        with locks.hold_write_lock(locks.release_lock_path(repo)) as nested:
            assert not nested.outermost
            _compete(repo)
        return result

    if caller == "promotion":
        monkeypatch.setattr(ship_repository, "ship_repository", child)
    else:
        monkeypatch.setattr(ship, "ship", child)
    monkeypatch.setattr(ship_pull_request, "main", lambda *_args: pytest.fail("direct call entered a CLI"))
    monkeypatch.setattr(runpy, "run_path", lambda *_args: pytest.fail("direct call loaded a script"))
    with locks.hold_write_lock(locks.release_lock_path(repo)) as owned:
        assert call() == result
        _compete(repo)
        owned.complete(commands_stopped=True)


@pytest.mark.parametrize(
    ("metadata", "remote_change"),
    [
        ([], None),
        (["--title", "Complete Dev Tools catalog"], None),
        (["--body", "Use explicit exclusions.\n\nPreserve deployment.\n"], None),
        (["--title", "Complete Dev Tools catalog", "--body", "Exact description"], None),
        (["--body", ""], None),
        ([], "release/local"), ([], "main"),
        ([], "lockfile"), ([], "manifest-only"), ([], "standalone-main"), ([], "standalone-staging"),
    ],
    ids=["defaults", "title", "body", "both", "empty-body", "staging-moved", "main-moved",
         "assembled-lockfile", "assembled-manifest-only", "standalone-main", "standalone-staging"],
)
def test_promote_repository_ship_after_promotion_composes_terminal_workflow(
    tmp_path: pathlib.Path,
    metadata: list[str], remote_change: str | None,
    monkeypatch: pytest.MonkeyPatch, capsys,
) -> None:
    repo, approved_head, log, _ = prepare_repository_lifecycle_repo(tmp_path)
    assert run_git(repo, "switch", "main").returncode == 0
    task = tmp_path / "worktrees" / repo.name / "approved"
    assert run_git(repo, "worktree", "add", str(task), "approved").returncode == 0
    dependency_args = []
    standalone = remote_change in {"standalone-main", "standalone-staging"}
    if standalone:
        remote_change = "main" if remote_change == "standalone-main" else "release/local"
    dependency_input = remote_change if remote_change in {"lockfile", "manifest-only"} else None
    if dependency_input:
        # The selected PR and the staged dependency declarations go through the ordinary combined release.
        remote_change = None
        assert run_git(repo, "switch", "-c", "dependency-inputs").returncode == 0
        if dependency_input == "lockfile":
            lock = {"lockfileVersion": 3, "packages": {"node_modules/demo": {"version": "1.9.0"}}}
            (repo / "package-lock.json").write_text(json.dumps(lock))
        else:
            (repo / "package.json").write_text('{"dependencies":{"demo":"^2.0.0"}}')
        assert run_git(repo, "add", ".").returncode == 0
        assert run_git(repo, "commit", "-m", "Stage dependency inputs").returncode == 0
        staging_head = run_git(repo, "rev-parse", "HEAD").stdout.strip()
        assert run_git(repo, "push", "origin", "HEAD:refs/heads/release/local").returncode == 0
        assert run_git(repo, "switch", "main").returncode == 0
        dependency_args = ["--reviewed-pr-commit", approved_head, "--include-unpublished-release", staging_head]
    late_commit = None
    if remote_change:
        assert run_git(repo, "switch", "-c", "other-release").returncode == 0
        (repo / "remote-input.txt").write_text("updated")
        assert run_git(repo, "add", ".").returncode == 0
        assert run_git(repo, "commit", "-m", "Concurrent release input").returncode == 0
        late_commit = run_git(repo, "rev-parse", "HEAD").stdout.strip()
        assert run_git(repo, "switch", "main").returncode == 0
        (task / "dependency.lock").write_text("selected")
        contract = task / ".ceratops/sdlc/sdlc.yml"
        doc = json.loads(contract.read_text().replace('"capabilities"', '"tools"'))
        doc["version"] = 5
        doc["repository"]["actions"]["bootstrap"] = {"requires": {"tools": []}, "steps": [{"run": [
            sys.executable, "-c", "import pathlib,sys; pathlib.Path(sys.argv[1]).write_text(pathlib.Path('dependency.lock').read_text())",
            str(tmp_path / "installed")]}]}
        doc["repository"]["actions"]["pre-build-checks"] = {"check-groups": {"installed": {"requires": {"tools": []},
            "check-results": {"result-owner": "operation", "product-inputs": ["*.txt", "*.lock"],
                              "check-inputs": [".ceratops/sdlc/sdlc.yml"]},
            "steps": [{"run": [sys.executable, "-c",
                "import pathlib,sys; assert pathlib.Path(sys.argv[1]).read_text()=='selected'; "
                "open(sys.argv[2],'a').write(str(pathlib.Path('remote-input.txt').exists())+'\\n')",
                str(tmp_path / "installed"), str(tmp_path / "checks")]}]}}}
        contract.write_text(json.dumps(doc))
        assert run_git(task, "add", ".").returncode == 0
        assert run_git(task, "commit", "-m", "Run locked setup before candidate checks").returncode == 0
    loaded = runpy.run_path(str(PROMOTE_REPOSITORY))
    parser = loaded["build_parser"]()
    arguments = [
        "--repo-root",
        str(task),
        "--source-branch",
        "approved",
        "--main-branch",
        "main",
        "--release-branch",
        "release/local",
        "--remote-name",
        "origin",
        "--ship-after-promotion",
        *metadata,
        *dependency_args,
        *(["--reviewed-pr-commit", run_git(task, "rev-parse", "HEAD").stdout.strip()] if remote_change == "release/local" else []),
        *(["--include-unpublished-release", late_commit] if remote_change == "release/local" else []),
    ]
    parsed = parser.parse_args(arguments)
    assert parsed.ship_after_promotion is True
    assert parsed.run_operation is None
    assert parsed.no_run_operation is False
    for conflicting in (
        ["--run-operation", "deliverables.apps.sample.actions.install"],
        ["--no-run-operation"],
    ):
        with pytest.raises(SystemExit):
            parser.parse_args([*arguments, *conflicting])
    capsys.readouterr()  # Discard the two expected argparse usage errors.

    shipped = {
        "status": "shipped",
        "repository": "example/repository",
        "commit": approved_head,
        "pr": 31,
        "url": "https://example.invalid/pull/31",
        "merge_commit": "c" * 40,
        "synchronized_head": "b" * 40,
        "release_publication": {
            "status": "published",
            "operation": "publish",
            "steps": ["publish"],
        },
        "deployment": {
            "status": "completed",
            "operation": "deliverables.apps.sample.actions.install",
            "steps": ["install"],
        },
        "finalization": {"status": "finalized"},
    }
    fetches = []
    ship_requests = []
    original_ship = loaded["repository_ship"].ship_repository
    github = loaded["repository_ship"].github_ship
    if remote_change:
        monkeypatch.setattr(github.wait_pr_checks, "resolve_repository_name", Mock(return_value="example/repo"))
        monkeypatch.setattr(github, "_enforce_actions_availability", Mock())
        monkeypatch.setattr(github.ensure_pr, "_publication_target", Mock())
        monkeypatch.setattr(github, "_find_merged_pull_request", Mock(return_value=None))
        monkeypatch.chdir(task)

    def call_ship(request):
        ship_requests.append(request)
        assert pathlib.Path.cwd() == repo and request.repo_root == repo
        if dependency_input:
            assert run_git(repo, "merge-base", "--is-ancestor", staging_head, request.commit).returncode == 0
            assert run_git(repo, "merge-base", "--is-ancestor", approved_head, request.commit).returncode == 0
            return {**shipped, "commit": request.commit}
        if remote_change:
            assert late_commit is not None
            assert run_git(repo, "rev-parse", "release/local").stdout.strip() == request.commit
            assert run_git(repo, "merge-base", "--is-ancestor", late_commit, request.commit).returncode == 0
            return original_ship(request)
        assert request.commit == approved_head
        assert run_git(repo, "rev-parse", "release/local").stdout.strip() == (
            approved_head
        )
        return shipped

    promote = importlib.import_module("promote-repository").promote if standalone else loaded["promote"]
    original_success = promote.__globals__["require_success"]
    preparation = tmp_path / "worktrees" / repo.name / "ship-release"

    def fetch_release(command, **options):
        if "fetch" in command and "--atomic" in command:
            fetches.append(command)
            if remote_change and len(fetches) == (1 if standalone else 2):
                assert not preparation.exists()
                assert run_git(repo, "push", "origin", f"{late_commit}:refs/heads/{remote_change}").returncode == 0
            if remote_change and len(fetches) == (4 if standalone else 3):
                # Simulate a completed remote merge just before the mandatory
                # post-promotion fetch. The real Ship must only sync and retire.
                assert late_commit is not None
                owner = preparation if standalone else task
                tip = run_git(repo, "rev-parse", "release/local").stdout.strip()
                assert run_git(owner, "rev-parse", "HEAD").stdout.strip() == tip
                assert run_git(repo, "merge-base", "--is-ancestor", late_commit, tip).returncode == 0
                assert run_git(repo, "push", "origin", "HEAD:refs/heads/main", "HEAD:refs/heads/release/local").returncode == 0
        return original_success(command, **options)

    monkeypatch.setitem(promote.__globals__, "require_success", fetch_release)
    if standalone:
        monkeypatch.chdir(repo)
        assert run_git(repo, "switch", "-c", "release/local", "approved").returncode == 0
        cli = runpy.run_path(str(SHIP_REPOSITORY))
        arguments = ["--repo-root", str(repo), "--head-branch", "release/local", "--reusable-head"]
        original_tip = run_git(repo, "rev-parse", "HEAD").stdout.strip()
        assert late_commit is not None
        if remote_change == "release/local":
            assert cli["main"](arguments) == 1
            assert json.loads(capsys.readouterr().err)["status"] == "release_authority_required"
            arguments.extend(["--include-unpublished-release", late_commit])
        else:
            # An exact retry cannot authorize a different, unmerged candidate.
            assert cli["main"]([*arguments, "--commit", original_tip]) == 1
            assert json.loads(capsys.readouterr().err)["status"] == "release_preparation_required"
        assert not preparation.exists()
        with monkeypatch.context() as paused:
            paused.setitem(promote.__globals__, "execute_build", Mock(return_value={
                "status": "decision_required", "decision_id": "input", "answer_schema": {"type": "string"},
            }))
            assert cli["main"](arguments) == 2
            question = json.loads(capsys.readouterr().out)
        assert pathlib.Path(question["task_worktree"]) == preparation
        assert run_git(repo, "rev-parse", "HEAD").stdout.strip() == original_tip
        resume = question["next_command"]
        assert pathlib.Path(resume[1]) == SHIP_REPOSITORY
        assert resume[2:-2] == arguments and resume[-2] == "--check-answers"
        resume[-1] = json.dumps({"input": "ready"})
        assert cli["main"](resume[2:]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["status"] == "already_shipped" and len(fetches) == 4
        assert (tmp_path / "checks").read_text().splitlines() == ["True"]
        assert not preparation.exists()
        assert run_git(repo, "show-ref", "--verify", "--quiet", "refs/heads/codex/ship-release").returncode == 1
        return
    monkeypatch.setattr(loaded["repository_ship"], "ship_repository", call_ship)
    result = promote(parsed)
    assert len(fetches) == (3 if remote_change else 2)

    if dependency_input:
        assert result["status"] == "shipped" and len(ship_requests) == 1
        return
    if remote_change:
        assert result["status"] == "already_shipped" and len(ship_requests) == 1
        assert (tmp_path / "checks").read_text().splitlines() == ["False", "True"]
        assert run_git(repo, "rev-parse", "main").stdout.strip() == result["commit"]
        assert not task.exists() and run_git(repo, "show-ref", "--verify", "--quiet", "refs/heads/approved").returncode == 1
        return
    assert result == shipped
    assert len(ship_requests) == 1
    request = ship_requests[0]
    assert request.repo_root == repo.resolve()
    assert request.head_branch == "release/local"
    assert request.base_branch == "main"
    assert request.remote_name == "origin"
    assert request.commit == approved_head
    assert request.sdlc_contract == pathlib.Path(".ceratops/sdlc/sdlc.yml")
    assert not request.deploy_operation
    assert request.reusable_head
    for flag in ("--title", "--body"):
        if flag in metadata:
            assert (
                getattr(request, flag[2:])
                == metadata[metadata.index(flag) + 1]
            )
        else:
            assert getattr(request, flag[2:]) is None
    assert request.prepared_remote_heads["main"] == run_git(repo, "rev-parse", "origin/main").stdout.strip()
    assert not log.exists()


def test_promote_repository_ship_after_promotion_preserves_blocked_state(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (
        repo,
        source_worktree,
        _,
        _release_head,
        _,
    ) = prepare_divergent_promotion_repo(tmp_path / "shipping-blocker")
    loaded = runpy.run_path(str(PROMOTE_REPOSITORY))
    blocker = {
        "status": "blocked",
        "message": "Codex review gate found one active thread.",
        "phase": "gates",
        "blocker": {
            "kind": "review_threads",
            "head_oid": "a" * 40,
            "threads": [{"thread_id": "PRRT_1", "body": "Fix this."}],
        },
    }

    def call_ship(request):
        assert request.commit == run_git(repo, "rev-parse", "release/local").stdout.strip()
        raise loaded["repository_ship"].RepositoryShipError(blocker["message"], blocker)

    promote = loaded["promote"]
    monkeypatch.setattr(loaded["repository_ship"], "ship_repository", call_ship)
    args = loaded["build_parser"]().parse_args(
        [
            "--repo-root",
            str(source_worktree),
            "--source-branch",
            "approved",
            "--ship-after-promotion",
        ]
    )
    with pytest.raises(loaded["PromotionError"]) as captured:
        promote(args)

    assert captured.value.payload == blocker
    assert source_worktree.is_dir()
    assert run_git(source_worktree, "status", "--porcelain").stdout == ""
    assert run_git(repo, "show-ref", "--verify", "refs/heads/approved").returncode == 0
    assert run_git(repo, "status", "--porcelain").stdout == ""

    original_ship_after_promotion = loaded["_ship_after_promotion"]
    monkeypatch.setattr(
        loaded["repository_ship"], "ship_repository", lambda request: {"status": "ready"},
    )
    with pytest.raises(
        loaded["PromotionError"],
        match="incomplete terminal result",
    ):
        original_ship_after_promotion(
            args,
            repo.resolve(),
            target_commit=run_git(repo, "rev-parse", "release/local").stdout.strip(),
        )

    conflict_root = tmp_path / "promotion-blocker"
    (
        conflict_repo,
        _,
        _,
        conflict_release_head,
        _,
    ) = prepare_divergent_promotion_repo(conflict_root, conflict=True)
    conflict_loaded = runpy.run_path(str(PROMOTE_REPOSITORY))
    conflict_promote = conflict_loaded["promote"]

    conflict_promote.__globals__["execute_build"] = Mock(side_effect=AssertionError("ran Build after a merge conflict"))
    conflict_args = conflict_loaded["build_parser"]().parse_args(
        [
            "--repo-root",
            str(conflict_repo),
            "--source-branch",
            "approved",
            "--ship-after-promotion",
        ]
    )
    with pytest.raises(conflict_loaded["PromotionError"]):
        conflict_promote(conflict_args)
    assert run_git(conflict_repo, "rev-parse", "release/local").stdout.strip() == (
        conflict_release_head
    )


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
    loaded = runpy.run_path(str(SHIP_REPOSITORY))
    ship = load_pr_workflow_module(monkeypatch, "ship")
    repository_ship = load_pr_workflow_module(monkeypatch, "ship_repository")
    assert run_git(tmp_path, "init").returncode == 0
    args = loaded["build_parser"]().parse_args(
        ["--repo-root", str(tmp_path), "--head-branch", "release/local", *metadata]
    )
    if not metadata:
        smoke = subprocess.run(
            [sys.executable, str(SHIP_REPOSITORY), "--help"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            check=False,
        )
        assert smoke.returncode == 0, smoke.stderr
    events: list[str] = []
    monkeypatch.setattr(ship.wait_pr_checks, "resolve_repository_name", lambda *args: "example/repository")
    monkeypatch.setattr(ship, "_resolve_commit", lambda *args: "a" * 40)
    args.prepared_remote_heads = {"main": "b" * 40, "release/local": None}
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
        repository_ship._call_github_ship(args, tmp_path, "a" * 40)
    assert events == ["availability", "producer"]


def test_repository_ship_child_runs_from_repository(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo with spaces"
    caller = tmp_path / "caller"
    repo.mkdir()
    caller.mkdir()
    monkeypatch.chdir(caller)
    code, payload = workflow_command.run_command_for_json(
        [
            sys.executable,
            "-c",
            "import json, pathlib; print(json.dumps({'cwd': str(pathlib.Path.cwd())}))",
        ],
        cwd=repo,
    )
    assert code == 0
    assert payload == {"cwd": str(repo.resolve())}
    assert pathlib.Path.cwd() == caller

    with pytest.raises(workflow_command.CommandError) as failure:
        workflow_command.run_command_for_json(
            [
                sys.executable,
                "-c",
                (
                    "import sys; print('not json'); "
                    "print('x' * 2500 + ' child import failed', file=sys.stderr); "
                    "raise SystemExit(7)"
                ),
                "--body",
                "private PR body",
            ],
            cwd=repo,
        )
    diagnostic = failure.value.payload["diagnostic"]
    assert "invalid JSON (exit code 7)" in failure.value.payload["message"]
    assert diagnostic["command"][-2:] == ["--body", "<redacted>"]
    assert diagnostic["exit_code"] == 7
    assert diagnostic["stderr_tail"][-1].endswith("child import failed")
    assert sum(map(len, diagnostic["stderr_tail"])) <= 2048
    assert diagnostic["stdout_tail"] == ["not json"]
    assert "line 1, column 1" in diagnostic["output_error"]

    with pytest.raises(workflow_command.CommandError) as non_object:
        workflow_command.run_command_for_json([sys.executable, "-c", "print('[1]')"], cwd=repo)
    assert "non-object" in non_object.value.payload["message"]
    assert non_object.value.payload["diagnostic"]["output_error"] == (
        "expected an object, received list"
    )


@pytest.mark.parametrize("outcome", ["shipped", "blocked", "error"])
def test_ship_cli_and_callable_share_inputs_results_and_clean_exit(tmp_path, monkeypatch, capsys, outcome):
    """Only the public adapter translates the same callable result into JSON."""
    module = importlib.reload(importlib.import_module("github_pr_workflow.ship_repository"))
    cli = runpy.run_path(str(SHIP_REPOSITORY))
    repo, _, _, _ = prepare_repository_lifecycle_repo(tmp_path)
    options = module.ShipOptions(repo_root=repo, head_branch="release/local")
    arguments = ["--repo-root", str(repo), "--head-branch", "release/local"]
    parsed_options = vars(cli["build_parser"]().parse_args(arguments))
    assert parsed_options.pop("diagnostic_action") == "ship"
    assert parsed_options.pop("diagnostic_repo_root") is None
    assert parsed_options == vars(options)
    payload = {
        "status": outcome, "message": "ordinary cause or decision",
        "candidate": "current", "completed": ["source-check"],
        "remaining": ["ship"], "question": "Correct the reported finding?",
        "evidence": {"file": "check-result.json"},
        "next_action": {"command": "ship-repository.py", "answer": "corrected source"},
    }
    head = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    payload.update(commit=head, synchronized_head=head)
    received = []

    def body(request, *_args):
        received.append(vars(request))
        _compete(repo)
        if outcome == "blocked":
            raise module.RepositoryShipError(payload["message"], payload)
        if outcome == "error":
            raise ValueError(payload["message"])
        return {**payload, "status": "shipped"}

    monkeypatch.setattr(module, "_prepare_operation_batch", Mock())
    monkeypatch.setattr(module, "_call_github_ship", body)
    monkeypatch.setattr(module, "retire_shipped_work", Mock(return_value={"status": "completed"}))
    for _ in range(2):
        if outcome in {"blocked", "error"}:
            with pytest.raises((module.RepositoryShipError, ValueError)) as raised:
                module.ship_repository(options)
            expected = workflow_command.describe_command_failure(raised.value)
        else:
            expected = module.ship_repository(options)
        assert capsys.readouterr().out == ""  # No JSON transport for a direct call.
        code = cli["main"](arguments)
        output = capsys.readouterr()
        assert code == {"shipped": 0, "pending_work": 2, "blocked": 1, "error": 1}[outcome]
        assert json.loads(output.err if code == 1 else output.out) == expected
        assert received[-2:] == [vars(options), {**vars(options), "command_arguments": arguments}]
        # A caller may correct code now; a separate process can own the release.
        assert workflow_command.release_lock_module().release_lock_path(repo).read_bytes() == b"0"


@pytest.mark.parametrize("unknown_stop", [False, True])
def test_operation_runner_reports_command_shutdown_to_release_owner(tmp_path, monkeypatch, unknown_stop):
    import repository_operation as operations

    repo, _, _, _ = prepare_repository_lifecycle_repo(tmp_path)
    commit = operations.repository_commit(repo)
    prepared = operations.PreparedOperation(
        repo_root=repo, operation="repository.actions.pre-build-checks.check-groups.tests",
        category="pre-build-checks", check_phase="pre-build", check_group="tests",
        commit=commit, prerequisites={},
        steps=tuple(operations.PreparedStep(index, (name,), repo)
                    for index, name in enumerate(("fixture", "dependent"))),
    )
    original_run = operations.run_progress_command
    attempted = []

    def run(argv, **kwargs):
        if argv[0] not in {"fixture", "dependent"}:
            return original_run(argv, **kwargs)
        attempted.append(argv[0])
        if unknown_stop:
            raise OSError("command launcher lost its outcome")
        return subprocess.CompletedProcess(argv, 7, "", "source test failed")

    monkeypatch.setattr(operations, "run_progress_command", run)
    for _ in range(2):
        with workflow_command.release_write_context(repo):
            result = operations.execute_prepared_operation(prepared)
            assert result["status"] == "validation_failed"
        assert attempted[-1] == "fixture" and "dependent" not in attempted
        lock_path = workflow_command.release_lock_module().release_lock_path(repo)
        assert lock_path.read_bytes() == (b"1" if unknown_stop else b"0")
        if unknown_stop:
            with workflow_command.release_write_context(repo, confirm_stopped=True):
                pass


@pytest.mark.parametrize("boundary", ["before-read", "after-read", "after-ref"])
def test_expected_release_commit_blocks_external_changes(tmp_path, monkeypatch, boundary):
    from unittest.mock import Mock

    import git_branch_operations as branches

    repo, task, _, release_head, _ = prepare_divergent_promotion_repo(tmp_path / "guarded")
    target = branches.merge_release_into_task(task, release_head)
    if boundary == "after-ref":
        # Exactly the durable state left after update-ref and before read-tree.
        assert run_git(repo, "update-ref", "refs/heads/release/local", target, release_head).returncode == 0
        for _ in range(2):
            branches.fast_forward_branch(repo, target, expected_old_commit=release_head)
        assert run_git(repo, "status", "--porcelain").stdout == ""
        assert run_git(repo, "rev-parse", "HEAD").stdout.strip() == target
        return

    (repo / "external.txt").write_text("another writer\n")
    assert run_git(repo, "add", "external.txt").returncode == 0
    assert run_git(repo, "commit", "-m", "external change").returncode == 0
    external = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    for _ in range(2):
        with monkeypatch.context() as patch:
            if boundary == "after-read":
                # Simulate another writer after the initial read. The native
                # update-ref comparison must still reject its stale old value.
                patch.setattr(branches, "_branch_head", Mock(side_effect=[release_head, target]))
            with pytest.raises((branches.PromotionError, workflow_command.CommandError)):
                branches.fast_forward_branch(repo, target, expected_old_commit=release_head)
        assert run_git(repo, "rev-parse", "HEAD").stdout.strip() == external
        assert (repo / "external.txt").read_text() == "another writer\n"
        assert run_git(repo, "status", "--porcelain").stdout == ""
