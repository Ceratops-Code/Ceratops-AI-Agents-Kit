#!/usr/bin/env python3
"""Complete qualified artifact builds with exact receipts, commits and tags.

This imported owner consumes accepted files; it never builds or selects tests.
The immutable tag is the completion boundary. Fresh calls finish missing effects
from their final paths without repeating accepted work.
"""

from __future__ import annotations

import hashlib
import json
import ntpath
import os
import pathlib
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

import sdlc_results
from ceratops_repo_compatibility_engine.sdlc_contract_validation import (
    deliverable_source_files,
)
from sdlc_results import StepResultError
from retain_check_results import CurrentCheckResults
from store_artifacts import (
    ArtifactVersionTransaction,
    OperationError,
    RecoveryRequired,
    _artifact_tag_exists,
    _build_directory,
    _git_text,
    _inputs_match_commit,
    _require_transaction_target,
    _validated_commit,
    _validated_repository,
    _validated_targets,
    _validated_worktree,
    _version_classification,
    _write_transaction_record,
)


class NoPreparedBuildReceipt(FileNotFoundError):
    """The allocated build has no qualified receipt yet."""


@dataclass(frozen=True)
class PreparedBuildReceipt:
    """Exact qualified receipt bytes handed to commit completion."""

    target: str
    receipt_path: str
    worktree_path: pathlib.Path
    raw: bytes
    summary_raw: bytes | None
    sha256: str
    store_files: tuple[Mapping[str, Any], ...]
    git_files: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True)
class CompletedArtifactVersion:
    """The immutable commit, tag, and receipts of one completed version."""

    final_commit: str
    tag: str
    build_receipts: tuple[pathlib.Path, ...]
    artifact_receipts: tuple[pathlib.Path, ...]


def _receipt_store_records(receipt: Mapping[str, Any]) -> list[dict[str, Any]]:
    records = [
        *receipt["artifactInputs"],
        *receipt["checkInputs"],
        *(artifact for item in receipt["dependencies"] for artifact in item["artifacts"]),
        *receipt["artifacts"],
    ]
    return [dict(item) for item in records if item["root"] == "store"]


def _receipt_git_inputs(receipt: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        dict(item)
        for item in [*receipt["artifactInputs"], *receipt["checkInputs"]]
        if item["root"] == "git"
    ]


def _receipt_git_results(receipt: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [dict(receipt["checkSummary"])] if "checkSummary" in receipt else []


def _verify_output_inventory(
    root: pathlib.Path, records: Sequence[Mapping[str, Any]]
) -> None:
    expected = {str(item["path"]) for item in records}
    actual: set[str] = set()
    for parent, directories, files in os.walk(root, followlinks=False):
        for name in directories:
            sdlc_results._plain_path(
                pathlib.Path(parent) / name,
                directory=True,
                label="Artifact directory",
            )
        for name in files:
            path = pathlib.Path(parent) / name
            sdlc_results._plain_path(path, label="Artifact file")
            relative = path.relative_to(root).as_posix()
            if relative != "artifact-receipt.json" and not relative.startswith(".diagnostics/"):
                actual.add(relative)
    if actual != expected:
        raise OperationError("Artifact output contains missing or unlisted files.")
    for record in records:
        sdlc_results._verify_bundle_file(root, record)


def _verify_worktree_record(
    source_root: pathlib.Path, record: Mapping[str, Any]
) -> pathlib.Path:
    relative = sdlc_results._bundle_relative_path(
        str(record["path"]), label="Git result"
    )
    source, _info = sdlc_results._plain_path(
        source_root.joinpath(*relative.parts), label="Git result"
    )
    if not source.is_relative_to(source_root):
        raise OperationError("Git result escapes its worktree.")
    sdlc_results._verify_bundle_file(source_root, record)
    return source


def _persist_exact_bytes(
    path: pathlib.Path,
    raw: bytes,
    *,
    label: str,
    parser: Callable[[bytes], Any],
) -> None:
    """Write final bytes directly; replace only an invalid interrupted write."""

    _build_directory(path.parent)
    if path.exists() or path.is_symlink():
        checked, _info = sdlc_results._plain_path(path, label=label)
        existing = checked.read_bytes()
        if existing == raw:
            return
        try:
            parser(existing)
        except (OSError, StepResultError, UnicodeError, ValueError, RecursionError):
            pass
        else:
            raise RecoveryRequired(f"Saved {label} conflicts with prepared bytes.")
    with path.open("wb" if path.exists() else "xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    if path.read_bytes() != raw:
        raise RecoveryRequired(f"Written {label} bytes could not be verified.")


def _validate_prepared_receipt(
    transaction: ArtifactVersionTransaction,
    target: str,
    raw: bytes,
) -> dict[str, Any]:
    try:
        receipt = sdlc_results.parse_committed_build_receipt(raw).value
    except StepResultError as exc:
        raise OperationError(str(exc)) from exc
    expected_identity = sdlc_results.artifact_identity(
        transaction.repository, transaction.release_bundle, transaction.version, target, transaction.attempt_id)
    if receipt["identity"] != expected_identity:
        raise OperationError("Prepared receipt identity does not match its reservation.")
    if tuple(sorted(receipt["requiredTargets"])) != transaction.required_targets:
        raise OperationError("Prepared receipt targets do not match its reservation.")
    if receipt["preTestCommit"] != transaction.pre_test_commit:
        raise OperationError("Prepared receipt does not identify checkpoint B.")
    if receipt["receiptPath"] != transaction.receipt_path(target):
        raise OperationError("Prepared receipt uses the wrong target layout.")
    for artifact in receipt["artifacts"]:
        if transaction.version not in pathlib.PurePosixPath(artifact["path"]).name:
            raise OperationError("Artifact filename must contain the full version.")
    return receipt


def _prepared_result(
    transaction: ArtifactVersionTransaction,
    target: str,
    raw: bytes,
    summary_raw: bytes | None,
) -> PreparedBuildReceipt:
    receipt = _validate_prepared_receipt(transaction, target, raw)
    store_files = tuple(
        {
            "root": "store",
            "path": item["path"],
            "size": item["size"],
            "sha256": item["sha256"],
        }
        for item in sorted(
            _receipt_store_records(receipt), key=lambda value: value["path"]
        )
    )
    git_files = tuple(_receipt_git_results(receipt))
    if git_files and (summary_raw is None or len(summary_raw) != git_files[0]["size"]
                      or hashlib.sha256(summary_raw).hexdigest() != git_files[0]["sha256"]):
        raise RecoveryRequired("Prepared check summary does not match its build receipt.")
    relative = sdlc_results._bundle_relative_path(
        receipt["receiptPath"], label="Prepared build receipt"
    )
    return PreparedBuildReceipt(
        target=target,
        receipt_path=receipt["receiptPath"],
        worktree_path=transaction.repo_root.joinpath(*relative.parts),
        raw=raw,
        summary_raw=summary_raw,
        sha256=hashlib.sha256(raw).hexdigest(),
        store_files=store_files,
        git_files=git_files,
    )


def prepare_versioned_build_receipt(
    transaction: ArtifactVersionTransaction,
    target: str,
    receipt: Mapping[str, Any] | None,
    *,
    prepared_operation=None, command_result=None, completed_results=(),
    required_checks: Mapping[str, Any] | None = None,
    check_summaries: Sequence[Mapping[str, Any]] = (),
) -> PreparedBuildReceipt:
    """Save the exact files for the result commit in the checkout's shared pending-build entry."""

    _require_transaction_target(transaction, target)
    if prepared_operation is not None:
        from store_artifacts import measure_build_file
        item = prepared_operation
        if command_result is None or command_result.get("status") != "completed":
            raise OperationError("Only a completed builder can produce an accepted receipt.")
        if any(result.get("status") not in {"completed", "no_op"} for result in completed_results):
            raise OperationError("Required checks must finish before recording acceptance.")
        saved_path = transaction.repo_root / transaction.receipt_path(target)
        if command_result.get("pending_acceptance") and saved_path.is_file():
            # A retry after the result commit must retain the original summary,
            # even if today's repository checks now name that later commit.
            # Incomplete receipt writes still use the normal writer below.
            sdlc_results._plain_path(saved_path, label="Prepared build receipt")
            try:
                prepared, = load_prepared_versioned_receipts(transaction, target=target)
            except StepResultError:
                pass
            else:
                _prepared_receipt_set(transaction, [prepared], allow_partial=True)
                return prepared
        records = [{key: value for key, value in record.items() if key != "deliverable"}
                   for record in command_result.get("artifact_records", [])]
        if not records:
            raise OperationError("Builder returned no measured package files.")
        source_checks, artifact_tests, required = [], [], []
        owner = item.operation.split(".actions.", 1)[0]
        source_definition = {
            "id": "source", "deliverable": owner,
            "sdlcPath": (item.repo_root / (item.contract_path or ".ceratops/sdlc/sdlc.yml")
                         ).relative_to(item.repo_root).as_posix(),
        }
        if required_checks is None:
            raise OperationError("Receipt preparation requires the selected SDLC checks.")
        outcomes = {result["operation"]: result for result in completed_results}
        selected_checks = []
        for operation, declaration in required_checks.items():
            result = outcomes.get(operation)
            if result is None or (result["status"] == "no_op" and not declaration.no_op_reason):
                raise OperationError(f"Missing required check result: {operation}")
            if result["status"] == "no_op":
                continue
            check_id = "check-" + hashlib.sha256(operation.encode()).hexdigest()[:24]
            # The runner can reuse an identical command under its original
            # group name. Keep the exact selected outcome, including its ID.
            original = result.get("check_result", {})
            observed: dict[str, Any] = next((
                check for check in result.get("check_summary", {}).get("checks", [])
                if check.get("kind") == "repository-check" and
                (not original or check.get("result_id") == original["result_id"])), {})
            selected_checks.append((declaration, result, observed))
            version = (observed.get("check_version") or original.get("check_version")
                       or result.get("commit") or transaction.pre_test_commit)
            common: dict[str, Any] = {"id": check_id, "version": version, "status": "passed"}
            if ".pre-build-checks." in operation:
                source_checks.append({**common, "inputs": [source_definition["id"]]})
                required.append({"kind": "source-check", "id": check_id, "version": version})
            else:
                artifact_tests.append({**common, "artifacts": [
                    {key: record[key] for key in ("root", "path", "sha256")} for record in records]})
                required.append({"kind": "artifact-test", "id": check_id, "version": version})
        builder_checks = {check["id"]: check for check in command_result.get("check_summary", {}).get("checks", [])}
        for group_name in item.build_check_groups:
            check = builder_checks.get(group_name)
            if not check or check["status"] != "passed" or not check.get("result_id"):
                raise OperationError(f"Missing passing builder check: {group_name}")
            common = {"id": check["id"], "version": check["check_version"],
                      "status": "passed"}
            artifact_tests.append({**common, "artifacts": [
                {key: record[key] for key in ("root", "path", "sha256")} for record in records]})
            required.append({"kind": "artifact-test", "id": common["id"], "version": common["version"]})
        dependencies = []
        for reference, files in (item.selected_artifacts or {}).items():
            if reference not in item.artifact_references:
                continue
            # Consume the exact accepted supplier, preserving its version and
            # acceptance. Package bytes copied here belong to this version.
            supplier = next((result for result in completed_results
                             if result.get("operation") == reference + ".actions.build"), None)
            if supplier is None:
                raise OperationError(f"Missing supplier result for {reference}.")
            identity = supplier.get("artifact_identity")
            accepted = next((step.get("result") for step in supplier.get("step_results", [])
                             if step.get("result", {}).get("schema") == sdlc_results.COMMITTED_BUILD_RECEIPT_SCHEMA), None)
            if identity is None and accepted:
                identity = accepted["identity"]
            if identity is None:
                raise OperationError(f"Supplier {reference} has no version identity.")
            source_records = supplier.get("artifact_records") or (accepted["artifacts"] if accepted else [])
            source_paths = supplier.get("artifacts", {}).get(reference, [])
            if len(source_paths) != len(source_records):
                raise OperationError(f"Supplier {reference} has incomplete file records.")
            recorded_files = {pathlib.Path(path).resolve(): record
                              for path, record in zip(source_paths, source_records, strict=True)}
            copied = []
            for filename in files:
                source = pathlib.Path(filename)
                original = recorded_files.get(source.resolve())
                if original is None:
                    raise OperationError(f"Supplier did not report the required file: {filename}")
                relative = (f"dependencies/{sdlc_results.receipt_storage_key(identity)}/"
                            f"{identity['version']}/{identity['target']}/{original['path']}")
                destination = transaction.target_output(target) / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                record = (measure_build_file(transaction.target_output(target), {"type": "dependency", "path": relative})
                          if destination.is_file() else None)
                if record is None or any(record[field] != original[field] for field in ("sha256", "size")):
                    destination.write_bytes(source.read_bytes())
                    record = measure_build_file(transaction.target_output(target), {"type": "dependency", "path": relative})
                if any(record[field] != original[field] for field in ("sha256", "size")):
                    raise OperationError(f"Supplier file changed since its build: {filename}")
                record["root"] = "store"
                copied.append(record)
            dependencies.append({key: value for key, value in identity.items() if key != "attemptId"} | {
                "acceptanceId": accepted["acceptance"]["id"] if accepted else identity["attemptId"],
                "artifacts": copied})
        receipt = {
            "schema": sdlc_results.COMMITTED_BUILD_RECEIPT_SCHEMA, "status": "passed",
            "identity": sdlc_results.artifact_identity(transaction.repository, transaction.release_bundle,
                                                      transaction.version, target, transaction.attempt_id),
            "requiredTargets": list(transaction.required_targets), "preTestCommit": transaction.pre_test_commit,
            "acceptance": {"operation": item.operation, "id": transaction.attempt_id},
            "receiptPath": transaction.receipt_path(target), "sourceDefinition": source_definition,
            "artifactInputs": [], "checkInputs": [],
            "dependencies": dependencies, "artifacts": records,
            "installationArtifactPath": command_result["installationArtifactPath"],
            "requiredChecks": required, "sourceChecks": source_checks, "artifactTests": artifact_tests,
            "committedResultPaths": [transaction.receipt_path(target)],
            **item.build_details,
        }
    if receipt is None:
        raise OperationError("Receipt preparation requires completed build outputs.")
    value = deepcopy(dict(receipt))
    summary = compose_check_summary(value, check_summaries, source_root=transaction.repo_root)
    if prepared_operation is not None and command_result is not None and command_result.get("pending_acceptance"):
        tested = command_result.get("commit")
        if tested != transaction.pre_test_commit:
            if not sdlc_results._is_git_commit(tested) or tested != prepared_operation.commit:
                raise RecoveryRequired("Pending build lost the revision selected for its checks.")
            # Build inputs and files were selected independently of the checks.
            # A supplier used by the builder need not also be tested by a check.
            reference = prepared_operation.operation.split(".actions.", 1)[0]
            if command_result.get("artifact_identity") != value["identity"]:
                raise RecoveryRequired("The tested package belongs to a different build attempt.")
            expected = {
                reference: {(str((transaction.target_output(target) / record["path"]).resolve()), record["sha256"])
                            for record in value["artifacts"]}
            }
            for supplier, files in command_result.get("artifact_inputs", {}).items():
                identity = command_result.get("supplier_identities", {}).get(supplier)
                current = next((row.get("artifact_identity") for row in completed_results
                                if row.get("operation") == supplier + ".actions.build"), None)
                if not identity or identity != current:
                    raise RecoveryRequired(f"The tested build used a different dependency identity for {supplier}.")
                expected[supplier] = {(record["path"], record["sha256"]) for record in files}
            # Keep the check runner's original pass and revision. The selected
            # pass must cover the files its own declaration actually consumes.
            passes = {check["result_id"]: check for check in summary["checks"]
                      if check.get("kind") == "repository-check" and check.get("result_id")}
            tested_paths: set[str] = set()
            for declaration, result, observed in selected_checks:
                operation = declaration.operation
                selected = result.get("artifact_inputs", {})
                if declaration.check_results is not None:
                    check = passes.get(observed.get("result_id"))
                    if not check or check != observed or check["status"] != "passed":
                        raise RecoveryRequired(f"Missing passing result for {operation}.")
                    group = summary["inputGroups"].get(check.get("inputGroup"), {})
                    revision = group.get("workVersion")
                    if (not sdlc_results._is_git_commit(revision)
                            or revision != check.get("candidate_id", revision)
                            or revision != result.get("check_result", {}).get("candidate_id", revision)
                            or (result.get("check_decision") != "reused" and revision != result["commit"])):
                        raise RecoveryRequired(f"Passing check has different execution evidence for {operation}.")
                    selected = group.get("scope", {}).get("artifacts", {})
                    for field in ("productInputs", "checkInputs", "dependencies"):
                        tested_paths.update(group.get(field, {}))
                for supplier in expected.keys() & set(declaration.artifact_references):
                    if {(f["path"], f["sha256"]) for f in selected.get(supplier, [])} != expected[supplier]:
                        raise RecoveryRequired(f"Passing check names different package files for {supplier}.")
            if not _inputs_match_commit(transaction.repo_root, tested, tuple(tested_paths)):
                raise RecoveryRequired("Passing check inputs differ from their tested revision.")
            value["testedCommit"] = tested
    summary_raw = (json.dumps(summary, sort_keys=True, separators=(",", ":"),
                              ensure_ascii=True, allow_nan=False) + "\n").encode()
    summary_path = str(pathlib.PurePosixPath(transaction.receipt_path(target)).with_name("build_check_summary.json"))
    value["tag"] = f"{transaction.release_bundle}/{transaction.version}"
    value["checkSummary"] = {
        "root": "git", "path": summary_path, "size": len(summary_raw),
        "sha256": hashlib.sha256(summary_raw).hexdigest(),
    }
    value["committedResultPaths"] = sorted(set(value["committedResultPaths"]) | {summary_path})
    try:
        raw = sdlc_results.encode_new_receipt(value)
    except StepResultError as exc:
        raise OperationError(str(exc)) from exc
    validated = _validate_prepared_receipt(transaction, target, raw)

    for record in _receipt_git_inputs(validated):
        sdlc_results._read_git_record(
            transaction.repo_root, transaction.pre_test_commit, record
        )
    source_paths = {record["path"] for record in _receipt_git_inputs(validated)}
    if "sourceDefinition" in validated:
        source_paths.update(deliverable_source_files(transaction.repo_root, validated["sourceDefinition"],
                                                     commit=transaction.pre_test_commit))
        source_paths.add(validated["sourceDefinition"]["sdlcPath"])
    if not _inputs_match_commit(transaction.repo_root, transaction.pre_test_commit, tuple(source_paths)):
        raise RecoveryRequired("Build source changed after its source commit.")
    _verify_output_inventory(
        transaction.target_output(target), _receipt_store_records(validated)
    )
    prepared = _prepared_result(transaction, target, raw, summary_raw)
    scope = {"target": target}
    operation = value["acceptance"]["operation"]
    current = CurrentCheckResults(transaction.repo_root)
    waiting = next((record for record in current.records("pending-build", target=scope)
                    if record["operation"] == operation), {"operation": operation})
    # Git publishes these two files together. A process exit before publication
    # leaves both exact byte strings available without making the checkout dirty.
    files = {"path": prepared.receipt_path, "attempt": transaction.attempt_id,
             "receipt": raw.decode("utf-8"), "summary": summary_raw.decode("utf-8")}
    if waiting.get("commit_files") != files:
        current.put("pending-build", operation, scope, {**waiting, "commit_files": files})
    return prepared


def compose_check_summary(
    receipt: Mapping[str, Any] | None, summaries: Sequence[Mapping[str, Any]],
    *, source_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Inline actual outcomes without upgrading their level or inventing facts.

    Older build producers supply receipt-level checks only. Those remain
    successful receipt facts, but cannot stand in for missing per-check reuse
    inputs or execution identities. New runners supply their self-contained
    summaries, including original passes reused from a preceding build.
    """
    result: dict[str, Any] = {"schema": "ceratops-check-summary.v1",
                              "inputGroups": {}, "checkGroups": {}, "checks": []}
    outcomes: dict[tuple[str | None, str], dict[str, Any]] = {}
    for supplied in summaries:
        parsed = sdlc_results.parse_check_summary(json.dumps(supplied).encode()) if receipt is not None else supplied
        checks = parsed["checks"]
        if receipt is None:
            # The owner supplies actual outcomes. Keep only inputs that another
            # checkout can match, without exporting machine-specific paths.
            portable_groups = {
                identity for identity, inputs in parsed["inputGroups"].items()
                if not inputs.get("artifacts") and not inputs.get("scope", {}).get("artifacts")
                and all(not ntpath.isabs(argument.split("=", 1)[-1])
                        and not argument.split("=", 1)[-1].startswith(("/", "\\"))
                        for argument in inputs.get("arguments", ()))
                and all(isinstance(tool, dict) and tool.get("version")
                        for tool in inputs.get("tools", inputs.get("environment", {}).get("tools", {})).values())
            }
            checks = [
                {name: value for name, value in check.items() if name != "reused"}
                for check in checks
                if check.get("kind") in {"pytest", "repository-check"} and check["status"] == "passed"
                and check.get("reusable") is not False
                and {"result_id", "completed_ns", "inputs_digest", "check_version"} <= check.keys()
                and (check["kind"] == "repository-check" or {"checkGroup", "phases"} <= check.keys())
                and check.get("inputGroup") in portable_groups
                and check.get("comparisonInputGroup", check["inputGroup"]) in portable_groups
            ]
            portable_checks = {(check["kind"], check["id"]) for check in checks}
            checks = [check for check in checks if all(
                (child.get("kind"), child["id"]) in portable_checks for child in check.get("children", ())
            )]
            for check in checks:
                if "applicableInputGroup" in check and (
                    parsed["inputGroups"][check["inputGroup"]].get("product_inputs")
                    == parsed["inputGroups"][check["applicableInputGroup"]].get("product_inputs")
                ):
                    check.pop("applicableInputGroup")
        if source_root is not None:
            # The runner supplied execution facts; binding them to this build
            # checks only source-byte applicability, not acceptance again.
            # Reused outcomes keep original inputs as provenance. Their current
            # dependency scope is separate, so dropped dependencies cannot force
            # a successful test to run merely to rewrite that original record.
            inventories = [parsed["checkGroups"][identity] for identity in {
                check["checkGroup"] for check in parsed["checks"]
                if "checkGroup" in check and "comparisonInputGroup" not in check
            }]
            inventories.extend(
                parsed["checkGroups"][check["comparisonCheckGroup"]] if "comparisonCheckGroup" in check
                else parsed["inputGroups"][check["comparisonInputGroup"]]["check_inputs"]
                for check in parsed["checks"] if "comparisonInputGroup" in check
            )
            groups = {check.get("applicableInputGroup", check.get("inputGroup"))
                      for check in parsed["checks"]}
            for identity in groups - {None}:
                group = parsed["inputGroups"][identity]
                inventories.extend(group[field] for field in ("product_inputs", "check_inputs", "productInputs", "checkInputs")
                                   if field in group)
                if "productInputs" in group:
                    inventories.append(group.get("dependencies", {}))
            for inventory in inventories:
                for name, expected in inventory.items():
                    relative = sdlc_results._bundle_relative_path(name, label="Summary input")
                    path = source_root / relative
                    if path.exists():
                        sdlc_results._plain_path(path, label="Summary input")
                        actual = hashlib.sha256(path.read_bytes()).hexdigest()
                    else:
                        actual = None
                    if actual != expected:
                        raise OperationError(f"Check summary names different source bytes: {name}")
        for table in ("inputGroups", "checkGroups"):
            result[table].update(parsed[table])
        for check in checks:
            if check.get("required", True) and check["status"] != "passed":
                raise OperationError(f'Required check has not passed: {check["id"]}')
            key = (check.get("kind"), check["id"])
            if (existing := outcomes.get(key)) is not None and existing != check:
                if receipt is not None:
                    raise OperationError(f'Conflicting outcomes for check: {check["id"]}')
                if (existing["completed_ns"], existing["result_id"]) >= (check["completed_ns"], check["result_id"]):
                    continue
            outcomes[key] = dict(check)
    represented = {(check["id"], check.get("check_version")) for check in outcomes.values()}
    represented.update(("check-" + hashlib.sha256(check["id"].encode()).hexdigest()[:24], check.get("check_version"))
                       for check in outcomes.values() if check.get("kind") == "repository-check")
    if receipt is not None:
        for kind, field in (("source-check", "sourceChecks"), ("artifact-test", "artifactTests")):
            for check in receipt[field]:
                if check["status"] != "passed":
                    raise OperationError(f'Required build check has not passed: {check["id"]}')
                if (check["id"], check["version"]) in represented:
                    continue  # The original executed result already records this check.
                outcomes[(kind, check["id"])] = {
                    "kind": kind, "id": check["id"], "status": check["status"],
                    "check_version": check["version"], "required": True,
                    "acceptance": dict(receipt["acceptance"]),
                }
    result["checks"] = [outcomes[key] for key in sorted(outcomes, key=lambda item: (item[0] or "", item[1]))]
    for table, fields in (("inputGroups", ("inputGroup", "applicableInputGroup", "comparisonInputGroup")),
                          ("checkGroups", ("checkGroup", "comparisonCheckGroup"))):
        referenced = {check[field] for check in result["checks"] for field in fields if field in check}
        result[table] = {key: value for key, value in result[table].items() if key in referenced}
    return result


def write_versioned_failure_diagnostic(
    transaction: ArtifactVersionTransaction,
    target: str,
    error: str,
) -> pathlib.Path:
    """Replace the one bounded diagnostic; it is never acceptance evidence."""

    _require_transaction_target(transaction, target)
    destination = transaction.diagnostic_root / f"{target}.json"
    value = {
        "schema": "ceratops-artifact-failure.v1",
        "repository": transaction.repository,
        "releaseBundle": transaction.release_bundle,
        "version": transaction.version,
        "versionClass": transaction.version_class,
        "target": target,
        "attemptId": transaction.attempt_id,
        "error": str(error)[:4096],
    }
    _write_transaction_record(
        destination, value,
        replace=destination.exists() or destination.is_symlink(),
        label="artifact failure diagnostic",
    )
    return destination


def load_prepared_versioned_receipts(
    transaction: ArtifactVersionTransaction, *, target: str | None = None,
) -> tuple[PreparedBuildReceipt, ...]:
    """Recover exact pending or committed bytes, independent of Git checkout filters."""

    prepared: list[PreparedBuildReceipt] = []
    current = CurrentCheckResults(transaction.repo_root)
    for receipt_target in ((target,) if target is not None else transaction.required_targets):
        _require_transaction_target(transaction, receipt_target)
        relative = sdlc_results._bundle_relative_path(
            transaction.receipt_path(receipt_target), label="Prepared build receipt"
        )
        path = transaction.repo_root.joinpath(*relative.parts)
        waiting = current.records("pending-build", target={"target": receipt_target})
        files = next((entry["commit_files"] for entry in waiting
                      if entry.get("commit_files", {}).get("path") == relative.as_posix()
                      and entry["commit_files"].get("attempt") == transaction.attempt_id), None)
        if files is not None:
            prepared.append(_prepared_result(transaction, receipt_target, files["receipt"].encode("utf-8"),
                                             files["summary"].encode("utf-8")))
            continue
        raw = sdlc_results._build_blob(transaction.repo_root, "HEAD", relative.as_posix(),
                                       sdlc_results.NEW_RECEIPT_BYTES, missing=True)
        if raw:
            summary = sdlc_results.parse_committed_build_receipt(raw).value.get("checkSummary")
            summary_raw = (sdlc_results._build_blob(transaction.repo_root, "HEAD", summary["path"],
                                                    sdlc_results.CHECK_SUMMARY_BYTES) if summary else None)
        elif path.exists() or path.is_symlink():
            # Older interrupted builds may still have their passing files here.
            saved = sdlc_results.read_committed_build_receipt(path)
            raw = saved.raw
            summary = saved.value.get("checkSummary")
            summary_raw = _verify_worktree_record(transaction.repo_root, summary).read_bytes() if summary else None
        else:
            raise NoPreparedBuildReceipt(f"No prepared build receipt for {relative}.")
        prepared.append(_prepared_result(transaction, receipt_target, raw, summary_raw))
    return tuple(prepared)


def _prepared_receipt_set(
    transaction: ArtifactVersionTransaction,
    prepared_receipts: Sequence[PreparedBuildReceipt] | None, *, allow_partial=False,
) -> dict[str, tuple[PreparedBuildReceipt, dict[str, Any]]]:
    values = (
        load_prepared_versioned_receipts(transaction)
        if prepared_receipts is None
        else tuple(prepared_receipts)
    )
    by_target: dict[str, tuple[PreparedBuildReceipt, dict[str, Any]]] = {}
    for prepared in values:
        if not isinstance(prepared, PreparedBuildReceipt):
            raise OperationError("Prepared receipts must use their recorded identities.")
        if prepared.target in by_target:
            raise OperationError("Prepared receipts repeat a target.")
        expected = _prepared_result(transaction, prepared.target, prepared.raw, prepared.summary_raw)
        if prepared != expected:
            raise RecoveryRequired("Prepared receipt identity changed before completion.")
        receipt = _validate_prepared_receipt(
            transaction, prepared.target, prepared.raw
        )
        try:
            _verify_output_inventory(
                transaction.target_output(prepared.target),
                _receipt_store_records(receipt),
            )
        except StepResultError as exc:
            raise RecoveryRequired(
                "Prepared result bytes changed before completion."
            ) from exc
        by_target[prepared.target] = (prepared, receipt)
    if not allow_partial and set(by_target) != set(transaction.required_targets):
        raise OperationError("Every required target must have a prepared receipt.")
    return by_target


def _unique_records(
    records: Sequence[Mapping[str, Any]], *, label: str
) -> dict[str, dict[str, Any]]:
    unique: dict[str, dict[str, Any]] = {}
    for raw in records:
        record = dict(raw)
        path = str(record["path"])
        existing = unique.get(path)
        if existing is not None and existing != record:
            raise OperationError(f"{label.capitalize()} has conflicting path records.")
        unique[path] = record
    return unique


def _completion_records(
    prepared: Mapping[str, tuple[PreparedBuildReceipt, Mapping[str, Any]]],
) -> dict[str, dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for target in sorted(prepared):
        item, receipt = prepared[target]
        records.append(
            {
                "root": "git",
                "path": item.receipt_path,
                "size": len(item.raw),
                "sha256": item.sha256,
            }
        )
        records.extend(_receipt_git_results(receipt))
    result = _unique_records(records, label="committed result")
    declared = {
        path
        for _item, receipt in prepared.values()
        for path in receipt["committedResultPaths"]
    }
    if set(result) != declared:
        raise OperationError("Prepared receipts disagree on committed result paths.")
    return result


def _git_bytes(
    repo_root: pathlib.Path, arguments: Sequence[str], *, label: str
) -> bytes:
    completed = subprocess.run(
        ["git", "-C", str(repo_root), *arguments],
        capture_output=True,
        check=False,
    )
    if completed.returncode:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        suffix = f": {detail}" if detail else ""
        raise OperationError(f"Git could not {label}{suffix}"[:1024])
    return completed.stdout


def _require_unchanged_inputs(
    transaction: ArtifactVersionTransaction,
    prepared: Mapping[str, tuple[PreparedBuildReceipt, Mapping[str, Any]]],
    result_paths: set[str], tested_parent: str,
) -> None:
    records = _unique_records(
        [
            record
            for _item, receipt in prepared.values()
            for record in _receipt_git_inputs(receipt)
        ],
        label="declared input",
    )
    input_paths = set(records) | set(transaction.declared_input_paths)
    for _item, receipt in prepared.values():
        source = receipt["preTestCommit"]
        declared = _receipt_git_inputs(receipt)
        try:
            for record in declared:
                sdlc_results._read_git_record(transaction.repo_root, source, record)
        except StepResultError as exc:
            raise RecoveryRequired("Declared inputs changed after the original build.") from exc
        paths = {record["path"] for record in declared} | set(transaction.declared_input_paths)
        if "sourceDefinition" in receipt:
            definition = receipt["sourceDefinition"]
            original = set(deliverable_source_files(transaction.repo_root, definition, commit=source))
            if source != tested_parent and original != set(deliverable_source_files(
                transaction.repo_root, definition, commit=tested_parent,
            )):
                raise RecoveryRequired("Declared build source files changed before the tested revision.")
            paths.update(original)
            paths.add(definition["sdlcPath"])
        if source != tested_parent:
            if _git_bytes(transaction.repo_root, ["merge-base", source, tested_parent],
                          label="compare tested revision").decode().strip() != source:
                raise RecoveryRequired("The tested revision does not descend from the original build.")
            changed = _git_diff_paths(transaction.repo_root, source, tested_parent)
            if any(str(ancestor) in paths for name in changed
                   for path in (pathlib.PurePosixPath(name),) for ancestor in (path, *path.parents)):
                raise RecoveryRequired("Declared inputs changed before the tested revision.")
        input_paths.update(paths)
    overlap = input_paths & result_paths
    if overlap:
        raise OperationError(f"Declared input is also a result path: {min(overlap)}")
    if not _inputs_match_commit(transaction.repo_root, tested_parent, tuple(input_paths)):
        raise RecoveryRequired("Declared inputs changed after checkpoint B.")


def _verify_result_worktree(
    transaction: ArtifactVersionTransaction,
    records: Mapping[str, Mapping[str, Any]],
) -> None:
    try:
        for record in records.values():
            path = transaction.repo_root / record["path"]
            if path.exists() or path.is_symlink():
                _verify_worktree_record(transaction.repo_root, record)
    except StepResultError as exc:
        raise RecoveryRequired("Prepared result bytes changed before completion.") from exc


def _git_diff_paths(
    repo_root: pathlib.Path, parent: str, commit: str
) -> set[str]:
    raw = _git_bytes(
        repo_root,
        ["diff-tree", "--no-commit-id", "--name-only", "--no-renames", "-r", "-z", parent, commit],
        label="compare the result commit",
    )
    if raw and not raw.endswith(b"\0"):
        raise OperationError("Git returned an invalid result path list.")
    try:
        return {
            item.decode("utf-8")
            for item in raw.rstrip(b"\0").split(b"\0")
            if item
        }
    except UnicodeError as exc:
        raise OperationError("Git returned a non-UTF-8 result path.") from exc


def _commit_parents(repo_root: pathlib.Path, commit: str) -> tuple[str, ...]:
    value = _git_text(
        repo_root,
        ["rev-list", "--parents", "-n", "1", commit],
        label="result commit parents",
    ).split()
    if not value or value[0] != commit:
        raise OperationError("Git returned an invalid result commit identity.")
    return tuple(value[1:])


def _commit_has_attempt(
    transaction: ArtifactVersionTransaction, commit: str
) -> bool:
    message = _git_bytes(
        transaction.repo_root,
        ["show", "-s", "--format=%B", commit],
        label="read the result commit message",
    ).decode("utf-8", errors="strict")
    return re.search(
        rf"(?m)^Ceratops-Attempt: {re.escape(transaction.attempt_id)}$",
        message,
    ) is not None


def _verify_result_commit(
    transaction: ArtifactVersionTransaction,
    commit: str,
    records: Mapping[str, Mapping[str, Any]], tested_parent: str,
) -> None:
    if _commit_parents(transaction.repo_root, commit) != (tested_parent,):
        raise RecoveryRequired("Result commit does not have the tested revision as its parent.")
    if not _commit_has_attempt(transaction, commit):
        raise RecoveryRequired("Result commit lacks the recorded attempt trailer.")
    if _git_diff_paths(
        transaction.repo_root, tested_parent, commit
    ) != set(records):
        raise RecoveryRequired("B-to-C changes are not the exact result-only paths.")
    for record in records.values():
        try:
            sdlc_results._read_git_record(transaction.repo_root, commit, record)
        except StepResultError as exc:
            raise RecoveryRequired("Committed result bytes do not match intent.") from exc


def _matching_result_commits(
    transaction: ArtifactVersionTransaction,
    records: Mapping[str, Mapping[str, Any]], tested_parent: str,
) -> tuple[str, ...]:
    ref = f"refs/heads/{transaction.branch}"
    branch_commit = _git_text(
        transaction.repo_root,
        ["rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"],
        label="recorded branch",
    )
    if branch_commit == tested_parent:
        descendants: tuple[str, ...] = ()
    else:
        raw = _git_bytes(
            transaction.repo_root,
            [
                "rev-list",
                "--ancestry-path",
                f"{tested_parent}..{ref}",
            ],
            label="inspect result-commit recovery candidates",
        )
        descendants = tuple(
            line.decode("ascii") for line in raw.splitlines() if line
        )
    matching: list[str] = []
    conflicting_attempt = False
    for commit in descendants:
        if _commit_parents(transaction.repo_root, commit) != (tested_parent,):
            continue
        if not _commit_has_attempt(transaction, commit):
            continue
        try:
            _verify_result_commit(transaction, commit, records, tested_parent)
        except RecoveryRequired:
            conflicting_attempt = True
        else:
            matching.append(commit)
    if conflicting_attempt:
        raise RecoveryRequired("Attempt trailer identifies a conflicting result commit.")
    if len(matching) > 1:
        raise RecoveryRequired("More than one result commit matches this attempt.")
    if matching and matching[0] != branch_commit:
        raise RecoveryRequired("Recorded branch advanced past the tested result before completion.")
    return tuple(matching)


def _create_result_commit(
    transaction: ArtifactVersionTransaction,
    raw_files: Mapping[str, bytes], tested_parent: str,
) -> str:
    if _git_text(
        transaction.repo_root, ["symbolic-ref", "--quiet", "--short", "HEAD"],
        label="worktree branch",
    ) != transaction.branch:
        raise RecoveryRequired("Worktree is no longer on the recorded branch.")
    if _git_text(
        transaction.repo_root, ["rev-parse", "HEAD"], label="worktree HEAD"
    ) != tested_parent:
        raise RecoveryRequired("Recorded branch moved beyond its tested tip before result commit creation.")
    message = (
        f"Record {transaction.release_bundle} {transaction.version} build receipts\n\n"
        f"Ceratops-Attempt: {transaction.attempt_id}"
    )
    root = transaction.repo_root
    commit = sdlc_results.create_result_commit(root, tested_parent, raw_files, message=message)
    if commit == tested_parent:
        raise RecoveryRequired("Tested parent already contains the proposed receipts without this attempt's commit.")
    # One Git fast-forward installs the committed files into the index and
    # checkout. Interruption on either side leaves an ordinary clean commit.
    if (_git_text(root, ["rev-parse", "HEAD"], label="tested worktree") != tested_parent
            or _git_text(root, ["symbolic-ref", "--short", "HEAD"], label="tested branch") != transaction.branch):
        raise RecoveryRequired("Recorded branch moved before it could accept the tested result.")
    _git_bytes(root, ["merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", "--no-edit", commit],
               label="publish tested build receipts")
    if _git_text(root, ["rev-parse", "HEAD"], label="result commit") != commit:
        raise RecoveryRequired("Recorded branch advanced past the tested result before completion.")
    return commit


def _resolve_result_commit(
    transaction: ArtifactVersionTransaction,
    prepared: Mapping[str, tuple[PreparedBuildReceipt, Mapping[str, Any]]],
    records: Mapping[str, Mapping[str, Any]],
) -> str:
    parents = {receipt["testedCommit"] for _, receipt in prepared.values() if "testedCommit" in receipt}
    if len(parents) > 1:
        raise RecoveryRequired("The prepared packages identify different tested revisions.")
    tested_parent = next(iter(parents), transaction.pre_test_commit)
    _require_unchanged_inputs(transaction, prepared, set(records), tested_parent)
    matching = _matching_result_commits(transaction, records, tested_parent)
    if matching:
        return matching[0]
    _verify_result_worktree(transaction, records)
    raw_files: dict[str, bytes] = {}
    for item, receipt in prepared.values():
        raw_files[item.receipt_path] = item.raw
        if item.summary_raw is not None:
            raw_files[receipt["checkSummary"]["path"]] = item.summary_raw
    return _create_result_commit(transaction, raw_files, tested_parent)


def _artifact_receipt_bytes(
    prepared: PreparedBuildReceipt,
    receipt: Mapping[str, Any],
    final_commit: str,
) -> bytes:
    return sdlc_results.encode_new_receipt(
        {
            "schema": sdlc_results.ARTIFACT_RECEIPT_SCHEMA,
            "status": "passed",
            "identity": deepcopy(receipt["identity"]),
            "finalCommit": final_commit,
            "acceptance": deepcopy(receipt["acceptance"]),
            "buildReceipt": {
                "root": "git",
                "path": prepared.receipt_path,
                "size": len(prepared.raw),
                "sha256": prepared.sha256,
            },
            "artifactPaths": [item["path"] for item in receipt["artifacts"]],
        }
    )


def _write_version_artifact_receipts(
    transaction: ArtifactVersionTransaction,
    prepared: Mapping[str, tuple[PreparedBuildReceipt, Mapping[str, Any]]],
    final_commit: str,
) -> tuple[pathlib.Path, ...]:
    paths: list[pathlib.Path] = []
    for target in transaction.required_targets:
        item, receipt = prepared[target]
        raw = _artifact_receipt_bytes(item, receipt, final_commit)
        # Tests have finished. Copy their exact output into this checkout's
        # retained folder; an artifact receipt is written only after all bytes.
        from retain_artifact_versions import _copy_file
        path = transaction.artifact_receipt(target)
        destination = path.parent
        records = [*receipt["artifactInputs"], *receipt["checkInputs"],
                   *receipt["artifacts"],
                   *(record for dependency in receipt["dependencies"] for record in dependency["artifacts"])]
        for record in records:
            if record["root"] == "store":
                relative = sdlc_results._bundle_relative_path(record["path"])
                _copy_file(transaction.target_output(target) / relative, destination / relative, record)
        _persist_exact_bytes(
            path,
            raw,
            label="artifact receipt",
            parser=sdlc_results.parse_artifact_receipt,
        )
        loaded = sdlc_results.read_artifact_receipt(path).value
        if loaded["finalCommit"] != final_commit:
            raise RecoveryRequired("Artifact receipt binds another result commit.")
        paths.append(path)
    return tuple(paths)


def _artifact_tag_commit(
    transaction: ArtifactVersionTransaction,
) -> str | None:
    tag = f"{transaction.release_bundle}/{transaction.version}"
    result = subprocess.run(
        [
            "git",
            "-C",
            str(transaction.repo_root),
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"refs/tags/{tag}^{{commit}}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        return None
    commit = result.stdout.strip()
    if re.fullmatch(r"[a-f0-9]{40}", commit) is None:
        raise RecoveryRequired("Immutable artifact tag is invalid.")
    return commit


def _create_artifact_tag(
    transaction: ArtifactVersionTransaction, final_commit: str
) -> str:
    tag = f"{transaction.release_bundle}/{transaction.version}"
    existing = _artifact_tag_commit(transaction)
    if existing is not None:
        if existing != final_commit:
            raise RecoveryRequired("Immutable artifact version tag points elsewhere.")
        return tag
    completed = subprocess.run(
        [
            "git",
            "-C",
            str(transaction.repo_root),
            "tag",
            "--no-sign",
            tag,
            final_commit,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode:
        existing = _artifact_tag_commit(transaction)
        if existing != final_commit:
            suffix = f": {completed.stderr.strip()}" if completed.stderr.strip() else ""
            raise OperationError(f"Git could not create artifact tag{suffix}"[:1024])
    return tag


def _remove_completed_build_temp(transaction: ArtifactVersionTransaction) -> None:
    """Remove this completed version's temporary output, never a sibling's files."""
    from store_artifacts import _artifact_store_path, _remove_versioned_tree
    parent = _artifact_store_path(transaction.repo_root, temporary=True) / transaction.release_bundle
    from packaging.version import Version
    from store_artifacts import FULL_VERSION_RE
    current = CurrentCheckResults(transaction.repo_root)
    for target in transaction.required_targets:
        scope = {"target": target}
        receipt_path = transaction.receipt_path(target)
        identity = sdlc_results.artifact_identity(transaction.repository, transaction.release_bundle,
                                                  transaction.version, target, transaction.attempt_id)
        ids = {entry["operation"] for entry in current.records("pending-build", target=scope)
               if (entry.get("commit_files", {}).get("path") == receipt_path
                   and entry["commit_files"].get("attempt") == transaction.attempt_id)
               or entry.get("result", {}).get("artifact_identity") == identity}
        if ids:
            current.remove_deleted("pending-build", ids, scope)
    if not parent.exists():
        return
    # A success supersedes older failed attempts in this same deliverable folder.
    # A later attempt is left alone when an older completed build is reopened.
    for path in parent.iterdir():
        if FULL_VERSION_RE.fullmatch(path.name) and Version(path.name) <= Version(transaction.version):
            _remove_versioned_tree(path, parent, label="Completed build temporary output")


def complete_versioned_artifacts(
    transaction: ArtifactVersionTransaction,
    prepared_receipts: Sequence[PreparedBuildReceipt] | None = None,
    *,
    related_builds: Sequence[tuple[ArtifactVersionTransaction, Sequence[PreparedBuildReceipt] | None]] = (),
) -> CompletedArtifactVersion:
    """Commit new member/bundle records together and finish member tags first.

    Reused members keep their existing commits and tags and are not included in
    related_builds. The final transaction is the bundle when one is requested.
    A fresh call reads final receipts/tags; no phase cursor authorizes an effect.
    """
    group = [*related_builds, (transaction, prepared_receipts)]
    if len({(item.release_bundle, item.version) for item, _ in group}) != len(group):
        raise OperationError("Completion group repeats a member or bundle.")
    if any(item.repo_root != transaction.repo_root or item.branch != transaction.branch
           for item, _ in group):
        raise OperationError("A completion group must belong to one task worktree.")
    completed = [_completed_versioned_result(item) for item, _ in group]
    if all(value is not None for value in completed):
        for item, _ in group:
            _remove_completed_build_temp(item)
        final = completed[-1]
        assert final is not None
        return CompletedArtifactVersion(
            final.final_commit, final.tag,
            tuple(path for value in completed if value for path in value.build_receipts),
            tuple(path for value in completed if value for path in value.artifact_receipts))
    prepared_groups = []
    combined = {}
    for item, supplied in group:
        prepared = _prepared_receipt_set(item, supplied)
        prepared_groups.append(prepared)
        combined.update({item.release_bundle + "/" + target: value for target, value in prepared.items()})
    records = _completion_records(combined)
    # New members may have different source commits. Each file must still match
    # its recorded source at the final source commit used for this result group.
    final_commit = _resolve_result_commit(transaction, combined, records)
    artifact_paths: list[pathlib.Path] = []
    tags = []
    for (item, _), prepared in zip(group, prepared_groups, strict=True):
        artifact_paths.extend(_write_version_artifact_receipts(item, prepared, final_commit))
        tags.append(_create_artifact_tag(item, final_commit))
    # Keep tested output until all group tags exist, so interruption cannot
    # strand an untagged member after its sibling has discarded the files.
    for item, _ in group:
        _remove_completed_build_temp(item)
    return CompletedArtifactVersion(
        final_commit=final_commit, tag=tags[-1],
        build_receipts=tuple(value[0].worktree_path for prepared in prepared_groups for value in prepared.values()),
        artifact_receipts=tuple(artifact_paths))


def read_artifact_build(
    repo_root: pathlib.Path, *, repository: str, release_bundle: str, version: str,
    required_targets: Sequence[str], build_result: Mapping[str, Any] | None = None,
    allow_partial: bool = False, declared_input_paths: Sequence[str] = (),
) -> ArtifactVersionTransaction:
    """Reopen passing receipts and actual output, without allocating or building.

    Untagged receipts describe checked output whose final commit, retained copy
    or tag still needs completion. An allocated directory alone is insufficient.
    Completed receipt/tag chains can outlive the original worktree.
    Allocation supplies the current bundle's version/SDLC paths in memory and
    compares their Git changes against the receipt's source commit before reuse.
    """
    from store_artifacts import _artifact_store_path

    root = _validated_worktree(repo_root)
    repository = _validated_repository(repository)
    unit = sdlc_results.receipt_storage_key({"storageKey": release_bundle})
    version, classification = _version_classification(version)
    targets = _validated_targets(required_targets)
    store = _artifact_store_path(root)
    directory = _artifact_store_path(root, temporary=True) / unit / version
    branch = _git_text(root, ["symbolic-ref", "--quiet", "--short", "HEAD"], label="branch")
    first_target_receipt = None
    saved_targets = []
    if build_result is not None:
        # The caller already read these output hashes from the check-result
        # store and compared them with the files. No saved request is needed.
        identity = build_result["artifact_identity"]
        if any(identity.get(key) != value for key, value in (
                ("repository", repository), ("version", version))) or sdlc_results.receipt_storage_key(identity) != unit:
            raise OperationError("Completed builder result belongs to a different package.")
        receipt = {"identity": identity, "preTestCommit": build_result["source_commit"],
                   "sourceDefinition": build_result["source_definition"], "artifactInputs": [], "checkInputs": []}
    elif directory.is_dir() and not _artifact_tag_exists(root, unit, version):
        directory_in_git = pathlib.PurePosixPath(".ceratops/build") / unit / version
        current = CurrentCheckResults(root)
        for target in targets:
            path = (directory_in_git if len(targets) == 1 else directory_in_git / target) / "build_receipt.json"
            files = next((entry["commit_files"] for entry in current.records("pending-build", target={"target": target})
                          if entry.get("commit_files", {}).get("path") == path.as_posix()), None)
            if files is not None:
                saved = sdlc_results.parse_committed_build_receipt(files["receipt"].encode())
            elif (root / path).is_file():
                raw = sdlc_results._build_blob(root, "HEAD", path.as_posix(), sdlc_results.NEW_RECEIPT_BYTES, missing=True)
                saved = (sdlc_results.parse_committed_build_receipt(raw) if raw else
                         sdlc_results.read_committed_build_receipt(root / path))
            else:
                continue
            saved_targets.append((target, saved.value))
        if not saved_targets:
            raise NoPreparedBuildReceipt(f"No prepared build receipts for {unit}/{version}.")
        receipt = saved_targets[0][1]
    else:
        first_target_receipt = sdlc_results.read_artifact_receipt_chain(
            root, tag=f"{unit}/{version}", expected=sdlc_results.artifact_identity(repository, unit, version, targets[0]),
        )
        # A completed original may have been retired after an identical copy
        # reached the shared pool. Report that actual location to consumers.
        output = first_target_receipt.receipt_path.parent
        directory = output if len(targets) == 1 else output.parent
        receipt = first_target_receipt.build_receipt.value
    commit = _validated_commit(root, receipt["preTestCommit"])
    paths = {item["path"] for item in _receipt_git_inputs(receipt)}
    if "members" in receipt:
        paths.update(declared_input_paths)
    if "sourceDefinition" in receipt:
        paths.update(deliverable_source_files(root, receipt["sourceDefinition"], commit=commit))
    transaction = ArtifactVersionTransaction(
        repo_root=root, repository=repository,
        branch=branch, release_bundle=unit, version=version, version_class=classification,
        attempt_id=receipt["identity"]["attemptId"], pre_test_commit=commit,
        required_targets=targets, declared_input_paths=tuple(sorted(paths)), store=store,
        version_root=directory, diagnostic_root=directory / ".diagnostics",
        lock_path=store / ".locks/store.lock",
    )
    if first_target_receipt is not None:
        _completed_versioned_result(transaction, first_target_receipt=first_target_receipt)
    elif build_result is None:
        # Approved historical cleanup: an old complete passing receipt is
        # authoritative. Its obsolete request file is not an artifact or input.
        legacy_request = directory / "build_request.json"
        if "sourceDefinition" not in receipt and legacy_request.exists():
            sdlc_results._plain_path(legacy_request, label="Obsolete build request")[0].unlink()
        prepared = [item for target, _ in saved_targets
                    for item in load_prepared_versioned_receipts(transaction, target=target)] if allow_partial else None
        _prepared_receipt_set(transaction, prepared, allow_partial=allow_partial)
    return transaction


def _completed_versioned_result(
    transaction: ArtifactVersionTransaction,
    *, first_target_receipt: sdlc_results.CompletedArtifactSelection | None = None,
) -> CompletedArtifactVersion | None:
    """Read completed targets, reusing the first receipt loaded by this call.

    Reopening a build needs that receipt to construct its transaction. No build
    or file mutation intervenes before it reaches here. Later completion calls
    omit it and read retained files again because those files could have changed.
    """
    final_commit = _artifact_tag_commit(transaction)
    if final_commit is None:
        return None
    artifact_receipts: list[pathlib.Path] = []
    for target in transaction.required_targets:
        selected = first_target_receipt if target == transaction.required_targets[0] else None
        if selected is None:
            selected = sdlc_results.read_artifact_receipt_chain(
                transaction.repo_root,
                tag=f"{transaction.release_bundle}/{transaction.version}",
                expected=sdlc_results.artifact_identity(
                    transaction.repository, transaction.release_bundle, transaction.version, target, transaction.attempt_id),
            )
        _validate_prepared_receipt(transaction, target, selected.build_receipt.raw)
        if selected.final_commit != final_commit:
            raise RecoveryRequired("Completed artifact targets disagree on their final commit.")
        artifact_receipts.append(selected.receipt_path)
    return CompletedArtifactVersion(
        final_commit=final_commit,
        tag=f"{transaction.release_bundle}/{transaction.version}",
        build_receipts=tuple(transaction.repo_root / transaction.receipt_path(target) for target in transaction.required_targets),
        artifact_receipts=tuple(artifact_receipts),
    )
