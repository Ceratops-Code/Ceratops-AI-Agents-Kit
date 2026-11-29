"""Read inherited Actions policies and check declared workflow requirements.

Only GET requests are made. GitHub selects repository/organization applicability;
workflow-path conditions are applied here using Python's path-glob matcher.
Unknown or inaccessible policy data remains an error, never an empty policy set.
No account policy, workflow, credential, or local file is changed.
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from ..github_api import ApiResult, run_gh_api


def matches_workflow_selector(path: str, selector: Any) -> bool:
    """Match a documented include/exclude selector, rejecting unknown shapes."""
    if selector is None:
        return True
    if not isinstance(selector, dict) or set(selector) - {"include", "exclude"}:
        raise ValueError("unsupported workflow_path condition")
    included = selector.get("include", [])
    excluded = selector.get("exclude", [])
    for patterns in (included, excluded):
        if not isinstance(patterns, list) or not all(
            isinstance(pattern, str) and pattern for pattern in patterns
        ):
            raise ValueError("workflow_path patterns must be nonempty strings")
    if "~ALL" in excluded or ("~ALL" in included and len(included) != 1):
        raise ValueError("unsupported ~ALL workflow_path combination")
    if any("\\" in pattern or pattern.startswith(("/", "!"))
           for pattern in included + excluded):
        raise ValueError("unsupported workflow_path glob")
    target = PurePosixPath(path)
    return (
        not included or included == ["~ALL"]
        or any(target.full_match(pattern) for pattern in included)
    ) and not any(target.full_match(pattern) for pattern in excluded)


def assess_actions_event_policies(
    policies: list[dict[str, Any]], required_workflow_events: dict[str, list[str]],
) -> dict[str, Any]:
    """Compare policy facts with explicit requirements without inventing intent.

    Disabled policies do not restrict execution. Evaluate-mode denials are
    reported separately from enforced denials. Actor rules remain available for
    declared configuration comparison; they do not prove an actor is authorized.
    """
    result: dict[str, Any] = {
        "configuration": {}, "blocked_workflow_events": [],
        "evaluation_denials": [], "errors": [],
    }
    if not isinstance(required_workflow_events, dict) or any(
        not isinstance(path, str) or not path
        or not isinstance(events, list) or not events
        or not all(isinstance(event, str) and event for event in events)
        for path, events in required_workflow_events.items()
    ):
        result["errors"].append("required Actions workflow events must map paths to event lists")
        return result
    for policy in policies:
        identity = str(policy.get("id", ""))
        try:
            if not identity or identity in result["configuration"]:
                raise ValueError("missing or duplicate policy ID")
            enforcement = policy.get("enforcement")
            if enforcement not in {"active", "evaluate", "disabled"}:
                raise ValueError("unknown policy enforcement mode")
            conditions = policy.get("conditions", {})
            if not isinstance(conditions, dict):
                raise ValueError("policy conditions must be an object")
            matches_workflow_selector(".github/workflows/_scope.yml", conditions.get("workflow_path"))
            rules = policy.get("rules")
            if not isinstance(rules, list):
                raise ValueError("policy detail did not include rules")
            result["configuration"][identity] = {
                key: policy.get(key) for key in (
                    "name", "source_type", "source", "enforcement", "conditions", "rules",
                )
            }
            for rule in rules:
                if not isinstance(rule, dict) or rule.get("type") not in {
                    "restrict_action_events", "restrict_actions_actors",
                }:
                    raise ValueError("unsupported Actions policy rule")
                parameters = rule.get("parameters")
                if not isinstance(parameters, dict):
                    raise ValueError("policy rule parameters must be an object")
                if rule["type"] == "restrict_actions_actors":
                    if not isinstance(parameters.get("allowed_actors"), list):
                        raise ValueError("actor policy did not include allowed_actors")
                    continue
                allowed = parameters.get("allowed_events")
                if not isinstance(allowed, list) or not all(
                    isinstance(event, str) and event for event in allowed
                ):
                    raise ValueError("event policy did not include allowed_events")
                for path, events in required_workflow_events.items():
                    selected = matches_workflow_selector(path, conditions.get("workflow_path"))
                    if not selected or enforcement == "disabled":
                        continue
                    for event in sorted(set(events) - set(allowed)):
                        key = "blocked_workflow_events" if enforcement == "active" else "evaluation_denials"
                        result[key].append({"policy_id": identity, "workflow": path, "event": event})
        except ValueError as exc:
            result["errors"].append(f"policy {identity or '<missing>'}: {exc}")
    return result


def collect_actions_event_policies(
    fetched: dict[tuple[str, str], ApiResult], parameters: dict[str, Any],
    rules: list[dict[str, Any]], *, scope: str,
) -> dict[str, Any]:
    """Read an inherited policy list and its details only for selected assertions.

    Detail URLs must stay on GitHub's API and identify an Actions policy. A
    failed list/detail read preserves status and cause and blocks acceptance.
    Fresh calls read current service state; no execution progress is retained.
    """
    if scope not in {"org", "repo"}:
        raise ValueError(f"unsupported Actions policy scope: {scope}")
    prefix = "/organization/event_policies/" if scope == "org" else "/repository/actions/event_policies/"
    if not any(str(assertion.get("path", "")).startswith(prefix)
               for rule in rules for assertion in rule.get("assertions", [])):
        return {"available": False, "errors": []}
    target = f"orgs/{parameters['org_login']}" if scope == "org" else f"repos/{parameters['owner']}/{parameters['repo']}"
    endpoint = f"/{target}/actions/policies?per_page=100&has_parents=true"
    response = fetched.get(("GET", endpoint))
    if response is None:
        response = run_gh_api("GET", endpoint, paginate=True)
    failure: dict[str, Any] = {"available": False, "endpoint": endpoint, "errors": []}
    if not response.ok:
        failure["errors"].append({"endpoint": endpoint, "status": response.status, "message": response.message})
        return failure
    data = response.data
    if not isinstance(data, dict) or not isinstance(data.get("policies"), list):
        failure["errors"].append("GitHub did not return an Actions policy list")
        return failure
    listed = data["policies"]
    if data.get("total_count") != len(listed):
        failure["errors"].append("GitHub did not return the complete Actions policy list")
        return failure
    policies: list[dict[str, Any]] = []
    for item in listed:
        if not isinstance(item, dict) or type(item.get("id")) is not int or item["id"] <= 0:
            failure["errors"].append("Actions policy list contains an invalid identity")
            continue
        links = item.get("_links")
        link = links.get("self", {}) if isinstance(links, dict) else None
        address = link.get("href") if isinstance(link, dict) else None
        if not isinstance(address, str):
            failure["errors"].append(f"policy {item['id']}: missing authoritative detail URL")
            continue
        parsed = urlsplit(address)
        path = parsed.path
        if (parsed.scheme != "https" or parsed.netloc != "api.github.com" or parsed.query
                or parsed.fragment or not path.endswith(f"/actions/policies/{item['id']}")
                or not path.startswith(("/orgs/", "/repos/", "/enterprises/"))):
            failure["errors"].append(f"policy {item['id']}: unsupported detail URL")
            continue
        detail = run_gh_api("GET", path)
        if not detail.ok or not isinstance(detail.data, dict):
            failure["errors"].append({"endpoint": path, "status": detail.status, "message": detail.message})
            continue
        if detail.data.get("id") != item["id"]:
            failure["errors"].append(f"policy {item['id']}: detail identity disagrees with list")
            continue
        policies.append(detail.data)
    requirements = parameters.get("required_actions_workflow_events", {})
    # Organization checks share parameters with repository checks but cannot
    # apply a selected repository's workflow requirements across the whole org.
    result = assess_actions_event_policies(policies, requirements if scope == "repo" else {})
    result["errors"] = failure["errors"] + result["errors"]
    return {"available": not result["errors"], "endpoint": endpoint, **result}
