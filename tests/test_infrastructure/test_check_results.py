from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.metadata
import json
import os
import pathlib
import platform
import runpy
import shutil
import subprocess
import sys
import uuid
from contextlib import nullcontext
from typing import Any

import pytest

from scripts.testing.read_check_environment import read_environment, scoped_variable

ROOT = pathlib.Path(__file__).resolve().parents[2]


def test_old_whole_check_conversion_keeps_the_latest_entry_without_retesting(tmp_path, monkeypatch):
    from reuse_test_results import consolidate_result_files

    context = _context(tmp_path)
    writer = runpy.run_path(str(ROOT / "scripts/result_records.py"))
    context["scope"]["worktree"] = hashlib.sha256(str(tmp_path.resolve()).encode()).hexdigest()
    context["fingerprint"] = hashlib.sha256(writer["canonical"]({key: value for key, value in context.items()
        if key not in {"fingerprint", "workVersion", "qualificationLevel"}})).hexdigest()
    monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", json.dumps(context))
    current = writer["CurrentCheckResults"](tmp_path)
    calls = []
    paths = []
    for status in (1, 0):
        identity = str(uuid.uuid4())
        path = current.path.parent.parent / f"{identity}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        args = _request(path)
        args.result_id = identity
        def execute_status(status=status):
            calls.append(status)
            return status
        assert writer["run_recorded_check"](
            execute_status, args, {}, repo_root=tmp_path,
        ) == status
        paths.append(path)
    original = json.loads(paths[-1].read_text())
    for _ in range(2):
        report = consolidate_result_files(tmp_path)
        assert report["status"] == "completed" and all(not path.exists() for path in paths)
        assert writer["CurrentCheckResults"](tmp_path).records("repository-check") == [original]
    assert calls == [1, 0]


@pytest.mark.parametrize("boundary", ["before-delete", "after-delete"])
def test_saved_success_finishes_report_cleanup_without_repeating_tests(
    test_runner_module, tmp_path, monkeypatch, capsys, boundary,
):
    from tests.test_infrastructure.test_test_reuse import (
        _acceptance_repository,
        _acceptance_test,
    )

    root = _acceptance_repository(tmp_path)
    counter = tmp_path / "effects"
    _acceptance_test(root, "cleanup", counter)
    monkeypatch.chdir(root)
    context = _context(root)
    monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", json.dumps(context))
    writer = runpy.run_path(str(ROOT / "scripts/result_records.py"))
    current = writer["CurrentCheckResults"](root)
    identity = str(uuid.uuid4())
    diagnostic = root / ".test-diagnostics/pytest-failure.json"
    arguments = ["--all", "--result-file", str(current.path), "--result-id", identity,
                 "--candidate-id", "1" * 40, "--check-id", "repository.actions.pre-build-checks.check-groups.tests",
                 "--check-version", "2" * 64]
    request = test_runner_module.diagnostic_request(test_runner_module.parse_request(arguments)[0])
    diagnostic.parent.mkdir(parents=True)
    diagnostic.write_text(json.dumps({"schema": test_runner_module.PYTEST_DIAGNOSTIC_SCHEMA,
        "cwd": str(root), "request": request, "exit_code": 1, "stdout": "old failure", "stderr": ""}))
    unlink = pathlib.Path.unlink

    def interrupted(path, *args, **kwargs):
        if path == diagnostic and boundary == "before-delete":
            raise OSError("interrupted report cleanup")
        unlink(path, *args, **kwargs)
        if path == diagnostic and boundary == "after-delete":
            raise OSError("interrupted report cleanup")

    with monkeypatch.context() as patch:
        patch.setattr(pathlib.Path, "unlink", interrupted)
        assert test_runner_module.execute(arguments, repo_root=root) == 2
    capsys.readouterr()
    saved = writer["CurrentCheckResults"](root).records("repository-check")
    assert saved[0]["status"] == "passed" and saved[0]["result_id"] == identity
    for _ in range(2):
        assert test_runner_module.execute(arguments, repo_root=root) == 0
        assert not diagnostic.exists()
    assert counter.read_text().splitlines() == ["cleanup"]
    # Inspecting the runner leaves the report alone. Reusing a successful
    # test command clears it even if a different test wrote it.
    diagnostic.parent.mkdir(parents=True, exist_ok=True)
    diagnostic.write_text(json.dumps({"schema": test_runner_module.PYTEST_DIAGNOSTIC_SCHEMA,
        "cwd": str(root), "request": {"targets": ["unrelated"]}, "exit_code": 1}))
    assert test_runner_module.execute(["--describe-test-results"], repo_root=root) == 0
    assert diagnostic.exists()
    assert test_runner_module.execute(arguments, repo_root=root) == 0
    assert not diagnostic.parent.exists() and counter.read_text().splitlines() == ["cleanup"]


def _current_outcome(identity: str, status: str = "passed") -> dict[str, Any]:
    return {"result_id": identity, "status": status, "check_version": "original-check",
            "qualificationLevel": "beta", "inputs": {"source": "original",
            "check_inputs": {"test.py": "original-test"}}}


def test_current_results_replace_one_check_and_keep_other_targets(
    check_writer, tmp_path, monkeypatch,
):
    _context(tmp_path)
    store = check_writer["CurrentCheckResults"](tmp_path)
    linux, windows = {"os": "linux"}, {"os": "windows"}
    store.put("pytest", "test_a", linux, _current_outcome("failed-a", "failed"))
    store.put("pytest", "test_b", linux, _current_outcome("passed-b"))
    store.put("pytest", "test_a", windows, _current_outcome("windows-a"))
    corrected = _current_outcome("corrected-a")
    corrected["inputs"]["source"] = "fixed"
    store.put("pytest", "test_a", linux, corrected)
    fresh = check_writer["CurrentCheckResults"](tmp_path)
    assert {item["result_id"] for item in fresh.records("pytest", target=linux)} == {"corrected-a", "passed-b"}
    assert fresh.records("pytest", target=windows)[0]["result_id"] == "windows-a"
    assert fresh.path.name == "check_results.json"
    assert list(fresh.path.parent.iterdir()) == [fresh.path]
    assert len(fresh.path.read_bytes().splitlines()) == 4
    fresh.rewrite_current_results()
    assert len(json.loads(fresh.path.read_text())["entries"]) == 3
    fresh.remove_deleted("pytest", {"test_b"}, linux)
    assert fresh.records("pytest", target=linux) == [corrected]
    assert fresh.records("pytest", target=windows)[0]["result_id"] == "windows-a"


@pytest.mark.parametrize("boundary", ["before-append", "before-flush", "after-flush", "before-replace", "after-replace"])
def test_current_results_preserve_saved_outcomes_after_interrupted_write(
    check_writer, tmp_path, monkeypatch, boundary,
):
    _context(tmp_path)
    store = check_writer["CurrentCheckResults"](tmp_path)
    target = {"os": "linux"}
    store.put("pytest", "test_a", target, _current_outcome("a"))
    replace = os.replace
    fsync = os.fsync

    def interrupted(*arguments):
        if boundary == "after-replace":
            replace(*arguments)
        elif boundary == "after-flush":
            fsync(*arguments)
        raise OSError("interrupted result write")

    with monkeypatch.context() as scoped:
        if boundary.endswith("replace"):
            store.put("pytest", "test_b", target, _current_outcome("b", "failed"))
            scoped.setattr(os, "replace", interrupted)
            with pytest.raises(OSError, match="interrupted result write"):
                store.rewrite_current_results()
        else:
            if boundary == "before-append":
                scoped.setattr(store, "_append_results", interrupted)
            else:
                scoped.setattr(os, "fsync", interrupted)
            with pytest.raises(OSError, match="interrupted result write"):
                store.put("pytest", "test_b", target, _current_outcome("b", "failed"))
    for _ in range(2):
        fresh = check_writer["CurrentCheckResults"](tmp_path)
        identities = {item["result_id"] for item in fresh.records("pytest")}
        assert identities == ({"a"} if boundary == "before-append" else {"a", "b"})
        fresh.rewrite_current_results()
        assert not fresh.pending.exists()
    fresh.put("pytest", "test_b", target, _current_outcome("b", "failed"))
    assert {item["result_id"] for item in fresh.records("pytest")} == {"a", "b"}


def test_current_results_discard_incomplete_replacement_without_losing_results(
    check_writer, tmp_path,
):
    _context(tmp_path)
    store = check_writer["CurrentCheckResults"](tmp_path)
    store.put("pytest", "test_a", {}, _current_outcome("saved"))
    store.pending.write_bytes(b'{"entries":')
    fresh = check_writer["CurrentCheckResults"](tmp_path)
    assert fresh.records("pytest")[0]["result_id"] == "saved"
    assert fresh.pending.exists()
    fresh.rewrite_current_results()
    assert not fresh.pending.exists()
    original = fresh.path.read_bytes()
    with fresh.path.open("ab") as stream:
        stream.write(b'{"unfinished":')
    reader = check_writer["CurrentCheckResults"](tmp_path)
    with pytest.raises(ValueError, match="Unfinished trailing"):
        reader.records("pytest")
    assert fresh.path.read_bytes() != original
    for _ in range(2):
        reader.rewrite_current_results()
        assert reader.records("pytest")[0]["result_id"] == "saved"
        assert reader.path.read_bytes() == original
    with fresh.path.open("ab") as stream:
        stream.write(b'{"broken":}\n')
    with pytest.raises(ValueError, match="Malformed complete"):
        check_writer["CurrentCheckResults"](tmp_path)


def test_current_results_refresh_after_child_and_keep_worktrees_separate(
    check_writer, tmp_path,
):
    _context(tmp_path)
    first = check_writer["CurrentCheckResults"](tmp_path)
    first.put("pytest", "test_a", {}, _current_outcome("a"))
    child = check_writer["CurrentCheckResults"](tmp_path)
    child.put("repository-check", "lint", {}, _current_outcome("lint"))
    first.put("pytest", "test_b", {}, _current_outcome("b"))
    assert first.records("repository-check")[0]["result_id"] == "lint"
    child.rewrite_current_results()
    assert {item["result_id"] for item in first.records("pytest")} == {"a", "b"}
    other = tmp_path / "other"
    other.mkdir()
    _context(other)
    second = check_writer["CurrentCheckResults"](other)
    second.put("pytest", "test_a", {}, _current_outcome("other-a"))
    assert first.path != second.path
    assert {item["result_id"] for item in first.records("pytest")} == {"a", "b"}
    assert second.records("pytest")[0]["result_id"] == "other-a"


@pytest.fixture(params=["portable", "standard"])
def check_writer(request: pytest.FixtureRequest, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    path = ROOT / (
        "scripts/result_records.py" if request.param == "portable"
        else "skills/ceratops-repo-lifecycle/references/templates/run-tests.py.tmpl"
    )
    if request.param == "standard":
        monkeypatch.syspath_prepend(str(ROOT / "skills/ceratops-repo-lifecycle/scripts"))
        from ceratops_repo_compatibility_engine.compatibility_contract import load_compatibility_contract
        from ceratops_repo_compatibility_engine.generate_test_script import record_generated_runner

        contract = load_compatibility_contract()
        source = path.read_text().replace("__TEST_TARGETS__", "['test_probe.py']")
        generated = tmp_path / contract["surfaces"]["python_test_runner"]["path"]
        planned = {tmp_path / contract["surfaces"]["validation_project"]["path"]: ""}
        record_generated_runner(tmp_path, contract, source, planned)
        for output, content in planned.items():
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(content, encoding="utf-8")
        return runpy.run_path(str(generated))
    return runpy.run_path(str(path))


def _request(path: pathlib.Path, result_id: str = "attempt-1") -> argparse.Namespace:
    return argparse.Namespace(
        result_file=path, result_id=result_id, candidate_id="1" * 40,
        check_id="repository.actions.pre-build-checks.check-groups.tests", check_version="2" * 64,
        repair_unaccepted_result=False, probe_command=None,
    )


def test_repository_checks_share_current_file_with_individual_tests(check_writer, tmp_path, monkeypatch):
    context = _context(tmp_path)
    reader = runpy.run_path(str(ROOT / "skills/ceratops-repo-lifecycle/scripts/retain_check_results.py"))
    context["fingerprint"] = reader["fingerprint"](context)
    monkeypatch.setenv(check_writer["CHECK_CONTEXT_ENV"], json.dumps(context))
    current = check_writer["CurrentCheckResults"](tmp_path)
    current.put("pytest", "original_test", {}, _current_outcome("original-pass"))
    calls = []
    args = _request(current.path)
    for status, identity in ((1, "failed-run"), (0, "corrected-run")):
        args.result_id = identity
        def execute_status(identity=identity, status=status):
            calls.append(identity)
            return status
        assert check_writer["run_recorded_check"](
            execute_status, args, {}, repo_root=tmp_path,
        ) == status
    assert check_writer["run_recorded_check"](
        lambda: pytest.fail("saved success must not execute again"), args, {}, repo_root=tmp_path,
    ) == 0
    assert calls == ["failed-run", "corrected-run"]
    saved = reader["read_check_result"](current.path, "corrected-run")
    assert saved["status"] == "passed"
    stored = current.records("repository-check")[0]
    assert "checks" not in stored and "check_summary" not in stored
    assert reader["result_reference"](current.path, "corrected-run")["sha256"] == hashlib.sha256(reader["canonical"](stored)).hexdigest()
    shared = runpy.run_path(str(ROOT / "skills/sections/scripts/store_check_results.py"))["CurrentCheckResults"](tmp_path)
    assert shared.records("pytest")[0]["result_id"] == "original-pass"
    assert shared.records("repository-check") == [stored]
    assert list(current.path.parent.iterdir()) == [current.path]

    current.rewrite_current_results()
    assert shared.records("pytest")[0]["result_id"] == "original-pass"
    old = current.path.stat()
    replacement = json.loads(current.path.read_bytes())
    test_entry = next(entry for entry in replacement["entries"].values() if entry["kind"] == "pytest")
    test_entry["record"]["result_id"] = "corrected-test-pass-with-a-larger-record"
    # Replace the bytes in place to simulate a compacted file getting an old
    # inode on every test platform, without depending on allocator timing.
    current.path.write_bytes(check_writer["canonical"](replacement))
    replaced = current.path.stat()
    assert replaced.st_ino == old.st_ino and replaced.st_size > old.st_size
    for store in (current, shared):
        assert store.records("pytest")[0]["result_id"] == "corrected-test-pass-with-a-larger-record"
        assert store.records("repository-check") == [stored]


def _context(root: pathlib.Path) -> dict[str, Any]:
    (root / "source.py").write_text("source input\n")
    (root / "checks.py").write_text("check input\n")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    def digest(name: str) -> str:
        return hashlib.sha256((root / name).read_bytes()).hexdigest()
    return {
        "schema": "ceratops-repository-check-inputs.v1",
        "group": "repository.actions.pre-build-checks.check-groups.tests",
        "scope": {"operation": "repository.actions.pre-build-checks.check-groups.tests", "stage": "tests", "cwd": ".",
                  "inputRules": {"product-inputs": ["source*.py"], "check-inputs": ["checks.py"],
                                 "dependencies": [], "environment": [], "tools": []}},
        "qualificationLevel": "beta", "workVersion": "1" * 40, "checkVersion": "2" * 64,
        "productInputs": {"source.py": digest("source.py")},
        "checkInputs": {"checks.py": digest("checks.py")},
        "arguments": ["uv", "run", "scripts/run-tests.py"], "dependencies": {},
        "environment": {"platform": platform.system(), "architecture": platform.machine(),
                        "variables": {}, "tools": {}, "runtime": {}},
        "fingerprint": "3" * 64,
    }


@pytest.mark.parametrize("boundary", ["before", "after"])
def test_path_equivalent_outcomes_survive_interrupted_replacement(
    check_writer: dict[str, Any], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
    boundary: str,
) -> None:
    """PATH-only differences neither rewrite acceptance nor hide later failures."""
    monkeypatch.syspath_prepend(str(ROOT / "skills/ceratops-repo-lifecycle/scripts"))
    monkeypatch.chdir(tmp_path)
    context = _context(tmp_path)
    rules = context["scope"]["inputRules"]
    rules.update({"environment": ["PATH"], "tools": ["uv", sys.executable]})
    read_environment = runpy.run_path(str(
        ROOT / "skills/ceratops-repo-lifecycle/scripts/read_check_environment.py"
    ))["read_environment"]
    reader = runpy.run_path(str(
        ROOT / "skills/ceratops-repo-lifecycle/scripts/retain_check_results.py"
    ))
    store = reader["CheckResultStore"](tmp_path)

    def save_attempt(code: int) -> tuple[pathlib.Path, dict[str, Any]]:
        inputs = copy.deepcopy(context)
        inputs["environment"] = read_environment(tmp_path, rules, runtime=False)
        inputs["fingerprint"] = reader["fingerprint"](inputs)
        monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", json.dumps(inputs))
        result_id = str(uuid.uuid4())
        path = store.current.path
        assert check_writer["run_recorded_check"](lambda: code, _request(path, result_id), {}) == code
        return path, inputs

    context["qualificationLevel"] = "alpha"
    original_path, original_inputs = save_attempt(0)
    context["qualificationLevel"] = "beta"
    beta = {**original_inputs, "qualificationLevel": "beta"}
    beta["fingerprint"] = reader["fingerprint"](beta)
    inherited = store.select(beta, check_id=beta["group"])
    assert inherited["decision"] == "reuse"
    assert inherited["record"]["inputs"]["qualificationLevel"] == "alpha"
    assert inherited["record"]["result_id"] == store.current.records("repository-check")[0]["result_id"]
    monkeypatch.setenv("PATH", str(tmp_path / ".git/empty-path") + os.pathsep + os.environ["PATH"])
    failure_path, current_inputs = save_attempt(7)
    assert original_inputs["fingerprint"] != current_inputs["fingerprint"]
    replace = os.replace
    replacements = []

    def interrupt(source, destination):
        if pathlib.Path(destination) != original_path:
            return replace(source, destination)
        replacements.append(destination)
        if len(replacements) == 1:
            return replace(source, destination)
        if boundary == "after":
            replace(source, destination)
        raise OSError("interrupted replacement")

    with monkeypatch.context() as scoped:
        scoped.setattr(os, "replace", interrupt)
        assert check_writer["run_recorded_check"](
            lambda: 0, _request(original_path, str(uuid.uuid4())), {},
        ) == 2
    fresh = reader["CheckResultStore"](tmp_path)
    result = fresh.select(current_inputs, check_id="repository.actions.pre-build-checks.check-groups.tests")
    # The finished result was flushed before either final-compaction boundary.
    assert result["decision"] == "reuse"
    assert failure_path == original_path
    assert len(fresh.current.records("repository-check")) == 1


@pytest.mark.parametrize("outcome", ["passed", "failed", "interrupted", "system_exit"])
def test_declared_writer_preserves_actual_attempt_and_original_timing(
    check_writer: dict[str, Any], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    context = _context(tmp_path)
    monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", json.dumps(context))
    path = tmp_path / ".git/result.json"
    request = _request(path)
    calls: list[str] = []

    def actual_check() -> int:
        calls.append("executed")
        running = json.loads(path.read_text())
        assert running["status"] == "running"
        assert running["execution"]["finishedAt"] is None
        if outcome == "interrupted":
            raise KeyboardInterrupt
        if outcome == "system_exit":
            raise SystemExit(7)
        return 0 if outcome == "passed" else 7

    run = check_writer["run_recorded_check"]
    assert run(actual_check, request, {"targets": ["checks.py"]},
               checks=lambda: [{"id": "actual-check", "status": outcome}]) == {
                   "passed": 0, "failed": 7, "interrupted": 130, "system_exit": 7,
               }[outcome]
    saved = path.read_bytes()
    record = json.loads(saved)
    assert record["inputs"] == context
    assert record["result_id"] == "attempt-1" and record["check_version"] == "2" * 64
    assert record["execution"]["finishedAt"] >= record["execution"]["startedAt"]
    assert record["execution"]["durationSeconds"] >= 0
    assert "checks" not in record and "workerPid" not in record["execution"]
    assert {"id": "actual-check", "status": outcome} in record["check_summary"]["checks"]
    assert run(actual_check, request, {"targets": ["checks.py"]}) == (0 if outcome == "passed" else 2)
    assert calls == ["executed"] and path.read_bytes() == saved


def test_complete_suite_summary_omits_duplicate_local_links(check_writer, tmp_path, monkeypatch):
    from unittest.mock import Mock

    monkeypatch.chdir(tmp_path)
    context = _context(tmp_path)
    reader = runpy.run_path(str(ROOT / "skills/ceratops-repo-lifecycle/scripts/retain_check_results.py"))
    context["fingerprint"] = reader["fingerprint"](context)
    monkeypatch.setenv(check_writer["CHECK_CONTEXT_ENV"], json.dumps(context))
    facts = {"source.py": "a" * 64}
    group = hashlib.sha256(check_writer["canonical"](facts).rstrip(b"\n")).hexdigest()
    observed: list[dict[str, Any]] = [
        {"kind": "pytest", "id": f"tests/test_suite.py::test_example[{index:04d}]",
         "status": "passed", "result_id": f"original-{index}", "check_version": "b" * 64,
         "qualificationLevel": "beta", "inputs_digest": "c" * 64,
         "phases": {"setup": "passed", "call": "passed", "teardown": "passed"},
         "path": "ceratops/results/" + "worktree/" * 90 + "check_results.json", "sha256": "d" * 64}
        for index in range(3500)
    ]
    children: dict[str, Any] = {"schema": "ceratops-check-summary.v1", "inputGroups": {group: facts},
                "checkGroups": {group: facts}, "checks": [
                    {**item, "inputGroup": group, "checkGroup": group} for item in observed
                ]}
    original = copy.deepcopy(children)
    path = tmp_path / ".git/result.json"
    request = _request(path)
    calls = []
    def execute():
        calls.append("executed")
        return 0
    assert check_writer["run_recorded_check"](
        execute, request, {}, checks=lambda: observed, summary=lambda: children,
    ) == 0
    saved = path.read_bytes()
    record = reader["read_check_result"](path)
    assert "checks" not in record and children == original
    exported = [item for item in record["check_summary"]["checks"] if item.get("kind") == "pytest"]
    assert exported == [{key: value for key, value in item.items() if key not in {"path", "sha256"}}
                        for item in children["checks"]]
    duplicate = copy.deepcopy(record)
    duplicate["check_summary"]["checks"][:len(children["checks"])] = children["checks"]
    assert len(saved) < reader["MAX_RECORD_BYTES"]
    assert len(saved) * 2 < len(reader["canonical"](duplicate))
    assert check_writer["run_recorded_check"](
        lambda: pytest.fail("repeated accepted work"), request, {},
    ) == 0
    assert path.read_bytes() == saved and calls == ["executed"]
    # Without complete embedded facts, a local reference must remain available.
    incomplete = {**children, "checks": [observed[0]]}
    assert check_writer["summarize_check_result"]({}, incomplete)["checks"] == [observed[0]]

    # A filtered local pass is newer, but only the committed pass matches
    # the full suite. The parent must retain the exact result it selected.
    current = check_writer["CurrentCheckResults"](tmp_path)
    target = {"platform": platform.system(), "architecture": platform.machine()}
    selected = {**children["checks"][0], "completed_ns": 1, "reused": True}
    local = {"nodeid": selected["id"], "result_id": "filtered", "outcome": "passed",
             "completed_ns": 2, "inputs_digest": "e" * 64, "inputs": {"check_inputs": facts}}
    current.put("pytest", selected["id"], target, local)
    report = Mock(return_value={**children, "checks": [selected]})
    request = _request(current.path, "whole-suite")
    for _ in range(2):
        assert check_writer["run_recorded_check"](execute, request, {}, summary=report) == 0
    report.assert_called_once()
    saved_suite = reader["read_check_result"](current.path, request.result_id)["check_summary"]
    included = saved_suite["checks"][0]
    assert included["result_id"] == selected["result_id"] and included["reused"]
    assert saved_suite["checkGroups"][included["checkGroup"]] == facts
    assert current.records("pytest", target=target) == [local]
    # Replacing the suite drops its obsolete reference, never the local outcome.
    assert check_writer["run_recorded_check"](execute, _request(current.path, "other-suite"), {}) == 0
    assert current.records("pytest") == [local]
    for newer in ({"outcome": "failed"}, {"inputs_digest": selected["inputs_digest"]},
                  {"completed_ns": 2 ** 63 - 1}):
        current.put("pytest", selected["id"], target, {**local, **newer})
        assert check_writer["run_recorded_check"](execute, request, {}, summary=report) == 2
        assert current.records("pytest") == [{**local, **newer}]


def test_compact_repository_summary_keeps_scope_inputs_and_original_result(
    check_writer: dict[str, Any], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    context = _context(tmp_path)
    monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", json.dumps(context))
    path = tmp_path / ".git/result.json"
    request = _request(path)
    observed = [{"id": "optional-probe", "status": "skipped", "required": False,
                 "reason": "This repository has no optional service."}]
    assert check_writer["run_recorded_check"](lambda: 0, request, {}, checks=lambda: observed) == 0
    record = json.loads(path.read_bytes())
    summary = record["check_summary"]
    own = next(check for check in summary["checks"] if check.get("kind") == "repository-check")
    assert summary["inputGroups"][own["inputGroup"]] == context
    assert own["result_id"] == record["result_id"]
    assert own["check_version"] == record["check_version"]
    assert own["qualificationLevel"] == "beta" and own["status"] == "passed"
    assert observed[0] in summary["checks"]
    exists, reopened = check_writer["read_result"](path)
    assert exists and reopened["check_summary"] == summary


@pytest.mark.parametrize("mutation", ["changed", "added", "deleted", "dependency", "environment", "tool", "runtime"])
@pytest.mark.parametrize("boundary", ["before", "after"])
def test_declared_writer_rejects_input_drift_at_each_execution_boundary(
    check_writer: dict[str, Any], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
    mutation: str, boundary: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    context = _context(tmp_path)
    replacement_tool = None
    if mutation == "dependency":
        (tmp_path / "dependency.lock").write_text("locked")
        context["scope"]["inputRules"]["dependencies"] = ["dependency.lock"]
        context["dependencies"] = {"dependency.lock": hashlib.sha256(b"locked").hexdigest()}
    if mutation == "environment":
        context["scope"]["inputRules"]["environment"] = ["CHECK_INPUT"]
        monkeypatch.setenv("CHECK_INPUT", "before")
        context["environment"]["variables"] = {
            "CHECK_INPUT": hashlib.sha256(check_writer["canonical"]("before")).hexdigest(),
        }
    if mutation == "tool":
        original_tool = shutil.which("uv")
        replacement_tool = shutil.which("rg")
        assert original_tool is not None and replacement_tool is not None
        shutil.copy2(original_tool, tmp_path / ".git/tool.exe")
        context["scope"]["inputRules"]["tools"] = [".git/tool.exe"]
        context["environment"] = read_environment(tmp_path, context["scope"]["inputRules"], runtime=False)
    if mutation == "runtime":
        context["environment"]["runtime"] = {
            "python": platform.python_version(), "implementation": platform.python_implementation(),
            "packages": sorted([d.metadata["Name"].lower(), d.version] for d in importlib.metadata.distributions()),
        }

    def change_inputs() -> None:
        if mutation == "changed":
            (tmp_path / "source.py").write_text("changed")
        elif mutation == "added":
            (tmp_path / "source-added.py").write_text("new")
        elif mutation == "deleted":
            (tmp_path / "source.py").unlink()
        elif mutation == "dependency":
            (tmp_path / "dependency.lock").write_text("changed")
        elif mutation == "environment":
            monkeypatch.setenv("CHECK_INPUT", "after")
        elif mutation == "tool":
            assert replacement_tool is not None
            shutil.copy2(replacement_tool, tmp_path / ".git/tool.exe")
        else:
            monkeypatch.setattr(platform, "python_version", lambda: "0.0.0")

    monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", json.dumps(context))
    if boundary == "before":
        change_inputs()
    called: list[bool] = []

    def actual_check() -> int:
        called.append(True)
        change_inputs()
        return 0

    path = tmp_path / ".git/result.json"
    assert check_writer["run_recorded_check"](actual_check, _request(path), {}) == 2
    assert called == ([] if boundary == "before" else [True])
    if path.exists():
        assert json.loads(path.read_text())["status"] == "failed"
    else:
        assert boundary == "before"


@pytest.mark.parametrize("boundary", ["before_running", "after_running", "before_completed", "after_completed"])
def test_declared_writer_interrupted_effects_never_invent_an_execution(
    check_writer: dict[str, Any], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
    boundary: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", json.dumps(_context(tmp_path)))
    run = check_writer["run_recorded_check"]
    write = run.__globals__["write_result"]
    calls: list[bool] = []

    def actual_check() -> int:
        calls.append(True)
        return 0

    def fault(path: pathlib.Path, value: dict[str, Any], *, exclusive: bool) -> None:
        effect = "running" if exclusive else "completed"
        if boundary == "before_" + effect:
            raise OSError("interrupted before result effect")
        write(path, value, exclusive=exclusive)
        if boundary == "after_" + effect:
            raise OSError("interrupted after result effect")

    monkeypatch.setitem(run.__globals__, "write_result", fault)
    path = tmp_path / ".git/result.json"
    assert run(actual_check, _request(path), {}) == 2
    assert calls == ([] if boundary.endswith("running") else [True])
    monkeypatch.setitem(run.__globals__, "write_result", write)
    if path.exists():
        saved = path.read_bytes()
        assert run(lambda: pytest.fail("replayed original attempt"), _request(path), {}) == (
            0 if boundary == "after_completed" else 2
        )
        assert path.read_bytes() == saved
    else:
        assert run(actual_check, _request(path), {}) == 0


def test_custom_runner_exposes_existing_result_interface_without_changing_selection(
    test_runner_module: Any, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    context = _context(tmp_path)
    monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", json.dumps(context))
    path = tmp_path / ".git/result.json"
    args = ["--result-file", str(path), "--result-id", "attempt-1", "--candidate-id", "1" * 40,
            "--check-id", "repository.actions.pre-build-checks.check-groups.tests", "--check-version", "2" * 64,
            "--probe-command", json.dumps([sys.executable, "-c", "pass"])]
    assert test_runner_module.execute(args, repo_root=tmp_path) == 0
    saved = path.read_bytes()
    assert json.loads(saved)["status"] == "passed"
    assert test_runner_module.execute(args, repo_root=tmp_path) == 0
    assert path.read_bytes() == saved


@pytest.mark.parametrize("fault", ["missing_level", "wrong_version", "invalid_level", "invalid_level_list"])
def test_incomplete_execution_scope_never_becomes_historical_acceptance(
    check_writer: dict[str, Any], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    context = _context(tmp_path)
    if fault == "missing_level":
        del context["qualificationLevel"]
    elif fault == "wrong_version":
        context["checkVersion"] = "4" * 64
    elif fault == "invalid_level":
        context["qualificationLevel"] = "historical"
    else:
        context["qualificationLevel"] = ["beta"]
    monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", json.dumps(context))
    path = tmp_path / ".git/result.json"
    assert check_writer["run_recorded_check"](
        lambda: pytest.fail("executed without complete scope"), _request(path), {},
    ) == 2
    assert not path.exists()


def test_invalid_custom_request_never_executes_a_probe(
    test_runner_module: Any, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    marker = tmp_path / "unexpected-effect"
    arguments = ["--all", "--worktree", "--probe-command", json.dumps([
        sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()",
    ])]
    assert test_runner_module.execute(arguments, repo_root=tmp_path) == 2
    assert not marker.exists()


def test_custom_pytest_child_does_not_inherit_the_owning_check_context(
    test_runner_module: Any, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", "outer writer inputs")
    monkeypatch.setenv("CERATOPS_SDLC_TEST_CONTEXT", "outer promotion inputs")
    monkeypatch.setenv("UNRELATED_CALLER_INPUT", "keep")
    monkeypatch.setattr(
        test_runner_module.pytest_environment, "isolated_environment",
        lambda _root, **_options: nullcontext({**os.environ, "TMP": str(tmp_path / "scratch")}),
    )
    observed = []

    def pytest_child(command, root, environment, **_options):
        observed.append(environment)
        assert "CERATOPS_REPOSITORY_CHECK_CONTEXT" not in environment
        assert "CERATOPS_SDLC_TEST_CONTEXT" not in environment
        assert environment["UNRELATED_CALLER_INPUT"] == "keep"
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(test_runner_module.pytest_progress, "run_pytest", pytest_child)
    result = test_runner_module.run_text([sys.executable, "-m", "pytest", "-q"], tmp_path)
    assert result.returncode == 0 and len(observed) == 1
    assert os.environ["CERATOPS_REPOSITORY_CHECK_CONTEXT"] == "outer writer inputs"


@pytest.mark.parametrize("observations", [{"status": "passed"}, ["passed"], [{"status": "failed"}]])
def test_saved_conflicting_observations_never_become_acceptance(
    check_writer: dict[str, Any], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
    observations: Any,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", json.dumps(_context(tmp_path)))
    path = tmp_path / ".git/result.json"
    run = check_writer["run_recorded_check"]
    assert run(lambda: 0, _request(path), {}) == 0
    altered = json.loads(path.read_text())
    altered["checks"] = observations
    path.write_bytes(check_writer["canonical"](altered))
    saved = path.read_bytes()
    assert run(lambda: pytest.fail("executed conflicting identity"), _request(path), {}) == 2
    assert path.read_bytes() == saved


def test_pytest_input_identity_excludes_the_owning_operation_context(test_runner_module: Any) -> None:
    command = [sys.executable, "-m", "pytest", "-q"]
    ordinary = {"STATIC_INPUT": "unchanged"}
    first = test_runner_module.result_environment(command, ROOT, {
        **ordinary, "CERATOPS_REPOSITORY_CHECK_CONTEXT": json.dumps({
            "schema": "ceratops-repository-check-inputs.v1", "qualificationLevel": "beta",
            "workVersion": "promotion inputs",
        }),
    })
    second = test_runner_module.result_environment(command, ROOT, {
        **ordinary, "CERATOPS_REPOSITORY_CHECK_CONTEXT": json.dumps({
            "schema": "ceratops-repository-check-inputs.v1", "qualificationLevel": "beta",
            "workVersion": "later build inputs",
        }),
    })
    assert first == second
    assert first != test_runner_module.result_environment(command, ROOT, {"STATIC_INPUT": "changed"})


def test_tool_alias_uses_resolved_executable_version(
    check_writer: dict[str, Any], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    context = _context(tmp_path)
    uv = shutil.which("uv")
    assert uv is not None
    target = pathlib.Path(uv)
    alias = tmp_path / ".git/tool-alias.exe"
    try:
        alias.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"tool alias creation unavailable: {exc}")
    context["scope"]["inputRules"]["tools"] = [".git/tool-alias.exe"]
    context["environment"] = read_environment(tmp_path, context["scope"]["inputRules"], runtime=False)
    version = context["environment"]["tools"][".git/tool-alias.exe"]["version"]
    assert version is not None
    assert version == read_environment(tmp_path, {"tools": [uv]}, runtime=False)["tools"][uv]["version"]
    monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", json.dumps(context))
    path = tmp_path / ".git/result.json"
    run = check_writer["run_recorded_check"]
    assert run(lambda: 0, _request(path), {}) == 0
    saved = path.read_bytes()
    alias.unlink()
    alias.symlink_to(sys.executable)
    assert run(lambda: pytest.fail("ran with changed tool version"), _request(path), {}) == 2
    assert path.read_bytes() == saved


@pytest.mark.parametrize("boundary", ["before", "after"])
def test_declared_event_file_bytes_bind_both_execution_boundaries(
    check_writer: dict[str, Any], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
    boundary: str,
) -> None:
    monkeypatch.chdir(tmp_path)
    context = _context(tmp_path)
    event = tmp_path / ".git/event.json"
    event.write_bytes(b'{"pull_request":{"head":"first"}}')
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    context["scope"]["inputRules"]["environment"] = ["GITHUB_EVENT_PATH"]
    portable = scoped_variable(str(event), tmp_path)
    context["environment"]["variables"] = {
        "GITHUB_EVENT_PATH": hashlib.sha256(check_writer["canonical"](portable)).hexdigest(),
    }
    context["environment"]["files"] = {
        "GITHUB_EVENT_PATH": hashlib.sha256(event.read_bytes()).hexdigest(),
    }
    monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", json.dumps(context))
    if boundary == "before":
        event.write_bytes(b'{"pull_request":{"head":"changed"}}')
    calls = []

    def actual_check() -> int:
        calls.append(True)
        event.write_bytes(b'{"pull_request":{"head":"changed"}}')
        return 0

    path = tmp_path / ".git/result.json"
    assert check_writer["run_recorded_check"](actual_check, _request(path), {}) == 2
    assert calls == ([] if boundary == "before" else [True])
    if boundary == "before":
        assert not path.exists()
    else:
        assert json.loads(path.read_text())["status"] == "failed"


def test_declared_environment_values_preserve_owned_relocation_and_other_path_drift(
    check_writer: dict[str, Any], tmp_path: pathlib.Path,
) -> None:
    first, second = tmp_path / "checkout-one", tmp_path / "checkout-two"
    value = scoped_variable
    original = str(first / ".venv/Scripts") + os.pathsep + "external-tools"
    relocated = str(second / ".venv/Scripts") + os.pathsep + "external-tools"
    assert value(original, first) == value(relocated, second)
    assert value(original, first) != value(relocated + "-changed", second)
    sibling = str(first) + "-sibling" + os.sep + "tools"
    assert value(sibling, first) == sibling
    forward = str(first).replace("\\", "/") + "/.venv/Scripts"
    assert value(forward, first) == "${REPO_ROOT}/.venv/Scripts"
    if os.name == "nt":
        upper = str(first).upper() + os.sep + ".venv"
        assert value(upper, first) == "${REPO_ROOT}" + os.sep + ".venv"
    assert value(None, first) is None


def test_declared_event_file_requires_recorded_contents(
    check_writer: dict[str, Any], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    context = _context(tmp_path)
    event = tmp_path / ".git/event.json"
    event.write_bytes(b"event")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    context["scope"]["inputRules"]["environment"] = ["GITHUB_EVENT_PATH"]
    portable = scoped_variable(str(event), tmp_path)
    context["environment"]["variables"] = {
        "GITHUB_EVENT_PATH": hashlib.sha256(check_writer["canonical"](portable)).hexdigest(),
    }
    monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", json.dumps(context))
    path = tmp_path / ".git/result.json"
    assert check_writer["run_recorded_check"](int, _request(path), {}) == 2
    assert not path.exists()
    context["environment"]["files"] = {"GITHUB_EVENT_PATH": hashlib.sha256(event.read_bytes()).hexdigest()}
    monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", json.dumps(context))
    assert check_writer["run_recorded_check"](lambda: 0, _request(path), {}) == 0
    assert json.loads(path.read_text())["inputs"]["environment"]["files"] == context["environment"]["files"]


@pytest.mark.parametrize("fault", [None, "malformed", "incomplete", "conflicting", "partial_write"])
def test_qualified_group_retains_the_original_inherited_child_level(
    test_runner_module: Any, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], fault: str | None,
) -> None:
    import uuid

    from tests.test_infrastructure.test_test_reuse import (
        _acceptance_repository,
        _acceptance_test,
    )

    root = _acceptance_repository(tmp_path)
    counter = tmp_path / "child-effects.log"
    _acceptance_test(root, "example", counter)
    monkeypatch.chdir(root)
    context = _context(root)
    context["qualificationLevel"] = "beta"
    context["scope"]["inputRules"]["product-inputs"] = ["production.py"]
    context["scope"]["inputRules"]["check-inputs"] = ["tests/**"]
    context["productInputs"] = {"production.py": hashlib.sha256((root / "production.py").read_bytes()).hexdigest()}
    context["checkInputs"] = {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (root / "tests").rglob("*") if path.is_file()
    }
    saved: list[dict[str, Any]] = []
    for level in ("beta", "alpha"):
        context["qualificationLevel"] = level
        monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", json.dumps(context))
        identity = str(uuid.uuid4())
        path = root / ".git" / f"{identity}.json"
        arguments = ["--all", "--result-file", str(path), "--result-id", identity,
                     "--candidate-id", "1" * 40, "--check-id", "repository.actions.pre-build-checks.check-groups.tests",
                     "--check-version", "2" * 64]
        if saved and fault is not None:
            original_path = runpy.run_path(str(ROOT / "scripts/result_records.py"))["CurrentCheckResults"](root).path
            original_bytes = original_path.read_bytes()
            original = json.loads(original_bytes)
            if fault == "partial_write":
                broken_path = original_path.with_name(".check_results.in_process.json")
                broken_path.write_bytes(b'{"entries":')
            else:
                attempt = next(iter(original["entries"].values()))["record"]
                if fault == "incomplete":
                    del attempt["phases"]
                elif fault == "conflicting":
                    attempt["phases"] = {"call": "failed"}
                broken_path = original_path
                broken = (b"{\n" if fault == "malformed" else
                          runpy.run_path(str(ROOT / "scripts/result_records.py"))["canonical"](original))
                broken_path.write_bytes(broken)
        code = test_runner_module.execute(arguments, repo_root=root)
        assert (code == 0) == (fault in {None, "partial_write"} or not saved)
        if saved and fault == "malformed":
            assert not path.exists()  # The unreadable shared file blocks the command before it starts.
            assert broken_path.read_bytes() == broken
            assert counter.read_text().splitlines() == ["example"]
            assert "Malformed complete check-results record" in capsys.readouterr().err
            return
        saved.append(json.loads(path.read_text()))
    assert counter.read_text().splitlines() == ["example"]
    if fault == "partial_write":
        assert original_path.read_bytes() == original_bytes
        assert not broken_path.exists()
    elif fault is not None:
        assert saved[1]["status"] == "failed"
        assert not [item for item in saved[1]["check_summary"]["checks"] if item.get("kind") != "repository-check"]
        assert broken_path.read_bytes() == broken
        captured = capsys.readouterr()
        assert "Current" in captured.out + captured.err
        return
    first, inherited = (next(item for item in record["check_summary"]["checks"] if item.get("kind") == "pytest")
                        for record in saved)
    assert saved[1]["inputs"]["qualificationLevel"] == "alpha"
    assert inherited["qualificationLevel"] == "beta"
    assert inherited["result_id"] == first["result_id"] and inherited["reused"] is True
    assert "result_references" not in capsys.readouterr().out


@pytest.mark.parametrize("mixed", [False, True])
def test_aggregate_reuse_preserves_external_input_markers_and_original_child_passes(
    test_runner_module: Any, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], mixed: bool,
) -> None:
    import uuid

    from tests.test_infrastructure.test_test_reuse import (
        _acceptance_repository,
        _acceptance_test,
    )

    reader = runpy.run_path(str(ROOT / "skills/ceratops-repo-lifecycle/scripts/retain_check_results.py"))
    root = _acceptance_repository(tmp_path)
    counter = tmp_path / "child-effects.log"
    _acceptance_test(root, "marked", counter, extra="import pytest\n@pytest.mark.no_result_reuse\n")
    if mixed:
        _acceptance_test(root, "ordinary", counter)
    monkeypatch.chdir(root)
    context = _context(root)
    context["scope"]["inputRules"].update({"product-inputs": ["production.py"], "check-inputs": ["tests/**"]})
    context["productInputs"] = {"production.py": hashlib.sha256((root / "production.py").read_bytes()).hexdigest()}
    context["checkInputs"] = {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (root / "tests").rglob("*") if path.is_file()
    }
    context["fingerprint"] = reader["fingerprint"](context)
    monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", json.dumps(context))
    store = reader["CheckResultStore"](root)
    saved: list[dict[str, Any]] = []
    original_bytes: dict[pathlib.Path, bytes] = {}
    for _ in range(2):
        decision = store.select(context, check_id="repository.actions.pre-build-checks.check-groups.tests")
        assert decision["decision"] == "execute"
        if saved:
            assert "Unrepresented child scope" in decision["reason"]
        identity, path = store.new_result_path()
        assert test_runner_module.execute([
            "--all", "--result-file", str(path), "--result-id", identity,
            "--candidate-id", "1" * 40, "--check-id", "repository.actions.pre-build-checks.check-groups.tests",
            "--check-version", "2" * 64,
        ], repo_root=root) == 0
        record = reader["read_check_result"](path)
        assert record["status"] == "passed"
        constraints = [item for item in record["check_summary"]["checks"]
                       if item.get("kind") != "repository-check" and item.get("reusable") is False]
        assert [item["id"] for item in constraints] == ["tests/test_marked.py::test_marked"]
        saved.append(record)
        original_bytes[path] = path.read_bytes()
        if len(saved) == 1:
            # Historical aggregate producers did not export child scope facts.
            # Such an older pass must never bypass the explicit current constraint.
            historical = {**record, "result_id": str(uuid.uuid4()), "children": [], "childInputs": {}, "childChecks": {}}
            historical.pop("check_summary", None)
            historical["execution"] = {**record["execution"], "startedAt": "2000-01-01T00:00:00+00:00",
                                       "finishedAt": "2000-01-01T00:00:00+00:00", "durationSeconds": 0}
            historical_path = store.directory / f'{historical["result_id"]}.json'
            historical_path.write_bytes(reader["canonical"](historical))
    assert counter.read_text().splitlines().count("marked") == 2
    assert all(path.read_bytes() == raw for path, raw in original_bytes.items())
    if mixed:
        assert counter.read_text().splitlines().count("ordinary") == 1
        original, inherited = (
            next(item for item in record["check_summary"]["checks"] if item.get("kind") == "pytest")
            for record in saved
        )
        assert inherited["result_id"] == original["result_id"]
        assert inherited["check_version"] == original["check_version"]
        assert inherited["reused"] is True
    assert store.select(context, check_id="repository.actions.pre-build-checks.check-groups.tests")["decision"] == "execute"
    assert "result_references" not in capsys.readouterr().out


def test_check_reader_rejects_nonboolean_child_reuse_constraint(
    check_writer: dict[str, Any], tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import uuid

    reader = runpy.run_path(str(ROOT / "skills/ceratops-repo-lifecycle/scripts/retain_check_results.py"))
    monkeypatch.chdir(tmp_path)
    context = _context(tmp_path)
    context["fingerprint"] = reader["fingerprint"](context)
    monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", json.dumps(context))
    identity = str(uuid.uuid4())
    path = reader["CheckResultStore"](tmp_path).current.path
    assert check_writer["run_recorded_check"](
        lambda: 0, _request(path, identity), {}, checks=lambda: [{"id": "unknown-scope", "reusable": "false"}],
    ) == 0
    with pytest.raises(ValueError, match="Reported checks conflict"):
        reader["read_check_result"](path)
    decision = reader["CheckResultStore"](tmp_path).select(context, check_id="repository.actions.pre-build-checks.check-groups.tests")
    assert decision["decision"] == "execute" and "Reported checks conflict" in decision["reason"]


@pytest.mark.parametrize("boundary", ["complete", "interrupted_teardown", "missing_teardown_report", "marked_skip", "xpass"])
def test_aggregate_expected_skips_keep_actual_outcomes_and_complete_scope(
    test_runner_module: Any, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
    boundary: str,
) -> None:
    from tests.test_infrastructure.test_test_reuse import _acceptance_repository

    reader = runpy.run_path(str(ROOT / "skills/ceratops-repo-lifecycle/scripts/retain_check_results.py"))
    root = _acceptance_repository(tmp_path)
    counter = tmp_path / "child-effects.log"
    marker = "@pytest.mark.no_result_reuse\n" if boundary == "marked_skip" else ""
    (root / "tests/test_skips.py").write_text(
        "import pathlib\nimport pytest\n"
        "@pytest.mark.skip(reason='setup skip reason')\ndef test_setup_skip(): pass\n"
        + marker + "def test_call_skip(): pytest.skip('call skip reason')\n"
        f"@pytest.mark.xfail(reason='expected failure reason', strict={boundary != 'xpass'})\n"
        f"def test_xfail(): {'pass' if boundary == 'xpass' else 'assert False'}\n"
        "def test_pass():\n"
        f"    with pathlib.Path({str(counter)!r}).open('a') as output: output.write('passed\\n')\n",
        encoding="utf-8",
    )
    if boundary == "interrupted_teardown":
        (root / "tests/conftest.py").write_text(
            "import pytest\n@pytest.fixture(autouse=True)\ndef interrupt_teardown(request):\n"
            "    yield\n    if request.node.name == 'test_call_skip': raise KeyboardInterrupt('teardown interruption')\n",
            encoding="utf-8",
        )
    elif boundary == "missing_teardown_report":
        (root / "tests/conftest.py").write_text(
            "import pytest\n@pytest.hookimpl(tryfirst=True)\ndef pytest_sessionfinish(session):\n"
            "    plugin = session.config.pluginmanager.get_plugin('executed-pass-reuse')\n"
            "    if plugin is not None: plugin.phases['tests/test_skips.py::test_call_skip'].pop('teardown')\n",
            encoding="utf-8",
        )
    monkeypatch.chdir(root)
    context = _context(root)
    context["scope"]["inputRules"].update({"product-inputs": ["production.py"], "check-inputs": ["tests/**"]})
    context["productInputs"] = {"production.py": hashlib.sha256((root / "production.py").read_bytes()).hexdigest()}
    context["checkInputs"] = {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (root / "tests").rglob("*") if path.is_file()
    }
    context["fingerprint"] = reader["fingerprint"](context)
    monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", json.dumps(context))
    store = reader["CheckResultStore"](root)
    identity, path = store.new_result_path()
    arguments = ["--all", "--result-file", str(path), "--result-id", identity,
                 "--candidate-id", "1" * 40, "--check-id", "repository.actions.pre-build-checks.check-groups.tests", "--check-version", "2" * 64]
    code = test_runner_module.execute(arguments, repo_root=root)
    assert code == (2 if boundary == "interrupted_teardown" else 0)
    original = path.read_bytes()
    record = reader["read_check_result"](path)
    decision = store.select(context, check_id="repository.actions.pre-build-checks.check-groups.tests")
    children = [item for item in record["check_summary"]["checks"] if item.get("kind") != "repository-check"]
    skips = {item["id"]: {key: value for key, value in item.items()
                          if key not in {"result_id", "required", "reused"}}
             for item in children if item.get("status") == "skipped"}
    nodeid = "tests/test_skips.py::test_call_skip"
    if boundary == "xpass":
        nodeid = "tests/test_skips.py::test_xfail"
    if boundary == "complete":
        assert decision["decision"] == "reuse" and decision["reference"]["result_id"] == identity
        assert skips == {
            "tests/test_skips.py::test_setup_skip": {
                "id": "tests/test_skips.py::test_setup_skip", "status": "skipped", "reusable": True,
                "phases": {"setup": "skipped", "teardown": "passed"}, "reason": "Skipped: setup skip reason",
            },
            nodeid: {"id": nodeid, "status": "skipped", "reusable": True,
                     "phases": {"setup": "passed", "call": "skipped", "teardown": "passed"},
                     "reason": "Skipped: call skip reason"},
            "tests/test_skips.py::test_xfail": {
                "id": "tests/test_skips.py::test_xfail", "status": "skipped", "reusable": True,
                "phases": {"setup": "passed", "call": "xfail", "teardown": "passed"},
                "reason": "expected failure reason",
            },
        }
        assert test_runner_module.execute(arguments, repo_root=root) == 0
        assert counter.read_text().splitlines() == ["passed"]
        assert len([item for item in children if item.get("kind") == "pytest"]) == 1
        assert all(item.get("result_id") for item in children)
    else:
        assert decision["decision"] == "execute" and nodeid not in skips
        if boundary == "interrupted_teardown":
            assert record["status"] == "failed"
            assert any(item.get("status") == "interrupted" for item in children)
        else:
            assert any(item["id"] == nodeid and item.get("reusable") is False for item in children)
    assert path.read_bytes() == original


@pytest.mark.parametrize("boundary", [
    "inputs_changed", "interrupted_teardown", "skip_inputs_changed", "xfail_inputs_changed",
])
def test_aggregate_excludes_changed_or_incomplete_child_inputs(
    test_runner_module: Any, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
    boundary: str,
) -> None:
    from tests.test_infrastructure.test_test_reuse import (
        _acceptance_repository,
        _acceptance_test,
    )

    reader = runpy.run_path(str(ROOT / "skills/ceratops-repo-lifecycle/scripts/retain_check_results.py"))
    root = _acceptance_repository(tmp_path)
    counter = tmp_path / "child-effects.log"
    extra = "import pytest\n" if boundary in {"skip_inputs_changed", "xfail_inputs_changed"} else ""
    if boundary == "xfail_inputs_changed":
        extra += "@pytest.mark.xfail(reason='expected failure with changed inputs', strict=True)\n"
    _acceptance_test(root, "example", counter, extra=extra)
    if boundary in {"skip_inputs_changed", "xfail_inputs_changed"}:
        check = root / "tests/test_example.py"
        check.write_text(check.read_text() + (
            "    pytest.skip('expected skip with changed inputs')\n" if boundary == "skip_inputs_changed"
            else "    assert False, 'expected failure'\n"
        ), encoding="utf-8")
    (root / "tests/conftest.py").write_text(
        "import pytest\n"
        f"BOUNDARY = {boundary!r}\nCONFIG = None\nRESTORE = None\n"
        "def pytest_configure(config):\n    global CONFIG\n    CONFIG = config\n"
        "def store(): return CONFIG.pluginmanager.get_plugin('executed-pass-reuse').store\n"
        "@pytest.hookimpl(wrapper=True)\ndef pytest_runtest_logreport(report):\n"
        "    if report.when != 'teardown': return (yield)\n"
        "    if BOUNDARY in {'inputs_changed', 'skip_inputs_changed', 'xfail_inputs_changed'}:\n"
        "        path = store().root / 'production.py'\n        original = path.read_bytes()\n"
        "        path.write_text('VALUE = 2\\n')\n"
        "        if BOUNDARY != 'inputs_changed':\n"
        "            global RESTORE\n            RESTORE = (path, original)\n            return (yield)\n"
        "        try: return (yield)\n        finally: path.write_bytes(original)\n"
        "    return (yield)\n"
        "@pytest.fixture(autouse=True)\ndef interrupt_incomplete():\n"
        "    yield\n    if BOUNDARY == 'interrupted_teardown':\n"
        "        raise KeyboardInterrupt('interrupted before complete teardown evidence')\n"
        "@pytest.hookimpl(tryfirst=True)\ndef pytest_sessionfinish(session):\n"
        "    if RESTORE is not None: RESTORE[0].write_bytes(RESTORE[1])\n"
        ,
        encoding="utf-8",
    )
    monkeypatch.chdir(root)
    context = _context(root)
    context["scope"]["inputRules"].update({"product-inputs": ["production.py"], "check-inputs": ["tests/**"]})
    context["productInputs"] = {"production.py": hashlib.sha256((root / "production.py").read_bytes()).hexdigest()}
    context["checkInputs"] = {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in (root / "tests").rglob("*") if path.is_file()
    }
    context["fingerprint"] = reader["fingerprint"](context)
    monkeypatch.setenv("CERATOPS_REPOSITORY_CHECK_CONTEXT", json.dumps(context))
    store = reader["CheckResultStore"](root)
    identity, path = store.new_result_path()
    arguments = ["--all", "--result-file", str(path), "--result-id", identity,
                 "--candidate-id", "1" * 40, "--check-id", "repository.actions.pre-build-checks.check-groups.tests", "--check-version", "2" * 64]
    code = test_runner_module.execute(arguments, repo_root=root)
    assert code == (2 if boundary == "interrupted_teardown" else 0)
    original = path.read_bytes()
    record = reader["read_check_result"](path)
    assert record["result_id"] == identity
    assert counter.read_text().splitlines() == ["example"]
    assert not list(store.directory.glob("pytest-attempt-*.json"))
    decision = store.select(context, check_id="repository.actions.pre-build-checks.check-groups.tests")
    assert decision["decision"] == "execute"
    children = [item for item in record["check_summary"]["checks"] if item.get("kind") != "repository-check"]
    assert not any(item.get("status") == "passed" for item in children)
    constraint, = children
    if boundary in {"inputs_changed", "skip_inputs_changed", "xfail_inputs_changed"}:
        assert constraint["reusable"] is False
        assert constraint["reason"] == "Check inputs changed after collection."
        assert (root / "production.py").read_text() == "VALUE = 1\n"
        assert not any(item.get("status") == "skipped" for item in children)
    else:
        assert record["status"] == "failed"
        assert constraint["status"] == "interrupted"
    assert path.read_bytes() == original
