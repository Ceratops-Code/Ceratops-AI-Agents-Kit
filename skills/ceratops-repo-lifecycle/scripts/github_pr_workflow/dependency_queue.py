"""Prepare and finalize one review of dependency alerts and both update bots."""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict
from typing import Any

from github_contract_engine.collectors.local_repository import (
    DEPENDABOT_PATTERNS,
    read_renovate_configuration,
)
from github_contract_engine.collectors.repository import collect_dependency_coverage
from github_contract_engine.github_api import http_json, run_gh_api, run_gh_graphql
from packaging.utils import canonicalize_name

from .dependency_common import (
    RELEASE_BRANCH,
    WorkflowError,
    as_object,
    blocker_scope,
    compact_error,
    default_workspace_root,
    emit_result,
    parse_checkout_overrides,
    parse_pr_identifiers,
    refresh_snapshot,
    resolve_checkout,
    scoped_blocker,
    utc_now,
    write_json,
)
from .dependency_evidence import (
    NPM_LOCKFILES,
    alert_registry_evidence,
    branch_freshness,
    dependency_resolution_evidence,
    exact_ci_evidence,
    fetch_ci_annotations,
    fetch_default_branch_head,
    fetch_pr_batch,
    minimum_patched_version,
    project_pr,
    queued_repositories,
    read_pr_dependency_changes,
)
from .dependency_finalization import finalize

ALERT_UPDATE_QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    nameWithOwner
    vulnerabilityAlert(number: $number) {
      number state vulnerableManifestPath
      securityVulnerability { package { name ecosystem } vulnerableVersionRange }
      dependabotUpdate { error { __typename } pullRequest {
        number headRefName headRefOid isCrossRepository author { __typename login }
        baseRepository { nameWithOwner } headRepository { nameWithOwner }
        commits(first: 100) { totalCount pageInfo { hasNextPage } nodes { commit {
          oid parents(first: 1) { totalCount } authors(first: 2) { totalCount nodes { user { login } } }
          committer { email } signature { state isValid wasSignedByGitHub signer { login } }
        } } }
      } }
    }
  }
}
"""

UPDATE_RISK_ORDER = {
    "same_or_nonsemantic": 0,
    "patch": 1,
    "minor": 2,
    "major": 3,
    "unknown": 4,
}


def aggregate_update_type(updates: list[dict[str, Any]]) -> str:
    """Return the most conservative update type in a grouped PR."""

    return max(
        (str(update.get("update_type") or "unknown") for update in updates),
        key=lambda value: UPDATE_RISK_ORDER.get(value, UPDATE_RISK_ORDER["unknown"]),
        default="unknown",
    )


def aggregate_package_evidence(
    items: list[dict[str, Any]], field: str
) -> dict[str, Any]:
    """Keep grouped package evidence compact without masking member failures."""

    projected = [
        {
            "package": item["update"].get("package"),
            "declarations": [{"file": src["file"], "declaration": src["declaration"]} for src in item["update"].get("sources", [])],
            **item[field],
        }
        for item in items
    ]
    statuses = {str(item.get("status") or "unavailable") for item in projected}
    if statuses == {"ok"}:
        status = "ok"
    elif "blocked" in statuses:
        status = "blocked"
    else:
        status = "unavailable"
    return {"status": status, "items": projected}


def package_failure_message(update: dict[str, Any], evidence: dict[str, Any]) -> str:
    """Return one bounded package-qualified review failure."""

    package = str(update["package"])
    reason = evidence.get("error") or evidence.get("errors") or evidence.get("reason")
    return f"{package}: {reason or 'evidence unavailable'}"[:360]


def wait_for_dependency_rebases(
    details: dict[tuple[str, int], dict[str, Any]],
    whole_queue: bool = False,
    *,
    wait_seconds: float = 180,
    interval_seconds: float = 15,
) -> tuple[dict[tuple[str, int], dict[str, Any]], list[dict[str, Any]]]:
    """Wait before capturing approval evidence, batching only unfinished bot PRs.

    One queue-wide wait budget avoids per-PR sleeps. Immutable comparisons are
    reused while base/head stay unchanged; each network query also has a timeout.
    Expiry permits manual repair but never approval of the stale head. Query
    failures remain review blockers, rather than being called rebase failures.
    """

    pending = {
        key for key, live in details.items()
        if str(live.get("state")).upper() == "OPEN"
        and str(live.get("author")).lower() in {
            "dependabot", "dependabot[bot]", "app/dependabot", "renovate", "renovate[bot]", "app/renovate",
        }
    }
    started = time.monotonic()
    deadline = started + max(0, wait_seconds)
    comparisons: dict[tuple[str, str, str], dict[str, Any]] = {}
    blockers: list[dict[str, Any]] = []
    while pending:
        for key in sorted(pending):
            live = details[key]
            if str(live.get("state")).upper() != "OPEN":
                pending.remove(key)
                continue
            identity = (key[0], str(live.get("base_oid")), str(live.get("head_oid")))
            evidence = comparisons.get(identity)
            if evidence is None:
                evidence = branch_freshness(
                    key[0], live,
                    timeout=min(30, max(1, deadline - time.monotonic())),
                )
                comparisons[identity] = evidence
            live["branch_freshness"] = evidence
            if evidence["status"] == "failed":
                blockers.append({
                    "repo": key[0], "pr": key[1], "check": "branch_freshness",
                    "message": evidence["message"],
                })
                pending.remove(key)
            elif evidence["status"] == "current":
                live["rebase_wait"] = {"status": "ready"}
                pending.remove(key)
        if not pending:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            for key in pending:
                details[key]["rebase_wait"] = {
                    "status": "timed_out",
                    "message": "Dependency bot branch is still behind; repair and refresh review",
                }
            break
        time.sleep(min(max(1, interval_seconds), remaining))
        requested: dict[str, set[int]] = defaultdict(set)
        for repo, number in pending:
            requested[repo].add(number)
        refreshed, errors = fetch_pr_batch(
            requested, whole_queue=whole_queue, timeout=min(30, max(1, deadline - time.monotonic()))
        )
        blockers.extend(errors)
        for key in list(pending):
            if key not in refreshed:
                pending.remove(key)
                if not any(
                    str(item.get("repo")).lower() == key[0]
                    and item.get("pr") in {None, key[1]} for item in errors
                ):
                    blockers.append({
                        "repo": key[0], "pr": key[1], "check": "pr_query",
                        "message": "PR missing during dependency bot rebase wait",
                    })
            else:
                details[key] = refreshed[key]
    return details, blockers


def apply_dependency_pr_policy(
    snapshot: dict[str, Any],
    live_details: dict[tuple[str, int], dict[str, Any]],
    *,
    upstream_manifests: dict[tuple[str, int], set[str]] | None = None,
) -> tuple[dict[tuple[str, int], dict[str, Any]], list[dict[str, Any]]]:
    """Retarget maintained bot updates and close confirmed upstream imports in the weekly review."""
    repositories = {
        str(repo.get("repo") or repo.get("full_name")).lower(): repo
        for repo in queued_repositories(snapshot)
    }
    blockers = []
    changed: dict[str, set[int]] = defaultdict(set)
    destination_errors: dict[str, str | None] = {}
    closed: set[tuple[str, int]] = set()

    for (repo, number), live in live_details.items():
        repository = repositories.get(repo)
        if repository is None or repository.get("archived") or live.get("state") != "OPEN":
            continue
        default = repository.get("default_branch")
        base = live.get("base_ref")
        is_bot = live.get("author") in {"app/dependabot", "dependabot[bot]", "app/renovate", "renovate[bot]", "renovate"}
        same_repo = live.get("is_cross_repository") is False
        problem: str | None
        upstream = (upstream_manifests or {}).get((repo, number))
        if not (is_bot and same_repo):
            problem = "live PR is not an open same-repository dependency-bot update"
        elif base == RELEASE_BRANCH and not upstream:
            continue
        elif not default or base not in {default, RELEASE_BRANCH}:
            problem = f"PR targets {base!r}; expected {default!r} or {RELEASE_BRANCH!r}"
        else:
            try:
                if not upstream and repo not in destination_errors:
                    endpoint = f"repos/{repo}/git/ref/heads/{RELEASE_BRANCH}"
                    branch = run_gh_api("GET", endpoint)
                    destination_errors[repo] = (
                        None if branch.ok and as_object(branch.data).get("ref") == f"refs/heads/{RELEASE_BRANCH}"
                        else f"cannot identify published {RELEASE_BRANCH}: {branch.message or branch.status}"
                    )
                problem = None if upstream else destination_errors[repo]
                if problem is None:
                    endpoint = f"repos/{repo}/pulls/{number}"
                    current = run_gh_api("GET", endpoint)
                    pull = as_object(current.data)
                    head = as_object(pull.get("head"))
                    target = as_object(pull.get("base"))
                    source_repo = as_object(head.get("repo"))
                    target_repo = as_object(target.get("repo"))
                    author = as_object(pull.get("user"))
                    if current.ok and upstream and pull.get("state") == "closed" and not pull.get("merged_at"):
                        closed.add((repo, number))
                        continue
                    if (
                        not current.ok or pull.get("state") != "open"
                        or author.get("login") not in {"dependabot[bot]", "renovate[bot]", "renovate"}
                        or str(source_repo.get("full_name") or "").lower() != repo
                        or str(target_repo.get("full_name") or "").lower() != repo
                    ):
                        problem = f"could not confirm the same open dependency-bot PR: {current.message or current.status}"
                    elif upstream:
                        # The list query can truncate files and omits old rename paths.
                        # Only the complete diff of this exact bot update can authorize closure.
                        if author.get("login") == "renovate" and author.get("type") != "Bot":
                            raise WorkflowError("upstream-only closure requires a confirmed dependency bot")
                        head_sha, base_sha = head.get("sha"), target.get("sha")
                        if (not head_sha or not base_sha or head_sha != live.get("head_oid")
                                or base_sha != live.get("base_oid") or target.get("ref") != base):
                            raise WorkflowError("PR changed since review; upstream-only closure skipped")
                        files = run_gh_api("GET", endpoint + "/files?per_page=100", paginate=True)
                        if not files.ok or not isinstance(files.data, list):
                            raise WorkflowError(f"cannot read PR files: {files.message or files.status}")
                        if not files.data or len(files.data) != pull.get("changed_files"):
                            raise WorkflowError("GitHub returned an incomplete list of changed files")
                        for entry in files.data:
                            entry = as_object(entry)
                            if entry.get("filename") not in upstream or (
                                (entry.get("status") == "renamed" or "previous_filename" in entry)
                                and entry.get("previous_filename") not in upstream
                            ):
                                raise WorkflowError("PR also changes a maintained or unclassified path; kept open")
                        comment = ("Closing this dependency update because every changed file is imported from upstream. "
                                   "These files are updated when the repository imports the next upstream version.")
                        comments_endpoint = f"repos/{repo}/issues/{number}/comments"
                        comments = run_gh_api("GET", comments_endpoint + "?per_page=100", paginate=True)
                        if not comments.ok or not isinstance(comments.data, list):
                            raise WorkflowError(f"cannot read PR comments: {comments.message or comments.status}")
                        if not any(as_object(item).get("body") == comment for item in comments.data):
                            posted = run_gh_api("POST", comments_endpoint, {"body": comment})
                            if not posted.ok:
                                raise WorkflowError(f"cannot comment on PR: {posted.message or posted.status}")
                        latest = run_gh_api("GET", endpoint)
                        fresh = as_object(latest.data)
                        fresh_base = as_object(fresh.get("base"))
                        if (not latest.ok or fresh_base.get("ref") != base or fresh_base.get("sha") != base_sha
                                or as_object(fresh.get("head")).get("sha") != head_sha):
                            raise WorkflowError("PR changed before closure; its new changes need review")
                        if fresh.get("state") == "open":
                            response = run_gh_api("PATCH", endpoint, {"state": "closed"})
                            if not response.ok:
                                raise WorkflowError(f"cannot close PR: {response.message or response.status}")
                        elif fresh.get("state") != "closed" or fresh.get("merged_at"):
                            raise WorkflowError("PR is no longer an open update")
                        closed.add((repo, number))
                        continue
                    elif target.get("ref") == RELEASE_BRANCH:
                        changed[repo].add(number)
                        continue
                    elif target.get("ref") != default:
                        problem = f"PR target changed to {target.get('ref')!r}; retarget skipped"
                    elif pull.get("auto_merge") is not None:
                        problem = "PR has auto-merge enabled; disable it before retargeting"
                    else:
                        response = run_gh_api("PATCH", endpoint, {"base": RELEASE_BRANCH})
                        if response.ok:
                            changed[repo].add(number)
                            continue
                        problem = f"retarget failed (HTTP {response.status}): {response.message}"
            except (OSError, ValueError, subprocess.TimeoutExpired, WorkflowError) as exc:
                problem = f"PR update could not finish: {exc}"
        blockers.append(scoped_blocker({
            "repo": repo, "pr": number, "check": "dependency_ownership" if upstream else "dependency_release_target",
            "message": problem,
        }))

    for identity in closed:
        live_details[identity] = {**live_details[identity], "state": "CLOSED", "closed_as_upstream": True}
    if changed:
        refreshed, errors = fetch_pr_batch(changed, not snapshot.get("selected_prs"))
        blockers.extend(errors)
        for repo, numbers in changed.items():
            for number in numbers:
                key = (repo, number)
                live_details.pop(key, None)
                observed = refreshed.get(key)
                if observed is not None and observed.get("base_ref") == RELEASE_BRANCH:
                    live_details[key] = observed
                else:
                    blockers.append(scoped_blocker({
                        "repo": repo, "pr": number, "check": "dependency_release_target",
                        "message": f"live PR target did not confirm {RELEASE_BRANCH}",
                    }))
    return live_details, blockers


def prepare_dependency_review(args: argparse.Namespace) -> int:
    """Build queue evidence after any scheduled or explicitly requested retargeting."""

    workspace_root = args.workspace_root.resolve()
    checkout_overrides = parse_checkout_overrides(args.checkout)
    selection = parse_pr_identifiers(getattr(args, "pr", ()), urls_only=True)
    alerts_by_repo: dict[str, list[dict[str, Any]]] = defaultdict(list)
    snapshot, snapshot_process = refresh_snapshot(
        args.snapshot_helper,
        args.org,
        args.exclude_repo,
        args.snapshot,
        selection,
        alerts_by_repo if selection else None,
    )
    snapshot_blocked = bool(snapshot.get("outcome", {}).get("blocked")) or snapshot_process.returncode != 0
    # The existing caller adapter owns repository enumeration and GitHub alerts.
    # Extend that exact scope with Renovate's current GitHub evidence. No second
    # scope scan, background monitor or fabricated hosted-job success is added.
    processing: dict[str, dict[str, Any]] = {}
    dependency_prs = (snapshot["open_dependency_prs"] if selection else
                      [{**item, "provider": "dependabot"} for item in snapshot.get("open_dependabot_prs", [])])
    processing_blockers = []
    dependency_findings: list[dict[str, str]] = []
    dependency_configurations: dict[str, dict[str, Any]] = {}
    weekly = bool(getattr(args, "automation_dir", None)) and not selection
    manager_defaults: dict[str, dict[str, Any]] = {}
    reported_policies: set[tuple[str, tuple[str, ...]]] = set()
    if weekly:
        # Read each vendor's current catalog once. Discovery uses the dashboard
        # the bot already produced. Catalog trouble must not stop PR handling.
        try:
            reference = ("https://docs.github.com/api/article/body?pathname=/en/code-security/"
                         "reference/supply-chain-security/dependabot-options-reference&version=free-pro-team%40latest")
            with urllib.request.urlopen(reference, timeout=20) as response:
                article = response.read().decode("utf-8")
            section = article.partition("\n## `package-ecosystem`")[2].split("\n## ", 1)[0]
            ecosystems = set(re.findall(r"(?m)^\|[^|\r\n]+\|\s*`([a-z0-9-]+)`\s*\|", section))
            if not {"npm", "pip"} <= ecosystems:
                raise ValueError("GitHub's package-ecosystem table could not be read")
            new = sorted(ecosystems - DEPENDABOT_PATTERNS.keys() - {"dotnet-sdk", "rust-toolchain"})
            if new:
                dependency_findings.append({"repo": "Shared Dependabot settings", "kind": "ecosystem_coverage",
                    "message": "GitHub supports additional package ecosystems. Assign their updates and extend repository setup for " + ", ".join(new) + "."})
        except (OSError, ValueError) as error:
            dependency_findings.append({"repo": "Shared Dependabot settings", "kind": "catalog_unavailable",
                                        "message": f"Could not read GitHub's current package ecosystem list ({error})."})
        try:
            definitions = http_json("https://docs.renovatebot.com/renovate-schema.json")["definitions"]
            managers = definitions["enabledManagers"]["items"]["enum"]
            if not isinstance(managers, list) or "npm" not in managers:
                raise ValueError("Renovate's list of native managers could not be read")
            # Custom engines have a prefixed ID and a bare alias. Their file
            # patterns come from each custom extractor, unlike native managers.
            custom = {name.removeprefix("custom.") for name in managers if name.startswith("custom.")}
            manager_defaults = {name: definitions[name].get("default", {}) for name in managers
                                if not name.startswith("custom.") and name not in custom}
            if any(not isinstance(defaults, dict) for defaults in manager_defaults.values()):
                raise ValueError("Renovate manager defaults must be objects")
        except (OSError, KeyError, TypeError, ValueError) as error:
            manager_defaults = {}
            dependency_findings.append({"repo": "Shared Renovate settings", "kind": "catalog_unavailable",
                                        "message": f"Could not read Renovate's current manager defaults ({error})."})
    for repository in snapshot.get("repositories", []):
        full_name = repository.get("full_name") if isinstance(repository, dict) else None
        if not full_name or repository.get("archived"):
            continue
        dependabot_files: dict[str, str] = {}
        configuration = read_renovate_configuration(None, repository=full_name, is_fork=repository.get("fork") is True,
            manager_defaults=manager_defaults if weekly else None, dependabot_files=dependabot_files if weekly else None)
        dependency_configurations[full_name.lower()] = configuration
        if selection:
            if configuration.get("status") == "blocked":
                processing_blockers.append({"repo": full_name, "check": "dependency_configuration",
                                            "message": "Could not read the selected repository's dependency settings.",
                                            "evidence": configuration})
            continue
        inactive = tuple(configuration.get("inactive_managers", []))
        policy_name = configuration.get("inherited_policy") if configuration.get("require_config") == "ignored" else None
        policy_key = (policy_name or full_name, inactive)
        if inactive and policy_key not in reported_policies:
            reported_policies.add(policy_key)
            dependency_findings.append({"repo": policy_key[0], "kind": "ecosystem_coverage",
                "message": "Enable Renovate discovery or supply matching filenames for " + ", ".join(inactive) + "."})
        if configuration.get("manager_coverage_error"):
            dependency_findings.append({"repo": full_name, "kind": "ecosystem_coverage",
                                        "message": configuration["manager_coverage_error"]})
        configured = bool(configuration.get("inherited_policy") or configuration.get("config_paths")) or configuration.get("status") == "blocked"
        ignored = configuration.get("ignored_local_configs", [])
        if ignored:
            dependency_findings.append({"repo": full_name, "kind": "information", "message":
                f"The shared Renovate policy ignores the local settings in {', '.join(ignored)}."})
        observed = run_gh_api("GET", f"repos/{full_name}/issues?state=open&per_page=100&sort=updated&direction=desc", paginate=True)
        if not observed.ok or not isinstance(observed.data, list):
            processing_blockers.append({"repo": full_name, "check": "renovate_processing",
                                        "message": "Renovate GitHub evidence is unavailable.", "evidence": observed.state()})
            continue
        bot_issues = [item for item in observed.data if isinstance(item, dict)
                      and str(as_object(item.get("user")).get("login", "")).lower() in {"renovate[bot]", "renovate"}]
        for item in bot_issues:
            if "pull_request" in item:
                dependency_prs.append({"repo": full_name, "number": item["number"], "title": item.get("title"),
                                       "url": item.get("html_url"), "provider": "renovate"})
        if not bot_issues and not configured and not weekly:
            continue
        coverage = collect_dependency_coverage(None if weekly else {"renovate": configuration},
            repository.get("default_branch") or "HEAD", repository=full_name, is_fork=repository.get("fork") is True,
            configuration=configuration, dependabot_files=dependabot_files, issues=bot_issues)
        latest = coverage["dashboard"]
        if weekly:
            configuration["dependabot_version_ecosystems"] = coverage["configured_ecosystems"]
            if coverage["config_errors"]:
                configuration["dependabot_config_errors"] = coverage["config_errors"]
            for message in [*coverage["read_errors"], *coverage["config_errors"]]:
                dependency_findings.append({"repo": full_name, "kind": "ecosystem_coverage", "message": message})
            if coverage["ownership_known"] and not coverage["config_errors"]:
                for ecosystem, manifest in coverage["uncovered_manifests"]:
                    dependency_findings.append({"repo": full_name, "kind": "ecosystem_coverage",
                        "message": f"Renovate found {manifest}. No Dependabot {ecosystem} version-update entry covers that project."})
        details: dict[str, Any] = {"provider": "renovate", "dashboard": None, "problems": []}
        if latest:
            body = str(latest.get("body") or "")
            sections = re.split(r"(?m)^## ", body.replace("\r\n", "\n"))
            details["dashboard"] = {"url": latest.get("html_url"), "updated_at": latest.get("updated_at")}
            details["problems"] = [section[:4000] for section in sections
                                   if re.search(r"(?i)^(?:configuration|repository|package lookup|dependency lookup).*(?:error|warning|problem)", section)]
            details["dashboard"]["dependency_files"] = coverage["dashboard_files"]
            for section in sections:
                if not section.startswith("Pending Approval\n"):
                    continue
                for category in re.split(r"(?m)^### ", section)[1:]:
                    heading, _, items = category.partition("\n")
                    if heading.strip() != "Downloads requiring matching checksums":
                        continue
                    for line in items.splitlines():
                        if line.startswith((" - [ ]", "- [ ]")):
                            dependency_findings.append({"repo": full_name, "kind": "download_update",
                                "url": str(latest.get("html_url") or ""), "message": line.strip()})
        details["configuration"] = configuration
        processing[full_name.lower()] = details
        # A quiet dashboard can stay unchanged for weeks. Only actual GitHub
        # errors and warnings establish processing problems.
        failures = {"configuration": configuration} if configuration.get("status") == "blocked" else {}
        if details["problems"] or failures:
            processing_blockers.append({
                "repo": full_name, "check": "renovate_processing",
                "message": "Renovate reported dependency-processing problems.",
                "problems": details["problems"], "evidence": failures,
            })
    snapshot["open_dependency_prs"] = dependency_prs
    snapshot["dependency_processing"] = processing
    requested: dict[str, set[int]] = defaultdict(set)
    for item in snapshot.get("open_dependency_prs", []):
        if isinstance(item, dict) and isinstance(item.get("repo"), str) and isinstance(item.get("number"), int):
            requested[item["repo"]].add(item["number"])
    live_details, pr_blockers = fetch_pr_batch(requested, not selection)
    if selection:
        for pr_key, url in selection.items():
            if live_details.get(pr_key, {}).get("state") != "OPEN":
                reason = next((item["message"] for item in pr_blockers if str(item.get("repo", "")).lower() == pr_key[0]
                               and item.get("pr") == pr_key[1]), "GitHub did not return an open pull request")
                raise WorkflowError(f"Cannot review selected PR {url}: {reason}")
    blockers = [*pr_blockers, *processing_blockers]
    closed: set[tuple[str, int]] = set()
    if getattr(args, "retarget_dependency_prs", False) and not snapshot_blocked:
        eligible = {}
        upstream_manifests: dict[tuple[str, int], set[str]] = {}
        repos = {str(item.get("full_name") or item.get("repo") or "").lower(): item
                 for item in snapshot.get("repositories", [])}
        for identity, observed_pr in live_details.items():
            repository = repos.get(identity[0].lower(), {})
            configuration = dependency_configurations.get(identity[0].lower(), {"status": "not_configured"})
            changed = [str(item.get("path") or "") for item in observed_pr.get("files", []) if isinstance(item, dict)]
            coverage = collect_dependency_coverage({"files": changed, "renovate": configuration},
                repository=identity[0], is_fork=repository.get("fork") is True)
            declared_scope = coverage["owned_paths"]
            upstream = set(coverage["upstream_dependency_manifests"])
            if (getattr(args, "automation_dir", None) and coverage["ownership_known"] and not repository.get("archived")
                    and configuration.get("status") not in {"unavailable", "blocked"}
                    and changed and not coverage["owned_files"] and set(changed) <= upstream):
                eligible[identity] = observed_pr
                upstream_manifests[identity] = upstream
            elif not coverage["ownership_known"] or declared_scope and (not changed or coverage["outside_owned_scope"]):
                blockers.append(scoped_blocker({"repo": identity[0], "pr": identity[1], "check": "dependency_ownership",
                    "message": "PR changes are outside the declared owned dependency scope or ownership is unknown; retargeting was skipped"}))
            else:
                eligible[identity] = observed_pr
        if eligible:
            refreshed, target_blockers = apply_dependency_pr_policy(snapshot, eligible, upstream_manifests=upstream_manifests)
            for identity in eligible:
                live_details.pop(identity, None)
            closed = {key for key, item in refreshed.items() if item.get("closed_as_upstream")}
            for closed_repo, closed_number in sorted(closed):
                dependency_findings.append({"repo": closed_repo, "kind": "information",
                    "message": f"Closed dependency PR #{closed_number}. All its changed files come from upstream."})
            if closed:
                dependency_prs[:] = [pr for pr in dependency_prs if (pr["repo"].lower(), pr["number"]) not in closed]
            live_details.update({key: item for key, item in refreshed.items() if key not in closed})
            blockers.extend(target_blockers)
    live_details, rebase_blockers = wait_for_dependency_rebases(live_details, not selection)
    blockers.extend(rebase_blockers)
    if snapshot_blocked:
        snapshot_blockers = []
        for item in snapshot.get("blockers", []):
            if not isinstance(item, dict):
                continue
            blocker = dict(item)
            blocker["check"] = str(item.get("check") or "snapshot")
            blocker["message"] = str(
                item.get("actual")
                or item.get("message")
                or (
                    compact_error(snapshot_process)
                    if snapshot_process.returncode != 0
                    else "snapshot result is blocked"
                )
            )
            snapshot_blockers.append(scoped_blocker(blocker))
        if not snapshot_blockers:
            snapshot_blockers.append(
                scoped_blocker(
                    {
                        "check": "snapshot",
                        "message": (
                            compact_error(snapshot_process)
                            if snapshot_process.returncode != 0
                            else "snapshot result is blocked"
                        ),
                    }
                )
            )
        blockers.extend(snapshot_blockers)

    for alert in snapshot.get("open_dependabot_alerts", []):
        if isinstance(alert, dict):
            alerts_by_repo[str(alert.get("repo") or "").lower()].append(dict(alert))
    prs_by_repo: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for pr in snapshot.get("open_dependency_prs", []):
        if isinstance(pr, dict):
            prs_by_repo[str(pr.get("repo") or "").lower()].append(pr)

    repositories: list[dict[str, Any]] = []
    for repo in queued_repositories(snapshot):
        full_name = str(repo.get("repo") or repo.get("full_name") or "")
        key = full_name.lower()
        repo_alerts = alerts_by_repo.get(key, [])
        repo_prs = prs_by_repo.get(key, [])
        needs_checkout = bool(repo_alerts or repo_prs)
        checkout = resolve_checkout(repo, workspace_root, checkout_overrides) if needs_checkout else {"status": "not_required"}
        archived = bool(repo.get("archived"))
        repo_blockers: list[dict[str, Any]] = []
        if needs_checkout and checkout.get("status") != "found":
            repo_blockers.append(
                {
                    "repo": full_name,
                    "check": "local_checkout",
                    "message": f"checkout {checkout.get('status')}: {checkout.get('candidates')}",
                }
            )
        ci = {"status": "not_required"}
        if needs_checkout:
            ci = (exact_ci_evidence(pathlib.Path(str(checkout["path"]))) if checkout.get("status") == "found"
                  else {"status": "unavailable", "reason": "local_checkout_not_found"})
        if ci.get("status") == "blocked":
            repo_blockers.append(
                {
                    "repo": full_name,
                    "check": "exact_ci_review",
                    "message": str(ci.get("error") or ci.get("errors"))[:360],
                }
            )
        enriched_prs = []
        # A dependency-name match can suggest a fix. Only GitHub's link from
        # this particular alert can identify its Dependabot security update.
        links: dict[int, dict[str, Any]] = {}
        bot_pushes: dict[tuple[str, str], bool] = {}
        aliases = {"npm_and_yarn": "npm", "pypi": "pip", "pipenv": "pip", "python": "pip",
                   "actions": "github-actions", "github_actions": "github-actions"}
        owner, _, slug = full_name.partition("/")
        for alert in repo_alerts if repo_prs else ():
            try:
                response = run_gh_graphql(ALERT_UPDATE_QUERY, {"owner": owner, "repo": slug, "number": alert["number"]},
                                          f"{full_name} Dependabot alert #{alert['number']}")
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                links[alert["number"]] = {"verified": False, "reason": str(exc)}
                continue
            repository = as_object(as_object(as_object(response.data).get("data")).get("repository"))
            record = as_object(repository.get("vulnerabilityAlert"))
            vulnerability = as_object(record.get("securityVulnerability"))
            package = as_object(vulnerability.get("package"))
            ecosystem = str(alert.get("ecosystem") or "").lower()
            ecosystem = aliases.get(ecosystem, ecosystem)
            gh_ecosystem = str(package.get("ecosystem") or "").lower()
            name = str(alert.get("package") or "")
            gh_name = str(package.get("name") or "")
            same_package = (canonicalize_name(name) == canonicalize_name(gh_name) if ecosystem == "pip"
                            else name.casefold() == gh_name.casefold())
            update_info = as_object(record.get("dependabotUpdate"))
            raw_pr = as_object(update_info.get("pullRequest"))
            linked = project_pr(raw_pr)
            linked_number = linked.get("number")
            if not (response.ok and name and same_package and aliases.get(gh_ecosystem, gh_ecosystem) == ecosystem
                    and str(repository.get("nameWithOwner")).casefold() == key and record.get("number") == alert["number"]
                    and record.get("vulnerableManifestPath") == alert.get("manifest_path") and record.get("state") == "OPEN"):
                links[alert["number"]] = {"verified": False, "reason": response.message or "no_matching_github_alert_update"}
                continue
            current_range = vulnerability.get("vulnerableVersionRange")
            same_range = bool(current_range and current_range == alert.get("vulnerable_version_range"))
            if isinstance(current_range, str) and current_range.strip():
                # A refreshed advisory also governs the package-manager fallback.
                alert["vulnerable_version_range"] = current_range
            if not isinstance(linked_number, int) or str(as_object(raw_pr.get("baseRepository")).get("nameWithOwner")).casefold() != key:
                links[alert["number"]] = {"verified": False, "reason": "no_matching_github_alert_update"}
                continue
            live_head = as_object(live_details.get((key, linked_number))).get("head_oid")
            intact = bool(linked.get("dependabot_commits_verified") and live_head and linked["head_oid"] == live_head
                          and str(as_object(raw_pr.get("headRepository")).get("nameWithOwner")).casefold() == key
                          and not update_info.get("error") and same_range)
            if intact:
                # A person can repoint a bot-owned PR to a previously signed
                # bot commit. GitHub records who actually updated the branch.
                ref = f"refs/heads/{linked.get('head_ref') or ''}"
                push = (ref, str(live_head))
                if push not in bot_pushes:
                    endpoint = f"repos/{full_name}/activity?" + urllib.parse.urlencode({"ref": ref, "per_page": 1, "direction": "desc"})
                    try:
                        activity = run_gh_api("GET", endpoint)
                        event = as_object(activity.data[0]) if activity.ok and isinstance(activity.data, list) and activity.data else {}
                    except (OSError, ValueError, subprocess.SubprocessError):
                        event = {}
                    bot_pushes[push] = (event.get("ref") == ref and event.get("after") == live_head
                                        and event.get("activity_type") in {"push", "force_push", "branch_creation"}
                                        and as_object(event.get("actor")).get("login") == "dependabot[bot]")
                intact = bot_pushes[push]
            links[alert["number"]] = {"verified": intact, "pr": linked_number, "head": linked["head_oid"],
                                      "ecosystem": ecosystem, "package": canonicalize_name(name) if ecosystem == "pip" else name.lower(),
                                      "reason": "github_dependabot_security_update" if intact else "incomplete_or_edited_update"}
        workspace_alerts = tuple((str(alert["manifest_path"]), str(alert["package"])) for alert in repo_alerts
                                 if alert.get("package") and str(alert.get("ecosystem")).lower() in {"npm", "npm_and_yarn"}
                                 and str(alert.get("manifest_path")).endswith("/package.json"))
        prs_by_declaration: dict[tuple[str, str, str], set[int]] = defaultdict(set)
        for pr in repo_prs:
            number = pr.get("number")
            live = live_details.get((key, int(number))) if isinstance(number, int) else None
            if live is None:
                repo_blockers.append(
                    {
                        "repo": full_name,
                        "pr": number,
                        "check": "pr_review",
                        "message": "live projected PR evidence is unavailable",
                    }
                )
                live = {}
            base = str(live.get("base_oid") or "")
            head = str(live.get("head_oid") or "")
            ci_annotations = fetch_ci_annotations(full_name, str(live.get("head_oid") or ""))
            if ci_annotations["status"] != "ok":
                repo_blockers.append({
                    "repo": full_name, "pr": number, "check": "ci_annotations_review",
                    "message": ci_annotations.get("error") or "CI annotations unavailable",
                })
            attested = tuple({**alert, "package": link["package"], "ecosystem": link["ecosystem"]} for alert in repo_alerts
                             if (link := links.get(alert["number"])) and link["verified"] and link["pr"] == number)
            comparison: dict[str, Any] = (
                read_pr_dependency_changes(pathlib.Path(str(checkout["path"])), base, head,
                                           linked_alerts=attested, workspace_alerts=workspace_alerts)
                if checkout.get("status") == "found" and live else
                {"base": base, "head": head, "files": [], "updates": [], "errors": [{"error": "PR commits or checkout unavailable"}]}
            )
            if comparison.get("merge_base"):
                comparison["github_diff_url"] = f"https://github.com/{full_name}/compare/{comparison['merge_base']}...{head}.diff"
            updates: list[dict[str, Any]] = comparison.pop("updates")
            lockfile_manifests = comparison.pop("lockfile_manifests", {})
            for read_error in comparison["errors"]:
                repo_blockers.append({
                    "repo": full_name, "pr": number, "check": "pr_dependency_changes",
                    "message": f"{read_error.get('file', 'PR commits')}: {read_error['error']}", "evidence": read_error,
                })

            update_evidence = []
            for update in updates:
                # A grouped PR can change different packages in different manifests.
                if update["dependency_kind"] != "runtime":
                    package = update["package"]
                    if update["ecosystem"] in {"npm", "github-actions"}:
                        package = package.lower()
                    for source in update["sources"]:
                        source_path = source["file"]
                        for manifest_path in (source_path, *lockfile_manifests.get(source_path, ())):
                            prs_by_declaration[(manifest_path, update["ecosystem"], package)].add(pr["number"])
                dependency_tree_item = update.pop("dependency_tree")
                if dependency_tree_item.get("status") != "ok":
                    repo_blockers.append(
                        {
                            "repo": full_name,
                            "pr": number,
                            "check": "dependency_tree_review",
                            "message": package_failure_message(
                                update, dependency_tree_item
                            ),
                        }
                    )
                update_evidence.append(
                    {
                        "update": update,
                        "dependency_tree": dependency_tree_item,
                    }
                )

            if len(update_evidence) == 1:
                update_summary = update_evidence[0]["update"]
                dependency_tree = update_evidence[0]["dependency_tree"]
            else:
                update_summary = {
                    "grouped": bool(updates),
                    "package_count": len(updates),
                    "updates": updates,
                    "update_type": aggregate_update_type(updates),
                }
                dependency_tree = aggregate_package_evidence(
                    update_evidence, "dependency_tree"
                )
            update_types = {
                str(update.get("update_type") or "unknown") for update in updates
            }
            enriched_prs.append(
                {
                    **pr,
                    "live": live,
                    "dependency_comparison": comparison,
                    "update": update_summary,
                    "dependency_tree": dependency_tree,
                    "ci_annotations": ci_annotations,
                    "decision_gates": {
                        "ci_warning_review_required": bool(
                            ci_annotations["counts"]["warning"] or ci_annotations["counts"]["failure"]
                        ),
                        "rebase_repair_required": (
                            as_object(live.get("rebase_wait")).get("status") == "timed_out"
                        ),
                        "compatibility_review_required": bool(
                            not updates or update_types & {"major", "unknown"}
                        ),
                        "api_review_required": "major" in update_types,
                        "exact_ci_available": ci.get("status") == "ok",
                        "archived_report_only": archived,
                    },
                }
            )
        candidates_by_alert: dict[int, list[int]] = {}
        for alert in repo_alerts:
            ecosystem = str(alert.get("ecosystem") or "").lower()
            ecosystem = aliases.get(ecosystem, ecosystem)
            name = str(alert.get("package") or "")
            if ecosystem == "pip":
                name = canonicalize_name(name)
            elif ecosystem in {"npm", "github-actions"}:
                name = name.lower()
            manifest = pathlib.PurePosixPath(str(alert.get("manifest_path") or ""))
            paths = {str(manifest)}
            if ecosystem == "npm" and manifest.name == "package.json":
                paths.update(str(manifest.parent / lock) for lock in NPM_LOCKFILES)
            elif ecosystem == "pip" and manifest.name == "pyproject.toml":
                paths.update(str(manifest.parent / lock) for lock in ("uv.lock", "poetry.lock"))
            matches = {number for path in paths for number in prs_by_declaration.get((path, ecosystem, name), ())}
            linked_number = links.get(alert["number"], {}).get("pr")
            if isinstance(linked_number, int) and any(pr.get("number") == linked_number for pr in repo_prs):
                matches.add(linked_number)
            if matches:
                candidates_by_alert[alert["number"]] = sorted(matches)
        if selection:
            repo_alerts = [alert for alert in repo_alerts if alert["number"] in candidates_by_alert]
            alerts_by_repo[key] = repo_alerts
        enriched_alerts = []
        configuration = dependency_configurations.get(key, {"status": "not_configured"})
        coverage = collect_dependency_coverage({
            "files": [str(alert.get("manifest_path") or "") for alert in repo_alerts],
            "renovate": configuration,
        }, repository=full_name, is_fork=repo.get("fork") is True)
        scope_known = coverage["ownership_known"]
        # GitHub alerts describe published default-branch content. A local
        # release checkout may intentionally contain a different dependency tree.
        default_source = (
            fetch_default_branch_head(full_name, repo.get("default_branch"))
            if scope_known and checkout.get("status") == "found" and any(
                alert.get("manifest_path") in coverage["owned_files"] and alert["number"] not in candidates_by_alert
                for alert in repo_alerts
            ) else None
        )
        # Multiple advisories often name the same package and manifest. Their
        # immutable default-commit tree is read once per fresh review call.
        alert_trees: dict[tuple[str, str, str], dict[str, Any]] = {}
        for alert in repo_alerts:
            alert_number = alert.get("number")
            security_link = links.get(alert_number) if isinstance(alert_number, int) else None
            candidates = candidates_by_alert.get(alert_number, []) if isinstance(alert_number, int) else []
            owned = str(alert.get("manifest_path") or "") in coverage["owned_files"]
            if not scope_known or not owned:
                disposition = "ownership_unknown" if not scope_known else "upstream_maintenance"
                enriched_alerts.append({**alert, "review": {
                    "disposition": disposition, "owned": False, "candidate_pull_requests": candidates,
                    "next_action": "Declare the fork's owned dependency files" if not scope_known else
                                   "Keep the alert open and route its fix to upstream maintenance",
                }})
                if not scope_known:
                    repo_blockers.append({"repo": full_name, "alert": alert_number, "check": "dependency_ownership",
                                          "message": "Fork ownership scope is missing; no local dependency repair is authorized by this report"})
                continue
            alert_update: dict[str, Any] = {
                "package": alert.get("package"),
                "current_version": None,
                "target_version": minimum_patched_version(alert.get("patched_versions")),
                "path_hint": alert.get("manifest_path"),
                "ecosystem": str(alert.get("ecosystem") or "unknown"),
                "update_type": "unknown",
            }
            # An advisory with no published fix has parsed successfully. Keep
            # its remediation blocker distinct from malformed update metadata.
            alert_registry: dict[str, Any]
            if alert_update.get("package") and not alert.get("patched_versions"):
                alert_registry = {"status": "unavailable", "reason": "no_patched_version_listed"}
            elif alert_update.get("package") and not alert_update.get("target_version"):
                alert_registry = {"status": "unavailable", "reason": "unparsed_patched_version_range"}
            elif candidates:
                alert_registry = {"status": "ok", "source": "github_advisory",
                                  "first_patched_version": alert_update["target_version"]}
            else:
                alert_registry = alert_registry_evidence(alert_update)
            tree_key = (
                str(alert_update.get("ecosystem")).lower(),
                str(alert_update.get("package")).lower().replace("_", "-"),
                str(alert.get("manifest_path") or ""),
            )
            if candidates:
                candidate_results = {}
                for number in candidates:
                    candidate_head = as_object(live_details.get((key, number))).get("head_oid")
                    candidate_link = security_link if security_link and security_link.get("pr") == number else None
                    evidence = (dependency_resolution_evidence(pathlib.Path(checkout["path"]), alert_update, [], [alert],
                                                              candidate_head, require_fix=True, github_update=candidate_link,
                                                              reviewed_heads=(candidate_head,))
                                if checkout.get("status") == "found" and candidate_head else
                                {"status": "unavailable", "reason": "missing_candidate_commit"})
                    candidate_results[str(number)] = evidence
                    if evidence.get("status") != "ok":
                        repo_blockers.append({"repo": full_name, "pr": number, "alert_number": alert_number,
                                              "check": "alert_dependency_tree_review",
                                              "message": f"Alert #{alert_number}: {evidence.get('reason') or evidence.get('errors')}"})
                dependency_tree = {"status": "ok" if all(item["status"] == "ok" for item in candidate_results.values()) else "blocked",
                                   "candidates": candidate_results}
            elif tree_key not in alert_trees:
                alert_trees[tree_key] = (
                    dependency_resolution_evidence(
                        pathlib.Path(str(checkout["path"])), alert_update, [], [alert],
                        str(default_source["commit"]),
                    )
                    if default_source is not None and default_source.get("status") == "ok"
                    else {"status": "unavailable", "sources": [],
                          "reason": "local_checkout_not_found" if default_source is None
                          else "default_branch_commit_unavailable", "source": default_source}
                )
            if not candidates:
                dependency_tree = alert_trees[tree_key]
            if alert_registry.get("status") != "ok":
                repo_blockers.append(
                    {
                        "repo": full_name,
                        "alert": alert_number,
                        "check": (
                            "alert_patch_availability"
                            if alert_registry.get("reason") == "no_patched_version_listed"
                            else "alert_registry_review"
                        ),
                        "message": str(alert_registry.get("error") or alert_registry.get("reason") or "registry metadata unavailable")[:360],
                    }
                )
                for number in candidates:
                    repo_blockers.append({"repo": full_name, "pr": number, "alert_number": alert_number,
                                          "check": "alert_patch_availability",
                                          "message": f"Alert #{alert_number}: {alert_registry.get('reason') or 'missing patch evidence'}"})
            if not candidates and dependency_tree.get("status") != "ok":
                repo_blockers.append(
                    {
                        "repo": full_name,
                        "alert": alert_number,
                        "check": "alert_dependency_tree_review",
                        "message": str(
                            dependency_tree.get("errors")
                            or dependency_tree.get("reason")
                            or "dependency tree unavailable"
                        )[:360],
                    }
                )
            enriched_alerts.append(
                {
                    **alert,
                    "review": {
                        "disposition": "fix_pr_review" if alert_update.get("target_version") else "blocked_no_published_fix",
                        "owned": True,
                        "candidate_pull_requests": candidates,
                        "github_security_update": security_link,
                        "next_action": "Check the candidate PR before treating the advisory as fixed"
                            if candidates else "Review a compatible parent/package upgrade and keep the alert open until the default branch is fixed"
                            if alert_update.get("target_version") else "Keep the alert open and recheck parent-package releases on the next review",
                        "update": alert_update,
                        "registry": alert_registry,
                        "dependency_tree": dependency_tree,
                        "exact_ci_available": ci.get("status") == "ok",
                    },
                }
            )
        scoped_repo_blockers = [scoped_blocker(item) for item in repo_blockers]
        blockers.extend(scoped_repo_blockers)
        repositories.append(
            {
                "repo": full_name,
                "archived": archived,
                "requires_report_only": archived,
                "checkout": checkout,
                "alerts": enriched_alerts,
                "pull_requests": enriched_prs,
                "dependency_processing": processing.get(key),
                "exact_ci": ci,
                "blockers": scoped_repo_blockers,
            }
        )

    if selection:
        selected_alerts = [alert for group in alerts_by_repo.values() for alert in group]
        snapshot["open_dependabot_alerts"] = selected_alerts
        snapshot["summary"]["open_dependabot_alerts"] = len(selected_alerts)
        for repository in snapshot["repositories"]:
            repository["open_dependabot_alerts"] = len(alerts_by_repo.get(repository["full_name"].lower(), ()))
        for row in snapshot["queue"]:
            row["open_alerts"] = [alert["number"] for alert in alerts_by_repo.get(row["repo"].lower(), ())]
        write_json(args.snapshot, snapshot)
    blockers = [scoped_blocker(item) for item in blockers]
    summary: dict[str, Any] = {
        **{
            key: snapshot.get("summary", {}).get(key)
            for key in (
                "org",
                "repositories_visible",
                "repositories_in_scope",
                "repositories_excluded",
                "repositories_with_work",
                "open_dependabot_alerts",
                "open_dependabot_prs",
            )
        },
        "open_renovate_prs": sum(item.get("provider") == "renovate" for item in dependency_prs),
        "dependency_findings": dependency_findings,
        "open_dependency_prs": len(dependency_prs),
        "review_blockers": len(blockers),
        "global_review_blockers": sum(
            blocker_scope(item) == "global" for item in blockers
        ),
        "scoped_review_blockers": sum(
            blocker_scope(item) != "global" for item in blockers
        ),
        "ci_warning_annotations": sum(
            pr["ci_annotations"]["counts"]["warning"]
            for repo in repositories for pr in repo["pull_requests"]
        ),
        "ci_failure_annotations": sum(
            pr["ci_annotations"]["counts"]["failure"]
            for repo in repositories for pr in repo["pull_requests"]
        ),
        "ci_annotation_reads_unavailable": sum(
            pr["ci_annotations"]["status"] != "ok"
            for repo in repositories for pr in repo["pull_requests"]
        ),
    }
    if closed:
        summary["open_dependabot_prs"] = sum(item.get("provider") == "dependabot" for item in dependency_prs)
        summary["repositories_with_work"] = len({str(record["repo"]).casefold()
            for record in [*dependency_prs, *snapshot.get("open_dependabot_alerts", [])] if record.get("repo")})
    # Observing a healthy dashboard/configuration does not create dependency work.
    queue_present = bool(dependency_prs or snapshot.get("open_dependabot_alerts"))
    if not closed:
        queue_present = queue_present or bool(snapshot.get("outcome", {}).get("queue_present"))
    blocked = snapshot_blocked or bool(blockers)
    finding_needs_action = any(item["kind"] != "information" for item in dependency_findings)
    payload: dict[str, Any] = {
        "schema": "ceratops-repo-lifecycle/dependency-review.v1",
        **({"selected_prs": list(selection.values())} if selection else {}),
        "generated_at": utc_now(),
        "outcome": {
            "routine": not queue_present and not blocked and not finding_needs_action,
            "attention_required": queue_present or blocked or finding_needs_action,
            "blocked": blocked,
            "queue_present": queue_present,
            "initial_attention_required": bool(snapshot.get("outcome", {}).get("initial_attention_required")) or blocked,
        },
        "summary": summary,
        "snapshot": {"path": str(args.snapshot), "summary": snapshot.get("summary"), "outcome": snapshot.get("outcome")},
        "workspace_root": str(workspace_root),
        "repositories": repositories,
        "dependency_processing": processing,
        "blockers": blockers,
    }
    write_json(args.output, payload)
    emit_result("blocked" if blocked else ("attention" if payload["outcome"]["attention_required"] else "routine"), args.output, summary, blockers)
    return 0

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="action", required=True)

    review_parser = subparsers.add_parser(
        "review",
        help="Build the snapshot and pre-edit dependency evidence.",
    )
    review_parser.add_argument("--automation-dir", type=pathlib.Path, help="Supply scope and required adapter/output paths from this directory; explicit options override defaults.")
    review_parser.add_argument(
        "--retarget-dependency-prs", action="store_true",
        help="Move eligible open Dependabot PRs to published release/local before collecting PR evidence. The scheduled job supplies this flag explicitly.",
    )
    review_parser.add_argument("--org", required=True)
    review_parser.add_argument("--exclude-repo", action="append", default=[])
    review_parser.add_argument(
        "--checkout",
        action="append",
        default=[],
        metavar="OWNER/REPO=PATH",
    )
    review_parser.add_argument("--workspace-root", type=pathlib.Path, default=default_workspace_root())
    review_parser.add_argument("--snapshot-helper", type=pathlib.Path, required=True)
    review_parser.add_argument("--snapshot", type=pathlib.Path, required=True)
    review_parser.add_argument("--output", type=pathlib.Path, required=True)
    review_parser.set_defaults(handler=prepare_dependency_review)

    finalize_parser = subparsers.add_parser(
        "finalize",
        help="Wait, merge approved PRs, refresh the queue, and sync checkouts.",
    )
    finalize_parser.add_argument("--automation-dir", type=pathlib.Path, help="Supply scope and required adapter/output paths from this directory; explicit options override defaults.")
    finalize_parser.add_argument("--approved-pr", action="append", default=[])
    finalize_parser.add_argument("--task-name", default="dependency-maintenance", help="Canonical thread worktree and branch identity.")
    finalize_parser.add_argument("--include-unpublished-release", action="append", default=[], metavar="OWNER/REPO=COMMIT", help="Explicit authority to include unrelated work at this exact release commit.")
    finalize_parser.add_argument("--org")
    finalize_parser.add_argument("--admin", action="store_true")
    finalize_parser.add_argument("--merge-method", choices=("auto", "merge"), default="auto", help="Release publication preserves approved commits through a merge commit.")
    finalize_parser.add_argument("--wait-seconds", type=int, default=600)
    finalize_parser.add_argument("--interval-seconds", type=int, default=15)
    finalize_parser.add_argument("--workspace-root", type=pathlib.Path, default=default_workspace_root())
    finalize_parser.add_argument("--snapshot-helper", type=pathlib.Path, required=True)
    finalize_parser.add_argument("--sync-helper", type=pathlib.Path, required=True)
    finalize_parser.add_argument("--review", type=pathlib.Path, required=True)
    finalize_parser.add_argument("--snapshot", type=pathlib.Path, required=True)
    finalize_parser.add_argument("--sync-output", type=pathlib.Path, required=True)
    finalize_parser.add_argument("--output", type=pathlib.Path, required=True)
    finalize_parser.set_defaults(handler=finalize)
    for action in (review_parser, finalize_parser):
        action.add_argument("--pr", action="append", default=[], metavar="PR_URL",
                            help="Process only this dependency pull request. Repeat for additional PR URLs.")
    return parser


def automation_arguments(arguments: list[str], root: pathlib.Path) -> list[str]:
    """Bind caller-owned scope and adapter paths inside an automation directory.

    The skill owns execution and review routing. The automation supplies
    data and independent snapshot/sync adapters. Explicit CLI options follow
    these defaults and win.
    No installed skill discovery, subprocess launch, or Python path changes occur.
    """

    scope = json.loads((root / "github-repository-scopes.json").read_text(encoding="utf-8"))
    owner = scope.get("default_owner") if isinstance(scope, dict) else None
    if not isinstance(owner, str) or not owner.strip():
        raise WorkflowError("automation scope must declare a nonempty default_owner")
    defaults = [
        "--org", owner.strip(),
        "--snapshot-helper", str(root / "dependabot-repository-queue-snapshot.py"),
        "--snapshot", str(root / "dependabot-repository-queue-snapshot.json"),
    ]
    if arguments[0] == "review":
        defaults += [
            "--output", str(root / "dependabot-repository-review.json"),
        ]
    else:
        defaults += [
            "--task-name", root.name,
            "--sync-helper", str(root / "sync-local-repo-checkouts.py"),
            "--review", str(root / "dependabot-repository-review.json"),
            "--sync-output", str(root / "local-checkout-sync.json"),
            "--output", str(root / "dependabot-repository-finalize.json"),
        ]
    return [arguments[0], *defaults, *arguments[1:]]


def failure_partial_path(output: pathlib.Path) -> pathlib.Path:
    """Return the sole transient file owned by this report's atomic writer."""

    return output.with_name(f".{output.name}.failed.tmp")


def clear_automation_report(output: pathlib.Path) -> None:
    """Retire only the selected report and its own unfinished failure write."""

    output.unlink(missing_ok=True)
    failure_partial_path(output).unlink(missing_ok=True)


def usable_automation_report(output: pathlib.Path, action: str) -> bool:
    """Accept current handler results, including genuine blocked queues."""

    try:
        report = json.loads(output.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return False
    return (
        isinstance(report, dict)
        and report.get("schema") == f"ceratops-repo-lifecycle/dependency-{action}.v1"
        and isinstance(report.get("generated_at"), str)
        and isinstance(report.get("outcome"), dict)
        and isinstance(report.get("summary"), dict)
    )


def write_automation_failure(
    output: pathlib.Path, action: str, started_at: str, exit_code: int, error: str
) -> None:
    """Publish a fresh unavailable-state result; never reuse prior queue claims.

    Each automation retains one current report per phase. Startup retires the
    previous final result and this phase's selected result. Failure writing owns
    only the adjacent partial, removes it after success, and replaces atomically.
    A fresh ordinary call clears any partial left by an uncatchable termination.
    """

    report = {
        "schema": f"ceratops-repo-lifecycle/dependency-{action}-failure.v1",
        "generated_at": utc_now(), "started_at": started_at,
        "outcome": {"routine": False, "attention_required": True, "blocked": True},
        "summary": {"status": "failed", "queue_state": "unavailable"},
        "failure": {
            "phase": action, "target": str(output),
            "exit_code": exit_code, "message": error,
        },
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    partial = failure_partial_path(output)
    try:
        partial.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(partial, output)
    finally:
        partial.unlink(missing_ok=True)


def run_automation(arguments: list[str], root: pathlib.Path, output: pathlib.Path) -> int:
    """Own the automation report boundary around the existing in-process handlers."""

    action = arguments[0]
    started_at = utc_now()
    handler_started = False
    error = ""
    try:
        if action == "review":
            clear_automation_report(root / "dependabot-repository-finalize.json")
        clear_automation_report(output)
        args = build_parser().parse_args(automation_arguments(arguments, root))
        handler_started = True
        exit_code = int(args.handler(args))
    except SystemExit as exc:
        exit_code = int(exc.code) if isinstance(exc.code, int) else 1
        error = f"Dependency CLI argument parsing exited with code {exit_code}; see parser error."
    except (OSError, ValueError, WorkflowError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        exit_code = 130 if isinstance(exc, KeyboardInterrupt) else 1
        error = (type(exc).__name__ + ": " + re.sub(r"\s+", " ", str(exc)))[:500]
    if not (handler_started and usable_automation_report(output, action)):
        exit_code = exit_code or 1
        error = error or f"Dependency {action} exited with code {exit_code} without a usable result."
        try:
            write_automation_failure(output, action, started_at, exit_code, error)
        except OSError as exc:
            error = f"{error} Failure report unavailable: {exc}"[:500]
    if error:
        print(json.dumps({"status": "error", "result": str(output), "message": error}, separators=(",", ":")), file=sys.stderr)
    return exit_code


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    # Help remains a read-only operation even when the preset directory is absent.
    if not any(value in {"-h", "--help"} for value in arguments):
        probe = argparse.ArgumentParser(add_help=False)
        probe.add_argument("action", choices=("review", "finalize"))
        probe.add_argument("--automation-dir", type=pathlib.Path)
        probe.add_argument("--output", type=pathlib.Path)
        preset, _ = probe.parse_known_args(arguments)
        if preset.automation_dir is not None:
            root = preset.automation_dir.resolve()
            output = preset.output or root / f"dependabot-repository-{preset.action}.json"
            return run_automation(arguments, root, output)
    args = build_parser().parse_args(arguments)
    started_at = utc_now()
    try:
        if args.action == "review" and args.pr:
            clear_automation_report(args.output)
        return int(args.handler(args))
    except (OSError, ValueError, json.JSONDecodeError, WorkflowError, subprocess.SubprocessError) as exc:
        message = re.sub(r"\s+", " ", str(exc))
        if args.pr:
            try:
                write_automation_failure(args.output, args.action, started_at, 1, message)
            except OSError as report_error:
                message += f" Failure report unavailable: {report_error}"
        print(
            json.dumps(
                {"status": "error", "message": message[:500]},
                separators=(",", ":"),
                ensure_ascii=True,
            ),
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
