"""Completed-build receipts, compact summaries and tag-last Git effects."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import pathlib
import runpy
import shutil
import subprocess
import sys
from dataclasses import replace
from typing import Any
from unittest.mock import DEFAULT, Mock

import pytest


@pytest.mark.parametrize("mode", ["json", "toml", "command", "shell", "receipt-only"])
@pytest.mark.parametrize("owner", ["deliverables.packages.claims", "repository.release-bundles.suite"])
def test_declared_version_source_and_decision(tmp_path, capsys, mode, owner):
    flow = importlib.import_module("execute_worktree_build")
    if mode == "shell" and not shutil.which("pwsh"):
        pytest.skip("PowerShell declaration requires pwsh")
    root, _ = _worktree_build_case(tmp_path)
    path = root / "version.json"
    path.write_text('{"release":{"version":"1.2.3b1"},"unrelated":42}\n', encoding="utf-8")
    declaration = {"version": {"file": path.name, "field": "release.version"}}
    if mode == "toml":
        path = root / "release.toml"
        path.write_text('# retained comment\n[release]\nversion="1.2.3b1"\nother=42\n', encoding="utf-8")
        declaration["version"] = {"file": path.name, "field": "release.version"}
    elif mode in {"command", "shell"}:
        if mode == "command":
            (root / "scripts/version.py").write_text(
                "import json,pathlib,sys\np=pathlib.Path('version.json'); d=json.loads(p.read_text())\n"
                "if sys.argv[1]=='write':\n d['release']['version']=sys.argv[2]; p.write_text(json.dumps(d))\n"
                "else: print(d['release']['version'])\n", encoding="utf-8")
            read = ["{python}", "scripts/version.py", "read"]
            write = ["{python}", "scripts/version.py", "write", "{version}"]
        else:
            (root / "scripts/version.ps1").write_text(
                "param([string]$Version)\n$d=Get-Content -Raw version.json | ConvertFrom-Json\n"
                "$d.release.version=$Version; $d | ConvertTo-Json -Depth 5 | Set-Content version.json\n")
            read = ["pwsh", "-NoProfile", "-Command",
                    "(Get-Content -Raw version.json | ConvertFrom-Json).release.version"]
            write = ["pwsh", "-NoProfile", "-File", "scripts/version.ps1", "{version}"]
        declaration["version"] = {"read": read, "write": write, "files": [path.name]}
    elif mode == "receipt-only":
        declaration["version"] = {"mode": "receipt-only"}
        assert flow.read_declared_version(root, declaration, reference=owner) is None
        assert flow.write_declared_version(root, declaration, "2.0.0b1", reference=owner) == []
        return
    assert flow.read_declared_version(root, declaration, reference=owner) == "1.2.3b1"
    if mode == "command" and owner == "deliverables.packages.claims":
        environment = importlib.import_module("read_check_environment")
        for program, code in (("pass", 0), ("print('1.2.3'); print('2.0.0')", 0),
                              ("import sys; print('read failed', file=sys.stderr); sys.exit(7)", 7)):
            # Both public callers must reject the same unsuccessful or ambiguous read.
            cmd = ["{python}", "-c", program]
            rules = {"tools": ["compiler"], "tool-declarations": {"compiler": {
                "executable": sys.executable, "version": {"read": cmd}}}}
            tool = environment.read_environment(root, rules, runtime=False)["tools"]["compiler"]
            assert tool["version"] is None and tool["exit_code"] == code
            with pytest.raises(runner.OperationError) as caught:
                flow.read_declared_version(root, {"version": {"read": cmd}}, reference=owner)
            detail = caught.value.payload["command_failure"]
            assert detail["command"] == tool["command"] and detail["returncode"] == code
            assert detail["stdout"] == tool["stdout"] and detail["stderr"] == tool["stderr"]
    assert flow.write_declared_version(root, declaration, "2.0.0b1", reference=owner) == [path.name]
    first = path.read_bytes()
    flow.write_declared_version(root, declaration, "2.0.0b1", reference=owner)
    assert path.read_bytes() == first
    assert flow.read_declared_version(root, declaration, reference=owner) == "2.0.0b1"
    assert b"42" in first
    for version in ("3.7.10-autopsy.17", "26.1103.3517.0"):
        flow.write_declared_version(root, declaration, version, reference=owner)
        assert flow.read_declared_version(root, declaration, reference=owner) == version
    if mode == "toml":
        assert b"# retained comment" in first
    if mode == 'json' and owner == 'deliverables.packages.claims':
        (root / 'pyproject.toml').write_text('[project]\nname="claims"\nversion="1.2.20a7"\n')
        assert run_git(root, 'add', 'pyproject.toml').returncode == 0
        assert run_git(root, 'commit', '--only', '-m', 'alpha source', '--', 'pyproject.toml').returncode == 0
        task = tmp_path / 'beta-task'
        assert run_git(root, 'worktree', 'add', '-b', 'beta-task', str(task)).returncode == 0
        request = runner.OperationRequest(owner + '.actions.build', {'target': 'native'})
        alpha = runner.execute_build(task, [request], qualification_level='alpha')
        assert alpha['status'] == 'completed', alpha
        assert alpha['version'] == '1.2.20a7'
        original_alpha = pathlib.Path(alpha['build_receipts'][0]).read_bytes()
        head = run_git(task, 'rev-parse', 'HEAD').stdout.strip()
        rejected = runner.execute_build(task, [runner.OperationRequest(request.operation,
            {'version': '1.2.20a8', 'target': 'native'})], qualification_level='beta')
        assert rejected['status'] == 'version_decision_required', rejected
        assert rejected['version_decisions'][0]['requested_version'] == '1.2.20a8'
        assert run_git(task, 'rev-parse', 'HEAD').stdout.strip() == head
        assert (task / '.build-count').read_text() == 'x'
        assert run_git(task, 'tag', 'members/packages/claims/1.2.20b1').returncode == 0
        beta = runner.execute_build(task, [request], qualification_level='beta')
        assert beta['status'] == 'completed', beta
        assert beta['version'] == '1.2.20b2'
        assert pathlib.Path(alpha['build_receipts'][0]).read_bytes() == original_alpha
        assert (task / '.build-count').read_text() == 'xx'
        for version in ('1.2.21rc1', '1.2.21'):
            accepted = runner.execute_build(task, [runner.OperationRequest(request.operation,
                {'version': version, 'target': 'native'})], qualification_level='beta')
            assert accepted['status'] == 'completed', accepted
            assert accepted['version'] == version
            count = (task / '.build-count').read_text()
            repeated = runner.execute_build(task, [request], qualification_level='beta')
            assert repeated['status'] == 'completed', repeated
            assert repeated['final_commit'] == accepted['final_commit']
            assert (task / '.build-count').read_text() == count
    if mode != "toml" or owner != "deliverables.packages.claims":
        return
    # The initial version question must handle a complete source inventory
    # larger than Windows can carry in one process command line.
    for index in range(400):
        (root / "src" / (f"source-{index:04d}-" + "x" * 78 + ".py")).write_text("value = 1\n")
    notes = root / "src/release notes.txt"
    notes.write_bytes(b"legacy \x96 before\n")
    assert run_git(root, "add", "--", "src/release notes.txt").returncode == 0
    assert run_git(root, "commit", "--only", "-m", "Legacy source", "--", "src/release notes.txt").returncode == 0
    notes.write_bytes(b"legacy \x96 after\n")
    assert sum(len(path.relative_to(root).as_posix()) + 3 for path in (root / "src").iterdir()) > 32767
    ref = "deliverables.packages.claims"
    original_head = run_git(root, "rev-parse", "HEAD").stdout.strip()
    manifest = (root / "pyproject.toml").read_bytes()
    argv = ["--repo-root", str(root), "--operation", ref + ".actions.build",
            "--qualification-level", "beta", "--parameter", "target=native"]
    assert runner.main(argv) == 2
    decision = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert decision["status"] == "version_decision_required"
    assert decision["version_decisions"][0]["current_version"] == "1.2.19"
    assert decision["version_decisions"][0]["changed_files"]
    assert "A\tsrc/release notes.txt" in decision["version_decisions"][0]["changed_files"]
    assert r"legacy \x96 after" in decision["version_decisions"][0]["diff"]
    assert len(decision["version_decisions"][0]["new_files"]) == 400
    assert "unrelated.txt" not in decision["version_decisions"][0]["diff"]
    assert "next_command" in decision
    assert run_git(root, "rev-parse", "HEAD").stdout.strip() == original_head
    assert (root / "pyproject.toml").read_bytes() == manifest
    assert not (root / ".build-count").exists()
    assert not list(storage._artifact_store_path(root, temporary=True).rglob("build_request.json"))
    choice = json.dumps({ref: {"version": "2.0.0b1"}})
    assert runner.main([*argv, "--version-source-commit", original_head, "--version-choices", choice]) == 0
    completed = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert completed["status"] == "completed", completed
    assert "2.0.0b1" in (root / "pyproject.toml").read_text()
    assert (root / ".build-count").read_text() == "x"
    assert run_git(root, "diff", "--cached", "--name-only").stdout.strip() == "unrelated.txt"
    assert runner.main([*argv, "--version-choices", choice]) == 0
    capsys.readouterr()
    assert (root / ".build-count").read_text() == "x"
    assert runner.main([*argv, "--version-choices", json.dumps({ref: {"version": "3.0.0b1"}})]) == 0
    capsys.readouterr()
    assert (root / ".build-count").read_text() == "xx"


@pytest.mark.parametrize("mode", ["json", "command"])
@pytest.mark.parametrize("timing", ["before", "after"])
def test_version_write_repeats_after_interruption(tmp_path, monkeypatch, mode, timing):
    flow = importlib.import_module("execute_worktree_build")
    path = tmp_path / "package.json"
    path.write_text('{"version":"1.0.0","kept":true}\n')
    source = {"file": path.name, "field": "version"}
    if mode == "command":
        source = {"read": [sys.executable, "-c", "import json; print(json.load(open('package.json'))['version'])"],
                  "write": [sys.executable, "-c", "import json,pathlib,sys; p=pathlib.Path('package.json'); "
                            "d=json.loads(p.read_text()); d['version']=sys.argv[1]; p.write_text(json.dumps(d))",
                            "{version}"], "files": [path.name]}
    declaration = {"version": source}
    with monkeypatch.context() as patch:
        if timing == "after":
            patch.setattr(flow, "read_declared_version", Mock(side_effect=KeyboardInterrupt))
        elif mode == "json":
            patch.setattr(flow.os, "replace", Mock(side_effect=KeyboardInterrupt))
        else:
            patch.setattr(flow.release_lock_module(), "run_protected_command", Mock(side_effect=KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            flow.write_declared_version(tmp_path, declaration, "2.0.0", reference="repository.release-bundles.suite")
    assert json.loads(path.read_text())["version"] == ("2.0.0" if timing == "after" else "1.0.0")
    unfinished = path.with_name(".package.json.in_process")
    if mode == "json":
        unfinished.write_bytes(b"interrupted partial JSON")
    flow.write_declared_version(tmp_path, declaration, "2.0.0", reference="repository.release-bundles.suite")
    assert json.loads(path.read_text()) == {"version": "2.0.0", "kept": True}
    assert not unfinished.exists()
    repeated = path.read_bytes()
    flow.write_declared_version(tmp_path, declaration, "2.0.0", reference="repository.release-bundles.suite")
    assert path.read_bytes() == repeated


from tests.repository_lifecycle.test_sdlc_handoffs import (
    _bound_test_build,
    _checkpoint_child,
    _new_receipt_fixtures,
    _prepared_versioned_completion,
    _versioned_build_receipt,
    _versioned_repository,
    _write_fixture_bytes,
    _write_versioned_outputs,
    completion,
    results,
    run_git,
    runner,
    storage,
)


def _tag_summary(repository, version, summary, *, target="python-3.14-windows", tagged=True,
                 key="claims", receipt_root=".ceratops/build", summary_name="build_check_summary.json"):
    """Create committed receipt bytes without packages, receipts in a store or logs."""
    fixture = repository / ".git/receipt-fixture"
    fixture.mkdir(parents=True, exist_ok=True)
    _, receipt, *_ = _new_receipt_fixtures(fixture, version=version, target=target, required_targets=[target])
    tag = key + "/" + version
    if key != "claims":
        receipt["identity"].pop("releaseBundle")
        receipt["identity"]["storageKey"] = key
        old_path = receipt["receiptPath"]
        receipt["receiptPath"] = old_path.replace(".ceratops/build/claims/", f".ceratops/build/{key}/")
        receipt["committedResultPaths"] = [receipt["receiptPath"] if name == old_path else name
                                           for name in receipt["committedResultPaths"]]
    if key.startswith("bundles/"):
        member_key = "members/packages/claims"
        receipt["members"] = [{
            "deliverable": "deliverables.packages.claims",
            "identity": {**receipt["identity"], "storageKey": member_key},
            "tag": member_key + "/" + version,
            "buildReceipt": {"root": "git", "path": f".ceratops/build/{member_key}/{version}/build_receipt.json",
                             "size": 1, "sha256": "0" * 64},
            "artifacts": receipt["artifacts"], "dependencies": receipt["dependencies"],
        }]
        for name in ("installationArtifactPath", "commandsAndSettings", "platformAndTools"):
            receipt.pop(name)
        for name in ("artifactInputs", "checkInputs", "artifacts", "dependencies", "requiredChecks",
                     "sourceChecks", "artifactTests"):
            receipt[name] = []
        receipt["committedResultPaths"] = [receipt["receiptPath"]]
    receipt = json.loads(json.dumps(receipt).replace(".ceratops/build/", receipt_root + "/"))
    path = repository / receipt["receiptPath"]
    path.parent.mkdir(parents=True, exist_ok=True)
    if summary is not None:
        raw = json.dumps(summary, sort_keys=True, separators=(",", ":")).encode() + b"\n"
        sibling = path.with_name(summary_name)
        sibling.write_bytes(raw)
        receipt.update(tag=tag, checkSummary={"root": "git", "path": sibling.relative_to(repository).as_posix(),
                                             "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
        receipt["committedResultPaths"].append(receipt["checkSummary"]["path"])
    path.write_bytes(results.encode_new_receipt(receipt))
    assert run_git(repository, "add", receipt_root).returncode == 0
    committed = run_git(repository, "-c", "user.name=Build Tests", "-c", "user.email=builds@example.invalid",
                        "commit", "--no-gpg-sign", "-m", "completed " + version)
    assert committed.returncode == 0, committed.stderr
    if tagged:
        assert run_git(repository, "tag", tag).returncode == 0
    return tag, path


def _empty_summary():
    return {"schema": "ceratops-check-summary.v1", "inputGroups": {}, "checkGroups": {}, "checks": []}


def _worktree_build_case(tmp_path, *, linked=False):
    repository, commit = _versioned_repository(tmp_path)
    version, target = "1.2.20b1", "python-3.14-windows"
    code = (
        "import json,pathlib,sys,tomllib\n"
        "root=pathlib.Path(sys.argv[1]); version=sys.argv[2]\n"
        "assert tomllib.loads(pathlib.Path('pyproject.toml').read_text())['project']['version']==version\n"
        "if pathlib.Path('.fail-build').exists(): print('compiler rejected source',file=sys.stderr); sys.exit(7)\n"
        "counter=pathlib.Path('.build-count'); counter.write_text(counter.read_text()+'x' if counter.exists() else 'x')\n"
        "name=f'claims-{version}-py3-none-any.whl'; (root/name).write_bytes(b'package bytes')\n"
        "print(json.dumps({'schema':'ceratops-builder-output','status':'passed',"
        "'artifacts':[{'type':'python-wheel','path':name}],'installationArtifactPath':name}))\n"
    )
    _write_fixture_bytes(repository, "scripts/build.py", code.encode())
    _write_fixture_bytes(repository, "pyproject.toml", b'[project]\nname="claims"\nversion="1.2.19"\n')
    # The receipt fixture's placeholder is not a native uv lockfile. Build
    # cases either have no lock or create a real one for their local workspace.
    (repository / 'uv.lock').unlink()
    _write_fixture_bytes(repository, "unrelated.txt", b"original")
    _write_fixture_bytes(repository, ".gitignore", b".build-count\n.fail-build\n")
    check = {"requires": {"tools": []}, "steps": [{"run": [sys.executable, "-c", "print('OK')"]}]}
    contract: dict[str, Any] = {"version": 6, "kind": "ceratops-sdlc", "repository": {"tools": {}, "actions": {
        "bootstrap": check,
        "pre-build-checks": {"check-groups": {"source": check}}}},
        "deliverables": {"packages": {"claims": {
            "root-dir": "src", "additional-source-files": ["pyproject.toml", "scripts/build.py"],
            "project": "pyproject.toml", "build-after": [],
            "version": {"file": "pyproject.toml", "field": "project.version"},
            "artifact": {"type": "python-wheel", "distribution": "claims", "output-directory": "dist", "filename-pattern": "*.whl"},
            "actions": {"build": {"requires": {"tools": []}, "result-schema": "ceratops-builder-output",
                "parameters": ["version", "artifact_directory", "target"],
                "steps": [{"run": [sys.executable, "scripts/build.py", "{artifact_directory}", "{version}"]}]},
                "post-build-checks": {"check-groups": {"contents": check}}}
        }}}}
    if linked:
        with (repository / 'pyproject.toml').open('a') as stream:
            stream.write('requires-python=">=3.11"\n[project.optional-dependencies]\nreports=[]\n'
                         '[tool.uv.workspace]\nmembers=["runtime", "mcp"]\n')
        for name, requirement in [('runtime', 'claims==1.2.19'), ('mcp', "claims[reports]==1.2.19; python_version >= '3.11'")]:
            _write_fixture_bytes(repository, name + '/pyproject.toml', (
                '[project]\nname="' + name + '"\nversion="9.0.0"\nrequires-python=">=3.11"\n'
                'dependencies=[' + json.dumps(requirement) + ']\n'
                '[project.optional-dependencies]\nrange=["claims>=1.2,<2"]\n'
                '[tool.uv.sources]\nclaims={workspace=true}\n').encode())
        locked = subprocess.run(['uv', 'lock', '--offline', '--project', str(repository)],
                                capture_output=True, text=True, check=False)
        assert locked.returncode == 0, locked.stderr
        contract['deliverables']['packages']['claims']['additional-source-files'].append('uv.lock')
        check['steps'] = [{'run': ['uv', 'lock', '--offline', '--check']}]
    _write_fixture_bytes(repository, runner.DEFAULT_CONTRACT.as_posix(), json.dumps(contract).encode())
    assert run_git(repository, "add", ".").returncode == 0
    assert run_git(repository, "commit", "-m", "build fixture").returncode == 0
    _write_fixture_bytes(repository, "unrelated.txt", b"keep staged change")
    assert run_git(repository, "add", "unrelated.txt").returncode == 0
    options = {"requests": [runner.OperationRequest("deliverables.packages.claims.actions.build",
                {"version": version, "target": target})], "qualification_level": "beta"}
    return repository, options


@pytest.mark.parametrize("checkout", ["primary", "integ", "task-worktree"])
@pytest.mark.parametrize("deletion", ["unstaged", "staged"])
def test_worktree_build_commits_selected_source_and_finishes_once(tmp_path, capsys, checkout, deletion):
    repository, options = _worktree_build_case(tmp_path)
    if checkout == "integ":
        assert run_git(repository, "branch", "-m", "integ").returncode == 0
    elif checkout == "task-worktree":
        source = repository
        repository = tmp_path / "task-worktree"
        assert run_git(source, "worktree", "add", "-b", "task", str(repository)).returncode == 0
        (repository / "unrelated.txt").write_bytes(b"keep staged change")
        assert run_git(repository, "add", "unrelated.txt").returncode == 0
    unusual_paths = []
    if checkout == "task-worktree" and deletion == "staged":
        for index in range(19790):
            path = repository / "src" / (f"source-{index:04d}-" + "x" * 78 + ".py")
            path.write_text("value = 1\n")
            unusual_paths.append(path.relative_to(repository).as_posix())
        assert sum(len(path) + 3 for path in unusual_paths) > 32767
        assert run_git(repository, "add", "src").returncode == 0
        assert run_git(repository, "commit", "--only", "-m", "large source inventory", "--", "src").returncode == 0
        old = unusual_paths.pop(0)
        renamed = "src/-[moved] caf\u00e9.py"
        (repository / old).rename(repository / renamed)
        unusual_paths.extend([renamed, "src/new [literal] \u03bb.py"])
        (repository / unusual_paths[-1]).write_text("new_value = 2\n")
    (repository / "src/claims.py").unlink()
    if deletion == "staged":
        assert run_git(repository, "add", "src/claims.py").returncode == 0
    if (checkout, deletion) == ("integ", "unstaged"):
        contract_path = repository / runner.DEFAULT_CONTRACT
        contract = json.loads(contract_path.read_text())
        package = contract["deliverables"]["packages"]["claims"]
        package["artifact"] = {"type": "windows-installer", "output-directory": ".", "filename-pattern": "*.exe"}
        contract_path.write_text(json.dumps(contract))
        builder = repository / "scripts/build.py"
        builder.write_text(builder.read_text().replace("python-wheel", "windows-installer")
                           .replace("-py3-none-any.whl", "-setup.exe"))
        group = storage._artifact_store_path(repository) / "beta-stable/members/packages/claims"
        target = "python-3.14-windows"
        old = group / "1.2.19b1" / target / "old-setup.exe"
        peer = old.parents[1] / "other-target" / old.name
        for path in (old, peer):
            path.parent.mkdir(parents=True)
            path.write_bytes(b"older standalone installer")
        argv = ["--repo-root", str(repository), "--operation", "deliverables.packages.claims.actions.build",
                "--qualification-level", "beta", "--parameter", "target=" + target, "--parameter", "version=1.2.20b1"]
        (repository / ".fail-build").touch()
        assert runner.main(argv) == 1
        failed = json.loads(capsys.readouterr().err.splitlines()[-1])
        assert failed["status"] in runner.FAILED_STATUSES and old.is_file()
        (repository / ".fail-build").unlink()
        assert runner.main(argv) == 0
        result = json.loads(capsys.readouterr().out.splitlines()[-1])
        assert not result.get("maintenance_errors"), result
        new = group / "1.2.20b1" / target / "claims-1.2.20b1-setup.exe"
        assert new.read_bytes() == b"package bytes"
        assert not (new.parent / ".retained-files.json").exists()
        assert not old.parent.exists() and peer.is_file()
    else:
        result = runner.execute_build(repository, **options)
    assert result["status"] == "completed", result
    assert 'version="1.2.20b1"' in run_git(repository, "show", result["tag"] + ":pyproject.toml").stdout
    assert run_git(repository, "show", result["tag"] + ":unrelated.txt").stdout == "original"
    assert run_git(repository, "diff", "--cached", "--name-only").stdout.strip() == "unrelated.txt"
    assert (repository / ".build-count").read_text() == "x"
    scoped_root = storage._artifact_store_path(repository, worktree=True)
    assert scoped_root.name == checkout
    assert storage._artifact_store_path(repository, temporary=True) == scoped_root / "_in-test"
    accepted_root = (storage._artifact_store_path(repository) / "beta-stable"
                     if checkout == "integ" else scoped_root)
    assert all(pathlib.Path(path).is_relative_to(accepted_root) and pathlib.Path(path).is_file()
               for paths in result["artifacts"].values() for path in paths)
    if checkout == "integ":
        assert not (scoped_root / "members").exists()
    assert not list((scoped_root / "_in-test").rglob("build_request.json"))
    assert not list((scoped_root / "_in-test").rglob("*.whl"))

    selected = results.read_build_check_summary(repository, result["tag"],
                                                pathlib.Path(result["build_receipts"][0]).relative_to(repository).as_posix())
    assert selected["summary"]["checks"]
    assert selected["receipt"]["identity"]["storageKey"] == "members/packages/claims"
    assert not run_git(repository, "ls-tree", selected["receipt"]["preTestCommit"], "--", "src/claims.py").stdout
    assert "src/claims.py" not in {record["path"] for record in selected["receipt"]["artifactInputs"]}
    assert not run_git(repository, "diff", "--name-only", "HEAD", "--", "src/claims.py").stdout
    assert "releaseUnit" not in selected["receipt"]["identity"]
    assert selected["receipt"]["artifactInputs"] == []
    assert selected["receipt"]["sourceDefinition"] == {"id": "source",
        "deliverable": "deliverables.packages.claims", "sdlcPath": ".ceratops/sdlc/sdlc.yml"}
    if unusual_paths:
        from ceratops_repo_compatibility_engine.sdlc_contract_validation import deliverable_source_files

        assert len(json.dumps(selected["receipt"]).encode()) < 20000
        assert set(unusual_paths) <= set(deliverable_source_files(repository,
            selected["receipt"]["sourceDefinition"], commit=selected["receipt"]["preTestCommit"]))
        assert not run_git(repository, "ls-tree", selected["receipt"]["preTestCommit"], "--", old).stdout
        assert run_git(repository, "show", selected["receipt"]["preTestCommit"] + ":" + unusual_paths[-1]).stdout == "new_value = 2\n"
    again = runner.execute_build(repository, **options)
    assert again["status"] == "completed" and again["final_commit"] == result["final_commit"], again
    assert (repository / ".build-count").read_text() == "x"


def test_release_build_consumes_existing_tagged_receipt_without_starting_builder(tmp_path, monkeypatch):
    repository, options = _worktree_build_case(tmp_path)
    contract_path = repository / runner.DEFAULT_CONTRACT
    contract = json.loads(contract_path.read_text())
    reference = "deliverables.packages.claims"
    contract["repository"]["release-bundles"] = {"claims": {"version": {"mode": "receipt-only"}, "members": [reference]}}
    package = contract["deliverables"]["packages"]["claims"]
    package["artifact"] = {"type": "zip", "output-directory": "dist", "filename-pattern": "*.zip"}
    package["actions"]["build"]["steps"][0]["run"].append("{target}")
    (repository / "scripts/build.py").write_text(
        "import json, pathlib, sys, zipfile\n"
        "archive = pathlib.Path(sys.argv[1]) / ('claims-' + sys.argv[2] + '.zip')\n"
        "with zipfile.ZipFile(archive, 'x') as output: output.write('src/claims.py', 'claims.py')\n"
        "with open('.build-count', 'a') as count: count.write('x')\n"
        "print(json.dumps({'schema':'ceratops-builder-output','status':'passed',"
        "'artifacts':[{'type':'zip','path':archive.name}],'installationArtifactPath':archive.name}))\n")
    harness = "tests/infrastructure/AppTestDesktopHarness.mjs"
    _write_fixture_bytes(repository, harness, b"")
    groups = package["actions"]["post-build-checks"]["check-groups"]
    for group, check_input in (("contents", "scripts/build.py"), ("harness", harness)):
        groups[group] = {
            "requires": {"tools": []},
            "result-reusal": {"tracked-files": ["src/claims.py"],
                              "tracked-setup-files": [check_input]},
            "steps": [{"run": [sys.executable, "-c", "import pathlib, sys\n"
                "with open('.git/review-count', 'a') as count: print(sys.argv[1], file=count)\n"
                "assert pathlib.Path(sys.argv[2]).read_bytes()\n"
                "import json, zipfile\n"
                "archive, = json.loads(sys.argv[3])[sys.argv[4]]\n"
                "assert zipfile.ZipFile(archive).read('claims.py')",
                group, check_input, "{artifacts}", reference]}],
        }
    contract_path.write_text(json.dumps(contract))
    assert run_git(repository, "add", ".").returncode == 0
    assert run_git(repository, "commit", "-m", "single-member unit").returncode == 0
    failed = runner.execute_build(repository, **options)
    assert failed["status"] in runner.FAILED_STATUSES, failed
    waiting = runner.reuse_operation_checks.CheckResultStore(repository).current.records("pending-build")
    assert len(waiting) == 1, failed.get("message", failed)
    pending, = waiting
    assert "completed_checks" not in pending
    original_zip = pathlib.Path(pending["result"]["artifacts"][reference][0]).read_bytes()
    original_identity = pending["result"]["artifact_identity"]
    (repository / harness).write_bytes(b"export const value = 1;\n")
    assert run_git(repository, "commit", "--only", "-m", "repair test harness", "--", harness).returncode == 0
    saved = []
    with monkeypatch.context() as interrupted:
        at_receipt = Mock(side_effect=KeyboardInterrupt)
        interrupted.setattr(completion, "prepare_versioned_build_receipt", at_receipt)
        for attempt in range(2):
            with pytest.raises(KeyboardInterrupt):
                runner.execute_build(repository, **options)
            pending, = runner.reuse_operation_checks.CheckResultStore(repository).current.records("pending-build")
            saved.append({row["operation"].rsplit(".", 1)[-1]: row["check_result"]["result_id"]
                          for row in pending["completed_checks"] if row["operation"].startswith(reference + ".")})
            archive = pathlib.Path(pending["result"]["artifacts"][reference][0])
            assert archive.read_bytes() == original_zip
            assert pending["result"]["artifact_identity"] == original_identity
            if attempt == 0:
                (repository / harness).write_bytes(b"export const value = 2;\n")
                assert run_git(repository, "commit", "--only", "-m", "finish harness fix", "--", harness).returncode == 0
    assert saved[0]["contents"] == saved[1]["contents"]
    assert saved[0]["harness"] != saved[1]["harness"]
    harness_revision = run_git(repository, "rev-parse", "HEAD").stdout.strip()
    args, options_at_receipt = at_receipt.call_args
    # A stale check, a different package attempt or a replaced dependency must
    # never qualify even an identical set of output bytes.
    command = options_at_receipt["command_result"]
    for changes, expected_error in (
        ({"artifact_identity": {**original_identity, "attemptId": "replacement"}}, "different build attempt"),
        ({"artifact_records": [{**command["artifact_records"][0], "sha256": "0" * 64}]}, "different package files"),
        ({"artifact_inputs": {"deliverables.packages.installer": []},
          "supplier_identities": {"deliverables.packages.installer": original_identity}}, "dependency identity"),
    ):
        with pytest.raises(storage.RecoveryRequired, match=expected_error):
            completion.prepare_versioned_build_receipt(*args, **{**options_at_receipt, "command_result": {**command, **changes}})
    obsolete = [json.loads(json.dumps(summary)) for summary in options_at_receipt["check_summaries"]]
    for summary in obsolete:
        for group_inputs in summary["inputGroups"].values():
            if group_inputs.get("workVersion") == harness_revision:
                group_inputs["workVersion"] = pending["source_commit"]
    with pytest.raises((storage.OperationError, results.StepResultError, ValueError)):
        completion.prepare_versioned_build_receipt(*args, **{**options_at_receipt, "check_summaries": obsolete})
    # One valid check of the ZIP cannot stand in for another required check.
    without_harness = [row for row in options_at_receipt["completed_results"]
                       if not row["operation"].endswith(".harness")]
    with pytest.raises(storage.OperationError, match="Missing required check result"):
        completion.prepare_versioned_build_receipt(*args, **{**options_at_receipt, "completed_results": without_harness})
    without_pass = [entry for entry in options_at_receipt["check_summaries"]
                    if not any(row["id"].endswith(".harness") for row in entry["checks"])]
    with pytest.raises(storage.RecoveryRequired, match="Missing passing result"):
        completion.prepare_versioned_build_receipt(*args, **{**options_at_receipt, "check_summaries": without_pass})
    # Neither artifact check needs to run at the new revision. Both passes
    # still describe this ZIP, even though each ran at a different commit.
    (repository / "unrelated.txt").write_text("documentation only")
    assert run_git(repository, "commit", "--only", "-m", "unrelated change", "--", "unrelated.txt").returncode == 0
    tested = run_git(repository, "rev-parse", "HEAD").stdout.strip()
    with monkeypatch.context() as interrupted:
        interrupted.setattr(completion, "_write_version_artifact_receipts", Mock(side_effect=KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            runner.execute_build(repository, **options)
    receipts_commit = run_git(repository, "rev-parse", "HEAD").stdout.strip()
    assert run_git(repository, "rev-parse", "HEAD^").stdout.strip() == tested
    first = runner.execute_build(repository, **options)
    assert first["status"] == "completed", first
    assert first["final_commit"] == receipts_commit
    assert run_git(repository, "rev-parse", first["tag"] + "^{commit}").stdout.strip() == receipts_commit
    receipt = json.loads(pathlib.Path(first["build_receipts"][0]).read_bytes())
    assert receipt["preTestCommit"] == pending["source_commit"] and receipt["testedCommit"] == tested
    assert receipt["identity"] == original_identity
    assert receipt["artifacts"][0]["sha256"] == hashlib.sha256(original_zip).hexdigest()
    summary = json.loads((repository / receipt["checkSummary"]["path"]).read_bytes())
    assert {row["id"].rsplit(".", 1)[-1]: row["result_id"] for row in summary["checks"]
            if row["id"].startswith(reference + ".")} == saved[1]
    harness_check = next(row for row in summary["checks"] if row["id"].endswith(".harness"))
    observed = summary["inputGroups"][harness_check["inputGroup"]]
    assert observed["workVersion"] == harness_revision != tested
    contents = next(row for row in summary["checks"] if row["id"].endswith(".contents"))
    assert summary["inputGroups"][contents["inputGroup"]]["workVersion"] == pending["source_commit"]
    assert observed["scope"]["artifacts"][reference] == [{"path": str(archive), "sha256": receipt["artifacts"][0]["sha256"]}]
    installed = results.read_artifact_receipt_chain(repository, tag=first["tag"], expected=original_identity)
    final_zip, = installed.artifacts
    assert installed.final_commit == receipts_commit
    assert final_zip.name == archive.name and final_zip.read_bytes() == original_zip
    # Once tagged, a test-only edit keeps the original package acceptance.
    (repository / harness).write_bytes(b"export const value = 3;\n")
    request = runner.OperationRequest(reference + ".actions.build", {
        "target": "python-3.14-windows", "version": first["version"],
        "artifact_directory": str(repository / ".unused-output"),
    })
    for _ in range(2):
        result = runner.execute_build(repository, [request], qualification_level=options["qualification_level"])
        assert result["status"] == "completed", result
        built = next(item for item in result["results"] if item["operation"].endswith(".build"))
        assert built["build_decision"] == "reused" and built["build_tag"] == first["tag"]
        assert (repository / ".build-count").read_text() == "x"
        assert not (repository / ".unused-output").exists()
        counts = (repository / ".git/review-count").read_text().splitlines()
        assert counts.count("contents") == 1 and counts.count("harness") == 3
    # The saved receipt contains no custom builder options; their absence
    # cannot stand for proof that this package was built with today's options.
    prepared = runner.prepare_operations(repository, [request])[0]
    builds = importlib.import_module("run_build_operations")
    assert builds.recorded_build(replace(prepared, parameters=(*prepared.parameters, ("mode", "debug"))), {})["result"] is None


PACKAGE_REVIEW = (
    "import json,os,pathlib,sys\n"
    "count=pathlib.Path(sys.argv[1])\n"
    "with count.open('a') as stream: stream.write('x')\n"
    "answer=json.loads(os.environ.get('CERATOPS_CHECK_ANSWER','null'))\n"
    "if answer is not None and not count.with_name('ask-again').exists(): sys.exit(0 if answer['answer']['approve'] else 6)\n"
    "print(json.dumps({'schema':'ceratops-check-decision','status':'decision_required',"
    "'question':'Accept these observed changes?', 'answer_schema':{'type':'object','required':['approve'],"
    "'properties':{'approve':{'type':'boolean'}},'additionalProperties':False},"
    "'payload':{'details':{'tests':['one','two']},'report':'review.txt'}}))\n"
)


@pytest.mark.parametrize("failure", ["compiler", "decision", "changed-package", "changed-check",
                                      "malformed-answer", "rejected-answer", "repeated-decision", "decision-cli", "ship-decision",
                                      "missing-tool", "tool-version-failed", "wrong-installed-version"])
def test_worktree_build_failure_preserves_cause_without_receipt_or_tag(tmp_path, failure, monkeypatch, capsys):
    repository, options = _worktree_build_case(tmp_path)
    if failure in {"missing-tool", "tool-version-failed", "wrong-installed-version"}:
        contract_path = repository / runner.DEFAULT_CONTRACT
        contract = json.loads(contract_path.read_text())
        executable = repository / "scripts" / ("version-tool.cmd" if os.name == "nt" else "version-tool")
        if failure == "tool-version-failed":
            executable.write_text("@echo off\necho probe output\necho probe failure 1>&2\nexit /b 7\n"
                                  if os.name == "nt" else
                                  "#!/bin/sh\necho probe output\necho probe failure >&2\nexit 7\n")
            executable.chmod(0o755)
        tool: dict[str, Any] = {"executable": str(executable)}
        if failure == "wrong-installed-version":
            tool = {"executable": sys.executable,
                    "version": {"read": ["{python}", "-c", "print('6.7.2')"]},
                    "version-from": {"file": "package.json", "key": "tools.compiler"}}
            (repository / "package.json").write_text(json.dumps({"tools": {"compiler": "6.7.3"}}))
        contract["repository"]["tools"] = {"builder": tool}
        contract["deliverables"]["packages"]["claims"]["actions"]["build"]["requires"]["tools"] = ["builder"]
        contract_path.write_text(json.dumps(contract))
        for _ in range(2):
            failed = runner.execute_build(repository, **options)
            assert failed["status"] in runner.FAILED_STATUSES, failed
            assert "builder" in failed["message"]
            assert run_git(repository, "tag", "--list").stdout == ""
            assert not list((repository / ".ceratops/build").glob("**/build_receipt.json"))
            details = failed["tool_failure"]
            assert details["tool"] == "builder"
            if failure == "wrong-installed-version":
                assert details["version"] == "6.7.2" and details["required"] == "6.7.3"
                assert "6.7.2" in failed["message"] and "6.7.3" in failed["message"]
                assert not (repository / ".build-count").exists()
            elif failure == "tool-version-failed":
                assert details["version"] is None
                assert details["exit_code"] == 7
                assert details["command"] == [str(executable), "--version"]
                assert "probe output" in details["stdout"] and "probe failure" in details["stderr"]
            else:
                assert "not installed" in details["error"]
        tool["executable"] = sys.executable
        if failure == "wrong-installed-version":
            tool["version"]["read"][-1] = (
                "from pathlib import Path; assert not Path('.build-count').exists(); print('6.7.3')")
        contract_path.write_text(json.dumps(contract))
        repaired = runner.execute_build(repository, **options)
        assert repaired["status"] == "completed", repaired
        receipt_path, = (repository / ".ceratops/build").glob("**/build_receipt.json")
        if failure == "wrong-installed-version":
            assert any(entry["version"] == "6.7.3" for entry in
                       json.loads(receipt_path.read_text())["platformAndTools"]["tools"])
            from run_build_operations import check_required_tool_version
            project = repository / "pyproject.toml"
            project.write_text('[project]\nrequires-python = ">=3.12, <4"\n')
            source = {"file": project.name, "key": "project.requires-python"}
            check_required_tool_version(repository, "python", source, "3.13.4")
            with pytest.raises(runner.OperationError, match="3.11.9"):
                check_required_tool_version(repository, "python", source, "3.11.9")
            manifest = repository / "package.json"
            manifest.write_text(json.dumps({"engines": {"node": "^22.4.0 || >=24 <25"}}))
            source = {"file": manifest.name, "key": "engines.node"}
            check_required_tool_version(repository, "node", source, "24.1.0")
            with pytest.raises(runner.OperationError, match="23.0.0"):
                check_required_tool_version(repository, "node", source, "23.0.0")
            for filename, content, key in (
                ("VERSION", "6.7.3\n", None),
                ("tools.ini", "[compiler]\nversion=6.7.3\n", "compiler.version"),
                ("tools.xml", '<project><compiler version="6.7.3"/></project>', "project.compiler.version"),
                ("tools.yml", "compiler:\n  version: 6.7.3\n", "compiler.version"),
            ):
                (tmp_path / filename).write_text(content)
                source = {"file": filename, **({"key": key} if key else {})}
                check_required_tool_version(tmp_path, "compiler", source, "6.7.3")
                with pytest.raises(runner.OperationError, match="6.7.2"):
                    check_required_tool_version(tmp_path, "compiler", source, "6.7.2")
        return
    if failure != "compiler":
        check_path = repository / "scripts/review.py"
        check_path.write_text(PACKAGE_REVIEW)
        review_count = tmp_path / "review-count"
        contract_path = repository / runner.DEFAULT_CONTRACT
        contract = json.loads(contract_path.read_text())
        check = contract["deliverables"]["packages"]["claims"]["actions"]["post-build-checks"]["check-groups"]["contents"]
        check.update(steps=[{"run": [sys.executable, "scripts/review.py", str(review_count)]}],
            **{"result-reusal": {"tracked-files": ["src/**", "pyproject.toml"],
                                 "tracked-setup-files": ["scripts/review.py"]}})
        contract_path.write_text(json.dumps(contract))
        assert run_git(repository, "add", "scripts/review.py", runner.DEFAULT_CONTRACT.as_posix()).returncode == 0
        assert run_git(repository, "commit", "--only", "-m", "declare package review", "--",
                       "scripts/review.py", runner.DEFAULT_CONTRACT.as_posix()).returncode == 0
        if failure == "ship-decision":
            from tests.repository_lifecycle.support import SHIP_REPOSITORY

            # Standalone Ship has a real remote, a native version write and a
            # post-build question. Stop before any GitHub request.
            cli = runpy.run_path(str(SHIP_REPOSITORY))
            branches = importlib.import_module("git_branch_operations")
            github = importlib.import_module("github_pr_workflow.ship")
            repo = repository
            assert run_git(repo, "restore", "--staged", "--worktree", "unrelated.txt").returncode == 0
            contract["deliverables"]["packages"]["claims"]["actions"]["deploy"] = {
                "requires": {"tools": []}, "parameters": ["destination"],
                "steps": [{"run": [sys.executable, "-c", "raise AssertionError('premature install')", "{{parameters.destination}}"]}],
            }
            contract_path.write_text(json.dumps(contract))
            assert run_git(repo, "commit", "-am", "Declare the installer destination").returncode == 0
            assert run_git(repo, "branch", "integ").returncode == 0
            (repo / "src/claims.py").write_text("print('updated')\n")
            assert run_git(repo, "commit", "-am", "Update a package on main").returncode == 0
            remote = tmp_path / "remote.git"
            assert run_git(repo, "init", "--bare", str(remote)).returncode == 0
            assert run_git(repo, "remote", "add", "origin", str(remote)).returncode == 0
            assert run_git(repo, "push", "origin", "main", "integ").returncode == 0
            assert run_git(repo, "switch", "integ").returncode == 0
            # Give release a change of its own, so this is a new shipment.
            (repo / "unrelated.txt").write_text("staged locally")
            assert run_git(repo, "commit", "-am", "Local release work").returncode == 0
            original = run_git(repo, "rev-parse", "HEAD").stdout.strip()
            ship_args = ["--repo-root", str(repo), "--head-branch", "integ",
                         "--deploy-operation", "deliverables.packages.claims.actions.deploy",
                         "--parameter", "destination=local path", "--parameter", "version=1.2.20b1"]
            task = tmp_path / "worktrees" / repo.name / "ship-release"
            with monkeypatch.context() as early:
                early.setattr(storage, "bind_artifact_inputs", Mock(side_effect=KeyboardInterrupt("before builder")))
                with pytest.raises(KeyboardInterrupt, match="before builder"):
                    cli["main"](ship_args)
            assert not (task / ".build-count").exists()
            assert cli["main"](ship_args) == 2, capsys.readouterr()
            question = json.loads(capsys.readouterr().out.splitlines()[-1])
            assert question["status"] == "decision_required"
            assert run_git(repo, "rev-parse", "HEAD").stdout.strip() == original
            resume = question["next_command"][2:]
            resume[-1] = json.dumps({question["decision_id"]: {"approve": True}})
            with monkeypatch.context() as untagged:
                untagged.setattr(completion, "_create_artifact_tag", Mock(side_effect=KeyboardInterrupt("before tag")))
                with pytest.raises(KeyboardInterrupt, match="before tag"):
                    cli["main"](resume)
            assert not run_git(task, "tag", "--list").stdout.strip()
            with monkeypatch.context() as accepted:
                accepted.setattr(branches, "_prepare_release_checkout", Mock(side_effect=KeyboardInterrupt("after receipt")))
                with pytest.raises(KeyboardInterrupt, match="after receipt"):
                    cli["main"](resume)
            assert run_git(task, "tag", "--list").stdout.strip()
            with monkeypatch.context() as publish:
                publish.setattr(github, "ship", Mock(side_effect=KeyboardInterrupt("before publishing")))
                with pytest.raises(KeyboardInterrupt, match="before publishing"):
                    cli["main"](resume)
            assert (task / ".build-count").read_text() == "x"
            assert review_count.read_text() == "xx"
            assert run_git(task, "rev-parse", "HEAD").stdout == run_git(repo, "rev-parse", "HEAD").stdout
            # A copied trailer cannot authorize unrelated changes.
            (task / "unrelated.txt").write_text("not a version change")
            assert run_git(task, "commit", "-am", "Ceratops-Source-Build: members/packages/claims/1.2.20b1 fake").returncode == 0
            with pytest.raises(branches.PromotionError, match="Unapproved"):
                branches._selected_worktree(repo, branches.SHIP_TASK_BRANCH,
                                             task_start=run_git(repo, "rev-parse", "HEAD").stdout.strip())
            return
        if failure == "decision-cli":
            request = options["requests"][0]
            assert runner.__file__ is not None
            command = [sys.executable, runner.__file__, "--repo-root", str(repository),
                       "--operation", request.operation, "--qualification-level", "beta"]
            for name, value in request.parameters.items():
                command.extend(["--parameter", name + "=" + value])
            waiting_process = subprocess.run(command, capture_output=True, text=True, check=False)
            assert waiting_process.returncode == 2, (waiting_process.stdout, waiting_process.stderr)
            waiting = json.loads(waiting_process.stdout.splitlines()[-1])
        else:
            waiting = runner.execute_build(repository, **options)
        assert waiting["status"] == "decision_required", waiting
        assert waiting["payload"] == {"details": {"tests": ["one", "two"]}, "report": "review.txt"}
        assert run_git(repository, "tag", "--list").stdout == ""
        assert (repository / ".build-count").read_text() == "x"
        again = runner.execute_build(repository, **options)
        assert again["status"] == "decision_required" and again["decision_id"] == waiting["decision_id"], again
        assert (repository / ".build-count").read_text() == "x"
        assert review_count.read_text() == "x"
        if failure == "changed-package":
            package = next(storage._artifact_store_path(repository, temporary=True).rglob("*.whl"))
            package.write_bytes(b"changed after the question")
        elif failure == "changed-check":
            check_path.write_text(check_path.read_text() + "# new check input\n")
        answers = {waiting["decision_id"]: {"approve": True}}
        if failure == "malformed-answer":
            malformed = runner.execute_build(repository, **options, check_answers={waiting["decision_id"]: {"approve": "yes"}})
            assert malformed["status"] in runner.FAILED_STATUSES, malformed
            assert review_count.read_text() == "x"
            assert (repository / ".build-count").read_text() == "x"
            assert run_git(repository, "tag", "--list").stdout == ""
        elif failure == "rejected-answer":
            rejected = runner.execute_build(repository, **options, check_answers={waiting["decision_id"]: {"approve": False}})
            assert rejected["status"] in runner.FAILED_STATUSES, rejected
            assert run_git(repository, "tag", "--list").stdout == ""
            current = runner.reuse_operation_checks.CheckResultStore(repository).current
            assert not current.records("check-decision")
            return
        elif failure == "repeated-decision":
            (tmp_path / "ask-again").touch()
        if failure == "decision-cli":
            command = waiting["next_command"]
            command[-1] = json.dumps(answers)
            answered_process = subprocess.run(command, capture_output=True, text=True, check=False)
            assert answered_process.returncode == 0, (answered_process.stdout, answered_process.stderr)
            answered = json.loads(answered_process.stdout.splitlines()[-1])
        else:
            answered = runner.execute_build(repository, **options, check_answers=answers)
        if failure in {"changed-package", "changed-check", "repeated-decision"}:
            assert answered["status"] == "decision_required", answered
            if failure != "repeated-decision":
                assert "answer_not_applied" in json.dumps(answered)
            else:
                (tmp_path / "ask-again").unlink()
            assert answered["decision_id"] != waiting["decision_id"], answered
            answers = {answered["decision_id"]: {"approve": True}}
            answered = runner.execute_build(repository, **options, check_answers=answers)
        assert answered["status"] == "completed", answered
        expected_builds = "xx" if failure == "changed-package" else "x"
        assert (repository / ".build-count").read_text() == expected_builds
        assert not list(storage._artifact_store_path(repository, temporary=True).rglob("*.whl"))
        current = runner.reuse_operation_checks.CheckResultStore(repository).current
        assert not current.records("check-decision") and not current.records("pending-build")
        return
    (repository / ".fail-build").touch()
    result = runner.execute_build(repository, **options)
    assert result["status"] in runner.FAILED_STATUSES, result
    assert "compiler rejected source" in json.dumps(result)
    assert run_git(repository, "tag", "--list").stdout == ""
    assert not list((repository / ".ceratops/build").glob("**/build_receipt.json"))
    assert not list(storage._artifact_store_path(repository, temporary=True).rglob("build_request.json"))
    assert not list(storage._artifact_store_path(repository, worktree=True).glob("members/*/*/*/*/artifact-receipt.json"))
    temporary = storage._artifact_store_path(repository, temporary=True) / "members/packages/claims"
    previous = next(temporary.iterdir()) / "partial.bin"
    previous.write_bytes(b"discard even the same unfinished version")
    for version in ("1.1.0b1", "1.1.0b2", "1.1.0b3"):
        stale = temporary / version
        stale.mkdir(parents=True)
        (stale / "failed-output.bin").write_bytes(b"old failed output")
    failed_again = runner.execute_build(repository, **options)
    assert failed_again["status"] in runner.FAILED_STATUSES
    assert not previous.exists()
    assert not list(temporary.rglob("failed-output.bin"))
    assert len(list(temporary.iterdir())) == 1
    (repository / ".fail-build").unlink()
    fixed = runner.execute_build(repository, **options)
    assert fixed["status"] == "completed", fixed
    assert not list(temporary.iterdir())
    assert (repository / ".build-count").read_text() == "x"


@pytest.mark.parametrize("effect", ["source-stage", "source-commit", "git-failure", "receipt", "completion", "temporary-cleanup",
                                  "version-write", "pin-write", "lock-write", "lock-failure", "pin-conflict",
                                  "server-version", "server-pin", "server-commit"])
@pytest.mark.parametrize("timing", ["before", "after"])
@pytest.mark.parametrize("release", [False, True])
def test_worktree_build_repeats_commit_and_completion_handoffs(tmp_path, monkeypatch, effect, timing, release):
    selected_server = effect.startswith('server-')
    linked = selected_server or effect in {'source-commit', 'version-write', 'pin-write', 'lock-write', 'lock-failure', 'pin-conflict'}
    repository, options = _worktree_build_case(tmp_path, linked=linked)
    if selected_server:
        server = 'deliverables.mcp-servers.mcp'
        contract_file = repository / runner.DEFAULT_CONTRACT
        contract = json.loads(contract_file.read_bytes())
        contract['deliverables']['mcp-servers'] = {'mcp': {
            'root-dir': 'mcp', 'manifest': 'mcp/mcp-server.json', 'build-after': ['deliverables.packages.claims'],
            'actions': {'pre-build-checks': {'check-groups': {'source': {
                'requires': {'tools': []}, 'no-op': 'Covered by repository checks.'}}},
                'deploy': {'requires': {'tools': []}, 'steps': [{'handoff': {
                    'lifecycle': 'ceratops-mcp-server-lifecycle', 'action': 'install', 'inputs': {'mcp-server': 'mcp'}}}]}}}}
        contract_file.write_text(json.dumps(contract))
        (repository / 'mcp/mcp-server.json').write_text('{"schema":2,"module":"mcp"}')
        assert run_git(repository, 'add', 'mcp', str(runner.DEFAULT_CONTRACT)).returncode == 0
        assert run_git(repository, 'commit', '--only', '-m', 'declare server', '--', 'mcp', str(runner.DEFAULT_CONTRACT)).returncode == 0
        options.update(requests=[runner.OperationRequest('deliverables.packages.claims.actions.build', {'version': '1.2.20b1'})],
                       compare_builds_from=run_git(repository, 'rev-parse', 'HEAD').stdout.strip(),
                       run_delivery=False, version_choices={server: {'bump': 'major', 'reason': 'The client API changes.'}})
        if release:
            options['deferred_installs'] = [server + '.actions.deploy']
        else:
            options['requests'].append(runner.OperationRequest(server + '.actions.deploy'))
    if linked:
        options['version_source_commit'] = run_git(repository, 'rev-parse', 'HEAD').stdout.strip()
    if release:
        assert run_git(repository, "branch", "-m", "integ").returncode == 0
    flow = importlib.import_module("execute_worktree_build")
    if effect == 'pin-conflict':
        source = repository / 'runtime/pyproject.toml'
        before = source.read_bytes()
        source.write_bytes(before + b'[tool.uv]\nconstraint-dependencies=["claims<1.2.20"]\n')
        head = run_git(repository, 'rev-parse', 'HEAD').stdout.strip()
        failed = runner.execute_build(repository, **options)
        assert failed['status'] == 'version_decision_required', failed
        assert failed['version_decisions'][0]['requirement'] == 'claims<1.2.20'
        assert run_git(repository, 'rev-parse', 'HEAD').stdout.strip() == head
        assert not (repository / '.build-count').exists()
        source.write_bytes(before)
        result = runner.execute_build(repository, **options)
        assert result['status'] == 'completed', result
        return
    source_effect = effect in {"source-stage", "source-commit", "server-commit", "git-failure"}
    owner = flow if source_effect else storage if effect == "temporary-cleanup" else completion
    name = ("_git" if source_effect else "_remove_versioned_tree"
            if effect == "temporary-cleanup" else "complete_versioned_artifacts")
    if effect in {'version-write', 'server-version'}:
        owner, name = flow, 'write_declared_version'
    elif effect == 'receipt':
        owner, name = completion, 'prepare_versioned_build_receipt'
    elif effect in {'pin-write', 'server-pin'}:
        owner, name = flow.os, 'replace'
    elif effect in {'lock-write', 'lock-failure'}:
        owner, name = flow.release_lock_module(), 'run_protected_command'
    if effect == "temporary-cleanup":
        stale = storage._artifact_store_path(repository, temporary=True) / "members/packages/claims/1.1.0b1"
        stale.mkdir(parents=True)
        (stale / "partial.bin").write_bytes(b"unfinished")
    original = getattr(owner, name)
    fired = False

    def interrupted(*args, **kwargs):
        nonlocal fired
        match = not fired and (not source_effect or ("add" if effect == "source-stage" else "commit") in args[1:])
        if effect == 'server-version':
            match = not fired and kwargs.get('reference') == 'deliverables.mcp-servers.mcp'
        elif effect in {'pin-write', 'server-pin'}:
            match = not fired and pathlib.Path(args[1]) == repository / 'mcp/pyproject.toml'
            if match and selected_server:
                match = '==1.2.20b1' in pathlib.Path(args[0]).read_text()
        elif effect in {'lock-write', 'lock-failure'}:
            match = not fired and args[0][:2] == ['uv', 'lock'] and '--check' not in args[0]
        if match:
            fired = True
        if match and effect in {"git-failure", 'lock-failure'}:
            if timing == "after":
                original(*args, **kwargs)
            return subprocess.CompletedProcess(args[0] if linked else ["git", *args[1:]], 7,
                                               "preparation output", "preparation failed")
        if match and timing == "before":
            raise KeyboardInterrupt("test interruption")
        result = original(*args, **kwargs)
        if match:
            raise KeyboardInterrupt("test interruption")
        return result

    with monkeypatch.context() as scoped:
        scoped.setattr(owner, name, interrupted)
        if effect in {"git-failure", 'lock-failure'}:
            failed = runner.execute_build(repository, **options)
            assert failed["status"] in runner.FAILED_STATUSES, failed
            assert "preparation failed" in json.dumps(failed) and "preparation output" in json.dumps(failed)
            assert not (repository / ".build-count").exists()
        else:
            with pytest.raises(KeyboardInterrupt, match="test interruption"):
                runner.execute_build(repository, **options)
    assert fired
    if effect == "receipt" and timing == "before" and release:
        # A plain post-build command has no saved pass. It must run on the
        # same wheel again and bind its new execution to that wheel.
        assert run_git(repository, "commit", "--only", "-m", "edit notes", "--", "unrelated.txt").returncode == 0
    result = runner.execute_build(repository, **options)
    assert result["status"] == "completed", result
    if effect == "receipt" and timing == "before" and release:
        receipt = json.loads(pathlib.Path(result["build_receipts"][0]).read_bytes())
        assert receipt["preTestCommit"] != receipt["testedCommit"]
        assert receipt["artifactTests"][0]["version"] == receipt["testedCommit"]
        assert receipt["artifactTests"][0]["artifacts"][0]["sha256"] == receipt["artifacts"][0]["sha256"]
    # Passed checks survive interruption before the receipt or its final commit.
    assert (repository / ".build-count").read_text() == "x"
    assert not list(storage._artifact_store_path(repository, temporary=True).rglob("partial.bin"))
    if linked:
        import tomllib
        for name in ('runtime', 'mcp'):
            manifest = tomllib.loads((repository / name / 'pyproject.toml').read_text())
            assert manifest['project']['version'] == ('10.0.0' if selected_server and name == 'mcp' else '9.0.0')
            assert '==1.2.20b1' in manifest['project']['dependencies'][0]
            assert manifest['project']['optional-dependencies']['range'] == ['claims>=1.2,<2']
        assert '[reports]' in (repository / 'mcp/pyproject.toml').read_text()
        assert "python_version >= '3.11'" in (repository / 'mcp/pyproject.toml').read_text()
        locked = subprocess.run(['uv', 'lock', '--offline', '--check', '--project', str(repository)],
                                capture_output=True, text=True, check=False)
        assert locked.returncode == 0, locked.stderr
        repeated = runner.execute_build(repository, **options)
        assert repeated['status'] == 'completed', repeated
        assert (repository / '.build-count').read_text() == 'x'
        assert run_git(repository, 'diff', '--cached', '--name-only').stdout.strip() == 'unrelated.txt'


@pytest.fixture(params=["installed", "portable", "generated", "reference"])
def build_reader(request, tmp_path):
    if request.param == "installed":
        return vars(results)
    root = pathlib.Path(__file__).resolve().parents[2]
    path = root / "scripts/result_records.py"
    if request.param == "generated":
        from tests.repository_lifecycle.test_generated_test_scripts import _write_generated_runner

        path = _write_generated_runner(tmp_path / "generated", ["tests"])
    elif request.param == "reference":
        path = root / "docs/result_records.py.tmpl"
    return runpy.run_path(str(path))


@pytest.mark.parametrize("key", ["claims", "members/packages/claims", "bundles/claims"])
def test_build_selection_uses_tags_in_current_history(tmp_path, build_reader, key):
    repository, _ = _versioned_repository(tmp_path)
    for version in ("1.2.0", "1.3.0rc1", "1.3.0b1", "1.3.1a1"):
        _tag_summary(repository, version, _empty_summary(), key=key)
    # A newer unfinished preparation and a completed build from another branch
    # cannot replace this checkout's previous completed build.
    _tag_summary(repository, "1.4.0a1", _empty_summary(), tagged=False, key=key)
    original_branch = run_git(repository, "branch", "--show-current").stdout.strip()
    assert run_git(repository, "switch", "-c", "different-history").returncode == 0
    _tag_summary(repository, "9.0.0", _empty_summary(), key=key)
    assert run_git(repository, "switch", original_branch).returncode == 0
    for level, version in {"alpha": "1.3.1a1", "beta": "1.3.1a1", "rc": "1.3.0rc1", "final": "1.2.0"}.items():
        selected = build_reader["select_build_check_summaries"](repository, qualification_level=level)
        assert [item["tag"] for item in selected] == [key + "/" + version]
    assert build_reader["select_build_check_summaries"](repository, target="absent") == []


@pytest.mark.parametrize("moved", [False, True])
@pytest.mark.parametrize("summary_name", ["check_summary.json", "build_check_summary.json", "checks.json"])
def test_git_summary_survives_missing_logs_and_ignores_checkout_summary_edits(tmp_path, build_reader, moved, summary_name):
    repository, _ = _versioned_repository(tmp_path)
    summary = _empty_summary()
    summary["checks"] = [{"kind": "source-check", "id": "original", "status": "passed", "result_id": "stable-original"}]
    tag, path = _tag_summary(repository, "1.2.9b1", summary, summary_name=summary_name,
                             receipt_root="prior-build-records" if moved else ".ceratops/build")
    if moved:
        assert build_reader["select_build_check_summaries"](repository) == []
        original = path.read_bytes()
        relative = path.relative_to(repository / "prior-build-records")
        (repository / ".ceratops").mkdir(exist_ok=True)
        (repository / "prior-build-records").rename(repository / ".ceratops/build")
        path = repository / ".ceratops/build" / relative
        assert path.read_bytes() == original
        assert run_git(repository, "add", "-A", "--", "prior-build-records", ".ceratops/build").returncode == 0
        assert run_git(repository, "commit", "-m", "Move unchanged build records").returncode == 0
    path.with_name(summary_name).write_text("broken local bytes")
    selected = build_reader["select_build_check_summaries"](repository)[0]
    assert selected["summary"] == summary and selected["tag"] == tag
    assert selected["receiptPath"].startswith("prior-build-records/" if moved else ".ceratops/build/")
    assert not (repository / ".git/ceratops/artifacts").exists()
    _tag_summary(repository, "1.2.9b2", None)
    selected = build_reader["select_build_check_summaries"](repository)[0]
    assert selected["tag"] == "claims/1.2.9b2" and selected["summary"]["checks"] == []


@pytest.mark.parametrize("change", ["hash", "size", "outside", "unlisted"])
def test_invalid_tagged_summary_link_blocks_reuse(tmp_path, build_reader, change):
    repository, _ = _versioned_repository(tmp_path)
    tag, path = _tag_summary(repository, "1.2.9b1", _empty_summary(), tagged=False)
    receipt = json.loads(path.read_bytes())
    link = receipt["checkSummary"]
    expected = "differs from its receipt"
    if change == "hash":
        link["sha256"] = "0" * 64
    elif change == "size":
        link["size"] += 1
    elif change == "outside":
        sibling = repository / link["path"]
        outside = sibling.parent.parent / sibling.name
        sibling.rename(outside)
        link["path"] = outside.relative_to(repository).as_posix()
        receipt["committedResultPaths"] = sorted([receipt["receiptPath"], link["path"]])
        expected = "check-summary"
    else:
        receipt["committedResultPaths"] = [receipt["receiptPath"]]
        expected = "Committed result paths|check-summary"
    path.write_bytes(results._canonical_new_receipt_bytes(receipt))
    assert run_git(repository, "add", ".ceratops/build").returncode == 0
    assert run_git(repository, "commit", "-m", "broken summary link").returncode == 0
    assert run_git(repository, "tag", tag).returncode == 0
    with pytest.raises(ValueError, match=expected):
        build_reader["select_build_check_summaries"](repository)


@pytest.mark.parametrize("boundary", ["before", "after"])
@pytest.mark.parametrize("effect", ["pending receipt", "result commit"])
def test_summary_and_receipt_writes_repeat_without_early_tag(tmp_path, monkeypatch, boundary, effect):
    repository, commit = _versioned_repository(tmp_path)
    target, version = "python-3.14-windows", "1.2.10b1"
    transaction = _bound_test_build(repository, repository="example/project", release_bundle="claims", version=version,
                                    required_targets=[target], attempt_id="summary-effects", pre_test_commit=commit)
    receipt = _versioned_build_receipt(tmp_path, commit=commit, version=version, target=target,
                                       required_targets=[target], attempt_id="summary-effects")
    _write_versioned_outputs(repository, transaction, receipt)
    owner, name = ((completion.CurrentCheckResults, "put") if effect == "pending receipt"
                   else (completion, "_git_bytes"))
    original = getattr(owner, name)
    def interrupted(*args, **kwargs):
        selected = effect == "pending receipt" or kwargs.get("label") == "publish tested build receipts"
        if selected and boundary == "before":
            raise OSError("interrupted summary write")
        result = original(*args, **kwargs)
        if selected and boundary == "after":
            raise OSError("interrupted summary write")
        return result
    with monkeypatch.context() as scoped:
        scoped.setattr(owner, name, interrupted)
        with pytest.raises(OSError, match="interrupted summary"):
            prepared = completion.prepare_versioned_build_receipt(transaction, target, receipt)
            completion.complete_versioned_artifacts(transaction, [prepared])
    assert not storage._artifact_tag_exists(repository, "claims", version)
    assert run_git(repository, "status", "--porcelain", "--", ".ceratops/build").stdout == ""
    prepared = completion.prepare_versioned_build_receipt(transaction, target, receipt)
    assert completion.prepare_versioned_build_receipt(transaction, target, receipt).raw == prepared.raw
    completed = completion.complete_versioned_artifacts(transaction, [prepared])
    selected = results.read_build_check_summary(repository, completed.tag, prepared.receipt_path)
    assert selected["summary"]["checks"] and selected["commit"] == completed.final_commit


def test_failed_compact_check_cannot_create_completed_receipt(tmp_path):
    repository, commit = _versioned_repository(tmp_path)
    target, version = "python-3.14-windows", "1.2.10b1"
    transaction = _bound_test_build(repository, repository="example/project", release_bundle="claims", version=version,
                                    required_targets=[target], attempt_id="summary-failure", pre_test_commit=commit)
    receipt = _versioned_build_receipt(tmp_path, commit=commit, version=version, target=target,
                                       required_targets=[target], attempt_id="summary-failure")
    _write_versioned_outputs(repository, transaction, receipt)
    summary = _empty_summary()
    summary["checks"] = [{"kind": "pytest", "id": "test_failed", "status": "failed", "required": True}]
    with pytest.raises(storage.OperationError, match="has not passed"):
        completion.prepare_versioned_build_receipt(transaction, target, receipt, check_summaries=[summary])
    assert not (repository / transaction.receipt_path(target)).exists()
    assert not storage._artifact_tag_exists(repository, "claims", version)


@pytest.mark.parametrize("changed", [False, True])
def test_completion_binds_original_summary_facts_to_current_source(tmp_path, changed):
    repository, commit = _versioned_repository(tmp_path)
    target, version = "python-3.14-windows", "1.2.11b1"
    transaction = _bound_test_build(repository, repository="example/project", release_bundle="claims", version=version,
                                    required_targets=[target], attempt_id="summary-inputs", pre_test_commit=commit)
    receipt = _versioned_build_receipt(tmp_path, commit=commit, version=version, target=target,
                                       required_targets=[target], attempt_id="summary-inputs")
    _write_versioned_outputs(repository, transaction, receipt)
    inputs = {"product_inputs": {"src/claims.py": hashlib.sha256((repository / "src/claims.py").read_bytes()).hexdigest()}}
    group = hashlib.sha256(json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    summary = _empty_summary()
    summary["inputGroups"][group] = inputs
    check = {"kind": "pytest", "id": "original-test", "status": "passed", "result_id": "original-result",
             "check_version": "original-check-version", "qualificationLevel": "beta", "inputGroup": group}
    summary["checks"] = [check]
    writer = runpy.run_path(str(pathlib.Path(__file__).resolve().parents[2] / "scripts/result_records.py"))
    current = writer["CurrentCheckResults"](repository)
    current_record = {**{key: value for key, value in check.items() if key != "inputGroup"}, "inputs": inputs}
    current.put("pytest", check["id"], {"target": target}, current_record)
    original_current = current.records("pytest")
    if changed:
        (repository / "src/claims.py").write_text("changed source\n")
        with pytest.raises(storage.OperationError, match="different source bytes"):
            completion.prepare_versioned_build_receipt(transaction, target, receipt, check_summaries=[summary])
        assert not (repository / transaction.receipt_path(target)).exists()
        assert not storage._artifact_tag_exists(repository, "claims", version)
    else:
        prepared = completion.prepare_versioned_build_receipt(transaction, target, receipt, check_summaries=[summary])
        completed = completion.complete_versioned_artifacts(transaction, [prepared])
        saved = results.read_build_check_summary(repository, completed.tag, prepared.receipt_path)["summary"]
        assert check in saved["checks"] and saved["inputGroups"][group] == inputs
        assert current.records("pytest") == original_current
        assert current.records("pending-build") == []
        current.put("pytest", check["id"], {"target": target}, {**current_record, "status": "failed", "result_id": "later-failure"})
        assert results.read_build_check_summary(repository, completed.tag, prepared.receipt_path)["summary"] == saved
        current.path.unlink()
        assert results.read_build_check_summary(repository, completed.tag, prepared.receipt_path)["summary"] == saved


def test_versioned_receipts_persist_exact_multi_target_direct_state(tmp_path) -> None:
    repository, commit = _versioned_repository(tmp_path)
    targets = ["python-3.14-windows", "python-3.14-linux"]
    attempt_id = "attempt-beta-001"
    transaction = _bound_test_build(
        repository,
        repository="example/project",
        release_bundle="claims",
        version="1.2.3b1",
        required_targets=targets,
        attempt_id=attempt_id,
        pre_test_commit=commit,
    )
    prepared = []
    receipts = {}
    for target in targets:
        receipt = _versioned_build_receipt(
            tmp_path,
            commit=commit,
            version="1.2.3b1",
            target=target,
            required_targets=targets,
            attempt_id=attempt_id,
        )
        _write_versioned_outputs(repository, transaction, receipt)
        measured = storage.measure_versioned_artifact(
            transaction,
            target,
            {"type": "python-wheel", "path": receipt["artifacts"][0]["path"]},
        )
        assert measured == receipt["artifacts"][0]
        result = completion.prepare_versioned_build_receipt(
            transaction, target, receipt
        )
        saved = results.parse_committed_build_receipt(result.raw).value
        assert {key: saved[key] for key in receipt if key != "committedResultPaths"} == {
            key: value for key, value in receipt.items() if key != "committedResultPaths"
        }
        assert saved["tag"] == "claims/1.2.3b1"
        summary = repository / saved["checkSummary"]["path"]
        assert summary == (repository / saved["receiptPath"]).with_name("build_check_summary.json")
        assert saved["checkSummary"]["path"] in saved["committedResultPaths"] and not summary.exists()
        assert result.sha256 == hashlib.sha256(result.raw).hexdigest()
        assert not result.worktree_path.exists()
        assert completion.load_prepared_versioned_receipts(transaction, target=target) == (result,)
        assert result.receipt_path.endswith(f"/{target}/build_receipt.json")
        prepared.append(result)
        receipts[target] = receipt

    assert all(item.store_files and item.git_files for item in prepared)
    assert all(not item.worktree_path.exists() for item in prepared)
    assert not list(transaction.store.glob("claims/1.2.3b1/**/artifact-receipt.json"))
    assert transaction.version_root.is_dir()
    current = completion.CurrentCheckResults(repository)
    saved_mtime = current.path.stat().st_mtime_ns
    repeated = completion.prepare_versioned_build_receipt(
        transaction, targets[0], receipts[targets[0]]
    )
    assert repeated.raw == prepared[0].raw
    assert current.path.stat().st_mtime_ns == saved_mtime
    completion.complete_versioned_artifacts(transaction, prepared)
    assert all(item.worktree_path.read_bytes() == item.raw for item in prepared)
    assert not current.records("pending-build")


def test_versioned_receipt_rejects_changed_tested_artifact(tmp_path) -> None:
    repository, commit = _versioned_repository(tmp_path)
    target = "python-3.14-windows"
    transaction = _bound_test_build(
        repository,
        repository="example/project",
        release_bundle="claims",
        version="1.2.4b1",
        required_targets=[target],
        attempt_id="attempt-beta-002",
        pre_test_commit=commit,
    )
    receipt = _versioned_build_receipt(
        tmp_path,
        commit=commit,
        version="1.2.4b1",
        target=target,
        required_targets=[target],
        attempt_id="attempt-beta-002",
    )
    assert receipt["receiptPath"] == ".ceratops/build/claims/1.2.4b1/build_receipt.json"
    _write_versioned_outputs(repository, transaction, receipt)
    measured = storage.measure_versioned_artifact(
        transaction,
        target,
        {"type": "python-wheel", "path": receipt["artifacts"][0]["path"]},
    )
    assert measured["sha256"] == receipt["artifacts"][0]["sha256"]
    artifact = transaction.target_output(target).joinpath(
        *pathlib.PurePosixPath(receipt["artifacts"][0]["path"]).parts
    )
    artifact.write_bytes(b"changed after artifact tests")
    with pytest.raises(results.StepResultError, match="(size|SHA-256) mismatch"):
        completion.prepare_versioned_build_receipt(transaction, target, receipt)
    assert not (repository / transaction.receipt_path(target)).exists()



@pytest.mark.parametrize("effect", ["_create_result_commit", "_write_version_artifact_receipts",
                                  "_create_artifact_tag", "_remove_completed_build_temp"])
@pytest.mark.parametrize("timing", ["before", "after"])
def test_versioned_completion_repeats_before_and_after_each_effect(tmp_path, monkeypatch, effect, timing):
    repository, checkpoint, transaction, prepared, _receipts = _prepared_versioned_completion(tmp_path)
    original = getattr(completion, effect)

    def interrupted(*args, **kwargs):
        if timing == "after":
            original(*args, **kwargs)
        raise OSError("completion interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(completion, effect, interrupted)
        with pytest.raises(OSError, match="completion interrupted"):
            completion.complete_versioned_artifacts(transaction, prepared)
    fresh = completion.read_artifact_build(
        repository, repository=transaction.repository, release_bundle=transaction.release_bundle,
        version=transaction.version, required_targets=transaction.required_targets,
    )
    done = completion.complete_versioned_artifacts(fresh)
    assert completion.complete_versioned_artifacts(fresh) == done
    assert run_git(repository, "rev-list", "--count", f"{checkpoint}..HEAD").stdout.strip() == "1"
    assert not (storage._artifact_store_path(repository, temporary=True) / transaction.release_bundle / transaction.version).exists()
    assert all(path.is_file() for path in done.artifact_receipts)


def test_versioned_completion_commits_only_results_and_binds_every_target(
    tmp_path,
) -> None:
    repository, checkpoint, transaction, prepared, _receipts = (
        _prepared_versioned_completion(tmp_path)
    )
    assert run_git(repository, "config", "core.autocrlf", "true").returncode == 0
    unrelated = _write_fixture_bytes(repository, "notes.txt", b"keep staged\n")
    assert run_git(repository, "add", "notes.txt").returncode == 0
    tested_bytes = {
        (target, path.relative_to(transaction.target_output(target))): path.read_bytes()
        for target in transaction.required_targets
        for path in transaction.target_output(target).rglob("*")
        if path.is_file()
    }

    completed = completion.complete_versioned_artifacts(transaction, prepared)

    assert {item.target: item.raw for item in completion.load_prepared_versioned_receipts(transaction)} == {
        item.target: item.raw for item in prepared}
    assert run_git(repository, "rev-parse", "HEAD").stdout.strip() == completed.final_commit
    assert run_git(
        repository, "rev-parse", f"refs/tags/{completed.tag}^{{commit}}"
    ).stdout.strip() == completed.final_commit
    assert run_git(
        repository, "rev-parse", f"{completed.final_commit}^"
    ).stdout.strip() == checkpoint
    expected_paths = {
        path
        for receipt in (results.parse_committed_build_receipt(item.raw).value for item in prepared)
        for path in receipt["committedResultPaths"]
    }
    assert set(
        run_git(
            repository,
            "diff",
            "--name-only",
            checkpoint,
            completed.final_commit,
        ).stdout.splitlines()
    ) == expected_paths
    assert run_git(repository, "diff", "--cached", "--name-only").stdout.strip() == (
        unrelated.relative_to(repository).as_posix()
    )
    assert not transaction.version_root.exists()
    assert not (transaction.store / ".pending").exists()
    assert not (transaction.store / ".staging").exists()
    assert all(path.is_file() for path in completed.artifact_receipts)
    assert all(
        results.read_artifact_receipt(path).value["finalCommit"]
        == completed.final_commit
        for path in completed.artifact_receipts
    )
    assert not transaction.version_root.exists()
    assert all((transaction.artifact_receipt(target).parent / relative).read_bytes() == raw
               for (target, relative), raw in tested_bytes.items())
    for path in completed.artifact_receipts:
        selected = results.read_artifact_receipt_chain(
            repository, artifact_receipt_path=path
        )
        assert selected.final_commit == completed.final_commit


def test_versioned_fresh_instance_discovers_attempt_and_reuses_prepared_results(tmp_path) -> None:
    repository, checkpoint, transaction, prepared, _receipts = _prepared_versioned_completion(tmp_path)
    waiting = completion.CurrentCheckResults(repository).records("pending-build")
    assert all(not item.worktree_path.exists() for item in prepared)
    # An old interrupted producer may have left its request beside passing files.
    obsolete_request = transaction.version_root / "build_request.json"
    obsolete_request.write_bytes(b"obsolete request data")
    fresh = _checkpoint_child(repository,
        "transaction=complete_artifact_builds.read_artifact_build(repo,repository='example/project',release_bundle='claims',"
        "version='1.2.5b1',required_targets=['python-3.14-linux','python-3.14-windows'])\n"
        "print(transaction.attempt_id)\n"
        "prepared=complete_artifact_builds.load_prepared_versioned_receipts(transaction)\n"
        "assert len(prepared)==2\n")
    assert fresh.returncode == 0, fresh.stderr
    assert fresh.stdout.strip() == transaction.attempt_id
    assert not obsolete_request.exists()
    assert completion.CurrentCheckResults(repository).records("pending-build") == waiting
    assert all(not item.worktree_path.exists() for item in prepared)
    assert not (transaction.store.parent / "operations/artifact-versions").exists()
    assert not (transaction.store.parent / "locks/artifact-versions").exists()
    repeated = _bound_test_build(
        repository, repository=transaction.repository, release_bundle=transaction.release_bundle,
        version=transaction.version, required_targets=transaction.required_targets,
        pre_test_commit=checkpoint,
    )
    assert repeated.attempt_id == transaction.attempt_id
    assert completion.load_prepared_versioned_receipts(repeated) == tuple(prepared)
    # An unrelated commit cannot discard the already checked package.
    assert run_git(repository, "commit", "--allow-empty", "-m", "unrelated").returncode == 0
    reused = storage.allocate_artifact_version(
        repository, repository=transaction.repository, release_bundle=transaction.release_bundle,
        version=transaction.version, required_targets=transaction.required_targets,
    )
    assert reused.attempt_id == repeated.attempt_id
    assert reused.pre_test_commit == checkpoint


def test_versioned_completion_needs_no_checkpoint_directory(tmp_path, monkeypatch) -> None:
    repository, _checkpoint, transaction, prepared, receipts = _prepared_versioned_completion(tmp_path)
    first = completion.complete_versioned_artifacts(transaction, prepared)
    second = completion.complete_versioned_artifacts(transaction, prepared)
    assert first == second
    assert not (transaction.store.parent / "operations/artifact-versions").exists()
    assert not (transaction.store.parent / "locks/artifact-versions").exists()
    for _ in range(2):
        reads = Mock(wraps=results.read_artifact_receipt_chain)
        with monkeypatch.context() as patch:
            patch.setattr(results, "read_artifact_receipt_chain", reads)
            fresh = completion.read_artifact_build(
                repository, repository=transaction.repository, release_bundle=transaction.release_bundle,
                version=transaction.version, required_targets=transaction.required_targets,
            )
        assert [call.kwargs["expected"]["target"] for call in reads.call_args_list] == list(transaction.required_targets)
        assert completion.complete_versioned_artifacts(fresh) == first
    # No loaded record survives a later call. Damage to either target's retained
    # bytes must still stop reopening, including the target read first.
    for target in transaction.required_targets:
        artifact = transaction.artifact_receipt(target).parent / receipts[target]["artifacts"][0]["path"]
        original = artifact.read_bytes()
        artifact.write_bytes(b"changed retained output")
        try:
            with pytest.raises(results.StepResultError, match="(size|SHA-256) mismatch"):
                completion.read_artifact_build(
                    repository, repository=transaction.repository, release_bundle=transaction.release_bundle,
                    version=transaction.version, required_targets=transaction.required_targets,
                )
        finally:
            artifact.write_bytes(original)


def test_versioned_request_may_own_multiple_units_without_premature_cleanup(tmp_path) -> None:
    repository, checkpoint, transaction, prepared, _receipts = _prepared_versioned_completion(tmp_path)
    other = _bound_test_build(repository, repository=transaction.repository,
        release_bundle="other-unit", version="1.0.0", required_targets=["any"],
        pre_test_commit=checkpoint, attempt_id="other-unit-attempt")
    completion.complete_versioned_artifacts(transaction, prepared)
    assert other.target_output("any").is_dir()
    assert not (transaction.store.parent / "operations/artifact-versions").exists()


def test_versioned_cleanup_failure_retries_without_repeating_completed_effects(tmp_path, monkeypatch) -> None:
    repository, checkpoint, transaction, prepared, _receipts = _prepared_versioned_completion(tmp_path)
    with monkeypatch.context() as patch:
        def failed_cleanup(*args):
            raise storage.OperationError("cleanup interrupted")
        patch.setattr(completion, "_remove_completed_build_temp", failed_cleanup)
        with pytest.raises(storage.OperationError, match="cleanup interrupted"):
            completion.complete_versioned_artifacts(transaction, prepared)
    final = run_git(repository, "rev-parse", "HEAD").stdout.strip()
    assert transaction.version_root.is_dir()
    retained_root = storage._artifact_store_path(repository, worktree=True) / transaction.release_bundle / transaction.version
    mtimes = {path: path.stat().st_mtime_ns for path in retained_root.rglob("*") if path.is_file()}
    # Completed results are Git data; a cleanup retry must not need the mutable
    # worktree receipt, let alone rewrite it or repeat a build/test/finalization.
    prepared[0].worktree_path.write_bytes(b"unrelated subsequent work")
    fresh = _checkpoint_child(repository,
        "def forbid(*args,**kwargs): raise AssertionError('completed effect repeated')\n"
        "for name in ('_prepared_receipt_set','_resolve_result_commit','_write_version_artifact_receipts','_create_artifact_tag'):\n"
        " setattr(complete_artifact_builds,name,forbid)\n"
        "transaction=complete_artifact_builds.read_artifact_build(repo,repository='example/project',release_bundle='claims',"
        "version='1.2.5b1',required_targets=['python-3.14-linux','python-3.14-windows'])\n"
        "result=complete_artifact_builds.complete_versioned_artifacts(transaction)\n"
        "print(result.final_commit)\n", checkpoint)
    assert fresh.returncode == 0, fresh.stderr
    assert fresh.stdout.strip() == final
    assert run_git(repository, "rev-parse", "HEAD").stdout.strip() == final
    assert prepared[0].worktree_path.read_bytes() == b"unrelated subsequent work"
    assert all(path.stat().st_mtime_ns == mtime for path, mtime in mtimes.items())
    assert not transaction.version_root.exists()
    assert not (transaction.store.parent / "operations/artifact-versions").exists()


@pytest.mark.parametrize("interruption", ["after-commit", "after-receipts", "after-tag"])
def test_versioned_completion_resumes_effects_without_duplicate_commit(
    tmp_path, monkeypatch, interruption
) -> None:
    repository, checkpoint, transaction, prepared, _receipts = (
        _prepared_versioned_completion(
            tmp_path,
            version="1.2.6b1",
            attempt_id=f"attempt-{interruption}",
        )
    )
    tested_bytes = {
        (target, path.relative_to(transaction.target_output(target))): path.read_bytes()
        for target in transaction.required_targets
        for path in transaction.target_output(target).rglob("*")
        if path.is_file()
    }
    if interruption == "after-commit":
        name = "_write_version_artifact_receipts"
    elif interruption == "after-receipts":
        name = "_create_artifact_tag"
    else:
        name = "_remove_completed_build_temp"
    original = getattr(completion, name)

    def interrupted(*args, **kwargs):
        raise RuntimeError(interruption)

    monkeypatch.setattr(completion, name, interrupted)
    with pytest.raises(RuntimeError, match=interruption):
        completion.complete_versioned_artifacts(transaction, prepared)
    created = run_git(repository, "rev-parse", "HEAD").stdout.strip()
    assert created != checkpoint
    if interruption == "after-commit":
        interrupted_receipt = transaction.artifact_receipt(transaction.required_targets[0])
        interrupted_receipt.parent.mkdir(parents=True, exist_ok=True)
        interrupted_receipt.write_bytes(b"{")
        assert not storage._artifact_tag_exists(
            repository, transaction.release_bundle, transaction.version
        )
    elif interruption == "after-receipts":
        assert all(
            transaction.artifact_receipt(target).is_file()
            for target in transaction.required_targets
        )
        with pytest.raises(results.StepResultError, match="tag"):
            results.read_artifact_receipt_chain(
                repository,
                artifact_receipt_path=transaction.artifact_receipt(
                    transaction.required_targets[0]
                ),
            )
    else:
        assert storage._artifact_tag_exists(
            repository, transaction.release_bundle, transaction.version
        )
        assert transaction.version_root.is_dir()
    monkeypatch.setattr(completion, name, original)

    completed = completion.complete_versioned_artifacts(transaction)

    assert completed.final_commit == created
    assert run_git(
        repository, "rev-list", "--count", f"{checkpoint}..{transaction.branch}"
    ).stdout.strip() == "1"
    assert not transaction.version_root.exists()
    assert run_git(
        repository, "rev-parse", f"refs/tags/{completed.tag}^{{commit}}"
    ).stdout.strip() == created
    assert not transaction.version_root.exists()
    assert all((transaction.artifact_receipt(target).parent / relative).read_bytes() == raw
               for (target, relative), raw in tested_bytes.items())


@pytest.mark.parametrize("change", ["unstaged", "staged-only", "new-file", "advance-before-commit", "advance-after-commit"])
def test_versioned_completion_rejects_changed_declared_inputs(tmp_path, monkeypatch, change) -> None:
    declared = ["generated/new-input.json"] if change == "new-file" else []
    repository, checkpoint, transaction, prepared, _receipts = (
        _prepared_versioned_completion(
            tmp_path,
            version="1.2.7b1",
            attempt_id=f"attempt-input-{change}",
            declared_input_paths=declared,
        )
    )
    if change.startswith("advance-"):
        if change == "advance-after-commit":
            with monkeypatch.context() as interrupted:
                interrupted.setattr(completion, "_write_version_artifact_receipts", Mock(side_effect=KeyboardInterrupt))
                with pytest.raises(KeyboardInterrupt):
                    completion.complete_versioned_artifacts(transaction, prepared)
        assert run_git(repository, "commit", "--allow-empty", "-m", "another task advanced").returncode == 0
        advanced = run_git(repository, "rev-parse", "HEAD").stdout.strip()
        with pytest.raises(storage.RecoveryRequired, match="moved beyond|advanced past"):
            completion.complete_versioned_artifacts(transaction, prepared)
        assert run_git(repository, "rev-parse", "HEAD").stdout.strip() == advanced
        assert not storage._artifact_tag_exists(repository, transaction.release_bundle, transaction.version)
        return
    source = repository / "src" / "claims.py"
    if change == "unstaged":
        source.write_bytes(b"print('changed')\n")
    elif change == "staged-only":
        source.write_bytes(b"print('changed')\n")
        assert run_git(repository, "add", "src/claims.py").returncode == 0
        source.write_bytes(b"print('claims')\n")
    else:
        _write_fixture_bytes(repository, declared[0], b"new declared input\n")

    with pytest.raises(storage.RecoveryRequired, match="inputs changed"):
        completion.complete_versioned_artifacts(transaction, prepared)

    assert run_git(repository, "rev-parse", "HEAD").stdout.strip() == checkpoint
    assert not storage._artifact_tag_exists(
        repository, transaction.release_bundle, transaction.version
    )
    assert transaction.version_root.is_dir()


def test_versioned_completion_rejects_changed_prepared_result(tmp_path) -> None:
    repository, checkpoint, transaction, prepared, receipts = (
        _prepared_versioned_completion(
            tmp_path,
            version="1.2.8b1",
            attempt_id="attempt-result-change",
        )
    )
    summary = prepared[0].git_files[0]
    _write_fixture_bytes(repository, summary["path"], b'{"status":"changed"}\n')

    with pytest.raises(storage.RecoveryRequired, match="result bytes changed"):
        completion.complete_versioned_artifacts(transaction, prepared)

    assert run_git(repository, "rev-parse", "HEAD").stdout.strip() == checkpoint
    assert not storage._artifact_tag_exists(
        repository, transaction.release_bundle, transaction.version
    )


@pytest.mark.parametrize("receipt_kind", ["committed-build", "artifact"])
@pytest.mark.parametrize("keep_current_field", [False, True])
def test_receipt_identities_require_release_bundle_without_an_old_name_alias(
    tmp_path, receipt_kind, keep_current_field,
):
    _, build, _, _, artifact, _ = _new_receipt_fixtures(tmp_path)
    receipt = build if receipt_kind == "committed-build" else artifact
    read = results.encode_new_receipt

    assert receipt["identity"]["releaseBundle"] == "claims"
    assert "releaseUnit" not in receipt["identity"]
    for _ in range(2):
        assert read(receipt)
    wrong = json.loads(json.dumps(receipt))
    wrong["identity"]["releaseUnit"] = wrong["identity"]["releaseBundle"]
    if not keep_current_field:
        del wrong["identity"]["releaseBundle"]
    with pytest.raises(results.StepResultError):
        read(wrong)


@pytest.mark.parametrize("target,implicit_engine,second_target", [
    ("native", False, None), ("android-arm64", True, None), ("linux", True, "windows"),
])
def test_build_recipe_and_independent_member_versions(tmp_path, capsys, monkeypatch, target, implicit_engine, second_target):
    repository, _ = _worktree_build_case(tmp_path, linked=target == 'native')
    path = repository / runner.DEFAULT_CONTRACT
    contract = json.loads(path.read_text())
    tool = contract["deliverables"]["packages"]["claims"]
    contract["repository"]["tools"] = {
        "python": {"executable": sys.executable}, "git": {"executable": "git"},
    }
    tool["actions"]["build"]["requires"]["tools"] = ["python", "git"]
    engine = json.loads(json.dumps(tool))
    engine.update({"root-dir": "engine", "project": "engine/pyproject.toml",
                   "additional-source-files": ["scripts/engine.py"]})
    engine["version"] = {"file": "engine/pyproject.toml", "field": "project.version"}
    engine["actions"]["build"]["steps"][0]["run"][1] = "scripts/engine.py"
    contract["deliverables"]["packages"]["engine"] = engine
    contract["repository"]["release-bundles"] = {"suite": {"version": {"file": "suite.json", "field": "version"}, "members": [
        "deliverables.packages.claims", "deliverables.packages.engine"]}}
    _write_fixture_bytes(repository, "suite.json", b'{"version":"2.0.0","kept":true}\n')
    _write_fixture_bytes(repository, "engine/pyproject.toml", b'[project]\nname="engine"\nversion="3.2.0"\n')
    engine_code = (repository / "scripts/build.py").read_text().replace(
        "pyproject.toml", "engine/pyproject.toml").replace(".build-count", ".engine-count")
    _write_fixture_bytes(repository, "scripts/engine.py", engine_code.encode())
    if target == 'native':
        _write_fixture_bytes(repository, 'engine/pyproject.toml',
            b'[project]\nname="engine"\nversion="3.1.0"\nrequires-python=">=3.11"\n'
            b'dependencies=["claims>=1.2,<2"]\n[tool.uv.sources]\nclaims={workspace=true}\n')
        manifest = (repository / 'pyproject.toml').read_text().replace(
            'version="1.2.19"', 'version="1.2.19"\ndependencies=["engine==3.1.0"]')
        manifest = manifest.replace('members=["runtime", "mcp"]',
                                    'members=["runtime", "mcp", "engine"]\n[tool.uv.sources]\nengine={workspace=true}')
        (repository / 'pyproject.toml').write_text(manifest)
        _write_fixture_bytes(repository, 'older/pyproject.toml',
            b'[project]\nname="older"\nversion="1.0.0"\nrequires-python=">=3.11"\ndependencies=["claims==1.0.0"]\n')
        contract['repository']['tools']['older-python'] = {'executable': sys.executable,
            'version-from': {'file': 'older/pyproject.toml', 'key': 'project.requires-python'}}
        locked = subprocess.run(['uv', 'lock', '--offline', '--project', str(repository)],
                                capture_output=True, text=True, check=False)
        assert locked.returncode == 0, locked.stderr
    with (repository / ".gitignore").open("a") as output:
        output.write(".engine-count\n")
    path.write_text(json.dumps(contract))
    assert run_git(repository, "add", ".").returncode == 0
    assert run_git(repository, "commit", "-m", "two independently versioned packages").returncode == 0
    requests = [
        runner.OperationRequest("deliverables.packages.claims.actions.build", {"version": "1.4.0", "target": target}),
    ]
    if not implicit_engine:
        requests.append(runner.OperationRequest("deliverables.packages.engine.actions.build", {"version": "3.2.0", "target": target}))
    if second_target:
        requests.append(runner.OperationRequest(requests[0].operation, {"version": "1.4.0", "target": second_target}))
    review = runner.execute_build(repository, requests, qualification_level="final", bundles=["suite"])
    assert review["status"] == "version_decision_required", review
    assert [item["reference"] for item in review["version_decisions"]] == [
        *(["deliverables.packages.engine"] if implicit_engine else []), "repository.release-bundles.suite"]
    assert not (repository / ".build-count").exists()
    choices = {"repository.release-bundles.suite": {"version": "2.0.0"}}
    if implicit_engine:
        choices["deliverables.packages.engine"] = {"version": "3.2.0"}
    first = runner.execute_build(repository, requests, qualification_level="final", bundles=["suite"], version_choices=choices)
    assert first["status"] == "completed", first
    if target == 'native':
        assert 'engine==3.2.0' in (repository / 'pyproject.toml').read_text()
        assert 'claims==1.4.0' in (repository / 'runtime/pyproject.toml').read_text()
        assert 'claims==1.0.0' in (repository / 'older/pyproject.toml').read_text()
        source_commit = json.loads(pathlib.Path(first['build_receipts'][0]).read_text())['preTestCommit']
        for name in ('pyproject.toml', 'engine/pyproject.toml', 'runtime/pyproject.toml', 'mcp/pyproject.toml', 'uv.lock'):
            assert run_git(repository, 'show', source_commit + ':' + name).returncode == 0
    bundle = results.read_artifact_receipt_chain(repository, tag="bundles/suite/2.0.0",
        expected=results.artifact_identity(repository.name, "bundles/suite", "2.0.0", target))
    assert [member.identity["version"] for member in bundle.members] == ["1.4.0", "3.2.0"]
    original_engine = bundle.members[1].build_receipt.raw
    assert len({value.final_commit for value in bundle.members} | {bundle.final_commit}) == 1
    recipe = bundle.members[0].build_receipt.value
    assert recipe["commandsAndSettings"]["operation"] == requests[0].operation
    assert recipe["platformAndTools"]["runtimes"][0]["version"]
    assert recipe["platformAndTools"]["tools"] == [
        {"id": "step-1-tool-python", "version": recipe["platformAndTools"]["runtimes"][0]["version"]},
    ]
    assert recipe["installationArtifactPath"] == recipe["artifacts"][0]["path"]
    if second_target:
        other = results.read_artifact_receipt_chain(repository, tag="bundles/suite/2.0.0",
            expected=results.artifact_identity(repository.name, "bundles/suite", "2.0.0", second_target))
        assert [member.identity["version"] for member in other.members] == ["1.4.0", "3.2.0"]
        assert {member.identity["target"] for member in other.members} == {second_target}
        repeated = runner.execute_build(repository, requests, qualification_level="final", bundles=["suite"])
        assert repeated["status"] == "completed", repeated
        assert (repository / ".engine-count").read_text() == "xx"
        assert (repository / ".build-count").read_text() == "xx"
        return

    (repository / "src/claims.py").write_text("VALUE = 'changed package'\n")
    requests[0] = runner.OperationRequest(requests[0].operation, {"version": "1.4.1", "target": target})
    second = runner.execute_build(repository, requests, qualification_level="final", bundles=["suite"], version_choices={"repository.release-bundles.suite": {"version": "2.0.1"}})
    assert second["status"] == "completed", second
    newer = results.read_artifact_receipt_chain(repository, tag="bundles/suite/2.0.1",
        expected=results.artifact_identity(repository.name, "bundles/suite", "2.0.1", target))
    assert [member.identity["version"] for member in newer.members] == ["1.4.1", "3.2.0"]
    assert newer.members[1].build_receipt.raw == original_engine
    assert (repository / ".engine-count").read_text() == "x"
    assert (repository / ".build-count").read_text() == "xx"
    assert json.loads((repository / "suite.json").read_text()) == {"version": "2.0.1", "kept": True}
    bumped = runner.execute_build(repository, requests, qualification_level="final", bundles=["suite"],
                                 version_choices={"repository.release-bundles.suite": {"bump": "minor"}})
    assert bumped["status"] == "completed", bumped
    assert bumped["bundles"][0]["version"] == "2.1.0"
    assert (repository / ".engine-count").read_text() == "x"
    assert (repository / ".build-count").read_text() == "xx"
    repeated = runner.execute_build(repository, requests, qualification_level="final", bundles=["suite"])
    assert repeated["status"] == "completed", repeated
    assert repeated["bundles"][0]["decision"] == "reused"
    assert (repository / ".engine-count").read_text() == "x"
    assert (repository / ".build-count").read_text() == "xx"

    # Supplying an accepted dependency omits its build operation, while its
    # original identity and acceptance still belong in the consumer's receipt.
    reference = "deliverables.packages.engine"
    tool["actions"]["build"]["uses-artifacts"] = [reference]
    tool["actions"]["post-build-checks"]["check-groups"]["packages"] = {
        "requires": {"tools": []}, "uses-artifacts": [reference],
        "result-reusal": {"tracked-files": ["src/claims.py"], "tracked-setup-files": ["unrelated.txt"]},
        "steps": [{"run": [sys.executable, "-c", "import json,pathlib,sys; packages=json.loads(sys.argv[1]); "
                            "assert len(packages)==2 and all(pathlib.Path(p).read_bytes() for paths in packages.values() for p in paths)",
                            "{artifacts}"]}],
    }
    path.write_text(json.dumps(contract))
    assert run_git(repository, "add", ".ceratops/sdlc/sdlc.yml").returncode == 0
    assert run_git(repository, "commit", "--only", "-m", "consume engine", "--", ".ceratops/sdlc/sdlc.yml").returncode == 0
    files = {reference: first["artifacts"][reference]}
    request = runner.OperationRequest(requests[0].operation, {"version": "1.4.2", "target": target})
    with monkeypatch.context() as interrupted:
        interrupted.setattr(completion, "prepare_versioned_build_receipt", Mock(side_effect=KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            runner.execute_build(repository, [request], artifacts=files, qualification_level="final")
    current = runner.reuse_operation_checks.CheckResultStore(repository).current
    waiting, = [record for record in current.records("pending-build") if record["operation"] == request.operation]
    assert waiting["result"]["supplier_identities"] == {reference: json.loads(original_engine)["identity"]}
    # A pending result written before supplier IDs were logged still contains exact
    # paths and bytes. The engine's tagged receipt was already in this build's history.
    del waiting["result"]["supplier_identities"]
    current.put("pending-build", request.operation, {"target": target}, waiting)
    (repository / "unrelated.txt").write_text("updated package check")
    assert run_git(repository, "commit", "--only", "-m", "adjust package check", "--", "unrelated.txt").returncode == 0
    tested = run_git(repository, "rev-parse", "HEAD").stdout.strip()
    supplied = runner.execute_build(repository, [request], artifacts=files, qualification_level="final")
    assert supplied["status"] == "completed", supplied.get("message", supplied)
    assert reference + ".actions.build" not in supplied["completed_operations"]
    receipt = json.loads(pathlib.Path(supplied["build_receipts"][0]).read_text())
    assert receipt["preTestCommit"] == waiting["source_commit"] and receipt["testedCommit"] == tested
    dependency = receipt["dependencies"][0]
    original = json.loads(original_engine)
    assert dependency["version"] == "3.2.0"
    assert dependency["acceptanceId"] == original["acceptance"]["id"]
    assert [record["sha256"] for record in dependency["artifacts"]] == [record["sha256"] for record in original["artifacts"]]
    assert (repository / ".engine-count").read_text() == "x"
    assert (repository / ".build-count").read_text() == "xxx"

    # The public parser follows the same route, and repeating it reuses both
    # the consumer and its explicitly supplied dependency.
    argv = ["--repo-root", str(repository), "--operation", request.operation,
            "--artifacts", json.dumps(files), "--parameter", "version=1.4.2",
            "--parameter", "target=" + target, "--qualification-level", "final"]
    capsys.readouterr()
    for _ in range(2):
        assert runner.main(argv) == 0
        returned = json.loads(capsys.readouterr().out)
        assert returned["status"] == "completed"
        assert (repository / ".engine-count").read_text() == "x"
        assert (repository / ".build-count").read_text() == "xxx"
    raw = repository / ".git/unaccepted-engine.whl"
    raw.write_bytes(b"no receipt")
    refused = runner.execute_build(repository, [request], artifacts={reference: [str(raw)]}, qualification_level="final")
    assert refused["status"] in runner.FAILED_STATUSES and "completed artifact receipt" in refused["message"]
    assert (repository / ".build-count").read_text() == "xxx"


@pytest.mark.parametrize("effect", ["result-commit", "artifact-receipt", "first-tag", "second-tag", "cleanup",
                                    "downstream-check", "promote-decision", "zero-post-checks"])
def test_grouped_completion_interruption(tmp_path, monkeypatch, effect):
    repository, options = _worktree_build_case(tmp_path)
    path = repository / runner.DEFAULT_CONTRACT
    contract = json.loads(path.read_text())
    contract["repository"]["release-bundles"] = {
        "suite": {"version": {"mode": "receipt-only"}, "members": ["deliverables.packages.claims"]}}
    producer = "deliverables.packages.claims"
    content_check = contract["deliverables"]["packages"]["claims"]["actions"]["post-build-checks"]["check-groups"]["contents"]
    content_check["result-reusal"] = {"tracked-files": ["src/claims.py"],
                                      "tracked-setup-files": ["scripts/build.py"]}
    choices = {"repository.release-bundles.suite": {"version": "2.0.0b1"}}
    consumer = effect in {"downstream-check", "promote-decision", "zero-post-checks"}
    reject_check = tmp_path / "reject-desktop-check"
    review_count = tmp_path / "review-count"
    claims_checks = tmp_path / "claims-check-count"
    if consumer:
        desktop = json.loads(json.dumps(contract["deliverables"]["packages"]["claims"]))
        desktop.update({"root-dir": "desktop", "project": "desktop/pyproject.toml",
                        "additional-source-files": [], "version": {"mode": "receipt-only"}})
        _write_fixture_bytes(repository, "desktop/pyproject.toml", b'[project]\nname="desktop"\nversion="1.0.0"\n')
        desktop["artifact"]["distribution"] = "desktop"
        build = desktop["actions"]["build"]
        build["uses-artifacts"] = [producer]
        build["steps"] = [{"run": [sys.executable, "-c",
            "import json,pathlib,sys; source=pathlib.Path(json.loads(sys.argv[3])['deliverables.packages.claims'][0]); "
            "assert source.read_bytes()==b'package bytes'; name='desktop-'+sys.argv[2]+'-py3-none-any.whl'; "
            "(pathlib.Path(sys.argv[1])/name).write_bytes(source.read_bytes()); "
            "print(json.dumps({'schema':'ceratops-builder-output','status':'passed','artifacts':[{'type':'python-wheel',"
            "'path':name}],'installationArtifactPath':name}))", "{artifact_directory}", "{version}", "{artifacts}"]}]
        desktop_check = desktop["actions"]["post-build-checks"]["check-groups"]["contents"]
        if effect == "promote-decision":
            # Keep observations outside the linked checkout, where .git is a file.
            _write_fixture_bytes(repository, "scripts/review.py", PACKAGE_REVIEW.encode())
            desktop_check["steps"] = [{"run": [sys.executable, "scripts/review.py", str(review_count)]}]
            desktop_check["result-reusal"] = {"tracked-files": ["desktop/pyproject.toml"],
                                              "tracked-setup-files": ["scripts/review.py"]}
            content_check["steps"] = [{"run": [sys.executable, "-c",
                "import sys\nwith open(sys.argv[1], 'a') as count: count.write('x')", str(claims_checks)]}]
        elif effect == "downstream-check":
            desktop_check["steps"] = [{"run": [
                sys.executable, "-c", "import pathlib,sys; sys.exit(7 if pathlib.Path(sys.argv[1]).exists() else 0)",
                str(reject_check)]}]
            reject_check.touch()
        else:
            del desktop["actions"]["post-build-checks"]
            actions = contract["deliverables"]["packages"]["claims"]["actions"]
            actions["pre-build-checks"] = actions.pop("post-build-checks")
            actions["deploy"] = {
                "requires": {"tools": []}, "parameters": ["artifact_path", "destination"],
                "steps": [{"run": [sys.executable, "-c",
                    "import shutil,sys; shutil.copyfile(sys.argv[1],sys.argv[2])",
                    "{{parameters.artifact_path}}", "{{parameters.destination}}"]}],
            }
        contract["deliverables"]["packages"]["desktop"] = desktop
        contract["repository"]["release-bundles"]["suite"]["members"].append("deliverables.packages.desktop")
        choices["deliverables.packages.desktop"] = {"version": "1.0.0b1"}
    path.write_text(json.dumps(contract))
    assert run_git(repository, "add", ".").returncode == 0
    assert run_git(repository, "commit", "-m", "bundle").returncode == 0
    if consumer:
        task = repository
        if effect == "promote-decision":
            from tests.repository_lifecycle.support import PROMOTE_REPOSITORY

            assert run_git(repository, "branch", "integ").returncode == 0
            before = run_git(repository, "rev-parse", "integ").stdout.strip()
            task = tmp_path / "task"
            assert run_git(repository, "worktree", "add", "-b", "feature", str(task)).returncode == 0
            (task / "src/claims.py").write_text("print('updated claims')\n")
            assert run_git(task, "commit", "-am", "Update claims").returncode == 0
            parameters = options["requests"][0].parameters
            choices[producer] = {"version": parameters["version"]}
            command = [sys.executable, str(PROMOTE_REPOSITORY), "--repo-root", str(task), "--source-branch", "feature",
                       "--bundle", "suite", "--no-run-operation", "--parameter", "target=" + parameters["target"],
                       "--version-choices", json.dumps(choices)]
            paused = subprocess.run(command, cwd=task, capture_output=True, text=True)
            assert paused.returncode == 2, (paused.stdout, paused.stderr)
            question = json.loads(paused.stdout)
            assert question["status"] == "decision_required", question
            assert question["operation"] == "deliverables.packages.desktop.actions.post-build-checks.check-groups.contents"
            assert question["decision_id"] and question["answer_schema"]["required"] == ["approve"]
            assert question["answer_schema"]["properties"]["approve"]["type"] == "boolean"
            assert run_git(repository, "rev-parse", "integ").stdout.strip() == before
            assert review_count.read_text() == claims_checks.read_text() == "x"
        elif effect == "downstream-check":
            failed = runner.execute_build(repository, **options, bundles=["suite"], version_choices=choices)
            assert failed["status"] in runner.FAILED_STATUSES, failed
            assert failed["results"][-1]["operation"].startswith("deliverables.packages.desktop.actions.post-build-checks")
            reject_check.unlink()
        elif effect == "zero-post-checks":
            with monkeypatch.context() as interrupted:
                interrupted.setattr(completion, "prepare_versioned_build_receipt", Mock(side_effect=KeyboardInterrupt))
                with pytest.raises(KeyboardInterrupt):
                    runner.execute_build(repository, **options, bundles=["suite"], version_choices=choices)
            (task / "unrelated.txt").write_text("unrelated edit")
            assert run_git(task, "commit", "-am", "advance without changing either package").returncode == 0
        assert run_git(task, "status", "--porcelain", "--untracked-files=all").stdout == ""
        assert not list((task / ".ceratops/build").rglob("*.json"))
        assert run_git(task, "tag", "--list").stdout == ""
        current = runner.reuse_operation_checks.CheckResultStore(task).current
        waiting = {item["operation"]: item for item in current.records("pending-build")}
        original = waiting[producer + ".actions.build"]
        package = pathlib.Path(original["result"]["artifacts"][producer][0])
        original_bytes = package.read_bytes()
        original_id = original["result"]["artifact_identity"]
        check_id = next(row["check_result"]["result_id"] for row in original["completed_checks"]
                        if row["operation"].endswith(".contents"))
        assert original["completed_checks"] and original_bytes == b"package bytes"
        if effect == "promote-decision":
            resume = question["next_command"]
            assert resume[:2] == command[:2]
            answer_index = resume.index("--check-answers") + 1
            assert list(json.loads(resume[answer_index])) == [question["decision_id"]]
            resume[answer_index] = json.dumps({question["decision_id"]: {"approve": True}})
            resumed = subprocess.run(resume, cwd=task, capture_output=True, text=True)
            assert resumed.returncode == 0, (resumed.stdout, resumed.stderr)
            promoted = json.loads(resumed.stdout)
            assert promoted["status"] == "ready"
            assert promoted["accepted_commit"] != before
            assert run_git(repository, "rev-parse", "integ").stdout.strip() == promoted["accepted_commit"]
            assert review_count.read_text() == "xx" and claims_checks.read_text() == "x"
        else:
            finished = runner.execute_build(repository, **options, bundles=["suite"], version_choices=choices)
            assert finished["status"] == "completed", finished
        selected = results.read_artifact_receipt_chain(repository, tag="bundles/suite/2.0.0b1",
            expected=results.artifact_identity(repository.name, "bundles/suite", "2.0.0b1", "python-3.14-windows"))
        assert len(selected.members) == 2
        assert {member.build_receipt.value["tag"] for member in selected.members} == {
            "members/packages/claims/1.2.20b1", "members/packages/desktop/1.0.0b1"}
        assert all(member.final_commit == selected.final_commit for member in selected.members)
        assert (task / ".build-count").read_text() == "x"
        assert run_git(task, "status", "--porcelain", "--untracked-files=all").stdout == ""
        accepted = next(member for member in selected.members if member.identity == original_id)
        assert accepted.artifacts[0].read_bytes() == original_bytes
        receipt = accepted.build_receipt.value
        summary = results.read_build_check_summary(repository, receipt["tag"], receipt["receiptPath"])["summary"]
        assert check_id in {row.get("result_id") for row in summary["checks"]}
        assert all(not row["id"].startswith("deliverables.packages.desktop.") for row in summary["checks"])
        assert all(not row["operation"].startswith("deliverables.packages.desktop.")
                   for row in original["completed_checks"])
        assert not package.exists()
        if effect == "zero-post-checks":
            assert receipt["preTestCommit"] == original["source_commit"] != receipt["testedCommit"]
            assert receipt["sourceChecks"] and not receipt["artifactTests"]
            destination = tmp_path / "installed package.whl"
            deployment = runner.OperationRequest(producer + ".actions.deploy", {
                "version": original_id["version"], "target": original_id["target"], "destination": str(destination)})
            deployed = runner.execute_build(repository, [deployment], qualification_level="beta")
            assert deployed["status"] == "completed", deployed
            assert destination.read_bytes() == original_bytes
            assert (repository / ".build-count").read_text() == "x"
        return
    name = {"result-commit": "_create_result_commit", "artifact-receipt": "_write_version_artifact_receipts",
            "first-tag": "_create_artifact_tag", "second-tag": "_create_artifact_tag",
            "cleanup": "_remove_completed_build_temp"}[effect]
    sequence = [DEFAULT, KeyboardInterrupt("group interrupted")] if effect == "second-tag" else [
        KeyboardInterrupt("group interrupted")]
    with monkeypatch.context() as patch:
        patch.setattr(completion, name, Mock(wraps=getattr(completion, name), side_effect=sequence))
        with pytest.raises(KeyboardInterrupt, match="group interrupted"):
            unexpected = runner.execute_build(repository, **options, bundles=["suite"], version_choices={"repository.release-bundles.suite": {"version": "2.0.0b1"}})
            assert unexpected["status"] == "completed", json.dumps(unexpected, indent=2)
    original_records = {path: (path.read_bytes(), path.stat().st_mtime_ns)
                        for path in (repository / ".ceratops/build").rglob("*.json")}
    assert run_git(repository, "status", "--porcelain", "--untracked-files=all").stdout == ""
    runner.require_clean_commit(repository, run_git(repository, "rev-parse", "HEAD").stdout.strip())
    current = completion.CurrentCheckResults(repository)
    waiting = next(item for item in current.records("pending-build") if item["operation"] == producer + ".actions.build")
    original_result_id = next(row["check_result"]["result_id"] for row in waiting["completed_checks"]
                              if row["operation"].endswith(".contents"))
    finished = runner.execute_build(repository, **options, bundles=["suite"], version_choices={"repository.release-bundles.suite": {"version": "2.0.0b1"}})
    assert finished["status"] == "completed", finished
    repeated = runner.execute_build(repository, **options, bundles=["suite"], version_choices={"repository.release-bundles.suite": {"version": "2.0.0b1"}})
    assert repeated["status"] == "completed", repeated
    selected = results.read_artifact_receipt_chain(repository, tag="bundles/suite/2.0.0b1",
        expected=results.artifact_identity(repository.name, "bundles/suite", "2.0.0b1", "python-3.14-windows"))
    assert len(selected.members) == 1
    assert selected.members[0].final_commit == selected.final_commit
    receipt = selected.members[0].build_receipt.value
    summary = results.read_build_check_summary(repository, receipt["tag"], receipt["receiptPath"])["summary"]
    assert original_result_id in {row.get("result_id") for row in summary["checks"]}
    assert (repository / ".build-count").read_text() == "x"
    assert all((path.read_bytes(), path.stat().st_mtime_ns) == original
               for path, original in original_records.items())
    assert len(run_git(repository, "tag", "--list").stdout.splitlines()) == 2
    assert not list((repository / ".git/ceratops/artifacts").rglob("build_request.json"))
