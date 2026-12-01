#!/usr/bin/env python3
"""Build one bounded evidence packet for a manifest-backed installed skill.

The caller names one installed skill or supplies a completed inventory of them.
This helper never discovers sibling installed skills. It resolves attributable
source surfaces and runs the installed source checker with its pinned Python
runtime so the subsequent semantic review can stay inside the packet.
It also reads the two native command roots from the selected profile's
config.toml; missing or malformed settings become packet blockers.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Iterable, Mapping
from typing import Any

# Callable and CLI execution resolve supporting code beside this entrypoint.
scripts_root = str(pathlib.Path(__file__).resolve().parent)
sys.path.insert(0, scripts_root)
try:
    from runtime import read_skill_sources as source_provenance
finally:
    sys.path.remove(scripts_root)

SCHEMA = "ceratops-skills-consistency-review-packet.v1"
RUNTIME_SCHEMA = "ceratops-runtime-skill.v3"
SKILL_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
RESOURCE_RE = re.compile(
    r"(?:skills/[A-Za-z0-9_.-]+/)?references/[A-Za-z0-9_.\-/]+"
)
TEXT_SUFFIXES = {".json", ".md", ".py", ".toml", ".yaml", ".yml"}
CAPTURE_LIMIT = 32_000


class PacketError(RuntimeError):
    """Report one actionable packet-construction failure."""


def resolve_directory(path: pathlib.Path, label: str) -> pathlib.Path:
    """Resolve one existing directory and reject non-directory inputs."""

    try:
        resolved = path.expanduser().resolve(strict=True)
    except OSError as exc:
        raise PacketError(f"{label} is unavailable: {path}") from exc
    if not resolved.is_dir():
        raise PacketError(f"{label} is not a directory: {resolved}")
    return resolved


def read_json(path: pathlib.Path, label: str) -> dict[str, Any]:
    """Read one JSON object with a stable diagnostic."""

    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PacketError(f"{label} is unreadable: {path}") from exc
    if not isinstance(value, dict):
        raise PacketError(f"{label} must be one JSON object: {path}")
    if label == "review inventory":
        rows = value.get("skills")
        if value.get("status") != "inventory" or not isinstance(rows, list):
            raise PacketError(f"Expected an installed-skill inventory: {path}")
        names: set[str] = set()
        for row in rows:
            name = row.get("skill") if isinstance(row, dict) else None
            if not isinstance(name, str) or not SKILL_RE.fullmatch(name) or name in names:
                raise PacketError(f"Invalid or repeated inventory skill: {name!r}")
            if not all(isinstance(row.get(field), str) and pathlib.Path(row[field]).is_absolute()
                       for field in ("source_repository_root", "installed_path")):
                raise PacketError(f"Inventory paths must be absolute for {name}")
            names.add(name)
    return value


def relative(repo: pathlib.Path, path: pathlib.Path) -> str:
    """Render a source path relative to the selected repository."""

    try:
        return path.relative_to(repo).as_posix()
    except ValueError:
        return str(path)


def existing_file(repo: pathlib.Path, value: str, blockers: list[str]) -> str:
    """Resolve a manifest path without allowing it to escape the repository."""

    pure = pathlib.PurePosixPath(value)
    if pure.is_absolute() or ".." in pure.parts:
        blockers.append(f"unsafe source path: {value}")
        return value
    path = (repo / pathlib.Path(*pure.parts)).resolve()
    if not path.is_relative_to(repo) or not path.is_file():
        blockers.append(f"missing source file: {value}")
    return value


def string_list(value: object, label: str) -> list[str]:
    """Validate one manifest string list."""

    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise PacketError(f"{label} must be a string list")
    return list(value)


def mapping(value: object, label: str) -> Mapping[str, object]:
    """Validate one manifest mapping without accepting array lookalikes."""

    if not isinstance(value, Mapping):
        raise PacketError(f"{label} must be an object")
    return value


def source_resources(source_skill: pathlib.Path) -> list[str]:
    """Collect resource paths explicitly named by the selected SKILL file."""

    text = (source_skill / "SKILL.md").read_text(encoding="utf-8")
    values = {match.rstrip("`.,):]") for match in RESOURCE_RE.findall(text)}
    return sorted(values)


def tracked_files(repo: pathlib.Path, source_root: pathlib.Path,
                  retained_paths: list[str] | None = None) -> list[pathlib.Path]:
    """Return existing Git-tracked files below one contained source root.

    Generated caches and other untracked files must never become review surfaces.
    Literal pathspec handling also keeps repository-controlled names from changing
    the meaning of the Git query.
    """

    if retained_paths is not None:
        return sorted(path for name in retained_paths
                      if (path := repo.joinpath(*pathlib.PurePosixPath(name).parts)).is_relative_to(source_root)
                      and path.is_file())
    try:
        source_relative = source_root.relative_to(repo).as_posix()
    except ValueError as exc:
        raise PacketError("source root escapes the selected repository") from exc
    try:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(repo),
                "--literal-pathspecs",
                "ls-files",
                "-z",
                "--",
                source_relative,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PacketError("Git-tracked source enumeration was unavailable") from exc
    if result.returncode != 0:
        diagnostic = result.stderr.strip()[:500]
        suffix = f": {diagnostic}" if diagnostic else ""
        raise PacketError(f"Git-tracked source enumeration failed{suffix}")
    files: list[pathlib.Path] = []
    for value in result.stdout.split("\0"):
        if not value:
            continue
        pure = pathlib.PurePosixPath(value)
        path = (repo / pathlib.Path(*pure.parts)).resolve()
        if not path.is_relative_to(source_root):
            raise PacketError(f"tracked source path escapes selected skill: {value}")
        if path.is_file():
            files.append(path)
    return sorted(files)


def helper_callers(
    source_skill: pathlib.Path,
    helpers: list[pathlib.Path],
    source_files: list[pathlib.Path],
) -> dict[str, list[str]]:
    """Map each helper to selected-skill text files that explicitly name it."""

    candidates = [
        path
        for path in source_files
        if path.suffix.lower() in TEXT_SUFFIXES
    ]
    result: dict[str, list[str]] = {}
    for helper in helpers:
        helper_relative = helper.relative_to(source_skill).as_posix()
        needles = {helper_relative, helper.name}
        callers: list[str] = []
        for candidate in candidates:
            if candidate == helper:
                continue
            try:
                text = candidate.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if any(needle in text for needle in needles):
                callers.append(candidate.relative_to(source_skill).as_posix())
        result[helper_relative] = sorted(callers)
    return result


def automation_consumers(
    roots: Iterable[pathlib.Path], skill: str, action_resources: list[str]
) -> list[str]:
    """Find only explicit skill/action mentions under caller-selected roots."""

    needles = {skill, f"${skill}", *action_resources}
    consumers: set[str] = set()
    for raw_root in roots:
        root = resolve_directory(raw_root, "automation root")
        for path in root.rglob("automation.toml"):
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if any(needle in text for needle in needles):
                consumers.add(str(path.resolve()))
    return sorted(consumers)


def choose_validator(
    repo: pathlib.Path, installed_skill: pathlib.Path
) -> tuple[pathlib.Path, str]:
    """Select the installed lifecycle checker; the target repository is input."""

    installed = (
        installed_skill.parent
        / "ceratops-skill-lifecycle"
        / "scripts"
        / "skills-consistency-source-validator.py"
    )
    if installed.is_file() and not installed.is_symlink():
        return installed, "installed"
    raise PacketError("installed lifecycle checker is unavailable")


def run_validator(
    validator: pathlib.Path, repo: pathlib.Path, skill: str, origin: str
) -> dict[str, Any]:
    """Run the installed checker with the Python named by its own manifest."""

    metadata = validator.parent.parent / ".runtime-manifest.json"
    try:
        if metadata.is_symlink() or not metadata.is_file():
            raise ValueError("installed runtime manifest is missing")
        runtime = pathlib.Path(json.loads(metadata.read_text(encoding="utf-8"))["python_runtime"])
        if not runtime.is_absolute() or not runtime.is_file():
            raise ValueError("installed Python runtime is unavailable")
        uv = shutil.which("uv")
        if uv is None:
            raise ValueError("uv is required to run the installed checker")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise PacketError(str(exc)) from exc
    command = [
        uv, "run", "--no-project", "--python", str(runtime), "python",
        str(validator),
        "--repo-root",
        str(repo),
        "--mode",
        "skill",
        "--skill",
        skill,
    ]
    try:
        result = subprocess.run(
            command,
            cwd=repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=180,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise source_provenance.SourceError(
            f"Could not run the source checker for {skill}: {exc}",
            details={"command": command, "cwd": str(repo), "exit_code": None,
                     "stdout": str(getattr(exc, "stdout", None) or "<absent>")[:CAPTURE_LIMIT],
                     "stderr": str(getattr(exc, "stderr", None) or "<absent>")[:CAPTURE_LIMIT]},
        ) from exc
    return {
        "path": relative(repo, validator),
        "origin": origin,
        "command": command,
        "status": "passed" if result.returncode == 0 else "failed",
        "returncode": result.returncode,
        "stdout": result.stdout[:CAPTURE_LIMIT],
        "stderr": result.stderr[:CAPTURE_LIMIT],
        "truncated": len(result.stdout) > CAPTURE_LIMIT or len(result.stderr) > CAPTURE_LIMIT,
    }


def configured_root_settings(installed_skill: pathlib.Path, blockers: list[str]) -> dict[str, Any]:
    """Read native command roots from the selected installation's Codex profile.

    Environment inheritance is not evidence that the bootstrap saved settings.
    Only the two owned keys are returned; unrelated configuration is never
    included in a packet or modified by this read-only audit.
    """
    path = installed_skill.parent.parent / "config.toml"
    evidence: dict[str, Any] = {"path": str(path), "status": "failed", "variables": {}}
    try:
        document = tomllib.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        blockers.append(f"Codex root settings unavailable in {path}: {exc}")
        return evidence
    policy = document.get("shell_environment_policy", {})
    settings = policy.get("set", {}) if isinstance(policy, Mapping) else {}
    if not isinstance(settings, Mapping):
        settings = {}
    for name in ("CERATOPS_PROJECTS_ROOT", "CERATOPS_TASK_TEMP_ROOT"):
        value = settings.get(name)
        valid = isinstance(value, str) and bool(value.strip()) and pathlib.Path(value).is_absolute()
        evidence["variables"][name] = {"defined": valid}
        if valid:
            evidence["variables"][name]["value"] = value
        else:
            blockers.append(f"Codex configuration {path} must define shell_environment_policy.set.{name} as an absolute directory.")
    if all(item["defined"] for item in evidence["variables"].values()):
        evidence["status"] = "passed"
    return evidence


def packet(
    args: argparse.Namespace, *, shared_sources: source_provenance.ReviewSources | None = None,
) -> dict[str, Any]:
    """Resolve the selected installed skill and its attributable review surfaces."""

    skill = args.skill.strip()
    if SKILL_RE.fullmatch(skill) is None:
        raise PacketError("--skill must be a safe lowercase hyphenated name")
    installed_skill = resolve_directory(args.installed_skill, "installed skill")
    if installed_skill.name != skill:
        raise PacketError("installed skill directory does not match --skill")
    runtime_path = installed_skill / ".runtime-manifest.json"
    runtime = read_json(runtime_path, "direct runtime manifest")
    required_runtime = {
        "schema",
        "skill",
        "runtime_source_id",
        "source_path",
        "source_repository_root",
        "validation_profile",
    }
    missing = sorted(required_runtime - set(runtime))
    if missing:
        raise PacketError(f"direct runtime manifest is missing: {missing[0]}")
    if runtime["schema"] != RUNTIME_SCHEMA or runtime["skill"] != skill:
        raise PacketError("direct runtime manifest identity is unsupported")
    repo, retained_paths, source_origin = source_provenance.resolve_review_source(
        runtime, args.repo_root, args.output.resolve(), shared_sources=shared_sources)

    source_value = str(runtime["source_path"])
    source_pure = pathlib.PurePosixPath(source_value)
    if (source_pure.is_absolute() or pathlib.PureWindowsPath(source_value).drive
            or ".." in source_pure.parts or "\\" in source_value):
        raise PacketError("runtime source_path is unsafe")
    source_skill = (repo / pathlib.Path(*source_pure.parts)).resolve(strict=True)
    if not source_skill.is_dir() or not source_skill.is_relative_to(repo):
        raise PacketError("runtime source skill is unavailable")
    if source_skill.name != skill or not (source_skill / "SKILL.md").is_file():
        raise PacketError("runtime source_path does not identify the selected skill")

    manifest_path = repo / "skills" / "skill-sections.json"
    manifest = read_json(manifest_path, "section manifest")
    if (
        manifest.get("runtime_source_id") != runtime["runtime_source_id"]
        or manifest.get("validation_profile") != runtime["validation_profile"]
    ):
        raise PacketError("runtime and source ownership identities differ")
    assignments = mapping(manifest.get("skills"), "section manifest skills")
    if skill not in assignments:
        raise PacketError("selected skill has no section-manifest assignment")
    section_names = string_list(assignments[skill], f"skills.{skill}")
    sections = mapping(manifest.get("sections"), "section manifest sections")
    blockers: list[str] = []
    codex_configuration = configured_root_settings(installed_skill, blockers)
    section_paths: list[str] = []
    for name in section_names:
        value = sections.get(name)
        if not isinstance(value, str):
            blockers.append(f"unknown section assignment: {name}")
            continue
        section_paths.append(existing_file(repo, value, blockers))

    action_map = mapping(manifest.get("actions", {}), "section manifest actions")
    raw_actions = mapping(action_map.get(skill, {}), f"actions.{skill}")
    action_assignments: dict[str, list[str]] = {}
    for action, names in raw_actions.items():
        if not isinstance(action, str):
            raise PacketError(f"actions.{skill} has a non-string path")
        action_assignments[action] = string_list(names, f"actions.{skill}.{action}")
        existing_file(source_skill, action, blockers)

    resources = source_resources(source_skill)
    for resource in resources:
        resource_root = repo if resource.startswith("skills/") else source_skill
        existing_file(resource_root, resource, blockers)
    payload_map = mapping(manifest.get("runtime_payloads", {}), "runtime payloads")
    payloads: list[object] = []
    for owner in ("*", skill):
        declared = payload_map.get(owner, [])
        if not isinstance(declared, list):
            raise PacketError(f"runtime_payloads.{owner} must be a list")
        payloads.extend(declared)

    source_files = tracked_files(repo, source_skill, retained_paths)
    scripts_root = source_skill / "scripts"
    helpers = [
        path
        for path in source_files
        if scripts_root.is_dir() and path.is_relative_to(scripts_root)
    ]
    metadata = source_skill / "agents" / "openai.yaml"
    if not metadata.is_file():
        blockers.append("missing source metadata: agents/openai.yaml")
    docs = sorted(
        {
            "SKILL.md",
            *resources,
            *(
                [relative(repo, repo / "README.md")]
                if (repo / "README.md").is_file()
                else []
            ),
        }
    )
    installers = [
        relative(repo, path)
        for path in (
            repo / "scripts" / "deploy-skills.py",
            repo
            / "skills"
            / "ceratops-skill-lifecycle"
            / "scripts"
            / "runtime"
            / "install-managed-skills.py",
        )
        if path.is_file()
    ]
    automation_roots = list(args.automation_root)
    repository_automations = repo / "automations"
    if repository_automations.is_dir():
        automation_roots.append(repository_automations)
    consumers = automation_consumers(
        automation_roots,
        skill,
        sorted({*resources, *action_assignments}),
    )
    validator, validator_origin = choose_validator(repo, installed_skill)
    validation = run_validator(validator, repo, skill, validator_origin)
    return {
        "schema": SCHEMA,
        "status": "packet_ready",
        "identity": {
            "skill": skill,
            "runtime_source_id": runtime["runtime_source_id"],
            "validation_profile": runtime["validation_profile"],
            "source_repository_root": str(repo),
            "recorded_repository_root": runtime["source_repository_root"],
            "source_commit": runtime.get("source_commit"),
            "source_resolution": source_origin,
            "source_path": source_value,
            "installed_path": str(installed_skill),
            "runtime_manifest": str(runtime_path),
        },
        "surfaces": {
            "skill": relative(repo, source_skill / "SKILL.md"),
            "metadata": relative(repo, metadata),
            "sections": section_paths,
            "actions": action_assignments,
            "resources": resources,
            "runtime_payloads": payloads,
            "helpers": [path.relative_to(source_skill).as_posix() for path in helpers],
            "helper_callers": helper_callers(source_skill, helpers, source_files),
            "installers": installers,
            "validator": relative(repo, validator),
            "documentation": docs,
            "automation_consumers": consumers,
        },
        "validator": validation,
        "codex_configuration": codex_configuration,
        "blockers": sorted(set(blockers)),
    }


def output_path(path: pathlib.Path) -> pathlib.Path:
    """Require one new evidence file under an existing directory."""

    supplied = path.expanduser()
    if supplied.is_symlink() or supplied.is_junction():
        raise PacketError(f"output cannot be a link: {supplied}")
    target = supplied.resolve()
    if target.exists():
        raise PacketError(f"output already exists: {target}")
    if not target.parent.is_dir():
        raise PacketError(f"output parent is unavailable: {target.parent}")
    return target


def build_parser() -> argparse.ArgumentParser:
    """Select individual packet, inventory or cleanup operation."""

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", type=pathlib.Path,
                        help="prepare the supplied inventory's reports and keep their sources open until finish or EOF")
    parser.add_argument("--skill")
    parser.add_argument("--repo-root", type=pathlib.Path)
    parser.add_argument("--installed-skill", type=pathlib.Path)
    parser.add_argument("--output", type=pathlib.Path)
    parser.add_argument("--cleanup-output", type=pathlib.Path,
                        help="remove one completed packet and its owned source view")
    parser.add_argument(
        "--automation-root",
        action="append",
        type=pathlib.Path,
        default=[],
        help="explicit automation tree; may be repeated",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Prepare the requested evidence and retire views after their readers finish."""

    parser = build_parser()
    args = parser.parse_args(argv)
    building = (args.skill, args.repo_root, args.installed_skill, args.output)
    if args.inventory is not None:
        if any(value is not None for value in building) or args.cleanup_output is not None:
            parser.error("--inventory cannot be combined with individual packet inputs or cleanup")
    elif args.cleanup_output is not None:
        if any(value is not None for value in building) or args.automation_root:
            parser.error("--cleanup-output cannot be combined with packet inputs")
    elif any(value is None for value in building):
        parser.error("--skill, --repo-root, --installed-skill and --output are required")
    supplied = (args.inventory or args.cleanup_output or args.output).expanduser()
    if supplied.is_symlink() or supplied.is_junction() or supplied.parent.is_symlink() or supplied.parent.is_junction():
        parser.error("packet output cannot be a link")
    target = supplied.resolve()
    try:
        if not target.parent.is_dir():
            raise PacketError(f"output parent is unavailable: {target.parent}")
        workspace = target.parent
        family = "_global-skills-consistency-review-"
        if args.inventory is not None:
            # The scheduled caller already supplies a private project-temp run
            # directory. Only this named family reserves sources/ and packet files.
            if not workspace.name.startswith(family) or workspace.name == family:
                raise PacketError(f"Use the dedicated {family}<run> temporary directory for inventory reviews")
            if target.name != "_inventory.json":
                raise PacketError("Use _inventory.json in the run directory so every skill can use <skill>.json")
            # Each scheduled run has its own existing temp directory and inventory.
            # An OS lock held through the review distinguishes a live reader from
            # an abandoned tree. Standalone packet directories have no shared sources.
            for previous in workspace.parent.glob(family + "*"):
                if previous == workspace or previous.is_symlink() or previous.is_junction() or not previous.is_dir():
                    continue
                previous_lock = previous / "._skill-source-reports.lock"
                old_inventory = previous / target.name
                if not (previous_lock.is_file() or (old_inventory.is_file() and (previous / "sources").is_dir())):
                    continue
                try:
                    with source_provenance.source_lock(previous_lock, wait=False, retire_empty_directory=True):
                        if not old_inventory.exists():
                            continue
                        if old_inventory.is_symlink() or old_inventory.is_junction():
                            raise PacketError(f"Previous inventory is a link: {old_inventory}")
                        old_rows = read_json(old_inventory, "review inventory")["skills"]
                        source_provenance.remove_review_source(old_inventory, retire_inventory=True, packets=[
                            previous / (entry["skill"] + ".json") for entry in old_rows
                        ])
                except source_provenance.SourceBusy:
                    continue

        with source_provenance.source_lock(workspace / "._skill-source-reports.lock",
                                           wait=args.inventory is None, retire_empty_directory=args.inventory is not None):
            if args.inventory is not None:
                inventory = read_json(target, "review inventory")
                rows = inventory["skills"]
                packets = [workspace / (entry["skill"] + ".json") for entry in rows]
                source_provenance.remove_review_source(target, packets=packets)
                for output in packets:
                    output_path(output)
                shared_sources: source_provenance.ReviewSources = {}
                blocked = []
                try:
                    (workspace / "sources").mkdir()
                    for entry, output in zip(rows, packets, strict=True):
                        selection = argparse.Namespace(
                            skill=entry["skill"], repo_root=pathlib.Path(entry["source_repository_root"]),
                            installed_skill=pathlib.Path(entry["installed_path"]), output=output,
                            automation_root=args.automation_root,
                        )
                        try:
                            result = packet(selection, shared_sources=shared_sources)
                        except (PacketError, source_provenance.SourceError, OSError, ValueError) as exc:
                            # An unavailable revision blocks only the skills that depend on it.
                            blocked.append(entry["skill"])
                            result = {"schema": SCHEMA, "status": "blocked", "identity": entry,
                                      "blockers": [str(exc)], "details": getattr(exc, "details", {})}
                        output.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n",
                                          encoding="utf-8", newline="\n")
                    print(json.dumps({"status": "packets_ready", "reports": [str(path) for path in packets],
                                      "blocked_skills": blocked,
                                      "inventory_blockers": inventory.get("blockers", [])}), flush=True)
                    # The caller keeps stdin open while using the paths in these
                    # reports. No timers, polling or age guesses about other readers.
                    answer = sys.stdin.readline()
                    if answer and answer.strip() != "finish":
                        raise PacketError("Expected finish after consuming the review packets")
                finally:
                    source_provenance.remove_review_source(target, packets=packets, retire_inventory=True)
            elif args.cleanup_output is not None:
                if target.exists() and read_json(target, "review packet").get("schema") != SCHEMA:
                    raise PacketError("cleanup target is not a skill review packet")
                source_provenance.remove_review_source(target)
                target.unlink(missing_ok=True)
            else:
                output_path(target)
                try:
                    result = packet(args)
                    target.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n",
                                      encoding="utf-8", newline="\n")
                except BaseException:
                    source_provenance.remove_review_source(target)
                    target.unlink(missing_ok=True)
                    raise
        print("OK")
        return 0
    except (PacketError, source_provenance.SourceError, OSError, ValueError) as exc:
        details = getattr(exc, "details", {})
        print(f"error: {exc}" + (f"; {json.dumps(details)}" if details else ""), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
