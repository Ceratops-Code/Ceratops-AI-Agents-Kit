"""Exercise real declared producers across separate promotion/build invocations."""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import pathlib
import runpy
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from typing import Any
from unittest.mock import Mock

import pytest

from tests.repository_lifecycle.support import (
    ROOT,
    run_git,
    write_sdlc_contract,
)

runner = importlib.import_module("repository_operation")
reuse = importlib.import_module("reuse_operation_checks")


def _release_build_graph(root, monkeypatch, *, pinned_chain=False):
    """Five declared producers, a joint test and an installer use returned bytes."""
    _fixture(root)
    skill = root / ".git/codex/skills/ceratops-skill-lifecycle"
    (skill / "references").mkdir(parents=True)
    binding = {"run": [sys.executable, "-c", "pass", "{skill}"]}
    (skill / "references/action-executors.json").write_text(json.dumps({
        "version": 1, "actions": {"source-validate": {**binding, "selected-skill": binding}}}))
    monkeypatch.setenv("CODEX_HOME", str(root / ".git/codex"))
    references = {name: f"deliverables.{kind}.{name}" for name, kind in (
        ("engine", "packages"), ("core", "packages"), ("bridge", "mcp-servers"),
        ("widget", "skills"), ("desktop", "apps"))}
    dependencies = {"engine": [], "core": ["engine"], "bridge": ["core"],
                    "widget": ["core"], "desktop": ["bridge"]}
    if pinned_chain:
        # Core embeds the engine version. Widget receives core both directly
        # and through bridge, without a Python manifest of its own.
        dependencies["core"] = []
        dependencies["widget"].append("bridge")
    source = '''import argparse, hashlib, json, os, pathlib, sys
p = argparse.ArgumentParser()
p.add_argument('action'); p.add_argument('name'); p.add_argument('target')
p.add_argument('--check-group'); p.add_argument('--artifacts')
p.add_argument('--output'); p.add_argument('--version')
a = p.parse_args()
files = json.loads(os.environ.get('CERATOPS_TEST_ARTIFACTS', '{}'))
refs = REFERENCES
deps = DEPENDENCIES
if a.action == 'check': needed = ['desktop', 'widget']
elif a.action == 'install': needed = ['desktop', 'bridge']
else: needed = [] if a.name == 'desktop' else deps[a.name]
for name in needed:
    assert pathlib.Path(files[refs[name]][0]).read_text() == name + ':' + a.target
if a.action == 'build':
    assert set(files) == {refs[name] for name in needed}
    checks = json.loads(os.environ['CERATOPS_BUILD_CHECK_ARTIFACTS'])
    group = refs[a.name] + '.actions.build.checks.compiler'
    assert set(checks[group]) == ({refs['bridge']} if a.name == 'desktop' else set())
    if a.name == 'desktop':
        assert pathlib.Path(checks[group][refs['bridge']][0]).read_text() == 'bridge:' + a.target
with pathlib.Path('.order').open('a') as log: log.write(a.action + ':' + a.name + ':' + a.target + '\\n')
if a.action != 'build': sys.exit(0)
destination = pathlib.Path(a.output) / (a.name + '-' + a.version + '.bin')
destination.parent.mkdir(parents=True, exist_ok=True)
fault = pathlib.Path('.fault').read_text() if pathlib.Path('.fault').exists() else ''
if fault == a.name + ':before': print('producer failed before output', file=sys.stderr); sys.exit(7)
destination.write_text(a.name + ':' + a.target)
if fault == a.name + ':after': print('producer failed after output', file=sys.stderr); sys.exit(8)
summary = {'schema':'ceratops-check-summary.v1','inputGroups':{},'checkGroups':{},'checks':[
    {'id':'compiler','status':'passed','result_id':a.name+'-result','check_version':'compiler-v1'}]}
print(json.dumps({'schema':'ceratops-builder-output','status':'passed',
    'artifacts':[{'type':'archive','path':destination.name}],
    'installationArtifactPath':destination.name, 'check_summary':summary}))
'''.replace('REFERENCES', repr(references)).replace('DEPENDENCIES', repr(dependencies))
    (root / "scripts/product.py").write_text(source)
    (root / "pyproject.toml").write_text('[project]\nname="fixture"\nversion="1.0.0b1"\n'.replace("\n", chr(10)))
    (root / ".gitignore").write_text(".order\n.outputs/\n.fault\n")

    def action(verb, name):
        return {"requires": {"tools": []}, "parameters": ["target"],
                "steps": [{"run": [sys.executable, "scripts/product.py", verb, name, "{{parameters.target}}" if verb == "install" else "{target}"]}]}

    test = action("check", "bundle")
    test["uses-artifacts"] = [references["desktop"], references["widget"]]
    data: dict[str, Any] = {"version": 6, "kind": "ceratops-sdlc", "repository": {"tools": {},
            "actions": {"pre-build-checks": {"check-groups": {"source": _no_op()}},
                        "post-build-checks": {"check-groups": {"joint": test}}}}, "deliverables": {}}
    for name, reference in references.items():
        kind = reference.split('.')[1]
        build = action("build", name)
        build["parameters"] += ["version", "artifact_directory"]
        build["steps"][0]["run"] += ["--output", "{artifact_directory}", "--version", "{version}"]
        build.update({"result-schema": "ceratops-builder-output", "checks": {
            "compiler": {"uses-artifacts": (
                [references["bridge"]] if name == "desktop" else [])}}})
        build["uses-artifacts"] = [references[dependency] for dependency in dependencies[name] if name != "desktop"]
        record: dict[str, Any] = {"root-dir": name, "additional-source-files": ["scripts/product.py"], "build-after": [references["bridge"]] if name == "desktop" else [],
                  "artifact": {"type": "archive", "output-directory": ".outputs", "filename-pattern": "*.bin"},
                  "actions": {"pre-build-checks": {"check-groups": {'source': _no_op(), 'tests': _no_op()}}, "build": build}}
        record["version"] = {"file": f"{name}/pyproject.toml", "field": "project.version"}
        (root / name).mkdir()
        if pinned_chain and name == "widget":
            record["version"] = {"file": "widget/package.json", "field": "version"}
            (root / "widget/package.json").write_text(json.dumps({"version": "1.0.0b1"}))
        else:
            manifest = f'[project]\nname="{name}"\nversion="1.0.0b1"\n'
            if pinned_chain and name == "core":
                record["build-after"] = [references["engine"]]
                manifest += 'dependencies=["engine==1.0.0b1"]\n'
            (root / name / "pyproject.toml").write_text(manifest)
        if kind == "packages":
            record["project"] = f"{name}/pyproject.toml"
        else:
            record["actions"]["deploy"] = action("install", name) if name == "desktop" else _no_op()
        if kind == "mcp-servers":
            record["actions"]["deploy"] = {"requires": {"tools": []}, "parameters": [],
                                                "steps": [{"run": [sys.executable, "-c", "pass"]}]}
        if kind == "skills":
            for category, name_of_action in (("source", "source-validate"), ("deploy", "deploy")):
                owner = record["actions"]["pre-build-checks"]["check-groups"] if category == "source" else record["actions"]
                owner[category] = {"requires": {"tools": []}, "steps": [{"handoff": {
                    "lifecycle": "ceratops-skill-lifecycle", "action": name_of_action, "inputs": {"skill": name}}}]}
        if kind in {"apps", "mcp-servers"}:
            record["manifest"] = f"{name}/pyproject.toml"
        data["deliverables"].setdefault(kind, {})[name] = record
    (root / runner.DEFAULT_CONTRACT).write_text(json.dumps(data))
    assert run_git(root, "add", ".").returncode == 0
    assert run_git(root, "commit", "-m", "mixed build declarations").returncode == 0
    return references


def _no_op():
    return {"requires": {"tools": []}, "no-op": "Covered in this fixture."}


@pytest.mark.parametrize("entry", ["callable", "cli", "promotion"])
def test_release_builds_expand_all_kinds_and_pass_exact_outputs(tmp_path, monkeypatch, entry):
    references = _release_build_graph(tmp_path, monkeypatch)
    assert run_git(tmp_path, "branch", "-m", "integ").returncode == 0
    name = references["desktop"] + ".actions.deploy"
    if entry == "cli":
        process = subprocess.run([sys.executable, str(ROOT / "skills/ceratops-repo-lifecycle/scripts/repository_operation.py"),
                                  "--repo-root", str(tmp_path), "--operation", name, "--parameter", "target=one"],
                                 capture_output=True, text=True, check=False)
        result = json.loads(process.stdout if process.returncode == 0 else process.stderr)
        assert process.returncode == 0, result
    elif entry == "promotion":
        path = tmp_path / runner.DEFAULT_CONTRACT
        document = json.loads(path.read_text())
        engine = document["deliverables"]["packages"]["engine"]
        document["deliverables"]["packages"]["lifecycle"] = {
            **engine,
            "actions": {**engine["actions"], "pre-build-checks": {"check-groups": {
                "tests": {"requires": {"tools": []}, "steps": [{"run": [sys.executable, "-c", "pass"]}]},
            }}},
        }
        path.write_text(json.dumps(document))
        assert run_git(tmp_path, "add", str(path)).returncode == 0
        assert run_git(tmp_path, "commit", "-m", "declare independent lifecycle tests").returncode == 0
        lifecycle = "deliverables.packages.lifecycle.actions.pre-build-checks.check-groups.tests"
        module = runpy.run_path(str(ROOT / "skills/ceratops-repo-lifecycle/scripts/promote-repository.py"))
        built = runner.execute_build(tmp_path, [runner.OperationRequest(name, {"target": "one"})],
                                     run_delivery=False, validation_operations=[lifecycle])
        assert built["status"] == "completed", built
        prepared = runner.prepare_operations(tmp_path, [runner.OperationRequest(name, {"target": "one"})],
                                             artifacts=built["artifacts"])
        prepared = [runner.replace(item, selected_artifacts=built["artifacts"]) for item in prepared]
        accepted = module["CompletedPromotion"](
            {"status": "ready", "head": runner.repository_commit(tmp_path)},
            tmp_path, prepared, built)
        args = module["build_parser"]().parse_args([
            "--repo-root", str(tmp_path), "--validation-operation", lifecycle,
        ])
        from github_pr_workflow.command import release_write_context
        with release_write_context(tmp_path):
            promoted = module["_deploy_completed_promotion"](args, accepted)
            result = promoted["operations"]
        assert [item["operation"] for item in result["results"]] == [name]
        assert any(item["operation"].endswith(".actions.build") for item in result["build_results"])
        assert any(item["operation"] == lifecycle and item["status"] == "completed"
                   for item in result["build_results"])
        assert not any(item["operation"] == "deliverables.packages.lifecycle.actions.build"
                       for item in result["build_results"])
    else:
        result = runner.execute_build(tmp_path, [runner.OperationRequest(name, {"target": "one"})])
    assert result["status"] == "completed", result
    order = (tmp_path / ".order").read_text().splitlines()
    assert len(order) == 7
    for name, dependency in (("core", "engine"), ("bridge", "core"), ("widget", "core"), ("desktop", "bridge")):
        assert order.index(f"build:{dependency}:one") < order.index(f"build:{name}:one")
    assert order[-2:] == ["check:bundle:one", "install:desktop:one"]


@pytest.mark.parametrize("point", ["before", "after"])
@pytest.mark.parametrize("pinned_chain", [False, True], ids=["direct", "pinned-chain"])
def test_release_build_failure_ignores_stale_output_and_can_repeat(tmp_path, monkeypatch, point, pinned_chain):
    references = _release_build_graph(tmp_path, monkeypatch, pinned_chain=pinned_chain)
    request = runner.OperationRequest(references["desktop"] + ".actions.deploy", {"target": "one"})
    log = tmp_path / ".order"
    start = 0
    if pinned_chain:
        baseline = runner.execute_build(tmp_path, [request], qualification_level="beta")
        assert baseline["status"] == "completed", baseline
        start = len(log.read_text().splitlines())
        (tmp_path / "engine/source.txt").write_text("updated engine")
    tags = run_git(tmp_path, "tag", "--list").stdout
    (tmp_path / ".outputs/one").mkdir(parents=True)
    (tmp_path / ".outputs/one/bridge.bin").write_text("stale earlier output")
    (tmp_path / ".fault").write_text("bridge:" + point)
    head = runner.repository_commit(tmp_path)
    failed = runner.execute_build(tmp_path, [request], qualification_level="beta")
    assert failed["status"] == "operation_failed", failed
    assert "install:desktop:one" not in log.read_text().splitlines()[start:]
    assert run_git(tmp_path, "merge-base", "--is-ancestor", head, "HEAD").returncode == 0
    assert run_git(tmp_path, "tag", "--list").stdout == tags
    if pinned_chain:
        # All consumers have their versions before the failed builder runs.
        assert "engine==1.0.0b2" in (tmp_path / "core/pyproject.toml").read_text()
        assert json.loads((tmp_path / "widget/package.json").read_text())["version"] == "1.0.0b2"
    (tmp_path / ".fault").unlink()
    result = runner.execute_build(tmp_path, [request], qualification_level="beta")
    assert result["status"] == "completed", result
    order = log.read_text().splitlines()[start:]
    # Finished dependencies retain their passing receipts even when a later
    # producer fails; that failure does not discard their completed work.
    assert order.count("build:engine:one") == order.count("build:core:one") == 1
    assert order.count("build:bridge:one") == 2
    assert order[-1] == "install:desktop:one"
    if pinned_chain:
        assert order.count("build:widget:one") == 1
        assert "build:desktop:one" not in order
        repeated = runner.execute_build(tmp_path, [request], qualification_level="beta")
        assert repeated["status"] == "completed", repeated
        accepted = {row["operation"]: row["step_results"][0]["result"] for row in repeated["build_results"]
                    if row["operation"].endswith(".build") and row.get("build_decision") == "reused"}
        for name, ref in references.items():
            receipt = accepted[ref + ".actions.build"]
            assert receipt["identity"]["version"] == ("1.0.0b1" if name == "desktop" else "1.0.0b2")
        widget = accepted[references["widget"] + ".actions.build"]
        assert sorted(row["version"] for row in widget["dependencies"]) == ["1.0.0b2", "1.0.0b2"]


def test_release_builds_keep_different_target_outputs_separate(tmp_path, monkeypatch):
    references = _release_build_graph(tmp_path, monkeypatch)
    requests = [runner.OperationRequest(references["desktop"] + ".actions.deploy", {"target": target})
                for target in ("one", "two")]
    result = runner.execute_build(tmp_path, requests)
    assert result["status"] == "completed", result
    assert [item["target"] for item in result["target_results"]] == ["one", "two"]
    paths = []
    for target, batch in zip(("one", "two"), result["target_results"], strict=True):
        artifact = pathlib.Path(batch["artifacts"][references["desktop"]][0])
        assert artifact.read_text() == "desktop:" + target
        paths.append(artifact)
    assert paths[0] != paths[1]


def test_release_builds_preserve_accepted_bytes_receipts_and_original_results(tmp_path, monkeypatch):
    from run_build_operations import prepare_build_operations

    primary, task = tmp_path / "primary", tmp_path / "task"
    primary.mkdir()
    references = _release_build_graph(primary, monkeypatch)
    assert run_git(primary, "checkout", "-b", "integ").returncode == 0
    assert run_git(primary, "worktree", "add", "-b", "codex/reuse", str(task)).returncode == 0
    path = task / runner.DEFAULT_CONTRACT
    declaration = json.loads(path.read_text())
    engine = declaration["deliverables"]["packages"]["engine"]["actions"]["build"]
    engine["environment-variables"] = ["ENGINE_BUILD_SETTING"]
    # Widget only waits for bridge. Desktop's compiler check and core's
    # independent integration check read bridge without packaging it.
    declaration["deliverables"]["skills"]["widget"]["build-after"] = [references["bridge"]]
    # Desktop also embeds an exact engine pin, independent of the bridge check.
    declaration["deliverables"]["apps"]["desktop"]["build-after"].append(references["engine"])
    manifest = task / "desktop/pyproject.toml"
    with manifest.open("a") as project:
        project.write('dependencies=["engine==1.0.0b1"]\n')
    # Core consumes engine when built. Bridge is used only by the second check.
    regression = references["core"] + ".actions.post-build-checks.check-groups.regression"
    probe = (
        "import json, os, pathlib\n"
        "files = json.loads(os.environ['CERATOPS_TEST_ARTIFACTS'])\n"
        "assert all(pathlib.Path(paths[0]).is_file() for paths in files.values())\n"
        "with pathlib.Path('.order').open('a') as log: log.write(json.dumps(files) + '\\n')"
    )
    declaration["deliverables"]["packages"]["core"]["actions"]["post-build-checks"] = {
        "check-groups": {
            group: {"requires": {"tools": []}, "uses-artifacts": [references[dependency]],
                    "steps": [{"run": [sys.executable, "-c", probe]}]}
            for group, dependency in (("regression", "engine"), ("integration", "bridge"))
        }
    }
    path.write_text(json.dumps(declaration))
    assert run_git(task, "add", str(path), str(manifest)).returncode == 0
    assert run_git(task, "commit", "-m", "Declare the engine build setting").returncode == 0
    request = runner.OperationRequest(references["desktop"] + ".actions.build", {"target": "one"})
    first = runner.execute_build(task, [request], qualification_level="beta")
    assert first["status"] == "completed", first

    module = runpy.run_path(str(ROOT / "skills/ceratops-repo-lifecycle/scripts/promote-repository.py"))
    args = module["build_parser"]().parse_args([
        "--repo-root", str(task), "--source-branch", "codex/reuse", "--parameter", "target=one",
        "--run-operation", references["desktop"] + ".actions.deploy",
    ])
    promoted = module["promote"](args)
    assert promoted["status"] == "ready", promoted
    checks = {item["operation"]: item for item in promoted["operations"]["build_results"]}
    assert checks[regression]["no_op"] == "accepted_artifact_unchanged"
    assert checks[references["core"] + ".actions.post-build-checks.check-groups.integration"]["status"] == "completed"
    calls = [json.loads(line) for line in (task / ".order").read_text().splitlines() if line.startswith("{")]
    [tested] = [files for files in calls if references["engine"] in files]
    assert set(tested) == {references["core"], references["engine"]}
    for ref, paths in tested.items():
        assert "_in-test" in pathlib.Path(paths[0]).parts
        final = pathlib.Path(first["artifacts"][ref][0])
        assert "_in-test" not in final.parts and final.is_file()
    assert sum(references["bridge"] in files for files in calls) == 2

    # Explicitly selecting the same check still sends it to the check runner.
    second = runner.execute_build(task, [request], successful_results=first["results"],
                                  validation_operations=[regression])
    assert second["status"] == "completed", second
    assert next(item for item in second["results"] if item["operation"] == regression)["status"] == "completed"
    for old, new in zip([item for item in first["results"] if item["operation"].endswith(".build")],
                        [item for item in second["results"] if item["operation"].endswith(".build")], strict=True):
        assert new["build_decision"] == "reused"
        receipt = new["step_results"][0]["result"]
        assert receipt["identity"] == old["artifact_identity"]
        assert receipt["artifacts"] == old["artifact_records"]
        old_ids = {value.get("result_id", value.get("resultId"))
                   for value in old.get("check_summary", {}).get("checks", [])}
        new_ids = {value.get("result_id", value.get("resultId")) for value in new["check_summary"]["checks"]}
        assert old_ids <= new_ids
        assert new["artifacts"] == old["artifacts"]
        assert all(pathlib.Path(path).is_file()
                   for paths in old["artifacts"].values() for path in paths)
        assert new["qualification_level"] == "beta"
    for original in first["results"]:
        if (original["operation"].startswith("deliverables.")
                and original.get("check_group") not in {"joint", "integration", "regression"}
                and not original["operation"].endswith(".build")):
            counterpart = next(value for value in second["results"] if value["operation"] == original["operation"])
            assert counterpart == original or counterpart.get("no_op") == "accepted_artifact_unchanged"
    order = (task / ".order").read_text().splitlines()
    assert sum(line.startswith("build:") for line in order) == 5

    # An unchanged candidate needs no supplier files to decide whether to
    # build. A change to the supplier's recipe still selects the consumer.
    consumer = runner.OperationRequest(references["core"] + ".actions.build", {"target": "one"})
    comparison = {"qualification_level": "beta", "include_checks": False,
                  "optional_builds": [consumer.operation], "source_base": runner.repository_commit(task)}
    assert not prepare_build_operations(task, [consumer], **comparison)
    with monkeypatch.context() as changed:
        changed.setenv("ENGINE_BUILD_SETTING", "new")
        selected = prepare_build_operations(task, [consumer], **comparison)
        assert {item.operation for item in selected} == {consumer.operation, references["engine"] + ".actions.build"}
    original_declaration = path.read_text()
    declaration = json.loads(original_declaration)
    engine = declaration["deliverables"]["packages"]["engine"]["actions"]["build"]
    engine["steps"][0]["run"].append("--different-supplier-option")
    path.write_text(json.dumps(declaration))
    prepared = prepare_build_operations(task, [consumer], **comparison)
    assert {item.operation for item in prepared} == {consumer.operation, references["engine"] + ".actions.build"}
    assert (task / ".order").read_text().splitlines() == order

    # Only the bridge builder and the independently runnable integration check
    # need the new bridge. Its scheduling edges must not allocate new versions.
    path.write_text(original_declaration)
    (task / "bridge/source.txt").write_text("changed bridge")
    changed_bridge = runner.execute_build(task, [request], qualification_level="beta")
    assert changed_bridge["status"] == "completed", changed_bridge
    previous_builds = {item["operation"]: item for item in first["results"] if "artifact_identity" in item}
    current = {item["operation"]: item for item in changed_bridge["results"]}
    bridge = references["bridge"] + ".actions.build"
    assert current[bridge]["artifact_identity"]["version"] != previous_builds[bridge]["artifact_identity"]["version"]
    assert list(current).index(bridge) < list(current).index(references["widget"] + ".actions.build")
    for name in ("widget", "desktop", "core"):
        operation = references[name] + ".actions.build"
        assert current[operation]["build_decision"] == "reused"
        assert current[operation]["artifact_identity"] == previous_builds[operation]["artifact_identity"]
        assert current[operation]["artifacts"] == previous_builds[operation]["artifacts"]
    accepted_desktop = next(item for item in second["results"] if item["operation"] == request.operation)
    assert current[request.operation]["check_summary"] == accepted_desktop["check_summary"]
    assert references["bridge"] in previous_builds[request.operation]["build_check_artifact_inputs"][
        request.operation + ".checks.compiler"]
    assert "build_check_artifact_inputs" not in current[request.operation]
    assert current[regression]["no_op"] == "accepted_artifact_unchanged"
    new_calls = (task / ".order").read_text().splitlines()[len(order):]
    assert [line for line in new_calls if line.startswith("build:")] == ["build:bridge:one"]
    [checked] = [json.loads(line) for line in new_calls if line.startswith("{")]
    assert pathlib.Path(checked[references["bridge"]][0]).name == pathlib.Path(
        changed_bridge["artifacts"][references["bridge"]][0]).name

    # A new supplier version invalidates the consumer even with identical output bytes.
    monkeypatch.setenv("ENGINE_BUILD_SETTING", "new")
    changed_build = runner.execute_build(task, [request], qualification_level="beta")
    assert changed_build["status"] == "completed", changed_build
    rebuilt = {item["operation"]: item for item in changed_build["results"]}
    supplier = references["engine"] + ".actions.build"
    version = rebuilt[supplier]["artifact_identity"]["version"]
    assert version != previous_builds[supplier]["artifact_identity"]["version"]
    assert rebuilt[consumer.operation].get("build_decision", "built") == "built"
    assert rebuilt[regression]["status"] == "completed"
    assert f"engine=={version}" in manifest.read_text()
    assert rebuilt[request.operation]["artifact_identity"]["version"] != accepted_desktop["artifact_identity"]["version"]
    repeated = runner.execute_build(task, [request], qualification_level="beta")
    assert repeated["status"] == "completed", repeated
    assert {item["deliverable"] for item in repeated["builds"] if item["decision"] == "reused"} == set(references.values())
    calls = (task / ".order").read_text().splitlines()
    assert calls.count("build:core:one") == calls.count("build:desktop:one") == 2


def _fixture(root: pathlib.Path):
    (root / "scripts").mkdir()
    (root / "source.py").write_text("value = 1\n")
    (root / ".gitignore").write_text("source-checks.txt\nartifact-checks.txt\nwheel.bin\n")
    template = ROOT / "skills/ceratops-repo-lifecycle/references/templates/run-tests.py.tmpl"
    (root / "scripts/check.py").write_text(template.read_text().replace("__TEST_TARGETS__", "[]"))
    (root / "scripts/testing").mkdir()
    shutil.copy2(ROOT / "scripts/testing/read_check_environment.py", root / "scripts/testing/read_check_environment.py")
    probe = "from pathlib import Path; p=Path('source-checks.txt'); p.write_text(p.read_text()+'x' if p.exists() else 'x')"
    check = {
        "requires": {"tools": []},
        "result-reusal": {"command-reports-results": True, "tracked-files": ["source.py"], "tracked-setup-files": ["scripts/check.py"]},
        "steps": [{"run": [sys.executable, "scripts/check.py", "--temporary-root", ".git/test-scratch", "--probe-command", json.dumps([sys.executable, "-c", probe])]}],
    }
    build = (
        "from pathlib import Path; p=Path('wheel.bin'); "
        "p.write_bytes(b'wheel') if not p.exists() else None"
    )
    artifact_check = (
        "from pathlib import Path; assert Path('wheel.bin').read_bytes()==b'wheel'; "
        "p=Path('artifact-checks.txt'); p.write_text(p.read_text()+'x' if p.exists() else 'x')"
    )
    document = {
        "version": 6, "kind": "ceratops-sdlc",
        "repository": {"tools": {}, "actions": {"pre-build-checks": {"check-groups": {'source': _no_op(), 'tests': check}}, }},
        "deliverables": {"packages": {"sample": {
            "root-dir": ".", "project": "source.py", "build-after": [],
            "artifact": {"type": "python-wheel", "distribution": "sample",
                         "output-directory": "dist", "filename-pattern": "*.whl"},
            "actions": {"pre-build-checks": {"check-groups": {'source': _no_op(), 'tests': _no_op()}}, "build": {"requires": {"tools": []}, "steps": [
                    {"run": [sys.executable, "-c", build]},
                    {"run": [sys.executable, "-c", artifact_check]},
                ]}},
        }}},
    }
    write_sdlc_contract(root).write_text(json.dumps(document))
    for args in (("init", "-b", "main"), ("config", "user.name", "Tests"),
                 ("config", "user.email", "tests@example.invalid"), ("add", "."),
                 ("commit", "-m", "fixture")):
        result = run_git(root, *args)
        assert result.returncode == 0, result.stderr
    return run_git(root, "rev-parse", "HEAD").stdout.strip()


def _check(root: pathlib.Path, level="beta"):
    operation = runner.prepare_operations(root, [runner.OperationRequest("repository.actions.pre-build-checks.check-groups.tests")])[0]
    return runner.replace(operation, qualification_level=level)


def _phased_repository(root, *, source_failure=None, fail_build_check=False):
    """Real commands log their order and test only explicitly passed build files."""
    _fixture(root)
    contract = root / runner.DEFAULT_CONTRACT
    document = json.loads(contract.read_text())
    document["version"] = 6
    reference = "deliverables.packages.sample"
    source = '''import argparse, hashlib, json, os, pathlib, sys
p = argparse.ArgumentParser()
p.add_argument('--build', action='store_true')
p.add_argument('--check-group')
p.add_argument('--artifacts')
p.add_argument('--output', default='.'); p.add_argument('--version', default='1.0.0b1')
a = p.parse_args()
source_failure = SOURCE_FAILURE if a.check_group == 'scan-a' else None
if source_failure != 'before':
    with pathlib.Path('order.log').open('a') as f:
        f.write(('build' if a.build else a.check_group) + '\\n')
if source_failure:
    print('source scan failed', file=sys.stderr)
    sys.exit(3)
if a.build:
    path = pathlib.Path(a.output) / ('wheel-' + a.version + '.bin'); path.write_bytes(b'current build')
    check = {'id': 'compiler-check', 'status': BUILD_STATUS, 'result_id': 'compiler-result', 'check_version': 'compiler-v1'}
    print(json.dumps({'schema': 'ceratops-builder-output', 'status': 'passed',
        'artifacts': [{'type': 'python-wheel', 'path': path.name}], 'installationArtifactPath': path.name,
        'check_summary': {'schema': 'ceratops-check-summary.v1', 'inputGroups': {}, 'checkGroups': {}, 'checks': [check]}}))
elif a.check_group == 'unit-tests':
    paths = json.loads(a.artifacts)['deliverables.packages.sample']
    assert len(paths) == 1 and pathlib.Path(paths[0]).read_bytes() == b'current build'
    assert json.loads(os.environ['CERATOPS_TEST_ARTIFACTS']) == json.loads(a.artifacts)
'''.replace('BUILD_STATUS', repr('failed' if fail_build_check else 'passed')).replace('SOURCE_FAILURE', repr(source_failure))
    (root / "scripts/phases.py").write_text(source)
    (root / "older-installed.bin").write_bytes(b'old installation')
    with (root / ".gitignore").open("a") as output:
        output.write("order.log\nolder-installed.bin\nwheel-*.bin\ndependency-*.bin\n")
    def check(name, artifacts=()):
        return {"requires": {"tools": []}, "uses-artifacts": list(artifacts),
                "steps": [{"run": [sys.executable, "scripts/phases.py", "--check-group", name,
                                   "--artifacts", "{artifacts}"]}]}

    document["repository"]["actions"] = {
        "post-build-checks": {"check-groups": {"unit-tests": check("unit-tests", [reference])}},
        "pre-build-checks": {"check-groups": {name: check(name) for name in ("scan-a", "scan-b")}},
    }
    document["deliverables"]["packages"]["sample"]["actions"]["build"] = {
        "requires": {"tools": []}, "result-schema": "ceratops-builder-output",
        "parameters": ["version", "artifact_directory", "target"],
        "steps": [{"run": [sys.executable, "scripts/phases.py", "--build", "--output", "{artifact_directory}", "--version", "{version}"]}],
        "checks": {"compiler-check": {"uses-artifacts": []}},
    }
    document["deliverables"]["packages"]["sample"]["project"] = "pyproject.toml"
    document["deliverables"]["packages"]["sample"]["version"] = {"file": "pyproject.toml", "field": "project.version"}
    (root / "pyproject.toml").write_text('[project]\nname="sample"\nversion="1.0.0b1"\n')
    contract.write_text(json.dumps(document))
    assert run_git(root, "add", ".").returncode == 0
    assert run_git(root, "commit", "-m", "phases").returncode == 0
    return [runner.OperationRequest("repository.actions.post-build-checks"),
            runner.OperationRequest(reference + ".actions.build"),
            runner.OperationRequest("repository.actions.pre-build-checks")]


@pytest.mark.parametrize("entry", ["callable", "cli"])
def test_direct_pre_build_check_builds_only_the_supplier_and_receives_its_files(tmp_path, entry):
    _phased_repository(tmp_path)
    contract = tmp_path / runner.DEFAULT_CONTRACT
    document = json.loads(contract.read_text())
    supplier = "deliverables.packages.sample"
    consumer = "deliverables.packages.consumer"
    packages = document["deliverables"]["packages"]
    packages["consumer"] = json.loads(json.dumps(packages["sample"]))
    native = (
        "import json, os, pathlib; files=json.loads(os.environ['CERATOPS_TEST_ARTIFACTS']); "
        f"assert list(files)==[{supplier!r}]; "
        f"assert pathlib.Path(files[{supplier!r}][0]).read_bytes()==b'current build'; "
        "with pathlib.Path('order.log').open('a') as f: f.write('consumer-check\\n')"
    ).replace("; with", "\nwith")
    checks = packages["consumer"]["actions"]["pre-build-checks"]["check-groups"]
    checks["test-supplier"] = {
        "requires": {"tools": []}, "uses-artifacts": [supplier],
        "steps": [{"run": [sys.executable, "-c", native]}],
    }
    checks["unrequested"] = {
        "requires": {"tools": []},
        "steps": [{"run": [sys.executable, "-c", "raise AssertionError('unrequested check')"]}],
    }
    contract.write_text(json.dumps(document))
    assert run_git(tmp_path, "add", ".").returncode == 0
    assert run_git(tmp_path, "commit", "-m", "declare a pre-build artifact check").returncode == 0
    location = consumer + ".actions.pre-build-checks.check-groups.test-supplier"
    if entry == "cli":
        process = subprocess.run(
            [sys.executable, str(ROOT / "skills/ceratops-repo-lifecycle/scripts/repository_operation.py"),
             "--repo-root", str(tmp_path), "--operation", location],
            capture_output=True, text=True, check=False,
        )
        assert process.returncode == 0, process.stdout + process.stderr
        result = json.loads(process.stdout)
    else:
        result = runner.execute_build(tmp_path, [runner.OperationRequest(location)])
    assert result["status"] == "completed", result
    assert consumer + ".actions.build" not in result["completed_operations"]
    assert (tmp_path / "order.log").read_text().splitlines()[-2:] == ["build", "consumer-check"]


def test_check_phases_use_current_artifact_and_build_checks_once(tmp_path):
    requests = _phased_repository(tmp_path)
    prepared = runner.prepare_operations(tmp_path, [runner.OperationRequest(request.operation,
        parameters_if_declared={"version":"1.0.0b1","artifact_directory":str(tmp_path),"target":"native"}) for request in requests])
    result = runner.execute_prepared_operations(prepared)
    assert result["status"] == "completed", result
    assert (tmp_path / "order.log").read_text().splitlines() == ["scan-a", "scan-b", "build", "unit-tests"]
    build = next(item for item in result["results"] if item["operation"].endswith(".build"))
    assert build["check_summary"]["checks"][0]["result_id"] == "compiler-result"


@pytest.mark.parametrize("source_failure", [None, "before", "after"])
def test_check_phases_public_cli_reports_first_source_failure(tmp_path, source_failure):
    _phased_repository(tmp_path, source_failure=source_failure)
    command = [
        sys.executable, str(ROOT / "skills/ceratops-repo-lifecycle/scripts/repository_operation.py"),
        "--repo-root", str(tmp_path), "--operation", "deliverables.packages.sample.actions.build",
    ]
    order_log = tmp_path / "order.log"
    for attempt in range(2 if source_failure else 1):
        process = subprocess.run(command, capture_output=True, text=True, check=False)
        output = json.loads(process.stderr if process.returncode else process.stdout)
        assert process.returncode == (1 if source_failure else 0), output
        order = order_log.read_text().splitlines() if order_log.exists() else []
        if source_failure:
            assert output["status"] == "validation_failed"
            assert output["results"][-1]["check_group"] == "scan-a"
            assert output["diagnostic"]["exit_code"] == 3
            assert "source scan failed" in output["message"]
            assert "deliverables.packages.sample.actions.build" in output["pending_operations"]
            assert order == (["scan-a"] * (attempt + 1) if source_failure == "after" else [])
        else:
            assert output["status"] == "completed"
            assert order == ["scan-a", "scan-b", "build", "unit-tests"]


@pytest.mark.parametrize("damage", [None, "missing", "changed"])
@pytest.mark.parametrize("public_cli", [False, True])
def test_check_phases_pass_every_stored_artifact_and_block_partial_output(tmp_path, damage, public_cli):
    _phased_repository(tmp_path)
    contract_path = tmp_path / runner.DEFAULT_CONTRACT
    document = json.loads(contract_path.read_text())
    build = document["deliverables"]["packages"]["sample"]["actions"]["build"]
    build.pop("checks")
    build["steps"] = [{"run": [sys.executable, "scripts/build.py", "{artifact_directory}", "{version}"]}]
    contract_path.write_text(json.dumps(document))
    checks = tmp_path / "scripts/phases.py"
    checks.write_text(checks.read_text().replace(
        "len(paths) == 1 and pathlib.Path(paths[0]).read_bytes() == b'current build'",
        "len(paths) == 2 and all(pathlib.Path(p).read_bytes() == b'current build' for p in paths)"))
    program = (
        "import json, pathlib, sys\n"
        "root = pathlib.Path(sys.argv[1]); version = sys.argv[2]\n"
        "names = [f'first-{version}.whl', f'second-{version}.whl']\n"
        "for name in names: (root / name).write_bytes(b'current build')\n"
        "DAMAGE\n"
        "print(json.dumps({'schema':'ceratops-builder-output','status':'passed',"
        "'artifacts':[{'type':'python-wheel','path':name} for name in names],"
        "'installationArtifactPath': names[0]}))\n")
    for failure in (damage, None):
        effect = ("(root / names[1]).unlink()" if failure == "missing" else
                  "(root / names[1]).write_bytes(b'wrong build')" if failure else "pass")
        (tmp_path / "scripts/build.py").write_text(program.replace("DAMAGE", effect))
        assert run_git(tmp_path, "add", ".").returncode == 0
        assert run_git(tmp_path, "commit", "--allow-empty", "-m", "build outputs").returncode == 0
        (tmp_path / "order.log").unlink(missing_ok=True)
        if public_cli:
            process = subprocess.run([
                sys.executable, str(ROOT / "skills/ceratops-repo-lifecycle/scripts/repository_operation.py"),
                "--repo-root", str(tmp_path), "--operation", "deliverables.packages.sample.actions.build",
            ], capture_output=True, text=True, check=False)
            result = json.loads(process.stderr if process.returncode else process.stdout)
        else:
            result = runner.execute_build(tmp_path, [runner.OperationRequest("deliverables.packages.sample.actions.build")])
        expected = "result_invalid" if failure == "missing" else "tests_failed" if failure else "completed"
        assert result["status"] == expected, result
        assert (tmp_path / "order.log").read_text().splitlines() == (
            ["scan-a", "scan-b"] if failure == "missing" else ["scan-a", "scan-b", "unit-tests"])
        if failure:
            assert not run_git(tmp_path, "tag", "--list").stdout.strip()


@pytest.mark.parametrize("schema", ["ceratops-builder-output", "ceratops-build-result.v4"])
def test_build_action_accepts_current_build_reports(tmp_path, schema):
    _fixture(tmp_path)
    path = tmp_path / runner.DEFAULT_CONTRACT
    document = json.loads(path.read_text())
    if schema == "ceratops-builder-output":
        document["deliverables"]["packages"]["sample"]["version"] = {"mode": "receipt-only"}
    document["deliverables"]["packages"]["sample"]["actions"]["build"]["result-schema"] = schema
    path.write_text(json.dumps(document))
    prepared = runner.prepare_operations(tmp_path, [
        runner.OperationRequest("deliverables.packages.sample.actions.build"),
    ])
    assert prepared[0].result_schema == schema


@pytest.mark.parametrize("failed_dependency", [False, True])
def test_check_phases_orders_selected_build_dependencies_and_joint_tests(tmp_path, failed_dependency):
    requests = _phased_repository(tmp_path)
    path = tmp_path / runner.DEFAULT_CONTRACT
    data = json.loads(path.read_text())
    sample = data["deliverables"]["packages"]["sample"]
    dependency = json.loads(json.dumps(sample))
    dependency["artifact"]["distribution"] = "dependency"
    dependency["actions"]["build"]["steps"][0]["run"][1] = "scripts/dependency.py"
    program = (tmp_path / "scripts/phases.py").read_text().replace("'wheel-'", "'dependency-'").replace("'build' if a.build", "'dependency' if a.build")
    if failed_dependency:
        program = program.replace("if a.build:\n", "if a.build:\n    sys.exit(5)\n")
    (tmp_path / "scripts/dependency.py").write_text(program)
    (tmp_path / ".gitignore").write_text((tmp_path / ".gitignore").read_text() + "dependency.bin\n")
    data["deliverables"]["packages"]["dependency"] = dependency
    sample["actions"]["build"]["uses-artifacts"] = ["deliverables.packages.dependency"]
    groups = data["repository"]["actions"]["post-build-checks"]["check-groups"]
    groups["unit-tests"]["uses-artifacts"].append("deliverables.packages.dependency")
    program = (tmp_path / "scripts/phases.py").read_text().replace(
        "if a.build:\n",
        "if a.build:\n    assert pathlib.Path(json.loads(os.environ['CERATOPS_TEST_ARTIFACTS'])"
        "['deliverables.packages.dependency'][0]).read_bytes() == b'current build'\n").replace(
        "paths = json.loads(a.artifacts)",
        "assert pathlib.Path(json.loads(a.artifacts)['deliverables.packages.dependency'][0]).read_bytes() == b'current build'\n    paths = json.loads(a.artifacts)")
    (tmp_path / "scripts/phases.py").write_text(program)
    path.write_text(json.dumps(data))
    assert run_git(tmp_path, "add", ".").returncode == 0
    assert run_git(tmp_path, "commit", "-m", "dependent builds").returncode == 0
    requests.append(runner.OperationRequest("deliverables.packages.dependency.actions.build"))
    result = runner.execute_prepared_operations(runner.prepare_operations(tmp_path, [
        runner.OperationRequest(request.operation, parameters_if_declared={
            "version": "1.0.0b1", "artifact_directory": str(tmp_path), "target": "native"})
        for request in requests]))
    assert (result["status"] in runner.FAILED_STATUSES) is failed_dependency, result
    assert (tmp_path / "order.log").read_text().splitlines() == (
        ["scan-a", "scan-b", "dependency"] if failed_dependency else
        ["scan-a", "scan-b", "dependency", "build", "unit-tests"])


@pytest.mark.parametrize("failure", ["source", "compiler"])
def test_check_phases_block_dependents_on_source_or_build_failure(tmp_path, failure):
    requests = _phased_repository(
        tmp_path, source_failure="after" if failure == "source" else None, fail_build_check=failure == "compiler",
    )
    result = runner.execute_prepared_operations(runner.prepare_operations(tmp_path, [
        runner.OperationRequest(request.operation, parameters_if_declared={
            "version": "1.0.0b1", "artifact_directory": str(tmp_path), "target": "native"})
        for request in requests]))
    assert result["status"] in runner.FAILED_STATUSES
    assert (tmp_path / "order.log").read_text().splitlines() == (
        ["scan-a"] if failure == "source" else ["scan-a", "scan-b", "build"])
    assert not any(item.get("check_group") == "unit-tests" and item["status"] == "completed" for item in result["results"])


@pytest.mark.parametrize("problem", ["before-needs-artifact", "unknown-artifact", "during-test"])
def test_check_phase_conflicts_name_the_group(tmp_path, problem):
    requests = _phased_repository(tmp_path)
    path = tmp_path / runner.DEFAULT_CONTRACT
    document = json.loads(path.read_text())
    group = document["repository"]["actions"]["pre-build-checks"]["check-groups"]["scan-a"]
    if problem == "before-needs-artifact":
        document["deliverables"]["packages"]["sample"]["actions"]["pre-build-checks"] = {
            "check-groups": {"scan-a": {**group, "uses-artifacts": ["deliverables.packages.sample"]}}
        }
    elif problem == "unknown-artifact":
        group["uses-artifacts"] = ["deliverables.packages.missing"]
    else:
        group["phase"] = "during-build"
    path.write_text(json.dumps(document))
    with pytest.raises(runner.OperationError, match="scan-a"):
        runner.prepare_operations(tmp_path, requests)
    assert not (tmp_path / "order.log").exists()


def test_phase_group_runs_only_its_native_command_without_added_flags(tmp_path):
    _fixture(tmp_path)
    path = tmp_path / runner.DEFAULT_CONTRACT
    document = json.loads(path.read_text())
    native = "import argparse; argparse.ArgumentParser().parse_args(); print('native scan passed')"
    document["repository"]["actions"] = {"pre-build-checks": {"check-groups": {
        "scan": {"requires": {"tools": []}, "steps": [{"run": [sys.executable, "-c", native]}]},
        "other": {"requires": {"tools": []}, "steps": [{"run": [sys.executable, "-c", "raise AssertionError('wrong group')"]}]},
    }}}
    path.write_text(json.dumps(document))
    request = runner.OperationRequest("repository.actions.pre-build-checks.check-groups.scan")
    for _ in range(2):
        prepared = runner.prepare_operations(tmp_path, [request, request])
        assert len(prepared) == 1
        result = runner.execute_prepared_operations(prepared)
        assert result["status"] == "completed", result
        assert len(result["results"]) == 1


@pytest.mark.parametrize("exit_code", [0, 4, 130])
def test_native_source_check_records_junit_and_reuses_only_passes(tmp_path, exit_code, monkeypatch):
    _fixture(tmp_path)
    path = tmp_path / runner.DEFAULT_CONTRACT
    data = json.loads(path.read_text())
    data["version"] = 6
    (tmp_path / "source.txt").write_text(str(exit_code))
    source = """import argparse, pathlib
argparse.ArgumentParser().parse_args()
p = pathlib.Path('native-attempts.txt')
p.write_text((p.read_text() if p.exists() else '') + 'x')
raise SystemExit(int(pathlib.Path('source.txt').read_text()))
"""
    tool_name = sys.executable if exit_code == 4 else "scanner"
    data["repository"]["tools"]["scanner"] = {"executable": sys.executable,
        "version": {"read": ["{python}", "-c", "print('8.1.3')"]}}
    data["repository"]["actions"]["pre-build-checks"]["check-groups"] = {
        "scan": {"requires": {"tools": ["scanner"]}, "steps": [{"run": [sys.executable, "-c", source]}],
                 "result-reusal": {"tracked-files": ["source.txt"],
                                   "tracked-setup-files": [".ceratops/sdlc/sdlc.yml"], "tracked-tools": [tool_name]}},
    }
    path.write_text(json.dumps(data))
    request = runner.OperationRequest("repository.actions.pre-build-checks.check-groups.scan")
    prepared, = runner.prepare_operations(tmp_path, [request])
    check = reuse.collect_check_inputs(prepared, prepared.check_results)
    assert check["environment"]["tools"][tool_name] == {"version": "8.1.3"}
    history = tmp_path / ".git/ceratops/results/test-history"
    history.mkdir(parents=True)
    expired = history / "source-00000000-0000-0000-0000-000000000001.xml"
    recent = history / "source-00000000-0000-0000-0000-000000000002.xml"
    other_owner = history / "native-00000000-0000-0000-0000-000000000003.xml"
    now = time.time()
    for report, age in ((expired, 31), (recent, 29), (other_owner, 31)):
        report.write_text("<testsuites/>")
        modified = now - age * 86400
        os.utime(report, (modified, modified))
    for attempt in range(2):
        result = runner.execute_prepared_operation(runner.prepare_operations(tmp_path, [request])[0])
        assert result["status"] == ("completed" if exit_code == 0 else "validation_failed"), result
        assert result["check_result"]["result_id"]
        if not exit_code and attempt:
            assert result["check_decision"] == "reused"
    if exit_code == 0:
        result_file = reuse.CheckResultStore(tmp_path).current.path
        result_file.unlink()
        def retained_builds(*_args, **_kwargs):
            return [{"summary": result["check_summary"], "tag": "accepted-source",
                     "commit": result["commit"], "receiptPath": "accepted/build.json"}]

        monkeypatch.setattr(reuse, "select_build_check_summaries", retained_builds)
        monkeypatch.setattr(runner.sdlc_results, "select_build_check_summaries", retained_builds)
        accepted = runner.execute_prepared_operation(runner.prepare_operations(tmp_path, [request])[0])
        assert accepted["check_decision"] == "reused"
        assert accepted["check_summary"] == result["check_summary"]
    calls = 2 if exit_code else 1
    assert (tmp_path / "native-attempts.txt").read_text() == "x" * calls
    assert not expired.exists()
    assert recent.is_file() and other_owner.is_file()
    reports = [report for report in history.glob("source-*.xml") if report != recent]
    assert len(reports) == calls
    for report in reports:
        case = ET.parse(report).find("./testsuite/testcase")
        assert case is not None
        assert case.attrib["name"] == request.operation
        assert [item.tag for item in case] == (["error"] if exit_code == 130 else ["failure"] if exit_code else [])

    if exit_code == 0:
        # Select through Git rather than the worktree inventory. Start with
        # one tracked name containing a space and an untracked peer.
        monkeypatch.undo()
        scripts = ["first file.sh", "next script.sh"]
        for name in scripts:
            (tmp_path / name).write_text("true\n")
        assert run_git(tmp_path, "add", "--", scripts[0]).returncode == 0
        group = data["repository"]["actions"]["pre-build-checks"]["check-groups"]["scan"]
        rules = group["result-reusal"]
        rules["tracked-files"] = {"run": ["git", "ls-files", "-z", "--", "*.sh"]}
        rules["tracked-setup-files"].append({"required": "scripts/check.py"})
        path.write_text(json.dumps(data))
        prepared, = runner.prepare_operations(tmp_path, [request])
        assert set(reuse.collect_check_inputs(prepared, prepared.check_results)["productInputs"]) == {scripts[0]}
        for expected in ("executed", "reused"):
            assert runner.execute_prepared_operation(prepared)["check_decision"] == expected
        (tmp_path / scripts[0]).write_text("false\n")
        assert runner.execute_prepared_operation(prepared)["check_decision"] == "executed"
        assert run_git(tmp_path, "add", "--", scripts[1]).returncode == 0
        assert runner.execute_prepared_operation(prepared)["check_decision"] == "executed"
        assert runner.execute_prepared_operation(prepared)["check_decision"] == "reused"
        previous = (tmp_path / "native-attempts.txt").read_text()
        for broken in (["git", "not-a-command"], [sys.executable, "-c", "print('not NUL terminated')"]):
            blocked = runner.replace(prepared, check_results={**rules, "tracked-files": {"run": broken}})
            assert runner.execute_prepared_operation(blocked)["status"] == "result_invalid"
        (tmp_path / "scripts/check.py").unlink()
        assert runner.execute_prepared_operation(prepared)["status"] == "result_invalid"
        assert (tmp_path / "native-attempts.txt").read_text() == previous
        (tmp_path / "scripts/check.py").write_text("changed setup")
        # The successful command changes the selection during execution.
        group["steps"][0]["run"] = ["git", "rm", "--cached", "--", scripts[1]]
        path.write_text(json.dumps(data))
        changed, = runner.prepare_operations(tmp_path, [request])
        for _ in range(2):
            assert run_git(tmp_path, "add", "--", scripts[1]).returncode == 0
            outcome = runner.execute_prepared_operation(changed)
            assert outcome["status"] == "result_invalid" and "changed" in outcome["message"], outcome


def test_moving_a_check_keeps_its_original_success_and_result_id(tmp_path):
    _fixture(tmp_path)
    current = _check(tmp_path)
    # Record the command through the previous declaration's address. This is
    # historical evidence, not an accepted old SDLC declaration or runtime alias.
    previous = runner.replace(current, operation="repository.actions.test", category="tests", check_group=None)
    original = runner.execute_prepared_operation(previous)
    assert original["status"] == "completed", json.dumps(original, indent=2)
    path = reuse.CheckResultStore(tmp_path).current.path
    saved = path.read_bytes()
    for _ in range(2):
        result = runner.execute_prepared_operation(current)
        assert result["check_decision"] == "reused", result
        assert result["check_result"] == original["check_result"]
        assert path.read_bytes() == saved
    assert (tmp_path / "source-checks.txt").read_text() == "x"

    store = reuse.CheckResultStore(tmp_path).current
    original_entry = next(iter(store.value["entries"].values()))
    record = store.records("repository-check")[0]
    for retired in ("repository.actions.retired-check", "deliverables.packages.other.actions.retired-check"):
        stored = {**record, "check_id": retired, "result_id": retired,
                  "inputs": {**record["inputs"], "arguments": ["retired-command"]}}
        store.put("repository-check", retired, original_entry["target"], stored)
    # The command owner recovers a torn last append without losing completed
    # results. A single-group request cannot retire another group's record.
    with path.open("ab") as output:
        output.write(b'{"schema":')
    partial = runner.execute_build(tmp_path, [runner.OperationRequest(current.operation)],
                                   qualification_level="beta", include_checks=False)
    assert partial["status"] == "completed", partial
    assert "repository.actions.retired-check" in {
        value["check_id"] for value in store.records("repository-check")}
    for _ in range(2):
        complete = runner.execute_build(tmp_path, [runner.OperationRequest("repository.actions.pre-build-checks")],
                                        qualification_level="beta", include_checks=False)
        assert complete["status"] == "completed", complete
        names = {value["check_id"] for value in store.records("repository-check")}
        assert "repository.actions.retired-check" not in names
        assert "deliverables.packages.other.actions.retired-check" in names
        assert previous.operation in names
    assert (tmp_path / "source-checks.txt").read_text() == "x"


@pytest.mark.parametrize("entry", ["callable", "cli"])
def test_direct_after_build_checks_build_and_receive_their_implicit_own_files(tmp_path, entry):
    _phased_repository(tmp_path)
    path = tmp_path / runner.DEFAULT_CONTRACT
    document = json.loads(path.read_text())
    after = document["repository"]["actions"].pop("post-build-checks")
    after["check-groups"]["unit-tests"].pop("uses-artifacts")
    document["deliverables"]["packages"]["sample"]["actions"]["post-build-checks"] = after
    path.write_text(json.dumps(document))
    assert run_git(tmp_path, "add", ".").returncode == 0
    assert run_git(tmp_path, "commit", "-m", "own output is implicit").returncode == 0
    name = "deliverables.packages.sample.actions.post-build-checks.check-groups.unit-tests"
    item = runner.prepare_operations(tmp_path, [runner.OperationRequest(name)])[0]
    assert item.artifact_references == ("deliverables.packages.sample",)
    missing = runner.execute_prepared_operation(item)
    assert missing["status"] == "result_invalid"
    assert not (tmp_path / "order.log").exists()
    if entry == "cli":
        command = [sys.executable, str(ROOT / "skills/ceratops-repo-lifecycle/scripts/repository_operation.py"),
                   "--repo-root", str(tmp_path), "--operation", name]
        process = subprocess.run(command, capture_output=True, text=True, check=False)
        result = json.loads(process.stdout if process.returncode == 0 else process.stderr)
        assert process.returncode == 0, result
    else:
        result = runner.execute_build(tmp_path, [runner.OperationRequest(name)])
    assert result["status"] == "completed", result
    assert (tmp_path / "order.log").read_text().splitlines() == ["scan-a", "scan-b", "build", "unit-tests"]


def test_changed_own_artifact_prevents_reusing_an_after_build_pass(tmp_path):
    _fixture(tmp_path)
    path = tmp_path / runner.DEFAULT_CONTRACT
    document = json.loads(path.read_text())
    check = document["repository"]["actions"]["pre-build-checks"]["check-groups"]["tests"]
    document["deliverables"]["packages"]["sample"]["actions"]["post-build-checks"] = {"check-groups": {"output": check}}
    path.write_text(json.dumps(document))
    artifact = tmp_path / "wheel.bin"
    artifact.write_bytes(b"first build")
    name = "deliverables.packages.sample.actions.post-build-checks.check-groups.output"
    def run():
        prepared = runner.prepare_operations(tmp_path, [runner.OperationRequest(name)],
            artifacts={"deliverables.packages.sample": [str(artifact)]})
        return runner.execute_prepared_operation(prepared[0])
    first = run()
    assert first["status"] == "completed", first
    assert run()["check_decision"] == "reused"
    artifact.write_bytes(b"different build")
    changed = run()
    assert changed["check_decision"] == "executed", changed
    assert changed["check_result"] != first["check_result"]
    artifact.unlink()
    assert run()["status"] == "result_invalid"
    assert (tmp_path / "source-checks.txt").read_text() == "xx"


def test_phase_and_explicit_group_requests_run_each_group_once(tmp_path):
    _phased_repository(tmp_path)
    requests = [runner.OperationRequest("repository.actions.pre-build-checks"),
                runner.OperationRequest("repository.actions.pre-build-checks.check-groups.scan-a")]
    result = runner.execute_build(tmp_path, requests, include_checks=False)
    assert result["status"] == "completed", result
    assert (tmp_path / "order.log").read_text().splitlines() == ["scan-a", "scan-b"]


def test_direct_after_build_request_uses_supplied_files_without_building(tmp_path):
    _phased_repository(tmp_path)
    artifact = tmp_path / "wheel.bin"
    artifact.write_bytes(b"current build")
    result = runner.execute_build(tmp_path, [runner.OperationRequest(
        "repository.actions.post-build-checks.check-groups.unit-tests")],
        artifacts={"deliverables.packages.sample": [str(artifact)]}, include_checks=False)
    assert result["status"] == "completed", result
    assert (tmp_path / "order.log").read_text().splitlines() == ["unit-tests"]
    assert artifact.read_bytes() == b"current build"


@pytest.mark.parametrize("problem", ["old-action", "old-phase", "self", "duplicate", "unknown", "empty-repository", "non-producing"])
def test_phase_declarations_reject_wrong_routes_and_artifact_requirements(tmp_path, problem):
    _phased_repository(tmp_path)
    path = tmp_path / runner.DEFAULT_CONTRACT
    document = json.loads(path.read_text())
    actions = document["repository"]["actions"]
    group = actions["post-build-checks"]["check-groups"]["unit-tests"]
    if problem == "old-action":
        actions["test"] = _no_op()
    elif problem == "old-phase":
        group["phase"] = "post-build"
    elif problem == "self":
        document["deliverables"]["packages"]["sample"]["actions"]["post-build-checks"] = actions.pop("post-build-checks")
    elif problem == "duplicate":
        group["uses-artifacts"] *= 2
    elif problem == "unknown":
        group["uses-artifacts"] = ["deliverables.packages.missing"]
    elif problem == "empty-repository":
        group.pop("uses-artifacts")
    else:
        document["deliverables"]["packages"]["sample"]["actions"]["build"] = _no_op()
    path.write_text(json.dumps(document))
    with pytest.raises(runner.OperationError):
        runner.prepare_operations(tmp_path, [runner.OperationRequest("repository.actions.pre-build-checks")])
    assert not (tmp_path / "order.log").exists()


@pytest.mark.parametrize("level,version", [("alpha", "1.0.0a1"), ("beta", "1.0.0b1")])
def test_git_build_summary_supplies_public_cli_check_without_original_log(tmp_path, level, version):
    from tests.repository_lifecycle.test_completed_builds import _tag_summary

    _fixture(tmp_path)
    original = runner.execute_prepared_operation(_check(tmp_path, level))
    assert original["status"] == "completed" and original["check_decision"] == "executed"
    reference = original["check_result"]
    summary = json.loads(json.dumps(original["check_summary"]))
    own = summary["checks"][0]
    unrelated = {**summary["inputGroups"][own["inputGroup"]],
                 "group": "python-runner", "arguments": ["python", "other-tests.py"],
                 "fingerprint": "0" * 64}
    unrelated_group = hashlib.sha256(json.dumps(unrelated, sort_keys=True,
                                                separators=(",", ":")).encode()).hexdigest()
    summary["inputGroups"][unrelated_group] = unrelated
    summary["checks"].insert(0, {**own, "id": "python-runner",
                                 "inputGroup": unrelated_group, "inputs_digest": "0" * 64})
    tag, _ = _tag_summary(tmp_path, version, summary)
    (tmp_path / ".git" / reference["path"]).unlink()
    argv = [sys.executable, str(ROOT / "skills/ceratops-repo-lifecycle/scripts/repository_operation.py"),
            "--repo-root", str(tmp_path), "--operation", "repository.actions.pre-build-checks.check-groups.tests", "--qualification-level", "beta"]
    for _ in range(2):
        process = subprocess.run(argv, cwd=tmp_path, text=True, capture_output=True, check=False)
        assert process.returncode == 0, process.stdout + process.stderr
        result = next(item for item in json.loads(process.stdout)["results"] if item["operation"] == "repository.actions.pre-build-checks.check-groups.tests")
        assert result["check_decision"] == "reused" and result["check_baseline"]["tag"] == tag
        own = next(item for item in result["check_summary"]["checks"] if item.get("kind") == "repository-check")
        assert own["result_id"] == reference["result_id"] and own["qualificationLevel"] == level
    assert (tmp_path / "source-checks.txt").read_text() == "x"


def test_partial_build_reuse_keeps_only_referenced_input_tables():
    completion = importlib.import_module("complete_artifact_builds")

    def group(value):
        facts = {"revision": value}
        identity = hashlib.sha256(json.dumps(facts, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return identity, facts

    inputs = dict(group(value) for value in ("original", "applicable", "comparison"))
    checks = dict([group("original-check")])
    original, applicable, comparison = inputs
    check_group = next(iter(checks))
    parent = {"kind": "repository-check", "id": "stable", "status": "passed",
              "inputGroup": original, "children": [{"kind": "pytest", "id": "stable-child"}]}
    child = {"kind": "pytest", "id": "stable-child", "status": "passed",
             "inputGroup": original, "applicableInputGroup": applicable,
             "comparisonInputGroup": comparison, "checkGroup": check_group}
    summary = {"schema": "ceratops-check-summary.v1", "inputGroups": inputs,
               "checkGroups": checks, "checks": [parent, child]}
    prepared = argparse.Namespace(operation="repository.actions.pre-build-checks.check-groups.tests", commit="a" * 40)
    for revision in range(5):
        stale_input, stale_facts = group(f"changed-{revision}")
        stale_check, stale_check_facts = group(f"changed-check-{revision}")
        changed = {"schema": summary["schema"], "inputGroups": {stale_input: stale_facts},
                   "checkGroups": {stale_check: stale_check_facts}, "checks": [
                       {"kind": "repository-check", "id": "changed", "status": "passed",
                        "inputGroup": stale_input, "checkGroup": stale_check}]}
        summary = completion.compose_check_summary(
            {"sourceChecks": [], "artifactTests": []}, [summary, changed])
        original_bytes = json.dumps(summary, sort_keys=True)
        plan = reuse.CheckPlan(context={}, store=None, decision={
            "record": parent, "reason": "unchanged stable check",
            "build": {"summary": summary, "tag": f"sample/1.0.0b{revision + 1}",
                      "commit": prepared.commit, "receiptPath": "build_receipt.json"},
        })
        summary = plan.reused_result(prepared)["check_summary"]
        assert summary["inputGroups"] == inputs
        assert summary["checkGroups"] == checks
        assert summary["checks"] == [child, parent]
        assert json.dumps(plan.decision["build"]["summary"], sort_keys=True) == original_bytes


def test_git_baseline_never_hides_newer_repository_check_failure(tmp_path, monkeypatch):
    from tests.repository_lifecycle.test_completed_builds import _tag_summary

    _fixture(tmp_path)
    original = runner.execute_prepared_operation(_check(tmp_path))
    _tag_summary(tmp_path, "1.0.0b1", original["check_summary"])
    plan = reuse.decide_check_reuse(_check(tmp_path))
    inputs = plan.context
    writer = runpy.run_path(str(tmp_path / "scripts/check.py"))

    identity, path = plan.store.new_result_path()
    args = argparse.Namespace(result_file=path, result_id=identity, candidate_id=inputs["workVersion"],
                              check_id=inputs["group"], check_version=inputs["checkVersion"], repair_unaccepted_result=False)
    monkeypatch.setenv(reuse.CONTEXT_ENV, json.dumps(inputs))
    monkeypatch.chdir(tmp_path)
    assert writer["run_recorded_check"](lambda: 7, args, {}) == 7
    monkeypatch.delenv(reuse.CONTEXT_ENV)
    fresh = runner.execute_prepared_operation(_check(tmp_path))
    assert fresh["check_decision"] == "executed" and fresh["status"] == "completed"
    assert (tmp_path / "source-checks.txt").read_text() == "xx"


def test_later_success_replaces_failure_without_pinning_old_local_history(tmp_path, monkeypatch):
    from tests.repository_lifecycle.test_completed_builds import _tag_summary

    _fixture(tmp_path)
    original = runner.execute_prepared_operation(_check(tmp_path))
    _tag_summary(tmp_path, "1.0.0b1", original["check_summary"])
    (tmp_path / ".git" / original["check_result"]["path"]).unlink()
    plan = reuse.decide_check_reuse(_check(tmp_path))
    inputs = plan.context
    writer = runpy.run_path(str(tmp_path / "scripts/check.py"))
    identity, path = plan.store.new_result_path()
    args = argparse.Namespace(result_file=path, result_id=identity, candidate_id=inputs["workVersion"],
                              check_id=inputs["group"], check_version=inputs["checkVersion"], repair_unaccepted_result=False)
    monkeypatch.setenv(reuse.CONTEXT_ENV, json.dumps(inputs))
    monkeypatch.chdir(tmp_path)
    assert writer["run_recorded_check"](lambda: 7, args, {}) == 7
    monkeypatch.delenv(reuse.CONTEXT_ENV)
    lower = runner.execute_prepared_operation(_check(tmp_path, "alpha"))
    _tag_summary(tmp_path, "1.1.0a1", lower["check_summary"])
    for index in range(5):
        (tmp_path / "source.py").write_text(f"value = {index + 2}\n")
        assert runner.execute_prepared_operation(_check(tmp_path))["status"] == "completed"
    (tmp_path / "source.py").write_text("value = 1\n")
    fresh = reuse.decide_check_reuse(_check(tmp_path))
    assert path.exists()
    assert fresh.decision["decision"] == "reuse"
    assert fresh.decision["build"]["tag"] == "claims/1.1.0a1"
    assert fresh.decision["record"]["result_id"] == lower["check_result"]["result_id"]


def test_promotion_pass_is_consumed_by_a_later_package_build(tmp_path, capsys):
    commit = _fixture(tmp_path)
    assert runner.main(["--repo-root", str(tmp_path), "--operation", "repository.actions.pre-build-checks.check-groups.tests", "--commit", commit,
                        "--test-trigger", "promotion"]) == 0
    first = json.loads(capsys.readouterr().out)
    original = next(item for item in first["results"] if item["operation"] == "repository.actions.pre-build-checks.check-groups.tests")
    assert original["check_decision"] == "executed"
    record_id = original["check_result"]["result_id"]
    # Ordinary outputs are outside the explicitly declared source/check inputs.
    (tmp_path / ".git/info/exclude").write_text("source-checks.txt\nartifact-checks.txt\nwheel.bin\n")
    assert runner.main(["--repo-root", str(tmp_path), "--operation",
                        "deliverables.packages.sample.actions.build"]) == 0
    capsys.readouterr()
    assert (tmp_path / "source-checks.txt").read_text() == "x"
    assert (tmp_path / "artifact-checks.txt").read_text() == "x"
    again = runner.execute_prepared_operation(_check(tmp_path, "alpha"))
    assert again["check_decision"] == "reused"
    assert again["check_result"]["result_id"] == record_id
    assert again["check_result"]["qualificationLevel"] == "beta"


def test_unrelated_changes_keep_original_provenance_and_changed_inputs_execute(tmp_path):
    _fixture(tmp_path)
    path = tmp_path / runner.DEFAULT_CONTRACT
    contract = json.loads(path.read_text())
    tests = contract["repository"]["actions"]["pre-build-checks"]["check-groups"]["tests"]
    tests["result-reusal"]["tracked-files"].append(".ceratops/*.json")
    path.write_text(json.dumps(contract))
    assert run_git(tmp_path, "add", str(runner.DEFAULT_CONTRACT)).returncode == 0
    assert run_git(tmp_path, "commit", "-m", "Include generated results in the check glob").returncode == 0
    first = runner.execute_prepared_operation(_check(tmp_path))
    assert first["status"] == "completed", first
    (tmp_path / "README.md").write_text("unrelated\n")
    summary_path = tmp_path / ".ceratops/check_summary.json"
    summary_path.parent.mkdir(exist_ok=True)
    summary_path.write_text(json.dumps(first["check_summary"]))
    assert run_git(tmp_path, "add", ".ceratops/check_summary.json").returncode == 0
    assert run_git(tmp_path, "commit", "-m", "Record Ship check summary").returncode == 0
    after_summary = runner.execute_prepared_operation(_check(tmp_path))
    assert after_summary["check_decision"] == "reused", after_summary.get("check_reason")
    (tmp_path / "source.py").write_text("value = 2\n")
    changed = runner.execute_prepared_operation(_check(tmp_path))
    assert changed["status"] == "completed", (changed.get("message"), changed.get("diagnostic"))
    assert changed["check_decision"] == "executed"
    assert changed["check_result"]["result_id"] != first["check_result"]["result_id"]
    assert (tmp_path / "source-checks.txt").read_text() == "xx"


@pytest.mark.parametrize("report_selected", [False, True])
def test_incomplete_ownership_blocks_its_check_and_keeps_earlier_results(
    tmp_path, monkeypatch, report_selected,
):
    repo = tmp_path / "repo"
    repo.mkdir()
    _fixture(repo)
    valid = _check(repo)
    invalid = runner.replace(valid, operation=valid.operation + "-invalid",
                             check_results={"tracked-files": ["unknown/*.py"], "tracked-setup-files": ["scripts/check.py"]})
    monkeypatch.setenv("CERATOPS_TASK_TEMP_ROOT", str(tmp_path / "tmp"))
    task_reports = tmp_path / "tmp" / repo.name / repo.name
    report_path = repo / ".git/ceratops/_operation-reports/primary/promote/failures.json"
    accepted = tmp_path / "accepted.json"
    accepted.write_text("original accepted bytes")
    callbacks = Mock(wraps=runner.run_progress_command)
    monkeypatch.setattr(runner, "run_progress_command", callbacks)
    result = runner.execute_prepared_operations(
        [valid, invalid],
        report_directory=task_reports if report_selected else None,
        diagnostic_owner=(repo, "promote"),
        successful_results=[{"status": "passed", "path": str(accepted)}],
    )
    assert result["status"] == "result_invalid"
    assert "ownership" in result["results"][-1]["message"]
    assert callbacks.call_count == 1
    assert result["completed_operations"] == [valid.operation]
    assert result["pending_operations"] == [invalid.operation]
    assert str(accepted) in result["successful_result_paths"]
    assert (repo / "source-checks.txt").read_text() == "x"
    report = json.loads(report_path.read_text())
    assert result["diagnostic_output"] == str(report_path)
    assert "owner" not in report
    assert str(accepted) in report["successful_result_paths"]
    assert any("ownership" in value["message"] for value in report["failures"].values())
    assert not (task_reports / "_operation-reports").exists()
    assert accepted.read_text() == "original accepted bytes"


@pytest.mark.parametrize("report_selected", [False, True])
@pytest.mark.parametrize("broken", ["absent", "corrupt", "conflicting"])
def test_a_successful_exit_cannot_replace_missing_or_conflicting_producer_evidence(
    tmp_path, monkeypatch, broken, report_selected,
):
    repo = tmp_path / "repo"
    repo.mkdir()
    _fixture(repo)
    monkeypatch.setenv("CERATOPS_TASK_TEMP_ROOT", str(tmp_path / "tmp"))
    task_reports = tmp_path / "tmp" / repo.name / repo.name
    report_path = repo / ".git/ceratops/_operation-reports/primary/promote/failures.json"
    accepted = tmp_path / "accepted.json"
    accepted.write_text("original accepted bytes")
    stdout = "first output\n" + "complete stdout\n" * 1000 + "last output"
    stderr = "first failure\n" + "complete stderr\n" * 1000 + "last failure"
    original = runner.run_progress_command

    def execute(*args, **kwargs):
        result = original(*args, **kwargs)
        argv = args[0]
        path = pathlib.Path(argv[argv.index("--result-file") + 1])
        if broken == "absent":
            path.unlink()
        elif broken == "corrupt":
            path.write_text("{")
        else:
            value = json.loads(path.read_text())
            value["check_id"] = "another-operation"
            path.write_bytes(reuse.canonical(value))
        result.stdout = stdout
        result.stderr = stderr
        return result

    monkeypatch.setattr(runner, "run_progress_command", execute)
    result = runner.execute_prepared_operation(
        _check(repo),
        report_directory=task_reports if report_selected else None,
        diagnostic_owner=(repo, "promote"),
        successful_results=[{"status": "passed", "path": str(accepted)}],
    )
    assert result["status"] == "result_invalid"
    assert "outcome" in result["message"] or "result" in result["message"]
    assert result["failed_step"] == 1
    assert result["successful_result_paths"] == [str(accepted)]
    report = json.loads(report_path.read_text())
    assert result["diagnostic_output"] == str(report_path)
    assert "owner" not in report
    assert report["successful_result_paths"] == [str(accepted)]
    details = report["failures"]["repository.actions.pre-build-checks.check-groups.tests:1"]
    assert len(json.dumps(result)) < 5000
    assert not (task_reports / "_operation-reports").exists()
    assert details["command_output"] == {"stdout": stdout, "stderr": stderr}
    assert accepted.read_text() == "original accepted bytes"


def test_pass_survives_interruption_before_build_and_a_fresh_request_reuses_it(tmp_path, monkeypatch):
    _fixture(tmp_path)
    check = _check(tmp_path)
    original = runner.execute_prepared_operation(check)
    assert original["status"] == "completed", json.dumps(original, indent=2)
    store = reuse.CheckResultStore(tmp_path)
    record = store.current.path
    saved = record.read_bytes()
    build = runner.prepare_operations(tmp_path, [runner.OperationRequest("deliverables.packages.sample.actions.build")])[0]
    actual = runner.run_progress_command
    monkeypatch.setattr(runner, "run_progress_command", lambda *args, **kwargs: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        runner.execute_prepared_operations([_check(tmp_path), build])
    assert record.read_bytes() == saved
    monkeypatch.setattr(runner, "run_progress_command", actual)
    result = runner.execute_prepared_operations([_check(tmp_path), build])
    assert result["status"] == "completed", result
    assert result["results"][0]["check_result"]["result_id"] == original["check_result"]["result_id"]
    assert (tmp_path / "source-checks.txt").read_text() == "x"


@pytest.mark.parametrize("declaration", [
    {"tracked-files": ["../source.py"], "tracked-setup-files": ["scripts/check.py"]},
    {"tracked-files": ["source.py"], "tracked-setup-files": ["scripts/check.py"], "unknown": True},
])
def test_sdlc_refuses_unsafe_or_unconsumed_check_declarations(tmp_path, declaration):
    _fixture(tmp_path)
    path = tmp_path / ".ceratops/sdlc/sdlc.yml"
    data = json.loads(path.read_text())
    data["repository"]["actions"]["pre-build-checks"]["check-groups"]["tests"]["result-reusal"] = declaration
    path.write_text(json.dumps(data))
    with pytest.raises(runner.OperationError):
        runner.prepare_operations(tmp_path, [runner.OperationRequest("repository.actions.pre-build-checks.check-groups.tests")])


def test_saved_corruption_blocks_a_fresh_call_without_repeating_the_check(tmp_path):
    _fixture(tmp_path)
    first = runner.execute_prepared_operation(_check(tmp_path))
    assert first["status"] == "completed", first
    path = reuse.CheckResultStore(tmp_path).current.path
    data = json.loads(path.read_text())
    data["status"] = []
    path.write_bytes(reuse.canonical(data))
    before = path.read_bytes()
    assert runner.execute_prepared_operation(_check(tmp_path))["status"] == "result_invalid"
    assert (tmp_path / "source-checks.txt").read_text() == "x"
    assert path.read_bytes() == before


@pytest.mark.parametrize("entry", ["operation-batch", "build-batch"])
def test_check_reuse_is_decided_once_after_earlier_operations(tmp_path, monkeypatch, entry):
    commit = _fixture(tmp_path)
    assert runner.execute_prepared_operation(_check(tmp_path))["status"] == "completed"
    setup = runner.PreparedOperation(
        tmp_path, "repository.actions.bootstrap", "bootstrap", commit,
        (runner.PreparedStep(1, (sys.executable, "-c", "from pathlib import Path; Path('source.py').write_text('value = 3\\n')"), tmp_path),), {},
    )
    check = _check(tmp_path)
    if entry == "operation-batch":
        check = runner.replace(check, check_phase=None, check_group=None)
    collected = Mock(wraps=reuse.collect_check_inputs)
    decisions = Mock(wraps=reuse.decide_check_reuse)
    summaries = Mock(wraps=reuse.select_build_check_summaries)
    monkeypatch.setattr(reuse, "collect_check_inputs", collected)
    monkeypatch.setattr(reuse, "decide_check_reuse", decisions)
    monkeypatch.setattr(reuse, "select_build_check_summaries", summaries)
    monkeypatch.setattr(runner.sdlc_results, "select_build_check_summaries", summaries)
    for attempt, outcome in enumerate(("executed", "reused"), 1):
        result = runner.execute_prepared_operations([setup, check])
        assert result["status"] == "completed", result
        assert result["results"][-1]["check_decision"] == outcome
        assert collected.call_count == summaries.call_count == attempt
        assert sum(call.args[0].check_results is not None for call in decisions.call_args_list) == attempt
        assert summaries.call_args.kwargs["requested_check"]["group"] == check.operation
    assert (tmp_path / "source-checks.txt").read_text() == "xx"


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv is required by the declared runtime")
def test_locked_child_path_tools_and_python_match_the_actual_producer(tmp_path, monkeypatch):
    _fixture(tmp_path)
    project = tmp_path / "scripts"
    (project / "pyproject.toml").write_text('[project]\nname = "scope-probe"\nversion = "0.1.0"\nrequires-python = ">=3.12"\ndependencies = []\n')
    locked = subprocess.run(["uv", "lock", "--project", str(project)], capture_output=True, text=True, check=False)
    assert locked.returncode == 0, locked.stderr
    operation = _check(tmp_path)
    original = operation.steps[0]
    argv = ("uv", "run", "--locked", *original.argv[1:])
    declaration = {**operation.check_results,
                   "tracked-setup-files": [*operation.check_results["tracked-setup-files"], {"required": "scripts/uv.lock"}],
                   "tracked-env-variables": ["PATH"], "tracked-tools": ["uv", "python", "git"]}
    operation = runner.replace(operation, steps=(runner.replace(original, argv=argv),), check_results=declaration)
    result = runner.execute_prepared_operation(operation)
    assert result["status"] == "completed", result
    assert result["check_decision"] == "executed"
    monkeypatch.setenv("PATH", str(tmp_path / ".git/empty-path-folder") + os.pathsep + os.environ["PATH"])
    for _ in range(2):
        again = runner.execute_prepared_operation(operation)
        assert again["check_decision"] == "reused"
        assert again["check_result"] == result["check_result"]
    assert (tmp_path / "source-checks.txt").read_text() == "x"


def _path_scoped_operation(root, *, tools=None):
    _fixture(root)
    operation = _check(root)
    (root / ".git/tool.bin").write_bytes(b"declared tool")
    (root / ".git/dependency.lock").write_text("locked dependency")
    declaration = {
        **operation.check_results, "tracked-env-variables": ["PATH", "CHECK_MODE"],
        "tracked-tools": tools if tools is not None else [sys.executable, "git"],
        "tracked-setup-files": [*operation.check_results["tracked-setup-files"], {"required": ".git/dependency.lock"}],
    }
    return runner.replace(operation, check_results=declaration)


@pytest.mark.parametrize("upgrade", ["path", "git", "tool-patch", "tool-minor", "python-patch", "python-minor", "old-hash", "missing"])
def test_path_folder_change_reuses_original_pass_without_rewriting_it(tmp_path, monkeypatch, upgrade):
    operation = _path_scoped_operation(tmp_path)
    first = runner.execute_prepared_operation(operation)
    assert first["status"] == "completed", first
    reference = first["check_result"]
    path = reuse.CheckResultStore(tmp_path).current.path
    original = path.read_bytes()
    # Compare the same recorded check through the public reuse decision without
    # replacing installed runtimes or rewriting the accepted record.
    import copy

    from retain_check_results import (
        check_inputs_match_for_reuse,
        fingerprint,
        read_check_result,
    )

    old_inputs = read_check_result(path, reference["result_id"])["inputs"]
    changed_inputs = copy.deepcopy(old_inputs)
    tool = sys.executable
    old_inputs["environment"]["tools"][tool] = {"version": "3.13.4", "sha256": "a" * 64}
    changed_inputs["environment"]["tools"][tool] = {"version": "3.13.99", "sha256": "b" * 64}
    old_inputs["environment"]["tools"]["git"] = {"sha256": "a" * 64}
    changed_inputs["environment"]["tools"]["git"] = {"version": "999.0.0"}
    if upgrade == "tool-minor":
        changed_inputs["environment"]["tools"][tool]["version"] = "3.14.0"
    elif upgrade == "old-hash":
        old_inputs["environment"]["tools"][tool] = {"sha256": "a" * 64}
    elif upgrade == "missing":
        changed_inputs["environment"]["tools"][tool] = {"version": None}
    elif upgrade in {"python-patch", "python-minor"}:
        old_inputs["environment"]["runtime"] = {"python": "3.13.4"}
        changed_inputs["environment"]["runtime"] = {"python": "3.13.5" if upgrade == "python-patch" else "3.14.0"}
    old_inputs["fingerprint"] = fingerprint(old_inputs)
    changed_inputs["fingerprint"] = fingerprint(changed_inputs)
    assert check_inputs_match_for_reuse(old_inputs, changed_inputs) is (upgrade not in {"tool-minor", "python-minor", "old-hash", "missing"})
    empty = tmp_path / ".git/empty-path-folder"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty) + os.pathsep + os.environ["PATH"])

    for _ in range(2):
        result = runner.execute_prepared_operation(operation)
        assert result["status"] == "completed", result
        assert result["check_decision"] == "reused"
        assert result["check_result"] == reference
        assert path.read_bytes() == original
    assert (tmp_path / "source-checks.txt").read_text() == "x"


@pytest.mark.parametrize("tools", [[], ["git"], [sys.executable, "git", "unavailable-test-command"]])
def test_incomplete_tool_ownership_keeps_path_relevant(tmp_path, monkeypatch, tools):
    operation = _path_scoped_operation(tmp_path, tools=tools)
    first = runner.execute_prepared_operation(operation)
    assert first["status"] == "completed", first
    monkeypatch.setenv("PATH", str(tmp_path / ".git/other-folder") + os.pathsep + os.environ["PATH"])
    plan = reuse.decide_check_reuse(operation)
    assert plan is not None and plan.decision["decision"] == "execute"
    assert (tmp_path / "source-checks.txt").read_text() == "x"


@pytest.mark.parametrize("change", ["product", "check", "dependency", "tool", "variable", "arguments"])
def test_path_equivalence_does_not_hide_other_changed_inputs(tmp_path, monkeypatch, change):
    operation = _path_scoped_operation(tmp_path)
    first = runner.execute_prepared_operation(operation)
    assert first["status"] == "completed", first
    monkeypatch.setenv("PATH", str(tmp_path / ".git/other-folder") + os.pathsep + os.environ["PATH"])
    if change == "product":
        (tmp_path / "source.py").write_text("changed product")
    elif change == "check":
        with (tmp_path / "scripts/check.py").open("a") as stream:
            stream.write("\n# changed check\n")
    elif change == "dependency":
        (tmp_path / ".git/dependency.lock").write_text("changed lock")
    elif change == "tool":
        operation = runner.replace(operation, check_results={**operation.check_results, "tracked-tools": [sys.executable, "unavailable-test-command"]})
    elif change == "variable":
        monkeypatch.setenv("CHECK_MODE", "changed")
    else:
        step = operation.steps[0]
        operation = runner.replace(operation, steps=(runner.replace(step, argv=(*step.argv, "--changed")),))
    plan = reuse.decide_check_reuse(operation)
    assert plan is not None and plan.decision["decision"] == "execute"
    assert (tmp_path / "source-checks.txt").read_text() == "x"


def _committing_build(root: pathlib.Path, *, declared=True):
    """Use a convergent native producer; ignored package bytes survive interruption."""
    _fixture(root)
    producer = '''import json, os, pathlib, subprocess, sys
def git(*args):
    return subprocess.run(['git', *args], check=True, capture_output=True, text=True).stdout.strip()
def boundary(name):
    if os.environ.get('BUILD_TEST_INTERRUPT') == name:
        sys.exit(12)
artifact = pathlib.Path('wheel.bin')
if not artifact.exists():
    boundary('before-artifact')
    artifact.write_bytes(b'wheel')
    boundary('after-artifact')
    boundary('before-commit')
    git('commit', '--allow-empty', '-m', 'native package built')
    boundary('after-commit')
commit = git('rev-parse', 'HEAD')
mode = os.environ.get('BUILD_TEST_RESULT', '')
if mode == 'dirty':
    pathlib.Path('source.py').write_text('uncommitted change')
if mode == 'wrong':
    commit = 'f' * 40
if mode == 'malformed':
    commit = 'HEAD'
payload = {'schema': 'native-build-result.v1', 'status': 'OK', 'resultCommit': commit}
if mode == 'missing':
    payload.pop('resultCommit')
if mode == 'failed':
    payload['status'] = 'failed'
print('{' if mode == 'partial' else json.dumps(payload))
'''
    (root / "scripts/build.py").write_text(producer, encoding="utf-8")
    contract = root / ".ceratops/sdlc/sdlc.yml"
    data = json.loads(contract.read_text())
    build = data["deliverables"]["packages"]["sample"]["actions"]["build"]
    build["steps"] = [{"run": [sys.executable, "scripts/build.py"]}]
    if declared:
        build["result-commit-field"] = "resultCommit"
    contract.write_text(json.dumps(data))
    assert run_git(root, "add", ".").returncode == 0
    assert run_git(root, "commit", "-m", "declare native build").returncode == 0
    return run_git(root, "rev-parse", "HEAD").stdout.strip()


BUILD_OPERATION = "deliverables.packages.sample.actions.build"


def _native_build(root: pathlib.Path, capsys):
    code = runner.main(["--repo-root", str(root), "--operation", BUILD_OPERATION])
    output = capsys.readouterr()
    return code, json.loads(output.out if code == 0 else output.err)


def test_declared_build_reports_final_commit_and_repeats_without_new_effects(tmp_path, capsys):
    initial = _committing_build(tmp_path)
    code, first = _native_build(tmp_path, capsys)
    assert code == 0, first
    operation = first["results"][-1]
    final = run_git(tmp_path, "rev-parse", "HEAD").stdout.strip()
    assert operation["commit"] == initial
    assert operation["result_commit"] == final != initial
    assert operation["step_results"][-1]["result"]["resultCommit"] == final
    assert _native_build(tmp_path, capsys)[0] == 0
    assert run_git(tmp_path, "rev-parse", "HEAD").stdout.strip() == final
    assert (tmp_path / "source-checks.txt").read_text() == "x"


def test_build_reports_its_clean_final_commit(tmp_path, capsys):
    _committing_build(tmp_path)
    code, result = _native_build(tmp_path, capsys)
    assert code == 0, result
    assert result["results"][-1]["result_commit"] == run_git(tmp_path, "rev-parse", "HEAD").stdout.strip()


@pytest.mark.parametrize("declared", [False, True])
def test_commit_reporting_requires_starting_git_before_any_build_effect(tmp_path, capsys, declared):
    program = (
        "import json; from pathlib import Path; p=Path('artifact'); "
        "p.write_text('built') if not p.exists() else None; "
        "print(json.dumps({'schema':'native-build-result.v1','status':'OK','resultCommit':'a'*40}))"
    )
    build = {"requires": {"tools": []}, "steps": [{"run": [sys.executable, "-c", program]}]}
    if declared:
        build["result-commit-field"] = "resultCommit"
    document = {
        "version": 6, "kind": "ceratops-sdlc",
        "repository": {"tools": {}, "actions": {"pre-build-checks": {"check-groups": {'source': _no_op(), 'tests': _no_op()}}, }},
        "deliverables": {"packages": {"sample": {
            "root-dir": ".", "project": ".ceratops/sdlc/sdlc.yml", "build-after": [],
            "artifact": {"type": "python-wheel", "distribution": "sample",
                         "output-directory": "dist", "filename-pattern": "*.whl"},
            "actions": {"pre-build-checks": {"check-groups": {'source': _no_op(), 'tests': _no_op()}}, "build": build},
        }}},
    }
    write_sdlc_contract(tmp_path).write_text(json.dumps(document))
    for _ in range(2):
        code, result = _native_build(tmp_path, capsys)
        assert code == (1 if declared else 0), result
        assert (tmp_path / "artifact").exists() is not declared
        if declared:
            assert result["status"] == "result_invalid"
            assert "requires an existing 40-character Git HEAD" in result["message"]
            assert result["steps"] == []


@pytest.mark.parametrize("boundary", ["before-artifact", "after-artifact", "before-commit", "after-commit"])
def test_interrupted_build_uses_current_git_and_package_state_on_fresh_call(tmp_path, capsys, monkeypatch, boundary):
    _committing_build(tmp_path)
    monkeypatch.setenv("BUILD_TEST_INTERRUPT", boundary)
    code, interrupted = _native_build(tmp_path, capsys)
    assert code == 1 and interrupted["status"] == "operation_failed", interrupted
    monkeypatch.delenv("BUILD_TEST_INTERRUPT")
    code, fresh = _native_build(tmp_path, capsys)
    assert code == 0, fresh
    final = run_git(tmp_path, "rev-parse", "HEAD").stdout.strip()
    assert fresh["results"][-1]["result_commit"] == final
    assert (tmp_path / "wheel.bin").read_bytes() == b"wheel"
    assert _native_build(tmp_path, capsys)[0] == 0
    assert run_git(tmp_path, "rev-parse", "HEAD").stdout.strip() == final


@pytest.mark.parametrize("mode", ["missing", "wrong", "malformed", "failed", "partial", "dirty"])
def test_reported_commit_requires_complete_success_and_clean_matching_head(tmp_path, capsys, monkeypatch, mode):
    _committing_build(tmp_path)
    monkeypatch.setenv("BUILD_TEST_RESULT", mode)
    code, result = _native_build(tmp_path, capsys)
    assert code == 1 and result["status"] == "result_invalid", result
    assert (tmp_path / "wheel.bin").read_bytes() == b"wheel"
    assert "Do not replay" in result["message"]


def test_undeclared_build_still_rejects_head_changes_and_keeps_completed_result(tmp_path, capsys):
    _committing_build(tmp_path, declared=False)
    code, result = _native_build(tmp_path, capsys)
    assert code == 1 and result["status"] == "state_changed", result
    assert result["step_results"][-1]["result"]["resultCommit"] == run_git(tmp_path, "rev-parse", "HEAD").stdout.strip()


def test_returned_commit_must_descend_from_prepared_commit(tmp_path, monkeypatch):
    initial = _committing_build(tmp_path)
    prepared = runner.prepare_operations(tmp_path, [runner.OperationRequest(BUILD_OPERATION)])[0]
    tree = run_git(tmp_path, "rev-parse", "HEAD^{tree}").stdout.strip()
    unrelated = subprocess.run(["git", "-C", str(tmp_path), "commit-tree", tree, "-m", "unrelated root"],
                               capture_output=True, text=True, check=True).stdout.strip()
    actual = runner.run_progress_command

    def diverge(*args, **kwargs):
        result = actual(*args, **kwargs)
        assert run_git(tmp_path, "update-ref", "HEAD", unrelated).returncode == 0
        result.stdout = json.dumps({"schema": "native-build-result.v1", "status": "OK", "resultCommit": unrelated})
        return result

    monkeypatch.setattr(runner, "run_progress_command", diverge)
    result = runner.execute_prepared_operation(prepared)
    assert result["status"] == "result_invalid", result
    assert "not a descendant" in result["diagnostic"]["message"]
    assert result["commit"] == initial


@pytest.mark.parametrize("change", ["non-build", "handoff", "bad-field", "later-operation"])
def test_commit_declaration_blocks_unsafe_flow_before_effects(tmp_path, change):
    _committing_build(tmp_path)
    path = tmp_path / ".ceratops/sdlc/sdlc.yml"
    data = json.loads(path.read_text())
    actions = data["deliverables"]["packages"]["sample"]["actions"]
    if change == "non-build":
        actions["test"] = actions.pop("build")
    elif change == "handoff":
        actions["build"]["steps"] = [{"handoff": {"lifecycle": "ceratops-skill-lifecycle", "action": "deploy", "inputs": {"skill": "sample"}}}]
    elif change == "bad-field":
        actions["build"]["result-commit-field"] = "nested.commit"
    path.write_text(json.dumps(data))
    requests = [runner.OperationRequest(BUILD_OPERATION)]
    if change == "later-operation":
        requests.append(runner.OperationRequest("repository.actions.pre-build-checks.check-groups.tests"))
    with pytest.raises(runner.OperationError):
        runner.prepare_operations(tmp_path, requests)
    assert not (tmp_path / "wheel.bin").exists()


@pytest.mark.parametrize("flag", ["--validate", "--tests"])
def test_old_check_switches_are_rejected_before_any_command(tmp_path, flag):
    _fixture(tmp_path)
    with pytest.raises(SystemExit) as stopped:
        runner.main(["--repo-root", str(tmp_path), flag])
    assert stopped.value.code == 2
    assert not (tmp_path / "source-checks.txt").exists()


def test_explicit_phase_and_group_cli_requests_do_not_guess_group_kind(tmp_path, capsys):
    phase = "repository.actions.pre-build-checks"
    groups = {}
    for name in ("lint-and-unit", "another-check"):
        groups[name] = {"requires": {"tools": []}, "steps": [{"run": [
            sys.executable, "-c", "from pathlib import Path; "
            f"p=Path('{name}'); p.write_text(p.read_text()+'x' if p.exists() else 'x')",
        ]}]}
    path = write_sdlc_contract(tmp_path)
    path.write_text(json.dumps({"version": 6, "kind": "ceratops-sdlc",
                               "repository": {"tools": {}, "actions": {
                                   "pre-build-checks": {"check-groups": groups}}}}))
    one = phase + ".check-groups.lint-and-unit"
    for _ in range(2):
        assert runner.main(["--repo-root", str(tmp_path), "--operation", one]) == 0
        assert json.loads(capsys.readouterr().out)["completed_operations"] == [one]
    assert (tmp_path / "lint-and-unit").read_text() == "xx"
    assert not (tmp_path / "another-check").exists()
    assert runner.main(["--repo-root", str(tmp_path), "--operation", phase, "--operation", one]) == 0
    assert len(json.loads(capsys.readouterr().out)["completed_operations"]) == 2
    assert (tmp_path / "lint-and-unit").read_text() == "xxx"
    assert (tmp_path / "another-check").read_text() == "x"


@pytest.mark.parametrize("change", ["committed", "staged", "unstaged", "new", "deleted", "renamed",
                                   "covered-readme", "uncovered-readme", "checks-only", "scope", "unrelated-commit",
                                   "argument", "environment", "preparation", "promotion-accepted", "promotion-unbuilt",
                                   "promotion-source", "promotion-deleted", "promotion-expanded", "promotion-environment"])
def test_build_comparison_and_exact_artifact_groups(tmp_path, monkeypatch, change):
    from run_build_operations import prepare_build_operations, recorded_build

    from tests.repository_lifecycle.test_completed_builds import _worktree_build_case
    repository, options = _worktree_build_case(tmp_path)
    path = repository / runner.DEFAULT_CONTRACT
    declaration = json.loads(path.read_text())
    package = declaration["deliverables"]["packages"]["claims"]
    action = package["actions"]["build"]
    action["environment-variables"] = ["BUILD_TEST_SETTING"]
    promotion = change.startswith("promotion-")
    if promotion:
        if change != "promotion-expanded":
            package["root-dir"] = "."
        workflow = repository / ".github/workflows/check.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text("name: Check\n", encoding="utf-8")
        relative_workflow = workflow.relative_to(repository).as_posix()
        assert run_git(repository, "add", relative_workflow).returncode == 0
        assert run_git(repository, "commit", "--only", "-m", "existing workflow", "--", relative_workflow).returncode == 0
    if change == "preparation":
        (repository / "src/package.json").write_text('{"name":"other","version":"1.0.0b1"}')
        declaration["deliverables"]["packages"]["other"] = {
            "root-dir": "src", "project": "src/package.json", "build-after": [],
            "version": {"file": "src/package.json", "field": "version"},
            "artifact": {"type": "python-wheel", "distribution": "other",
                         "output-directory": "dist", "filename-pattern": "*.whl"},
            "actions": {"build": {
                "requires": {"tools": []}, "result-schema": "ceratops-builder-output",
                "parameters": ["version", "artifact_directory", "target"],
                "steps": [{"run": [sys.executable, "-c",
                    "import json,pathlib,sys; p=pathlib.Path(sys.argv[1])/('other-'+sys.argv[2]+'.whl'); p.write_bytes(b'other'); "
                    "print(json.dumps({'schema':'ceratops-builder-output','status':'passed',"
                    "'artifacts':[{'type':'python-wheel','path':p.name}],'installationArtifactPath':p.name}))",
                    "{artifact_directory}", "{version}"]}]}}}
        declaration["deliverables"]["packages"]["other"]["actions"]["post-build-checks"] = (
            declaration["deliverables"]["packages"]["claims"]["actions"]["post-build-checks"])
        assert run_git(repository, "add", "src/package.json").returncode == 0
        assert run_git(repository, "commit", "--only", "-m", "shared package metadata", "--", "src/package.json").returncode == 0
    path.write_text(json.dumps(declaration))
    assert run_git(repository, "add", ".ceratops/sdlc/sdlc.yml").returncode == 0
    assert run_git(repository, "commit", "--only", "-m", "builder environment", "--", ".ceratops/sdlc/sdlc.yml").returncode == 0
    if change != "promotion-unbuilt":
        first = runner.execute_build(repository, **options)
        assert first["status"] == "completed", first
        previous_tag = first["tag"]
    source = repository / "src/claims.py"
    if promotion:
        source_base = run_git(repository, "rev-parse", "HEAD").stdout.strip()
        package["root-dir"] = "src"
        if change == "promotion-expanded":
            assert run_git(repository, "restore", "--staged", "--worktree", "--", "unrelated.txt").returncode == 0
            package["additional-source-files"].append("unrelated.txt")
        else:
            workflow.unlink()
        contents = package["actions"]["post-build-checks"]["check-groups"]["contents"]
        contents["parameters"] = ["app_config"]
        contents["steps"][0]["run"].append("{app_config}")
        package["actions"]["pre-build-checks"] = {"check-groups": {"package": {
            "requires": {"tools": []}, "no-op": "Package prerequisites are available.",
        }}}
        path.write_text(json.dumps(declaration))
        if change == "promotion-environment":
            monkeypatch.setenv("BUILD_TEST_SETTING", "different local setting")
        if change == "promotion-source":
            source.write_text("VALUE = 'changed'\n")
        if change == "promotion-deleted":
            source.unlink()

        request = options["requests"][0]
        check = "deliverables.packages.claims.actions.post-build-checks.check-groups.contents"
        package_check = "deliverables.packages.claims.actions.pre-build-checks.check-groups.package"
        repository_check = "repository.actions.pre-build-checks.check-groups.source"
        decisions: dict[str, dict[str, Any]] = {}
        comparison = {"qualification_level": "beta", "source_base": source_base,
                      "optional_builds": [request.operation], "build_decisions": decisions}
        if change in {"promotion-accepted", "promotion-unbuilt"}:
            prepared = prepare_build_operations(repository, [request], **comparison)
            assert [item.operation for item in prepared] == [repository_check]
            assert decisions[request.operation]["needed"] is False
            explicit = prepare_build_operations(repository, [request], validation_operations=[package_check], **comparison)
            assert {item.operation for item in explicit} == {repository_check, package_check}
            with pytest.raises(runner.OperationError, match="missing app_config"):
                prepare_build_operations(repository, [request], validation_operations=[check], **comparison)
        else:
            with pytest.raises(runner.OperationError, match="missing app_config"):
                prepare_build_operations(repository, [request], **comparison)
            assert decisions[request.operation]["needed"] is True
            if change == "promotion-environment":
                assert any("commandsAndSettings.environment" in reason for reason in decisions[request.operation]["reasons"])
            supplied = runner.OperationRequest(request.operation, request.parameters,
                                               parameters_if_declared={"app_config": "native-config.json"})
            prepared = prepare_build_operations(repository, [supplied], **comparison)
            assert {item.operation for item in prepared} == {request.operation, repository_check, package_check, check}
        assert (repository / ".build-count").exists() is (change != "promotion-unbuilt")
        if change != "promotion-unbuilt":
            assert (repository / ".build-count").read_text() == "x"
            assert run_git(repository, "rev-parse", "--verify", f"refs/tags/{previous_tag}").returncode == 0
        return
    if change == "preparation":
        target = options["requests"][0].parameters["target"]
        result = runner.execute_build(repository, [
            *options["requests"], runner.OperationRequest("deliverables.packages.other.actions.build",
                {"version": "1.0.0b2", "target": target})], qualification_level="beta")
        assert result["status"] == "completed", json.dumps(result)
        claims = next(item for item in result["results"] if item["operation"] == options["requests"][0].operation)
        assert claims.get("build_decision", "built") == "built"
        assert (repository / ".build-count").read_text() == "xx"
        assert json.loads((repository / "src/package.json").read_text())["version"] == "1.0.0b2"
        return
    if change in {"committed", "staged", "unstaged"}:
        source.write_text("VALUE = 'changed'\n")
        if change != "unstaged":
            assert run_git(repository, "add", "src/claims.py").returncode == 0
        if change == "committed":
            assert run_git(repository, "commit", "--only", "-m", "changed source", "--", "src/claims.py").returncode == 0
    elif change == "new":
        (repository / "src/new.py").write_text("NEW = 1\n")
    elif change == "deleted":
        source.unlink()
    elif change == "renamed":
        source.rename(source.with_name("renamed.py"))
    elif change == "covered-readme":
        (repository / "src/README.md").write_text("included in the package")
    elif change == "uncovered-readme":
        (repository / "README.md").write_text("outside the package source")
    elif change == "checks-only":
        declaration["deliverables"]["packages"]["claims"]["actions"]["post-build-checks"]["check-groups"]["contents"]["steps"][0]["run"][-1] = "print('different check')"
        path.write_text(json.dumps(declaration))
    elif change == "scope":
        declaration["deliverables"]["packages"]["claims"].setdefault("additional-source-files", []).append("future/*.py")
        path.write_text(json.dumps(declaration))
    elif change == "unrelated-commit":
        assert run_git(repository, "commit", "--allow-empty", "-m", "unrelated work").returncode == 0
    elif change == "argument":
        action["steps"][0]["run"].append("--different-package-option")
        path.write_text(json.dumps(declaration))
    elif change == "environment":
        monkeypatch.setenv("BUILD_TEST_SETTING", "")
    prepared = prepare_build_operations(repository, options["requests"], qualification_level="beta")
    item = next(value for value in prepared if value.category == "build")
    decision = recorded_build(item, {})
    unchanged = change in {"uncovered-readme", "checks-only", "unrelated-commit"}
    assert bool(decision["result"]) is unchanged, decision
    if unchanged:
        assert decision["result"]["build_tag"] == previous_tag
        assert not decision["rebuild_reasons"]
    else:
        assert decision["rebuild_reasons"]
        assert decision["previous_receipt"]["tag"] == previous_tag
    assert (repository / ".build-count").read_text() == "x"
