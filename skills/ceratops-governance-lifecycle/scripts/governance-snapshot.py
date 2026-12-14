#!/usr/bin/env python3
"""Build deterministic inventory evidence for governance consistency audits.

The default mode is read-only and emits the complete snapshot. Evidence mode
atomically writes that snapshot to one caller-selected path and emits only the
compact decision payload consumed by the governance lifecycle audit action.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import tomllib
from collections import Counter
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, cast

from rule_graph import (
    load_history_source,
    parse_rule_source,
    parse_rule_text,
    rule_source_summary,
    validate_rule_stack,
)

D_RULE_CHAR_LIMIT = 220
RESERVED_PROJECT_TREE_NAMES = frozenset({"tmp", "worktrees"})
D_RULE_RE = re.compile(r"^\s*(?:-\s+)?\(D\)\s+(.+)$")
HELPER_SUFFIXES = frozenset(
    {
        ".bat",
        ".cmd",
        ".cjs",
        ".exe",
        ".js",
        ".mjs",
        ".ps1",
        ".psm1",
        ".py",
        ".sh",
        ".ts",
        ".tsx",
    }
)
REFERENCE_SUFFIXES = HELPER_SUFFIXES | frozenset({".json", ".md", ".toml"})
REFERENCE_SUFFIX_PATTERN = "|".join(
    re.escape(suffix)
    for suffix in sorted(REFERENCE_SUFFIXES, key=lambda value: (-len(value), value))
)
REFERENCE_RE = re.compile(
    rf"(?:[`\"'](?P<quoted>(?!powershell\.exe\s)[^`\"'\r\n]+(?:{REFERENCE_SUFFIX_PATTERN})(?![A-Za-z0-9_])|[^`\"'\r\n]*\.gitignore)[`\"']"
    rf"|(?P<bare>[^\s`\"']+(?:{REFERENCE_SUFFIX_PATTERN})(?![A-Za-z0-9_])|[^\s`\"']*\.gitignore))",
    re.IGNORECASE,
)


def utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def default_codex_home() -> pathlib.Path:
    return pathlib.Path(os.environ.get("CODEX_HOME") or pathlib.Path.home() / ".codex")


def read_text(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def maybe_rel(path: pathlib.Path, base: pathlib.Path) -> str:
    try:
        return path.relative_to(base).as_posix()
    except ValueError:
        return path.as_posix()


def reference_inventory(prompt: str) -> dict[str, list[str]]:
    """Classify paths from one registry so supported helpers cannot become artifacts."""
    helpers: set[str] = set()
    memory: set[str] = set()
    artifacts: set[str] = set()
    controls: set[str] = set()

    for match in REFERENCE_RE.finditer(prompt):
        reference = str(match.group("quoted") or match.group("bare")).rstrip(".,;:)]}")
        reference = re.sub(
            r"^\$env:CODEX_HOME", "$CODEX_HOME", reference, flags=re.IGNORECASE
        ).replace("\\", "/")
        lowered = reference.lower()
        if lowered == "powershell.exe":
            continue  # A bare launcher names a command, not an automation-owned file.
        if pathlib.PurePosixPath(lowered).suffix in HELPER_SUFFIXES:
            helpers.add(reference)
        elif lowered.endswith("memory.md"):
            memory.add(reference)
        elif lowered.endswith(("automation.toml", "agents.md", ".gitignore")):
            controls.add(reference)
        else:
            artifacts.add(reference)

    return {
        "helper_refs": sorted(helpers),
        "memory_refs": sorted(memory),
        "artifact_refs": sorted(artifacts),
        "control_refs": sorted(controls),
    }


def parse_automation(
    path: pathlib.Path, root: pathlib.Path, *,
    data: dict[str, Any] | None = None, codex_home: pathlib.Path | None = None,
) -> dict[str, object]:
    data = tomllib.loads(read_text(path)) if data is None else data
    prompt = str(data.get("prompt", ""))
    references = reference_inventory(prompt)
    helper_fingerprints: dict[str, str | None] = {}
    helper_errors: dict[str, str] = {}
    codex_home = (codex_home or default_codex_home()).resolve()
    for reference in references["helper_refs"]:
        expanded = reference.replace("$CODEX_HOME", codex_home.as_posix())
        helper = pathlib.Path(os.path.expandvars(expanded)).expanduser()
        if helper.is_absolute() and helper.is_relative_to(codex_home / "automations"):
            # Source and runtime use the corresponding copy of an automation
            # helper, even when the prompt spells its installed path.
            helper = root / helper.relative_to(codex_home / "automations")
        elif not helper.is_absolute():
            candidates = [candidate for candidate in (path.parent / helper, root.parent / helper)
                          if candidate.is_file()]
            if len(set(candidates)) != 1 or "$" in expanded:
                helper_fingerprints[reference] = None
                helper_errors[reference] = "helper reference is missing or ambiguous"
                continue
            helper = candidates[0]
        try:
            helper_fingerprints[reference] = hashlib.sha256(helper.read_bytes()).hexdigest()
        except OSError as exc:
            helper_fingerprints[reference] = None
            helper_errors[reference] = f"{helper}: {type(exc).__name__}: {exc}"
    return {
        "path": maybe_rel(path, root),
        "id": data.get("id"),
        "name": data.get("name"),
        "status": data.get("status"),
        "schedule": data.get("rrule"),
        "model": data.get("model"),
        "reasoning_effort": data.get("reasoning_effort"),
        "cwds": data.get("cwds", []),
        "prompt_chars": len(prompt),
        "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        "helper_fingerprints": helper_fingerprints,
        "helper_errors": helper_errors,
        **references,
    }


def automations_inventory(
    automation_root: pathlib.Path, *,
    documents: dict[pathlib.Path, dict[str, Any]] | None = None,
    codex_home: pathlib.Path | None = None,
) -> dict[str, object]:
    documents = ({path: tomllib.loads(read_text(path))
                  for path in sorted(automation_root.glob("*/automation.toml"))}
                 if documents is None else documents)
    items = [parse_automation(path, automation_root, data=data, codex_home=codex_home)
             for path, data in documents.items()]
    schedules = Counter(str(item["schedule"]) for item in items)
    models = Counter(str(item["model"]) for item in items)
    return {
        "root": str(automation_root),
        "count": len(items),
        "items": items,
        "duplicate_schedules": {key: value for key, value in schedules.items() if value > 1},
        "models": dict(models),
    }


def expected_automation_reasoning_effort() -> str:
    """Return the uniform maximum-effort automation policy."""
    return "max"


def automation_reasoning_effort_inventory(
    runtime_inventory: dict[str, object],
    source_inventory: dict[str, object],
) -> dict[str, object]:
    """Report source and installed-runtime drift from one effort policy."""
    mismatches: list[dict[str, object]] = []
    checked_count = 0
    for scope, inventory in (
        ("runtime", runtime_inventory),
        ("source", source_inventory),
    ):
        for item in cast(list[dict[str, object]], inventory["items"]):
            automation_id = str(item.get("id") or "")
            actual = item.get("reasoning_effort")
            expected = expected_automation_reasoning_effort()
            checked_count += 1
            if actual == expected:
                continue
            mismatches.append(
                {
                    "scope": scope,
                    "root": inventory["root"],
                    "path": item["path"],
                    "id": automation_id,
                    "expected": expected,
                    "actual": actual,
                }
            )
    return {
        "policy": {
            "medium_ids": [],
            "default": "max",
        },
        "checked_count": checked_count,
        "mismatch_count": len(mismatches),
        "mismatches": mismatches,
    }


def run_git(repo: pathlib.Path, *args: str) -> tuple[str | None, str | None]:
    """Run a bounded read-only Git probe and return compact output or an error."""
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)
    if result.returncode != 0:
        return None, (result.stderr or result.stdout).strip()[:240]
    return result.stdout.rstrip("\r\n"), None


def ignored_git_paths(repo: pathlib.Path, paths: Iterable[str]) -> set[str]:
    """Ask Git about concrete paths in one batch. Tracked files remain visible."""
    names = sorted(set(paths))
    if not names:
        return set()
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "check-ignore", "--stdin", "-z"],
            input=b"\0".join(map(os.fsencode, names)) + b"\0",
            capture_output=True, timeout=10, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"git check-ignore failed in {repo}: {exc}") from exc
    if result.returncode not in (0, 1):
        detail = os.fsdecode(result.stderr or result.stdout).strip()
        raise RuntimeError(f"git check-ignore failed in {repo}: {detail[:240]}")
    return {os.fsdecode(name) for name in result.stdout.split(b"\0") if name}


def iter_primary_main_project_roots(
    projects_root: pathlib.Path,
) -> Iterable[pathlib.Path]:
    """Yield only authoritative primary Git checkouts currently on ``main``."""

    if not projects_root.exists():
        return
    resolved_root = projects_root.resolve()
    if (resolved_root / ".git").is_dir():
        candidates = [resolved_root]
    else:
        candidates = [
            path.resolve()
            for path in sorted(projects_root.iterdir())
            if path.is_dir()
            and path.name.casefold() not in RESERVED_PROJECT_TREE_NAMES
            and (path / ".git").is_dir()
        ]

    for candidate in candidates:
        top_level, top_error = run_git(candidate, "rev-parse", "--show-toplevel")
        if top_error or not top_level:
            continue
        root = pathlib.Path(top_level).resolve()
        if root != candidate:
            continue
        branch, branch_error = run_git(root, "branch", "--show-current")
        if branch_error or branch != "main":
            continue
        yield root


def iter_project_agents(projects_root: pathlib.Path) -> Iterable[pathlib.Path]:
    """Yield AGENTS sources owned by authoritative primary ``main`` checkouts."""

    local_paths: set[pathlib.Path] = set()
    for project_root in iter_primary_main_project_roots(projects_root):
        candidates: set[str] = set()
        for current, directories, filenames in os.walk(
            project_root, topdown=True, followlinks=False
        ):
            current_path = pathlib.Path(current)
            retained_directories = []
            for name in directories:
                candidate = current_path / name
                if name == ".git" or name.casefold() in RESERVED_PROJECT_TREE_NAMES:
                    continue
                if (candidate / ".git").exists():
                    continue
                retained_directories.append(name)
            directories[:] = sorted(retained_directories)
            if "AGENTS.md" not in filenames:
                continue
            resolved = (current_path / "AGENTS.md").resolve()
            try:
                resolved.relative_to(project_root)
            except ValueError:
                continue
            candidates.add(resolved.relative_to(project_root).as_posix())
        for name in candidates - ignored_git_paths(project_root, candidates):
            local_paths.add(project_root / name)
    yield from sorted(local_paths)


def iter_agents(
    projects_root: pathlib.Path, codex_home: pathlib.Path
) -> Iterable[pathlib.Path]:
    global_agents = codex_home / "AGENTS.md"
    if global_agents.exists():
        yield global_agents
    yield from (
        path
        for path in iter_project_agents(projects_root)
        if path != global_agents.resolve()
    )


def repo_git_state(repo: pathlib.Path, kind: str) -> dict[str, object]:
    """Inventory branch and working-copy state without mutation."""
    top_level, top_error = run_git(repo, "rev-parse", "--show-toplevel")
    if top_error or not top_level:
        return {
            "kind": kind,
            "path": str(repo.resolve()),
            "is_git_repo": False,
            "error": top_error,
        }

    root = pathlib.Path(top_level).resolve()
    branch, branch_error = run_git(root, "branch", "--show-current")
    head, head_error = run_git(root, "rev-parse", "HEAD")
    upstream, upstream_error = run_git(
        root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"
    )
    status, status_error = run_git(root, "status", "--porcelain=v1", "--untracked-files=normal")

    status_lines = status.splitlines() if status is not None else []
    changed_paths = [line[3:] for line in status_lines if len(line) > 3]
    errors = [
        error
        for error in (branch_error, head_error, status_error)
        if error
    ]
    if upstream_error and "no upstream configured" not in upstream_error.lower():
        errors.append(upstream_error)

    _release_ref, release_error = run_git(root, "show-ref", "--verify", "--quiet", "refs/heads/release/local")
    release_commits: list[str] = []
    if release_error is None:
        commits, error = run_git(root, "log", "--format=%H", "refs/heads/main..refs/heads/release/local")
        if error:
            errors.append(error)
        else:
            release_commits = (commits or "").splitlines()

    return {
        "kind": kind,
        "path": str(root),
        "is_git_repo": True,
        "branch": branch,
        "head": head,
        "upstream": upstream,
        "active_release_branch": bool(branch and branch.startswith("release/")),
        "release_local_commits_outside_main": release_commits,
        "dirty": bool(status_lines),
        "changed_count": len(status_lines),
        "changed_paths": changed_paths[:20],
        "changed_paths_truncated": len(changed_paths) > 20,
        "errors": errors,
    }


def git_inventory(
    automation_source_repo: pathlib.Path,
    projects_root: pathlib.Path,
    *, project_agents: list[pathlib.Path] | None = None,
) -> dict[str, object]:
    """Collect compact Git state for the automation repo and AGENTS projects."""
    candidates = [
        ("automation", automation_source_repo),
        *(("project", path.parent) for path in (
            iter_project_agents(projects_root) if project_agents is None else project_agents
        )),
    ]
    targets: list[tuple[str, pathlib.Path]] = []
    seen_roots: set[pathlib.Path] = set()
    for kind, candidate in candidates:
        top_level, _ = run_git(candidate, "rev-parse", "--show-toplevel")
        root = pathlib.Path(top_level).resolve() if top_level else candidate.resolve()
        if root in seen_roots:
            continue
        seen_roots.add(root)
        targets.append((kind, root))
    items = [repo_git_state(path, kind) for kind, path in targets]
    return {
        "count": len(items),
        "dirty_count": sum(1 for item in items if item.get("dirty")),
        "items": items,
    }


def _history_inventory(
    path: pathlib.Path,
) -> dict[str, object]:
    history_path = path.with_name("AGENTS.history.json")
    if not history_path.exists():
        return {
            "path": str(history_path),
            "exists": False,
            "findings": [{"code": "missing_rule_history"}],
        }
    try:
        entries = load_history_source(history_path)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        return {
            "path": str(history_path),
            "exists": True,
            "findings": [
                {"code": "invalid_rule_history", "detail": str(error)}
            ],
        }
    return {
        "path": str(history_path),
        "exists": True,
        "entry_count": len(entries),
        "findings": [],
    }


def _touches_rules(item: dict[str, object], rule_ids: set[str]) -> bool:
    values: set[str] = set()
    for key in ("rule_id", "source", "target"):
        value = item.get(key)
        if isinstance(value, str):
            values.add(value)
    members = item.get("rules")
    if isinstance(members, list):
        values.update(str(value) for value in members)
    return bool(values.intersection(rule_ids))


def _compact_edges(edges: list[dict[str, object]]) -> list[dict[str, object]]:
    compact: list[dict[str, object]] = []
    for edge in edges:
        item: dict[str, object] = {
            key: edge[key] for key in ("source", "relation", "target")
        }
        if edge.get("cross_scope") is True:
            item["cross_scope"] = True
        compact.append(item)
    return compact


def _project_scope_root(
    path: pathlib.Path, projects_root: pathlib.Path
) -> pathlib.Path:
    """Resolve one local AGENTS file to its Git, direct-root, or child project."""

    git_root, _ = run_git(path.parent, "rev-parse", "--show-toplevel")
    if git_root:
        return pathlib.Path(git_root).resolve()
    resolved_root = projects_root.resolve()
    if (resolved_root / "AGENTS.md").is_file():
        return resolved_root
    try:
        relative = path.resolve().relative_to(resolved_root)
    except ValueError:
        return path.parent.resolve()
    return (
        (resolved_root / relative.parts[0]).resolve()
        if relative.parts
        else resolved_root
    )


def agents_rule_graph_inventory(
    projects_root: pathlib.Path, codex_home: pathlib.Path, *,
    agent_texts: dict[pathlib.Path, str] | None = None,
) -> dict[str, object]:
    """Validate global and complete project AGENTS scopes with one parser."""
    global_path = (codex_home / "AGENTS.md").resolve()
    parsed = ({path.resolve(): parse_rule_source(path) for path in iter_agents(projects_root, codex_home)}
              if agent_texts is None else {
                  path.resolve(): parse_rule_text(text, str(path.resolve())) for path, text in agent_texts.items()
              })
    local_paths = sorted(path for path in parsed if path != global_path)
    project_root_by_path = {
        path: _project_scope_root(path, projects_root)
        for path in local_paths
    }
    project_paths: dict[pathlib.Path, list[pathlib.Path]] = {}
    for path, project_root in project_root_by_path.items():
        project_paths.setdefault(project_root, []).append(path)
    for grouped_paths in project_paths.values():
        grouped_paths.sort()
    file_items: list[dict[str, Any]] = []
    stacks: list[dict[str, Any]] = []

    if global_path in parsed:
        global_source = parsed[global_path]
        global_summary = rule_source_summary(global_source)
        global_summary["scope"] = "global"
        global_summary["history"] = _history_inventory(global_path)
        file_items.append(global_summary)
        global_validation = validate_rule_stack(
            [global_source],
            scope_by_source={global_source.source: "global"},
        )
        global_validation["edges"] = _compact_edges(global_validation["edges"])
        global_validation["path"] = str(global_path)
        global_validation["scope"] = "global"
        stacks.append(global_validation)

    for path in local_paths:
        project_root = project_root_by_path[path]
        stack_sources = [
            parsed[candidate] for candidate in project_paths[project_root]
        ]
        if global_path in parsed:
            stack_sources.insert(0, parsed[global_path])
        local_summary = rule_source_summary(parsed[path])
        local_summary["scope"] = "local"
        local_ids = {record.rule_id for record in parsed[path].records}
        local_summary["history"] = _history_inventory(path)
        file_items.append(local_summary)

        project_scope = f"project:{project_root}"
        scope_by_source = {
            source.source: (
                "global"
                if global_path in parsed
                and source.source == parsed[global_path].source
                else project_scope
            )
            for source in stack_sources
        }
        validation = validate_rule_stack(
            stack_sources,
            scope_by_source=scope_by_source,
        )
        validation["edges"] = [
            edge
            for edge in validation["edges"]
            if edge.get("source_file") == parsed[path].source
        ]
        validation["relation_counts"] = dict(
            sorted(
                Counter(str(edge["relation"]) for edge in validation["edges"]).items()
            )
        )
        validation["rule_count"] = len(local_ids)
        validation["edges"] = _compact_edges(validation["edges"])
        validation["cycles"] = [
            cycle
            for cycle in validation["cycles"]
            if _touches_rules(cycle, local_ids)
        ]
        validation["findings"] = [
            finding
            for finding in validation["findings"]
            if _touches_rules(finding, local_ids)
        ]
        validation["semantic_reviews"] = [
            review
            for review in validation["semantic_reviews"]
            if _touches_rules(review, local_ids)
        ]
        validation["path"] = str(path)
        validation["scope"] = "local-stack-delta"
        validation["stack_paths"] = [source.source for source in stack_sources]
        stacks.append(validation)

    structural_finding_count = sum(
        int(item["findings"]["count"]) + len(item["history"]["findings"])
        for item in file_items
    ) + sum(len(stack["findings"]) for stack in stacks)
    return {
        "standard": "references/rule-design.md",
        "file_count": len(file_items),
        "files": file_items,
        "stacks": stacks,
        "structural_finding_count": structural_finding_count,
        "approved_debt_count": sum(
            int(item["approved_debt"]["count"]) for item in file_items
        ),
        "semantic_review_count": sum(
            len(stack["semantic_reviews"]) for stack in stacks
        )
        + sum(int(item["semantic_reviews"]["count"]) for item in file_items),
    }


def agents_inventory(
    projects_root: pathlib.Path, codex_home: pathlib.Path, *,
    agent_texts: dict[pathlib.Path, str] | None = None,
) -> dict[str, object]:
    items = []
    repeated_lines: Counter[str] = Counter()
    agent_texts = ({path.resolve(): read_text(path) for path in iter_agents(projects_root, codex_home)}
                   if agent_texts is None else agent_texts)
    for path, text in agent_texts.items():
        bullets = [line.strip() for line in text.splitlines() if line.startswith("- ")]
        repeated_lines.update(bullets)
        items.append({"path": str(path), "instruction_bullets": len(bullets)})
    return {
        "count": len(items),
        "items": items,
        "repeated_rule_lines": [
            {"line": line, "count": count}
            for line, count in repeated_lines.most_common(30)
            if count > 1
        ],
    }


def gitignore_inventory(source_repo: pathlib.Path, definitions: Iterable[pathlib.Path]) -> dict[str, object]:
    """Check generated paths, including existing exceptions to directory rules."""
    paths = {".run-jitter-salt", "automation.toml.bck"}
    directories = {
        "automations/__pycache__": "helper.pyc",
        "automations/pc-cleanup/deleted-files": "report.txt",
        "deploy/__pycache__": "helper.pyc",
        "worktrees": "task/AGENTS.md",
    }
    for definition in definitions:
        folder = definition.parent.relative_to(source_repo).as_posix()
        paths.update((f"{folder}/memory.md", f"{folder}/automation.toml.bck"))
        directories[f"{folder}/downloads"] = "download.zip"
        directories[f"{folder}/__pycache__"] = "helper.pyc"
    for filename in ("dependabot-repository-queue-snapshot.json", "dependabot-repository-review.json",
                     "dependabot-repository-finalize.json", "local-checkout-sync.json"):
        paths.add(f"automations/global-dependencies-alerts-review/{filename}")

    # Git lists tracked files and visible untracked exceptions. Representative
    # filenames also cover missing output directories without creating anything.
    visible, error = run_git(source_repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard",
                             "--", "*.bck", ":(glob)automations/*/memory.md", *sorted(paths),
                             *(f"{folder}/" for folder in sorted(directories)))
    paths.update(f"{folder}/{sample}" for folder, sample in directories.items())
    unignored = None
    if error is None and visible is not None:
        try:
            unignored = sorted(set(filter(None, visible.split("\0"))) | (paths - ignored_git_paths(source_repo, paths)))
        except RuntimeError as exc:
            error = str(exc)
    path = source_repo / ".gitignore"
    return {"path": str(path), "exists": path.is_file(), "unignored_paths": unignored, "error": error}


def collect_overlong_d_rules(text: str, source: str, source_kind: str) -> list[dict[str, object]]:
    candidates = []
    for line_number, line in enumerate(text.splitlines(), start=1):
        if not D_RULE_RE.match(line):
            continue
        rule = line.strip()
        if len(rule) <= D_RULE_CHAR_LIMIT:
            continue
        candidates.append(
            {
                "source": source,
                "source_kind": source_kind,
                "line": line_number,
                "chars": len(rule),
                "text": rule[:360] + ("..." if len(rule) > 360 else ""),
            }
        )
    return candidates


def d_rule_brevity_inventory(
    automation_source_root: pathlib.Path,
    projects_root: pathlib.Path,
    codex_home: pathlib.Path,
    *, agent_texts: dict[pathlib.Path, str] | None = None,
    automation_documents: dict[pathlib.Path, dict[str, Any]] | None = None,
) -> dict[str, object]:
    candidates: list[dict[str, object]] = []
    sources_checked = 0

    automation_documents = ({path: tomllib.loads(read_text(path))
                             for path in sorted(automation_source_root.glob("*/automation.toml"))}
                            if automation_documents is None else automation_documents)
    for path, data in automation_documents.items():
        prompt = str(data.get("prompt", ""))
        sources_checked += 1
        candidates.extend(
            collect_overlong_d_rules(
                prompt,
                maybe_rel(path, automation_source_root),
                "automation_prompt",
            )
        )

    agent_texts = ({path.resolve(): read_text(path) for path in iter_agents(projects_root, codex_home)}
                   if agent_texts is None else agent_texts)
    for path, text in agent_texts.items():
        sources_checked += 1
        candidates.extend(collect_overlong_d_rules(text, str(path), "agents_file"))

    candidates.sort(
        key=lambda item: (
            -cast(int, item["chars"]),
            cast(str, item["source"]),
            cast(int, item["line"]),
        )
    )
    return {
        "char_limit": D_RULE_CHAR_LIMIT,
        "sources_checked": sources_checked,
        "candidate_count": len(candidates),
        "candidates": candidates,
    }


def resolve_automation_source_repo(args: argparse.Namespace) -> pathlib.Path:
    """Resolve the explicit source repo or its portable projects-root default."""
    explicit = getattr(args, "automation_source_repo", None)
    if explicit is not None:
        return pathlib.Path(explicit).resolve()
    return (pathlib.Path(args.projects_root).resolve() / "Codex-Automations").resolve()


def build_snapshot(args: argparse.Namespace) -> dict[str, object]:
    runtime_root = args.automation_root.resolve()
    source_repo = resolve_automation_source_repo(args)
    source_root = source_repo / "automations"
    projects_root, codex_home = args.projects_root.resolve(), args.codex_home.resolve()
    agent_texts = {path.resolve(): read_text(path) for path in iter_agents(projects_root, codex_home)}
    source_documents = {path: tomllib.loads(read_text(path))
                        for path in sorted(source_root.glob("*/automation.toml"))}
    runtime_inventory = automations_inventory(runtime_root, codex_home=codex_home)
    source_inventory = automations_inventory(source_root, documents=source_documents, codex_home=codex_home)
    return {
        "schema": "global-governance-consistency-audit/snapshot.v5",
        "generated_at": utc_now(),
        "automations": runtime_inventory,
        "automation_source": source_inventory,
        "automation_reasoning_effort": automation_reasoning_effort_inventory(
            runtime_inventory,
            source_inventory,
        ),
        "agents": agents_inventory(projects_root, codex_home, agent_texts=agent_texts),
        "agents_rule_graph": agents_rule_graph_inventory(
            projects_root, codex_home, agent_texts=agent_texts,
        ),
        "git": git_inventory(source_repo, projects_root, project_agents=[
            path for path in agent_texts if path != codex_home / "AGENTS.md"
        ]),
        "automation_gitignore": gitignore_inventory(source_repo, source_documents),
        "d_rule_brevity": d_rule_brevity_inventory(
            source_root,
            args.projects_root.resolve(),
            args.codex_home.resolve(),
            agent_texts=agent_texts, automation_documents=source_documents,
        ),
    }


def render_json(payload: dict[str, object], pretty: bool) -> str:
    """Render stable JSON for stdout, evidence files, and state fingerprints."""
    return json.dumps(
        payload,
        indent=2 if pretty else None,
        sort_keys=True,
        separators=None if pretty else (",", ":"),
    )


def snapshot_state_sha256(snapshot: dict[str, object]) -> str:
    """Hash inventoried state while excluding the intentionally volatile time."""
    stable_snapshot = dict(snapshot)
    stable_snapshot.pop("generated_at", None)
    serialized = render_json(stable_snapshot, pretty=False).encode("utf-8")
    return hashlib.sha256(serialized).hexdigest()


def write_evidence(
    evidence_output: pathlib.Path,
    snapshot: dict[str, object],
    pretty: bool,
) -> pathlib.Path:
    """Atomically replace only the caller-selected evidence file.

    The caller owns the path, its retention window, and cleanup. A sibling
    temporary file prevents partial evidence if serialization or writing fails.
    """
    resolved_output = evidence_output.expanduser().resolve()
    resolved_output.parent.mkdir(parents=True, exist_ok=True)
    evidence_text = render_json(snapshot, pretty=pretty) + "\n"
    temporary_path: pathlib.Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=resolved_output.parent,
            prefix=f".{resolved_output.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_path = pathlib.Path(handle.name)
            handle.write(evidence_text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, resolved_output)
    except BaseException:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise
    return resolved_output


def build_decision_payload(
    snapshot: dict[str, object],
    evidence_path: pathlib.Path,
) -> dict[str, object]:
    """Return counts and review targets without reopening inventoried files."""
    automations = cast(dict[str, Any], snapshot["automations"])
    automation_source = cast(dict[str, Any], snapshot["automation_source"])
    reasoning_effort = cast(
        dict[str, Any],
        snapshot["automation_reasoning_effort"],
    )
    agents = cast(dict[str, Any], snapshot["agents"])
    rule_graph = cast(dict[str, Any], snapshot["agents_rule_graph"])
    git = cast(dict[str, Any], snapshot["git"])
    automation_gitignore = cast(
        dict[str, Any],
        snapshot["automation_gitignore"],
    )
    d_rule_brevity = cast(dict[str, Any], snapshot["d_rule_brevity"])
    return {
        "schema": "global-governance-consistency-audit/decision.v3",
        "evidence_path": str(evidence_path),
        "evidence_schema": snapshot["schema"],
        "state_sha256": snapshot_state_sha256(snapshot),
        "review_clusters": build_review_clusters(snapshot),
        "counts": {
            "automations": automations["count"],
            "source_automations": automation_source["count"],
            "automation_reasoning_effort_mismatches": reasoning_effort[
                "mismatch_count"
            ],
            "duplicate_schedules": len(automations["duplicate_schedules"]),
            "agents": agents["count"],
            "repeated_rule_lines": len(agents["repeated_rule_lines"]),
            "structural_findings": rule_graph["structural_finding_count"],
            "semantic_reviews": rule_graph["semantic_review_count"],
            "approved_debt": rule_graph["approved_debt_count"],
            "git_repositories": git["count"],
            "dirty_git": git["dirty_count"],
            **({"unignored_generated_paths": len(automation_gitignore["unignored_paths"])}
               if automation_gitignore["unignored_paths"] is not None else {}),
            "d_rule_brevity_candidates": d_rule_brevity["candidate_count"],
        },
    }


def evidence_rows(value: object, field: str) -> list[dict[str, Any]]:
    """Reject malformed saved rows instead of silently dropping audit coverage."""
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise ValueError(f"{field} must be an array of objects")
    return value


def control_file_path(root: object, reference: object) -> str:
    """Join recorded paths lexically, including Windows evidence read elsewhere.

    No filesystem resolution is allowed here: saved evidence remains useful
    after its original checkout is unavailable. Inventory-relative paths never
    contain parent traversal.
    """
    if not isinstance(root, str) or not isinstance(reference, str) or not reference:
        raise ValueError("control paths require a root and nonempty reference")
    flavour = (
        pathlib.PureWindowsPath
        if pathlib.PureWindowsPath(root).is_absolute()
        else pathlib.PurePosixPath
    )
    base, relative = flavour(root), flavour(reference)
    if not base.is_absolute() or ".." in relative.parts:
        raise ValueError(f"invalid recorded control path: {root!r}, {reference!r}")
    return str(base / relative)


def build_review_clusters(snapshot: dict[str, Any]) -> dict[str, object]:
    """Project recorded review facts; preserve findings, IDs and approved debt.

    These are review candidates, not newly confirmed contradictions. Approval
    status stays separate from unresolved reviews, and automation controls are
    paired by their recorded relative path so a stale ID cannot hide a file.
    """
    graph = snapshot["agents_rule_graph"]
    rules: dict[str, dict[str, Any]] = {}
    for entry in evidence_rows(graph["files"], "agents_rule_graph.files"):
        history = entry["history"]
        row = {
            "path": entry["path"], "history_path": history["path"],
            "findings": evidence_rows(entry["findings"]["items"], "rule findings"),
            "history_findings": evidence_rows(history["findings"], "history findings"),
            "reviews": evidence_rows(entry["semantic_reviews"]["items"], "rule reviews"),
            "approved_debt": evidence_rows(entry["approved_debt"]["items"], "approved debt"),
            "relation_reviews": [], "stack_findings": [], "cycles": [],
        }
        rules[entry["path"]] = row
    for stack in evidence_rows(graph["stacks"], "agents_rule_graph.stacks"):
        row = rules[stack["path"]]
        for source_field, target_field in (
            ("semantic_reviews", "relation_reviews"),
            ("findings", "stack_findings"), ("cycles", "cycles"),
        ):
            row[target_field] = evidence_rows(stack[source_field], f"stack {source_field}")
    flagged_rules = [
        row for row in rules.values()
        if any(row[key] for key in (
            "findings", "history_findings", "reviews", "approved_debt",
            "relation_reviews", "stack_findings", "cycles",
        ))
    ]
    sections = {"source": snapshot["automation_source"], "runtime": snapshot["automations"]}
    controls: dict[str, dict[str, dict[str, Any] | None]] = {}
    fields = (
        "id", "name", "status", "schedule", "model", "reasoning_effort",
        "cwds", "helper_refs", "control_refs", "artifact_refs",
        "memory_refs",
        "prompt_sha256", "helper_fingerprints",
    )
    for scope, section in sections.items():
        by_path = {}
        for entry in evidence_rows(section["items"], f"{scope} automations"):
            path = entry["path"]
            if path in by_path:
                raise ValueError(f"duplicate {scope} automation path: {path}")
            by_path[path] = entry
            row = controls.setdefault(path, {"source": None, "runtime": None})
            row[scope] = entry
    pairs = []
    for path, entries in sorted(controls.items()):
        source, runtime = entries["source"], entries["runtime"]
        present = source or runtime
        assert present is not None  # Each pair originates from an inventory row.
        row = {
            "id": present["id"],
            "source_path": control_file_path(sections["source"]["root"], path) if source else None,
            "runtime_path": control_file_path(sections["runtime"]["root"], path) if runtime else None,
            "differences": {
                field: {"source": source.get(field) if source else None,
                        "runtime": runtime.get(field) if runtime else None}
                for field in fields
                if source is None or runtime is None or source.get(field) != runtime.get(field)
            },
            "unresolved_helpers": {
                scope: entry.get("helper_errors", {})
                for scope, entry in entries.items() if entry and entry.get("helper_errors")
            },
        }
        pairs.append(row)
    mismatches = []
    for entry in evidence_rows(snapshot["automation_reasoning_effort"]["mismatches"], "effort mismatches"):
        section = sections[entry["scope"]]
        mismatches.append({**entry, "path": control_file_path(section["root"], entry["path"])})
    return {
        "rules": flagged_rules,
        "automation_controls": pairs,
        "models": {scope: section["models"] for scope, section in sections.items()},
        "effort_mismatches": mismatches,
        "duplicate_schedules": {
            scope: {schedule: [entry["id"] for entry in section["items"]
                               if entry["schedule"] == schedule]
                    for schedule in section["duplicate_schedules"]}
            for scope, section in sections.items()
        },
        "automation_gitignore": snapshot["automation_gitignore"],
        "d_rule_brevity": snapshot["d_rule_brevity"]["candidates"],
        "repeated_rule_lines": snapshot["agents"]["repeated_rule_lines"],
        "git": [entry for entry in snapshot["git"]["items"]
                if not entry["is_git_repo"] or entry.get("dirty")
                or entry.get("errors") or entry.get("active_release_branch")
                or entry.get("release_local_commits_outside_main")],
    }


def summarize_evidence(path: pathlib.Path) -> dict[str, object]:
    """Read one caller-owned snapshot; never scan projects or write artifacts."""
    snapshot = json.loads(read_text(path))
    if not isinstance(snapshot, dict) or snapshot.get("schema") != "global-governance-consistency-audit/snapshot.v5":
        raise ValueError("expected global-governance-consistency-audit/snapshot.v5 object")
    for field in ("automations", "automation_source"):
        if not isinstance(snapshot[field]["duplicate_schedules"], dict):
            raise ValueError(f"{field}.duplicate_schedules must be an object")
    payload = build_decision_payload(snapshot, path.absolute())
    counts = cast(dict[str, int], payload["counts"])
    if any(type(count) is not int or count < 0 for count in counts.values()):
        raise ValueError("snapshot counts must be nonnegative integers")
    return payload


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex-home", type=pathlib.Path, default=default_codex_home())
    parser.add_argument("--automation-root", type=pathlib.Path, default=default_codex_home() / "automations")
    parser.add_argument(
        "--automation-source-repo",
        type=pathlib.Path,
        help="Automation source repository; defaults to <projects-root>/Codex-Automations.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--projects-root", type=pathlib.Path)
    mode.add_argument(
        "--summarize-evidence", type=pathlib.Path,
        help="Return counts, flagged rules and absolute control paths from saved evidence without scanning.",
    )
    parser.add_argument(
        "--evidence-output",
        type=pathlib.Path,
        help=(
            "Atomically write full snapshot evidence to this path and emit "
            "only the compact decision payload."
        ),
    )
    parser.add_argument("--pretty", action="store_true")
    args = parser.parse_args()
    if args.summarize_evidence is not None and args.evidence_output is not None:
        parser.error("--summarize-evidence cannot be combined with --evidence-output")
    return args


def main() -> int:
    args = parse_args()
    if args.summarize_evidence is not None:
        try:
            payload = summarize_evidence(args.summarize_evidence)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            print(f"summarize-evidence failed for {args.summarize_evidence}: {exc}", file=sys.stderr)
            return 1
        print(render_json(payload, pretty=args.pretty))
        return 0
    snapshot = build_snapshot(args)
    if args.evidence_output is None:
        payload = snapshot
    else:
        evidence_path = write_evidence(
            args.evidence_output,
            snapshot,
            pretty=args.pretty,
        )
        payload = build_decision_payload(snapshot, evidence_path)
    print(render_json(payload, pretty=args.pretty))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
