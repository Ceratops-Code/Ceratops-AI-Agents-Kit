from __future__ import annotations

import importlib.util
import json
import pathlib
import runpy
import subprocess
import sys
from types import ModuleType, SimpleNamespace
from typing import Any, Self

import pytest

from tests.repository_lifecycle import test_shipping as shipping_cases
from tests.repository_lifecycle.support import (
    OPERATION_RUNNER,
    PROMOTE_REPOSITORY,
    SHIP_REPOSITORY,
    prepare_repository_lifecycle_repo,
)
from tests.support.repositories import run_git, write_sdlc_contract

SCRIPTS = (
    pathlib.Path(__file__).resolve().parents[2]
    / "skills"
    / "ceratops-repo-lifecycle"
    / "scripts"
)
THREAD = "019ffd18-edc9-7c81-9a2c-4e07af2b2ca3"


@pytest.mark.parametrize("platform", ["nt", "posix"])
def test_cleanup_record_selection_preserves_platform_path_identity(
    cleanup: ModuleType, monkeypatch: pytest.MonkeyPatch, platform: str,
) -> None:
    monkeypatch.setattr(cleanup, "os", SimpleNamespace(name=platform))
    selected = pathlib.PurePosixPath("/tasks/Foo")
    for _ in range(2):
        assert cleanup._record_selects_worktree({"candidate": {"path": "/tasks/Foo"}}, selected)
        assert cleanup._record_selects_worktree(
            {"candidate": {"path": "/tasks/foo"}}, selected,
        ) == (platform == "nt")
        assert not cleanup._record_selects_worktree({"candidate": {"path": "/tasks/other"}}, selected)
    assert cleanup._path_key("//?/C:\\tasks\\Foo") == (
        "c:/tasks/foo" if platform == "nt" else "//?/C:\\tasks\\Foo"
    )


@pytest.fixture
def cleanup(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(
        "shipped_cleanup_under_test", SCRIPTS / "retire_shipped_work.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def git(repo: pathlib.Path, *args: str) -> str:
    result = run_git(repo, *args)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.fixture
def repository(tmp_path: pathlib.Path) -> pathlib.Path:
    repo = tmp_path / "Repository"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "user.name", "Test Agent")
    (repo / ".git" / "info" / "exclude").write_text(".codex-thread\n", encoding="utf-8")
    (repo / "README.md").write_text("shipped\n", encoding="utf-8")
    git(repo, "add", "README.md")
    git(repo, "commit", "-m", "shipped base")
    remote = tmp_path / "upstream.git"
    git(repo, "init", "--bare", "-b", "main", str(remote))
    git(repo, "remote", "add", "origin", str(remote))
    git(repo, "push", "origin", "main")
    return repo


def task(
    repo: pathlib.Path, name: str = "candidate", *, detached: bool = False
) -> pathlib.Path:
    path = repo.parent / "worktrees" / repo.name / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if detached:
        git(repo, "worktree", "add", "--detach", str(path), "main")
    else:
        git(repo, "worktree", "add", "-b", f"codex/{name}", str(path), "main")
    return path


def current_results(worktree: pathlib.Path) -> pathlib.Path:
    storage = runpy.run_path(str(SCRIPTS.parents[1] / "sections/scripts/store_check_results.py"))
    store = storage["CurrentCheckResults"](worktree)
    store.put("pytest", "test_owner", {}, {"result_id": worktree.name})
    return store.path


def threads(
    cleanup: ModuleType, monkeypatch: pytest.MonkeyPatch, rows: list[tuple[Any, ...]]
) -> None:
    original: Any = cleanup.ThreadCatalog

    class Catalog(original):
        def __init__(self, codex_home: pathlib.Path | None = None) -> None:
            self.rows = rows

    monkeypatch.setattr(cleanup, "ThreadCatalog", Catalog)


@pytest.mark.parametrize("selected", [False, True])
@pytest.mark.parametrize(
    "condition,removed",
    [
        ("archived", True),
        ("missing", True),
        ("active", True),
        ("tracked-edit", False),
        ("untracked", False),
        ("unshipped", False),
        ("locked", False),
        ("protected", False),
        ("active-fork", True),
        ("old-repository-path", True),
    ],
)
def test_repository_wide_cleanup_conditions(
    cleanup: ModuleType,
    repository: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    condition: str,
    removed: bool,
    selected: bool,
) -> None:
    worktree = task(repository)
    temp_root = repository.parent / "tmp" / repository.name
    owned_temp = [temp_root / name for name in ("candidate", THREAD, THREAD + "-files")]
    other_temp = temp_root / "candidate-other"
    for directory in [*owned_temp, other_temp]:
        directory.mkdir(parents=True)
        (directory / "scratch.txt").write_text("scratch\n", encoding="utf-8")
    rows: list[tuple[Any, ...]] = []
    if condition != "missing":
        cwd = (
            str(worktree).replace("Repository", "Former-Repository")
            if condition == "old-repository-path"
            else str(worktree)
        )
        rows.append(
            (
                THREAD,
                cwd,
                int(condition not in {"active", "old-repository-path"}),
                "codex/candidate",
                "Candidate",
            )
        )
    if condition == "active-fork":
        rows.append(
            (
                "019ffd18-ffff-7c81-9a2c-4e07af2b2ca3",
                str(worktree),
                0,
                None,
                "Side chat",
            )
        )
    threads(cleanup, monkeypatch, rows)
    if condition == "tracked-edit":
        (worktree / "README.md").write_text("later work\n", encoding="utf-8")
    if condition == "untracked":
        (worktree / "later.txt").write_text("keep\n", encoding="utf-8")
    if condition == "unshipped":
        (worktree / "README.md").write_text("later commit\n", encoding="utf-8")
        git(worktree, "commit", "-am", "not shipped")
    if condition == "locked":
        git(repository, "worktree", "lock", str(worktree))
    options: dict[str, Any] = (
        {"protected_branches": ("codex/candidate",)} if condition == "protected" else {}
    )
    if selected:
        options["selected_worktree"] = worktree
    result = cleanup.retire_shipped_work(repository, "main", apply=True, **options)
    assert result["status"] == "completed"
    assert worktree.exists() is not removed
    assert worktree.parent.is_dir() is not removed
    assert worktree.parent.parent.is_dir()
    assert owned_temp[0].exists() is not removed
    for directory in owned_temp[1:]:
        assert directory.exists() is not (
            removed and condition in {"archived", "active", "active-fork"}
        )
    assert other_temp.is_dir()
    assert (
        run_git(
            repository, "show-ref", "--verify", "--quiet", "refs/heads/codex/candidate"
        ).returncode
        == 0
    ) is not removed
    assert repository.is_dir()
    assert git(repository, "branch", "--show-current") == "main"
    assert not (
        repository / ".git" / "ceratops" / "repository-lifecycle" / "shipped-cleanup"
    ).exists()
    repeated = cleanup.retire_shipped_work(repository, "main", apply=True, **options)
    assert repeated["status"] == "completed" and not repeated["removed"]


@pytest.mark.parametrize("parent_case", ["empty-project", "hidden-file", "different-name"])
def test_detached_worktree_and_unchecked_task_branch(
    cleanup: ModuleType,
    repository: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    parent_case: str,
) -> None:
    project_dir = repository.parent / "worktrees" / ("shared" if parent_case == "different-name" else repository.name)
    detached = project_dir / "detached"
    git(repository, "worktree", "add", "--detach", str(detached), "main")
    git(repository, "branch", "codex/no-checkout")
    git(repository, "config", "branch.codex/no-checkout.description", "completed task")
    git(repository, "branch", "permanent-bookmark")
    threads(cleanup, monkeypatch, [])
    preview = cleanup.retire_shipped_work(repository, "main", worktree_root=project_dir)
    assert preview["status"] == "planned"
    assert detached.exists()
    assert not (repository / ".git" / "codex").exists()
    if parent_case == "hidden-file":
        (project_dir / ".keep").write_bytes(b"owned by another task")
    result = cleanup.retire_shipped_work(repository, "main", apply=True, worktree_root=project_dir)
    assert len(result["removed"]) == 3
    assert not detached.exists()
    assert project_dir.exists() == (parent_case != "empty-project")
    assert project_dir.parent.is_dir()
    if parent_case == "hidden-file":
        assert (project_dir / ".keep").read_bytes() == b"owned by another task"
    assert (
        run_git(
            repository,
            "show-ref",
            "--verify",
            "--quiet",
            "refs/heads/codex/no-checkout",
        ).returncode
        == 1
    )
    assert (
        run_git(
            repository, "config", "--get", "branch.codex/no-checkout.description"
        ).returncode
        == 1
    )
    assert run_git(repository, "show-ref", "--verify", "--quiet", "refs/heads/permanent-bookmark").returncode == 1


@pytest.mark.parametrize("detached", [False, True])
def test_selected_worktree_cli_excludes_siblings_and_unchecked_branches(
    cleanup: ModuleType,
    repository: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    detached: bool,
) -> None:
    selected = task(repository, "selected", detached=detached)
    other = task(repository, "other")
    git(repository, "branch", "codex/no-checkout")
    threads(cleanup, monkeypatch, [])
    args = [
        "--repo-root",
        str(repository),
        "cleanup",
        "--shipped-ref",
        "main",
        "--worktree",
        str(selected),
    ]
    assert cleanup.main(args) == 0
    preview = json.loads(capsys.readouterr().out)
    assert [item["path"] for item in preview["candidates"]] == [str(selected)]
    assert selected.is_dir() and other.is_dir()
    assert cleanup.main([*args, "--apply"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "completed"
    assert [item["path"] for item in result["removed"]] == [str(selected)]
    assert not selected.exists() and other.is_dir()
    assert git(repository, "rev-parse", "codex/other")
    assert git(repository, "rev-parse", "codex/no-checkout")
    assert cleanup.main([*args, "--apply"]) == 0
    repeated = json.loads(capsys.readouterr().out)
    assert repeated["status"] == "completed" and repeated["removed"] == []


@pytest.mark.parametrize("location", ["primary", "root", "outside", "relative"])
def test_selected_worktree_rejects_paths_outside_its_exact_boundary(
    cleanup: ModuleType,
    repository: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    location: str,
) -> None:
    worktree = task(repository)
    threads(cleanup, monkeypatch, [])
    selected = {
        "primary": repository,
        "root": worktree.parent,
        "outside": repository.parent / "other" / "candidate",
        "relative": pathlib.Path("candidate"),
    }[location]
    with pytest.raises(cleanup.CleanupError, match="Selected worktree"):
        cleanup.retire_shipped_work(
            repository, "main", apply=True, selected_worktree=selected
        )
    assert worktree.is_dir() and git(repository, "rev-parse", "codex/candidate")
    assert not (repository / ".git" / "codex").exists()


@pytest.mark.parametrize("case_distinct", [False, True])
def test_selected_worktree_preserves_unrelated_unfinished_removal(
    cleanup: ModuleType,
    repository: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    case_distinct: bool,
) -> None:
    if case_distinct and sys.platform == "win32":
        pytest.skip("Case-distinct sibling directories require a case-sensitive filesystem")
    other = task(repository, "Foo" if case_distinct else "other")
    threads(cleanup, monkeypatch, [])
    original = cleanup._remove_branch

    def interrupt(*args: Any) -> None:
        raise cleanup.CleanupError("other target interrupted before ref deletion")

    monkeypatch.setattr(cleanup, "_remove_branch", interrupt)
    first = cleanup.retire_shipped_work(
        repository, "main", apply=True, selected_worktree=other
    )
    assert first["status"] == "blocked" and not other.exists()
    monkeypatch.setattr(cleanup, "_remove_branch", original)
    records = repository / ".git" / "ceratops" / "repository-lifecycle" / "shipped-cleanup"
    record = next(records.glob("*.json"))
    before = record.read_bytes()
    orphan = records / ("a" * 64 + ".tmp")
    orphan.write_text("other target's atomic scratch", encoding="utf-8")
    selected = task(repository, "foo" if case_distinct else "selected")
    result = cleanup.retire_shipped_work(
        repository, "main", apply=True, selected_worktree=selected
    )
    assert result["status"] == "completed" and not selected.exists()
    assert record.read_bytes() == before
    assert orphan.read_text(encoding="utf-8") == "other target's atomic scratch"
    assert git(repository, "rev-parse", f"codex/{other.name}")
    resumed = cleanup.retire_shipped_work(
        repository, "main", apply=True, selected_worktree=other
    )
    assert resumed["status"] == "completed" and not record.exists()
    assert orphan.exists()


@pytest.mark.parametrize("when", ["before", "after"])
@pytest.mark.parametrize(
    "effect",
    [
        "record",
        "worktree",
        "worktree-parent",
        "check-results",
        "check-results-pending",
        "check-results-directory",
        "task-temp",
        "ref",
        "branch-config",
        "record-retirement",
        "orphan-record",
        "orphan-check-results",
        "orphan-check-results-pending",
        "orphan-check-results-directory",
        "orphan-record-retirement",
    ],
)
@pytest.mark.parametrize("entrypoint", ["standalone", "ship"])
def test_selected_cleanup_converges_after_each_effect_interruption(
    cleanup: ModuleType,
    repository: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    effect: str,
    when: str,
    entrypoint: str,
) -> None:
    selected = task(repository, "selected")
    other = task(repository, "other")
    if effect == "worktree-parent":
        # Exercise removal of the last checkout while a separate worktree survives.
        elsewhere = repository.parent / "other-checkouts" / other.name
        elsewhere.parent.mkdir()
        git(repository, "worktree", "move", str(other), str(elsewhere))
        other = elsewhere
    results = current_results(selected)
    pending = results.with_name(".check_results.in_process.json")
    pending.write_bytes(b'{"incomplete":')
    preserved_results = {path: path.read_bytes() for path in (
        current_results(repository), current_results(other),
    )}
    threads(cleanup, monkeypatch, [(THREAD, str(selected), 0, "codex/selected", "Selected")])
    git(repository, "branch", "codex/no-checkout")
    git(repository, "config", "branch.codex/selected.description", "completed task")
    temp = repository.parent / "tmp" / repository.name / selected.name
    temp.mkdir(parents=True)
    (temp / "scratch.txt").write_text("owned scratch", encoding="utf-8")
    git(repository, "branch", "release/local")
    orphan = effect.startswith("orphan-")
    if orphan:
        git(repository, "worktree", "remove", str(selected))
        git(repository, "branch", "-d", "codex/selected")
        effect = effect.removeprefix("orphan-")
    fired = False
    native_effects: list[str] = []
    original_git = cleanup._git

    def at_boundary(operation: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal fired
        if not fired and when == "before":
            fired = True
            raise cleanup.CleanupError("interrupted before selected effect")
        result = operation(*args, **kwargs)
        if not fired:
            fired = True
            raise cleanup.CleanupError("interrupted after selected effect")
        return result

    def native_git(repo: pathlib.Path, *args: str, **kwargs: Any) -> str:
        kind = None
        if args[:2] == ("worktree", "remove"):
            kind = "worktree"
        elif args[:2] == ("update-ref", "-d"):
            kind = "ref"
        elif args[:3] == ("config", "--local", "--remove-section"):
            kind = "branch-config"

        def perform() -> str:
            result = original_git(repo, *args, **kwargs)
            if kind:
                native_effects.append(kind)
            return result

        return at_boundary(perform) if kind == effect else perform()

    monkeypatch.setattr(cleanup, "_git", native_git)
    if effect in {"worktree-parent", "check-results", "check-results-pending", "check-results-directory"}:
        target = {"check-results": results, "check-results-pending": pending,
                  "check-results-directory": results.parent, "worktree-parent": selected.parent}[effect]
        method = "rmdir" if effect in {"check-results-directory", "worktree-parent"} else "unlink"
        original_path_effect = getattr(pathlib.Path, method)

        def result_effect(path: pathlib.Path, *args: Any, **kwargs: Any) -> Any:
            if path == target:
                return at_boundary(original_path_effect, path, *args, **kwargs)
            return original_path_effect(path, *args, **kwargs)

        monkeypatch.setattr(pathlib.Path, method, result_effect)
    functions = {
        "record": (cleanup, "_save_record"),
    }
    if effect in functions:
        owner, name = functions[effect]
        original = getattr(owner, name)
        monkeypatch.setattr(
            owner, name, lambda *args, **kwargs: at_boundary(original, *args, **kwargs)
        )
    elif effect in {"task-temp", "record-retirement"}:
        name = (
            "_remove_matching_task_temp_directories"
            if effect == "task-temp"
            else "_remove_completed_state_file"
        )
        original = cleanup._paths[name]
        monkeypatch.setitem(
            cleanup._paths,
            name,
            lambda *args, **kwargs: at_boundary(original, *args, **kwargs),
        )
    if entrypoint == "ship":
        # Unrelated unpublished work must survive the repository-wide cleanup.
        git(other, "commit", "--allow-empty", "-m", "still working")
        git(repository, "branch", "-f", "codex/no-checkout", "codex/other")
        kept = current_results(other)
        preserved_results[kept] = kept.read_bytes()
        wrapper = shipping_cases._load_ship()
        github = wrapper["github_ship"]
        monkeypatch.setattr(github, "_find_merged_pull_request", lambda *args: None)
        monkeypatch.setattr(github.wait_pr_checks, "resolve_repository_name", lambda *args: "test/repo")
        monkeypatch.setattr(github.merge, "merge_verified_pr", pytest.fail)
        ship = wrapper["ship_repository"]
        monkeypatch.setitem(ship.__globals__, "retire_shipped_work", cleanup.retire_shipped_work)
        request = wrapper["ShipOptions"](repo_root=repository, head_branch="release/local")
        with pytest.raises(wrapper["RepositoryShipError"]) as failure:
            ship(request)
        assert fired and failure.value.payload["phase"] == "finalization"
        assert ship(request)["finalization"]["status"] == "completed"
        third = ship(request)["finalization"]
    else:
        options: dict[str, Any] = {"apply": True, "selected_worktree": selected}
        first = cleanup.retire_shipped_work(repository, "main", **options)
        assert fired and first["status"] == "blocked"
        assert cleanup.retire_shipped_work(repository, "main", **options)["status"] == "completed"
        third = cleanup.retire_shipped_work(repository, "main", **options)
    assert third["status"] == "completed" and third["removed"] == []
    assert not selected.exists()
    if effect == "worktree-parent":
        assert not selected.parent.exists() and selected.parent.parent.is_dir()
    assert temp.exists() == orphan  # A result store alone cannot authorize task-directory deletion.
    assert not results.parent.exists()
    assert all(path.read_bytes() == original for path, original in preserved_results.items())
    assert native_effects == ([] if orphan else ["worktree", "ref", "branch-config"])
    assert other.is_dir()
    assert git(repository, "rev-parse", "codex/other")
    assert git(repository, "rev-parse", "codex/no-checkout")
    assert (
        run_git(
            repository, "show-ref", "--verify", "--quiet", "refs/heads/codex/selected"
        ).returncode
        == 1
    )


def test_current_result_cleanup_preserves_live_owners_and_unknown_files(
    cleanup: ModuleType, repository: pathlib.Path,
) -> None:
    selected = task(repository, "selected")
    results = current_results(selected)
    original = results.read_bytes()
    remove = cleanup._paths["_retire_worktree_check_results"]
    with pytest.raises(cleanup.CleanupError, match="live owner"):
        remove(repository, selected)
    assert results.read_bytes() == original
    extra = results.parent / "unrelated.json"
    extra.write_bytes(b"preserve")
    first = cleanup.retire_shipped_work(repository, "main", apply=True)
    assert first["status"] == "blocked" and "owned regular file" in first["errors"][0]["reason"]
    assert results.read_bytes() == original and extra.read_bytes() == b"preserve"
    extra.unlink()
    for _ in range(2):
        assert cleanup.retire_shipped_work(repository, "main", apply=True)["status"] == "completed"
    assert not results.parent.exists()


@pytest.mark.parametrize("marker", [False, True])
def test_missing_thread_database_does_not_block_shipped_work(
    cleanup: ModuleType,
    repository: pathlib.Path,
    tmp_path: pathlib.Path,
    marker: bool,
) -> None:
    worktree = task(repository)
    if marker:
        (worktree / ".codex-thread").write_text(json.dumps({"id": THREAD}), encoding="utf-8")
    temp = repository.parent / "tmp" / repository.name / THREAD
    temp.mkdir(parents=True)
    (temp / "scratch.txt").write_text("thread scratch\n", encoding="utf-8")
    home = tmp_path / "no-thread-database"
    result = cleanup.retire_shipped_work(
        repository, "main", apply=True, codex_home=home
    )
    assert result["status"] == "completed" and not worktree.exists()
    assert temp.exists() is not marker
    assert result["candidates"][0]["reason"] is None
    assert result["thread_state_error"]
    repeated = cleanup.retire_shipped_work(repository, "main", apply=True, codex_home=home)
    assert repeated["status"] == "completed" and not repeated["removed"]


def test_thread_reader_opens_only_the_existing_database_read_only(
    cleanup: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: pathlib.Path,
) -> None:
    opened: list[tuple[str, bool]] = []
    closed: list[bool] = []

    class ExistingDatabase:
        def close(self) -> None:
            closed.append(True)

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def execute(self, statement: str) -> ExistingDatabase:
            assert statement.startswith("SELECT ")
            return self

        def fetchall(self) -> list[tuple[Any, ...]]:
            return [(THREAD, str(tmp_path), 1, None, "Archived")]

    def connect(database_url: str, **kwargs: Any) -> ExistingDatabase:
        opened.append((database_url, kwargs["uri"]))
        return ExistingDatabase()

    # The fake connector exercises the read contract without creating a database.
    monkeypatch.setattr(
        pathlib.Path, "glob", lambda self, pattern: iter([tmp_path / "state_5.sqlite"])
    )
    monkeypatch.setattr(cleanup.sqlite3, "connect", connect)
    catalog = cleanup.ThreadCatalog(tmp_path)
    assert catalog.rows[0][0] == THREAD
    assert opened == [((tmp_path / "state_5.sqlite").as_uri() + "?mode=ro", True)]
    assert not (tmp_path / "state_5.sqlite").exists()
    assert closed == [True]


def test_cleanup_resumes_after_worktree_removal_without_repeating_it(
    cleanup: ModuleType,
    repository: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree = task(repository)
    threads(
        cleanup,
        monkeypatch,
        [(THREAD, str(worktree), 1, "codex/candidate", "Candidate")],
    )
    original = cleanup._remove_branch
    calls = 0

    def interrupt(repo: pathlib.Path, branch: str, expected: str) -> None:
        nonlocal calls
        calls += 1
        raise cleanup.CleanupError("interrupted after worktree removal")

    monkeypatch.setattr(cleanup, "_remove_branch", interrupt)
    first = cleanup.retire_shipped_work(repository, "main", apply=True)
    assert first["status"] == "blocked"
    assert not worktree.exists()
    records = repository / ".git" / "ceratops" / "repository-lifecycle" / "shipped-cleanup"
    assert len(list(records.glob("*.json"))) == 1
    monkeypatch.setattr(cleanup, "_remove_branch", original)
    resumed = cleanup.retire_shipped_work(repository, "main", apply=True)
    assert resumed["status"] == "completed"
    assert calls == 1
    assert not records.exists()
    assert (
        run_git(
            repository, "show-ref", "--verify", "--quiet", "refs/heads/codex/candidate"
        ).returncode
        == 1
    )


@pytest.mark.parametrize("change", ["dirty", "active", "advanced"])
def test_changed_git_state_blocks_cleanup_but_unarchiving_does_not(
    cleanup: ModuleType,
    repository: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    worktree = task(repository)
    rows = [(THREAD, str(worktree), 1, "codex/candidate", "Candidate")]
    threads(cleanup, monkeypatch, rows)
    original = cleanup._save_record

    def save_then_change(path: pathlib.Path, record: dict[str, Any]) -> None:
        original(path, record)
        if change == "active":
            rows[0] = (THREAD, str(worktree), 0, "codex/candidate", "Candidate")
        else:
            (worktree / "README.md").write_text("new work\n", encoding="utf-8")
            if change == "advanced":
                git(worktree, "commit", "-am", "new work")

    monkeypatch.setattr(cleanup, "_save_record", save_then_change)
    result = cleanup.retire_shipped_work(repository, "main", apply=True)
    removed = change == "active"
    assert result["status"] == "completed"
    if not removed:
        assert any(item["reason"] == ("branch_advanced" if change == "advanced" else "dirty_worktree")
                   for item in result["retained"])
    assert worktree.exists() is not removed
    assert (
        run_git(
            repository, "show-ref", "--verify", "--quiet", "refs/heads/codex/candidate"
        ).returncode
        == 0
    ) is not removed


def test_task_temp_failure_keeps_removal_record_for_resume(
    cleanup: ModuleType,
    repository: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree = task(repository)
    threads(
        cleanup,
        monkeypatch,
        [(THREAD, str(worktree), 1, "codex/candidate", "Candidate")],
    )
    temp_root = repository.parent / "tmp" / repository.name
    owned_temp = [temp_root / "candidate", temp_root / (THREAD + "-files")]
    for directory in owned_temp:
        directory.mkdir(parents=True)
        (directory / "scratch.txt").write_text("scratch\n", encoding="utf-8")
    original = cleanup._paths["_remove_matching_task_temp_directories"]

    def interrupt(*args: Any, **kwargs: Any) -> None:
        raise cleanup.CleanupError("task-temp removal interrupted")

    monkeypatch.setitem(
        cleanup._paths, "_remove_matching_task_temp_directories", interrupt
    )
    first = cleanup.retire_shipped_work(repository, "main", apply=True)
    assert first["status"] == "blocked"
    assert not worktree.exists()
    assert all(directory.exists() for directory in owned_temp)
    records = repository / ".git" / "ceratops" / "repository-lifecycle" / "shipped-cleanup"
    assert len(list(records.glob("*.json"))) == 1
    assert git(repository, "rev-parse", "codex/candidate") == git(
        repository, "rev-parse", "main"
    )

    # Recovery retains the captured owner even if its archived chat is removed.
    threads(cleanup, monkeypatch, [])
    monkeypatch.setitem(
        cleanup._paths, "_remove_matching_task_temp_directories", original
    )
    resumed = cleanup.retire_shipped_work(repository, "main", apply=True)
    assert resumed["status"] == "completed"
    assert not any(directory.exists() for directory in owned_temp)
    assert not records.exists()


def test_redirected_task_temp_root_preserves_work_and_link_target(
    cleanup: ModuleType,
    repository: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree = task(repository)
    threads(cleanup, monkeypatch, [])
    temp_root = repository.parent / "tmp" / repository.name
    temp_root.parent.mkdir()
    target = repository.parent / "unrelated-temp"
    scratch = target / "candidate" / "scratch.txt"
    scratch.parent.mkdir(parents=True)
    scratch.write_text("keep\n", encoding="utf-8")
    if sys.platform == "win32":
        subprocess.run(
            ["cmd.exe", "/d", "/c", "mklink", "/J", str(temp_root), str(target)],
            check=True,
            capture_output=True,
        )
    else:
        temp_root.symlink_to(target, target_is_directory=True)
    try:
        result = cleanup.retire_shipped_work(repository, "main", apply=True)
        assert result["status"] == "blocked"
        assert worktree.exists()
        assert scratch.read_text(encoding="utf-8") == "keep\n"
        assert git(repository, "rev-parse", "codex/candidate") == git(
            repository, "rev-parse", "main"
        )
    finally:
        if sys.platform == "win32":
            temp_root.rmdir()
        else:
            temp_root.unlink()


def test_native_worktree_removal_residual_is_bound_to_original_directory(
    cleanup: ModuleType,
    repository: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree = task(repository)
    threads(cleanup, monkeypatch, [])
    original = cleanup._git

    def unregister(repo: pathlib.Path, *args: str, **kwargs: Any) -> str:
        if args[:2] == ("worktree", "remove"):
            (worktree / ".git").unlink()
            original(repo, "worktree", "prune", "--expire", "now")
            return ""
        return original(repo, *args, **kwargs)

    monkeypatch.setattr(cleanup, "_git", unregister)
    result = cleanup.retire_shipped_work(repository, "main", apply=True)
    assert result["status"] == "completed"
    assert not worktree.exists()


def test_cleanup_waits_for_release_and_repeated_removal_succeeds(
    cleanup: ModuleType,
    repository: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree = task(repository)
    threads(cleanup, monkeypatch, [])
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=1) as pool:
        with cleanup.release_write_context(repository, operation="promotion"):
            first = pool.submit(cleanup.retire_shipped_work, repository, "main", apply=True)
            with pytest.raises(TimeoutError):
                first.result(timeout=0.15)
            assert worktree.exists()
        assert first.result(timeout=15)["status"] == "completed"
    assert not worktree.exists()
    assert cleanup.retire_shipped_work(repository, "main", apply=True)["removed"] == []


@pytest.mark.parametrize("race", ["remote-default", "local-branch"])
def test_atomic_branch_deletion_preserves_a_concurrently_advanced_ref(
    cleanup: ModuleType,
    repository: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    race: str,
) -> None:
    git(repository, "branch", "codex/no-checkout")
    (repository / "README.md").write_text("new shipped commit\n", encoding="utf-8")
    git(repository, "commit", "-am", "new shipped commit")
    threads(cleanup, monkeypatch, [])
    original = cleanup._git

    def advance(repo: pathlib.Path, *args: str, **kwargs: Any) -> str:
        if args[0] == "ls-remote" and race == "remote-default":
            remote = repo.parent / "upstream.git"
            later = git(remote, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "concurrent publication")
            git(remote, "update-ref", "refs/heads/main", later)
        if args[:2] == ("update-ref", "-d") and race == "local-branch":
            git(repo, "branch", "-f", "codex/no-checkout", "main")
        return original(repo, *args, **kwargs)

    monkeypatch.setattr(cleanup, "_git", advance)
    if race == "remote-default":
        with pytest.raises(cleanup.CleanupError, match="unavailable after fetch"):
            cleanup.retire_shipped_work(repository, "main", apply=True)
        assert git(repository, "rev-parse", "codex/no-checkout")
        monkeypatch.setattr(cleanup, "_git", original)
        assert cleanup.retire_shipped_work(repository, "main", apply=True)["status"] == "completed"
        assert run_git(repository, "show-ref", "--verify", "--quiet", "refs/heads/codex/no-checkout").returncode == 1
        return
    result = cleanup.retire_shipped_work(repository, "main", apply=True)
    assert result["status"] == "completed"
    assert any(item["reason"] == "branch_advanced" for item in result["retained"])
    assert git(repository, "rev-parse", "codex/no-checkout") == git(
        repository, "rev-parse", "main"
    )


@pytest.mark.parametrize("registered", [True, False])
def test_replaced_directory_is_preserved_before_native_or_residual_removal(
    cleanup: ModuleType,
    repository: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    registered: bool,
) -> None:
    worktree = task(repository)
    threads(cleanup, monkeypatch, [])
    original_save = cleanup._save_record
    original_git = cleanup._git
    previous = repository.parent / "original-directory"

    def replace_directory() -> None:
        worktree.rename(previous)
        worktree.mkdir()
        (worktree / "README.md").write_text("replacement\n", encoding="utf-8")

    def save(path: pathlib.Path, record: dict[str, Any]) -> None:
        original_save(path, record)
        if registered:
            replace_directory()

    def unregister(repo: pathlib.Path, *args: str, **kwargs: Any) -> str:
        if not registered and args[:2] == ("worktree", "remove"):
            (worktree / ".git").unlink()
            original_git(repo, "worktree", "prune", "--expire", "now")
            replace_directory()
            return ""
        return original_git(repo, *args, **kwargs)

    monkeypatch.setattr(cleanup, "_save_record", save)
    monkeypatch.setattr(cleanup, "_git", unregister)
    result = cleanup.retire_shipped_work(repository, "main", apply=True)
    assert result["status"] == "blocked"
    assert "replaced" in result["errors"][0]["reason"]
    assert (worktree / "README.md").read_text(encoding="utf-8") == "replacement\n"
    assert previous.is_dir()


@pytest.mark.parametrize("selection", ["protected", "worktrees-only"])
def test_interrupted_removal_respects_the_current_selection(
    cleanup: ModuleType,
    repository: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    selection: str,
) -> None:
    git(repository, "branch", "codex/no-checkout")
    threads(cleanup, monkeypatch, [])
    original = cleanup._remove_branch

    def interrupt(*args: Any) -> None:
        raise cleanup.CleanupError("interrupted before branch deletion")

    monkeypatch.setattr(cleanup, "_remove_branch", interrupt)
    assert (
        cleanup.retire_shipped_work(repository, "main", apply=True)["status"]
        == "blocked"
    )
    monkeypatch.setattr(cleanup, "_remove_branch", original)
    options = (
        {"protected_branches": ("codex/no-checkout",)}
        if selection == "protected"
        else {"include_branch_only": False}
    )
    result = cleanup.retire_shipped_work(repository, "main", apply=True, **options)
    assert result["status"] == "blocked"
    assert git(repository, "rev-parse", "codex/no-checkout")


def test_startup_removes_only_an_owned_orphan_atomic_sibling(
    cleanup: ModuleType,
    repository: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    threads(cleanup, monkeypatch, [])
    records = repository / ".git" / "ceratops" / "repository-lifecycle" / "shipped-cleanup"
    records.mkdir(parents=True)
    atomic = records / ("a" * 64 + ".tmp")
    atomic.write_text("incomplete atomic write", encoding="utf-8")
    result = cleanup.retire_shipped_work(repository, "main", apply=True)
    assert result["status"] == "completed"
    assert not atomic.exists()
    assert not records.exists()


@pytest.mark.parametrize("entrypoint", ["standalone", "ship"])
def test_cleanup_respects_published_history_and_live_owners(
    cleanup: ModuleType, repository: pathlib.Path, monkeypatch: pytest.MonkeyPatch, entrypoint: str,
) -> None:
    earlier = task(repository, "earlier")
    git(earlier, "branch", "-m", "maintenance/earlier")
    git(repository, "branch", "topic/earlier")
    git(repository, "branch", "release/local")
    git(repository, "switch", "-c", "trunk")
    git(repository, "commit", "--allow-empty", "-m", "current shipment")
    git(repository, "push", "origin", "trunk")
    git(repository.parent / "upstream.git", "symbolic-ref", "HEAD", "refs/heads/trunk")
    latest = task(repository, "latest")
    git(latest, "merge", "--ff-only", "trunk")
    unrelated = task(repository, "not-shipped")
    git(unrelated, "commit", "--allow-empty", "-m", "mine")
    dirty = task(repository, "dirty")
    (dirty / "mine").write_text("keep", encoding="utf-8")
    locked = task(repository, "locked")
    git(repository, "worktree", "lock", str(locked))
    in_use = task(repository, "in-use")
    offline = task(repository, "offline")
    offline_results = current_results(offline)
    offline.rename(offline.with_name("disconnected"))
    vanished = task(repository, "orphaned-results")
    orphan_results = current_results(vanished)
    git(repository, "worktree", "remove", str(vanished))
    live_folder = task(repository, "now-an-ordinary-folder")
    live_results = current_results(live_folder)
    git(repository, "worktree", "remove", str(live_folder))
    live_folder.mkdir()
    mismatched = task(repository, "mismatched-owner")
    mismatched_results = current_results(mismatched)
    git(repository, "worktree", "remove", str(mismatched))
    mixed_records = mismatched_results.read_bytes() + offline_results.read_bytes()
    mismatched_results.write_bytes(mixed_records)
    old_results = current_results(earlier)
    kept = current_results(unrelated)
    head = git(repository, "rev-parse", "trunk")
    monkeypatch.chdir(in_use)
    if entrypoint == "standalone":
        assert cleanup.main(["--repo-root", str(repository), "cleanup"]) == 0
        assert earlier.exists() and latest.exists() and orphan_results.is_file()
        assert cleanup.main(["--repo-root", str(repository), "cleanup", "--apply"]) == 0
    else:
        wrapper = shipping_cases._load_ship()
        ship = wrapper["ship_repository"]
        args = wrapper["ShipOptions"](repo_root=repository, head_branch="release/local", base_branch="trunk")
        monkeypatch.setitem(ship.__globals__, "_call_github_ship", lambda *args: {
            "status": "already_shipped", "commit": head, "synchronized_head": head})
        assert ship(args)["finalization"]["status"] == "completed"
    assert not earlier.exists() and not latest.exists() and not old_results.exists()
    assert not orphan_results.parent.exists()
    assert offline_results.is_file() and live_results.is_file()
    assert mismatched_results.read_bytes() == mixed_records
    for name in ("topic/earlier", "maintenance/earlier"):
        assert run_git(repository, "show-ref", "--verify", "--quiet", "refs/heads/" + name).returncode == 1
    for name in ("trunk", "main", "release/local", "codex/not-shipped", "codex/locked",
                 "codex/dirty", "codex/in-use", "codex/offline"):
        assert git(repository, "rev-parse", name)
    assert dirty.is_dir() and locked.is_dir() and in_use.is_dir() and kept.is_file()


@pytest.mark.parametrize("when", ["before", "after"])
def test_cleanup_finishes_interrupted_removal_without_caller_exemptions(
    cleanup: ModuleType, repository: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
    when: str,
) -> None:
    selected = task(repository, "selected")
    other = task(repository, "other")
    threads(cleanup, monkeypatch, [])
    temp = repository.parent / "tmp" / repository.name / selected.name
    temp.mkdir(parents=True)
    package = temp / "accepted-package.exe"
    package.write_bytes(b"accepted installer")
    original = cleanup._save_record

    def interrupt(path: pathlib.Path, record: dict[str, Any]) -> None:
        if when == "after":
            original(path, record)
        raise cleanup.CleanupError("interrupted at removal-record effect")

    monkeypatch.setattr(cleanup, "_save_record", interrupt)
    failed = cleanup.retire_shipped_work(
        repository, "main", apply=True, selected_worktree=selected,
    )
    assert failed["status"] == "blocked"
    assert selected.exists() and package.read_bytes() == b"accepted installer"
    monkeypatch.setattr(cleanup, "_save_record", original)
    for _ in range(2):
        result = cleanup.retire_shipped_work(
            repository, "main", apply=True,
        )
        assert result["status"] == "completed"
        assert not selected.exists() and not temp.exists() and not other.exists()
        assert run_git(repository, "show-ref", "--verify", "refs/heads/codex/selected").returncode != 0


@pytest.mark.parametrize("entrypoint", ["ship", "promote", "cleanup"])
def test_cli_rejects_removed_worktree_retention_option_before_effects(
    repository: pathlib.Path, entrypoint: str,
) -> None:
    script, arguments = {
        "ship": (SHIP_REPOSITORY, ["--head-branch", "release/local"]),
        "promote": (PROMOTE_REPOSITORY, ["--source-branch", "codex/selected", "--ship-after-promotion"]),
        "cleanup": (SCRIPTS / "retire_shipped_work.py", ["cleanup", "--shipped-ref", "main", "--apply"]),
    }[entrypoint]
    before = git(repository, "worktree", "list", "--porcelain")
    for _ in range(2):
        result = subprocess.run(
            [sys.executable, str(script), "--repo-root", str(repository), *arguments,
             "--preserve-worktree", str(repository)],
            cwd=repository, capture_output=True, text=True, check=False,
        )
        assert result.returncode == 2, result.stderr
        assert "unrecognized arguments: --preserve-worktree" in result.stderr
        assert git(repository, "worktree", "list", "--porcelain") == before
        assert not (repository / ".git" / "ceratops" / "repository-lifecycle").exists()


def test_cleanup_preserves_the_callers_worktree(
    cleanup: ModuleType, repository: pathlib.Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected = task(repository)
    monkeypatch.chdir(selected)
    report = cleanup.retire_shipped_work(repository, apply=True)
    assert any(item["path"] == str(selected) and item["reason"] == "worktree_in_use" for item in report["retained"])
    monkeypatch.chdir(repository)
    assert cleanup.retire_shipped_work(repository, apply=True)["status"] == "completed"
    assert not selected.exists()


@pytest.mark.parametrize("operation", ["request", "plan", "cleanup"])
def test_callable_interfaces_reject_removed_worktree_retention_parameter(
    cleanup: ModuleType, repository: pathlib.Path, operation: str,
) -> None:
    wrapper = shipping_cases._load_ship()
    head = git(repository, "rev-parse", "HEAD")
    for _ in range(2):
        with pytest.raises(TypeError, match="unexpected keyword argument"):
            if operation == "request":
                wrapper["ShipOptions"](
                    repo_root=repository, head_branch="release/local", preserve_worktree=[repository],
                )
            elif operation == "plan":
                cleanup.plan_cleanup(repository, "main", preserve_worktrees=(repository,))
            elif operation == "cleanup":
                cleanup.retire_shipped_work(repository, "main", apply=True, preserve_worktrees=(repository,))
        assert git(repository, "rev-parse", "HEAD") == head
        assert not (repository / ".git" / "ceratops" / "repository-lifecycle").exists()


def test_repository_ship_missing_contract_blocks_remote_work(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, loaded, args, log, state, _ = shipping_cases._setup(
        tmp_path, contract=False
    )
    args.sdlc_contract = pathlib.Path(".ceratops/sdlc/missing.yml")
    args.deploy_operation = [shipping_cases.LOCAL]
    for _ in range(2):
        with pytest.raises(loaded["RepositoryShipError"], match="contract"):
            loaded["ship_repository"](args)
        assert state["calls"] == 0
        assert not log.exists() or not log.read_text()
    received = []

    def receive(request):
        received.append(request)
        return {}

    monkeypatch.setattr(loaded["github_ship"], "ship", receive)
    args.review_replies_request = tmp_path / "review-replies.json"
    # Exercise the prepared handoff separately from the missing-contract gate.
    tip = git(repo, "rev-parse", "HEAD")
    args.prepared_remote_heads = {"main": "b" * 40, "release/local": tip}
    loaded["_call_github_ship"](args, repo, tip)
    assert received[0].commit == tip
    assert received[0].review_replies_request == args.review_replies_request
    assert not hasattr(received[0], "pending_work_scope")


def test_repository_ship_runs_only_requested_deployment_after_merge(tmp_path: pathlib.Path) -> None:
    _, loaded, args, log, _, commands = shipping_cases._setup(tmp_path)
    result = loaded["ship_repository"](args)
    assert log.read_text().splitlines() == ["remote", "deploy", "finalize"]
    assert result["deployment"]["completed_operations"] == [shipping_cases.LOCAL]
    assert all(pathlib.Path(command[1]) != OPERATION_RUNNER for command in commands)


def test_composed_promotion_and_shipping_run_checks_only_in_promotion(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _, _, _ = prepare_repository_lifecycle_repo(tmp_path)
    active = task(repo, "active")
    log = tmp_path / "validation.txt"
    (repo / "other-verifier.py").write_text(
        f"import pathlib\nwith pathlib.Path({str(log)!r}).open('a') as out: out.write('checked\\n')\n",
        encoding="utf-8",
    )
    write_sdlc_contract(
        repo,
        repository={
            "capabilities": {},
            "actions": {"pre-build-checks": {"check-groups": {'source': {
                    "requires": {"capabilities": []},
                    "steps": [{"run": [sys.executable, "other-verifier.py"]}],
                }, 'tests': {
                    "requires": {"capabilities": []},
                    "no-op": "Fixture has no test command.",
                }}}, },
        },
    )
    assert run_git(repo, "add", ".").returncode == 0
    assert run_git(repo, "commit", "-m", "alternate validator").returncode == 0
    head = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    assert run_git(repo, "switch", "main").returncode == 0
    promoting_task = active.parent / "promoter"
    assert run_git(repo, "worktree", "add", str(promoting_task), "approved").returncode == 0
    promotion = runpy.run_path(str(PROMOTE_REPOSITORY))
    def github_ship(_args, repo_root, _commit):
        assert repo_root == repo
        assert log.read_text().splitlines() == ["checked"]
        assert run_git(repo, "switch", "main").returncode == 0
        assert run_git(repo, "merge", "--ff-only", head).returncode == 0
        assert run_git(repo, "push", "origin", f"{head}:refs/heads/main").returncode == 0
        return {"status": "shipped", "commit": head, "synchronized_head": head}

    monkeypatch.setattr(promotion["repository_ship"], "_call_github_ship", github_ship)
    args = promotion["build_parser"]().parse_args(
        [
            "--repo-root",
            str(promoting_task),
            "--source-branch",
            "approved",
            "--ship-after-promotion",
        ]
    )
    result = promotion["promote"](args)
    assert result["status"] == "shipped"
    assert log.read_text().splitlines() == ["checked"]
    assert not active.exists()  # Earlier published work belongs to the same retirement pass.
