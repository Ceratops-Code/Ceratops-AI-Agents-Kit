"""Collect repository facts for contract evaluation."""

from __future__ import annotations

import ast
import base64
import datetime as dt
import json
import re
from fnmatch import fnmatchcase
from typing import Any
from urllib.parse import quote

import yaml
from ceratops_repo_compatibility_engine.compatibility_contract import (
    DEPENDENCY_PR_AUTHORS,
    PR_PAYLOAD_EVENTS,
)

from ..github_api import ApiResult, run_gh_api, run_json_command, substitute
from .collect_actions_policies import collect_actions_event_policies
from .local_repository import classify_repository, collect_dependency_coverage

COLLECTION_KEYS = {
    "report_open_prs_older_than_days",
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


def collect_release_assets(
    releases: list[Any], *, summary_repository: str | None = None,
) -> dict[str, Any]:
    """Separate published products from test evidence and check the tagged release policy."""
    published = [item for item in releases if isinstance(item, dict) and not item.get("draft")]
    stable = [item for item in published if not item.get("prerelease")]
    facts: dict[str, Any] = {
        "published": bool(published),
        "latest_product_count": 0, "missing_summaries": [], "unknown_summary_policy": [],
    }
    if not stable:
        return facts

    def published_timestamp(release: dict[str, Any]) -> float:
        published = _parse_datetime(
            release.get("published_at") or release.get("created_at")
        )
        if published is None:
            return float("-inf")
        if published.tzinfo is None:
            published = published.replace(tzinfo=dt.UTC)
        return published.timestamp()

    latest = max(stable, key=published_timestamp)
    facts["latest_product_count"] = sum(
        isinstance(asset, dict) and asset.get("name") != "check_summary.json"
        for asset in _items(latest.get("assets"))
    )
    if not summary_repository:
        return facts

    # The repository Release workflow publishes final vMAJOR.MINOR.PATCH tags.
    # A completed attachment already answers the question without any history read.
    tags = sorted({
        tag for release in stable if isinstance(tag := release.get("tag_name"), str)
        and re.fullmatch(r"v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", tag)
        and not any(isinstance(a, dict) and a.get("name") == "check_summary.json"
                    and a.get("state") == "uploaded" for a in _items(release.get("assets")))
    })
    owner, name = summary_repository.split("/", 1)
    # Query exact refs together. An existing tag without a Release workflow is
    # different from a missing tag or an inaccessible repository.
    for start in range(0, len(tags), 50):
        batch = tags[start:start + 50]
        fields = []
        for index, tag in enumerate(batch):
            ref = f"refs/tags/{tag}"
            fields.append(f't{index}:object(expression:{json.dumps(ref)}) {{oid}}')
            for ext in ("yml", "yaml"):
                path = f"{ref}:.github/workflows/release.{ext}"
                fields.append(f'{ext}{index}:object(expression:{json.dumps(path)}) {{... on Blob {{text}}}}')
        query = ("query($owner:String!,$name:String!) {repository(owner:$owner,name:$name) {"
                 + " ".join(fields) + "}}")
        result = run_gh_api("POST", "graphql", {"query": query, "variables": {"owner": owner, "name": name}})
        body = result.data if isinstance(result.data, dict) else {}
        repo = (body.get("data") or {}).get("repository")
        if not result.ok or body.get("errors") or not isinstance(repo, dict):
            cause = result.message or str(body.get("errors") or "GitHub did not return the repository")
            facts["unknown_summary_policy"].append(f"{', '.join(batch)}: {cause}")
            continue
        for index, tag in enumerate(batch):
            if not repo.get(f"t{index}"):
                facts["unknown_summary_policy"].append(f"{tag}: release tag unavailable")
                continue
            for ext in ("yml", "yaml"):
                key = f"{ext}{index}"
                if key in repo and repo[key] is None:
                    continue
                blob = repo.get(key)
                try:
                    if not isinstance(blob, dict) or not isinstance(blob.get("text"), str):
                        raise ValueError("workflow contents unavailable")
                    workflow = yaml.safe_load(blob["text"])
                    if not isinstance(workflow, dict):
                        raise ValueError("workflow is not a mapping")
                except (ValueError, yaml.YAMLError) as exc:
                    facts["unknown_summary_policy"].append(f"{tag} release.{ext}: {exc}")
                    continue
                events = workflow.get("on", workflow.get(True))
                dispatch = events.get("workflow_dispatch") if isinstance(events, dict) else None
                inputs = dispatch.get("inputs") if isinstance(dispatch, dict) else None
                if not isinstance(inputs, dict) or not {"version", "source_commit"} <= inputs.keys():
                    continue
                jobs = workflow.get("jobs")
                if not isinstance(jobs, dict):
                    continue
                # Follow the summary from the producing job to the publication
                # job. Job IDs and the temporary Actions artifact name may differ.
                summaries: set[tuple[str, str]] = set()
                downloads: set[tuple[str, str]] = set()
                attaches_summary = False
                for job_id, job in jobs.items():
                    if not isinstance(job, dict) or not isinstance(job.get("steps"), list):
                        continue
                    needs = job.get("needs", [])
                    needs = [needs] if isinstance(needs, str) else needs
                    permissions = job.get("permissions", workflow.get("permissions"))
                    can_publish = permissions == "write-all" or (
                        isinstance(permissions, dict) and permissions.get("contents") == "write")
                    for step in job["steps"]:
                        if not isinstance(step, dict) or not isinstance(step.get("with"), dict):
                            continue
                        settings = step["with"]
                        action = str(step.get("uses", "")).partition("@")[0].lower()
                        if action in {"softprops/action-gh-release", "actions/upload-release-asset"}:
                            # These actions declare release attachments directly.
                            # An artifact retained only by Actions is not a release asset.
                            paths = settings.get("files" if action == "softprops/action-gh-release" else "asset_path")
                            if isinstance(paths, str) and any(
                                path.strip().rsplit("/", 1)[-1] == "check_summary.json" for path in paths.splitlines()
                            ) and settings.get("asset_name", "check_summary.json") == "check_summary.json":
                                attaches_summary = True
                        artifact = settings.get("name")
                        if not isinstance(artifact, str):
                            continue
                        if action == "actions/upload-artifact" and settings.get("if-no-files-found") == "error" and any(
                            path.strip().removeprefix("./") == ".ceratops/check_summary.json"
                            for path in str(settings.get("path", "")).splitlines()
                        ):
                            summaries.add((job_id, artifact))
                        if action == "actions/download-artifact" and can_publish and isinstance(needs, list):
                            downloads.update((producer, artifact) for producer in needs if isinstance(producer, str))
                if attaches_summary or summaries & downloads:
                    facts["missing_summaries"].append(f"{tag}: check_summary.json")
                    break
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
        str(item.get("tag_name")) for item in releases if isinstance(item, dict)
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
        if tag and tag not in tag_names:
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
    active: list[dict[str, Any]], expected_actors: list[Any], default_branch: str
) -> dict[str, Any]:
    text = json.dumps(active, sort_keys=True)
    return {
        "active": active,
        "expected_actors_present": all(str(actor) in text for actor in expected_actors),
        "pull_request_only_visible": bool(
            re.search(r"pull[_-]?request", text, re.IGNORECASE)
        ),
        "default_branch_target_visible": bool(
            re.search(
                r"(~DEFAULT_BRANCH|refs/heads/|ref_name|"
                + re.escape(default_branch)
                + r")",
                text,
                re.IGNORECASE,
            )
        ),
        "enforcement_rule_visible": bool(
            re.search(
                r"(required_status_checks|pull_request|required_deployments)",
                text,
                re.IGNORECASE,
            )
        ),
    }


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


def assess_workflow_triggers(
    workflows: dict[str, str], repository: str, main_branch: str
) -> dict[str, list[str]]:
    """Read workflow documents as data. Trace local reusable jobs from their calling PR.

    Evaluate only known event fields and comparisons. An opaque expression or an
    unreadable reusable workflow stays visible in the report. No job code runs.
    """
    findings: dict[str, set[str]] = {key: set() for key in (
        "push", "bot_jobs", "unknown", "combined_jobs", "full_check_jobs", "ineligible_ci",
    )}
    jobs_by_path: dict[str, dict[str, Any]] = {}
    reusable_workflows: set[str] = set()
    scenarios: list[tuple[str, str, str, str, str, str, tuple[tuple[str, str], ...]]] = []
    indirect = {"issue_comment", "workflow_run", "check_run", "check_suite"}
    for name, source in workflows.items():
        try:
            doc = yaml.safe_load(source)
        except yaml.YAMLError as exc:
            findings["unknown"].add(f"{name}: {exc}")
            continue
        if not isinstance(doc, dict) or ("on" in doc and True in doc):
            findings["unknown"].add(f"{name}: expected one workflow event declaration")
            continue
        events = doc.get("on", doc.get(True))  # PyYAML's unquoted YAML 1.1 "on" key
        if isinstance(events, str):
            events = {events: None}
        elif isinstance(events, list) and all(isinstance(key, str) for key in events):
            events = dict.fromkeys(events)
        if isinstance(events, dict) and "push" in events:
            findings["push"].add(name)
        if not isinstance(events, dict) or not events or not isinstance(doc.get("jobs"), dict):
            findings["unknown"].add(f"{name}: unreadable events or jobs")
            continue
        jobs_by_path[name] = doc["jobs"]
        if "workflow_call" in events:
            reusable_workflows.add(name)
        for event in (PR_PAYLOAD_EVENTS | indirect).intersection(events):
            filters = events[event] if events[event] is not None else {}
            if not isinstance(filters, dict):
                findings["unknown"].add(f"{name}: unreadable {event} filters")
                continue
            # The branch being audited holds the workflow. Its PR may target
            # any base allowed by this trigger, including a future branch.
            bases = filters.get("branches")
            if not isinstance(bases, list) or not bases or not all(
                isinstance(b, str) and re.fullmatch(r"[\w./-]+", b) for b in bases
            ):
                bases = ["any matching branch"]
            for base in bases:
                for bot in DEPENDENCY_PR_AUTHORS:
                    for actor, rerunner in (("", ""), (bot, bot), (bot, "<human>"), ("<human>", "<human>")):
                        scenarios.append((name, event, base, bot, actor, rerunner, ()))
            if event != "pull_request":
                continue
            allowed = True
            for key in ("branches", "branches-ignore"):
                if key not in filters:
                    continue
                patterns = filters[key]
                if not isinstance(patterns, list) or not all(
                    isinstance(item, str) and re.fullmatch(r"!?[A-Za-z0-9_./*?-]+", item) for item in patterns
                ):
                    findings["unknown"].add(f"{name}: unsupported {event}.{key} filter for {main_branch}")
                    allowed = False
                    break
                matched = False
                for pattern in patterns:
                    glob = pattern.removeprefix("!")
                    regex = "".join({"/**/": "/(?:.*/)?", "**/": "(?:.*/)?", "**": ".*", "*": "[^/]*",
                                     "?": "[^/]"}.get(token, re.escape(token))
                                    for token in re.findall(r"/\*\*/|\*\*/|\*\*|\*|\?|.", glob))
                    if re.fullmatch(regex, main_branch):
                        matched = not pattern.startswith("!")
                allowed &= matched if key == "branches" else not matched
            if allowed:
                types = filters.get("types", ["opened", "synchronize", "reopened"])
                if isinstance(types, list) and "synchronize" in types and "opened" in types:
                    for source in ("", "<fork>", "<other-branch>"):
                        scenarios.append((name, event, main_branch, "", source, "", ()))
                if filters.keys() & {"paths", "paths-ignore"}:
                    findings["unknown"].add(f"{name}: path filters can skip the combined pull request")

    # These are the GitHub expression forms the audit can prove. Tokenize quoted
    # strings before operators so that text in a string cannot act as a condition.
    tokens = re.compile(r"\s+|'(?:''|[^'])*'|[a-z_]\w*(?:\.(?:[\w-]+|\*))*|-?\d+(?:\.\d+)?"
                        r"|&&|\|\||==|!=|>=|<=|[!(),<>\[\]]", re.IGNORECASE)
    python_operators = {"&&": "and", "||": "or", "==": "==", "!=": "!=",
                        "(": "(", ")": ")", ",": ",", "!": "~", "true": "True", "false": "False"}
    expressions: dict[str, ast.expr | None] = {}
    while scenarios:
        name, event, base, author, actor, rerunner, chain = scenarios.pop()
        combined = not author and not actor
        other_pr = not author and bool(actor)
        ctx = {"github.event_name": event, "github.repository": repository}
        if actor or not author:
            ctx["github.actor"] = actor if author else "<human>"
            ctx["github.triggering_actor"] = rerunner if author else "<human>"
        if event in PR_PAYLOAD_EVENTS:
            ctx["github.event.pull_request.user.login"] = author or "<human>"
            ctx["github.event.pull_request.base.repo.full_name"] = repository
            if base != "any matching branch":
                ctx["github.base_ref"] = ctx["github.event.pull_request.base.ref"] = base
            if not author:
                source = "<other-branch>" if actor == "<other-branch>" else "release/local"
                ctx.update({
                    "github.event.pull_request.head.repo.full_name": "<fork>" if actor == "<fork>" else repository,
                    "github.event.pull_request.head.ref": source, "github.head_ref": source,
                })
        for job_name, job in jobs_by_path[name].items():
            label = f"{name} / {job_name} ({event} into {base})"
            if not isinstance(job, dict):
                findings["unknown"].add(f"{label}: job is not a mapping")
                continue
            expression = str(job.get("if", True)).strip()
            if expression.startswith("${{") and expression.endswith("}}"):
                expression = expression[3:-2].strip()
            if expression not in expressions:
                parts = tokens.findall(expression)
                parsed = None
                if "".join(parts) == expression:
                    translated = []
                    for part in (piece for piece in parts if not piece.isspace()):
                        lower = part.casefold()
                        if part.startswith("'"):
                            translated.append(repr(lower[1:-1].replace("''", "'")))
                        else:
                            translated.append(python_operators.get(lower, lower.replace(".*", "__all").replace(".", "__")))
                    try:
                        parsed = ast.parse(" ".join(translated), mode="eval").body
                    except (SyntaxError, RecursionError):
                        pass
                expressions[expression] = parsed
            tree = expressions[expression]
            values: dict[ast.AST, bool | str | tuple[str, ...] | None] = {}
            if tree is not None:
                for node in reversed(list(ast.walk(tree))):
                    value: bool | str | tuple[str, ...] | None = None
                    if isinstance(node, ast.Constant) and isinstance(node.value, (str, bool)):
                        value = node.value
                    elif isinstance(node, ast.Name):
                        raw = ctx.get(node.id.replace("__", "."))
                        value = raw.casefold() if raw is not None else None
                    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                        args = [values.get(arg) for arg in node.args]
                        if node.func.id == "always" and not args:
                            value = True
                        elif node.func.id == "fromjson" and len(args) == 1 and isinstance(args[0], str):
                            try:
                                items = json.loads(args[0])
                            except (ValueError, RecursionError):
                                items = None
                            if isinstance(items, list) and all(isinstance(item, str) for item in items):
                                value = tuple(items)
                        elif node.func.id == "contains" and len(args) == 2:
                            collection, item = args
                            if (isinstance(collection, tuple) and isinstance(item, str)
                                    and (item != "<human>" or set(collection) <= set(DEPENDENCY_PR_AUTHORS))):
                                value = item in collection
                    elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Invert):
                        operand = values.get(node.operand)
                        if isinstance(operand, bool):
                            value = not operand
                    elif (isinstance(node, ast.Compare) and len(node.ops) == 1
                          and isinstance(node.ops[0], (ast.Eq, ast.NotEq))):
                        a, b = values.get(node.left), values.get(node.comparators[0])
                        if isinstance(a, (bool, str)) and type(a) is type(b):
                            special = {a, b} & {"<human>", "<other-branch>"}
                            if not special or (special == {"<human>"} and bool({a, b} & set(DEPENDENCY_PR_AUTHORS))) or (
                                special == {"<other-branch>"} and "release/local" in (a, b)
                            ):
                                equal = a == b
                                value = equal if isinstance(node.ops[0], ast.Eq) else not equal
                    elif isinstance(node, ast.BoolOp):
                        operands = [values.get(item) for item in node.values]
                        decisive = isinstance(node.op, ast.Or)
                        if any(item is decisive for item in operands):
                            value = decisive
                        elif all(isinstance(item, bool) for item in operands):
                            value = not decisive
                    values[node] = value
            decision = values.get(tree) if tree is not None else None
            if not isinstance(decision, bool):
                subject = f" for PR author {author}" if author else ""
                if (author and event in PR_PAYLOAD_EVENTS and tree is not None
                        and not any(isinstance(node, ast.Name) and node.id == "github__event__pull_request__user__login"
                                    for node in ast.walk(tree))):
                    findings["bot_jobs"].add(f"{label}: the job condition does not exclude PR author {author}")
                else:
                    findings["unknown"].add(f"{label}{subject}: {expression}")
                continue
            full_check = (job_name == "repository-checks" or job.get("name") == "repository-checks"
                          or any(caller_job == "repository-checks" for _, caller_job in chain))
            if not decision:
                if combined and full_check:
                    findings["unknown"].add(f"{label}: the repository check is disabled on the combined PR")
                continue
            if author and event in PR_PAYLOAD_EVENTS:
                # A job that calls another workflow or waits for another job
                # still needs to exclude the author before it starts.
                findings["bot_jobs"].add(f"{label}: {author}")
            if job.get("needs"):
                findings["unknown"].add(f"{label}: startup depends on other job outcomes")
                continue
            called = job.get("uses")
            if isinstance(called, str):
                parents = {parent for parent, _ in chain} | {name}
                if called.startswith("./") and called[2:] in reusable_workflows and called[2:] not in parents:
                    hop = (name, "repository-checks" if full_check else str(job_name))
                    scenarios.append((called[2:], event, base, author, actor, rerunner, (*chain, hop)))
                else:
                    findings["unknown"].add(f"{label}: reusable workflow {called} requires review")
            elif combined:
                findings["combined_jobs"].add(label)
                if full_check:
                    findings["full_check_jobs"].add(label)
            elif other_pr:
                if full_check:
                    findings["ineligible_ci"].add(f"{label}: full repository checks can run from {actor}")
            elif event in indirect:
                findings["unknown"].add(f"{label}: this event may originate from a pull request")
    return {key: sorted(value) for key, value in findings.items()}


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
) -> dict[str, Any]:
    """Build one repository fact tree; no function dispatches on check IDs."""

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
    # with no local checkout. Equal blobs on main and release/local are read once.
    workflow_policy: dict[str, list[str]] = {}
    default_workflows: dict[str, str] | None = None
    default_setup = _result(
        fetched, "/repos/${owner}/${repo}/code-scanning/default-setup", parameters
    )
    if not repo.get("archived") and _uses_state_path(rules, "/repository/actions/pr_workflows/"):
        slug = f"{parameters['owner']}/{parameters['repo']}"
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
        blob_cache: dict[str, str] = {}
        for branch in dict.fromkeys((default_branch, "release/local")):
            if not branch:
                workflow_policy.setdefault("unknown", []).append("GitHub did not return the default branch")
                continue
            tree = tree_response if branch == default_branch else run_gh_api(
                "GET", f"/repos/{slug}/git/trees/{quote(branch, safe='')}?recursive=1"
            )
            if branch != default_branch and tree.status == 404:
                continue
            if (not tree.ok or not isinstance(tree.data, dict) or tree.data.get("truncated") is True
                    or not isinstance(tree.data.get("tree"), list)):
                workflow_policy.setdefault("unknown", []).append(
                    f"{branch}: {tree.message or 'GitHub did not return a complete file list'}"
                )
                continue
            files: dict[str, str] = {}
            for entry in tree.data["tree"]:
                if not isinstance(entry, dict) or not re.fullmatch(
                    r"\.github/workflows/[^/]+\.ya?ml", str(entry.get("path", ""))
                ):
                    continue
                name, sha = entry["path"], str(entry.get("sha") or "")
                if not sha or entry.get("type") != "blob" or entry.get("mode") == "120000":
                    workflow_policy.setdefault("unknown", []).append(f"{branch}: {name}: not a regular workflow file")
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
                        workflow_policy.setdefault("unknown", []).append(f"{branch}: {name}: {exc}")
                        continue
                files[name] = blob_cache[sha]
            if branch == default_branch:
                default_workflows = files
            assessed = assess_workflow_triggers(files, slug, default_branch)
            for key, items in assessed.items():
                workflow_policy.setdefault(key, []).extend(f"{branch}: {item}" for item in items)
            if not assessed["combined_jobs"]:
                workflow_policy.setdefault("missing_combined", []).append(branch)
            elif not assessed["full_check_jobs"]:
                workflow_policy.setdefault("unknown", []).append(
                    f"{branch}: eligible jobs found, but the repository’s full check job could not be identified"
                )
        for key in ("push", "bot_jobs", "unknown", "missing_combined", "ineligible_ci"):
            workflow_policy.setdefault(key, [])

    local_for_types = {**local, "files": paths}
    release_response = _result(fetched, "/repos/${owner}/${repo}/releases?per_page=100", parameters)
    releases = _items(release_response.data)
    check_summaries = _uses_state_path(rules, "/repository/release_assets/")
    release_assets = collect_release_assets(releases, summary_repository=(
        f"{parameters['owner']}/{parameters['repo']}" if check_summaries and release_response.ok else None
    ))
    if check_summaries and not release_response.ok:
        release_assets["unknown_summary_policy"].append(release_response.message or "GitHub release inventory unavailable")
    declared_artifact_types = [
        str(contract["artifact_type"])
        for contract in parameters.get("artifact_contracts", [])
        if isinstance(contract, dict)
        and contract.get("artifact_type")
        and contract.get("artifact_type") != "no_artifact"
    ]
    types = classify_repository(
        repo,
        local_for_types,
        topics,
        artifact_type_system,
        release_assets["latest_product_count"],
        declared_artifact_types,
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
    active_rulesets = _active_rulesets(rulesets_response.data)
    if active_rulesets and (
        _uses_state_path(rules, "/repository/rulesets/")
        or _uses_state_path(rules, "/repository/protection_facts/")
    ):
        details = []
        for ruleset in active_rulesets:
            ruleset_id = ruleset.get("id")
            if not ruleset_id:
                continue
            response = run_gh_api(
                "GET",
                f"/repos/{parameters['owner']}/{parameters['repo']}/rulesets/{ruleset_id}",
            )
            details.append(
                response.data
                if response.ok and isinstance(response.data, dict)
                else ruleset
            )
        active_rulesets = details or active_rulesets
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

    effective = _result(fetched, "/repos/${owner}/${repo}/rules/branches/${default_branch}?per_page=100", parameters)
    merge_policy = _merge_policy_facts(effective, protection)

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
    tags = _items(
        _result(fetched, "/repos/${owner}/${repo}/tags?per_page=100", parameters).data
    )
    confirmed_artifacts = set(types.get("artifact_surface", [])) - {"no_artifact"}
    confirmed_artifacts.update(declared_artifact_types)
    types["artifact_surface"] = sorted(confirmed_artifacts or {"no_artifact"})
    checks = {rule["id"]: rule for rule in rules}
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
    workflow_text = local.get("workflows", {}).get("text", "")
    dependabot_path = local.get("dependabot", {}).get("config_path")
    dependabot_text = (
        local.get("texts", {}).get(dependabot_path, "") if dependabot_path else ""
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
        fetched, "/repos/${owner}/${repo}/branches/release%2Flocal", parameters
    )
    release_rules = _result(
        fetched, "/repos/${owner}/${repo}/rules/branches/release%2Flocal?per_page=100",
        parameters,
    )
    # A failed lookup cannot establish that release/local is absent or protected.
    release_exists = None
    if release_branch.status == 404:
        release_exists = False
    elif (
        release_branch.ok
        and isinstance(release_branch.data, dict)
        and release_branch.data.get("name") == "release/local"
    ):
        release_exists = True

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
        "rulesets": {
            **_ruleset_facts(
                active_rulesets,
                parameters.get("expected_maintainer_bypass_actors", []),
                default_branch,
            ),
            "merge_policy": merge_policy,
        },
        "actions": {
            "event_policies": collect_actions_event_policies(fetched, parameters, rules, scope="repo"),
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
                "failed": [
                    item
                    for item in relevant_runs
                    if item.get("conclusion") != "success"
                ],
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
            "dependabot_label_referenced": "dependencies" in dependabot_text,
            "dependabot_label_exists": dependency_label.ok,
            "dependency_updates": {
                key: value for key, value in collect_dependency_coverage(
                    local, default_branch, is_fork=repo.get("fork") is True,
                    repository=f"{parameters['owner']}/{parameters['repo']}",
                ).items() if key not in {"owned_files", "outside_owned_scope"}
            },
            "workflow_write_all": local.get("workflows", {}).get(
                "permissions_write_all", []
            ),
            "workflow_text": workflow_text,
        },
        "release_assets": release_assets,
        "stale": {
            "pull_requests": {
                "inventory": pulls,
                "candidates": stale_pull_request_candidates(
                    pulls, stale_expected["stale_state.pull_requests"]
                ),
            },
            "branches": {
                "inventory": branches,
                "candidates": stale_branch_candidates(
                    branches,
                    pulls,
                    default_branch,
                    stale_expected["stale_state.branches"],
                ),
            },
            "tags": {
                "inventory": tags,
                "candidates": stale_tag_candidates(tags, releases),
            },
            "releases": {
                "inventory": releases,
                "candidates": stale_release_candidates(
                    releases, tags, stale_expected["stale_state.releases"]
                ),
            },
        },
    }
