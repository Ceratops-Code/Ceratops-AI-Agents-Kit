"""Collect bounded live, registry, dependency-tree, and exact-CI evidence."""

from __future__ import annotations

import base64
import hashlib
import json
import pathlib
import re
import shutil
import subprocess
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from typing import Any

import yaml
from github_contract_engine.collectors.local_repository import _workspace_member, _workspace_patterns
from github_contract_engine.format_report import sanitize_for_output
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version
from sdlc_results import REPOSITORY_CHECK_SUMMARY_PATH, parse_check_summary
from semantic_version import NpmSpec
from semantic_version import Version as NpmVersion

from .dependency_common import (
    FAILED_CHECK_RESULTS,
    PR_FIELDS,
    SUCCESS_CHECK_RESULTS,
    WorkflowError,
    as_object,
    compact_error,
    run_command,
)

# One repository-relative file supplies each declaration. Its field distinguishes
# two uses of the same tool, including different workflow inputs.
type DependencyPin = tuple[str, str, str, str, str]  # ecosystem, kind, name, field, value
NPM_SECTIONS = ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
WORKSPACE_LOCKFILES = {"package.json": ("package-lock.json", "npm-shrinkwrap.json"), "pnpm-workspace.yaml": ("pnpm-lock.yaml",)}
NPM_LOCKFILES = tuple(name for locks in WORKSPACE_LOCKFILES.values() for name in locks)
INCLUSIVE_LOWER_BOUND_RE = re.compile(
    r"^>=\s*(?P<version>v?[0-9][0-9A-Za-z.!+_-]*)$",
    re.IGNORECASE,
)


def fetch_ci_annotations(repo: str, head: str) -> dict[str, Any]:
    """Read exact-head CheckRun messages, including warnings in successful jobs.

    GitHub CLI owns authentication and pagination. A bounded read never mutates
    checks or repeats CI. Counts include every fetched message; the first fifty
    warnings/failures retain their location and check link in the current queue
    report. Notices are counted separately. Missing or partial pages remain an
    unavailable evidence result rather than a claim that the PR has no warnings.
    """

    result: dict[str, Any] = {
        "status": "ok", "head_oid": head, "check_runs": 0,
        "counts": {"warning": 0, "failure": 0, "notice": 0},
        "annotations": [], "omitted_annotations": 0,
    }
    if not re.fullmatch(r"[0-9a-fA-F]{40}", head):
        return {**result, "status": "unavailable", "error": "missing exact PR head"}
    deadline = time.monotonic() + 120

    def read_pages(endpoint: str) -> list[Any]:
        command = ["gh", "api", endpoint, "--paginate", "--slurp"]
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WorkflowError("CI annotation read exceeded its 120-second budget")
        completed = _pr_query(command, min(30, remaining))
        if completed.returncode:
            # Keep both streams and the exact read invocation for the caller's
            # existing current-report diagnostics, without a separate log file.
            raise WorkflowError(json.dumps(sanitize_for_output({
                "operation": "read_ci_annotations", "target": endpoint,
                "invocation": command, "exit_status": completed.returncode,
                "stdout": completed.stdout.strip() or "<absent>",
                "stderr": completed.stderr.strip() or "<absent>",
            })))
        try:
            pages = json.loads(completed.stdout)
        except ValueError as exc:
            raise WorkflowError(f"invalid CI annotation JSON for {endpoint}: {exc}") from exc
        if not isinstance(pages, list) or not pages:
            raise WorkflowError(f"missing CI annotation pages for {endpoint}")
        return pages

    try:
        pages = read_pages(f"repos/{repo}/commits/{head}/check-runs?per_page=100&filter=latest")
        checks = []
        for page in pages:
            if not isinstance(page, dict) or not isinstance(page.get("check_runs"), list):
                raise WorkflowError("invalid CheckRun page")
            checks.extend(page["check_runs"])
        total = pages[0].get("total_count")
        if type(total) is not int or total != len(checks):
            raise WorkflowError("incomplete CheckRun pagination")
        result["check_runs"] = len(checks)
        for check in checks:
            if not isinstance(check, dict) or check.get("head_sha") != head:
                raise WorkflowError("CheckRun does not match the exact PR head")
            check_id = check.get("id")
            count = as_object(check.get("output")).get("annotations_count")
            if type(check_id) is not int or type(count) is not int or count < 0:
                raise WorkflowError("CheckRun lacks an annotation count or identity")
            if not count:
                continue
            annotation_pages = read_pages(
                f"repos/{repo}/check-runs/{check_id}/annotations?per_page=100"
            )
            seen = 0
            for page in annotation_pages:
                if not isinstance(page, list):
                    raise WorkflowError(f"invalid annotation page for CheckRun {check_id}")
                for annotation in page:
                    level = annotation.get("annotation_level") if isinstance(annotation, dict) else None
                    if not isinstance(level, str) or level not in result["counts"] or not isinstance(annotation.get("message"), str):
                        raise WorkflowError(f"invalid annotation for CheckRun {check_id}")
                    seen += 1
                    result["counts"][level] += 1
                    if level == "notice":
                        continue
                    if len(result["annotations"]) >= 50:
                        result["omitted_annotations"] += 1
                        continue
                    message = sanitize_for_output(annotation["message"])
                    result["annotations"].append({
                        "check_run_id": check_id, "check_name": check.get("name"),
                        "check_url": check.get("html_url") or check.get("details_url"),
                        "check_conclusion": check.get("conclusion"), "level": level,
                        "path": str(annotation.get("path") or "")[:500],
                        "start_line": annotation.get("start_line"),
                        "end_line": annotation.get("end_line"),
                        "title": str(annotation.get("title") or "")[:240],
                        "message": message[:2000], "message_truncated": len(message) > 2000,
                    })
            if seen < count:
                raise WorkflowError(f"incomplete annotation pagination for CheckRun {check_id}")
    except WorkflowError as exc:
        result.update(status="unavailable", error=str(exc))
    return result


def project_check(check: dict[str, Any]) -> dict[str, Any]:
    """Normalize CheckRun and StatusContext objects from gh's rollup."""

    name = check.get("name") or check.get("context") or check.get("workflowName")
    status = str(check.get("status") or "").upper()
    conclusion = str(check.get("conclusion") or check.get("state") or "").upper()
    if conclusion in FAILED_CHECK_RESULTS:
        classification = "failed"
    elif (
        (status and status != "COMPLETED")
        or (conclusion and conclusion not in SUCCESS_CHECK_RESULTS)
        or (not conclusion and status != "COMPLETED")
    ):
        classification = "pending"
    else:
        classification = "passed"
    return {
        "name": name,
        "status": status or None,
        "conclusion": conclusion or None,
        "classification": classification,
        "url": check.get("detailsUrl") or check.get("targetUrl"),
    }


def project_pr(value: dict[str, Any]) -> dict[str, Any]:
    checks = value.get("statusCheckRollup")
    files = value.get("files")
    author = as_object(value.get("author"))
    provenance = {}
    if "commits" in value:
        commits = as_object(value.get("commits"))
        signed = set()
        nodes = commits.get("nodes")
        for node in nodes if isinstance(nodes, list) else []:
            commit = as_object(as_object(node).get("commit"))
            authors = as_object(commit.get("authors"))
            signature = as_object(commit.get("signature"))
            authors_list = authors.get("nodes")
            signer = as_object(signature.get("signer")).get("login")
            if (isinstance(commit.get("oid"), str) and re.fullmatch(r"[0-9a-f]{40}", commit["oid"])
                    and as_object(commit.get("parents")).get("totalCount") == 1
                    and isinstance(authors_list, list) and len(authors_list) == authors.get("totalCount") == 1
                    and as_object(as_object(authors_list[0]).get("user")).get("login") == "dependabot[bot]"
                    and signature.get("isValid") is True and signature.get("state") == "VALID"
                    and (signer == "dependabot[bot]" or
                         (signer == "web-flow" and signature.get("wasSignedByGitHub") is True
                          and as_object(commit.get("committer")).get("email") == "noreply@github.com"))):
                signed.add(commit["oid"])
        provenance = {"dependabot_commits_verified": bool(
            author.get("__typename") == "Bot" and author.get("login") == "dependabot" and value.get("isCrossRepository") is False
            and value.get("headRefOid") in signed and isinstance(nodes, list)
            and len(nodes) == len(signed) == commits.get("totalCount")
            and as_object(commits.get("pageInfo")).get("hasNextPage") is False
        )}
    return {
        **provenance,
        "number": value.get("number"),
        "url": value.get("url"),
        "title": value.get("title"),
        "state": value.get("state"),
        "is_draft": value.get("isDraft"),
        "head_oid": value.get("headRefOid"),
        "head_ref": value.get("headRefName"),
        "base_ref": value.get("baseRefName"),
        "base_oid": value.get("baseRefOid"),
        "is_cross_repository": value.get("isCrossRepository"),
        "mergeable": value.get("mergeable"),
        "merge_state": value.get("mergeStateStatus"),
        "review_decision": value.get("reviewDecision"),
        "author": author.get("login"),
        "checks": [
            project_check(item)
            for item in (checks if isinstance(checks, list) else [])
            if isinstance(item, dict)
        ],
        "files": [
            {
                "path": item.get("path"),
                "additions": item.get("additions"),
                "deletions": item.get("deletions"),
            }
            for item in (files if isinstance(files, list) else [])
            if isinstance(item, dict)
        ],
    }


def _pr_query(command: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    """Keep a stalled GitHub query inside the caller's bounded wait."""

    try:
        return run_command(command, timeout=timeout)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            command, 124, "", "GitHub PR query timed out"
        )


def fetch_default_branch_head(repo: str, branch: object) -> dict[str, Any]:
    """Bind alert reads to one live default-branch commit, never checkout HEAD.

    GitHub CLI owns authentication. Missing or failed branch evidence stays
    unavailable; callers must not substitute local release or dirty files.
    """
    if not isinstance(branch, str) or not branch.strip():
        return {"status": "unavailable", "reason": "default_branch_missing"}
    command = ["gh", "api", f"repos/{repo}/commits/{urllib.parse.quote(branch, safe='')}",
               "--jq", ".sha"]
    try:
        completed = run_command(command, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        details = {"command": command, "exit_code": None,
                   "stdout": getattr(exc, "stdout", None) or "<absent>",
                   "stderr": getattr(exc, "stderr", None) or "<absent>", "cause": str(exc)}
    else:
        commit = completed.stdout.strip()
        if completed.returncode == 0 and re.fullmatch(r"[0-9a-fA-F]{40}", commit):
            return {"status": "ok", "branch": branch, "commit": commit.lower()}
        details = {"command": command, "exit_code": completed.returncode,
                   "stdout": completed.stdout or "<absent>",
                   "stderr": completed.stderr or "<absent>",
                   "cause": "default branch query failed or returned no exact commit"}
    return {"status": "unavailable", "reason": "default_branch_commit_unavailable",
            "repo": repo, "branch": branch,
            **sanitize_for_output(details, retain_diagnostics=True)}


def branch_freshness(
    repo: str, live: dict[str, Any], *, timeout: float = 30
) -> dict[str, Any]:
    """Compare immutable base/head commits; CLEAN alone does not prove freshness."""

    base, head = live.get("base_oid"), live.get("head_oid")
    identity = {"base_oid": base, "head_oid": head}
    if not all(
        isinstance(value, str) and re.fullmatch(r"[0-9a-fA-F]{40}", value)
        for value in (base, head)
    ):
        return {**identity, "status": "failed", "message": "missing exact base/head commits"}
    completed = _pr_query(
        [
            "gh", "api", f"repos/{repo}/compare/{base}...{head}",
            "--jq", "{base_oid: .base_commit.sha, behind_by: .behind_by}",
        ],
        timeout,
    )
    if completed.returncode:
        return {**identity, "status": "failed", "message": compact_error(completed)}
    try:
        value = json.loads(completed.stdout)
        behind = value.get("behind_by")
        if (
            value.get("base_oid") != base
            or type(behind) is not int
            or behind < 0
        ):
            raise ValueError("comparison lacks matching base and nonnegative behind count")
    except (AttributeError, ValueError) as exc:
        return {**identity, "status": "failed", "message": f"invalid comparison: {exc}"}
    return {
        **identity,
        "status": "behind" if behind else "current",
        "behind_by": behind,
    }


def fetch_pr_batch(
    requested: dict[str, set[int]],
    whole_queue: bool = False,
    *,
    timeout: float = 30,
) -> tuple[dict[tuple[str, int], dict[str, Any]], list[dict[str, Any]]]:
    """Use exact PR reads for selected work and refreshes. The full queue can use a list per repo."""

    details: dict[tuple[str, int], dict[str, Any]] = {}
    blockers: list[dict[str, Any]] = []
    for repo, numbers in sorted(requested.items()):
        batch_error: str | None = None
        values: list[Any] = []
        if whole_queue:
            completed = _pr_query(
                ["gh", "pr", "list", "--repo", repo, "--state", "open", "--limit", "100", "--json", PR_FIELDS],
                timeout,
            )
            if completed.returncode == 0:
                try:
                    loaded = json.loads(completed.stdout or "[]")
                    values = loaded if isinstance(loaded, list) else []
                except json.JSONDecodeError:
                    pass
            else:
                batch_error = compact_error(completed)
        for value in values:
            if not isinstance(value, dict) or not isinstance(value.get("number"), int):
                continue
            number = int(value["number"])
            if number in numbers:
                details[(repo.lower(), number)] = project_pr(value)

        for number in sorted(numbers):
            key = (repo.lower(), number)
            if key in details:
                continue
            fallback = _pr_query(
                [
                    "gh",
                    "pr",
                    "view",
                    str(number),
                    "--repo",
                    repo,
                    "--json",
                    PR_FIELDS,
                ],
                timeout,
            )
            if fallback.returncode != 0:
                blockers.append(
                    {
                        "repo": repo,
                        "pr": number,
                        "check": "pr_query",
                        "message": compact_error(fallback) if not batch_error else f"batch: {batch_error}; fallback: {compact_error(fallback)}",
                    }
                )
                continue
            try:
                value = json.loads(fallback.stdout or "{}")
            except json.JSONDecodeError as exc:
                blockers.append(
                    {
                        "repo": repo,
                        "pr": number,
                        "check": "pr_query",
                        "message": f"invalid JSON: {exc}",
                    }
                )
                continue
            if isinstance(value, dict) and value.get("number") == number:
                details[key] = project_pr(value)
            else:
                blockers.append({"repo": repo, "pr": number, "check": "pr_query",
                                 "message": f"GitHub returned no matching details for {repo}#{number}."})
    return details, blockers


def read_file_declarations(reader: _DependencyFileReader, relative: str) -> set[DependencyPin]:
    """Read the dependency declarations in one Git blob without executing project code."""
    path = reader.path(relative)
    if not reader.is_file(path):
        return set()
    if relative == ".ceratops/check_summary.json":
        # Promotion carries these check facts with dependency updates. Read
        # their canonical format without treating them as package declarations.
        parse_check_summary(reader.read_text(path).encode("utf-8"))
        return set()
    name = path.name.lower()
    if name == "package.json":
        return package_json_evidence(path, None, reader)["declarations"]
    if name in {"package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml"}:
        return package_lock_evidence(path, None, reader)["declarations"]
    if name == "pyproject.toml":
        return pyproject_evidence(path, None, reader)["declarations"]
    if name in {"uv.lock", "poetry.lock"}:
        return python_lock_evidence(path, None, reader)["declarations"]
    if "requirements" in name and path.suffix.lower() in {"", ".in", ".txt"}:
        return requirements_evidence(path, None, reader)["declarations"]
    if relative.startswith(".github/workflows/") and path.suffix.lower() in {".yml", ".yaml"}:
        result = github_actions_tree_evidence(reader.checkout, None, {relative}, reader)
    elif name == "gradle-wrapper.properties":
        result = gradle_wrapper_tree_evidence(reader.checkout, {relative}, reader)
    elif name == "build.gradle.kts":
        result = android_gradle_plugin_tree_evidence(reader.checkout, {relative}, reader)
    elif name in {".python-version", ".node-version", ".nvmrc"}:
        runtime = "python" if name == ".python-version" else "node"
        return {("runtime", "runtime", runtime, name, reader.read_text(path).strip())}
    else:
        raise WorkflowError("unsupported changed file format")
    if result.get("errors"):
        raise WorkflowError(str(result["errors"]))
    if "declarations" in result:
        return result["declarations"]
    return {
        ("gradle", "tool" if name == "gradle-wrapper.properties" else "package",
         item.get("plugin", "gradle-wrapper"), "distributionUrl" if "distribution_url" in item else "plugins", item["version"])
        for item in result["sources"]
    }


def declared_version(value: str | None, kind: str) -> str | None:
    """Select an exact release or unambiguous lower bound; preserve the full declaration in the report."""
    if value is None:
        return None
    if kind == "action":
        return value  # A commit pin is a ref, even when its first characters are digits.
    literal = re.fullmatch(r"(?:==|[~^]=?)?v?(\d+(?:\.\d+)*(?:[-+a-zA-Z][\w.+-]*)?)", value)
    if literal:
        return literal[1]
    lower = [match["version"] for clause in value.split(",")
             if (match := INCLUSIVE_LOWER_BOUND_RE.fullmatch(clause.strip()))]
    return lower[0] if len(lower) == 1 else None


def read_pr_dependency_changes(checkout: pathlib.Path, base: str, head: str, *, linked_alerts: tuple[dict[str, Any], ...] = (),
                               workspace_alerts: tuple[tuple[str, str], ...] = ()) -> dict[str, Any]:
    """Compare only the PR's own changes, even if the base branch has since advanced."""
    changes: dict[tuple[Any, ...], dict[str, Any]] = {}
    errors: list[dict[str, Any]] = []
    origin = ""
    diff: dict[str, str] = {}
    paths: set[str] = set()
    lockfile_manifests: dict[str, list[str]] = defaultdict(list)
    try:
        base_reader = _DependencyFileReader(checkout, set(), base)
        candidate = _DependencyFileReader(checkout, set(), head)
        origin = candidate._git(["merge-base", base, head]).stdout.decode("ascii").strip()
        before = base_reader if origin == base else _DependencyFileReader(checkout, set(), origin)
        patch = candidate._git(["diff", "--no-ext-diff", "--no-textconv", "--no-color",
                                "--full-index", "--binary", origin, head, "--"]).stdout
        try:
            diff = {"encoding": "utf-8", "content": patch.decode("utf-8")}
        except UnicodeDecodeError:
            diff = {"encoding": "base64", "content": base64.b64encode(patch).decode("ascii")}
        raw_paths = candidate._git(["diff", "--name-only", "--no-renames", "-z", origin, head, "--"]).stdout
        paths = {part.decode("utf-8") for part in raw_paths.split(b"\0") if part}
        # One inventory for both sides. Added and removed paths have an empty side.
        for reader in (before, candidate):
            reader.load_paths(paths)
        changed_locks = {path for path in paths if pathlib.PurePosixPath(path).name in NPM_LOCKFILES}
        for manifest, package in dict(workspace_alerts).items():
            parents = pathlib.PurePosixPath(manifest).parent.parents
            if not any(pathlib.PurePosixPath(lock).parent in parents for lock in changed_locks):
                continue
            candidate.load_paths({manifest})
            member = candidate.path(manifest)
            if candidate.is_file(member):
                owned = package_json_evidence(member, package, candidate, workspace_locks=True)["resolution_lockfiles"]
                for lock in changed_locks.intersection(owned):
                    lockfile_manifests[lock].append(manifest)
        for path in sorted(paths):
            parent = pathlib.PurePosixPath(path).parent
            if path == str(parent / "gradle-wrapper.jar") and str(parent / "gradle-wrapper.properties") in paths:
                continue  # The wrapper reader includes this JAR and its checksum.
            try:
                old_pins = read_file_declarations(before, path)
                new_pins = read_file_declarations(candidate, path)
            except (OSError, ValueError, TypeError, KeyError, yaml.YAMLError, WorkflowError) as exc:
                errors.append(_dependency_read_error(path, exc))
                continue
            versions: dict[tuple[str, str, str, str], tuple[list[str], list[str]]] = {}
            for side, pins in enumerate((old_pins - new_pins, new_pins - old_pins)):
                for ecosystem, kind, name, field, raw in sorted(pins):
                    versions.setdefault((ecosystem, kind, name, field), ([], []))[side].append(raw)
            for (ecosystem, kind, name, field), (removed, added) in versions.items():
                # A lock can contain several releases of one package. Never guess pairs.
                pairs: list[tuple[str | None, str | None]]
                if len(removed) == len(added) == 1:
                    pairs = [(removed[0], added[0])]
                else:
                    pairs = [(raw, None) for raw in removed] + [(None, raw) for raw in added]
                for old, new in pairs:
                    current, target = declared_version(old, kind), declared_version(new, kind)
                    scope = (path, field) if kind in {"runtime", "action"} else (str(parent),)
                    change = "removed" if new is None else "added" if old is None else "updated"
                    key = (scope, ecosystem, kind, name, current or old, target or new, change)
                    update = changes.setdefault(key, {
                        "package": name, "ecosystem": ecosystem, "dependency_kind": kind,
                        "current_version": current, "target_version": target, "change": change,
                        "update_type": update_type(current, target), "path_hint": path, "sources": [],
                    })
                    update["sources"].append({"file": path, "declaration": field, "before": old, "after": new})
        changed_files = [{"path": path} for path in sorted(paths)]
        for update in changes.values():
            alert_numbers = [alert["number"] for alert in linked_alerts
                             if alert["package"] == update["package"] and alert["ecosystem"] == update["ecosystem"]
                             and any(source["file"] == alert["manifest_path"] for source in update["sources"])]
            if alert_numbers:
                update["dependency_tree"] = {"status": "ok", "source": "github_dependabot_security_update",
                                             "commit": head, "alerts": alert_numbers}
            elif update["dependency_kind"] == "runtime" or update["change"] == "removed":
                update["dependency_tree"] = {"status": "ok", "commit": head, "sources": update["sources"]}
            else:
                update["dependency_tree"] = dependency_resolution_evidence(
                    checkout, update, changed_files, [], head, reader=candidate,
                )
    except (OSError, ValueError, WorkflowError) as exc:
        errors.append(_dependency_read_error(str(checkout), exc))
    if not changes and not errors:
        errors.append({"error": "No readable dependency declaration changed in these commits"})
    return {"base": base, "head": head, "merge_base": origin, "diff": diff, "files": sorted(paths), "lockfile_manifests": lockfile_manifests,
            "updates": list(changes.values()), "errors": errors}


def numeric_version(value: str | None) -> tuple[int, ...] | None:
    if not value:
        return None
    match = re.fullmatch(r"v?(\d{1,9})(?:\.(\d+))?(?:\.(\d+))?(?:[-+][\w.-]+)?", value)
    if not match:
        return None
    return tuple(int(part or 0) for part in match.groups())


def update_type(current: str | None, target: str | None) -> str:
    before = numeric_version(current)
    after = numeric_version(target)
    if before is None or after is None:
        return "unknown"
    if before[0] != after[0]:
        return "major"
    if before[1] != after[1]:
        return "minor"
    if before[2] != after[2]:
        return "patch"
    return "same_or_nonsemantic"


def minimum_patched_version(value: Any) -> str | None:
    """Extract only an exact candidate version from an advisory patched range."""

    text = str(value or "")
    match = re.search(r"(?<![\w.-])v?(\d+(?:\.\d+){1,3}(?:[-+][0-9A-Za-z.-]+)?)", text)
    return match.group(1) if match else None


def bounded_json(value: Any, *, depth: int = 0) -> Any:
    """Bound registry metadata while retaining compatibility-relevant fields."""

    if depth >= 5:
        return "<truncated>"
    if isinstance(value, dict):
        items = list(value.items())
        object_result = {
            str(key): bounded_json(item, depth=depth + 1)
            for key, item in items[:50]
        }
        if len(items) > 50:
            object_result["<truncated_keys>"] = len(items) - 50
        return object_result
    if isinstance(value, list):
        list_result = [bounded_json(item, depth=depth + 1) for item in value[:50]]
        if len(value) > 50:
            list_result.append(f"<{len(value) - 50} more>")
        return list_result
    if isinstance(value, str):
        return value[:1000]
    return value


def fetch_url_json(url: str, *, release_version: str | None = None) -> dict[str, Any]:
    """Read one metadata object, selecting an exact release from list APIs."""

    request = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "codex-dependabot-review/1"},
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        value = json.loads(response.read().decode("utf-8"))
    if release_version is not None:
        matches = [
            item for item in value
            if isinstance(item, dict) and item.get("version") == release_version
        ] if isinstance(value, list) else []
        if len(matches) != 1:
            raise WorkflowError(f"registry must list exactly one release {release_version}")
        value = matches[0]
    if not isinstance(value, dict):
        raise WorkflowError(f"registry returned non-object JSON for {url}")
    return value


def android_gradle_plugin_registry_evidence(target: str) -> dict[str, Any]:
    """Read the exact Android application plugin release from Google Maven.

    The plugin ID resolves to com.android.tools.build:gradle. Require those
    coordinates in bounded official POM data; other Gradle plugins keep their
    existing unsupported result instead of guessing a registry or coordinate.
    """
    version = target.removeprefix("v")
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise WorkflowError("Android Gradle target must name a stable exact release")
    url = (
        "https://dl.google.com/dl/android/maven2/com/android/tools/build/gradle/"
        f"{version}/gradle-{version}.pom"
    )
    request = urllib.request.Request(url, headers={
        "Accept": "application/xml", "User-Agent": "codex-dependabot-review/1",
    })
    with urllib.request.urlopen(request, timeout=20) as response:
        data = response.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024 or b"<!DOCTYPE" in data.upper():
        raise WorkflowError("Android Gradle POM is oversized or declares a document type")
    root = ET.fromstring(data.decode("utf-8"))
    namespace = {"m": "http://maven.apache.org/POM/4.0.0"}
    expected = {"groupId": "com.android.tools.build", "artifactId": "gradle", "version": version}
    if root.tag != "{http://maven.apache.org/POM/4.0.0}project" or any(
        len(root.findall(f"m:{name}", namespace)) != 1
        or root.findtext(f"m:{name}", namespaces=namespace) != value
        for name, value in expected.items()
    ):
        raise WorkflowError("Android Gradle POM does not identify the exact requested coordinates")
    return {
        "status": "ok", "source": "dl.google.com", "version": version,
        "group_id": expected["groupId"], "artifact_id": "gradle", "pom_url": url,
        "dependencies": bounded_json([{
            name: item.findtext(f"m:{name}", namespaces=namespace)
            for name in ("groupId", "artifactId", "version", "scope")
        } for item in root.findall("m:dependencies/m:dependency", namespace)]),
    }


def alert_registry_evidence(update: dict[str, Any]) -> dict[str, Any]:
    """Read remediation metadata for a standalone security alert without a candidate PR."""
    package = update.get("package")
    target = update.get("target_version")
    ecosystem = str(update.get("ecosystem") or "").lower()
    if not package or not target:
        return {"status": "unavailable", "reason": "no_concrete_target_version"}
    try:
        if ecosystem.lower() in {"npm", "npm_and_yarn"}:
            encoded_package = urllib.parse.quote(str(package), safe="")
            encoded_target = urllib.parse.quote(str(target).removeprefix("v"), safe="")
            raw = fetch_url_json(f"https://registry.npmjs.org/{encoded_package}/{encoded_target}")
            return {
                "status": "ok",
                "source": "registry.npmjs.org",
                "version": raw.get("version"),
                "engines": bounded_json(raw.get("engines")),
                "peer_dependencies": bounded_json(raw.get("peerDependencies")),
                "deprecated": raw.get("deprecated"),
                "package_type": raw.get("type"),
                "exports": bounded_json(raw.get("exports")),
                "repository": bounded_json(raw.get("repository")),
                "homepage": raw.get("homepage"),
            }
        if ecosystem.lower() in {"pip", "pipenv", "python"}:
            encoded_package = urllib.parse.quote(str(package), safe="")
            encoded_target = urllib.parse.quote(str(target), safe="")
            raw = fetch_url_json(f"https://pypi.org/pypi/{encoded_package}/{encoded_target}/json")
            info = as_object(raw.get("info"))
            return {
                "status": "ok",
                "source": "pypi.org",
                "version": info.get("version"),
                "requires_python": info.get("requires_python"),
                "requires_dist": bounded_json(info.get("requires_dist")),
                "yanked": info.get("yanked"),
                "project_urls": bounded_json(info.get("project_urls")),
                "home_page": info.get("home_page"),
            }
        if ecosystem == "github-actions" and "/" in str(package):
            action_repo = "/".join(str(package).strip("/").split("/")[:2])
            target_ref = str(target)
            if re.fullmatch(r"\d+(?:\.\d+)*", target_ref):
                target_ref = f"v{target_ref}"
            completed = run_command(
                [
                    "gh",
                    "api",
                    f"repos/{action_repo}/commits/{target_ref}",
                    "--jq",
                    (
                        "{sha:.sha,html_url:.html_url,committed_at:.commit.committer.date,"
                        "verified:.commit.verification.verified}"
                    ),
                ]
            )
            if completed.returncode != 0:
                return {"status": "blocked", "source": "api.github.com", "error": compact_error(completed)}
            return {"status": "ok", "source": "api.github.com", **json.loads(completed.stdout or "{}")}
        if ecosystem == "gradle" and package == "com.android.application":
            return android_gradle_plugin_registry_evidence(str(target))
        if ecosystem == "gradle" and package == "gradle-wrapper":
            target_version = str(target).removeprefix("v")
            raw = fetch_url_json(
                "https://services.gradle.org/versions/all", release_version=target_version,
            )
            if (
                raw.get("released") is not True
                or raw.get("final") is not True
                or raw.get("snapshot") is not False
                or raw.get("broken") is not False
            ):
                raise WorkflowError("Gradle target is not an available stable release")
            expected_url = f"https://services.gradle.org/distributions/gradle-{target_version}-bin.zip"
            if raw.get("downloadUrl") != expected_url or any(
                not re.fullmatch(r"[0-9a-fA-F]{64}", str(raw.get(name) or ""))
                for name in ("checksum", "wrapperChecksum")
            ):
                raise WorkflowError("Gradle release distribution or checksum metadata is incomplete")
            return {
                "status": "ok", "source": "services.gradle.org", "version": target_version,
                "distribution_url": expected_url, "distribution_sha256": raw["checksum"],
                "wrapper_sha256": raw["wrapperChecksum"],
            }
    except (OSError, ValueError, ET.ParseError, json.JSONDecodeError, urllib.error.URLError, WorkflowError) as exc:
        return {"status": "blocked", "error": f"alert_registry_evidence {package}@{target}: {exc}"[:360]}
    return {"status": "unavailable", "reason": f"unsupported_ecosystem:{ecosystem or 'unknown'}"}


class _DependencySourceError(WorkflowError):
    """Keep source-read failures distinct from dependency compatibility decisions."""

    def __init__(self, message: str, details: dict[str, Any]) -> None:
        super().__init__(message)
        self.details = details


class _DependencyFileReader:
    """Read an immutable dependency tree, or explicitly requested local files.

    A missing commit object is fetched by its exact ID without changing refs, HEAD,
    index or working files. Git objects are the only persistent output, owned
    and eventually pruned by Git. No failed commit read falls back to local data.
    """

    def __init__(self, checkout: pathlib.Path, paths: set[str], commit: str | None) -> None:
        self.checkout = checkout.absolute() if commit is not None else checkout.resolve()
        self.commit = commit
        self.git = shutil.which("git") or "git"
        self.entries: dict[str, tuple[str, str, int]] = {}
        self.loaded_paths: set[str] = set()
        self.blobs: dict[str, bytes] = {}
        if commit is None:
            return
        if not re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", commit):
            raise _DependencySourceError("Dependency source must be an exact commit ID", {"commit": commit})
        present = self._git(["rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}"], allowed=(0, 1))
        if present.returncode == 1:
            self._git(["fetch", "--no-tags", "--no-write-fetch-head", "origin", commit])
            present = self._git(["rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}"])
        if present.stdout.decode("ascii").strip().lower() != commit.lower():
            raise _DependencySourceError("Git returned a different dependency commit", {"commit": commit})
        self.load_paths(paths)

    def _git(self, arguments: list[str], *, allowed: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[bytes]:
        command = [self.git, *arguments]
        try:
            result = subprocess.run(command, cwd=self.checkout, capture_output=True, check=False, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise self._command_error(command, None, getattr(exc, "stdout", None), getattr(exc, "stderr", None), str(exc)) from exc
        if result.returncode not in allowed:
            raise self._command_error(command, result.returncode, result.stdout, result.stderr, "Git source read failed")
        return result

    def _command_error(
        self, command: list[str], exit_code: int | None,
        stdout: bytes | str | None, stderr: bytes | str | None, message: str,
    ) -> _DependencySourceError:
        def output(value: bytes | str | None) -> str:
            return (value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value) or "<absent>"

        details = sanitize_for_output({
            "operation": "read_dependency_commit_files", "checkout": str(self.checkout), "commit": self.commit,
            "command": command, "exit_code": exit_code,
            "stdout": output(stdout), "stderr": output(stderr), "cause": message,
        }, retain_diagnostics=True)
        return _DependencySourceError(str(details["cause"]), details)

    def load_paths(self, paths: set[str]) -> None:
        """Load the requested tree entries in batches that fit Windows' command line."""
        selected = {self._relative(self.path(path)) for path in paths}
        selected.update(str(pathlib.PurePosixPath(path).with_name("gradle-wrapper.jar"))
                        for path in paths if pathlib.PurePosixPath(path).name == "gradle-wrapper.properties")
        selected.difference_update(self.loaded_paths)
        remaining = sorted(selected, reverse=True)
        while remaining:
            batch: list[str] = []
            length = 0
            while remaining and (not batch or length + len(remaining[-1]) < 8000):
                path = remaining.pop()
                batch.append(path)
                length += len(path) + 1
            result = self._git(["--literal-pathspecs", "ls-tree", "-r", "-z", "-l", str(self.commit), "--", *batch])
            for record in result.stdout.split(b"\0"):
                if not record:
                    continue
                metadata, raw_path = record.split(b"\t", 1)
                mode, kind, oid, size = metadata.decode("ascii").split()
                relative = raw_path.decode("utf-8")
                if relative in selected:
                    self.entries[relative] = (mode if kind == "blob" else kind, oid, int(size) if size != "-" else 0)
        self.loaded_paths.update(selected)

    def path(self, relative: str) -> pathlib.Path:
        portable = relative.replace("\\", "/")
        pure = pathlib.PurePosixPath(portable)
        if not portable or pure.is_absolute() or pathlib.PureWindowsPath(portable).drive or ".." in pure.parts or "\0" in portable:
            raise _DependencySourceError("path_outside_checkout", {"file": relative})
        path = self.checkout.joinpath(*pure.parts)
        if self.commit is None:
            path = path.resolve()
            if not path.is_relative_to(self.checkout):
                raise _DependencySourceError("path_outside_checkout", {"file": relative})
        return path

    def _relative(self, path: pathlib.Path) -> str:
        return path.relative_to(self.checkout).as_posix()

    def is_file(self, path: pathlib.Path) -> bool:
        if self.commit is None:
            return path.is_file()
        entry = self.entries.get(self._relative(path))
        if entry and entry[0] not in {"100644", "100755"}:
            raise _DependencySourceError("Committed dependency source is not a regular file", {"file": self._relative(path), "mode": entry[0]})
        return entry is not None

    def read_bytes(self, path: pathlib.Path, *, size_limit: int | None = None) -> bytes:
        if self.commit is None:
            size = path.stat().st_size
            if size_limit is not None and size > size_limit:
                raise WorkflowError("wrapper JAR exceeds the evidence size bound")
            return path.read_bytes()
        if not self.is_file(path):
            raise _DependencySourceError("file_missing_from_dependency_commit", {"file": self._relative(path)})
        _, oid, size = self.entries[self._relative(path)]
        if size_limit is not None and size > size_limit:
            raise WorkflowError("wrapper JAR exceeds the evidence size bound")
        if oid not in self.blobs:
            self.blobs[oid] = self._git(["cat-file", "blob", oid]).stdout
        return self.blobs[oid]

    def read_text(self, path: pathlib.Path) -> str:
        # Match Path.read_text's universal-newline behavior for committed blobs too.
        return self.read_bytes(path).decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")


def _dependency_read_error(path: str, exc: Exception) -> dict[str, Any]:
    return {"file": path, "error": str(exc)[:300], **(exc.details if isinstance(exc, _DependencySourceError) else {})}


def package_json_evidence(path: pathlib.Path, package: str | None, reader: _DependencyFileReader | None = None,
                          *, workspace_locks: bool = False) -> dict[str, Any]:
    """Read the manifest and identify lockfiles owned by this project at the selected commit."""
    raw = json.loads(reader.read_text(path) if reader else path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise WorkflowError("package.json must be an object")
    pins: set[DependencyPin] = {
        ("npm", "package", name, section, version)
        for section in NPM_SECTIONS for name, version in as_object(raw.get(section)).items()
        if isinstance(version, str)
    }
    node = as_object(raw.get("engines")).get("node")
    if isinstance(node, str):
        pins.add(("runtime", "runtime", "node", "engines.node", node))
    if package is None:
        return {"declarations": pins}
    result = {"file": str(path), "project_engines": raw.get("engines"), "package_manager": raw.get("packageManager")}
    if workspace_locks and reader is not None:
        member = pathlib.PurePosixPath(reader._relative(path)).parent
        roots = (member, *member.parents)
        names = (*NPM_LOCKFILES, "package.json", "pnpm-workspace.yaml")
        reader.load_paths({str(root / name) for root in roots for name in names})
        owned_locks: list[str] = []
        for root in roots:
            present = [name for name in NPM_LOCKFILES if reader.is_file(reader.path(str(root / name)))]
            if root == member:
                owned_locks.extend(str(root / name) for name in present)
                continue
            # An ancestor must explicitly include the member in this manager's workspace.
            project = str(root / "package.json")
            for config, locks in WORKSPACE_LOCKFILES.items():
                declaration = str(root / config)
                matching = [name for name in present if name in locks]
                if not matching or not reader.is_file(reader.path(declaration)):
                    continue
                texts = {project: "{}", declaration: reader.read_text(reader.path(declaration))}
                members, excluded = _workspace_patterns("npm", project, texts)
                if _workspace_member(root, member, members, excluded):
                    owned_locks.extend(str(root / name) for name in matching)
        result["resolution_lockfiles"] = owned_locks
    for section in NPM_SECTIONS:
        if package in as_object(raw.get(section)):
            result["declared"] = {"section": section, "constraint": raw[section][package]}
            break
    return result


def package_lock_evidence(path: pathlib.Path, package: str | None, reader: _DependencyFileReader | None = None,
                          *, workspace_member: str | None = None) -> dict[str, Any]:
    text = reader.read_text(path) if reader else path.read_text(encoding="utf-8")
    matches: list[dict[str, Any]] = []
    pins: set[DependencyPin] = set()
    if path.name.lower() == "pnpm-lock.yaml":
        documents = list(yaml.load_all(text, Loader=yaml.BaseLoader))
        if len(documents) not in {1, 2}:
            raise WorkflowError("unsupported number of pnpm lockfile documents")
        # pnpm can put the tools it installs in a boot document before the
        # project graph. Both can resolve the same package to different versions.
        inventory_complete = True
        for index, doc in enumerate(documents):
            if not isinstance(doc, dict) or str(doc.get("lockfileVersion")).split(".")[0] != "9":
                raise WorkflowError("unsupported pnpm lockfile version")
            prefix = "boot." if index < len(documents) - 1 else ""
            for importer, settings in as_object(doc.get("importers")).items():
                for section in NPM_SECTIONS:
                    for name, item in as_object(as_object(settings).get(section)).items():
                        version = as_object(item).get("version")
                        if not isinstance(version, str):
                            raise WorkflowError(f"unsupported pnpm resolution for {name}")
                        field = f"{prefix}importers.{importer}.{section}"
                        pins.add(("npm", "package", name, field + ".version", version.split("(", 1)[0]))
                        specifier = as_object(item).get("specifier")
                        if isinstance(specifier, str):
                            pins.add(("npm", "package", name, field + ".specifier", specifier))
            if "packages" in doc and not isinstance(doc["packages"], dict):
                raise WorkflowError("unsupported pnpm packages table")
            if not isinstance(doc.get("importers"), dict) and not isinstance(doc.get("packages"), dict):
                raise WorkflowError("missing pnpm dependency graph")
            inventory_complete = inventory_complete and isinstance(doc.get("packages"), dict)
            for locator in as_object(doc.get("packages")):
                name, sep, version = locator.partition("(")[0].rpartition("@")
                if not sep or not name or not version:
                    raise WorkflowError(f"unsupported pnpm package locator {locator}")
                pins.add(("npm", "package", name, prefix + "packages", version))
                if package and name.lower() == package.lower():
                    matches.append({"location": prefix + "packages." + locator, "version": version})
        if package is None:
            return {"declarations": pins}
        if workspace_member is not None:
            inventory_complete = inventory_complete and isinstance(as_object(documents[-1].get("importers")).get(workspace_member), dict)
        return {"file": str(path), "matches": matches[:25], "matches_truncated": max(0, len(matches) - 25),
                "resolved_versions": sorted({item["version"] for item in matches}), "inventory_complete": inventory_complete}
    raw = json.loads(text)
    if not isinstance(raw, dict):
        raise WorkflowError("npm lockfile must be an object")
    packages = raw.get("packages")
    lock_version = raw.get("lockfileVersion")
    inventory_complete = ((lock_version == 1 and isinstance(raw.get("dependencies"), dict))
                          or (lock_version in (2, 3) and isinstance(packages, dict)))
    if workspace_member is not None:
        inventory_complete = lock_version in (2, 3) and isinstance(as_object(packages).get(workspace_member), dict)
    if isinstance(packages, dict):
        for location, item in packages.items():
            if not isinstance(item, dict):
                inventory_complete = False
                continue
            name = item.get("name") or location.rpartition("node_modules/")[2]
            version = item.get("version")
            if "node_modules/" in location and isinstance(version, str):
                pins.add(("npm", "package", name, f"packages.{location}", version))
            elif "node_modules/" not in location and package is None:
                for section in NPM_SECTIONS:
                    for dep, constraint in as_object(item.get(section)).items():
                        if isinstance(constraint, str):
                            pins.add(("npm", "package", dep, f"packages[{location!r}].{section}", constraint))
            if package and (str(name).lower() == package.lower() or location.endswith(f"node_modules/{package}")):
                matches.append({"location": location, "version": version, "resolved": item.get("resolved"), "engines": item.get("engines")})
    elif not isinstance(raw.get("dependencies"), dict):
        raise WorkflowError("unsupported npm lockfile structure")
    # npm v1 nests resolutions. v2 also writes a compatibility copy beside packages.
    pending = [(name, item, "dependencies") for name, item in as_object(raw.get("dependencies")).items()]
    while pending:
        name, item, field = pending.pop()
        if not isinstance(item, dict):
            inventory_complete = False
            continue
        version = item.get("version")
        if not isinstance(packages, dict):
            children = item.get("dependencies", {})
            if not isinstance(version, str) or not isinstance(children, dict):
                inventory_complete = False
            if isinstance(version, str):
                pins.add(("npm", "package", name, field, version))
                if version.startswith("npm:"):
                    alias_target, separator, pinned = version[4:].rpartition("@")
                    if not separator or not alias_target or not pinned:
                        inventory_complete = False
                    elif package and alias_target.lower() == package.lower():
                        matches.append({"location": field + "." + name, "version": pinned, "resolved": item.get("resolved")})
            pending.extend((child, info, f"{field}.{name}.dependencies") for child, info in as_object(children).items())
        if package == name:
            matches.append({"location": field, "version": version, "resolved": item.get("resolved")})
    if package is None:
        return {"declarations": pins}
    return {"file": str(path), "matches": matches[:25], "matches_truncated": max(0, len(matches) - 25),
            "resolved_versions": sorted({item["version"] for item in matches if isinstance(item["version"], str)}),
            "inventory_complete": inventory_complete,
            "incomplete_versions": any(not isinstance(item["version"], str) for item in matches)}


def python_lock_evidence(path: pathlib.Path, package: str | None, reader: _DependencyFileReader | None = None) -> dict[str, Any]:
    raw = tomllib.loads(reader.read_text(path) if reader else path.read_text(encoding="utf-8"))
    packages = raw.get("package")
    if not isinstance(packages, list):
        raise WorkflowError("unsupported package list in Python lockfile")
    if package is None:
        return {"declarations": {("pip", "package", canonicalize_name(item["name"]), "package", item["version"])
                for item in packages if isinstance(item, dict) and item.get("name") and isinstance(item.get("version"), str)}}
    matches = [
        {"name": item["name"], "version": item.get("version"), "source": bounded_json(item.get("source")),
         "dependencies": bounded_json(item.get("dependencies"))}
        for item in packages if isinstance(item, dict) and canonicalize_name(str(item.get("name") or "")) == canonicalize_name(package)
    ]
    return {"file": str(path), "matches": matches[:25], "matches_truncated": max(0, len(matches) - 25),
            "resolved_versions": sorted({item["version"] for item in matches if isinstance(item["version"], str)}),
            "inventory_complete": all(isinstance(p, dict) and isinstance(p.get("name"), str) and
                                      isinstance(p.get("version"), str) for p in packages),
            "incomplete_versions": any(not isinstance(item["version"], str) for item in matches)}


def requirements_evidence(path: pathlib.Path, package: str | None, reader: _DependencyFileReader | None = None) -> dict[str, Any]:
    matches = []
    pins: set[DependencyPin] = set()
    text = reader.read_text(path) if reader else path.read_text(encoding="utf-8")
    for number, line in enumerate(text.splitlines(), start=1):
        candidate = line.split(" #", 1)[0].strip()
        if not candidate or candidate.startswith("#"):
            continue
        if package is None:
            # Includes, hashes and installer switches are not PEP 508 requirements.
            # An unsupported change must remain visible to the reviewer.
            requirement = Requirement(candidate)
            name = canonicalize_name(requirement.name)
            field = "requirement" + (f"; {requirement.marker}" if requirement.marker else "")
            pins.add(("pip", "package", name, field, requirement.url or str(requirement.specifier) or "*"))
        elif canonicalize_name(re.split(r"[\s\[<>=!~;@]", candidate, maxsplit=1)[0]) == canonicalize_name(package):
            matches.append({"line": number, "declaration": candidate[:500]})
    return {"declarations": pins} if package is None else {"file": str(path), "matches": matches}


def pyproject_evidence(path: pathlib.Path, package: str | None, reader: _DependencyFileReader | None = None) -> dict[str, Any]:
    raw = tomllib.loads(reader.read_text(path) if reader else path.read_text(encoding="utf-8"))
    wanted = canonicalize_name(package) if package else None
    matches: list[dict[str, Any]] = []
    pins: set[DependencyPin] = set()

    def record(section: str, value: Any) -> None:
        if isinstance(value, dict):
            for key, constraint in value.items():
                name = canonicalize_name(str(key))
                if wanted == name:
                    matches.append({"section": section, "constraint": bounded_json(constraint)})
                if wanted is None:
                    version = constraint if isinstance(constraint, str) else as_object(constraint).get("version")
                    if not isinstance(version, str):
                        raise WorkflowError(f"unsupported version declaration in {section}.{key}")
                    if name == "python" and section == "tool.poetry.dependencies":
                        pins.add(("runtime", "runtime", name, section + ".python", version))
                    else:
                        pins.add(("pip", "package", name, section, version))
        elif isinstance(value, list):
            for declaration in value:
                if isinstance(declaration, dict) and "include-group" in declaration:
                    continue
                requirement = Requirement(str(declaration))
                name = canonicalize_name(requirement.name)
                if wanted == name:
                    matches.append({"section": section, "declaration": str(declaration)[:500]})
                if wanted is None:
                    field = section + (f"; {requirement.marker}" if requirement.marker else "")
                    pins.add(("pip", "package", name, field, requirement.url or str(requirement.specifier) or "*"))

    project = as_object(raw.get("project"))
    runtime = project.get("requires-python")
    if isinstance(runtime, str):
        pins.add(("runtime", "runtime", "python", "project.requires-python", runtime))
    record("project.dependencies", project.get("dependencies"))
    for group, declarations in as_object(project.get("optional-dependencies")).items():
        record(f"project.optional-dependencies.{group}", declarations)
    for group, declarations in as_object(raw.get("dependency-groups")).items():
        record(f"dependency-groups.{group}", declarations)
    poetry = as_object(as_object(raw.get("tool")).get("poetry"))
    record("tool.poetry.dependencies", poetry.get("dependencies"))
    for group, settings in as_object(poetry.get("group")).items():
        record(f"tool.poetry.group.{group}.dependencies", as_object(settings).get("dependencies"))
    if package is None:
        return {"declarations": pins}
    return {"file": str(path), "project_requires_python": runtime, "matches": matches}


def github_actions_tree_evidence(
    checkout: pathlib.Path,
    package: str | None,
    relative_paths: set[str],
    reader: _DependencyFileReader | None = None,
) -> dict[str, Any]:
    reader = reader or _DependencyFileReader(checkout, relative_paths, None)
    pins: set[DependencyPin] = set()
    references: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for relative in sorted(relative_paths):
        if not relative.startswith(".github/workflows/"):
            continue
        try:
            path = reader.path(relative)
            if not reader.is_file(path):
                continue
            # BaseLoader keeps an unquoted Python 3.10 as "3.10", not 3.1.
            loader = yaml.BaseLoader(reader.read_text(path))
            try:
                root = loader.get_single_node()
                doc = loader.construct_object(root, deep=True) if root else None
                # Each constructed step retains the location of its actual uses key.
                lines = {id(value): key.start_mark.line + 1
                         for node, value in loader.constructed_objects.items()
                         if isinstance(node, yaml.MappingNode)
                         for key, _ in node.value if key.value == "uses"} if package else {}
            finally:
                loader.dispose()
            if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), dict):
                raise WorkflowError("workflow has no jobs mapping")
            for job_name, job in doc["jobs"].items():
                if not isinstance(job, dict):
                    raise WorkflowError(f"unsupported workflow job {job_name}")
                entries = [job] if "uses" in job else job.get("steps", [])
                occurrences: dict[str, int] = defaultdict(int)
                for step in entries:
                    if not isinstance(step, dict) or not isinstance(step.get("uses"), str):
                        continue
                    action, separator, ref = step["uses"].rpartition("@")
                    if not separator:
                        continue  # A local composite action has no remote version.
                    occurrences[action] += 1
                    selector = step.get("id") or f"{action}#{occurrences[action]}"
                    field = f"jobs.{job_name}" if step is job else f"jobs.{job_name}.steps[{selector}]"
                    pins.add(("github-actions", "action", action, field + ".uses", ref))
                    if package and (action.lower() == package.lower() or action.lower().startswith(package.lower() + "/")):
                        references.append({"file": relative, "line": lines[id(step)], "source": action, "ref": ref})
                    runtime = {"actions/setup-python": "python", "actions/setup-node": "node"}.get(action.lower())
                    if runtime:
                        input_name = runtime + "-version"
                        setting = as_object(step.get("with")).get(input_name)
                        if isinstance(setting, str):
                            pins.add(("runtime", "runtime", runtime, field + ".with." + input_name, setting))
        except (OSError, ValueError, yaml.YAMLError, WorkflowError) as exc:
            errors.append(_dependency_read_error(relative, exc))
    if package is None:
        return {"declarations": pins, "errors": errors}
    return {"status": "ok" if references and not errors else ("blocked" if errors else "unavailable"),
            "sources": references, "errors": errors}


def gradle_wrapper_tree_evidence(
    checkout: pathlib.Path,
    relative_paths: set[str],
    reader: _DependencyFileReader | None = None,
) -> dict[str, Any]:
    """Collect wrapper context from the selected source, without accepting it.

    Wrapper updates have distribution and bootstrap references rather than a
    Maven dependency graph. Accept canonical Gradle-generated fields only;
    ambiguous properties, missing pins, and checkout escapes remain blocking.
    """

    reader = reader or _DependencyFileReader(checkout, relative_paths, None)
    sources: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for relative in sorted(relative_paths):
        if pathlib.PurePosixPath(relative).name != "gradle-wrapper.properties":
            continue
        try:
            path = reader.path(relative)
            text = reader.read_text(path)
            for line in text.splitlines():
                if not line.strip() or line.lstrip().startswith(("#", "!")):
                    continue
                if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*[ \t]*=[^\r\n]*", line) or line.endswith("\\"):
                    raise WorkflowError("wrapper properties must use canonical unambiguous fields")
            urls = re.findall(r"(?m)^distributionUrl[ \t]*=[ \t]*(\S+)[ \t]*$", text)
            pins = re.findall(r"(?m)^distributionSha256Sum[ \t]*=[ \t]*(\S+)[ \t]*$", text)
            if len(urls) != 1 or len(pins) != 1 or not re.fullmatch(r"[0-9a-fA-F]{64}", pins[0]):
                raise WorkflowError("wrapper requires one distribution URL and one SHA-256 pin")
            url = urls[0].replace("\\:", ":")
            parsed = urllib.parse.urlsplit(url)
            match = re.fullmatch(
                r"/distributions/gradle-(?P<version>\d+(?:\.\d+){1,2}(?:-[0-9A-Za-z.-]+)?)-(?:bin|all)\.zip",
                parsed.path,
            )
            if (
                parsed.scheme != "https" or parsed.netloc != "services.gradle.org"
                or parsed.query or parsed.fragment or not match
            ):
                raise WorkflowError("wrapper distribution must name an exact official Gradle release")
            jar = reader.path(str(pathlib.PurePosixPath(relative).with_name("gradle-wrapper.jar")))
            sources.append({
                "file": relative, "distribution_url": url, "version": match.group("version"),
                "distribution_sha256": pins[0],
                "wrapper_sha256": hashlib.sha256(reader.read_bytes(jar, size_limit=5 * 1024 * 1024)).hexdigest(),
            })
        except (OSError, ValueError, WorkflowError) as exc:
            errors.append(_dependency_read_error(relative, exc))
    return {
        "status": "ok" if sources and not errors else ("blocked" if errors else "unavailable"),
        "sources": sources, "errors": errors,
    }


def android_gradle_plugin_tree_evidence(
    checkout: pathlib.Path, relative_paths: set[str], reader: _DependencyFileReader,
) -> dict[str, Any]:
    """Collect literal Kotlin plugin context without evaluating Gradle code.

    Dynamic declarations and ambiguous multiline syntax remain unavailable;
    candidate build checks still own actual Gradle and Android compatibility.
    """
    sources: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    declaration = re.compile(
        r'''(?m)^\s*id\(\s*["']com\.android\.application["']\s*\)'''
        r'''\s+version\s+["'](?P<version>\d+\.\d+\.\d+)["']'''
        r'''(?:[ \t]+apply[ \t]+(?:true|false))?[ \t]*$'''
    )
    for relative in sorted(relative_paths):
        if pathlib.PurePosixPath(relative).name != "build.gradle.kts":
            continue
        try:
            path = reader.path(relative)
            if not reader.is_file(path):
                continue
            text = reader.read_text(path)
            if "com.android.application" not in text:
                continue
            if any(marker in text for marker in ("/*", "*/", '\"\"\"')):
                raise WorkflowError("Android Gradle plugin context has unsupported multiline syntax")
            matches = list(declaration.finditer(text))
            if len(matches) > 1:
                raise WorkflowError("Android Gradle plugin context has duplicate declarations")
            if matches:
                sources.append({
                    "file": relative, "plugin": "com.android.application",
                    "version": matches[0].group("version"),
                })
        except (OSError, ValueError, WorkflowError) as exc:
            errors.append(_dependency_read_error(relative, exc))
    if len(sources) > 1:
        errors.append({"file": str(checkout), "error": "Android Gradle plugin declaration is ambiguous"})
    return {
        "status": "ok" if sources and not errors else ("blocked" if errors else "unavailable"),
        "sources": sources, "errors": errors,
    }


def dependency_resolution_evidence(
    checkout: pathlib.Path,
    update: dict[str, Any],
    changed_files: list[dict[str, Any]],
    alerts: list[dict[str, Any]],
    commit: str | None = None,
    *, reader: _DependencyFileReader | None = None, require_fix: bool = False,
    github_update: dict[str, Any] | None = None, reviewed_heads: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Collect facts from the selected commit or explicit local context.

    This is source evidence for the existing review and release/local flow,
    never permission to merge or a substitute for candidate checks.
    """
    package = update.get("package")
    if not package:
        return {"status": "unavailable", "reason": "missing_dependency_name", "sources": []}
    relative_paths = {
        str(item.get("path") or "")
        for item in changed_files
        if str(item.get("path") or "")
    }
    relative_paths.update(
        str(item.get("manifest_path") or "")
        for item in alerts
        if item.get("manifest_path")
    )
    ecosystem = str(update.get("ecosystem") or "").lower()
    if require_fix:
        # Only the lock belonging to this advisory can establish a fix. A
        # similarly named dependency in an unrelated project proves nothing.
        if not commit or len(alerts) != 1 or not alerts[0].get("manifest_path"):
            return {"status": "unavailable", "reason": "missing_release_or_alert_manifest", "sources": []}
        manifest = pathlib.PurePosixPath(alerts[0]["manifest_path"])
        link = as_object(github_update)
        signed_head = link.get("head")
        if (link.get("verified") is True and isinstance(link.get("pr"), int)
                and isinstance(signed_head, str) and signed_head in reviewed_heads):
            try:
                reader = reader or _DependencyFileReader(checkout, set(), commit)
                # Prove inclusion as well as content identity. A rollback can
                # contain the PR in its ancestry while restoring the old lock.
                # The one producer-owned check summary is written after Build.
                included = reader._git(["merge-base", "--is-ancestor", signed_head, commit], allowed=(0, 1))
                if included.returncode == 0 and reader._git([
                    "diff", "--quiet", "--no-ext-diff", "--ignore-submodules=none", signed_head, commit,
                    "--", ".", f":(top,exclude,literal){REPOSITORY_CHECK_SUMMARY_PATH}",
                ], allowed=(0, 1)).returncode == 0:
                    return {"status": "ok", "source": "github_dependabot_security_update", "commit": commit,
                            "reviewed_head": signed_head, "pr": link["pr"], "manifest": str(manifest)}
            except (OSError, ValueError, WorkflowError):
                # A failed proof cannot authorize the release. The package
                # manager can independently establish the answer at this commit.
                pass
        locks: tuple[str, ...]
        if ecosystem in {"npm", "npm_and_yarn"}:
            locks = NPM_LOCKFILES
            manifests = {"package.json", *locks}
        elif ecosystem in {"pip", "pypi", "python"}:
            locks = ("uv.lock", "poetry.lock")
            manifests = {"pyproject.toml", "requirements.txt", *locks}
        else:
            return {"status": "unavailable", "reason": "resolved_package_manager_evidence_required",
                    "commit": commit, "manifest": str(manifest), "sources": []}
        if manifest.name not in manifests:
            return {"status": "unavailable", "reason": "unrecognized_alert_manifest",
                    "commit": commit, "manifest": str(manifest), "sources": []}
        relative_paths = ({str(manifest)} if manifest.name in locks
                          else {str(manifest.parent / name) for name in locks})
    else:
        relative_paths.update(("package.json", "package-lock.json", "pyproject.toml",
                               "uv.lock", "poetry.lock", "requirements.txt"))
    try:
        if reader is None:
            reader = _DependencyFileReader(checkout, relative_paths, commit)
        else:
            reader.load_paths(relative_paths)
        if require_fix and manifest.name == "package.json":
            reader.load_paths({str(manifest)})
            project_locks = package_json_evidence(reader.path(str(manifest)), str(package), reader, workspace_locks=True)
            relative_paths = set(project_locks["resolution_lockfiles"])
    except (OSError, ValueError, WorkflowError) as exc:
        return {
            "status": "unavailable", "reason": "dependency_source_unavailable", "commit": commit,
            "sources": [], "errors": [_dependency_read_error(str(checkout), exc)],
        }
    if str(update.get("ecosystem") or "").lower() == "github-actions":
        result = github_actions_tree_evidence(checkout, str(package), relative_paths, reader)
        return {**result, **({"commit": commit} if commit is not None else {})}
    if str(update.get("ecosystem") or "").lower() == "gradle" and package == "gradle-wrapper":
        result = gradle_wrapper_tree_evidence(checkout, relative_paths, reader)
        return {**result, **({"commit": commit} if commit is not None else {})}
    if str(update.get("ecosystem") or "").lower() == "gradle" and package == "com.android.application":
        result = android_gradle_plugin_tree_evidence(checkout, relative_paths, reader)
        return {**result, **({"commit": commit} if commit is not None else {})}
    sources: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for relative in sorted(relative_paths):
        try:
            path = reader.path(relative)
            if not reader.is_file(path):
                continue
            lower = path.name.lower()
            if lower == "package.json":
                sources.append(package_json_evidence(path, str(package), reader))
            elif lower in NPM_LOCKFILES:
                lock_root = pathlib.PurePosixPath(relative).parent
                member_path = (manifest.parent.relative_to(lock_root).as_posix()
                               if require_fix and manifest.parent != lock_root else None)
                sources.append(package_lock_evidence(path, str(package), reader, workspace_member=member_path))
            elif lower == "pyproject.toml":
                sources.append(pyproject_evidence(path, str(package), reader))
            elif lower in {"uv.lock", "poetry.lock"}:
                sources.append(python_lock_evidence(path, str(package), reader))
            elif "requirements" in lower and path.suffix.lower() in {"", ".in", ".txt"}:
                sources.append(requirements_evidence(path, str(package), reader))
        except (OSError, ValueError, TypeError, KeyError, yaml.YAMLError, WorkflowError) as exc:
            errors.append(_dependency_read_error(relative, exc))
    if require_fix:
        observation = {"commit": commit, "manifest": str(manifest), "sources": sources, "errors": errors,
                       "source": "package_manager_lock"}
        if (errors or len(sources) != 1 or sources[0].get("incomplete_versions")
                or sources[0].get("inventory_complete") is not True):
            return {**observation, "status": "unavailable", "reason": "missing_ambiguous_or_incomplete_resolution"}
        versions = sources[0]["resolved_versions"]
        affected = alerts[0].get("vulnerable_version_range")
        if not isinstance(affected, str) or not affected.strip():
            return {**observation, "status": "unavailable", "reason": "missing_advisory_range"}
        try:
            if ecosystem in {"npm", "npm_and_yarn"}:
                comparators = re.sub(r"([<>=]+)\s+", r"\1", affected.replace(",", " "))
                npm_range = NpmSpec(" ".join(comparators.split()))
                vulnerable = [v for v in versions if NpmVersion(v) in npm_range]
            else:
                python_range = SpecifierSet(affected)
                vulnerable = [v for v in versions if python_range.contains(Version(v), prereleases=True)]
        except ValueError as exc:
            return {**observation, "status": "unavailable", "reason": "unreadable_version_or_advisory_range",
                    "detail": str(exc)}
        return {**observation, "status": "blocked" if vulnerable else "ok",
                "reason": "vulnerable_resolution" if vulnerable else "outside_advisory_range",
                "resolved_versions": versions, "vulnerable_versions": vulnerable}
    return {
        "status": "ok" if sources and not errors else ("blocked" if errors else "unavailable"),
        "sources": sources,
        "errors": errors,
        **({"commit": commit} if commit is not None else {}),
    }


def workflow_run_commands(path: pathlib.Path) -> list[dict[str, Any]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    commands: list[dict[str, Any]] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        match = re.match(r"^(?P<indent>\s*)(?:-\s*)?run:\s*(?P<value>.*)$", line)
        if not match:
            index += 1
            continue
        indent = len(match.group("indent"))
        value = match.group("value").strip()
        start = index + 1
        if value in {"|", "|-", "|+", ">", ">-", ">+"}:
            block: list[str] = []
            index += 1
            while index < len(lines):
                candidate = lines[index]
                if candidate.strip() and len(candidate) - len(candidate.lstrip()) <= indent:
                    break
                block.append(candidate.strip())
                index += 1
            value = "\n".join(block).strip()
        else:
            index += 1
        commands.append({"line": start, "command": value[:4000]})
    return commands


def exact_ci_evidence(checkout: pathlib.Path) -> dict[str, Any]:
    """Read tracked workflow commands and declared package scripts without scanning."""

    tracked = run_command(["git", "ls-files", ".github/workflows"], cwd=checkout)
    if tracked.returncode != 0:
        return {"status": "blocked", "error": compact_error(tracked)}
    workflow_files = [
        checkout / line.strip()
        for line in tracked.stdout.splitlines()
        if line.strip() and (checkout / line.strip()).is_file()
    ]
    workflows = []
    errors = []
    for path in workflow_files[:50]:
        try:
            workflows.append(
                {
                    "file": str(path.relative_to(checkout)).replace("\\", "/"),
                    "run": workflow_run_commands(path),
                }
            )
        except OSError as exc:
            errors.append({"file": str(path), "error": str(exc)[:300]})
    package_scripts = []
    package_json = checkout / "package.json"
    if package_json.is_file():
        try:
            raw = json.loads(package_json.read_text(encoding="utf-8"))
            scripts = raw.get("scripts")
            if isinstance(scripts, dict):
                package_scripts = [
                    {"name": str(name), "command": str(command)[:4000]}
                    for name, command in sorted(scripts.items())
                ]
        except (OSError, json.JSONDecodeError) as exc:
            errors.append({"file": str(package_json), "error": str(exc)[:300]})
    return {
        "status": "blocked" if errors else "ok",
        "workflows": workflows,
        "workflow_files_truncated": max(0, len(workflow_files) - len(workflows)),
        "package_scripts": package_scripts,
        "errors": errors,
    }


def queued_repositories(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    repositories = {
        str(item.get("full_name") or "").lower(): item
        for item in snapshot.get("repositories", [])
        if isinstance(item, dict)
    }
    result = []
    for item in snapshot.get("queue", []):
        if not isinstance(item, dict):
            continue
        repo = str(item.get("repo") or "")
        metadata = dict(repositories.get(repo.lower(), {}))
        metadata.update(item)
        result.append(metadata)
    included = {str(item.get("repo", "")).lower() for item in result}
    extra = {str(item.get("repo", "")).lower() for item in snapshot.get("open_dependency_prs", [])}
    extra.update(snapshot.get("dependency_processing", {}))
    for key in sorted(extra - included):
        extra_metadata = repositories.get(key)
        if extra_metadata:
            result.append({**extra_metadata, "repo": extra_metadata["full_name"]})
    return result
