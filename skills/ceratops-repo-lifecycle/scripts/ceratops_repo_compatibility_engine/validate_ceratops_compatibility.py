"""Structural compatibility and explicit runner result and scratch probes.

The structural checker never runs the repository's check groups or tests. Ruff's
read-only settings commands enforce the shared rule and Python-target policy. Optional
result probes run controlled commands only in a caller-owned result directory;
structural success alone is not acceptance of reusable test results.
Callers receive only the stable ``applicable``, ``valid``, and ``errors``
mapping; repository health owns aggregate execution separately.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import pathlib
import re
import runpy
import shlex
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Mapping
from typing import Any, TypedDict

import psutil
import yaml

from .compatibility_contract import load_compatibility_contract, template_path
from .generate_repository_checks import (
    contract_checks,
    direct_source_check,
    repository_owned_paths,
)
from .generate_test_script import discover_python_tests
from .python_tool_configuration import ruff_policy_errors
from .repository_validation_contract import load_validation_contract
from .sdlc_contract_validation import (
    operation_category,
    operation_entries,
    read_contract,
)
from .validation_environment import (
    detected_python_skills,
    repository_configuration_errors,
)


class CompatibilityResult(TypedDict):
    applicable: bool
    valid: bool | None
    errors: list[str]


def _test_temporary_root_errors(
    entries: Mapping[str, Mapping[str, Any]], runner: str,
) -> list[str]:
    """Check the declared Python runner arguments without running tests."""
    errors = []
    option = "--temporary-root"
    expected = load_validation_contract()["test_temporary_root"]
    for location, operation in entries.items():
        if operation_category(location) not in {"pre-build-checks", "post-build-checks"}:
            continue
        for step in operation.get("steps", []):
            argv = step.get("run", [])
            if not any(pathlib.PurePosixPath(arg.replace("\\", "/")).as_posix() == runner for arg in argv):
                continue
            values = [
                argv[index + 1] if arg == option and index + 1 < len(argv) else arg.partition("=")[2]
                for index, arg in enumerate(argv)
                if arg == option or arg.startswith(option + "=")
            ]
            # Whole-argument substitution supplies this path at execution time.
            if values == [expected] and option in argv:
                continue
            errors.append(f"{location}: {runner} requires one {option} followed by {expected} as a separate argument.")
    return errors


def _repository_entrypoint(root: pathlib.Path, operation: Mapping[str, Any]) -> bool:
    """Return whether an operation invokes a regular repository-owned file."""

    for step in operation.get("steps", []):
        for value in step.get("run", []):
            if not isinstance(value, str) or not value:
                continue
            posix = pathlib.PurePosixPath(value.replace("\\", "/"))
            windows = pathlib.PureWindowsPath(value)
            if (
                posix.is_absolute()
                or windows.is_absolute()
                or windows.drive
                or ".." in posix.parts
            ):
                continue
            candidate = root.joinpath(*posix.parts)
            if candidate.is_file() and not candidate.is_symlink():
                return True
    return False


def _validation_coverage_errors(
    root: pathlib.Path,
    sdlc: Mapping[str, Any],
    validation_contract: Mapping[str, Any],
) -> list[str]:
    """Require detected repository types to declare checks with the required capabilities."""

    entries = operation_entries(sdlc)
    key = "tools"
    errors: list[str] = []
    owned_paths = repository_owned_paths(root)
    for requirement in validation_contract["coverage_requirements"]:
        active = any(
            fnmatch.fnmatchcase(path, pattern)
            or (pattern.startswith("**/") and fnmatch.fnmatchcase(path, pattern[3:]))
            for condition in requirement["when"]
            for pattern in condition["value"]
            for path in owned_paths
        )
        if not active:
            continue
        required_capabilities = set(requirement["required_capabilities"])
        required_prerequisites = set(requirement["required_prerequisites"])
        matched = any(
            operation_category(location)
            == requirement["operation_category"]
            and required_capabilities.issubset(
                operation.get(f"validation-{key}", [])
            )
            and required_prerequisites.issubset(operation.get("requires", {}).get(key, []))
            and (
                not requirement["require_repository_entrypoint"]
                or _repository_entrypoint(root, operation)
                or (requirement["id"] == "shell"
                    and "result-reusal" in operation
                    and not operation["result-reusal"].get("command-reports-results", False))
            )
            for location, operation in entries.items()
        )
        if not matched:
            capabilities = ", ".join(requirement["required_capabilities"])
            prerequisites = ", ".join(requirement["required_prerequisites"])
            errors.append(
                f"repository validation coverage {requirement['id']} requires a "
                f"{requirement['operation_category']} operation covering "
                f"{capabilities} with prerequisites {prerequisites} and a "
                "repository-owned entrypoint"
            )
    return errors


def _direct_source_errors(root: pathlib.Path, entries: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Require applicable shared tools to have a recorded, executable check."""
    groups = [entry for name, entry in entries.items() if operation_category(name) == "pre-build-checks"]
    errors = []
    for check in contract_checks(root):
        name = check["id"]
        _, command = direct_source_check(check)
        # Permit target-specific flags and scan paths after the check identity.
        # Executable and ordered arguments must both identify the real check.
        if command[0] == "uv":
            entrypoint = command.index("python") + 1
            identity_length = entrypoint + (2 if command[entrypoint] == "-m" else 1)
            if name == "ruff":
                identity_length += 1
        elif "-File" in command:
            identity_length = command.index("-File") + 2
        else:
            identity_length = len(command) if command[0] in {"npm", "pnpm"} else 1
        identity = command[:identity_length]
        if not any(
            name in group.get("validation-tools", [])
            and "result-reusal" in group
            and not group["result-reusal"].get("command-reports-results", False)
            and len(group.get("steps", [])) == 1
            and group["steps"][0].get("run", [])[:len(identity)] == identity
            for group in groups
        ):
            errors.append(f"SDLC v6 requires a recorded source check for {name}")
    return errors


def _regular_file_error(root: pathlib.Path, relative: pathlib.Path) -> str | None:
    path = root / relative
    if not (path.exists() or path.is_symlink()):
        return f"missing {relative.as_posix()}"
    if path.is_symlink() or not path.is_file():
        return f"{relative.as_posix()} must be a regular file"
    return None


def _manifest_file_errors(
    root: pathlib.Path,
    value: object,
    label: str,
) -> list[str]:
    """Require one portable repository-relative regular-file reference."""

    if not isinstance(value, str) or not value:
        return [f"{label} must be a nonempty path string"]
    normalized = value.replace("\\", "/")
    relative = pathlib.PurePosixPath(normalized)
    windows = pathlib.PureWindowsPath(value)
    if (
        relative.is_absolute()
        or windows.is_absolute()
        or bool(windows.drive)
        or ".." in relative.parts
    ):
        return [f"{label} must be repository-relative"]
    target = root.joinpath(*relative.parts)
    if target.is_symlink() or not target.is_file():
        return [f"{label} must reference a regular file: {value}"]
    return []


def _string_list_errors(value: object, label: str) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item for item in value
    ):
        return [f"{label} must be a list of nonempty strings"]
    return []


def _runtime_payload_list_errors(value: object, label: str) -> list[str]:
    """Accept portable payload paths and exact source-target mappings."""

    if not isinstance(value, list):
        return [f"{label} must be a list of payload declarations"]
    errors: list[str] = []
    for index, item in enumerate(value):
        if isinstance(item, str) and item:
            continue
        if (
            isinstance(item, Mapping)
            and set(item) == {"source", "target"}
            and all(isinstance(item[key], str) and item[key] for key in item)
        ):
            continue
        errors.append(
            f"{label}[{index}] must be a nonempty path or source-target mapping"
        )
    return errors


def action_assignment_errors(
    root: pathlib.Path, manifest: Mapping[str, object],
) -> list[str]:
    """Use this bundle's standalone parser without importing another skill.

    The template is trusted bundle code, never executable input from the target
    repository. Parsing has no installation or target mutation side effects.
    """

    template = template_path("skill_bootstrap")
    bootstrap = runpy.run_path(str(template))
    try:
        bootstrap["action_assignments"](root, manifest)
    except (OSError, ValueError) as exc:
        return [str(exc)]
    return []


def _manifest_errors(
    root: pathlib.Path,
    path: pathlib.Path,
    source_skills: set[str],
    profiles: list[str],
) -> tuple[list[str], set[str]]:
    """Validate only generic compatibility-manifest structure and wiring."""

    if path.is_symlink() or not path.is_file():
        return ["skills/skill-sections.json must be a regular file"], set()
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        return [f"invalid skills/skill-sections.json: {exc}"], set()
    if not isinstance(manifest, Mapping):
        return ["skills/skill-sections.json root must be an object"], set()

    errors: list[str] = []
    source_id = manifest.get("runtime_source_id")
    if not isinstance(source_id, str) or not source_id.strip():
        errors.append("section manifest runtime_source_id must be a nonempty string")
    if manifest.get("validation_profile") not in profiles:
        errors.append(
            "section manifest validation_profile must be " + " or ".join(profiles)
        )

    sections = manifest.get("sections")
    assignments = manifest.get("skills")
    if not isinstance(sections, Mapping):
        errors.append("section manifest sections must be an object")
        sections = {}
    if not isinstance(assignments, Mapping):
        errors.append("section manifest skills must be an object")
        assignments = {}
    declared_python = manifest.get("python_runtime_skills")
    python_skills: set[str] = set()
    if (
        not isinstance(declared_python, list)
        or len(declared_python) != len({item for item in declared_python if isinstance(item, str)})
        or not all(isinstance(item, str) and item in source_skills for item in declared_python)
    ):
        errors.append(
            "section manifest python_runtime_skills must be an array of unique "
            "source skill names; use [] when no skill needs the managed Python runtime"
        )
    else:
        python_skills = set(declared_python)
    for field in ("maintenance_workflows", "runtime_payloads"):
        value = manifest.get(field, {})
        if not isinstance(value, Mapping):
            errors.append(f"section manifest {field} must be an object")
            continue
        for name, items in value.items():
            validator = (
                _runtime_payload_list_errors
                if field == "runtime_payloads"
                else _string_list_errors
            )
            errors.extend(validator(items, f"{field}.{name}"))

    if source_skills and "core" not in sections:
        errors.append("section manifest must define core when source skills exist")
    for section_name, relative in sections.items():
        errors.extend(
            _manifest_file_errors(
                root,
                relative,
                f"section manifest section {section_name}",
            )
        )
    for skill_name, selected in assignments.items():
        if skill_name not in source_skills:
            errors.append(
                f"{skill_name}: section assignment points to a missing skill directory"
            )
        selection_errors = _string_list_errors(
            selected,
            f"{skill_name}: section assignment",
        )
        errors.extend(selection_errors)
        if selection_errors:
            continue
        assert isinstance(selected, list)
        if "core" not in selected:
            errors.append(f"{skill_name}: section assignment must include core")
        for section_name in selected:
            if section_name not in sections:
                errors.append(f"{skill_name}: unknown section assignment {section_name}")
    errors.extend(action_assignment_errors(root, manifest))
    for skill_name in sorted(source_skills - set(assignments)):
        errors.append(f"{skill_name}: missing section assignment in manifest")
    payloads = manifest.get("runtime_payloads", {})
    if isinstance(payloads, Mapping):
        for skill_name in sorted(detected_python_skills(root, source_skills, payloads) - python_skills):
            errors.append(f"{skill_name}: Python helper needs python_runtime_skills assignment")
    return errors, python_skills



def _environment_errors(
    root: pathlib.Path, contract: Mapping[str, Any], *, has_python_skills: bool,
    check_dependency_jobs: bool,
) -> list[str]:
    """Check declarations and the installed runtime without installing or running it.

    uv sync/run enforces Python and dependency resolution. Structural health
    checks only assert the declared locked project and local interpreter exist.
    """

    errors: list[str] = []
    runtime = contract["runtime"]
    project = root / runtime["project"]
    try:
        declaration = tomllib.loads((project / "pyproject.toml").read_text(encoding="utf-8"))
        metadata = declaration.get("project", {})
        if not isinstance(metadata.get("requires-python"), str) or not metadata["requires-python"].strip():
            errors.append("validator project must declare requires-python")
        if not isinstance(metadata.get("dependencies"), list):
            errors.append("validator project must declare dependencies")
        lock = tomllib.loads((root / runtime["lockfile"]).read_text(encoding="utf-8"))
        if not isinstance(lock.get("version"), int) or not lock.get("package"):
            errors.append("validator uv.lock must contain resolved packages")
    except (OSError, ValueError, TypeError) as exc:
        errors.append("invalid validator project or lock: " + str(exc))
    environment = root / runtime["environment"]
    interpreter = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if environment.is_symlink() or not (environment / "pyvenv.cfg").is_file() or not interpreter.is_file():
        errors.append("validator environment must contain its own Python interpreter; apply compatibility or run uv sync")
    if not check_dependency_jobs:
        return errors
    try:
        config = root / ".github/dependabot.yml"
        alternate = config.with_suffix(".yaml")
        if alternate.is_file():
            if config.is_file():
                errors.append("Use one Dependabot configuration in .github, either dependabot.yml or dependabot.yaml")
            config = alternate
        dependabot = yaml.safe_load(config.read_text(encoding="utf-8"))
        if not isinstance(dependabot, dict) or not isinstance(dependabot.get("updates"), list):
            raise ValueError("Dependabot configuration must contain an updates list")
        expected = contract["dependency_updates"]["schedule"]
        groups = dependabot.get("multi-ecosystem-groups", {})
        if not isinstance(groups, dict):
            raise ValueError("Dependabot multi-ecosystem-groups must be a mapping")
        for job in [*dependabot["updates"], *groups.values()]:
            if not isinstance(job, dict) or job.get("schedule") != expected:
                errors.append(f"Every Dependabot job must use schedule {json.dumps(expected)}")
                break
        registrations = [contract["dependency_updates"], contract["ci_dependency_updates"]]
        if has_python_skills:
            project = pathlib.PurePosixPath(contract["skill_python_runtime"]["project"])
            registrations.append({
                **contract["dependency_updates"],
                "directory": "/" + project.parent.as_posix(),
            })
        for registration in registrations:
            if not any(
                isinstance(item, Mapping) and item.get("package-ecosystem") == registration["package-ecosystem"]
                and (item.get("directory") == registration["directory"] or registration["directory"] in item.get("directories", []))
                for item in dependabot["updates"]
            ):
                errors.append("Dependabot must include " + registration["package-ecosystem"] + " at " + registration["directory"])
    except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
        errors.append("invalid validator dependency-update registration: " + str(exc))
    return errors


def _skill_runtime_errors(
    root: pathlib.Path, contract: Mapping[str, Any], *, has_python_skills: bool,
) -> list[str]:
    """Require locked source declarations only when Python helpers are declared."""

    if not has_python_skills:
        return []
    runtime = contract["skill_python_runtime"]
    errors: list[str] = []
    for relative in runtime.values():
        if error := _regular_file_error(root, pathlib.Path(relative)):
            errors.append(error)
    if errors:
        return errors
    try:
        project = tomllib.loads((root / runtime["project"]).read_text(encoding="utf-8"))
        metadata = project.get("project", {})
        if not isinstance(metadata.get("requires-python"), str) or not metadata["requires-python"].strip():
            errors.append("skill Python project must declare requires-python")
        if not isinstance(metadata.get("dependencies"), list):
            errors.append("skill Python project must declare dependencies")
        lock = tomllib.loads((root / runtime["lockfile"]).read_text(encoding="utf-8"))
        if not isinstance(lock.get("version"), int) or not lock.get("package"):
            errors.append("skill Python uv.lock must contain resolved packages")
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        errors.append("invalid skill Python project or lock: " + str(exc))
    return errors


def validate_ceratops_compatibility(
    repo_root: pathlib.Path, *, result_directory: pathlib.Path | None = None,
    runner_command: list[str] | None = None, qualify_scratch: bool = True,
    check_dependency_jobs: bool = True,
) -> CompatibilityResult:
    """Check structure and optionally qualify observable runner behavior."""

    root = repo_root.resolve()
    try:
        contract = load_compatibility_contract()
        validation_contract = load_validation_contract()
    except RuntimeError as exc:
        return {"applicable": True, "valid": False, "errors": [str(exc)]}
    surfaces = contract["surfaces"]
    paths = {name: pathlib.Path(surface["path"]) for name, surface in surfaces.items()}
    source_skills = {
        path.parent.name
        for path in (root / "skills").glob("*/SKILL.md")
        if path.is_file()
    } if (root / "skills").is_dir() else set()
    present = {
        name for name, path in paths.items()
        if (root / path).exists() or (root / path).is_symlink()
    }
    if not present and not source_skills:
        return {"applicable": False, "valid": None, "errors": []}

    errors: list[str] = []
    python_tests = discover_python_tests(root, contract["python_test_detection"])
    from .generate_test_script import generated_support_errors
    errors.extend(generated_support_errors(root, contract))
    errors.extend(repository_configuration_errors(root, contract))
    sdlc: Mapping[str, Any] | None = None
    sdlc_errors: list[str] = []
    entries: dict[str, Mapping[str, Any]] = {}
    if not _regular_file_error(root, paths["sdlc"]):
        sdlc, sdlc_errors = read_contract(root / paths["sdlc"], repo_root=root)
        if sdlc:
            entries = operation_entries(sdlc)
    test_runner_relative = surfaces["python_test_runner"]["path"]
    test_runner_selected = any(
        test_runner_relative in step.get("run", [])
        for name, operation in entries.items()
        if operation_category(name) in {"pre-build-checks", "post-build-checks"}
        for step in operation.get("steps", [])
    )
    for name, surface in surfaces.items():
        required = surface["required"] == "always" or (
            surface["required"] == "with_skills" and bool(source_skills)
        ) or (
            surface["required"] == "with_python_tests"
            and bool(python_tests)
            and test_runner_selected
        )
        if (required or name in present) and (error := _regular_file_error(root, paths[name])):
            errors.append(error)
    if not _regular_file_error(root, paths["workflow"]):
        try:
            workflow = yaml.safe_load((root / paths["workflow"]).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, yaml.YAMLError) as exc:
            errors.append(f"Invalid CI workflow: {exc}")
            workflow = None
        jobs = workflow.get("jobs") if isinstance(workflow, Mapping) else None
        if not isinstance(jobs, Mapping) or not jobs:
            errors.append("CI workflow must declare jobs")
        else:
            ci_commands = set()
            # NUL cannot be a literal command-line argument. It distinguishes a
            # shell expansion from a quoted literal such as '${RUNNER_TEMP}'.
            temp_expansion = "\0RUNNER_TEMP"
            temp_variable = r"\$(?:RUNNER_TEMP|\{RUNNER_TEMP\})"
            workflow_defaults = workflow.get("defaults")
            workflow_run = workflow_defaults.get("run") if isinstance(workflow_defaults, Mapping) else None
            for job in jobs.values():
                if not isinstance(job, Mapping) or job.get("continue-on-error"):
                    continue
                if str(job.get("if", "")).strip().removeprefix("${{").removesuffix("}}").strip().lower() == "false":
                    continue
                steps = job.get("steps", [])
                if not isinstance(steps, list):
                    continue
                job_defaults = job.get("defaults")
                job_run = job_defaults.get("run") if isinstance(job_defaults, Mapping) else None
                defaults = {
                    **(workflow_run if isinstance(workflow_run, Mapping) else {}),
                    **(job_run if isinstance(job_run, Mapping) else {}),
                }
                for step in steps:
                    if not isinstance(step, Mapping) or step.get("continue-on-error"):
                        continue
                    if step.get("if") not in (None, "success()", "${{ success() }}"):
                        continue
                    cwd = step.get("working-directory", defaults.get("working-directory", "."))
                    shell = step.get("shell", defaults.get("shell", "bash"))
                    script = step.get("run")
                    if not isinstance(script, str) or not isinstance(cwd, str):
                        continue
                    for line in script.splitlines():
                        if shell == "bash":
                            line = re.sub(r' 2>&1 \| tee -a "' + temp_variable + r'/repository-validation\.log"$', "", line)
                            line = re.sub(r'(?<!\S)(?P<quote>"?)' + temp_variable + r'(?P=quote)(?!\S)', temp_expansion, line)
                        try:
                            ci_commands.add((cwd, tuple(shlex.split(line))))
                        except ValueError:
                            continue
            for location, check in operation_entries(sdlc or {}, repository_health_only=True).items():
                for step in check.get("steps", []):
                    argv = step.get("run")
                    expected = tuple(temp_expansion if arg == "{temporary_root}" else arg for arg in (argv or []))
                    if argv and (step.get("cwd", "."), expected) not in ci_commands:
                        errors.append(f"CI workflow must run the declared command for {location} and fail on errors")
    python_skills: set[str] = set()
    if "skill_manifest" in present and not _regular_file_error(root, paths["skill_manifest"]):
        manifest_errors, python_skills = _manifest_errors(
            root, root / paths["skill_manifest"], source_skills, contract["manifest_profiles"],
        )
        errors.extend(manifest_errors)
    if "sdlc" in present and not _regular_file_error(root, paths["sdlc"]):
        errors.extend(sdlc_errors)
        if sdlc:
            errors.extend(_validation_coverage_errors(root, sdlc, validation_contract))
            errors.extend(_test_temporary_root_errors(entries, test_runner_relative))
            errors.extend(_direct_source_errors(root, entries))
            tests = [
                entry
                for name, entry in entries.items()
                if operation_category(name) in {"pre-build-checks", "post-build-checks"}
                and not entry.get("validation-tools")
            ]
            if not tests:
                errors.append("SDLC must declare repository tests or an explicit no-op")
            if python_tests and not any(
                "run" in step
                for entry in tests for step in entry.get("steps", [])
            ):
                errors.append("detected Python tests require an executable SDLC tests operation")
    errors.extend(_environment_errors(
        root, contract, has_python_skills=bool(python_skills), check_dependency_jobs=check_dependency_jobs,
    ))
    errors.extend(_skill_runtime_errors(root, contract, has_python_skills=bool(python_skills)))
    for relative in [contract["runtime"]["lockfile"]]:
        if error := _regular_file_error(root, pathlib.Path(relative)):
            errors.append(error)
    if not errors:
        errors.extend(ruff_policy_errors(root, validation_contract["ruff_policy"], contract["runtime"]))

    if (result_directory is None) != (runner_command is None):
        errors.append("test-result probing requires both runner_command and result_directory")
    elif not errors and result_directory is not None and runner_command is not None:
        errors.extend(probe_test_results(root, runner_command, result_directory, qualify_scratch=qualify_scratch))
    unique_errors = list(dict.fromkeys(error for error in errors if error))
    return {
        "applicable": True,
        "valid": not unique_errors,
        "errors": unique_errors,
    }


def _probe_command_evidence(root: pathlib.Path, result: subprocess.CompletedProcess[str]) -> str:
    detail = json.dumps({
        "operation": "managed test runner probe",
        "target": str(root),
        "command": result.args,
        "python_runtime": sys.executable,
        "cwd": str(root),
        "exit_status": result.returncode,
        "stdout": result.stdout or "<empty>",
        "stderr": result.stderr or "<empty>",
    })
    for name, value in os.environ.items():
        if len(value) >= 4 and any(part in name.upper() for part in ("TOKEN", "PASSWORD", "SECRET", "API_KEY")):
            detail = detail.replace(value, "<redacted>")
    return detail


def _wait_for_scratch_probe_processes(pid: int | None, windows_children: list[psutil.Process]) -> None:
    """Wait for the probe's worker and its Windows launchers to close their handles."""
    if sys.platform == "win32":
        _, alive = psutil.wait_procs(windows_children, timeout=10)
        if alive:
            owners = ", ".join(str(process.pid) for process in alive)
            raise TimeoutError(f"Scratch probe processes did not exit: {owners}")
        return
    if pid is None:
        return

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        status = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False, timeout=2,
        )
        state = status.stdout.strip()
        if (status.returncode == 1 and not state) or state.startswith("Z"):
            return
        if status.returncode:
            raise OSError(f"Cannot observe scratch probe worker {pid}: {status.stderr.strip()}")
        time.sleep(0.02)
    raise TimeoutError(f"Scratch probe worker {pid} did not exit")


def _probe_managed_test_scratch(root: pathlib.Path, probe: pathlib.Path, contract: Mapping[str, Any]) -> None:
    project = root / contract["surfaces"]["validation_project"]["path"]
    if not project.is_file():
        return
    metadata = tomllib.loads(project.read_text(encoding="utf-8"))
    if metadata.get("tool", {}).get("ceratops", {}).get("test-runner", {}).get("managed") is not True:
        return
    _probe_test_scratch(root, probe, pathlib.Path(contract["surfaces"]["python_test_runner"]["path"]))


def qualify_generated_runner_scratch(content: str, probe: pathlib.Path, contract: Mapping[str, Any]) -> None:
    """Exercise the rendered candidate before compatibility can write it to the target."""
    if not contract["managed_python_test_scratch_recovery"]:
        return
    staged = probe / "candidate"
    relative = pathlib.Path(contract["surfaces"]["python_test_runner"]["path"])
    runner = staged / relative
    runner.parent.mkdir(parents=True)
    runner.write_text(content, encoding="utf-8")
    _probe_test_scratch(staged, probe, relative)


def _probe_test_scratch(root: pathlib.Path, probe: pathlib.Path, runner_relative: pathlib.Path) -> None:
    """Interrupt the real runner inside caller-owned scratch, using only synthetic work."""
    parent = probe / "scratch"
    parent.mkdir()
    sentinel = parent / "caller-owned.txt"
    sentinel.write_text("keep", encoding="utf-8")
    ready, release = probe / "scratch-ready", probe / "scratch-release"
    environment = os.environ.copy()
    for name in ("CERATOPS_REPOSITORY_CHECK_CONTEXT", "CERATOPS_SDLC_TEST_CONTEXT",
                 "CERATOPS_PYTEST_SCRATCH_ROOT", "PYTEST_DEBUG_TEMPROOT"):
        environment.pop(name, None)
    environment.update({name: str(parent) for name in ("TMP", "TEMP", "TMPDIR")})
    # Use the generated entry point directly so the process handle belongs
    # to the runner itself, even when the repository uses a uv launcher.
    if error := _regular_file_error(root, runner_relative):
        raise ValueError(error)
    runner = root / runner_relative
    worker = (
        "import json, os, pathlib, sys, time\n"
        "ready, release = map(pathlib.Path, sys.argv[1:])\n"
        "scratch = pathlib.Path(os.environ['PYTHONPYCACHEPREFIX']).parent\n"
        "(scratch / 'worker-active').touch()\n"
        "pending = ready.with_suffix('.pending')\n"
        "pending.write_text(json.dumps([str(scratch), os.getpid()]), encoding='utf-8')\n"
        "pending.replace(ready)\n"
        "deadline = time.monotonic() + 25\n"
        "while not release.exists() and time.monotonic() < deadline: time.sleep(0.02)\n"
    )

    def invocation(name: str, child: list[str]) -> list[str]:
        return [
            sys.executable, str(runner), "--temporary-root", str(parent),
            "--result-file", str(probe / (name + ".json")),
            "--result-id", name, "--candidate-id", "scratch-probe", "--check-id", "scratch-recovery",
            "--check-version", "1", "--probe-command", json.dumps(child),
        ]

    child = [sys.executable, "-c", worker, str(ready), str(release)]
    interrupted = invocation("scratch-interrupted", child)
    windows_children: list[psutil.Process] = []
    with subprocess.Popen(
        interrupted, cwd=root, env=environment,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as launcher:
        try:
            deadline = time.monotonic() + 10
            while not ready.is_file() and launcher.poll() is None and time.monotonic() < deadline:
                time.sleep(0.02)
            if sys.platform == "win32" and launcher.poll() is None:
                # A venv redirector can still hold scratch handles after its
                # Python worker exits. Capture this probe's tree before killing
                # the launcher, when Windows still reports their relationship.
                try:
                    windows_children = psutil.Process(launcher.pid).children(recursive=True)
                except psutil.NoSuchProcess:
                    pass
            if not ready.is_file():
                launcher.kill()
                stdout, stderr = launcher.communicate(timeout=5)
                result = subprocess.CompletedProcess(interrupted, launcher.returncode, stdout, stderr)
                raise ValueError("Managed runner did not reach scratch: " + _probe_command_evidence(root, result))
            path, pid = json.loads(ready.read_text(encoding="utf-8"))
            scratch = pathlib.Path(path).resolve()
            if not scratch.is_relative_to(parent) or scratch.name != ".pytest-scratch" or not scratch.is_dir():
                raise ValueError(f"Managed runner used scratch outside its probe scope: {scratch}")
            launcher.kill()
            launcher.wait(timeout=5)
        finally:
            release.touch()
            if launcher.poll() is None:
                launcher.kill()
            launcher.wait(timeout=5)
            worker_pid = json.loads(ready.read_text(encoding="utf-8"))[1] if ready.is_file() else None
            _wait_for_scratch_probe_processes(worker_pid, windows_children)
    # This checkout may start again only after its previous worker tree exits.
    # A neighbouring checkout's private files must survive that fresh run.
    peer = scratch.parent.with_name(scratch.parent.name + "-peer") / ".pytest-scratch"
    peer.mkdir(mode=0o700, parents=True)
    peer_file = peer / sentinel.name
    sentinel.replace(peer_file)
    fresh = [sys.executable, "-c",
             "import os, pathlib, sys; root=pathlib.Path(os.environ['PYTHONPYCACHEPREFIX']).parent; "
             "assert root == pathlib.Path(sys.argv[1]) and not (root / 'worker-active').exists()",
             str(scratch)]
    result = subprocess.run(invocation("scratch-worker-exited", fresh), cwd=root, env=environment,
                            capture_output=True, text=True, check=False, timeout=15)
    if result.returncode:
        raise ValueError("Fresh managed runner failed after worker exit: " + _probe_command_evidence(root, result))
    if scratch.exists() or not peer_file.is_file() or peer_file.read_text(encoding="utf-8") != "keep":
        raise ValueError(f"Managed runner did not reclaim only its checkout's scratch: {scratch}")


def probe_test_results(
    root: pathlib.Path, command: list[str], result_directory: pathlib.Path, *, qualify_scratch: bool = True,
) -> list[str]:
    """Exercise result reuse and, for managed runners, scratch recovery.

    The caller owns result_directory. Only an isolated child is created/deleted;
    probe results never become repository acceptance. Controlled commands check
    actual executions and saved bytes without running the repository test suite.
    """
    root = root.resolve()
    expected_declaration = {
        "schema": "ceratops-test-result-contract.v1",
        "result_schema": "ceratops-repository-check-result.v1",
    }
    if not command or any(not isinstance(item, str) or not item or "\0" in item for item in command):
        return ["test-result runner must be a nonempty argv"]

    # A controlled probe has its own identity and output. Outer promotion inputs
    # describe another repository check and must not leak into this child.
    environment = dict(os.environ)
    for name in ("CERATOPS_REPOSITORY_CHECK_CONTEXT", "CERATOPS_SDLC_TEST_CONTEXT"):
        environment.pop(name, None)

    def invoke(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*command, *arguments], cwd=root, capture_output=True, text=True,
            check=False, timeout=30, env=environment,
        )

    def require(condition: bool, message: str) -> None:
        if not condition:
            raise ValueError(message)

    try:
        directory = result_directory.absolute()
        require(directory.is_dir(), "caller-owned result directory must exist")
        require(not any(path.is_symlink() or path.is_junction() for path in (directory, *directory.parents)),
                "probe result directory must not be linked")
        declared = invoke(["--describe-test-results"])
        require(declared.returncode == 0 and json.loads(declared.stdout) == expected_declaration,
                "runner does not declare the test-result contract")
        with tempfile.TemporaryDirectory(prefix="test-result-probe-", dir=directory) as scratch:
            probe = pathlib.Path(scratch)
            results = probe / "results"
            results.mkdir()
            counter = probe / "executions"
            program = (
                "import json, pathlib, sys; "
                "record=json.loads(pathlib.Path(sys.argv[1]).read_text()); "
                "assert record['status']=='running'; "
                "p=pathlib.Path(sys.argv[2]); "
                "p.write_text(str(int(p.read_text())+1) if p.exists() else '1'); "
                "raise SystemExit(int(sys.argv[3]))"
            )

            def request(name: str, exit_code: int = 0) -> tuple[pathlib.Path, list[str], dict[str, Any]]:
                path = results / (name + ".json")
                argv = [sys.executable, "-c", program, str(path), str(counter), str(exit_code)]
                expected = {
                    "schema": expected_declaration["result_schema"], "result_id": name,
                    "candidate_id": "compatibility-probe", "check_id": "controlled-command",
                    "check_version": "1",
                    "invocation": {"targets": [], "pytest_args": [], "pytest_addopts": [], "probe_command": argv},
                    "status": "passed" if exit_code == 0 else "failed", "exit_code": exit_code,
                }
                arguments = [
                    "--result-file", str(path), "--result-id", name,
                    "--candidate-id", "compatibility-probe", "--check-id", "controlled-command",
                    "--check-version", "1", "--probe-command", json.dumps(argv),
                ]
                return path, arguments, expected

            def encoded(value: Mapping[str, Any]) -> bytes:
                return (json.dumps(dict(value), sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode()

            def count() -> int:
                return int(counter.read_text()) if counter.is_file() else 0

            path, args, expected = request("success")
            completed = invoke(args)
            require(completed.returncode == 0,
                    "runner did not complete the controlled check: " + _probe_command_evidence(root, completed))
            accepted = path.read_bytes()
            require(accepted == encoded(expected) and count() == 1, "runner did not write canonical final acceptance")
            modified = path.stat().st_mtime_ns
            require(invoke(args).returncode == 0 and count() == 1 and path.read_bytes() == accepted
                    and path.stat().st_mtime_ns == modified, "exact accepted result was not reused")
            conflict = args.copy()
            conflict[conflict.index("--candidate-id") + 1] = "different-candidate"
            require(invoke(conflict).returncode != 0 and path.read_bytes() == accepted and count() == 1,
                    "runner overwrote or executed a conflicting result")

            malformed, malformed_args, recovered = request("malformed")
            malformed.write_text("{", encoding="utf-8")
            require(invoke(malformed_args).returncode != 0 and malformed.read_text() == "{" and count() == 1,
                    "runner repaired a result without unaccepted ownership")
            malformed_args.append("--repair-unaccepted-result")
            require(invoke(malformed_args).returncode == 0 and malformed.read_bytes() == encoded(recovered)
                    and count() == 2, "runner did not recover its malformed unaccepted output")

            failed, failed_args, rejected = request("failed", 3)
            require(invoke(failed_args).returncode != 0 and failed.read_bytes() == encoded(rejected)
                    and count() == 3, "runner did not preserve a failed result")
            require(invoke(failed_args).returncode != 0 and failed.read_bytes() == encoded(rejected)
                    and count() == 3, "runner reused or overwrote failed execution identity")

            interrupted, interrupted_args, pending = request("interrupted")
            pending.update(status="running", exit_code=None)
            interrupted.write_bytes(encoded(pending))
            require(invoke(interrupted_args).returncode != 0 and interrupted.read_bytes() == encoded(pending)
                    and count() == 3, "runner overwrote an interrupted execution identity")
            require({p.name for p in results.iterdir()} == {
                "success.json", "malformed.json", "failed.json", "interrupted.json",
            }, "runner left sibling result files")
            require({p.name for p in probe.iterdir()} == {"results", "executions"}, "runner left probe-side files")
            if qualify_scratch:
                contract = load_compatibility_contract()
                if contract["managed_python_test_scratch_recovery"]:
                    _probe_managed_test_scratch(root, probe, contract)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as exc:
        return ["test-result contract probe failed: " + str(exc)]
    return []


def main(argv: list[str] | None = None) -> int:
    """Qualify a runner with controlled commands in caller-owned scratch."""
    parser = argparse.ArgumentParser(description="Probe reusable test results and managed scratch recovery.")
    parser.add_argument("--repo-root", required=True, type=pathlib.Path)
    parser.add_argument("--runner-command", required=True, help="JSON argv using the runner's declared environment.")
    parser.add_argument("--result-directory", required=True, type=pathlib.Path, help="Existing caller-owned probe directory.")
    args = parser.parse_args(argv)
    try:
        command = json.loads(args.runner_command)
        if not isinstance(command, list):
            # The CLI handles malformed JSON and a wrong JSON root together.
            raise ValueError("runner-command must be a JSON argv")  # noqa: TRY004
        errors = probe_test_results(args.repo_root, command, args.result_directory)
    except ValueError as exc:
        errors = [str(exc)]
    if errors:
        print(errors[0], file=sys.stderr)
        return 1
    print("OK")
    return 0
