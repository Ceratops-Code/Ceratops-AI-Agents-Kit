from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import nullcontext
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[2]
GH_SCRIPTS = ROOT / "skills" / "ceratops-repo-lifecycle" / "scripts"
sys.path.insert(0, str(GH_SCRIPTS))

from github_pr_workflow import (
    ensure_pr,
    merge,
    preserve_check_references,
    ship,
    ship_pull_request,
    sync,
)


class EnsurePrTests(unittest.TestCase):
    def args(self) -> argparse.Namespace:
        return argparse.Namespace(head_branch="release/local")

    def test_main_requires_release_branch_before_publication(self) -> None:
        # Ship already holds the real checkout's lock while running these tests.
        with tempfile.TemporaryDirectory() as temporary_directory:
            repo_root = pathlib.Path(temporary_directory)
            subprocess.run(
                ["git", "init", "--initial-branch=task", str(repo_root)],
                check=True, capture_output=True,
            )
            args = argparse.Namespace(
                repo_root=repo_root, head_branch="task", base_branch="main",
            )
            with mock.patch.object(ensure_pr, "_publication_target") as bind:
                with self.assertRaisesRegex(ensure_pr.EnsurePrError, "repository's release/local"):
                    ensure_pr.ensure_pr(args)
                bind.assert_not_called()

    def test_main_binds_implicit_repository_and_rejects_fork_push(self) -> None:
        for push_repo in ("owner/repo", "fork/repo"):
            with self.subTest(push_repo=push_repo):
                args = argparse.Namespace(
                    repo_root=pathlib.Path.cwd(), remote_name="origin",
                    base_branch="main", head_branch="release/local",
                )
                with (
                    mock.patch.object(ensure_pr, "require_output", side_effect=[
                        "https://github.com/owner/repo.git", f"git@github.com:{push_repo}.git",
                    ]),
                    mock.patch.object(ensure_pr, "_api") as api,
                ):
                    if push_repo == "owner/repo":
                        ensure_pr._publication_target(args)
                        self.assertEqual(args.repo, push_repo)
                        self.assertEqual(args.pr_head, "owner:release/local")
                        api.assert_called_once_with("GET", "/repos/owner/repo", args)
                    else:
                        with self.assertRaisesRegex(ensure_pr.EnsurePrError, "repository's release/local"):
                            ensure_pr._publication_target(args)
                        api.assert_not_called()

    def test_main_readiness_requires_same_repository_release(self) -> None:
        for base, head, fork, blocked in (
            (None, "release/local", False, True),
            ("main", "task", False, True),
            ("main", "release/local", True, True),
            ("main", "release/local", None, True),
            ("main", "release/local", False, False),
            ("release/local", "task", False, False),
        ):
            with self.subTest(base=base, head=head, fork=fork):
                payload = {
                    "baseRefName": base, "headRefName": head, "isCrossRepository": fork,
                    "state": "OPEN", "mergeable": "MERGEABLE", "reviewDecision": "APPROVED",
                }
                with mock.patch.object(ship.readiness, "gh_pr_view", return_value=payload):
                    _, findings = ship.readiness.validate_readiness(
                        "12", pathlib.Path.cwd(), ship.readiness.default_contract_path()
                    )
                release_levels = [
                    finding.level for finding in findings if finding.check == "pr.release_source"
                ]
                self.assertEqual(release_levels, ["ERROR" if blocked else "PASS"])

    def test_waits_until_github_reports_the_pushed_head(self) -> None:
        responses = [
            {"headRefOid": "old"},
            {"headRefOid": "old"},
            {"headRefOid": "new"},
        ]
        with mock.patch.object(ensure_pr, "_open_pr", side_effect=responses) as probe:
            result = ensure_pr.wait_for_pr_head(
                self.args(), "new", max_attempts=4, delay_seconds=0
            )

        self.assertEqual(result["headRefOid"], "new")
        self.assertEqual(probe.call_count, 3)

    def test_stops_after_the_bounded_attempt_count(self) -> None:
        with mock.patch.object(
            ensure_pr, "_open_pr", return_value={"headRefOid": "old"}
        ) as probe, self.assertRaisesRegex(ensure_pr.EnsurePrError, "after 3 attempts"):
            ensure_pr.wait_for_pr_head(
                self.args(), "new", max_attempts=3, delay_seconds=0
            )

        self.assertEqual(probe.call_count, 3)


class SyncTests(unittest.TestCase):
    @staticmethod
    def git(repo_root: pathlib.Path, *args: str) -> str:
        completed = subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if completed.returncode:
            raise AssertionError(completed.stderr.strip())
        return completed.stdout.strip()

    def assert_dirty_worktree_blocks(
        self,
        *,
        branch_owners: dict[str, str],
        align_branch: list[str],
        dirty_owner: str,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = pathlib.Path(temporary_directory)
            worktrees: dict[str, pathlib.Path] = {}
            for owner in sorted({"caller", *branch_owners.values()}):
                worktree = root / owner
                worktree.mkdir()
                worktrees[owner] = worktree
            dirty_worktree = worktrees[dirty_owner]

            def status_output(command: list[str], *, cwd: pathlib.Path) -> str:
                if command[-2:] == ["branch", "--show-current"]:
                    return "task"
                self.assertEqual(command[-3:], ["status", "--porcelain", "--untracked-files=no"])
                return "dirty" if cwd == dirty_worktree else ""

            with (
                mock.patch.object(
                    sync.git_branches,
                    "_branch_worktrees",
                    return_value={
                        branch: worktrees[owner]
                        for branch, owner in branch_owners.items()
                    },
                ),
                mock.patch.object(
                    sync,
                    "require_output",
                    side_effect=status_output,
                ),
                mock.patch.object(sync, "require_success") as run,
                mock.patch.object(sync.git_branches, "_selected_worktree", return_value=None),
                mock.patch.object(sync, "release_write_context", return_value=nullcontext()),
                self.assertRaisesRegex(sync.SyncError, "changes to tracked files"),
            ):
                sync.sync_main(
                    argparse.Namespace(
                        repo_root=worktrees["caller"],
                        main_branch="main",
                        remote_name="origin",
                        align_branch=align_branch,
                    )
                )

            run.assert_not_called()

    def assert_stale_worktree_blocks(
        self,
        *,
        branch_owners: dict[str, str],
        align_branch: list[str],
        stale_owner: str,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = pathlib.Path(temporary_directory)
            worktrees = {
                owner: root / owner
                for owner in {"caller", *branch_owners.values()}
            }
            for owner, worktree in worktrees.items():
                if owner != stale_owner:
                    worktree.mkdir()

            with (
                mock.patch.object(
                    sync.git_branches,
                    "_branch_worktrees",
                    return_value={
                        branch: worktrees[owner]
                        for branch, owner in branch_owners.items()
                    },
                ),
                mock.patch.object(sync, "require_output", return_value="task") as output,
                mock.patch.object(sync, "require_success") as run,
                mock.patch.object(sync.git_branches, "_selected_worktree", return_value=None),
                mock.patch.object(sync, "release_write_context", return_value=nullcontext()),
                self.assertRaisesRegex(sync.SyncError, "is unavailable"),
            ):
                sync.sync_main(
                    argparse.Namespace(
                        repo_root=worktrees["caller"],
                        main_branch="main",
                        remote_name="origin",
                        align_branch=align_branch,
                    )
                )

            output.assert_called_once_with(
                sync._git(worktrees["caller"], "branch", "--show-current"),
                cwd=worktrees["caller"],
            )
            run.assert_not_called()

    def test_sync_uses_existing_main_and_aligned_branch_worktrees(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = pathlib.Path(temporary_directory)
            remote = root / "remote.git"
            main_worktree = root / "main"
            ship_worktree = root / "ship"
            publisher = root / "publisher"

            self.git(root, "init", "--bare", str(remote))
            self.git(root, "init", "-b", "main", str(main_worktree))
            self.git(main_worktree, "config", "user.email", "test@example.invalid")
            self.git(main_worktree, "config", "user.name", "Sync Test")
            self.git(main_worktree, "commit", "--allow-empty", "-m", "base")
            self.git(main_worktree, "remote", "add", "origin", str(remote))
            self.git(main_worktree, "push", "-u", "origin", "main")
            self.git(remote, "symbolic-ref", "HEAD", "refs/heads/main")
            self.git(main_worktree, "branch", "ship")
            self.git(main_worktree, "worktree", "add", str(ship_worktree), "ship")
            self.git(ship_worktree, "config", "user.email", "test@example.invalid")
            self.git(ship_worktree, "config", "user.name", "Sync Test")
            self.git(ship_worktree, "commit", "--allow-empty", "-m", "ship")

            self.git(root, "clone", str(remote), str(publisher))
            self.git(publisher, "config", "user.email", "test@example.invalid")
            self.git(publisher, "config", "user.name", "Sync Test")
            (publisher / "incoming.txt").write_bytes(b"published\n")
            (publisher / "visible.txt").write_bytes(b"published too\n")
            (publisher / ".gitignore").write_bytes(b"/.test-diagnostics/\n")
            self.git(publisher, "add", ".")
            self.git(publisher, "commit", "-m", "merged")
            self.git(publisher, "push", "origin", "main")
            expected_head = self.git(publisher, "rev-parse", "HEAD")

            args = argparse.Namespace(
                repo_root=ship_worktree, main_branch="main", remote_name="origin",
                align_branch=["ship"], confirm_previous_commands_stopped=True,
            )
            diagnostic = main_worktree / ".test-diagnostics" / "pytest-failure.json"
            diagnostic.parent.mkdir()
            diagnostic.write_bytes(b"last test failure\n")
            (main_worktree / ".git" / "info" / "exclude").write_bytes(b"/incoming.txt\n")
            for checkout in (main_worktree, ship_worktree):
                (checkout / "incoming.txt").write_bytes(b"local copy\n")
            (main_worktree / "visible.txt").write_bytes(b"untracked copy\n")
            old_main = self.git(main_worktree, "rev-parse", "HEAD")
            old_ship = self.git(ship_worktree, "rev-parse", "HEAD")
            # Main takes both published files. The separate integration checkout
            # still refuses an overwrite, after main has finished updating.
            with self.assertRaisesRegex(sync.CommandError, "incoming.txt"):
                sync.sync_main(args)
            self.assertEqual(self.git(main_worktree, "rev-parse", "HEAD"), expected_head)
            self.assertEqual((main_worktree / "incoming.txt").read_bytes(), b"published\n")
            self.assertEqual((main_worktree / "visible.txt").read_bytes(), b"published too\n")
            self.assertEqual(self.git(ship_worktree, "rev-parse", "HEAD"), old_ship)
            self.assertEqual((ship_worktree / "incoming.txt").read_bytes(), b"local copy\n")
            (ship_worktree / "incoming.txt").rename(ship_worktree / "saved-local-copy.txt")

            for _ in range(2):
                result = sync.sync_main(args)
                self.assertEqual(result["head"], expected_head)
                self.assertEqual(result["aligned_branches"], ["ship"])
                self.assertEqual(diagnostic.read_bytes(), b"last test failure\n")
                self.assertEqual((ship_worktree / "saved-local-copy.txt").read_bytes(), b"local copy\n")
                for checkout, branch in ((main_worktree, "main"), (ship_worktree, "ship")):
                    self.assertEqual(self.git(checkout, "branch", "--show-current"), branch)
                    self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), expected_head)
                    self.assertEqual((checkout / "incoming.txt").read_bytes(), b"published\n")

            with (
                mock.patch.object(sync.git_branches, "_branch_head", side_effect=[expected_head, old_main]),
                mock.patch.object(sync.git_branches, "align_branch") as align,
                self.assertRaisesRegex(sync.SyncError, "moved during synchronization"),
            ):
                sync.sync_main(args)
            align.assert_not_called()
            (main_worktree / "incoming.txt").write_bytes(b"my edit\n")
            for staged in (False, True):
                if staged:
                    self.git(main_worktree, "add", "incoming.txt")
                with self.assertRaisesRegex(sync.SyncError, "changes to tracked files"):
                    sync.sync_main(args)
                self.assertEqual((main_worktree / "incoming.txt").read_bytes(), b"my edit\n")
            self.git(main_worktree, "commit", "-m", "local only")
            local_head = self.git(main_worktree, "rev-parse", "HEAD")
            with self.assertRaisesRegex(sync.SyncError, "Cannot fast-forward"):
                sync.sync_main(args)
            self.assertEqual(self.git(main_worktree, "rev-parse", "HEAD"), local_head)

    def test_sync_advances_unused_main_before_switching(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = pathlib.Path(temporary_directory)
            repo, remote = root / "repo", root / "remote.git"
            self.git(root, "init", "--bare", "-b", "main", str(remote))
            self.git(root, "init", "-b", "main", str(repo))
            self.git(repo, "config", "user.email", "test@example.invalid")
            self.git(repo, "config", "user.name", "Sync Test")
            self.git(repo, "commit", "--allow-empty", "-m", "base")
            self.git(repo, "remote", "add", "origin", str(remote))
            self.git(repo, "branch", "ship")
            self.git(repo, "switch", "-c", "publisher")
            incoming = repo / "incoming.txt"
            incoming.write_bytes(b"published\n")
            ignored = repo / "incoming[1].txt"
            ignored.write_bytes(b"published settings\n")
            nested = repo / "folder" / "nested.txt"
            nested.parent.mkdir()
            nested.write_bytes(b"published nested file\n")
            self.git(repo, "add", ".")
            self.git(repo, "commit", "-m", "published change")
            self.git(repo, "push", "origin", "HEAD:main")
            target = self.git(repo, "rev-parse", "HEAD")
            self.git(repo, "switch", "ship")
            incoming.write_bytes(b"untracked local copy\n")
            nested.parent.write_bytes(b"local file in the way\n")
            (repo / ".git" / "info" / "exclude").write_bytes(b"/incoming*.txt\n!/incoming.txt\n")
            ignored.write_bytes(b"ignored local copy\n")
            unrelated = repo / "incoming1.txt"
            unrelated.write_bytes(b"keep me\n")

            args = argparse.Namespace(
                repo_root=repo, main_branch="main", remote_name="origin",
                align_branch=["ship"], confirm_previous_commands_stopped=True,
            )
            old_ship = self.git(repo, "rev-parse", "ship")
            # Git cannot switch while the index is locked. Retry after the
            # interruption must use the already advanced main and finish normally.
            index_lock = repo / ".git" / "index.lock"
            index_lock.touch()
            with self.assertRaisesRegex(sync.CommandError, "index.lock"):
                sync.sync_main(args)
            self.assertEqual(self.git(repo, "branch", "--show-current"), "ship")
            self.assertEqual(self.git(repo, "rev-parse", "main"), target)
            self.assertEqual(unrelated.read_bytes(), b"keep me\n")
            index_lock.unlink()
            with (
                mock.patch.object(sync.git_branches, "align_branch", side_effect=InterruptedError("after switch")),
                self.assertRaises(InterruptedError),
            ):
                sync.sync_main(args)
            self.assertEqual(self.git(repo, "branch", "--show-current"), "main")
            self.assertEqual(self.git(repo, "rev-parse", "ship"), old_ship)
            self.assertEqual(incoming.read_bytes(), b"published\n")
            self.assertEqual(ignored.read_bytes(), b"published settings\n")
            self.assertEqual(nested.read_bytes(), b"published nested file\n")
            for _ in range(2):
                self.assertEqual(sync.sync_main(args)["head"], target)
                self.assertEqual(self.git(repo, "branch", "--show-current"), "main")
                self.assertEqual(self.git(repo, "rev-parse", "ship"), target)
                self.assertEqual(incoming.read_bytes(), b"published\n")
                self.assertEqual(unrelated.read_bytes(), b"keep me\n")

            self.git(repo, "commit", "--allow-empty", "-m", "local only")
            local_head = self.git(repo, "rev-parse", "HEAD")
            self.git(repo, "switch", "ship")
            with self.assertRaisesRegex(sync.CommandError, "rejected"):
                sync.sync_main(args)
            self.assertEqual(self.git(repo, "rev-parse", "main"), local_head)
            self.assertEqual(self.git(repo, "branch", "--show-current"), "ship")
            self.git(repo, "branch", "-m", "main", "saved-local-main")
            self.assertEqual(sync.sync_main(args)["head"], target)
            self.assertEqual(self.git(repo, "rev-parse", "--abbrev-ref", "main@{upstream}"), "origin/main")

    def test_dirty_separate_main_worktree_blocks_before_fetch(self) -> None:
        self.assert_dirty_worktree_blocks(
            branch_owners={"main": "main"},
            align_branch=[],
            dirty_owner="main",
        )

    def test_dirty_separate_align_worktree_blocks_before_fetch(self) -> None:
        self.assert_dirty_worktree_blocks(
            branch_owners={
                "main": "caller",
                "release/local": "release",
            },
            align_branch=["release/local"],
            dirty_owner="release",
        )

    def test_duplicate_branch_worktree_ownership_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = pathlib.Path(temporary_directory)
            first = root / "first"
            second = root / "second"
            first.mkdir()
            second.mkdir()
            porcelain = (
                f"worktree {first}\0branch refs/heads/main\0\0"
                f"worktree {second}\0branch refs/heads/main\0\0"
            )
            with (
                mock.patch.object(sync.git_branches, "require_output", return_value=porcelain),
                self.assertRaisesRegex(
                    sync.SyncError,
                    "checked out in multiple worktrees",
                ),
            ):
                sync.git_branches._branch_worktrees(first)

    def test_unrelated_stale_worktree_does_not_block_sync(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            main_worktree = pathlib.Path(temporary_directory)
            stale_worktree = main_worktree / "missing"
            head = "a" * 40
            porcelain = (
                f"worktree {stale_worktree}\0branch refs/heads/unrelated\0\0"
                f"worktree {main_worktree}\0branch refs/heads/main\0\0"
            )

            def command_output(command: list[str], *, cwd: pathlib.Path) -> str:
                if command[-2:] == ["branch", "--show-current"]:
                    return "main"
                if command[-4:] == ["worktree", "list", "--porcelain", "-z"]:
                    return porcelain
                if command[-3:] == ["status", "--porcelain", "--untracked-files=no"]:
                    return ""
                raise AssertionError(command)

            with (
                mock.patch.object(
                    sync,
                    "require_output",
                    side_effect=command_output,
                ),
                mock.patch.object(sync.git_branches, "require_output", side_effect=command_output),
                mock.patch.object(sync, "require_success") as run,
                mock.patch.object(sync.git_branches, "require_success", new=run),
                mock.patch.object(sync.git_branches, "_selected_worktree", return_value=None),
                mock.patch.object(sync.git_branches, "_branch_head", return_value=head),
                mock.patch.object(sync.git_branches, "_local_branch_head", return_value=head),
                mock.patch.object(sync, "release_write_context", return_value=nullcontext()),
            ):
                result = sync.sync_main(
                    argparse.Namespace(
                        repo_root=main_worktree,
                        main_branch="main",
                        remote_name="origin",
                        align_branch=[],
                    )
                )

            self.assertEqual(result["head"], head)
            run.assert_called_once_with(
                sync._git(main_worktree, "fetch", "--prune", "origin"), cwd=main_worktree,
            )

    def test_stale_selected_main_worktree_blocks_before_fetch(self) -> None:
        self.assert_stale_worktree_blocks(
            branch_owners={"main": "missing"},
            align_branch=[],
            stale_owner="missing",
        )

    def test_stale_selected_align_worktree_blocks_before_fetch(self) -> None:
        self.assert_stale_worktree_blocks(
            branch_owners={
                "main": "caller",
                "release/local": "missing",
            },
            align_branch=["release/local"],
            stale_owner="missing",
        )


class ShipTests(unittest.TestCase):
    commit = "a" * 40

    def setUp(self) -> None:
        actions_status = mock.patch.object(
            ship.actions_availability,
            "confirmed_actions_outage",
            return_value=None,
        )
        actions_status.start()
        self.addCleanup(actions_status.stop)

    def git(self, repo_root: pathlib.Path, *arguments: str) -> str:
        completed = subprocess.run(
            ["git", "-C", str(repo_root), *arguments],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return completed.stdout.strip()

    def args(self, repo_root: pathlib.Path) -> argparse.Namespace:
        # The public Ship operation uses its real native release lock.
        if not (repo_root / ".git").exists():
            self.git(repo_root, "init", "-b", "release/local")
            self.git(repo_root, "config", "user.email", "test@example.invalid")
            self.git(repo_root, "config", "user.name", "Ship Test")
            self.git(repo_root, "commit", "--allow-empty", "-m", "base")
        return argparse.Namespace(
            repo_root=repo_root,
            repo="owner/repo",
            head_branch="release/local",
            base_branch="main",
            remote_name="origin",
            commit=None,
            title=None,
            body=None,
            merge_method="merge",
            delete_branch=False,
            reusable_head=True,
            ci_wait_seconds=30,
            review_wait_seconds=30,
            interval_seconds=0,
        )

    def selected_worktree_repository(
        self,
        temporary_directory: str,
    ) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path, str]:
        root = pathlib.Path(temporary_directory)
        repo_root = root / "project"
        repo_root.mkdir()
        self.git(repo_root, "init")
        self.git(repo_root, "config", "user.email", "test@example.invalid")
        self.git(repo_root, "config", "user.name", "Test Agent")
        (repo_root / "tracked.txt").write_text(
            "base\n",
            encoding="utf-8",
            newline="\n",
        )
        self.git(repo_root, "add", "tracked.txt")
        self.git(repo_root, "commit", "-m", "base")
        self.git(repo_root, "branch", "-M", "main")
        self.git(repo_root, "branch", "selected")
        self.git(repo_root, "branch", "unrelated")

        selected_worktree = root / "selected"
        unrelated_worktree = root / "unrelated"
        self.git(
            repo_root,
            "worktree",
            "add",
            str(selected_worktree),
            "selected",
        )
        self.git(
            repo_root,
            "worktree",
            "add",
            str(unrelated_worktree),
            "unrelated",
        )
        (selected_worktree / "tracked.txt").write_text(
            "base\nselected\n",
            encoding="utf-8",
            newline="\n",
        )
        self.git(selected_worktree, "add", "tracked.txt")
        self.git(selected_worktree, "commit", "-m", "selected")
        target_commit = self.git(selected_worktree, "rev-parse", "HEAD")
        self.git(repo_root, "branch", "release/local", target_commit)
        return (
            repo_root,
            selected_worktree,
            unrelated_worktree,
            target_commit,
        )


    def pending_scope(self, target_commit: str) -> dict[str, object]:
        return {
            "version": preserve_check_references.PENDING_WORK_SCOPE_VERSION,
            "target_branch": "release/local",
            "target_commit": target_commit,
            "sources": [
                {
                    "branch": "selected",
                    "commit": target_commit,
                    "state": "retained",
                }
            ],
        }

    def test_pending_work_finds_dirty_selected_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            (
                repo_root,
                selected_worktree,
                _,
                target_commit,
            ) = self.selected_worktree_repository(temporary_directory)
            (selected_worktree / "tracked.txt").write_text(
                "base\nselected\ndirty\n",
                encoding="utf-8",
                newline="\n",
            )

            findings = ship._pending_work_findings(
                repo_root,
                self.pending_scope(target_commit),
            )

        self.assertEqual(
            [finding["kind"] for finding in findings],
            ["dirty_worktree"],
        )
        self.assertEqual(findings[0]["subject"], "selected")

    def test_pending_work_finds_unmerged_selected_commits(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            (
                repo_root,
                selected_worktree,
                _,
                target_commit,
            ) = self.selected_worktree_repository(temporary_directory)
            (selected_worktree / "tracked.txt").write_text(
                "base\nselected\nlater\n",
                encoding="utf-8",
                newline="\n",
            )
            self.git(selected_worktree, "add", "tracked.txt")
            self.git(selected_worktree, "commit", "-m", "later")

            findings = ship._pending_work_findings(
                repo_root,
                self.pending_scope(target_commit),
            )

        self.assertEqual(
            [finding["kind"] for finding in findings],
            ["unmerged_branch_commits"],
        )
        self.assertEqual(findings[0]["detail"], "1 commit not in target commit")

    def test_pending_work_ignores_unrelated_dirty_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            (
                repo_root,
                _,
                unrelated_worktree,
                target_commit,
            ) = self.selected_worktree_repository(temporary_directory)
            (unrelated_worktree / "tracked.txt").write_text(
                "base\nunrelated dirty\n",
                encoding="utf-8",
                newline="\n",
            )

            findings = ship._pending_work_findings(
                repo_root,
                self.pending_scope(target_commit),
            )

        self.assertEqual(findings, [])

    def test_pr_creation_runs_without_promotion_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            repo = pathlib.Path(temporary_directory)
            args = self.args(repo)
            with (
                mock.patch.object(ship.wait_pr_checks, "resolve_repository_name", return_value="owner/repo"),
                mock.patch.object(ship.ensure_pr, "ensure_pr", side_effect=ValueError("reached PR creation")) as ensure,
                mock.patch.object(ship, "_fresh_remote_base_head", return_value=self.commit),
                mock.patch.object(ship.git_branches, "_is_ancestor", return_value=False),
                self.assertRaisesRegex(ValueError, "reached PR creation"),
            ):
                ship.ship(args)
            ensure.assert_called_once()

    def test_ship_cli_accepts_the_release_branch_alone(self) -> None:
        self.assertEqual(ship_pull_request.build_parser().parse_args(
            ["--head-branch", "release/local"]).head_branch, "release/local")

    def test_promotion_scope_returns_recorded_branch_tips(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            repo_root = pathlib.Path(temporary_directory)
            scope_path = repo_root / "scope.json"
            scope_path.write_text(
                json.dumps(
                    {
                        "version": preserve_check_references.PENDING_WORK_SCOPE_VERSION,
                        "target_branch": "release/local",
                        "target_commit": self.commit,
                        "sources": [
                            {
                                "branch": "zeta",
                                "commit": "B" * 40,
                                "state": "retained",
                            },
                            {
                                "branch": "alpha",
                                "commit": "C" * 40,
                                "state": "deleting",
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )
            scope = preserve_check_references.parse_promotion_scope(
                json.loads(scope_path.read_text()), repo_root, "release/local", self.commit, ship.ShipError,
            )

        self.assertEqual(
            scope["sources"],
            [
                {
                    "branch": "alpha",
                    "commit": "c" * 40,
                    "state": "deleting",
                },
                {
                    "branch": "zeta",
                    "commit": "b" * 40,
                    "state": "retained",
                },
            ],
        )


    def test_ship_cli_reports_the_merged_commit(self) -> None:
        merged = {"status": "shipped", "commit": self.commit}
        with (
            mock.patch.object(ship, "ship", return_value=merged),
            mock.patch("builtins.print") as output,
        ):
            exit_code = ship_pull_request.main(["--head-branch", "release/local"])

        self.assertEqual(exit_code, 0)
        self.assertEqual(json.loads(output.call_args.args[0]), merged)

    def test_passing_mergeability_is_not_treated_as_pending(self) -> None:
        findings = [
            ship.readiness.Finding(
                level="PASS",
                check="pr.mergeable",
                message="PR is mergeable.",
                actual="MERGEABLE",
            )
        ]
        with mock.patch.object(
            ship.readiness,
            "validate_readiness",
            return_value=({"head_oid": self.commit, "number": 17}, findings),
        ) as validate:
            result = ship.wait_pr_checks.wait_for_ci_gate(
                "17",
                pathlib.Path.cwd(),
                self.commit,
                wait_seconds=0,
                interval_seconds=0,
            )

        self.assertEqual(result["pending"], 0)
        validate.assert_called_once()
        self.assertTrue(
            validate.call_args.kwargs["allow_admin_review_bypass"]
        )

    def test_no_attached_checks_are_advisory(self) -> None:
        findings: list[ship.readiness.Finding] = []
        ship.readiness.status_rollup_findings(
            {"statusCheckRollup": []},
            findings,
        )
        with mock.patch.object(
            ship.readiness,
            "validate_readiness",
            return_value=(
                {"head_oid": self.commit, "number": 17},
                findings,
            ),
        ) as validate:
            result = ship.wait_pr_checks.wait_for_ci_gate(
                "17",
                pathlib.Path.cwd(),
                self.commit,
                wait_seconds=0,
                interval_seconds=0,
            )

        self.assertFalse(ship.wait_pr_checks._transient_readiness(findings[0]))
        self.assertEqual(result["pending"], 0)
        validate.assert_called_once()

    def test_attached_pending_checks_remain_transient(self) -> None:
        findings: list[ship.readiness.Finding] = []
        ship.readiness.status_rollup_findings(
            {
                "statusCheckRollup": [
                    {
                        "name": "CI",
                        "status": "IN_PROGRESS",
                        "conclusion": None,
                    }
                ]
            },
            findings,
        )

        self.assertTrue(ship.wait_pr_checks._transient_readiness(findings[0]))

        opaque = ship.readiness.Finding(
            level="ERROR",
            check="pr.status_checks",
            message="Status-check entry has unknown state.",
            actual="CI",
        )
        passing = ship.readiness.Finding(
            level="PASS",
            check="pr.status_checks",
            message="All visible status checks are passing.",
            actual=["CI"],
        )
        summary = {"head_oid": self.commit, "number": 17}
        self.assertTrue(ship.wait_pr_checks._transient_readiness(opaque))
        with mock.patch.object(
            ship.readiness,
            "validate_readiness",
            side_effect=[(summary, [opaque]), (summary, [passing])],
        ) as validate:
            result = ship.wait_pr_checks.wait_for_ci_gate(
                "17",
                pathlib.Path.cwd(),
                self.commit,
                wait_seconds=0,
                interval_seconds=0,
            )

        self.assertEqual(result["pending"], 0)
        self.assertEqual(validate.call_count, 2)

        with (
            mock.patch.object(
                ship.readiness,
                "validate_readiness",
                side_effect=[(summary, [opaque]), (summary, [opaque])],
            ) as validate,
            mock.patch.object(ship.wait_pr_checks, "_check_uncertainty_detail", return_value={}),
            self.assertRaisesRegex(
                ship.wait_pr_checks.ShipBlocked,
                "status-check state remained unclassifiable after 0 seconds",
            ) as blocked,
        ):
            ship.wait_pr_checks.wait_for_ci_gate(
                "17",
                pathlib.Path.cwd(),
                self.commit,
                repository="owner/repo",
                wait_seconds=0,
                interval_seconds=0,
            )

        self.assertEqual(validate.call_count, 2)
        self.assertEqual(blocked.exception.payload["blocker"]["kind"], "ci_ambiguous")
        self.assertEqual(blocked.exception.payload["blocker"]["grace_seconds"], 0)

        failed = ship.readiness.Finding(
            level="ERROR",
            check="pr.status_checks",
            message="One or more status checks are failing.",
            actual=["CI"],
        )
        surfaced = ship.wait_pr_checks.ShipBlocked("surfaced check failure", {})
        with (
            mock.patch.object(
                ship.readiness,
                "validate_readiness",
                side_effect=[
                    (summary, [opaque]),
                    (summary, [opaque]),
                    (summary, [failed]),
                ],
            ) as validate,
            mock.patch.object(ship.wait_pr_checks, "_ci_blocker", return_value=surfaced),
            self.assertRaisesRegex(ship.wait_pr_checks.ShipBlocked, "surfaced check failure"),
        ):
            ship.wait_pr_checks.wait_for_ci_gate(
                "17",
                pathlib.Path.cwd(),
                self.commit,
                repository="owner/repo",
                wait_seconds=30,
                interval_seconds=0,
            )

        self.assertEqual(validate.call_count, 3)

    def test_admin_review_bypass_is_not_treated_as_pending(self) -> None:
        bypassed = ship.readiness.Finding(
            level="WARN",
            check="pr.review_decision",
            message="Required review is bypassable.",
            actual="REVIEW_REQUIRED",
        )
        blocking = ship.readiness.Finding(
            level="ERROR",
            check="pr.review_decision",
            message="PR still requires review.",
            actual="REVIEW_REQUIRED",
        )

        self.assertFalse(ship.wait_pr_checks._transient_readiness(bypassed))
        self.assertTrue(ship.wait_pr_checks._transient_readiness(blocking))
        with mock.patch.object(
            ship.readiness,
            "validate_readiness",
            return_value=(
                {"head_oid": self.commit, "number": 17},
                [bypassed],
            ),
        ):
            result = ship.wait_pr_checks.wait_for_ci_gate(
                "17",
                pathlib.Path.cwd(),
                self.commit,
                wait_seconds=0,
                interval_seconds=0,
            )

        self.assertTrue(result["review_authorization_required"])

    def test_codex_review_window_starts_with_the_current_invocation(self) -> None:
        created_at = "2000-01-01T00:00:00Z"
        pr_data = {
            "number": 17,
            "url": "https://example.test/pr/17",
            "createdAt": created_at,
            "headRefOid": self.commit,
            "reviewThreads": [],
        }
        with mock.patch.object(
            ship.codex_review, "fetch_pr", return_value=pr_data
        ) as fetch:
            result = ship.codex_review.wait_for_codex_threads(
                "17",
                "owner/repo",
                wait_seconds=0,
                interval_seconds=0,
                authors=ship.codex_review.DEFAULT_CODEX_AUTHORS,
                cwd=pathlib.Path.cwd(),
            )

        self.assertGreater(
            ship.codex_review.parse_utc(result["deadline"]),
            ship.codex_review.parse_utc(created_at),
        )
        fetch.assert_called_once()

    def test_parallel_gates_start_together(self) -> None:
        barrier = threading.Barrier(2)

        def ci_gate(*args, **kwargs):
            barrier.wait(timeout=2)
            return {
                "head_oid": self.commit,
                "review_authorization_required": False,
            }

        def review_gate(*args, **kwargs):
            barrier.wait(timeout=2)
            return {
                "head_oid": self.commit,
                "active_codex_thread_count": 0,
            }

        args = self.args(pathlib.Path.cwd())
        with (
            mock.patch.object(ship.wait_pr_checks, "wait_for_ci_gate", side_effect=ci_gate),
            mock.patch.object(
                ship.codex_review,
                "wait_for_codex_threads",
                side_effect=review_gate,
            ),
        ):
            result = ship.run_parallel_gates(
                args,
                "17",
                "owner/repo",
                self.commit,
                ci_wait_seconds=0,
                review_wait_seconds=0,
            )

        self.assertEqual(result["ci"]["head_oid"], self.commit)
        self.assertEqual(result["codex"]["active_threads"], 0)
        self.assertEqual(result["disposition"], "passed")

    def test_parallel_gates_authorize_integrated_admin_merge(self) -> None:
        args = self.args(pathlib.Path.cwd())
        with (
            mock.patch.object(
                ship.wait_pr_checks,
                "wait_for_ci_gate",
                return_value={
                    "base": "main",
                    "head_oid": self.commit,
                    "review_authorization_required": True,
                },
            ),
            mock.patch.object(
                ship.codex_review,
                "wait_for_codex_threads",
                return_value={
                    "head_oid": self.commit,
                    "active_codex_thread_count": 0,
                    "unresolved_review_thread_count": 0,
                },
            ),
        ):
            result = ship.run_parallel_gates(
                args,
                "17",
                "owner/repo",
                self.commit,
                ci_wait_seconds=0,
                review_wait_seconds=0,
            )

        self.assertEqual(result["disposition"], "admin_authorized")
        self.assertFalse(result["authorization_required"])

    def test_parallel_gates_preflight_required_unresolved_threads(self) -> None:
        args = self.args(pathlib.Path.cwd())
        preflight = {
            "head_oid": self.commit,
            "active_codex_thread_count": 0,
            "active_codex_threads": [],
            "unresolved_review_thread_count": 2,
            "unresolved_review_threads": [
                {"id": "PRRT_old_1", "is_outdated": True},
                {"id": "PRRT_old_2", "is_outdated": True},
            ],
        }
        with (
            mock.patch.object(
                ship.codex_review,
                "wait_for_codex_threads",
                return_value=preflight,
            ) as review_wait,
            mock.patch.object(ship.wait_pr_checks, "wait_for_ci_gate") as ci_wait,
            mock.patch.object(
                ship.readiness,
                "review_thread_resolution_required",
                return_value=True,
            ) as resolution_required,self.assertRaisesRegex(
            ship.ShipError,
            "PRRT_old_1, PRRT_old_2",
        )
        ):
            ship.run_parallel_gates(
                args,
                "17",
                "owner/repo",
                self.commit,
                ci_wait_seconds=30,
                review_wait_seconds=30,
            )

        review_wait.assert_called_once()
        self.assertEqual(review_wait.call_args.kwargs["wait_seconds"], 0)
        resolution_required.assert_called_once_with("main", args.repo_root)
        ci_wait.assert_not_called()

    def test_parallel_gates_enforce_required_thread_resolution(self) -> None:
        args = self.args(pathlib.Path.cwd())
        with (
            mock.patch.object(
                ship.wait_pr_checks,
                "wait_for_ci_gate",
                return_value={
                    "base": "main",
                    "head_oid": self.commit,
                    "review_authorization_required": False,
                },
            ),
            mock.patch.object(
                ship.codex_review,
                "wait_for_codex_threads",
                return_value={
                    "head_oid": self.commit,
                    "active_codex_thread_count": 0,
                    "unresolved_review_thread_count": 2,
                },
            ),
            mock.patch.object(
                ship.readiness,
                "review_thread_resolution_required",
                return_value=True,
            ) as resolution_required,self.assertRaisesRegex(
            ship.ShipError,
            "require resolution of 2 unresolved review thread",
        )
        ):
            ship.run_parallel_gates(
                args,
                "17",
                "owner/repo",
                self.commit,
                ci_wait_seconds=0,
                review_wait_seconds=0,
            )

        resolution_required.assert_called_once_with("main", args.repo_root)


    def test_ship_required_review_admin_merges_without_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            repo = pathlib.Path(temporary_directory)
            args = self.args(repo)
            args.reusable_head = False
            head = self.git(repo, "rev-parse", "HEAD")
            answered = {"disposition": "admin_authorized", "ci": {"head_oid": head, "base": "main"}}
            with (
                mock.patch.object(ship.wait_pr_checks, "resolve_repository_name", return_value="owner/repo"),
                mock.patch.object(ship, "_fresh_remote_base_head", return_value=head),
                mock.patch.object(ship.git_branches, "_is_ancestor", return_value=False),
                mock.patch.object(ship.ensure_pr, "ensure_pr", return_value={"pr": 17, "url": "https://example.test/pr/17"}),
                mock.patch.object(ship, "_live_pr", return_value={"state": "OPEN", "headRefOid": head}),
                mock.patch.object(ship, "run_parallel_gates", side_effect=[answered, answered]) as gates,
                mock.patch.object(ship.merge, "merge_verified_pr", return_value={"status": "merged", "merge_commit": head}) as merge_pr,
                mock.patch.object(ship.sync, "sync_main", return_value={"head": head}) as sync_main,
            ):
                result = ship.ship(args)
                self.assertEqual(result["status"], "shipped")
                self.assertEqual(gates.call_count, 2)
                self.assertTrue(merge_pr.call_args.args[0].admin)
                self.assertEqual(merge_pr.call_args.kwargs["expected_head"], head)
                sync_main.assert_called_once()


    def test_ship_stops_before_merge_on_failed_checks(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            repo = pathlib.Path(temporary_directory)
            args = self.args(repo)
            args.reusable_head = False
            head = self.git(repo, "rev-parse", "HEAD")
            with (
                mock.patch.object(ship.wait_pr_checks, "resolve_repository_name", return_value="owner/repo"),
                mock.patch.object(ship, "_fresh_remote_base_head", return_value=head),
                mock.patch.object(ship.git_branches, "_is_ancestor", return_value=False),
                mock.patch.object(ship.ensure_pr, "ensure_pr", return_value={"pr": 17, "url": "https://example.test/pr/17"}),
                mock.patch.object(ship, "_live_pr", return_value={"state": "OPEN", "headRefOid": head}),
                mock.patch.object(ship, "run_parallel_gates", side_effect=[ship.ShipError("failed check")]),
                mock.patch.object(ship.merge, "merge_verified_pr", return_value={"status": "merged", "merge_commit": head}) as merge_pr,
                mock.patch.object(ship.sync, "sync_main", return_value={"head": head}) as sync_main,
            ):
                with self.assertRaisesRegex(ship.ShipError, "failed check"):
                    ship.ship(args)
                merge_pr.assert_not_called()
                sync_main.assert_not_called()

    def test_ship_stops_when_final_gate_reread_finds_pending_checks(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            repo = pathlib.Path(temporary_directory)
            args = self.args(repo)
            args.reusable_head = False
            head = self.git(repo, "rev-parse", "HEAD")
            answered = {"disposition": "admin_authorized", "ci": {"head_oid": head, "base": "main"}}
            with (
                mock.patch.object(ship.wait_pr_checks, "resolve_repository_name", return_value="owner/repo"),
                mock.patch.object(ship, "_fresh_remote_base_head", return_value=head),
                mock.patch.object(ship.git_branches, "_is_ancestor", return_value=False),
                mock.patch.object(ship.ensure_pr, "ensure_pr", return_value={"pr": 17, "url": "https://example.test/pr/17"}),
                mock.patch.object(ship, "_live_pr", return_value={"state": "OPEN", "headRefOid": head}),
                mock.patch.object(ship, "run_parallel_gates", side_effect=[answered, ship.ShipError("failed check")]) as gates,
                mock.patch.object(ship.merge, "merge_verified_pr", return_value={"status": "merged", "merge_commit": head}) as merge_pr,
                mock.patch.object(ship.sync, "sync_main", return_value={"head": head}) as sync_main,
            ):
                with self.assertRaisesRegex(ship.ShipError, "failed check"):
                    ship.ship(args)
                args.prepared_remote_heads = {args.head_branch: head, args.base_branch: head}
                gates.side_effect = [answered, ship.ShipError("review head changed")]
                with mock.patch.object(ship.git_branches, "remote_branch_head", return_value="c" * 40):
                    moved = ship.ship(args)
                self.assertEqual((moved["status"], moved["branch"]), ("release_preparation_required", args.head_branch))
                merge_pr.assert_not_called()
                sync_main.assert_not_called()

    def test_ship_finds_merged_pr_by_source_or_merge_commit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            repo = pathlib.Path(temporary_directory)
            args = self.args(repo)
            head = self.git(repo, "rev-parse", "HEAD")
            record = {"number": 17, "url": "https://example.test/pr/17", "state": "MERGED",
                      "mergeCommit": {"oid": "b" * 40}, "headRefOid": head, "headRefName": "release/local",
                      "baseRefName": "main", "headRepository": {"nameWithOwner": "Owner/Repo"},
                      "repository": {"nameWithOwner": "owner/repo"}}
            excluded = [{**record, **item} for item in (
                {"headRepository": {"nameWithOwner": "fork/repo"}}, {"headRepository": None},
                {"repository": {"nameWithOwner": "other/repo"}}, {"state": "OPEN"},
                {"headRefName": "task"}, {"baseRefName": "other"},
            )]
            pages = [mock.Mock(ok=True, data={"data": {"repository": {"object": {"associatedPullRequests": page}}}})
                     for page in ({"nodes": excluded, "pageInfo": {"hasNextPage": True, "endCursor": "next"}},
                                  {"nodes": [record], "pageInfo": {"hasNextPage": False, "endCursor": None}})]
            for selected, expected in ((head, record), ("b" * 40, record), ("f" * 40, None)):
                with mock.patch.object(ship, "run_gh_graphql", side_effect=pages) as lookup:
                    self.assertEqual(ship._find_merged_pull_request(args, repo, "owner/repo", selected), expected)
                    self.assertEqual([item.args[1]["cursor"] for item in lookup.call_args_list], [None, "next"])

            page = pages[-1].data["data"]["repository"]["object"]["associatedPullRequests"]
            with mock.patch.object(ship, "run_gh_graphql", return_value=pages[-1]):
                page["nodes"] = [record, {**record, "number": 18}]
                with self.assertRaisesRegex(ship.ShipError, "Multiple merged pull requests"):
                    ship._find_merged_pull_request(args, repo, "owner/repo", head)
                page["nodes"] = [{**record, "mergeCommit": None}]
                with self.assertRaisesRegex(ship.ShipError, "merge commit for owner/repo PR #17"):
                    ship._find_merged_pull_request(args, repo, "owner/repo", head)
                page.update(nodes=[], pageInfo={"hasNextPage": True, "endCursor": "stuck"})
                with self.assertRaisesRegex(ship.ShipError, "new cursor"):
                    ship._find_merged_pull_request(args, repo, "owner/repo", head)

    def test_ship_retries_local_sync_without_repeating_remote_merge(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            repo = pathlib.Path(temporary_directory)
            args = self.args(repo)
            args.reusable_head = False
            head = self.git(repo, "rev-parse", "HEAD")
            answered = {"disposition": "admin_authorized", "ci": {"head_oid": head, "base": "main"}}
            accepted = {"number": 17, "url": "https://example.test/pr/17", "mergeCommit": {"oid": head}, "headRefOid": head}
            with (
                mock.patch.object(ship.wait_pr_checks, "resolve_repository_name", return_value="owner/repo"),
                mock.patch.object(ship, "_fresh_remote_base_head", return_value=head),
                mock.patch.object(ship.git_branches, "_is_ancestor", return_value=True),
                mock.patch.object(ship, "_find_merged_pull_request", return_value=accepted),
                mock.patch.object(ship.ensure_pr, "ensure_pr", return_value={"pr": 17, "url": accepted["url"]}) as publish,
                mock.patch.object(ship, "_live_pr", return_value={"state": "OPEN", "headRefOid": head}),
                mock.patch.object(ship, "run_parallel_gates", side_effect=[answered, answered]) as gates,
                mock.patch.object(ship.merge, "merge_verified_pr", return_value={"status": "merged", "merge_commit": head}) as merge_pr,
                mock.patch.object(ship.sync, "sync_main", return_value={"head": head}) as sync_main,
            ):
                for _ in range(2):
                    result = ship.ship(args)
                    self.assertEqual((result["status"], result["pr"]), ("already_shipped", 17))
                publish.assert_not_called()
                gates.assert_not_called()
                merge_pr.assert_not_called()
                self.assertEqual(sync_main.call_count, 2)

    def test_reusable_branch_restoration_preserves_new_work(self) -> None:
        with (
            mock.patch.object(ship, "require_output", return_value="b" * 40),
            mock.patch.object(ship.git_branches, "remote_branch_head", return_value=None),
            mock.patch.object(ship, "require_success") as push,
        ):
            result = ship.restore_reusable_branch(
                pathlib.Path.cwd(),
                remote_name="origin",
                branch="release/local",
                shipped_commit=self.commit,
                synchronized_head="b" * 40,
            )

        self.assertEqual(result["status"], "restored")
        self.assertIn("release/local:release/local", push.call_args.args[0])

        with (
            mock.patch.object(ship, "require_output", return_value="b" * 40),
            mock.patch.object(ship.git_branches, "remote_branch_head", return_value="c" * 40),
            mock.patch.object(ship, "require_success") as push,
            self.assertRaisesRegex(ship.ShipError, "refusing to overwrite"),
        ):
            ship.restore_reusable_branch(
                pathlib.Path.cwd(), remote_name="origin", branch="release/local",
                shipped_commit="b" * 40, synchronized_head="b" * 40, merged_pr_head="a" * 40,
            )
        push.assert_not_called()

    def test_merge_uses_exact_head_precondition(self) -> None:
        args = argparse.Namespace(
            repo_root=pathlib.Path.cwd(),
            repo="owner/repo",
            pr="17",
            merge_method="merge",
            admin=False,
            auto=False,
            delete_branch=False,
        )
        response = {
            "number": 17,
            "url": "https://example.test/pr/17",
            "state": "MERGED",
            "headRefOid": self.commit,
            "mergedAt": "2026-07-25T00:00:00Z",
            "mergeCommit": {"oid": "b" * 40},
        }
        with (
            mock.patch.object(merge, "require_success") as run_merge,
            mock.patch.object(
                merge, "require_output", return_value=json.dumps(response)
            ),
        ):
            result = merge.merge_verified_pr(args, expected_head=self.commit)

        command = run_merge.call_args.args[0]
        self.assertEqual(
            command[command.index("--match-head-commit") + 1], self.commit
        )
        self.assertNotIn("--admin", command)
        self.assertEqual(result["status"], "merged")



if __name__ == "__main__":
    unittest.main()
