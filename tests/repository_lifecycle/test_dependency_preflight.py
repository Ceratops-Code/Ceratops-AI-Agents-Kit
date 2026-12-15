from __future__ import annotations

import hashlib
import json
import pathlib
import subprocess
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import MagicMock, Mock

import pytest

from tests.repository_lifecycle.support import load_pr_workflow_module
from tests.support.repositories import run_git


@pytest.mark.parametrize(("case", "fault"), [
    ("retarget", None), ("retarget", "before patch"), ("retarget", "after patch"),
    ("upstream", None), ("upstream", "before comment"), ("upstream", "after comment"),
    ("upstream", "before patch"), ("upstream", "after patch"),
    ("mixed", None), ("renamed", None), ("partial", None), ("new head", None),
    ("closed during review", None), ("new head during review", None),
])
@pytest.mark.parametrize("bot", ["dependabot", "renovate"])
def test_dependency_pr_policy_after_interruption(monkeypatch, case, fault, bot):
    queue = load_pr_workflow_module(monkeypatch, "dependency_queue")
    repo = "owner/repo"
    key = (repo, 12)
    snapshot = {"queue": [{"repo": repo, "default_branch": "main"}]}
    live = {"state": "OPEN", "base_ref": "main", "author": "app/" + bot,
            "is_cross_repository": False, "head_oid": "head", "base_oid": "base"}
    pull: dict[str, Any] = {"state": "open", "changed_files": 2 if case == "partial" else 1,
            "user": {"login": bot + "[bot]"}, "head": {"repo": {"full_name": repo}, "sha": "head"},
            "base": {"repo": {"full_name": repo}, "sha": "base", "ref": "main"}}
    if case == "new head":
        pull["head"]["sha"] = "another"
    path = "import/package.json"
    files = [{"filename": path}]
    if case == "mixed":
        files[0]["filename"] = "maintained/package.json"
    if case == "renamed":
        files[0].update(status="renamed", previous_filename="maintained/package.json")
    upstream = {} if case == "retarget" else {key: {path}}
    comments: list[dict[str, str]] = []
    patches: list[dict[str, str]] = []

    def api(method, endpoint, body=None, *, paginate=False):
        nonlocal fault
        if method == "GET" and endpoint.endswith("/git/ref/heads/release/local"):
            return SimpleNamespace(ok=True, data={"ref": "refs/heads/release/local"})
        if method == "GET" and endpoint.endswith("/pulls/12"):
            if comments and case == "closed during review":
                pull["state"] = "closed"
            if comments and case == "new head during review":
                pull["head"]["sha"] = "another"
            return SimpleNamespace(ok=True, data=pull)
        if method == "GET":
            assert paginate
            if endpoint.endswith("/pulls/12/files?per_page=100"):
                return SimpleNamespace(ok=True, data=files)
            assert endpoint.endswith("/issues/12/comments?per_page=100")
            return SimpleNamespace(ok=True, data=comments)
        effect = "comment" if method == "POST" else "patch"
        if fault == "before " + effect:
            fault = None
            raise OSError("interruption before " + effect)
        if effect == "comment":
            assert endpoint.endswith("/issues/12/comments") and "upstream" in body["body"]
            comments.append(body)
        else:
            assert (method, endpoint) == ("PATCH", f"repos/{repo}/pulls/12")
            if case == "retarget":
                assert body == {"base": "release/local"}
                live["base_ref"] = pull["base"]["ref"] = "release/local"
            else:
                assert body == {"state": "closed"}
                pull["state"] = "closed"
            patches.append(body)
        if fault == "after " + effect:
            fault = None
            raise OSError("interruption after " + effect)
        return SimpleNamespace(ok=True)

    monkeypatch.setattr(queue, "run_gh_api", api)
    monkeypatch.setattr(queue, "fetch_pr_batch", lambda *_: ({key: dict(live)}, []))
    for _ in range(3):
        expected_block = bool(fault) or case in {"mixed", "renamed", "partial", "new head", "new head during review"}
        details, blockers = queue.apply_dependency_pr_policy(snapshot, {key: dict(live)}, upstream_manifests=upstream)
        assert bool(blockers) == expected_block
        if not expected_block:
            if case == "retarget":
                assert details[key]["base_ref"] == "release/local"
            else:
                assert details[key]["closed_as_upstream"]
    assert len(comments) == int(case in {"upstream", "closed during review", "new head during review"})
    assert len(patches) == int(case in {"retarget", "upstream"})


@pytest.mark.parametrize(("current_base", "auto_merge", "message"), [
    ("maintenance", None, "PR target changed to 'maintenance'"),
    ("main", {"enabled_by": "maintainer"}, "PR has auto-merge enabled"),
])
def test_dependabot_retarget_preserves_existing_pr_controls(
    monkeypatch, current_base, auto_merge, message,
):
    queue = load_pr_workflow_module(monkeypatch, "dependency_queue")
    repo = "owner/repo"
    key = (repo, 12)
    snapshot = {"queue": [{"repo": repo, "default_branch": "main"}]}
    live = {"state": "OPEN", "base_ref": "main", "author": "app/dependabot", "is_cross_repository": False}

    def api(method, endpoint):
        assert method == "GET"
        if endpoint.endswith("/git/ref/heads/release/local"):
            return SimpleNamespace(ok=True, data={"ref": "refs/heads/release/local"})
        return SimpleNamespace(ok=True, data={
            "state": "open", "user": {"login": "dependabot[bot]"},
            "head": {"repo": {"full_name": repo}},
            "base": {"repo": {"full_name": repo}, "ref": current_base},
            "auto_merge": auto_merge,
        })

    monkeypatch.setattr(queue, "run_gh_api", api)
    _, blockers = queue.apply_dependency_pr_policy(snapshot, {key: live})
    assert len(blockers) == 1
    assert message in blockers[0]["message"]


@pytest.mark.parametrize("annotation_state,wait_status,bot_state,has_prs", [
    *((annotation, wait, bot, True)
      for annotation in ("clear", "warning", "unavailable")
      for wait in ("ready", "timed_out", "failed")
      for bot in ("absent", "renovate", "renovate_clean", "configured",
                  "configuration_failed", "lookup_failed", "unavailable")),
    # With no PRs, rebase/CI-message states do not apply. Exercise each observed
    # bot state and interruption once without multiplying equivalent cases.
    *(("clear", "ready", bot, False) for bot in ("renovate_clean", "configured", "renovate",
                                                "configuration_failed", "lookup_failed", "unavailable")),
])
@pytest.mark.parametrize("interruption", ["none", "before_write", "after_write"])
def test_dependency_review_collects_evidence_after_rebase_wait(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, wait_status: str,
    annotation_state: str, interruption: str, bot_state: str, has_prs: bool,
) -> None:
    queue = load_pr_workflow_module(monkeypatch, "dependency_queue")
    common = load_pr_workflow_module(monkeypatch, "dependency_common")
    order = []
    old = {
        "title": "Bump demo from 1.0.0 to 1.0.1",
        "head_oid": "a" * 40, "files": [{"path": "old.txt"}],
    }
    new = {
        **old, "head_oid": "b" * 40, "base_oid": "c" * 40,
        "head_ref": "dependabot/npm_and_yarn/demo-1.0.1",
        "files": [{"path": ".github/workflows/ci.yml"}, {"path": "package.json"}],
        "rebase_wait": {"status": wait_status},
    }
    pr = {"repo": "owner/repo", "number": 1, "title": old["title"]}
    snapshot: dict[str, Any] = {
        "outcome": {"blocked": False}, "summary": {"org": "owner"},
        "open_dependabot_prs": [pr] if has_prs else [], "open_dependabot_alerts": [],
    }
    monkeypatch.setattr(
        queue, "refresh_snapshot",
        lambda *_: (snapshot, subprocess.CompletedProcess([], 0, "", "")),
    )
    observed = []
    if bot_state != "absent":
        snapshot["repositories"] = [{"full_name": "owner/repo", "name": "repo", "archived": False}]
    if bot_state in {"renovate", "renovate_clean"}:
        observed = [
            {"number": 2, "title": old["title"], "pull_request": {}, "user": {"login": "renovate[bot]"},
             "html_url": "https://github.com/owner/repo/pull/2",
             "body": "Job log: https://developer.mend.io/github/owner/repo"},
            {"number": 3, "title": "Dependency Dashboard", "user": {"login": "renovate[bot]"},
             "html_url": "https://github.com/owner/repo/issues/3", "updated_at": "2026-11-01T00:00:00Z",
             "body": ("## Configuration Errors\nInvalid registry setting\n" if bot_state == "renovate" else "")
                      + "## Detected Dependencies\n<details><summary>rust-toolchain (1)</summary>\n<blockquote>\n"
                        "<details><summary>rust-toolchain.toml (1)</summary>\n\n - `rust 1.87.0`\n</details>\n</blockquote>\n</details>\n## Open\nTwo PRs"},
        ]
        if not has_prs:
            observed = [issue for issue in observed if "pull_request" not in issue]
    if bot_state in {"configured", "configuration_failed", "lookup_failed"}:
        (tmp_path / "renovate.json").write_text('{"extends":["config:recommended"]}')
    if bot_state == "lookup_failed":
        observed.append({"number": 3, "title": "Dependency Dashboard", "user": {"login": "renovate[bot]"},
                         "body": "## Dependency Lookup Warnings\nRegistry lookup failed"})
    api = Mock(return_value=SimpleNamespace(ok=bot_state != "unavailable", data=observed,
        state=Mock(return_value={"error": "GitHub access denied", "exit_code": 1})))
    monkeypatch.setattr(queue, "run_gh_api", api)
    config_files = ["renovate.json"] if (tmp_path / "renovate.json").is_file() else []
    native_read = Mock(return_value={"status": "ok", "config_paths": config_files, "errors": [],
                                     "declarations": {}, "dependency_files": [], "effective_settings": {
                                         "baseBranchPatterns": ["release/local"], "vulnerabilityAlerts": {"enabled": False},
                                         "osvVulnerabilityAlerts": False, "dependencyDashboard": {"enabled": True},
                                     }})
    if bot_state == "configuration_failed":
        native_read.return_value = {"status": "blocked", "errors": ["Preset loading failed"]}
    monkeypatch.setattr(queue, "read_renovate_configuration", native_read)
    monkeypatch.setattr(queue, "fetch_pr_batch", lambda *_: ({("owner/repo", number): old
        for number in (([1, 2] if bot_state in {"renovate", "renovate_clean"} else [1]) if has_prs else [])}, []))

    def wait(details: dict[Any, Any], whole_queue: bool):
        assert whole_queue
        if has_prs:
            assert details[("owner/repo", 1)]["head_oid"] == "a" * 40
        order.append("wait")
        return {key: {**new, "author": "renovate[bot]" if key[1] == 2 else "app/dependabot",
                      "title": "Update dependency demo to v1.0.1" if key[1] == 2 else old["title"]}
                for key in details}, (
            [{"repo": "owner/repo", "pr": 1, "check": "branch_freshness", "message": "unavailable"}]
            if has_prs and wait_status == "failed" else []
        )

    monkeypatch.setattr(queue, "wait_for_dependency_rebases", wait)
    monkeypatch.setattr(queue, "queued_repositories", lambda _: [{"repo": "owner/repo", "name": "repo"}])
    monkeypatch.setattr(
        common, "run_command",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, "https://github.com/owner/repo.git" if "remote" in command else str(tmp_path), ""
        ),
    )

    def ci(_: pathlib.Path):
        assert order == ["wait"]
        order.append("ci")
        return {"status": "ok"}

    monkeypatch.setattr(queue, "exact_ci_evidence", ci)
    monkeypatch.setattr(queue, "alert_registry_evidence", Mock(side_effect=AssertionError("Unexpected PR lookup")))
    annotations: dict[str, Any] = {
        "status": "unavailable" if annotation_state == "unavailable" else "ok",
        "counts": {"warning": int(annotation_state == "warning"), "failure": 0, "notice": 1},
        "annotations": [], "error": "GitHub messages unavailable",
    }

    def messages(repo: str, head: str):
        assert repo == "owner/repo" and head == new["head_oid"]
        return annotations

    monkeypatch.setattr(queue, "fetch_ci_annotations", messages)

    def comparison(checkout: pathlib.Path, base: str, head: str, **alert_context: Any):
        assert base == new["base_oid"] and head == new["head_oid"]
        assert order in (["wait", "ci"], ["wait", "ci", "tree"])
        order.append("tree")
        return {"base": base, "head": head, "errors": [], "files": ["package.json"], "updates": [{
            "package": "demo", "ecosystem": "npm", "dependency_kind": "package", "change": "updated",
            "current_version": "1.0.0", "target_version": "1.0.1", "update_type": "patch", "sources": [],
            "dependency_tree": {"status": "ok", "commit": head, "sources": []},
        }]}

    monkeypatch.setattr(queue, "read_pr_dependency_changes", comparison)
    monkeypatch.setattr(queue, "emit_result", lambda *_: None)
    monkeypatch.setattr(queue, "apply_dependency_pr_policy", lambda *_, **__: pytest.fail(
        "Standalone review must not retarget without explicit authorization.",
    ))
    output = tmp_path / "review.json"
    args = queue.build_parser().parse_args([
        "review", "--org", "owner",
        "--snapshot-helper", str(tmp_path / "snapshot.py"),
        "--snapshot", str(tmp_path / "snapshot.json"), "--output", str(output),
        "--workspace-root", str(tmp_path),
        "--checkout", f"owner/repo={tmp_path}",
    ])
    write = queue.write_json

    def interrupted_write(path: pathlib.Path, payload: dict[str, Any]):
        if interruption == "after_write":
            write(path, payload)
        raise RuntimeError("interrupted report write")

    if interruption != "none":
        monkeypatch.setattr(queue, "write_json", interrupted_write)
        with pytest.raises(RuntimeError, match="interrupted report write"):
            queue.prepare_dependency_review(args)
        assert output.exists() == (interruption == "after_write")
        monkeypatch.setattr(queue, "write_json", write)
        order.clear()
    assert queue.prepare_dependency_review(args) == 0
    payload = json.loads(output.read_text(encoding="utf-8"))
    repository = payload["repositories"][0]
    if not has_prs:
        assert repository["checkout"] == repository["exact_ci"] == {"status": "not_required"}
    if has_prs:
        assert repository["checkout"]["explicit"] is True
        result_pr = repository["pull_requests"][0]
        assert result_pr["live"]["head_oid"] == "b" * 40
        assert result_pr["decision_gates"]["rebase_repair_required"] == (wait_status == "timed_out")
        assert result_pr["ci_annotations"] == annotations
        assert result_pr["decision_gates"]["ci_warning_review_required"] == (annotation_state == "warning")
    count = (2 if bot_state in {"renovate", "renovate_clean"} else 1) if has_prs else 0
    assert payload["summary"]["ci_warning_annotations"] == count * int(annotation_state == "warning")
    assert payload["summary"]["ci_annotation_reads_unavailable"] == count * int(annotation_state == "unavailable")
    assert payload["outcome"]["blocked"] == (
        has_prs and (wait_status == "failed" or annotation_state == "unavailable")
        or bot_state in {"renovate", "configuration_failed", "lookup_failed", "unavailable"}
    )
    assert payload["outcome"]["queue_present"] == has_prs
    assert payload["outcome"]["attention_required"] == (has_prs or payload["outcome"]["blocked"])
    assert payload["outcome"]["routine"] == (not has_prs and not payload["outcome"]["blocked"])
    assert order == ["wait"] + (["ci"] if has_prs else []) + ["tree"] * count
    assert payload["summary"]["open_dependency_prs"] == count
    assert payload["summary"]["open_renovate_prs"] == int(has_prs and bot_state in {"renovate", "renovate_clean"})
    if bot_state not in {"absent", "unavailable"}:
        processing = payload["dependency_processing"]["owner/repo"]
        assert {"hosted_job_status", "job_log_links", "reason", "next_action"}.isdisjoint(processing)
        assert processing["configuration"]["status"] == ("blocked" if bot_state == "configuration_failed" else "ok")
        assert native_read.call_count == 1 + (interruption != "none")
        assert native_read.call_args.args == (None,)
        assert bool(processing["problems"]) == (bot_state in {"renovate", "lookup_failed"})
        if bot_state in {"renovate", "renovate_clean"}:
            assert processing["dashboard"]["dependency_files"] == ["rust-toolchain.toml"]
        assert repository["dependency_processing"] == processing
        if has_prs and bot_state in {"renovate", "renovate_clean"}:
            assert repository["pull_requests"][1]["provider"] == "renovate"
        if bot_state == "renovate":
            assert "Invalid registry setting" in processing["problems"][0]
        elif bot_state in {"configuration_failed", "lookup_failed"}:
            failure = next(item for item in payload["blockers"] if item["check"] == "renovate_processing")
            if bot_state == "configuration_failed":
                assert failure["evidence"]["configuration"]["errors"] == ["Preset loading failed"]
            else:
                assert "Registry lookup failed" in failure["problems"][0]
        else:
            assert not any(item["check"] == "renovate_processing" for item in payload["blockers"])
    elif bot_state == "unavailable":
        assert any(item.get("evidence", {}).get("error") == "GitHub access denied" for item in payload["blockers"])
    else:
        api.assert_not_called()
    order.clear()
    assert queue.prepare_dependency_review(args) == 0
    repeated = json.loads(output.read_text(encoding="utf-8"))
    assert repeated["repositories"] == payload["repositories"]
    assert repeated["summary"] == payload["summary"]
    assert repeated["outcome"] == payload["outcome"]
    if not has_prs and (bot_state, wait_status, annotation_state, interruption) == ("configured", "ready", "clear", "none"):
        order.clear()
        native_read.return_value.update(ignored_local_configs=["renovate.json"])
        assert queue.prepare_dependency_review(args) == 0
        reviewed = json.loads(output.read_text())
        assert reviewed["outcome"]["routine"] and not reviewed["outcome"]["blocked"]
        assert reviewed["summary"]["dependency_findings"] == [{"repo": "owner/repo", "kind": "information",
            "message": "The shared Renovate policy ignores the local settings in renovate.json."}]

    if (bot_state, wait_status, annotation_state, interruption) == ("absent", "ready", "clear", "none"):
        snapshot["repositories"] = [{"full_name": "owner/repo", "name": "repo", "fork": True}]
        args.retarget_dependency_prs = True
        retarget = Mock(return_value=({("owner/repo", 1): old}, []))
        monkeypatch.setattr(queue, "apply_dependency_pr_policy", retarget)
        for scope in (["old.txt"], ["owned/**"], []):
            native_read.return_value = {"status": "ok", "errors": [], "declarations": {
                "renovate.json": {"forkProcessing": "enabled", "includePaths": scope}}}
            retarget.reset_mock()
            order.clear()
            assert queue.prepare_dependency_review(args) == 0
            scoped = json.loads(output.read_text())
            if scope == ["old.txt"]:
                assert set(retarget.call_args.args[1]) == {("owner/repo", 1)}
            else:
                retarget.assert_not_called()
                assert any(item["check"] == "dependency_ownership" for item in scoped["blockers"])

        # The weekly report consumes the PR disposition before planning work on a checkout.
        repo = "romanostr/codex-desktop-app-patcher"
        key = (repo, 12)
        args.automation_dir = tmp_path
        catalog = MagicMock()
        article = b"\n## `package-ecosystem`\n| npm | `npm` | 1 |\n| pip | `pip` | 1 |\n| Rust Toolchain | `rust-toolchain` | 1 |\n"
        catalog.return_value.__enter__.return_value.read.return_value = article
        monkeypatch.setattr(queue.urllib.request, "urlopen", catalog)
        schema = Mock(return_value={"definitions": {"enabledManagers": {"items": {"enum": ["npm", "custom.regex"]}},
                                                      "npm": {"default": {"managerFilePatterns": ["package.json"]}}}})
        monkeypatch.setattr(queue, "http_json", schema)
        snapshot["repositories"] = [{"full_name": repo, "default_branch": "main"}]
        snapshot["open_dependabot_prs"] = [{"repo": repo, "number": 12}]
        snapshot["outcome"]["queue_present"] = True
        snapshot["summary"].update(open_dependabot_prs=1, repositories_with_work=1)
        native_read.return_value = {"status": "ok", "central_only": True}
        imported = {"files": [{"path": "app/code/asar/package.json"}]}
        monkeypatch.setattr(queue, "fetch_pr_batch", Mock(return_value=({key: imported}, [])))
        wait_empty = Mock(return_value=({}, []))
        monkeypatch.setattr(queue, "wait_for_dependency_rebases", wait_empty)
        monkeypatch.setattr(queue, "queued_repositories", Mock(return_value=[{"repo": repo}]))
        retarget.return_value = ({key: {"state": "CLOSED", "closed_as_upstream": True}}, [])
        retarget.reset_mock()
        assert queue.prepare_dependency_review(args) == 0
        assert retarget.call_args.kwargs["upstream_manifests"] == {key: {"app/code/asar/package.json"}}
        wait_empty.assert_called_once_with({}, True)
        report = json.loads(output.read_text())
        assert report["outcome"]["routine"]
        assert not report["outcome"]["queue_present"]
        assert report["summary"]["open_dependabot_prs"] == report["summary"]["open_dependency_prs"] == 0
        assert report["summary"]["repositories_with_work"] == 0
        assert report["repositories"][0]["checkout"] == {"status": "not_required"}
        assert report["summary"]["dependency_findings"] == [{"repo": repo, "kind": "information",
            "message": "Closed dependency PR #12. All its changed files come from upstream."}]
        assert catalog.call_count == schema.call_count == 1

        # Each vendor's catalog is read once across repositories. Surface only
        # unassigned ecosystems and missing registrations in maintained paths.
        catalog.return_value.__enter__.return_value.read.return_value = article + b"| New | `new-ecosystem` | 1 |\n"
        second_repo = "romanostr/example"
        snapshot["open_dependabot_prs"] = []
        snapshot["outcome"]["queue_present"] = False
        monkeypatch.setattr(queue, "fetch_pr_batch", Mock(return_value=({}, [])))
        snapshot["repositories"].append({"full_name": second_repo, "default_branch": "main"})
        import base64

        from github_contract_engine.collectors import local_repository
        from github_contract_engine.collectors import repository as github_repository

        preset = {"requireConfig": "ignored", "baseBranchPatterns": ["release/local"]}
        monkeypatch.setattr(local_repository, "run_gh_api", Mock(return_value=SimpleNamespace(ok=True, data={
            "content": base64.b64encode(json.dumps(preset).encode()).decode()})))
        monkeypatch.setattr(local_repository, "run_gh_graphql", Mock(return_value=SimpleNamespace(ok=True, data={
            "data": {"repository": {"db0": {"text": "version: 2\nupdates:\n- {package-ecosystem: uv, directory: /scripts, target-branch: release/local, schedule: {interval: weekly}}"}}}})))
        monkeypatch.setattr(queue, "read_renovate_configuration", local_repository.read_renovate_configuration)
        schema.return_value["definitions"]["enabledManagers"]["items"]["enum"].append("new-opt-in")
        schema.return_value["definitions"]["new-opt-in"] = {"default": {"managerFilePatterns": []}}
        groups = {"cargo": "scripts/Cargo.toml", "pep621": "scripts/pyproject.toml", "maven": "vendor/pom.xml"}
        api.return_value.data = [{"number": 3, "title": "Dependency Dashboard", "user": {"login": "renovate[bot]"},
            "body": "## Detected Dependencies\n" + "".join(
                f"<details><summary>{manager} (1)</summary>\n<blockquote>\n<details><summary>{path} (1)</summary>\n\n - \x60dependency\x60\n</details>\n</blockquote>\n</details>\n"
                for manager, path in groups.items())}]
        tree = {"tree": [{"type": "blob", "path": path, "sha": str(index)}
                         for index, path in enumerate([*groups.values(), "scripts/uv.lock"])]}
        monkeypatch.setattr(github_repository, "run_gh_api", Mock(return_value=SimpleNamespace(ok=True, data=tree)))
        monkeypatch.setattr(github_repository, "run_gh_graphql", Mock(return_value=SimpleNamespace(ok=True, data={
            "data": {"repository": {"f0": {"text": ""}, "f1": {"text": "[project]"}, "f2": {"text": "<project/>"}}}})))
        assert queue.prepare_dependency_review(args) == 0
        assert catalog.call_count == schema.call_count == 2
        changed = json.loads(output.read_text())
        findings = [(f["repo"], f["message"]) for f in changed["summary"]["dependency_findings"]]
        assert sum("new-ecosystem" in msg for _, msg in findings) == 1
        assert sum("new-opt-in" in msg for _, msg in findings) == 1
        assert any(name == repo and "scripts/Cargo.toml" in msg for name, msg in findings)
        assert all("vendor/pom.xml" not in msg for name, msg in findings if name == repo)
        assert all("pyproject.toml" not in msg for _, msg in findings)
        assert changed["outcome"]["attention_required"] and not changed["outcome"]["blocked"]
        catalog.return_value.__enter__.return_value.read.return_value = b"page layout changed"
        schema.side_effect = OSError("service unavailable")
        assert queue.prepare_dependency_review(args) == 0
        unavailable = json.loads(output.read_text())
        assert sum(f["kind"] == "catalog_unavailable" for f in unavailable["summary"]["dependency_findings"]) == 2
        assert not unavailable["outcome"]["blocked"]


@pytest.mark.parametrize("case", ["runtime", "npm", "lock_only", "action", "gradle", "check_summary",
                                  "malformed_summary", "unsupported", "malformed"])
def test_dependency_changes_follow_pr_commits(tmp_path, monkeypatch, case):
    evidence = load_pr_workflow_module(monkeypatch, "dependency_evidence")
    checkout = tmp_path / "checkout"
    old: dict[str, str] = {}
    new: dict[str, str] = {}
    for files, after in ((old, False), (new, True)):
        if case == "runtime":
            minor = 15 if after else 14
            files["scripts/pyproject.toml"] = f'[project]\nrequires-python = ">=3.{minor},<3.{minor + 1}"\n'
            files[".github/workflows/release.yml"] = (
                "jobs:\n  build:\n    steps:\n      - uses: actions/setup-python@v7\n"
                f"        with:\n          python-version: '3.{minor}'\n"
            )
        elif case in {"npm", "lock_only"}:
            versions = dict(zip(("@types/node", "@types/react", "vite", "vitest"),
                                ("26.6.11", "19.3.3", "8.4.0", "5.1.2") if after else
                                ("26.6.6", "19.3.0", "8.3.8", "5.1.1"), strict=True))
            root = "vendor/automate-flow-builder/"
            files[root + "package.json"] = json.dumps({"devDependencies":
                {name: "^" + version for name, version in versions.items()} if case == "npm" else {"vite": "^8"}})
            files[root + "package-lock.json"] = json.dumps({"lockfileVersion": 3, "packages":
                {f"node_modules/{name}": {"version": version} for name, version in versions.items()}})
            files[root + "pnpm-lock.yaml"] = json.dumps({"lockfileVersion": "9.0", "importers": {".": {
                "devDependencies": {name: {"version": version, "specifier": "^" + version} for name, version in versions.items()}
            }}, "packages": {f"{name}@{version}": {} for name, version in versions.items()}})
            if case == "lock_only":
                boot = {"lockfileVersion": "9.0", "packages": {"vite@7.0.0": {}}}
                files[root + "pnpm-lock.yaml"] = "---\n" + json.dumps(boot) + "\n---\n" + files[root + "pnpm-lock.yaml"]
        elif case == "action":
            files[".github/workflows/ci.yml"] = "jobs:\n  test:\n    steps:\n      - uses: actions/checkout@" + ("v5" if after else "v4") + "\n"
        elif case == "gradle":
            version = "9.8.1" if after else "9.8.0"
            files["gradle/wrapper/gradle-wrapper.properties"] = (
                f"distributionUrl=https\\://services.gradle.org/distributions/gradle-{version}-bin.zip\n"
                + "distributionSha256Sum=" + "a" * 64 + "\n")
            files["gradle/wrapper/gradle-wrapper.jar"] = "fixture" + version
        else:
            files["package.json"] = '{"devDependencies":{"demo":"1.0.' + ("1" if after else "0") + '"}}'
            if case == "unsupported":
                files["future.lock"] = "changed" if after else "original"
            elif case in {"check_summary", "malformed_summary"}:
                summary = {"schema": "ceratops-check-summary.v1", "inputGroups": {}, "checkGroups": {}, "checks": []}
                if case == "malformed_summary" and after:
                    summary["schema"] = "unsupported-summary"
                files[".ceratops/check_summary.json"] = json.dumps(summary, indent=2 if after else None)
            elif after:
                files["package.json"] = "{broken"

    base = _commit_dependency_files(checkout, {name: data.encode() for name, data in old.items()})
    _git_output(checkout, "switch", "-c", "dependency-pr")
    for name, data in new.items():
        (checkout / name).write_text(data, encoding="utf-8")
    _git_output(checkout, "commit", "-am", "A title with no dependency metadata")
    head = _git_output(checkout, "rev-parse", "HEAD")
    _git_output(checkout, "switch", "-c", "advanced-base", base)
    (checkout / "base-only.lock").write_text("not part of the PR")
    _git_output(checkout, "add", "base-only.lock")
    _git_output(checkout, "commit", "-m", "Independent base change")
    tip = _git_output(checkout, "rev-parse", "HEAD")
    (checkout / next(iter(old))).write_text("unrelated local edits")
    for _ in range(2):
        result = evidence.read_pr_dependency_changes(checkout, tip, head)
        assert (result["base"], result["merge_base"], result["head"]) == (tip, base, head)
        assert "base-only.lock" not in result["files"]
        assert result["diff"]["encoding"] == "utf-8"
        patch = result["diff"]["content"]
        assert all(f"b/{path}" in patch for path in result["files"])
        assert "base-only.lock" not in patch and "unrelated local edits" not in patch
        updates = result["updates"]
        if case in {"malformed", "malformed_summary", "unsupported"}:
            assert len(result["errors"]) == 1
            assert result["errors"][0]["file"] == (
                "future.lock" if case == "unsupported" else ".ceratops/check_summary.json"
                if case == "malformed_summary" else "package.json")
            assert [row["package"] for row in updates] == ([] if case == "malformed" else ["demo"])
            continue
        assert result["errors"] == []
        if case == "runtime":
            assert len(updates) == 2
            assert {(row["package"], row["dependency_kind"], row["update_type"], row["current_version"],
                     row["target_version"]) for row in updates} == {("python", "runtime", "minor", "3.14", "3.15")}
            assert {(source["file"], source["declaration"], source["before"], source["after"])
                    for row in updates for source in row["sources"]} == {
                ("scripts/pyproject.toml", "project.requires-python", ">=3.14,<3.15", ">=3.15,<3.16"),
                (".github/workflows/release.yml", "jobs.build.steps[actions/setup-python#1].with.python-version", "3.14", "3.15")}
        elif case in {"npm", "lock_only"}:
            assert {row["package"]: row["update_type"] for row in updates} == {
                "@types/node": "patch", "@types/react": "patch", "vite": "minor", "vitest": "patch"}
            assert len(updates) == 4
            for update in updates:
                assert update["dependency_kind"] == "package"
                assert {source["file"] for source in update["sources"]} == set(result["files"])
                if case == "lock_only" and update["package"] == "vite":
                    pnpm = next(row for row in update["dependency_tree"]["sources"] if row["file"].endswith("pnpm-lock.yaml"))
                    assert {item["version"] for item in pnpm["matches"]} == {"7.0.0", "8.4.0"}
                    alert = {"manifest_path": root + "pnpm-lock.yaml", "vulnerable_version_range": "< 7.0.0"}
                    release = evidence.dependency_resolution_evidence(checkout, update, [], [alert], head, require_fix=True)
                    assert release["status"] == "ok" and release["resolved_versions"] == ["7.0.0", "8.4.0"]
                    alert["vulnerable_version_range"] = ">= 7.0.0, < 8.0.0"
                    release = evidence.dependency_resolution_evidence(checkout, update, [], [alert], head, require_fix=True)
                    assert release["status"] == "blocked" and release["vulnerable_versions"] == ["7.0.0"]
                    alert["manifest_path"] = "other/pnpm-lock.yaml"
                    assert evidence.dependency_resolution_evidence(checkout, update, [], [alert], head, require_fix=True)["status"] == "unavailable"
        elif case == "check_summary":
            assert [(row["package"], row["update_type"]) for row in updates] == [("demo", "patch")]
        else:
            assert [(row["package"], row["update_type"]) for row in updates] == (
                [("actions/checkout", "major")] if case == "action" else [("gradle-wrapper", "patch")])
    if case not in {"malformed", "malformed_summary", "unsupported"}:
        # These are real changes in Git. Only the GitHub PR, CI and queue
        # transport are fixtures. Any extra release lookup fails the review.
        queue = load_pr_workflow_module(monkeypatch, "dependency_queue")
        pr = {"repo": "owner/repo", "number": 1}
        live = {("owner/repo", 1): {"head_oid": head, "base_oid": tip, "base_ref": "release/local", "state": "OPEN",
                                    "author": "renovate[bot]" if case == "runtime" else "dependabot[bot]"}}
        snapshot: dict[str, Any] = {"outcome": {"blocked": False}, "open_dependabot_prs": [pr]}
        if case == "lock_only":
            snapshot["open_dependabot_alerts"] = [{"repo": "owner/repo", "number": 11, "package": "vite", "ecosystem": "npm",
                "manifest_path": root + "pnpm-lock.yaml", "patched_versions": "7.0.0", "vulnerable_version_range": "<7.0.0"}]
        graphql = Mock(return_value=SimpleNamespace(ok=False, data=None, message="alert link unavailable"))
        monkeypatch.setattr(queue, "run_gh_graphql", graphql)
        monkeypatch.setattr(queue, "refresh_snapshot", Mock(return_value=(snapshot, subprocess.CompletedProcess([], 0))))
        monkeypatch.setattr(queue, "fetch_pr_batch", Mock(return_value=(live, [])))
        monkeypatch.setattr(queue, "wait_for_dependency_rebases", Mock(return_value=(live, [])))
        monkeypatch.setattr(queue, "queued_repositories", Mock(return_value=[{"repo": "owner/repo"}]))
        monkeypatch.setattr(queue, "resolve_checkout", Mock(return_value={"status": "found", "path": str(checkout)}))
        ci = Mock(return_value={"status": "ok"})
        monkeypatch.setattr(queue, "exact_ci_evidence", ci)
        monkeypatch.setattr(queue, "fetch_ci_annotations", Mock(return_value={"status": "ok", "counts": {"warning": 0, "failure": 0}}))
        monkeypatch.setattr(queue, "alert_registry_evidence", Mock(side_effect=AssertionError("PR requested alert metadata")))
        monkeypatch.setattr(evidence, "fetch_url_json", Mock(side_effect=AssertionError("PR contacted a registry")))
        report = tmp_path / "review.json"
        argv = ["review", "--org", "owner", "--snapshot-helper", str(tmp_path / "snapshot.py"),
                "--snapshot", str(tmp_path / "snapshot.json"), "--output", str(report)]
        assert queue.main(argv) == 0
        reviewed = json.loads(report.read_text())
        ci.assert_called_once_with(checkout)
        assert reviewed["blockers"] == []
        item = reviewed["repositories"][0]["pull_requests"][0]
        assert item["live"]["head_oid"] == head and item["decision_gates"]["exact_ci_available"]
        assert item["dependency_tree"]["status"] == "ok" and "registry" not in item
        assert item["dependency_comparison"]["diff"] == result["diff"]
        assert item["dependency_comparison"]["github_diff_url"].endswith(f"/compare/{base}...{head}.diff")
        if case == "lock_only":
            alert_review = reviewed["repositories"][0]["alerts"][0]["review"]
            assert alert_review["candidate_pull_requests"] == [1]
            assert alert_review["dependency_tree"]["candidates"]["1"]["commit"] == head
            assert alert_review["dependency_tree"]["candidates"]["1"]["source"] == "package_manager_lock"
            for condition in ("linked", "edited", "unsigned", "human_repoint", "incomplete", "duplicate_commit", "other_alert",
                              "other_head", "expanded_advisory"):
                author = "someone" if condition == "edited" else "dependabot[bot]"
                commit = {"oid": head, "parents": {"totalCount": 1},
                          "authors": {"totalCount": 1, "nodes": [{"user": {"login": author}}]},
                          "committer": {"email": "noreply@github.com"}, "signature": {
                              "isValid": condition != "unsigned", "state": "VALID", "wasSignedByGitHub": True,
                              "signer": {"login": "web-flow"}}}
                pull: dict[str, Any] = {"number": 1, "headRefName": "dependabot/demo", "headRefOid": base if condition == "other_head" else head, "isCrossRepository": False,
                        "author": {"__typename": "Bot", "login": "dependabot"},
                        "baseRepository": {"nameWithOwner": "owner/repo"}, "headRepository": {"nameWithOwner": "owner/repo"},
                        "commits": {"totalCount": 1, "pageInfo": {"hasNextPage": condition == "incomplete"}, "nodes": [{"commit": commit}]}}
                if condition == "duplicate_commit":
                    pull["commits"]["nodes"].append({"commit": commit})
                record = {"number": 22 if condition == "other_alert" else 11, "state": "OPEN", "vulnerableManifestPath": root + "pnpm-lock.yaml",
                          "securityVulnerability": {"package": {"name": "vite", "ecosystem": "NPM"},
                                                    "vulnerableVersionRange": "<9.0.0" if condition == "expanded_advisory" else "<7.0.0"},
                          "dependabotUpdate": {"error": None, "pullRequest": pull}}
                graphql.return_value = SimpleNamespace(ok=True, message=None, data={"data": {"repository": {
                    "nameWithOwner": "owner/repo", "vulnerabilityAlert": record}}})
                with monkeypatch.context() as patcher:
                    activity = {"ref": "refs/heads/dependabot/demo", "after": head, "activity_type": "force_push",
                                "actor": {"login": "someone" if condition == "human_repoint" else "dependabot[bot]"}}
                    patcher.setattr(queue, "run_gh_api", Mock(return_value=SimpleNamespace(ok=True, data=[activity])))
                    lock_reader = Mock(wraps=evidence.package_lock_evidence)
                    patcher.setattr(evidence, "package_lock_evidence", lock_reader)
                    assert queue.main(argv) == 0
                    response = json.loads(report.read_text())
                    observation = response["repositories"][0]["alerts"][0]["review"]["dependency_tree"]["candidates"]["1"]
                    assert observation["source"] == ("github_dependabot_security_update" if condition == "linked" else "package_manager_lock")
                    assert bool([call for call in lock_reader.call_args_list if call.args[1] == "vite"]) == (condition != "linked")
                    assert observation["commit"] == head
                    assert [(b["pr"], b["alert_number"]) for b in response["blockers"]] == ([(1, 11)] if condition == "expanded_advisory" else [])
            graphql.return_value = SimpleNamespace(ok=False, data=None, message="unavailable")
            snapshot["open_dependabot_alerts"][0]["vulnerable_version_range"] = "<9.0.0"
            assert queue.main(argv) == 0
            blockers = json.loads(report.read_text())["blockers"]
            assert [(b["scope"], b["pr"], b["alert_number"]) for b in blockers] == [("pull_request", 1, 11)]
    missing = evidence.read_pr_dependency_changes(checkout, "", head)
    assert missing["errors"] and missing["updates"] == []


@pytest.mark.parametrize(
    "mode", ["passed", "empty", "overflow", "denied", "timeout", "bad_json", "wrong_head",
             "missing_page", "missing_annotations", "bad_annotation", "bad_count"],
)
def test_dependency_ci_annotations_keep_successful_job_warnings_and_read_failures(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    evidence = load_pr_workflow_module(monkeypatch, "dependency_evidence")
    head = "a" * 40
    warning = {"annotation_level": "warning", "message": "deprecated input", "path": "ci.yml",
               "start_line": 7, "end_line": 8, "title": "Deprecation"}
    annotations = [warning, {"annotation_level": "notice", "message": "runner update"},
                   {"annotation_level": "failure", "message": "failed input"}]
    if mode == "overflow":
        annotations = [{**warning, "message": "x" * 2001}] * 101
    check: dict[str, Any] = {"id": 42, "head_sha": "b" * 40 if mode == "wrong_head" else head,
             "name": "ci", "conclusion": "success", "html_url": "https://github.com/owner/repo/runs/42",
             "output": {"annotations_count": len(annotations)}}
    calls: list[list[str]] = []

    def query(command: list[str], **kwargs: Any):
        calls.append(command)
        assert command[-2:] == ["--paginate", "--slurp"]
        assert 0 < kwargs["timeout"] <= 30
        if "/commits/" in command[2]:
            assert f"/commits/{head}/" in command[2]
            payload: Any = [{"total_count": 0 if mode == "empty" else 1,
                             "check_runs": [] if mode in {"empty", "missing_page"} else [check]}]
            if mode == "bad_count":
                check["output"]["annotations_count"] = -1
        else:
            assert command[2] == "repos/owner/repo/check-runs/42/annotations?per_page=100"
            if mode == "timeout":
                raise subprocess.TimeoutExpired(command, 30)
            if mode == "denied":
                return subprocess.CompletedProcess(command, 1, "", "HTTP 403")
            if mode == "bad_json":
                return subprocess.CompletedProcess(command, 0, "broken JSON", "")
            payload = [annotations[:100], annotations[100:]] if mode == "overflow" else [annotations]
            if mode == "missing_annotations":
                payload = [[]]
            elif mode == "bad_annotation":
                payload = [[{"annotation_level": "surprise", "message": "bad"}]]
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr(evidence, "run_command", query)
    first = evidence.fetch_ci_annotations("owner/repo", head)
    repeated = evidence.fetch_ci_annotations("owner/repo", head)
    assert repeated == first
    assert first["head_oid"] == head
    if mode in {"passed", "overflow"}:
        assert first["status"] == "ok"
        assert first["counts"]["warning"] == (101 if mode == "overflow" else 1)
        assert first["annotations"][0]["check_conclusion"] == "success"
        assert first["annotations"][0]["path"] == "ci.yml"
        assert first["annotations"][0]["start_line"] == 7
        assert first["annotations"][0]["check_run_id"] == 42
        if mode == "overflow":
            assert len(first["annotations"]) == 50 and first["omitted_annotations"] == 51
            assert first["annotations"][0]["message_truncated"]
            assert len(first["annotations"][0]["message"]) == 2000
        else:
            assert first["counts"] == {"warning": 1, "failure": 1, "notice": 1}
            assert len(first["annotations"]) == 2
    elif mode == "empty":
        assert first["status"] == "ok" and first["check_runs"] == 0
        assert first["counts"] == {"warning": 0, "failure": 0, "notice": 0}
        assert len(calls) == 2
    else:
        assert first["status"] == "unavailable" and first["error"]
        if mode == "denied":
            failure = json.loads(first["error"])
            assert failure["exit_status"] == 1 and failure["stderr"] == "HTTP 403"
            assert failure["stdout"] == "<absent>" and failure["invocation"][0] == "gh"
    calls.clear()
    assert evidence.fetch_ci_annotations("owner/repo", "")["status"] == "unavailable"
    assert not calls


@pytest.mark.parametrize(
    ("patched", "reason"),
    [(None, "no_patched_version_listed"), ("", "no_patched_version_listed"),
     ("not-a-version", "unparsed_patched_version_range"), ("2.0.2", None)],
)
@pytest.mark.parametrize("interruption", ["none", "before_write", "after_write"])
def test_alert_review_distinguishes_missing_patch_and_repeats_after_interruption(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
    patched: str | None, reason: str | None, interruption: str,
) -> None:
    queue = load_pr_workflow_module(monkeypatch, "dependency_queue")
    alert = {"repo": "owner/repo", "number": 8, "package": "extract-zip",
             "ecosystem": "npm", "patched_versions": patched, "manifest_path": "package.json"}
    snapshot = {
        "outcome": {"blocked": False, "queue_present": True},
        "summary": {"org": "owner", "open_dependabot_alerts": 1},
        "open_dependabot_prs": [], "open_dependabot_alerts": [alert],
    }
    monkeypatch.setattr(queue, "refresh_snapshot", lambda *_: (
        snapshot, subprocess.CompletedProcess([], 0, "", ""),
    ))
    monkeypatch.setattr(queue, "fetch_pr_batch", lambda *_: ({}, []))
    monkeypatch.setattr(queue, "wait_for_dependency_rebases", lambda *_: ({}, []))
    monkeypatch.setattr(queue, "queued_repositories", lambda _: [{"repo": "owner/repo"}])
    monkeypatch.setattr(queue, "resolve_checkout", lambda *_, **__: {
        "status": "found", "path": str(tmp_path), "explicit": True,
    })
    monkeypatch.setattr(queue, "exact_ci_evidence", lambda _: {"status": "ok"})
    monkeypatch.setattr(queue, "dependency_resolution_evidence", lambda *_: {"status": "ok"})
    monkeypatch.setattr(queue, "fetch_default_branch_head", lambda *_: {
        "status": "ok", "branch": "main", "commit": "a" * 40,
    })
    registry_targets: list[str] = []

    def registry(update: dict[str, Any]) -> dict[str, str]:
        registry_targets.append(update["target_version"])
        return {"status": "ok"}

    monkeypatch.setattr(queue, "alert_registry_evidence", registry)
    monkeypatch.setattr(queue, "emit_result", lambda *_: None)
    original_write = queue.write_json
    writes = 0

    def write(path: pathlib.Path, payload: dict[str, Any]) -> None:
        nonlocal writes
        writes += 1
        if writes == 1 and interruption == "before_write":
            raise OSError("interrupted before output")
        original_write(path, payload)
        if writes == 1 and interruption == "after_write":
            raise OSError("interrupted after output")

    monkeypatch.setattr(queue, "write_json", write)
    output = tmp_path / "review.json"
    argv = ["review", "--org", "owner", "--snapshot-helper", str(tmp_path / "snapshot.py"),
            "--snapshot", str(tmp_path / "snapshot.json"), "--output", str(output),
            "--workspace-root", str(tmp_path)]
    assert queue.main(argv) == (0 if interruption == "none" else 1)
    if interruption != "none":
        assert output.exists() == (interruption == "after_write")
    for _ in range(2):
        assert queue.main(argv) == 0
        payload = json.loads(output.read_text(encoding="utf-8"))
        assert payload["outcome"]["blocked"] == (reason is not None)
        assert payload["summary"]["open_dependabot_alerts"] == 1
        blockers = payload["blockers"]
        if reason is None:
            assert blockers == []
        else:
            assert len(blockers) == 1 and blockers[0]["alert"] == 8
            assert blockers[0]["message"] == reason
            assert blockers[0]["check"] == (
                "alert_patch_availability" if reason == "no_patched_version_listed"
                else "alert_registry_review"
            )
    assert registry_targets == (["2.0.2"] * 3 if reason is None else [])


@pytest.mark.parametrize(
    "fault", ["none", "missing_release", "duplicate_release", "not_list", "non_final",
              "missing_checksum", "wrong_url", "before_response", "during_read", "after_read"],
)
def test_gradle_registry_checks_exact_release_and_repeats_after_interruption(
    monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    evidence = load_pr_workflow_module(monkeypatch, "dependency_evidence")
    release: dict[str, Any] = {
        "version": "9.8.1", "released": True, "final": True, "snapshot": False, "broken": False,
        "downloadUrl": "https://services.gradle.org/distributions/gradle-9.8.1-bin.zip",
        "checksum": "a" * 64, "wrapperChecksum": "b" * 64,
    }
    payload: Any = [release]
    if fault == "missing_release":
        payload = []
    elif fault == "duplicate_release":
        payload = [release, release]
    elif fault == "not_list":
        payload = release
    elif fault == "non_final":
        release["final"] = False
    elif fault == "missing_checksum":
        release.pop("wrapperChecksum")
    elif fault == "wrong_url":
        release["downloadUrl"] = "https://example.invalid/gradle-9.8.1-bin.zip"
    attempts = 0

    class Response:
        def __init__(self, attempt: int) -> None:
            self.attempt = attempt

        def __enter__(self) -> Self:
            return self

        def read(self) -> bytes:
            if self.attempt == 1 and fault == "during_read":
                raise OSError("interrupted while reading")
            return json.dumps(payload).encode("utf-8")

        def __exit__(self, *_: object) -> None:
            if self.attempt == 1 and fault == "after_read":
                raise OSError("interrupted after response")

    def open_metadata(request: Any, *, timeout: int) -> Response:
        nonlocal attempts
        attempts += 1
        assert request.full_url == "https://services.gradle.org/versions/all"
        assert timeout == 20
        if attempts == 1 and fault == "before_response":
            raise OSError("interrupted before response")
        return Response(attempts)

    monkeypatch.setattr(evidence.urllib.request, "urlopen", open_metadata)
    update = {"package": "gradle-wrapper", "ecosystem": "gradle", "target_version": "9.8.1",
              "update_type": evidence.update_type("9.8.0", "9.8.1")}
    assert update["ecosystem"] == "gradle" and update["update_type"] == "patch"
    interruptions = {"before_response", "during_read", "after_read"}
    for attempt in range(2):
        result = evidence.alert_registry_evidence(update)
        expected_ok = fault == "none" or (fault in interruptions and attempt == 1)
        assert result["status"] == ("ok" if expected_ok else "blocked")
        if expected_ok:
            assert result["version"] == "9.8.1" and result["wrapper_sha256"] == "b" * 64
    assert attempts == 2


@pytest.mark.parametrize(
    "fault", ["none", "wrong_version", "wrong_group", "duplicate_version", "malformed_xml",
              "oversized", "document_type", "before_response", "during_read", "after_read"],
)
def test_android_gradle_registry_keeps_exact_coordinates_and_interruption_causes(
    monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    evidence = load_pr_workflow_module(monkeypatch, "dependency_evidence")
    xml = (
        '<project xmlns="http://maven.apache.org/POM/4.0.0">'
        '<groupId>com.android.tools.build</groupId><artifactId>gradle</artifactId>'
        '<version>9.5.0</version></project>'
    )
    if fault == "wrong_version":
        xml = xml.replace("9.5.0", "9.4.1")
    elif fault == "wrong_group":
        xml = xml.replace("com.android.tools.build", "unrelated.group")
    elif fault == "duplicate_version":
        xml = xml.replace("</project>", "<version>9.5.0</version></project>")
    elif fault == "malformed_xml":
        xml = "<project>"
    elif fault == "document_type":
        xml = '<!DOCTYPE project [<!ENTITY text "unwanted">]>' + xml
    attempts = 0

    class Response:
        def __init__(self, attempt: int) -> None:
            self.attempt = attempt

        def __enter__(self) -> Self:
            return self

        def read(self, limit: int) -> bytes:
            assert limit == 1024 * 1024 + 1
            if self.attempt == 1 and fault == "during_read":
                raise OSError("interrupted during POM read")
            return b"x" * limit if fault == "oversized" else xml.encode("utf-8")

        def __exit__(self, *_: object) -> None:
            if self.attempt == 1 and fault == "after_read":
                raise OSError("interrupted after POM read")

    def open_metadata(request: Any, *, timeout: int) -> Response:
        nonlocal attempts
        attempts += 1
        assert request.full_url == (
            "https://dl.google.com/dl/android/maven2/com/android/tools/build/gradle/9.5.0/gradle-9.5.0.pom"
        )
        assert timeout == 20
        if attempts == 1 and fault == "before_response":
            raise OSError("interrupted before POM read")
        return Response(attempts)

    monkeypatch.setattr(evidence.urllib.request, "urlopen", open_metadata)
    update = {"package": "com.android.application", "ecosystem": "gradle", "target_version": "9.5.0"}
    for attempt in range(2):
        result = evidence.alert_registry_evidence(update)
        expected_ok = fault == "none" or (fault.endswith(("response", "read")) and attempt == 1)
        assert result["status"] == ("ok" if expected_ok else "blocked"), result
        if expected_ok:
            assert (result["version"], result["group_id"], result["artifact_id"]) == (
                "9.5.0", "com.android.tools.build", "gradle",
            )
        else:
            assert "alert_registry_evidence com.android.application@9.5.0:" in result["error"]
    assert attempts == 2


@pytest.mark.parametrize("syntax", ["literal", "duplicate", "dynamic", "commented", "block_comment"])
def test_android_gradle_plugin_context_requires_one_literal_declaration(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, syntax: str,
) -> None:
    evidence = load_pr_workflow_module(monkeypatch, "dependency_evidence")
    declaration = '    id("com.android.application") version "9.5.0" apply false\n'
    text = "plugins {\n" + declaration + "}\n"
    if syntax == "duplicate":
        text = "plugins {\n" + declaration * 2 + "}\n"
    elif syntax == "dynamic":
        text = text.replace('"9.5.0"', "androidPluginVersion")
    elif syntax == "commented":
        text = "// " + declaration.strip() + "\n"
    elif syntax == "block_comment":
        text = "/*\n" + text + "*/\n"
    path = tmp_path / "build.gradle.kts"
    path.write_text(text, encoding="utf-8")
    update = {"package": "com.android.application", "ecosystem": "gradle", "target_version": "9.5.0"}
    for _ in range(2):
        result = evidence.dependency_resolution_evidence(tmp_path, update, [{"path": path.name}], [])
        assert result["status"] == {
            "literal": "ok", "duplicate": "blocked", "dynamic": "unavailable",
            "commented": "unavailable", "block_comment": "blocked",
        }[syntax]


@pytest.mark.parametrize(
    "fault", ["none", "duplicate_url", "missing_checksum", "wrong_url", "missing_jar",
              "checkout_escape", "noncanonical_property"],
)
def test_gradle_wrapper_context_requires_unambiguous_checkout_bound_files(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    evidence = load_pr_workflow_module(monkeypatch, "dependency_evidence")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    relative = "gradle/wrapper/gradle-wrapper.properties"
    if fault == "checkout_escape":
        relative = "../outside/gradle-wrapper.properties"
    properties = checkout / relative
    properties.parent.mkdir(parents=True)
    url = "distributionUrl=https\\://services.gradle.org/distributions/gradle-9.8.0-bin.zip\n"
    text = url + "distributionSha256Sum=" + "a" * 64 + "\n"
    if fault == "duplicate_url":
        text += url
    elif fault == "missing_checksum":
        text = url
    elif fault == "wrong_url":
        text = text.replace("services.gradle.org", "example.invalid")
    elif fault == "noncanonical_property":
        text += "distribution\\u0055rl=https://example.invalid/gradle-9.8.0-bin.zip\n"
    properties.write_text(text, encoding="utf-8")
    jar_bytes = b"checkout wrapper context"
    if fault != "missing_jar":
        (properties.parent / "gradle-wrapper.jar").write_bytes(jar_bytes)
    update = {"package": "gradle-wrapper", "ecosystem": "gradle", "target_version": "9.8.1"}
    for _ in range(2):
        result = evidence.dependency_resolution_evidence(checkout, update, [{"path": relative}], [])
        assert result["status"] == ("ok" if fault == "none" else "blocked")
        if fault == "none":
            assert result["sources"][0]["version"] == "9.8.0"
            assert result["sources"][0]["wrapper_sha256"] == hashlib.sha256(jar_bytes).hexdigest()
    unsupported = evidence.alert_registry_evidence({"package": "another-tool", "ecosystem": "gradle", "target_version": "9.8.1"})
    assert unsupported["reason"] == "unsupported_ecosystem:gradle"


def _git_output(repo: pathlib.Path, *arguments: str) -> str:
    result = run_git(repo, *arguments)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _commit_dependency_files(repo: pathlib.Path, files: dict[str, bytes]) -> str:
    repo.mkdir()
    _git_output(repo, "init", "-b", "main")
    _git_output(repo, "config", "user.name", "Dependency reader tests")
    _git_output(repo, "config", "user.email", "dependency-tests@example.invalid")
    _git_output(repo, "config", "core.autocrlf", "false")
    for relative, content in files.items():
        path = repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    _git_output(repo, "add", "--all")
    _git_output(repo, "commit", "-m", "Dependency fixture")
    return _git_output(repo, "rev-parse", "HEAD")


def _checkout_state(repo: pathlib.Path) -> tuple[Any, ...]:
    files = sorted(
        (path.relative_to(repo).as_posix(), path.read_bytes())
        for path in repo.rglob("*")
        if ".git" not in path.relative_to(repo).parts and path.is_file()
    )
    fetch_head = repo / ".git/FETCH_HEAD"
    return (
        _git_output(repo, "rev-parse", "HEAD"),
        _git_output(repo, "for-each-ref", "--format=%(refname) %(objectname)"),
        _git_output(repo, "status", "--porcelain", "--untracked-files=all"),
        (repo / ".git/index").read_bytes(),
        fetch_head.read_bytes() if fetch_head.exists() else None,
        files,
    )


@pytest.mark.parametrize("ecosystem", ["npm", "pip", "github-actions", "gradle", "android-gradle"])
@pytest.mark.parametrize("local_state", ["changed", "moved", "deleted", "directory"])
def test_dependency_commit_reader_ignores_local_file_layout(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, ecosystem: str, local_state: str,
) -> None:
    evidence = load_pr_workflow_module(monkeypatch, "dependency_evidence")
    fixtures = {
        "npm": {
            "package.json": b'{"devDependencies":{"demo":"2.0.0"},"engines":{"node":">=22"}}',
            "package-lock.json": b'{"lockfileVersion":3,"packages":{"node_modules/demo":{"version":"2.0.0"}}}',
            "v1/npm-shrinkwrap.json": b'{"lockfileVersion":1,"dependencies":{"parent":{"version":"1.0.0",'
                                      b'"dependencies":{"legacy-name":{"version":"npm:demo@1.2.0"}}}}}',
            "v3/package-lock.json": b'{"lockfileVersion":3,"dependencies":{}}',
            "workspaces/npm/package.json": b'{"workspaces":{"packages":["packages/*","!packages/upstream"]}}',
            "workspaces/npm/package-lock.json": b'{"lockfileVersion":3,"packages":{"packages/app":{"name":"app"},'
                                                b'"packages/upstream":{},"node_modules/demo":{"version":"2.0.0"}}}',
            "workspaces/npm/packages/app/package.json": b'{"dependencies":{"demo":"^2"}}',
            "workspaces/npm/packages/upstream/package.json": b'{}',
            "workspaces/npm/packages/missing/package.json": b'{}',
            "workspaces/pnpm/pnpm-workspace.yaml": b"packages: ['packages/*']\n",
            "workspaces/pnpm/pnpm-lock.yaml": b"lockfileVersion: '9.0'\nimporters: {packages/app: {}}\npackages: {demo@1.5.0: {}}\n",
            "workspaces/pnpm/packages/app/package.json": b'{"dependencies":{"demo":"^1"}}',
            "workspaces/pnpm/packages/missing/package.json": b'{}',
        },
        "pip": {
            "pyproject.toml": b'[project]\nrequires-python = ">=3.14"\ndependencies = ["demo==2.0.0"]\n',
            "uv.lock": b'[[package]]\nname = "demo"\nversion = "2.0.0"\n',
            "poetry.lock": b'[[package]]\nname = "demo"\nversion = "2.0.0"\n',
            "requirements.txt": b'demo==2.0.0\r\n',
        },
        "github-actions": {".github/workflows/ci.yml": b"jobs:\r\n  ci:\r\n    steps:\r\n      - uses: actions/checkout@v4\r\n"},
        "gradle": {
            "gradle/wrapper/gradle-wrapper.properties": (
                b"distributionUrl=https\\://services.gradle.org/distributions/gradle-9.8.1-bin.zip\r\n"
                b"distributionSha256Sum=" + b"a" * 64 + b"\r\n"
            ),
            "gradle/wrapper/gradle-wrapper.jar": b"\x00committed wrapper\xff",
        },
        "android-gradle": {
            "build.gradle.kts": b'plugins {\n    id("com.android.application") version "9.5.0" apply false\n}\n',
        },
    }
    files = fixtures[ecosystem]
    checkout = tmp_path / "checkout"
    head = _commit_dependency_files(checkout, files)
    for relative in files:
        path = checkout / relative
        if local_state == "changed":
            path.write_bytes(b"unpublished local content")
        elif local_state == "moved":
            destination = checkout / "scripts/moved" / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            path.rename(destination)
        else:
            path.unlink()
            if local_state == "directory":
                path.mkdir()
    before = _checkout_state(checkout)
    package = {
        "github-actions": "actions/checkout", "gradle": "gradle-wrapper",
        "android-gradle": "com.android.application",
    }.get(ecosystem, "demo")
    update = {"package": package, "ecosystem": "gradle" if ecosystem == "android-gradle" else ecosystem}
    first = evidence.dependency_resolution_evidence(checkout, update, [{"path": name} for name in files], [], head)
    assert first["status"] == "ok", first
    assert first["commit"] == head
    assert evidence.dependency_resolution_evidence(checkout, update, [{"path": name} for name in files], [], head) == first
    assert _checkout_state(checkout) == before
    sources = first["sources"]
    if ecosystem == "npm":
        assert sources[0]["matches"][0]["version"] == "2.0.0"
        assert sources[1]["declared"]["constraint"] == "2.0.0"
        assert sources[1]["project_engines"] == {"node": ">=22"}
        for manifest, expected, vulnerable in (
            ("package-lock.json", "ok", []), ("v1/npm-shrinkwrap.json", "blocked", ["1.2.0"]),
            ("v3/package-lock.json", "unavailable", []), ("workspaces/npm/packages/app/package.json", "ok", []),
            ("workspaces/npm/packages/upstream/package.json", "unavailable", []),
            ("workspaces/npm/packages/missing/package.json", "unavailable", []),
            ("workspaces/pnpm/packages/app/package.json", "blocked", ["1.5.0"]),
            ("workspaces/pnpm/packages/missing/package.json", "unavailable", []),
        ):
            alert = {"manifest_path": manifest, "vulnerable_version_range": "<2.0.0"}
            resolution = evidence.dependency_resolution_evidence(checkout, update, [], [alert], head, require_fix=True)
            assert resolution["status"] == expected, (manifest, resolution)
            assert resolution.get("vulnerable_versions", []) == vulnerable
    elif ecosystem == "pip":
        assert len(sources) == 4
        assert all(source["matches"] for source in sources)
        assert any(source.get("project_requires_python") == ">=3.14" for source in sources)
        alert = {"manifest_path": "uv.lock", "vulnerable_version_range": "< 2.0.0"}
        fix = evidence.dependency_resolution_evidence(checkout, update, [], [alert], head, require_fix=True)
        assert fix["status"] == "ok" and fix["resolved_versions"] == ["2.0.0"]
        alert["manifest_path"] = "pyproject.toml"
        assert evidence.dependency_resolution_evidence(checkout, update, [], [alert], head, require_fix=True)["status"] == "unavailable"
    elif ecosystem == "github-actions":
        assert sources == [{"file": ".github/workflows/ci.yml", "line": 4, "source": package, "ref": "v4"}]
    elif ecosystem == "gradle":
        assert sources[0]["version"] == "9.8.1"
        assert sources[0]["wrapper_sha256"] == hashlib.sha256(files["gradle/wrapper/gradle-wrapper.jar"]).hexdigest()
    else:
        assert sources == [{"file": "build.gradle.kts", "plugin": package, "version": "9.5.0"}]


def _cold_dependency_checkout(tmp_path: pathlib.Path) -> tuple[pathlib.Path, str]:
    source = tmp_path / "origin"
    _commit_dependency_files(source, {"package.json": b'{"dependencies":{"demo":"1.0.0"}}'})
    _git_output(source, "switch", "-c", "dependabot/demo")
    (source / "package.json").write_bytes(b'{"dependencies":{"demo":"2.0.0"}}')
    _git_output(source, "add", "package.json")
    _git_output(source, "commit", "-m", "Bump demo to 2.0.0")
    head = _git_output(source, "rev-parse", "HEAD")
    checkout = tmp_path / "checkout"
    _git_output(tmp_path, "clone", "--no-local", "--single-branch", "--branch", "main", str(source), str(checkout))
    assert run_git(checkout, "cat-file", "-e", f"{head}^{{commit}}").returncode != 0
    return checkout, head


@pytest.mark.parametrize("interruption", ["none", "before_fetch", "after_fetch"])
def test_dependency_commit_fetch_converges_without_changing_checkout(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, interruption: str,
) -> None:
    evidence = load_pr_workflow_module(monkeypatch, "dependency_evidence")
    checkout, head = _cold_dependency_checkout(tmp_path)
    before = _checkout_state(checkout)
    original_run = subprocess.run
    fetches: list[list[str]] = []
    interrupt = interruption != "none"

    def run(command: list[str], **kwargs: Any):
        if "fetch" in command:
            fetches.append(command)
            assert command[-4:] == ["--no-tags", "--no-write-fetch-head", "origin", head]
            if interrupt and interruption == "before_fetch":
                raise KeyboardInterrupt("before fetch")
            result = original_run(command, **kwargs)
            if interrupt and interruption == "after_fetch":
                raise KeyboardInterrupt("after fetch")
            return result
        return original_run(command, **kwargs)

    monkeypatch.setattr(evidence.subprocess, "run", run)
    update = {"package": "demo", "ecosystem": "npm"}
    if interrupt:
        with pytest.raises(KeyboardInterrupt, match="fetch"):
            evidence.dependency_resolution_evidence(checkout, update, [], [], head)
        assert _checkout_state(checkout) == before
        interrupt = False
    result = evidence.dependency_resolution_evidence(checkout, update, [], [], head)
    assert result["status"] == "ok", result
    assert result["sources"][0]["declared"]["constraint"] == "2.0.0"
    assert evidence.dependency_resolution_evidence(checkout, update, [], [], head) == result
    assert len(fetches) == (2 if interruption == "before_fetch" else 1)
    assert _checkout_state(checkout) == before


@pytest.mark.parametrize("operation", ["rev-parse", "fetch", "ls-tree", "cat-file"])
@pytest.mark.parametrize("fault", ["failed", "timeout", "oserror"])
def test_dependency_commit_read_failures_preserve_cause_without_local_fallback(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, operation: str, fault: str,
) -> None:
    evidence = load_pr_workflow_module(monkeypatch, "dependency_evidence")
    if operation == "fetch":
        checkout, head = _cold_dependency_checkout(tmp_path)
    else:
        checkout = tmp_path / "checkout"
        head = _commit_dependency_files(checkout, {"package.json": b'{"dependencies":{"demo":"2.0.0"}}'})
    before = _checkout_state(checkout)
    original_run = subprocess.run
    failed_commands: list[list[str]] = []

    def run(command: list[str], **kwargs: Any):
        if operation not in command:
            return original_run(command, **kwargs)
        failed_commands.append(command)
        if fault == "timeout":
            raise subprocess.TimeoutExpired(command, 30, output=b"partial output", stderr=b"connection timeout")
        if fault == "oserror":
            raise OSError("Git process could not start")
        return subprocess.CompletedProcess(command, 73, b"partial output", b"token=secret-fixture denied")

    monkeypatch.setattr(evidence.subprocess, "run", run)
    first = evidence.dependency_resolution_evidence(checkout, {"package": "demo", "ecosystem": "npm"}, [], [], head)
    assert first["status"] in {"unavailable", "blocked"}
    assert first["sources"] == []
    failure = first["errors"][0]
    assert failure["operation"] == "read_dependency_commit_files"
    assert failure["checkout"] == str(checkout) and failure["commit"] == head
    assert pathlib.Path(failure["command"][0]).is_absolute()
    assert operation in failure["command"]
    assert failure["exit_code"] == (73 if fault == "failed" else None)
    assert failure["stdout"] == ("<absent>" if fault == "oserror" else "partial output")
    assert failure["stderr"] == {
        "failed": "token=<redacted> denied", "timeout": "connection timeout", "oserror": "<absent>",
    }[fault]
    assert "secret-fixture" not in json.dumps(first)
    assert evidence.dependency_resolution_evidence(checkout, {"package": "demo", "ecosystem": "npm"}, [], [], head) == first
    assert len(failed_commands) == 2
    monkeypatch.setattr(evidence.subprocess, "run", original_run)
    assert _checkout_state(checkout) == before


@pytest.mark.parametrize("head", ["", "main", "a" * 39])
def test_dependency_commit_reader_requires_exact_head(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, head: str,
) -> None:
    evidence = load_pr_workflow_module(monkeypatch, "dependency_evidence")
    (tmp_path / "package.json").write_text('{"dependencies":{"demo":"2.0.0"}}', encoding="utf-8")
    for _ in range(2):
        result = evidence.dependency_resolution_evidence(tmp_path, {"package": "demo"}, [], [], head)
        assert result["status"] == "unavailable" and result["sources"] == []
        assert result["errors"][0]["error"] == "Dependency source must be an exact commit ID"


@pytest.mark.parametrize("fault", ["malformed", "escape", "absolute", "symlink", "gitlink"])
def test_dependency_commit_reader_rejects_unsafe_or_malformed_sources(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    evidence = load_pr_workflow_module(monkeypatch, "dependency_evidence")
    checkout = tmp_path / "checkout"
    head = _commit_dependency_files(checkout, {"package.json": b"bad JSON" if fault == "malformed" else b"{}"})
    if fault in {"symlink", "gitlink"}:
        oid = _git_output(checkout, "rev-parse", f"{head}:package.json") if fault == "symlink" else head
        mode = "120000" if fault == "symlink" else "160000"
        _git_output(checkout, "update-index", "--cacheinfo", f"{mode},{oid},package.json")
        _git_output(checkout, "commit", "-m", "Unsupported dependency source type")
        head = _git_output(checkout, "rev-parse", "HEAD")
    (checkout / "package.json").write_bytes(b'{"dependencies":{"demo":"local"}}')
    relative = {"escape": "../package.json", "absolute": "/package.json"}.get(fault, "package.json")
    before = _checkout_state(checkout)
    for _ in range(2):
        result = evidence.dependency_resolution_evidence(checkout, {"package": "demo"}, [{"path": relative}], [], head)
        assert result["status"] in {"blocked", "unavailable"} and result["errors"]
        assert result["sources"] == []
        if fault in {"escape", "absolute"}:
            assert result["errors"][0]["error"] == "path_outside_checkout"
        elif fault in {"symlink", "gitlink"}:
            assert result["errors"][0]["error"] == "Committed dependency source is not a regular file"
    assert _checkout_state(checkout) == before


@pytest.mark.parametrize("fault", ["missing_jar", "oversized_jar"])
def test_dependency_commit_wrapper_uses_only_bounded_committed_jar(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    evidence = load_pr_workflow_module(monkeypatch, "dependency_evidence")
    checkout = tmp_path / "checkout"
    relative = "gradle/wrapper/gradle-wrapper.properties"
    files = {relative: b"distributionUrl=https\\://services.gradle.org/distributions/gradle-9.8.1-bin.zip\n"
             b"distributionSha256Sum=" + b"a" * 64 + b"\n"}
    if fault == "oversized_jar":
        files["gradle/wrapper/gradle-wrapper.jar"] = b"x" * (5 * 1024 * 1024 + 1)
    head = _commit_dependency_files(checkout, files)
    (checkout / "gradle/wrapper/gradle-wrapper.jar").write_bytes(b"small local JAR")
    update = {"package": "gradle-wrapper", "ecosystem": "gradle"}
    for _ in range(2):
        result = evidence.dependency_resolution_evidence(checkout, update, [{"path": relative}], [], head)
        assert result["status"] == "blocked" and result["sources"] == []
        assert result["errors"][0]["error"] == (
            "file_missing_from_dependency_commit" if fault == "missing_jar" else "wrapper JAR exceeds the evidence size bound"
        )


@pytest.mark.parametrize("fault", ["none", "missing_branch", "denied", "bad_commit", "timeout", "spawn"])
def test_alert_default_branch_query_keeps_exact_commit_and_failures(monkeypatch, fault):
    evidence = load_pr_workflow_module(monkeypatch, "dependency_evidence")
    calls = []

    def query(command, **kwargs):
        calls.append(command)
        assert command == ["gh", "api", "repos/owner/repo/commits/release%2Fstable", "--jq", ".sha"]
        assert kwargs["timeout"] == 30
        if fault == "timeout":
            raise subprocess.TimeoutExpired(command, 30, output="partial", stderr="timed out")
        if fault == "spawn":
            raise OSError("GitHub CLI unavailable")
        return subprocess.CompletedProcess(command, 1 if fault == "denied" else 0,
                                           "not-a-commit" if fault == "bad_commit" else "A" * 40 + "\n",
                                           "HTTP 403" if fault == "denied" else "")

    monkeypatch.setattr(evidence, "run_command", query)
    for _ in range(2):
        result = evidence.fetch_default_branch_head("owner/repo", None if fault == "missing_branch" else "release/stable")
        assert result["status"] == ("ok" if fault == "none" else "unavailable")
        if fault == "none":
            assert result["commit"] == "a" * 40 and result["branch"] == "release/stable"
        elif fault != "missing_branch":
            assert result["command"] == calls[-1]
            assert result["stdout"] and result["stderr"] and result["cause"]
            assert result["exit_code"] == (None if fault in {"timeout", "spawn"} else int(fault == "denied"))
    assert len(calls) == (0 if fault == "missing_branch" else 2)


@pytest.mark.parametrize("source_available", [True, False])
@pytest.mark.parametrize("interruption", ["none", "before_write", "after_write"])
def test_alert_review_reads_live_default_tree_without_touching_release_checkout(
    tmp_path, monkeypatch, source_available, interruption,
):
    queue = load_pr_workflow_module(monkeypatch, "dependency_queue")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    for arguments in [("init", "-b", "main"), ("config", "user.name", "Test"),
                      ("config", "user.email", "test@example.invalid")]:
        assert run_git(checkout, *arguments).returncode == 0
    lock = checkout / "package-lock.json"
    lock.write_text(json.dumps({"packages": {"node_modules/demo": {"version": "1.0.0"}}}))
    assert run_git(checkout, "add", ".").returncode == 0
    assert run_git(checkout, "commit", "-m", "published dependency").returncode == 0
    published = run_git(checkout, "rev-parse", "HEAD").stdout.strip()
    assert run_git(checkout, "checkout", "-b", "release/local").returncode == 0
    lock.unlink()
    assert run_git(checkout, "add", "-A").returncode == 0
    assert run_git(checkout, "commit", "-m", "local release no longer has old tooling").returncode == 0
    before = _checkout_state(checkout)
    alerts = [{"repo": "owner/repo", "number": number, "package": "demo", "ecosystem": "npm",
               "patched_versions": "1.0.1", "manifest_path": "package-lock.json"} for number in (1, 2)]
    snapshot = {"outcome": {"blocked": False}, "summary": {"org": "owner"},
                "open_dependabot_prs": [], "open_dependabot_alerts": alerts}
    monkeypatch.setattr(queue, "refresh_snapshot", lambda *_: (snapshot, subprocess.CompletedProcess([], 0, "", "")))
    monkeypatch.setattr(queue, "fetch_pr_batch", lambda *_: ({}, []))
    monkeypatch.setattr(queue, "wait_for_dependency_rebases", lambda *_: ({}, []))
    monkeypatch.setattr(queue, "queued_repositories", lambda _: [{"repo": "owner/repo", "default_branch": "main"}])
    monkeypatch.setattr(queue, "resolve_checkout", lambda *_, **__: {"status": "found", "path": str(checkout)})
    monkeypatch.setattr(queue, "exact_ci_evidence", lambda _: {"status": "ok"})
    monkeypatch.setattr(queue, "alert_registry_evidence", lambda _: {"status": "ok"})
    monkeypatch.setattr(queue, "emit_result", lambda *_: None)
    heads = []

    def source(repo, branch):
        heads.append((repo, branch))
        return {"status": "ok", "commit": published} if source_available else {"status": "unavailable", "reason": "HTTP 403"}

    monkeypatch.setattr(queue, "fetch_default_branch_head", source)
    original_tree = queue.dependency_resolution_evidence
    tree_reads = []

    def tree(*arguments):
        tree_reads.append(arguments[-1])
        return original_tree(*arguments)

    monkeypatch.setattr(queue, "dependency_resolution_evidence", tree)
    output = tmp_path / "review.json"
    argv = ["review", "--org", "owner", "--snapshot-helper", str(tmp_path / "snapshot.py"),
            "--snapshot", str(tmp_path / "snapshot.json"), "--output", str(output), "--workspace-root", str(tmp_path)]
    original_write = queue.write_json

    def interrupted_write(path, payload):
        if interruption == "after_write":
            original_write(path, payload)
        raise OSError("interrupted report write")

    if interruption != "none":
        with monkeypatch.context() as patch:
            patch.setattr(queue, "write_json", interrupted_write)
            assert queue.main(argv) == 1
        assert output.exists() == (interruption == "after_write")
    for _ in range(2):
        previous = len(heads)
        previous_trees = len(tree_reads)
        assert queue.main(argv) == 0
        assert len(heads) == previous + 1
        assert len(tree_reads) == previous_trees + int(source_available)
        payload = json.loads(output.read_text())
        assert payload["outcome"]["blocked"] != source_available
        for alert in payload["repositories"][0]["alerts"]:
            alert_tree = alert["review"]["dependency_tree"]
            if source_available:
                assert alert_tree["status"] == "ok" and alert_tree["commit"] == published
                assert alert_tree["sources"][0]["matches"][0]["version"] == "1.0.0"
            else:
                assert alert_tree["status"] == "unavailable" and alert_tree["sources"] == []
        assert _checkout_state(checkout) == before and not lock.exists()

    if source_available and interruption == "none":
        snapshot["repositories"] = [{"full_name": "owner/repo", "name": "repo", "fork": True}]
        monkeypatch.setattr(queue, "queued_repositories", Mock(return_value=[{
            "repo": "owner/repo", "default_branch": "main", "fork": True}]))
        monkeypatch.setattr(queue, "run_gh_api", Mock(return_value=SimpleNamespace(ok=True, data=[])))
        native = Mock(return_value={"status": "ok", "declarations": {"renovate.json": {
            "forkProcessing": "enabled", "includePaths": ["scripts/**"]}}})
        monkeypatch.setattr(queue, "read_renovate_configuration", native)
        for scope, disposition in [(["scripts/**"], "upstream_maintenance"), ([], "ownership_unknown")]:
            native.return_value["declarations"]["renovate.json"]["includePaths"] = scope
            previous, previous_trees = len(heads), len(tree_reads)
            assert queue.main(argv) == 0
            scoped = json.loads(output.read_text())
            assert len(heads) == previous and len(tree_reads) == previous_trees
            assert all(alert["review"]["disposition"] == disposition for alert in scoped["repositories"][0]["alerts"])
            assert _checkout_state(checkout) == before
