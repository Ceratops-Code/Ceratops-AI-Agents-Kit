"""Exercise policy facts and the deterministic-to-review handoff without GitHub writes."""

from __future__ import annotations

import copy
import importlib
import json
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest

from tests.repository_lifecycle.support import REPOSITORY_LIFECYCLE_SCRIPTS


@pytest.mark.parametrize("scope", ["org", "repo"])
@pytest.mark.parametrize("interruption", [None, "before_list", "after_list", "after_detail"])
def test_policy_collection_is_read_only_and_repeatable(monkeypatch, scope, interruption):
    monkeypatch.syspath_prepend(str(REPOSITORY_LIFECYCLE_SCRIPTS))
    policies = importlib.import_module("github_contract_engine.collectors.collect_actions_policies")
    api = importlib.import_module("github_contract_engine.github_api")
    parameters = {"org_login": "owner", "owner": "owner", "repo": "project"}
    required = {} if scope == "org" else {".github/workflows/check.yml": ["push"]}
    prefix = "/organization/event_policies/" if scope == "org" else "/repository/actions/event_policies/"
    rules = [{"assertions": [{"path": prefix + "available"}]}]
    endpoint = "/enterprises/example/actions/policies/7"
    listed = api.ApiResult(True, "GET", "list", data={
        "total_count": 1, "policies": [{"id": 7, "_links": {
            "self": {"href": "https://api.github.com" + endpoint},
        }}],
    })
    detail = api.ApiResult(True, "GET", endpoint, data={
        "id": 7, "name": "Inherited policy", "source_type": "Enterprise",
        "source": "example", "enforcement": "active", "conditions": {},
        "rules": [{"type": "restrict_action_events", "parameters": {
            "allowed_events": ["pull_request"],
        }}],
    })
    interrupted_reads = {
        "before_list": [KeyboardInterrupt()],
        "after_list": [listed, KeyboardInterrupt()],
        "after_detail": [listed, detail],
    }
    if interruption:
        with mock.patch.object(policies, "run_gh_api", side_effect=interrupted_reads[interruption]) as calls:
            with pytest.raises(KeyboardInterrupt):
                policies.collect_actions_event_policies({}, parameters, rules, scope=scope, workflow_events=required)
                raise KeyboardInterrupt()
            assert all(call.args[0] == "GET" for call in calls.call_args_list)
    outcomes = []
    for _ in range(2):
        with mock.patch.object(policies, "run_gh_api", side_effect=[listed, detail]) as calls:
            outcomes.append(policies.collect_actions_event_policies({}, parameters, rules, scope=scope, workflow_events=required))
            assert len(calls.call_args_list) == 2
            assert all(call.args[0] == "GET" for call in calls.call_args_list)
            assert calls.call_args_list[1].args[1] == endpoint
    assert outcomes[0] == outcomes[1]
    assert outcomes[0]["available"] is True
    assert bool(outcomes[0]["blocked_workflow_events"]) == (scope == "repo")
    assert outcomes[0]["configuration"]["7"]["source_type"] == "Enterprise"
    for response in (
        api.ApiResult(False, "GET", "list", status=403, message="policy access denied"),
        api.ApiResult(True, "GET", "list", data={"total_count": 2, "policies": []}),
    ):
        with mock.patch.object(policies, "run_gh_api", return_value=response):
            result = policies.collect_actions_event_policies({}, parameters, rules, scope=scope, workflow_events=required)
        assert result["available"] is False and result["errors"]
    for changed in ("foreign_url", "wrong_id", "missing_rules", "detail_access", "malformed_links"):
        list_copy, detail_copy = copy.deepcopy(listed), copy.deepcopy(detail)
        if changed == "foreign_url":
            list_copy.data["policies"][0]["_links"]["self"]["href"] = "https://example.invalid/actions/policies/7"
        elif changed == "wrong_id":
            detail_copy.data["id"] = 9
        elif changed == "malformed_links":
            list_copy.data["policies"][0]["_links"] = "unusable"
        elif changed == "missing_rules":
            del detail_copy.data["rules"]
        else:
            detail_copy = api.ApiResult(False, "GET", endpoint, status=404, message="detail unavailable")
        with mock.patch.object(policies, "run_gh_api", side_effect=[list_copy, detail_copy]) as calls:
            result = policies.collect_actions_event_policies({}, parameters, rules, scope=scope, workflow_events=required)
        assert result["available"] is False and result["errors"]
        if changed == "foreign_url":
            assert calls.call_count == 1
    process = SimpleNamespace(returncode=0, stdout=json.dumps([
        {"total_count": 2, "policies": [{"id": 7}]},
        {"total_count": 2, "policies": [{"id": 8}]},
    ]), stderr="")
    with mock.patch.object(api, "run_github_command", return_value=process):
        combined = api.run_gh_api("GET", "/orgs/owner/actions/policies", paginate=True)
    assert [item["id"] for item in combined.data["policies"]] == [7, 8]


@pytest.mark.parametrize("mode", ["active", "evaluate", "disabled", "unknown"])
@pytest.mark.parametrize("selector,selected", [
    (None, True), ({"include": ["~ALL"], "exclude": []}, True),
    ({"include": [".github/workflows/*.yml"], "exclude": []}, True),
    ({"include": [], "exclude": ["**/validate.yml"]}, False),
    ({"include": ["**/release.yml"], "exclude": []}, False),
])
def test_policy_rules_match_declared_workflows(monkeypatch, mode, selector, selected):
    monkeypatch.syspath_prepend(str(REPOSITORY_LIFECYCLE_SCRIPTS))
    policies = importlib.import_module("github_contract_engine.collectors.collect_actions_policies")
    document = {"id": 7, "enforcement": mode, "conditions": {"workflow_path": selector},
                "rules": [{"type": "restrict_action_events", "parameters": {"allowed_events": ["push"]}}]}
    required = {".github/workflows/validate.yml": ["pull_request"]}
    result = policies.assess_actions_event_policies([document], required)
    assert bool(result["errors"]) == (mode == "unknown")
    assert bool(result["blocked_workflow_events"]) == (selected and mode == "active")
    assert bool(result["evaluation_denials"]) == (selected and mode == "evaluate")
    invalid: dict[str, Any]
    for invalid in ({"include": ["~ALL", "*.yml"]}, {"include": "*.yml"}, {"unknown": []}):
        with pytest.raises(ValueError):
            policies.matches_workflow_selector(".github/workflows/validate.yml", invalid)
    broken = {**document, "enforcement": "active", "rules": [{"type": "future_rule"}]}
    assert policies.assess_actions_event_policies([broken], {})["errors"]
    assert policies.assess_actions_event_policies([document], {"file": "pull_request"})["errors"]


def test_review_collection_reuses_deterministic_results(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(REPOSITORY_LIFECYCLE_SCRIPTS))
    collector = importlib.import_module("github_contract_engine.collect_non_deterministic_evidence")
    comparison = importlib.import_module("github_contract_engine.compare_states")
    contracts = REPOSITORY_LIFECYCLE_SCRIPTS.parent / "references/contracts"
    machine = json.loads((contracts / "github-repo-deterministic-contract.json").read_text(encoding="utf-8"))
    review_name = machine["non_deterministic_review_file"]
    review = json.loads((contracts / review_name).read_text(encoding="utf-8"))
    machine_path, review_path = tmp_path / "repo.json", tmp_path / review_name
    machine_path.write_text(json.dumps(machine), encoding="utf-8")
    review_path.write_text(json.dumps(review), encoding="utf-8")
    args = SimpleNamespace(repo="owner/project", local_repo_path=None, param=[],
                           github_contract=str(machine_path),
                           code_contract=str(contracts / "code-repo-deterministic-contract.json"),
                           artifact_contract=str(contracts / "artifact-deterministic-contract.json"))
    repo = {"name": "project", "archived": False, "visibility": "public", "owner": {"type": "User"}}
    observed: dict[str, Any] = {"repo": repo, "repository": {"repo": repo, "types": {
        "workflow_surface": ["has_workflows"],
    }, "actions": {"event_policies": {"applicable": True, "available": False, "errors": ["access denied"],
        "configuration": {}, "blocked_workflow_events": [], "evaluation_denials": []}}},
        "parameters": {}, "local": {}, "api": {}}
    observed["type"] = observed["repository"]["types"]
    for _ in range(2):
        with mock.patch.object(collector, "collect_observed_states", return_value=observed) as reads:
            with mock.patch.object(collector, "compare_states", wraps=comparison.compare_states) as compare:
                result = collector.repo_or_artifact_evidence(args, "repo")
        assert reads.call_count == compare.call_count == 1
        ids = result["nd_checks"]["ND.github.actions-policy-fit"]["deterministic_check_ids"]
        assert "actions.event_policies" in ids
        failures = [finding for finding in result["deterministic_results"]["findings"]
                    if finding["check_id"] == "actions.event_policies" and finding["level"] == "ERROR"]
        assert failures
        assert all(finding["kind"] == "collection_error" for finding in failures)
        assert all(finding["source_error"]["errors"] == ["access denied"] for finding in failures)
        assert result["observed_states"] is observed
    args.param = ["unrecognized_policy_setting=[]"]
    with pytest.raises(ValueError, match="undeclared contract parameter"):
        collector.repo_or_artifact_evidence(args, "repo")
    args.param = []
    for invalid in (["missing.check"], ["actions.event_policies", "actions.event_policies"]):
        review["checks"][0]["deterministic_check_ids"] = invalid
        review_path.write_text(json.dumps(review), encoding="utf-8")
        with pytest.raises(ValueError, match="invalid AI-review check mapping"):
            collector._load_nd_contract(str(machine_path), machine)


@pytest.mark.parametrize("method", ["POST", "PATCH", "PUT", "DELETE"])
def test_audit_collection_rejects_mutating_requests(monkeypatch, method):
    monkeypatch.syspath_prepend(str(REPOSITORY_LIFECYCLE_SCRIPTS))
    engine = importlib.import_module("github_contract_engine.collect_observed_states")
    desired = {"parameters": {"owner": "owner", "repo": "project"},
               "requests": [{"method": method, "endpoint": "/repos/owner/project", "covers_checks": ["probe"]}],
               "rules": [{"id": "probe", "method": method, "endpoint": "/repos/owner/project"}]}
    for _ in range(2):
        with mock.patch.object(engine, "run_gh_api") as calls:
            with pytest.raises(ValueError, match="contract collection forbids"):
                engine._fetch_all(desired)
        calls.assert_not_called()
