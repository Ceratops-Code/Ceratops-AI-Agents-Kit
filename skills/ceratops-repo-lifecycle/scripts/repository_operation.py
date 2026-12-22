#!/usr/bin/env python3
"""Execute repository-owned SDLC capabilities with exact argv and local check barriers.

YAML locations identify operations; their category distinguishes validation from
mutation. Lifecycle callers own timing and choose operation IDs. This runner
prepares the whole batch, runs validation and tests as separate selected stages,
before delivery, stopping on unsuccessful exit codes. CI never dispatches skill
handoffs. Skill callers resolve installed action bindings, keeping implementations
out of repository declarations. Declared build prerequisites run before dependent builds and delivery.
Successful steps may return bounded schema-tagged JSON results; their domain
status is preserved separately from command completion and checkpointed by callers.
"""

from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

import execute_skill_actions
import reuse_operation_checks
import sdlc_results
import store_artifacts
from ceratops_repo_compatibility_engine.sdlc_contract_validation import (
    DEPLOY_ARTIFACT_INPUTS,
    DEPLOY_TOKEN,
    SdlcContractError,
    deliverable_source_files,
    load_contract,
    operation_entries,
    operation_prerequisites,
)
from ceratops_repo_compatibility_engine.sdlc_contract_validation import (
    operation_category as contract_operation_category,
)
from execute_worktree_build import execute_build
from github_pr_workflow.command import (
    CommandError,
    completed_operation_report_ids,
    failure_excerpt,
    project_task_temp_root,
    release_lock_module,
    remove_resolved_failures,
    report_failure,
    report_phase,
    run_progress_command,
    update_failure_export,
    write_operation_report,
)
from read_check_environment import _substitute_command_parameters
from retain_check_results import check_inputs_match_for_reuse
from run_build_operations import build_operation_context as build_operation_context
from run_build_operations import execute_sdlc_operations
from sdlc_results import StepResultError, capture_step_result
from store_artifacts import (
    OperationError,
)

# Public storage types and reader; storage remains their implementation owner.
RecoveryRequired = store_artifacts.RecoveryRequired

DEFAULT_CONTRACT = pathlib.Path(".ceratops/sdlc/sdlc.yml")
PARAMETER_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
FAILURE_TAIL_LINES = 8
FAILURE_TAIL_CHARS = 4096
FAILED_STATUSES = frozenset(
    {
        "operation_failed",
        "validation_failed",
        "tests_failed",
        "result_invalid",
        "state_changed",
        "handoff_required",
        "error",
    }
)
MUTATION_CATEGORIES = frozenset({"build", "deploy-local", "publish"})
PROMOTION_RECHECK_EXEMPT_UNTIL_COMMIT_EVIDENCE_REDESIGN = frozenset(
    {"Codex-Desktop-App-Code", "Codex-Desktop-App-Patcher"}
)


@dataclass(frozen=True)
class OperationRequest:
    """Select one YAML location and its exact parameter policy."""

    operation: str
    parameters: Mapping[str, str] | None = None
    parameters_if_declared: Mapping[str, str] | None = None
    if_declared: bool = False


@dataclass(frozen=True)
class PreparedStep:
    """One bounded command or structured lifecycle handoff."""

    position: int | str
    argv: tuple[str, ...] | None
    cwd: pathlib.Path
    handoff: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class PreparedOperation:
    """A validated operation bound to the commit observed during preparation."""

    repo_root: pathlib.Path
    operation: str
    category: str
    commit: str | None
    steps: tuple[PreparedStep, ...]
    prerequisites: Mapping[str, Any]
    no_op_reason: str | None = None
    handoff_mode: str = "skill"
    contract_path: pathlib.Path | None = None
    parameters: tuple[tuple[str, str], ...] = ()
    test_context: Mapping[str, str] | None = None
    result_schema: str | None = None
    check_results: dict[str, Any] | None = None
    qualification_level: str = "alpha"
    source_input_paths: tuple[str, ...] | None = None
    result_commit_field: str | None = None
    mcp_source: str | None = None
    check_group: str | None = None
    check_phase: str | None = None
    selected_artifacts: Mapping[str, list[str]] | None = None
    build_check_artifacts: Mapping[str, dict[str, list[str]]] | None = None
    build_source_files: tuple[str, ...] = ()
    build_target: str | None = None
    build_details: Mapping[str, Any] | None = None
    automatic_check: bool = False
    current_version: str | None = None
    version_explicit: bool = False
    deploy_from_build: bool = False
    installation: Mapping[str, Any] | None = None
    build_receipt_file: pathlib.Path | None = None
    deferred_parameters: tuple[str, ...] = ()
    check_answers: Mapping[str, Any] | None = None

    @property
    def artifact_references(self) -> tuple[str, ...]:
        if self.category == "build":
            return tuple(self.prerequisites.get("build-uses-artifacts", ()))
        groups = self.prerequisites.get(f"{self.category}-uses-artifacts", {})
        return tuple(groups.get(self.operation, ()))

    @property
    def build_check_references(self) -> Mapping[str, list[str]]:
        return self.prerequisites.get("during-build-checks-uses-artifacts", {})

    @property
    def build_check_groups(self) -> tuple[str, ...]:
        return tuple(location.rsplit(".", 1)[-1] for location in self.build_check_references)

    def mcp_package_records(self) -> dict[str, Any]:
        """Collect the package installation needs, following its package order edges."""
        if self.mcp_source is None or self.category != "deploy-local":
            return {}
        records = self.prerequisites.get("deliverables", {})
        packages: dict[str, Any] = {}
        pending = list(self.prerequisites.get("build-after", []))
        while pending:
            reference = pending.pop(0)
            if not reference.startswith("deliverables.packages."):
                continue
            name = reference.rsplit(".", 1)[-1]
            if name not in packages:
                packages[name] = records[reference]
                pending.extend(records[reference].get("build-after", []))
        return packages

    def with_artifacts(self, available: Mapping[str, list[str]]) -> PreparedOperation:
        """Bind the accepted files this command can use, including its installation packages."""
        references = set(self.artifact_references)
        references.update(f"deliverables.packages.{name}" for name in self.mcp_package_records())
        if self.category in {"deploy-local", "publish", "verify-publish"}:
            # Delivery commands can consume their own outputs and the packages
            # prepared for them. Build and check inputs keep their declared scope.
            references.add(self.operation.rsplit(".actions.", 1)[0])
            references.update(self.prerequisites.get("build-after", ()))
        return replace(
            self,
            selected_artifacts={ref: available[ref] for ref in sorted(references) if ref in available},
            build_check_artifacts={
                group: {ref: available[ref] for ref in refs if ref in available}
                for group, refs in self.build_check_references.items()
            },
        )


def operation_category(operation: str) -> str:
    """Validate a complete versioned YAML location and return its category."""

    try:
        return contract_operation_category(operation)
    except SdlcContractError as exc:
        raise OperationError(str(exc)) from exc




def read_repository_contract(
    repo_root: pathlib.Path,
    contract_path: pathlib.Path | None = None,
) -> Mapping[str, Any]:
    """Read the required repository SDLC file; never invent an empty declaration."""

    selected = contract_path or DEFAULT_CONTRACT
    lexical = repo_root / selected
    resolved = lexical.resolve()
    if not resolved.is_relative_to(repo_root) or lexical.is_symlink():
        raise OperationError("SDLC contract must be a file inside the repository.")
    if not resolved.is_file():
        raise OperationError(f"Required SDLC contract is missing or is not a file: {selected}")
    try:
        return load_contract(resolved, repo_root=repo_root)
    except (SdlcContractError, OSError) as exc:
        raise OperationError(f"Could not read SDLC contract {selected}: {exc}") from exc


def parse_parameters(values: Sequence[str]) -> dict[str, str]:
    """Parse unique nonempty name=value parameters without shell expansion."""

    result: dict[str, str] = {}
    for value in values:
        name, separator, parameter = value.partition("=")
        if not separator or PARAMETER_NAME_RE.fullmatch(name) is None or not parameter:
            raise OperationError("SDLC parameters must use name=value.")
        if name in result:
            raise OperationError(f"Duplicate SDLC parameter: {name}")
        result[name] = parameter
    return result


def _collect_operation_parameters(
    selected: Mapping[str, Any],
    request: OperationRequest,
    *, require_all: bool = True,
) -> dict[str, str]:
    """Collect caller values; accepted-package selectors are optional until Build finishes."""
    declared = set(selected.get("parameters", []))
    deployment = request.operation.endswith(".actions.deploy")
    builtins = declared & DEPLOY_ARTIFACT_INPUTS if deployment else set()
    selectors = {"version", "tag", "target"} if builtins else set()
    if deployment:
        builtins.update(declared & {"temporary_root"})
    allowed = (declared - builtins) | selectors
    supplied = dict(request.parameters or {})
    conditional = dict(request.parameters_if_declared or {})
    duplicated = sorted(set(supplied) & set(conditional))
    if duplicated:
        raise OperationError(
            "Parameter supplied more than once: " + ", ".join(duplicated)
        )
    supplied.update(
        (name, value) for name, value in conditional.items() if name in allowed
    )
    missing = sorted(declared - supplied.keys() - builtins - selectors)
    extra = sorted(set(request.parameters or {}) - allowed)
    if (missing and require_all) or extra:
        detail = []
        if missing and require_all:
            detail.append("missing " + ", ".join(missing))
        if extra:
            detail.append("unexpected " + ", ".join(extra))
        raise OperationError(f"{request.operation}: SDLC parameter mismatch: " + "; ".join(detail))
    if any(not isinstance(value, str) or not value.strip() for value in supplied.values()):
        raise OperationError("SDLC parameter values must be nonempty strings.")
    return supplied


def _working_directory(repo_root: pathlib.Path, raw: str) -> pathlib.Path:
    cwd = (repo_root / raw).resolve(strict=True)
    if not cwd.is_dir() or not cwd.is_relative_to(repo_root):
        raise OperationError("SDLC step cwd must be a directory inside the repository.")
    return cwd


def _prepared_step(
    repo_root: pathlib.Path,
    step: Mapping[str, Any],
    position: int,
    parameters: Mapping[str, str],
    *, deployment: bool = False,
) -> PreparedStep:
    """Bind one schema-validated step without dispatching lifecycle work."""

    if "handoff" in step:
        return PreparedStep(position, None, repo_root, dict(step["handoff"]))
    if deployment:
        # Expand each token once. Paths, quotes and shell punctuation are data
        # inside the original argv element, never a new command line.
        expanded = []
        for argument in step["run"]:
            parts = DEPLOY_TOKEN.split(argument)
            for index in range(1, len(parts), 2):
                parts[index] = parameters[parts[index]]
            expanded.append("".join(parts))
        argv = tuple(expanded)
    else:
        argv = _substitute_command_parameters(step["run"], parameters, error_type=OperationError)
    return PreparedStep(
        step.get("id", position),
        argv,
        _working_directory(repo_root, step.get("cwd", ".")),
    )


def repository_commit(repo_root: pathlib.Path) -> str | None:
    """Return HEAD for a Git worktree, or None for standalone capability use."""

    result = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def require_clean_commit(repo_root: pathlib.Path, commit: str) -> None:
    """Prevent a checked commit from authorizing different or uncommitted content."""

    if repository_commit(repo_root) != commit:
        raise OperationError(
            "Repository HEAD changed; validate the new commit before continuing."
        )
    status = subprocess.run(
        ["git", "-C", str(repo_root), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    if status.returncode or status.stdout.strip():
        raise OperationError(
            "Repository must be clean at the checked commit before continuing."
        )


def prepare_operations(
    repo_root: pathlib.Path,
    requests: Sequence[OperationRequest],
    contract_path: pathlib.Path | None = None,
    *,
    context: str = "skill",
    artifacts: Mapping[str, list[str]] | None = None,
    accepted_builds: Sequence[Mapping[str, Any]] = (),
    accepted_revision: str | None = None,
    defer_deploy_inputs: bool = False,
    defer_build_parameters: bool = False,
) -> list[PreparedOperation]:
    """Prepare declared commands, arguments and working directories.

    The existing temp-base settings supply {temporary_root} as
    <repo-parent>/tmp/<primary-repo>/<checkout-name>. Preparation creates no
    scratch folders; the test runner owns per-run allocation and cleanup.
    Results and JUnit keep their independently declared output locations.
    """

    if context not in {"skill", "ci"}:
        raise OperationError("Unknown SDLC execution context")
    root = repo_root.expanduser().resolve(strict=True)
    contract = read_repository_contract(root, contract_path)
    entries = operation_entries(contract)
    commit = repository_commit(root)
    if accepted_revision is not None and commit != accepted_revision:
        raise OperationError("The deployment checkout no longer contains the accepted promotion at HEAD.")
    prepared: list[PreparedOperation] = []
    included: dict[str, OperationRequest] = {}
    temporary_root: pathlib.Path | None = None
    for request in requests:
        category = operation_category(request.operation)
        locations = [name for name in entries if name == request.operation or name.startswith(request.operation + ".check-groups.")]
        if not locations:
            if not request.if_declared:
                raise OperationError(f"SDLC operation is not declared: {request.operation}")
            prepared.append(PreparedOperation(root, request.operation, category, commit, (), {}, "operation_not_declared"))
        for location in locations:
            if location in included and category not in {"deploy-local", "publish", "verify-publish"}:
                previous = included[location]
                if (previous.parameters, previous.parameters_if_declared) != (request.parameters, request.parameters_if_declared):
                    raise OperationError(f"Repeated operation has different parameters: {location}")
                continue
            included[location] = request
            selected = entries[location]
            defer_builder = defer_build_parameters and category == "build"
            parameters = _collect_operation_parameters(selected, request, require_all=not defer_builder)
            deferred_parameters = tuple(sorted(set(selected.get("parameters", [])) - parameters.keys()))
            deployment = category == "deploy-local"
            declared = set(selected.get("parameters", []))
            deploy_from_build = deployment and bool(DEPLOY_ARTIFACT_INPUTS & declared)
            installation: dict[str, Any] | None = None
            available = dict(artifacts or {})
            build_receipt_file = None
            derived_parameters: dict[str, str] = {}
            if deploy_from_build and not defer_deploy_inputs:
                reference = location.rsplit(".actions.", 1)[0]
                if reference + ".actions.build" not in entries:
                    producers = operation_prerequisites(contract, location)["build-after"]
                    if len(producers) != 1:
                        raise OperationError(f"{location} requires a single accepted artifact producer.")
                    reference = producers[0]
                target = parameters.get("target")
                key = sdlc_results.artifact_storage_key(deliverable=reference)
                records = [record for record in accepted_builds
                           if record["operation"] == reference + ".actions.build"
                           and (target is None or record["identity"]["target"] == target)]
                if accepted_revision is not None and not records and not parameters.keys() & {"version", "tag"}:
                    # A fresh Promote has no in-memory build selection. Use
                    # the same committed beta receipts as Build, restricted
                    # to this accepted checkout and this command's producer.
                    for saved in sdlc_results.select_build_check_summaries(
                        root, unit=key, target=target, qualification_level="beta", require_package_level=True,
                    ):
                        receipt = saved["receipt"]
                        if receipt["commandsAndSettings"]["operation"] == reference + ".actions.build":
                            records.append({"tag": saved["tag"], "identity": receipt["identity"]})
                if len(records) > 1:
                    raise OperationError(f"More than one accepted build supplied for {reference} on {target}.")
                record = records[0] if records else None
                tag = parameters.get("tag")
                version = parameters.get("version")
                if record is not None:
                    if ((tag is not None and tag != record["tag"])
                            or (version is not None and version != record["identity"]["version"])):
                        raise OperationError(f"Requested deploy version differs from the accepted build of {reference}.")
                    tag = record["tag"]
                    version = record["identity"]["version"]
                elif tag is not None:
                    prefix = key + "/"
                    if not tag.startswith(prefix) or (version is not None and tag != prefix + version):
                        raise OperationError(f"Deploy tag does not identify the requested version of {reference}.")
                    version = tag[len(prefix):]
                if version is None:
                    raise OperationError(f"Deploy requires an explicit version or tag for {reference}.")
                if not store_artifacts.FULL_VERSION_RE.fullmatch(version):
                    raise OperationError(f"Invalid deploy version: {version}")
                tag = tag or key + "/" + version
                if record is None:
                    # Find the exact version in this checkout's committed
                    # records, then use its own Git reference for the tag.
                    directory = f".ceratops/build/{tag}"
                    paths = sdlc_results._result_git(
                        root, "ls-tree", "-r", "-z", "--name-only", "HEAD",
                        "--", f":(literal){directory}",
                    ).decode().split("\0")
                    paths = [path for path in paths if path == f"{directory}/build_receipt.json" or (
                        path.endswith("/build_receipt.json") and path.count("/") == directory.count("/") + 2
                        and (target is None or path == f"{directory}/{target}/build_receipt.json"))]
                    if len(paths) != 1:
                        raise OperationError(f"Deploy receipt is missing or ambiguous for {tag} on {target}.")
                    saved = sdlc_results.read_build_check_summary(root, tag, paths[0])
                    identity = saved["receipt"]["identity"]
                else:
                    identity = record["identity"]
                if (identity.get("storageKey") != key or identity["version"] != version
                        or (target is not None and identity["target"] != target)):
                    raise OperationError(f"Deploy receipt belongs to a different deliverable or target: {reference}.")
                accepted = sdlc_results.read_artifact_receipt_chain(root, tag=tag, expected=identity)
                receipt = accepted.build_receipt.value
                if receipt["commandsAndSettings"]["operation"] != reference + ".actions.build":
                    raise OperationError(f"Deploy receipt does not belong to {reference}.")
                package = accepted.installation_artifact
                if package is None and len(accepted.artifacts) == 1:
                    package = accepted.artifacts[0]
                if "artifact_path" in declared and package is None:
                    raise OperationError(f"Build {tag} has no unambiguous deployment artifact.")
                supplied_files = (artifacts or {}).get(reference)
                if supplied_files is not None and {str((root / name).resolve()) for name in supplied_files} != {
                        str(path.resolve()) for path in accepted.artifacts}:
                    raise OperationError(f"Deploy files differ from the accepted receipt for {reference}.")
                available[reference] = [str(path) for path in accepted.artifacts]
                installation = {
                    "operation": location, "tag": tag, "version": version, "target": identity["target"],
                    "artifact_receipt": str(accepted.receipt_path),
                    "installer_dependencies": [str(path) for path in accepted.dependencies],
                }
                if package is not None:
                    installation["artifact_path"] = str(package)
                if "destination" in parameters:
                    installation["destination"] = str((root / parameters["destination"]).resolve())
                derived_parameters = {name: json.dumps(value, ensure_ascii=False) if isinstance(value, list) else value
                                      for name, value in installation.items() if name in declared}
                if "artifacts" in declared:
                    derived_parameters["artifacts"] = json.dumps({reference: available[reference]}, ensure_ascii=False)
            group = location.split(".check-groups.", 1)[1] if ".check-groups." in location else None
            command_parameters = {**parameters, **derived_parameters}
            if not deployment:
                command_parameters["artifacts"] = "{artifacts}"
            if defer_builder:
                command_parameters.update({name: "{" + name + "}" for name in deferred_parameters})
            arguments = {arg for step in selected.get("steps", []) for arg in step.get("run", [])}
            if {"{temporary_root}", "{build_receipt}"} & arguments or (deployment and "temporary_root" in declared):
                if temporary_root is None:
                    # Linked worktrees share the primary repository's temp base;
                    # their own folder names keep test scratch in separate tasks.
                    primary = store_artifacts._git_common_path(root).parent
                    temporary_root = project_task_temp_root(primary) / root.name
                    if (temporary_root.resolve() != temporary_root
                            or temporary_root.is_relative_to(root) or root.is_relative_to(temporary_root)
                            or (temporary_root.exists() and not temporary_root.is_dir())):
                        raise OperationError("Test temporary root must be an unredirected directory outside the checkout: "
                                             + str(temporary_root))
                command_parameters["temporary_root"] = str(temporary_root)
                if "{build_receipt}" in arguments:
                    target = parameters.get("target", "default")
                    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", target):
                        target = hashlib.sha256(target.encode()).hexdigest()
                    build_receipt_file = temporary_root / f"_build-receipt-{location}-{target}.json"
                    command_parameters["build_receipt"] = str(build_receipt_file)
            if group:
                command_parameters["check_group"] = group
            deferred = deploy_from_build and defer_deploy_inputs
            if deployment and not deferred and (missing := declared - command_parameters.keys()):
                raise OperationError(f"{location}: missing " + ", ".join(sorted(missing)))
            steps = () if deferred else tuple(
                _prepared_step(root, step, position, command_parameters, deployment=deployment)
                for position, step in enumerate(selected.get("steps", []), 1))
            prerequisites = operation_prerequisites(contract, location)
            owner = location.split(".actions.", 1)[0].split(".")
            deliverable = contract["deliverables"][owner[1]][owner[2]] if len(owner) == 3 else {}
            item = PreparedOperation(
                root, location, category, commit, steps, prerequisites, selected.get("no-op"),
                context, contract_path, tuple(sorted(parameters.items())),
                result_schema=selected.get("result-schema"), check_results=selected.get("result-reusal"),
                result_commit_field=selected.get("result-commit-field"),
                mcp_source=deliverable.get("root-dir") if owner[:2] == ["deliverables", "mcp-servers"] else None,
                check_group=group,
                deploy_from_build=deploy_from_build, installation=installation,
                deferred_parameters=deferred_parameters, build_receipt_file=build_receipt_file,
                check_phase=category.removesuffix("-checks") if category in {"pre-build-checks", "post-build-checks"} else None,
                build_source_files=tuple(deliverable_source_files(root, deliverable))
                if category == "build" and commit else (),
            )
            prepared.append(item.with_artifacts(available))
    if any(item.result_commit_field for item in prepared[:-1]):
        raise OperationError("A build returning its final commit must be the last selected operation.")
    return prepared


def validation_operations(
    repo_root: pathlib.Path,
    selected_operations: Sequence[str] = (),
    explicit: Sequence[str] | None = None,
    contract_path: pathlib.Path | None = None,
) -> list[str]:
    """Return repository and requested deliverable groups in execution order."""

    contract = read_repository_contract(repo_root, contract_path)
    if explicit is not None:
        for operation in explicit:
            if operation_category(operation) not in {
                "pre-build-checks",
                "post-build-checks",
            }:
                raise OperationError(
                    "Check requests must name pre-build-checks or post-build-checks groups."
                )
    selected_deliverables = {
        tuple(operation.split(".")[1:3])
        for operation in (*selected_operations, *(explicit or ()))
        if operation.startswith("deliverables.")
    }
    entries = operation_entries(contract)
    automatic = [
        operation
        for operation in entries
        if operation_category(operation)
        in {"pre-build-checks", "post-build-checks"}
        and (
            operation.startswith("repository.")
            or tuple(operation.split(".")[1:3]) in selected_deliverables
            or not selected_deliverables
        )
    ]
    # In the current format an explicit selection can order checks, but cannot
    # bypass a selected deliverable's tests or repository-level prerequisites.
    selected = list(dict.fromkeys([*(explicit or []), *automatic]))
    return sorted(selected, key=lambda item: operation_category(item) == "post-build-checks")


def _bounded_tail(value: str | None) -> list[str]:
    return (value or "")[-FAILURE_TAIL_CHARS:].splitlines()[-FAILURE_TAIL_LINES:]


def require_build_result_commit(prepared: PreparedOperation, captured: Mapping[str, Any]) -> str:
    """Bind a declared native build result to a clean descendant of its input HEAD.

    This accepts only a terminal build's reported Git effect. It neither grants
    the new commit the input commit's test acceptance nor authorizes later steps.
    A fresh invocation reads current Git state after an interrupted producer.
    """
    result = captured.get("result", {})
    commit = result.get(prepared.result_commit_field)
    if (prepared.category != "build" or not prepared.commit
            or result.get("status") not in {"OK", "passed"}
            or not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit)):
        raise StepResultError("Declared build result must report a successful terminal status and exact final Git commit.")
    try:
        require_clean_commit(prepared.repo_root, commit)
    except OperationError as exc:
        raise StepResultError(f"Reported build commit does not match clean HEAD: {exc}") from exc
    argv = ["git", "-C", str(prepared.repo_root), "merge-base", "--is-ancestor", prepared.commit, commit]
    ancestry = subprocess.run(argv, capture_output=True, text=True, check=False)
    if ancestry.returncode != 0:
        raise StepResultError(
            f"Reported build commit is not a descendant of the prepared commit; "
            f"invocation={argv!r}; exit={ancestry.returncode}; "
            f"stdout={ancestry.stdout or '<absent>'}; stderr={ancestry.stderr or '<absent>'}"
        )
    return commit


def execute_prepared_operation(
    prepared: PreparedOperation, *, report_directory: pathlib.Path | None = None,
    diagnostic_owner: tuple[pathlib.Path, str] | None = None,
    successful_results: Any = (),
) -> dict[str, object]:
    """Run one operation; callers choose prerequisites and diagnostic ownership.

    The optional owner names the requesting worktree/action when the command
    runs in another checkout. No tests are selected or repeated for reporting.
    """

    results_owner = None
    result_value = None
    try:
        base: dict[str, object] = {
            "operation": prepared.operation,
            "commit": prepared.commit,
            "qualification_level": prepared.qualification_level,
            "parameters": dict(prepared.parameters),
            "steps": [],
        }
        if prepared.deploy_from_build and prepared.installation is None:
            raise OperationError("Deploy has no accepted package; prepare it after Build completes.")
        if prepared.installation is not None:
            base["installation"] = dict(prepared.installation)
        if prepared.check_group is not None:
            base["check_group"] = prepared.check_group
        failure_id = prepared.operation
        owner_root, action = diagnostic_owner or (prepared.repo_root, "operation")
        report_options = {
            "report_directory": report_directory, "repo_root": owner_root,
            "action": action, "failure_id": failure_id,
            "successful_results": successful_results, "output_root": prepared.repo_root,
        }
        remove_resolved_failures(base, report_directory=report_directory,
                                 repo_root=owner_root, action=action, resolved_failures=())
        if prepared.test_context is not None:
            base["test_context"] = dict(prepared.test_context)
        if prepared.prerequisites and any(prepared.prerequisites.values()):
            base["prerequisites"] = dict(prepared.prerequisites)
        if prepared.no_op_reason is not None:
            return {**base, "status": "no_op", "reason": prepared.no_op_reason}
        if prepared.result_commit_field and not re.fullmatch(r"[0-9a-f]{40}", prepared.commit or ""):
            return report_failure({**base, "status": "result_invalid", "message":
                f"A commit-reporting build requires an existing 40-character Git HEAD in {prepared.repo_root}."}, **report_options)
        report_phase(prepared.operation, enabled=report_directory is not None)
        if repository_commit(prepared.repo_root) != prepared.commit:
            return report_failure({
                **base,
                "status": "state_changed",
                "message": "HEAD changed after preparation.",
            }, **report_options)
        try:
            if prepared.check_answers is not None and not isinstance(prepared.check_answers, Mapping):
                raise ValueError("Check answers must be a JSON object keyed by the decision ID.")
            if prepared.check_results is not None:
                results_owner = reuse_operation_checks.CheckResultStore(prepared.repo_root).current
                results_owner.rewrite_current_results()
            if prepared.check_group is not None or prepared.category == "build":
                missing = set(prepared.artifact_references) - set(prepared.selected_artifacts or {})
                for group, references in prepared.build_check_references.items():
                    missing.update(set(references) - set((prepared.build_check_artifacts or {}).get(group, {})))
                if missing:
                    raise ValueError(f"Required artifacts are not ready for {prepared.operation}: " + ", ".join(sorted(missing)))
                measured = reuse_operation_checks.artifact_inputs(prepared.repo_root, dict(prepared.selected_artifacts or {}))
                if measured and prepared.check_group and prepared.check_results is None:
                    # A plain check has no reusable input group. Keep the files
                    # handed to this execution for the pending build receipt.
                    base["artifact_inputs"] = measured
                for files in (prepared.build_check_artifacts or {}).values():
                    reuse_operation_checks.artifact_inputs(prepared.repo_root, files)
            # Decide from current inputs and results only when this check is
            # about to run; earlier operations may have changed either one.
            check_plan = reuse_operation_checks.decide_check_reuse(prepared)
            if check_plan is not None:
                if check_plan.decision["decision"] == "reuse":
                    check_plan.store.current.remove_deleted("check-decision", {prepared.operation}, {
                        "target": prepared.build_target or dict(prepared.parameters).get("target"),
                        "qualificationLevel": prepared.qualification_level,
                    })
                    result = check_plan.reused_result(prepared)
                    if prepared.check_group:
                        result["check_group"] = prepared.check_group
                    remove_operation_failures(
                        result, report_directory=report_directory,
                        diagnostic_owner=(owner_root, action),
                    )
                    return result
                base.update(check_decision="executed", check_reason=check_plan.decision["reason"])
            pending_decision = None
            answer = None
            decision_target = {"target": prepared.build_target or dict(prepared.parameters).get("target"),
                               "qualificationLevel": prepared.qualification_level}
            if check_plan is not None:
                pending_decision = next((record for record in check_plan.store.current.records("check-decision", target=decision_target)
                                         if record["operation"] == prepared.operation), None)
                if pending_decision is not None:
                    if not check_inputs_match_for_reuse(
                        pending_decision["inputs"], check_plan.context,
                    ):
                        check_plan.store.current.remove_deleted("check-decision", {prepared.operation}, decision_target)
                        base["answer_not_applied"] = "The check's package or inputs changed; a fresh check result is required."
                        pending_decision = None
                    elif pending_decision["decision_id"] not in (prepared.check_answers or {}):
                        return {**base, **{key: value for key, value in pending_decision.items() if key != "inputs"},
                                "status": "decision_required"}
                    else:
                        answer = {"decision_id": pending_decision["decision_id"],
                                  "answer": (prepared.check_answers or {})[pending_decision["decision_id"]]}
                        sdlc_results.jsonschema.Draft202012Validator(pending_decision["answer_schema"]).validate(answer["answer"])
        except (OSError, ValueError, sdlc_results.jsonschema.exceptions.ValidationError) as exc:
            return report_failure({**base, "status": "result_invalid", "message": str(exc)}, **report_options)
        completed: list[int | str] = []
        step_results: list[dict[str, Any]] = []
        operation_records_check = (prepared.check_results is not None
                                   and not prepared.check_results.get("command-reports-results", False))
        if prepared.build_receipt_file is not None:
            # One build runs per checkout. A fresh attempt discards its abandoned report.
            prepared.build_receipt_file.parent.mkdir(parents=True, exist_ok=True)
            prepared.build_receipt_file.unlink(missing_ok=True)
        for step in prepared.steps:
            if step.handoff is not None:
                if prepared.commit and prepared.category in MUTATION_CATEGORIES:
                    try:
                        require_clean_commit(prepared.repo_root, prepared.commit)
                    except OperationError as exc:
                        return report_failure({
                            **base,
                            "steps": completed,
                            "status": "state_changed",
                            "message": str(exc),
                        }, **report_options)
                if prepared.handoff_mode == "ci":
                    return {
                        **base,
                        "steps": completed,
                        "status": "deferred_handoff",
                        "handoff": dict(step.handoff),
                    }
                route = f"{step.handoff['lifecycle']}/{step.handoff['action']}"
                inputs = dict(step.handoff.get("inputs", {}))
                # Declared package prerequisites are authoritative even when the
                # handoff names only its server. Keep them out of user-authored argv.
                mcp_package_context = None
                package_records = prepared.mcp_package_records()
                if route == "ceratops-mcp-server-lifecycle/install" and package_records:
                    mcp_package_context = {
                        "source": prepared.mcp_source,
                        "packages": package_records,
                        "artifacts": dict(prepared.selected_artifacts or {}),
                    }
                outcome = execute_skill_actions.execute_handoff(
                    route,
                    prepared.repo_root,
                    inputs=inputs,
                    mcp_package_context=mcp_package_context,
                    expected_commit=prepared.commit
                    if prepared.category in MUTATION_CATEGORIES
                    else None,
                    report_directory=report_directory,
                    diagnostic_owner=diagnostic_owner,
                    failure_id=f"{failure_id}:{step.position}",
                    successful_results=(successful_results, step_results),
                    require_clean_commit=require_clean_commit,
                    repository_commit=repository_commit,
                )
                # A structured handoff is the final SDLC step. Preserve preceding
                # command evidence and number each executed lifecycle step in order
                # so the existing finalizer can bind the actual deployment receipt.
                offset = len(completed)
                action_steps = outcome.get("steps", [])
                action_receipts = outcome.get("step_results", [])
                assert isinstance(action_steps, list) and isinstance(action_receipts, list)
                combined = [*completed, *(offset + position for position in action_steps)]
                receipts = [
                    *step_results,
                    *({**item, "step": offset + item["step"]} for item in action_receipts),
                ]
                handoff_result = {
                    **base,
                    **outcome,
                    "steps": combined,
                    "handoff": route
                    if outcome["status"] == "completed"
                    else dict(step.handoff),
                    "handoff_inputs": inputs,
                }
                if receipts:
                    handoff_result["step_results"] = receipts
                if outcome["status"] == "completed":
                    handoff_result["handoff_completed"] = True
                if repository_commit(prepared.repo_root) != prepared.commit:
                    handoff_result.update(
                        status="state_changed",
                        message="HEAD changed during the skill action.",
                    )
                if prepared.category == "deploy-local" and handoff_result["status"] in {"operation_failed", "handoff_required"}:
                    # Retry just this Install in its original checkout and report directory.
                    # A package selected by promotion must remain pinned on a standalone retry.
                    retry = [sys.executable, str(pathlib.Path(__file__).resolve()),
                             "--repo-root", str(prepared.repo_root), "--operation", prepared.operation,
                             "--qualification-level", prepared.qualification_level]
                    if prepared.commit:
                        retry.extend(("--commit", prepared.commit))
                    if prepared.contract_path:
                        retry.extend(("--sdlc-contract", str(prepared.contract_path)))
                    for name, value in prepared.parameters:
                        retry.extend(("--parameter", f"{name}={value}"))
                    if prepared.installation and not {"version", "tag"}.intersection(dict(prepared.parameters)):
                        retry.extend(("--parameter-if-declared", f"tag={prepared.installation['tag']}",
                                      "--parameter-if-declared", f"version={prepared.installation['version']}"))
                    if prepared.selected_artifacts:
                        retry.extend(("--artifacts", json.dumps(dict(prepared.selected_artifacts))))
                    if report_directory is not None:
                        retry.extend(("--report-directory", str(report_directory)))
                    if diagnostic_owner is not None:
                        retry.extend(("--diagnostic-repo-root", str(owner_root), "--diagnostic-action", action))
                    handoff_result["next_command"] = retry
                if handoff_result["status"] in FAILED_STATUSES - {"handoff_required"}:
                    return report_failure(handoff_result, **report_options)
                remove_operation_failures(
                    handoff_result, report_directory=report_directory,
                    diagnostic_owner=(owner_root, action),
                )
                return handoff_result
            if prepared.commit and prepared.category in MUTATION_CATEGORIES:
                try:
                    if prepared.source_input_paths is None:
                        require_clean_commit(prepared.repo_root, prepared.commit)
                    elif (repository_commit(prepared.repo_root) != prepared.commit or not store_artifacts._inputs_match_commit(
                            prepared.repo_root, prepared.commit, prepared.source_input_paths)):
                        raise OperationError("Build source inputs changed after the source commit: "
                                             + ", ".join(prepared.source_input_paths))
                except OperationError as exc:
                    return report_failure({
                        **base,
                        "steps": completed,
                        "status": "state_changed",
                        "message": str(exc),
                    }, **report_options)
            started = datetime.datetime.now(datetime.UTC)
            try:
                assert step.argv is not None
                argv = [json.dumps(dict(prepared.selected_artifacts or {}), sort_keys=True)
                        if prepared.category != "deploy-local" and argument == "{artifacts}" else argument for argument in step.argv]
                if check_plan is not None and not operation_records_check:
                    argv.extend(check_plan.arguments())
                # CreateProcess does not apply PATHEXT to bare npm/pnpm commands.
                # Resolve a bare executable while leaving repository-relative paths
                # bound to the declared cwd and preserving shell-free arguments.
                if os.name == "nt" and not any(
                    separator in argv[0] for separator in ("/", "\\")
                ):
                    argv[0] = shutil.which(argv[0]) or argv[0]
                # Context belongs only to this test command, never the parent
                # process or later deployment commands.
                process_options: dict[str, Any] = {}
                repository_uv = (
                    pathlib.Path(argv[0]).stem.lower() == "uv"
                    and len(argv) > 1 and argv[1] in {"run", "sync", "lock"}
                    and "--active" not in argv and "--no-project" not in argv
                )
                if (repository_uv or prepared.test_context is not None or check_plan is not None
                        or prepared.selected_artifacts or prepared.check_phase or prepared.category == "build"):
                    environment = dict(os.environ)
                    environment.pop("CERATOPS_CHECK_ANSWER", None)
                    if repository_uv:
                        # Repository-selected environments must not inherit the
                        # installed lifecycle helper's unrelated active venv.
                        environment.pop("VIRTUAL_ENV", None)
                    if prepared.test_context is not None:
                        environment["CERATOPS_SDLC_TEST_CONTEXT"] = json.dumps(
                            dict(prepared.test_context)
                        )
                    if check_plan is not None:
                        environment[reuse_operation_checks.CONTEXT_ENV] = json.dumps(check_plan.context)
                    if answer is not None:
                        environment["CERATOPS_CHECK_ANSWER"] = json.dumps(answer, allow_nan=False)
                    if prepared.build_check_groups:
                        environment["CERATOPS_BUILD_CHECK_GROUPS"] = json.dumps(prepared.build_check_groups)
                        environment["CERATOPS_BUILD_CHECK_ARTIFACTS"] = json.dumps(prepared.build_check_artifacts or {})
                    if prepared.selected_artifacts or prepared.check_phase or prepared.category == "build":
                        environment["CERATOPS_TEST_ARTIFACTS"] = json.dumps(prepared.selected_artifacts or {})
                    process_options["env"] = environment
                with release_lock_module().track_command_completion():
                    command_result = run_progress_command(argv, cwd=step.cwd, **process_options)
                code, stdout, stderr = command_result.returncode, command_result.stdout, command_result.stderr
            except KeyboardInterrupt:
                if check_plan is None or not operation_records_check:
                    raise
                code, stdout, stderr = 130, "", "Source check interrupted."
            except OSError as exc:
                code, stdout, stderr = None, "", str(exc)
            except ValueError as exc:
                return report_failure({**base, "status": "result_invalid", "message": str(exc)}, **report_options)
            if code == 0 and prepared.check_phase:
                request = capture_step_result(stdout).get("result", {})
                if request.get("status") == "decision_required":
                    try:
                        sdlc_results._operation_result_validator("checkDecision").validate(request)
                        sdlc_results.jsonschema.Draft202012Validator.check_schema(request["answer_schema"])
                        if check_plan is None:
                            raise ValueError("A check requesting a decision must declare result-reusal and its relevant input files.")
                        if check_plan.inputs_changed(prepared):
                            raise ValueError("Check inputs changed while the decision request was being produced.")
                        record = {"operation": prepared.operation, "question": request["question"],
                                  "answer_schema": request["answer_schema"], "inputs": check_plan.context,
                                  **({"payload": request["payload"]} if "payload" in request else {})}
                        record["decision_id"] = str(uuid.uuid4())
                        check_plan.store.current.put("check-decision", prepared.operation, decision_target, record)
                        return {**base, **{key: value for key, value in record.items() if key != "inputs"},
                                "status": "decision_required", "steps": completed}
                    except (ValueError, sdlc_results.jsonschema.exceptions.SchemaError,
                            sdlc_results.jsonschema.exceptions.ValidationError) as exc:
                        return report_failure({**base, "status": "result_invalid", "message": str(exc)}, **report_options)
            if check_plan is not None and (code is not None or operation_records_check):
                try:
                    if operation_records_check:
                        inputs_changed = check_plan.inputs_changed(prepared)
                        reported_code = 127 if code is None else code
                        if inputs_changed and reported_code == 0:
                            reported_code = 1
                        check_plan.record_tool_result(prepared, argv, started, reported_code)
                        if inputs_changed:
                            raise ValueError("Source check inputs changed during execution.")
                    elif code == 0 and "selector" in check_plan.context["scope"]["inputRules"]:
                        # A reporting command writes into the shared store itself.
                        # Revoke only its own new outcome on selector drift or error.
                        try:
                            if check_plan.inputs_changed(prepared):
                                raise ValueError("Selected check inputs changed during execution.")
                        except (OSError, ValueError):
                            current = check_plan.store.current
                            check_target = {key: value for key, value in check_plan.context["scope"].items()
                                            if key not in {"worktree", "inputRules", "artifacts"}}
                            if any(record["result_id"] == check_plan.result_id
                                   for record in current.records("repository-check", target=check_target)):
                                current.remove_deleted("repository-check", {prepared.operation}, check_target)
                            raise
                    base["check_result"] = check_plan.completed(prepared, passed=code == 0)
                    base["check_outcome"] = check_plan.outcome
                    if check_plan.summary is not None:
                        base["check_summary"] = check_plan.summary
                    check_plan.store.current.remove_deleted("check-decision", {prepared.operation}, decision_target)
                except (OSError, ValueError) as exc:
                    failure = {
                        **base, "status": "result_invalid", "steps": completed,
                        "failed_step": step.position,
                        "message": f"Declared check result is missing or conflicting: {exc}",
                        "diagnostic": {
                            "exit_code": code,
                            "message": failure_excerpt(f"{stderr}\n{stdout}"),
                        },
                    }
                    return report_failure(
                        failure, report_directory=report_directory,
                        repo_root=owner_root, action=action,
                        failure_id=f"{failure_id}:{step.position}",
                        stdout=stdout, stderr=stderr, successful_results=successful_results,
                        output_root=step.cwd,
                    )
            if code != 0:
                child_results = {}
                for stream, output in (("stdout", stdout), ("stderr", stderr)):
                    captured = capture_step_result(output, require_identity=False)
                    if "result_omitted" in captured:
                        captured["result_omitted"] = "output_limit"
                    if captured:
                        child_results[stream] = captured
                cause = failure_excerpt(f"{stderr}\n{stdout}") or (
                    f"Command exited with code {code}." if code is not None else "Command could not start."
                )
                failure = {
                    **base,
                    "status": "validation_failed"
                    if prepared.category == "pre-build-checks"
                    else "tests_failed"
                    if prepared.category == "post-build-checks"
                    else "operation_failed",
                    "message": f"SDLC step failed: {prepared.operation} step {step.position}\n{cause}",
                    "steps": completed,
                    "failed_step": step.position,
                    "diagnostic": {
                        "exit_code": code,
                        "message": cause,
                        "stdout_tail": _bounded_tail(stdout),
                        "stderr_tail": _bounded_tail(stderr),
                        **({"child_results": child_results} if child_results else {}),
                    },
                }
                owner_root, action = diagnostic_owner or (prepared.repo_root, "operation")
                return report_failure(
                    failure, report_directory=report_directory,
                    repo_root=owner_root, action=action,
                    failure_id=f"{failure_id}:{step.position}",
                    stdout=stdout, stderr=stderr, successful_results=successful_results,
                    output_root=step.cwd,
                )
            completed.append(step.position)
            expected_schema = prepared.result_schema if step is prepared.steps[-1] else None
            # Source scans and tests can share a phase. The declared result schema
            # checks their own stage; the action name must not invent a result stage.
            expected_stage = None
            try:
                result_text = stdout
                receipt_file = prepared.build_receipt_file if step is prepared.steps[-1] else None
                if receipt_file is not None:
                    with receipt_file.open("rb") as report:
                        raw_receipt = report.read(sdlc_results.STEP_RESULT_BYTES + 1)
                    if len(raw_receipt) > sdlc_results.STEP_RESULT_BYTES:
                        raise StepResultError("Build receipt exceeds the supported result size.")
                    result_text = raw_receipt.decode("utf-8-sig")
                captured = capture_step_result(
                    result_text,
                    require_identity=receipt_file is None or expected_schema is not None,
                    expected_schema=expected_schema,
                    expected_stage=expected_stage if expected_schema else None,
                )
                if receipt_file is not None and "result" not in captured:
                    raise StepResultError(f"The builder must write its JSON result to {prepared.build_receipt_file}.")
                if (prepared.installation is not None and "destination" in prepared.installation
                        and prepared.result_schema is not None and step is prepared.steps[-1]):
                    installed = captured.get("result", {})
                    if any(installed.get(name) != prepared.installation[name] for name in ("version", "destination")):
                        raise StepResultError("Installer result must report the requested version and destination; installation may have completed.")
                if prepared.result_commit_field and step is prepared.steps[-1]:
                    base["result_commit"] = require_build_result_commit(prepared, captured)
                if prepared.build_check_groups and step is prepared.steps[-1]:
                    base["check_summary"] = reuse_operation_checks.completed_build_checks(captured, prepared.build_check_groups)
            except (StepResultError, OSError, UnicodeError) as exc:
                failure = {
                    **base,
                    "status": "result_invalid",
                    "message": (
                        f"SDLC step completed but its required result is invalid: "
                        f"{prepared.operation} step {step.position}. Do not replay a "
                        "side effect solely to recover this result."
                    ),
                    "steps": completed,
                    "failed_step": step.position,
                    "diagnostic": {"message": str(exc)},
                }
                owner_root, action = diagnostic_owner or (prepared.repo_root, "operation")
                return report_failure(
                    failure, report_directory=report_directory,
                    repo_root=owner_root, action=action,
                    failure_id=f"{failure_id}:{step.position}",
                    stdout=stdout, stderr=stderr, successful_results=successful_results,
                    output_root=step.cwd,
                )
            if captured:
                step_results.append({"step": step.position, **captured})
                # The shared list also preserves earlier receipts on later failures
                # or commit drift, before any subsequent side effect is attempted.
                base["step_results"] = step_results
            expected_commit = base.get("result_commit", prepared.commit)
            if repository_commit(prepared.repo_root) != expected_commit:
                return report_failure({
                    **base,
                    "steps": completed,
                    "status": "state_changed",
                    "message": "HEAD changed during operation; prepare and validate the new commit.",
                }, **report_options)
            remove_resolved_failures(
                base, report_directory=report_directory, repo_root=owner_root,
                action=action, resolved_failures=(f"{prepared.operation}:{step.position}",),
            )
        result_value = {
            **base,
            "status": "completed" if prepared.steps else "advisory",
            "steps": completed,
        }
        remove_operation_failures(
            result_value, report_directory=report_directory,
            diagnostic_owner=(owner_root, action),
        )
        return result_value
    finally:
        if prepared.build_receipt_file is not None:
            prepared.build_receipt_file.unlink(missing_ok=True)
        active_error = sys.exception()
        if results_owner is not None:
            try:
                results_owner.rewrite_current_results()
            except (OSError, ValueError) as exc:
                print(f"Check-results cleanup failed: {exc}", file=sys.stderr)
                if active_error is None and result_value is not None:
                    result_value.update(status="result_invalid", message=str(exc))


def remove_operation_failures(
    result: dict[str, Any], *, report_directory: pathlib.Path | None,
    diagnostic_owner: tuple[pathlib.Path, str],
    completed_steps: tuple[int | str, ...] | None = None,
) -> None:
    """Use the executor's successful outcomes, including exact reused passes.

    The requester may also pass a batch or an already accepted operation from
    Ship's existing store. No-op, advisory, pending and failed results do not
    resolve work. A handoff must actually finish, not just be declared.
    """
    if diagnostic_owner[1] in {"promote", "deploy"}:
        return
    for item in result.get("results", []):
        remove_operation_failures(
            item, report_directory=report_directory,
            diagnostic_owner=diagnostic_owner,
        )
    operation = result.get("operation")
    if operation is None and result.get("status") == "completed":
        completed = completed_operation_report_ids(result)
        repo_root, action = diagnostic_owner
        remove_resolved_failures(result, report_directory=report_directory, repo_root=repo_root,
                                 action=action, resolved_failures=completed,
                                 resolved_prefixes=tuple(key + ":" for key in completed))
        return
    if (result.get("status") != "completed" or not isinstance(operation, str)
            or (result.get("handoff") and not result.get("handoff_completed"))):
        return
    positions = result.get("steps", []) if completed_steps is None else completed_steps
    repo_root, action = diagnostic_owner
    remove_resolved_failures(
        result, report_directory=report_directory, repo_root=repo_root, action=action,
        resolved_failures=(operation, *(f"{operation}:{position}" for position in positions)),
        resolved_prefixes=(operation + ":",) if completed_steps is None else (),
    )


def _combined_prerequisites(prepared: Sequence[PreparedOperation]) -> dict[str, Any]:
    """Aggregate prepare-only requirements without merging different check groups."""
    combined: dict[str, Any] = {}
    for item in prepared:
        for key, value in item.prerequisites.items():
            if isinstance(value, list):
                combined[key] = list(dict.fromkeys([*combined.get(key, []), *value]))
            else:
                combined.setdefault(key, {}).update(value)
    return combined


def execute_prepared_operations(
    prepared: Sequence[PreparedOperation],
    *, report_directory: pathlib.Path | None = None,
    diagnostic_owner: tuple[pathlib.Path, str] | None = None,
    successful_results: Any = (),
) -> dict[str, Any]:
    """Run in order, stopping at the first failure with a bounded pending ledger."""

    if any(item.check_phase or item.build_check_groups for item in prepared):
        return execute_sdlc_operations(
            prepared, report_directory=report_directory,
            diagnostic_owner=diagnostic_owner, successful_results=successful_results,
        )

    preparation_id = "operation_preparation:" + ",".join(item.operation for item in prepared)
    try:
        if any(item.result_commit_field for item in prepared[:-1]):
            raise ValueError("A build returning its final commit must be the last selected operation.")
    except (OSError, ValueError) as exc:
        failure = {"status": "result_invalid", "message": str(exc)}
        owner_root, action = diagnostic_owner or (prepared[0].repo_root, "operation")
        failure = report_failure(
            failure, report_directory=report_directory,
            repo_root=owner_root, action=action, failure_id=preparation_id,
            successful_results=successful_results, output_root=prepared[0].repo_root,
        )
        return {**failure, "completed_operations": [],
                "pending_operations": [item.operation for item in prepared],
                "results": [failure]}
    results: list[dict[str, object]] = []
    batch: dict[str, Any] = {"results": results}
    if prepared:
        owner_root, action = diagnostic_owner or (prepared[0].repo_root, "operation")
        remove_resolved_failures(
            batch, report_directory=report_directory,
            repo_root=owner_root, action=action, resolved_failures=(preparation_id,),
        )
    completed: list[str] = []
    for index, operation in enumerate(prepared):
        result = execute_prepared_operation(
            operation, report_directory=report_directory,
            diagnostic_owner=diagnostic_owner,
            successful_results=(successful_results, results),
        )
        results.append(result)
        if result["status"] in FAILED_STATUSES or result["status"] == "decision_required":
            return {
                **batch,
                **result,
                "completed_operations": completed,
                "pending_operations": [item.operation for item in prepared[index:]],
                "results": results,
            }
        if result["status"] != "deferred_handoff":
            completed.append(operation.operation)
    final_result = {
        **batch,
        "status": "completed",
        "completed_operations": completed,
        "pending_operations": [],
        "results": results,
        **(
            {
                "deferred_handoffs": [
                    item for item in results if item["status"] == "deferred_handoff"
                ]
            }
            if any(item["status"] == "deferred_handoff" for item in results)
            else {}
        ),
    }
    if prepared:
        remove_operation_failures(final_result, report_directory=report_directory,
                                  diagnostic_owner=diagnostic_owner or (prepared[0].repo_root, "operation"))
    return final_result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=pathlib.Path, default=pathlib.Path.cwd())
    parser.add_argument("--sdlc-contract", type=pathlib.Path, default=DEFAULT_CONTRACT)
    parser.add_argument("--artifacts", help="JSON mapping deliverable references to exact built file-path arrays.")
    parser.add_argument("--bundle", action="append", default=[], help="Release bundle to build; repeat for additional bundles.")
    parser.add_argument("--version-choices", type=json.loads, help="JSON mapping deliverable or bundle references to version choices.")
    parser.add_argument("--check-answers", type=json.loads, help="JSON mapping returned check decision IDs to their answers.")
    parser.add_argument("--version-source-commit", help="Source commit used for the model's version recommendation.")
    parser.add_argument(
        "--operation",
        action="append",
        default=[],
        help="Exact action, check phase, or check-group location; repeat for additional work.",
    )
    parser.add_argument(
        "--validation-operation",
        action="append",
        help="Ordered check locations; retain every applicable gate.",
    )
    parser.add_argument("--parameter", action="append", default=[])
    parser.add_argument("--parameter-if-declared", action="append", default=[])
    parser.add_argument("--if-declared", action="store_true")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument(
        "--ci",
        action="store_true",
        help="Execute commands only; never dispatch skill handoffs.",
    )
    parser.add_argument(
        "--test-trigger",
        choices=["promotion"],
        help="Bind promotion test context to the required clean commit and current branch.",
    )
    parser.add_argument("--qualification-level", choices=["alpha", "beta", "rc", "final"],
                        help="Required qualification of newly executed or reused checks; default alpha, beta for promotion tests.")
    parser.add_argument("--confirm-previous-commands-stopped", action="store_true")
    parser.add_argument("--evidence-file", type=pathlib.Path)
    parser.add_argument("--report-directory", type=pathlib.Path)
    parser.add_argument("--diagnostic-repo-root", type=pathlib.Path)
    parser.add_argument("--diagnostic-action", default="operation")
    parser.add_argument(
        "--commit", help="Require this exact clean Git commit before and after checks."
    )
    return parser


def require_release_source_for_ci() -> None:
    """Reject direct task or fork PRs to main before running any SDLC operation."""
    if os.environ.get("GITHUB_EVENT_NAME") != "pull_request" or os.environ.get("GITHUB_BASE_REF") != "main":
        return
    repository = os.environ.get("GITHUB_REPOSITORY")
    path = os.environ.get("GITHUB_EVENT_PATH")
    if not repository or not path:
        raise OperationError("Missing GitHub repository or event payload for the main PR source check.")
    try:
        pull_request = json.loads(pathlib.Path(path).read_text(encoding="utf-8"))["pull_request"]
        head = pull_request["head"]
        head_ref = head["ref"]
        head_repository = head["repo"]["full_name"]
    except (KeyError, TypeError, OSError, ValueError) as exc:
        raise OperationError(f"Could not read the GitHub PR source from the event payload: {exc}") from exc
    if head_ref != "integ" or head_repository != repository:
        raise OperationError("Pull requests to main must come from this repository's integ.")


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    args.command_arguments = list(argv if argv is not None else sys.argv[1:])
    if args.diagnostic_action == "operation" and any(
        operation_category(name) == "deploy-local" for name in args.operation
    ):
        args.diagnostic_action = "deploy"
    try:
        root = args.repo_root.expanduser().resolve(strict=True)
        if args.ci:
            require_release_source_for_ci()
        context = "ci" if args.ci else "skill"
        parameters = parse_parameters(args.parameter)
        artifacts = json.loads(args.artifacts) if args.artifacts else {}
        conditional = parse_parameters(args.parameter_if_declared)
        test_context = None
        if args.test_trigger:
            if not args.commit or args.ci:
                raise OperationError("Promotion check context requires --commit outside CI.")
            branch = subprocess.run(
                ["git", "branch", "--show-current"], cwd=root,
                capture_output=True, text=True, check=False,
            )
            if branch.returncode or not branch.stdout.strip():
                raise OperationError("Promotion checks require a checked-out release branch.")
            test_context = {"trigger": args.test_trigger, "branch": branch.stdout.strip(), "commit": args.commit}
        level = args.qualification_level or ("beta" if test_context else "alpha")
        requests = [OperationRequest(name, parameters, conditional, args.if_declared)
                    for name in args.operation]
        for name in args.validation_operation or ():
            if operation_category(name) not in {"pre-build-checks", "post-build-checks"}:
                raise OperationError("Check requests must name pre-build-checks or post-build-checks groups.")
            requests.append(OperationRequest(name, parameters, conditional, args.if_declared))
        scheduled = bool(args.bundle) or any(operation_category(request.operation) in MUTATION_CATEGORIES | {"post-build-checks"}
                        for request in requests)
        prepared = [] if scheduled else prepare_operations(
            root, requests, args.sdlc_contract, context=context, artifacts=artifacts,
        )
        if scheduled or any(item.check_phase == "pre-build" and item.artifact_references for item in prepared):
            result = execute_build(
                root, requests, args.sdlc_contract, context=context, artifacts=artifacts,
                qualification_level=level, expected_commit=args.commit,
                validation_operations=args.validation_operation, test_context=test_context,
                report_directory=args.report_directory,
                diagnostic_owner=(args.diagnostic_repo_root or root, args.diagnostic_action),
                confirm_stopped=args.confirm_previous_commands_stopped, prepare_only=args.prepare_only,
                bundles=args.bundle, version_choices=args.version_choices,
                version_source_commit=args.version_source_commit,
                check_answers=args.check_answers,
            )
            if result.get("status") == "version_decision_required":
                result["next_command"] = [sys.executable, str(pathlib.Path(__file__).resolve()),
                    *(argv if argv is not None else sys.argv[1:]), "--version-source-commit",
                    result["source_commit"], "--version-choices", json.dumps(result["answer_schema"]["version_choices"])]
            return finish_operation_request(args, result)
        # Explicit check requests do not pull in sibling groups. Build/delivery
        # requests above still expand their required checks and prerequisite builds.
        reuse_operation_checks.artifact_inputs(root, artifacts)
        if args.commit:
            require_clean_commit(root, args.commit)
        # Preserve the existing repository-specific promotion exception until its
        # commit evidence can replace that declared exemption.
        if test_context and root.name in PROMOTION_RECHECK_EXEMPT_UNTIL_COMMIT_EVIDENCE_REDESIGN:
            prepared = [item for item in prepared if not item.check_phase]
        prepared = [replace(item, qualification_level=level, test_context=test_context,
                            check_answers=args.check_answers) for item in prepared]
        if args.prepare_only:
            result = {"status": "prepared", "operations": [item.operation for item in prepared]}
            requirements = _combined_prerequisites(prepared)
            if requirements:
                result["prerequisites"] = requirements
        else:
            result = execute_prepared_operations(
                prepared, report_directory=args.report_directory,
                diagnostic_owner=(args.diagnostic_repo_root or root, args.diagnostic_action),
            )
            for source, destination in (("check_result", "check_results"), ("check_summary", "check_summaries")):
                references = [item[source] for item in result["results"] if item.get(source)]
                if references:
                    result[destination] = references
            if args.commit and result["status"] not in FAILED_STATUSES:
                require_clean_commit(root, args.commit)
    except (OperationError, OSError, ValueError) as exc:
        result = report_failure(
            {"status": "error", "message": str(exc)},
            report_directory=args.report_directory,
            repo_root=args.diagnostic_repo_root or args.repo_root,
            action=args.diagnostic_action,
        )
    return finish_operation_request(args, result)


def finish_operation_request(args, result) -> int:
    """Keep the public command response and report cleanup identical for every route."""
    failed = result.get("status") in FAILED_STATUSES
    if result.get("status") == "decision_required":
        result["next_command"] = [sys.executable, str(pathlib.Path(__file__).resolve()),
            *args.command_arguments,
            "--check-answers", json.dumps({result["decision_id"]: "<answer matching answer_schema>"})]
    if (args.report_directory is not None or args.diagnostic_action == "deploy") and failed:
        try:
            report = write_operation_report(
                args.report_directory, result, repo_root=args.diagnostic_repo_root or args.repo_root,
                action=args.diagnostic_action, pending_operations=tuple(args.operation),
            )
            if report is not None:
                result["operation_report"] = str(report)
        except (OSError, ValueError, CommandError) as exc:
            result["report_write_error"] = str(exc)
    if args.evidence_file:
        try:
            update_failure_export(args.evidence_file, result, failed=failed)
        except (OSError, ValueError, CommandError) as exc:
            result["report_cleanup_error"] = str(exc)
    print(
        json.dumps(result, separators=(",", ":")),
        file=sys.stderr if failed else sys.stdout,
    )
    return 1 if failed else (2 if result.get("status") in {"version_decision_required", "decision_required"} else 0)


if __name__ == "__main__":
    raise SystemExit(main())
