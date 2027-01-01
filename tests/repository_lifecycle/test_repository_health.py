"""Behavior tests for skill-owned repository scope and batch health execution."""

from __future__ import annotations

import base64
import concurrent.futures
import csv
import importlib.util
import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from typing import Any
from unittest import mock
from urllib.error import HTTPError

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
HEALTH_TARGETS_PATH = REPO_ROOT / 'skills/ceratops-repo-lifecycle/scripts/audit_repository_health.py'

def load_module(name: str, path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load {path}")
    module = importlib.util.module_from_spec(spec)
    module_directory = str(path.parent)
    sys.path.insert(0, module_directory)
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(module_directory)
    return module


health_targets = load_module('audit_repository_health', HEALTH_TARGETS_PATH)
repository_scopes = sys.modules['collect_repository_targets']


class RepositoryHealthTests(unittest.TestCase):
    """Exercise scope selection, contract isolation, evidence, and exact cleanup."""

    git: str

    @classmethod
    def setUpClass(cls) -> None:
        git = shutil.which("git")
        if git is None:
            raise unittest.SkipTest("Git is required for repository preflight tests")
        cls.git = git


    def init_repo(self, parent: pathlib.Path, name: str = "repository") -> pathlib.Path:
        repo = parent / name
        repo.mkdir()
        subprocess.run(
            [self.git, "init", "--quiet", str(repo)],
            check=True,
            capture_output=True,
        )
        return repo


    def health_config(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = pathlib.Path(temporary.name)
        scopes = root / 'scopes.json'
        scopes.write_text(json.dumps({'version': 1, 'default_owner': 'Ceratops-Code', 'scopes': [{'login': 'Ceratops-Code', 'kind': 'organization', 'visibility': 'all'}]}), encoding='utf-8')
        targets = root / 'targets.json'
        targets.write_text('{}', encoding='utf-8')
        return health_targets.load_config(targets, scopes)

    def test_health_reports_active_repository_branch_and_workflow_policies(self) -> None:
        scripts = HEALTH_TARGETS_PATH.parent
        with mock.patch.object(sys, "path", [str(scripts), *sys.path]):
            from github_contract_engine.collectors.repository import (
                assess_workflow_triggers,
                collect_repository,
            )
            from github_contract_engine.compare_states import compare_states
            from github_contract_engine.compose_desired_state import (
                compose_desired_state,
                repo_subset_ids,
            )
            from github_contract_engine.github_api import ApiResult

        contract_path = scripts.parent / "references" / "contracts" / "github-repo-deterministic-contract.json"
        contract = json.loads(contract_path.read_text(encoding="utf-8"))
        desired = compose_desired_state(
            {"repo": str(contract_path)},
            {"owner": "example", "repo": "project", "default_branch": "main"},
            repo_subset_ids({"repo": contract}, "health"),
        )
        desired["rules"] = [rule for rule in desired["rules"] if rule["id"] == "repo.merge_settings"]
        self.assertEqual(len(desired["rules"]), 1)

        for archived, fork, enabled, warns in (
            (False, False, False, False),
            (False, False, True, True),
            (False, True, False, False),
            (False, True, True, True),
            (True, False, True, False),
        ):
            with self.subTest(archived=archived, fork=fork, enabled=enabled):
                observed = {
                    "repo": {"archived": archived, "fork": fork, "visibility": "public"},
                    "repository": {"repo": {"delete_branch_on_merge": enabled}},
                }
                result = compare_states(observed, desired)
                levels = [
                    finding["level"]
                    for finding in result["findings"]
                    if finding["path"] == "/repository/repo/delete_branch_on_merge"
                ]
                self.assertEqual(levels, ["WARN"] if warns else [])

        from github_contract_engine.collectors.local_repository import (
            collect_local_repository,
        )
        code_path = scripts.parent / "references/contracts/code-repo-deterministic-contract.json"
        code_contract = json.loads(code_path.read_text(encoding="utf-8"))
        rule = next(item for item in code_contract["checks"] if item["id"] == "content.repository_validation")
        for repository, marker, declared, workflow, configuration_only in (
            ("Ceratops-Code/renovate-config", True, False, True, True),
            ("RomanOstr/renovate-config", True, False, True, True),
            ("example/renovate-config", True, False, True, False),
            ("RomanOstr/application", True, False, True, False),
            ("RomanOstr/renovate-config", False, False, True, False),
            ("RomanOstr/renovate-config", True, True, True, False),
            ("RomanOstr/renovate-config", True, False, False, True),
        ):
            with self.subTest(repository=repository, marker=marker, declared=declared, workflow=workflow), tempfile.TemporaryDirectory() as temporary:
                root = pathlib.Path(temporary)
                if marker:
                    (root / "org-inherited-config.json").write_text("{}", encoding="utf-8")
                if workflow:
                    path = root / ".github/workflows/validate.yml"
                    path.parent.mkdir(parents=True)
                    path.write_text("jobs: {checks: {steps: [{run: 'npm --prefix scripts run check'}]}}", encoding="utf-8")
                if declared:
                    path = root / ".ceratops/sdlc/sdlc.yml"
                    path.parent.mkdir(parents=True)
                    path.write_text("invalid: declaration", encoding="utf-8")
                for _ in range(2):
                    local = collect_local_repository(str(root), [rule], repository=repository)
                    self.assertEqual(local["compatibility"]["applicable"], not configuration_only)
                    facts = local["repository_validation"]
                    self.assertEqual(facts.get("sdlc_required", True), not configuration_only)
                    self.assertEqual(facts["valid"], configuration_only and workflow)
                    compared = compare_states(
                        {"local": local, "local_repo_path": str(root)},
                        compose_desired_state(
                            {"code": str(code_path)},
                            {"owner": repository.split("/")[0], "repo": repository.split("/")[1], "local_repo_path": str(root)},
                            {"code": {rule["id"]}},
                        ),
                    )
                    errors = [item for item in compared["findings"] if item["level"] == "ERROR"]
                    self.assertEqual(bool(errors), not (configuration_only and workflow))

        filename = ".github/workflows/test.yml"
        policy = next(item["collection"] for item in contract["checks"]
                      if item["id"] == "actions.pull_request_workflow_policy")
        workflow_path = ".github/workflows/validate.yml"
        standard = ("name: Validate\non: pull_request\njobs:\n  repository-checks:\n"
                    "    name: validate-repository\n    runs-on: ubuntu-latest\n")
        for title, job_id in (("Validate", "repository-checks"), ("Repository checks", "repository-checks"),
                              ("Validate", "repo-check"), ("Renovate configuration", "validate-repository")):
            source = standard.replace("name: Validate", f"name: {title}").replace("repository-checks:", f"{job_id}:")
            result = assess_workflow_triggers({workflow_path: source}, "owner/repo", "main", policy=policy)
            self.assertEqual(bool(result["invalid_workflow_titles"]), title != "Validate")
            self.assertEqual(bool(result["invalid_check_job_ids"]), job_id != "repository-checks")
            self.assertEqual(bool(result["full_check_jobs"]), job_id == "repository-checks")
            self.assertEqual(bool(result["invalid_release_source_jobs"]), job_id == "repository-checks")
        workflow_text = (REPO_ROOT / workflow_path).read_text(encoding="utf-8")
        for original, replacement, invalid in (
            ("", "", False),
            ("exit 1", "exit 0", True),
            ("github.head_ref != 'integ' || ", "", True),
            ("github.event.pull_request.head.repo.full_name != github.repository", "false", True),
        ):
            result = assess_workflow_triggers(
                {workflow_path: workflow_text.replace(original, replacement)}, "owner/repo", "main", policy=policy
            )
            self.assertEqual(bool(result["invalid_release_source_jobs"]), invalid)
            self.assertEqual(result["ineligible_ci"], [])
        unsafe = workflow_text.replace("github.head_ref == 'integ' && ", "")
        result = assess_workflow_triggers({workflow_path: unsafe}, "owner/repo", "main", policy=policy)
        self.assertTrue(result["ineligible_ci"])
        unrelated = "name: Release\non: workflow_dispatch\njobs: {publish: {runs-on: ubuntu-latest}}"
        result = assess_workflow_triggers({".github/workflows/release.yml": unrelated}, "owner/repo", "main", policy=policy)
        self.assertEqual(result["invalid_workflow_titles"] + result["invalid_check_job_ids"], [])
        for trigger, starts_on_integ in (
            ("pull_request", True), ("pull_request: {branches: [main, integ]}", True),
            ("pull_request: {branches: ['**', '!integ']}", False),
            ("pull_request: {branches-ignore: [integ]}", False),
            ("pull_request: {branches: [main]}", False),
            ("pull_request_target: {branches: [integ]}", True),
            ("workflow_dispatch", False),
        ):
            header = f"on:\n  {trigger}" if ":" in trigger else f"on: {trigger}"
            source = f"{header}\njobs:\n  repository-checks:\n    name: wrong\n    runs-on: ubuntu-latest\n"
            result = assess_workflow_triggers({filename: source}, "owner/repo", "main", policy=policy)
            self.assertEqual(bool(result["excluded_target_jobs"]), starts_on_integ, trigger)
            self.assertIn("expected validate-repository, found wrong", result["invalid_check_names"][0])
            gated = source.replace("name: wrong", "name: validate-repository\n    if: github.base_ref == 'main'")
            result = assess_workflow_triggers({filename: gated}, "owner/repo", "main", policy=policy)
            self.assertEqual(result["excluded_target_jobs"] + result["invalid_check_names"], [])
        matrix = """on: pull_request
jobs:
  repository-checks:
    name: validate-repository (${{ matrix.os }})
    strategy: {matrix: {os: [ubuntu-latest, windows-latest]}}
    if: github.base_ref == 'main'
"""
        result = assess_workflow_triggers({filename: matrix}, "owner/repo", "main", policy=policy)
        self.assertEqual(result["invalid_check_names"], [])
        authors = ("dependabot", "dependabot[bot]", "renovate", "renovate[bot]")
        author_guard = "!contains(fromJSON('" + json.dumps(authors) + "'), github.event.pull_request.user.login)"
        for header in ("on: push", "'on': [push, pull_request]", '"on": {push: {tags: ["v*"]}}',
                       'on: {push: {branches: [main]}}'):
            with self.subTest(header=header):
                report = assess_workflow_triggers(
                    {filename: header + "\njobs:\n  ci:\n    runs-on: ubuntu-latest\n    steps: [{run: test}]\n"},
                    "owner/repo", "main",
                )
                self.assertEqual(report["push"], [filename])
        reusable = ".github/workflows/called.yml"
        original = ("on: [pull_request, pull_request_target]\njobs:\n  route:\n"
                    "    uses: ./.github/workflows/called.yml\n")
        called = ("on: workflow_call\njobs:\n  checks:\n    runs-on: ubuntu-latest\n"
                  "    if: github.actor != 'dependabot[bot]' && github.actor != 'renovate[bot]'\n"
                  "    steps: [{run: test}]\n")
        for _ in range(2):
            result = assess_workflow_triggers({filename: original, reusable: called}, "owner/repo", "main")
            for bot in authors:
                self.assertTrue(any(f"into any matching branch): {bot}" in item for item in result["bot_jobs"]))
            guarded_call = original.replace("    uses:", f"    if: >-\n      {author_guard}\n    uses:")
            changed = called.replace("github.actor != 'dependabot[bot]' && github.actor != 'renovate[bot]'",
                                     author_guard).replace("    if: !", "    if: >-\n      !")
            result = assess_workflow_triggers({filename: guarded_call, reusable: changed}, "owner/repo", "main")
            self.assertEqual(result["bot_jobs"], [])
            self.assertEqual(result["unknown"], [])
            self.assertTrue(result["combined_jobs"])
            hidden = changed.replace(author_guard, "contains(vars.allowed, github.actor)")
            result = assess_workflow_triggers({filename: guarded_call, reusable: hidden}, "owner/repo", "main")
            self.assertTrue(result["unknown"])
            self.assertEqual(result["combined_jobs"], [])
            unavailable = changed.replace("on: workflow_call", "on: workflow_dispatch")
            result = assess_workflow_triggers({filename: guarded_call, reusable: unavailable}, "owner/repo", "main")
            self.assertTrue(result["unknown"])
            self.assertEqual(result["combined_jobs"], [])

        # These PRs can run on branches unrelated to the branch storing the YAML.
        header = "on: {pull_request_target: {branches: [develop, 'team/**'], types: [edited]}}\n"
        job = "jobs:\n  publish:\n    runs-on: ubuntu-latest\n    steps: [{run: publish}]\n"
        unguarded = assess_workflow_triggers({filename: header + job}, "owner/repo", "main")
        self.assertEqual(len(unguarded["bot_jobs"]), len(authors))
        for condition, safe in (
            (author_guard, True),
            (f"({author_guard}) && startsWith(github.head_ref, 'team/')", True),
            (f"(github.run_attempt > 1 || contains(needs.*.result, 'failure')) && ({author_guard})", True),
            (author_guard.replace("github.event.pull_request.user.login", "github.triggering_actor"), False),
            (f"({author_guard}) || github.base_ref == 'develop'", False),
            ("github.head_ref == 'integ'", False),
            ("'github.event.pull_request.user.login' != 'ignored'", False),
        ):
            source = header + job.replace("    runs-on:", "    if: >-\n      " + condition + "\n    runs-on:")
            result = assess_workflow_triggers({filename: source}, "owner/repo", "main")
            self.assertEqual(not (result["bot_jobs"] or result["unknown"]), safe, condition)
        branch_guard = header.replace("[develop, 'team/**']", "[develop]") + job.replace(
            "    runs-on:", f"    if: >-\n      ({author_guard}) || github.base_ref == 'develop'\n    runs-on:",
        )
        self.assertTrue(assess_workflow_triggers({filename: branch_guard}, "owner/repo", "main")["bot_jobs"])

        # Use the ordinary contract collector and report comparing GitHub read
        # responses. Both branches share a blob; only one content read is needed.
        parameters = {"repo": "repo", "owner": "owner", "default_branch": "main"}
        branch_checks = {
            rule["id"]
            for rule in contract["checks"]
            if any(item.get("path", "").startswith("/repository/protection_facts/")
                   for item in rule.get("assertions", []))
        }
        create_checks = repo_subset_ids({"repo": contract, "code": code_contract}, "create")
        self.assertIn("actions.pull_request_workflow_policy", create_checks["repo"] or set())
        selected = compose_desired_state(
            {"repo": str(contract_path)}, parameters,
            {"repo": branch_checks | {"actions.pull_request_workflow_policy"}},
        )
        api = "/repos/owner/repo"
        tree = {"tree": [{"type": "blob", "path": filename, "sha": "1" * 40}], "truncated": False}
        ci_workflow = workflow_text
        blob = ApiResult(True, "GET", "blob", {"encoding": "base64",
                         "content": base64.b64encode(ci_workflow.encode()).decode()})
        repo = {"archived": False, "fork": False, "visibility": "public", "default_branch": "main"}
        protection = {
            "required_status_checks": {"strict": True, "contexts": ["repository-checks"]},
            "required_pull_request_reviews": {
                "required_approving_review_count": 1, "dismiss_stale_reviews": True, "require_code_owner_reviews": True,
            },
            "required_conversation_resolution": {"enabled": True}, "enforce_admins": {"enabled": True},
            "allow_force_pushes": {"enabled": False}, "allow_deletions": {"enabled": False},
        }
        fetched = {
            ("GET", api): ApiResult(True, "GET", api, repo),
            ("GET", api + "/git/trees/main?recursive=1"): ApiResult(True, "GET", "tree", tree),
            ("GET", api + "/code-scanning/default-setup"): ApiResult(True, "GET", "setup", {"state": "not-configured"}),
            ("GET", api + "/branches/main/protection"): ApiResult(True, "GET", "protection", protection),
        }
        with mock.patch.object(
            sys.modules[collect_repository.__module__], "run_gh_api",
            side_effect=[blob, ApiResult(True, "GET", "release tree", tree)],
        ) as github:
            state = collect_repository(fetched, dict(parameters), {"texts": {}, "files": []}, selected["rules"])
        self.assertEqual(github.call_count, 2)
        health_report = compare_states({"repo": repo, "repository": state}, selected)
        self.assertEqual({finding["level"] for finding in health_report["findings"]}, {"PASS"})
        self.assertEqual(state["actions"]["pr_workflows"]["unknown"], [])
        workflows_only = [r for r in selected["rules"] if r["id"] == "actions.pull_request_workflow_policy"]
        # Initial publication reads the title from GitHub. An outdated title
        # must fail even if the job and its separate display name are correct.
        old_title = ci_workflow.replace("name: Validate", "name: Repository checks")
        outdated = ApiResult(True, "GET", "blob", {"encoding": "base64",
                             "content": base64.b64encode(old_title.encode()).decode()})
        with mock.patch.object(sys.modules[collect_repository.__module__], "run_gh_api",
                               side_effect=[outdated, ApiResult(True, "GET", "release tree", tree)]):
            state = collect_repository(fetched, dict(parameters), {"texts": {}, "files": []}, workflows_only)
        report = compare_states({"repo": repo, "repository": state}, {**selected, "rules": workflows_only})
        self.assertTrue(any(finding["level"] == "ERROR" and finding["path"].endswith("/invalid_workflow_titles")
                            for finding in report["findings"]))
        for setup, violates, unreadable in (
            (ApiResult(True, "GET", "setup", {"state": "configured"}), True, False),
            (ApiResult(False, "GET", "setup", status=403, message="Advanced Security must be enabled"), False, False),
            (ApiResult(False, "GET", "setup", status=404, message="Not Found"), False, True),
            (ApiResult(False, "GET", "setup", status=403, message="Resource not accessible by integration"), False, True),
        ):
            fetched[("GET", api + "/code-scanning/default-setup")] = setup
            release_workflow = "on: {push: {tags: ['v*']}, pull_request: {branches: [integ]}}\n" + job
            release_blob = ApiResult(True, "GET", "blob", {"encoding": "base64",
                                     "content": base64.b64encode(release_workflow.encode()).decode()})
            release_tree = {"tree": [{"type": "blob", "path": filename, "sha": "2" * 40}]}
            with mock.patch.object(sys.modules[collect_repository.__module__], "run_gh_api",
                                   side_effect=[blob, ApiResult(True, "GET", "release tree", release_tree), release_blob]):
                state = collect_repository(fetched, dict(parameters), {"texts": {}, "files": []}, workflows_only)
            observed = state["actions"]["pr_workflows"]
            self.assertTrue(any(item.startswith("integ:") and "into integ" in item
                                for item in observed["excluded_target_jobs"]))
            for key in ("push", "bot_jobs"):
                self.assertTrue(any(item.startswith("integ:") for item in observed[key]))
                self.assertEqual(any("GitHub-managed CodeQL" in item for item in observed[key]), violates)
            self.assertEqual(any("GitHub-managed CodeQL" in item for item in observed["unknown"]), unreadable)

        # The effective-rules endpoint already selects the targeted branch,
        # including inherited rules. A bypass on one cannot satisfy the other.
        bypass = compose_desired_state(
            {"repo": str(contract_path)}, parameters, {"repo": {"process.maintainer_bypass_ruleset"}},
        )
        effective = api + "/rules/branches/main?per_page=100"
        self.assertIn("/repos/${owner}/${repo}/rules/branches/${default_branch}?per_page=100",
                      [item["endpoint"] for item in bypass["requests"]])
        owner_admin = {"actor_type": "OrganizationAdmin", "bypass_mode": "pull_request"}
        repo_admin = {"actor_type": "RepositoryRole", "actor_id": 5, "bypass_mode": "pull_request"}
        for owner, actors, missing in (
            ("Organization", [owner_admin], False),
            ("Organization", [{**owner_admin, "bypass_mode": "always"}, repo_admin], True),
            ("Organization", [], True), ("User", [repo_admin], False),
            ("User", [{**repo_admin, "actor_id": 4}], True),
            ("User", [{"actor_type": "User", "actor_id": 51, "bypass_mode": "pull_request"}], False),
        ):
            fork_repo = {**repo, "owner": {"type": owner, "id": 51}, "fork": True}
            responses = {**fetched, ("GET", api): ApiResult(True, "GET", api, fork_repo),
                         ("GET", effective): ApiResult(True, "GET", effective, [
                             {"ruleset_id": 1, "type": "pull_request"},
                             {"ruleset_id": 1, "type": "required_status_checks"},
                             {"ruleset_id": 2, "type": "pull_request"},
                             {"ruleset_id": 3, "type": "deletion"}])}
            details = [ApiResult(True, "GET", f"{api}/rulesets/{i}", {
                "id": i, "name": "Protect main", "target": "branch", "enforcement": "active",
                "bypass_actors": [owner_admin if owner == "Organization" else repo_admin] if i == 1 else actors,
            }) for i in (1, 2)]
            for _ in range(2):
                with mock.patch.object(sys.modules[collect_repository.__module__], "run_gh_api", side_effect=details) as reads:
                    facts = collect_repository(responses, dict(parameters), {"texts": {}, "files": []}, bypass["rules"])
                self.assertEqual(reads.call_count, 2)
                self.assertEqual([row["id"] for row in facts["rulesets"]["missing_bypasses"]], [2] if missing else [])
                bypass_levels = {item["level"] for item in compare_states({"repo": fork_repo, "repository": facts}, bypass)["findings"]}
                self.assertEqual(bypass_levels, {"ERROR"} if missing else {"PASS"})
        for message, key in (("Upgrade to GitHub Pro or make this repository public to enable this feature.", "unsupported"),
                             ("Resource not accessible by integration", "bypass_errors")):
            inaccessible = {**fetched, ("GET", effective): ApiResult(False, "GET", effective, status=403, message=message)}
            facts = collect_repository(inaccessible, dict(parameters), {"texts": {}, "files": []}, bypass["rules"])
            self.assertEqual(facts["rulesets"][key][0]["message"], message)
        with mock.patch.object(sys.modules[collect_repository.__module__], "run_gh_api",
                               side_effect=[details[0], ApiResult(False, "GET", "detail", status=403, message="denied")]):
            facts = collect_repository(responses, dict(parameters), {"texts": {}, "files": []}, bypass["rules"])
        self.assertEqual(facts["rulesets"]["bypass_errors"][0]["status"], 403)

        # Trigger declarations come from both GitHub branches, regardless of
        # whether the caller selected the separate PR policy check.
        events_only = compose_desired_state(
            {"repo": str(contract_path)}, parameters, {"repo": {"actions.event_policies"}},
        )
        policy_path = api + "/actions/policies?per_page=100&has_parents=true"
        listing = {"total_count": 1, "policies": [{"id": 7, "_links": {
            "self": {"href": "https://api.github.com/orgs/owner/actions/policies/7"},
        }}]}
        fetched[("GET", policy_path)] = ApiResult(True, "GET", policy_path, listing)
        policy = ApiResult(True, "GET", "detail", {"id": 7, "enforcement": "active",
            "rules": [{"type": "restrict_action_events", "parameters": {"allowed_events": ["pull_request"]}}]})
        with mock.patch.object(sys.modules[collect_repository.__module__], "run_gh_api",
                               side_effect=[blob, ApiResult(True, "GET", "integ", release_tree), release_blob]), \
             mock.patch("github_contract_engine.collectors.collect_actions_policies.run_gh_api", return_value=policy):
            state = collect_repository(fetched, dict(parameters), {"texts": {filename: "on: ignored"}}, events_only["rules"])
        events = state["actions"]["event_policies"]
        self.assertEqual(events["workflow_events"], {filename: ["pull_request", "push"]})
        self.assertEqual(events["blocked_workflow_events"], [{"policy_id": "7", "workflow": filename, "event": "push"}])
        self.assertIn("ERROR", {f["level"] for f in compare_states({"repo": repo, "repository": state}, events_only)["findings"]})
        for source in ("on: [push, pull_request]", "'on': {push: null, pull_request: null}"):
            self.assertEqual(assess_workflow_triggers({filename: source + "\njobs: {}"}, "owner/repo", "main")[
                "workflow_events"], {filename: ["pull_request", "push"]})
        self.assertTrue(assess_workflow_triggers({filename: "on: ["}, "owner/repo", "main")["event_errors"])

    def test_health_queue_keeps_archived_evidence_out_of_empty_batch(self) -> None:
        scope_config = repository_scopes.RepositoryScopeConfig(
            path=pathlib.Path("scope.json"),
            default_owner="Ceratops-Code",
            scopes=(),
        )
        archived = {
            "full_name": "Ceratops-Code/Archived",
            "archived": True,
        }
        enumeration = repository_scopes.RepositoryEnumeration(
            visible_repositories=(archived,),
            work_repositories=(),
            archived_repositories=(archived,),
        )
        config = {
            "_scope_config": scope_config,
            "excluded_repositories": [],
            "local_paths": {},
        }

        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            with mock.patch.object(
                health_targets,
                "enumerate_repository_scopes",
                return_value=enumeration,
            ):
                queue = health_targets.build_queue(config, root)
            with mock.patch.object(
                health_targets,
                "health_scripts_dir",
                side_effect=AssertionError("empty queue must not resolve runners"),
            ):
                compact, failed = health_targets.run_health_batch(
                    queue,
                    4,
                    root / "evidence.json",
                )

        self.assertEqual(queue["schema_version"], 3)
        self.assertEqual(queue["repositories_visible"], 1)
        self.assertEqual(queue["archived_repositories_excluded"], 1)
        self.assertEqual(queue["archived_repositories"], ["Ceratops-Code/Archived"])
        self.assertEqual(queue["repos"], [])
        self.assertEqual(queue["blockers"], [])
        self.assertFalse(failed)
        self.assertEqual(compact["status"], "completed")
        self.assertEqual(compact["repo_count"], 0)

    def test_skill_runner_uses_its_own_bundle(self) -> None:
        with mock.patch.object(os, "environ", {**os.environ, "CODEX_HOME": "unrelated-location"}):
            self.assertEqual(health_targets.health_scripts_dir(), HEALTH_TARGETS_PATH.parent)

    def test_scope_queue_preserves_archive_exclusions_and_checkout_blockers(self) -> None:
        config = self.health_config()
        config["excluded_repositories"] = ["Ceratops-Code/Excluded"]
        entries = [
            {"full_name": f"Ceratops-Code/{name}", "archived": name == "Archived"}
            for name in ("Archived", "Excluded", "Local", "Missing", "WrongOrigin")
        ]
        with tempfile.TemporaryDirectory() as raw:
            root = pathlib.Path(raw)
            for name, remote in (("Local", "Ceratops-Code/Local"), ("WrongOrigin", "other/elsewhere")):
                repo = self.init_repo(root, name)
                subprocess.run([self.git, "-C", str(repo), "remote", "add", "origin", f"https://github.com/{remote}.git"], check=True, capture_output=True)
            with mock.patch.object(repository_scopes, "gh_api_paginate", return_value=entries):
                first = health_targets.build_queue(config, root)
                second = health_targets.build_queue(config, root)
            self.assertEqual(first, second)
            self.assertEqual([item["repo"] for item in first["repos"]], ["Ceratops-Code/Local", "Ceratops-Code/Missing", "Ceratops-Code/WrongOrigin"])
            self.assertEqual(first["archived_repositories"], ["Ceratops-Code/Archived"])
            self.assertEqual({item["reason"] for item in first["blockers"]}, {"local_path_missing", "origin_mismatch"})
            self.assertTrue(all(pathlib.Path(item["local_path"]).is_absolute() for item in first["repos"]))

    def test_scope_collection_keeps_only_private_repositories_of_the_named_user(self) -> None:
        entries = [
            {"full_name": "RomanOstr/Private", "private": True, "archived": False},
            {"full_name": "RomanOstr/Public", "private": False, "archived": False},
            {"full_name": "someone/Private", "private": True, "archived": False},
            {"full_name": "RomanOstr/Archived", "private": True, "archived": True},
        ]
        scope = repository_scopes.RepositoryScope(login="RomanOstr", kind="user", visibility="private")
        with mock.patch.object(repository_scopes, "gh_api_paginate", return_value=entries):
            result = repository_scopes.enumerate_repository_scope(scope)
        self.assertEqual([item["full_name"] for item in result.work_repositories], ["RomanOstr/Private"])
        self.assertEqual([item["full_name"] for item in result.archived_repositories], ["RomanOstr/Archived"])

    def test_scope_collection_fails_on_empty_output_and_keeps_child_error_details(self) -> None:
        for code, stdout, stderr in ((0, "", ""), (7, "out", "err")):
            with self.subTest(code=code), mock.patch.object(repository_scopes, "run_command", return_value=subprocess.CompletedProcess(["gh"], code, stdout, stderr)):
                with self.assertRaises(repository_scopes.RepositoryScopeError) as raised:
                    repository_scopes.require_json(["gh", "api", "repos/owner/repo"])
            detail = json.loads(str(raised.exception))
            self.assertEqual(detail["command"], ["gh", "api", "repos/owner/repo"])
            self.assertEqual(detail["exit_code"], code)
            self.assertEqual(detail["stdout"], stdout or "<absent>")
            self.assertEqual(detail["stderr"], stderr or "<absent>")

    def test_explicit_selection_reads_only_named_repositories_and_keeps_archives(self) -> None:
        observed = []

        def read(command):
            name = command[-1].removeprefix("repos/")
            observed.append(name)
            return {"full_name": name, "archived": name.endswith("Archived")}

        with mock.patch.object(repository_scopes, "require_json", side_effect=read), \
             mock.patch.object(repository_scopes, "gh_api_paginate", side_effect=AssertionError("explicit selection must stay bounded")):
            result = repository_scopes.enumerate_selected_repositories(["owner/Live", "owner/Archived", "OWNER/LIVE"])
        self.assertEqual(observed, ["owner/Live", "owner/Archived"])
        self.assertEqual([item["full_name"] for item in result.work_repositories], ["owner/Live"])
        self.assertEqual([item["full_name"] for item in result.archived_repositories], ["owner/Archived"])
        with mock.patch.object(repository_scopes, "require_json") as read:
            with self.assertRaises(repository_scopes.RepositoryScopeError):
                repository_scopes.enumerate_selected_repositories(["invalid"])
            read.assert_not_called()

    def test_batch_cli_supports_configured_and_explicit_scopes_with_same_result_contract(self) -> None:
        config = self.health_config()
        scopes = config["_scope_config"].path
        target_config = scopes.with_name("targets.json")
        entry = {"full_name": "Ceratops-Code/example", "archived": False}

        def contract(repo, *_args):
            return {
                "repo": repo["repo"], "local_path": repo["local_path"],
                "status": "completed", "exit_code": 0, "failure": None,
                "summary": {"community_profile": profile},
            }

        profiles = (
            {"health_percentage": 87, "target_percentage": 100},
            {"health_percentage": None, "target_percentage": 100, "applicable": False, "unavailable_reason": "fork"},
        )
        for selection, profile in ((selection, profile) for selection in (["--all-configured"], ["--repo", "Ceratops-Code/example"]) for profile in profiles):
            with self.subTest(selection=selection, profile=profile), tempfile.TemporaryDirectory() as raw:
                arguments = ["audit_repository_health.py", "--run-health-contracts", "--config", str(target_config), "--scope-config", str(scopes), "--projects-root", raw, "--task-id", "cli-audit", *selection]
                with mock.patch.object(repository_scopes, "gh_api_paginate", return_value=[entry]), \
                     mock.patch.object(repository_scopes, "require_json", return_value=entry), \
                     mock.patch.object(health_targets, "run_health_contract", side_effect=contract) as run, \
                     mock.patch.object(sys, "argv", arguments), mock.patch("builtins.print") as output:
                    self.assertEqual(health_targets.main(), 0)
                payload = json.loads(output.call_args.args[0])
                self.assertEqual(run.call_count, 1)
                self.assertEqual(payload["results"][0]["community_profile"], profile)
                self.assertTrue(payload["results"][0]["code_consistency_blocked"])
                cleanup = ["audit_repository_health.py", "--cleanup-task", "--projects-root", raw, "--task-id", "cli-audit"]
                with mock.patch.object(sys, "argv", cleanup), mock.patch("builtins.print") as output:
                    self.assertEqual(health_targets.main(), 0)
                    output.assert_called_once_with("OK")
                self.assertFalse(pathlib.Path(payload["evidence_file"]).parent.exists())

    def test_batch_rejects_zero_workers_before_repository_reads(self) -> None:
        with mock.patch.object(sys, "argv", ["audit_repository_health.py", "--run-health-contracts", "--projects-root", str(REPO_ROOT), "--task-id", "bounds", "--max-workers", "0"]), \
             mock.patch.object(health_targets, "load_config", side_effect=AssertionError("invalid request must not read scopes")), \
             self.assertRaisesRegex(SystemExit, "max-workers must be between"):
            health_targets.main()

    def test_batch_respects_four_workers_and_preserves_queue_order(self) -> None:
        lock = threading.Lock()
        barrier = threading.Barrier(4)
        state = {"active": 0, "peak": 0, "started": 0}

        def contract(repo, *_args):
            with lock:
                state["active"] += 1
                state["started"] += 1
                number = state["started"]
                state["peak"] = max(state["peak"], state["active"])
            if number <= 4:
                barrier.wait(timeout=5)
            time.sleep(0.01)
            with lock:
                state["active"] -= 1
            return {"repo": repo["repo"], "local_path": None, "status": "completed", "exit_code": 0, "failure": None, "summary": {"community_profile": {"health_percentage": 100, "target_percentage": 100}}}

        queue = {"default_owner": "owner", "scopes": [], "repositories_visible": 6, "archived_repositories_excluded": 0, "repo_count": 6, "blockers": [], "repos": [{"repo": f"owner/{number}", "local_path": None, "local_path_exists": False} for number in range(6)]}
        with tempfile.TemporaryDirectory() as raw, mock.patch.object(health_targets, "run_health_contract", side_effect=contract):
            result, failed = health_targets.run_health_batch(queue, 4, pathlib.Path(raw) / "evidence.json")
        self.assertFalse(failed)
        self.assertEqual(state, {"active": 0, "peak": 4, "started": 6})
        self.assertEqual([item["repo"] for item in result["results"]], [f"owner/{number}" for number in range(6)])

    def test_health_evidence_converges_before_and_after_atomic_replace(self) -> None:
        original = pathlib.Path.replace
        for after_effect in (False, True):
            with self.subTest(after_effect=after_effect), tempfile.TemporaryDirectory() as raw:
                target = pathlib.Path(raw) / "evidence.json"
                state = {"interrupted": False, "effects": 0}

                def replace(path, destination, state=state, after_effect=after_effect):
                    if not state["interrupted"] and not after_effect:
                        state["interrupted"] = True
                        raise OSError("before replace")
                    value = original(path, destination)
                    state["effects"] += 1
                    if not state["interrupted"]:
                        state["interrupted"] = True
                        raise OSError("after replace")
                    return value

                with mock.patch.object(pathlib.Path, "replace", replace):
                    with self.assertRaises(OSError):
                        health_targets.write_evidence(target, {"complete": True})
                    health_targets.write_evidence(target, {"complete": True})
                    health_targets.write_evidence(target, {"complete": True})
                self.assertEqual(state["effects"], 1)
                self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"complete": True})
                self.assertEqual(list(target.parent.iterdir()), [target])

    def test_health_cleanup_converges_around_each_deletion(self) -> None:
        for name in ("evidence", "log", "report", "partial", "reports-directory", "task-directory"):
            for after_effect in (False, True):
                with self.subTest(name=name, after_effect=after_effect), tempfile.TemporaryDirectory() as raw:
                    projects = pathlib.Path(raw)
                    task, evidence, reports = health_targets.task_artifact_paths(projects, "interrupted-cleanup")
                    reports.mkdir(parents=True)
                    evidence.write_text("{}", encoding="utf-8")
                    log, report = reports / "owner__repo.log", reports / "owner__repo.json"
                    partial = task / "._repository-health.json.interrupted.tmp"
                    for path in (log, report, partial):
                        path.write_text("{}", encoding="utf-8")
                    retained = projects / "_retained.txt"
                    retained.write_text("keep", encoding="utf-8")
                    targets = {"evidence": evidence, "log": log, "report": report, "partial": partial, "reports-directory": reports, "task-directory": task}
                    target = targets[name]
                    method = "rmdir" if name.endswith("directory") else "unlink"
                    original = getattr(pathlib.Path, method)
                    interrupted = False

                    def effect(path, *args, target=target, after_effect=after_effect, original=original, **kwargs):
                        nonlocal interrupted
                        chosen = path == target and not interrupted
                        if chosen and not after_effect:
                            interrupted = True
                            raise OSError("before deletion")
                        result = original(path, *args, **kwargs)
                        if chosen:
                            interrupted = True
                            raise OSError("after deletion")
                        return result

                    arguments = ["audit_repository_health.py", "--cleanup-task", "--projects-root", raw, "--task-id", "interrupted-cleanup"]
                    with mock.patch.object(sys, "argv", arguments), mock.patch("builtins.print"):
                        with mock.patch.object(pathlib.Path, method, effect), self.assertRaises(SystemExit):
                            health_targets.main()
                        self.assertEqual(health_targets.main(), 0)
                        self.assertEqual(health_targets.main(), 0)
                    self.assertFalse(task.exists())
                    self.assertEqual(retained.read_text(encoding="utf-8"), "keep")


    def test_health_compares_tags_with_published_releases(self) -> None:
        with mock.patch.object(sys, "path", [str(HEALTH_TARGETS_PATH.parent), *sys.path]):
            from github_contract_engine import repository_validator
            from github_contract_engine.collectors import registries

            observations = importlib.import_module("github_contract_engine.collect_observed_states")

        from github_contract_engine.github_api import ApiResult

        evidence = REPO_ROOT.parent / "repository-validation.log"
        command = health_targets.health_command(
            {"repo": "Ceratops-Code/example", "local_path": REPO_ROOT, "local_path_exists": True,
             "git_origin_matches_repo": True}, evidence,
        )
        self.assertNotIn("--param", command)
        self.assertEqual(pathlib.Path(command[command.index("--evidence-file") + 1]), evidence)
        args = command[command.index("repo") + 1:]
        args[args.index("--levels") + 1] = "PASS,ERROR,SKIP,WARN,NEEDS_AI_AGENT_REVIEW"
        registry_check = "common.live_registry_verification"
        release_checks = ("common.local_build_package_consume", "pypi.live_version_install_smoke",
                          "common.publish_guard", "pypi.metadata_and_build", "common.version_source")
        for check_id in (registry_check, "common.identity_contract", "common.audit_only_no_publish",
                         "pypi.trusted_publishing_and_attestations", *release_checks):
            args.extend(("--check-id", check_id))
        repo_url = "/repos/Ceratops-Code/example"
        tree_url = repo_url + "/git/trees/main?recursive=1"
        inventory_url = repo_url + "/releases?per_page=100"
        tags_url = repo_url + "/tags?per_page=100"
        health_args = [*args, "--check-id", "common.identity_contract",
                       "--check-id", "stale_state.tags", "--check-id", "stale_state.releases"]
        for check in ("stale_state.tags", "stale_state.releases"):
            with (
                self.subTest(check=check),
                mock.patch.object(observations, "run_gh_api") as inventory,
                mock.patch.object(repository_validator, "write_json") as report,
            ):
                inventory.side_effect = [
                    ApiResult(True, "GET", repo_url, {"default_branch": "main", "archived": False}),
                    ApiResult(True, "GET", inventory_url, [{"tag_name": "v1"}]),
                    ApiResult(True, "GET", tags_url, [{"name": "v1"}]),
                ]
                repository_validator.main(["--repo", "Ceratops-Code/example", "--surface", "repo",
                                           "--subset", "health", "--check-id", check, "--summary-json"])
                self.assertEqual(inventory.call_args_list[1:], [
                    mock.call("GET", inventory_url, paginate=True), mock.call("GET", tags_url, paginate=True)
                ])
                comparison = report.call_args.args[0]["github_tag_comparison"]
                self.assertEqual(comparison["errors"], [])
                self.assertEqual(comparison["tags_without_release"]["count"], 0)
                self.assertEqual(comparison["releases_without_tag"]["count"], 0)
        for tags, releases, unmatched_tags, unmatched_releases, failed in (
            ([], [], [], [], None),
            (["v1"], [], ["v1"], [], None),
            (["v1", "v2"], [{"tag_name": "v1"}, {"tag_name": "v3"}], ["v2"], ["v3"], None),
            (["v1"], [{"tag_name": "v1", "draft": True}], ["v1"], [], None),
            (["v1"], [{"tag_name": "v1", "prerelease": True}], [], [], None),
            (["v1"], [], [], [], inventory_url),
            ([], [{"tag_name": "v1"}], [], [], tags_url),
        ):
            with (
                self.subTest(tags=tags, releases=releases, failed=failed),
                mock.patch.object(observations, "run_gh_api") as inventory,
                mock.patch("github_contract_engine.collectors.repository.run_gh_api") as workflows,
                mock.patch.object(registries, "http_json") as registry,
                mock.patch.object(repository_validator, "write_json") as report,
            ):
                responses = {
                    repo_url: {"default_branch": "main", "archived": False},
                    inventory_url: releases,
                    tags_url: [{"name": tag} for tag in tags],
                    tree_url: {"tree": [{"path": ".github/workflows/release-flows.yml",
                                         "type": "blob", "sha": "current"}]},
                }
                inventory.side_effect = [
                    ApiResult(url != failed, "GET", url, value, status=503 if url == failed else 200,
                              message="unavailable" if url == failed else None)
                    for url, value in responses.items()
                ]
                repository_validator.main(health_args)
                self.assertEqual(inventory.call_args_list.count(mock.call("GET", tags_url, paginate=True)), 1)
                self.assertEqual(inventory.call_args_list.count(mock.call("GET", inventory_url, paginate=True)), 1)
                workflows.assert_not_called()
                registry.assert_not_called()
                summary = report.call_args.args[0]
                comparison = summary["github_tag_comparison"]
                self.assertEqual(comparison["tags_without_release"]["sample"], unmatched_tags)
                self.assertEqual(comparison["releases_without_tag"]["sample"], unmatched_releases)
                self.assertEqual(bool(comparison["errors"]), bool(failed))
                findings = {item["check_id"]: item for item in summary["findings"]}
                for check, unmatched in (("stale_state.tags", unmatched_tags),
                                         ("stale_state.releases", unmatched_releases)):
                    if failed:
                        self.assertEqual(findings[check]["kind"], "collection_error")
                    else:
                        self.assertEqual(findings[check]["level"], "NEEDS_AI_AGENT_REVIEW" if unmatched else "PASS")

        # The separate artifact audit still checks package registries and workflow targets.
        args[args.index("--subset") + 1] = "all"
        path = ".github/workflows/distribute.yaml"
        url = "https://pypi.org/pypi/pdf-form-tools/json"
        publish_source = """on: push
jobs:
  publish-pypi:
    permissions:
      id-token: write
    environment:
      url: https://pypi.org/p/pdf-form-tools
    steps:
      - run: python -m build
      - uses: pypa/gh-action-pypi-publish@v1
  publish-release:
    steps:
      - run: gh release create v1 bundle.zip
"""
        local = {
            "files": ["pyproject.toml", "package.json"],
            "texts": {"pyproject.toml": '[project]\nname = "local-tool"\n', "package.json": '{"name":"docs-tools"}'},
            "manifests": {"pypi": {"name_present": True}, "npm": {"name": "docs-tools"}},
        }
        fetched = {
            ("GET", repo_url): ApiResult(True, "GET", repo_url, {"default_branch": "main"}),
            ("GET", tree_url): ApiResult(True, "GET", tree_url, {
                "tree": [{"path": path, "type": "blob", "sha": "current"}]}),
            ("GET", inventory_url): ApiResult(True, "GET", inventory_url, [
                {"tag_name": "v1", "assets": [{"name": "bundle.zip"}]}]),
        }
        blob_url = repo_url + "/git/blobs/current"
        for status, downloadable, external_only, token in (
            (200, True, False, True), (404, False, False, True), (503, False, False, True),
            (200, False, False, True), (200, True, True, False), (200, True, True, True),
        ):
            workflow = publish_source if token else publish_source.replace(
                "  publish-pypi:", "  build:"
            ).replace("    environment:", "    steps: []\n  publish-pypi:\n    environment:")
            blob = ApiResult(True, "GET", blob_url, {
                "encoding": "base64", "content": base64.b64encode(workflow.encode()).decode()})
            case_args = list(args)
            if external_only:
                del case_args[case_args.index("--local-repo-path"):case_args.index("--evidence-file") + 2]
            with (
                self.subTest(status=status, downloadable=downloadable, external_only=external_only),
                mock.patch.object(observations, "_fetch_all", return_value=fetched),
                mock.patch.object(observations, "collect_local_repository",
                                  return_value={"files": [], "texts": {}, "available": False} if external_only else local),
                mock.patch("github_contract_engine.collectors.repository.run_gh_api", return_value=blob) as github,
                mock.patch.object(registries, "http_json") as get_package,
                mock.patch.object(repository_validator, "apply_remediations") as apply,
                mock.patch.object(repository_validator, "write_json") as report,
            ):
                if status == 200:
                    get_package.return_value = {"info": {"name": "pdf_form_tools", "version": "1.0"},
                        "urls": [{"filename": "pdf.whl", "url": "https://files.pythonhosted.org/pdf.whl"}] if downloadable else []}
                else:
                    reason = "missing" if status == 404 else "unavailable"
                    get_package.side_effect = HTTPError(url, status, reason, mock.Mock(), None)
                self.assertEqual(repository_validator.main(case_args), 0 if downloadable and token else 2)
                get_package.assert_called_once_with(url)
                github.assert_called_once_with("GET", blob_url)
                apply.assert_not_called()
                summary = report.call_args.args[0]
                publication = summary["publication"]
                self.assertEqual([item["package_or_image_name"] for item in publication["destinations"]],
                                 ["pdf-form-tools", "Ceratops-Code/example"])
                self.assertEqual(publication["github_releases"], [{"tag": "v1", "files": ["bundle.zip"]}])
                findings = {finding["check_id"]: finding for finding in summary["findings"]}
                self.assertEqual(findings["common.audit_only_no_publish"]["level"], "PASS")
                self.assertEqual(findings["common.identity_contract"]["level"], "PASS")
                security = findings["pypi.trusted_publishing_and_attestations"]
                self.assertEqual(security["level"], "PASS" if token else "ERROR")
                if not token:
                    self.assertIn("publish-pypi", security["actual"]["sample"][0])
                self.assertTrue(all(findings[check_id]["level"] == "SKIP" for check_id in release_checks))
                finding = findings[registry_check]
                self.assertEqual(finding["level"], "PASS" if downloadable else "ERROR")
                package = publication["packages"][0]
                if status == 404:
                    self.assertEqual(package["status"], 404)
                    self.assertNotIn("kind", finding)
                elif status == 503:
                    self.assertEqual(finding["kind"], "collection_error")
                    missing = finding["source_error"]["sample"][0]
                    self.assertEqual((missing["identity"], missing["status"]), ("pdf-form-tools", 503))
                else:
                    self.assertEqual((package["version"], package["file_count"]), ("1.0", int(downloadable)))

        args[args.index("--subset") + 1] = "health"
        # Use GitHub's current default branch even when an older release or the
        # local checkout tells a different story. No per-tag requests are needed.
        release_script = (REPO_ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
        path = ".github/workflows/release.yml"
        from github_contract_engine.collectors.repository import collect_release_assets
        self.assertEqual(collect_release_assets([], workflows={path: release_script})["workflows_missing_attestation"], [])
        repo_url = "/repos/Ceratops-Code/example"
        tree_url = repo_url + "/git/trees/main?recursive=1"
        inventory_url = repo_url + "/releases?per_page=100"
        summary_check = "github_release_assets.check_summaries"
        missing = "jobs:\n  publish:\n    steps:\n      - run: gh release create v1 --title check_summary.json\n"
        strict = {"uses": "softprops/action-gh-release@v2", "with": {
            "files": ".ceratops/check_summary.json", "fail_on_unmatched_files": True}}
        direct = {"jobs": {"publish": {"steps": [strict]}}}
        create = {"run": "gh release create v2"}
        handoff = {"uses": "actions/upload-artifact@v4", "with": {"path": "check_summary.json"}}
        conditional = {"run": 'if ready; then\n  gh release upload v2 check_summary.json\nfi\ngh release edit v2 --draft=false'}
        old = [{"tag_name": "v1.0.0", "assets": []}]
        cases: tuple[tuple[str | None, list[dict[str, Any]], bool, bool], ...] = (
            (None, old, False, False), (release_script, old, False, False),
            (release_script, [], False, False), (missing, [], True, False),
            (json.dumps(direct), [], False, False),
            (json.dumps({"jobs": {"publish": {"steps": [{"run": "python scripts/publish_release.py"}]}}}), [], False, True),
            (json.dumps({"jobs": {"publish": {"steps": [{"run": "gh release create v1 \"$ASSET\""}]}}}), [], False, True),
            (json.dumps({"jobs": {"publish": {"steps": [{"run": "gh release upload v2 check_summary.json"},
                {"run": "gh release edit v2 --draft=false"}]}}}), [], False, False),
            (json.dumps({"jobs": {"publish": {"uses": "example/shared/.github/workflows/publish.yml@v1"}}}), [], False, True),
            (json.dumps({"jobs": {"publish": {"steps": [{"run": "gh release create v1 && echo check_summary.json"}]}}}), [], True, False),
            (json.dumps({"jobs": {"publish": {"steps": [{"uses": "ncipollo/release-action@v1",
                "with": {"artifacts": "check_summary.json", "artifactErrorsFailBuild": True}}]}}}), [], True, False),
            (json.dumps({"jobs": {"publish": {"steps": [strict, create]}}}), old, True, False),
            (json.dumps({"jobs": {"publish": {"steps": [handoff, create]}}}), [], True, False),
            (json.dumps({"jobs": {"publish": {"steps": [conditional]}}}), [], True, False),
            ("invalid: [", old, False, True), ("unreadable", old, False, True),
        )
        for source, release_inventory, expect_missing, expect_unknown in cases:
            entries = [] if source is None else [{"path": path, "sha": "current", "type": "blob", "mode": "100644"}]
            fetched = {
                ("GET", repo_url): ApiResult(True, "GET", repo_url, {"archived": False, "default_branch": "main"}),
                ("GET", tree_url): ApiResult(True, "GET", tree_url, {"tree": entries}),
                ("GET", inventory_url): ApiResult(True, "GET", inventory_url, release_inventory),
            }
            blob_url = repo_url + "/git/blobs/current"
            blob = ApiResult(source != "unreadable", "GET", blob_url, {"encoding": "base64",
                "content": base64.b64encode((source or "").encode()).decode()}, message="unreadable")
            with (
                self.subTest(source=(source or "")[:60], old_release=bool(release_inventory)),
                mock.patch.object(observations, "_fetch_all", return_value=fetched),
                mock.patch.object(observations, "collect_local_repository", return_value={
                    "files": [path], "texts": {path: release_script if expect_missing else missing}}),
                mock.patch("github_contract_engine.collectors.repository.run_gh_api", return_value=blob) as query,
                mock.patch.object(repository_validator, "write_json") as report,
            ):
                case_args = command[command.index("repo") + 1:]
                case_args[case_args.index("--levels") + 1] = "ERROR,WARN,NEEDS_AI_AGENT_REVIEW"
                case_args.extend(("--check-id", summary_check))
                repository_validator.main(case_args)
                findings = report.call_args.args[0]["findings"]
                self.assertEqual(any(item["path"].endswith("/workflows_missing_summary") for item in findings), expect_missing, findings)
                self.assertEqual(any(item["path"].endswith("/unknown_summary_policy") for item in findings), expect_unknown, findings)
                if source is None:
                    query.assert_not_called()
                else:
                    query.assert_called_once_with("GET", blob_url)

    def test_health_command_resolves_local_path_before_runner_changes_cwd(self) -> None:
        relative_repo = pathlib.Path(os.path.relpath(REPO_ROOT, pathlib.Path.cwd()))
        command = health_targets.health_command(
            {
                "repo": "Ceratops-Code/example",
                "owner": "Ceratops-Code",
                "name": "example",
                "local_path": relative_repo,
                "local_path_exists": True,
                "git_origin_matches_repo": True,
            },
            REPO_ROOT.parent / "repository-validation.log",
        )

        actual = pathlib.Path(command[command.index("--local-repo-path") + 1])
        self.assertTrue(actual.is_absolute())
        self.assertEqual(actual, REPO_ROOT.resolve())
        with mock.patch.object(sys, "path", [str(HEALTH_TARGETS_PATH.parent), *sys.path]):
            from github_contract_engine.collectors import local_repository

        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            (root / ".github").mkdir()
            (root / ".github/dependabot.yml").write_text("updates: [", encoding="utf-8")
            config = root / ".ceratops/sdlc/sdlc.yml"
            config.parent.mkdir(parents=True)
            config.write_text("invalid: declaration", encoding="utf-8")
            rules = [{"id": "content.ceratops_compatibility"}]
            with (
                mock.patch.object(local_repository, "read_renovate_configuration",
                                  side_effect=AssertionError("Renovate lookup")),
                mock.patch.object(local_repository, "_dependabot_ecosystems",
                                  side_effect=AssertionError("manifest scan")),
            ):
                health = local_repository.collect_local_repository(
                    str(root), rules, repository="example/tool", health=True,
                )
                full = local_repository.collect_local_repository(str(root), rules, repository="example/tool")
            self.assertFalse(health["compatibility"]["valid"])
            self.assertTrue(health["compatibility"]["errors"])
            self.assertNotIn("dependency-update registration", str(health["compatibility"]["errors"]))
            self.assertIn("dependency-update registration", str(full["compatibility"]["errors"]))


    def test_external_health_keeps_shared_findings_without_dependency_collection(self) -> None:
        command = health_targets.health_command(
            {
                "repo": "Ceratops-Code/example",
                "owner": "Ceratops-Code",
                "name": "example",
                "local_path": REPO_ROOT / "missing",
                "local_path_exists": False,
                "git_origin_matches_repo": None,
            },
            None,
        )
        self.assertNotIn("--local-repo-path", command)
        self.assertNotIn("--evidence-file", command)
        self.assertEqual(command[command.index("--subset") + 1], "health")

        scripts = HEALTH_TARGETS_PATH.parent
        with mock.patch.object(sys, "path", [str(scripts), *sys.path]):
            from github_contract_engine import repository_validator
            from github_contract_engine.collectors import repository
            from github_contract_engine.compose_desired_state import compose_desired_state, repo_subset_ids
            from github_contract_engine.github_api import ApiResult
            collection = importlib.import_module("github_contract_engine.collect_observed_states")

        paths = {
            surface: str(scripts.parent / "references/contracts" / f"{prefix}-repo-deterministic-contract.json")
            for surface, prefix in (("repo", "github"), ("code", "code"))
        }
        contracts = {key: json.loads(pathlib.Path(path).read_text(encoding="utf-8")) for key, path in paths.items()}
        health = repo_subset_ids(contracts, "health")
        dependency = repo_subset_ids(contracts, "dependency")
        for check in ("security.open_dependabot_alert_queue", "security.open_dependabot_pr_queue",
                      "security.vulnerability_alerts_enabled", "security.dependabot_security_updates_enabled",
                      "content.dependencies_label_when_dependabot_uses_it", "security.dependency_review_availability",
                      "security.dependabot_config_file", "security.dependency_maintenance_policy"):
            surface = "code" if check in {"security.dependabot_config_file", "security.dependency_maintenance_policy"} else "repo"
            self.assertNotIn(check, health[surface] or set())
            self.assertIn(check, dependency[surface] or set())
        params = {"owner": "Ceratops-Code", "repo": "example", "default_branch": "main"}
        desired = compose_desired_state(
            paths, params, health,
            health_only_checks={surface: ids for surface, ids in health.items() if ids},
        )
        urls = [item["endpoint"] for item in desired["requests"]]
        self.assertTrue(any("/code-scanning/alerts" in url for url in urls))
        for endpoint in ("/dependabot/", "/dependency-graph/", "/automated-security-fixes",
                         "/vulnerability-alerts", "/labels/dependencies", "/issues?"):
            self.assertFalse(any(endpoint in url for url in urls), endpoint)
        shared = next(r for r in desired["rules"] if r["id"] == "security.security_and_analysis_status")
        self.assertEqual({item["path"].split("/")[-2] for item in shared["assertions"]},
                         {"secret_scanning", "secret_scanning_push_protection"})

        # Feed mixed REST responses through the same collectors used by a batch.
        api = "/repos/Ceratops-Code/example"
        alert = {"number": 7, "rule": {"security_severity_level": "high"}}
        updated = "2001-01-01T00:00:00Z"
        responses = {
            "": {"archived": False, "visibility": "public", "default_branch": "main",
                 "security_and_analysis": {
                     "dependency_graph": {"status": "disabled"},
                     "secret_scanning": {"status": "enabled"},
                     "secret_scanning_push_protection": {"status": "enabled"},
                 }},
            "/code-scanning/alerts?state=open&per_page=100": [alert],
            "/pulls?state=open&per_page=100": [
                {"updated_at": updated, "user": {"login": login}, "head": {"ref": branch}}
                for login, branch in (("renovate[bot]", "live"), ("dependabot[bot]", "dep"), ("human", "work"))
            ],
            "/branches?per_page=100": [{"name": name} for name in
                                      ("live", "work", "dependabot/npm/old", "renovate/old", "task")],
            "/actions/runs?branch=main&per_page=20": [
                {"name": name, "status": "completed", "conclusion": "failure", "actor": {"login": "renovate[bot]"}}
                for name in ("Dependabot Updates", "Renovate", "CodeQL", "Build")
            ],
        }
        fetched = {("GET", api + suffix): ApiResult(True, "GET", api + suffix, value)
                   for suffix, value in responses.items()}
        selected = {"security.open_code_scanning_alert_queue", "security.security_and_analysis_status",
                    "actions.latest_default_branch_runs",
                    "stale_state.pull_requests", "stale_state.branches"}
        args = ["--repo", "Ceratops-Code/example", "--json"]
        for check in sorted(selected):
            args.extend(["--check-id", check])
        with (
            mock.patch.object(collection, "_fetch_all", return_value=fetched),
            mock.patch.object(repository, "collect_dependency_coverage", side_effect=AssertionError("dependency scan")),
            mock.patch.object(repository, "_search_dependabot_prs", side_effect=AssertionError("bot PR search")),
            mock.patch.object(repository_validator, "write_json") as report,
            mock.patch.object(repository_validator, "compare_states", wraps=repository_validator.compare_states) as compare,
        ):
            # Each additional subset restores only the checks it actually requests.
            for selection, graph, updater_runs, bot_prs in (
                (["--subset", "health"], False, False, False),
                (["--select", "repo:health"], False, False, False),
                (["--select", "repo:health", "--select", "repo:dependency"], True, False, False),
                (["--select", "repo:dependency", "--select", "repo:health"], True, False, False),
                (["--select", "repo:health", "--select", "code:dependency"], False, False, False),
                (["--select", "repo:health", "--select", "repo:settings"], True, True, False),
                (["--select", "repo:all", "--select", "repo:health"], True, True, True),
            ):
                repository_validator.main([*args, *selection])
                disabled = [
                    item["actual"] for item in report.call_args.args[0]["findings"]
                    if item["path"] == "/repository/security/settings/dependency_graph/status"
                ]
                self.assertEqual(disabled, ["disabled"] if graph else [], selection)
                observed = compare.call_args.args[0]["repository"]
                self.assertEqual(observed["security"]["code_scanning_alerts"]["high"], [alert])
                stale = observed["stale"]
                self.assertEqual({row["name"] for row in stale["branches"]["candidates"]},
                                 {"task", "dependabot/npm/old", "renovate/old"} if bot_prs else {"task"}, selection)
                self.assertEqual({row["user"]["login"] for row in stale["pull_requests"]["candidates"]},
                                 {"human", "dependabot[bot]", "renovate[bot]"} if bot_prs else {"human"}, selection)
                self.assertEqual({row["name"] for row in observed["actions"]["runs"]["failed"]},
                                 {"CodeQL", "Build", "Dependabot Updates", "Renovate"} if updater_runs
                                 else {"CodeQL", "Build"}, selection)


    def test_origin_matches_repo_accepts_https_and_ssh_origins(self) -> None:
        repo = "Ceratops-Code/example"

        self.assertTrue(
            health_targets.origin_matches_repo(
                "https://github.com/Ceratops-Code/example.git",
                repo,
            )
        )
        self.assertTrue(
            health_targets.origin_matches_repo(
                "git@github.com:Ceratops-Code/example.git",
                repo,
            )
        )
        self.assertFalse(
            health_targets.origin_matches_repo(
                "https://github.com/Ceratops-Code/another.git",
                repo,
            )
        )


    def test_repository_validation_evidence_paths_are_unique(self) -> None:
        batch = REPO_ROOT.parent / "health.json"
        first = health_targets.repository_validation_evidence_path(
            {
                "owner": "Ceratops-Code",
                "name": "first",
                "local_path_exists": True,
                "git_origin_matches_repo": True,
            },
            batch,
        )
        second = health_targets.repository_validation_evidence_path(
            {
                "owner": "Ceratops-Code",
                "name": "second",
                "local_path_exists": True,
                "git_origin_matches_repo": True,
            },
            batch,
        )
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertNotEqual(first, second)
        self.assertEqual(first.parent, second.parent)


    def test_repository_validation_evidence_is_captured_and_removed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            evidence = pathlib.Path(directory) / "validator.log"
            evidence.write_text("failed check output\n", encoding="utf-8")
            content, error = health_targets.capture_repository_validation_evidence(
                evidence
            )
        self.assertEqual(content, "failed check output\n")
        self.assertIsNone(error)
        self.assertFalse(evidence.exists())


    def test_repository_validation_report_is_captured_without_losing_diagnostics(self) -> None:
        for include_log in (False, True):
            with self.subTest(include_log=include_log), tempfile.TemporaryDirectory() as directory:
                evidence = pathlib.Path(directory) / "owner__repo.log"
                report = evidence.with_suffix(".json")
                unrelated = pathlib.Path(directory) / "unrelated.json"
                if include_log:
                    evidence.write_text("failed check output\n", encoding="utf-8")
                report.write_text('{"status":"failed"}\n', encoding="utf-8")
                unrelated.write_text("keep\n", encoding="utf-8")
                content, error = health_targets.capture_repository_validation_evidence(evidence)
                self.assertIsNone(error)
                self.assertIn('repository_validation_report:\n{"status":"failed"}', content)
                if include_log:
                    self.assertIn("failed check output\n", content)
                self.assertFalse(evidence.exists())
                self.assertFalse(report.exists())
                self.assertEqual(unrelated.read_text(encoding="utf-8"), "keep\n")


    def test_completed_health_contract_isolates_worker_failure(self) -> None:
        repo = {
            "repo": "Ceratops-Code/example",
            "local_path": REPO_ROOT,
        }
        future: concurrent.futures.Future[dict[str, object]] = (
            concurrent.futures.Future()
        )
        future.set_exception(RuntimeError("worker failed"))

        result = health_targets.completed_health_contract(repo, future)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(
            result["failure"],
            "health contract runner failed: worker failed",
        )


    def test_linux_process_group_members_exclude_dead_and_unrelated_processes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            for pid, group, state in ((101, 101, "S"), (202, 101, "R"),
                                      (303, 101, "Z"), (404, 404, "R"), (505, 101, "X")):
                entry = root / str(pid)
                entry.mkdir()
                (entry / "stat").write_text(
                    f"{pid} (a command) name) {state} 1 {group} 0", encoding="utf-8"
                )
            (root / "606").mkdir()  # A process that exits before its stat is read.
            with mock.patch.object(health_targets, "Path", return_value=root):
                for _ in range(2):
                    self.assertEqual(health_targets.running_linux_process_group_pids(101), [101, 202])
            self.assertTrue((root / "404" / "stat").exists())


    def test_linux_health_cleanup_waits_for_children_after_root_exit(self) -> None:
        for already_stopped in (False, True):
            with self.subTest(already_stopped=already_stopped):
                process = mock.Mock(pid=101)
                with mock.patch.object(health_targets.sys, "platform", "linux"), \
                     mock.patch.object(health_targets.signal, "SIGKILL", 9, create=True), \
                     mock.patch.object(health_targets.os, "killpg", create=True) as killpg, \
                     mock.patch.object(health_targets, "running_linux_process_group_pids",
                                       side_effect=[[202], []]) as members, \
                     mock.patch.object(health_targets.time, "sleep") as sleep:
                    if already_stopped:
                        killpg.side_effect = ProcessLookupError()
                    self.assertIsNone(health_targets.stop_health_process_tree(process))
                killpg.assert_called_once_with(101, 9)
                process.wait.assert_called_once_with(timeout=health_targets.HEALTH_CLEANUP_SECONDS)
                self.assertEqual(members.call_count, 2)
                sleep.assert_called_once()


    def test_linux_process_group_bad_or_unreadable_state_is_not_absence(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            entry = root / "101"
            entry.mkdir()
            with mock.patch.object(health_targets, "Path", return_value=root):
                for contents in ("missing command delimiter", "101 (command) S"):
                    (entry / "stat").write_text(contents, encoding="utf-8")
                    with self.subTest(contents=contents), self.assertRaisesRegex(OSError, "invalid process state"):
                        health_targets.running_linux_process_group_pids(101)
                with mock.patch.object(pathlib.Path, "read_text", side_effect=PermissionError("denied")), \
                     self.assertRaises(PermissionError):
                    health_targets.running_linux_process_group_pids(101)


    def test_linux_health_cleanup_reports_survivors_and_unavailable_state(self) -> None:
        for state, failure in (([202], "process group still running: [202]"),
                               (PermissionError("denied"), "process group state unavailable: denied")):
            with self.subTest(state=state):
                process = mock.Mock(pid=101)
                with mock.patch.object(health_targets.sys, "platform", "linux"), \
                     mock.patch.object(health_targets.signal, "SIGKILL", 9, create=True), \
                     mock.patch.object(health_targets.os, "killpg", create=True), \
                     mock.patch.object(health_targets, "running_linux_process_group_pids") as members, \
                     mock.patch.object(health_targets.time, "monotonic", side_effect=[0, 11]):
                    if isinstance(state, Exception):
                        members.side_effect = state
                    else:
                        members.return_value = state
                    self.assertIn(failure, health_targets.stop_health_process_tree(process))


    def test_linux_health_cleanup_repeats_after_signal_and_wait_interruptions(self) -> None:
        for boundary in ("signal_before", "signal_after", "wait_before", "wait_after"):
            with self.subTest(boundary=boundary):
                process = mock.Mock(pid=101)
                signal_sent = False
                root_reaped = False

                def send_signal(*_args, boundary=boundary):
                    nonlocal signal_sent
                    if boundary == "signal_before":
                        raise KeyboardInterrupt
                    signal_sent = True
                    if boundary == "signal_after":
                        raise KeyboardInterrupt

                def reap_root(*, boundary=boundary, **_kwargs):
                    nonlocal root_reaped
                    if boundary == "wait_before":
                        raise KeyboardInterrupt
                    root_reaped = True
                    if boundary == "wait_after":
                        raise KeyboardInterrupt

                with mock.patch.object(health_targets.sys, "platform", "linux"), \
                     mock.patch.object(health_targets.signal, "SIGKILL", 9, create=True), \
                     mock.patch.object(health_targets.os, "killpg", create=True, side_effect=send_signal) as killpg, \
                     mock.patch.object(health_targets, "running_linux_process_group_pids", return_value=[]):
                    process.wait.side_effect = reap_root
                    with self.assertRaises(KeyboardInterrupt):
                        health_targets.stop_health_process_tree(process)
                    self.assertEqual(signal_sent, boundary != "signal_before")
                    self.assertEqual(root_reaped, boundary == "wait_after")
                    killpg.side_effect = ProcessLookupError() if signal_sent else None
                    process.wait.side_effect = None
                    self.assertIsNone(health_targets.stop_health_process_tree(process))


    def test_health_contract_timeout_stops_descendants_and_preserves_evidence(self) -> None:
        """Exercise the native tree stop, including inherited output handles."""

        if sys.platform == "win32":
            # Completed kills may race with process exit; unavailable ownership
            # or surviving members must still retain the contract's evidence.
            for fault in ("none", "child_gone", "root_gone", "child_denied",
                          "enumeration_denied", "wait_denied", "survivor",
                          "child_interrupt", "root_interrupt", "wait_interrupt"):
                for attempt in range(2):
                    with self.subTest(fault=fault, attempt=attempt):
                        process = mock.Mock(pid=101)
                        parent_process = mock.Mock(pid=101)
                        child_process = mock.Mock(pid=202)
                        parent_process.children.return_value = [child_process]
                        with mock.patch.object(health_targets.psutil, "Process", return_value=parent_process), \
                             mock.patch.object(health_targets.psutil, "wait_procs", return_value=([], [])) as wait:
                            if fault == "child_gone":
                                child_process.kill.side_effect = health_targets.psutil.NoSuchProcess(202)
                            elif fault == "root_gone":
                                parent_process.kill.side_effect = health_targets.psutil.NoSuchProcess(101)
                            elif fault == "child_denied":
                                child_process.kill.side_effect = health_targets.psutil.AccessDenied(202)
                            elif fault == "enumeration_denied":
                                parent_process.children.side_effect = health_targets.psutil.AccessDenied(101)
                            elif fault == "wait_denied":
                                wait.side_effect = health_targets.psutil.AccessDenied(101)
                            elif fault == "survivor":
                                wait.return_value = ([], [child_process])
                            elif fault == "child_interrupt":
                                child_process.kill.side_effect = KeyboardInterrupt
                            elif fault == "root_interrupt":
                                parent_process.kill.side_effect = KeyboardInterrupt
                            elif fault == "wait_interrupt":
                                wait.side_effect = KeyboardInterrupt
                            if fault.endswith("interrupt"):
                                with self.assertRaises(KeyboardInterrupt):
                                    health_targets.stop_health_process_tree(process)
                                child_process.kill.side_effect = None
                                parent_process.kill.side_effect = None
                                wait.side_effect = None
                                self.assertIsNone(health_targets.stop_health_process_tree(process))
                            else:
                                error = health_targets.stop_health_process_tree(process)
                                if fault in {"child_denied", "enumeration_denied", "wait_denied", "survivor"}:
                                    self.assertIn("process-tree cleanup failed", error)
                                    process.kill.assert_called_once()
                                else:
                                    self.assertIsNone(error)
                                    parent_process.children.assert_called_once_with(recursive=True)
                                    process.wait.assert_called_once_with(timeout=health_targets.HEALTH_CLEANUP_SECONDS)

        def running(pid: int) -> bool:
            if os.name == "nt":
                result = subprocess.run(
                    ["tasklist.exe", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                    capture_output=True, text=True, check=True, timeout=5,
                )
                return any(
                    len(row) > 1 and row[1] == str(pid)
                    for row in csv.reader(result.stdout.splitlines())
                )
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            stat = pathlib.Path(f"/proc/{pid}/stat")
            # Linux may briefly retain orphaned zombie entries after SIGKILL.
            return not (stat.exists() and stat.read_text().rsplit(") ", 1)[1].startswith("Z "))

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            evidence = root / "validator.log"
            grandchild = (
                "import os,pathlib,sys,time; "
                "pathlib.Path('grandchild.pid').write_text(str(os.getpid())); "
                "print('grandchild stderr', file=sys.stderr, flush=True); time.sleep(60)"
            )
            child = (
                "import os,pathlib,subprocess,sys,time; "
                f"subprocess.Popen([sys.executable, '-c', {grandchild!r}]); "
                "pathlib.Path('child.pid').write_text(str(os.getpid())); "
                "print('child stdout', flush=True); time.sleep(60)"
            )
            parent = (
                "import os,pathlib,subprocess,sys,time; "
                "pathlib.Path('parent.pid').write_text(str(os.getpid())); "
                f"subprocess.Popen([sys.executable, '-c', {child!r}]); "
                "pathlib.Path('validator.log').write_text('partial validation'); "
                "pathlib.Path('validator.json').write_text('{\"status\":\"running\"}'); "
                "print('parent stdout', flush=True); time.sleep(60)"
            )
            unrelated = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                started = time.monotonic()
                with mock.patch.object(
                    health_targets, "health_command", return_value=[sys.executable, "-c", parent]
                ), mock.patch.object(health_targets, "HEALTH_TIMEOUT_SECONDS", 5):
                    result = health_targets.run_health_contract(
                        {"repo": "owner/repo", "local_path": str(root)}, root, evidence, root
                    )
                self.assertLess(time.monotonic() - started, 15)
                self.assertEqual(result["failure"], "health contract timed out after 5 seconds")
                self.assertEqual(result["status"], "failed")
                self.assertIsNone(result["exit_code"])
                self.assertIn("parent stdout", result["stdout"])
                self.assertIn("child stdout", result["stdout"])
                self.assertIn("grandchild stderr", result["stderr"])
                self.assertIn("partial validation", result["repository_validation_evidence"])
                self.assertIn('"status":"running"', result["repository_validation_evidence"])
                for name in ("parent", "child", "grandchild"):
                    self.assertFalse(running(int((root / f"{name}.pid").read_text())), name)
                self.assertIsNone(unrelated.poll())
                self.assertEqual(
                    sorted(path.name for path in root.iterdir()),
                    ["child.pid", "grandchild.pid", "parent.pid"],
                )
            finally:
                # Even a failed assertion must not leave fixture processes alive.
                for name in ("grandchild", "child", "parent"):
                    path = root / f"{name}.pid"
                    if path.exists() and running(pid := int(path.read_text())):
                        if sys.platform == "win32":
                            subprocess.run(
                                ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
                                capture_output=True, check=False, timeout=5,
                            )
                        else:
                            os.kill(pid, signal.SIGKILL)
                unrelated.kill()
                unrelated.wait(timeout=5)


    def test_health_contract_preserves_normal_exit_and_summary_handling(self) -> None:
        for code, output, failure in (
            (0, '{"status":"ok"}', None),
            (2, '{"status":"blocked"}', None),
            (3, "failed", "exited unexpectedly: 3"),
            (0, "invalid", "invalid summary JSON"),
            (0, "[]", "summary must be an object"),
        ):
            with self.subTest(code=code, output=output), tempfile.TemporaryDirectory() as directory:
                root = pathlib.Path(directory)
                command = [
                    sys.executable, "-c",
                    f"import sys; print({output!r}); print('diagnostic', file=sys.stderr); sys.exit({code})",
                ]
                with mock.patch.object(health_targets, "health_command", return_value=command):
                    result = health_targets.run_health_contract(
                        {"repo": "owner/repo", "local_path": None}, root, None, root
                    )
                self.assertEqual(result["stdout"], output + "\n")
                self.assertEqual(result["stderr"], "diagnostic\n")
                self.assertEqual(result["exit_code"], code)
                self.assertEqual(result["command"], command)
                if failure:
                    self.assertEqual(result["status"], "failed")
                    self.assertIn(failure, result["failure"])
                else:
                    self.assertEqual(result["status"], "completed")
                    self.assertEqual(result["summary"], json.loads(output))
                self.assertEqual(list(root.iterdir()), [])


    def test_health_contract_start_failure_cleans_capture_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            with mock.patch.object(
                health_targets, "health_command", return_value=[str(root / "missing-command")]
            ):
                result = health_targets.run_health_contract(
                    {"repo": "owner/repo", "local_path": None}, root, None, root
                )
            self.assertIn("health contract could not start:", result["failure"])
            self.assertEqual(result["status"], "failed")
            self.assertEqual(list(root.iterdir()), [])


    def test_health_batch_captures_parallel_contracts_in_task_temp_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            queue = {
                "default_owner": "owner",
                "scopes": [],
                "repositories_visible": 2,
                "archived_repositories_excluded": 0,
                "archived_repositories": [],
                "repo_count": 2,
                "blockers": [],
                "repos": [
                    {"repo": f"owner/{name}", "local_path": None, "local_path_exists": False}
                    for name in ("first", "second")
                ],
            }
            evidence = root / "batch.json"
            command = [sys.executable, "-c", "print('{\"status\":\"ok\"}')"]
            with mock.patch.object(health_targets, "health_scripts_dir", return_value=root), \
                 mock.patch.object(health_targets, "health_command", return_value=command):
                compact, failed = health_targets.run_health_batch(queue, 2, evidence)
            self.assertFalse(failed)
            self.assertEqual(compact["status"], "completed")
            records = json.loads(evidence.read_text(encoding="utf-8"))["results"]
            self.assertEqual([record["repo"] for record in records], ["owner/first", "owner/second"])
            self.assertTrue(all(record["summary"] == {"status": "ok"} for record in records))
            self.assertEqual(list(root.iterdir()), [evidence])


    def test_health_contract_cleanup_failure_retains_validator_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            evidence = root / "validator.log"
            evidence.write_text("partial validation", encoding="utf-8")
            evidence.with_suffix(".json").write_text("{}", encoding="utf-8")
            process = mock.Mock(returncode=1)
            process.wait.side_effect = subprocess.TimeoutExpired(["contract"], 5)

            def launch(*args, **kwargs):
                kwargs["stdout"].write("partial stdout")
                kwargs["stdout"].flush()
                return process

            with mock.patch.object(health_targets, "health_command", return_value=["contract"]), \
                 mock.patch.object(health_targets.subprocess, "Popen", side_effect=launch), \
                 mock.patch.object(health_targets, "stop_health_process_tree", return_value="cleanup failed"):
                result = health_targets.run_health_contract(
                    {"repo": "owner/repo", "local_path": None}, root, evidence, root
                )
            self.assertEqual(result["status"], "failed")
            self.assertIn("timed out", result["failure"])
            self.assertIn("cleanup failed", result["failure"])
            self.assertIn("evidence retained", result["failure"])
            self.assertEqual(result["stdout"], "partial stdout")
            self.assertEqual(sorted(path.name for path in root.iterdir()), ["validator.json", "validator.log"])


    def test_health_tree_stop_reports_windows_failure_and_bounds_root_reap(self) -> None:
        for failure in (
            health_targets.psutil.AccessDenied(123),
            health_targets.psutil.NoSuchProcess(123),
            OSError("process state unavailable"),
        ):
            with self.subTest(failure=failure):
                process = mock.Mock(pid=123)
                with mock.patch.object(health_targets.sys, "platform", "win32"), \
                     mock.patch.object(health_targets.psutil, "Process", side_effect=failure):
                    error = health_targets.stop_health_process_tree(process)
                self.assertIn("process-tree cleanup failed for PID 123", error)
                process.kill.assert_called_once_with()
                process.wait.assert_called_once_with(timeout=health_targets.HEALTH_CLEANUP_SECONDS)


    def test_health_tree_stop_bounds_failed_reap_after_successful_stop(self) -> None:
        process = mock.Mock(pid=123)
        process.wait.side_effect = subprocess.TimeoutExpired(["contract"], 10)
        with mock.patch.object(health_targets.sys, "platform", "linux"), \
             mock.patch.object(health_targets.signal, "SIGKILL", 9, create=True), \
             mock.patch.object(health_targets.os, "killpg", create=True) as stop:
            error = health_targets.stop_health_process_tree(process)
        stop.assert_called_once_with(123, 9)
        self.assertIn("root did not finish cleanup", error)
        process.wait.assert_called_once_with(timeout=health_targets.HEALTH_CLEANUP_SECONDS)


    def test_health_task_artifacts_use_repository_temp_layout(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            projects_root = pathlib.Path(directory)
            task_root, evidence, validation = health_targets.task_artifact_paths(
                projects_root,
                "thread-123",
            )
        self.assertEqual(
            task_root,
            projects_root / "tmp" / "Ceratops-AI-Agents-Kit" / "thread-123",
        )
        self.assertEqual(
            evidence,
            task_root / "_repository-health.json",
        )
        self.assertEqual(
            validation,
            task_root
            / "._repository-health.json.repository-validation",
        )


    def test_health_task_cleanup_removes_only_owned_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            projects_root = pathlib.Path(directory)
            task_root, evidence, validation = health_targets.task_artifact_paths(
                projects_root,
                "cleanup-test",
            )
            task_root.mkdir(parents=True)
            evidence.write_text("{}\n", encoding="utf-8")
            validation.mkdir()
            (validation / "owner__repo.log").write_text(
                "diagnostic\n",
                encoding="utf-8",
            )
            (validation / "owner__repo.json").write_text("{}\n", encoding="utf-8")
            (task_root / "._repository-health.json.partial.tmp").write_text(
                "partial\n",
                encoding="utf-8",
            )

            health_targets.cleanup_task_artifacts(
                task_root,
                evidence,
                validation,
            )
            self.assertFalse(task_root.exists())
            self.assertTrue(projects_root.exists())


    def test_health_task_cleanup_refuses_unowned_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            projects_root = pathlib.Path(directory)
            task_root, evidence, validation = health_targets.task_artifact_paths(
                projects_root,
                "cleanup-safety-test",
            )
            task_root.mkdir(parents=True)
            unexpected = task_root / "unowned.txt"
            unexpected.write_text("keep\n", encoding="utf-8")

            with self.assertRaisesRegex(RuntimeError, "unexpected task artifact"):
                health_targets.cleanup_task_artifacts(
                    task_root,
                    evidence,
                    validation,
                )
            self.assertTrue(unexpected.is_file())


    def test_health_task_cleanup_refuses_unowned_validator_reports(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            task_root, evidence, validation = health_targets.task_artifact_paths(
                pathlib.Path(directory), "cleanup-report-safety-test"
            )
            validation.mkdir(parents=True)
            unexpected = validation / "unrelated.json"
            unexpected.write_text("keep\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "unexpected validator evidence artifact"):
                health_targets.cleanup_task_artifacts(task_root, evidence, validation)
            self.assertEqual(unexpected.read_text(encoding="utf-8"), "keep\n")


    def test_health_task_id_rejects_path_escape(self) -> None:
        with tempfile.TemporaryDirectory() as directory, self.assertRaisesRegex(SystemExit, "task-id must contain only"):
            health_targets.task_artifact_paths(
                pathlib.Path(directory),
                "../escape",
            )


    def test_publication_discovery_follows_reusable_jobs_and_reports_gaps(self) -> None:
        with mock.patch.object(sys, "path", [str(HEALTH_TARGETS_PATH.parent), *sys.path]):
            from github_contract_engine import repository_validator
            from github_contract_engine.collectors import registries
        from github_contract_engine.collectors.repository import collect_repository
        from github_contract_engine.github_api import ApiResult

        root = "/repos/owner/tool"
        tree = root + "/git/trees/trunk?recursive=1"
        releases = root + "/releases?per_page=100"
        helper = ".github/workflows/package.yml"
        other = "owner/shared/.github/workflows/push.yaml@stable"
        endpoint = "/repos/owner/shared/contents/.github/workflows/push.yaml?ref=stable"
        args = ["--repo", "owner/tool", "--surface", "artifact", "--subset", "all", "--summary-json",
                "--check-id", "common.identity_contract", "--check-id", "common.live_registry_verification"]
        caller = {"on": "push", "jobs": {"delivery": {"uses": "./" + helper, "with": {"package": "workbench"}}}}
        reusable = {"on": "workflow_call", "jobs": {"forward": {
            "uses": other, "with": {"package": "${{ inputs.package }}"}}}}
        remote = {"on": "workflow_call", "jobs": {"upload": {
            "environment": {"url": "https://www.npmjs.com/package/@group/${{ inputs.package }}"},
            "steps": [{"run": "npm publish --provenance"}]}}}
        upload = {"uses": "pypa/gh-action-pypi-publish@v1"}
        test_package = {"environment": {"url": "https://test.pypi.org/p/sample"}, "steps": [
            {**upload, "with": {"repository-url": "https://test.pypi.org/legacy/"}}]}
        public_package = {"environment": {"url": "https://pypi.org/p/sample"}, "steps": [upload]}
        image = {"uses": "docker/build-push-action@v6",
                 "with": {"push": True, "tags": "ghcr.io/${{ github.repository }}:latest"}}
        github_npm = {
            "permissions": {"packages": "write"},
            "environment": {"url": "https://github.com/orgs/owner/packages/npm/package/workbench"},
            "steps": [
                {"uses": "actions/setup-node@v6", "with": {"registry-url": "https://npm.pkg.github.com"}},
                {"run": "npm publish", "env": {"NODE_AUTH_TOKEN": "${{ secrets.GITHUB_TOKEN }}"}},
            ],
        }
        github_nuget: dict[str, Any] = {
            "permissions": {"packages": "write"},
            "environment": {"url": "https://github.com/orgs/owner/packages/nuget/package/Demo"},
            "steps": [{"run": "dotnet nuget push Demo.nupkg --source https://nuget.pkg.github.com/owner/index.json "
                              "--api-key ${{ github.token }}"}],
        }
        npm = {
            "permissions": {"id-token": "write"},
            "environment": {"url": "https://www.npmjs.com/package/@group/workbench"},
            "steps": [
                {"uses": "actions/setup-node@v6", "with": {"node-version": "22.14.0"}},
                {"run": "npm install -g npm@11.5.1"},
                {"run": "npm ci\nnpm publish"},
            ],
        }
        nuget: dict[str, Any] = {
            "permissions": {"id-token": "write"},
            "environment": {"url": "https://www.nuget.org/packages/Demo"},
            "steps": [{"uses": "NuGet/login@v1"}, {"run": "dotnet nuget push Demo.nupkg"}],
        }
        cases = [
            ({"jobs": {"publish": {"steps": [
                {"run": 'gh release upload "$tag" "$file" --repo "$GITHUB_REPOSITORY"'}]}}}, "current release"),
            ({"jobs": {"publish": {"steps": [
                {"run": "gh release upload v1 file --repo '$GITHUB_REPOSITORY'"}]}}}, "unresolved"),
            ({"jobs": {"publish": {"steps": [
                {"run": 'gh release upload v1 file --repo "$GITHUB_REPOSITORY"',
                 "env": {"GITHUB_REPOSITORY": "other/tool"}}]}}}, "unresolved"),
            ({"jobs": {"publish": {"steps": [
                {"run": "gh release upload v1 file --repo other/tool"}]}}}, "unresolved"),
            ({"jobs": {"npm": github_npm, "nuget": github_nuget}}, "github"),
            ({"jobs": {"npm": npm, "nuget": nuget}}, "public"),
            ({"jobs": {"github": github_npm, "npm": npm, "nuget": github_nuget}}, "mixed"),
            ({"jobs": {"github": {**github_npm, "permissions": {}}, "sibling": github_nuget}}, "missing packages"),
            ({"jobs": {"npm": {**npm, "permissions": {}}, "sibling": nuget}}, "missing token"),
            ({"jobs": {"nuget": {**nuget, "steps": nuget["steps"][1:]}, "sibling": npm}}, "missing login"),
            ({"jobs": {"publish": {**github_npm, "environment": npm["environment"]}}}, "unresolved"),
            ({"jobs": {"publish": {"steps": github_nuget["steps"]}}}, "unresolved"),
            (caller, "found"),
            ({"jobs": {"test": test_package, "publish": public_package}}, "two registries"),
            ({"jobs": {"push": {"steps": [image]}}}, "image"),
            ({"jobs": {"publish": {"steps": [upload]}}}, "unresolved"),
            ({"jobs": {"publish": {"environment": {"url": "https://pypi.org/p/demo"}, "steps": [
                {**upload, "with": {"repository-url": "https://private.invalid/"}}]}}}, "unresolved"),
            ({"jobs": {"build": {"steps": [{"run": "echo 'npm publish'\n# uv publish\nnpm publish --dry-run"},
                {"uses": "actions/upload-artifact@v4"}, {"if": False, **upload}]}}}, "none"),
            ({"jobs": {"publish": {"uses": "./.github/workflows/absent.yml"}}}, "unavailable"),
            (caller, "unavailable"),
            (caller, "found"),
        ]
        for entry, outcome in cases:
            files = {".github/workflows/deploy.yaml": entry, helper: reusable}
            with (
                self.subTest(outcome=outcome),
                mock.patch("github_contract_engine.collect_observed_states.run_gh_api") as inventory,
                mock.patch("github_contract_engine.collectors.repository.run_gh_api") as blob,
                mock.patch("github_contract_engine.collectors.local_repository.run_gh_api") as contents,
                mock.patch.object(registries, "http_json") as registry,
                mock.patch.object(registries, "run_gh_api") as packages,
                mock.patch.object(repository_validator, "write_json") as report,
            ):
                inventory.side_effect = [
                    ApiResult(True, "GET", root, {"default_branch": "trunk"}) if url == root else
                    ApiResult(True, "GET", tree, {"tree": [
                        {"path": path, "type": "blob", "sha": str(i)} for i, path in enumerate(files)]}) if url == tree else
                    ApiResult(True, "GET", url, [])
                    for url in (root, releases, root + "/tags?per_page=100", tree)
                ]
                blob.side_effect = [
                    ApiResult(True, "GET", root + "/git/blobs/" + str(i), {
                        "encoding": "base64", "content": base64.b64encode(json.dumps(doc).encode()).decode()
                    }) for i, doc in enumerate(files.values())
                ]
                contents.return_value = ApiResult(outcome != "unavailable", "GET", endpoint,
                    {"encoding": "base64", "content": base64.b64encode(json.dumps(remote).encode()).decode()},
                    status=503 if outcome == "unavailable" else 200, message="unavailable")
                registry.return_value = {"name": "@group/workbench", "dist-tags": {"latest": "2.1.0"},
                    "versions": {"2.1.0": {"dist": {"tarball": "https://registry.npmjs.org/group/-/workbench.tgz"}}}}
                if outcome == "two registries":
                    registry.return_value = {"info": {"name": "sample", "version": "2.0"},
                        "urls": [{"filename": "sample.whl", "url": "https://files.pythonhosted.org/sample.whl"}]}
                versions = "/users/owner/packages/container/tool/versions?per_page=100"
                packages.return_value = ApiResult(True, "GET", versions, [{"name": "sha256:1234"}])
                case_args = list(args)
                checked_publishers = outcome in {"github", "public", "mixed", "missing packages", "missing token", "missing login"}
                if checked_publishers:
                    case_args.extend(("--levels", "PASS,ERROR,SKIP,WARN,NEEDS_AI_AGENT_REVIEW"))
                    for check in ("github_packages.publish_guard", "npm.trusted_publishing_and_provenance",
                                  "nuget.trusted_publishing", "common.short_lived_identity_policy"):
                        case_args.extend(("--check-id", check))
                    packages.return_value = ApiResult(True, "GET", versions, [{"name": "1.0.0"}])
                    registry.side_effect = lambda url: (
                        {"versions": ["1.0.0"]} if "nuget.org" in url else registry.return_value
                    )
                repository_validator.main(case_args)
                summary = report.call_args.args[0]
                actual = summary["publication"]
                self.assertTrue(all(call.args[0] == "GET" for call in inventory.call_args_list))
                self.assertIn(mock.call("GET", releases, paginate=True), inventory.call_args_list)
                if checked_publishers:
                    findings = {item["check_id"]: item["level"] for item in summary["findings"]}
                    self.assertEqual(actual["unresolved"], [])
                    self.assertEqual(findings["github_packages.publish_guard"],
                                     "ERROR" if outcome == "missing packages" else
                                     "PASS" if outcome in {"github", "mixed"} else "SKIP")
                    self.assertEqual(findings["npm.trusted_publishing_and_provenance"],
                                     "ERROR" if outcome == "missing token" else
                                     "SKIP" if outcome in {"github", "missing packages"} else "PASS",
                                     [item for item in summary["findings"] if item["check_id"].startswith("npm.")])
                    self.assertEqual(findings["nuget.trusted_publishing"],
                                     "ERROR" if outcome == "missing login" else
                                     "PASS" if outcome in {"public", "missing token"} else "SKIP")
                    self.assertEqual(findings["common.short_lived_identity_policy"], "PASS")
                    if outcome in {"github", "missing packages"}:
                        registry.assert_not_called()
                        self.assertEqual({item["artifact_type"] for item in actual["destinations"]},
                                         {"github_packages_npm", "github_packages_nuget"})
                    if outcome == "github":
                        self.assertEqual(findings["common.live_registry_verification"], "PASS")
                elif outcome == "current release":
                    self.assertEqual(
                        [(item["artifact_type"], item["registry"], item["package_or_image_name"])
                         for item in actual["destinations"]],
                        [("github_release_binary", "github.com", "owner/tool")],
                    )
                elif outcome == "found":
                    contents.assert_called_once_with("GET", endpoint)
                    registry.assert_called_once_with("https://registry.npmjs.org/@group%2Fworkbench")
                    self.assertEqual(actual["packages"][0]["version"], "2.1.0")
                    self.assertEqual(actual["destinations"][0]["job"], "upload")
                elif outcome == "two registries":
                    self.assertEqual({call.args[0] for call in registry.call_args_list},
                        {"https://pypi.org/pypi/sample/json", "https://test.pypi.org/pypi/sample/json"})
                    self.assertEqual(len(actual["packages"]), 2)
                    self.assertTrue(all(item["ok"] for item in actual["packages"]))
                elif outcome == "image":
                    packages.assert_called_once_with("GET", versions, paginate=True)
                    registry.assert_not_called()
                    self.assertEqual(actual["packages"][0]["files"], [{"image": "ghcr.io/owner/tool@sha256:1234"}])
                else:
                    registry.assert_not_called()
                if outcome == "unresolved":
                    self.assertIn(".github/workflows/deploy.yaml: publish", actual["unresolved"][0])
                    self.assertIn("environment.url", actual["unresolved"][0])
                elif outcome == "unavailable":
                    self.assertTrue(actual["errors"])
                    self.assertEqual(summary["findings"][0]["kind"], "collection_error")
                else:
                    self.assertEqual(actual["errors"] + actual["unresolved"], [])

        # A publication plan uses the local workflow for job evidence and the
        # explicit contract for registry coordinates.
        declared = [
            {"artifact_type": "npm_package", "registry": "npmjs.com", "package_or_image_name": "@group/workbench"},
            {"artifact_type": "github_packages_nuget", "registry": "nuget.pkg.github.com", "package_or_image_name": "Demo"},
        ]
        contract_path = REPO_ROOT / "skills/ceratops-repo-lifecycle/references/contracts/artifact-deterministic-contract.json"
        contract = json.loads(contract_path.read_text(encoding="utf-8"))
        rules = [{**rule, "surface": "artifact"} for rule in contract["checks"]
                 if rule["id"] in {"npm.trusted_publishing_and_provenance", "github_packages.publish_guard"}]
        for npm_permissions, github_permissions in (({}, {}), (npm["permissions"], github_nuget["permissions"])):
            jobs = {
                "npm": {**npm, "permissions": npm_permissions},
                "github": {**github_nuget, "permissions": github_permissions},
                "unrelated": {"permissions": {"id-token": "write", "packages": "write"}, "steps": []},
            }
            path = ".github/workflows/publish.yml"
            result = collect_repository(
                {}, {"owner": "owner", "repo": "tool", "audit_only": False, "artifact_contracts": declared},
                {"files": [path], "texts": {path: json.dumps({"jobs": jobs})}},
                rules, contract["artifact_type_system"],
            )
            evidence = result["publication"]
            self.assertEqual(evidence["destinations"], declared)
            self.assertEqual(evidence["unresolved"], [])
            self.assertEqual(bool(evidence["missing_tokens"]["npm_package"]), not npm_permissions)
            self.assertEqual(bool(evidence["missing_packages"]), not github_permissions)
            self.assertEqual(evidence["workflows"]["npm_publishing"]["node_versions"], ["22.14.0"])

        for package_name, matches in (
            ("workbench", True), ("@owner/workbench", True), ("@OWNER/Workbench", True),
            ("@other/workbench", False), ("@owner/other", False),
        ):
            with self.subTest(package_name=package_name):
                package = {"artifact_type": "github_packages_npm", "registry": "npm.pkg.github.com",
                           "package_or_image_name": package_name}
                source = json.dumps({"jobs": {"publish": github_npm}})
                result = collect_repository(
                    {}, {"owner": "owner", "repo": "tool", "audit_only": False, "artifact_contracts": [package]},
                    {"files": [path], "texts": {path: source}}, rules, contract["artifact_type_system"],
                )
                evidence = result["publication"]
                self.assertEqual(evidence["destinations"], [package])
                self.assertEqual(bool(evidence["unresolved"]), not matches)

    def test_compact_health_result_reports_community_profile_score(self) -> None:
        result = health_targets.compact_contract_result(
            {
                "repo": "Ceratops-Code/example",
                "local_path": REPO_ROOT,
                "status": "completed",
                "exit_code": 2,
                "failure": None,
                "summary": {
                    "community_profile": {
                        "health_percentage": 87,
                        "target_percentage": 100,
                    },
                    "result_counts": {"ERROR": 1},
                    "findings": [],
                    "approved_drift": [],
                },
            },
            [],
            0,
        )
        self.assertEqual(
            result["community_profile"],
            {"health_percentage": 87, "target_percentage": 100},
        )
