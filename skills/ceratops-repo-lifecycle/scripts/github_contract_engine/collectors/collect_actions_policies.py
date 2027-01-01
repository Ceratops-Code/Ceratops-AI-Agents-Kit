"""Read inherited Actions policies and check declared workflow requirements.

Only GET requests are made. GitHub selects repository/organization applicability;
workflow-path conditions are applied here using Python's path-glob matcher.
Unknown or inaccessible policy data remains an error, never an empty policy set.
No account policy, workflow, credential, or local file is changed.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import yaml
from ceratops_repo_compatibility_engine.compatibility_contract import (
    DEPENDENCY_PR_AUTHORS,
    PR_PAYLOAD_EVENTS,
    PULL_REQUEST_AUTHOR_CONDITION,
    template_path,
)

from ..github_api import ApiResult, run_gh_api


def assess_workflow_triggers(
    workflows: dict[str, str], repository: str, main_branch: str, *, policy: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Read workflow documents as data. Trace local reusable jobs from their calling PR.

    Evaluate only known event fields and comparisons. An opaque expression or an
    unreadable reusable workflow stays visible in the report. No job code runs.
    """
    findings: dict[str, set[str]] = {key: set() for key in (
        "push", "bot_jobs", "unknown", "combined_jobs", "full_check_jobs", "ineligible_ci",
        "invalid_workflow_titles", "invalid_check_job_ids", "invalid_check_names", "excluded_target_jobs",
        "invalid_release_source_jobs",
    )}
    expected_title = (policy or {}).get("repository_workflow_title")
    check_id = (policy or {}).get("repository_check_job_id", "repository-checks")
    expected_name = (policy or {}).get("repository_check_name")
    excluded_target = (policy or {}).get("excluded_pr_target")
    source_id = (policy or {}).get("release_source_job_id")
    source_job = None
    if source_id:
        # Compare the parsed job, including its failure step. A matching name
        # alone cannot prove that a fork or a different branch will fail.
        template = template_path("workflow").read_text(encoding="utf-8")
        rendered = template.replace("__PULL_REQUEST_AUTHOR_CONDITION__", PULL_REQUEST_AUTHOR_CONDITION)
        source_job = yaml.safe_load(rendered)["jobs"][source_id]
    workflow_events: dict[str, list[str]] = {}
    event_errors: list[str] = []
    jobs_by_path: dict[str, dict[str, Any]] = {}
    reusable_workflows: set[str] = set()
    scenarios: list[tuple[str, str, str, str, str, str, tuple[tuple[str, str], ...]]] = []
    indirect = {"issue_comment", "workflow_run", "check_run", "check_suite"}
    for name, source in workflows.items():
        try:
            doc = yaml.safe_load(source)
        except (yaml.YAMLError, RecursionError) as exc:
            event_errors.append(f"{name}: {exc}")
            continue
        if not isinstance(doc, dict) or ("on" in doc and True in doc):
            event_errors.append(f"{name}: expected one workflow event declaration")
            continue
        events = doc.get("on", doc.get(True))  # PyYAML's unquoted YAML 1.1 "on" key
        if isinstance(events, str):
            events = {events: None}
        elif isinstance(events, list) and all(isinstance(key, str) for key in events):
            events = dict.fromkeys(events)
        if (not isinstance(events, dict) or not events
                or not all(isinstance(key, str) and key for key in events)
                or not isinstance(doc.get("jobs"), dict)):
            event_errors.append(f"{name}: unreadable events or jobs")
            continue
        workflow_events[name] = sorted(events)
        if "push" in events:
            findings["push"].add(name)
        jobs_by_path[name] = doc["jobs"]
        check = doc["jobs"].get(check_id)
        if source_id and check_id in doc["jobs"] and PR_PAYLOAD_EVENTS.intersection(events):
            if doc["jobs"].get(source_id) != source_job:
                findings["invalid_release_source_jobs"].add(
                    f"{name}: {source_id} must fail PRs to {main_branch} from another branch or fork "
                    "in a separate job without checkout"
                )
        if expected_title and (name == ".github/workflows/validate.yml" or check_id in doc["jobs"]):
            title = doc.get("name", "<missing>")
            if title != expected_title:
                findings["invalid_workflow_titles"].add(f"{name}: expected {expected_title}, found {title}")
            if not isinstance(check, dict):
                observed_ids = ", ".join(sorted(map(str, doc["jobs"]))) or "<missing>"
                findings["invalid_check_job_ids"].add(f"{name}: expected {check_id}, found {observed_ids}")
        if expected_name and isinstance(check, dict):
            display = check.get("name", check_id)
            matrix = (check.get("strategy") or {}).get("matrix") if isinstance(check.get("strategy"), dict) else None
            # The two required OS checks need distinct GitHub status names.
            os_matrix = isinstance(matrix, dict) and isinstance(matrix.get("os"), list) and len(matrix["os"]) > 1
            required_name = expected_name + " (${{ matrix.os }})" if os_matrix else expected_name
            if display != required_name:
                findings["invalid_check_names"].add(
                    f"{name} / {check_id}: expected {required_name}, found {display}"
                )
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
            if event not in {"pull_request", "pull_request_target"}:
                continue
            targets = {main_branch, excluded_target} if excluded_target else {main_branch}
            for key in ("branches", "branches-ignore"):
                if key not in filters:
                    continue
                patterns = filters[key]
                if not isinstance(patterns, list) or not all(
                    isinstance(item, str) and re.fullmatch(r"!?[A-Za-z0-9_./*?-]+", item) for item in patterns
                ):
                    findings["unknown"].add(f"{name}: unsupported {event}.{key} filter for {main_branch}")
                    targets.clear()
                    break
                for target in tuple(targets):
                    matched = False
                    for pattern in patterns:
                        glob = pattern.removeprefix("!")
                        regex = "".join({"/**/": "/(?:.*/)?", "**/": "(?:.*/)?", "**": ".*", "*": "[^/]*",
                                         "?": "[^/]"}.get(token, re.escape(token))
                                        for token in re.findall(r"/\*\*/|\*\*/|\*\*|\*|\?|.", glob))
                        if re.fullmatch(regex, target):
                            matched = not pattern.startswith("!")
                    if matched == (key == "branches-ignore"):
                        targets.remove(target)
            if excluded_target and excluded_target in targets:
                for source in ("<other-branch>", "<fork>"):
                    scenarios.append((name, event, excluded_target, "", source, "", ()))
            if event == "pull_request" and main_branch in targets:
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
        excluded_pr = bool(excluded_target and base == excluded_target and not author)
        combined = not author and not actor and not excluded_pr
        other_pr = not author and bool(actor) and not excluded_pr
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
                source = "<other-branch>" if actor == "<other-branch>" else "integ"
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
                                special == {"<other-branch>"} and "integ" in (a, b)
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
            full_check = job_name == check_id or any(caller_job == check_id for _, caller_job in chain)
            if not decision:
                if combined and full_check:
                    findings["unknown"].add(f"{label}: the repository check is disabled on the combined PR")
                continue
            if author and event in PR_PAYLOAD_EVENTS:
                # A job that calls another workflow or waits for another job
                # still needs to exclude the author before it starts.
                findings["bot_jobs"].add(f"{label}: {author}")
            if excluded_pr:
                findings["excluded_target_jobs"].add(label)
                continue
            if job.get("needs"):
                findings["unknown"].add(f"{label}: startup depends on other job outcomes")
                continue
            called = job.get("uses")
            if isinstance(called, str):
                parents = {parent for parent, _ in chain} | {name}
                if called.startswith("./") and called[2:] in reusable_workflows and called[2:] not in parents:
                    hop = (name, check_id if full_check else str(job_name))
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
    findings["unknown"].update(event_errors)
    return {**{key: sorted(value) for key, value in findings.items()},
            "workflow_events": workflow_events, "event_errors": event_errors}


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
    reported separately from enforced denials. Actor restrictions are evidence
    for review, since a workflow declaration cannot establish the invoking user.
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
                    actors = parameters.get("allowed_actors")
                    if not isinstance(actors, list) or not all(
                        isinstance(actor, dict) and isinstance(actor.get("type"), str)
                        and actor["type"] and type(actor.get("id")) is int and actor["id"] > 0
                        for actor in actors
                    ):
                        raise ValueError("actor policy is missing usable allowed_actors")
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
    rules: list[dict[str, Any]], *, scope: str, workflow_events: dict[str, list[str]],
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
    result = assess_actions_event_policies(policies, workflow_events)
    result["errors"] = failure["errors"] + result["errors"]
    return {"available": not result["errors"], "endpoint": endpoint, "workflow_events": workflow_events, **result}
