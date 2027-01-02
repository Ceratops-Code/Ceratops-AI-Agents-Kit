from __future__ import annotations

import importlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tomllib
from typing import Any
from unittest.mock import Mock

import pytest
import yaml

from tests.repository_lifecycle.support import (
    REPOSITORY_LIFECYCLE_SCRIPTS,
    REPOSITORY_LIFECYCLE_SOURCE,
    run_operation_cli,
)
from tests.repository_lifecycle.test_compatibility import _write_current_sdlc
from tests.support.processes import (
    COMPATIBILITY_ENGINE,
    run_compatibility_engine,
)
from tests.support.repositories import prepare_linked_worktree, run_repository_ci_checks


def test_release_uses_check_results(tmp_path: pathlib.Path) -> None:
    from github_contract_engine.collectors.repository import stale_release_candidates

    root = pathlib.Path(__file__).resolve().parents[2]
    workflow = yaml.safe_load((root / ".github/workflows/release.yml").read_text(encoding="utf-8"))
    checks = workflow["jobs"]["release-checks"]
    publish = workflow["jobs"]["publish"]
    assert workflow["permissions"] == {"contents": "read"}
    assert publish["needs"] == "release-checks" and "if" not in publish
    assert publish["permissions"] == {"contents": "write"}
    publish_step, attestation_step = publish["steps"][-2:]
    assert "if" not in attestation_step and "continue-on-error" not in attestation_step
    assert attestation_step["env"]["GH_REPO"] == "${{ github.repository }}"
    assert attestation_step["env"]["RELEASE_VERSION"] == "${{ inputs.version }}"
    upload = checks["steps"][-1]["with"]
    assert upload["path"] == ".ceratops/check_summary.json"
    assert publish["steps"][0]["with"]["name"] == upload["name"]
    assert upload["retention-days"] == 7

    contracts = root / "skills/ceratops-repo-lifecycle/references/contracts"
    contract = json.loads((contracts / "github-repo-deterministic-contract.json").read_text(encoding="utf-8"))
    release_report_settings = next(
        check["collection"] for check in contract["checks"] if check["id"] == "stale_state.releases"
    )
    summary_asset = {"name": "check_summary.json", "state": "uploaded"}
    releases = [
        {"tag_name": "older-summary", "prerelease": True, "published_at": "1999-01-01T00:00:00Z", "assets": [summary_asset]},
        {"tag_name": "newest-summary", "prerelease": True, "published_at": "2000-01-01T00:00:00Z", "assets": [summary_asset]},
        {"tag_name": "newer-without-summary", "prerelease": True, "published_at": "2001-01-01T00:00:00Z"},
        {"tag_name": "draft-with-summary", "draft": True, "created_at": "2002-01-01T00:00:00Z", "assets": [summary_asset]},
    ]
    tags = [{"name": release["tag_name"]} for release in releases]
    assert [release["tag_name"] for release in stale_release_candidates(releases, tags, release_report_settings)] == [
        "older-summary", "newest-summary", "newer-without-summary", "draft-with-summary",
    ]

    bash = "bash"
    if sys.platform == "win32":
        git_exec_path = subprocess.check_output(["git", "--exec-path"], text=True).strip()
        bash = str(pathlib.Path(git_exec_path).parents[2] / "bin/bash.exe")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        """#!/usr/bin/env bash
set -e
case "$1 $2" in
  "api repos/fixture/repo/git/matching-refs/tags/v1.2.3")
    if [[ -f tag ]]; then cat tag; fi ;;
  "api repos/fixture/repo/commits/refs/tags/v1.2.3")
    cat tag ;;
  "api --paginate")
    if [[ -f release ]]; then
      digest=missing
      if [[ -f asset ]]; then digest=$(sha256sum asset); digest="sha256:${digest%% *}"; fi
      printf '%s\\t%s\\t%s\\t%s\\n' "$(cat release)" "$RELEASE_SOURCE" "$digest" "https://example.invalid/release"
    fi ;;
  "api repos/fixture/repo/git/refs")
    [[ "$4" == ref=refs/tags/v1.2.3 && "$6" == sha="$RELEASE_SOURCE" ]]
    if [[ "$INTERRUPT" == before-tag ]]; then exit 73; fi
    echo "$RELEASE_SOURCE" > tag
    echo tag >> effects
    if [[ "$INTERRUPT" == after-tag ]]; then exit 73; fi ;;
  "release create")
    [[ "$3" == v1.2.3 && "$4" == .ceratops/check_summary.json && "$6" == "$RELEASE_SOURCE" ]]
    echo true > release
    echo draft >> effects
    if [[ "$INTERRUPT" == after-draft ]]; then exit 73; fi
    cp "$4" asset
    echo upload >> effects
    if [[ "$INTERRUPT" == after-upload ]]; then exit 73; fi
    echo false > release
    echo publish >> effects
    if [[ "$INTERRUPT" == after-publish ]]; then exit 73; fi ;;
  "release upload")
    [[ "$3" == v1.2.3 && "$4" == .ceratops/check_summary.json && "$(cat release)" == true ]]
    cp "$4" asset
    echo upload >> effects ;;
  "release edit")
    [[ "$3" == v1.2.3 && "$4" == --draft=false && -f asset ]]
    echo false > release
    echo publish >> effects ;;
  "release verify")
    [[ "$3" == v1.2.3 && "$4" == --repo && "$5" == fixture/repo && "$(cat release)" == false && -f asset ]]
    if [[ "$INTERRUPT" == bad-attestation ]]; then exit 74; fi ;;
  *) printf 'Unexpected gh command: %s\\n' "$*" >&2; exit 1 ;;
esac
""",
        encoding="utf-8", newline="\n",
    )
    gh.chmod(0o755)
    command = [bash, "--noprofile", "--norc", "-e", "-o", "pipefail", "-s"]
    script = 'export PATH="$PWD/../bin:/usr/bin:$PATH"\n' + publish_step["run"]
    attestation = 'export PATH="$PWD/../bin:/usr/bin:$PATH"\n' + attestation_step["run"]
    source = "a" * 40
    summary = b'{"checks":[{"status":"passed"}]}\n'
    environment = {**os.environ, "GH_REPO": "fixture/repo", "RELEASE_SOURCE": source,
                   "RELEASE_VERSION": "1.2.3", "BASH_ENV": ""}
    for interruption in ("before-tag", "after-tag", "after-draft", "after-upload", "after-publish", "conflicting-tag"):
        directory = tmp_path / interruption
        summary_path = directory / upload["path"]
        summary_path.parent.mkdir(parents=True)
        summary_path.write_bytes(summary)
        if interruption == "conflicting-tag":
            (directory / "tag").write_text("b" * 40 + "\n", encoding="utf-8")
        attempt = subprocess.run(command, cwd=directory, env={**environment, "INTERRUPT": interruption},
                                 input=script, text=True, capture_output=True, check=False)
        if interruption == "conflicting-tag":
            assert attempt.returncode == 1 and "already points to a different" in attempt.stdout
            assert not (directory / "effects").exists()
            continue
        assert attempt.returncode == 73, attempt.stdout + attempt.stderr
        for _ in range(2):
            attempt = subprocess.run(command, cwd=directory, env={**environment, "INTERRUPT": ""},
                                     input=script, text=True, capture_output=True, check=False)
            assert attempt.returncode == 0, attempt.stdout + attempt.stderr
            for failure, expected in (("bad-attestation", 74), ("", 0)):
                checked = subprocess.run(command, cwd=directory, env={**environment, "INTERRUPT": failure},
                                         input=attestation, text=True, capture_output=True, check=False)
                assert checked.returncode == expected, checked.stdout + checked.stderr
            assert (directory / "asset").read_bytes() == summary
            assert (directory / "tag").read_text(encoding="utf-8").strip() == source
            assert (directory / "release").read_text(encoding="utf-8").strip() == "false"
            assert (directory / "effects").read_text(encoding="utf-8").splitlines() == [
                "tag", "draft", "upload", "publish",
            ]


@pytest.mark.parametrize("scenario,passes", [
    ("isolated", True), ("escaped-newline", True), ("old-node", False), ("old-npm", False),
    ("missing", False), ("later-setup", False), ("node-reset", False),
    ("conditional", False), ("matrix", True), ("unknown-matrix", False),
    ("malformed", False), ("range", False), ("other-publisher", False),
    ("guarded-install", False), ("same-line", True), ("malformed-job", False),
    ("shell-conditional-downgrade", False), ("shell-multiline-upgrade", False),
    ("shell-conditional-restored", True),
    ("interrupted-read", True),
])
def test_npm_runtime_contract_uses_each_publishing_environment(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, scenario: str, passes: bool,
) -> None:
    """Exercise collector output through the contract's actual version assertions."""
    monkeypatch.syspath_prepend(str(REPOSITORY_LIFECYCLE_SCRIPTS))
    collector = importlib.import_module("github_contract_engine.collectors.local_repository")
    comparison = importlib.import_module("github_contract_engine.compare_states")
    steps: list[dict[str, Any]] = [
        {"uses": "actions/setup-node@v6", "with": {"node-version": "22.14.0"}},
        {"run": "npm install --global npm@11.5.1"},
        {"run": "npm ci\nnpm publish --provenance"},
        {"uses": "actions/setup-node@v6", "with": {"node-version": "20"}},
        {"run": "npm install --global npm@9"},
    ]
    old_steps = [
        {"uses": "actions/setup-node@v6", "with": {"node-version": "18"}},
        {"run": "npm install -g npm@9\nnpm test"},
    ]
    jobs: dict[str, Any] = {"test": {"steps": old_steps}, "release": {"steps": steps}}
    if scenario == "old-node":
        steps[0]["with"]["node-version"] = "20"
    elif scenario == "old-npm":
        steps[1]["run"] = "npm install -g npm@10"
    elif scenario == "missing":
        del steps[:2]
    elif scenario == "later-setup":
        steps[:] = [steps[2], *steps[:2]]
    elif scenario == "node-reset":
        steps.insert(2, {"uses": "actions/setup-node@v6", "with": {"node-version": "24"}})
    elif scenario == "conditional":
        steps[1]["if"] = "${{ inputs.upgrade }}"
    elif scenario in ("matrix", "unknown-matrix"):
        steps[0]["with"]["node-version"] = "${{ matrix.node }}"
        jobs["release"]["strategy"] = {"matrix": {"node": ["22.14.0", "24"]}} if scenario == "matrix" else None
    elif scenario == "range":
        steps[0]["with"]["node-version"] = "22.14.0 || 20"
    elif scenario == "other-publisher":
        jobs["unresolved"] = {"steps": [{"run": "npm publish"}]}
    elif scenario == "guarded-install":
        steps[1]["run"] = "false && npm install -g npm@11.5.1; npm publish"
    elif scenario == "same-line":
        steps[1]["run"] = "npm install -g npm@11.5.1 && npm publish"
    elif scenario in ("shell-conditional-downgrade", "shell-conditional-restored"):
        steps.insert(2, {"run": "if true; then npm install -g npm@9; fi"})
        if scenario == "shell-conditional-restored":
            steps.insert(3, {"run": "npm install -g npm@11.5.1"})
    elif scenario == "shell-multiline-upgrade":
        steps[1]["run"] = "if false; then\n  npm install -g npm@11.5.1\nfi"
    elif scenario == "malformed-job":
        jobs["unresolved"] = {"steps": {"run": "npm publish"}}
    workflows = tmp_path / ".github/workflows"
    workflows.mkdir(parents=True)
    path = workflows / "publish.yml"
    source = json.dumps({"jobs": jobs}) if scenario == "escaped-newline" else yaml.safe_dump({"jobs": jobs})
    path.write_text("jobs: [\nnpm publish" if scenario == "malformed" else source, encoding="utf-8")
    original = path.read_bytes()
    contract = json.loads((REPOSITORY_LIFECYCLE_SOURCE / "references/contracts/artifact-deterministic-contract.json").read_text(encoding="utf-8"))
    rule = next(item for item in contract["checks"] if item["id"] == "npm.trusted_publishing_and_provenance")
    outcomes = []
    for _ in range(2):
        if scenario == "interrupted-read":
            def interrupt_parse(_text: str) -> None:
                raise KeyboardInterrupt

            with monkeypatch.context() as interrupted:
                interrupted.setattr(collector.yaml, "safe_load", interrupt_parse)
                with pytest.raises(KeyboardInterrupt):
                    collector.collect_local_repository(str(tmp_path), [])
        local = collector.collect_local_repository(str(tmp_path), [])
        if scenario in ("malformed", "malformed-job"):
            assert any(item.get("reason") for item in local["workflows"]["npm_publishing"]["environments"])
        outcomes.append([
            comparison.OPERATORS[item["operator"]](
                comparison.pointer_get({"artifact": {"workflows": local["workflows"]}}, item["path"]),
                comparison.pointer_get(rule, item["desired_path"]),
            ) for item in rule["assertions"] if item["operator"] == "all_versions_gte"
        ])
    assert outcomes[0] == outcomes[1]
    assert all(outcomes[0]) is passes
    assert path.read_bytes() == original


def test_android_coverage_requires_declared_gradle_checks_in_any_group(
    tmp_path: pathlib.Path,
) -> None:
    repo = tmp_path / "android-compatible"
    repo.mkdir()
    prepare_linked_worktree(repo)
    (repo / "README.md").write_text(
        "# Android compatible\n", encoding="utf-8", newline="\n"
    )
    _write_current_sdlc(repo)
    applied = run_compatibility_engine(
        REPOSITORY_LIFECYCLE_SCRIPTS,
        "apply",
        "--target-repo-root",
        str(repo),
    )
    assert applied.returncode == 0, applied.stdout + applied.stderr

    manifest = repo / "app/src/main/AndroidManifest.xml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("<manifest />\n", encoding="utf-8", newline="\n")
    entrypoint = repo / "scripts/android-validation.py"
    entrypoint.write_text("# Repository-owned Gradle entrypoint.\n", encoding="utf-8")
    compatibility = importlib.import_module(
        "ceratops_repo_compatibility_engine.validate_ceratops_compatibility"
    )
    missing = compatibility.validate_ceratops_compatibility(repo)
    assert missing["valid"] is False
    assert any("coverage android-gradle requires" in error for error in missing["errors"])

    sdlc_path = repo / ".ceratops/sdlc/sdlc.yml"
    sdlc = yaml.safe_load(sdlc_path.read_text(encoding="utf-8"))
    workflow = repo / ".github/workflows/validate.yml"
    workflow.write_text(workflow.read_text(encoding="utf-8").replace(
        "      - name: Upload validation evidence",
        "      - run: " + "python scripts/android-validation.py" + "\n" + "      - name: Upload validation evidence",
        1,
    ), encoding="utf-8")
    sdlc["repository"]["tools"].update(
        {
            "jdk": {"executable": "java"},
            "android-sdk": {"executable": "sdkmanager"},
        }
    )
    android_operation = {
        "requires": {"tools": ["jdk", "android-sdk"]},
        "validation-tools": ["android-lint", "android-build"],
        "steps": [{"run": ["python", "scripts/android-validation.py"]}],
    }
    groups = sdlc["repository"]["actions"]["pre-build-checks"]["check-groups"]
    groups["android-tests"] = android_operation
    sdlc_path.write_text(
        yaml.safe_dump(sdlc, sort_keys=False), encoding="utf-8", newline="\n"
    )
    # The declared capabilities identify the checks; a repository's group name
    # does not classify its command as tests or scans.
    named_tests = compatibility.validate_ceratops_compatibility(repo)
    assert named_tests["valid"] is True, named_tests["errors"]

    validate = groups["android-source"] = groups.pop("android-tests")
    sdlc_path.write_text(
        yaml.safe_dump(sdlc, sort_keys=False), encoding="utf-8", newline="\n"
    )
    assert compatibility.validate_ceratops_compatibility(repo)["valid"] is True

    validate["validation-tools"] = ["android-build"]
    sdlc_path.write_text(
        yaml.safe_dump(sdlc, sort_keys=False), encoding="utf-8", newline="\n"
    )
    lint_missing = compatibility.validate_ceratops_compatibility(repo)
    assert lint_missing["valid"] is False
    assert any("android-lint" in error for error in lint_missing["errors"])


@pytest.mark.parametrize(
    (
        "coverage_id",
        "marker_path",
        "required_capabilities",
        "required_prerequisites",
    ),
    [
        ("go-module", "project/go.mod", ["go-vet"], ["go"]),
        (
            "rust-cargo",
            "project/Cargo.toml",
            ["rustfmt-check", "rust-clippy"],
            ["rustfmt", "clippy"],
        ),
        ("dotnet", "project/app.csproj", ["dotnet-format-check"], ["dotnet-sdk"]),
        ("dotnet", "project/app.fsproj", ["dotnet-format-check"], ["dotnet-sdk"]),
        ("dotnet", "project/app.vbproj", ["dotnet-format-check"], ["dotnet-sdk"]),
        ("shell", "project/check.sh", ["shellcheck"], ["shellcheck"]),
    ],
)
def test_ecosystem_coverage_requires_declared_repository_checks(
    tmp_path: pathlib.Path,
    coverage_id: str,
    marker_path: str,
    required_capabilities: list[str],
    required_prerequisites: list[str],
) -> None:
    repo = tmp_path / f"{coverage_id}-compatible"
    repo.mkdir()
    prepare_linked_worktree(repo)
    (repo / "README.md").write_text(
        f"# {coverage_id} compatible\n", encoding="utf-8", newline="\n"
    )
    _write_current_sdlc(repo)
    applied = run_compatibility_engine(
        REPOSITORY_LIFECYCLE_SCRIPTS,
        "apply",
        "--target-repo-root",
        str(repo),
    )
    assert applied.returncode == 0, applied.stdout + applied.stderr

    marker = repo / marker_path
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("# ecosystem marker\n", encoding="utf-8", newline="\n")
    compatibility = importlib.import_module(
        "ceratops_repo_compatibility_engine.validate_ceratops_compatibility"
    )
    missing = compatibility.validate_ceratops_compatibility(repo)
    assert missing["valid"] is False
    assert any(
        f"coverage {coverage_id} requires" in error for error in missing["errors"]
    )

    entrypoint = repo / "scripts" / f"{coverage_id}-check.py"
    entrypoint.write_text("# Repository-owned check entrypoint.\n", encoding="utf-8")
    sdlc_path = repo / ".ceratops/sdlc/sdlc.yml"
    sdlc = yaml.safe_load(sdlc_path.read_text(encoding="utf-8"))
    workflow = repo / ".github/workflows/validate.yml"
    workflow.write_text(workflow.read_text(encoding="utf-8").replace(
        "      - name: Upload validation evidence",
        "      - run: " + f"python scripts/{coverage_id}-check.py" + "\n" + "      - name: Upload validation evidence",
        1,
    ), encoding="utf-8")
    sdlc["repository"]["tools"].update(
        {
            prerequisite: {"executable": prerequisite}
            for prerequisite in required_prerequisites
        }
    )
    groups = sdlc["repository"]["actions"]["pre-build-checks"]["check-groups"]
    check_operation = {
        "requires": {"tools": required_prerequisites},
        "validation-tools": required_capabilities,
        "steps": [{"run": ["python", f"scripts/{coverage_id}-check.py"]}],
    }
    if coverage_id == "shell":
        check_operation["steps"] = [{"run": ["shellcheck", "--severity=error", "--", marker_path]}]
        workflow.write_text(workflow.read_text(encoding="utf-8").replace(
            f"python scripts/{coverage_id}-check.py",
            f"shellcheck --severity=error -- {marker_path}",
        ), encoding="utf-8")
        check_operation["result-reusal"] = {
            "tracked-files": ["**/*.sh"],
            "tracked-setup-files": [".ceratops/sdlc/sdlc.yml"],
        }
    groups["ecosystem-source"] = check_operation
    sdlc_path.write_text(
        yaml.safe_dump(sdlc, sort_keys=False), encoding="utf-8", newline="\n"
    )
    assert compatibility.validate_ceratops_compatibility(repo)["valid"] is True

    missing_capability = required_capabilities[-1]
    check_operation["validation-tools"] = (
        required_capabilities[:-1] or ["unrelated-check"]
    )
    sdlc_path.write_text(
        yaml.safe_dump(sdlc, sort_keys=False), encoding="utf-8", newline="\n"
    )
    incomplete = compatibility.validate_ceratops_compatibility(repo)
    assert incomplete["valid"] is False
    assert any(missing_capability in error for error in incomplete["errors"])


def test_native_cpp_solutions_do_not_require_dotnet_checks(tmp_path: pathlib.Path) -> None:
    """A solution container alone says nothing about its project language."""
    native = tmp_path / "native"
    native.mkdir()
    (native / "app.sln").write_text(
        'Project("{8BC9CEB8-8B4A-11D0-8D11-00A0C91BC942}") = "app", "app.vcxproj", "{id}"\n',
        encoding="utf-8",
    )
    (native / "app.vcxproj").write_text("<Project />\n", encoding="utf-8")
    compatibility = importlib.import_module(
        "ceratops_repo_compatibility_engine.validate_ceratops_compatibility"
    )
    contracts = importlib.import_module(
        "ceratops_repo_compatibility_engine.repository_validation_contract"
    )
    sdlc = {"version": 6, "repository": {"tools": {}, "actions": {}}}
    for _ in range(2):
        assert compatibility._validation_coverage_errors(
            native, sdlc, contracts.load_validation_contract()
        ) == []
    (native / "managed.csproj").write_text("<Project />\n", encoding="utf-8")
    assert any("coverage dotnet" in error for error in compatibility._validation_coverage_errors(
        native, sdlc, contracts.load_validation_contract()
    ))


def _ruff_tools() -> Any:
    return importlib.import_module("ceratops_repo_compatibility_engine.python_tool_configuration")


@pytest.mark.parametrize("encoding", ["windows-1252", "iso-8859-1", "utf-8"])
def test_repository_scan_reads_declared_html_without_weakening_code_reads(
    tmp_path: pathlib.Path, encoding: str,
) -> None:
    collector = importlib.import_module("github_contract_engine.collectors.local_repository")
    copyright_text = chr(0xA9) + " Original authors"
    html = f'<html><meta http-equiv="Content-Type" content="text/html; charset={encoding}">\n{copyright_text}</html>'
    (tmp_path / "README.html").write_bytes(html.encode(encoding))
    (tmp_path / "broken.py").write_bytes(b"# invalid UTF-8: \xff\n")
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    for _ in range(2):
        result = collector.scan_local(str(tmp_path))
        assert copyright_text in result["texts"]["README.html"]
        assert "broken.py" not in result["texts"]
        assert len(result["errors"]) == 1 and result["errors"][0].startswith("broken.py:")
        assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_shell_compatibility_declares_its_generated_check_and_repeats(tmp_path: pathlib.Path) -> None:
    """A fresh shell repository gets a runnable command and matching SDLC setup."""
    repo = tmp_path / "shell-repo"
    repo.mkdir()
    prepare_linked_worktree(repo)
    (repo / "README.md").write_text("# Shell repository\n", encoding="utf-8")
    (repo / "build.sh").write_text("#!/bin/sh\necho OK\n", encoding="utf-8")
    for _ in range(2):
        result = run_compatibility_engine(
            REPOSITORY_LIFECYCLE_SCRIPTS, "apply", "--target-repo-root", str(repo)
        )
        assert result.returncode == 0, result.stdout + result.stderr
        sdlc = yaml.safe_load((repo / ".ceratops/sdlc/sdlc.yml").read_text(encoding="utf-8"))
        check = sdlc["repository"]["actions"]["pre-build-checks"]["check-groups"]["source-shellcheck"]
        assert check["validation-tools"] == ["shellcheck"]
        assert "shellcheck" in check["requires"]["tools"]
        generator = importlib.import_module(
            "ceratops_repo_compatibility_engine.generate_repository_checks"
        )
        shell = next(item for item in generator.contract_checks(repo) if item["id"] == "shellcheck")
        assert check["steps"][0]["run"] == shell["command"] == ["shellcheck", "--severity=error", "--", "build.sh"]
        assert check["result-reusal"].get("command-reports-results", False) is False
    workflow = repo / ".github/workflows/validate.yml"
    current = workflow.read_text()
    generated_workflow = yaml.safe_load(current)
    assert generated_workflow["name"] == "Validate"
    assert generated_workflow["jobs"]["repository-checks"]["name"] == "validate-repository"
    source_job = generated_workflow["jobs"]["release-source"]
    assert source_job["name"] == "validate-release-source"
    assert "needs" not in generated_workflow["jobs"]["repository-checks"]
    assert set(generated_workflow.get("on", generated_workflow.get(True))) == {"pull_request"}
    collector = importlib.import_module("github_contract_engine.collectors.repository")
    path_in_repo = ".github/workflows/validate.yml"
    result_policy = collector.assess_workflow_triggers({path_in_repo: current}, "example/project", "main")
    assert result_policy["combined_jobs"] and not any(result_policy[key] for key in ("push", "bot_jobs", "unknown"))
    kit_workflow = (REPOSITORY_LIFECYCLE_SOURCE.parents[1] / path_in_repo).read_text(encoding="utf-8")
    kit_policy = collector.assess_workflow_triggers({path_in_repo: kit_workflow}, "example/project", "main")
    assert kit_policy["full_check_jobs"] and not any(kit_policy[key] for key in ("push", "bot_jobs", "ineligible_ci", "unknown"))
    version = generator.load_compatibility_contract()["dependency_maintenance"]["renovate_version"]
    # Setup refreshes native CI checks even when the repository changes other
    # steps outside the generated command block.
    custom = "      - name: Repository custom check\n        run: echo custom\n"
    # Refresh an older generated workflow, including its former unguarded job.
    old = current.replace("on:\n", "on:\n  push:\n", 1)
    old = old[:old.index("  release-source:")] + old[old.index("  repository-checks:"):]
    old = old.replace("name: Validate", "name: Repository checks").replace("  repository-checks:", "  repo-check:")
    old = old.replace("branches: [main]", "branches: [main, integ]").replace("name: validate-repository", "name: old")
    start = old.index("    if: >-")
    old = old[:start] + old[old.index("    runs-on:", start):]
    old = old.replace("    steps:\n", "    steps:\n      - name: Check pull request source for main\n"
                      "        env: {PR_HEAD_BRANCH: old, PR_HEAD_REPO: old, PR_BASE_REPO: old}\n"
                      "        run: echo formerly owned source check\n", 1)
    workflow.write_text(old.replace("renovate@" + version, "renovate@1.0.0") + custom)
    for _ in range(2):
        result = run_compatibility_engine(REPOSITORY_LIFECYCLE_SCRIPTS, "apply", "--target-repo-root", str(repo))
        assert result.returncode == 0, result.stdout + result.stderr
        updated = workflow.read_text()
        refreshed_jobs = yaml.safe_load(updated)["jobs"]
        assert yaml.safe_load(updated)["name"] == "Validate"
        assert "repo-check" not in refreshed_jobs
        assert refreshed_jobs["repository-checks"]["name"] == "validate-repository"
        assert refreshed_jobs["release-source"] == source_job
        assert yaml.safe_load(updated)[True]["pull_request"]["branches"] == ["main"]
        assert not any(step.get("name") == "Check pull request source for main" for step in
                       yaml.safe_load(updated)["jobs"]["repository-checks"]["steps"])
        assessment = collector.assess_workflow_triggers({path_in_repo: updated}, "example/project", "main")
        assert assessment == result_policy
        steps = yaml.safe_load(updated)["jobs"]["repository-checks"]["steps"]
        native = [step for step in steps if step.get("name") == "Check Renovate configuration"]
        assert len(native) == 1 and "renovate@" + version in native[0]["run"]
        assert json.loads(native[0]["env"]["CERATOPS_RENOVATE_SCHEDULE"]) == ["at any time"]
        assert updated.endswith(custom)

    # A dependency-only refresh upgrades existing CI without disturbing other jobs.
    workflow.write_text(updated.replace('["at any time"]', '["on monday"]'), encoding="utf-8")
    refreshed_policy = generator.repository_workflow(repo, [], markdown_files={}, sdlc=sdlc, dependency_policy_only=True)
    assert refreshed_policy is not None and refreshed_policy.replace("\r\n", "\n") == updated
    workflow.write_bytes(refreshed_policy.encode())
    assert generator.repository_workflow(repo, [], markdown_files={}, sdlc=sdlc, dependency_policy_only=True) is None
    # Reject missing, restricted and per-package overrides before npm runs.
    bash = (pathlib.Path(shutil.which("git") or "git").resolve().parents[1] / "bin/bash.exe"
            if os.name == "nt" else pathlib.Path(shutil.which("bash") or "bash"))
    config_path = repo / "renovate.json"
    for bad in ({}, {"schedule": ["on monday"]}, {"schedule": ["at any time"], "packageRules": [{"schedule": ["every weekend"]}]}):
        config_path.write_text(json.dumps(bad), encoding="utf-8")
        rejected = subprocess.run([str(bash), "--noprofile", "--norc", "-c", native[0]["run"]], cwd=repo,
                                  env={**os.environ, **native[0]["env"], "GITHUB_REPOSITORY": "example/project"},
                                  capture_output=True, text=True, check=False)
        assert rejected.returncode and "requires Renovate schedule" in rejected.stderr, rejected.stderr
    config_path.unlink()

    # Each native CI step reads a relative file in its declared directory. The
    # final command omits cwd and must return to the repository root.
    directories = ("nested tools", "package # two", ".")
    command_steps = []
    for index, directory in enumerate(directories):
        target = repo / directory
        target.mkdir(exist_ok=True)
        expected = f"directory-{index}"
        (target / "input.txt").write_text(expected, encoding="utf-8")
        command: dict[str, object] = {"run": [
            pathlib.Path(sys.executable).as_posix(), "-c",
            "from pathlib import Path; "
            f"assert Path('input.txt').read_text() == {expected!r}; print({expected!r})",
        ]}
        if directory != ".":
            command["cwd"] = directory
        command_steps.append(command)
    sdlc["repository"]["actions"]["pre-build-checks"]["check-groups"] = {
        "working-directories": {"validation-tools": ["shellcheck"], "steps": command_steps},
        "product-suite": {"steps": [{"run": ["python", "-c", "raise RuntimeError('product tests ran in PR CI')"]}]},
    }
    rendered = generator.repository_workflow(repo, [], markdown_files={}, sdlc=sdlc)
    assert rendered is not None
    workflow.write_text(rendered, encoding="utf-8", newline="")
    central = generator.repository_workflow(repo, [], markdown_files={}, sdlc=sdlc, central_renovate=True)
    assert central is not None and central.replace("\r\n", "\n").endswith(custom)
    central_steps = yaml.safe_load(central)["jobs"]["repository-checks"]["steps"]
    assert all(step.get("id") != "renovate_node" and step.get("name") != "Check Renovate configuration" for step in central_steps)
    workflow.write_text(central, encoding="utf-8", newline="")
    assert generator.repository_workflow(repo, [], markdown_files={}, sdlc=sdlc, dependency_policy_only=True, central_renovate=True) is None
    workflow.write_text(rendered, encoding="utf-8", newline="")
    steps = yaml.safe_load(rendered)["jobs"]["repository-checks"]["steps"]
    assert all(step.get("name") != "product-suite" for step in steps)
    generated = [step for step in steps if step.get("name") == "working-directories"]
    assert [step["working-directory"] for step in generated] == list(directories)
    for _ in range(2):
        assert generator.repository_workflow(repo, [], markdown_files={}, sdlc=sdlc) is None
        result = run_repository_ci_checks(repo, tmp_path / "check-result.json")
        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.splitlines() == ["directory-0", "directory-1", "directory-2"]
    (repo / directories[1] / "input.txt").write_text("wrong directory contents", encoding="utf-8")
    failed = run_repository_ci_checks(repo, tmp_path / "check-result.json")
    assert failed.returncode != 0 and "AssertionError" in failed.stdout + failed.stderr
    assert "directory-0" in failed.stdout and "directory-2" not in failed.stdout

    # Refresh a mixed, custom workflow through the ordinary setup. Its schedule,
    # manual inputs, publication condition and reusable job must survive.
    before = (
        "name: Native jobs\n'on':\n  workflow_dispatch:\n    inputs:\n      target: {type: string}\n"
        "  push:\n    tags: ['v*']\n  pull_request_target: {branches: [develop]}\n"
        "  schedule: [{cron: '17 3 * * 1'}]\njobs:\n  publish:\n"
        "    if: ${{ github.event_name == 'workflow_dispatch' }}\n    runs-on: ubuntu-latest\n"
        "    steps: [{run: 'echo publish'}]\n  reusable: &shared {uses: ./.github/workflows/reusable.yml}\n"
        "  second-call: *shared\n"
        + current[current.index("  repository-checks:"):]
    )
    workflow.write_bytes(before.replace("\n", "\r\n").encode())
    result = run_compatibility_engine(REPOSITORY_LIFECYCLE_SCRIPTS, "apply", "--target-repo-root", str(repo))
    assert result.returncode == 0, result.stdout + result.stderr
    refreshed = workflow.read_bytes()
    assert b"\r\n" in refreshed and b"\n" not in refreshed.replace(b"\r\n", b"")
    content = yaml.safe_load(refreshed)
    events = yaml.safe_load(before)["on"]
    del events["push"]
    events["pull_request"] = generated_workflow[True]["pull_request"]
    assert content["on"] == events
    assert "github.event_name == 'workflow_dispatch'" in content["jobs"]["publish"]["if"]
    assert content["jobs"]["publish"]["steps"] == [{"run": "echo publish"}]
    assert content["jobs"]["reusable"]["uses"] == "./.github/workflows/reusable.yml"
    assert content["jobs"]["second-call"] == content["jobs"]["reusable"]
    assessed = collector.assess_workflow_triggers({path_in_repo: refreshed.decode()}, "example/project", "main")
    assert not any(assessed[key] for key in ("push", "bot_jobs", "unknown"))
    second = run_compatibility_engine(REPOSITORY_LIFECYCLE_SCRIPTS, "apply", "--target-repo-root", str(repo))
    assert second.returncode == 0, second.stdout + second.stderr
    assert workflow.read_bytes() == refreshed

    for old_id, title in (("validate-repository", "Renovate configuration"), ("repo-check", "Repository checks")):
        source = (
            f"name: {title}\non: {{pull_request: {{branches: [main]}}}}\njobs:\n"
            "  source-check:\n    runs-on: ubuntu-latest\n    steps:\n"
            "      - name: Check pull request source for main\n"
            "        env: {PR_HEAD_BRANCH: old, PR_HEAD_REPO: old, PR_BASE_REPO: old}\n"
            "        run: exit 1\n"
            f"  {old_id}:\n    name: validate-repository\n    runs-on: ubuntu-latest\n"
            "    strategy: {matrix: {os: [ubuntu-latest, windows-latest]}}\n"
            "    steps: [{run: test}]\n"
            f"  installer:\n    needs: {old_id}\n    if: needs.{old_id}.result == 'success'\n"
            "    runs-on: ubuntu-latest\n    steps: [{run: build}]\n"
            f"  follow-up:\n    needs: [installer, {old_id}, source-check]\n"
            f"    if: needs['{old_id}'].result == 'success' && needs.source-check.result == 'success'\n"
            "    runs-on: ubuntu-latest\n    steps: [{run: test}]\n"
        )
        workflow.write_text(source, encoding="utf-8")
        updated = generator.repository_workflow(repo, [], markdown_files={}, sdlc={})
        assert updated is not None
        payload = yaml.safe_load(updated)
        assert payload["name"] == "Validate"
        assert set(payload["jobs"]) == {"release-source", "repository-checks", "installer", "follow-up"}
        assert payload["jobs"]["release-source"] == source_job
        assert payload["jobs"]["repository-checks"]["name"] == "validate-repository (${{ matrix.os }})"
        assert payload["jobs"]["installer"]["needs"] == "repository-checks"
        assert payload["jobs"]["follow-up"]["needs"] == ["installer", "repository-checks", "release-source"]
        assert payload["jobs"]["installer"]["if"].startswith("(needs.repository-checks.result == 'success') && ")
        assert payload["jobs"]["follow-up"]["if"].startswith(
            "(needs.repository-checks.result == 'success' && needs.release-source.result == 'success') && "
        )
        workflow.write_bytes(updated.encode())
        assert generator.repository_workflow(repo, [], markdown_files={}, sdlc={}) is None

    for trigger, expected_filter in (
        ("pull_request:", {"branches": ["main"]}),
        ("pull_request: {branches: [main, integ, dev]}", {"branches": ["main", "dev"]}),
        ("pull_request: {branches: ['**']}", {"branches": ["**", "!integ"]}),
        ("pull_request: {branches-ignore: [dev]}", {"branches-ignore": ["dev", "integ"]}),
        ("pull_request_target: {branches: [main, integ]}", {"branches": ["main"]}),
    ):
        event = trigger.split(":")[0]
        source = f"on:\n  {trigger}\n  workflow_dispatch:\njobs:\n  repository-checks:\n    runs-on: ubuntu-latest\n    steps: [{{run: test}}]\n"
        workflow.write_text(source, encoding="utf-8")
        updated = generator.repository_workflow(repo, [], markdown_files={}, sdlc={})
        assert updated is not None
        payload = yaml.safe_load(updated)
        assert payload[True] == {event: expected_filter, "workflow_dispatch": None}
        assert payload["jobs"]["repository-checks"]["name"] == "validate-repository"
        workflow.write_bytes(updated.encode())
        assert generator.repository_workflow(repo, [], markdown_files={}, sdlc={}) is None

    # Push alone must never turn a pre-existing publisher into an automated PR
    # job when the narrow refresh adds its own PR check. It stays dispatchable.
    for declaration in ("on: push", "'on': [push]", "on:\n  push:\n    tags: ['v*']",
                        "on: [workflow_dispatch, push]", "'on': {push: {tags: ['v*']}, workflow_dispatch: {}}",
                        "on:\n  push:\n    branches: [main]\n  workflow_dispatch:"):
        source = declaration + "\njobs:\n  publish: {runs-on: ubuntu-latest, steps: [{run: publish}]}\n"
        workflow.write_text(source, encoding="utf-8")
        updated = generator.repository_workflow(repo, [], markdown_files={}, sdlc={}, dependency_policy_only=True)
        assert updated is not None
        payload = yaml.safe_load(updated)
        triggers = payload.get("on", payload.get(True))
        assert set(triggers) == {"pull_request", "workflow_dispatch"}
        assert triggers["pull_request"] == generated_workflow[True]["pull_request"]
        assert "github.event_name != 'pull_request'" in payload["jobs"]["publish"]["if"]
        assessed = collector.assess_workflow_triggers({path_in_repo: updated}, "example/project", "main")
        assert assessed["combined_jobs"] and all(" / dependency-configuration " in s for s in assessed["combined_jobs"])
        assert not any(assessed[key] for key in ("push", "bot_jobs", "unknown"))
        workflow.write_bytes(updated.encode())
        assert generator.repository_workflow(repo, [], markdown_files={}, sdlc={}, dependency_policy_only=True) is None


def test_language_checks_respect_git_vendor_and_generated_attributes(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet"], cwd=repo, check=True)
    (repo / ".gitattributes").write_text(
        "captured/** linguist-vendored=true\noutput/** linguist-generated\n", encoding="utf-8"
    )
    for directory in ["captured", "output", "owned"]:
        (repo / directory).mkdir()
        (repo / directory / "build.sh").write_text("#!/bin/sh\necho OK\n", encoding="utf-8")
    (repo / "captured/managed.csproj").write_text("<Project />\n", encoding="utf-8")
    generator = importlib.import_module("ceratops_repo_compatibility_engine.generate_repository_checks")
    compatibility = importlib.import_module("ceratops_repo_compatibility_engine.validate_ceratops_compatibility")
    for _ in range(2):
        shell = next(item for item in generator.contract_checks(repo) if item["id"] == "shellcheck")
        assert shell["command"] == ["shellcheck", "--severity=error", "--", "owned/build.sh"]
        errors = compatibility._validation_coverage_errors(
            repo, {"version": 6, "repository": {"tools": {}, "actions": {}}},
            generator.load_validation_contract(),
        )
        assert len(errors) == 1 and "coverage shell" in errors[0]


def _ruff_policy() -> dict[str, Any]:
    contracts = importlib.import_module("ceratops_repo_compatibility_engine.repository_validation_contract")
    return contracts.load_validation_contract()["ruff_policy"]


def _ruff_root_configuration() -> str:
    """Build root-config fixtures from the current shared Ruff policy."""

    policy = _ruff_policy()
    return (
        "[tool.ruff]\n"
        f"target-version = {json.dumps(policy['target-version'])}\n"
        "[tool.ruff.lint]\n"
        f"select = {json.dumps(policy['select'])}\n"
        f"ignore = {json.dumps(policy['ignore'])}\n"
    )


def _ruff_repository(root: pathlib.Path) -> tuple[Any, dict[str, Any], dict[str, str]]:
    """Create a minimal target; these read-only checks use pytest's Ruff runtime."""

    root.mkdir()
    (root / "scripts").mkdir()
    tooling = _ruff_tools()
    template = REPOSITORY_LIFECYCLE_SOURCE / "references/templates/validation-pyproject.toml.tmpl"
    (root / "scripts/pyproject.toml").write_text(tooling.project_text(root, template), encoding="utf-8")
    return tooling, _ruff_policy(), {"environment": "scripts/.venv"}


@pytest.mark.parametrize("owner", ["scripts/pyproject.toml", "pyproject.toml", "ruff.toml", ".ruff.toml"])
def test_ruff_policy_accepts_generated_and_root_owned_settings(tmp_path: pathlib.Path, owner: str) -> None:
    repo = tmp_path / "repo"
    tooling, policy, runtime = _ruff_repository(repo)
    generated = (repo / "scripts/pyproject.toml").read_text(encoding="utf-8")
    if owner != "scripts/pyproject.toml":
        config = "[tool.ruff]" + generated.split("[tool.ruff]", 1)[1].split("[tool.mypy]", 1)[0]
        if owner.endswith("ruff.toml"):
            config = config.replace("[tool.ruff]\n", "").replace("[tool.ruff.lint]", "[lint]")
        (repo / owner).write_text(config, encoding="utf-8")
    before = {path.relative_to(repo): path.read_bytes() for path in repo.rglob("*") if path.is_file()}
    assert tooling.ruff_policy_errors(repo, policy, runtime) == []
    assert tooling.ruff_policy_errors(repo, policy, runtime) == []
    assert {path.relative_to(repo): path.read_bytes() for path in repo.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("fault, expected", [
    ("missing-group", "disables required rules"),
    ("global-ignore", "B023"),
    ("per-file-ignore", "B023"),
    ("old-target", "py314"),
    ("per-file-target", "py314"),
    ("invalid-config", "Ruff settings command failed"),
])
def test_ruff_policy_rejects_weaker_effective_settings(tmp_path: pathlib.Path, fault: str, expected: str) -> None:
    repo = tmp_path / "repo"
    tooling, policy, runtime = _ruff_repository(repo)
    project = repo / "scripts/pyproject.toml"
    configured = project.read_text(encoding="utf-8")
    if fault == "missing-group":
        configured = configured.replace('"B", ', "")
    elif fault == "global-ignore":
        configured = configured.replace('["E501"]', '["E501", "B023"]')
    elif fault == "per-file-ignore":
        configured += '\n[tool.ruff.lint.per-file-ignores]\n"tests/**" = ["B023"]\n'
    elif fault == "old-target":
        configured = configured.replace('"py314"', '"py311"')
    elif fault == "per-file-target":
        configured += '\n[tool.ruff.per-file-target-version]\n"tests/**" = "py311"\n'
    else:
        configured += "\ninvalid = [\n"
    project.write_text(configured, encoding="utf-8")
    before = project.read_bytes()
    assert any(expected in error for error in tooling.ruff_policy_errors(repo, policy, runtime))
    assert project.read_bytes() == before


def test_ruff_policy_uses_native_inheritance_and_nested_configs(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "repo"
    tooling, policy, runtime = _ruff_repository(repo)
    root_config = repo / "ruff.toml"
    root_config.write_text('extend = "scripts/pyproject.toml"\nline-length = 100\nexclude = ["vendor"]\n[lint]\nextend-select = ["SIM"]\n', encoding="utf-8")
    package = repo / "package"
    package.mkdir()
    (package / "source.py").write_text("value = 1\n", encoding="utf-8")
    nested = package / "ruff.toml"
    nested.write_text('extend = "../ruff.toml"\n[lint]\nignore = ["B023"]\n', encoding="utf-8")
    vendor = repo / "vendor"
    vendor.mkdir()
    (vendor / "source.py").write_text("value = 1\n", encoding="utf-8")
    (vendor / "ruff.toml").write_text('[lint]\nselect = ["F"]\n', encoding="utf-8")
    errors = tooling.ruff_policy_errors(repo, policy, runtime)
    assert any("package/" in error and "B023" in error for error in errors), errors
    nested.write_text('extend = "../ruff.toml"\n', encoding="utf-8")
    assert tooling.ruff_policy_errors(repo, policy, runtime) == []
    assert 'extend-select = ["SIM"]' in root_config.read_text(encoding="utf-8")


def test_ruff_template_reads_contract_policy_and_preserves_existing_bytes(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    tooling, policy, runtime = _ruff_repository(repo)
    changed_policy = {**policy, "target-version": "py313", "select": ["F", "B"]}
    original = tooling.load_validation_contract()
    monkeypatch.setattr(tooling, "load_validation_contract", lambda: {**original, "ruff_policy": changed_policy})
    project = repo / "scripts/pyproject.toml"
    project.unlink()
    template = REPOSITORY_LIFECYCLE_SOURCE / "references/templates/validation-pyproject.toml.tmpl"
    rendered = tooling.project_text(repo, template)
    document = tomllib.loads(rendered)
    assert document["tool"]["ruff"]["target-version"] == "py313"
    assert document["tool"]["ruff"]["lint"]["select"] == ["F", "B"]
    project.write_bytes(rendered.replace("\n", "\r\n").encode("utf-8"))
    before = project.read_bytes()
    assert tooling.project_text(repo, template).encode("utf-8") == before
    assert tooling.ruff_policy_errors(repo, changed_policy, runtime) == []
    assert project.read_bytes() == before


@pytest.mark.parametrize("position", [1, 2, 3, 4, 5])
@pytest.mark.parametrize("boundary", ["before", "after"])
def test_ruff_policy_fresh_calls_after_interruption_are_read_only(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, position: int, boundary: str) -> None:
    repo = tmp_path / "repo"
    tooling, policy, runtime = _ruff_repository(repo)
    (repo / "ruff.toml").write_text('extend = "scripts/pyproject.toml"\n', encoding="utf-8")
    package = repo / "package"
    package.mkdir()
    (package / "ruff.toml").write_text('extend = "../ruff.toml"\n', encoding="utf-8")
    (package / "source.py").write_text("value = 1\n", encoding="utf-8")
    original_run = tooling.subprocess.run
    calls = 0
    before = {path.relative_to(repo): path.read_bytes() for path in repo.rglob("*") if path.is_file()}

    def interrupted_run(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == position and boundary == "before":
            raise KeyboardInterrupt
        result = original_run(*args, **kwargs)
        if calls == position and boundary == "after":
            raise KeyboardInterrupt
        return result

    with monkeypatch.context() as context:
        context.setattr(tooling.subprocess, "run", interrupted_run)
        with pytest.raises(KeyboardInterrupt):
            tooling.ruff_policy_errors(repo, policy, runtime)
    assert tooling.ruff_policy_errors(repo, policy, runtime) == []
    assert {path.relative_to(repo): path.read_bytes() for path in repo.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("field, value", [("target-version", "py-invalid"), ("select", []), ("ignore", "E501")])
def test_ruff_policy_contract_rejects_malformed_requirements(monkeypatch: pytest.MonkeyPatch, field: str, value: object) -> None:
    contracts = importlib.import_module("ceratops_repo_compatibility_engine.repository_validation_contract")
    contract = json.loads(contracts.CONTRACT_PATH.read_text(encoding="utf-8"))
    contract["ruff_policy"][field] = value
    read_object = contracts._object
    monkeypatch.setattr(contracts, "_object", lambda path: contract if path == contracts.CONTRACT_PATH else read_object(path))
    with pytest.raises(RuntimeError, match="ruff_policy"):
        contracts.load_validation_contract()


def test_ruff_policy_blocks_unreadable_settings_and_missing_tool(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    tooling, policy, runtime = _ruff_repository(repo)
    with monkeypatch.context() as context:
        context.setattr(tooling, "_ruff_output", lambda *_args: "unrecognized output\n")
        assert any("unsupported Ruff settings output" in error for error in tooling.ruff_policy_errors(repo, policy, runtime))
    with monkeypatch.context() as context:
        context.setattr(tooling.importlib.util, "find_spec", lambda _name: None)
        assert any("prepared locked tool environment" in error for error in tooling.ruff_policy_errors(repo, policy, runtime))


def test_ruff_template_appends_missing_tool_without_changing_crlf_bytes(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "repo"
    tooling, _, _ = _ruff_repository(repo)
    project = repo / "scripts/pyproject.toml"
    original = project.read_text(encoding="utf-8").split("\n[tool.mypy]", 1)[0].replace("\n", "\r\n")
    project.write_bytes(original.encode("utf-8"))
    template = REPOSITORY_LIFECYCLE_SOURCE / "references/templates/validation-pyproject.toml.tmpl"
    appended = tooling.project_text(repo, template)
    assert appended.startswith(original)
    assert "\n" not in appended.replace("\r\n", "")
    assert "mypy" in tomllib.loads(appended)["tool"]
    project.write_bytes(appended.encode("utf-8"))
    assert tooling.project_text(repo, template) == appended


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_tooling_plan_preserves_existing_project_bytes(
    tmp_path: pathlib.Path, newline: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    tooling = _ruff_tools()
    contracts = importlib.import_module(
        "ceratops_repo_compatibility_engine.compatibility_contract"
    )
    environment = importlib.import_module(
        "ceratops_repo_compatibility_engine.validation_environment"
    )
    contract = contracts.load_compatibility_contract()
    template = REPOSITORY_LIFECYCLE_SOURCE / "references/templates/validation-pyproject.toml.tmpl"
    project = repo / "scripts/pyproject.toml"
    original = tooling.project_text(repo, template, ["ruff"]).replace("\n", newline).encode("utf-8")
    project.write_bytes(original)
    custom_check = {"command": ["{python}", "scripts/check_project.py"]}
    for _ in range(2):
        planned = environment.runtime_files(repo, REPOSITORY_LIFECYCLE_SOURCE, contract, [custom_check])
        assert project not in planned
        assert project.read_bytes() == original
    (repo / "packages/app").mkdir(parents=True)
    (repo / "packages/app/Cargo.toml").write_text('[package]\nname="app"\nversion="1.0.0"', encoding="utf-8")
    (repo / "scripts/.nvmrc").write_text("lts/*", encoding="utf-8")
    generated = environment.runtime_files(repo, REPOSITORY_LIFECYCLE_SOURCE, contract, [custom_check], source_id="owner/repo")
    updates = yaml.safe_load(generated[repo / ".github/dependabot.yml"])["updates"]
    cargo = next(item for item in updates if item["package-ecosystem"] == "cargo")
    assert cargo["directory"] == "/packages/app"
    assert cargo["target-branch"] == "integ"
    assert cargo["groups"] == contract["dependency_maintenance"]["compatible_update_groups"]
    assert all(item["schedule"] == {"interval": "cron", "cronjob": "0 6 * * *", "timezone": "Asia/Jerusalem"} for item in updates)
    assert json.loads(generated[repo / "renovate.json"])["extends"] == ["github>owner/renovate-config:org-inherited-config"]
    assert json.loads(generated[repo / "renovate.json"])["schedule"] == ["at any time"]
    assert not (repo / "renovate.json").exists()
    assert project.read_bytes() == original
    # Policy refresh changes only the active configuration, including embedded
    # package settings, and does not rewrite an already up-to-date file.
    import json5

    for filename, before in (
        ("renovate.json5", "{\n  // keep this\n  schedule: ['on monday'], enabled: true,\n}"),
        ("renovate.jsonc", '{\n  // keep this\n  "enabled": true\n}'),
        ("package.json", '{"name":"native","renovate":{"enabled":true}}'),
    ):
        config = repo / filename
        config.write_text(before + "\n", encoding="utf-8", newline=newline)
        observed = {"status": "ok", "config_paths": [filename], "declarations": {}}
        planned = environment.runtime_files(repo, REPOSITORY_LIFECYCLE_SOURCE, contract, [], renovate=observed, dependency_policy_only=True)
        rendered = planned[config]
        if filename == "package.json":
            document = json.loads(rendered)
            assert document["name"] == "native"
            settings = document["renovate"]
        else:
            assert "// keep this" in rendered
            settings = json5.loads(rendered, parse_json5_identifiers=str)
        assert settings == {"enabled": True, "schedule": ["at any time"]}
        assert rendered.endswith(newline) and "\r" not in rendered.replace(newline, "") and "\n" not in rendered.replace(newline, "")
        config.write_bytes(rendered.encode())
        assert config not in environment.runtime_files(repo, REPOSITORY_LIFECYCLE_SOURCE, contract, [], renovate=observed, dependency_policy_only=True)
        config.unlink()
    collector = importlib.import_module("github_contract_engine.collectors.local_repository")
    native = Mock(return_value={"status": "ok", "config_paths": ["renovate.json"],
        "errors": [], "declarations": {"renovate.json": {
            "forkProcessing": "enabled", "includePaths": ["scripts/**"],
        }}})
    monkeypatch.setattr(collector, "read_renovate_configuration", native)
    for local_paths in ([], ["renovate.json"]):
        central: dict[str, Any] = {"require_config": "ignored", "inherited_policy": "owner/renovate-config/org-inherited-config.json",
                   "status": "ok", "config_paths": local_paths, "effective_settings": {}, "dependency_files": ["scripts/.nvmrc"]}
        if local_paths:
            central.update(ignored_local_configs=local_paths, mode="hosted", is_fork=False)
        planned = environment.runtime_files(repo, REPOSITORY_LIFECYCLE_SOURCE, contract, [custom_check], source_id="RomanOstr/example", renovate=central)
        assert repo / "renovate.json" not in planned
        assert repo / ".github/dependabot.yml" in planned
        central["effective_settings"] = {"schedule": ["on saturday"]}
        with pytest.raises(RuntimeError, match="owner/renovate-config/org-inherited-config.json"):
            environment.runtime_files(repo, REPOSITORY_LIFECYCLE_SOURCE, contract, [custom_check], renovate=central)
    scoped = environment.runtime_files(repo, REPOSITORY_LIFECYCLE_SOURCE, contract, [custom_check])
    updates = yaml.safe_load(scoped[repo / ".github/dependabot.yml"])["updates"]
    assert updates and all(item["directory"] == "/scripts" for item in updates)
    (repo / ".github/workflows").mkdir(parents=True)
    (repo / ".github/workflows/owned.yml").write_text("jobs: {}")
    (repo / ".github/workflows/upstream.yml").write_text("jobs: {}")
    for scope, message in [
        ([".github/workflows/owned.yml"], "individual owned workflows"),
        (["../outside"], "unknown ownership"),
        ([], "unknown ownership"),
    ]:
        native.return_value["declarations"]["renovate.json"]["includePaths"] = scope
        for _ in range(2):
            with pytest.raises(RuntimeError, match=message):
                environment.runtime_files(repo, REPOSITORY_LIFECYCLE_SOURCE, contract, [custom_check])
        assert project.read_bytes() == original
        assert not (repo / ".github/dependabot.yml").exists()


def _write_tooling_settings(repo: pathlib.Path, settings: str) -> None:
    """Keep fixture tooling in the same owned project used by real setup."""
    (repo / "scripts").mkdir(exist_ok=True)
    template = REPOSITORY_LIFECYCLE_SOURCE / "references/templates/validation-pyproject.toml.tmpl"
    defaults = _ruff_tools().project_text(repo, template, ["ruff", "mypy", "pytest", "yamllint", "packaging"])
    (repo / "scripts/pyproject.toml").write_text(defaults.split("[tool.ruff]", 1)[0] + settings, encoding="utf-8")


def test_compatibility_repeatedly_rejects_weak_ruff_and_restores_original_files(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "weak-policy"
    repo.mkdir()
    prepare_linked_worktree(repo)
    (repo / "README.md").write_text("# Policy fixture\n", encoding="utf-8")
    _write_tooling_settings(repo, '[tool.ruff]\ntarget-version = "py314"\n[tool.ruff.lint]\nselect = ["F"]\n')
    before = {path.relative_to(repo): path.read_bytes() for path in repo.rglob("*") if path.is_file()}
    for _ in range(2):
        result = run_compatibility_engine(REPOSITORY_LIFECYCLE_SCRIPTS, "apply", "--target-repo-root", str(repo))
        assert result.returncode == 1, result.stdout + result.stderr
        payload = json.loads(result.stdout)
        assert payload["status"] == "blocked"
        assert payload["rollback"] == "completed"
        assert "disables required rules" in payload["reason"]
        assert {path.relative_to(repo): path.read_bytes() for path in repo.rglob("*") if path.is_file()} == before


def test_compatibility_materializer_supports_repositories_without_skills(
    tmp_path: pathlib.Path,
) -> None:
    lifecycle_bundle = tmp_path / "lifecycle-bundle"
    shutil.copytree(REPOSITORY_LIFECYCLE_SOURCE, lifecycle_bundle)
    (
        lifecycle_bundle
        / "scripts"
        / COMPATIBILITY_ENGINE
        / "bootstrap_installer_synchronization.py"
    ).write_text(
        "raise SystemExit('bootstrap synchronizer must not run')\n",
        encoding="utf-8",
        newline="\n",
    )
    engine_scripts = lifecycle_bundle / "scripts"
    repo = tmp_path / "empty-compatible"
    repo.mkdir()
    prepare_linked_worktree(repo)
    (repo / "README.md").write_text(
        "# Empty Compatible Repository\n\n"
        "## Skills\n\n"
        "| Skill | Purpose |\n"
        "| --- | --- |\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "scripts").mkdir()
    (repo / "scripts/package.json").write_text(
        json.dumps({"scripts": {"lint": "echo lint"}}) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "tests").mkdir()
    (repo / "tests" / "test_probe.py").write_text(
        "import unittest\n\n\n"
        "class TestProbe(unittest.TestCase):\n"
        "    def test_probe(self) -> None:\n"
        "        self.assertTrue(True)\n",
        encoding="utf-8",
        newline="\n",
    )

    blocked_result = run_compatibility_engine(
        engine_scripts,
        "apply",
        "--target-repo-root",
        str(repo),
        "--runtime-source-id",
        "example/empty-compatible",
    )

    assert blocked_result.returncode == 1
    assert json.loads(blocked_result.stdout) == {
        "phase": "compatibility_planning",
        "reason": (
            "npm validation checks require package-lock.json for "
            "deterministic npm ci setup"
        ),
        "rollback": "not_started",
        "status": "blocked",
    }
    assert not (repo / "skills").exists()
    assert not (repo / "deploy").exists()
    assert not (repo / "scripts/pyproject.toml").exists()
    assert not (repo / ".github").exists()

    (repo / "scripts/package-lock.json").write_text(
        json.dumps({"lockfileVersion": 3, "requires": True, "packages": {}})
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "skills").mkdir()
    (repo / "skills" / "skill-sections.json").write_text(
        json.dumps(
            {
                "runtime_source_id": "example/empty-compatible",
                "validation_profile": "ceratops-compatible",
                "sections": {},
                "maintenance_workflows": {},
                "runtime_payloads": {},
                "skills": {},
            }
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )

    result = run_compatibility_engine(
        engine_scripts,
        "apply",
        "--target-repo-root",
        str(repo),
        "--runtime-source-id",
        "example/empty-compatible",
    )

    assert result.returncode == 0, result.stdout
    output = json.loads(result.stdout)
    assert output["bootstrap"] == "skipped"
    assert output["sdlc_contract"] == "applied"
    assert output["runtime_source_id"] is None
    assert output["skill_manifest"] == "not_configured"
    assert not (repo / "skills").exists()
    contract = yaml.safe_load((repo / ".ceratops/sdlc" / "sdlc.yml").read_text())
    groups = contract["repository"]["actions"]["pre-build-checks"]["check-groups"]
    expected = ["npm-lint", "ruff", "mypy", "actionlint"]
    assert list(groups) == [*(f"source-{name}" for name in expected), "tests"]
    assert all(groups[f"source-{name}"]["result-reusal"].get("command-reports-results", False) is False for name in expected)
    assert "deliverables" not in contract
    assert not (repo / "scripts" / "deploy-skills.py").exists()
    assert output["repository_validation"] == {
        "checks": expected,
        "workflow": "applied",
    }
    assert (repo / "scripts" / "run-actionlint.py").is_file()
    assert (repo / ".github" / "workflows" / "validate.yml").is_file()

    omitted = run_compatibility_engine(
        engine_scripts, "apply", "--target-repo-root", str(repo), "--no-sdlc-contract",
    )
    assert omitted.returncode != 0
    assert (repo / ".ceratops/sdlc/sdlc.yml").is_file()

    def empty_repository(name: str) -> pathlib.Path:
        target = tmp_path / name
        target.mkdir()
        prepare_linked_worktree(target)
        (target / "README.md").write_text(
            f"# {name}\n\n## Skills\n\n| Skill | Purpose |\n| --- | --- |\n",
            encoding="utf-8",
            newline="\n",
        )
        return target

    materializer = importlib.import_module("ceratops_repo_compatibility_engine.apply_ceratops_compatibility")
    for manager, flag, lockfile in (("npm", "--prefix", "package-lock.json"), ("pnpm", "--dir", "pnpm-lock.yaml")):
        nested = tmp_path / f"nested-{manager}"
        (nested / "scripts").mkdir(parents=True)
        (nested / "scripts/package.json").write_text(json.dumps({
            "packageManager": manager + "@10.33.4",
            "scripts": {"lint": "echo lint", "test": "echo test"},
        }), encoding="utf-8")
        (nested / "scripts" / lockfile).write_text("{}\n", encoding="utf-8")
        check = next(item for item in materializer.repository_checks.contract_checks(nested) if item["id"] == manager + "-lint")
        assert check["command"] == ["{" + manager + "}", flag, "scripts", "run", "lint"]
        generated = materializer.prepare_sdlc_configuration(
            nested, skill_names=[], apply_contract=True, generated_checks=[check],
        )
        repository = generated["repository"]
        operation = repository["actions"]["pre-build-checks"]["check-groups"][f"source-{manager}-lint"]
        assert operation["requires"]["tools"] == ["node", manager]
        assert operation["result-reusal"]["tracked-tools"] == ["node", manager]
        assert repository["tools"]["node"] == {"executable": "node"}
        assert materializer.repository_checks.default_markdown_files(nested) == {}
        workflow = materializer.repository_checks.repository_workflow(
            nested, [check], markdown_files={}, sdlc=generated,
        )
        assert workflow is not None
        assert f"{manager} {flag} scripts " in workflow
        (nested / "build").mkdir()
        (nested / "build/test_diagnostic.py").write_text("raise AssertionError\n", encoding="utf-8")
        rules = materializer.load_compatibility_contract()["python_test_detection"]
        assert materializer.discover_python_tests(nested, rules) == []

    # A transpiling build does not establish type safety. Preserve an explicit
    # typecheck for either package manager, with or without a build script.
    for manager in ("npm", "pnpm"):
        for has_build in (False, True):
            typecheck_repo = empty_repository(f"{manager}-typecheck-{has_build}")
            (typecheck_repo / "scripts").mkdir()
            scripts = {"typecheck": "tsc --noEmit"}
            if has_build:
                scripts["build"] = "vite build"
            package: dict[str, object] = {"scripts": scripts}
            if manager == "pnpm":
                package["packageManager"] = "pnpm@10.33.4"
                (typecheck_repo / "scripts/pnpm-lock.yaml").write_text(
                    "lockfileVersion: '9.0'\n", encoding="utf-8", newline="\n"
                )
            else:
                (typecheck_repo / "scripts/package-lock.json").write_text(
                    json.dumps({"lockfileVersion": 3, "requires": True, "packages": {}})
                    + "\n", encoding="utf-8", newline="\n"
                )
            (typecheck_repo / "scripts/package.json").write_text(
                json.dumps(package) + "\n", encoding="utf-8", newline="\n"
            )
            typecheck_result = run_compatibility_engine(
                engine_scripts, "apply", "--target-repo-root", str(typecheck_repo)
            )
            assert typecheck_result.returncode == 0, typecheck_result.stdout
            selected = json.loads(typecheck_result.stdout)["repository_validation"]["checks"]
            assert f"{manager}-typecheck" in selected
            assert (f"{manager}-build" in selected) is has_build
            other_manager = "npm" if manager == "pnpm" else "pnpm"
            assert f"{other_manager}-typecheck" not in selected

    pnpm_repo = empty_repository("pnpm-compatible")
    (pnpm_repo / "scripts").mkdir()
    (pnpm_repo / "scripts/package.json").write_text(
        json.dumps(
            {
                "packageManager": "pnpm@10.33.4",
                "scripts": {"build": "tsc --noEmit"},
            }
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    (pnpm_repo / "scripts/pnpm-lock.yaml").write_text(
        "lockfileVersion: '9.0'\n", encoding="utf-8", newline="\n"
    )
    _write_tooling_settings(pnpm_repo, '[tool.mypy]\npython_version = "3.12"\n')
    pnpm_result = run_compatibility_engine(
        engine_scripts,
        "apply",
        "--target-repo-root",
        str(pnpm_repo),
        "--runtime-source-id",
        "example/pnpm-compatible",
    )
    assert pnpm_result.returncode == 0, pnpm_result.stdout
    assert json.loads(pnpm_result.stdout)["repository_validation"]["checks"] == [
        "pnpm-build",
        "ruff",
        "mypy",
        "actionlint",
    ]
    pnpm_workflow = (
        pnpm_repo / ".github" / "workflows" / "validate.yml"
    ).read_text(encoding="utf-8")
    assert "actions/setup-node@2028fbc5c25fe9cf00d9f06a71cc4710d4507903" in pnpm_workflow
    assert "corepack prepare pnpm@10.33.4 --activate" in pnpm_workflow
    assert "pnpm --dir scripts install --frozen-lockfile" in pnpm_workflow
    assert "python -m pip install" not in pnpm_workflow
    pnpm_steps = yaml.safe_load(pnpm_workflow)["jobs"]["repository-checks"]["steps"]
    assert [
        step["run"].splitlines()
        for step in pnpm_steps
        if step.get("name") == "Install Python validation dependencies"
    ] == []
    assert 'python-version: "3.12"' not in pnpm_workflow
    pnpm_runtime = tomllib.loads((pnpm_repo / "scripts/pyproject.toml").read_text())
    assert "mypy" in pnpm_runtime["project"]["dependencies"]
    assert not (pnpm_repo / "requirements-dev.txt").exists()

    uv_repo = empty_repository("uv-compatible")
    (uv_repo / "application").mkdir()
    (uv_repo / "scripts").mkdir()
    (uv_repo / "application/uv.lock").write_text("version = 1\n", encoding="utf-8", newline="\n")
    (uv_repo / "application/pyproject.toml").write_text(
        '[project]\nname = "uv-compatible"\nversion = "1.0.0"\n'
        'requires-python = ">=3.13"\n'
        '[project.optional-dependencies]\ndev = ["pytest", "ruff", "mypy"]\n'
        "[tool.pytest.ini_options]\n"
        + _ruff_root_configuration()
        + '[tool.mypy]\npython_version = "3.12"\n',
        encoding="utf-8",
        newline="\n",
    )
    (uv_repo / "scripts/.yamllint").write_text("extends: default\n", encoding="utf-8", newline="\n")
    uv_result = run_compatibility_engine(
        engine_scripts,
        "apply",
        "--target-repo-root",
        str(uv_repo),
        "--runtime-source-id",
        "example/uv-compatible",
    )
    assert uv_result.returncode == 0, uv_result.stdout
    assert json.loads(uv_result.stdout)["repository_validation"]["checks"] == [
        "npm-markdown-lint",
        "ruff",
        "mypy",
        "yaml-lint",
        "actionlint",
    ]
    uv_workflow = (uv_repo / ".github" / "workflows" / "validate.yml").read_text(
        encoding="utf-8"
    )
    assert "astral-sh/setup-uv@c771a70e6277c0a99b617c7a806ffedaca235ff9" in uv_workflow
    assert 'python-version-file: "pyproject.toml"' not in uv_workflow
    assert 'python-version: "3.12"' not in uv_workflow
    assert "uv sync --extra dev --frozen" not in uv_workflow
    uv_steps = yaml.safe_load(uv_workflow)["jobs"]["repository-checks"]["steps"]
    assert [
        step["run"].splitlines()
        for step in uv_steps
        if step.get("name") == "Install Python validation dependencies"
    ] == []
    assert any(
        'uv run --project scripts --locked python' in step.get('run', '')
        for step in uv_steps
    )
    assert (uv_repo / "application/uv.lock").read_text() == "version = 1\n"

    # Synthetic recipes exercise extension behavior without coupling the shipped
    # contract to any repository's private check names or command conventions.
    contract_path = (lifecycle_bundle / "references" / "contracts" / "repository-validation-contract.json")
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    contract["checks"].extend(
        [
            {
                "id": "powershell-lint",
                "when": [{"kind": "path-any", "value": ["tools/quality.ps1"]}],
                "command": ["{pwsh}", "-NoProfile", "-File", "tools/quality.ps1"],
                "cwd": ".",
            },
        ]
    )
    contract_path.write_text(json.dumps(contract) + "\n", encoding="utf-8")

    powershell_repo = empty_repository("powershell-compatible")
    for relative in ("tools/quality.ps1",):
        path = powershell_repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("exit 0\n", encoding="utf-8", newline="\n")
    powershell_result = run_compatibility_engine(
        engine_scripts,
        "apply",
        "--target-repo-root",
        str(powershell_repo),
        "--runtime-source-id",
        "example/powershell-compatible",
    )
    assert powershell_result.returncode == 0, powershell_result.stdout
    assert json.loads(powershell_result.stdout)["repository_validation"]["checks"] == [
        "npm-markdown-lint",
        "ruff",
        "mypy",
        "actionlint",
        "powershell-lint",
    ]
    powershell_workflow = (
        powershell_repo / ".github" / "workflows" / "validate.yml"
    ).read_text(encoding="utf-8")
    assert "runs-on: windows-latest" in powershell_workflow
    assert "Install-Module PSScriptAnalyzer" in powershell_workflow

    unittest_repo = empty_repository("unittest-compatible")
    (unittest_repo / "scripts").mkdir()
    (unittest_repo / "scripts" / "run-unlisted-check.py").write_text(
        "raise AssertionError('Undeclared helper must not run')\n",
        encoding="utf-8",
        newline="\n",
    )
    (unittest_repo / "tests").mkdir()
    (unittest_repo / "tests" / "test_example.py").write_text(
        "import unittest\n", encoding="utf-8", newline="\n"
    )
    unittest_result = run_compatibility_engine(
        engine_scripts,
        "apply",
        "--target-repo-root",
        str(unittest_repo),
        "--runtime-source-id",
        "example/unittest-compatible",
    )
    assert unittest_result.returncode == 0, unittest_result.stdout
    assert json.loads(unittest_result.stdout)["repository_validation"]["checks"] == [
        "npm-markdown-lint",
        "ruff",
        "mypy",
        "actionlint",
    ]

    docs_repo = empty_repository("docs-compatible")
    (docs_repo / "README.md").write_text(
        "python -m ruff check tools/source.py\n", encoding="utf-8", newline="\n"
    )
    _write_tooling_settings(docs_repo, _ruff_root_configuration())
    (docs_repo / "tests").mkdir()
    (docs_repo / "tests" / "test_example.py").write_text(
        "import unittest\n", encoding="utf-8", newline="\n"
    )
    docs_result = run_compatibility_engine(
        engine_scripts,
        "apply",
        "--target-repo-root",
        str(docs_repo),
        "--runtime-source-id",
        "example/docs-compatible",
    )
    assert docs_result.returncode == 0, docs_result.stdout
    assert json.loads(docs_result.stdout)["repository_validation"]["checks"] == [
        "npm-markdown-lint",
        "ruff",
        "mypy",
        "actionlint",
    ]
    docs_workflow = (
        docs_repo / ".github" / "workflows" / "validate.yml"
    ).read_text(encoding="utf-8")
    docs_steps = yaml.safe_load(docs_workflow)["jobs"]["repository-checks"]["steps"]
    assert all(
        step.get("name") != "Install Python validation dependencies"
        for step in docs_steps
    )

    from tests.repository_lifecycle.test_sdlc_handoffs import _repository

    authoritative_primary = empty_repository("authoritative-primary")
    (authoritative_primary / ".git").unlink()
    _repository(authoritative_primary)
    authoritative_repo = tmp_path / "authoritative-compatible"
    subprocess.run(["git", "-C", str(authoritative_primary), "worktree", "add", "-b",
                    "fixture", str(authoritative_repo)], check=True, capture_output=True)
    _write_current_sdlc(authoritative_repo)
    (authoritative_repo / "scripts").mkdir()
    (authoritative_repo / "scripts" / "check_project.py").write_text(
        "print('inner diagnostic')\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
        newline="\n",
    )
    authoritative_sdlc = authoritative_repo / ".ceratops/sdlc/sdlc.yml"
    document = yaml.safe_load(authoritative_sdlc.read_text())
    groups = document["repository"]["actions"]["pre-build-checks"]["check-groups"]
    groups["custom"] = {
        "requires": {"tools": ["uv"]}, "validation-tools": ["project-check"],
        "steps": [{"run": ["uv", "run", "--project", "scripts", "--locked", "python", "scripts/check_project.py"]}],
        "result-reusal": {"tracked-files": ["scripts/check_project.py"],
                          "tracked-setup-files": [".ceratops/sdlc/sdlc.yml"]},
    }
    authoritative_sdlc.write_text(yaml.safe_dump(document, sort_keys=False))
    _write_tooling_settings(authoritative_repo, '[tool.mypy]\npython_version = "3.12"\n')
    authoritative_result = run_compatibility_engine(
        engine_scripts,
        "apply",
        "--target-repo-root",
        str(authoritative_repo),
        "--runtime-source-id",
        "example/authoritative-compatible",
    )
    assert authoritative_result.returncode == 0, authoritative_result.stdout
    authoritative_tools = tomllib.loads(
        (authoritative_repo / "scripts/pyproject.toml").read_text(encoding="utf-8")
    )
    assert "ruff" in authoritative_tools["project"]["dependencies"]
    declared = yaml.safe_load(authoritative_sdlc.read_text())
    assert declared["repository"]["actions"]["pre-build-checks"]["check-groups"]["custom"] == groups["custom"]
    assert (authoritative_repo / "scripts/.markdownlint.json").is_file()
    authoritative_validation = run_operation_cli(
        authoritative_repo, "repository.actions.pre-build-checks.check-groups.custom",
    )
    assert authoritative_validation.returncode == 1
    assert "inner diagnostic" in authoritative_validation.stderr

    # Every supported configuration identifies repository-owned Python tests;
    # no test framework belongs to the generated repository validator.
    for index, (config, contents) in enumerate([
        ("pytest.toml", "[pytest]\n"),
        (".pytest.toml", "[pytest]\n"),
        (".pytest.ini", "[pytest]\n"),
        ("tox.ini", "[pytest]\n"),
        ("setup.cfg", "[tool:pytest]\n"),
    ]):
        config_repo = empty_repository(f"pytest-config-{index}")
        (config_repo / "scripts").mkdir()
        (config_repo / "scripts" / config).write_text(contents, encoding="utf-8")
        (config_repo / "tests").mkdir()
        (config_repo / "tests" / "test_probe.py").write_text(
            "def test_probe(): pass\n", encoding="utf-8"
        )
        configured = run_compatibility_engine(
            engine_scripts, "apply", "--target-repo-root", str(config_repo)
        )
        assert configured.returncode == 0, configured.stdout
        assert json.loads(configured.stdout)["repository_validation"]["checks"] == [
            "npm-markdown-lint", "ruff", "mypy", "actionlint"
        ]
        assert (config_repo / "scripts/run-tests.py").is_file()
        assert yaml.safe_load((config_repo / ".ceratops/sdlc/sdlc.yml").read_text())["repository"]["actions"]["pre-build-checks"]["check-groups"]["tests"]["steps"]

    # Contract validation covers entries which do not match the target and
    # rejects broken metadata or evidence links before target mutation.
    valid_contract = json.loads(contract_path.read_text(encoding="utf-8"))
    broken_contracts = []
    for field, value in (
        ("contract_format_version", 2),
        ("captured_on", False),
        ("source_doc_scopes", ["missing-evidence-scope"]),
        ("unknown_policy", True),
    ):
        candidate = json.loads(json.dumps(valid_contract))
        candidate[field] = value
        broken_contracts.append(candidate)
    duplicate = json.loads(json.dumps(valid_contract))
    duplicate["checks"].append(duplicate["checks"][0])
    broken_contracts.append(duplicate)
    for condition in (
        {"kind": "unknown", "value": "unmatched"},
        {"kind": "path-any", "value": ["../outside"]},
    ):
        candidate = json.loads(json.dumps(valid_contract))
        candidate["checks"][0]["when"] = [condition]
        broken_contracts.append(candidate)
    for index, candidate in enumerate(broken_contracts):
        contract_path.write_text(json.dumps(candidate) + "\n", encoding="utf-8")
        invalid_repo = empty_repository(f"invalid-contract-{index}")
        invalid = run_compatibility_engine(
            engine_scripts, "apply", "--target-repo-root", str(invalid_repo)
        )
        assert invalid.returncode == 1, invalid.stdout
        assert json.loads(invalid.stdout)["rollback"] == "not_started"
        assert not (invalid_repo / "scripts").exists()
        assert not (invalid_repo / ".ceratops/sdlc").exists()
    contract_path.write_text(json.dumps(valid_contract) + "\n", encoding="utf-8")

    # The contract-review checker also rejects new schema fields which lack
    # a declared executable consumer or an explicit annotation role.
    schema_path = lifecycle_bundle / "references" / "schemas" / "repository-validation-contract.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    schema["properties"]["unconsumed_policy"] = {"type": "string"}
    schema_path.write_text(json.dumps(schema) + "\n", encoding="utf-8")
    consistency_result = subprocess.run(
        [sys.executable, "-m", "github_contract_engine", "validate", "consistency"],
        cwd=engine_scripts, capture_output=True, text=True, check=False,
    )
    assert consistency_result.returncode == 1
    assert "unclassified contract field root.unconsumed_policy" in consistency_result.stdout


def test_generated_scripts_and_skill_owned_ci_keep_environments_and_tests_separate(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def install_npm(target: pathlib.Path) -> None:
        npm = "npm.cmd" if os.name == "nt" else "npm"
        installed = subprocess.run(
            [npm, "--prefix", "scripts", "ci"], cwd=target,
            capture_output=True, text=True, check=False,
        )
        assert installed.returncode == 0, installed.stdout + installed.stderr

    from tests.repository_lifecycle.test_sdlc_handoffs import _repository

    # Avoid the long test-name prefix for the nested Windows tooling environment.
    tmp_path = tmp_path_factory.mktemp("ci")
    primary = tmp_path / "primary"
    primary.mkdir()
    (primary / "README.md").write_text("# Test repository\n")
    _repository(primary)
    repo = tmp_path / "independent"
    subprocess.run(["git", "-C", str(primary), "worktree", "add", "-b", "task", str(repo)], check=True)
    (repo / "scripts").mkdir()
    (repo / "scripts/.gitignore").write_text("/custom-output/\n")
    # A nested tooling workspace must not rewrite the application's lock or
    # adopt its incompatible Python constraint.
    application = '[project]\nname="application"\nversion="1.0"\nrequires-python=">=3.11"\n[tool.uv.workspace]\nmembers=[]\n'
    (repo / "application").mkdir()
    (repo / "application/pyproject.toml").write_text(application)
    (repo / "application/uv.lock").write_text("version = 1\n")
    tests = repo / "tests"
    tests.mkdir()
    probe = tests / "test_probe.py"
    probe.write_text("def test_probe():\n    raise AssertionError('test-gate-evidence')\n")
    custom = repo / "scripts/nested/probe.py"
    custom.parent.mkdir()
    custom.write_text(
        '"""A repository-owned script with imports before its main body."""\n'
        "from __future__ import annotations\n\n"
        "import json\nimport os\nimport sys\nfrom importlib.metadata import version\n\n"
        "version('ruff')\n"
        "print(json.dumps({'python':sys.executable,'prefix':sys.prefix,'cwd':os.getcwd(),'args':sys.argv[1:]}))\n"
    )
    original_custom = custom.read_bytes()
    # Test and validation commands share scripts/.venv while the application's
    # own declarations remain untouched.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-installed-skills"))
    _write_current_sdlc(repo)
    created = run_compatibility_engine(REPOSITORY_LIFECYCLE_SCRIPTS, "apply", "--target-repo-root", str(repo))
    assert created.returncode == 0, created.stdout + created.stderr
    assert (repo / "application/pyproject.toml").read_text() == application
    assert (repo / "application/uv.lock").read_text() == "version = 1\n"
    assert not (repo / "scripts/sdlc.py").exists()
    assert not (repo / "scripts/runtime").exists()
    dependencies = tomllib.loads((repo / "scripts/pyproject.toml").read_text())["project"]["dependencies"]
    assert "jsonschema" not in dependencies and "PyYAML" not in dependencies
    updates = yaml.safe_load((repo / ".github/dependabot.yml").read_text())["updates"]
    assert any(item["package-ecosystem"] == "github-actions" and item["directory"] == "/" for item in updates)
    assert any(item["package-ecosystem"] == "npm" and item["directory"] == "/scripts" for item in updates)
    assert not (repo / "uv.lock").exists()
    assert (repo / "scripts/.gitignore").read_text() == "/custom-output/\n.venv/\n**/__pycache__/\n"
    assert custom.read_bytes() == original_custom
    child_environment = dict(os.environ)
    child_environment.pop("UV_PROJECT_ENVIRONMENT", None)
    direct_command = ["uv", "run", "--locked", str(custom), "two words"]
    direct = subprocess.run(direct_command, cwd=tmp_path, env=child_environment, capture_output=True, text=True, check=False)
    assert direct.returncode == 0, direct.stderr
    actual = json.loads(direct.stdout)
    assert pathlib.Path(actual["prefix"]) == repo / "scripts/.venv"
    assert pathlib.Path(actual["cwd"]) == tmp_path
    assert actual["args"] == ["two words"]
    uninstalled = subprocess.run(["uv", "pip", "uninstall", "--python", actual["python"], "ruff"], capture_output=True, text=True, check=False)
    assert uninstalled.returncode == 0, uninstalled.stderr
    repaired = subprocess.run(direct_command, cwd=tmp_path, env=child_environment, capture_output=True, text=True, check=False)
    assert repaired.returncode == 0, repaired.stderr
    assert json.loads(repaired.stdout) == actual
    project = repo / "scripts/pyproject.toml"
    project_before = project.read_bytes()
    lock_before = (repo / "scripts/uv.lock").read_bytes()
    project.write_text(project.read_text().replace('version = "0.0.0"', 'version = "0.1.0"'))
    stale = subprocess.run(direct_command, cwd=tmp_path, env=child_environment, capture_output=True, text=True, check=False)
    assert stale.returncode != 0 and not stale.stdout.strip()
    assert (repo / "scripts/uv.lock").read_bytes() == lock_before
    project.write_bytes(project_before)
    install_npm(repo)
    # The parent SDLC check already provisioned the pinned actionlint. Let the
    # generated checker use that binary in its separate tooling environment.
    actionlint_name = "actionlint.exe" if os.name == "nt" else "actionlint"
    cached_actionlint = pathlib.Path(sys.executable).parent / actionlint_name
    if cached_actionlint.is_file():
        shutil.copy2(cached_actionlint, pathlib.Path(actual["python"]).parent / actionlint_name)
    location = "repository.actions.pre-build-checks.check-groups."

    def source_check(name: str) -> subprocess.CompletedProcess[str]:
        return run_operation_cli(repo, location + name)

    validation = source_check("source-ruff")
    assert validation.returncode == 0, validation.stdout + validation.stderr
    if sys.platform == "win32":
        # Catch Linux type errors in the generated runner before remote CI.
        linux_types = subprocess.run(
            ["uv", "run", "--project", "scripts", "--locked", "python", "-m", "mypy",
             "--config-file", "scripts/pyproject.toml", "--platform", "linux", "scripts/run-tests.py"],
            cwd=repo, capture_output=True, text=True, check=False,
        )
        assert linux_types.returncode == 0, linux_types.stdout + linux_types.stderr
    # The generated settings must be consumed, not merely written to TOML.
    check_probe = repo / "scripts/check_probe.py"
    check_probe.write_text("import math\n")
    failed_source = source_check("source-ruff")
    assert failed_source.returncode == 1
    assert json.loads(failed_source.stderr)["operation"] == location + "source-ruff"
    check_probe.write_text('def value() -> int:\n    return "wrong-type"\n')
    failed_source = source_check("source-mypy")
    assert failed_source.returncode == 1
    assert json.loads(failed_source.stderr)["operation"] == location + "source-mypy"
    check_probe.write_text("def value() -> int:\n    return 1\n")
    evidence = tmp_path / "repository-validation.log"
    pr_checks = run_repository_ci_checks(repo, evidence)
    assert pr_checks.returncode == 0, pr_checks.stdout + pr_checks.stderr
    # A parent -k selection names Kit tests and would deselect the child project’s probe.
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    failed = source_check("tests")
    assert failed.returncode == 1, failed.stdout + failed.stderr
    assert "test-gate-evidence" in failed.stderr, failed.stderr
    probe.write_text("def test_probe():\n    assert True\n")
    passed = source_check("tests")
    assert passed.returncode == 0, passed.stdout + passed.stderr
    lock = (repo / "scripts/uv.lock").read_bytes()
    reapplied = run_compatibility_engine(REPOSITORY_LIFECYCLE_SCRIPTS, "apply", "--target-repo-root", str(repo))
    assert reapplied.returncode == 0, reapplied.stdout
    assert (repo / "scripts/uv.lock").read_bytes() == lock
    # Preserve a repository's adjusted tool settings and comments on reapply.
    project.write_text(project.read_text().replace('ignore = ["E501"]', 'extend-select = ["SIM300"]\nignore = ["E501", "SIM300"] # repository choice'))
    configured = project.read_bytes()
    check_probe.write_text("value = 1\nif 1 == value:\n    pass\n")
    reapplied = run_compatibility_engine(REPOSITORY_LIFECYCLE_SCRIPTS, "apply", "--target-repo-root", str(repo))
    assert reapplied.returncode == 0, reapplied.stdout
    assert project.read_bytes() == configured
    configured_check = source_check("source-ruff")
    assert configured_check.returncode == 0, configured_check.stdout + configured_check.stderr
    # Adding an absent table must preserve the other tool's configuration.
    without_mypy = project.read_text().split("\n[tool.mypy]", 1)[0].rstrip() + "\n"
    project.write_text(without_mypy)
    reapplied = run_compatibility_engine(REPOSITORY_LIFECYCLE_SCRIPTS, "apply", "--target-repo-root", str(repo))
    assert reapplied.returncode == 0, reapplied.stdout
    assert project.read_text().startswith(without_mypy)
    assert tomllib.loads(project.read_text())["tool"]["mypy"] == tomllib.loads(project_before.decode())["tool"]["mypy"]
    # Root settings must block setup instead of being silently shadowed.
    root_configured = tmp_path / "root-configured"
    root_configured.mkdir()
    prepare_linked_worktree(root_configured)
    (root_configured / "pyproject.toml").write_text(
        _ruff_root_configuration()
        + '[tool.mypy]\nfiles=["scripts/check_probe.py"]\ndisable_error_code=["return-value"]\n'
    )
    (root_configured / "scripts").mkdir()
    (root_configured / "scripts/check_probe.py").write_text('import math  # noqa: F401\n\n\ndef value() -> int:\n    return "allowed"\n')
    created = run_compatibility_engine(REPOSITORY_LIFECYCLE_SCRIPTS, "apply", "--target-repo-root", str(root_configured))
    assert created.returncode == 1, created.stdout
    rejected = json.loads(created.stdout)
    assert rejected["rollback"] == "not_started"
    assert "repository-root configuration pyproject.toml" in rejected["reason"]
    assert not (root_configured / "scripts/pyproject.toml").exists()


@pytest.mark.parametrize("relative,contents", [
    ("pyproject.toml", "[tool.ruff]\n"),
    ("uv.lock", "version = 1\n"),
    ("package-lock.json", "{}\n"),
    ("pnpm-lock.yaml", "lockfileVersion: '9.0'\n"),
    ("yarn.lock", "# fixture\n"),
    (".markdownlint.json", "{}\n"),
    (".yamllint", "extends: default\n"),
    ("eslint.config.js", "export default [];\n"),
    ("requirements-dev.txt", "pytest\n"),
    ("application/requirements.in", "requests\n"),
    ("application/requirements/base.txt", "requests\n"),
    ("application/Requirements/base.TXT", "requests\n"),
    ("application/poetry.lock", "# fixture\n"),
])
def test_configuration_policy_reports_paths_and_blocks_setup_without_writes(
    tmp_path: pathlib.Path, relative: str, contents: str, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "layout-policy"
    repo.mkdir()
    prepare_linked_worktree(repo)
    path = repo / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")
    environment = importlib.import_module("ceratops_repo_compatibility_engine.validation_environment")
    contracts = importlib.import_module("ceratops_repo_compatibility_engine.compatibility_contract")
    checker = importlib.import_module("ceratops_repo_compatibility_engine.validate_ceratops_compatibility")
    materializer = importlib.import_module("ceratops_repo_compatibility_engine.apply_ceratops_compatibility")
    contract = contracts.load_compatibility_contract()
    # A declared surface makes this an applicable structural-check target.
    _write_current_sdlc(repo)
    before = {p.relative_to(repo): p.read_bytes() for p in repo.rglob("*") if p.is_file()}
    for _ in range(2):
        errors = environment.repository_configuration_errors(repo, contract)
        assert any(relative in error for error in errors), errors
        result = checker.validate_ceratops_compatibility(repo)
        assert result["valid"] is False
        assert set(errors).issubset(result["errors"]), result
        # Fresh public-entry calls cover the same planner without starting a
        # new interpreter for every filename. Existing CLI cases cover dispatch.
        applied = materializer.main([
            "--target-repo-root", str(repo),
        ])
        captured = capsys.readouterr()
        assert applied == 1, captured.out + captured.err
        outcome = json.loads(captured.out)
        assert outcome["status"] == "blocked", outcome
        assert outcome["rollback"] == "not_started", outcome
        assert relative in outcome["reason"], outcome
        assert {p.relative_to(repo): p.read_bytes() for p in repo.rglob("*") if p.is_file()} == before
        assert not (repo / "scripts/.venv").exists()


@pytest.mark.parametrize("git_owned", [False, True])
def test_configuration_policy_preserves_nested_projects_and_ignores_dependencies(
    tmp_path: pathlib.Path, git_owned: bool,
) -> None:
    repo = tmp_path / "nested-project"
    repo.mkdir()
    if git_owned:
        subprocess.run(["git", "init", "--quiet", str(repo)], check=True)
    files = {
        "application/pyproject.toml": (
            '[project]\nname="application"\nversion="0.1.0"\nrequires-python=">=3.14"\n'
            '[tool.uv.workspace]\nmembers=["packages/*"]\n'
        ),
        "application/packages/member/pyproject.toml": (
            '[project]\nname="application-member"\nversion="0.1.0"\nrequires-python=">=3.14"\n'
        ),
        "application/package.json": "{}\n",
        "application/package-lock.json": "{}\n",
        "scripts/.markdownlint.json": "{}\n",
        "scripts/node_modules/vendor/requirements.txt": "vendor\n",
        "scripts/.venv/requirements.txt": "third-party\n",
        "build/requirements.txt": "output\n",
        "application/test_application.py": "def test_application():\n    pass\n",
        ".gitignore": ".local-cache/\n",
    }
    for relative, content in files.items():
        destination = repo / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8")
    locked = subprocess.run(
        ["uv", "lock", "--offline", "--no-python-downloads", "--python", sys.executable,
         "--project", str(repo / "application")],
        capture_output=True, text=True, check=False,
    )
    assert locked.returncode == 0, locked.stdout + locked.stderr
    files["application/uv.lock"] = (repo / "application/uv.lock").read_text()
    assert not (repo / "application/packages/member/uv.lock").exists()
    if git_owned:
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        (repo / ".local-cache").mkdir()
        (repo / ".local-cache/requirements.txt").write_text("ignored\n")
        (repo / ".local-cache/test_generated.py").write_text("raise AssertionError\n")
    environment = importlib.import_module("ceratops_repo_compatibility_engine.validation_environment")
    contracts = importlib.import_module("ceratops_repo_compatibility_engine.compatibility_contract")
    contract = contracts.load_compatibility_contract()
    test_script = importlib.import_module("ceratops_repo_compatibility_engine.generate_test_script")
    assert test_script.discover_python_tests(repo, contract["python_test_detection"]) == [
        "application/test_application.py",
    ]
    for _ in range(2):
        assert environment.repository_configuration_errors(repo, contract) == []
        assert {name: (repo / name).read_text() for name in files} == files
    # Git must not hide a newly created, untracked first-party declaration.
    (repo / "application/requirements.txt").write_text("requests\n")
    assert any("application/requirements.txt" in error
               for error in environment.repository_configuration_errors(repo, contract))


@pytest.mark.parametrize("boundary", ["before", "after"])
def test_configuration_inventory_interruption_leaves_no_target_effects(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, boundary: str,
) -> None:
    repo = tmp_path / "interrupted-inventory"
    repo.mkdir()
    (repo / "README.md").write_text("# Preserve me\n")
    environment = importlib.import_module("ceratops_repo_compatibility_engine.validation_environment")
    contracts = importlib.import_module("ceratops_repo_compatibility_engine.compatibility_contract")
    contract = contracts.load_compatibility_contract()
    original_run = environment.subprocess.run

    def interrupted(*args: Any, **kwargs: Any) -> Any:
        if boundary == "after":
            original_run(*args, **kwargs)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(environment.subprocess, "run", interrupted)
        with pytest.raises(KeyboardInterrupt):
            environment.runtime_files(repo, REPOSITORY_LIFECYCLE_SOURCE, contract, [])
    assert [p.name for p in repo.iterdir()] == ["README.md"]
    for _ in range(2):
        planned = environment.runtime_files(repo, REPOSITORY_LIFECYCLE_SOURCE, contract, [])
        assert repo / "scripts/pyproject.toml" in planned
        assert [p.name for p in repo.iterdir()] == ["README.md"]
        assert (repo / "README.md").read_text() == "# Preserve me\n"
