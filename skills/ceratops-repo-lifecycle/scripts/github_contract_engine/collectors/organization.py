"""Collect organization facts for contract evaluation."""

from __future__ import annotations

import hashlib
import urllib.request
from typing import Any

from ..github_api import ApiResult, substitute
from .collect_actions_policies import collect_actions_event_policies


def collect_organization(
    fetched: dict[tuple[str, str], ApiResult],
    parameters: dict[str, Any],
    rules: list[dict[str, Any]],
) -> dict[str, Any]:
    """Collect selected avatar and inherited Actions-policy facts without writes."""

    # The organization has no workflow files of its own. Repository collection
    # applies inherited policies to each targeted repository’s actual triggers.
    state = {"event_policies": collect_actions_event_policies(fetched, parameters, rules, scope="org", workflow_events={})}

    avatar_needed = any(
        str(assertion.get("path", "")).startswith("/organization/avatar/")
        for rule in rules
        for assertion in rule.get("assertions", [])
    )
    if not avatar_needed:
        return {**state, "avatar": {"collected": False}}
    endpoint = str(substitute("/orgs/${org_login}", parameters))
    response = fetched.get(("GET", endpoint))
    org = (
        response.data
        if response and response.ok and isinstance(response.data, dict)
        else {}
    )
    avatar_url = org.get("avatar_url")
    if not avatar_url:
        return {
            **state,
            "avatar": {
                "collected": False,
                "error": "organization response has no avatar_url",
            }
        }
    try:
        request = urllib.request.Request(
            str(avatar_url),
            headers={"User-Agent": "ceratops-github-contract-validator"},
        )
        with urllib.request.urlopen(request, timeout=30) as stream:
            content = stream.read()
            content_type = stream.headers.get("Content-Type")
        return {
            **state,
            "avatar": {
                "collected": True,
                "url": avatar_url,
                "content_type": content_type,
                "bytes": len(content),
                "sha256": hashlib.sha256(content).hexdigest().upper(),
            }
        }
    except Exception as exc:
        return {**state, "avatar": {"collected": False, "url": avatar_url, "error": str(exc)}}
