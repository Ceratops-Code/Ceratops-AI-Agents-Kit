from __future__ import annotations

import argparse
import contextlib
import importlib
import json
import pathlib
import runpy
import subprocess
import sys
import tempfile
import threading
import unittest
from functools import partial
from typing import Any
from unittest import mock

from tests.support.repositories import write_sdlc_contract

ROOT = pathlib.Path(__file__).resolve().parents[2]
GH_SCRIPTS = ROOT / "skills" / "ceratops-repo-lifecycle" / "scripts"
sys.path.insert(0, str(GH_SCRIPTS))

codex_review = importlib.import_module("github_pr_workflow.codex_review")
merge = importlib.import_module("github_pr_workflow.merge")
readiness = importlib.import_module("github_pr_workflow.readiness")
flow = importlib.import_module("github_pr_workflow.dependency_finalization")


class DependencyFinalizationTests(unittest.TestCase):
    def test_release_policy_never_accepts_squash_or_rebase(self):
        from github_pr_workflow import dependency_queue

        for merge_allowed in (False, True):
            policy = {"mergeCommitAllowed": merge_allowed, "squashMergeAllowed": True, "rebaseMergeAllowed": True}
            for requested in ("auto", "merge", "squash", "rebase"):
                self.assertEqual(flow.choose_merge_method(policy, requested),
                                 "merge" if merge_allowed and requested in {"auto", "merge"} else None)
        for requested in ("squash", "rebase"):
            with self.subTest(requested=requested), contextlib.redirect_stderr(None), self.assertRaises(SystemExit):
                dependency_queue.build_parser().parse_args([
                    "finalize", "--merge-method", requested, "--snapshot-helper", "snapshot.py",
                    "--sync-helper", "sync.py", "--review", "review.json", "--snapshot", "snapshot.json",
                    "--sync-output", "sync.json", "--output", "output.json",
                ])

    @staticmethod
    def live(head: str, *, failed: bool = False) -> dict[str, Any]:
        return {
            "url": "https://github.com/owner/repo/pull/1",
            "head_oid": head, "base_ref": "integ", "state": "OPEN", "is_draft": False,
            "checks": [{"name": "ci", "classification": "failed"}] if failed else [],
            "mergeable": "MERGEABLE", "review_decision": "APPROVED", "merge_state": "CLEAN",
        }

    def finalize_case(
        self, approved: list[tuple[str, int]], *, failed: set[int] | None = None,
        moved: set[int] | None = None, review_blockers: list[dict[str, Any]] | None = None,
        publication_failure: str | None = None, rebase_timeout: bool = False,
        review_failed: set[int] | None = None, findings: list[dict[str, str]] | None = None,
        selected_urls: list[str] | None = None, missing_after_publication: bool = False,
        finalize_urls: list[str] | None = None,
    ) -> tuple[dict[str, Any], list[tuple[str, list[int]]]]:
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            repositories: list[dict[str, Any]] = []
            states = {}
            for repo in dict.fromkeys(repo for repo, _ in approved):
                prs = []
                for candidate_repo, number in approved:
                    if candidate_repo != repo:
                        continue
                    head = str(number) * 40
                    approved_live: dict[str, Any] = {"head_oid": head, "base_ref": "integ"}
                    if rebase_timeout:
                        approved_live["rebase_wait"] = {"status": "timed_out"}
                    prs.append({"number": number, "live": approved_live})
                    states[(repo, number)] = self.live(
                        "f" * 40 if number in (moved or set()) else head,
                        failed=number in (failed or set()),
                    )
                repositories.append({
                    "repo": repo, "checkout": {"status": "found", "path": str(root)},
                    "pull_requests": prs,
                    "alerts": [{"number": 77, "package": "demo", "ecosystem": "npm", "manifest_path": "package-lock.json",
                                "vulnerable_version_range": "<2.0.0", "review": {
                                    "owned": True, "candidate_pull_requests": [prs[0]["number"]]}}],
                })
            review_path = root / "review.json"
            snapshot = root / "snapshot.json"
            output = root / "finalize.json"
            review_path.write_text(json.dumps({
                "outcome": {"blocked": bool(review_blockers)},
                "summary": {"org": "owner", "dependency_findings": findings or []}, "repositories": repositories,
                **({"selected_prs": selected_urls} if selected_urls else {}),
                "blockers": review_blockers or [],
            }), encoding="utf-8")
            final_snapshot = {
                "outcome": {"blocked": False, "queue_present": False},
                "summary": {"open_dependabot_alerts": 0, "open_dependabot_prs": 0},
            }
            snapshot.write_text(json.dumps(final_snapshot), encoding="utf-8")
            args = argparse.Namespace(
                pr=finalize_urls or [],
                approved_pr=finalize_urls or [f"https://github.com/{repo}/pull/{number}" for repo, number in approved],
                org=None, merge_method="auto", wait_seconds=0, interval_seconds=1,
                task_name="review", include_unpublished_release=[], workspace_root=root,
                snapshot_helper=root / "snapshot.py", sync_helper=root / "sync.py",
                review=review_path, snapshot=snapshot, sync_output=root / "sync.json", output=output,
            )
            calls = []

            def review(repo, number, *_args, **_kwargs):
                if number in (review_failed or set()):
                    raise flow.WorkflowError("source review unavailable")

            def publish(repo, items, checkout, options):
                calls.append((repo, [item["pr"] for item in items]))
                if publication_failure == repo:
                    return {"repo": repo, "status": "blocked", "pull_requests": []}, "release checks failed"
                return {
                    "repo": repo, "status": "published",
                    "pull_requests": [
                        {"repo": repo, "pr": item["pr"], "status": "merged"}
                        for item in items
                    ],
                }, None

            policy = {
                "isArchived": False, "mergeCommitAllowed": True,
                "defaultBranchRef": {"name": "main"},
                "rebaseMergeAllowed": False, "squashMergeAllowed": False, "viewerPermission": "ADMIN",
            }
            with (
                mock.patch.object(flow, "fetch_repo_policy", return_value=(policy, None)),
                mock.patch.object(flow, "fresh_live", side_effect=lambda repo, n: (states[(repo, n)], None)) as live,
                mock.patch.object(flow, "review_dependency_source", side_effect=review),
                mock.patch.object(flow, "publish_dependency_batch", side_effect=publish),
                mock.patch.object(flow, "refresh_snapshot", return_value=(
                    final_snapshot, argparse.Namespace(returncode=0, stdout="", stderr=""),
                )) as refresh,
                mock.patch.object(flow, "run_sync", return_value=({"summary": {}, "repositories": []}, None)) as sync,
                mock.patch.object(flow, "emit_result"),
            ):
                if missing_after_publication and selected_urls:
                    refresh.side_effect = [refresh.return_value, flow.WorkflowError(f"Cannot find selected PR {selected_urls[0]}")]
                self.assertEqual(flow.finalize(args), 0)
                if sync.called:
                    self.assertEqual(sync.call_args.args[4], {
                        repository["repo"]: repository["checkout"]["path"]
                        for repository in repositories
                    })
                if selected_urls:
                    selected = flow.parse_pr_identifiers(finalize_urls or selected_urls, urls_only=True)
                    self.assertEqual([item.args for item in live.call_args_list], [item for item in approved if item in selected])
                    self.assertEqual([item.args[4] for item in refresh.call_args_list],
                                     [selected] * 2)
                    self.assertEqual(sync.call_count, int(not missing_after_publication))
            return json.loads(output.read_text(encoding="utf-8")), calls

    def test_all_ready_updates_publish_in_repository_batches(self):
        payload, calls = self.finalize_case([("owner/one", 1), ("owner/one", 2), ("owner/two", 3)])
        self.assertEqual(calls, [("owner/one", [1, 2]), ("owner/two", [3])])
        self.assertEqual(payload["summary"]["merged"], 3)
        self.assertEqual(len(payload["release_batches"]), 2)
        self.assertFalse(payload["outcome"]["blocked"])

        for kind in ("information", "download_update"):
            findings = [{"kind": kind, "repo": "owner/one", "message": "Reported by the dependency review"}]
            reported, calls = self.finalize_case([], findings=findings)
            self.assertEqual(reported["summary"]["dependency_findings"], findings)
            self.assertEqual(reported["outcome"]["attention_required"], kind == "download_update")
            self.assertFalse(reported["outcome"]["blocked"])
            self.assertEqual(calls, [])

    def test_sync_preserves_reviewed_checkout_paths(self):
        """The child adapter receives owner-qualified paths and full failures."""
        self.finalize_case([("public/renovate-config", 1), ("private/renovate-config", 2)])
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            paths = {
                "public/renovate-config": str(root / "public-renovate-config"),
                "private/renovate-config": str(root / "private-renovate-config"),
            }
            expected = [
                sys.executable, str(root / "sync.py"),
                "--snapshot", str(root / "snapshot.json"),
                "--output", str(root / "sync.json"), "--workspace-root", str(root),
                *[argument for repo, path in sorted(paths.items())
                  for argument in ("--checkout", f"{repo}={path}")],
            ]
            for returncode in (0, 7):
                with (
                    self.subTest(returncode=returncode),
                    mock.patch.object(flow, "run_command", return_value=subprocess.CompletedProcess(
                        expected, returncode, "adapter output" if returncode else "", "adapter error" if returncode else "",
                    )) as command,
                    mock.patch.object(flow, "load_json", return_value={"repositories": []}) as load,
                ):
                    result, error = flow.run_sync(
                        root / "sync.py", root / "snapshot.json", root / "sync.json", root, paths,
                    )
                    command.assert_called_once_with(expected)
                    if returncode:
                        self.assertIsNone(result)
                        assert error is not None
                        failure = json.loads(error)
                        self.assertEqual(failure["command"], expected)
                        self.assertEqual(failure["runtime"], sys.executable)
                        self.assertEqual(failure["exit_status"], returncode)
                        self.assertEqual((failure["stdout"], failure["stderr"]), ("adapter output", "adapter error"))
                        load.assert_not_called()
                    else:
                        self.assertEqual(result, {"repositories": []})
                        self.assertIsNone(error)

    def test_failed_ci_does_not_consume_a_repository_limit(self):
        payload, calls = self.finalize_case([("owner/one", 1), ("owner/one", 2)], failed={1})
        self.assertEqual(calls, [("owner/one", [2])])
        self.assertEqual(payload["summary"]["merged"], 1)
        self.assertEqual(payload["blockers"][0]["pr"], 1)

    def test_changed_approved_head_requires_new_review(self):
        payload, calls = self.finalize_case([("owner/one", 1), ("owner/one", 2)], moved={1})
        self.assertEqual(calls, [("owner/one", [2])])
        self.assertEqual(payload["blockers"][0]["check"], "review_head")

    def test_scoped_review_failure_preserves_independent_work(self):
        payload, calls = self.finalize_case(
            [("owner/one", 1), ("owner/one", 2), ("owner/two", 3)],
            review_blockers=[{
                "scope": "pull_request", "repo": "owner/one", "pr": 1,
                "check": "dependency_tree", "message": "unavailable",
            }],
        )
        self.assertEqual(calls, [("owner/one", [2]), ("owner/two", [3])])
        self.assertEqual(payload["summary"]["merged"], 2)

        repo = "romanostr/android-automations"
        selected = [f"https://github.com/{repo}/pull/60"]
        other = f"https://github.com/{repo}/pull/61"
        subset, calls = self.finalize_case(
            [(repo, 60), (repo, 61)], selected_urls=[*selected, other], finalize_urls=selected,
            review_blockers=[{"repo": repo, "pr": 60, "check": "registry_review", "message": "upstream unavailable"},
                             {"repo": repo, "pr": 61, "check": "dependency_tree", "message": "lockfile missing"}],
        )
        self.assertEqual(calls, [(repo, [60])])
        self.assertEqual(subset["selected_prs"], selected)
        self.assertFalse(subset["outcome"]["blocked"])
        for missing in (False, True):
            payload, calls = self.finalize_case([(repo, 60)], selected_urls=selected, missing_after_publication=missing)
            self.assertEqual(payload["selected_prs"], selected)
            self.assertEqual(calls, [(repo, [60])])
            self.assertEqual(payload["summary"]["merged"], 1)
            self.assertEqual(payload["outcome"]["blocked"], missing)
            if missing:
                self.assertIn(selected[0], payload["blockers"][0]["message"])

    def test_release_failure_is_retained_without_blocking_another_repository(self):
        payload, calls = self.finalize_case(
            [("owner/one", 1), ("owner/one", 2), ("owner/two", 3)],
            publication_failure="owner/one",
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(payload["summary"]["merged"], 1)
        self.assertEqual(payload["summary"]["blocked_prs"], 2)
        self.assertTrue(all("release checks failed" in b["message"] for b in payload["blockers"]))

    def test_source_review_failure_preserves_independent_publication(self):
        for _ in range(2):
            payload, calls = self.finalize_case(
                [("owner/one", 1), ("owner/one", 2)], review_failed={1},
            )
            self.assertEqual(calls, [("owner/one", [2])])
            self.assertEqual(payload["summary"]["merged"], 1)
            self.assertEqual(payload["blockers"][0]["check"], "source_review")
            self.assertEqual(payload["blockers"][0]["message"], "source review unavailable")

    def test_source_review_windows_overlap_without_shortening_or_losing_head_checks(self):
        items = [
            {"repo": "owner/repo", "pr": n, "checkout": str(ROOT), "approved_head": str(n) * 40}
            for n in (1, 2)
        ]
        options = argparse.Namespace(wait_seconds=600, interval_seconds=15)
        for _ in range(2):
            entered = threading.Barrier(2, timeout=5)

            def review(repo, number, checkout, expected_head, *, barrier=entered, **kwargs):
                self.assertEqual((repo, checkout, expected_head),
                                 ("owner/repo", ROOT, str(number) * 40))
                self.assertEqual(kwargs, {"wait_seconds": 600, "interval_seconds": 15})
                # A serial caller cannot reach the second source before timeout.
                barrier.wait()
                return {"head_oid": expected_head}

            with mock.patch.object(flow, "review_dependency_source", side_effect=review):
                reviewed, blockers = flow.review_dependency_batches({"owner/repo": items}, options)
            self.assertEqual(reviewed, {"owner/repo": items})
            self.assertEqual(blockers, [])

    def test_source_review_requires_ordinary_readiness_without_merging(self):
        head = "a" * 40
        url = "https://github.com/owner/repo/pull/1"
        with (
            mock.patch.object(merge, "_validate_readiness", return_value={"head_oid": head, "base": "integ"}) as gate,
            mock.patch.object(codex_review, "wait_for_codex_threads", return_value={"head_oid": head}),
            mock.patch.object(flow, "run_command") as command,
        ):
            flow.review_dependency_source("owner/repo", 1, ROOT, head, wait_seconds=0, interval_seconds=1)
            self.assertEqual(gate.call_args_list, [mock.call(url, ROOT, allow_admin_review_bypass=False)] * 2)
            command.assert_not_called()

        live = {"state": "OPEN", "mergeable": "MERGEABLE", "merge_state": "BLOCKED"}
        policy = {"viewerPermission": "ADMIN"}
        for review, reason in (("REVIEW_REQUIRED", "review_required"), ("CHANGES_REQUESTED", "changes_requested")):
            self.assertEqual(
                flow.readiness_reasons({**live, "review_decision": review}, policy),
                sorted(["merge_state:blocked", reason]),
            )
        self.assertEqual(
            flow.readiness_reasons({**live, "checks": [{"name": "CI", "classification": "failed"}]}, policy),
            ["checks_failed", "merge_state:blocked"],
        )

    def test_source_review_checks_the_exact_head_before_and_after_wait(self):
        head = "a" * 40
        with (
            mock.patch.object(merge, "_validate_readiness", side_effect=[
                {"head_oid": head, "base": "integ"}, {"head_oid": "b" * 40, "base": "integ"},
            ]),
            mock.patch.object(codex_review, "wait_for_codex_threads", return_value={"head_oid": head}),
            self.assertRaisesRegex(flow.WorkflowError, "changed during"),
        ):
            flow.review_dependency_source("owner/repo", 1, ROOT, head, wait_seconds=0, interval_seconds=1)

    def test_source_review_does_not_accept_active_codex_threads(self):
        head = "a" * 40
        with (
            mock.patch.object(merge, "_validate_readiness", return_value={"head_oid": head, "base": "integ"}),
            mock.patch.object(codex_review, "wait_for_codex_threads", return_value={
                "head_oid": head, "active_codex_thread_count": 1,
            }),
            self.assertRaisesRegex(flow.WorkflowError, "active Codex"),
        ):
            flow.review_dependency_source("owner/repo", 1, ROOT, head, wait_seconds=0, interval_seconds=1)

    def test_source_review_preserves_required_conversation_resolution(self):
        head = "a" * 40
        with (
            mock.patch.object(merge, "_validate_readiness", return_value={"head_oid": head, "base": "integ"}),
            mock.patch.object(codex_review, "wait_for_codex_threads", return_value={
                "head_oid": head, "unresolved_review_thread_count": 1,
            }),
            mock.patch.object(readiness, "review_thread_resolution_required", return_value=True),
            self.assertRaisesRegex(flow.WorkflowError, "unresolved required"),
        ):
            flow.review_dependency_source("owner/repo", 1, ROOT, head, wait_seconds=0, interval_seconds=1)

    def test_child_failure_retains_invocation_exit_and_both_streams(self):
        with (
            mock.patch.object(flow, "run_command", return_value=subprocess.CompletedProcess(["git"], 9, "", "failure cause")),
            self.assertRaises(flow.WorkflowError) as caught,
        ):
            flow.dependency_command(ROOT, "git", "fetch", "origin")
        failure = json.loads(str(caught.exception))
        self.assertEqual(failure["command"], ["git", "fetch", "origin"])
        self.assertEqual(failure["exit_status"], 9)
        self.assertEqual(failure["stdout"], "<absent>")
        self.assertEqual(failure["stderr"], "failure cause")
        self.assertEqual(failure["runtime"], sys.executable)


class SimulatedInterruption(BaseException):
    pass


class DependencyPublicationTests(unittest.TestCase):
    @staticmethod
    def git(root: pathlib.Path, *arguments: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(root), *arguments], text=True, capture_output=True,
            encoding="utf-8", check=True,
        )
        return done.stdout.strip()

    @contextlib.contextmanager
    def repository(self, *, unpublished=False, portable=False):
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            remote = root / "remote.git"
            primary = root / "repo"
            remote.mkdir()
            self.git(remote, "init", "--bare")
            primary.mkdir()
            self.git(primary, "init", "-b", "main")
            self.git(primary, "config", "user.name", "Dependency Test")
            self.git(primary, "config", "user.email", "dependency@example.invalid")
            self.git(primary, "config", "core.autocrlf", "false")
            check = {
                "requires": {"tools": []},
                "result-reusal": {
                    "tracked-files": ["*.txt"],
                    "tracked-setup-files": [".ceratops/sdlc/sdlc.yml"],
                },
                "steps": [{"run": ["git", "config", "--local", "--add", "test.executions", "checked"] if portable else [
                    sys.executable, "-c", "import sys; open(sys.argv[1], 'a').write('checked\\n')",
                    str(root / "checks"),
                ]}],
            }
            write_sdlc_contract(primary, repository={
                "tools": {}, "actions": {"pre-build-checks": {"check-groups": {"source": check}}},
            })
            (primary / "base.txt").write_text("base\n", encoding="utf-8")
            self.git(primary, "add", ".")
            self.git(primary, "commit", "-m", "base")
            self.git(primary, "remote", "add", "origin", str(remote))
            self.git(primary, "push", "-u", "origin", "main")
            self.git(remote, "symbolic-ref", "HEAD", "refs/heads/main")
            heads = {}
            for number in (1, 2):
                self.git(primary, "checkout", "-b", f"dependency-{number}", "main")
                (primary / f"dependency-{number}.txt").write_text(f"{number}\n", encoding="utf-8")
                self.git(primary, "add", ".")
                self.git(primary, "commit", "-m", f"dependency {number}")
                heads[number] = self.git(primary, "rev-parse", "HEAD")
                self.git(primary, "push", "origin", f"HEAD:refs/pull/{number}/head")
            self.git(primary, "checkout", "main")
            release_authority = None
            if unpublished:
                self.git(primary, "checkout", "-b", "integ")
                (primary / "unpublished.txt").write_text("approved separately\n", encoding="utf-8")
                self.git(primary, "add", ".")
                self.git(primary, "commit", "-m", "unrelated unpublished work")
                release_authority = self.git(primary, "rev-parse", "HEAD")
                self.git(primary, "checkout", "main")
            yield primary, heads, release_authority

    def exercise(self, *, fault_index=None, after=False, unpublished=False, authorize=False, staged_pr=False,
                 interrupted_cleanup=False, revised_before_fetch=False, prepared=False, remote_only=False,
                 portable=False, late_release=False, same_unapproved_tip=False):
        from github_pr_workflow import command as command_module
        from github_pr_workflow import ship_repository

        promotion = importlib.import_module("promote-repository")
        with self.repository(unpublished=unpublished, portable=portable) as (primary, heads, authority):
            states = {1: "OPEN", 2: "OPEN"}
            task = primary.parent / "worktrees" / primary.name / "review"
            if remote_only:
                self.git(primary, "push", "origin", "integ")
            if remote_only or late_release:
                self.git(primary, "branch", "-D", "integ")
            if prepared:
                self.git(primary, "worktree", "add", "-b", "codex/review", str(task), heads[2])
                (task / "package.txt").write_text("local version and resolution\n", encoding="utf-8")
                self.git(task, "add", "package.txt")
                self.git(task, "commit", "-m", "Prepare dependency package")
                prepared_tip = self.git(task, "rev-parse", "HEAD")
                if same_unapproved_tip:
                    self.git(task, "merge", "--no-edit", heads[1])
                    self.git(task, "merge", "--no-edit", "integ")
                    self.git(task, "branch", "-f", "integ", "HEAD")
            if revised_before_fetch:
                newer = self.git(primary, "commit-tree", f"{heads[2]}^{{tree}}", "-p", heads[1], "-m", "Revise dependency PR")
                self.git(primary, "push", "origin", f"{newer}:refs/pull/1/head")
            if staged_pr:
                states[1] = "MERGED"
                self.git(primary, "push", "origin", f"{heads[1]}:refs/heads/integ", ":refs/pull/1/head")
            publications: list[str] = []
            closures = []
            effects: list[str] = []
            armed = True
            original = flow.run_command
            git_success = flow.git_branches.require_success
            options = argparse.Namespace(task_name="review", include_unpublished_release=(
                [f"owner/repo={authority}"] if authorize else []
            ))
            items = [{
                "repo": "owner/repo", "pr": n, "approved_head": head,
                "default_branch": "main",
                "live": {**DependencyFinalizationTests.live(head), "state": states[n]},
            } for n, head in heads.items()]

            def effect(name, operation):
                nonlocal armed
                index = len(effects)
                effects.append(name)
                selected = armed and fault_index == index
                if selected and not after:
                    armed = False
                    raise SimulatedInterruption(name)
                result = operation()
                if selected and after:
                    armed = False
                    raise SimulatedInterruption(name)
                return result

            def run(arguments, cwd=None, **kwargs):
                if arguments[:3] == ["gh", "api", "--method"]:
                    def close():
                        number = int(arguments[4].rsplit("/", 1)[-1])
                        states[number] = "CLOSED"
                        closures.append(number)
                        return subprocess.CompletedProcess(arguments, 0, "{}", "")
                    return effect("close-source-pr", close)
                if arguments[:2] == ["git", "-C"]:
                    operation = partial(git_success, arguments, cwd=cwd, **kwargs)
                    if arguments[3:5] == ["worktree", "add"]:
                        return effect("git worktree add", operation)
                    return operation()
                action = arguments[1] if len(arguments) > 1 else ""
                mutation = arguments[0] == "git" and (
                    action == "fetch" or action == "merge"
                    or (action == "branch" and not arguments[2].startswith("-"))
                )
                operation = partial(original, arguments, cwd=cwd, **kwargs)
                return effect(" ".join(arguments[:3]), operation) if mutation else operation()

            def publish(request, cwd, *, target_commit=None, timings=None):
                def ship():
                    self.assertEqual(cwd, primary)
                    if target_commit is None:
                        self.assertEqual(pathlib.Path(request[1]), GH_SCRIPTS / "ship-repository.py")
                        self.assertEqual(request[request.index("--commit") + 1], publications[0])
                        cli = runpy.run_path(request[1])
                        return cli["main"](request[2:]), {"status": "already_shipped"}
                    self.assertEqual(request.repo_root, task)
                    self.assertEqual(request.source_branch, ["codex/review"])
                    self.assertEqual(request.release_branch, "integ")
                    self.assertEqual(request.main_branch, "main")
                    self.assertEqual(self.git(primary, "rev-parse", "integ"), target_commit)
                    self.assertEqual(self.git(task, "rev-parse", "HEAD"), target_commit)
                    self.assertTrue(all(flow.dependency_ancestor(task, head, target_commit) for head in heads.values()))
                    if prepared:
                        self.assertTrue(flow.dependency_ancestor(task, prepared_tip, target_commit))
                        self.assertEqual(self.git(task, "show", f"{target_commit}:package.txt"), "local version and resolution")
                    self.git(cwd, "push", "--atomic", "origin",
                             f"{target_commit}:refs/heads/main", f"{target_commit}:refs/heads/integ")
                    publications.append(target_commit)
                    if interrupted_cleanup:
                        for n in heads:
                            self.git(primary, "push", "origin", f":refs/pull/{n}/head")
                        raise SimulatedInterruption("after remote merge, before local cleanup")
                    return {"status": "shipped", "commit": target_commit}
                return effect("publish-release", ship)

            def live(_repo, number):
                if late_release and number == 1:
                    self.git(primary, "branch", "integ", authority)
                return {**DependencyFinalizationTests.live(heads[number]), "state": states[number]}, None

            with (
                mock.patch.object(flow, "run_command", side_effect=run),
                mock.patch.object(flow.git_branches, "require_success", side_effect=run),
                mock.patch.object(flow, "fresh_live", side_effect=live),
                mock.patch.object(promotion, "_ship_after_promotion", side_effect=publish),
                mock.patch.object(ship_repository.github_ship.wait_pr_checks, "resolve_repository_name", return_value="owner/repo"),
                mock.patch.object(ship_repository.github_ship, "_find_merged_pull_request", return_value=None),
                mock.patch.object(command_module, "run_command_for_json", side_effect=publish),
            ):
                if fault_index is not None or interrupted_cleanup:
                    with self.assertRaises(SimulatedInterruption):
                        flow.publish_dependency_batch("owner/repo", items, primary, options)
                    if prepared and not interrupted_cleanup:
                        self.assertEqual(effects[-1], "publish-release")
                        self.assertEqual(self.git(primary, "rev-parse", "integ"), self.git(task, "rev-parse", "HEAD"))
                        self.assertEqual((task / ".ceratops/check_summary.json").is_file(), portable)
                result, error = flow.publish_dependency_batch("owner/repo", items, primary, options)
                if revised_before_fetch:
                    self.assertIn("PR #1 changed from approved head", error or "")
                    self.assertEqual(publications, [])
                    self.assertEqual(states, {1: "OPEN", 2: "OPEN"})
                    return effects
                if unpublished and not authorize:
                    if late_release:
                        self.assertIn("Local integ changed", error or "")
                        self.assertEqual(self.git(primary, "rev-parse", "integ"), authority)
                    else:
                        self.assertIn("unapproved unpublished commit", (error or "").lower())
                    self.assertEqual(publications, [])
                    self.assertFalse((primary.parent / "checks").exists())
                    self.assertEqual(states, {1: "OPEN", 2: "OPEN"})
                    return effects
                self.assertIsNone(error, result)
                self.assertEqual(result["status"], "published")
                self.assertEqual(states, {1: "MERGED" if staged_pr else "CLOSED", 2: "CLOSED"})
                self.assertEqual(len(publications), 1)
                self.assertEqual(sorted(closures), [2] if staged_pr else [1, 2])
                remote_tip = self.git(primary, "rev-parse", "origin/main")
                worktree = pathlib.Path(result["worktree"])
                if result["publication"]["status"] == "already_shipped":
                    self.assertFalse(worktree.exists())
                else:
                    self.assertEqual(self.git(worktree, "status", "--porcelain"), "")
                self.assertTrue(all(flow.dependency_ancestor(primary, head, "origin/main") for head in heads.values()))
                again, error = flow.publish_dependency_batch("owner/repo", items, primary, options)
                self.assertIsNone(error, again)
                self.assertIn(again["publication"]["status"], {"already_shipped", "already_published"})
                self.assertEqual(len(publications), 1)
                self.assertEqual(self.git(primary, "rev-parse", "origin/main"), remote_tip)
                self.assertEqual(sorted(closures), [2] if staged_pr else [1, 2])
                executions = (self.git(primary, "config", "--get-all", "test.executions") if portable
                              else (primary.parent / "checks").read_text())
                self.assertEqual(executions.splitlines(), ["checked"])
            return effects

    def test_two_updates_publish_once_through_integ_and_repeat_without_effects(self):
        effects = self.exercise(prepared=True)
        self.exercise(prepared=True, fault_index=effects.index("publish-release"))
        self.exercise(prepared=True, portable=True, fault_index=effects.index("publish-release"))
        self.exercise(staged_pr=True, prepared=True)
        self.exercise(interrupted_cleanup=True, prepared=True)

    def test_unrelated_release_work_requires_exact_explicit_authority(self):
        self.exercise(unpublished=True, prepared=True, same_unapproved_tip=True)
        self.exercise(unpublished=True, prepared=True, late_release=True)
        for remote_only in (False, True):
            for authorized in (False, True):
                self.exercise(unpublished=True, authorize=authorized, remote_only=remote_only, prepared=True)

    def test_fresh_calls_converge_before_and_after_every_observed_effect(self):
        self.exercise(revised_before_fetch=True)
        baseline = self.exercise()
        self.assertEqual(baseline.count("git worktree add"), 1)
        # The last repeat is deliberately read-only: only the first occurrence
        # of each flow effect is a fault target; later fetches change no refs.
        first_publication_end = baseline.index("close-source-pr", baseline.index("publish-release")) + 2
        for index in range(first_publication_end):
            for after in (False, True):
                with self.subTest(effect=index, after=after):
                    self.exercise(fault_index=index, after=after)


if __name__ == "__main__":
    unittest.main()
