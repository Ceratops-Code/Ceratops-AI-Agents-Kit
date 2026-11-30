"""Collect local-repository facts for contract evaluation."""

from __future__ import annotations

import base64
import fnmatch
import json
import os
import pathlib
import posixpath
import re
import shlex
import shutil
import subprocess
import tomllib
import xml.etree.ElementTree as ET
from contextlib import ExitStack
from typing import Any

import yaml
from ceratops_repo_compatibility_engine.compatibility_contract import (
    load_compatibility_contract,
)
from ceratops_repo_compatibility_engine.sdlc_contract_validation import (
    read_contract,
)
from ceratops_repo_compatibility_engine.validate_ceratops_compatibility import (
    CompatibilityResult,
    validate_ceratops_compatibility,
)

from github_contract_engine.github_api import run_gh_api, run_gh_graphql

USES_RE = re.compile(r"^\s*uses:\s*([^@\s]+)@([^\s#]+)", re.MULTILINE)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
PUBLISH_RE = re.compile(
    r"(gh\s+release\s+(?:create|upload)|softprops/action-gh-release|"
    r"actions/upload-release-asset|npm\s+(?:stage\s+)?publish|twine upload|"
    r"pypa/gh-action-pypi-publish|uv publish|hatch publish|poetry publish|"
    r"docker push|podman push|oras push|cargo publish|gem push|nuget push|"
    r"mvn(?:w)?\s+deploy|gradle(?:w)?\s+publish|Publish-Module|helm push|"
    r"goreleaser release|wingetcreate submit)",
    re.IGNORECASE,
)
DOCKER_BUILD_PUSH_ACTION_RE = re.compile(r"docker/build-push-action@", re.IGNORECASE)
DOCKER_PUSH_ENABLED_RE = re.compile(r"(?im)^\s*push\s*:\s*['\"]?true['\"]?\s*(?:#.*)?$")
SITE_PUBLISH_RE = re.compile(
    r"(actions/deploy-pages@|peaceiris/actions-gh-pages@|"
    r"github-pages-deploy-action@|mkdocs\s+gh-deploy\b|"
    r"\bgh-pages\s+(?:-d|--dist)\b)",
    re.IGNORECASE,
)
SECRET_NAME_RE = re.compile(
    r"\b(?:ARG|ENV)\s+[A-Za-z0-9_]*(?:TOKEN|SECRET|PASSWORD|KEY)[A-Za-z0-9_]*\b",
    re.IGNORECASE,
)
TEXT_SUFFIXES = {
    ".cfg",
    ".csproj",
    ".fsproj",
    ".gemspec",
    ".gradle",
    ".json",
    ".kts",
    ".lock",
    ".md",
    ".ps1",
    ".psd1",
    ".py",
    ".rb",
    ".rs",
    ".sh",
    ".sln",
    ".toml",
    ".tf",
    ".txt",
    ".vbproj",
    ".yaml",
    ".yml",
    ".xml",
}
SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
}
DEPENDABOT_PATTERNS = {
    "apm": ["apm.yml"],
    "bazel": ["MODULE.bazel", "WORKSPACE", "WORKSPACE.bazel"],
    "bun": ["bun.lock", "bun.lockb"],
    "composer": ["composer.json"],
    "conda": ["environment.yml", "environment.yaml"],
    "deno": ["deno.json", "deno.jsonc"],
    "devcontainers": [".devcontainer.json", ".devcontainer/devcontainer.json", ".devcontainer/*/devcontainer.json",
                      "**/.devcontainer/devcontainer.json", "**/.devcontainer/*/devcontainer.json"],
    "docker-compose": ["compose.yml", "compose.yaml", "docker-compose.yml", "docker-compose.yaml"],
    "elm": ["elm.json"],
    "gitsubmodule": [".gitmodules"],
    "helm": ["Chart.yaml"],
    "julia": ["Project.toml", "JuliaProject.toml"],
    "mix": ["mix.exs"],
    "nix": ["flake.nix"],
    "npm": ["package.json"],
    "opentofu": ["*.tofu", "*.tofu.json", ".opentofu-version"],
    "pre-commit": [".pre-commit.yml", ".pre-commit.yaml", ".pre-commit-config.yml", ".pre-commit-config.yaml"],
    "pub": ["pubspec.yaml"],
    "sbt": ["build.sbt"],
    "swift": ["Package.swift", "*.xcodeproj/project.xcworkspace/xcshareddata/swiftpm/Package.resolved",
              "*.xcworkspace/xcshareddata/swiftpm/Package.resolved"],
    "terraform": ["*.tf", "*.tf.json"],
    "vcpkg": ["vcpkg.json", "vcpkg-configuration.json"],
    "pip": ["pyproject.toml", "setup.cfg", "setup.py", "Pipfile", "requirements*.txt"],
    "uv": ["uv.lock"],
    "docker": ["Dockerfile", "**/Dockerfile"],
    "github-actions": [".github/workflows/*.yml", ".github/workflows/*.yaml"],
    "gomod": ["go.mod"],
    "cargo": ["Cargo.toml"],
    "maven": ["pom.xml"],
    "gradle": ["build.gradle", "build.gradle.kts"],
    "nuget": ["*.csproj", "*.fsproj", "*.vbproj", "*.vcxproj", "*.sln", "*.nuspec", "packages.config"],
    "bundler": ["Gemfile", "*.gemspec"],
}
ARTIFACT_DETECTOR_KEYS = {
    "artifact_type",
    "confidence",
    "when_any_path_matches",
    "and_when_any_path_matches",
    "and_when_matching_path_contains_any",
    "and_when_matching_path_contains_all",
    "and_when_matching_json_field_not_true",
    "when_workflow_contains_any",
    "and_when_workflow_contains_any",
    "and_when_workflow_contains_all",
    "when_release_assets_count_gt",
    "when",
}
ARTIFACT_DETECTOR_SURFACES = (
    "candidate_detectors",
    "external_publish_detectors",
)
ARTIFACT_PUBLICATION_EVIDENCE_KEYS = {
    "when_workflow_contains_any",
    "and_when_workflow_contains_any",
    "and_when_workflow_contains_all",
    "when_release_assets_count_gt",
    "when",
}
ARTIFACT_DETECTOR_WHEN = {
    "repo.has_pages == true",
}
COLLECTION_KEYS = {
    "ignore_paths",
    "ignore_windows_path_prefixes",
    "regex_patterns",
}
WINDOWS_PATH_PREFIX_DEFAULTS = {
    "%ProgramFiles%": ("ProgramFiles", r"C:\Program Files"),
    "%ProgramFiles(x86)%": ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
    "%SystemRoot%": ("SystemRoot", r"C:\Windows"),
}
WINDOWS_PATH_BOUNDARIES = frozenset("\\/\"'`,;)]}\r\n\t")


def path_matches(paths: list[str], patterns: list[str]) -> bool:
    """Return whether any normalized repository path matches any glob."""

    return any(fnmatch.fnmatch(path, pattern) for path in paths for pattern in patterns)


def matching_paths(paths: list[str], patterns: list[str]) -> list[str]:
    """Return stable repository paths matching any glob."""

    return sorted(
        {
            path
            for path in paths
            for pattern in patterns
            if fnmatch.fnmatch(path, pattern)
        }
    )


def _dependabot_ecosystems(
    paths: list[str],
    texts: dict[str, str] | None = None,
    native_files: dict[str, list[str]] | None = None,
) -> dict[str, list[str]]:
    """Identify package manifests for repository setup and health. Runtime pins belong to Renovate."""

    # Dependency manifests may live under a tooling or application directory.
    # Keep workflow patterns anchored, while basename patterns cover any depth.
    patterns_by_ecosystem = {
        name: [
            item
            for pattern in patterns
            for item in (
                [pattern, "**/" + pattern] if "/" not in pattern else [pattern]
            )
        ]
        for name, patterns in DEPENDABOT_PATTERNS.items()
    }
    ecosystems = {
        name: matching_paths(paths, patterns)
        for name, patterns in patterns_by_ecosystem.items()
        if path_matches(paths, patterns)
    }
    # Renovate identifies the files. Only translate ecosystem names where
    # the two providers use different names for the same package format.
    aliases = {
        "bazel-module": "bazel", "devcontainer": "devcontainers", "dockerfile": "docker",
        "gemspec": "bundler", "helm-requirements": "helm", "helm-values": "helm", "helmv3": "helm",
        "pep621": "pip", "pip-compile": "pip", "pip_requirements": "pip",
        "pip_setup": "pip", "pipenv": "pip", "poetry": "pip",
        "git-submodules": "gitsubmodule",
    }
    visible_paths = set(paths)
    for manager, discovered in (native_files or {}).items():
        ecosystem = aliases.get(manager, manager)
        if ecosystem in DEPENDABOT_PATTERNS:
            ecosystems[ecosystem] = sorted(set(ecosystems.get(ecosystem, ())) | (set(discovered) & visible_paths))
    # Bun and npm share package.json, including at workspace members. Only a
    # Bun lock or an explicit packageManager declaration selects the Bun updater.
    bun_projects: set[str] = set()
    manifests = ecosystems.get("npm", [])
    for manifest in manifests:
        parent = pathlib.PurePosixPath(manifest).parent
        try:
            package = json.loads((texts or {}).get(manifest) or "{}")
        except ValueError:
            package = {}
        if not ({(parent / lock).as_posix() for lock in ("bun.lock", "bun.lockb")} & visible_paths
                or isinstance(package, dict) and str(package.get("packageManager", "")).startswith("bun@")):
            continue
        bun_projects.add(manifest)
        members, excluded = _workspace_patterns("bun", manifest, texts or {})
        bun_projects.update(path for path in manifests if _workspace_member(
            parent, pathlib.PurePosixPath(path).parent, members, excluded))
    ecosystems["bun"] = sorted(bun_projects)
    ecosystems["npm"] = sorted(set(manifests) - bun_projects)
    ecosystems["nix"] = [path for path in ecosystems.get("nix", []) if
                         pathlib.PurePosixPath(path).with_name("flake.lock").as_posix() in visible_paths]
    # Both infrastructure tools read .tf files. An OpenTofu marker chooses
    # the updater for that directory without registering a runtime pin as a module.
    tofu = ecosystems.get("opentofu", [])
    tofu_dirs = {posixpath.dirname(path) for path in tofu}
    shared = {path for path in ecosystems.get("terraform", []) if posixpath.dirname(path) in tofu_dirs}
    ecosystems["opentofu"] = sorted(shared | {p for p in tofu if posixpath.basename(p) != ".opentofu-version"})
    ecosystems["terraform"] = sorted(set(ecosystems.get("terraform", [])) - shared)
    ecosystems = {name: files for name, files in ecosystems.items() if files}
    if "uv" not in ecosystems:
        return ecosystems

    uv_manifests = {
        (pathlib.PurePosixPath(lock).parent / "pyproject.toml").as_posix()
        for lock in ecosystems["uv"]
    } & set(paths)
    # A uv workspace has one root lockfile, including its declared members.
    for manifest in sorted(uv_manifests):
        members, excluded = _workspace_patterns("uv", manifest, texts or {})
        root = pathlib.PurePosixPath(manifest).parent
        uv_manifests.update(
            path
            for path in paths
            if path.endswith("/pyproject.toml")
            and _workspace_member(
                root, pathlib.PurePosixPath(path).parent, members, excluded
            )
        )
    ecosystems["uv"] = sorted({*ecosystems["uv"], *uv_manifests})

    pip_paths = [path for path in ecosystems.get("pip", []) if path not in uv_manifests]
    if pip_paths:
        ecosystems["pip"] = pip_paths
    else:
        ecosystems.pop("pip", None)
    return ecosystems


def _workspace_patterns(
    ecosystem: str,
    manifest: str,
    texts: dict[str, str],
) -> tuple[list[str], list[str]]:
    """Read declared workspace membership without executing project code."""
    try:
        content = texts.get(manifest, "")
        if ecosystem in {"npm", "bun"}:
            document = json.loads(content)
            members = document.get("workspaces", [])
            if isinstance(members, dict):
                members = members.get("packages", [])
            pnpm = (
                pathlib.PurePosixPath(manifest).parent / "pnpm-workspace.yaml"
            ).as_posix()
            if pnpm in texts:
                members = yaml.safe_load(texts[pnpm]).get("packages", [])
            excluded: Any = []
        else:
            document = tomllib.loads(content)
            workspace = (
                document.get("tool", {}).get("uv", {})
                if ecosystem == "uv"
                else document
            ).get("workspace", {})
            members, excluded = (
                workspace.get("members", []),
                workspace.get("exclude", []),
            )
        if not isinstance(members, list) or not isinstance(excluded, list):
            return [], []
        return (
            [
                item
                for item in members
                if isinstance(item, str) and not item.startswith("!")
            ],
            [item for item in excluded if isinstance(item, str)]
            + [
                item[1:]
                for item in members
                if isinstance(item, str) and item.startswith("!")
            ],
        )
    except (ValueError, TypeError, AttributeError, yaml.YAMLError):
        # Invalid project metadata cannot prove membership; keep child coverage explicit.
        return [], []


def _workspace_member(
    root: pathlib.PurePosixPath,
    candidate: pathlib.PurePosixPath,
    members: list[str],
    excluded: list[str],
) -> bool:
    if candidate == root or not candidate.is_relative_to(root):
        return False
    relative = candidate.relative_to(root)
    return any(
        relative.full_match(pattern, case_sensitive=True) for pattern in members
    ) and not any(
        relative.full_match(pattern, case_sensitive=True) for pattern in excluded
    )


def _dependabot_project_links(
    ecosystem: str,
    manifests: list[str],
    texts: dict[str, str],
    manifest_directories: dict[str, str] | None = None,
) -> dict[str, set[str]]:
    """Map project directories to statically declared child projects.

    Parent configuration covers declared members, not every directory below it.
    Dynamic build declarations that cannot be resolved remain explicit coverage
    candidates. This is a configuration check, not execution of Dependabot.
    """
    directories: set[str] = set()
    for path in manifests:
        directory = posixpath.dirname(path)
        if ecosystem == "devcontainers" and "/.devcontainer/" in "/" + path:
            directory = ("/" + path).split("/.devcontainer/", 1)[0].lstrip("/")
        elif ecosystem == "swift" and path.endswith("/Package.resolved"):
            project = next((part for part in pathlib.PurePosixPath(path).parents
                            if part.suffix in {".xcodeproj", ".xcworkspace"} and part.name != "project.xcworkspace"), None)
            if project is not None:
                directory = posixpath.dirname(project.as_posix())
        directories.add("/" + directory)
        if manifest_directories is not None:
            manifest_directories[path] = "/" + directory
    links: dict[str, set[str]] = {directory: set() for directory in directories}
    for manifest in manifests:
        parent = pathlib.PurePosixPath(manifest).parent
        directory = "/" + (parent.as_posix() if parent.as_posix() != "." else "")
        name = pathlib.PurePosixPath(manifest).name
        if (ecosystem, name) in {
            ("npm", "package.json"),
            ("bun", "package.json"),
            ("uv", "pyproject.toml"),
            ("cargo", "Cargo.toml"),
        }:
            members, excluded = _workspace_patterns(ecosystem, manifest, texts)
            links[directory].update(
                candidate
                for candidate in directories
                if _workspace_member(
                    parent,
                    pathlib.PurePosixPath(candidate.lstrip("/")),
                    members,
                    excluded,
                )
            )
        references = []
        if ecosystem == "maven":
            try:
                document = ET.fromstring(texts.get(manifest, ""))
                references = [
                    element.text.strip()
                    for element in document.iter()
                    if element.tag.split("}")[-1] == "module" and element.text
                ]
            except ET.ParseError:
                pass
        elif ecosystem == "gradle":
            # Dependabot resolves Gradle's literal include/includeBuild declarations.
            settings = "\n".join(
                texts.get((parent / filename).as_posix(), "")
                for filename in ("settings.gradle", "settings.gradle.kts")
            )
            for declaration in re.findall(
                r"(?m)^\s*include(?:Build)?\s*(?:\(([^)]*)\)|([^\n]+))", settings
            ):
                references.extend(
                    value.replace(":", "/").lstrip("/")
                    for value in re.findall(
                        r"['\"]([^'\"]+)['\"]", "".join(declaration)
                    )
                )
            if (parent / "buildSrc" / name).as_posix() in manifests:
                references.append("buildSrc")
        elif ecosystem == "nuget" and name.endswith(".sln"):
            references = [
                posixpath.dirname(value.replace("\\", "/"))
                for value in re.findall(
                    r'Project\([^\n]+?=\s*"[^"\n]*",\s*"([^"\n]+\.(?:csproj|fsproj|vbproj))"',
                    texts.get(manifest, ""),
                )
            ]
        for reference in references:
            candidate = posixpath.normpath(posixpath.join(directory, reference))
            if candidate in directories and candidate != directory:
                links[directory].add(candidate)
    return links


def collect_dependency_coverage(
    local: dict[str, Any], default_branch: str = "", *, is_fork: bool = False,
    repository: str | None = None,
) -> dict[str, Any]:
    """Report each bot's settings and the dependency files covered by its role.

    GitHub's singular directory is literal; directories may contain globs.
    Matching uses POSIX case-sensitive paths even when this collector runs on
    Windows. No network, package installation, or project execution occurs.
    """
    policy = load_compatibility_contract()["dependency_maintenance"]
    renovate = local.get("renovate", {})
    effective = renovate.get("effective_settings", {})
    policy_errors = list(renovate.get("errors", []))
    declaration = renovate.get("declarations", {}).get("renovate.json", {})
    if renovate.get("inherited_policy"):
        declaration = effective
    # Declared maintenance paths are available even for a GitHub-only health check.
    identity = (repository or renovate.get("repository") or "").casefold()
    maintenance_scope: list[str] = next(
        (paths for name, paths in policy["dependency_owned_paths"].items() if name.casefold() == identity),
        [],
    )
    scope = maintenance_scope if renovate.get("central_only") else declaration.get("includePaths") or maintenance_scope
    known_fork = bool(maintenance_scope and renovate.get("central_only")) or declaration.get("forkProcessing") == "enabled"
    scope_valid = True
    if scope and (not isinstance(scope, list) or any(
        not isinstance(item, str) or not item or item.startswith(("!", "/"))
        or ".." in item.split("/") or any(char in item for char in "{}\\") for item in scope
    )):
        policy_errors.append("Dependency ownership includePaths must use positive repository-relative paths or glob patterns")
        scope = []
        scope_valid = False
    if is_fork and policy["require_explicit_fork_scope"] and (not known_fork or not scope):
        policy_errors.append("Maintained forks require effective forkProcessing enabled and explicit owned includePaths")
    files = local.get("files", [])
    owned_files = [name for name in files if (not scope and not is_fork or any(
        pathlib.PurePosixPath(name).full_match(pattern, case_sensitive=True) for pattern in scope
    )) and (not maintenance_scope or maintenance_scope == scope or any(
        pathlib.PurePosixPath(name).full_match(pattern, case_sensitive=True) for pattern in maintenance_scope
    ))]
    metadata = local.get("dependabot", {})
    ecosystems = {name: [path for path in paths if path in owned_files]
                  for name, paths in metadata.get("ecosystems", {}).items()}
    ecosystems = {name: paths for name, paths in ecosystems.items() if paths}
    if (renovate.get("config_paths") or renovate.get("inherited_policy")) and renovate.get("status") == "ok":
        for key, expected in policy["renovate_expected_settings"].items():
            actual = effective.get(key)
            matches = (isinstance(actual, dict) and all(actual.get(k) == v for k, v in expected.items())
                       if isinstance(expected, dict) else actual == expected)
            if not matches:
                policy_errors.append(f"Renovate {key} must be {json.dumps(expected)} after presets are applied")
    # Files outside Dependabot's manifest vocabulary must be explicitly covered
    # by Renovate extraction or remain visible as manual maintenance. This is
    # source inventory, not a second dependency-version resolver.
    other_sources = [name for name in owned_files if pathlib.PurePosixPath(name).name in {
        ".nvmrc", ".node-version", ".python-version", ".tool-versions", "mise.toml", ".mise.toml",
        "global.json", "rust-toolchain.toml", "rust-toolchain", "gradle-wrapper.properties",
        "conanfile.py", "conanfile.txt", "CMakePresets.json",
    }]
    missing_other_sources = (sorted(set(other_sources) - set(renovate.get("dependency_files", [])))
                             if renovate.get("mode") != "hosted" else [])
    if missing_other_sources:
        policy_errors.append("Dependency sources without automated coverage: " + ", ".join(missing_other_sources))
    text = local.get("texts", {}).get(metadata.get("config_path"), "")
    result: dict[str, Any] = {
        "renovate": renovate,
        "policy_errors": policy_errors,
        "owned_files": owned_files,
        "owned_paths": scope,
        "upstream_dependency_manifests": next(
            (paths for name, paths in policy["upstream_dependency_manifests"].items() if name.casefold() == identity), []
        ),
        "ownership_known": scope_valid and not renovate.get("unresolved_repository_scope") and (bool(maintenance_scope) or renovate.get("status") not in {"blocked", "unavailable"}) and (not is_fork or bool(scope) and known_fork),
        "outside_owned_scope": sorted(set(files) - set(owned_files)),
        "uncovered_dependency_sources": missing_other_sources,
        "requires_dependabot": bool(ecosystems),
        "config_present": bool(metadata.get("config_path")),
        "text_available": bool(text),
        "ecosystems": sorted(ecosystems),
        "configured_ecosystems": [],
        "missing_ecosystems": [],
        "missing_manifest_directories": [],
        "uncovered_manifests": [],
        "unmatched_configured_directories": [],
        "config_errors": [],
        "version_update_target_errors": [],
        "updates_present": False,
        "schedule_present": False,
    }
    errors = result["config_errors"]
    if not ecosystems and not metadata.get("config_path"):
        return result
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError:
        document = None
        errors.append("Dependabot configuration is not valid YAML")
    updates = document.get("updates") if isinstance(document, dict) else None
    if not isinstance(document, dict) or document.get("version") != 2:
        errors.append("Dependabot configuration must be a version 2 mapping")
    if not isinstance(updates, list) or not updates:
        errors.append("updates must be a nonempty list")
        updates = []
    result["updates_present"] = bool(updates)
    schedules = []
    manifest_directories: dict[str, str] = {}
    projects: dict[str, dict[str, set[str]]] = {
        name: (
            {"/": set()}
            if name == "github-actions"
            else _dependabot_project_links(name, paths, local.get("texts", {}), manifest_directories)
        )
        for name, paths in ecosystems.items()
    }
    covered: dict[str, set[str]] = {name: set() for name in ecosystems}
    configured = set()
    for index, update in enumerate(updates, 1):
        label = f"updates[{index}]"
        if not isinstance(update, dict):
            errors.append(f"{label} must be a mapping")
            schedules.append(False)
            continue
        ecosystem = update.get("package-ecosystem")
        if not isinstance(ecosystem, str) or not ecosystem:
            errors.append(f"{label}.package-ecosystem must be a nonempty string")
            continue
        schedule = update.get("schedule")
        schedules.append(isinstance(schedule, dict) and bool(schedule.get("interval")))
        target = update.get("target-branch")
        limit = update.get("open-pull-requests-limit")
        security_only = type(limit) is int and limit == 0
        if not security_only and target != "release/local":
            target_branch = load_compatibility_contract()["dependency_updates"]["target-branch"]
            result["version_update_target_errors"].append(
                f"{label}.target-branch must be {target_branch} for version updates"
            )
        if security_only:
            continue
        if target not in (None, default_branch, "release/local"):
            continue
        configured.add(ecosystem)
        plural = "directories" in update
        if plural == ("directory" in update):
            errors.append(
                f"{label} must specify exactly one of directory or directories"
            )
            continue
        directories = update.get("directories") if plural else [update.get("directory")]
        if not isinstance(directories, list) or not directories:
            errors.append(f"{label}.directories must be a nonempty list")
            continue
        for pattern in directories:
            if (
                not isinstance(pattern, str)
                or not pattern.startswith("/")
                or pattern.startswith("//")
                or "\\" in pattern
                or any(part in {".", ".."} for part in pattern.split("/"))
                or (not plural and any(char in pattern for char in "*?[]"))
            ):
                errors.append(f"{label} has an invalid manifest directory: {pattern!r}")
                continue
            pattern = pattern.rstrip("/") or "/"
            matched = {
                directory
                for directory in projects.get(ecosystem, {})
                if pathlib.PurePosixPath(directory).full_match(
                    pattern, case_sensitive=True
                )
            }
            if not matched and ecosystem in ecosystems:
                result["unmatched_configured_directories"].append(
                    f"{ecosystem}: {pattern}"
                )
            # Follow declared workspace/module edges, including nested workspaces.
            pending = list(matched)
            while pending:
                directory = pending.pop()
                if directory in covered[ecosystem]:
                    continue
                covered[ecosystem].add(directory)
                pending.extend(projects[ecosystem][directory] - covered[ecosystem])
    result["schedule_present"] = bool(schedules) and all(schedules)
    result["configured_ecosystems"] = sorted(configured)
    result["missing_ecosystems"] = sorted(set(ecosystems) - configured)
    result["missing_manifest_directories"] = sorted(
        f"{name}: {directory}"
        for name, directories in projects.items()
        for directory in set(directories) - covered[name]
    )
    result["uncovered_manifests"] = sorted({
        (name, path) for name, paths in ecosystems.items() for path in paths
        if ("/" if name == "github-actions" else manifest_directories[path]) not in covered[name]
    })
    result["unmatched_configured_directories"] = sorted(
        set(result["unmatched_configured_directories"])
    )
    return result


def _readable_text(path: pathlib.Path) -> bool:
    return (
        path.name in {"Dockerfile", "Gemfile", "gradle.properties"}
        or path.suffix.lower() in TEXT_SUFFIXES
        or path.name.startswith("README")
    )


def _walk_candidates(root: pathlib.Path) -> list[pathlib.Path]:
    return list(root.rglob("*"))


def _local_candidates(
    root: pathlib.Path,
) -> tuple[list[pathlib.Path], str | None]:
    """Use Git's tracked/ignore model, with a visible fallback on inventory failure."""

    if not (root / ".git").exists():
        return _walk_candidates(root), None
    result = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
        ],
        check=False,
        capture_output=True,
    )
    if result.returncode != 0:
        detail = os.fsdecode(result.stderr).strip() or f"exit {result.returncode}"
        return (
            _walk_candidates(root),
            f"git visible-file inventory failed: {detail[:240]}",
        )
    relative_paths = [
        pathlib.Path(os.fsdecode(raw_path))
        for raw_path in result.stdout.split(b"\0")
        if raw_path
    ]
    relative_paths.sort(key=lambda path: path.as_posix())
    return [root / relative_path for relative_path in relative_paths], None


def scan_local(path: str | None) -> dict[str, Any]:
    """Read bounded visible text without following symlinks or ignored trees."""

    if not path:
        return {
            "available": False,
            "root": None,
            "files": [],
            "texts": {},
            "errors": ["local repository path was not provided"],
        }
    root = pathlib.Path(path).resolve()
    if not root.is_dir():
        return {
            "available": False,
            "root": str(root),
            "files": [],
            "texts": {},
            "errors": ["local repository path is not a directory"],
        }
    files: list[str] = []
    texts: dict[str, str] = {}
    errors: list[str] = []
    candidates, inventory_error = _local_candidates(root)
    if inventory_error:
        errors.append(inventory_error)
    for candidate in candidates:
        relative = candidate.relative_to(root)
        if (
            any(part in SKIP_DIRS for part in relative.parts)
            or candidate.is_symlink()
            or not candidate.is_file()
        ):
            continue
        name = relative.as_posix()
        files.append(name)
        if _readable_text(candidate) and candidate.stat().st_size <= 1_000_000:
            try:
                payload = candidate.read_bytes()
                encoding = "utf-8"
                if candidate.suffix.lower() in {".html", ".htm"}:
                    # Legacy dependency documentation may declare a real HTML
                    # encoding. Honor it without silently repairing source or
                    # applying permissive decoding to scripts/configuration.
                    declared = re.search(
                        br"<meta\b[^>]*\bcharset\s*=\s*['\"]?\s*([-\w.]+)",
                        payload[:4096], re.IGNORECASE,
                    )
                    if payload.startswith(b"\xef\xbb\xbf"):
                        encoding = "utf-8-sig"
                    elif declared:
                        encoding = declared[1].decode("ascii")
                texts[name] = payload.decode(encoding)
            except (OSError, UnicodeError, LookupError) as exc:
                errors.append(f"{name}: {exc}")
    return {
        "available": True,
        "root": str(root),
        "files": sorted(files),
        "texts": texts,
        "errors": errors,
    }


def _expanded_windows_path_prefix(value: str) -> str:
    if value == "$CODEX_HOME":
        return os.environ.get("CODEX_HOME") or str(pathlib.Path.home() / ".codex")
    environment = WINDOWS_PATH_PREFIX_DEFAULTS.get(value)
    if environment is None:
        return value
    variable, fallback = environment
    return os.environ.get(variable) or fallback


def _collapse_source_backslashes(value: str) -> str:
    while "\\\\" in value:
        value = value.replace("\\\\", "\\")
    return value


def _has_ignored_windows_prefix(
    text: str, start: int, configured_prefixes: list[str]
) -> bool:
    candidate = _collapse_source_backslashes(text[start:]).casefold()
    for configured in configured_prefixes:
        prefix = (
            _collapse_source_backslashes(_expanded_windows_path_prefix(configured))
            .rstrip("\\/")
            .casefold()
        )
        if not prefix or not candidate.startswith(prefix):
            continue
        if (
            len(candidate) == len(prefix)
            or candidate[len(prefix)] in WINDOWS_PATH_BOUNDARIES
        ):
            return True
    return False


def _workflow_files(local: dict[str, Any]) -> dict[str, str]:
    return {
        path: text
        for path, text in local["texts"].items()
        if path.startswith(".github/workflows/")
        and path.lower().endswith((".yml", ".yaml"))
    }


def _workflow_has_publish_evidence(text: str) -> bool:
    """Return whether one workflow contains an actual publication operation."""

    return bool(
        PUBLISH_RE.search(text)
        or SITE_PUBLISH_RE.search(text)
        or (
            DOCKER_BUILD_PUSH_ACTION_RE.search(text)
            and DOCKER_PUSH_ENABLED_RE.search(text)
        )
    )


def workflows_with_unpinned_refs(workflows: dict[str, str]) -> list[dict[str, str]]:
    """Find external Actions references that are not pinned to full SHAs."""

    result: list[dict[str, str]] = []
    for path, text in workflows.items():
        for action, ref in USES_RE.findall(text):
            if action.startswith(("./", "docker://")) or SHA_RE.fullmatch(ref):
                continue
            result.append({"path": path, "action": action, "ref": ref})
    return result


def _permission_matches(
    workflows: dict[str, str], permission: str, *, top_level: bool
) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    permission_re = re.compile(
        rf"(?im)^([ \t]*){re.escape(permission)}\s*:\s*write\s*$"
    )
    jobs_re = re.compile(r"(?m)^jobs\s*:\s*$")
    for path, text in workflows.items():
        jobs = jobs_re.search(text)
        for match in permission_re.finditer(text):
            is_top_level = jobs is None or match.start() < jobs.start()
            if is_top_level == top_level:
                result.append({"path": path, "permission": permission})
    return result


def _workflow_uses_github_artifact_attestation(text: str) -> bool:
    """Return whether workflow text invokes a GitHub artifact-attestation action."""

    return re.search(r"(?i)\bactions/attest(?:-[a-z0-9_-]+)?@", text) is not None


def _npm_publishing_runtimes(workflows: dict[str, str]) -> dict[str, Any]:
    """Collect declared versions at direct npm publish commands, without execution.

    Jobs start with unknown versions. setup-node changes Node and resets npm;
    a global npm installation changes only npm. Each publish observes only the
    preceding assignments in its own job. Unsupported expressions, malformed
    workflows and ambiguous conditional assignments remain ``unknown``, which
    fails the contract's version comparison rather than borrowing other jobs'
    evidence. No packages, workflow commands or external services are invoked.
    """

    environments: list[dict[str, Any]] = []
    publish = re.compile(r"\bnpm\s+(?:stage\s+)?publish\b", re.IGNORECASE)

    def declared_versions(value: Any, job: dict[str, Any]) -> list[str]:
        expression = re.fullmatch(r"\$\{\{\s*matrix\.([\w-]+)\s*\}\}", str(value))
        if expression:
            strategy = job.get("strategy", {})
            matrix = strategy.get("matrix", {}) if isinstance(strategy, dict) else None
            if not isinstance(matrix, dict):
                return ["unknown"]
            values = matrix.get(expression[1], [])
            includes = matrix.get("include", [])
            if not isinstance(values, list) or not isinstance(includes, list):
                return ["unknown"]
            values = [*values, *(
                item[expression[1]] for item in includes
                if isinstance(item, dict) and expression[1] in item
            )]
        else:
            values = [value]
        return [str(item) if re.fullmatch(r"v?\d+(?:\.\d+){0,2}", str(item))
                else "unknown" for item in values] or ["unknown"]

    def record(path: str, job: str, step: int, node: list[str], npm: list[str], reason: str = "") -> None:
        environments.append({"workflow": path, "job": job, "step": step,
                             "node_versions": node[:], "npm_versions": npm[:]})
        if reason:
            environments[-1]["reason"] = reason

    for path, text in sorted(workflows.items()):
        if not publish.search(text):
            continue
        try:
            workflow = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            record(path, "unknown", 0, ["unknown"], ["unknown"], str(exc))
            continue
        jobs = workflow.get("jobs") if isinstance(workflow, dict) else None
        if not isinstance(jobs, dict):
            record(path, "unknown", 0, ["unknown"], ["unknown"], "Publishing workflow has no jobs mapping")
            continue
        for job_id, job in jobs.items():
            if not isinstance(job, dict) or not isinstance(job.get("steps"), list):
                if publish.search(yaml.safe_dump(job)):
                    record(path, str(job_id), 0, ["unknown"], ["unknown"], "Publishing job has no list of steps")
                continue
            node, npm = ["unknown"], ["unknown"]
            for index, step in enumerate(job["steps"], 1):
                if not isinstance(step, dict) or step.get("if") is False:
                    continue
                conditional = step.get("if") not in (None, True) or bool(step.get("continue-on-error"))
                if str(step.get("uses", "")).startswith("actions/setup-node@"):
                    inputs = step.get("with", {})
                    value = inputs.get("node-version") if isinstance(inputs, dict) else None
                    selected = declared_versions(value, job)
                    node = list(dict.fromkeys([*node, *selected])) if conditional else selected
                    npm = ["unknown"]
                script = step.get("run", "")
                if not isinstance(script, str):
                    continue
                shell_controlled = bool(re.search(
                    r"(?:^|[;\n])\s*(?:if|then|elif|else|case|for|while|until)\b", script,
                ))
                for line in script.splitlines():
                    if not line.strip() or line.lstrip().startswith("#"):
                        continue
                    for command_index, command in enumerate(re.split(r"&&|\|\||;", line)):
                        try:
                            tokens = shlex.split(command, comments=True)
                        except ValueError as exc:
                            if publish.search(command):
                                record(path, str(job_id), index, ["unknown"], ["unknown"], str(exc))
                            continue
                        if not tokens:
                            continue
                        install_index = next((position for position, token in enumerate(tokens)
                                              if token in ("npm", "npm.cmd")
                                              and tokens[position + 1:position + 2] in (["install"], ["i"], ["add"])), None)
                        if (install_index is not None
                                and any(flag in tokens[install_index + 2:] for flag in ("-g", "--global"))):
                            package = next((item for item in tokens[install_index + 2:]
                                            if item == "npm" or item.startswith("npm@")), None)
                            if package is not None:
                                # shlex does not execute shell control flow or wrappers.
                                # An unresolved installation must clear earlier evidence;
                                # a later direct run step can establish it again.
                                selected = (["unknown"] if install_index or shell_controlled else
                                            declared_versions(package.partition("@")[2] or None, job))
                                uncertain = conditional or "|" in line or (command_index > 0 and "&&" in line)
                                npm = list(dict.fromkeys([*npm, *selected])) if uncertain else selected
                        if not publish.search(" ".join(tokens)):
                            continue
                        direct = tokens[0] in ("npm", "npm.cmd") and (
                            tokens[1:2] == ["publish"] or tokens[1:3] == ["stage", "publish"]
                        )
                        record(path, str(job_id), index, node if direct else ["unknown"],
                               npm if direct else ["unknown"])
    return {"environments": environments,
            "node_versions": [value for item in environments for value in item["node_versions"]],
            "npm_versions": [value for item in environments for value in item["npm_versions"]]}


def _git_state(local: dict[str, Any], default_branch: str | None) -> dict[str, Any]:
    if not local["available"]:
        return {"available": False}
    root = local["root"]

    def run(*args: str) -> tuple[int, str]:
        process = subprocess.run(
            ["git", "-C", root, *args],
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            check=False,
        )
        return process.returncode, process.stdout.strip()

    status_code, status = run("status", "--porcelain")
    branch_code, branch = run("branch", "--show-current")
    upstream_code, upstream = run(
        "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"
    )
    return {
        "available": status_code == 0 and branch_code == 0,
        "worktree_clean": status_code == 0 and not status,
        "current_branch": branch if branch_code == 0 else None,
        "upstream": upstream if upstream_code == 0 else None,
        "tracks_remote_default_branch": bool(
            default_branch
            and upstream_code == 0
            and upstream.endswith(f"/{default_branch}")
        ),
        "raw_status": status,
    }


def _toml_key(text: str, key: str) -> bool:
    return re.search(rf"(?m)^\s*{re.escape(key)}\s*=", text) is not None


def _json(text: str) -> tuple[dict[str, Any], str | None]:
    try:
        value = json.loads(text or "{}")
        return (value if isinstance(value, dict) else {}), None
    except json.JSONDecodeError as exc:
        return {}, str(exc)


def _artifact_types(
    repo: dict[str, Any],
    local: dict[str, Any],
    detectors: list[dict[str, Any]],
    release_assets_count: int,
) -> list[str]:
    """Interpret contract-declared artifact detectors over factual local signals."""

    files, texts = local["files"], local["texts"]
    workflow_texts = [
        text for path, text in texts.items() if path.startswith(".github/workflows/")
    ]
    result: set[str] = set()
    for detector in detectors:
        artifact_type = str(detector.get("artifact_type") or "")
        matched = True
        if detector.get("when_any_path_matches"):
            matched = matched and path_matches(files, detector["when_any_path_matches"])
        if detector.get("and_when_any_path_matches"):
            matched = matched and path_matches(
                files, detector["and_when_any_path_matches"]
            )
        detector_paths = matching_paths(
            files, detector.get("when_any_path_matches", [])
        )
        matching_text = "\n".join(texts.get(path, "") for path in detector_paths)
        if detector.get("and_when_matching_path_contains_any"):
            matched = matched and any(
                token.lower() in matching_text.lower()
                for token in detector["and_when_matching_path_contains_any"]
            )
        if detector.get("and_when_matching_path_contains_all"):
            matched = matched and all(
                token.lower() in matching_text.lower()
                for token in detector["and_when_matching_path_contains_all"]
            )
        matching_workflows = workflow_texts
        if detector.get("when_workflow_contains_any"):
            matching_workflows = [
                text
                for text in matching_workflows
                if any(
                    token.lower() in text.lower()
                    for token in detector["when_workflow_contains_any"]
                )
            ]
            matched = matched and bool(matching_workflows)
        if detector.get("and_when_workflow_contains_any"):
            matching_workflows = [
                text
                for text in matching_workflows
                if any(
                    token.lower() in text.lower()
                    for token in detector["and_when_workflow_contains_any"]
                )
            ]
            matched = matched and bool(matching_workflows)
        if detector.get("and_when_workflow_contains_all"):
            matching_workflows = [
                text
                for text in matching_workflows
                if all(
                    token.lower() in text.lower()
                    for token in detector["and_when_workflow_contains_all"]
                )
            ]
            matched = matched and bool(matching_workflows)
        if detector.get("when_release_assets_count_gt") is not None:
            matched = matched and release_assets_count > int(
                detector["when_release_assets_count_gt"]
            )
        json_field = detector.get("and_when_matching_json_field_not_true")
        if json_field:
            matching_json = [_json(texts.get(path, "")) for path in detector_paths]
            matched = matched and any(
                error is None and value.get(json_field) is not True
                for value, error in matching_json
            )
        condition = detector.get("when")
        if condition == "repo.has_pages == true":
            matched = matched and repo.get("has_pages") is True
        elif condition is not None and condition not in ARTIFACT_DETECTOR_WHEN:
            raise ValueError(f"unsupported artifact detector condition: {condition}")
        if matched and artifact_type:
            result.add(artifact_type)
    return sorted(result)


def classify_repository(
    repo: dict[str, Any],
    local: dict[str, Any],
    topics: list[str],
    artifact_type_system: dict[str, Any] | None = None,
    release_assets_count: int = 0,
    declared_artifact_types: list[str] | None = None,
) -> dict[str, Any]:
    """Derive reusable type facts from raw repository, path, and topic signals."""

    files = local["files"]
    languages: set[str] = set()
    patterns = {
        "python": ["*.py", "pyproject.toml", "requirements*.txt"],
        "javascript_or_typescript": ["*.js", "*.ts", "*.tsx", "package.json"],
        "go": ["go.mod"],
        "dotnet": ["*.csproj", "*.fsproj", "*.vbproj", "*.sln"],
        "rust": ["Cargo.toml", "*.rs"],
        "ruby": ["Gemfile", "*.gemspec", "*.rb"],
        "powershell": ["*.ps1", "*.psm1", "*.psd1"],
        "java": ["pom.xml", "build.gradle", "build.gradle.kts"],
        "terraform": ["*.tf"],
        "helm": ["Chart.yaml", "charts/**/Chart.yaml"],
        "github_actions": [
            ".github/workflows/*.yml",
            ".github/workflows/*.yaml",
        ],
    }
    for language, globs in patterns.items():
        if path_matches(files, globs):
            languages.add(language)
    yaml_text = "\n".join(
        text
        for path, text in local["texts"].items()
        if path.lower().endswith((".yml", ".yaml"))
    )
    if "apiVersion:" in yaml_text and re.search(
        r"(?m)^kind:\s*(?:Deployment|Service|Ingress)\s*$", yaml_text
    ):
        languages.add("kubernetes")
    type_system = artifact_type_system or {}
    candidates = _artifact_types(
        repo,
        local,
        type_system.get("candidate_detectors", []),
        release_assets_count,
    )
    externally_detected = _artifact_types(
        repo,
        local,
        type_system.get("external_publish_detectors", []),
        release_assets_count,
    )
    externally_detected.extend(
        artifact_type
        for artifact_type in declared_artifact_types or []
        if artifact_type != "no_artifact"
    )
    artifacts = sorted(set(externally_detected) or {"no_artifact"})
    artifact_shapes = set(candidates) | (set(artifacts) - {"no_artifact"})
    project: set[str] = set()
    if path_matches(
        files,
        [
            "Dockerfile",
            "**/Dockerfile",
            "Procfile",
            "docker-compose.yml",
            "compose.yml",
            "compose.yaml",
            "app/**",
        ],
    ):
        project.add("service_or_app")
    if artifact_shapes & {
        "pypi_python_package",
        "npm_package",
        "maven_package",
        "gradle_maven_package",
        "nuget_package",
        "crates_package",
        "rubygems_package",
        "powershell_gallery_module",
    }:
        project.add("library_or_sdk")
    if languages & {"terraform", "helm", "kubernetes"}:
        project.add("iac")
    if artifact_shapes & {"github_pages_site", "static_docs_site"}:
        project.add("website")
    if "github_actions" in languages or path_matches(
        files, ["action.yml", "action.yaml", "scripts/**"]
    ):
        project.add("automation")
    if path_matches(files, ["src/**", "app/**", "lib/**"]):
        project.add("software")
    if not project and path_matches(files, ["README*", "docs/**"]):
        project.add("documentation_only")
    if not project:
        project.add("unknown")
    return {
        "visibility": repo.get("visibility"),
        "origin": "fork"
        if repo.get("fork")
        else "template"
        if repo.get("is_template")
        else "source",
        "lifecycle": "archived"
        if repo.get("archived")
        else "disabled"
        if repo.get("disabled")
        else "active",
        "topic_signals": topics,
        "workflow_surface": {
            "has_workflows": path_matches(
                files, [".github/workflows/*.yml", ".github/workflows/*.yaml"]
            )
        },
        "language_or_iac": sorted(languages),
        "artifact_candidates": candidates,
        "artifact_surface": artifacts,
        "project_surface": sorted(project),
    }


def _manifest_facts(local: dict[str, Any]) -> dict[str, Any]:
    files, texts = local["files"], local["texts"]
    pyproject = texts.get("pyproject.toml", "")
    package, package_error = _json(texts.get("package.json", ""))
    dockerfiles = matching_paths(files, ["Dockerfile", "**/Dockerfile"])
    docker_details: list[dict[str, Any]] = []
    for path in dockerfiles:
        text = texts.get(path, "")
        docker_details.append(
            {
                "path": path,
                "readable": bool(text),
                "has_from": bool(re.search(r"(?im)^FROM\s+\S+", text)),
                "latest_base_images": re.findall(
                    r"(?im)^FROM\s+(\S+:latest)(?:\s|$)", text
                ),
                "secret_like_arguments": bool(SECRET_NAME_RE.search(text)),
                "stage_count": len(re.findall(r"(?im)^FROM\s+", text)),
            }
        )
    pom = texts.get("pom.xml", "")
    gradle_build_files = matching_paths(
        files,
        [
            "build.gradle",
            "build.gradle.kts",
            "**/build.gradle",
            "**/build.gradle.kts",
        ],
    )
    gradle_text = "\n".join(texts.get(path, "") for path in gradle_build_files)
    gradle_properties = "\n".join(
        texts.get(path, "")
        for path in matching_paths(files, ["gradle.properties", "**/gradle.properties"])
    )
    gradle_group_present = bool(
        re.search(r"(?m)^\s*(?:group|groupId)\s*(?:=|\.set\s*\()", gradle_text)
        or re.search(r"(?m)^\s*group\s*=\s*\S+", gradle_properties)
    )
    gradle_version_present = bool(
        re.search(r"(?m)^\s*version\s*(?:=|\.set\s*\()", gradle_text)
        or re.search(r"(?m)^\s*version\s*=\s*\S+", gradle_properties)
    )
    # MavenPublication inherits artifactId from the project name, while group and
    # version remain unusable defaults unless the build declares them.
    gradle_publication_present = bool(re.search(r"\bMavenPublication\b", gradle_text))
    cargo = texts.get("Cargo.toml", "")
    gemspec_text = "\n".join(
        texts.get(path, "") for path in matching_paths(files, ["*.gemspec"])
    )
    powershell_text = "\n".join(
        texts.get(path, "") for path in matching_paths(files, ["*.psd1"])
    )
    return {
        "pypi": {
            "pyproject_present": "pyproject.toml" in files,
            "build_system_present": "[build-system]" in pyproject,
            "project_table_present": "[project]" in pyproject,
            "name_present": _toml_key(pyproject, "name"),
            "version_present": _toml_key(pyproject, "version")
            or _toml_key(pyproject, "dynamic"),
            "description_present": _toml_key(pyproject, "description"),
            "readme_present": _toml_key(pyproject, "readme")
            or _toml_key(pyproject, "description"),
            "license_present": _toml_key(pyproject, "license")
            or _toml_key(pyproject, "license-files"),
            "requires_python_present": _toml_key(pyproject, "requires-python"),
            "maintainer_present": _toml_key(pyproject, "authors")
            or _toml_key(pyproject, "maintainers"),
            "urls_present": _toml_key(pyproject, "urls"),
            "classifiers_present": _toml_key(pyproject, "classifiers"),
        },
        "npm": {
            "valid_json": package_error is None,
            "parse_error": package_error,
            "name_present": bool(package.get("name")),
            "version_present": bool(package.get("version"))
            or bool(package.get("private") and package.get("workspaces")),
            "license_present": bool(package.get("license")),
            "repository_present": bool(package.get("repository")),
            "contents_constrained": bool(package.get("files"))
            or ".npmignore" in files
            or bool(package.get("private") and package.get("workspaces")),
            "reproducible_install": bool(package.get("packageManager"))
            or path_matches(
                files,
                [
                    "package-lock.json",
                    "npm-shrinkwrap.json",
                    "pnpm-lock.yaml",
                    "yarn.lock",
                ],
            ),
            "workspace_root": bool(
                package.get("private") and package.get("workspaces")
            ),
            "name": package.get("name"),
            "version": package.get("version"),
        },
        "docker": {
            "dockerfiles": docker_details,
            "dockerignore_present": ".dockerignore" in files,
            "all_readable": bool(docker_details)
            and all(item["readable"] for item in docker_details),
            "all_have_from": bool(docker_details)
            and all(item["has_from"] for item in docker_details),
            "latest_base_images": [
                image for item in docker_details for image in item["latest_base_images"]
            ],
            "secret_like_arguments": [
                item["path"] for item in docker_details if item["secret_like_arguments"]
            ],
        },
        "maven": {
            "pom_present": "pom.xml" in files,
            "group_present": bool(re.search(r"<groupId>[^<]+</groupId>", pom)),
            "artifact_present": bool(re.search(r"<artifactId>[^<]+</artifactId>", pom)),
            "version_present": bool(re.search(r"<version>[^<]+</version>", pom)),
            "license_present": "<licenses>" in pom,
            "url_present": "<url>" in pom,
        },
        "gradle": {
            "build_file_present": bool(gradle_build_files),
            "maven_publish_plugin_present": "maven-publish" in gradle_text,
            "publication_identity_present": bool(
                gradle_publication_present
                and gradle_group_present
                and gradle_version_present
            ),
            "pom_metadata_present": bool(re.search(r"\bpom\s*\{", gradle_text)),
        },
        "nuget": {
            "project_files": matching_paths(
                files, ["*.csproj", "*.fsproj", "*.vbproj", "*.nuspec"]
            ),
            "metadata_text": "\n".join(
                texts.get(path, "")
                for path in matching_paths(
                    files, ["*.csproj", "*.fsproj", "*.vbproj", "*.nuspec"]
                )
            ),
        },
        "crates": {
            "cargo_toml_present": "Cargo.toml" in files,
            "name_present": _toml_key(cargo, "name"),
            "version_present": _toml_key(cargo, "version"),
            "license_present": _toml_key(cargo, "license")
            or _toml_key(cargo, "license-file"),
            "description_present": _toml_key(cargo, "description"),
            "readme_present": _toml_key(cargo, "readme") or "README.md" in files,
            "source_link_present": _toml_key(cargo, "repository")
            or _toml_key(cargo, "homepage"),
        },
        "rubygems": {
            "gemspec_files": matching_paths(files, ["*.gemspec"]),
            "name_present": bool(re.search(r"\.name\s*=", gemspec_text)),
            "version_present": bool(re.search(r"\.version\s*=", gemspec_text)),
            "description_present": bool(
                re.search(r"\.(?:summary|description)\s*=", gemspec_text)
            ),
            "license_present": bool(re.search(r"\.licenses?\s*=", gemspec_text)),
            "source_link_present": bool(
                re.search(r"\.(?:homepage|metadata)\s*=", gemspec_text)
            ),
        },
        "powershell_gallery": {
            "manifest_files": matching_paths(files, ["*.psd1"]),
            "version_present": "ModuleVersion" in powershell_text,
            "module_present": "RootModule" in powershell_text
            or "NestedModules" in powershell_text,
            "description_present": "Description" in powershell_text,
            "license_present": "LicenseUri" in powershell_text or "LICENSE" in files,
            "project_uri_present": "ProjectUri" in powershell_text,
            "tags_present": "Tags" in powershell_text,
        },
        "iac": {
            "chart_present": "Chart.yaml" in files,
            "terraform_files": matching_paths(files, ["*.tf"]),
        },
    }


def _sdlc_contract_facts(local: dict[str, Any]) -> dict[str, Any]:
    """Validate a present repository SDLC definition with its owned schema."""

    if not local["available"] or not local["root"]:
        return {"present": False, "valid": None, "errors": []}
    path = pathlib.Path(local["root"]) / ".ceratops/sdlc" / "sdlc.yml"
    present = path.exists() or path.is_symlink()
    if not present:
        return {"present": False, "valid": None, "errors": []}
    if path.is_symlink() or not path.is_file():
        return {
            "present": True,
            "valid": False,
            "errors": [".ceratops/sdlc/sdlc.yml must be a regular file"],
        }
    contract, errors = read_contract(path, repo_root=pathlib.Path(local["root"]))
    facts: dict[str, Any] = {
        "present": True,
        "valid": contract is not None and not errors,
        "errors": errors,
    }
    return facts


def _compatibility_facts(local: dict[str, Any], *, configuration_only: bool = False) -> CompatibilityResult:
    """Return the shared read-only compatibility result unchanged."""

    if configuration_only or not local["available"] or not local["root"]:
        return {"applicable": False, "valid": None, "errors": []}
    return validate_ceratops_compatibility(pathlib.Path(local["root"]))


def _repository_validation_facts(
    local: dict[str, Any],
    rules: list[dict[str, Any]],
    _evidence_file: str | None,
    *, configuration_only: bool = False,
) -> dict[str, Any]:
    """Report repository-validation readiness without running repository checks."""

    selected = any(rule.get("id") == "content.repository_validation" for rule in rules)
    if not selected or not local["available"] or not local["root"]:
        return {"applicable": False, "valid": None, "errors": []}

    root = pathlib.Path(local["root"]).resolve()
    workflow = root / ".github" / "workflows" / "validate.yml"
    contract_path = root / ".ceratops/sdlc/sdlc.yml"
    sdlc_present = contract_path.is_file() and not contract_path.is_symlink()
    workflow_present = workflow.is_file() and not workflow.is_symlink()
    errors: list[str] = []
    if not workflow_present:
        errors.append(".github/workflows/validate.yml must be a regular file")
    if not sdlc_present and not configuration_only:
        errors.append("SDLC must be a regular repository file")
    elif sdlc_present:
        _, contract_errors = read_contract(contract_path, repo_root=root)
        errors.extend(contract_errors)
    return {
        "applicable": True,
        "sdlc_present": sdlc_present,
        **({"sdlc_required": False} if configuration_only else {}),
        "workflow_present": workflow_present,
        "valid": not errors,
        "errors": errors,
    }


def read_renovate_configuration(
    root: pathlib.Path | None, *, repository: str | None = None, is_fork: bool | None = None,
    manager_defaults: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Read the shared policy and report ignored repository settings.

    With no checkout, read declared settings from the GitHub default branch.
    The weekly review takes discovery and lookup results from Renovate's issue.
    A standalone repository setup can run the pinned CLI to resolve its own
    settings and presets, with one disposable cache per checkout in common Git.
    """
    if root is not None:
        root = root.resolve()
    names = ("renovate.json", "renovate.jsonc", "renovate.json5", ".github/renovate.json", ".github/renovate.jsonc", ".github/renovate.json5",
             ".gitlab/renovate.json", ".gitlab/renovate.jsonc", ".gitlab/renovate.json5",
             ".renovaterc", ".renovaterc.json", ".renovaterc.jsonc", ".renovaterc.json5")
    paths = [name for name in names if root is not None and (root / name).is_file()]
    result: dict[str, Any] = {
        "repository": repository,
        "config_paths": paths, "declarations": {}, "effective_settings": {},
        "presets": [], "dependency_files": [], "manager_files": {}, "dependencies": [], "errors": [],
        "warnings": [], "status": "not_configured", "mode": "hosted" if root is None else "extract",
    }
    policy = load_compatibility_contract()["dependency_maintenance"]
    owner, _, name = (repository or "").partition("/")
    inherited = {}
    mode = "required"
    if name and owner.casefold() in {item.casefold() for item in policy["renovate_inherited_owners"]}:
        # The same owner policy feeds setup and bot coverage. The preset repository
        # itself still owns its configuration and its CI checks.
        preset = policy["renovate_preset_repository"]
        response = run_gh_api("GET", f"/repos/{owner}/{preset}/contents/org-inherited-config.json", cwd=root)
        try:
            if not response.ok:
                raise ValueError(response.message or "Could not read inherited Renovate policy")
            inherited = json.loads(base64.b64decode(response.data["content"]))
            if not isinstance(inherited, dict):
                raise TypeError("Inherited Renovate policy must contain a JSON object")
            mode = inherited.get("requireConfig", "required")
            if mode not in {"required", "optional", "ignored"}:
                raise ValueError(f"Unsupported inherited requireConfig value {mode!r}")
        except (KeyError, TypeError, ValueError) as error:
            result.update(status="blocked", errors=[str(error)])
            return result
        result.update(inherited_policy=f"{owner}/{preset}/org-inherited-config.json",
                      require_config=mode, central_only=mode == "ignored" and name.casefold() != preset.casefold())
        if mode == "ignored" and is_fork is None:
            observed = run_gh_api("GET", f"/repos/{repository}", cwd=root)
            if not observed.ok or not isinstance(observed.data, dict) or not isinstance(observed.data.get("fork"), bool):
                result.update(status="blocked", errors=[f"Could not establish dependency ownership for {repository}"])
                return result
            is_fork = observed.data["fork"]
        if is_fork is not None:
            result["is_fork"] = is_fork
    if root is None or mode == "ignored":
        settings = {}
        package_config = None
        if root is None:
            if not owner or not name:
                raise ValueError("A GitHub repository is required when reading hosted Renovate settings")
            # Ask only for recognized config paths. For ignored settings, the
            # filename alone answers the question, even if its JSON is broken.
            objects = []
            for i, path in enumerate((*names, "package.json")):
                content = " ... on Blob { text }" if path == "package.json" or mode != "ignored" else ""
                objects.append(f'f{i}: object(expression: "HEAD:{path}") {{ __typename{content} }}')
            dependabot_paths = (".github/dependabot.yml", ".github/dependabot.yaml")
            if manager_defaults is not None:
                for index, path in enumerate(dependabot_paths):
                    objects.append(f'db{index}: object(expression: "HEAD:{path}") {{ ... on Blob {{ text }} }}')
            query = "query($owner:String!, $name:String!) { repository(owner:$owner, name:$name) {" + " ".join(objects) + "} }"
            observed = run_gh_graphql(query, {"owner": owner, "name": name}, f"Renovate configuration paths in {repository}")
            remote = ((observed.data or {}).get("data") or {}).get("repository") if observed.ok else None
            if not isinstance(remote, dict):
                result.update(status="blocked", errors=[observed.message or f"Could not read configuration paths in {repository}"])
                return result
            if manager_defaults is not None:
                # Parse registrations with the same rules as repository setup. Keep
                # registry URLs and other repository settings out of the report.
                result["dependabot_version_ecosystems"] = []
                for index, path in enumerate(dependabot_paths):
                    blob = remote.get(f"db{index}")
                    if blob is None:
                        continue
                    coverage = collect_dependency_coverage({
                        "dependabot": {"config_path": path}, "texts": {path: blob.get("text") or ""},
                    })
                    if coverage["config_errors"]:
                        result["dependabot_config_errors"] = coverage["config_errors"]
                    result["dependabot_version_ecosystems"] = coverage["configured_ecosystems"]
                    break
            for i, path in enumerate((*names, "package.json")):
                blob = remote.get(f"f{i}") or {}
                if blob.get("__typename") != "Blob":
                    continue
                if path != "package.json":
                    paths.append(path)
                if path != "package.json" and mode == "ignored":
                    continue
                try:
                    document = json.loads(blob.get("text") or "")
                except ValueError:
                    document = None
                if isinstance(document, dict) and path == "package.json":
                    package_config = document.get("renovate")
                elif isinstance(document, dict):
                    settings[path] = document
        elif (root / "package.json").is_symlink():
            package_config = True
        elif (root / "package.json").is_file():
            try:
                manifest = json.loads((root / "package.json").read_bytes())
            except (ValueError, UnicodeError):
                manifest = None
            if isinstance(manifest, dict):
                package_config = manifest.get("renovate")
        if package_config:
            paths.append("package.json")
            if isinstance(package_config, dict):
                settings["package.json"] = package_config
        result["mode"] = "hosted"
        if mode == "ignored":
            result["ignored_local_configs"] = list(paths)
            # Only expose settings the contract consumes, never arbitrary
            # registry credentials or package-rule content in a queue report.
            facts = {*policy["renovate_expected_settings"], "includePaths", "forkProcessing"}
            result["effective_settings"] = {key: inherited[key] for key in facts if key in inherited}
            result["status"] = "ok"
        elif paths:
            declared = settings.get(paths[0])
            if isinstance(declared, dict) and not declared.get("extends"):
                result["declarations"]["renovate.json"] = {key: declared[key] for key in ("includePaths", "forkProcessing") if key in declared}
            else:
                # An unresolved preset can narrow file ownership. Leave these
                # PRs untouched until their writable paths are established.
                result["unresolved_repository_scope"] = True
            result["status"] = "ok"
        if manager_defaults and (inherited or paths) and result["status"] == "ok":
            if result.get("unresolved_repository_scope"):
                result["manager_coverage_error"] = "The repository's Renovate preset could not be resolved from its published settings."
            else:
                active = dict(inherited)
                if mode != "ignored" and paths:
                    active.update(settings.get(paths[0]) or {})
                allowlist = active.get("enabledManagers", [])
                if not isinstance(allowlist, list) or any(
                    not isinstance(active.get(manager, {}), dict) for manager in manager_defaults
                ):
                    result["manager_coverage_error"] = "Renovate's manager settings have an unexpected format."
                else:
                    missing = []
                    for manager, defaults in manager_defaults.items():
                        override = active.get(manager, {})
                        if ((allowlist and manager not in allowlist)
                                or override.get("enabled", defaults.get("enabled", True)) is False
                                or not (defaults.get("managerFilePatterns") or override.get("managerFilePatterns"))):
                            missing.append(manager)
                    result["inactive_managers"] = sorted(missing)
        return result
    if not paths and mode == "required":
        return result
    from hold_write_lock import command_failure_details

    result["status"] = "blocked"
    if any((root / name).is_symlink() or not (root / name).resolve().is_relative_to(root) for name in paths):
        result["errors"].append("Renovate configuration must be a regular file inside the checkout")
        return result
    version = policy["renovate_version"]
    result["tool_version"] = version
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if not npm:
        result["errors"].append("npm is unavailable; Renovate settings and dependency coverage could not be read")
        return result
    # A fixed empty JSON global config avoids executing ambient config.js.
    # All task-specific options are supplied through a clean environment. Paths
    # use forward slashes because npm's Windows command wrapper handles argv.
    cache_command = ["git", "rev-parse", "--path-format=absolute", "--git-common-dir", "--absolute-git-dir"]
    try:
        cache_probe = subprocess.run(cache_command, cwd=root, capture_output=True, text=True,
                                     encoding="utf-8", errors="replace", timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        result["errors"].append("Cannot locate this checkout's Renovate cache")
        result["command_failure"] = command_failure_details(exc, command=cache_command, target=root)
        return result
    if cache_probe.returncode:
        result["errors"].append("Cannot locate this checkout's Renovate cache")
        result["command_failure"] = command_failure_details(cache_probe, target=root)
        return result
    try:
        common, registration = map(pathlib.Path, cache_probe.stdout.splitlines())
        if not common.is_absolute() or not registration.is_absolute():
            raise ValueError("Git returned a relative directory")
        common = common.resolve(strict=True)
        registration = registration.resolve(strict=True)
        if registration != common and registration.parent != common / "worktrees":
            raise ValueError("Git registration belongs to a different repository")
    except (OSError, ValueError) as exc:
        result["errors"].append(f"Cannot locate this checkout's Renovate cache: {exc}")
        return result
    cache_root = common / "ceratops" / "renovate-cache"
    cache = cache_root / ("primary" if registration == common else f"worktree-{registration.name}")
    global_config = cache / "global-config.json"
    environment = {key: value for key, value in os.environ.items()
                   if not key.upper().startswith(("RENOVATE_", "LOG_"))}
    # Credential variables are read by Renovate itself and never returned.
    for name in ("RENOVATE_TOKEN", "RENOVATE_GITHUB_COM_TOKEN", "RENOVATE_HOST_RULES"):
        if name in os.environ:
            environment[name] = os.environ[name]
    if not environment.get("RENOVATE_GITHUB_COM_TOKEN"):
        credential = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        github_cli = shutil.which("gh") if not credential else None
        if github_cli:
            # Reuse the caller's existing GitHub login for private presets.
            # The token is passed only in the child environment, never saved
            # in the cache, command arguments or returned diagnostics.
            try:
                login = subprocess.run([github_cli, "auth", "token", "--hostname", "github.com"],
                                       capture_output=True, text=True, encoding="utf-8",
                                       errors="replace", timeout=30, check=False)
                if login.returncode == 0:
                    credential = login.stdout.strip()
            except (OSError, subprocess.TimeoutExpired):
                # Public presets remain readable without a GitHub login;
                # Renovate reports the actual preset failure if access is needed.
                credential = None
        if credential:
            environment["RENOVATE_GITHUB_COM_TOKEN"] = credential
    environment.update({
        "LOG_FORMAT": "json", "LOG_LEVEL": "debug", "RENOVATE_PRINT_CONFIG": "true",
        "RENOVATE_CONFIG_FILE": global_config.as_posix(),
        "RENOVATE_BASE_DIR": cache.as_posix(), "RENOVATE_CACHE_DIR": (cache / "cache").as_posix(),
        "RENOVATE_REPOSITORY_CACHE": "disabled", "RENOVATE_CACHE_HARD_TTL_MINUTES": "60",
        "RENOVATE_USE_CLOUD_METADATA_SERVICES": "false", "RENOVATE_BINARY_SOURCE": "global",
        "RENOVATE_PERSIST_REPO_DATA": "false", "RENOVATE_ALLOW_SCRIPTS": "false",
        "RENOVATE_SKIP_INSTALLS": "true",
    })
    fields = {
        "extends", "enabled", "enabledManagers", "includePaths", "ignorePaths", "packageRules",
        "automerge", "customManagers", "baseBranchPatterns", "baseBranches", "forkProcessing",
        "vulnerabilityAlerts", "osvVulnerabilityAlerts", "dependencyDashboard",
    }
    if inherited:
        # Reuse the bytes GitHub returned for this request. Only dependency
        # options may enter the local CLI configuration; process permissions,
        # credentials and script execution stay under the caller's control.
        unsupported = set(inherited) - fields - {"$schema", "description", "onboarding", "requireConfig"}
        if unsupported:
            result["errors"].append("Unsupported inherited Renovate settings: " + ", ".join(sorted(unsupported)))
            return result
        environment["RENOVATE_CONFIG"] = json.dumps({key: value for key, value in inherited.items() if key in fields})
    command = [npm, "exec", "--yes", f"--package=renovate@{version}", "--", "renovate",
               "--platform=local", "--dry-run=extract", "--allow-scripts=false",
               "--skip-installs=true", "--onboarding=false", f"--require-config={mode}"]
    from filelock import FileLock, Timeout

    try:
        if cache.resolve() != cache or (cache_root / "configuration.lock").is_symlink():
            raise OSError("Renovate cache cannot be redirected")
        cache_root.mkdir(parents=True, exist_ok=True)
        with ExitStack() as in_use:
            # Open/remove checkout caches under one directory lock. Keep only
            # this checkout's lock during the native command so peers can run.
            with FileLock(str(cache_root / "configuration.lock"), timeout=30):
                for entry in cache_root.glob("worktree-*"):
                    if entry == cache or not entry.is_dir() or entry.resolve() != entry:
                        continue
                    try:
                        (common / "worktrees" / entry.name.removeprefix("worktree-")).lstat()
                        continue
                    except FileNotFoundError:
                        pass
                    lock_path = entry / "configuration.lock"
                    if lock_path.is_symlink():
                        continue
                    try:
                        with FileLock(str(lock_path), timeout=0):
                            pass
                    except Timeout:
                        continue
                    shutil.rmtree(entry)
                cache.mkdir(exist_ok=True)
                if (cache / "configuration.lock").is_symlink():
                    raise OSError("Renovate cache lock cannot be redirected")
                in_use.enter_context(FileLock(str(cache / "configuration.lock"), timeout=30))
            temporary = cache / ".global-config.tmp"
            temporary.unlink(missing_ok=True)
            if global_config.is_symlink():
                raise OSError("Global Renovate configuration must not be a filesystem link")
            if not global_config.is_file() or global_config.read_bytes() != b"{}\n":
                try:
                    temporary.write_bytes(b"{}\n")
                    os.replace(temporary, global_config)
                finally:
                    temporary.unlink(missing_ok=True)
            try:
                completed = subprocess.run(command, cwd=root, env=environment, capture_output=True,
                                           text=True, encoding="utf-8", errors="replace", timeout=180, check=False)
            except (OSError, subprocess.TimeoutExpired) as exc:
                result["errors"].append("Renovate could not finish reading this checkout")
                result["command_failure"] = command_failure_details(exc, command=command, target=root)
                return result
    except OSError as exc:
        result["errors"].append(f"Cannot prepare this checkout's Renovate cache: {exc}")
        return result
    settings_seen = extraction_seen = False
    for line in completed.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        message = str(event.get("msg", ""))
        config = event.get("config")
        if message == "Repository config" and isinstance(config, dict):
            result["declarations"][str(event.get("fileName") or (paths[0] if paths else "renovate.json"))] = {
                name: config[name] for name in fields if name in config
            }
        if message == "Resolved shallow config, without merging internal presets":
            result["presets"] = event.get("visitedPresets", [])
        if message == "Full resolved config and hostRules including presets" and isinstance(config, dict):
            settings_seen = True
            result["effective_settings"] = {name: config[name] for name in fields if name in config}
        package_files = event.get("packageFiles")
        if isinstance(package_files, dict):
            extraction_seen = True
            for manager, files in package_files.items():
                if not isinstance(files, list):
                    continue
                for package in files:
                    if not isinstance(package, dict) or not isinstance(package.get("packageFile"), str):
                        continue
                    name = package["packageFile"]
                    manager_files = result["manager_files"].setdefault(manager, [])
                    if name not in manager_files:
                        manager_files.append(name)
                    if name not in result["dependency_files"]:
                        result["dependency_files"].append(name)
                    for dep in package.get("deps", []):
                        if not isinstance(dep, dict):
                            continue
                        record = {"manager": manager, "file": name,
                                  **{key: dep[key] for key in (
                                      "depName", "packageName", "depType", "currentValue", "currentDigest", "datasource",
                                      "skipReason", "warnings", "updates",
                                  ) if key in dep}}
                        if record not in result["dependencies"]:
                            result["dependencies"].append(record)
        if isinstance(event.get("level"), int) and event["level"] >= 40:
            problem = {key: event[key] for key in ("msg", "err", "configFile", "validationError",
                                                  "validationMessage", "packageFile", "depName") if key in event}
            destination = "errors" if event["level"] >= 50 or message == "Repository has invalid config" else "warnings"
            result[destination].append(problem)
    # A zero exit is insufficient when Renovate intentionally stops for an
    # invalid/missing preset or cannot complete dependency extraction.
    if completed.returncode or not settings_seen or not extraction_seen:
        result["errors"].append("Renovate did not return complete settings and dependency extraction")
    if mode == "required" and not result["declarations"]:
        result["errors"].append(
            "Renovate did not read the repository configuration; add the configuration file to Git's index before checking it"
        )
    if result["errors"]:
        result["command_failure"] = command_failure_details(completed, command=command, target=root)
    else:
        result["status"] = "ok"
    # Reuse the shared redactor for nested errors and config values as well as
    # child streams. Do not expose hostRules or a separate unsanitized log.
    return command_failure_details(completed, command=command, target=root, context=result)["context"]


def collect_local_repository(
    path: str | None,
    rules: list[dict[str, Any]],
    default_branch: str | None = None,
    repository_validation_evidence_file: str | None = None,
    repository: str | None = None,
) -> dict[str, Any]:
    """Collect local paths, text-derived facts, configured scans, and git state."""

    local = scan_local(path)
    workflows = _workflow_files(local)
    workflow_text = "\n".join(workflows.values())
    scans: dict[str, Any] = {}
    for rule in rules:
        collection = rule.get("collection", {})
        patterns = collection.get("regex_patterns")
        if not patterns:
            continue
        ignored = list(collection.get("ignore_paths", []))
        ignored_windows_prefixes = collection.get("ignore_windows_path_prefixes", [])
        matches: list[dict[str, str]] = []
        for pattern in patterns:
            regex = re.compile(pattern)
            for name, text in local["texts"].items():
                if path_matches([name], ignored):
                    continue
                if any(
                    not _has_ignored_windows_prefix(
                        text, match.start(), ignored_windows_prefixes
                    )
                    for match in regex.finditer(text)
                ):
                    matches.append({"path": name, "pattern": pattern})
        scans[rule["id"]] = {"matches": matches}
    read_dependencies = not rules or any(
        "/dependency_updates/" in str(assertion.get("path", ""))
        or "/renovate/" in str(assertion.get("path", ""))
        for rule in rules for assertion in rule.get("assertions", [])
    )
    renovate: dict[str, Any] = (read_renovate_configuration(pathlib.Path(path), repository=repository) if path else {
        "config_paths": [], "status": "unavailable", "errors": ["Local checkout is unavailable"],
    }) if read_dependencies else {"status": "not_requested", "config_paths": [], "errors": []}
    # Shared inherited presets publish configuration, not an application.
    # Existing owner policy identifies them; an explicit Ceratops declaration
    # restores ordinary checks instead of silently ignoring a broken contract.
    policy = load_compatibility_contract()["dependency_maintenance"]
    owner, _, name = (repository or "").partition("/")
    configuration_only = (
        owner.casefold() in {item.casefold() for item in policy["renovate_inherited_owners"]}
        and name.casefold() == policy["renovate_preset_repository"].casefold()
        and "org-inherited-config.json" in local["files"]
        and not path_matches(local["files"], [".ceratops/**", "skills/**"])
    )
    permission_names = ("id-token", "attestations", "artifact-metadata", "packages")
    return {
        **local,
        "workflows": {
            "files": sorted(workflows),
            "text": workflow_text,
            "unpinned_external_refs": workflows_with_unpinned_refs(workflows),
            "permissions_write_all": [
                path
                for path, text in workflows.items()
                if re.search(r"(?im)^\s*permissions\s*:\s*write-all\s*$", text)
            ],
            "top_level_write": {
                name: _permission_matches(workflows, name, top_level=True)
                for name in permission_names
            },
            "any_write": {
                name: _permission_matches(workflows, name, top_level=False)
                + _permission_matches(workflows, name, top_level=True)
                for name in permission_names
            },
            "publish_detected": any(
                _workflow_has_publish_evidence(text) for text in workflows.values()
            ),
            "attestation_detected": bool(
                re.search(
                    r"(?i)(actions/attest|attestations:\s*write|--provenance\b|sbom|cosign)",
                    workflow_text,
                )
            ),
            "github_artifact_attestation_detected": any(
                _workflow_uses_github_artifact_attestation(text)
                for text in workflows.values()
            ),
            "verification_command_detected": bool(
                re.search(
                    r"(?i)(gh attestation verify|gh release verify(?:-asset)?|cosign verify|cosign verify-attestation)",
                    "\n".join(local["texts"].values()),
                )
            ),
            "contents_read_present": "contents: read" in workflow_text,
            "npm_publishing": _npm_publishing_runtimes(workflows),
        },
        "renovate": renovate,
        "dependabot": {
            "config_path": next(
                (
                    name
                    for name in (".github/dependabot.yml", ".github/dependabot.yaml")
                    if name in local["files"]
                ),
                None,
            ),
            "ecosystems": _dependabot_ecosystems(local["files"], local["texts"], renovate.get("manager_files")),
        },
        "manifests": _manifest_facts(local),
        "sdlc_contract": _sdlc_contract_facts(local),
        "compatibility": _compatibility_facts(local, configuration_only=configuration_only),
        "repository_validation": _repository_validation_facts(
            local, rules, repository_validation_evidence_file,
            configuration_only=configuration_only,
        ),
        "git": _git_state(local, default_branch),
        "scans": scans,
    }
