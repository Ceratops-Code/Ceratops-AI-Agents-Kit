"""Prepare and run declared builds while their source checkout remains protected.

The repository operation module owns command execution and result contracts.
This module owns dependency expansion and phase order. Native builders own their output; the common Build flow owns acceptance
receipts and interrupted-output cleanup. No build cache,
source copy or saved execution cursor is created here.
"""

from __future__ import annotations

import configparser
import hashlib
import json
import os
import pathlib
import re
import subprocess
import tomllib
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import replace
from graphlib import TopologicalSorter
from typing import Any

import reuse_operation_checks
import sdlc_results
import store_artifacts
import yaml
from ceratops_repo_compatibility_engine.sdlc_contract_validation import (
    DEPLOY_ARTIFACT_INPUTS,
    deliverable_source_files,
    load_contract,
    operation_entries,
)
from github_pr_workflow.command import (
    release_write_context,
    report_failure,
)
from packaging.specifiers import SpecifierSet
from read_check_environment import PLACEHOLDER_RE


@contextmanager
def build_operation_context(root: pathlib.Path, *, confirm_stopped=False, wait_seconds=60):
    """Protect primary/release source before preparation, including nested builds.

    Task worktrees assume one build at a time and remain unlocked. The existing
    release context owns writer shutdown and interrupted-run recovery.
    """
    root = root.resolve()
    # A task's branch is fixed for its lifetime. Primary checkout protection does
    # not depend on its branch name: promotion can switch main to integ.
    branch = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"], cwd=root,
        capture_output=True, text=True, check=False,
    )
    if branch.returncode:
        repository = subprocess.run(["git", "rev-parse", "--git-dir"], cwd=root,
                                    capture_output=True, text=True, check=False)
        if repository.returncode:
            # Native non-Git builds remain supported. Commit-reporting builds
            # still enforce their existing Git requirement before execution.
            yield
            return
    with release_write_context(
        root, required=branch.stdout.strip() == "integ",
        operation="build", wait_seconds=wait_seconds, confirm_stopped=confirm_stopped,
    ):
        yield


def build_dependencies(item: Any) -> set[str]:
    """Return producers the operation needs, independently of which files it reads."""
    order_only = item.prerequisites.get("build-after", ()) if item.category in {
        "build", "deploy-local", "publish", "verify-publish",
    } else ()
    return {
        *order_only, *item.artifact_references,
        *(ref for refs in item.build_check_references.values() for ref in refs),
    }


def prepare_build_operations(root, requests, contract_path=None, *, context="skill", artifacts=None,
                             qualification_level="alpha", validation_operations=None, include_checks=True,
                             optional_builds=(), source_base=None, build_decisions=None, promotion_parameters=None):
    """Expand requested actions only through declared builds and required tests.

    Repository checks retain their existing scope. An artifact test that needs a
    requested member also brings its other required members into the batch.
    Membership alone does not pull unrelated release bundles into the build.
    """
    import repository_operation as operations

    contract = operations.read_repository_contract(root, contract_path)
    entries = operation_entries(contract)
    requested = {request.operation: request for request in requests}
    optional = set(optional_builds)
    promotion_receipts: dict[str, dict[str, dict[str, Any]]] = {}
    if any(request != requested[request.operation] for request in requests):
        raise operations.OperationError("Repeated actions in one target must use the same parameters.")
    direct_checks = all(operations.operation_category(name) in {"pre-build-checks", "post-build-checks"}
                        for name in requested)
    pending = list(requested.values())
    prepared: dict[str, list[Any]] = {}
    checked: set[str] = set()
    while pending:
        request = pending.pop(0)
        action = entries.get(request.operation, {})
        current_version = None
        version_explicit = False
        if action.get("result-schema") == "ceratops-builder-output":
            from execute_worktree_build import read_declared_version

            parameters = {**(request.parameters_if_declared or {}), **(request.parameters or {})}
            owner = request.operation.split(".")
            product = contract["deliverables"][owner[1]][owner[2]]
            reference = request.operation.split('.actions.', 1)[0]
            current_version = read_declared_version(root, product, reference=reference)
            version_explicit = "version" in parameters
            if "version" not in parameters:
                # Missing initial versions remain a model decision. This value
                # permits read-only command preparation and never reaches a
                # builder until execute_build has obtained that decision.
                version = current_version or "0.0.0"
                if store_artifacts.FULL_VERSION_RE.fullmatch(version):
                    version, _ = store_artifacts._version_classification(version, qualification_level=qualification_level)
                parameters["version"] = version
            parameters.setdefault("target", "native")
            parameters.setdefault("artifact_directory", str(root / ".pending-build-output"))
            request = replace(request, parameters_if_declared={key: value for key, value in parameters.items()
                              if key not in (request.parameters or {})})
        items = operations.prepare_operations(root, [request], contract_path, context=context, artifacts=artifacts,
                                               defer_deploy_inputs=True, defer_build_parameters=True)
        required_checks = {name for name in entries
                           if operations.operation_category(name) in {"pre-build-checks", "post-build-checks"}
                           and (name == request.operation or name.startswith(request.operation + ".check-groups."))}
        missing_checks = required_checks - {item.operation for item in items}
        if missing_checks:
            raise operations.OperationError("Required checks were not prepared: " + ", ".join(sorted(missing_checks)))
        items = [replace(item, qualification_level=qualification_level,
                         build_target=dict(item.parameters).get("target", "native"),
                         current_version=current_version, version_explicit=version_explicit) for item in items]
        if request.operation in optional:
            comparison = recorded_build(items[0], artifacts or {}, require_artifacts=False, source_base=source_base,
                                        promotion_receipts=promotion_receipts, supplier_parameters=promotion_parameters)
            if build_decisions is not None:
                build_decisions[request.operation] = {
                    "needed": comparison.get("build_needed", True),
                    "reasons": comparison["rebuild_reasons"] or ["Declared build inputs are unchanged; no output is requested."],
                }
            if not comparison.get("build_needed", True):
                requested.pop(request.operation)
                items = []
        prepared[request.operation] = items
        references: set[str] = set()
        for item in items:
            references.update(build_dependencies(item))
            if item.category in {"deploy-local", "publish"}:
                references.add(item.operation.rsplit(".actions.", 1)[0])
        for reference in sorted(references):
            location = reference + ".actions.build"
            if reference not in (artifacts or {}) and location in entries and location not in requested:
                # Each supplier owns its version and output directory. Only an
                # accepted-package selector pins its own producer to an exact version.
                caller_values = {**(request.parameters_if_declared or {}), **(request.parameters or {})}
                request_parameters = {key: value for key, value in caller_values.items()
                                      if key not in {"version", "artifact_directory"}}
                if (request.operation.endswith(".actions.deploy")
                        and DEPLOY_ARTIFACT_INPUTS.intersection(action.get("parameters", []))
                        and reference == request.operation.rsplit(".actions.", 1)[0]
                        and "version" in caller_values):
                    request_parameters["version"] = caller_values["version"]
                dependency = operations.OperationRequest(location, parameters_if_declared=request_parameters)
                optional.discard(location)
                if build_decisions is not None:
                    build_decisions[location] = {"needed": True, "reasons": ["Required by " + request.operation]}
                requested[location] = dependency
                pending.append(dependency)
        if include_checks and not pending:
            build_owners = {name.rsplit(".actions.", 1)[0] for name in requested
                            if operations.operation_category(name) == "build"}
            skipped_owners = {name.rsplit(".actions.", 1)[0] for name in optional
                              if name in prepared and name not in requested}
            for name in operations.validation_operations(root, list(requested), validation_operations, contract_path):
                if name in requested:
                    continue
                category = operations.operation_category(name)
                explicit = name in (validation_operations or ())
                owner = name.rsplit(".actions.", 1)[0]
                if category == "pre-build-checks" and not explicit and owner in skipped_owners:
                    # An unchanged package doesn't need its build prerequisites.
                    continue
                # A direct check of supplied files needs no sibling checks.
                # Newly required builds still bring their pre-build checks.
                if direct_checks and not explicit:
                    if (not build_owners or category == "post-build-checks"
                            or (owner != "repository" and owner not in build_owners)):
                        continue
                locations = [location for location in entries
                             if location == name or location.startswith(name + ".check-groups.")]
                if not locations:
                    raise operations.OperationError(f"SDLC operation is not declared: {name}")
                parameters = {**(request.parameters_if_declared or {}), **(request.parameters or {}),
                              **(promotion_parameters or {})}
                check_requests = []
                for location in locations:
                    if location in checked:
                        continue
                    # Decide applicability before resolving command parameters.
                    # Unselected artifact checks may require builder-only inputs.
                    if category == "post-build-checks" and not explicit:
                        prerequisites = operations.operation_prerequisites(contract, location)
                        references = prerequisites["post-build-checks-uses-artifacts"][location]
                        members = {operation.rsplit(".actions.", 1)[0] for operation in requested}
                        if references and members.isdisjoint(references):
                            continue
                    check_requests.append(operations.OperationRequest(location, parameters_if_declared=parameters))
                if not check_requests:
                    continue
                checks = operations.prepare_operations(root, check_requests, contract_path, context=context, artifacts=artifacts)
                checked.update(item.operation for item in checks)
                prepared.setdefault(name, []).extend(
                    replace(item, qualification_level=qualification_level, automatic_check=not explicit)
                    for item in checks
                )
                for item in checks:
                    for reference in item.artifact_references:
                        location = reference + ".actions.build"
                        if reference not in (artifacts or {}) and location in entries and location not in requested:
                            dependency = operations.OperationRequest(location, parameters_if_declared={
                                key: value for key, value in parameters.items() if key not in {"version", "artifact_directory"}})
                            optional.discard(location)
                            if build_decisions is not None:
                                build_decisions[location] = {"needed": True, "reasons": ["Required by " + item.operation]}
                            requested[location] = dependency
                            pending.append(dependency)
    # Dependency builds run once; explicitly repeated delivery commands retain
    # the caller's ordering and number of effects.
    result = [item for request in requests for item in prepared[request.operation]
              if item.category != "build"]
    original_names = {request.operation for request in requests}
    result.extend(item for name, items in prepared.items() for item in items
                  if name not in original_names or item.category == "build")
    # A phase request and an explicit group request may name the same command.
    # Resolve that overlap before effects; delivery repetition remains explicit.
    unique: list[Any] = []
    seen: dict[str, Any] = {}
    for item in result:
        if item.category not in {"deploy-local", "publish", "verify-publish"}:
            if item.operation in seen:
                if seen[item.operation].parameters != item.parameters:
                    raise operations.OperationError(f"Repeated operation has different parameters: {item.operation}")
                continue
            seen[item.operation] = item
        unique.append(item)
    result = unique
    # A native build may append its receipt commit. Until the unit-wide completer
    # owns that step, no consumer can be prepared against the preceding commit.
    committing = [item for item in result if item.result_commit_field]
    if committing and (len(committing) > 1 or any(
        item.category in {"build", "deploy-local", "publish"} or item.check_phase == "post-build"
        for item in result if item is not committing[0]
    )):
        raise operations.OperationError("A build returning its final commit must be the last selected operation.")
    return result




def _successful_builds(value: Any):
    """Walk actual returned results; diagnostics do not authorize a build skip."""
    if isinstance(value, Mapping):
        if value.get("status") == "completed" and value.get("operation", "").endswith(".actions.build"):
            yield value
        for result in value.get("results", []):
            yield from _successful_builds(result)
        yield from _successful_builds(value.get("build_results", []))
    elif isinstance(value, (tuple, list)):
        for result in value:
            yield from _successful_builds(result)


def _completed_checks(value: Any):
    """Consume same-attempt source checks supplied by the promotion/Ship caller."""
    if isinstance(value, Mapping):
        if value.get("status") in {"completed", "no_op"}:
            yield value
        yield from _completed_checks(value.get("results", []))
        yield from _completed_checks(value.get("build_results", []))
    elif isinstance(value, (tuple, list)):
        for item in value:
            yield from _completed_checks(item)



def check_required_tool_version(
    root: pathlib.Path, name: str, source: Mapping[str, str], installed: str,
) -> None:
    """Compare an explicitly observed tool with the repository's native requirement.

    A pin, including a vendor-specific version, compares directly. Ordered
    requirements use the native comparison grammar, including npm engine ranges.
    A symbolic channel alone cannot identify a matching installed version.
    """
    path = root / source["file"]
    key = source.get("key")
    location = source["file"] + (f" ({key})" if key else "")
    required = None
    try:
        if not path.resolve().is_relative_to(root.resolve()):
            raise ValueError("the file resolves outside the repository")
        text = path.read_text(encoding="utf-8-sig").strip()
        value: Any = text
        if key:
            suffix = path.suffix.lower()
            parts = key.split(".")
            if suffix == ".xml":
                node = ET.fromstring(text)
                if parts[0] == node.tag.rsplit("}", 1)[-1]:
                    parts = parts[1:]
                for position, part in enumerate(parts):
                    children = node.findall("{*}" + part)
                    if not children and position == len(parts) - 1 and part.removeprefix("@") in node.attrib:
                        value = node.attrib[part.removeprefix("@")]
                        break
                    if len(children) != 1:
                        raise ValueError(f"expected one XML element for {part}")
                    node = children[0]
                else:
                    value = node.text
            elif suffix == ".ini":
                document = configparser.ConfigParser(interpolation=None)
                document.read_string(text)
                section, _, option = key.rpartition(".")
                value = document[section or document.default_section][option]
            else:
                if suffix == ".json":
                    value = json.loads(text, parse_float=str)
                elif suffix == ".toml":
                    value = tomllib.loads(text, parse_float=str)
                elif suffix in {".yaml", ".yml"}:
                    value = yaml.load(text, Loader=yaml.BaseLoader)
                else:
                    raise ValueError(f"unsupported structured metadata format {suffix!r}")
                for part in parts:
                    if not isinstance(value, Mapping) or part not in value:
                        raise ValueError(f"missing field {key}")
                    value = value[part]
        if isinstance(value, bool) or not isinstance(value, (str, int)) or not str(value).strip():
            raise ValueError("expected a version or version range")
        required = str(value).strip()
        if required == installed:
            return
        npm_range = (path.name in {".nvmrc", ".node-version"}
                     or (path.name == "package.json" and key is not None and key.startswith("engines.")))
        if npm_range:
            from semantic_version import NpmSpec
            from semantic_version import Version as SemVer

            try:
                spec = NpmSpec(required)
            except ValueError as exc:
                raise ValueError(f"{required!r} does not identify a concrete version or npm range") from exc
            if spec.match(SemVer(installed.removeprefix("v"))):
                return
        elif required.startswith(("<", ">", "=", "!", "~=")):
            comparators = re.sub(r"(?<=[^,\s])\s+(?=[<>=!~])", ",", required)
            if SpecifierSet(comparators).contains(installed):
                return
        message = f"Build tool {name} requires {required} from {location}; installed version is {installed}."
    except (OSError, ValueError, KeyError, configparser.Error, ET.ParseError, yaml.YAMLError) as exc:
        message = f"Cannot check build tool {name} against {location}: {exc}. Installed version is {installed}."
    error = store_artifacts.OperationError(message)
    error.__dict__["payload"] = {"tool_failure": {
        "tool": name, "version": installed, "required": required, "version-from": dict(source), "error": message}}
    raise error


def collect_build_details(item, *, recorded_parameters=None):
    """Record the prepared builder and its effective tools, without running a build.

    Output location and the newly allocated version are not reasons to allocate
    another version. An embedded version/pin remains part of the source diff.
    Runtime observation uses the same environment reader as check reuse.
    """
    import repository_operation as operations
    from hold_write_lock import command_failure_details, run_protected_command

    contract = operations.read_repository_contract(item.repo_root, item.contract_path)
    action = operation_entries(contract)[item.operation]
    required = item.prerequisites.get("tools", {})
    declaration = {
        "tools": list(required),
        "tool-declarations": required,
        "environment": action.get("environment-variables", []),
    }
    settings = {
        "operation": item.operation,
        "steps": action.get("steps", []),
        "parameters": {key: hashlib.sha256(value.encode()).hexdigest()
                       for key, value in item.parameters
                       if key not in {"artifact_directory", "version"}},
        "environment": {},
    }
    # Builder-only parameters may be omitted while deciding whether to build.
    # Compare their accepted values until a new build actually requires them.
    if recorded_parameters:
        settings["parameters"].update({name: recorded_parameters[name] for name in item.deferred_parameters
                                       if name in recorded_parameters})
    runtimes, tools = [], []
    executable_steps = [(f"step-{i + 1}", step) for i, step in enumerate(item.steps) if step.argv is not None]
    for prefix, step in executable_steps or [("build", None)]:
        # A handoff has no local command. Only explicitly declared observers
        # supply tool versions for that build in the calling environment.
        if step is None:
            names = [name for name, tool in required.items() if "version" in tool]
            observation = reuse_operation_checks.read_environment(
                item.repo_root, {**declaration, "tools": names}, runtime=False)
        elif pathlib.Path(step.argv[0]).stem.lower().startswith("python"):
            reader = pathlib.Path(__file__).with_name("read_check_environment.py")
            result = run_protected_command(
                [step.argv[0], str(reader)], cwd=step.cwd, capture_output=True, text=True, check=False,
                input=json.dumps({"root": str(item.repo_root), "declaration": declaration}),
                env=dict(os.environ),
            )
            if result.returncode:
                error = operations.OperationError("Cannot read the builder's Python environment.")
                error.__dict__["payload"] = {"command_failure": command_failure_details(result, target=item.operation)}
                raise error
            try:
                observation = json.loads(result.stdout)
            except (ValueError, TypeError) as exc:
                error = operations.OperationError("Builder environment reader returned malformed output.")
                error.__dict__["payload"] = {"command_failure": command_failure_details(result, target=item.operation)}
                raise error from exc
        else:
            observation = reuse_operation_checks._environment(item.repo_root, step.argv, declaration)
        platform = observation
        settings["environment"] = observation["variables"]
        for name, declaration_entry in required.items():
            tool = observation["tools"].get(name)
            if tool is None:
                # Git and tools outside this observation have no entry.
                continue
            if tool["version"] is None:
                error = operations.OperationError(
                    f"Cannot read required build tool {name} for {item.operation}: {tool['error']}")
                error.__dict__["payload"] = {"tool_failure": {"tool": name, **tool}}
                raise error
            if "version" in declaration_entry and (source := declaration_entry.get("version-from")):
                check_required_tool_version(item.repo_root, name, source, tool["version"])
            tools.append({"id": f"{prefix}-tool-{name}", "version": tool["version"]})
        runtime = observation.get("runtime", {})
        if runtime:
            runtimes.extend([
                {"id": f"{prefix}-python", "version": runtime["python"]},
                {"id": f"{prefix}-python-environment",
                 "version": "sha256:" + hashlib.sha256(
                     json.dumps(runtime, sort_keys=True, separators=(",", ":")).encode()).hexdigest()},
            ])
    return {
        "commandsAndSettings": settings,
        "platformAndTools": {
            "os": {"Windows": "windows", "Darwin": "macos", "Linux": "linux"}[platform["platform"]],
            "architecture": platform["architecture"].lower(), "runtimes": runtimes, "tools": tools,
        },
    }

def recorded_build(item, inputs, *, supplier_results=(), require_artifacts=True, source_base=None,
                   promotion_receipts=None, supplier_parameters=None):
    """Compare this worktree's last completed package with the requested build.

    Git compares tracked sources against the recorded source commit. Generated
    receipt files never become product sources. Stored packages are opened only
    after source/command/tool comparisons permit reuse; their original acceptance
    is returned unchanged. Missing packages affect this producer alone.
    """
    import repository_operation as operations

    decision: dict[str, Any] = {"previous_receipt": None, "result": None, "rebuild_reasons": []}
    reasons = decision["rebuild_reasons"]
    contract = operations.read_repository_contract(item.repo_root, item.contract_path)
    reference = item.operation.rsplit(".actions.", 1)[0]
    parameters = dict(item.parameters)
    target = item.build_target or parameters.get("target")
    if target is None:
        reasons.append("No target was supplied for the recorded build.")
        return decision
    if not item.commit:
        reasons.append("No Git source commit is available for recorded build reuse.")
        return decision
    from packaging.version import Version

    if not require_artifacts and source_base is not None:
        # Promotion selects products changed by the submitted work. Checking
        # cached packages and supplier bytes belongs to a requested build.
        root = item.repo_root
        relative = (root / (item.contract_path or operations.DEFAULT_CONTRACT)).resolve().relative_to(root).as_posix()
        historical = sdlc_results._result_git(
            root, "ls-tree", "-r", "--name-only", source_base, "--", relative, "sdlc/sdlc.yml",
        ).decode().splitlines()
        old_path = relative if relative in historical else next(iter(historical), None)
        previous = load_contract(root / old_path, repo_root=root, commit=source_base) if old_path else {}
        old_repository = previous.get("repository", {})
        old_tools = old_repository.get("tools", old_repository.get("capabilities", {}))
        changes = set(reuse_operation_checks._git(
            root, "diff", "--name-only", "--no-renames", "-z", source_base, "--",
        ).split("\0"))
        changes.update(reuse_operation_checks._git(
            root, "ls-files", "--others", "--exclude-standard", "-z",
        ).split("\0"))

        pending_sources = [reference]
        compared: set[str] = set()
        changed_sources: set[str] = set()
        while pending_sources:
            provider = pending_sources.pop()
            if provider in compared:
                continue
            compared.add(provider)
            _, kind, name = provider.split(".")
            product = contract["deliverables"][kind][name]
            old_product = previous.get("deliverables", {}).get(kind, {}).get(name, {})
            build = product.get("actions", {}).get("build", {})
            pending_sources.extend(build.get("uses-artifacts", []))
            prerequisites = operations.operation_prerequisites(contract, provider + ".actions.build")
            required = prerequisites.get("tools", {})
            sources = set(deliverable_source_files(root, product, include_deleted=True))
            sources.update(tool["version-from"]["file"] for tool in required.values() if "version-from" in tool)
            if "root-dir" in old_product:
                old_sources = set(deliverable_source_files(root, old_product, commit=source_base))
                if any(old_product.get(key) != product.get(key) for key in ("root-dir", "additional-source-files")):
                    retained = set(deliverable_source_files(root, product, commit=source_base))
                    if retained and retained < old_sources:
                        old_sources = retained
                    else:
                        reasons.append("Changed declared build source scope: " + provider)
                sources.update(old_sources)
            changed_sources.update(sources & changes)
            if (old_product.get("actions", {}).get("build", {}) != build
                    or old_product.get("build-after", []) != product.get("build-after", [])
                    or old_product.get("version") != product.get("version")):
                reasons.append("Changed declared build command or settings: " + provider)
            if any(old_tools.get(tool_name) != tool for tool_name, tool in required.items()):
                reasons.append("Changed declared build tools: " + provider)
        reasons.extend("Changed build source: " + name for name in sorted(changed_sources))
        if not reasons:
            # Git cannot see a changed environment variable, installed tool or
            # caller parameter. Compare the most recent recorded builder for
            # each input package. No package files are needed for this decision.
            if promotion_receipts is None:
                promotion_receipts = {}
            if target not in promotion_receipts:
                by_operation: dict[str, dict[str, Any]] = {}
                for entry in sdlc_results.select_build_check_summaries(root, target=target):
                    receipt = entry["receipt"]
                    operation = receipt.get("commandsAndSettings", {}).get("operation")
                    previous_receipt = by_operation.get(operation)
                    if operation and (previous_receipt is None or Version(receipt["identity"]["version"])
                                      > Version(previous_receipt["identity"]["version"])):
                        by_operation[operation] = receipt
                promotion_receipts[target] = by_operation
            for provider in sorted(compared):
                operation = provider + ".actions.build"
                receipt = promotion_receipts[target].get(operation)
                if receipt is None:
                    continue
                builder = item
                if operation != item.operation:
                    builder, = operations.prepare_operations(root, [
                        operations.OperationRequest(operation, parameters_if_declared={**parameters, **(supplier_parameters or {})})
                    ], item.contract_path, context=item.handoff_mode, artifacts=inputs, defer_build_parameters=True)
                details = collect_build_details(builder, recorded_parameters=receipt["commandsAndSettings"].get("parameters"))
                for key, facts in details.items():
                    for field in sorted(receipt[key].keys() | facts.keys()):
                        if receipt[key].get(field) != facts.get(field):
                            reasons.append(f"Changed {provider} {key}.{field}")
        decision["build_needed"] = bool(reasons)
        return decision
    suppliers = {value["operation"].rsplit(".actions.", 1)[0]: value for value in _successful_builds(supplier_results)}
    supplied = {ref: value.get("artifact_identity") for ref, value in suppliers.items()}
    current_results = reuse_operation_checks.CheckResultStore(item.repo_root).current
    waiting = next((record for record in current_results.records("pending-build", target={"target": target})
                    if record["operation"] == item.operation), None)
    if (waiting and "source_definition" in waiting
            and not store_artifacts._artifact_tag_exists(item.repo_root,
                sdlc_results.artifact_storage_key(deliverable=reference), waiting["version"])):
        # The builder has finished even if a check failed or was interrupted.
        # Check the saved output before reusing it. A tag carries its original acceptance.
        owner = reference.split(".")
        product = contract["deliverables"][owner[1]][owner[2]]
        paths = tuple(deliverable_source_files(item.repo_root, product, include_deleted=True))
        dependency_ids = dict(waiting["result"].get("supplier_identities", {}))
        if item.commit != waiting["source_commit"]:
            # A tagged supplier already in the original build's Git history binds
            # the same immutable package even when the pending log names only its files.
            for supplier_ref in inputs:
                supplier_commit = suppliers.get(supplier_ref, {}).get("build_result_commit")
                if supplier_ref not in dependency_ids and supplied.get(supplier_ref) and supplier_commit and subprocess.run(
                    ["git", "-C", str(item.repo_root), "merge-base", "--is-ancestor", supplier_commit, waiting["source_commit"]],
                    capture_output=True, check=False,
                ).returncode == 0:
                    dependency_ids[supplier_ref] = supplied[supplier_ref]
        try:
            old_contract = load_contract(item.repo_root / waiting["source_definition"]["sdlcPath"],
                                         repo_root=item.repo_root, commit=waiting["source_commit"])
            old_product = old_contract["deliverables"][owner[1]][owner[2]]
            old_paths = tuple(deliverable_source_files(item.repo_root, old_product, commit=waiting["source_commit"]))
            matches = (paths == old_paths
                and all(product.get(key) == old_product.get(key)
                        for key in ("root-dir", "additional-source-files", "version"))
                and ('alpha', 'beta', 'rc', 'final').index(sdlc_results.build_qualification(waiting['version']))
                    >= ('alpha', 'beta', 'rc', 'final').index(item.qualification_level)
                and store_artifacts._inputs_match_commit(item.repo_root, waiting["source_commit"], paths)
                and (item.commit == waiting["source_commit"] or (
                    set(inputs or {}) == set(dependency_ids)
                    and all(supplied.get(ref) and supplied[ref] == dependency_ids[ref]
                            for ref in inputs)
                ))
                and collect_build_details(item) == waiting["inputs"]
                and reuse_operation_checks.artifact_inputs(item.repo_root, inputs) == waiting["dependencies"]
                and reuse_operation_checks.artifact_inputs(item.repo_root, waiting["result"]["artifacts"]) == waiting["files"]
                and (not item.version_explicit or parameters["version"] == waiting["version"]))
        except (OSError, ValueError, KeyError, store_artifacts.OperationError):
            matches = False
        if matches:
            decision["build_details"] = waiting["inputs"]
            decision["result"] = {**waiting["result"], "pending_acceptance": True, "supplier_identities": dependency_ids,
                                  "source_commit": waiting["source_commit"],
                                  "source_definition": waiting["source_definition"],
                                  "build_decision": "awaiting_check", "commit": item.commit}
            return decision
        decision["abandoned_decisions"] = [record["decision_id"] for record in current_results.records("check-decision")
                                          if reference in record["inputs"]["scope"].get("artifacts", {})]
    candidates = [
        build for build in sdlc_results.select_build_check_summaries(
            item.repo_root, qualification_level=item.qualification_level, target=target, require_package_level=True)
        if build["receipt"].get("commandsAndSettings", {}).get("operation") == item.operation
    ]
    if not candidates:
        reasons.append("No completed build with the required format, target and level in this worktree.")
        return decision
    # Each producer has one current history key. During adoption an earlier
    # supported layout can coexist; compare the newest completed version.
    build = max(candidates, key=lambda value: Version(value["receipt"]["identity"]["version"]))
    receipt = build["receipt"]
    decision["previous_receipt"] = receipt
    requested_version = Version(parameters['version']) if item.version_explicit else None
    accepted_version = Version(receipt['identity']['version'])
    if requested_version is not None and (requested_version.release != accepted_version.release
            or requested_version > accepted_version
            or (requested_version.pre or ('final',))[0] != (accepted_version.pre or ('final',))[0]):
        # The allocator advances prerelease counters for changed source. A
        # repeat of the original request can reuse its completed later counter;
        # a different requested base requires a newly versioned artifact.
        reasons.append('Requested a different version or release stage: ' + parameters['version'])
    owner = reference.split(".")
    declaration = contract["deliverables"][owner[1]][owner[2]]
    current = set(deliverable_source_files(item.repo_root, declaration))
    if "sourceDefinition" in receipt:
        old_contract = load_contract(item.repo_root / receipt["sourceDefinition"]["sdlcPath"],
                                     repo_root=item.repo_root, commit=receipt["preTestCommit"])
        old_declaration = old_contract["deliverables"][owner[1]][owner[2]]
        previous_sources = set(deliverable_source_files(item.repo_root, old_declaration, commit=receipt["preTestCommit"]))
        if any(old_declaration.get(key) != declaration.get(key)
               for key in ("root-dir", "additional-source-files", "version")):
            reasons.append("Changed declared build source scope.")
    else:
        # Original accepted receipts remain unchanged; their saved paths still
        # define their source scope. New builds record only the Git reference.
        previous_sources = {record["path"] for record in receipt["artifactInputs"] if record["root"] == "git"}
    for name in sorted(current - previous_sources):
        reasons.append("Added build source: " + name)
    for name in sorted(previous_sources - current):
        reasons.append("Removed build source: " + name)
    changed = reuse_operation_checks._git(
        item.repo_root, "diff", "--name-only", "--no-renames", "-z",
        receipt["preTestCommit"], "--",
    ).split("\0")
    untracked = reuse_operation_checks._git(
        item.repo_root, "ls-files", "--others", "--exclude-standard", "-z",
    ).split("\0")
    for name in sorted((set(changed) | set(untracked)) & (current | previous_sources)):
        reasons.append("Changed build source: " + name)
    details = collect_build_details(item, recorded_parameters=receipt["commandsAndSettings"].get("parameters"))
    for key in ("commandsAndSettings", "platformAndTools"):
        old, new = receipt[key], details[key]
        for field in sorted(old.keys() | new.keys()):
            if old.get(field) != new.get(field):
                if isinstance(old.get(field), dict) and isinstance(new.get(field), dict):
                    for name in sorted(old[field].keys() | new[field].keys()):
                        if old[field].get(name) != new[field].get(name):
                            reasons.append(f"Changed {key}.{field}.{name}")
                else:
                    reasons.append(f"Changed {key}.{field}")
    files = reuse_operation_checks.artifact_inputs(item.repo_root, dict(inputs or {}))
    recorded = {}
    units = contract["repository"].get("release-bundles", {})
    ref: str | None
    for dependency in receipt["dependencies"]:
        key = sdlc_results.receipt_storage_key(dependency)
        if key.startswith("members/"):
            _, kind, name = key.split("/")
            ref = f"deliverables.{kind}.{name}"
        else:
            members = units.get(key, {}).get("members", [])
            ref = members[0] if len(members) == 1 else next(
                (name for name in item.artifact_references if name.rsplit(".", 1)[1] == key), None)
        if ref is not None:
            recorded[ref] = sorted(record["sha256"] for record in dependency["artifacts"])
            identity = supplied.get(ref)
            if identity and any(identity.get(field) != dependency.get(field)
                                for field in ("repository", "version", "target")):
                reasons.append("Changed consumed artifact version or target: " + ref)
    for ref in sorted(recorded.keys() | files.keys()):
        if recorded.get(ref) != sorted(record["sha256"] for record in files.get(ref, [])):
            reasons.append("Changed consumed artifacts: " + ref)
    if reasons:
        return decision
    if not require_artifacts:
        decision["build_needed"] = False
        return decision
    try:
        accepted = sdlc_results.read_artifact_receipt_chain(
            item.repo_root, tag=build["tag"], expected=receipt["identity"],
        )
    except (OSError, ValueError) as exc:
        reasons.append("Saved package is unavailable: " + str(exc))
        return decision
    decision["result"] = {
        "operation": item.operation, "commit": item.commit, "status": "completed", "steps": [],
        "qualification_level": sdlc_results.build_qualification(receipt["identity"]["version"]),
        "parameters": parameters, "artifact_inputs": files, "build_decision": "reused",
        "step_results": [{"step": "accepted-build", "result": accepted.build_receipt.value}],
        "check_summary": build["summary"], "build_tag": build["tag"],
        "build_result_commit": accepted.final_commit, "artifact_identity": receipt["identity"],
        "artifacts": {reference: [str(path) for path in accepted.artifacts]},
        "receipt_path": str(accepted.receipt_path),
    }
    return decision


def execute_sdlc_operations(
    prepared: Sequence[Any], *, report_directory=None, diagnostic_owner=None, successful_results=(),
    delivery_baseline=None, build_context=None, run_delivery=True,
) -> dict[str, Any]:
    """Run source checks, dependency-ordered builds, output tests, then delivery.

    Run a group only after its producer builds finish. A failed prerequisite
    prevents its dependents from running. Keep order-only edges out of artifact
    maps, and keep the builder's own receipt and repeated-call behavior.
    """
    import repository_operation as operations

    preparation_id = "operation_preparation:" + ",".join(item.operation for item in prepared)

    def preparation_failed(message):
        owner, action = diagnostic_owner or (prepared[0].repo_root, "operation")
        failure = report_failure(
            {"status": "result_invalid", "message": message},
            report_directory=report_directory, repo_root=owner, action=action,
            failure_id=preparation_id, successful_results=successful_results,
            output_root=prepared[0].repo_root,
        )
        return {**failure, "results": [failure], "completed_operations": [],
                "pending_operations": [item.operation for item in prepared]}

    before = [item for item in prepared if item.category == "pre-build-checks"]
    setup = [item for item in prepared if item.category in {"bootstrap", "test-selection"}]
    builds = [item for item in prepared if item.category == "build"]
    after = [item for item in prepared if item.check_phase == "post-build"]
    delivery = [item for item in prepared if item.category not in {
        "pre-build-checks", "post-build-checks", "build", "bootstrap", "test-selection"}]
    by_reference = {item.operation.rsplit(".actions.", 1)[0]: item for item in builds}
    try:
        # Repair only an unfinished final append before retiring removed checks.
        # The checkout's current command owns this file; complete bad records
        # still stop preparation with their original diagnostic.
        for root in {item.repo_root for item in prepared if item.check_results is not None}:
            current = reuse_operation_checks.CheckResultStore(root).current
            current.rewrite_current_results()
            requested = [item for item in prepared if item.repo_root == root and item.check_phase]
            names = {item.operation for item in requested}
            declarations = operation_entries(operations.read_repository_contract(root, requested[0].contract_path)) if requested else {}
            checks = {name: declaration for name, declaration in declarations.items()
                      if operations.operation_category(name) in {"pre-build-checks", "post-build-checks"}}
            commands_now = [step["run"] for declaration in checks.values()
                            for step in declaration.get("steps", []) if "run" in step]
            for owner in {name.split(".actions.", 1)[0] for name in names}:
                prefix = owner + ".actions."
                inventory = {name for name in checks if name.startswith(prefix)}
                if not inventory <= names:
                    continue  # A partial request cannot retire its other checks.
                for entry in list(current.value["entries"].values()):
                    name = entry["check_id"]
                    if entry["kind"] not in {"repository-check", "check-decision"} or not name.startswith(prefix) or name in checks:
                        continue
                    if entry["kind"] == "check-decision":
                        current.remove_deleted("check-decision", {name}, entry["target"])
                        continue
                    record = current._expand(entry["record"], current.value["inputGroups"])
                    arguments = record.get("inputs", {}).get("arguments", [])
                    if any(len(argv) == len(arguments) and all(
                        token == old or PLACEHOLDER_RE.fullmatch(token)
                        for token, old in zip(argv, arguments, strict=True)
                    ) for argv in commands_now):
                        continue  # A moved command retains its original pass.
                    current.remove_deleted("repository-check", {name}, entry["target"])
    except (OSError, ValueError) as exc:
        return preparation_failed(str(exc))
    commands = {item.operation: item for item in [*before, *builds]}
    dependencies = {
        item.operation: {
            by_reference[ref].operation for ref in build_dependencies(item) if ref in by_reference
        }
        for item in commands.values()
    }
    for item in builds:
        owner = item.operation.rsplit(".actions.", 1)[0]
        for check in before:
            if check.operation.startswith(owner + ".actions."):
                dependencies[check.operation].update(dependencies[item.operation])
        dependencies[item.operation].update(
            check.operation for check in before
            if check.operation.startswith(owner + ".actions.")
            or (check.operation.startswith("repository.") and not check.artifact_references)
        )
    try:
        order = list(TopologicalSorter({name: sorted(required) for name, required in dependencies.items()}).static_order())
    except ValueError as exc:
        return preparation_failed(str(exc))
    results: list[dict[str, Any]] = []
    available: dict[str, list[str]] = {}
    for item in prepared:
        maps = [item.selected_artifacts or {}, *(item.build_check_artifacts or {}).values()]
        for files in maps:
            for key, paths in files.items():
                if key in available and paths != available[key]:
                    return preparation_failed(f"Conflicting selected artifacts for {key}")
                available[key] = list(paths)

    def run(item):
        if item.test_context is not None:
            item = replace(item, test_context={**item.test_context, "commit": item.commit})
        result = operations.execute_prepared_operation(
            item, report_directory=report_directory, diagnostic_owner=diagnostic_owner,
            successful_results=(successful_results, results),
        )
        results.append(result)
        return result

    def produced_files(item, result):
        if (result.get("build_tag") or result.get("prepared_receipt") or result.get("pending_acceptance")) and result.get("artifacts"):
            return result["artifacts"]
        reference = item.operation.rsplit(".actions.", 1)[0]
        produced: dict[str, list[str]] = {}
        for step in result.get("step_results", []):
            output = step.get("result", {})
            if output.get("schema") not in {"ceratops-builder-output", sdlc_results.COMMITTED_BUILD_RECEIPT_SCHEMA}:
                continue
            directory = dict(item.parameters).get("artifact_directory")
            files = store_artifacts.build_result_artifact_paths(
                item.repo_root, output, reference,
                output_directory=pathlib.Path(directory) if directory else None)
            result["artifact_records"] = files["records"]
            result["installationArtifactPath"] = files.get("installationArtifactPath")
            for key, paths in files["paths"].items():
                produced.setdefault(key, []).extend(paths)
        return {key: list(dict.fromkeys(paths)) for key, paths in produced.items()}

    def missing_artifacts(item):
        return ({*item.artifact_references,
                 *(ref for refs in item.build_check_references.values() for ref in refs)}
                - available.keys())

    def blocked(item, reasons):
        results.append({
            "operation": item.operation, "check_group": item.check_group,
            "status": "tests_failed" if item.check_phase else "operation_failed",
            "steps": [], "blocked": True,
            "message": "Required work is not ready: " + ", ".join(sorted(reasons)),
        })

    preparation_cleanup: dict[str, Any] = {}
    if prepared:
        owner, action = diagnostic_owner or (prepared[0].repo_root, "operation")
        operations.remove_resolved_failures(
            preparation_cleanup, report_directory=report_directory, repo_root=owner, action=action,
            resolved_failures=(preparation_id,),
        )
    source_results = {(value.get("operation"), value.get("check_group")): value
                      for value in _completed_checks(successful_results)}
    levels = ("alpha", "beta", "rc", "final")

    def sufficient_level(result, item):
        return (result.get("qualification_level") in levels
                and levels.index(result["qualification_level"]) >= levels.index(item.qualification_level))

    comparisons: dict[str, dict[str, Any]] = {
        item.operation: value for item in builds
        if (value := (build_context or {}).get('comparisons', {}).get((item.operation, item.build_target))) is not None
        and value['result'] is not None
    }

    def prepare_build_or_reuse(item):
        reference = item.operation.split(".actions.", 1)[0]
        current_commit = operations.repository_commit(item.repo_root)
        if (item.operation in comparisons
                and comparisons[item.operation]["compared_commit"] != current_commit):
            # Another producer may have prepared a version in a shared manifest.
            # Recompute this package's decision against the resulting source.
            del comparisons[item.operation]
        if item.operation not in comparisons:
            comparison = recorded_build(item.with_artifacts(available), {
                ref: available[ref] for ref in item.artifact_references if ref in available},
                supplier_results=[*results, *(build_context or {}).get("supplied_results", [])])
            comparisons[item.operation] = comparison
            if comparison.get("abandoned_decisions"):
                current = reuse_operation_checks.CheckResultStore(item.repo_root).current
                obsolete = set(comparison["abandoned_decisions"])
                for entry in list(current.value["entries"].values()):
                    if entry["kind"] == "check-decision" and entry["record"].get("decision_id") in obsolete:
                        current.remove_deleted("check-decision", {entry["check_id"]}, entry["target"])
                current.remove_deleted("pending-build", {item.operation}, {"target": item.build_target})
                if build_context is not None:
                    build_context.setdefault("abandoned_decisions", set()).update(obsolete)
            if comparison["result"] is None and item.deferred_parameters:
                # Ask for real builder arguments before allocation, version
                # writes or command execution. Reusable work never needs them.
                operations.prepare_operations(item.repo_root, [
                    operations.OperationRequest(item.operation, parameters_if_declared=dict(item.parameters))
                ], item.contract_path, context=item.handoff_mode, artifacts=available)
            if (comparison["result"] is None and item.result_schema == "ceratops-builder-output"
                    and build_context is not None):
                target = item.build_target or dict(item.parameters).get("target", "native")
                key = (reference, target)
                allocation = build_context['allocations'].get(reference)
                if allocation is None:
                    raise operations.OperationError(f'{reference}: source changed after package versions were prepared.')
                parameters = {**dict(item.parameters), "version": allocation.version,
                              "artifact_directory": str(allocation.target_output(target)), "target": target}
                refreshed = operations.prepare_operations(item.repo_root, [
                    operations.OperationRequest(item.operation, parameters_if_declared=parameters)
                ], item.contract_path, context=item.handoff_mode, artifacts=available)[0]
                refreshed = replace(refreshed, qualification_level=item.qualification_level, build_target=target,
                                    source_input_paths=allocation.declared_input_paths, test_context=item.test_context,
                                    current_version=allocation.version, version_explicit=item.version_explicit)
                commands[item.operation] = refreshed
                by_reference[reference] = refreshed
                build_context["transactions"][key] = allocation
                build_context["prepared"][key] = refreshed
                receipt_path = item.repo_root / allocation.receipt_path(target)
                if receipt_path.is_file():
                    # An accepted target may be waiting only for its result commit
                    # or tag. Read its current files; do not replay its builder/tests.
                    import complete_artifact_builds
                    prepared_receipts = complete_artifact_builds.load_prepared_versioned_receipts(allocation, target=target)
                    loaded = complete_artifact_builds._prepared_receipt_set(allocation, prepared_receipts, allow_partial=True)
                    saved, receipt = loaded[target]
                    if ({key: receipt[key] for key in ("commandsAndSettings", "platformAndTools")}
                            == collect_build_details(refreshed)):
                        produced_paths = [str(allocation.target_output(target) / record["path"]) for record in receipt["artifacts"]]
                        if saved.summary_raw is None:
                            raise operations.OperationError("The prepared package is missing its check summary.")
                        summary = sdlc_results.parse_check_summary(saved.summary_raw)
                        comparison["result"] = {
                            "operation": item.operation, "status": "completed", "steps": [],
                            "commit": refreshed.commit, "qualification_level": sdlc_results.build_qualification(allocation.version),
                            "parameters": dict(refreshed.parameters),
                            "artifact_inputs": reuse_operation_checks.artifact_inputs(item.repo_root, refreshed.selected_artifacts or {}),
                            "artifact_identity": receipt["identity"], "artifact_records": receipt["artifacts"],
                            "installationArtifactPath": receipt["installationArtifactPath"],
                            "check_summary": summary, "artifacts": {reference: produced_paths},
                            "prepared_receipt": True, "step_results": [],
                        }
                        build_context["receipts"][key] = saved
            comparison["compared_commit"] = operations.repository_commit(item.repo_root)
        comparison = comparisons[item.operation]
        pending_result = comparison["result"]
        if pending_result is not None and pending_result.get("pending_acceptance") and build_context is not None:
            import complete_artifact_builds
            identity = pending_result["artifact_identity"]
            target = identity["target"]
            key = (reference, target)
            if key not in build_context["transactions"]:
                transaction = complete_artifact_builds.read_artifact_build(item.repo_root,
                    repository=identity["repository"], release_bundle=sdlc_results.receipt_storage_key(identity),
                    version=identity["version"], required_targets=build_context["targets"][reference],
                    build_result=pending_result)
                refreshed = operations.prepare_operations(item.repo_root, [operations.OperationRequest(
                    item.operation, parameters_if_declared=pending_result["parameters"])
                ], item.contract_path, context=item.handoff_mode, artifacts=available)[0]
                refreshed = replace(refreshed, qualification_level=item.qualification_level, build_target=target,
                    source_input_paths=transaction.declared_input_paths, current_version=transaction.version,
                    check_answers=item.check_answers, test_context=item.test_context,
                    build_details=comparison["build_details"])
                commands[item.operation] = refreshed
                by_reference[reference] = refreshed
                build_context["transactions"][key] = transaction
                build_context["prepared"][key] = refreshed
        return comparisons[item.operation]

    def run_check(item):
        owner = item.operation.split(".actions.", 1)[0]
        producer = by_reference.get(owner)
        previous = prepare_build_or_reuse(producer)["result"] if producer is not None else None
        pending = previous is not None and previous.get("pending_acceptance")
        # The accepted build covers its own files and the direct dependencies
        # matched by recorded_build. A check-only dependency still needs the runner.
        if (item.automatic_check and producer is not None and previous is not None and not pending
                and set(item.artifact_references) <= {owner, *producer.artifact_references}
                and set(producer.artifact_references) <= available.keys()):
            # The original artifact acceptance remains attached to its original
            # check versions. This records a skipped automatic gate, not a new pass.
            automatic_result: dict[str, Any] = {"operation": item.operation, "status": "no_op",
                        "no_op": "accepted_artifact_unchanged", "steps": []}
            results.append(automatic_result)
            return automatic_result
        original = source_results.get((item.operation, item.check_group))
        # Pending package bytes may be reusable even when its test inputs changed.
        # Let the check runner select a pass against this checkout's declared inputs.
        if (not pending and item.check_results is None and not item.artifact_references and original
                and original.get("commit") == item.commit and sufficient_level(original, item)
                and original.get("parameters", {}) == dict(item.parameters)):
            results.append(original)
            return original
        current_commit = operations.repository_commit(item.repo_root)
        if item.commit != current_commit:
            item = replace(item, commit=current_commit)
        return run(item.with_artifacts(available))

    for item in setup:
        if run(item)["status"] in operations.FAILED_STATUSES | {"decision_required"}:
            break
    if not any(item["status"] in operations.FAILED_STATUSES | {"decision_required"} for item in results):
        accepted = {item["operation"]: item for item in _successful_builds(successful_results)}
        completed_work: set[str] = set()
        for operation in order:
            item = commands[operation]
            if reasons := (dependencies[operation] - completed_work) | missing_artifacts(item):
                blocked(item, reasons)
                continue
            if item.category == "pre-build-checks":
                if operation.startswith("repository.") and not item.artifact_references:
                    for producer in list(by_reference.values()):
                        if not (build_dependencies(producer) - available.keys()):
                            prepare_build_or_reuse(producer)
                checked = run_check(item)
                if checked["status"] == "decision_required":
                    break
                if checked["status"] not in operations.FAILED_STATUSES:
                    completed_work.add(operation)
                elif operation.startswith("repository.") and not item.artifact_references:
                    # A repository-wide source gate protects the entire batch.
                    break
                continue
            reference = operation.rsplit(".actions.", 1)[0]
            item = replace(item, commit=operations.repository_commit(item.repo_root))
            commands[operation] = item
            available.pop(reference, None)
            item = item.with_artifacts(available)
            original = accepted.get(operation)
            try:
                inputs = reuse_operation_checks.artifact_inputs(item.repo_root, dict(item.selected_artifacts or {}))
                check_inputs = {
                    group: reuse_operation_checks.artifact_inputs(item.repo_root, files)
                    for group, files in (item.build_check_artifacts or {}).items()
                }
                comparison = None
                if original is None or build_context is not None:
                    comparison = prepare_build_or_reuse(item)
                    item = replace(commands[operation], commit=operations.repository_commit(item.repo_root)).with_artifacts(available)
                    original = comparison["result"]
                    if original is not None:
                        original = {**original, "commit": item.commit}
                # A dependent producer can prepare its version only after its
                # suppliers finish. Check that new source before running it.
                gates_failed = False
                for gate in before:
                    if not gate.operation.startswith("repository.") or gate.artifact_references:
                        continue
                    latest = next((value for value in reversed(results) if value.get("operation") == gate.operation), None)
                    if latest is not None and latest.get("commit") not in {None, item.commit}:
                        results[:] = [value for value in results if value.get("operation") != gate.operation]
                        gate_result = run_check(replace(gate, commit=item.commit))
                        if gate_result["status"] == "decision_required":
                            break
                        if gate_result["status"] in operations.FAILED_STATUSES:
                            gates_failed = True
                            break
                if any(value["status"] == "decision_required" for value in results):
                    break
                if gates_failed:
                    blocked(item, ["repository checks failed after source preparation"])
                    break
                if (original and original.get("commit") == item.commit
                        and sufficient_level(original, item)
                        and original.get("parameters", {}) == dict(item.parameters)
                        and original.get("artifact_inputs", {}) == inputs
                        and (original.get("build_tag") or original.get("build_check_artifact_inputs", {}) ==
                             {group: files for group, files in check_inputs.items() if files})
                        and (produced := produced_files(item, original))):
                    result = {**original, "build_decision": "reused"}
                    results.append(result)
                else:
                    target_key = (reference, item.build_target or dict(item.parameters).get("target", "native"))
                    records_receipt = build_context is not None and target_key in build_context["prepared"]
                    required_tools = item.prerequisites.get("tools", {})
                    if records_receipt or any("version" in tool for tool in required_tools.values()):
                        # Bind the measured compiler to this attempt before it produces files.
                        item = replace(item, build_details=collect_build_details(item))
                        if records_receipt:
                            build_context["prepared"][target_key] = item
                    result = run(item)
                    if comparison is not None:
                        result["rebuild_reasons"] = comparison["rebuild_reasons"]
                    if any(step.get("result", {}).get("status") != "passed"
                           for step in result.get("step_results", [])
                           if step.get("result", {}).get("schema") == "ceratops-builder-output"):
                        result.update(status="operation_failed", message="Build returned an unsuccessful artifact result.")
                    produced = produced_files(item, result) if result["status"] not in operations.FAILED_STATUSES else {}
                if result["status"] not in operations.FAILED_STATUSES:
                    result.setdefault("qualification_level", item.qualification_level)
                    result["parameters"] = dict(item.parameters)
                    key = (reference, item.build_target or dict(item.parameters).get("target", "native"))
                    if build_context and key in build_context["transactions"]:
                        transaction = build_context["transactions"][key]
                        result["artifact_identity"] = sdlc_results.artifact_identity(
                            transaction.repository, transaction.release_bundle, transaction.version,
                            key[1], transaction.attempt_id)
                    result["artifact_inputs"] = inputs
                    if any(check_inputs.values()):
                        result["build_check_artifact_inputs"] = {group: files for group, files in check_inputs.items() if files}
                    result["artifacts"] = produced
                    available.update(produced)
                    completed_work.add(operation)
                    if (build_context and key in build_context["transactions"]
                            and not result.get("build_tag") and not result.get("prepared_receipt")
                            and not result.get("pending_acceptance")):
                        transaction = build_context["transactions"][key]
                        result["supplier_identities"] = {
                            ref: value["artifact_identity"]
                            for value in _successful_builds([*results, *build_context.get("supplied_results", [])])
                            if (ref := value["operation"].rsplit(".actions.", 1)[0]) in inputs
                            and value.get("artifact_identity")
                        }
                        reuse_operation_checks.CheckResultStore(item.repo_root).current.put(
                            "pending-build", item.operation, {"target": key[1]}, {
                                "operation": item.operation, "version": transaction.version,
                                "source_commit": transaction.pre_test_commit,
                                "source_definition": {
                                    "sdlcPath": (item.repo_root / (item.contract_path or operations.DEFAULT_CONTRACT)
                                                 ).relative_to(item.repo_root).as_posix(),
                                    "deliverable": reference,
                                },
                                "inputs": item.build_details, "dependencies": inputs,
                                "files": reuse_operation_checks.artifact_inputs(item.repo_root, produced),
                                "result": result,
                            })
            except (OSError, ValueError, KeyError, TypeError, store_artifacts.OperationError) as exc:
                failure = {**getattr(exc, "payload", {}), "operation": operation,
                           "status": "result_invalid", "message": str(exc)}
                if results and results[-1].get("operation") == operation:
                    results[-1].update(failure)
                else:
                    results.append(failure)
        source_gate_failed = any(
            result["status"] in operations.FAILED_STATUSES
            and result["operation"].startswith("repository.actions.pre-build-checks.")
            and not commands[result["operation"]].artifact_references
            for result in results
        )
        awaiting_answer = any(value["status"] == "decision_required" for value in results)
        for item in (() if source_gate_failed or awaiting_answer else after):
            owner = item.operation.rsplit(".actions.", 1)[0]
            required = {by_reference[ref].operation for ref in item.artifact_references if ref in by_reference}
            required.update(check.operation for check in before if check.operation.startswith(owner + ".actions."))
            if reasons := (required - completed_work) | missing_artifacts(item):
                blocked(item, reasons)
            else:
                if run_check(item)["status"] == "decision_required":
                    break

    if not any(item["status"] in operations.FAILED_STATUSES | {"decision_required"} for item in results):
        for item in (delivery if run_delivery else []):
            reference = item.operation.rsplit(".actions.", 1)[0]
            # None means an explicit installation request. A mapping means the
            # caller supplied the last published/accepted delivery's hashes;
            # it is independent of the worktree's previous build.
            if delivery_baseline is not None and reference in delivery_baseline:
                current_files = reuse_operation_checks.artifact_inputs(
                    item.repo_root, {reference: available[reference]}) if reference in available else {}
                current_hashes = sorted(record["sha256"] for record in current_files.get(reference, []))
                if current_hashes and current_hashes == sorted(delivery_baseline[reference]):
                    results.append({"operation": item.operation, "status": "no_op",
                                    "no_op": "no_deliverable_change", "steps": []})
                    continue
            if run(item.with_artifacts(available))["status"] in operations.FAILED_STATUSES:
                break
    # An operation can finish only by returning its outcome. Missing outcomes
    # must not turn an incomplete batch into an accepted source commit.
    required_operations = [*setup, *before, *builds, *after, *(delivery if run_delivery else [])]
    outcomes = {value["operation"]: value for value in results}
    stopped = any(value["status"] in operations.FAILED_STATUSES | {"decision_required"} for value in results)
    for item in required_operations:
        value = outcomes.get(item.operation)
        if value is None and not stopped:
            results.append({"operation": item.operation, "status": "result_invalid", "steps": [],
                            "message": "Required operation did not return an outcome: " + item.operation})
        elif (value is not None and item.check_results is not None and value.get("status") == "completed"
              and not value.get("check_result") and not value.get("check_summary")):
            value.update(status="result_invalid",
                         message="Required check did not return its recorded result: " + item.operation)
    failed = [item for item in results if item["status"] in operations.FAILED_STATUSES]
    decisions = [item for item in results if item["status"] == "decision_required"]
    failed_names = {item["operation"] for item in failed}
    completed = [item["operation"] for item in results
                 if item["status"] in {"completed", "no_op"}
                 and item["operation"] not in failed_names]
    final_result = {**preparation_cleanup, **(failed[0] if failed else decisions[0] if decisions else {}),
                    "status": failed[0]["status"] if failed else "decision_required" if decisions else "completed", "results": results,
                    "artifacts": available,
                    "deferred_handoffs": [handoff for result in results for handoff in result.get("deferred_handoffs", [])],
                    "completed_operations": completed,
                    "pending_operations": list(dict.fromkeys(item.operation for item in required_operations
                                                             if item.operation not in completed))}
    final_result["builds"] = [
        {"deliverable": value["operation"].split(".actions.", 1)[0],
         "target": by_reference[value["operation"].split(".actions.", 1)[0]].build_target
                   or dict(by_reference[value["operation"].split(".actions.", 1)[0]].parameters).get("target"),
         "decision": value.get("build_decision", "built"),
         "reasons": value.get("rebuild_reasons", [])}
        for value in results if value.get("operation", "").endswith(".actions.build")
    ]
    final_result["checks"] = [
        {"operation": value["operation"], "phase": next(
            item.check_phase for item in prepared if item.operation == value["operation"]),
         "status": value["status"],
         **{key: value[key] for key in ("check_decision", "check_result", "check_outcome", "check_baseline", "no_op") if key in value},
         **({"outcomes": [{key: check[key] for key in
                          ("id", "kind", "status", "result_id", "check_version", "execution") if key in check}
                         for check in value["check_summary"]["checks"]]}
            if value.get("check_summary") else {})}
        for value in results if any(item.operation == value.get("operation") and item.check_phase for item in prepared)
    ]
    final_result["delivery"] = [
        {"operation": item.operation, "deliverable": item.operation.split(".actions.", 1)[0],
         "artifacts": available.get(item.operation.split(".actions.", 1)[0], []),
         "status": next((value["status"] for value in results if value.get("operation") == item.operation), "pending")}
        for item in delivery
    ]
    if failed:
        final_result["message"] = failed[0].get("message", "Required build/check did not complete.")
    if (build_context or {}).get("abandoned_decisions"):
        final_result["answer_not_applied"] = "The pending package changed; the check must report a fresh result before accepting an answer."
    if prepared:
        operations.remove_operation_failures(final_result, report_directory=report_directory,
                                             diagnostic_owner=diagnostic_owner or (prepared[0].repo_root, "operation"))
    return final_result
