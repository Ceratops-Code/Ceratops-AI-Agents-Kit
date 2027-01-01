"""Collect repository facts for contract evaluation."""

from __future__ import annotations

import base64
import datetime as dt
import html
import json
import pathlib
import re
import shlex
from collections.abc import Collection
from fnmatch import fnmatchcase
from typing import Any
from urllib.parse import quote

import yaml
from ceratops_repo_compatibility_engine.compatibility_contract import (
    DEPENDENCY_PR_AUTHORS,
    load_compatibility_contract,
)

from ..github_api import (
    ApiResult,
    run_gh_api,
    run_gh_graphql,
    run_json_command,
    substitute,
)
from .collect_actions_policies import (
    assess_workflow_triggers,
    collect_actions_event_policies,
)
from .local_repository import (
    _dependabot_ecosystems,
    _dependabot_project_links,
    _workflow_files,
    _workflow_publishers,
    _workspace_member,
    _workspace_patterns,
    classify_repository,
    read_renovate_configuration,
)
from .registries import _publication_identities

DEPENDENCY_BRANCH_PREFIXES = ("dependabot/", "renovate/")
DEPENDENCY_WORKFLOWS = {
    "dynamic/dependabot/dependabot-updates",
    ".github/workflows/renovate.yml",
    ".github/workflows/renovate.yaml",
    ".github/workflows/dependabot.yml",
    ".github/workflows/dependabot.yaml",
}
COLLECTION_KEYS = {
    "report_open_prs_older_than_days",
    "repository_workflow_title",
    "repository_check_job_id",
    "repository_check_name",
    "release_source_job_id",
    "excluded_pr_target",
    "ignored_branch_names",
    "retained_branch_name_patterns",
    "draft_review_after_days",
    "prerelease_review_after_days",
    "required_asset_name_patterns",
}


def _result(
    fetched: dict[tuple[str, str], ApiResult],
    endpoint: str,
    parameters: dict[str, Any],
    method: str = "GET",
) -> ApiResult:
    resolved = str(substitute(endpoint, parameters))
    return fetched.get(
        (method.upper(), resolved),
        ApiResult(
            False, method.upper(), resolved, message="response was not collected"
        ),
    )


def _items(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        for key in ("items", "alerts", "repositories", "workflow_runs"):
            if isinstance(value.get(key), list):
                return value[key]
    return []


def _tree_paths(value: Any) -> list[str]:
    if not isinstance(value, dict):
        return []
    return sorted(
        str(item["path"])
        for item in value.get("tree", [])
        if isinstance(item, dict) and item.get("type") == "blob" and item.get("path")
    )


def _parse_datetime(value: Any) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def collect_dependency_coverage(
    local: dict[str, Any] | None, default_branch: str = "", *, is_fork: bool = False,
    repository: str | None = None, configuration: dict[str, Any] | None = None,
    dependabot_files: dict[str, str] | None = None, issues: list[Any] | ApiResult | None = None,
) -> dict[str, Any]:
    """Match Dependabot update directories and workspace members to known package files.

    Hosted reviews take discovery from Renovate's issue and workspace declarations
    from GitHub. Setup and PR ownership checks may supply their own explicit files.
    Keep raw configuration in memory, outside the published report.
    """
    hosted = local is None
    dashboard = None
    manager_files: dict[str, list[str]] = {}
    read_errors: list[str] = []
    if hosted:
        if not repository:
            raise ValueError("GitHub dependency coverage requires a repository")
        if dependabot_files is None:
            dependabot_files = {}
        if configuration is None:
            configuration = read_renovate_configuration(
                None, repository=repository, is_fork=is_fork, dependabot_files=dependabot_files,
            )
        if issues is None:
            issues = run_gh_api("GET", f"/repos/{repository}/issues?state=open&per_page=100&sort=updated&direction=desc", paginate=True)
    if isinstance(issues, ApiResult):
        if not issues.ok or not isinstance(issues.data, list):
            read_errors.append(issues.message or f"Could not read Renovate's dashboard in {repository}")
            issues = []
        else:
            issues = issues.data
    if issues is not None:
        dashboards = [item for item in issues if isinstance(item, dict) and "pull_request" not in item
                      and str((item.get("user") or {}).get("login", "")).lower() in {"renovate[bot]", "renovate"}
                      and ("dashboard" in str(item.get("title", "")).lower() or "<!-- manual job -->" in str(item.get("body") or ""))]
        if dashboards:
            for item in dashboards:
                if dashboard is None or str(item.get("updated_at", "")) > str(dashboard.get("updated_at", "")):
                    dashboard = item
            assert dashboard is not None
            sections = re.split(r"(?m)^## ", str(dashboard.get("body") or "").replace("\r\n", "\n"))
            file_row = r"(?m)^<details><summary>([^<>\n]+?) \(\d+\)</summary>"
            for section in sections:
                if section.startswith("Detected Dependencies\n"):
                    groups = re.findall(r"(?ms)^<details><summary>([^<>\n]+?) \(\d+\)</summary>\s*<blockquote>\n(.*?)^</blockquote>", section)
                    for manager, contents in groups:
                        manager_files.setdefault(manager, []).extend(html.unescape(path) for path in re.findall(file_row, contents))
    dashboard_files = sorted({path for files in manager_files.values() for path in files})
    if hosted:
        assert repository and configuration is not None and dependabot_files is not None
        texts = dict(dependabot_files)
        config_path = next(iter(dependabot_files), None)
        inventory: set[str] = set()
        workspace_texts: dict[str, str] = {}
        branches = configuration.get("effective_settings", {}).get("baseBranchPatterns") or ["$default"]
        if dashboard_files and (not isinstance(branches, list) or len(branches) != 1
                                or not isinstance(branches[0], str) or str(branches[0]).startswith(("/", "!"))):
            read_errors.append(f"{repository}: the detected files cannot be attributed to a single configured GitHub branch")
        if dashboard_files and not read_errors and configuration.get("status") != "blocked":
            branch = (default_branch or "HEAD") if branches[0] == "$default" else branches[0]
            tree = run_gh_api("GET", f"/repos/{repository}/git/trees/{quote(branch, safe='')}?recursive=1")
            if not tree.ok or not isinstance(tree.data, dict) or tree.data.get("truncated") or not isinstance(tree.data.get("tree"), list):
                read_errors.append(f"{repository} at {branch}: {tree.message or 'GitHub did not return a complete file list'}")
            else:
                blobs = {e["path"]: e["sha"] for e in tree.data["tree"] if isinstance(e, dict) and e.get("type") == "blob"
                         and e.get("mode") != "120000" and e.get("path") and e.get("sha")}
                inventory.update(path for path in dashboard_files if path in blobs)
                # Read only declarations used by the workspace matcher, plus adjacent
                # locks which distinguish tools sharing the same manifest format.
                declarations = set()
                for path in tuple(inventory):
                    file = pathlib.PurePosixPath(path)
                    if file.name in {"pyproject.toml", "Cargo.toml", "package.json", "pom.xml"} or file.suffix == ".sln":
                        declarations.add(path)
                    related = {"pyproject.toml": ("uv.lock",), "package.json": ("bun.lock", "bun.lockb", "pnpm-workspace.yaml"),
                               "flake.nix": ("flake.lock",)}.get(file.name, ())
                    if file.name.endswith((".gradle", ".gradle.kts")):
                        related = ("settings.gradle", "settings.gradle.kts")
                    if file.suffix == ".tf":
                        related = (".opentofu-version",)
                    for relative in related:
                        sibling = str(file.with_name(relative))
                        if sibling not in blobs:
                            continue
                        inventory.add(sibling)
                        if relative in {"pnpm-workspace.yaml", "settings.gradle", "settings.gradle.kts"}:
                            declarations.add(sibling)
                        elif relative == "uv.lock":
                            manager_files.setdefault("uv", []).append(sibling)
                        elif relative == ".opentofu-version":
                            manager_files.setdefault("opentofu", []).append(sibling)
                owner, name = repository.split("/", 1)
                ordered = sorted(declarations)
                for offset in range(0, len(ordered), 50):
                    batch = ordered[offset:offset + 50]
                    fields = " ".join(f"f{i}:object(oid:{json.dumps(blobs[path])}){{... on Blob{{text isTruncated}}}}" for i, path in enumerate(batch))
                    query = "query($owner:String!, $name:String!){repository(owner:$owner,name:$name){" + fields + "}}"
                    data = run_gh_graphql(query, {"owner": owner, "name": name}, f"Dependency workspaces in {repository} at {branch}")
                    documents = ((data.data or {}).get("data") or {}).get("repository") if data.ok else None
                    if not isinstance(documents, dict):
                        read_errors.append(data.message or f"Could not read dependency workspaces in {repository}")
                        break
                    for i, path in enumerate(batch):
                        document = documents.get(f"f{i}") or {}
                        if document.get("isTruncated") or not isinstance(document.get("text"), str):
                            read_errors.append(f"{repository} at {branch}: GitHub did not return the complete {path}")
                        else:
                            workspace_texts[path] = document["text"]
                # A uv root's dashboard entry can represent several member packages.
                # Follow only its own declared members, even when they sit beside it.
                for lock in set(manager_files.get("uv", [])):
                    root = pathlib.PurePosixPath(lock).parent
                    manifest = str(root / "pyproject.toml")
                    members, excluded = _workspace_patterns("uv", manifest, workspace_texts)
                    if members:
                        inventory.update(path for path in blobs if path.endswith("/pyproject.toml") and
                                         _workspace_member(root, pathlib.PurePosixPath(path).parent, members, excluded))
        texts.update(workspace_texts)
        ecosystems = _dependabot_ecosystems(sorted(inventory), texts, manager_files, dashboard_inventory=True) if not read_errors else {}
        local = {"files": sorted(inventory), "texts": texts, "renovate": configuration,
                 "dependabot": {"config_path": config_path, "ecosystems": ecosystems}}
    assert local is not None
    contract = load_compatibility_contract()
    policy = contract["dependency_maintenance"]
    schedule_errors: list[str] = []
    renovate = local.get("renovate", {})
    effective = renovate.get("effective_settings", {})
    policy_errors = [*renovate.get("errors", []), *read_errors]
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
        source = renovate.get("inherited_policy") if renovate.get("require_config") == "ignored" else None
        source = source or next(iter(renovate.get("config_paths", [])), "Renovate")
        rules = renovate.get("package_rule_schedules", effective.get("packageRules", []))
        for index, rule in enumerate(rules or [], 1):
            if isinstance(rule, dict) and "schedule" in rule and rule["schedule"] != policy["renovate_expected_settings"]["schedule"]:
                schedule_errors.append(f"{source}: packageRules[{index}] restricts the Renovate schedule")
        for key, expected in policy["renovate_expected_settings"].items():
            actual = effective.get(key)
            matches = (isinstance(actual, dict) and all(actual.get(k) == v for k, v in expected.items())
                       if isinstance(expected, dict) else actual == expected)
            if not matches and key == "schedule":
                schedule_errors.append(f"{source}: Renovate schedule must be {json.dumps(expected)}")
            elif not matches:
                policy_errors.append(f"Renovate {key} must be {json.dumps(expected)} after presets are applied")
    # Files outside Dependabot's manifest vocabulary must be explicitly covered
    # by Renovate extraction or remain visible as manual maintenance. This is
    # source inventory, not a second dependency-version resolver.
    other_sources = [name for name in owned_files if not hosted and pathlib.PurePosixPath(name).name in {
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
        "dashboard": dashboard,
        "dashboard_files": dashboard_files,
        "read_errors": read_errors,
        "dependencies_label": "dependencies" in text,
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
        "schedule_errors": schedule_errors,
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
    if (not hosted or metadata.get("config_path")) and (not isinstance(document, dict) or document.get("version") != 2):
        errors.append("Dependabot configuration must be a version 2 mapping")
    if not isinstance(updates, list) or not updates:
        if not hosted or metadata.get("config_path"):
            errors.append("updates must be a nonempty list")
        updates = []
    result["updates_present"] = bool(updates)
    expected_schedule = contract["dependency_updates"]["schedule"]
    ecosystem_groups = document.get("multi-ecosystem-groups", {}) if isinstance(document, dict) else {}
    if not isinstance(ecosystem_groups, dict):
        errors.append("Dependabot multi-ecosystem-groups must be a mapping")
        ecosystem_groups = {}
    jobs = {f"updates[{index}]": item for index, item in enumerate(updates, 1)}
    jobs.update({f"multi-ecosystem-groups.{key}": item for key, item in ecosystem_groups.items()})
    for location, job in jobs.items():
        if not isinstance(job, dict) or job.get("schedule") != expected_schedule:
            schedule_errors.append(f"Dependabot {location}.schedule must be {json.dumps(expected_schedule)}")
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
            continue
        ecosystem = update.get("package-ecosystem")
        if not isinstance(ecosystem, str) or not ecosystem:
            errors.append(f"{label}.package-ecosystem must be a nonempty string")
            continue
        target = update.get("target-branch")
        limit = update.get("open-pull-requests-limit")
        security_only = type(limit) is int and limit == 0
        target_branch = contract["dependency_updates"]["target-branch"]
        if not security_only and target != target_branch:
            result["version_update_target_errors"].append(
                f"{label}.target-branch must be {target_branch} for version updates"
            )
        if security_only:
            continue
        if target not in (None, default_branch, target_branch):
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
            if not hosted and not matched and ecosystem in ecosystems:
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


def collect_release_assets(
    releases: list[Any], *, workflows: dict[str, str] | None = None,
    publication: dict[str, Any] | None = None, repository: str = "",
) -> dict[str, Any]:
    """Count shipped products and check how current GitHub workflows attach the summary."""
    published = [item for item in releases if isinstance(item, dict) and not item.get("draft")]
    stable = [item for item in published if not item.get("prerelease")]
    facts: dict[str, Any] = {
        "published": bool(published), "latest_product_count": 0,
        "workflows_missing_summary": [], "unknown_summary_policy": [], "workflows_missing_attestation": [],
    }

    def published_timestamp(release: dict[str, Any]) -> float:
        published = _parse_datetime(release.get("published_at") or release.get("created_at"))
        if published is None:
            return float("-inf")
        if published.tzinfo is None:
            published = published.replace(tzinfo=dt.UTC)
        return published.timestamp()

    if stable:
        latest = max(stable, key=published_timestamp)
        facts["latest_product_count"] = sum(
            isinstance(asset, dict) and asset.get("name") != "check_summary.json"
            for asset in _items(latest.get("assets"))
        )

    for path, source in (workflows or {}).items():
        canonical = path.rsplit("/", 1)[-1] in {"release.yml", "release.yaml"}
        try:
            workflow = yaml.safe_load(source)
            if not isinstance(workflow, dict) or not isinstance(workflow.get("jobs"), dict):
                raise ValueError("expected workflow jobs")
        except (ValueError, yaml.YAMLError) as exc:
            if canonical:
                facts["unknown_summary_policy"].append(f"{path}: {exc}")
            continue
        publishers = 0
        for name, job in workflow["jobs"].items():
            if not isinstance(job, dict) or str(job.get("if", "")).lower().strip(" $}{") == "false":
                continue
            location = f"{path}: {name}"
            job_uploads: set[str] = set()
            publishes_release = False
            checks_attestation = False
            reusable = str(job.get("uses") or "")
            if canonical and reusable and publication is None and reusable.removeprefix("./") not in (workflows or {}):
                facts["unknown_summary_policy"].append(f"{location}: release workflow calls {reusable}")
            npm_registry = ""
            nuget_login = False
            installed_dependencies = False
            for index, step in enumerate(job.get("steps") or [], 1):
                if not isinstance(step, dict) or str(step.get("if", "")).lower().strip(" ${}") == "false":
                    continue
                if publication is not None:
                    action = str(step.get("uses", "")).partition("@")[0].lower()
                    options = step.get("with")
                    options = options if isinstance(options, dict) else {}
                    if action == "actions/setup-node":
                        npm_registry = str(options.get("registry-url") or "")
                    if action == "nuget/login" and not step.get("if") and not step.get("continue-on-error"):
                        nuget_login = True
                    for kind, operation, arguments in _workflow_publishers(step):
                        variables = {key: value for scope in (workflow, job, step) if isinstance(scope.get("env"), dict)
                                     for key, value in scope["env"].items()}
                        if kind == "npm_package" and npm_registry:
                            variables.setdefault("NPM_CONFIG_REGISTRY", npm_registry)
                        environment = job.get("environment")
                        url = environment.get("url") if isinstance(environment, dict) else ""
                        identities = _publication_identities(
                            kind, arguments, str(url or ""), options, variables, repository,
                        )
                        origin = f"{location}: step {index}: {operation}"
                        publication["publishers"].append(origin)
                        if not identities:
                            publication["unresolved"].append(
                                f"{origin}: declare the registry and package in the publishing job's environment.url "
                                "or make its publication target explicit"
                            )
                        for artifact_type, host, identifier in identities:
                            publication["destinations"].append({
                                "workflow": path, "job": str(name), "step": index, "publisher": operation,
                                "artifact_type": artifact_type, "registry": host, "package_or_image_name": identifier,
                            })
                            permissions = job.get("permissions", workflow.get("permissions"))
                            if artifact_type in publication["missing_tokens"] and not (
                                isinstance(permissions, dict) and permissions.get("id-token") == "write"
                            ):
                                publication["missing_tokens"][artifact_type].append(origin)
                            if artifact_type in {"github_packages_npm", "github_packages_nuget"}:
                                job_permissions = job.get("permissions")
                                has_write = isinstance(job_permissions, dict) and job_permissions.get("packages") == "write"
                                credential = " ".join(str(value) for value in (
                                    variables.get("NODE_AUTH_TOKEN"), variables.get("NUGET_AUTH_TOKEN"),
                                    variables.get("GITHUB_TOKEN"), options.get("token"), arguments,
                                ))
                                if re.search(r"\b(?:secrets\.GITHUB_TOKEN|github\.token|GITHUB_TOKEN)\b", credential, re.I):
                                    if not has_write:
                                        publication["missing_packages"].append(origin)
                                elif not has_write or re.search(r"\bsecrets\.", credential, re.I):
                                    publication["unknown_credentials"].append(origin)
                            if artifact_type == "nuget_package" and not nuget_login:
                                publication["missing_login"].append(origin)
                            if artifact_type == "npm_package":
                                if not re.fullmatch(r"npm\s+(?:stage\s+)?publish", operation, re.I):
                                    publication["missing_npm_command"].append(origin)
                                if not installed_dependencies and not re.search(
                                    r"\b(?:npm ci|pnpm install|yarn install)\b", str(step.get("run", ""))
                                ):
                                    publication["missing_install"].append(origin)
                    if re.search(r"\b(?:npm ci|pnpm install|yarn install)\b", str(step.get("run", ""))):
                        installed_dependencies = True
                action = str(step.get("uses", "")).partition("@")[0].lower()
                if action in {"softprops/action-gh-release", "ncipollo/release-action", "actions/create-release"}:
                    options = step.get("with") or {}
                    if not isinstance(options, dict) or str(options.get("draft", "")).lower() == "true":
                        continue
                    publishers += 1
                    publishes_release = True
                    checks_attestation = False
                    # Otherwise a missing file can leave a published release with no asset.
                    files_key, strict_key = ("files", "fail_on_unmatched_files") if action == "softprops/action-gh-release" else (
                        "artifacts", "artifactErrorsFailBuild")
                    files = re.split(r"[,\n]", str(options.get(files_key, "")))
                    waits_for_upload = action != "ncipollo/release-action" or str(options.get("immutableCreate", "")).lower() == "true"
                    if not (any(f.strip().rsplit("/", 1)[-1] == "check_summary.json" for f in files)
                            and str(options.get(strict_key, "")).lower() == "true" and waits_for_upload):
                        facts["workflows_missing_summary"].append(f"{location}: {action} can publish without check_summary.json")
                    continue
                options = step.get("with") or {}
                if not isinstance(options, dict):
                    options = {}
                if (action == "goreleaser/goreleaser-action" and "release" in str(options.get("args", "")).split()
                        or action == "googleapis/release-please-action" and str(options.get("skip-github-release", "")).lower() != "true"):
                    facts["unknown_summary_policy"].append(f"{location}: asset publication is configured by {action}")
                script = step.get("run")
                if not isinstance(script, str) or not re.search(r"\bgh\s+release\s+(?:create|upload|edit|verify)\b", script):
                    commands = re.findall(r"""(?im)^\s*(?:(?:python3?|bash|pwsh(?:\s+-File)?|node|sh)\s+|(?=["']?\./))["']?([^\s"']+)""",
                                          script) if canonical and isinstance(script, str) else []
                    if any(re.search(r"(?:^|[/._-])(?:publish|release)(?:$|[/._-])", executable, re.I) for executable in commands):
                        facts["unknown_summary_policy"].append(f"{location}: a separate release script selects the assets")
                    continue
                variables = {}
                for scope in (workflow, job, step):
                    if isinstance(scope.get("env"), dict):
                        variables.update(scope["env"])
                # An upload in an unrelated shell branch cannot protect a draft publication.
                guards: list[tuple[int, str]] = []
                uploads: dict[str, list[tuple[tuple[int, str], ...]]] = {}
                for index, line in enumerate(script.replace("\\\n", " ").splitlines()):
                    stripped = line.strip()
                    if stripped.startswith("if "):
                        guards.append((index, stripped))
                    elif (stripped == "else" or stripped.startswith("elif ")) and guards:
                        guards[-1] = (index, stripped)
                    elif stripped == "fi" and guards:
                        guards.pop()
                    # Only a required check after publication in this same
                    # job establishes that the publisher checked the release.
                    if (not guards and not step.get("if") and not step.get("continue-on-error")
                            and re.fullmatch(r"gh\s+release\s+verify(?:\s+[^;&|]+)?", stripped)):
                        checks_attestation = True
                        continue
                    assignment = re.match(r"^(\w+)=(.*)$", stripped)
                    if assignment and not re.search(r"\bgh\s+release\s+(?:create|edit)\b", stripped):
                        variable, value = assignment.groups()
                        variables.pop(variable, None)
                        if not guards and re.fullmatch(r"""["']?[\w./$-]+["']?""", value):
                            variables[variable] = value.strip("'\"")
                        continue
                    command = re.match(r"gh\s+release\s+(create|edit|upload)\s+(.+)", stripped)
                    if not command:
                        if not stripped.startswith("#") and re.search(r"\bgh\s+release\s+(?:create|edit)\b", stripped):
                            facts["unknown_summary_policy"].append(f"{location}: could not determine the assets of a shell release command")
                        continue
                    try:
                        args = shlex.split(command[2], comments=True)
                    except ValueError as exc:
                        facts["unknown_summary_policy"].append(f"{location}: {exc}")
                        continue
                    positionals = []
                    skip_value = False
                    for arg in args:
                        if skip_value:
                            skip_value = False
                        elif arg in {"--repo", "-R", "--notes", "-n", "--notes-file", "-F", "--title", "-t",
                                     "--target", "--notes-start-tag", "--discussion-category"}:
                            skip_value = True
                        elif not arg.startswith("-"):
                            positionals.append(arg)
                    if not positionals:
                        continue
                    tag, *assets = positionals
                    # Shell control operators end this command; later arguments
                    # cannot supply assets to an earlier publication.
                    command_args = []
                    for arg in assets:
                        if arg in {"||", ";", "&", "&&", "|"}:
                            break
                        command_args.append(arg)
                    assets = [str(variables.get(a[1:].strip("{}"), a)) if re.fullmatch(r"\$\{?\w+\}?", a) else a for a in command_args]
                    summary = any(a.partition("#")[0].rsplit("/", 1)[-1] == "check_summary.json" for a in assets)
                    operation = command[1]
                    if operation == "upload" or (operation == "create" and not any(
                            arg in {"--draft", "-d", "--draft=true"} for arg in args
                    )) or (operation == "edit" and "--draft=false" in args):
                        publishes_release = True
                        checks_attestation = False
                    if operation == "upload" and summary and not any(arg in {"||", ";", "&", "&&"} for arg in args):
                        scope_guards = tuple(guards)
                        # The managed publisher skips uploading an existing asset only
                        # when GitHub reports the digest of the same local summary.
                        if (guards and guards[-1][1] == 'if [[ "$asset" != "sha256:${digest%% *}" ]]; then'
                                and 'digest=$(sha256sum "$summary")' in script
                                and variables.get("summary", "").rsplit("/", 1)[-1] == "check_summary.json"
                                and '.name == "check_summary.json" and .state == "uploaded"' in script.replace('\\"', '"')):
                            scope_guards = scope_guards[:-1]
                        uploads.setdefault(tag, []).append(scope_guards)
                        # Literal tags also identify the same draft across required steps in this job.
                        if not scope_guards and "$" not in tag and not step.get("if") and not step.get("continue-on-error"):
                            job_uploads.add(tag)
                    elif operation == "create" and not any(arg in {"--draft", "-d", "--draft=true"} for arg in args):
                        publishers += 1
                        if not summary:
                            if any("$" in a or any(c in a for c in "*?[") for a in assets):
                                facts["unknown_summary_policy"].append(f"{location}: gh release create chooses its assets at runtime")
                            else:
                                facts["workflows_missing_summary"].append(f"{location}: gh release create omits check_summary.json")
                    elif operation == "edit" and "--draft=false" in args:
                        publishers += 1
                        if tag not in job_uploads and not any(tuple(guards[:len(prefix)]) == prefix for prefix in uploads.get(tag, [])):
                            facts["workflows_missing_summary"].append(f"{location}: publishes a draft without a required check_summary.json upload")
            if publishes_release and not checks_attestation:
                facts["workflows_missing_attestation"].append(
                    f"{location}: run gh release verify after publishing the GitHub release"
                )
        if canonical and not publishers:
            events = workflow.get("on", workflow.get(True))
            dispatch = events.get("workflow_dispatch") if isinstance(events, dict) else None
            inputs = dispatch.get("inputs") if isinstance(dispatch, dict) else None
            if isinstance(inputs, dict) and {"version", "source_commit"} <= inputs.keys() and not any(
                    detail.startswith(f"{path}:") for detail in facts["unknown_summary_policy"]):
                facts["unknown_summary_policy"].append(f"{path}: could not determine how the Release workflow attaches check_summary.json")
    return facts


def _workflow_run_timestamp(run: dict[str, Any]) -> float:
    created = _parse_datetime(
        run.get("created_at") or run.get("run_started_at") or run.get("updated_at")
    )
    if created is None:
        return float("-inf")
    if created.tzinfo is None:
        created = created.replace(tzinfo=dt.UTC)
    return created.timestamp()


def _workflow_run_order(run: dict[str, Any]) -> tuple[int, float, int, int]:
    """Return a stable newest-run comparison key within one workflow."""

    def integer(name: str) -> int:
        try:
            return int(run.get(name) or -1)
        except (TypeError, ValueError):
            return -1

    return (
        integer("run_number"),
        _workflow_run_timestamp(run),
        integer("run_attempt"),
        integer("id"),
    )


def _latest_completed_runs_per_workflow(runs: list[Any]) -> list[dict[str, Any]]:
    """Keep only the newest meaningful completed run for each workflow identity."""

    latest: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(runs):
        if (
            not isinstance(item, dict)
            or item.get("status") != "completed"
            or item.get("conclusion") in {"skipped", "neutral"}
        ):
            continue
        identity = next(
            (
                f"{name}:{value}"
                for name in ("workflow_id", "path", "name")
                if (value := item.get(name)) is not None and str(value).strip()
            ),
            f"unidentified:{index}",
        )
        current = latest.get(identity)
        if current is None or _workflow_run_order(item) > _workflow_run_order(current):
            latest[identity] = item
    return sorted(
        latest.values(),
        key=lambda run: (_workflow_run_timestamp(run), _workflow_run_order(run)),
        reverse=True,
    )


def _older_than(value: Any, days: int, now: dt.datetime | None = None) -> bool:
    parsed = _parse_datetime(value)
    if not parsed:
        return False
    current = now or dt.datetime.now(dt.UTC)
    return current - parsed.astimezone(dt.UTC) > dt.timedelta(days=days)


def _with_reason(item: dict[str, Any], reason: str) -> dict[str, Any]:
    return {**item, "stale_reason": reason}


def stale_pull_request_candidates(
    open_prs: list[Any], expected: dict[str, Any]
) -> list[dict[str, Any]]:
    """Return old open PRs as factual stale candidates."""

    days = int(expected.get("report_open_prs_older_than_days", 30))
    return [
        _with_reason(item, f"open PR is older than {days} days")
        for item in open_prs
        if isinstance(item, dict) and _older_than(item.get("updated_at"), days)
    ]


def stale_branch_candidates(
    branches: list[Any],
    open_prs: list[Any],
    default_branch: str,
    expected: dict[str, Any],
) -> list[dict[str, Any]]:
    """Return unprotected non-default branches without open PR heads."""

    ignored = set(expected.get("ignored_branch_names", []))
    retained_patterns = expected.get("retained_branch_name_patterns", [])
    heads = {
        str((item.get("head") or {}).get("ref"))
        for item in open_prs
        if isinstance(item, dict)
    }
    return [
        _with_reason(item, "non-default unprotected branch has no open pull request")
        for item in branches
        if isinstance(item, dict)
        and item.get("name") not in ignored | {default_branch}
        and not any(
            re.search(pattern, str(item.get("name"))) for pattern in retained_patterns
        )
        and item.get("protected") is not True
        and item.get("name") not in heads
    ]


def stale_tag_candidates(tags: list[Any], releases: list[Any]) -> list[dict[str, Any]]:
    """Return tags with no matching GitHub release."""

    released = {
        str(item.get("tag_name")) for item in releases if isinstance(item, dict) and not item.get("draft")
    }
    return [
        _with_reason(item, "tag has no matching GitHub release")
        for item in tags
        if isinstance(item, dict) and str(item.get("name")) not in released
    ]


def stale_release_candidates(
    releases: list[Any], tags: list[Any], expected: dict[str, Any]
) -> list[dict[str, Any]]:
    """Return draft, old prerelease, tag-mismatched, or incomplete release candidates."""

    tag_names = {str(item.get("name")) for item in tags if isinstance(item, dict)}
    draft_days = int(expected.get("draft_review_after_days", 7))
    prerelease_days = int(expected.get("prerelease_review_after_days", 30))
    required_patterns = expected.get("required_asset_name_patterns", [])
    result: list[dict[str, Any]] = []
    for item in releases:
        if not isinstance(item, dict):
            continue
        reasons: list[str] = []
        if item.get("draft") and _older_than(
            item.get("published_at") or item.get("created_at"), draft_days
        ):
            reasons.append(f"draft release older than {draft_days} days")
        if item.get("prerelease") and _older_than(
            item.get("published_at") or item.get("created_at"), prerelease_days
        ):
            reasons.append(f"prerelease older than {prerelease_days} days")
        tag = str(item.get("tag_name") or "")
        if tag and not item.get("draft") and tag not in tag_names:
            reasons.append("release tag is missing from tag inventory")
        asset_names = [
            str(asset.get("name") or "")
            for asset in _items(item.get("assets"))
            if isinstance(asset, dict)
        ]
        missing = [
            pattern
            for pattern in required_patterns
            if not any(re.search(pattern, name) for name in asset_names)
        ]
        if missing:
            reasons.append(
                f"missing required release assets matching: {', '.join(missing)}"
            )
        if reasons:
            result.append(_with_reason(item, "; ".join(reasons)))
    return result


def _active_rulesets(value: Any) -> list[dict[str, Any]]:
    return [
        item
        for item in _items(value)
        if isinstance(item, dict)
        and item.get("target") == "branch"
        and item.get("enforcement") == "active"
    ]


def _ruleset_targets_default_branch(ruleset: dict[str, Any], default_branch: str) -> bool:
    """Use only active rules whose declared ref condition covers the default branch.

    Exact refs and GitHub's default/all tokens are unambiguous. Unknown include
    globs fail closed; exclusion globs may conservatively remove a match.
    """
    conditions = ruleset.get("conditions")
    ref_name = conditions.get("ref_name") if isinstance(conditions, dict) else None
    if not isinstance(ref_name, dict) or not default_branch:
        return False
    included = ref_name.get("include")
    excluded = ref_name.get("exclude")
    if not isinstance(included, list) or not isinstance(excluded, list):
        return False
    branch_ref = f"refs/heads/{default_branch}"
    exact_matches = {"~ALL", "~DEFAULT_BRANCH", branch_ref}
    return any(pattern in exact_matches for pattern in included) and not any(
        isinstance(pattern, str)
        and (pattern in exact_matches or fnmatchcase(branch_ref, pattern))
        for pattern in excluded
    )


def _ruleset_protection_facts(
    active: list[dict[str, Any]], default_branch: str
) -> dict[str, Any]:
    """Map effective branch rules to the classic protection contract's facts.

    Only a detailed, targeted ruleset can prove a protection. A pull-request-only
    bypass still prevents direct administrator pushes; an always/exempt bypass
    does not. Missing evidence stays unset so the contract cannot pass by guess.
    """
    targeted = [
        item for item in active if _ruleset_targets_default_branch(item, default_branch)
    ]
    if not targeted:
        return {}
    rules = [
        rule
        for item in targeted
        for rule in _items(item.get("rules"))
        if isinstance(rule, dict)
    ]
    pull_requests = [
        parameters
        for rule in rules
        if rule.get("type") == "pull_request"
        for parameters in [rule.get("parameters")]
        if isinstance(parameters, dict)
    ]
    status_checks = [
        parameters
        for rule in rules
        if rule.get("type") == "required_status_checks"
        for parameters in [rule.get("parameters")]
        if isinstance(parameters, dict)
    ]
    required_checks = sorted(
        {
            entry["context"]
            for parameters in status_checks
            for entry in _items(parameters.get("required_status_checks"))
            if isinstance(entry, dict) and isinstance(entry.get("context"), str)
        }
    )
    review_counts = [
        parameters["required_approving_review_count"]
        for parameters in pull_requests
        if isinstance(parameters.get("required_approving_review_count"), int)
    ]
    bypass_actors = [
        actor
        for item in targeted
        for actor in _items(item.get("bypass_actors"))
    ]
    rule_types = {rule.get("type") for rule in rules}
    return {
        "strict": any(
            parameters.get("strict_required_status_checks_policy") is True
            for parameters in status_checks
        ) if status_checks else None,
        "required_checks": required_checks,
        "approving_reviews": max(review_counts) if review_counts else None,
        "dismiss_stale_reviews": any(
            parameters.get("dismiss_stale_reviews_on_push") is True
            for parameters in pull_requests
        ) if pull_requests else None,
        "code_owner_reviews": any(
            parameters.get("require_code_owner_review") is True
            for parameters in pull_requests
        ) if pull_requests else None,
        "conversation_resolution": any(
            parameters.get("required_review_thread_resolution") is True
            for parameters in pull_requests
        ) if pull_requests else None,
        "enforce_admins": all(
            isinstance(actor, dict) and actor.get("bypass_mode") == "pull_request"
            for actor in bypass_actors
        ),
        "allow_force_pushes": False if "non_fast_forward" in rule_types else None,
        "allow_deletions": False if "deletion" in rule_types else None,
    }


def _merge_policy_facts(
    effective_rules: ApiResult, protection: ApiResult
) -> dict[str, Any]:
    """Describe merge-commit compatibility without treating unread evidence as safe.

    The contract consumes each source's supported/compatible tri-state. Only the
    exact GitHub plan restriction proves unsupported capability; other missing
    evidence remains unknown. Explicit conflicts win over incomplete evidence,
    and every unknown or unsupported source retains its causal API context.
    """

    facts: dict[str, Any] = {
        "supported": None,
        "compatible": None,
        "classic_protection_supported": None,
        "classic_protection_compatible": None,
        "errors": [],
    }
    plan_message = (
        "Upgrade to GitHub Pro or make this repository public to enable this feature."
    )

    def error_message(response: ApiResult) -> str:
        # Paginated gh failures may slurp the server error into a singleton list.
        candidates = [response.data]
        for raw in (response.raw_stdout, response.message):
            if raw:
                try:
                    candidates.append(json.loads(raw))
                except (json.JSONDecodeError, TypeError):
                    pass
        for candidate in candidates:
            while isinstance(candidate, list) and len(candidate) == 1:
                candidate = candidate[0]
            if isinstance(candidate, dict) and isinstance(candidate.get("message"), str):
                return candidate["message"]
        for raw in (response.message, response.raw_stderr):
            for line in (raw or "").splitlines():
                for known in (plan_message, "Branch not protected"):
                    if line.strip() in (
                        known, f"gh: {known} (HTTP {response.status})"
                    ):
                        return known
        return (
            response.message or response.raw_stderr or response.raw_stdout
            or "API request did not return usable evidence."
        )

    def record_error(
        source: str, response: ApiResult, message: str, **context: Any
    ) -> None:
        facts["errors"].append({
            "source": source,
            "endpoint": response.endpoint,
            "status": response.status,
            "message": message,
            **context,
        })

    if effective_rules.ok and isinstance(effective_rules.data, list):
        facts["supported"] = True
        compatibility: list[bool | None] = []
        for index, rule in enumerate(effective_rules.data):
            if (
                not isinstance(rule, dict)
                or not isinstance(rule.get("type"), str)
                or not rule["type"].strip()
            ):
                compatibility.append(None)
                record_error(
                    "rulesets", effective_rules,
                    "Effective branch rule has no usable type.", rule_index=index,
                )
                continue
            rule_type = rule["type"]
            if rule_type == "required_linear_history":
                compatibility.append(False)
            elif rule_type in {"pull_request", "merge_queue"}:
                parameters = rule.get("parameters")
                value = (
                    parameters.get(
                        "allowed_merge_methods"
                        if rule_type == "pull_request" else "merge_method"
                    )
                    if isinstance(parameters, dict) else None
                )
                if rule_type == "pull_request" and isinstance(value, list) and all(
                    isinstance(method, str) for method in value
                ):
                    compatibility.append(value == ["merge"])
                elif rule_type == "merge_queue" and isinstance(value, str):
                    compatibility.append(value == "MERGE")
                else:
                    compatibility.append(None)
                    record_error(
                        "rulesets", effective_rules,
                        "Effective branch rule has unusable merge parameters.",
                        rule_index=index, rule_type=rule_type,
                    )
        facts["compatible"] = (
            False if False in compatibility
            else None if None in compatibility else True
        )
    elif effective_rules.ok:
        record_error(
            "rulesets", effective_rules,
            "Effective branch rules response is not a list.",
        )
    else:
        message = error_message(effective_rules)
        if effective_rules.status == 403 and message == plan_message:
            facts["supported"] = False
        record_error("rulesets", effective_rules, message)

    if protection.ok and isinstance(protection.data, dict):
        facts["classic_protection_supported"] = True
        linear_history = protection.data.get("required_linear_history")
        enabled = (
            linear_history.get("enabled") if isinstance(linear_history, dict) else None
        )
        if enabled is True or enabled is False:
            facts["classic_protection_compatible"] = not enabled
        else:
            record_error(
                "classic_protection", protection,
                "Classic protection has no usable required_linear_history.enabled.",
            )
    elif protection.ok:
        record_error(
            "classic_protection", protection,
            "Classic protection response is not an object.",
        )
    else:
        message = error_message(protection)
        if protection.status == 403 and message == plan_message:
            facts["classic_protection_supported"] = False
        elif protection.status == 404 and message == "Branch not protected":
            facts["classic_protection_supported"] = True
            facts["classic_protection_compatible"] = True
        else:
            record_error("classic_protection", protection, message)
        if facts["classic_protection_supported"] is False:
            record_error("classic_protection", protection, message)
    return facts


def _ruleset_facts(
    active: list[dict[str, Any]], effective: ApiResult, merge_policy: dict[str, Any],
    repo: dict[str, Any], slug: str, rules: list[dict[str, Any]],
) -> dict[str, Any]:
    """Use GitHub's effective branch rules, including inherited and fork protections.

    A PR exemption must belong to each ruleset that can hold up a merge. Never
    combine an actor, a mode and a branch match from different rulesets.
    """
    facts: dict[str, Any] = {"active": active, "merge_policy": merge_policy,
                             "missing_bypasses": [], "bypass_errors": [], "unsupported": []}
    if repo.get("archived"):
        return facts
    errors = facts["bypass_errors"]
    applicable: set[int] = set()
    if _uses_state_path(rules, "/repository/rulesets/missing_bypasses"):
        if merge_policy["supported"] is not True:
            key = "unsupported" if merge_policy["supported"] is False else "bypass_errors"
            facts[key].extend(item for item in merge_policy["errors"] if item["source"] == "rulesets")
        else:
            for rule in effective.data:
                if not isinstance(rule, dict) or not isinstance(rule.get("type"), str):
                    errors.append("GitHub returned an unreadable effective branch rule")
                    continue
                if rule["type"] not in {"pull_request", "required_status_checks", "required_deployments",
                                        "merge_queue", "required_code_scanning", "workflows", "update"}:
                    continue
                identity = rule.get("ruleset_id")
                if type(identity) is int and identity > 0:
                    applicable.add(identity)
                else:
                    errors.append(f"{rule['type']}: missing effective ruleset ID")

    # Fetch each detail once for the bypass and branch-protection checks.
    requested = set(applicable)
    if _uses_state_path(rules, "/repository/protection_facts/"):
        requested.update(item["id"] for item in active if type(item.get("id")) is int)
    details: dict[int, dict[str, Any]] = {}
    owner = repo.get("owner") or {}
    for identity in sorted(requested):
        endpoint = f"/repos/{slug}/rulesets/{identity}"
        response = run_gh_api("GET", endpoint)
        detail = response.data if response.ok and isinstance(response.data, dict) else {}
        if detail.get("id") == identity and _active_rulesets([detail]):
            details[identity] = detail
        if identity not in applicable:
            continue
        actors = detail.get("bypass_actors")
        if identity not in details or not isinstance(actors, list):
            errors.append({"endpoint": endpoint, "status": response.status,
                           "message": response.message or "Missing active branch ruleset or bypass access"})
            continue
        if owner.get("type") == "Organization":
            expected = "OrganizationAdmin"
            matches = [a for a in actors if isinstance(a, dict) and a.get("actor_type") == expected]
        elif owner.get("type") == "User":
            # GitHub's built-in admin repository role has ID 5.
            expected = "RepositoryRole (admin) or repository owner"
            matches = [a for a in actors if isinstance(a, dict) and (
                (a.get("actor_type") == "RepositoryRole" and a.get("actor_id") == 5)
                or (a.get("actor_type") == "User" and owner.get("id") and a.get("actor_id") == owner["id"])
            )]
        else:
            errors.append(f"{endpoint}: missing repository owner type")
            continue
        if not matches or any(a.get("bypass_mode") != "pull_request" for a in matches):
            facts["missing_bypasses"].append({"id": identity, "name": detail.get("name"),
                "expected": expected, "mode": "pull_request", "actual": actors})
    facts["active"] = [details.get(item.get("id", 0), item) for item in active]
    return facts


def _search_dependabot_prs(parameters: dict[str, Any]) -> ApiResult:
    slug = f"{parameters['owner']}/{parameters['repo']}"
    return run_json_command(
        [
            "gh",
            "search",
            "prs",
            "--repo",
            slug,
            "--state",
            "open",
            "--app",
            "dependabot",
            "--limit",
            "1000",
            "--json",
            "number,title,isDraft,url,updatedAt",
        ],
        f"dependabot PRs for {slug}",
    )


def _uses_state_path(rules: list[dict[str, Any]], prefix: str) -> bool:
    return any(
        str(assertion.get("path", "")).startswith(prefix)
        for rule in rules
        for assertion in rule.get("assertions", [])
    )


def collect_code_scanning(
    parameters: dict[str, Any], default_setup: ApiResult | None = None,
    workflow_files: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Read current CodeQL enablement without inferring it from alert access.

    Default setup is authoritative when configured. Otherwise inspect active
    repository workflows at the default branch. Old analyses and dynamic
    workflow registrations can survive disabled default setup.
    """

    slug = f"{parameters['owner']}/{parameters['repo']}"
    setup = default_setup
    if setup is None:
        setup = run_gh_api("GET", f"/repos/{slug}/code-scanning/default-setup")
    if not setup.ok:
        return {"enabled": None, "error": setup.message or "CodeQL setup is unreadable"}
    if not isinstance(setup.data, dict) or setup.data.get("state") not in {
        "configured", "not-configured"
    }:
        return {"enabled": None, "error": "GitHub returned an unknown CodeQL setup state"}
    if setup.data["state"] == "configured":
        return {"enabled": True, "error": None}

    response = run_gh_api(
        "GET", f"/repos/{slug}/actions/workflows?per_page=100", paginate=True
    )
    workflows = response.data.get("workflows") if isinstance(response.data, dict) else None
    if not response.ok or not isinstance(workflows, list):
        return {"enabled": None, "error": response.message or "Actions workflows are unreadable"}

    errors = []
    branch = str(parameters.get("default_branch") or "")
    if not branch:
        return {"enabled": None, "error": "The repository default branch is unknown"}
    for workflow in workflows:
        if not isinstance(workflow, dict) or workflow.get("state") != "active":
            continue
        path = str(workflow.get("path") or "")
        if not re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", path):
            continue
        try:
            if workflow_files is not None and path in workflow_files:
                source = workflow_files[path]
            else:
                contents = run_gh_api(
                    "GET", f"/repos/{slug}/contents/{quote(path, safe='/')}?ref={quote(branch, safe='')}"
                )
                if not contents.ok:
                    errors.append(f"{path}: {contents.message or 'workflow contents are unreadable'}")
                    continue
                payload = contents.data
                if not isinstance(payload, dict) or payload.get("encoding") != "base64":
                    raise ValueError("GitHub did not return base64 workflow contents")
                encoded = "".join(str(payload.get("content") or "").split())
                source = base64.b64decode(encoded, validate=True).decode("utf-8-sig")
            document = yaml.safe_load(source)
        except (ValueError, yaml.YAMLError) as exc:
            errors.append(f"{path}: {exc}")
            continue
        if not isinstance(document, dict):
            continue
        # PyYAML treats the YAML 1.1 key 'on' as True.
        if not document.get("on", document.get(True)):
            continue
        jobs = document.get("jobs")
        if not isinstance(jobs, dict):
            continue
        for job in jobs.values():
            if not isinstance(job, dict) or str(job.get("if")).strip().lower() in {
                "false", "${{ false }}"
            }:
                continue
            steps = job.get("steps")
            if not isinstance(steps, list):
                continue
            actions = {
                str(step.get("uses") or "").partition("@")[0].lower()
                for step in steps
                if isinstance(step, dict)
                and str(step.get("if")).strip().lower() not in {"false", "${{ false }}"}
            }
            if {"github/codeql-action/init", "github/codeql-action/analyze"} <= actions:
                return {"enabled": True, "error": None}
    return {"enabled": None if errors else False, "error": "\n".join(errors) or None}


def collect_repository(
    fetched: dict[tuple[str, str], ApiResult],
    parameters: dict[str, Any],
    local: dict[str, Any],
    rules: list[dict[str, Any]],
    artifact_type_system: dict[str, Any] | None = None,
    *, health_only_checks: Collection[str] = (), health_artifacts: bool = False,
) -> dict[str, Any]:
    """Build one repository fact tree and limit only health-exclusive observations."""

    repo_response = _result(fetched, "/repos/${owner}/${repo}", parameters)
    repo = (
        repo_response.data
        if repo_response.ok and isinstance(repo_response.data, dict)
        else {}
    )
    default_branch = str(
        parameters.get("default_branch") or repo.get("default_branch") or ""
    )
    parameters["default_branch"] = default_branch
    # The request plan fetches this endpoint only for an enabled Pages site, so
    # repositories without Pages retain inert state and produce no Pages findings.
    pages_response = _result(fetched, "/repos/${owner}/${repo}/pages", parameters)
    pages_data = (
        pages_response.data
        if pages_response.ok and isinstance(pages_response.data, dict)
        else {}
    )
    pages_source = pages_data.get("source")
    owner_response = _result(fetched, "/orgs/${owner}", parameters)
    owner = (
        owner_response.data
        if owner_response.ok and isinstance(owner_response.data, dict)
        else {}
    )
    topics_response = _result(fetched, "/repos/${owner}/${repo}/topics", parameters)
    topics = (
        [str(item).lower() for item in (topics_response.data or {}).get("names", [])]
        if topics_response.ok and isinstance(topics_response.data, dict)
        else []
    )
    tree_response = _result(
        fetched,
        "/repos/${owner}/${repo}/git/trees/${default_branch}?recursive=1",
        parameters,
    )
    paths = local.get("files") or _tree_paths(tree_response.data)
    # Read the branch definitions that GitHub actually uses, including repositories
    # with no local checkout. Equal blobs on main and integ are read once.
    workflow_policy: dict[str, list[str]] = {}
    checks = {rule["id"]: rule for rule in rules}
    pr_policy = checks.get("actions.pull_request_workflow_policy", {}).get("collection", {})
    default_workflows: dict[str, str] | None = None
    default_setup = _result(
        fetched, "/repos/${owner}/${repo}/code-scanning/default-setup", parameters
    )
    check_prs = _uses_state_path(rules, "/repository/actions/pr_workflows/")
    check_events = not repo.get("archived") and _uses_state_path(rules, "/repository/actions/event_policies/")
    event_requirements: dict[str, set[str]] = {}
    event_errors: list[str] = []
    check_summaries = _uses_state_path(rules, "/repository/release_assets/workflows_missing_summary")
    release_read_errors: list[str] = []
    slug = f"{parameters['owner']}/{parameters['repo']}"
    if not repo.get("archived") and check_prs:
        # GitHub also starts this scanner without a repository workflow file.
        # A plain 403/404 cannot distinguish missing access from a disabled scan.
        setup_state = default_setup.data.get("state") if default_setup.ok and isinstance(default_setup.data, dict) else None
        if setup_state == "configured":
            location = "GitHub-managed CodeQL default setup (default and protected branches)"
            workflow_policy["push"] = [location]
            workflow_policy["bot_jobs"] = [f"{location}: same-repository dependency PRs can start a scan"]
        elif setup_state != "not-configured":
            message = default_setup.message or ""
            feature_unavailable = default_setup.status in {403, 404} and any(
                phrase in message.casefold() for phrase in (
                    "advanced security must be enabled", "code security must be enabled",
                    "code scanning is not enabled", "code scanning is disabled",
                    "advanced security is not enabled", "code security is not enabled",
                    "not available on your plan",
                )
            )
            if not feature_unavailable:
                workflow_policy["unknown"] = [f"GitHub-managed CodeQL default setup: {message or 'unknown API state'}"]
    # Health uses this repository's GitHub inventory. A publisher command can
    # describe a future target but cannot establish what GitHub published.
    discover = not health_artifacts and parameters.get("audit_only", True) and any(
        rule.get("surface") == "artifact" and any(
            str(a.get("path", "")).startswith(("/artifact/", "/repository/publication/", "/registries/"))
            for a in rule.get("assertions", [])
        ) for rule in rules
    )
    if (not repo.get("archived") and (check_prs or check_summaries or check_events)) or discover:
        blob_cache: dict[str, str] = {}
        for branch in dict.fromkeys((default_branch, "integ") if check_prs or check_events else (default_branch,)):
            if not branch:
                event_errors.append("GitHub did not return the default branch")
                release_read_errors.append("GitHub did not return the default branch")
                workflow_policy.setdefault("unknown", []).append("GitHub did not return the default branch")
                continue
            tree = tree_response if branch == default_branch else run_gh_api(
                "GET", f"/repos/{slug}/git/trees/{quote(branch, safe='')}?recursive=1"
            )
            if branch != default_branch and tree.status == 404:
                continue
            if (not tree.ok or not isinstance(tree.data, dict) or tree.data.get("truncated") is True
                    or not isinstance(tree.data.get("tree"), list)):
                message = f"{branch}: {tree.message or 'GitHub did not return a complete file list'}"
                if branch == default_branch:
                    release_read_errors.append(message)
                event_errors.append(message)
                workflow_policy.setdefault("unknown", []).append(message)
                continue
            files: dict[str, str] = {}
            for entry in tree.data["tree"]:
                if not isinstance(entry, dict) or not re.fullmatch(
                    r"\.github/workflows/[^/]+\.ya?ml", str(entry.get("path", ""))
                ):
                    continue
                name, sha = entry["path"], str(entry.get("sha") or "")
                if not sha or entry.get("type") != "blob" or entry.get("mode") == "120000":
                    message = f"{branch}: {name}: not a regular workflow file"
                    if branch == default_branch:
                        release_read_errors.append(message)
                    event_errors.append(message)
                    workflow_policy.setdefault("unknown", []).append(message)
                    continue
                if sha not in blob_cache:
                    blob = run_gh_api("GET", f"/repos/{slug}/git/blobs/{sha}")
                    try:
                        if not blob.ok or not isinstance(blob.data, dict) or blob.data.get("encoding") != "base64":
                            raise ValueError(blob.message or "GitHub did not return workflow contents")
                        blob_cache[sha] = base64.b64decode(
                            "".join(blob.data["content"].split()), validate=True
                        ).decode("utf-8-sig")
                    except (ValueError, KeyError, AttributeError) as exc:
                        message = f"{branch}: {name}: {exc}"
                        if branch == default_branch:
                            release_read_errors.append(message)
                        event_errors.append(message)
                        workflow_policy.setdefault("unknown", []).append(message)
                        continue
                files[name] = blob_cache[sha]
            if branch == default_branch:
                default_workflows = files
            if not (check_prs or check_events):
                continue
            assessed = assess_workflow_triggers(files, slug, default_branch, policy=pr_policy)
            for path, triggers in assessed.pop("workflow_events").items():
                event_requirements.setdefault(path, set()).update(triggers)
            event_errors.extend(f"{branch}: {error}" for error in assessed.pop("event_errors"))
            if not check_prs:
                continue
            for key, items in assessed.items():
                workflow_policy.setdefault(key, []).extend(f"{branch}: {item}" for item in items)
            if not assessed["combined_jobs"]:
                workflow_policy.setdefault("missing_combined", []).append(branch)
            elif not assessed["full_check_jobs"]:
                workflow_policy.setdefault("unknown", []).append(
                    f"{branch}: eligible jobs found, but the repository’s full check job could not be identified"
                )
        for key in ("push", "bot_jobs", "unknown", "missing_combined", "ineligible_ci",
                    "invalid_workflow_titles", "invalid_check_job_ids", "invalid_check_names",
                    "invalid_release_source_jobs", "excluded_target_jobs"):
            workflow_policy.setdefault(key, [])

    event_policies: dict[str, Any] = {"applicable": False}
    if check_events and (event_requirements or event_errors):
        event_policies = collect_actions_event_policies(
            fetched, parameters, rules, scope="repo",
            workflow_events={path: sorted(events) for path, events in event_requirements.items()},
        )
        event_policies["applicable"] = True
        if event_errors:
            event_policies["errors"].extend(event_errors)
            event_policies["available"] = False

    local_for_types = {**local, "files": paths}
    release_response = _result(fetched, "/repos/${owner}/${repo}/releases?per_page=100", parameters)
    releases = _items(release_response.data)
    tag_response = _result(fetched, "/repos/${owner}/${repo}/tags?per_page=100", parameters)
    tags = _items(tag_response.data)
    inventory_errors = []
    compare_inventory = bool({"stale_state.tags", "stale_state.releases"}.intersection(health_only_checks))
    if health_artifacts and (release_response.message != "response was not collected"
                             or tag_response.message != "response was not collected"):
        compare_inventory = True
    if compare_inventory:
        for response, field in ((tag_response, "name"), (release_response, "tag_name")):
            if not response.ok or not isinstance(response.data, list) or any(
                not isinstance(item, dict) or not isinstance(item.get(field), str) or not item[field]
                for item in response.data
            ):
                inventory_errors.append(f"{response.endpoint}: {response.message or 'incomplete inventory'}")
    publication: dict[str, Any] = {}
    release_workflows = default_workflows if check_summaries else None
    plan = not parameters.get("audit_only", True) and any(rule.get("surface") == "artifact" for rule in rules)
    if discover or plan or health_artifacts:
        publication = {
            "destinations": [], "publishers": [], "unresolved": [],
            "errors": list(release_read_errors) if discover else list(inventory_errors),
            "missing_tokens": {kind: [] for kind in (
                "pypi_python_package", "npm_package", "nuget_package", "rubygems_package",
            )},
            "missing_packages": [], "unknown_credentials": [], "missing_login": [],
            "missing_npm_command": [], "missing_install": [],
        }
        if health_artifacts:
            # Keep workflow permissions and provenance evidence independent of
            # registry discovery. Never follow publisher calls for health.
            _, publication["workflows"] = _workflow_files({"texts": default_workflows or {}})
        elif discover:
            release_workflows, publication["workflows"] = _workflow_files(
                {"texts": default_workflows or {}}, repository=slug, errors=publication["errors"],
            )
            if not release_response.ok and release_response.message != "response was not collected":
                publication["errors"].append(f"{slug}: GitHub Releases: {release_response.message or release_response.status}")
        else:
            release_workflows, publication["workflows"] = _workflow_files(
                local, repository=slug, errors=publication["errors"],
            )
    release_assets = collect_release_assets(
        releases, workflows=release_workflows, publication=publication if discover or plan else None, repository=slug,
    )
    if publication:
        # Only public npm publishers require the npm trusted-publishing minimums.
        npm_steps = {
            (item["workflow"], item["job"], item["step"])
            for item in publication["destinations"] if item["artifact_type"] == "npm_package"
        }
        runtimes = publication["workflows"]["npm_publishing"]
        environments = [
            item for item in runtimes["environments"]
            if (item["workflow"], item["job"], item["step"]) in npm_steps
        ]
        for field in ("node_versions", "npm_versions"):
            runtimes[field] = [version for item in environments for version in item[field]]
        runtimes["environments"] = environments
        if plan:
            # Explicit plans own registry lookups. Workflow evidence must agree with the plan.
            declared = parameters.get("artifact_contracts", [])
            declared_identities = set()
            for record in declared:
                artifact_type = record.get("artifact_type")
                package_name = str(record.get("package_or_image_name", "")).casefold()
                if artifact_type == "github_packages_npm":
                    package_name = package_name.removeprefix(f"@{parameters['owner'].casefold()}/")
                declared_identities.add((artifact_type, package_name))
            for destination in publication["destinations"]:
                artifact_type = destination["artifact_type"]
                identity = (artifact_type, destination["package_or_image_name"].casefold())
                if artifact_type in {
                    "npm_package", "nuget_package", "github_packages_npm", "github_packages_nuget",
                } and identity not in declared_identities:
                    publication["unresolved"].append(
                        f"{destination['workflow']}: {destination['job']}: destination disagrees with publication plan"
                    )
            publication["destinations"] = declared
    if check_summaries:
        release_assets["unknown_summary_policy"].extend(release_read_errors)
    declared_artifact_types = [
        str(contract["artifact_type"])
        for contract in publication.get("destinations", parameters.get("artifact_contracts", []))
        if isinstance(contract, dict)
        and contract.get("artifact_type")
        and contract.get("artifact_type") != "no_artifact"
    ]
    if publication:
        # Only explicit publication plans or observed publication evidence
        # establish external artifacts.
        # Local manifests are candidate build inputs, never registry coordinates.
        artifact_type_system = {**(artifact_type_system or {}), "external_publish_detectors": [
            d for d in (artifact_type_system or {}).get("external_publish_detectors", [])
            if "when_release_assets_count_gt" in d or d.get("when") == "repo.has_pages == true"
        ]}
    types = classify_repository(
        repo, local_for_types, topics, artifact_type_system, release_assets["latest_product_count"], declared_artifact_types,
    )

    protection = _result(
        fetched,
        "/repos/${owner}/${repo}/branches/${default_branch}/protection",
        parameters,
    )
    protection_data = (
        protection.data if protection.ok and isinstance(protection.data, dict) else {}
    )
    required_status_checks = protection_data.get("required_status_checks") or {}
    pull_request_reviews = protection_data.get("required_pull_request_reviews") or {}
    rulesets_response = _result(fetched, "/repos/${owner}/${repo}/rulesets", parameters)
    effective = _result(fetched, "/repos/${owner}/${repo}/rules/branches/${default_branch}?per_page=100", parameters)
    ruleset_facts = _ruleset_facts(
        _active_rulesets(rulesets_response.data), effective, _merge_policy_facts(effective, protection), repo, slug, rules,
    )
    active_rulesets = ruleset_facts["active"]
    protection_facts = {
        "strict": required_status_checks.get("strict"),
        "required_checks": required_status_checks.get("checks")
        or required_status_checks.get("contexts")
        or [],
        "approving_reviews": pull_request_reviews.get("required_approving_review_count"),
        "dismiss_stale_reviews": pull_request_reviews.get("dismiss_stale_reviews"),
        "code_owner_reviews": pull_request_reviews.get("require_code_owner_reviews"),
        "conversation_resolution": (
            protection_data.get("required_conversation_resolution") or {}
        ).get("enabled"),
        "enforce_admins": (protection_data.get("enforce_admins") or {}).get("enabled"),
        "allow_force_pushes": (protection_data.get("allow_force_pushes") or {}).get(
            "enabled"
        ),
        "allow_deletions": (protection_data.get("allow_deletions") or {}).get(
            "enabled"
        ),
    }
    if not protection.ok:
        protection_facts.update(_ruleset_protection_facts(active_rulesets, default_branch))

    dependabot_prs = (
        _search_dependabot_prs(parameters)
        if _uses_state_path(rules, "/repository/security/dependabot_prs")
        else ApiResult(True, "CLI", "not requested", data=[])
    )
    dependabot_alerts = _items(
        _result(
            fetched,
            "/repos/${owner}/${repo}/dependabot/alerts?state=open&per_page=100",
            parameters,
        ).data
    )
    code_alerts = _items(
        _result(
            fetched,
            "/repos/${owner}/${repo}/code-scanning/alerts?state=open&per_page=100",
            parameters,
        ).data
    )
    secret_alerts = _items(
        _result(
            fetched,
            "/repos/${owner}/${repo}/secret-scanning/alerts?state=open&per_page=100",
            parameters,
        ).data
    )
    high_severities = {"critical", "high"}

    pulls = _items(
        _result(
            fetched, "/repos/${owner}/${repo}/pulls?state=open&per_page=100", parameters
        ).data
    )
    branches = _items(
        _result(
            fetched, "/repos/${owner}/${repo}/branches?per_page=100", parameters
        ).data
    )
    stale_expected = {
        key: checks.get(key, {}).get("collection", {})
        for key in (
            "stale_state.pull_requests",
            "stale_state.branches",
            "stale_state.releases",
        )
    }

    runs_response = _result(
        fetched,
        "/repos/${owner}/${repo}/actions/runs?branch=${default_branch}&per_page=20",
        parameters,
    )
    runs = _items(runs_response.data)
    relevant_runs = _latest_completed_runs_per_workflow(runs)
    failed_runs = [item for item in relevant_runs if item.get("conclusion") != "success"]
    stale_pulls = stale_pull_request_candidates(pulls, stale_expected["stale_state.pull_requests"])
    stale_branches = stale_branch_candidates(
        branches, pulls, default_branch, stale_expected["stale_state.branches"]
    )
    if "actions.latest_default_branch_runs" in health_only_checks:
        # A bot can trigger ordinary CI or CodeQL. Exclude only the updater
        # workflow itself. Keep the full run count and all PR heads above.
        failed_runs = [
            run for run in failed_runs
            if run.get("event") != "dependabot_updates"
            and str(run.get("path", "")).partition("@")[0] not in DEPENDENCY_WORKFLOWS
            and str(run.get("name", "")).casefold() not in {"dependabot updates", "renovate"}
        ]
    if "stale_state.pull_requests" in health_only_checks:
        stale_pulls = [
            pr for pr in stale_pulls
            if str((pr.get("user") or {}).get("login", "")).casefold() not in DEPENDENCY_PR_AUTHORS
        ]
    if "stale_state.branches" in health_only_checks:
        stale_branches = [
            branch for branch in stale_branches
            if not str(branch.get("name", "")).startswith(DEPENDENCY_BRANCH_PREFIXES)
        ]
    workflow_text = local.get("workflows", {}).get("text", "")
    hosted_dependencies = bool(not repo.get("archived") and (
        _uses_state_path(rules, "/repository/content/dependency_updates/")
        or _uses_state_path(rules, "/repository/content/dependabot_label_referenced")
    ))
    issues = fetched.get(("GET", f"/repos/{slug}/issues?state=open&per_page=100&sort=updated&direction=desc")) if hosted_dependencies else None
    coverage = {}
    if hosted_dependencies or (not rules and not health_only_checks):
        coverage = collect_dependency_coverage(
            None if hosted_dependencies else local, default_branch,
            is_fork=repo.get("fork") is True, repository=slug, issues=issues,
        )
    community = _result(
        fetched, "/repos/${owner}/${repo}/community/profile", parameters
    )
    community_data = (
        community.data if community.ok and isinstance(community.data, dict) else {}
    )
    codeowners = _result(
        fetched, "/repos/${owner}/${repo}/codeowners/errors", parameters
    )
    codeowners_errors = (
        codeowners.data.get("errors", [])
        if codeowners.ok and isinstance(codeowners.data, dict)
        else None
    )
    dependency_label = _result(
        fetched, "/repos/${owner}/${repo}/labels/dependencies", parameters
    )
    security_updates = _result(
        fetched, "/repos/${owner}/${repo}/automated-security-fixes", parameters
    )
    # GitHub returns HTTP 200 for both states. Missing evidence must stay missing.
    security_update_setting: dict[str, bool] = {}
    if security_updates.ok and isinstance(security_updates.data, dict):
        enabled = security_updates.data.get("enabled")
        if isinstance(enabled, bool):
            security_update_setting["dependabot_security_updates_enabled"] = enabled
    security_value = repo.get("security_and_analysis")
    security: dict[str, Any] = (
        security_value if isinstance(security_value, dict) else {}
    )
    security_settings: dict[str, Any] = {
        name: (
            security.get(name)
            if isinstance(security.get(name), dict)
            else {"status": None}
        )
        for name in (
            "dependency_graph",
            "dependabot_alerts",
            "secret_scanning",
            "secret_scanning_push_protection",
        )
    }
    security_settings.update(
        {
            name: value
            for name, value in security.items()
            if name not in security_settings
        }
    )
    code_scanning = {"enabled": None, "error": None}
    if (
        repo.get("visibility") == "public"
        and not repo.get("archived")
        and _uses_state_path(rules, "/repository/security/code_scanning/")
    ):
        code_scanning = collect_code_scanning(parameters, default_setup, default_workflows)
    private_reporting = _result(
        fetched, "/repos/${owner}/${repo}/private-vulnerability-reporting", parameters
    )
    dependency_review = _result(
        fetched,
        "/repos/${owner}/${repo}/dependency-graph/compare/${default_branch}...${default_branch}",
        parameters,
    )
    release_branch = _result(
        fetched, "/repos/${owner}/${repo}/branches/integ", parameters
    )
    release_rules = _result(
        fetched, "/repos/${owner}/${repo}/rules/branches/integ?per_page=100",
        parameters,
    )
    # A failed lookup cannot establish that integ is absent or protected.
    release_exists = None
    if release_branch.status == 404:
        release_exists = False
    elif (
        release_branch.ok
        and isinstance(release_branch.data, dict)
        and release_branch.data.get("name") == "integ"
    ):
        release_exists = True

    tag_candidates = stale_tag_candidates(tags, releases) if not inventory_errors else []
    release_candidates = stale_release_candidates(
        releases, tags, stale_expected["stale_state.releases"]
    ) if not inventory_errors else []
    if compare_inventory:
        tag_names = {tag["name"] for tag in tags} if not inventory_errors else set()
        release_assets["tag_comparison"] = {
            "errors": inventory_errors,
            "tags_without_release": [item["name"] for item in tag_candidates],
            "releases_without_tag": [
                item["tag_name"] for item in release_candidates
                if not item.get("draft") and item["tag_name"] not in tag_names
            ],
        }
    return {
        "repo": repo,
        "owner": owner,
        "pages": {
            "available": pages_response.ok,
            "build_type": pages_data.get("build_type"),
            "source": pages_source if isinstance(pages_source, dict) else {},
        },
        "topics": topics,
        "paths": paths,
        "types": types,
        "codeowners_present": any(
            path in paths
            for path in (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")
        ),
        "private_fork_enabled": bool(
            (
                _result(
                    fetched,
                    "/repos/${owner}/${repo}/actions/permissions/fork-pr-workflows-private-repos",
                    parameters,
                ).data
                or {}
            ).get("run_workflows_from_fork_pull_requests")
        ),
        "enforcement": {
            "classic_protection": protection.ok,
            "active_ruleset": bool(active_rulesets),
        },
        "protection": protection_data,
        "protection_facts": protection_facts,
        "release_branch": {
            "exists": release_exists,
            "deletion_restricted": release_rules.ok and any(
                isinstance(rule, dict) and rule.get("type") == "deletion"
                for rule in _items(release_rules.data)
            ),
        },
        "rulesets": ruleset_facts,
        "actions": {
            "event_policies": event_policies,
            "pr_workflows": workflow_policy,
            "permissions": (
                _result(
                    fetched, "/repos/${owner}/${repo}/actions/permissions", parameters
                ).data
                or {}
            ),
            "workflow_permissions": (
                _result(
                    fetched,
                    "/repos/${owner}/${repo}/actions/permissions/workflow",
                    parameters,
                ).data
                or {}
            ),
            "retention": (
                _result(
                    fetched,
                    "/repos/${owner}/${repo}/actions/permissions/artifact-and-log-retention",
                    parameters,
                ).data
                or {}
            ),
            "fork_approval": (
                _result(
                    fetched,
                    "/repos/${owner}/${repo}/actions/permissions/fork-pr-contributor-approval",
                    parameters,
                ).data
                or {}
            ),
            "private_fork": (
                _result(
                    fetched,
                    "/repos/${owner}/${repo}/actions/permissions/fork-pr-workflows-private-repos",
                    parameters,
                ).data
                or {}
            ),
            "runs": {
                "available": runs_response.ok,
                "count": len(relevant_runs),
                "failed": failed_runs,
            },
        },
        "security": {
            "settings": security_settings,
            "vulnerability_alerts_enabled": _result(
                fetched, "/repos/${owner}/${repo}/vulnerability-alerts", parameters
            ).ok,
            **security_update_setting,
            "dependabot_alerts": {
                "all": dependabot_alerts,
                "high": [
                    item
                    for item in dependabot_alerts
                    if str(
                        (item.get("security_advisory") or {}).get("severity")
                    ).lower()
                    in high_severities
                ],
            },
            "dependabot_prs": {
                "available": dependabot_prs.ok,
                "items": dependabot_prs.data
                if isinstance(dependabot_prs.data, list)
                else [],
                "saturated": isinstance(dependabot_prs.data, list)
                and len(dependabot_prs.data) >= 1000,
            },
            "code_scanning_alerts": {
                "all": code_alerts,
                "high": [
                    item
                    for item in code_alerts
                    if str(
                        (item.get("rule") or {}).get("security_severity_level")
                    ).lower()
                    in high_severities
                ],
            },
            "secret_scanning_alerts": secret_alerts,
            "code_security_configuration_available": _result(
                fetched,
                "/repos/${owner}/${repo}/code-security-configuration",
                parameters,
            ).ok,
            "code_scanning": code_scanning,
            "private_vulnerability_reporting": {
                "api_enabled": bool(
                    private_reporting.ok
                    and isinstance(private_reporting.data, dict)
                    and private_reporting.data.get("enabled")
                ),
                "security_file_present": any(
                    path in paths for path in ("SECURITY.md", ".github/SECURITY.md")
                ),
            },
            "dependency_review_available": dependency_review.ok,
        },
        "content": {
            "community_profile_available": community.ok,
            "community_profile": community_data,
            "codeowners_errors_available": codeowners.ok,
            "codeowners_errors": codeowners_errors,
            "dependabot_label_referenced": coverage.get("dependencies_label"),
            "dependabot_label_exists": dependency_label.ok,
            "dependency_updates": {
                key: value for key, value in coverage.items() if key not in {
                    "owned_files", "outside_owned_scope", "dashboard", "dashboard_files", "dependencies_label", "read_errors",
                }
            },
            "workflow_write_all": local.get("workflows", {}).get(
                "permissions_write_all", []
            ),
            "workflow_text": workflow_text,
        },
        "release_assets": release_assets,
        "publication": publication,
        "stale": {
            "pull_requests": {
                "inventory": pulls,
                "candidates": stale_pulls,
            },
            "branches": {
                "inventory": branches,
                "candidates": stale_branches,
            },
            "tags": {
                "inventory": tags,
                "candidates": tag_candidates,
            },
            "releases": {
                "inventory": releases,
                "candidates": release_candidates,
            },
        },
    }
