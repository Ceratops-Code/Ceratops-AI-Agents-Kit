from __future__ import annotations

import json
import os
import pathlib
import runpy
import shlex
import shutil
import subprocess
import sys
import tomllib

import pytest

from tests.skill_lifecycle.support import (
    BOOTSTRAP,
    INSTALLER_TEMPLATE,
    LIVE_SECTION_MANIFEST,
    SECTION_MANIFEST_TEMPLATE,
    VALIDATOR,
    add_action_sections,
    install_packet_checker,
    load_source_validator,
    prepare_skill_source,
    write_multi_action_skill,
)
from tests.support.repositories import (
    ROOT,
    create_compatible_repo,
    run_git,
)

CONSISTENCY_REVIEW_PACKET = (
    ROOT
    / "skills"
    / "ceratops-skill-lifecycle"
    / "scripts"
    / "skills-consistency-review-packet.py"
)


def write_profile_roots(installed: pathlib.Path) -> pathlib.Path:
    install_packet_checker(installed)
    config = installed.parent.parent / "config.toml"
    values = {"CERATOPS_PROJECTS_ROOT": str(config.parent / "projects"),
              "CERATOPS_TASK_TEMP_ROOT": str(config.parent / "tmp")}
    config.write_text("[shell_environment_policy.set]\n" + "".join(
        name + " = " + json.dumps(value) + "\n" for name, value in values.items()
    ), encoding="utf-8")
    return config


def test_consistency_review_packet_resolves_one_installed_skill(
    tmp_path: pathlib.Path,
) -> None:
    skill = "ceratops-task-lifecycle"
    installed = tmp_path / "installed" / skill
    installed.mkdir(parents=True)
    write_profile_roots(installed)
    source_manifest = json.loads(
        (ROOT / "skills" / "skill-sections.json").read_text(encoding="utf-8")
    )
    (installed / ".runtime-manifest.json").write_text(
        json.dumps(
            {
                "schema": "ceratops-runtime-skill.v3",
                "skill": skill,
                "runtime_source_id": source_manifest["runtime_source_id"],
                "source_path": f"skills/{skill}",
                "source_repository_root": str(ROOT),
                "source_commit": run_git(ROOT, "rev-parse", "HEAD").stdout.strip(),
                "validation_profile": source_manifest["validation_profile"],
                "payload_patterns": [],
            }
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    automations = tmp_path / "automations" / "status-review"
    automations.mkdir(parents=True)
    consumer = automations / "automation.toml"
    consumer.write_text(
        'name = "Status review"\nprompt = "Use $ceratops-task-lifecycle worktree-status."\n',
        encoding="utf-8",
        newline="\n",
    )
    output = tmp_path / "packet.json"

    result = subprocess.run(
        [
            sys.executable,
            str(CONSISTENCY_REVIEW_PACKET),
            "--skill",
            skill,
            "--repo-root",
            str(ROOT),
            "--installed-skill",
            str(installed),
            "--automation-root",
            str(tmp_path / "automations"),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "OK"
    packet = json.loads(output.read_text(encoding="utf-8"))
    assert packet["schema"] == "ceratops-skills-consistency-review-packet.v1"
    assert packet["identity"]["skill"] == skill
    assert packet["validator"]["status"] == "passed"
    assert "scripts/collect-worktree-status.py" in packet["surfaces"]["helpers"]
    assert packet["surfaces"]["automation_consumers"] == [str(consumer.resolve())]
    assert packet["blockers"] == []
    assert packet["codex_configuration"]["status"] == "passed"


def test_consistency_review_packet_uses_tracked_helpers_and_repo_resources(
    tmp_path: pathlib.Path,
) -> None:
    repo = tmp_path / "source"
    skill = "alpha-tool"
    create_compatible_repo(repo, "test-source", [skill, "beta-tool"])
    source_skill = repo / "skills" / skill
    scripts = source_skill / "scripts"
    scripts.mkdir()
    (scripts / "helper.py").write_text("print('tracked')\n", encoding="utf-8")
    shared_resource = (
        repo / "skills" / "beta-tool" / "references" / "contracts" / "shared.json"
    )
    shared_resource.parent.mkdir(parents=True)
    shared_resource.write_text("{}\n", encoding="utf-8")
    (source_skill / "SKILL.md").write_text(
        (source_skill / "SKILL.md").read_text(encoding="utf-8")
        + "\nUse `skills/beta-tool/references/contracts/shared.json`.\n",
        encoding="utf-8",
        newline="\n",
    )
    validator = (
        repo
        / "skills"
        / "ceratops-skill-lifecycle"
        / "scripts"
        / "skills-consistency-source-validator.py"
    )
    validator.parent.mkdir(parents=True)
    validator.write_text("raise SystemExit(0)\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    assert run_git(repo, "-c", "user.name=Tests", "-c", "user.email=tests@example.invalid",
                   "commit", "-m", "Recorded skill source").returncode == 0

    (scripts / "untracked.py").write_text("print('untracked')\n", encoding="utf-8")
    cache = scripts / "__pycache__"
    cache.mkdir()
    (cache / "helper.pyc").write_bytes(b"generated-cache")
    installed = tmp_path / "installed" / skill
    installed.mkdir(parents=True)
    write_profile_roots(installed)
    (installed / ".runtime-manifest.json").write_text(
        json.dumps(
            {
                "schema": "ceratops-runtime-skill.v3",
                "skill": skill,
                "runtime_source_id": "test-source",
                "source_path": f"skills/{skill}",
                "source_repository_root": str(repo),
                "source_commit": run_git(repo, "rev-parse", "HEAD").stdout.strip(),
                "validation_profile": "ceratops-compatible",
                "payload_patterns": [],
            }
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    output = tmp_path / "packet.json"

    result = subprocess.run(
        [
            sys.executable,
            str(CONSISTENCY_REVIEW_PACKET),
            "--skill",
            skill,
            "--repo-root",
            str(repo),
            "--installed-skill",
            str(installed),
            "--output",
            str(output),
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    packet = json.loads(output.read_text(encoding="utf-8"))
    assert packet["surfaces"]["helpers"] == ["scripts/helper.py"]
    assert packet["surfaces"]["resources"] == [
        "skills/beta-tool/references/contracts/shared.json"
    ]
    assert packet["blockers"] == []


@pytest.mark.parametrize("renderer", [BOOTSTRAP, INSTALLER_TEMPLATE], ids=["repository", "compatible"])
def test_bootstrap_native_roots_preserve_profile_and_repeat(tmp_path, renderer):
    repo = tmp_path / "source"
    create_compatible_repo(repo, "test-source", ["alpha-tool"])
    prepare_skill_source(repo)
    profile = tmp_path / "profile"
    profile.mkdir()
    config = profile / "config.toml"
    chosen = tmp_path / "chosen projects"
    original = (
        "# retained comment\r\n[features]\r\nhooks = false\r\n"
        "[shell_environment_policy.set]\r\nUNRELATED = 'kept'\r\n"
        "CERATOPS_PROJECTS_ROOT = " + json.dumps(str(chosen)) + " # custom root\r\n"
    ).encode()
    config.write_bytes(original)
    abandoned = profile / "skills" / (".ceratops-bootstrap-stage-" + "a" * 32)
    abandoned.mkdir(parents=True)
    (abandoned / "old-output").write_text("orphan", encoding="utf-8")
    retained = profile / "skills" / ".retained.txt"
    retained.write_text("user data", encoding="utf-8")
    argv = [sys.executable, str(renderer), "--repo-root", str(repo),
            "--install-root", str(profile / "skills")]
    for _ in range(2):
        result = subprocess.run(argv, capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "OK"
        if _ == 0:
            first = config.read_bytes()
            timestamp = config.stat().st_mtime_ns
        else:
            assert config.read_bytes() == first and config.stat().st_mtime_ns == timestamp
    document = tomllib.loads(config.read_text())
    assert document["features"] == {"hooks": False}
    settings = document["shell_environment_policy"]["set"]
    assert settings == {"UNRELATED": "kept", "CERATOPS_PROJECTS_ROOT": str(chosen),
                        "CERATOPS_TASK_TEMP_ROOT": str(chosen / "tmp")}
    assert b"# retained comment\r\n" in first and b"# custom root\r\n" in first
    assert first.count(b"\r\n") == first.count(b"\n")
    assert not chosen.exists() and not (profile / "hooks.json").exists()
    assert not abandoned.exists() and retained.read_text() == "user data"
    audit = runpy.run_path(str(CONSISTENCY_REVIEW_PACKET))
    blockers: list[str] = []
    evidence = audit["configured_root_settings"](profile / "skills" / "alpha-tool", blockers)
    assert evidence["status"] == "passed" and blockers == []


@pytest.mark.parametrize("renderer", [BOOTSTRAP, INSTALLER_TEMPLATE], ids=["repository", "compatible"])
@pytest.mark.parametrize("invalid", ["malformed", "scalar", "relative", "empty", "overlap"])
def test_bootstrap_bad_native_roots_stop_before_installation(tmp_path, renderer, invalid):
    repo = tmp_path / "source"
    create_compatible_repo(repo, "test-source", ["alpha-tool"])
    profile = tmp_path / "profile"
    profile.mkdir()
    config = profile / "config.toml"
    content = {
        "malformed": "[broken",
        "scalar": "shell_environment_policy = 1\n",
        "relative": '[shell_environment_policy.set]\nCERATOPS_PROJECTS_ROOT = "relative"\n',
        "empty": '[shell_environment_policy.set]\nCERATOPS_TASK_TEMP_ROOT = ""\n',
        "overlap": "[shell_environment_policy.set]\nCERATOPS_TASK_TEMP_ROOT = "
                   + json.dumps(str(repo.parent)) + "\n",
    }[invalid].encode()
    config.write_bytes(content)
    result = subprocess.run([
        sys.executable, str(renderer), "--repo-root", str(repo),
        "--install-root", str(profile / "skills"),
    ], capture_output=True, text=True, check=False)
    assert result.returncode == 1 and str(config) in result.stderr
    assert config.read_bytes() == content and not (profile / "skills").exists()


@pytest.mark.parametrize("renderer", [BOOTSTRAP, INSTALLER_TEMPLATE], ids=["repository", "compatible"])
def test_bootstrap_native_roots_use_primary_checkout_and_explicit_environment(tmp_path, renderer, monkeypatch):
    repo = tmp_path / "source"
    create_compatible_repo(repo, "test-source", ["alpha-tool"])
    for arguments in (("init", "-b", "main"), ("config", "user.email", "tests@example.invalid"),
                      ("config", "user.name", "Root tests"), ("add", "."),
                      ("commit", "--allow-empty", "-m", "fixture")):
        assert run_git(repo, *arguments).returncode == 0
    linked = tmp_path / "worktrees" / repo.name / "task"
    assert run_git(repo, "worktree", "add", "-b", "task", str(linked)).returncode == 0
    installer = runpy.run_path(str(renderer))
    destination = tmp_path / "profile" / "skills"
    plan = installer["prepare_codex_root_settings"](linked, destination)
    defaults = tomllib.loads(plan[2].decode())["shell_environment_policy"]["set"]
    assert defaults == {"CERATOPS_PROJECTS_ROOT": str(repo.parent),
                        "CERATOPS_TASK_TEMP_ROOT": str(repo.parent / "tmp")}
    monkeypatch.setenv("CERATOPS_PROJECTS_ROOT", str(tmp_path / "ci projects"))
    monkeypatch.setenv("CERATOPS_TASK_TEMP_ROOT", str(tmp_path / "runner temporary"))
    plan = installer["prepare_codex_root_settings"](linked, destination)
    explicit = tomllib.loads(plan[2].decode())["shell_environment_policy"]["set"]
    assert explicit["CERATOPS_PROJECTS_ROOT"] == str(tmp_path / "ci projects")
    assert explicit["CERATOPS_TASK_TEMP_ROOT"] == str(tmp_path / "runner temporary")
    assert not destination.parent.exists()


@pytest.mark.parametrize("renderer", [BOOTSTRAP, INSTALLER_TEMPLATE], ids=["repository", "compatible"])
@pytest.mark.parametrize("effect", ["copytree", "write_bytes", "replace"])
@pytest.mark.parametrize("after", [False, True])
def test_bootstrap_native_roots_repeat_after_interrupted_effect(tmp_path, monkeypatch, renderer, effect, after):
    repo = tmp_path / "source"
    create_compatible_repo(repo, "test-source", ["alpha-tool"])
    prepare_skill_source(repo)
    profile = tmp_path / "profile"
    destination = profile / "skills"
    installer = runpy.run_path(str(renderer))
    monkeypatch.setattr(sys, "argv", [str(renderer), "--repo-root", str(repo),
                                    "--install-root", str(destination)])
    owner = {"copytree": shutil, "write_bytes": pathlib.Path, "replace": os}[effect]
    original = getattr(owner, effect)

    def interrupted(*args, **kwargs):
        target = pathlib.Path(args[1] if effect in {"copytree", "replace"} else args[0])
        selected = target == destination / "alpha-tool" if effect == "copytree" else (
            target == profile / "config.toml" if effect == "replace" else target.name == "_config.toml"
        )
        if not selected:
            return original(*args, **kwargs)
        if after:
            original(*args, **kwargs)
        raise KeyboardInterrupt("bootstrap effect interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(owner, effect, interrupted)
        with pytest.raises(KeyboardInterrupt):
            installer["main"]()
    for _ in range(2):
        assert installer["main"]() == 0
    roots = tomllib.loads((profile / "config.toml").read_text())["shell_environment_policy"]["set"]
    assert roots["CERATOPS_PROJECTS_ROOT"] == str(repo.parent)
    assert roots["CERATOPS_TASK_TEMP_ROOT"] == str(repo.parent / "tmp")
    assert not (destination / ".ceratops-bootstrap.lock").exists()
    assert not list(destination.glob(".ceratops-bootstrap-stage-*"))


@pytest.mark.parametrize("problem", ["missing-file", "malformed", "missing-key", "empty", "relative", "wrong-type"])
def test_skills_audit_requires_roots_in_native_config_even_when_inherited(tmp_path, monkeypatch, problem):
    installed = tmp_path / "skills" / "alpha-tool"
    installed.mkdir(parents=True)
    config = write_profile_roots(installed)
    values: dict[str, object] = {"CERATOPS_PROJECTS_ROOT": str(tmp_path / "projects"),
                                "CERATOPS_TASK_TEMP_ROOT": str(tmp_path / "tmp")}
    for name, value in values.items():
        monkeypatch.setenv(name, str(value))
    if problem == "missing-file":
        config.unlink()
    elif problem == "malformed":
        config.write_text("[broken", encoding="utf-8")
    else:
        if problem == "missing-key":
            values.pop("CERATOPS_TASK_TEMP_ROOT")
        else:
            values["CERATOPS_TASK_TEMP_ROOT"] = {"empty": "", "relative": "tmp", "wrong-type": 42}[problem]
        config.write_text("[shell_environment_policy.set]\n" + "".join(
            name + " = " + json.dumps(value) + "\n" for name, value in values.items()
        ), encoding="utf-8")
    before = config.read_bytes() if config.exists() else None
    audit = runpy.run_path(str(CONSISTENCY_REVIEW_PACKET))
    blockers: list[str] = []
    evidence = audit["configured_root_settings"](installed, blockers)
    assert evidence["status"] == "failed" and blockers and str(config) in blockers[0]
    assert (config.read_bytes() if config.exists() else None) == before


@pytest.mark.parametrize("renderer", [BOOTSTRAP, INSTALLER_TEMPLATE], ids=["repository", "compatible"])
def test_bootstrap_native_roots_preserve_concurrent_profile_changes(tmp_path, renderer, monkeypatch, capsys):
    repo = tmp_path / "source"
    create_compatible_repo(repo, "test-source", ["alpha-tool"])
    prepare_skill_source(repo)
    profile = tmp_path / "profile"
    profile.mkdir()
    config = profile / "config.toml"
    config.write_text("[features]\nhooks = false\n", encoding="utf-8")
    concurrent = "[features]\nhooks = true # concurrent Codex edit\n"
    destination = profile / "skills"
    installer = runpy.run_path(str(renderer))
    monkeypatch.setattr(sys, "argv", [str(renderer), "--repo-root", str(repo),
                                    "--install-root", str(destination)])
    original = shutil.copytree

    def concurrent_edit(source, target, *args, **kwargs):
        result = original(source, target, *args, **kwargs)
        if pathlib.Path(target) == destination / "alpha-tool":
            config.write_text(concurrent, encoding="utf-8")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "copytree", concurrent_edit)
        assert installer["main"]() == 1
    assert config.read_text() == concurrent
    assert "changed during installation" in capsys.readouterr().err
    assert installer["main"]() == 0
    document = tomllib.loads(config.read_text())
    assert document["features"]["hooks"] is True
    assert document["shell_environment_policy"]["set"]["CERATOPS_PROJECTS_ROOT"] == str(repo.parent)


@pytest.mark.parametrize("failure", ["exit", "spawn"])
def test_bootstrap_native_root_failure_keeps_git_invocation_and_streams(tmp_path, monkeypatch, capsys, failure):
    repo = tmp_path / "source"
    create_compatible_repo(repo, "test-source", ["alpha-tool"])
    destination = tmp_path / "profile" / "skills"
    installer = runpy.run_path(str(BOOTSTRAP))
    monkeypatch.setattr(sys, "argv", [str(BOOTSTRAP), "--repo-root", str(repo),
                                    "--install-root", str(destination)])

    def failed(argv, **kwargs):
        if failure == "spawn":
            raise OSError("Git spawn failed")
        return subprocess.CompletedProcess(argv, 7, "captured-output", "captured-error")

    monkeypatch.setattr(subprocess, "run", failed)
    assert installer["main"]() == 1
    error = capsys.readouterr().err
    assert "Codex root settings" in error and str(destination.parent / "config.toml") in error
    assert "command=['git'" in error and repr(str(repo)) in error
    if failure == "exit":
        assert "exit_code=7" in error and "captured-output" in error and "captured-error" in error
    else:
        assert "exit_code=<unavailable>" in error and "stdout=<absent>" in error and "stderr=<absent>" in error
    assert not destination.parent.exists()


@pytest.mark.parametrize(
    ("command", "error"),
    [
        ("uv run --project scripts --locked python scripts/check.py --worktree", None),
        ("uv run --project scripts --locked python skills/alpha-tool/scripts/check.py", None),
        ("python scripts/check.py", None),
        ("uv run --project scripts --locked python scripts/missing.py", "missing script"),
        ("uv run scripts/check.py", "unsupported command form"),
        ("uv run --project scripts --locked python scripts/../outside.py", "non-portable script path"),
        ("uv run --locked /outside/check.py", "unsupported command form"),
    ],
)
def test_manifest_maintenance_commands_validate_locked_uv_script_targets(
    tmp_path: pathlib.Path, command: str, error: str | None,
) -> None:
    for relative in ("scripts/check.py", "skills/alpha-tool/scripts/check.py"):
        script = tmp_path / relative
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("print('OK')\n", encoding="utf-8")
    validator = load_source_validator(tmp_path / "skills")
    check = validator["validate_workflow_target"]
    check.__globals__["ROOT"] = tmp_path
    errors = check(command, {"alpha-tool"})
    if error is None:
        assert errors == []
    else:
        assert len(errors) == 1 and error in errors[0]


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("execution.source_validator", "scripts/missing.py", "source_validator must be"),
        ("execution.skill_validation_command", [123, None], "is not of type 'string'"),
        ("execution.full_validation_command", "python scripts/missing.py --mode full", "full_validation_command must declare"),
        ("execution.section_validation_command", "python skills/ceratops-skill-lifecycle/scripts/skills-consistency-source-validator.py --mode full", "section_validation_command must declare"),
        ("execution.skill_validation_command", "python skills/ceratops-skill-lifecycle/scripts/skills-consistency-source-validator.py --mode skill", "skill_validation_command must declare"),
        ("execution.runtime_inventory_command", "python skills/ceratops-skill-lifecycle/scripts/runtime/install-managed-skills.py --skill example", "runtime_inventory_command must declare"),
        ("execution.full_validation_command", "python 'unterminated", "full_validation_command must declare"),
        ("execution.full_validation_command", "python skills/ceratops-skill-lifecycle/scripts/skills-consistency-source-validator.py --mode full; echo OK", "full_validation_command must declare"),
        ("execution.extra_command", "python scripts/other.py", "Additional properties"),
        ("execution.result_contract", ["OK"], "is not of type 'string'"),
        ("execution", {}, "is a required property"),
        ("unexpected", True, "Additional properties"),
        ("parameters.validation_mode.default", "sections", "'full' was expected"),
        ("parameters.skill_name.extra", True, "Additional properties"),
        ("remediation_policy.apply_flag", "--apply", "None was expected"),
        ("remediation_policy.ai_agent_check_ids", [], "should be non-empty"),
        ("checks.0.pass_condition", {}, "is not of type 'string'"),
        ("checks.0.id", "skill.unknown", "is not one of"),
        ("checks.1.id", "skill.repository_identity_and_profile", "duplicate deterministic check ID"),
        ("source_docs_ref", "../../outside.json", "'skill-contract-source-docs.json' was expected"),
        ("non_deterministic_review_file", "other.json", "'skill-nondeterministic-contract.json' was expected"),
    ],
)
def test_skill_contract_rejects_unsupported_declarations(
    monkeypatch: pytest.MonkeyPatch, field: str, value: object, message: str,
) -> None:
    validator = load_source_validator(ROOT / "skills")
    check = validator["check_skill_deterministic_contract"]
    contract_path = ROOT / validator["SKILL_DETERMINISTIC_CONTRACT"]
    data = json.loads(contract_path.read_text(encoding="utf-8"))
    target = data
    parts = field.split(".")
    for part in parts[:-1]:
        target = target[int(part)] if isinstance(target, list) else target[part]
    target[parts[-1]] = value
    read_json = validator["read_json"]
    monkeypatch.setitem(check.__globals__, "read_json", lambda path: data if path == contract_path else read_json(path))
    assert any(message in error for error in check())


@pytest.mark.parametrize("mode", ["skill", "full", "sections"])
def test_skill_contract_validation_is_wired_to_owning_modes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], mode: str,
) -> None:
    validator = load_source_validator(ROOT / "skills")
    main = validator["main"]
    contract_path = ROOT / validator["SKILL_DETERMINISTIC_CONTRACT"]
    read_json = validator["read_json"]
    # A malformed root must become a reported contract error, not a crash or a
    # false pass from only checking remediation IDs. Sections remain independent.
    monkeypatch.setitem(main.__globals__, "read_json", lambda path: [] if path == contract_path else read_json(path))
    argv = ["--repo-root", str(ROOT), "--mode", mode]
    if mode == "skill":
        argv.extend(["--skill", "ceratops-skill-lifecycle"])
    result = main(argv)
    output = capsys.readouterr()
    if mode == "sections":
        assert result == 0, output.err
    else:
        assert result == 1 and "is not of type 'object'" in output.err


@pytest.mark.parametrize("missing", ["source", "inventory", "registry", "schema"])
def test_skill_contract_rejects_missing_declared_files(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, missing: str,
) -> None:
    validator = load_source_validator(tmp_path / "skills")
    check = validator["check_skill_deterministic_contract"]
    contract_relative = validator["SKILL_DETERMINISTIC_CONTRACT"]
    data = json.loads((ROOT / contract_relative).read_text(encoding="utf-8"))
    schema_relative = pathlib.Path("skills/ceratops-skill-lifecycle/references/schemas/skill-deterministic-contract.schema.json")
    fixtures = {
        "source": pathlib.Path(data["execution"]["source_validator"]),
        "inventory": pathlib.Path(shlex.split(data["execution"]["runtime_inventory_command"])[1]),
        "registry": contract_relative.parent / data["source_docs_ref"],
        "schema": schema_relative,
        "contract": contract_relative,
    }
    for key, relative in fixtures.items():
        if key == missing:
            continue
        destination = tmp_path / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((ROOT / relative).read_bytes())
    monkeypatch.setitem(check.__globals__, "ROOT", tmp_path)
    monkeypatch.setitem(check.__globals__, "LIFECYCLE_BUNDLE_ROOT", tmp_path / "skills/ceratops-skill-lifecycle")
    errors = check()
    assert errors and any(fixtures[missing].name in error for error in errors)


def test_skill_contract_commands_execute_the_declared_operations(tmp_path: pathlib.Path) -> None:
    validator = load_source_validator(ROOT / "skills")
    assert validator["check_skill_deterministic_contract"]() == []
    contract = json.loads((ROOT / validator["SKILL_DETERMINISTIC_CONTRACT"]).read_text(encoding="utf-8"))
    environment = dict(os.environ, CODEX_HOME=str(tmp_path / "codex"))
    (tmp_path / "codex/skills").mkdir(parents=True)
    inventory_path = tmp_path / "inventory.json"
    values = {"python": sys.executable, "<skill-name>": "ceratops-skill-lifecycle", "<caller-selected-file>": str(inventory_path)}
    for field in ("skill_validation_command", "full_validation_command", "section_validation_command", "runtime_inventory_command"):
        argv = [values.get(token, token) for token in shlex.split(contract["execution"][field])]
        result = subprocess.run(argv, cwd=ROOT, env=environment, capture_output=True, text=True, check=False)
        assert result.returncode == 0, (field, result.stderr)
        if field == "runtime_inventory_command":
            assert result.stdout.strip() == "OK"
            inventory = json.loads(inventory_path.read_text(encoding="utf-8"))
            assert inventory["status"] == "inventory" and inventory["managed"] == 0
        else:
            assert result.stdout.startswith("ok:")


def test_compatible_full_validation_accepts_arbitrary_skill_names(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "compatible"
    create_compatible_repo(repo, "example/compatible", ["alpha-tool"])

    result = subprocess.run(
        [sys.executable, str(VALIDATOR), "--repo-root", str(repo), "--mode", "full"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok: 1"


def test_source_validator_accepts_skill_readme_and_linked_root_row(
    tmp_path: pathlib.Path,
) -> None:
    repo = tmp_path / "compatible"
    create_compatible_repo(repo, "example/compatible", ["alpha-tool"])
    (repo / "skills" / "alpha-tool" / "README.md").write_text(
        "# Alpha Tool Design\n",
        encoding="utf-8",
        newline="\n",
    )
    root_readme = repo / "README.md"
    root_readme.write_text(
        root_readme.read_text(encoding="utf-8").replace(
            "| `alpha-tool` | Test skill. |",
            "| [`alpha-tool`](skills/alpha-tool/README.md) | Test skill. |",
        ),
        encoding="utf-8",
        newline="\n",
    )

    result = subprocess.run(
        [sys.executable, str(VALIDATOR), "--repo-root", str(repo), "--mode", "full"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok: 1"


def test_source_validator_ignores_shared_sections_directory(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "compatible"
    create_compatible_repo(repo, "example/compatible", ["alpha-tool"])

    result = subprocess.run(
        [sys.executable, str(VALIDATOR), "--repo-root", str(repo), "--mode", "sections"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok: sections 1"


def test_live_runtime_payloads_match_their_current_skill_owners() -> None:
    runtime_inputs = runpy.run_path(str(VALIDATOR.with_name("check_skill_runtime_inputs.py")))
    manifest = json.loads(LIVE_SECTION_MANIFEST.read_text(encoding="utf-8"))
    assert runtime_inputs["check_runtime_payloads"](
        ROOT, manifest, set(manifest["skills"]),
    ) == []


def test_skill_sections_template_contains_no_live_repository_inventory() -> None:
    template = json.loads(SECTION_MANIFEST_TEMPLATE.read_text(encoding="utf-8"))
    live = json.loads(LIVE_SECTION_MANIFEST.read_text(encoding="utf-8"))

    assert template == {
        "runtime_source_id": "",
        "validation_profile": "ceratops-compatible",
        "sections": {"core": "skills/sections/core.md"},
        "maintenance_workflows": {},
        "runtime_payloads": {},
        "python_runtime_skills": [],
        "skills": {},
        "actions": {},
    }
    assert live["runtime_source_id"]
    assert live["skills"]


def test_source_validator_rejects_section_drift_and_empty_source_identity(
    tmp_path: pathlib.Path,
) -> None:
    repo = tmp_path / "compatible"
    create_compatible_repo(repo, "example/compatible", ["alpha-tool"])
    (repo / "skills" / "sections" / "core.md").write_text(
        "# Drifted core\n",
        encoding="utf-8",
        newline="\n",
    )

    drifted = subprocess.run(
        [sys.executable, str(VALIDATOR), "--repo-root", str(repo), "--mode", "full"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert drifted.returncode == 1
    assert "canonical shared section differs" in drifted.stderr

    manifest_path = repo / "skills" / "skill-sections.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["runtime_source_id"] = ""
    manifest_path.write_text(
        json.dumps(manifest, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    result = subprocess.run(
        [sys.executable, str(VALIDATOR), "--repo-root", str(repo), "--mode", "sections"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert "runtime_source_id must be a nonempty string" in result.stderr


def test_source_validator_rejects_consecutive_name_hyphens(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "compatible"
    create_compatible_repo(repo, "example/compatible", ["alpha--tool"])

    result = subprocess.run(
        [sys.executable, str(VALIDATOR), "--repo-root", str(repo), "--mode", "full"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert "alpha--tool: invalid directory name" in result.stderr


@pytest.mark.parametrize(
    ("length", "expected_error"),
    [
        (0, "description must be nonempty"),
        (1, None),
        (39, None),
        (1024, None),
        (1025, "description exceeds 1024 characters"),
    ],
)
def test_source_validator_enforces_description_boundaries(
    tmp_path: pathlib.Path,
    length: int,
    expected_error: str | None,
) -> None:
    repo = tmp_path / "compatible"
    create_compatible_repo(repo, "example/compatible", ["alpha-tool"])
    skill_md = repo / "skills" / "alpha-tool" / "SKILL.md"
    lines = skill_md.read_text(encoding="utf-8").splitlines()
    seed = "Manage alpha tool workflows safely across compatible repositories. "
    description = (seed * (length // len(seed) + 1))[:length]
    lines[2] = f"description: {json.dumps(description)}"
    skill_md.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    result = subprocess.run(
        [sys.executable, str(VALIDATOR), "--repo-root", str(repo), "--mode", "full"],
        capture_output=True,
        text=True,
        check=False,
    )

    if expected_error is None:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode == 1
        assert expected_error in result.stderr


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        "interface:\n  display_name: Workflow Desk\n  short_description: Check product release evidence\n",
        "interface:\n  default_prompt: Use $alpha-tool\n",
        "interface:\n  default_prompt: Use $alpha-tool, then report the result.\n",
    ],
)
def test_source_validator_accepts_published_skill_format(
    tmp_path: pathlib.Path,
    metadata: str | None,
) -> None:
    repo = tmp_path / "ceratops"
    create_compatible_repo(repo, "example/compatible", ["alpha-tool"])
    manifest_path = repo / "skills" / "skill-sections.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["validation_profile"] = "ceratops"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    skill_md = repo / "skills" / "alpha-tool" / "SKILL.md"
    lines = skill_md.read_text(encoding="utf-8").splitlines()
    closing_marker = lines.index("---", 1)
    lines[closing_marker:] = [
        "license: Apache-2.0",
        "compatibility: Requires a local Git checkout.",
        "metadata:",
        "  owner: platform",
        "allowed-tools: Read Write",
        "---",
        "",
        "Stay within the selected repository and report the result.",
    ]
    skill_md.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    openai_yaml = skill_md.parent / "agents" / "openai.yaml"
    if metadata is None:
        openai_yaml.unlink()
    else:
        openai_yaml.write_text(metadata, encoding="utf-8", newline="\n")

    result = subprocess.run(
        [sys.executable, str(VALIDATOR), "--repo-root", str(repo), "--mode", "skill", "--skill", "alpha-tool"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("declaration", "expected_error"),
    [
        (["owner: platform"], "frontmatter has unsupported fields: owner"),
        (['compatibility: ""'], "compatibility must be nonempty"),
        ([f"compatibility: {'x' * 501}"], "compatibility exceeds 500 characters"),
        (["metadata:", "  owner: 7"], "metadata must map strings to strings"),
        (["allowed-tools:", "  - Read"], "allowed-tools must be a string"),
    ],
)
def test_source_validator_rejects_invalid_optional_frontmatter(
    tmp_path: pathlib.Path,
    declaration: list[str],
    expected_error: str,
) -> None:
    repo = tmp_path / "compatible"
    create_compatible_repo(repo, "example/compatible", ["alpha-tool"])
    skill_md = repo / "skills" / "alpha-tool" / "SKILL.md"
    lines = skill_md.read_text(encoding="utf-8").splitlines()
    closing_marker = lines.index("---", 1)
    lines[closing_marker:closing_marker] = declaration
    skill_md.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

    result = subprocess.run(
        [sys.executable, str(VALIDATOR), "--repo-root", str(repo), "--mode", "full"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert expected_error in result.stderr


@pytest.mark.parametrize(
    ("profile", "implicit_invocation", "expected_error"),
    [
        ("ceratops", True, None),
        ("ceratops", False, "policy.allow_implicit_invocation must be true"),
        ("ceratops-compatible", False, None),
    ],
)
def test_source_validator_checks_optional_openai_metadata_and_invocation(
    tmp_path: pathlib.Path,
    profile: str,
    implicit_invocation: bool,
    expected_error: str | None,
) -> None:
    repo = tmp_path / "skills-repo"
    create_compatible_repo(repo, "example/compatible", ["alpha-tool"])
    manifest_path = repo / "skills" / "skill-sections.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["validation_profile"] = profile
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    openai_yaml = repo / "skills" / "alpha-tool" / "agents" / "openai.yaml"
    openai_yaml.write_text(
        "dependencies:\n"
        + "  tools:\n"
        + "    - type: mcp\n"
        + "      value: github\n"
        + "      description: GitHub MCP server\n"
        + "      transport: streamable_http\n"
        + "policy:\n"
        + f"  allow_implicit_invocation: {str(implicit_invocation).lower()}\n",
        encoding="utf-8",
        newline="\n",
    )

    result = subprocess.run(
        [sys.executable, str(VALIDATOR), "--repo-root", str(repo), "--mode", "skill", "--skill", "alpha-tool"],
        capture_output=True,
        text=True,
        check=False,
    )

    if expected_error is None:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode == 1
        assert expected_error in result.stderr


@pytest.mark.parametrize(
    ("declaration", "expected_error"),
    [
        (
            "interface:\n  default_prompt: Use $alpha-tool-extra\n",
            "default_prompt should mention $alpha-tool",
        ),
        (
            "interface:\n  default_prompt: Use alpha-tool\n",
            "default_prompt should mention $alpha-tool",
        ),
        (
            "dependencies:\n  tools: {}\n",
            "openai.yaml dependencies.tools must be an array",
        ),
        (
            "dependencies:\n  tools:\n    - type: http\n      value: github\n",
            "openai.yaml dependencies.tools[0].type must be mcp",
        ),
        (
            'policy:\n  allow_implicit_invocation: "yes"\n',
            "openai.yaml policy.allow_implicit_invocation must be Boolean",
        ),
    ],
)
def test_source_validator_rejects_invalid_openai_optional_metadata(
    tmp_path: pathlib.Path,
    declaration: str,
    expected_error: str,
) -> None:
    repo = tmp_path / "compatible"
    create_compatible_repo(repo, "example/compatible", ["alpha-tool"])
    openai_yaml = repo / "skills" / "alpha-tool" / "agents" / "openai.yaml"
    openai_yaml.write_text(
        openai_yaml.read_text(encoding="utf-8") + declaration,
        encoding="utf-8",
        newline="\n",
    )

    result = subprocess.run(
        [sys.executable, str(VALIDATOR), "--repo-root", str(repo), "--mode", "full"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert expected_error in result.stderr


def test_openai_example_comparison_is_not_a_per_skill_check() -> None:
    contract = json.loads(
        (
            ROOT
            / "skills"
            / "ceratops-skill-lifecycle"
            / "references"
            / "contracts"
            / "skill-nondeterministic-contract.json"
        ).read_text(encoding="utf-8")
    )
    check_ids = {check["id"] for check in contract["checks"]}
    assert "ND.skill.openai-example-comparison" not in check_ids

    action_root = (
        ROOT / "skills" / "ceratops-skill-lifecycle" / "references"
    )
    ownership_phrase = "installed OpenAI skill examples"
    assert ownership_phrase in (
        action_root / "skills-contract-review.md"
    ).read_text(encoding="utf-8")
    assert ownership_phrase not in (
        action_root / "skills-consistency-review.md"
    ).read_text(encoding="utf-8")


def test_multi_action_membership_is_owned_by_the_skill_index(
    tmp_path: pathlib.Path,
) -> None:
    skills_dir = tmp_path / "skills"
    write_multi_action_skill(
        skills_dir,
        "ceratops-repo-lifecycle",
        ["references/merge-pr.md", "references/new-command.md"],
        {
            "references/merge-pr.md": "# Merge PR Action\n\nMerge the ready pull request.\n",
            "references/new-command.md": "# New Command Action\n\nRun the new command.\n",
        },
    )
    validator = load_source_validator(skills_dir)
    manifest = {
        "skills": {
            "ceratops-repo-lifecycle": ["multi-action-skill"],
        }
    }

    assert validator["check_multi_action_skill_contract"](manifest) == []


def test_multi_action_contract_rejects_structural_drift(
    tmp_path: pathlib.Path,
) -> None:
    skills_dir = tmp_path / "skills"
    write_multi_action_skill(
        skills_dir,
        "example-lifecycle",
        [
            "references/first.md",
            "references/first.md",
            "references/missing.md",
        ],
        {
            "references/first.md": "---\n# First Action\n",
            "references/orphan.md": "# Orphan Action\n",
        },
    )
    validator = load_source_validator(skills_dir)
    manifest = {"skills": {"example-lifecycle": ["multi-action-skill"]}}

    errors = validator["check_multi_action_skill_contract"](manifest)

    assert "example-lifecycle: duplicate action reference references/first.md" in errors
    assert "example-lifecycle: missing action reference references/missing.md" in errors
    assert (
        "example-lifecycle: references/first.md still looks like a standalone skill"
        in errors
    )
    assert "example-lifecycle: unlisted action reference references/orphan.md" in errors


def test_full_validation_excludes_git_ignored_files(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "compatible"
    create_compatible_repo(repo, "example/compatible", ["alpha-tool"])
    subprocess.run(
        ["git", "init", "--quiet", str(repo)],
        capture_output=True,
        text=True,
        check=True,
    )
    (repo / ".gitignore").write_text(
        ".venv/\nignored-output/\n",
        encoding="utf-8",
        newline="\n",
    )
    for ignored_dir in (repo / ".venv", repo / "ignored-output"):
        ignored_dir.mkdir()
        private_path = chr(92).join(("C:", "Users", "fixture", "generated"))
        (ignored_dir / "generated.md").write_text(
            f"{private_path}\nUse $" + "unknown-skill.\n",
            encoding="utf-8",
            newline="\n",
        )
    (repo / "executable.py").write_text(
        "REFERENCE = '$unknown-skill'\n",
        encoding="utf-8",
        newline="\n",
    )
    summary = repo / ".ceratops/check_summary.json"
    summary.write_text(json.dumps({"checks": [{"name": "test_prompt[Use $unknown-skill]"}]}))
    assert run_git(repo, "add", ".ceratops/check_summary.json").returncode == 0

    result = subprocess.run(
        [sys.executable, str(VALIDATOR), "--repo-root", str(repo), "--mode", "full"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok: 1"

    instructions = summary.with_name("instructions.json")
    instructions.write_text(json.dumps({"prompt": "Use $unknown-skill"}))
    blocked = subprocess.run(result.args, capture_output=True, text=True, check=False)
    assert blocked.returncode != 0
    assert "instructions.json: unknown skill reference $unknown-skill" in blocked.stderr
    assert "check_summary.json" not in blocked.stderr


def test_full_validation_scans_manifest_runtime_inputs_only(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "compatible"
    create_compatible_repo(repo, "example/compatible", ["alpha-tool"])
    runtime_input = repo / "runtime-note.md"
    private_path = chr(92).join(("C:", "Users", "fixture", "private-source"))
    runtime_input.write_text(
        f"Generated from {private_path}.\n",
        encoding="utf-8",
        newline="\n",
    )

    unlisted = subprocess.run(
        [sys.executable, str(VALIDATOR), "--repo-root", str(repo), "--mode", "full"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert unlisted.returncode == 0, unlisted.stderr

    manifest_path = repo / "skills" / "skill-sections.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["runtime_payloads"] = {
        "alpha-tool": [
            {
                "source": "runtime-note.md",
                "target": "references/runtime-note.md",
            }
        ]
    }
    manifest_path.write_text(
        json.dumps(manifest, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )

    listed = subprocess.run(
        [sys.executable, str(VALIDATOR), "--repo-root", str(repo), "--mode", "full"],
        capture_output=True,
        text=True,
        check=False,
    )

    assert listed.returncode == 1
    assert "runtime-note.md: high-confidence secret or private path pattern" in listed.stderr


@pytest.mark.parametrize("mode", ["sections", "skill", "full"])
def test_source_validation_covers_action_assignments(tmp_path: pathlib.Path, mode: str) -> None:
    repo = tmp_path / "compatible"
    create_compatible_repo(repo, "example/actions", ["alpha-tool", "beta-tool"])
    manifest = add_action_sections(repo)
    command = [sys.executable, str(VALIDATOR), "--repo-root", str(repo), "--mode", mode]
    if mode == "skill":
        command.extend(["--skill", "alpha-tool"])
    valid = subprocess.run(command, capture_output=True, text=True, check=False)
    assert valid.returncode == 0, valid.stderr
    manifest["actions"]["alpha-tool"]["references/review.md"] = ["missing"]
    (repo / "skills/skill-sections.json").write_text(json.dumps(manifest), encoding="utf-8")
    invalid = subprocess.run(command, capture_output=True, text=True, check=False)
    assert invalid.returncode != 0
    assert "unknown section assignment" in invalid.stderr
    runtime_inputs = runpy.run_path(str(VALIDATOR.with_name("check_skill_runtime_inputs.py")))
    manifest["actions"]["alpha-tool"]["references/review.md"] = ["review-policy"]
    inputs = runtime_inputs["manifest_runtime_input_paths"](repo, manifest, [repo / "skills/alpha-tool", repo / "skills/beta-tool"], {"alpha-tool"})
    assert repo / "skills/sections/review-policy.md" in inputs
    assert repo / "skills/sections/review-extra.md" not in inputs


@pytest.mark.parametrize("mode", ["sections", "skill", "full"])
@pytest.mark.parametrize("content", [b"{", b"[]", b"null", b'"text"', b"\xff"])
def test_source_checker_reports_malformed_manifest(
    tmp_path: pathlib.Path, mode: str, content: bytes,
) -> None:
    repo = tmp_path / "source"
    create_compatible_repo(repo, "example/malformed", ["alpha-tool"])
    (repo / "skills/skill-sections.json").write_bytes(content)
    command = [sys.executable, str(VALIDATOR), "--repo-root", str(repo), "--mode", mode]
    if mode == "skill":
        command.extend(["--skill", "alpha-tool"])
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode == 1
    assert "skills/skill-sections.json: cannot read manifest" in result.stderr
    assert "Traceback" not in result.stderr
    assert not result.stdout


@pytest.mark.parametrize("mode", ["sections", "skill", "full"])
@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("validation_profile", [], "validation_profile must be"),
        ("skills", {"alpha-tool": [{}]}, "section assignment"),
        ("sections", [], "sections must be an object"),
    ],
)
def test_source_checker_reports_malformed_manifest_fields(
    tmp_path: pathlib.Path, mode: str, field: str, value: object, message: str,
) -> None:
    repo = tmp_path / "source"
    create_compatible_repo(repo, "example/shape", ["alpha-tool"])
    manifest_path = repo / "skills/skill-sections.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest[field] = value
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    command = [sys.executable, str(VALIDATOR), "--repo-root", str(repo), "--mode", mode]
    if mode == "skill":
        command.extend(["--skill", "alpha-tool"])
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode == 1
    assert message in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("mode", ["sections", "skill", "full"])
def test_source_checker_reports_independent_unreadable_skills(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], mode: str,
) -> None:
    repo = tmp_path / "source"
    create_compatible_repo(repo, "example/unreadable", ["alpha-tool", "beta-tool"])
    checker = load_source_validator(repo / "skills")
    original_read = pathlib.Path.read_text
    unreadable = {repo / "skills" / name / "SKILL.md" for name in ("alpha-tool", "beta-tool")}

    def read_source(path: pathlib.Path, *args, **kwargs):
        if path in unreadable:
            raise OSError("fixture read failure")
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", read_source)
    arguments = ["--repo-root", str(repo), "--mode", mode]
    if mode == "skill":
        arguments.extend(["--skill", "alpha-tool", "--skill", "beta-tool"])
    assert checker["main"](arguments) == 1
    output = capsys.readouterr()
    assert "alpha-tool" in output.err and "beta-tool" in output.err
    assert "fixture read failure" in output.err
    assert "Traceback" not in output.err
    assert not output.out


@pytest.mark.parametrize("mode", ["sections", "skill", "full"])
def test_source_checker_reports_unreadable_manifest(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], mode: str,
) -> None:
    repo = tmp_path / "source"
    create_compatible_repo(repo, "example/unreadable-manifest", ["alpha-tool"])
    checker = load_source_validator(repo / "skills")
    original_read = pathlib.Path.read_text

    def read_source(path: pathlib.Path, *args, **kwargs):
        if path == repo / "skills/skill-sections.json":
            raise OSError("fixture manifest failure")
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", read_source)
    arguments = ["--repo-root", str(repo), "--mode", mode]
    if mode == "skill":
        arguments.extend(["--skill", "alpha-tool"])
    assert checker["main"](arguments) == 1
    output = capsys.readouterr()
    assert "skills/skill-sections.json: cannot read manifest" in output.err
    assert "fixture manifest failure" in output.err
    assert "Traceback" not in output.err


@pytest.mark.parametrize("selection", [None, "", "missing-tool", "all"])
def test_source_checker_bad_selection_never_checks_all_skills(
    tmp_path: pathlib.Path, selection: str | None,
) -> None:
    repo = tmp_path / "source"
    create_compatible_repo(repo, "example/selection", ["alpha-tool", "beta-tool"])
    (repo / "skills/beta-tool/SKILL.md").write_text("unselected broken input", encoding="utf-8")
    command = [sys.executable, str(VALIDATOR), "--repo-root", str(repo), "--mode", "skill"]
    if selection is not None:
        command.extend(["--skill", selection])
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    assert result.returncode != 0
    assert "beta-tool" not in result.stderr
    assert "Traceback" not in result.stderr
    assert not result.stdout


def test_runtime_input_checks_keep_explicit_root_and_selection(tmp_path: pathlib.Path) -> None:
    runtime_inputs = runpy.run_path(str(VALIDATOR.with_name("check_skill_runtime_inputs.py")))
    selected = {"alpha-tool", "missing-tool"}
    for name in ("first", "second"):
        repo = tmp_path / name
        create_compatible_repo(repo, f"example/{name}", ["alpha-tool", "beta-tool"])
        manifest = json.loads((repo / "skills/skill-sections.json").read_text(encoding="utf-8"))
        manifest["skills"]["alpha-tool"].append({"bad": "section"})
        inputs = runtime_inputs["manifest_runtime_input_paths"](
            repo, manifest, [repo / "skills/alpha-tool", repo / "skills/beta-tool"], selected,
        )
        assert selected == {"alpha-tool", "missing-tool"}
        assert repo / "skills/alpha-tool" in inputs
        assert repo / "skills/beta-tool" not in inputs
        assert all(path.is_relative_to(repo) for path in inputs)


def test_runtime_input_scan_reports_read_errors_and_preserves_binary_payloads(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_inputs = runpy.run_path(str(VALIDATOR.with_name("check_skill_runtime_inputs.py")))
    binary = tmp_path / "asset.bin"
    binary.write_bytes(b"\xff\x00")
    blocked = [tmp_path / "first.md", tmp_path / "second.md"]
    for path in blocked:
        path.write_text("fixture", encoding="utf-8")
    original_read = pathlib.Path.read_text

    def read_source(path: pathlib.Path, *args, **kwargs):
        if path in blocked:
            raise OSError("fixture read failure")
        return original_read(path, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", read_source)
    errors = runtime_inputs["check_runtime_input_safety"](tmp_path, [binary, *blocked])
    assert len(errors) == 2
    assert all("cannot read runtime input" in error for error in errors)
    assert any("first.md" in error for error in errors)
    assert any("second.md" in error for error in errors)


def test_source_checker_loads_installed_sibling_helper(tmp_path: pathlib.Path) -> None:
    installed = tmp_path / "installed" / "scripts"
    installed.mkdir(parents=True)
    for source in (VALIDATOR, VALIDATOR.with_name("check_skill_runtime_inputs.py")):
        shutil.copy2(source, installed / source.name)
    result = subprocess.run(
        [sys.executable, str(installed / VALIDATOR.name), "--help"],
        cwd=tmp_path, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "--mode" in result.stdout
